# Catalogue, Lineage and Health Architecture

Design contract for `weaver.catalogue`, `weaver.installed`, `weaver.catalogues` and `weaver.health`.

## Catalogue schema and keys

The Weaver catalogue lives under schema `_` in a Fabric Warehouse. Tables are
declared in `src/weaver/catalogue/tables.py` (`CatalogueTable` for projected
metadata and `RuntimeTable` for current-state, history and borrowed state).

- **Logical item identity vs physical `_.Log` identity:**
  - Projected tables (`_.Registry`, dictionaries, `_.Dependency`,
    `_.Shortcut`, `_.LineageNode`, `_.LineageEdge`, `_.SemanticModel*`),
    current-state tables (`_.Bookmark`, `_.LoadStatus`, `_.TestStatus`),
    `_.LoadStatistic` and `_.Mirror` are keyed by **logical**
    `(Item type, Item name, ...)`.
  - `_.Log` records **physical** `(Target type, Target name, Schema name,
    Object name, Workflow ID)` (it also records non-item steps such as endpoint
    refreshes and publication waits).
  - `_.Installation` is the bridge between them: `(Item type, Item name)` is its
    primary key and `(Item type, Target name)` uniquely maps the physical
    target.
- **In-place schema evolution:** Nullable columns introduced in newer releases
  are registered in `state.INTRODUCED_COLUMNS` and added idempotently via
  `ALTER TABLE ... ADD ... NULL` during Build (`render_catalogue_upgrade`).

## Installed graph and lineage projection

- `Catalogue.dag()` derives the installed managed graph from catalogue rows
  already in memory and is the single place persisted `dependency_reference`
  values are interpreted. Load planning, validation planning and Health all read
  it.
- Build publishes advisory lineage per item as `_.LineageNode` and
  `_.LineageEdge` through `weaver.installed.item_dag`, reading only that
  item's rows and assuming referenced upstreams in other items so one item's
  rows never depend on another item's state. Lineage projection never blocks
  Build, Wipe or Mirror.
- `lineage_rows.node_key` hashes the owning item's workspace GUID with the node
  ID (or the node ID alone if no workspace is known). Each edge endpoint uses
  its own item's workspace GUID.
- Mirror re-keys forked lineage to the destination's installations in its final
  transaction (`fork.lineage_key_statements`) and marks borrowed rows from
  `_.Mirror` (`borrow.lineage_statement`).
- When Build materialises a previously mirrored object locally, its `_.Mirror`
  row stays marked deleted as the record of the source catalogue mirrored;
  catalogue reads and lineage marking consume only live rows.
- Lineage signatures exclude node keys and mirror flags so Mirror's in-place
  rewrites keep signatures valid.

## Joined catalogues and Health assessment

- Teams keep separate workspaces and catalogues; Build stays within one
  catalogue.
- Passing multiple `catalogue` arguments (`Workspace/Warehouse/Name`) joins them
  without any declared join config. `weaver.catalogues.join` matches physical
  `_.Shortcut` rows to the catalogue whose `_.Installation` binds that
  workspace's item, deriving producer identities (`stored_identity`) into a
  `CatalogueSet` with catalogue-qualified node IDs.
- Health assesses each catalogue with cross-catalogue ancestry (`Across`) and
  reports them in the order given. Unreadable catalogues retain their position
  with their error, and objects reading them are reported as unverified.
- `health.assess_joined` is pure; Health only reads and makes no writes and no
  Power BI calls to discover bindings.

## Health findings, ancestry and `_.Log` evidence

- Because pruned nodes write nothing to `_.LoadStatus` or `_.Log`, Health reads
  pruned and stale chains from graph ancestry: an object whose latest
  `_.LoadStatus` is an older success while an ancestor's latest is `Failed`,
  `Error` or (from older runs) `Blocked` is Amber `load_ancestor_unestablished`,
  with `detail.caused_by` naming that ancestor. A passing validation over such a
  chain leaves the chain Amber.
- A Health finding's `detail` carries evidence already in the catalogue:
  - the matching `_.Log` row for an unsettled `_.LoadStatus` or `_.TestStatus`,
  - a validation's `TestDictionary` rule and recorded counts,
  - upstream causal ancestors (`caused_by`).
- `weaver.health_detail` keeps recorded error text verbatim and caps individual
  texts and total detail JSON size so long stack traces cannot swamp a report.
  Health never writes diagnostics back to the catalogue.
