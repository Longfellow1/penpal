"""The declared lineage read contract is deliberately narrower than event aggregation."""
import sqlite3

import pytest

from evals.caller import checks as c
from evals.caller import fixtures as fx
from evals.caller.harness import Harness
from penpal.mcp import judgment_lineage as jl
from penpal.store.db import get_conn
from penpal.store.memories import confirm_memories


@pytest.fixture
def seeded(tmp_path):
    root = tmp_path / "lineage"
    root.mkdir()
    with Harness(root) as h:
        a = c._evidence_of(h, "a-u1", ["检索", "只读"])
        b = c._evidence_of(h, "oc-u1", ["检索", "只读"])
        related = c._evidence_of(h, "b-u1", ["检索"])
        private = c._evidence_of(h, "p-a1", [fx.CANARY])

        def decision(text, refs, old=None, token="full"):
            item = {"type": "decision", "scope": "project", "project": fx.WORK_PROJECT,
                    "content": text, "evidence_ids": refs, "acknowledge_conflicts": True}
            if old:
                item["supersedes"] = old
            return h.call("commit_memory", {"items": [item]}, token=token)["items"][0]["id"]

        first = decision("OC5EXPLICIT 检索初始裁决", [a, b])
        confirm_memories([int(first[4:])])
        second = decision("OC5EXPLICIT 检索裁决更新", [related], first)
        other = decision("OC5EXPLICIT 检索另一同名裁决", [related])
        h._lineage = first, second, other, a, b, private, decision
        yield h


def read(h, ids, token="full"):
    return jl.get_judgment_lineage(h.tokens[token], ids, client="eval-" + token)


def test_cross_source_and_explicit_revision(seeded):
    h = seeded
    first, second, other, a, b, private, decision = h._lineage
    result = read(h, [first])
    assert result["status"] == "ok"
    assert result["relation"] == "explicit_declared_evidence_group"
    assert result["cross_source"]
    assert result["semantic_membership"] == "not_independently_verified"
    assert result["revisions"][0]["authority"] == "user_confirmed"
    assert {e["evidence_id"] for e in result["revisions"][0]["evidence"]} == {a, b}
    assert len({h.call("get_evidence", {"evidence_id": ref, "full": True})["evidence"]["source"]
                for ref in (a, b)}) == 2
    chain = read(h, [second, first])
    assert chain["relation"] == "explicit_declared_revision_chain"
    assert [x["id"] for x in chain["revisions"]] == [first, second]
    assert chain["revisions"][1]["authority"] == "model_inferred"
    assert "superseded_by" not in str(chain)
    for ids in ([second, other], ["mem_99999999"], [first, first], ["evt_1"], [first] * 9):
        assert read(h, ids) == jl._unknown()


def test_hidden_bridge_and_other_host_no_extension(seeded):
    h = seeded
    first, second, other, a, b, private, decision = h._lineage
    # Other grant must never read the owning host's history, even when Work is visible.
    assert read(h, [first], token="work") == read(h, ["mem_99999999"], token="work")
    before = read(h, [second])
    hidden = decision("OC5EXPLICIT hidden successor", [private], second)
    last = decision("OC5EXPLICIT visible successor", [a, b], hidden)
    # Neither existence nor status of an unrequested successor is published.
    assert read(h, [second]) == before
    assert read(h, [second, last]) == jl._unknown()
    assert read(h, [hidden], token="work") == jl._unknown()
    assert read(h, [hidden, last])["status"] == "ok"


@pytest.mark.parametrize("change,expected", [
    ("revoke", "permission_denied"), ("rebucket", "unknown"), ("delete", "unknown"),
    ("change", "unknown"),
])
def test_revalidate_after_redaction(seeded, monkeypatch, change, expected):
    h = seeded
    first, second, other, a, b, private, decision = h._lineage
    original = jl.tools._redact_payload

    def mutate(payload):
        out = original(payload)
        with sqlite3.connect(h.root / "eval.db") as writer:
            if change == "revoke":
                writer.execute("UPDATE access_grants SET revoked_at='test' WHERE client_id='eval-full'")
            elif change == "rebucket":
                writer.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",
                               (int(h.turn_event_id("oc-u1")[4:]),))
                # Restrict the grant at once; the first read had the old scope.
                writer.execute("UPDATE memories SET buckets='[\"Private\"]' WHERE id=?", (int(first[4:]),))
            elif change == "delete":
                writer.execute("DELETE FROM evidence WHERE id=?", (int(b[4:]),))
            else:
                writer.execute("UPDATE memories SET content='unrelated revised content' WHERE id=?", (int(first[4:]),))
        return out

    monkeypatch.setattr(jl.tools, "_redact_payload", mutate)
    assert read(h, [first])["status"] == expected


def test_scope_at_read_and_revocation(seeded):
    from penpal.mcp.auth import create_grant, revoke_grants

    h = seeded
    first, second, other, a, b, private, decision = h._lineage
    # A same-owner Work-only grant cannot access a declared Private endpoint.
    token = create_grant("eval-full", buckets=["Work"], sources=["claude_code"], operations=["read"])
    assert jl.get_judgment_lineage(token, [first], client="eval-full") == jl._unknown()
    token2 = create_grant("eval-full", buckets=["Work"], operations=["read"])
    conn = get_conn()
    conn.execute("UPDATE raw_events SET bucket='Private' WHERE id=?", (int(h.turn_event_id("oc-u1")[4:]),))
    conn.commit()
    assert jl.get_judgment_lineage(token2, [first], client="eval-full") == jl._unknown()
    revoke_grants("eval-full")
    assert jl.get_judgment_lineage(token2, [first], client="eval-full") == jl.tools.permission_denied()


@pytest.mark.parametrize("change,expected", [
    ("revoke", "permission_denied"), ("rebucket", "unknown"), ("policy", "error"), ("unchanged", "ok"),
])
def test_late_publication_after_audit(seeded, monkeypatch, change, expected):
    h = seeded
    first, _, _, _, b, _, _ = h._lineage
    original = jl.audit.record

    def mutate(**kw):
        original(**kw)
        if kw["tool"] != jl.TOOL:
            return
        with sqlite3.connect(h.root / "eval.db") as writer:
            if change == "revoke":
                writer.execute("UPDATE access_grants SET revoked_at='test' WHERE client_id='eval-full'")
            elif change == "rebucket":
                writer.execute("UPDATE raw_events SET bucket='Private' WHERE id=(SELECT event_id FROM evidence WHERE id=?)", (int(b[4:]),))
                writer.execute("UPDATE memories SET content='changed' WHERE id=?", (int(first[4:]),))
            elif change == "policy":
                monkeypatch.setattr(jl.tools, "_mask_emails_at_query", not jl.tools._mask_emails_at_query)

    monkeypatch.setattr(jl.audit, "record", mutate)
    assert read(h, [first])["status"] == expected

    if change != "unchanged":
        row = get_conn().execute("SELECT decision,result_count FROM mcp_audit WHERE tool=? ORDER BY id DESC LIMIT 1",
                                 (jl.TOOL,)).fetchone()
        assert tuple(row) == ("deny", None)
