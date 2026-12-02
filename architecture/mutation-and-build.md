# Mutation Plan and Build Architecture

Design contract for `weaver.build_bundle` and `weaver.mutation`.

## Format-5 MutationPlan and carrier transport

Build emits a format-5 `MutationPlan` and optional payload bytes. Build
selection, omissions, repository identity, runtime state and target changes live
in the plan's frozen Build envelope. The directory codec rejects older bundles
with regeneration guidance. `BuildBundle` stores an artefact; execution consumes
its plan and payload bytes through `Session.execute_mutation`.

- `ConsoleSession` runs plans with no frozen Spark attachment natively from the
  desktop over TDS, OneLake and REST (zero Spark sessions).
- Plans that attach Spark run via `execute_mutation_in_fabric(plan, payloads=None)`,
  submitting the whole plan once to Fabric. Client and Fabric execution both use
  `MutationExecutor` and the same physical drivers.
- The internal carrier packages the canonical plan, exact payload bytes and an
  execution request naming the admitted runtime identity (verified against
  protocol, sealed plan format, package version, pinned Delta writer and
  executor capabilities before transport).
- Every carrier member has a SHA-256 identity; extraction validates inventory,
  paths, file kinds and content before creating its private tree (128 MiB
  expanded bound). Bootstrap rechecks runtime identity, runs under a
  process-shared namespace lock and cleans up its private extraction on exit.
- Carriers stage in the plan's Spark-home Lakehouse under
  `Files/_weaver_carriers/<invocation-id>/` (transport only; excluded from plan
  identity, physical scopes and prune inventory). Each invocation removes its
  directory on return and removes the area once empty.
- One Livy mutation submission disables retries and sets its timeout allowance
  to `action_count * statement_timeout`. Its final result is a byte count and
  hash for the invocation report written to OneLake. An ambiguous submission or
  lost result marks the invocation uncertain and is never replayed; the next
  ordinary Build reads actual state and converges.

## Dependency edges and SQL endpoint sync

Every format-5 action supplies `depends_on` and `settle_after` (including empty
lists for roots). Sequences and batches group actions; execution follows the
frozen edge sets, whose union must be acyclic (`require_acyclic()`).

- `depends_on` requires successful predecessors; `settle_after` orders after any
  known terminal outcome (including failure or blocking). Pending and uncertain
  outcomes settle nothing.
- Planners declare `provides`, `requires` and `follows` keys
  (`weaver.build_bundle.dependencies`), and `enumerate_stages` compiles them
  into edges:

```text
decertify → reset runtime state → every physical root
schema ─→ table ─→ dependent view          drop consumer ─→ drop producer ─→ rebuild
shortcut create ─→ readiness ─→ consumer   source object ─→ shortcut create
read table mutations ··→ refresh start ─→ refresh await ─→ listed ─→ endpoint readers
folder ─→ runtime file                     object ─→ Warehouse procedure
every physical success sink ─→ physical gate ─→ catalogue publication ─→ Registry
```

- `··→` is `settle_after`. Fabric syncs changed tables sequentially (~0.5 s
  each), so refreshes name only the tables the plan reads through the endpoint
  (25 per request) and follow only their mutations. A Lakehouse nothing reads
  through is not refreshed. A completed refresh may not yet list a new table, so
  a Warehouse waits until every Lakehouse table it reads is listed, asking
  Fabric to sync missing ones.
- Publication certifies objects, not endpoint metadata, so the physical gate
  excludes refreshes, while Build waits for every started refresh to finish.
- Known failures block only their dependants; independent branches continue, and
  publication (requiring every physical success) does not run.

## Capability lanes and convergence

Platform limits are resources, not edges: `warehouse:<item>`, `spark`,
`onelake:<item>`, `shortcuts:<item>`, configured under `execution.build` on the
Workspace (with optional total `concurrency` travelling outside plan identity).

- Each Warehouse lane leases its own pooled connection; ready T-SQL actions on
  one Warehouse share batched round trips across free lanes, each in its own
  `TRY`/`CATCH` (Fabric refuses `SET XACT_ABORT`).
- `spark_table` actions with authored setup share an exclusion (session-scoped
  temp views). The identifier-case scope is shared within one mode and exclusive
  between modes.
- Slow Fabric convergence yields `Waiting` states (plain serialisable data for
  the invocation ledger): shortcut creation, readiness/name release, and typed
  start/await endpoint refreshes.

## Plan validation, scopes and MutationExecutor

- `MutationPlan` holds tuples and recursively frozen envelopes. Both edge sets,
  typed result references, required completion, resource exclusions, write
  scopes and protected scopes participate in canonical identity (`bundle_id`).
  Bundle writing seals drafts and writes `plan.yml` manifest-last with SHA-256
  payload checks.
- `PhysicalScope` compares `(kind, item_id, effective_workspace_id)` across
  manifest aliases (rejecting padded IDs or unsafe relative paths; workspace
  display names provide no physical identity). Destructive writes must respect
  protected scopes, and overlapping writers require ordering or a shared
  exclusion.
- `MutationExecutor` validates sealed plans and payload bytes before driver
  preflight. Pending continuations release workers/permits while retaining
  declared exclusions and operation leases until known completion; uncertain
  outcomes (`OutcomeUnknown`) retain affected leases and settle nothing.
- A lost response after a request may have been sent raises `OutcomeUnknown` and
  is never replayed.

## Delta protocol minima and Build dry-run preview

- Lakehouse Table declarations accept `Delta minReaderVersion` and
  `Delta minWriterVersion` (part of declaration signatures; defaults resolve to
  reader 3 / writer 7 and freeze into creation payloads; unchanged installed
  tables stay on their existing protocol). Direct Delta creation verifies
  committed protocol, schema and properties before publishing.
- `weaver.build(..., dry_run=True)` and `weaver build --dry-run` inspect the
  same target state and compile the same plan as execution, returning before
  runtime upload, dispatch, installation or catalogue writes. No execution
  Environment is required; any temporary local bundle is removed before return.
- Canonical planning records observed physical types, deferred SQL table shape,
  catalogue claim/publication decisions, per-area physical changes and separate
  logical validation definitions.
- Build prunes unmanaged Warehouse procedures that no `_.Registry` row claims
  (sparing `_.Load` and `_.Test`).
- Static Weaver-owned repository content (`_.Load`, `_.Test`, catalogue DDL,
  standard item documents) lives as checked-in fragments under
  `src/weaver/fragments/`, read via `read_repository_fragment`.
