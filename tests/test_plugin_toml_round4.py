"""PR #92 Round-4 regressions: TOML table boundaries, quoted keys, and safe writes."""

from __future__ import annotations

import tomllib

import pytest

from nika.skills.plugin_convert import _patch_config_toml


def _patch(text: str, roles: dict[str, list[str]] | None = None) -> str:
    return _patch_config_toml(
        text,
        mcp_section="mcp_servers",
        namespace="demo-plug",
        command=["npx", "-y", "demo"],
        role_mcp=roles or {"main": ["demo-plug"]},
    )


def test_array_of_tables_after_specialist_does_not_steal_mcp_write() -> None:
    src = (
        "[specialists.main]\n"
        'model = "gpt"\n'
        "\n"
        "[[routing]]\n"
        'name = "r1"\n'
        'mcp = ["keep"]\n'
    )
    out = _patch(src, {"main": ["demo-plug"]})
    parsed = tomllib.loads(out)
    assert parsed["specialists"]["main"]["mcp"] == ["demo-plug"]
    assert parsed["routing"] == [{"name": "r1", "mcp": ["keep"]}]


def test_quoted_table_and_key_names_with_brackets_parse_correctly() -> None:
    src = (
        '[specialists."main[0]"]\n'
        "'mcp' = [\"old\"]\n"
        "\n"
        "[other]\n"
        '"mcp" = ["untouched"]\n'
    )
    out = _patch(src, {"main[0]": ["demo-plug"]})
    parsed = tomllib.loads(out)
    assert parsed["specialists"]["main[0]"]["mcp"] == ["demo-plug"]
    assert parsed["other"]["mcp"] == ["untouched"]


def test_double_quoted_mcp_key_is_replaced_in_place() -> None:
    src = '[specialists.main]\n"mcp" = [\n  "old",\n]\nmodel = "keep"\n'
    out = _patch(src, {"main": ["demo-plug"]})
    parsed = tomllib.loads(out)
    assert parsed["specialists"]["main"]["mcp"] == ["demo-plug"]
    assert parsed["specialists"]["main"]["model"] == "keep"
    assert '"mcp" = [' not in out


def test_dotted_specialist_definition_raises_clear_error_not_toml_crash() -> (
    None
):
    src = 'specialists.main.model = "gpt"\n'
    with pytest.raises(ValueError, match="specialists\\.main"):
        _patch(src, {"main": ["demo-plug"]})


def test_inline_specialist_table_raises_clear_error() -> None:
    src = '[specialists]\nmain = { model = "gpt" }\n'
    with pytest.raises(ValueError, match="specialists\\.main"):
        _patch(src, {"main": ["demo-plug"]})


def test_array_of_specialists_raises_clear_error() -> None:
    src = "[[specialists]]\nname = 'main'\n"
    with pytest.raises(ValueError, match="specialists"):
        _patch(src, {"main": ["demo-plug"]})
