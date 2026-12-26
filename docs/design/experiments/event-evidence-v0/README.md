# Event evidence V0: read-only mechanism experiment

This is a disposable research harness for [RFC #225](../../event-evidence-relationship-index-rfc.md). It is not installed with Penpal, not a registered MCP tool, and does not change production schema, capture, search or storage. All text, source identifiers, grants and relation witnesses are synthetic. The experiment uses the actual v0.5.0 public wheel and its schema 40, with a new disposable HOME on Linux. No user database is needed or permitted.

## Reproduce

From the directory containing this README, copy only the four scripts to a new temporary directory. Use a clean Python 3.12 environment with the released package. Do not reuse a real HOME or Penpal database.

```sh
python3.12 -m venv /tmp/penpal-event-research-venv
/tmp/penpal-event-research-venv/bin/pip install penpal-mcp==0.5.0
work="$(mktemp -d)"
cp reference.py sql_shadow.py run.py holdout.py "$work/"
mkdir -m 700 "$work/home"
cd "$work"
HOME="$work/home" PENPAL_ISOLATED=1 /tmp/penpal-event-research-venv/bin/python run.py
HOME="$work/home" PENPAL_ISOLATED=1 /tmp/penpal-event-research-venv/bin/python holdout.py
```

The harness uses private Python data/access functions, pinned to the released wheel (tag commit bd7487b5425ee129c54be44438cf2a3ad54c7638). It intentionally permits synthetic fixture writes only in the disposable database; the relation query is read-only (SQLite URI mode=ro, query_only). It does not run a daemon. The normal search tool handler's result array and full-evidence projection are compared before and after the experiment. The view is not exposed over MCP.

## Mechanism and product boundary

- **Ingest**: the current SemanticEvent → sink → RawEvent/evidence path provides explicit record identity, not task identity. Arbitrary metadata, visible text, user/assistant role, shared names, timestamps or file proximity must not mint a relation. A future versioned envelope must be issued at the raw parser boundary by a positive packaged capability, bound to exact source/history instance, stable native identity and revision, allowed discriminator/schema, exact witness and typed relation. The sink must verify a deduplicated existing raw row and witness match before linking; a reused/ambiguous native ID leaves the relation unknown. Claims of task membership, execution and author identity remain independent.
- **Admission**: given a synthetic authority's bounded list of declared one-hop operation-result and handoff edges, select references by evidence PK and scoped raw event PK using the current grant/source/bucket rules, then validate exact projected evidence versions for both endpoints and the witness. Only then deduplicate and cap. The SQL experiment checks the query plan for raw/evidence table scans; a 96-declaration input budget is a fixture precondition, not a scalable production index. No hidden match/count/hint is returned.
- **Publication**: this prototype uses a second snapshot and compares the view. A final production gate must validate all refs and witness, policy/grant epoch, source revisions and database generation inside a single authority-checked publication transaction, with fail-closed behavior; no final serialization race is claimed solved.
- **Future index**: two endpoint adjacency indexes per generation, bounded authorized per-anchor admission before cap, transactional invalidation of endpoint/witness deletion, rebucket, source rewrite and revisions. Keep history/observed vs effective time, raw proof and assertion truth separate; no unconditional transitive cluster or inferred task closure. Existing search remains the fallback. A persistence proposal requires separately verified real-source capability and independent task-utility evidence.
- **Source capability**: currently Claude's stored parentUuid metadata is at most a structural signal, not proof of native operation-result. Codex's retained thread/ordinal/file locator is not a native operation correlation. Pi documents id/parentId tree adjacency and toolResult.toolCallId, but the v40 recipe filters the needed tool result and does not retain stable message ID; no current operation-result capability follows. Do not broaden content capture by default. Explicit cross-source handoff requires an independently trusted protocol/binding, not shared project labels. The declarations used here are solely fixture oracles. See [Pi session format](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/session-format.md).

## Evidence and limits

On the released wheel, the original reference and SQL-scoped test-only variant each passed 30 builder-authored controls. The latter was independently reproduced against a fresh file-backed SQLite database and the installed public wheel. The independent product holdout was frozen at 32 cases before testing (not a retrieval benchmark). The first one-hop slice, tested independently on the released wheel's actual schema, authorization and redaction, and repeated on the SQL variant with file-backed database authority, yielded:

- 13/13 eligible one-hop membership/security cases: F06,F10,F12,F16,F24,F25,F26,F27,F28,F29,F30,F31,F32.
- F21 final-checkpoint membership passed; historical known-at/as-of behavior is unsupported and untested (partial).
- 3/3 privacy twins (F25,F26,F29), comparing symbolic visible responses for missing hidden rows versus present/reordered hidden rows, including 1,000 hidden raw rows and 30 denied attested edges ahead of the cap.
- 18/32 cases were not executed in this slice (F01-F05, F07-F09, F11, F13-F15, F17-F20, F22-F23: native reply frames, full multi-hop, artifact identity/revisions, temporal assertions and replay). Full product coverage is NOT 32/32; ambiguity vs unrelated, conflict verdict, actual outcome/answer sufficiency, cold handoff utility and temporal semantics remain future/unverified. F30 validates membership of conflicting receipts, not a conflict judgment. The one-hop tests deliberately keep claim/author/completeness unknown.
- No native macOS, live daemon, production-scale resource, persisted index, actual source trust, actual recall improvements or production write-path approval. The old frozen retrieval baseline and real-source benefit gate remain independent.

The portable scripts are cleaned up for review and replayed after formatting; no fixture expectation changes. Source JSON output and result text are in the review discussion. Reproduction does not require or authorize any new product capture capability.
