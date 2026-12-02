# Wipe, Unbind and Mirror Architecture

Design contract for `weaver.operations.{wipe,unbind,mirror}`, `weaver.physical_wipe`, `weaver.catalogue.{unbind,fork,borrow}` and `weaver.mirror_plan`.

## Wipe

A wipe plans before it acts: `plan_wipe` settles the estate and catalogue
disposition, `wipe_mutation_plan` freezes each target's destructive scope into a
`MutationPlan`, and `wipe` executes it through `Session`.

- `physical_wipe` knows nothing about authorisation or estate discovery; it
  enumerates inside the frozen scope when an action runs.
- A Warehouse wipe is one dynamic-SQL action. A Lakehouse area detaches its
  shortcuts, awaits OneLake path release, and sweeps only after successful
  detach. Targets are independent; a removed catalogue or unbind follows them.
- An unscoped wipe empties the estate recorded in `_.Installation`. When
  workspace config declares `targets:`, every recorded installation must match
  those targets or wipe refuses and asks for named targets. Named targets are
  emptied exactly as named.
- **Dispositions:**
  - `REMOVE`: removes the catalogue last.
  - `UNBIND`: keeps the catalogue, deletes claims for emptied targets, and
    never accepts the catalogue Warehouse itself as a target.
  - `LEAVE`: absence of a disposition; refused when a catalogue resolved.
  - `PHYSICAL_ONLY`: internal (used by Mirror); empties named targets and reads
    no catalogue.
- `wipe` accepts either a settled `plan=` or planning arguments, never both
  (`session` and `dry_run` travel with either).

### SemanticModel wipe

- Retains the Fabric item and replaces its native definition (no Spark).
- A semantic-only selection keeps the catalogue and unbinds the selected model's
  claims: Registry certification and current runtime state are removed before
  the REST reset; dictionary claims are removed after verified readback.
- `--preserve-data-source` (frozen in `WipePlan`) retains one Automatic SQL /
  Direct Lake source or one explicitly bound ShareableCloud SQL / Import source
  via a hidden `__WeaverSource` table with one native partition and no columns
  or measures. Unsupported source or connection forms are refused before any
  target is modified. Semantic wipe never owns source data, shared connections
  or gateways.

## Unbind

Unbind removes a catalogue's claims without modifying physical Fabric items:

- `plan_unbind` reads `_.Installation` and workspace items so the plan names
  logical items that stop being managed and whether each physical item still
  exists; the CLI confirms only items that still exist.
- `unbind` executes claim deletion as a wipe of zero targets. The catalogue
  itself is never unbound.
- `plan_claim_deletion` removes projected claims **and** current runtime state
  (`_.Bookmark`, `_.LoadStatus`, `_.TestStatus`) for every item kind, shared by
  `wipe --unbind`.
- History (`_.Log`, `_.LoadStatistic`) is retained unless `prune_log` (frozen in
  `UnbindPlan`) removes it too. Runtime rows are addressed by logical item
  scope, except `_.Log`, which is addressed by the `_.Installation` target
  (`Item type`, `Target name`). `ClaimDeletion.runtime` holds the exact
  predicates so preview counts match the deletes.

## Mirror

Mirror plans before acting: `check_mirror` validates the source and refuses
unsafe destinations, then `mirror_mutation_plan` reads source definitions,
case-exact source paths and the deployed load tree, and compiles one
`MutationPlan`:

- The destination catalogue is emptied and built against its known-empty state
  while each item's destination is emptied and reconstructed.
- Each reconstructed Lakehouse's SQL endpoint is refreshed before a Warehouse
  reads through it, and Warehouses wait until every object they read is listed.
- The catalogue fork, `_.Mirror` borrow records and destination bindings commit
  in **one final transaction** after all reconstructions, so until it commits
  the destination catalogue never claims the source's items.
- **Cross-workspace sources:** Warehouses can only query another Warehouse
  within the same workspace, so cross-workspace source catalogue rows are read
  over TDS before the plan and written as literals in the final transaction
  (same-workspace copies stay server-side `INSERT ... SELECT`). Lakehouse items
  cross workspaces; Warehouse items are refused across workspaces. Items left
  behind in another workspace are not claimed. Sources and destinations may
  share names, so plans bind sources by Fabric GUIDs.
- **Older-version sources:** `catalogue.fork.project_source` maps source `_`
  tables onto the current schema by column name (missing introduced tables start
  empty; missing nullable columns stay null; obsolete columns are ignored;
  missing required tables/columns refuse the mirror before any wipe).

### Mirror materialisation during Build

Build materialises selected, edited borrowed objects marked `Prohibit rebuild`
through ordinary DAG actions (leaving the source untouched):

- **Lakehouse Folders and Tables:** detach the destination shortcut via the
  shortcut API and await OneLake path release before materialising. Folders copy
  recursively via `notebookutils.fs.fastcp` (falling back to native copy). Delta
  Tables use Spark SQL `SHALLOW CLONE` against the physical source table (source
  `VACUUM` can invalidate references; this is not a deep copy).
- **Warehouse Tables:** drop the local wrapper View and `CTAS` rows from the
  qualified source Warehouse in the same workspace.
- **Views:** ordinary definition Build.
- Retained bookmarks stay unchanged; a changed load definition resets to
  `Pending`. Failed materialisation blocks catalogue certification. Unchanged
  mirrors remain borrowed; unprotected mirrors keep reset semantics.
