import os, sys, json, hashlib, sqlite3
from pathlib import Path
from dataclasses import replace
from penpal.store.db import init_db, get_conn, close, database_authority_stamp
from penpal.store.models import RawEvent
from penpal.store.repository import insert_raw_event
from penpal.store.sync_repo import add_evidence
from penpal.mcp import auth, tools
from sql_shadow import SQLShadow as Shadow
from reference import Edge

R = Path(__file__).resolve().parent
assert (
    sys.platform == "linux"
    and os.environ["PENPAL_ISOLATED"] == "1"
    and Path.home() == R / "home"
)
DB = R / "home" / ".penpal" / "penpal.db"
DB.parent.mkdir(parents=True, exist_ok=True)
assert not DB.exists(), "use a fresh isolated fixture home"
init_db(DB)
c = get_conn()
assert c.execute("select max(version) from _schema_version").fetchone()[0] == 40
source_ids = {}
for source in ("claude_code", "codex_cli", "git_log"):
    source_ids[source] = c.execute(
        "insert into sources(type,locator,created_at) values(?,?,?)",
        (source, "synthetic://" + source, "2027-01-01"),
    ).lastrowid
c.commit()
client = "shadow-synthetic"
token = auth.create_grant(
    client, buckets=["Work"], sources=list(source_ids), operations=["read"]
)
full = auth.create_grant(
    "shadow-fixture-authority",
    buckets=["Work", "Private"],
    sources=list(source_ids),
    operations=["read"],
)
broad = auth.authenticate(full)
seq = 0


def make(source, text, bucket="Work", extra=None):
    global seq
    seq += 1
    h = hashlib.sha256(text.encode()).hexdigest()
    eid = insert_raw_event(
        RawEvent(
            source=source,
            event_type="semantic_event",
            source_id=source_ids[source],
            external_id=f"opaque-{seq}",
            session_id="synthetic-session",
            ts_start=f"2027-01-01T00:{seq // 60:02d}:{seq % 60:02d}+00:00",
            content_text=text,
            content_hash=h,
            bucket=bucket,
            metadata_json=extra,
        ),
        conn=c,
    )
    add_evidence(eid, f"penpal://event/{eid}", None, h, conn=c)
    ref = Shadow.reference(
        c,
        c.execute("select id from evidence where event_id=?", (eid,)).fetchone()[0],
        broad,
    )
    assert ref
    return ref


# Two distinct chains; separate source instance and witnesses, same contract.
a = make("claude_code", "quartzoperation request")
b = make("codex_cli", "opaque result receipt")
w1 = make("git_log", "explicit synthetic operation reference")
d = make("git_log", "artifact handoff destination")
w2 = make("codex_cli", "explicit synthetic artifact handoff")
x = make("codex_cli", "mapleoperation request")
y = make("git_log", "different result receipt")
w3 = make("claude_code", "explicit synthetic second operation")
z = make("claude_code", "second handoff destination")
w4 = make("git_log", "explicit synthetic second handoff")
other = make("claude_code", "unrelated same display name", extra='{"edge":"fake"}')
hidden = make("codex_cli", "quartzoperation hidden sentinel", "Private")
hiddenw = make("git_log", "private witness sentinel", "Private")
contexts = {
    ("task-contract", "opaquetask1"): "rev1",
    ("artifact-contract", "opaqueartifact1"): "rev1",
    ("task-contract", "opaquetask2"): "rev1",
    ("artifact-contract", "opaqueartifact2"): "rev1",
}
ctx = list((*k, v) for k, v in contexts.items())
stamp = database_authority_stamp()
edge = lambda rel, l, r, w, i: Edge(rel, l, r, w, ctx[i], stamp)
e1 = edge("operation_result", a, b, w1, 0)
e2 = edge("explicit_handoff", b, d, w2, 1)
e3 = edge("operation_result", x, y, w3, 2)
e4 = edge("explicit_handoff", y, z, w4, 3)
eh = edge("operation_result", a, hidden, w1, 0)
ew = edge("operation_result", a, other, hiddenw, 0)
E = [e1, e2, e3, e4]
S = lambda edges=E: Shadow(DB, edges, contexts)
s = S()
q = lambda ref, shadow=s: shadow.select(token, client, ref.evidence_id)
ids = lambda p: {i["evidence_id"] for i in p["items"]}
label = lambda r: f"evd_{r.evidence_id}"
checks = {}
check = lambda name, val: checks.update({name: bool(val)})
# Public existing search and evidence paths, independently of shadow, no daemon.
before = tools.search_context(token, ["quartzoperation"], client=client)
assert before["status"] == "ok"
assert label(a) in {r["evidence_id"] for r in before["results"]}
assert "hidden sentinel" not in json.dumps(before)
readback = tools.get_evidence(token, label(a), full=True, client=client)
check(
    "public_projection_parity",
    readback["evidence"]["projection_sha256"] == a.projection,
)
check("first_operation", ids(q(a)) == {label(b)})
check("first_handoff", ids(q(b)) == {label(a), label(d)})
check("second_operation", ids(q(x)) == {label(y)})
check("second_handoff", ids(q(y)) == {label(x), label(z)})
check("no_two_hop", label(d) not in ids(q(a)))
check(
    "no_author_claim_or_completeness",
    q(a)["completeness"] == "unknown"
    and q(a)["items"][0]["claim_status"] == "unknown"
    and q(a)["items"][0]["author_status"] == "unknown",
)
check("no_untrusted_metadata_edge", not ids(q(other)))
check(
    "hidden_anchor_indistinguishable_missing",
    q(hidden) == s.select(token, client, 999999),
)
p = q(a)
check("hidden_endpoint_noninterference", q(a, S(E + [eh])) == p)
check("hidden_witness_noninterference", q(a, S(E + [ew])) == p)
check("duplicates_idempotent", q(a, S(E + [e1])) == p)
more = [
    edge(
        "operation_result",
        a,
        make("codex_cli", f"private filler {i}", "Private"),
        w1,
        0,
    )
    for i in range(40)
]
check("hidden_insertion_before_cap", q(a, S(more + E)) == p)


# Mutation fixtures only, shadow stays read-only. Restore each mutation for adjacent controls.
def mutate(sql, params, undo, uparams, name, expected=None):
    c.execute(sql, params)
    c.commit()
    current = q(a)
    check(name, not ids(current) if expected is None else current == expected)
    c.execute(undo, uparams)
    c.commit()


mutate(
    "update raw_events set bucket=? where id=?",
    ("Private", b.event_id),
    "update raw_events set bucket=? where id=?",
    ("Work", b.event_id),
    "rebucket_endpoint",
)
mutate(
    "update raw_events set bucket=? where id=?",
    ("Private", w1.event_id),
    "update raw_events set bucket=? where id=?",
    ("Work", w1.event_id),
    "rebucket_witness",
)
mutate(
    "update raw_events set source_id=? where id=?",
    (source_ids["git_log"], b.event_id),
    "update raw_events set source_id=? where id=?",
    (b.source_id, b.event_id),
    "source_instance_changed",
)
mutate(
    "update evidence set content_hash=? where id=?",
    ("newhash", b.evidence_id),
    "update evidence set content_hash=? where id=?",
    (b.evidence_hash, b.evidence_id),
    "evidence_hash_changed",
)
oldtext = c.execute(
    "select content_text from raw_events where id=?", (b.event_id,)
).fetchone()[0]
mutate(
    "update raw_events set content_text=? where id=?",
    ("new revision", b.event_id),
    "update raw_events set content_text=? where id=?",
    (oldtext, b.event_id),
    "visible_projection_changed",
)
contexts[ctx[0][:2]] = "rev2"
check("context_authority_revision_changed", not ids(q(a)))
contexts[ctx[0][:2]] = "rev1"
# Declared edge references late unavailable evidence. Add the exact row on arrival via restoration of fixture records.
old = c.execute("select * from evidence where id=?", (b.evidence_id,)).fetchone()
seqcols = list(old.keys())
c.execute("delete from evidence where id=?", (b.evidence_id,))
c.commit()
check("deleted_or_late_missing_endpoint", not ids(q(a)))
c.execute(
    "insert into evidence("
    + ",".join(seqcols)
    + ") values("
    + ",".join("?" for _ in seqcols)
    + ")",
    tuple(old),
)
c.commit()
check("late_arrival_exact_receipt", q(a) == p)
oldw = c.execute("select * from evidence where id=?", (w1.evidence_id,)).fetchone()
c.execute("delete from evidence where id=?", (w1.evidence_id,))
c.commit()
check("delete_witness_invalidates", not ids(q(a)))
c.execute(
    "insert into evidence("
    + ",".join(oldw.keys())
    + ") values("
    + ",".join("?" for _ in oldw.keys())
    + ")",
    tuple(oldw),
)
c.commit()
c.execute("update raw_events set bucket=? where id=?", ("Private", b.event_id))
c.commit()
check(
    "publish_race_fails_closed",
    s.publish(p, token, client, a.evidence_id)["status"] == "not_found",
)
c.execute("update raw_events set bucket=? where id=?", ("Work", b.event_id))
c.commit()
check(
    "invalid_token_denied",
    s.select("bad", client, a.evidence_id)["status"] == "not_found",
)
check(
    "client_mismatch_denied",
    s.select(token, "wrong-client", a.evidence_id)["status"] == "not_found",
)
# Existing public result list unchanged despite read-only shadow executions.
after = tools.search_context(token, ["quartzoperation"], client=client)
check("public_search_unchanged", before["results"] == after["results"])
check(
    "no_relation_tables",
    not any(
        "episode" in r[0] or "relation" in r[0]
        for r in c.execute("select name from sqlite_master where type='table'")
    ),
)
# Actual SQLite backup to distinct authority, old generation invalid; replay explicitly re-attested.
restore = R / "home" / ".penpal" / "restored.db"
target = sqlite3.connect(restore)
c.backup(target)
target.close()
auth.revoke_token(token)
check(
    "revoked_grant_publish_denied",
    s.publish(p, token, client, a.evidence_id)["status"] == "not_found",
)
close()
init_db(restore)
new = database_authority_stamp()
restored = Shadow(restore, E, contexts)
check(
    "restore_old_generation_rejected",
    not ids(restored.select(token, client, a.evidence_id)),
)
replayed = [replace(e, generation=new) for e in E]
check(
    "restore_verified_fixture_replay",
    ids(Shadow(restore, replayed, contexts).select(token, client, a.evidence_id))
    == {label(b)},
)
close()
print(
    json.dumps(
        {"passed": sum(checks.values()), "total": len(checks), "checks": checks},
        indent=2,
    )
)
assert all(checks.values()), checks
