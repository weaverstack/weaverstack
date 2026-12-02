# Semantic Models and Reports Architecture

Design contract for `weaver.semantic_models`, `weaver.powerbi`, `weaver.fabric.powerbi_items` and semantic Load/Test/Doctor paths.

## Discovery, composition and native TMDL editing

Semantic models share the ordinary repository, graph, format-5 `MutationPlan`,
`MutationExecutor` and catalogue owners (`SemanticModel/Name` is the model-root
document identity). Semantic-only Builds and Loads start no Spark session.

- `powerbi` discovers every named native PBIP or standalone TMDL definition in a
  project's local scope, pairing only exact same-name inputs.
- `semantic_models.source` reads raw PBIP or empty bases. `composition`
  recursively orders `Weaver.BaseSemanticModels` (rejecting missing, cyclic or
  repeated ancestors) and merges **raw** definitions through `extensions` before
  any policy or annotation transform runs.
- Organisation policy applies once per final model before its own TMDL overlay.
  Base composition is local source reuse, not a physical deployment edge;
  variant-only Build does not deploy unselected bases.
- Merging is recursive over syntax for every kind: object identity is
  `(kind, name)` within the parent; property identity is property name. Missing
  refs and ambiguous targets fail with source locations.
- The source-span editor modifies addressed native fragments and preserves
  unrelated bytes. `semantic_models.objects` exposes live objects over the same
  editor with dynamic native property access. `_SCHEMAS` bounds typed readback
  and generation only — it never restricts what can be preserved, read, merged
  or edited.
- Desired state is a TMDL definition-part package; observed state is
  Fabric-returned TMSL. Package paths/bytes, resolved source metadata and table
  order determine the desired signature. Every selected model compiles and
  deploys regardless of its previous signature (and consuming selected Reports
  redeploy); Report-only selection retains independent signature checks.

## Executable annotations and shared M sources

- `annotation.py` is the registry for executable Weaver annotations in PBIP and
  both extension layers. Parsing validates declarations and collects logical
  sources without executing handlers.
- Compilation runs schema annotations on the merged, target-bound model,
  materialises source metadata and generated columns, then runs post-schema
  annotations (each occurrence executes once in its phase; unknown Weaver
  annotations fail).
- Source annotations enrich missing descriptions without altering authored data
  definitions; tables without partitions generate source definitions and
  columns. Declared `Weaver.Source` links on authored partitions publish logical
  lineage and native storage mode (publishing SQL access only when Weaver
  generated the partition/connector).
- Shared M expressions identify optional logical `Warehouse/Name` or
  `Lakehouse/Name` sources; `Session` resolves SQL endpoints and
  `Lakehouse.Contents` item/workspace IDs before pure Build planning. Explicit
  `data_sources` values override workspace config. Source substitution does not
  bind runtime connections.
- Microsoft's Direct Lake limits apply; Views use the native DirectQuery
  fallback while Weaver retains `directLake`.

## Reports, deployment, readback and catalogue projection

- **Report association** is optional: same-name model first, then sole project
  model, otherwise as-authored (PBIR connection metadata never discovers the
  relation). Associated Reports receive payload-only environment rebinding and
  depend on model verification; as-authored Reports retain native connection
  bytes and certify independently.
- **Session and REST:** `Session.semantic_model()` owns the Fabric and Power BI
  clients (shared credential, separate API audiences on desktop; native token in
  notebooks). Definition updates and refresh submissions disable HTTP-response
  retries; refreshes poll their request ID to terminal completion.
- **Deployment and readback:** Build creates missing selected SemanticModel and
  Report targets in `weaver.fabric.powerbi_items` before reading build state
  (bundle-only Build creates nothing and refuses missing targets). Definition
  updates permit clearing processed model data (source data is unaffected).
  Declared success edges require deployment → effective-definition readback →
  all five semantic catalogue projections (`_.SemanticModel`,
  `_.SemanticModelTable`, `_.SemanticModelMeasure`,
  `_.SemanticModelRelationship`, `_.SemanticModelColumn`) → `_.Registry`.
- Readback checks requested properties and inferred calculated columns strictly
  (names via `deployed.object_identity`, expressions by layout); annotations,
  unrequested scalars and whitespace-only diffs return as `readback_differences`
  (presented as one warning per item). Report readback is strict only on model
  binding. Lineage publishes from the deployed plan (Fabric's M is never
  reparsed).

## Semantic Load, DAX Tests, Doctor and standalone mode

- **No-catalogue builds:** Without a catalogue, Build accepts only
  `SemanticModel` items, deploys and verifies readback; Load refreshes named
  models and records nothing.
- **Load:** Dispatches `Session.semantic_model().refresh()` through the ordinary
  installed graph and `Runner`, recording request ID, timing and outcome in
  `_.Log` and `_.LoadStatus` (no row counts or bookmarks). Model deployment
  resets `_.LoadStatus`; Report-only Build leaves model `_.LoadStatus` intact.
  `_.Dependency` rows per `SemanticModelTable` wire upstream Lakehouse endpoint
  refreshes and Warehouse OneLake publication barriers automatically.
- **DAX Tests and Assumptions:** Live under `PowerBI/<project>/tests/<Model>/`
  and `assumptions/<Model>/`, stored in `_.SemanticModelTest` (no `_.Registry`
  row), compared against their resolved Expected source in
  `runtime/relation_compare.py`.
- **`doctor --semantic-model NAME`:** Read-only check of Power BI auth, TMSL
  definition and DAX access over REST (zero Spark).
- **Connection binding** (`semantic-model bind`) is planned separately and is
  not implemented implicitly during Build or Wipe.
