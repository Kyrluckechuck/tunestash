from io import StringIO

from django.core.management import call_command

from graphql import build_schema

from src.schema import schema


def _export() -> str:
    out = StringIO()
    call_command("export_graphql_schema", stdout=out)
    return out.getvalue()


def test_export_matches_strawberry_sdl() -> None:
    assert _export() == f"{schema.as_str()}\n"


def test_export_omits_builtin_directive_definitions() -> None:
    # graphql-js 16 (frontend codegen) rejects graphql-core 3.3's built-in
    # @deprecated, which lists DIRECTIVE_DEFINITION as a location.
    sdl = _export()

    assert "DIRECTIVE_DEFINITION" not in sdl
    assert "directive @deprecated" not in sdl


def test_export_is_buildable_sdl() -> None:
    built = build_schema(_export())

    assert built.query_type is not None
    assert built.query_type.name == "Query"
