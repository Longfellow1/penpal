# H1b isolated owner/observation session: bounded slice, not freeze

Refs #274/#275, preliminary evidence #276. Base v0.6.0 exactly 672f26946f73cd9f8d5ceb2906e30612afed2dfb. New private, isolated prototype module only. No ordinary source, registry, scheduler, package interface, CLI, database schema, activation or deployment change. H1b acceptance still open.

## Mechanism

A whole-lane owner pins the bundled recipe objects and scan roster, owns cursor read and proposal persistence, and gives each slot an observation object with its own RecipeEngine and initial cursor. The reader returns semantic events and a cursor proposal, not direct persistence; the owner separately binds cursor owner ID and material locator and refuses mismatching event source/locator. The unchanged actual registry still cleans/deduplicates across the whole lane and calls the ordinary sink (canonical, evidence and FTS). Owner publishes cursor proposals using the existing non-atomic stock protocol only when the registry says the lane did not fail. It never equates a reader proposal with a durable material receipt.

Scope: isolated fixture flag, approved bundled JSONL file-offset mapping only, <=8 slots, <=16 files and <=64 KiB preflight; private fixtures are quiescent. The roster and size bound are not an FD snapshot, positive contiguous raw prefix, ongoing native file mutation proof, adversarial symlink/ABA defense, permission system, cross-process isolation, or secure update gate. Reader takes no DB handle but this is **not** an OS sandbox. Owner reports proposal state, not proof of authorization or a current material ID receipt. Registry substitution is a test harness injection only, not a recommended live concurrent registry mutation. Stock behavior remains untouched. Default runtime has no entrypoint referencing this module.

## Executed evaluation

Actual Linux noneditable v0.6.0 stock wheel SHA256 25b9d40bbb24166008062f04441d8eccd6ab292e66d644211ad29e587330af67. Candidate fixture wheel derived from those exact bytes by adding only the prototype module and updating RECORD (NOT an official full source package build or release). Observed exact candidate wheel SHA256 45c5eea643fa67749c146a04b5eb190a1077935acb6943b89938ebff91a920bb; 294/294 penpal/ files equal to actual target installation, 293 unchanged stock + 1 new module. The actual worker imports the installed module and uses stock scheduler _scan_plugin and registry.read_all, not fake canonical writes. Final source module and harness/build scripts pass repository Ruff F/E9/S110/S112. The first target-install harness false failure was a path assertion expecting site-packages; retained as harness issue, corrected and reran. No test threshold relaxed.

Five paired cases / ten paired phases / six selected logical snapshot fields (canonical selected fields, evidence, FTS postings, cursors and source IDs, schema hash, window) = **60/60 equality** after normalizing separate fixture home/native inode/mtime. Actual conflict backoff counters matched separately 10/10. These are field comparisons, not 60 independent use cases.

- Clean WorkBuddy two actual same-root history slots: raw 4→6→6. Cursor IDs 1 and 2 both distinct from material root ID 3. Same text/different native ID preserved as separate records. Owner session state shows initial observations 2/2, append 1/1, replay 0/0; no leaked prior pending state.
- Same native ID/same normalized key cross-slot positive: raw 3→5→5; shared survivor same:record-1 has dedup_count 2, unaffected controls preserved. Exact native ID is what makes this shared dedup example eligible; no universal cross-tool dedup claim.
- Actual sink failure injected for one independent event: first raw 3, both slots cursor held with persisted error and scan window absent; retry raw 4, both progress restored. This is stock committed-prefix replay, **not atomic material+cursor**.
- Actual canonical conflict: same ID but changed text in other slot; registry records material-conflict retry counter 1 in both arms, raw 3, no conflicting text in FTS, both slots cursor held and scan window absent. No overwrite.
- Disabled source: 0 raw/evidence/cursors in both arms, stock window still advances (observed stock reporting behavior, not a safety fix). Candidate session remains uncompleted with zero checkpoints because no eligible write. Do not interpret window advancement or no activity as positive completion.
- Unique candidate-only over-cap negative: 70kB synthetic input explicitly refused before registry scan; 0 canonical/evidence/FTS/source registrations/cursors and no scan window. Not a bound against concurrent mutation.

Raw synthetic outputs included with home/package location placeholders, native Pi not involved here; WorkBuddy numeric inode/mtime remain in evidence. Source and material identities preserved under current fixtures. H1a stock CLI EOF/tied SQL watermark findings are separate (#276), not fixed here.

## Re-run

Use fresh isolated Linux dirs, noneditable stock-env with public exact v0.6.0 package/dependencies. Run outside source checkout, PYTHONPATH unset for stock; build fixture wheel with scripts/bench/build_collector_h1b_fixture_wheel.py STOCK_WHEEL DEST_WHEEL penpal/sources/collector_observation.py, then uv pip install --offline --target a fresh directory named candidate-installed --no-deps DEST_WHEEL. Verify each packaged penpal/ file against target bytes. Fixture-wheel byte hash may differ from observed build timestamp; exact module and other wheel package bytes must match.

For each clean/fault/dedup/conflict/disabled, run:
- stock-env/bin/python scripts/bench/collector_h1b_multislot.py A NEW_ROOT CASE
- PYTHONPATH=ABSOLUTE_CANDIDATE_INSTALLED stock-env/bin/python scripts/bench/collector_h1b_multislot.py B NEW_ROOT CASE
- separate B cap with fresh root.
Each process initializes independent synthetic HOME before imports and uses one unthreaded lane. Existing stock package install must not be overwritten. Capture JSON stdout, stderr separately. Score bundled raw fixture with scripts/bench/score_collector_h1b.py evals/data/collector-h1b-multislot-results.json.

## Hold points

No H1b freeze: verify exact durable material receipts/current dual source IDs, cursor expected value and fault boundaries for competing receipt+checkpoint vs verified-prefix semantics, current source remap/discovery binding, stale cursor/write and positive native opened-object bounded proof, independent eval and resource guard. Global writer/lifecycle/deferred policy H1c separate; no new pack/API, no H2/H3. No Mac acceptance or performance claim. No merge or production activation from this evidence.
