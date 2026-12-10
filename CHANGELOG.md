# Changelog

What changed in each weaverstack release on PyPI. Each GitHub Release also
lists the pull requests it contains.

## 0.12.0

Changes since 0.11.1.

### Build selection and impact control

A Build still rebuilds changed objects and their readers by default. Teams can
now override that choice for one Build, on the command line or in a YAML build
selection file:

- `--rebuild NAME` (repeatable; name or pattern) drops and rebuilds matched
  objects and their readers, even when unchanged or declared `Prohibit rebuild`.
  Overriding `Prohibit rebuild` asks for confirmation (`--yes` under
  `--non-interactive` or `--json`).
- `--no-rebuild NAME` keeps an object's existing data, Delta history and
  Bookmark while updating its procedures, modules, validations, metadata and
  Registry row in place, and sets it to load. Incompatible changes (such as a
  changed kind or primary key) are refused before work starts.
- `--no-impact NAME` stops dependency impact from propagating past that object.
- `--build-selection FILE` (Python: `build_selection=...`) reads `rebuild`,
  `no_rebuild` and `no_impact` lists from a YAML file and combines them with
  CLI flags.
- Python documents now sign only their own file, with older 0.11 signatures
  upgraded in place. Editing a `lib/` helper rebuilds the installed objects
  that import it (directly or through other helpers) by impact, counted under
  `helper impacts`.

### Track changes and Cluster by

- **`Track changes: true`** on a keyed Lakehouse or Warehouse Table keeps
  replaced and removed rows as ended rows (setting `Row delete datetime` to the
  load's instant) beside current rows, in a single commit (`MERGE` on Lakehouse,
  one transaction on Warehouse). Kept Tables (`Prohibit rebuild` or
  `--no-rebuild`) can switch `Track changes` on in place without losing data;
  switching it off there is refused. A tracked Table's key is its primary key
  with `Row update datetime`, and with no `Cluster by` header it is clustered
  by `Row delete datetime`. A reload or rebuild drops the ended rows.
  `Table.dataframe(is_current=True)`, and the same argument on a Shortcut
  reader, returns only the current rows.
- **`Cluster by`** on Lakehouse and Warehouse Tables accepts up to four columns
  (including Weaver's audit columns). Build records the declaration in
  `_.KeyDictionary`, and the Table's next load applies or removes clustering
  without rebuilding the Table or impacting its readers.

### Fault tolerance and reject thresholds

- **`Reject percentage threshold`** on Tables and Folders (default `5`,
  calculated as rejected ÷ staged) refuses a load and leaves the target
  unchanged when too much of its input is rejected. Setting `0` refuses on any
  rejected row or file.
- **`Fault tolerance: continue | block | stop`** on Tables and Folders controls
  what happens to the rest of a run after a load fails or is refused. `block`
  prunes downstream loads beneath the failure (`pruned` outcome; pruned nodes
  record nothing), and Health reports pruned chains as Amber
  `load_ancestor_unestablished` naming the failed ancestor in `detail.caused_by`.
  A declaration acts in a fault-tolerant run; without `--fault-tolerant`, any
  failure stops the run.
- **`Comparison exclusions`** on Tables names columns that change detection
  ignores, so changes to those columns alone do not rewrite a row. It needs a
  primary key and cannot be combined with `Comparison columns`.

### Unified dry runs and Health details

- Every command's dry run (`build`, `load`, `test`, `initialise`, `wipe`,
  `unbind`, `mirror` and `catalogue-dashboard`) now renders in one shared frame:
  logical-to-physical targets, grouped consequences (`Drop, data lost`,
  `Drop, definition only`, `Drop, run state`, `Prune`, `Create`, `Update`,
  `Load`, `Refresh`, `Run`, `Materialise (source kept)`,
  `Borrow from the source`, `Keep`), counts, next action and
  `Nothing was changed.`. Confirmations for `wipe`, `unbind` and `mirror` use
  the same frame.
- `weaver mirror --dry-run` and `weaver.mirror(..., dry_run=True)` preview a
  Mirror without modifying Fabric.
- Health findings now include an optional `detail` object carrying recorded
  `_.Log` errors (queried on demand only for failed, errored, blocked or
  rejected statuses), validation rule counts and `caused_by` ancestors. Health
  JSON stays at `format_version` 3.

### Warehouse key reconciliation and Mirror copies

- Every Warehouse item gains `_.[Reconcile keys]` and a `_.KeyDictionary` view.
  Every generated Warehouse load procedure checks and repairs the table's
  primary key and clustering against `_.KeyDictionary` before writing, and the
  load reports any repair it made. `exec [_].[Reconcile keys] @object_name =
  'Schema.Object'` repairs a Table declared `Has load procedure: false`.
- Copying a protected borrowed Warehouse Table into a mirror restores its
  source's primary key via `_.[Reconcile keys]`.
- Copying a kept Lakehouse mirror table now performs a full copy (`SHOW CREATE
  TABLE` + `INSERT INTO ... SELECT *`) rather than `SHALLOW CLONE`, so Fabric's
  Lakehouse SQL analytics endpoint can read the copied table without absolute
  path errors.

### Catalogue Dashboard

- Performance gains the shared Workflow selector toolbar control, and hovering
  a node on Orchestration lists what it reads and what reads it.
- Each data section has a hidden size measure that sums row lengths without
  concatenating text past DAX's string limit, so oversized pages report cleanly
  instead of failing in Fabric.
- `weaver catalogue-dashboard export` reads sections that exceed DAX's text
  limit row by row from the deployed model without requiring redeployment.

### Changed

- **Automatic catalogue upgrade**: Build reshapes existing dictionary, semantic
  and lineage catalogue tables in place when a newer Weaver changes their
  columns, preserving every installation's rows.
- `weaver load --name` now runs matched objects in dependency order (crossing
  unselected items, views, shortcuts and required endpoint refreshes or OneLake
  publications) without adding unmatched loads.
- `weaver execute tsql` fetches rows in bounded batches sized by declared column
  widths and streams `--json` output batch by batch.
- Naming `--workspace` without a config file reads `workspace-config.yml` in
  the current directory when it names that same workspace; `weaver fabric
  notebook run` resolves Lakehouse and Environment from flags, then the
  notebook's binding, then workspace configuration.
- `weaver unbind` removes `Bookmark`, `LoadStatus`, `TestStatus` and `Mirror`
  rows along with an item's claims; `--prune-log` also removes `Log` and
  `LoadStatistic`.
- Build prunes unclaimed Warehouse stored procedures, defaults to four
  Warehouse lanes (up from two), fails fast via OneLake when a referenced
  Lakehouse table was never built, and counts `pruned` objects in executed
  Build install summaries.
- `--name` errors that match nothing list the closest candidates and the total
  count when more than ten objects exist, instead of printing every name.
- Build dry-run labels and pruning reflect that deleting a OneLake shortcut or
  its parent folder removes only the shortcut and does not delete target data.
- Warehouse Test procedures now check declared primary keys and compare expected
  and actual sides using ranking instead of per-column predicates, grouping and
  `EXCEPT` on passing runs, avoiding Fabric's per-column automatic statistics
  overhead; `EXCEPT` runs only when discrepancies exist and diagnostic rows are
  requested.
- `weaver test` from a desktop no longer holds Warehouse and DAX validations
  until Spark starts. It starts Spark in the background, runs and records those
  validations itself meanwhile, then sends only the Lakehouse validations, and
  DAX Tests whose Expected source is a Lakehouse, to Fabric, under one workflow
  and in one report. Catalogue, multi-catalogue and source test runs all work
  this way.

### Fixed

- Build now orders SQL Tables and Views after the physical shortcuts and `_`
  surface views their queries reference (and the catalogue table behind the
  surface), even when an explicit `Dependencies` declaration replaces
  discovery, preventing first-build races such as `Invalid object name
  '_.Bookmark'`.
- Warehouse `Table ID:` shape guards no longer inject `where 1=0` or `INTO`
  inside `WITHIN GROUP (...)` or `NEXT VALUE FOR`.
- Warehouse objects reading an uninstalled shortcut now report the missing
  shortcut instead of raising a Lakehouse Files `IdentityError`.
- Archived mutation progress drains final records when the writer and follower
  threads stop.

### Upgrading

The catalogue schema adds columns to `_.TableDictionary` and
`_.FolderDictionary` and the `Cluster by` key type to `_.KeyDictionary`. The
first Build with 0.12.0 upgrades those dictionary tables in place while keeping
all rows, upgrades 0.11 Python signatures in place, and redeploys Warehouse load
procedures, `_.[Reconcile keys]`, and Warehouse Test and Assumption procedures
without rebuilding existing Tables (redeployed validations start `Pending` until
their next Test run). Build each Warehouse item with 0.12.0 before its next
Load: a load procedure installed by an earlier version is refused until its item
is built.

Note that once load procedures redeploy and Environments are republished, the
default `Reject percentage threshold` of `5` applies to Tables and Folders that
do not declare one: loads rejecting more than 5% of staged rows or files are
refused and leave their target unchanged.

Republish each Environment that runs Weaver so Fabric runs 0.12.0:

```bash
weaver fabric environment publish <environment> --workspace <workspace>
```

## 0.11.1

Changes since 0.11.0.

### Faster Health across many catalogues

Health given many `--catalogue` values spends far less time authenticating and
discovering. Over 500 catalogues, Health completed in five to seven minutes.

- A Session reuses one token per credential and audience, renewing it as it
  expires, instead of asking the credential again for every SQL connection and
  REST client. Concurrent readers share one acquisition.
- Each catalogue's reads are sent as one T-SQL batch.
- Ancestry across the joined catalogues is computed once, not once per
  catalogue reported.
- Discovery reuses one bounded pool of workers and HTTP connections for the
  Session's lifetime.

### Fixed

- `weaver fabric environment publish` republishes into an Environment that
  already lists external libraries. Fabric exports the list two spaces under
  `- pip:`, and Weaver added its entries at a different depth, which Fabric
  refused as invalid YAML. Entries are now added at the list's own depth, and
  the versions already listed are kept.
- Mirror from a catalogue in another workspace reads its tables in parallel,
  up to the SQL pool size.
- A workspace created after a Session first listed the workspaces now resolves.
- A closed Session or discovery pool raises a Weaver error rather than a
  Python `RuntimeError`.

### Upgrading

The catalogue schema is unchanged. Republish each Environment that runs Weaver
so Fabric runs 0.11.1:

```bash
weaver fabric environment publish <environment> --workspace <workspace>
```

## 0.11.0

Changes since 0.10.0.

### Several teams' catalogues together

Each team keeps its own workspace and catalogue. `weaver health`,
`weaver load` and `weaver test` now take more than one `--catalogue` and read
them together. The catalogues are joined through the shortcuts they already
record, so nothing is configured.

```bash
weaver load Sales/Warehouse/Mart --stale --workspace Sales \
  --catalogue Central/Warehouse/Weaver --catalogue Sales/Warehouse/Weaver
```

- Health reports each catalogue in the order given, with ancestry through the
  others. A catalogue that cannot be read keeps its place with the reason, and
  an object that reads it is reported as unverified.
- Load and Test run one graph across the catalogues. Each object records in its
  own catalogue, and every record shares one workflow ID. A reader of another
  team's Warehouse table waits for that table's OneLake publication.

### Dependency cycles

Teams that read one another's data form cycles. Every graph now orders a cycle
deterministically instead of refusing it. Load runs each member once per
invocation and reports the cycle. Health does not compare load times within a
cycle, but still carries a failed or Pending member's state to the others.
Build's physical plan still requires an acyclic graph.

### Catalogue Dashboard

- `weaver catalogue-dashboard` reads one or more catalogues in any workspaces
  and deploys in the invoking workspace. Up to ten catalogues are read over
  Direct Lake on OneLake; `--ImportMode` imports them and is required for more.
- A new Workspaces page shows the network of workspaces and items, and
  Overview is now Items, grouped by workspace. The Filters pane narrows every
  page to the selected items or objects.
- `weaver catalogue-dashboard export --path <folder>` and
  `weaver.export_catalogue_dashboard()` write a deployed Dashboard's pages as
  static HTML that opens without a running capacity.

### Added

- `weaver execute` and `weaver.execute()` run ad hoc T-SQL, Spark SQL, Python
  or DAX against one item's configured target. Nothing is recorded in the
  catalogue. Spark SQL and Python need no published Environment.
- `weaver.workflow()` runs several operations in one Session, with one resolved
  configuration and one workflow ID.
- `weaver test --stale` and `weaver.test(stale=True)` run only the validations
  Health does not report as Green.
- `weaver initialise --environment Workspace/Name` uses an existing Environment
  in another workspace, so teams can share one.
- `--json` output: a Build dry run reports `actions.total`, and Load reports
  `totals` by status, as Test does.

### Changed

- A `Schema__Object` file name splits at its first `__`, so an object name may
  contain `__`. A schema name may not. Names valid in 0.10.0 keep their meaning.
- `weaver initialise` gives a project holding only Reports the default
  catalogue.
- After a Mirror, an object built locally keeps its `_.Mirror` row, marked
  deleted, as the record of what was mirrored.
- Lineage through `from shortcuts import X` for a physical shortcut reaches the
  shortcut's installed source.
- When a Build's wait for a SQL endpoint times out, the error names each table
  not yet listed and the reason Fabric gave.

### Fixed

- A Folder publishes through the load's Files mount, so a reader in the same
  load sees what it published.
- A semantic model generated over a Lakehouse shortcut to a Warehouse table
  leaves out Weaver's housekeeping columns.
- A semantic model built straight after a new shortcut refreshes the SQL
  endpoint when the source lists no columns.
- A runtime install no longer runs beside the prune of a folder above it.
- Checking installations that all name one item no longer lists the workspace.

### Upgrading

The catalogue schema is unchanged. Republish each Environment that runs Weaver
so Fabric runs 0.11.0:

```bash
weaver fabric environment publish <environment> --workspace <workspace>
```
