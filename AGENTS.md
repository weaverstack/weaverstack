# Weaverstack Agent Guide

Guidance for coding agents working on `weaverstack` itself.

## Repository role

`weaverstack` is a data-engineering runtime for Microsoft Fabric built around a
central catalogue. The Weaver catalogue is Weaver's operational metadata, held
under the `_` schema of a configured Fabric Warehouse. That Warehouse may be
Weaver's own, or one already holding a user's schemas; Weaver owns `_` in it and
nothing else. Destination Lakehouses and Warehouses hold materialised output
only.

- Distribution: `weaverstack` · Import: `weaver`
- Product behaviour authority: [docs.weaverstack.dev](https://docs.weaverstack.dev)
- Implementation authority: this repository's source and tests (keep them aligned
  when moving code between layers).

## The shape

```text
Workspace       one Fabric workspace configuration

Session         ConsoleSession   desktop → Fabric (Livy, OneLake HTTPS, TDS, REST)
                NotebookSession  already in Fabric (native Spark, notebookutils, TDS)
                TestSession      records the same contract (models no Spark/Delta/catalogue)

initialise      resolve request → read workspace items → create missing items
                → write project → optionally publish Environment
build           resolve request → create missing Power BI items → read BuildState
                → Builder → MutationExecutor
load / test     resolve request → read RunState → Runner
health          resolve request → read Catalogue → HealthReport
wipe / unbind   resolve request → plan → MutationExecutor / claim deletion
mirror          resolve request → check_mirror → mirror_mutation_plan → MutationExecutor
execute         resolve target → ad hoc T-SQL (streaming) / Spark SQL / Python / DAX
doctor          authenticate → list workspaces → discover items → probe OneLake, TDS, Spark

Fabric          Resolver, REST, OneLake, Livy, TDS
```

There is one workspace type, one build, one place a workspace is resolved, one
conversion into the physical target vocabulary, one graph implementation
(`weaver.graph.Graph`), and one installed graph (`Catalogue.dag()`). Anything
more complicated needs a concrete reason.

### Host, storage, config and credentials

- **The Session owns the host boundary.** `use_or_create_session` in
  `weaver.sessions.host` picks desktop vs notebook once per workspace. Above
  that, operations call `Session` and never test which host they are on.
- **Two positions, both first-class.** Users work from a Fabric notebook
  (`pip install weaverstack`) or from a desktop reaching into Fabric. Because
  the catalogue is a Warehouse, Warehouse-only and semantic-only workflows must
  perform zero Livy submissions.
- **Storage stays split.** Inside Fabric, `store_for` returns `FabricStore` over
  `notebookutils.fs` (never falls back to DFS). Cross-boundary desktop callers
  explicitly construct `OneLakeDfsClient`. Build reads its repository through
  `FilesystemStore` over an unconditional temporary snapshot (`_temp_copy`).
  List/compare Lakehouse Folder files through `Lakehouse.files_store()`, never
  the Files mount (which caches stale listings); copy/move/delete published
  destination files through the run's mount (which caches negative lookups).
- **Credentials belong to the caller.** Core accepts an injected credential and
  imposes no chain. The CLI installs `desktop_credential()` process-wide via
  `weaver.fabric.auth.use_credential` (Azure CLI then cached browser sign-in via
  `~/.weaver/authentication-record.json`; never asks for an unencrypted cache).
- **Workspace configuration resolution.** `weaver.config.resolve_workspace`
  reads `workspace-config.yml` in the current directory as a last resort when no
  workspace is named, and also reads it when it names the same workspace as the
  command so its targets and Environment still apply. A file naming another
  workspace is not read.
- **Fabric item creation does not overlap.** `initialise` creates the catalogue
  Warehouse, Environment, Lakehouses and Warehouses. Build creates missing
  selected SemanticModel and Report targets in `weaver.fabric.powerbi_items`
  before reading build state (never in bundle-only mode, which refuses missing
  targets). Missing Lakehouse or Warehouse targets fail Build preflight.
- **Workflow context.** `weaver.workflow()` holds a resolved `Workspace`, a
  borrowed or owned `Session` and one workflow ID shared across composed
  operations.
- **Interaction policy.** `--non-interactive` is the only spelling;
  `weaver_cli.interaction` is the sole place terminal input/confirmations are
  read; `--yes` grants authorisation and nothing else.

## Architecture invariants

Enforced by `tests/test_core_boundary.py` and the `test_*_invariant.py` suite:

- **Core never imports `weaver_cli`.** Dependency goes strictly CLI → core. The
  CLI parses arguments and prints; it owns no semantics.
- **Core is importable without PySpark or Fabric credentials.** PySpark,
  `azure-identity` and `mssql-python` remain lazy imports inside execution
  modules.
- **One error hierarchy.** Every exception derives from `weaver.errors.WeaverError`.
- **Static discovery.** Parsing never imports object modules (sole exception:
  `PowerBI/annotations/*.py`, loaded per repository only).
- **Objects never mutate targets.** `read()` proposes; Weaver owns mutation,
  CRUD accounting, staging and logging.
- **Runtime artefacts are known by role.** Planning reads `object_role` from
  `_.Registry` (or repository claims before install), never inferring loadability
  from a file or stored procedure. Validations declare; they do not materialise.
- **Every target is named, not inherited.** Generated Lakehouse SQL uses
  four-part `workspace.lakehouse.schema.object`. The sole exception is
  `weaver.lakehouse.default_lakehouse`, which resolves a notebook's attached
  Lakehouse into an explicit `Lakehouse` value at construction.
- **Typed level-three identity.** An item is uniquely identified by
  `(workspace, type, name)`. Resolution is always typed; destructive operations
  never rely on bare-name inference.
- **Names locate; GUIDs identify.** `_.Installation` records workspace and
  target item GUIDs beside their names. Each operation verifies only the
  installations it depends on (`verify_installation`).
- **Cycles are tolerated everywhere except physical mutations.**
  `weaver.graph.Graph` orders cycles deterministically; Load/Run dispatch over
  `acyclic()`, Health reports cycles and propagates failed/Pending state without
  comparing intra-cycle load times, and only `MutationPlan` calls
  `require_acyclic()`.
- **Central catalogue is authoritative.** No target-local catalogue, runtime or
  logging authority. Certification is per object: rebuild decertifies selected
  objects and descendants before work, and recertifies only after success.
- **Who records is the interface.** Lower execution primitives (`_load()`,
  `read()`, `_.[Load X.Y]`, `_.[Test X.Y]`) never write catalogue state. Runs
  record centrally; standalone wrappers (`load()`, `run()`, `_.Load`, `_.Test`)
  record synchronously.
- **Shared dry-run frame.** Every dry-run command renders its plan through
  `weaver.dry_run.render_plan` and exposes the same text from its result's
  `summary()` / `__str__()` (guarded on `dry_run=True`), while `--json` preserves
  the command's full mapping.
- **Retire superseded abstractions in the same refactor.** Do not leave obsolete
  parallel paths standing underneath their replacements.

## Testing, neutrality and prose

- **Three questions for every feature:** (1) Can its decisions be tested without
  a tenant against `TestSession`? (2) Does it work desktop → Fabric? (3) Does it
  work in-Fabric? Call the real function in every test; never reproduce what the
  function would have done or mock Spark/Delta/catalogue semantics.
- **Test declarations.** Every test function uses `@weaver_test(...)` with one
  scope (`core`, `remote`, `hosted`, `integration`) and exact external resources
  (`tds`, `livy`, `onelake`, `rest`). Never write managed pytest markers by hand.
- **One remote transition, one evidence payload.** Gather assertions about a
  Fabric state transition into a single `env.observe(...)` submission
  (`tests/support/observation.py`) rather than making one Livy call per question.
- **Fixed Fabric test items.** Never create or delete Fabric items in tests;
  `tests/fabric/provision_estate.py` stands up reusable items by hand, and
  isolation comes from emptying items.
- **Environment neutrality.** No tenant/product/workspace/item defaults, private
  hostnames or local platform paths in code, docs or fixtures. Use neutral item
  names (`Sales`, `Inventory`, `Reporting`). Weaver is agnostic on data
  architecture tiers.
- **Prose and terminology.** Read [PROSE.md](PROSE.md) before changing
  user-facing text, documentation, docstrings or comments. Keep established
  terms (`project folder` for the user's directory, `source` for a build input,
  `repository` for `WeaverRepository`, `Git repository` for Git).

## Development and release

```bash
python3.11 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest                                  # fast core suite (no JVM/tenant)
.venv/bin/python -m pytest -m "fabric and not full_integration"  # routine Fabric suite
.venv/bin/python -m pytest -m fabric --runslow              # release Fabric suite
```

- `VERSION` holds the single authored release line (currently `0.11.1`);
  `python tools/release.py` tags `v<VERSION>` and pushes (GitHub Actions builds
  and publishes). Keep base dependencies in `pyproject.toml` minimal.
- Use `gh` for branch/PR work (`gh auth status` first). Republish the Fabric
  Environment (`weaver fabric environment publish <env> --workspace <ws>`) when
  testing changes against the published wheel (`WEAVER_PYTEST_INJECT_WEAVER=0`).

## Subsystem guides (read on demand)

Consult the matching guide before making non-trivial changes in that subsystem:

| Guide | Covers |
|---|---|
| [architecture/mutation-and-build.md](architecture/mutation-and-build.md) | Format-5 `MutationPlan`, edges, carrier staging, `MutationExecutor`, Delta protocol minima, Build dry-run preview & pruning |
| [architecture/load-test-and-runner.md](architecture/load-test-and-runner.md) | `Runner` scheduling & lanes, barriers, `Reject percentage threshold`, `Comparison exclusions`, `Fault tolerance`, joined runs, `execute` streaming, Source Tests |
| [architecture/catalogue-and-health.md](architecture/catalogue-and-health.md) | `_` catalogue schema, logical vs physical `_.Log` keys, `Catalogue.dag()`, lineage keys, joined Health, `health_detail` & `_.Log` evidence |
| [architecture/wipe-unbind-mirror.md](architecture/wipe-unbind-mirror.md) | Wipe dispositions, semantic wipe (`--preserve-data-source`), unbind + runtime/history cleanup, mirror fork, cross-workspace copy & materialisation |
| [architecture/semantic-models.md](architecture/semantic-models.md) | PBIP/TMDL discovery, `Weaver.BaseSemanticModels` composition, source-span merging, org policy, annotations, readback, Reports, DAX Tests |
| [architecture/catalogue-dashboard.md](architecture/catalogue-dashboard.md) | Direct Lake vs Import mode, `Scope` filtering, `CATALOGUES` macro, delimited DAX payloads, renderer JS bundling & Node tests |
