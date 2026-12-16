"""commit_memory conflict precheck (caller requirement R04)."""
import pytest

from penpal.mcp import auth, memory_tools
from penpal.memory.writer import _features
from penpal.store.db import close, get_conn, init_db


@pytest.fixture
def db(tmp_path):
    close()
    init_db(tmp_path / "test.sqlite")
    yield get_conn()
    close()


def item(content, project="demo", bucket="Work", **kwargs):
    base = {"type": "decision", "content": content, "bucket": bucket, **kwargs}
    return {**base, "scope": "project", "project": project} if project else {**base, "scope": "global"}


def commit(token, client, value):
    return memory_tools.commit_memory(token, [value], client=client)["items"][0]


def active(db):
    return db.execute("SELECT COUNT(*) FROM memories WHERE status = 'active'").fetchone()[0]


@pytest.fixture
def tokens(db):
    return {"a": auth.create_grant("a", buckets=["Work", "Private"], operations=("read", "write")),
            "b": auth.create_grant("b", buckets=["Work"], operations=("read", "write"))}


def test_contradiction_is_held_with_the_earlier_memory(db, tokens):
    first = commit(tokens["a"], "a", item("检索接口保持只读，写入走 commit_memory"))["id"]
    held = commit(tokens["b"], "b", item("检索接口改为支持写入"))
    assert held["status"] == "needs_confirmation" and "id" not in held
    assert held["candidates"][0]["id"] == first and held["candidates"][0]["confirmed"] is False
    assert active(db) == 1


def test_acknowledged_or_superseding_write_goes_through(db, tokens):
    first = commit(tokens["a"], "a", item("deploy window is friday evening utc"))["id"]
    assert commit(tokens["a"], "a", item("deploy window is friday morning utc"))["status"] == "needs_confirmation"
    replaced = commit(tokens["a"], "a", item("deploy window is friday morning utc", supersedes=first))
    assert replaced["id"].startswith("mem_")
    again = commit(tokens["b"], "b", item("deploy window is friday night utc", acknowledge_conflicts=True))
    assert again["id"].startswith("mem_") and active(db) == 2


def test_exact_duplicate_still_merges(db, tokens):
    first = commit(tokens["a"], "a", item("release notes live in docs releases"))["id"]
    same = commit(tokens["a"], "a", item("release notes live in docs releases"))
    assert same == {"id": first, "merged": True}


def test_unrelated_and_other_project_are_not_held(db, tokens):
    commit(tokens["a"], "a", item("检索接口保持只读，写入走 commit_memory"))
    assert commit(tokens["a"], "a", item("HUD 默认语言跟随系统设置"))["id"].startswith("mem_")
    assert commit(tokens["a"], "a", item("检索接口改为支持写入", project="other"))["id"].startswith("mem_")
    assert commit(tokens["a"], "a", item("检索接口改为支持写入", project=None))["id"].startswith("mem_")


def test_memory_the_client_cannot_see_is_never_offered(db, tokens):
    commit(tokens["a"], "a", item("检索接口保持只读 secret-marker", bucket="Private"))
    result = commit(tokens["b"], "b", item("检索接口保持只读，写入走工具"))
    assert result["id"].startswith("mem_") and "secret-marker" not in str(result)


def test_bad_acknowledge_flag_is_rejected(db, tokens):
    resp = memory_tools.commit_memory(tokens["a"], [item("x y z", acknowledge_conflicts="yes")], client="a")
    assert resp["status"] == "invalid_argument"


def test_features_mix_cjk_pairs_and_words():
    assert _features("检索接口 Read-Only") == {"检索", "索接", "接口", "read", "only"}


def test_handoff_expires_after_a_day_and_skips_the_precheck(db, tokens):
    from penpal.mcp import tools

    note = item("handoff: finish tools.py budget, then run the eval", type="active_handoff")
    first = commit(tokens["a"], "a", note)
    assert first["id"].startswith("mem_")
    nearly = commit(tokens["a"], "a", item("handoff: finish tools.py budget, then run the eval again", type="active_handoff"))
    assert nearly["id"].startswith("mem_")  # never held for confirmation
    found = tools.search_context(tokens["a"], ["tools.py"], None, None, 20, False, client="a")
    hit = next(r for r in found["results"] if r["id"] == first["id"])
    assert hit["type"] == "active_handoff" and "expires_at" in hit
    db.execute("UPDATE memories SET valid_from = '2026-01-01T00:00:00+00:00', created_at = '2026-01-01T00:00:00+00:00'")
    db.commit()
    gone = tools.search_context(tokens["a"], ["tools.py"], None, None, 20, False, client="a")
    assert gone["status"] == "no_results"
    again = commit(tokens["a"], "a", note)  # an expired duplicate is not reused
    assert again["id"] != first["id"] and again["merged"] is False


def test_handoff_does_not_change_other_memories(db, tokens):
    from penpal.memory.writer import expired

    commit(tokens["a"], "a", item("keep the search api read only"))
    db.execute("UPDATE memories SET valid_from = '2020-01-01T00:00:00+00:00'")
    assert not any(expired(r) for r in db.execute("SELECT * FROM memories"))
