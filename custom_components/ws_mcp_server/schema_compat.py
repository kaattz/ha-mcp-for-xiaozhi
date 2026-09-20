"""Compatibility layer for voluptuous/probatio schema serialization.

Home Assistant 2026.9 replaced voluptuous with probatio as its validation
engine. ``homeassistant/__init__.py`` calls
``probatio.compat.install_as_voluptuous()``, which registers probatio's shim
modules in ``sys.modules`` under the ``voluptuous`` name -- so once Home
Assistant is imported, ``import voluptuous`` resolves to probatio.

That swap breaks tool-schema serialization, because the two engines use
*distinct* "unsupported" sentinels:

* ``probatio.UNSUPPORTED`` -- an instance of ``probatio.codecs._shared._Unsupported``
* ``voluptuous_openapi.UNSUPPORTED`` -- a bare ``object()``

A custom serializer (``homeassistant.helpers.llm.selector_serializer``) signals
"I cannot handle this node" by returning the sentinel of whichever engine Home
Assistant currently uses -- ``probatio.UNSUPPORTED`` on 2026.9. Feeding that to
``voluptuous_openapi.convert`` does not match *its* sentinel, so the sentinel is
returned as though it were a finished schema, and the caller dies with
``TypeError: '_Unsupported' object is not iterable``.

:func:`schema_to_openapi` routes each schema to the engine that owns it, and
translates sentinels across the boundary so a foreign sentinel is understood as
"unsupported" rather than mistaken for data.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

__all__ = ["schema_to_openapi"]


def _load_probatio():
    """Return the probatio module, or None when it is not installed."""
    try:
        import probatio
    except ImportError:  # pragma: no cover - Home Assistant < 2026.9
        return None
    return probatio


def _load_voluptuous_openapi():
    """Return ``(convert, UNSUPPORTED)``, or ``(None, None)`` if unavailable."""
    try:
        from voluptuous_openapi import UNSUPPORTED, convert
    except ImportError:  # pragma: no cover - defensive
        return None, None
    return convert, UNSUPPORTED


def _is_probatio_schema(schema: Any) -> bool:
    """Return whether a schema was built by probatio.

    Under Home Assistant 2026.9 ``voluptuous.Schema`` *is* ``probatio.Schema``
    (the name is an alias), so the owning engine is determined from the type
    rather than from the name it was imported under.
    """
    return type(schema).__module__.split(".", 1)[0] == "probatio"


def _translate_sentinel(
    custom_serializer: Callable[[Any], Any] | None,
    foreign_sentinel: Any,
    native_sentinel: Any,
) -> Callable[[Any], Any] | None:
    """Wrap ``custom_serializer`` so ``foreign_sentinel`` becomes ``native_sentinel``.

    Returns the serializer unchanged when there is nothing to translate.
    """
    if custom_serializer is None or foreign_sentinel is None:
        return custom_serializer
    if foreign_sentinel is native_sentinel:
        return custom_serializer

    def serializer(schema: Any) -> Any:
        result = custom_serializer(schema)
        return native_sentinel if result is foreign_sentinel else result

    return serializer


def schema_to_openapi(
    schema: Any,
    custom_serializer: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Serialize an LLM tool schema into an OpenAPI schema object.

    Dispatches to ``probatio.to_openapi`` for probatio schemas (Home Assistant
    2026.9 and later) and to ``voluptuous_openapi.convert`` otherwise (Home
    Assistant 2026.8 and earlier), so the integration supports either engine.
    """
    probatio = _load_probatio()
    convert, voluptuous_openapi_unsupported = _load_voluptuous_openapi()

    if probatio is not None and _is_probatio_schema(schema):
        return probatio.to_openapi(
            schema,
            custom_serializer=_translate_sentinel(
                custom_serializer,
                foreign_sentinel=voluptuous_openapi_unsupported,
                native_sentinel=probatio.UNSUPPORTED,
            ),
        )

    if convert is None:  # pragma: no cover - defensive
        raise RuntimeError(
            "Cannot serialize the LLM tool schema: neither probatio nor "
            "voluptuous_openapi is installed"
        )

    return convert(
        schema,
        custom_serializer=_translate_sentinel(
            custom_serializer,
            foreign_sentinel=(
                probatio.UNSUPPORTED if probatio is not None else None
            ),
            native_sentinel=voluptuous_openapi_unsupported,
        ),
    )
