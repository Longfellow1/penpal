# Releasing Penpal

Per-version notes live next to this file (`vX.Y.Z….md`). Before tagging a release commit:

1. Dispatch `.github/workflows/upgrade-drill.yml` on that commit and wait for both modes to pass:
   `upgrade` (previous public release → this commit through `install.sh`) and `fresh`.
   A red drill blocks the release. The drill installs through the real tap formula, but the formula
   uses `pip install --no-deps` and Penpal imports some dependencies lazily, so a dependency missing
   from the formula's resources does **not** fail the drill (0.4.1 shipped without zstandard and PyYAML).
2. Tag, publish the GitHub release, then point the tap formula (Longfellow1/homebrew-penpal) at the tag:
   `url`, `sha256`, `version`, and any changed `resource` blocks. Before pushing the formula, check that
   it has a resource for every runtime dependency:
   `python3 scripts/check_formula_deps.py path/to/Formula/penpal.rb` (exit 1 lists what is missing).
3. Publishing the GitHub release also runs `publish.yml`, which checks that the tag matches `penpal.__version__`
   and `server.json`, then uploads `penpal-mcp` to PyPI through trusted publishing (no token in the repository).
   The PyPI project lists `Longfellow1/penpal` and `publish.yml` as its trusted publisher.
4. `clean-install.yml` runs on the published release and must turn green against the new formula.
