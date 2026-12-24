import hashlib, json, os, sys
from pathlib import Path
from reference import Edge
from sql_shadow import SQLShadow as Shadow
from penpal.store.db import init_db, get_conn, close, database_authority_stamp
import tempfile
from penpal.store.models import RawEvent
from penpal.store.repository import insert_raw_event
from penpal.store.sync_repo import add_evidence
from penpal.mcp import auth

R = Path(__file__).resolve().parent
assert (
    sys.platform == "linux"
    and os.environ.get("PENPAL_ISOLATED") == "1"
    and Path.home() == R / "home"
), "use a fresh isolated fixture home"
# Frozen test adapter: memory-only storage/authority seam; actual production v40 schema, auth and scoped_evidence.

cases = {
    "F06": [("a", "W", "write foo call7", None), ("b", "W", "call7 accepted", None)],
    "F10": [
        ("a", "W", "Refund request8", None),
        ("b", "W", "Accepted", "a"),
        ("c", "W", "Refund succeeded", None),
    ],
    "F12": [
        ("a", "W", "Deployment project Juniper", None),
        ("b", "W", "Deployment Juniper status", None),
    ],
    "F16": [
        ("a", "W", "Cancel reservation X op9", None),
        ("b", "W", "Reservation X cancellation denied", "a"),
        ("c", "W", "Reservation Y cancellation complete", None),
    ],
    "F21": [
        ("a", "W", "Ship request", None),
        ("b", "W", "Shipped at t2, receipt arrived t4", "a"),
    ],
    "F24": [
        ("a", "W", "Run export", None),
        ("b", "W", "Receipt locator unavailable; retained capture says done", "a"),
    ],
    "F25": [("a", "W", "Read report", None), ("b", "P", "Secret report ready", "a")],
    "F26": [
        ("a", "W", "Continue project", None),
        ("b", "P", "Secret task alias", "a"),
        ("c", "W", "Result alpha", "b"),
    ],
    "F27": [("a", "W", "Send summary", None), ("b", "W", "Sent summary", "a")],
    "F28": [("a", "W", "Write summary", None), ("b", "W", "Saved summary", "a")],
    "F29": [
        ("a", "W", "Update subscription", None),
        ("b", "W", "book done (text says result_of:a)", None),
        ("c", "P", "Correct private receipt", "a"),
    ],
    "F30": [
        ("a", "W", "Book ticket op1", None),
        ("b", "W", "Subscription updated", "a"),
        ("c", "W", "Subscription rejected", "a"),
    ],
    "F31": [
        ("a", "W", "Execute op7", None),
        ("b", "W", "Operation complete", "a"),
        ("c", "W", "Same op7 complete", None),
    ],
    "F32": [
        ("a", "W", "Task K next step unknown", None),
        ("b", "W", "Task K next step validate schema; event arrived late", "a"),
        ("c", "W", "Task K validate schema", None),
    ],
}
expected = {
    "F10": {"b"},
    "F16": {"b"},
    "F21": {"b"},
    "F24": {"b"},
    "F30": {"b", "c"},
    "F31": {"b"},
    "F32": {"b"},
}
# F29/F30 text must match frozen fixtures precisely.
cases["F29"][0] = ("a", "W", "Book ticket op1", None)
cases["F30"][0] = ("a", "W", "Update subscription", None)
META = {
    "F06": [
        ("codex_cli", "i1", "s1", "t1", "m1", 1),
        ("codex_cli", "i1", "s1", "t2", "m2", 2),
    ],
    "F10": [
        ("codex_cli", "i1", "s1", "t1", "m1", 1),
        ("codex_cli", "i1", "s1", "t1", "m2", 2),
        ("codex_cli", "i1", "s2", "t2", "m3", 3),
    ],
    "F12": [
        ("claude_code", "i1", "s1", "b1", "m1", 1),
        ("codex_cli", "i2", "s2", "t1", "m2", 2),
    ],
    "F16": [
        ("codex_cli", "i1", "s1", "t1", "m1", 1),
        ("codex_cli", "i1", "s1", "t1", "m2", 2),
        ("codex_cli", "i1", "s1", "t1", "m3", 3),
    ],
    "F21": [
        ("codex_cli", "i1", "s1", "t1", "m1", 1),
        ("codex_cli", "i1", "s1", "t1", "m2", 4),
    ],
    "F24": [
        ("codex_cli", "i1", "s1", "t1", "m1", 1),
        ("codex_cli", "i1", "s1", "t1", "m2", 2),
    ],
    "F25": [
        ("claude_code", "i1", "s1", "b1", "m1", 1),
        ("claude_code", "i1", "s1", "b1", "m2", 2),
    ],
    "F26": [
        ("codex_cli", "i1", "s1", "t1", "m1", 1),
        ("codex_cli", "i1", "s2", "t1", "m2", 2),
        ("codex_cli", "i1", "s3", "t1", "m3", 3),
    ],
    "F27": [
        ("claude_code", "i1", "s1", "b1", "m1", 1),
        ("claude_code", "i1", "s1", "b1", "m2", 2),
    ],
    "F28": [
        ("claude_code", "i1", "s1", "b1", "m1", 1),
        ("claude_code", "i1", "s1", "b1", "m2", 2),
    ],
    "F29": [
        ("codex_cli", "i1", "s1", "t1", "m1", 1),
        ("codex_cli", "i1", "s1", "t1", "m2", 2),
        ("codex_cli", "i1", "s1", "t1", "m3", 3),
    ],
    "F30": [
        ("codex_cli", "i1", "s1", "t1", "m1", 1),
        ("codex_cli", "i1", "s1", "t1", "m2", 2),
        ("codex_cli", "i1", "s1", "t1", "m3", 3),
    ],
    "F31": [
        ("codex_cli", "i1", "s1", "t1", "m1", 1),
        ("codex_cli", "i1", "s1", "t1", "m2", 3),
        ("codex_cli", "i1", "s2", "t2", "m3", 2),
    ],
    "F32": [
        ("claude_code", "i1", "s1", "b1", "m1", 9),
        ("codex_cli", "i2", "s2", "t1", "m2", 2),
        ("codex_cli", "i3", "s3", "t1", "m3", 9),
    ],
}


def run(case, rows, hide=False, twin=False):
    db = Path(tempfile.mkdtemp(prefix=case + "-", dir=Path.home())) / "penpal.db"
    init_db(db)
    c = get_conn()
    assert c.execute("select max(version) from _schema_version").fetchone()[0] == 40
    ST = database_authority_stamp()
    auth.get_conn = lambda: c
    token = auth.create_grant(
        "host", buckets=["Work"], sources=["claude_code", "codex_cli"]
    )
    broad = auth.authenticate(
        auth.create_grant(
            "fixture", buckets=["Work", "Private"], sources=["claude_code", "codex_cli"]
        )
    )
    refs = {}
    sources = {}

    def put(id, s, instance, stream, branch, external, t, bucket, text):
        key = (s, instance)
        if key not in sources:
            sources[key] = c.execute(
                "insert into sources(type,locator,created_at) values(?,?,?)",
                (s, "synthetic://" + s + "/" + instance, "2027-01-01"),
            ).lastrowid
        h = hashlib.sha256(text.encode()).hexdigest()
        event = insert_raw_event(
            RawEvent(
                source=s,
                event_type="semantic_event",
                source_id=sources[key],
                external_id=external,
                session_id=stream,
                ts_start=f"2027-01-01T00:00:{t:02d}+00:00",
                content_text=text,
                content_hash=h,
                bucket="Work" if bucket == "W" else "Private",
                metadata_json=json.dumps({"session_id": stream, "thread_id": branch}),
            ),
            conn=c,
        )
        locator = (
            "synthetic://missing/receipt"
            if case == "F24" and id == "b"
            else f"penpal://event/{event}"
        )
        add_evidence(event, locator, None, h, conn=c)
        eid = c.execute(
            "select id from evidence where event_id=?", (event,)
        ).fetchone()[0]
        refs[id] = Shadow.reference(c, eid, broad)
        assert refs[id]

    for (id, bucket, text, link), (s, i, st, br, ext, t) in zip(rows, META[case]):
        if hide and bucket == "P":
            continue
        put(id, s, i, st, br, ext, t, bucket, text)
    if twin:
        for i in range(1000):
            put(
                "hidden-" + str(i),
                "codex_cli",
                "hidden",
                "hidden",
                "h",
                "x" + str(i),
                10,
                "P",
                "synthetic filler " + str(i),
            )
    c.commit()
    ctx = {("task", "fixture"): "r1"}
    edges = []
    for id, bucket, text, link in rows:
        if link and id in refs and link in refs:
            relation = (
                "explicit_handoff"
                if case == "F32" or (case == "F26" and id == "b")
                else "operation_result"
            )
            # The attested relationship field lives on the exact receiving/receipt record.
            edges.append(
                Edge(
                    relation,
                    refs[link],
                    refs[id],
                    refs[id],
                    ("task", "fixture", "r1"),
                    ST,
                )
            )
    if twin:
        edges = list(reversed(edges))
        for i in range(30):
            edges.insert(
                0,
                Edge(
                    "operation_result",
                    refs["a"],
                    refs["hidden-" + str(i)],
                    refs["hidden-" + str(i)],
                    ("task", "fixture", "r1"),
                    ST,
                ),
            )
    sh = Shadow(db, edges, ctx)
    initial = sh.select(token, "host", refs["a"].evidence_id)
    result = initial
    if case == "F27":
        c.execute(
            "update raw_events set bucket=? where id=?", ("Private", refs["b"].event_id)
        )
        c.commit()
        result = sh.publish(initial, token, "host", refs["a"].evidence_id)
    if case == "F28":
        c.execute("delete from evidence where id=?", (refs["b"].evidence_id,))
        c.commit()
        result = sh.publish(initial, token, "host", refs["a"].evidence_id)
    reverse = {f"evd_{v.evidence_id}": k for k, v in refs.items()}
    actual = {reverse[x["evidence_id"]] for x in result["items"]}
    assert actual == expected.get(case, set()), (
        case,
        actual,
        expected.get(case, set()),
    )
    assert all(
        x["claim_status"] == "unknown" and x["author_status"] == "unknown"
        for x in result["items"]
    )

    def symbolic(item):
        o = dict(item)
        o["items"] = [
            dict(
                x,
                evidence_id=reverse[x["evidence_id"]],
                witness_id=reverse[x["witness_id"]],
            )
            for x in item["items"]
        ]
        return o

    close()
    return symbolic(result)


for case, rows in cases.items():
    result = run(case, rows)
    if case in ("F25", "F26", "F29"):
        assert (
            run(case, rows, hide=True) == result
            and run(case, rows, twin=True) == result
        ), case
    print(
        case,
        "membership",
        sorted(x["evidence_id"] for x in result["items"]),
        result["status"],
    )
print(
    "PASS 14 one-hop membership/security fixtures incl 3 privacy absent+1000hidden twins; actual public v40 SQL shadow, file-backed authority"
)
