# CI execution policy

- Draft PR commits run Linux tests, import contracts, Ruff, core isolation and package checks. Native macOS checks are deferred: a skipped job is **not** evidence of a native pass.
- Mark a PR ready for review to run the full native test suite, minimum Python import, fresh/upgrade drills, and all portable checks. Merge or release only after the applicable checks actually execute successfully for that candidate; never count a skipped or runner-cancelled job as passed.
- Superseded PR runs may be cancelled; main, manual and release runs are not grouped with PR runs. A runner cancellation with no acquired runner or steps is an execution/infrastructure blocker, not a test failure. Retry selectively rather than flooding the queue.
- Import contracts retain their external-package graph and forbidden native imports. The static graph is built from Penpal source on Linux; native tests still check the real macOS runtime. Publication and clean-install workflows remain unchanged.
