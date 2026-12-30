# ForgeCode repository instructions

Develop in D:/projects/forgecode on main. Preserve unrelated changes, credentials
and session data. Do not create another routine checkout.

Use FastCtx read, grep and glob with absolute paths when available; otherwise
use rg. Use apply_patch for semantic edits.

Read docs/implementation/architecture.md and docs/implementation/progress.json.
Check the active task, its dependencies and verification suites in progress.json. Audit real interfaces before changing them.
Keep the existing Python Harness and CLI; do not resume retired desktop plans.

Current priority is T03: a lightweight extensible Python Harness with verified
plugin development, reusable Agent configurations and reproducible evaluations.
Preserve T01's historical evidence and contribution boundaries. Full native OS isolation is an
unfinished extension outside this critical path; do not let an older persistent
goal automatically restart unbounded sandbox work unless the user reprioritizes.
Keep Docker out of ordinary installation/execution. Preserve permission,
usage accounting, operation timeouts and cleanup boundaries; cumulative Harness
budgets have been removed. Never relabel partial isolation as strict.

For public benchmark evaluations, follow benchmark/README.md: use official task
images directly. Do not use --prepare-only, --prepared-images or --force-build,
or build ForgeCode warmup images, unless the user explicitly requests that mode.

Before syncing, run python -I -B scripts/materialize_core.py --verify. On a
fresh checkout or lock change, use --ensure to fetch the reviewed release or
--wheel with a trusted local wheel matching core-artifact.lock. Never derive
the trusted lock from a supplied file.
Prepare development dependencies with uv sync --locked --all-extras --group dev,
npm ci --ignore-scripts, and npm run build --workspace @forgecode/contracts.
Run checks appropriate to the change. Add behavior tests for code changes;
document-only edits need reference and consistency checks, not new tests.
During development run changed behavior, failures and related modules. Once
stable, run the relevant regression once, push and check CI. Do not repeat the
full suite on Windows, WSL and CI by default; expand it for shared-core changes
or uncovered risks. Use JUnit timings to reduce duplicate setup, retaining
persistence, permissions, cancellation, contracts and data-isolation coverage.

Use scripts/impl.py quick or related --plan PATH during development. The
portable workflow selects docs, focused checks or the complete regression.
Record the actual scope and SHA. A focused pass cannot close a stage. At a
stage boundary dispatch the complete portable workflow on the same main SHA
if it has no current full run. Shared runtime, dependency, packaging, CI,
unknown and destructive changes require the full path. Retry a failed
partitioned matrix as a whole so evidence never crosses run attempts.
Distribution rehearsal remains a separate manual check.

For every independently verified checkpoint, commit the scoped changes and push
to GitHub before starting the next checkpoint. Report the commit SHA/link,
what changed, relevant validation and the actual CI state. Pending is not passed.
Audit the diff before staging; do not mix credentials, generated reports or
unrelated work. Do not force-push or fabricate a sequence of historical checks.
If pushing fails, retain the local commit and report the concrete blocker.

Keep documentation small:
- README and docs/install/terminal-quickstart.md explain installation and use.
- architecture.md explains the current design; progress.json tracks current work.
- Keep task scope, dependencies and verification suites together in progress.json.
  Use Git for change history.
- Update existing instructions when behavior changes. Do not create per-run
  acceptance reports, handoff diaries, authorization copies or summary documents.
- Generated test/audit reports belong under ignored .local/implementation or CI
  artifacts. Do not commit them. Preserve the two frozen experiment inputs
  referenced by experiments/delivery-repair.json without rewriting their bytes.

Keep implementation checks, native platform acceptance and live model experiments
distinct. Missing resources remain unverified; never substitute fake sandbox
results. Historical test counts do not establish current-source acceptance.

Do not spend model API budget or run administrator setup without explicit user
authorization. Uploading tested development versions to GitHub is authorized;
paid experiments and system setup are not.
