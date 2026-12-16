"""search_context authority levels and character budget (caller requirements R01, R02)."""
import pytest

from penpal.mcp import tools


def _mem(content, detail="", confirmed=True):
    return {"id": "mem_1", "kind": "memory", "content": content, "detail": detail,
            "authority": "user_confirmed" if confirmed else "model_inferred"}


def _evt(snippet, n=1):
    return {"id": f"evt_{n}", "snippet": snippet, "authority": "raw_record"}


def _size(results):
    return sum(len(r.get("content") or r.get("snippet") or "") + len(r.get("detail") or "") for r in results)


def test_budget_keeps_order_and_never_exceeds():
    page = [_mem("a" * 80, detail="d" * 500), _evt("b" * 80, 1), _evt("c" * 80, 2)]
    out, truncated = tools._fit_budget(page, 200)
    assert truncated and _size(out) <= 200
    assert [r["id"] for r in out] == ["mem_1", "evt_1", "evt_2"]
    assert out[0]["detail"] == "" and out[1]["snippet"] == "b" * 80 and out[2]["snippet"].endswith("…")


def test_budget_untouched_when_everything_fits():
    page = [_mem("short"), _evt("also short")]
    out, truncated = tools._fit_budget(page, 1000)
    assert out == page and truncated is False


def test_budget_stops_rather_than_return_a_stub():
    page = [_evt("x" * 170, 1), _evt("y" * 100, 2)]
    out, truncated = tools._fit_budget(page, 200)
    assert truncated and [r["id"] for r in out] == ["evt_1"]


def test_budget_does_not_mutate_input():
    page = [_evt("z" * 300)]
    tools._fit_budget(page, 100)
    assert page[0]["snippet"] == "z" * 300


@pytest.mark.parametrize("value", [[], ["everything"], "raw_record", [1], ["raw_record", None]])
def test_bad_authority_is_rejected(value):
    assert not tools._valid_authority(value)


@pytest.mark.parametrize("value", [None, ["user_confirmed"], list(tools.AUTHORITY_LEVELS)])
def test_good_authority_is_accepted(value):
    assert tools._valid_authority(value)


@pytest.mark.parametrize("value", [99, 100_001, True, 1.5, "300"])
def test_bad_max_chars_is_rejected(value):
    assert not tools._valid_max_chars(value)
