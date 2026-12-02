# Load, Test, Runner and Execute Architecture

Design contract for `weaver.run`, `weaver.load_plan`, `weaver.operations.{load,test,execute}` and `weaver.runtime`.

## Runner scheduling and lanes

`Runner` dispatches every node whose upstream has settled, bounded by the
Workspace's `execution.run` lanes (default: 4 procedures per Warehouse, 4 Spark
Python primitives) and optional invocation-wide total `concurrency` on
`RunRequest`.

- Among ready nodes, the node with the longest remaining chain beneath it
  (`Graph.topology.heights()`) starts first, so shared barriers (such as SQL
  endpoint refreshes) are reached early and overlap with independent work.
- Concurrent Python primitives run in isolated Spark sessions within the one
  Spark application so settings and temporary views do not collide.
- Every node is decided identically to a serial run once its upstream settles,
  and all settlements and catalogue writes run on the main thread.
- Test runs schedule through the same `Runner` (Warehouse validations take
  Warehouse lanes; Lakehouse validations take Spark lanes). A validation finding
  never stops the rest of the run.

## Thresholds and per-object fault tolerance

A fault is anything preventing a load from publishing all staged input: an
error, a stability breach, or rejected rows/files.

- **Thresholds decide whether one object publishes:**
  - `Reject percentage threshold` (integer `0..100`, default `5`) refuses a load
    whose rejects exceed that percentage of staged input (`rejected * 100 >
    limit * staged`), regardless of row count or `ignore_stability_threshold`.
  - At or under the threshold, a fault-tolerant run publishes accepted rows; an
    intolerant run refuses any reject.
  - On refusal, nothing is written to the target, bookmarks do not advance, and
    rejects/staging remain for inspection.
- **`Fault tolerance: continue | block | stop` decides what a failure does to
  the rest of the run:**
  - Undeclared objects follow the run (`fault_tolerant=True` → `continue`,
    otherwise `stop`). The run can be stricter than a declaration, never looser.
  - `continue`: downstream readers run on the producer's last published state
    (recorded as a run-report note only, not written to `_.Log`).
  - `block`: prunes the downstream chain (`Runner._kept_out`). Pruned nodes are
    never dispatched, write no `_.Log` or `_.LoadStatus` row, and appear as
    `pruned` in the run report with their causal failure.
  - `stop` (and any failure without fault tolerance): admits no new nodes;
    running nodes finish and settle, unstarted nodes remain `pending`.
  - Validations are never pruned (they inspect current data); only a stopped run
    holds them back.
- **Barriers and refreshes:**
  - A failed endpoint refresh, OneLake publication wait or unresolved node
    prunes its readers even in a fault-tolerant run.
  - Shared barriers run past failed/pruned loads, and readers behind them are
    judged by the loads they actually read (`RunGraph.barrier_reads`), so one
    failure never prunes an unrelated reader of a shared refresh.
- **Change detection (`Comparison exclusions`):**
  - Keyed tables may exclude named non-key columns from row-signature hashing
    (mutually exclusive with `Comparison columns`); excluded columns remain in
    `UPDATE`/`MERGE` write lists whenever a compared column changes.

## Fabric execution routing and Livy recovery

- Any load or test containing Spark work is sent whole to Fabric once via
  `Session.execute_run` (`weaver.sessions.run_in_fabric`), with its read
  catalogue and request staged beside the attached Lakehouse. Fabric runs
  `Runner` in-process, writes live Steps/Sub-steps beside the stage for the
  client to stream, and records results to the catalogue.
- Submissions are never resent; a lost result leaves the outcome unknown (the
  catalogue log records what ran).
- When Fabric expires an idle Livy session and refuses a statement before
  accepting it, `LivySession` replaces the session in place, bootstraps it
  before admitting other callers, and resubmits that statement once.
- Warehouse-only and semantic-only loads/tests run directly from the client over
  TDS/REST and start no Spark session.

## Joined multi-catalogue runs

Passing multiple `catalogue` arguments (`Workspace/Warehouse/Name`) runs one
shared workflow across catalogues:

- Each catalogue is read once (`operations.joined.read_run_places`) into
  `RunState.joined`; an unreadable catalogue refuses the run.
- `weaver.joined_dag` combines the installed graphs under catalogue-qualified
  identities (`Owned`). `RunNode.owner` selects the place supplying workspace,
  runtime scope and catalogue record, while `logical_id` and `physical_target`
  stay local.
- Traversal passes through unrequested items so selected objects keep their
  order across views or shortcuts owned by other teams (avoiding duplicate
  barriers on cycle paths while preserving distinct path barriers).
- Physical shortcuts onto another catalogue's Warehouse table insert a OneLake
  publication wait before the reader's endpoint refresh. If that table is not
  being loaded in this run, the wait checks when its last successful load
  started and, if it wrote rows, waits for a Delta commit from then (using the
  newest added file instant because Fabric Warehouse commits omit `commitInfo`).
- Warehouse lanes are keyed by `(workspace, warehouse_name)`, total concurrency
  is capped once per invocation, every record shares one workflow ID, and Spark
  work submits once to the first catalogue with a requested Lakehouse.

## Source Tests and ad hoc `weaver execute`

- **Source Tests** use the same `Session` run boundary without reading or
  writing any catalogue. Desktop runs send parsed validation metadata and
  SQL/DAX bodies; `NotebookSession` runs them in-process. Warehouse-only,
  DAX-only and dry-run selections start no Spark session. Serial by default;
  explicit `concurrency` runs through `Runner` with isolated Spark sessions.
- **`weaver execute`** (`operations.execute`) runs ad hoc T-SQL, Spark SQL,
  Python or DAX against one item's target without touching any catalogue or
  bookmark.
  - Spark SQL and Python run via `Session.execute_source` as a self-contained
    program with the named Lakehouse attached (imports no Weaver, needs no
    published Environment, never resubmitted; refused if a notebook is attached
    to another Lakehouse).
  - T-SQL rows stream via `Session.execute_stream` in batches sized by declared
    column widths (bounding `mssql-python`'s per-fetch memory allocation to
    64 MB), and `--json` emits each batch before reading the next.
  - Limits apply where each query executes (after return for DAX).
