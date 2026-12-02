# Catalogue Dashboard Architecture

Design contract for `weaver.operations.catalogue_dashboard`, `weaver.dashboard_model` and `src/weaver/fragments/dashboard/`.

## Lifecycle isolation

- The Catalogue Dashboard observes catalogues and is no part of their lifecycle.
- `weaver catalogue-dashboard` writes the `dashboard` fragment as an ordinary
  Power BI project and builds it without a catalogue in the invoking workspace.
- Every catalogue passed to it is read in its own workspace and never written.
- `initialise`, `build`, `wipe` and `mirror` know nothing of it, and no item
  name is reserved.

## Storage modes and DAX model generation

`weaver.dashboard_model` generates the semantic model tables and measures:

- **Direct Lake on OneLake (default, ≤10 catalogues):** one table per catalogue
  and relation, each table's OneLake source fixed in TMDL so Build binds
  nothing.
- **Import mode (`--ImportMode` / `import_mode`, required for >10 catalogues):**
  one table per relation with one partition per catalogue.
- Measures are authored once over the `CATALOGUES` macro that each mode expands,
  so Direct Lake and Import share every measure, payload and Report binding, and
  reductions (such as latest workflows) run once across all catalogues.
- Because a Direct Lake model cannot refresh a calculated table over Direct Lake
  tables without a fixed-identity connection, the model calculates nothing from
  the catalogue tables.
- Measures read only the catalogue's required schema; `_.Mirror` is read only
  where a catalogue holds it (a mirrored object inherits its source's state when
  the source catalogue is also included, and is unobserved otherwise).

## Scope filtering, payloads and JS renderer

- **Filters pane (`Scope` table):** A static `Scope` table written at deployment
  holds each object's workspace, item and object fields. Every `CATALOGUES` read
  filters to items (and, when an object field is selected, objects) selected in
  `Scope`. With no selection, all rows stay — including objects added after
  deployment; each catalogue's own item always stays.
- **Delimited payloads & DAX budget:** Data measures return delimited text
  (private-use characters separating tables, rows and fields; `<` replaced once
  per page measure) instead of JSON so TMDL needs no per-field escaping. Each
  page measure sums section lengths before joining so it never exceeds DAX's
  text-join limit (reporting over-budget pages cleanly instead).
- **Renderer bundling:** Stylesheets and scripts under
  `src/weaver/fragments/dashboard/renderer/` are inlined in filename order into
  one function inside the model's `Renderer` DAX measure by
  `weaver.catalogue_dashboard.dashboard_files`.
- **Cross-catalogue & mirror rendering:** The renderer qualifies items, node
  keys and record IDs by catalogue payload code, joins physical `_.Shortcut`
  rows across catalogues identically to `weaver.catalogues.join`, and pairs
  mirrored catalogues via `_.Mirror` (including soft-deleted rows of locally
  materialised objects) to classify objects as borrowed, changed/added (by
  source signature) or rebuilt unchanged.
- **Testing:** Pure renderer logic and DOM interactions are tested under Node in
  `tests/js/`, and the renderer's Health logic is cross-checked against
  `weaver.health` over identical catalogue rows.
