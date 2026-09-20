"""Regression tests for the voluptuous/probatio schema serialization shim.

Home Assistant 2026.9 removed voluptuous in favour of probatio and aliases
``voluptuous`` to probatio at import time. Custom serializers
(``homeassistant.helpers.llm.selector_serializer``) therefore return
``probatio.UNSUPPORTED``, which ``voluptuous_openapi.convert`` does not
recognise -- it returns the sentinel as if it were a schema, and the caller
crashes with ``TypeError: '_Unsupported' object is not iterable``.

These tests load ``schema_compat`` standalone (it has no Home Assistant
imports) and inject fake ``probatio`` / ``voluptuous_openapi`` modules, so they
run in an environment where neither library is installed.
"""

import importlib.util
import sys
from pathlib import Path

import pytest


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "ws_mcp_server"
    / "schema_compat.py"
)


def _load_schema_compat():
    """Load schema_compat.py in isolation from the package."""
    spec = importlib.util.spec_from_file_location("schema_compat", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["schema_compat"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_engines(monkeypatch):
    """Install fake probatio and voluptuous_openapi modules.

    Mirrors the real 2026.9 arrangement: two *distinct* sentinel objects.
    """
    schema_compat = _load_schema_compat()

    # --- probatio -----------------------------------------------------------
    class _Unsupported:
        """Stands in for probatio.codecs._shared._Unsupported."""

        def __repr__(self) -> str:
            return "UNSUPPORTED"

    probatio_unsupported = _Unsupported()

    class Schema:
        """Stands in for probatio.schema.Schema."""

    Schema.__module__ = "probatio.schema"

    calls = {"to_openapi": [], "convert": []}

    class _FakeProbatio:
        UNSUPPORTED = probatio_unsupported

        @staticmethod
        def to_openapi(schema, *, custom_serializer=None):
            calls["to_openapi"].append(
                {"schema": schema, "custom_serializer": custom_serializer}
            )
            # Emulate probatio: a recognised sentinel means "fall through to
            # default handling"; anything else is treated as a returned schema.
            if custom_serializer is not None:
                result = custom_serializer(object())
                if result is not probatio_unsupported:
                    return result
            return {"type": "object", "properties": {}}

    _FakeProbatio.Schema = Schema

    # --- voluptuous_openapi -------------------------------------------------
    vo_unsupported = object()  # a bare object(), as in the real library

    class _FakeVoluptuousOpenApi:
        UNSUPPORTED = vo_unsupported

        @staticmethod
        def convert(schema, *, custom_serializer=None):
            calls["convert"].append(
                {"schema": schema, "custom_serializer": custom_serializer}
            )
            if custom_serializer is not None:
                result = custom_serializer(object())
                if result is not vo_unsupported:
                    # This is the 2026.9 bug: a foreign sentinel is returned
                    # verbatim instead of falling through.
                    return result
            return {"type": "object", "properties": {}}

    fake_probatio = _FakeProbatio()
    fake_vo = _FakeVoluptuousOpenApi()

    monkeypatch.setitem(sys.modules, "probatio", fake_probatio)
    monkeypatch.setitem(sys.modules, "voluptuous_openapi", fake_vo)

    with monkeypatch.context() as patched:
        # `from voluptuous_openapi import convert` / `import probatio` inside
        # the module resolve against sys.modules on each call.
        patched.setitem(sys.modules, "probatio", fake_probatio)
        patched.setitem(sys.modules, "voluptuous_openapi", fake_vo)
        yield {
            "module": schema_compat,
            "probatio": fake_probatio,
            "probatio_unsupported": probatio_unsupported,
            "vo_unsupported": vo_unsupported,
            "calls": calls,
            "Schema": Schema,
        }


def test_probatio_schema_dispatches_to_probatio(fake_engines):
    """A probatio schema must be serialized by probatio, not voluptuous_openapi."""
    result = fake_engines["module"].schema_to_openapi(fake_engines["Schema"]())

    assert result == {"type": "object", "properties": {}}
    assert len(fake_engines["calls"]["to_openapi"]) == 1
    assert fake_engines["calls"]["convert"] == []


def test_voluptuous_schema_still_dispatches_to_voluptuous_openapi(fake_engines):
    """Pre-2026.9 (real voluptuous) schemas keep using voluptuous_openapi."""

    class LegacySchema:
        """Stands in for voluptuous.schema_builder.Schema."""

    LegacySchema.__module__ = "voluptuous.schema_builder"

    result = fake_engines["module"].schema_to_openapi(LegacySchema())

    assert result == {"type": "object", "properties": {}}
    assert len(fake_engines["calls"]["convert"]) == 1
    assert fake_engines["calls"]["to_openapi"] == []


def test_probatio_serializer_sentinel_is_not_emitted_as_schema(fake_engines):
    """The 2026.9 crash: a serializer returning probatio.UNSUPPORTED.

    On the unfixed code path the sentinel is returned as the schema and the
    caller fails with "object is not iterable". Here the shim must translate it
    so probatio applies its own default handling.
    """

    def serializer(_schema):
        return fake_engines["probatio_unsupported"]

    result = fake_engines["module"].schema_to_openapi(
        fake_engines["Schema"](), custom_serializer=serializer
    )

    assert result == {"type": "object", "properties": {}}
    # The sentinel must never escape as the returned schema.
    assert result is not fake_engines["probatio_unsupported"]


def test_wrong_sentinel_is_translated_across_engines(fake_engines):
    """voluptuous_openapi.UNSUPPORTED must be honoured by probatio too."""

    def serializer(_schema):
        return fake_engines["vo_unsupported"]

    result = fake_engines["module"].schema_to_openapi(
        fake_engines["Schema"](), custom_serializer=serializer
    )

    assert result == {"type": "object", "properties": {}}
    assert result is not fake_engines["vo_unsupported"]


def test_serializer_results_pass_through_untouched(fake_engines):
    """A genuine schema returned by the serializer is preserved."""

    def serializer(_schema):
        return {"type": "string"}

    result = fake_engines["module"].schema_to_openapi(
        fake_engines["Schema"](), custom_serializer=serializer
    )

    assert result == {"type": "string"}


def test_missing_serializer_is_tolerated(fake_engines):
    """custom_serializer is optional."""
    result = fake_engines["module"].schema_to_openapi(fake_engines["Schema"]())

    assert result == {"type": "object", "properties": {}}
