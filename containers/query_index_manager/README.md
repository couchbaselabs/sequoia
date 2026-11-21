# query_index_manager (`sequoiatools/query_index_manager`)

A dataset-driven container for GSI system tests. For each dataset it creates the indexes and runs the queries
and background workloads. Its health checks fail the run on problems the older tests missed, including:

- slow or timed-out queries and scans;
- wrong plans (primary or sequential scan, unexpected index, lost covering);
- snapshot stalls and slow or unexpected indexer warmups;
- slow recovery points and blocked bucket flushes (a BHIVE recovery point holding its bucket's flush, MB-75223);
- shards or memory left behind by dropped indexes, and a memory quota that is not honoured (Plasma's quota stuck low,
  a mutation queue starved of memory: CBSE-24168 / MB-75449);
- lost indexes or replicas;
- drift after a bucket flush and reload (BHIVE graphs not rebuilt, slower scans).

The only data-related writes it makes are small probe writes (`ryw_probe`) and DDL. Data is loaded by
`sequoiatools/magmaloader`.

Used by `tests/2i/totoro/test_gsi_polymorphic.yml`, with scope `tests/2i/totoro/scope_gsi_polymorphic.yml`, or
`tests/2i/totoro/scope_gsi_polymorphic_encryption.yml` for the same test with encryption at rest:

- **Servers:** config, audit and "other" encryption at rest, as in `scope_gsi_totoro_vectors_encryption.yml`.
  Sequoia creates the encryption keys during setup. Their DEKs rotate every hour with a 6h lifetime
  (`dekRotateEverySeconds`/`dekLifetimeSeconds` on the server, applied by sequoia's `OverrideServerDekTimingSeconds`
  over `/settings/security/encryptionAtRest/<target>`). Sequoia applies "other" encryption only with `-version` 8.5
  or later; on 8.0 it's skipped, and so is its rotation.
- **Buckets:** encryption at rest on all 5, with short DEK rotation (every 1–2h, lifetime 6–24h). DEKs rotate and
  expire while the workload, topology steps and the bucket4/bucket5 flush comparison run.
- **Log encryption stays off**, because `health_check` reads `indexer.log` over SSH. The test YAML is the same;
  nothing in it checks the encryption itself (for example DEK rotation reaching the index files), only that the
  indexes keep working under it.

```bash
./sequoia -scope tests/2i/totoro/scope_gsi_polymorphic_encryption.yml -test tests/2i/totoro/test_gsi_polymorphic.yml
```

## Files

| Path | What |
|---|---|
| `query_index_manager_unified.py` | the whole container (one script, REST only, no SDK) |
| `datasets/<name>/dataset.yml` | scope, keyspaces (role -> collection), oracle and read-your-writes settings, `doc_fields` (fields every loaded document must have) |
| `datasets/<name>/indexes.yml` | index DDL (`{ks}`, `{with}`), primary indexes, `ddl_churn` ops, `lifecycle` specs (plasma / bhive / sparse) |
| `datasets/<name>/queries.yml` | weighted queries, parameter generators, plan expectations |
| `datasets/<name>/slo.yml` | health limits: `default` plus profiles |
| `datasets/<name>/recall.yml` | `recall_check` cases (bhive_large, hybrid): statement, index, ground-truth file, k, nprobe |
| `Dockerfile`, `requirements.txt` | image (python 3.11 slim, linux/amd64; requests, PyYAML, paramiko, numpy). Ground truth for `recall_check` is copied from `sequoiatools/bigann_gnd:1` (`/gnd/`) and `sequoiatools/query_manager:dev` (`/queries.dev.csr`); sparse ground truth is computed by `recall_groundtruth` |
| `dev/` | offline tests and the generator of the test YAML (not in the image, see below) |

Build: `docker build -t sequoiatools/query_index_manager containers/query_index_manager`

## Datasets

| Dataset | Bucket in the test | Documents (magmaloader) | Indexes |
|---|---|---|---|
| `polymorphic` | bucket1 | PolymorphicDoc in `poly.mixed` (5M), `poly.oracle` (100k) and `poly.large` (50M, never mutated: IN-list volume, only `ix_txn_store_start`, `ix_meta_id`, `ix_prof_email_lower`, `ix_mob_sequence`) | 21 plasma (partial, functional, array, nested array, FLATTEN_KEYS, INCLUDE MISSING, partitioned) on both collections; primary only on `oracle` (oracle_check's reference) |
| `hybrid` | bucket2 and bucket5 | `hyb.docs`: MSMARCOSiftEmbeddingProduct (dense `embedding` + `sparse` + shoes scalars). `hyb.checkpoints`, `hyb.ddl`: PolymorphicDoc. `hyb.tlw`: empty until the train_list_wait step | plasma, composite dense (also partitioned), composite sparse, BHIVE dense (INCLUDE, partitioned), BHIVE sparse; `tlw` has train_list_wait vector indexes |
| `poly_multi` | bucket3 | PolymorphicDoc in `multi.c0`..`c9` (300k each) | 5 plasma indexes on each collection (50) |
| `bhive_large` | bucket4 | siftBigANN `big.vec` (5M, loaded in 3 ranges so `size` is 5/6/7) | BHIVE partitioned and INCLUDE, composite (also partitioned), scalar |
| `vector_variety` | bucket5 (`var.*`) | MS MARCO hybrid docs 0..100k plain (`var.docs`) and base64-encoded (`var.b64`, magmaloader `--base64 true`); SIFT vectors in the `vectors` xattr (`var.xattr`, `sequoiatools/siftloader --xattrs true`). Never mutated | variety, **not scored for recall**: BHIVE `IVF1000,RaBitQ` DOT, BHIVE `IVF,PQ64x8` L2 (partitioned), composite `IVF,PQ8x8` EUCLIDEAN_SQUARED, composite `IVF1000,SQ4` COSINE, composite sparse `IVF1000`, composite and BHIVE on `DECODE_VECTOR(embedding, false)` and on `META().xattrs.vectors`. Each query forces its index with `USE INDEX` |
| `lifecycle` | bucket6 | PolymorphicDoc in `life.c0`..`c2` (100k each) | the poly_multi indexes + primary on each; dropped and recreated (collection, scope, bucket) |
| `expiry` | bucket6 | PolymorphicDoc in `exp.docs` (100k, 30% with a TTL up to 30 min) | the poly_multi indexes + primary; expired documents must leave every index |
| `shoes` | bucket7 | siftBigANN `shoes.docs` (50M, one range: one value per scalar, query parameters sampled). Constant load only: `run_workload` (wl_b7, 4 threads, no request_plus) and magmaloader vector updates at 500 ops/s (`mut_b7`, update only). No creates/deletes, DDL churn, lifecycle or read-your-writes probe | 3 BHIVE (`IVF1000,SQ8`: partitioned x8, INCLUDE size/color/brand, INCLUDE country/category partitioned x8) and 4 composite (`IVF,SQ8`: size, color, brand partitioned, size+color), all L2. Index data at scale, so the indexer runs at a low resident ratio (target 10-30%) on the full memory quota |

All indexes are created with one replica (`--num_replica 1`).

Notes on the data:

- **Hybrid documents:** magmaloader needs `--msmarco_mode true --vec_file_path /data/sparse/collection.vecs --sift_file_path /root/bigann/bigann_base.bvecs --key_prefix msmarco-`.
  - Mount both volumes: `/data/sparse/:/data/sparse,/data/bigann/:/root/bigann`.
  - The key prefix must contain a dash, because the loader parses the doc id after it.
  - The scalar values follow the doc id:

    | Doc ids | `size` | `type` | `category` |
    |---|---|---|---|
    | below 100k | 5 | Casual | Shoes |
    | 100k to 1M | 6 | Formal | Shoes |
    | 1M and above | 7 | Formal | Jeans |

- **siftBigANN:** the scalar values depend on the whole load range, not on each doc. That's why `bhive_large` is loaded in three ranges.
- **Reproducible data:** PolymorphicDoc values are seeded from the doc key, and the hybrid docs are read from files by id. Reloading the same key range therefore writes identical documents, which the bucket5 flush comparison relies on.
- **bucket6 has no workload, KV churn or DDL churn,** so dropping its keyspaces fails nothing else. It's not in
  the health checks' `--targets` (its lane errors during drops would fail them); the drop/recreate steps check it
  themselves, and every health check except `--during_rebalance` ones is followed by `indexes_ready` on `lifecycle` and `expiry`. `lifecycle` and `expiry` use
  `oracle: {in_place: true}`: each collection's queries run against the same query through its own `#primary`.
- **Queries on many collections:** a query with `keyspaces: [c0, c1, ...]` runs on one of them per execution. `validate_plans` and `scan_snapshot` check every listed collection.

## Actions (`-a`)

Common flags: `-n node -u user -p password --state_dir /data/qim`. Pick the dataset with `-b bucket --dataset name`, or for health checks with `--targets ds:bucket,...`.

| Action | What |
|---|---|
| `reset_state` | clear the state dir (shared by all containers through the `/data` volume) |
| `setup_collections` | create the scope and collections, wait until every query node sees them |
| `wait_for_docs --expect role=n,...` | barrier after parallel loads (`COUNT(*)`). Once a keyspace has 100 documents, 20 are sampled against `doc_fields` and the step fails at once if they lack them: a loader that falls back to another template loads the right count (run 844: Person documents in the PolymorphicDoc collections) |
| `create_indexes [--keyspaces] [--no_wait]` | create deferred, build, wait online. `--no_wait` creates only (train_list_wait indexes) |
| `wait_indexes --keyspaces` | build deferred indexes and wait until online |
| `indexes_ready [--timeout]` | a pure check, used for bucket6 (not in the health checks' `--targets`): every dataset index in `/indexStatus` must be Ready and every indexer Active within `--timeout` (600 s); builds and repairs nothing, so a stuck `Created` index fails |
| `drop_indexes` | drop the dataset's indexes |
| `validate_plans` | EXPLAIN every query: no primary or sequential scan, expected index, covering, group pushdown |
| `oracle_check` | the same query through the indexes and through `#primary` must return the same rows. With `oracle.in_place`, on every collection (`--keyspaces`) against itself. `--until_match_s` reruns until they match |
| `expiry_check` | waits until the last TTL in the collection has passed (`META().expiration` through `#primary`), fails if no document expired, then `oracle_check` in place with `--until_match_s` (at least 1800s): covered index scans must stop returning expired documents |
| `drop_keyspace --drop collection\|scope\|bucket [--recreate]` | drop it, indexes included; fail if `/indexStatus` still lists any of its indexes after `--timeout`. `--recreate` creates the bucket again with the saved settings (RAM, storage, eviction, replicas, flush, encryption at rest and DEK timing) |
| `backup_indexes --buckets --label` | saves each bucket's index definitions from the indexer's backup API (`GET :9102/api/v1/bucket/<b>/backup`, what `cbbackupmgr` uses), leaving out `churn_` indexes |
| `drop_all_indexes --buckets` | drops every GSI index on those buckets, fails if any is still listed after `--timeout` |
| `shard_check [--indexer_data_dir /data/@2i]` | after `drop_all_indexes`: reads the shard directories (`shards/`, `@bhive/bhive-shards/`) of every index node over SSH and the `shardIds` of its instances (`GET :9102/getLocalIndexMetadata`); waits up to `--timeout` for the indexer to destroy empty shards, fails on a shard no instance lists (and whose own `meta/shard.json` names no live instance) and on a deleted shard file the indexer still holds open (`/proc/<pid>/fd`). `health_check` runs the same check at every checkpoint (`--skip_shard_check` turns it off) and fails a finding only after `max_orphan_shard_s` (900) / `max_deleted_open_s` (1800) in slo.yml; the test sets `indexer.empty_shard_destroy_interval` to 5 minutes (the indexer default is 30), so a shard with no instance is normal for a few minutes; an orphan past the limit gets one on-demand `POST :9102/destroyEmptyShards` (not while a rebalance runs) and a re-read: gone afterwards fails as "went only when POST /destroyEmptyShards ran", still there fails as "POST /destroyEmptyShards did not remove it" (plasma does not report it empty); each new orphan logs a `[shards] ... new orphan ...` evidence line (size, files, open fds, indexer.log lines naming it) |
| `drop_memory_check [--max_storage_mb 256]` | after `drop_all_indexes`: `memory_used_storage` of every index node must be under `--max_storage_mb` within `--timeout`; memory the dropped indexes do not give back is the leak |
| `recall_groundtruth --cases` | exact ground truth for the `groundtruth: computed` cases: each case's fixed query rows against the base rows its filter selects, dense (L2, numpy) from `--bigann_base` (`/data/bigann/bigann_base.bvecs`), sparse (inner product) from `--sparse_vecs` (`/data/sparse/collection.vecs`). Saved in the state dir; run once, while the bucket holds what was loaded |
| `recall_check --label [--cases] [--compare_to] [--recall_duration_s]` | recall@k of each `recall.yml` case: `--recall_queries` (100) fixed query rows, through the index the case names, against exact ground truth (a file, or computed). With `--recall_duration_s` the cases run round robin for that long (at least one full pass) and each case is averaged over all its executions. Fails under `min_mean_recall` (70%), when over `max_low_recall_pct` (20%) of queries are under `low_recall` (70%), and with `--compare_to` when a case's mean fell more than `max_recall_drop` (10) points |
| `capture_index_snapshot` / `validate_index_snapshot --label` | every index instance (instId) at the label, then later: instances gone, with indexmanager's allowances (as many instances as before, e.g. restored with new instIds, or as many as the index nodes allow); `churn_` and `_system` left out |
| `plan_stability --mode [--check_metadata grew\|same]` | sets the Query `plan_stability.mode` and reads it back; with `off`, `QUERY_METADATA._system._query` must be empty. `--check_metadata` compares the plan count with the one saved when the previous mode was set: `grew` fails if `ad_hoc` stored nothing, `same` warns if `ad_hoc_read_only` stored plans |
| `prepared_check --label [--compare_to] [--expect_metadata] [--compare_results]` | PREPAREs each query (named) once, EXECUTEs them all: no errors, and the indexes in each stored plan (`system:prepareds`) the same as at `--compare_to`. `--compare_results` (unchanging data only): the EXECUTE rows must equal the same query run ad hoc (vector queries left out) |
| `awr_aus --mode enable\|check\|disable` | AUS (all buckets, 20%, a schedule window starting in 2 min) and AWR (reports into this bucket, `--awr_interval` 10m, `--awr_threshold` 1s); every mode reads both back. `check` warns if AWR wrote no reports |
| `wait_rebalance_cleanup` | every index node's `/rebalanceCleanupStatus` says `done` within `--timeout` (indexmanager `wait_until_rebalance_cleanup_done`); after every rebalance |
| `scan_report --mode on\|off` | sets `indexer.settings.generateScanReport` and tells the workload lanes (state file) whether to validate scan reports |
| `random_indexer_kills --duration_s` | indexmanager `random_recovery`: SIGKILL the indexer on a random index node every `--min_interval_s`..`--max_interval_s`, waiting for Active after each |
| `stop_random_kills [--timeout]` | stop a background `random_indexer_kills` (stop file in `--state_dir`) and wait until it has finished, its last killed indexer Active again |
| `udf --mode create\|run\|drop` | a JavaScript library (`qim_lib`: add, mul, and one that runs N1QL) and scoped UDFs (inline SQL++ and JavaScript) on the dataset's scope. `run` checks results: UDFs against plain arithmetic (also in a projection over an index scan), the N1QL UDF against the same COUNT run directly. `drop` removes functions and library |
| `cbo_stats --buckets` | background lane (indexmanager `enable_cbo`): every `--cbo_interval_s` (900), `UPDATE STATISTICS ... INDEX ALL` on `--cbo_ratio`% (50) of the collections with GSI indexes; errors count as DDL errors, refusals during a rebalance as deferred |
| `cbo_delete --buckets` | `UPDATE STATISTICS ... DELETE ALL` on those collections (indexmanager `delete_statistics`); warns if `system:dictionary` still has entries |
| `prepared_drop` | deletes the `qim_*` prepared statements, none may be left |
| `query_memory --mode baseline --label` / `--mode check --compare_to` | Query service memory (CBQE-9075 soak): the median `/admin/vitals` `memory.usage` per query node over `--sample_s`; `check` samples until the mean per node is within `max_query_mem_growth_ratio` (1.5) of the baseline or baseline + `query_mem_slack_mb` (256), else fails after `--within_s` |
| `wait_queries_recover [--targets]` | after a data node restart or a keyspace recreated under load: the datasets' queries must run with no error for `--stable_s` in a row within `--within_s` (stale KV connections, stale collection manifest) |
| `restore_indexes --buckets --label` | POSTs the backup back, builds what is deferred, waits until every index is online, then compares with the backup: every index back on its keyspace, same `num_replica`, all replicas placed |
| `run_workload` | background: weighted query mix, `profile=phases` plan check on every execution, per-query timeout, `--request_plus_pct`. `--scan_report_pct` (20%) of executions use `profile=timings` (half with a random `scanreport_wait` 1-15s): every GSI scan that ran must carry a valid scan report (`#indexStats`: `defn`, `num_scans` > 0, `srvr_avg_ns` scan/total, `srvr_total_counts`; zero values may be left out), counted per window against `max_scan_report_errors` (0). The indexer sends the report after the rows, so a missing report only counts with `scanreport_wait` (without it, ~5% of partitioned BHIVE scans under load come back before their report); scans that never ran (no `#stats`, e.g. a join's inner side with no outer rows) are skipped |
| `ryw_probe [--ryw_ops upsert,update,delete]` | background: write, then read it back at once with request_plus (timeouts, stale reads). `upsert` (default) is a new or repeated key, `update` changes a key the thread wrote (the read must show the new value), `delete` removes one (the read must not return it, `stale_delete`). A document the keyspace flush removed between the write and the read is not judged. dataset.yml `ryw` picks the keyspace and index (hybrid `checkpoints`, polymorphic `checkpoints`, own collection); with `kind: vector` (bhive_large) it writes a random embedding and asks for the nearest neighbours of that very vector through each `reads` entry (cvi, partitioned cvi, BHIVE include, BHIVE partitioned): the key must be in the top `top_k` |
| `ddl_churn` | background: create/build/drop (including vector indexes), ALTER replica_count, UPDATE STATISTICS. DDL refused during a rebalance is retried |
| `index_lifecycle` | background, one bucket per lane: independent create, build, drop and ALTER-replica threads over the `lifecycle` entries of `indexes.yml` (`kind`: plasma, bhive, sparse; `--lifecycle_kinds` filters). Unlike `ddl_churn` the threads overlap: indexes are created deferred, only some are built, and half of the drops pick an index that is deferred or building, while KV churn, request_plus scans and flushes run on the keyspace (BHIVE drop racing a flush, CBSE-24096 / MB-75223). Every index keeps at least one replica: ALTER adds one up to `--lifecycle_max_replicas` (2), and decreases the count or runs `drop_replica` only on an index with numReplica >= 2. Indexes are `churn_lc_<run_id>_...` (left out of backups, inventory and plan checks like `ddl_churn`'s) and are all dropped when the lane stops. health_check counts DDL errors, a DROP over `max_ddl_drop_s` (120) and an index not online `max_ddl_build_s` after its BUILD. Tuning: `--ddl_pause` (base pause; drop 2x, alter 3x, jittered), `--lifecycle_max` (8 alive), `--lifecycle_min_age` (15 s), `--lifecycle_warmup` (60 s). Honours `ddl_control` pause. The test runs it on bucket2 (hybrid: plasma, BHIVE and sparse together), bucket1 and bucket3 (plasma on the heaviest churn); not bucket4/5, which are flushed and compared |
| `monitor` | background, all indexers every 5s: snapshot stalls, scan timeouts/errors, memory over quota, indexer not Active |
| `ddl_control` | `--mode pause`: DDL_PAUSE file, waits until every ddl_churn lane is parked between ops and no index is Building/Moving in `/getIndexStatus` nor counted as in progress by the indexer itself (`/getLocalIndexMetadata`: INITIAL or CATCHUP, or an ACTIVE BHIVE instance whose graph is not ready, which `/getIndexStatus` shows as Ready; run 854: four rebalances were refused for `churn_lc_*_sparse`) (`--timeout`); `--mode resume` removes it. The test pauses before each rebalance and resumes after its cleanup: the shard rebalancer refuses to start while an index build is in progress |
| `stop_workload` | STOP file, waits for all lanes |
| `health_check` | judge everything since the previous checkpoint (see below). **Scan problems come first**: query and read-your-writes timeouts (with how many were request_plus), index scan timeouts and errors (with the instance's mutation backlog), instances over the average scan latency limit, p95/p99 and slow-query breaches, scan latency regressions and workload stalls are printed in a `!!! SCAN PROBLEMS` block before the other failures, rolled up by bucket and node, worst first, with a running total over the run's checkpoints. The step's exit line, which sequoia shows, starts with `SCAN PROBLEMS: <counts>`. Timeout samples say `request_plus` and how long they ran |
| `capture_baseline --label` | per-index size per item, resident ratio, memory, per-query p95 |
| `scan_snapshot --label [--compare_to L] [--compare_results]` | plans, latencies, rows and per-index stats; with `--compare_to`, rerun the same queries with the same parameters and compare |
| `rebalance_control --at_pct N [--stop]` | wait until a running rebalance reaches N% (to kill a process at that point), optionally stop it |
| `complete_rebalance [--eject hosts] [--must_be_done]` | after a rebalance a killed process may have failed: rebalance again if nodes are still pending. With `--must_be_done` (a kill that must not fail it, e.g. the projector) fail instead |
| `wait_node --target_node h --node_state failed\|up\|active` | for example, wait until auto-failover has happened |

Background lanes write counters to `<state>/lanes/<run_id>.json` and the monitor writes `<state>/monitor.json`. Health checks read both.

## health_check

Flags:

- `--profile <slo profile>`: limits to apply.
- `--during_rebalance`: observe until the rebalance ends.
- `--window s`: observe for this many seconds first.
- `--post_topology`: wait for indexes to be Ready and the backlog to drain. The backlog leaves out never-built
  instances (deferred, or an ALTER replica instance not built yet). They report only `num_docs_pending`,
  `avg_disk_bps` and `progress_stat_time`, and their pending count is the bucket's high seqno, not work in
  progress. In run 855 they caused a false 100M "backlog stuck" ingest stall. How many were left out is logged once.
- `--expect_disruption_s s`: an indexer restart is expected.
- `--baseline <label>`: compare against a captured baseline.
- `--expect_workload`, `--expect_monitor`: fail if the background lanes or the monitor aren't running.

What it checks against `slo.yml`:

- **Queries:**
  - per-query p95/p99;
  - slow %, errors, client and server timeouts, throughput, no-progress stalls;
  - plan violations seen at run time;
  - server-side `system:completed_requests`.
- **Read-your-writes probe:** timeouts, errors, stale reads, p99.
- **DDL churn:** errors and timeouts.
- **Indexer:**
  - state, memory %, non-storage memory %;
  - resident-ratio disagreement;
  - **resident ratio and memory, one `[health] rr <node>` line per index node:** `avg_resident_percent`
    (and the item-weighted one), `memory_used`/`memory_quota`, `memory_used_storage`, `memory_rss`, and each
    bucket's `resident_percent` weighted by `data_size` over every index on the node (empty and never-built
    instances left out, since their 0% skews a plain mean). The index data is sized (bucket7 `shoes`, 50M) so every node
    runs at `rr_band_pct` (default `[10, 30]`). A node outside the band for `rr_band_checkpoints` (2)
    checkpoints in a row is a warning, or a failure with `rr_band_fail: true`. The streak is kept in
    `checkpoint.json`. When `avg_resident_percent` is missing (it isn't reported every hour), the item-weighted
    value is used;
  - `num_scan_timeouts` and `num_scan_errors` deltas per index (counter resets handled);
  - `avg_scan_latency`.
- **Query nodes (monitor, every 5s, `/admin/vitals`):** `query_restart` when a query node's uptime goes back (a
  crash, OOM or restart nobody caused; tolerated only by `process_kill`), `query_memory_high` when cbq-engine's
  `memory.system` is over `max_query_mem_pct` (50%) of the node's RAM, `query_unreachable`.
- **Monitor events:** snapshot stalls, scan timeouts, unreachable stats, indexer not Active, memory over quota. A profile's `tolerate_events` turns a listed type into a warning.
- **Warmups:**
  - read over SSH from `indexer.log*` on every index node (Warmup -> Active, the same parsing as indexmanager `report_indexer_warmup_times`);
  - each warmup must finish within `max_warmup_s` (180s);
  - an interrupted or unfinished warmup fails;
  - a warmup nobody caused fails unless `--expect_disruption_s` is passed or the profile tolerates `indexer_restart`;
  - flags: `--ssh_user` and `--ssh_password` (root/couchbase), `--indexer_log_dir`, `--skip_warmup_logs`.
- **Recovery points and flush waits:** read from the same `indexer.log*` lines, in the same SSH pass:
  - each `Created recovery point (took d)` that finished since the previous check must be within
    `max_bhive_recovery_point_s` (30s) for `bhiveSlice` and `max_plasma_recovery_point_s` (120s) for `PlasmaSlice`;
  - a `Creating recovery point` with no `Created` yet fails once it is older than the limit (by the node's clock).
    It's ignored if the indexer restarted after it started, or if its index no longer exists (ddl_churn drops);
  - `Timekeeper::flushMonitor Waiting for flush to finish for N seconds ... KeyspaceId b` over `max_flush_wait_s`
    (30s, the request_plus timeout) fails, grouped per node and bucket; shorter waits are warnings;
  - why: all recovery points of a node take turns on one mutex (`plasmaPersistenceMutex`), and a BHIVE one holds
    its bucket's flush while it waits. A slow plasma store therefore stops snapshots of a BHIVE bucket, and
    request_plus scans on any of its indexes time out (CBSE-24096). This shows the cause before scans time out;
  - every check logs the 5 slowest recovery points and stores them in the checkpoint history;
  - a profile's `tolerate_events` can turn `slow_recovery_point` or `flush_blocked` into warnings.
- **Memory quota not honoured (CBSE-24168 / MB-75449):** no quota is changed; the state Apple hit is looked for in every
  checkpoint, after the indexer restarts the test already causes:
  - a node whose Plasma active quota (`index_storage_current_quota`, `:9102/_prometheusMetrics`) is under
    `min_plasma_quota_pct` (5) of its index quota, or under `min_plasma_quota_peer_ratio` (0.25) of the median of
    the other index nodes', fails once it has lasted `max_low_plasma_quota_s` (300). Plasma's share moves with the
    BHIVE split, so it is compared with the peers, not with the whole quota;
  - `Indexer::MutationQueue Waiting for Node Alloc for N Milliseconds` of `max_mutation_alloc_wait_ms` (120000)
    or more since the previous checkpoint fails: ingest on that keyspace is starved and its builds stall;
  - normal in run 847: Plasma quota 0.70-1.0 x its peers' median, mutation queue waits up to 18 s.
- **Shards left behind by dropped indexes:** see `shard_check`; `health_check` runs the same search at every
  checkpoint (`--skip_shard_check` turns it off).
- **Post-topology validations (`--post_topology`, as indexmanager `post_topology_change_validations`):** replicas
  of each index hold the same item count (within `max_replica_count_diff_pct`, 0.5%), MainStore and BackStore item
  counts agree per slice (`/stats/storage`, array indexes left out), and no shard (`alternateShardIds`) mixes
  scalar, composite vector and BHIVE indexes. Indexes that hold one entry per document (primary indexes and indexes
  with no `WHERE`, `ARRAY` or `FLATTEN_KEYS`; `count_check: false` opts out) must hold as many items
  (`docid_count`) as the collection has documents, within `max_item_count_diff_pct` but never less than
  `max_item_count_diff_abs` (15) items (indexmanager `item_count_check`; partial indexes are left out as there).
  The absolute floor is for the small read-your-writes `checkpoints` collections (`idx_ckpt_key`): a few hundred
  docs at 40 writes/s, where 0.5% is under one document and in-flight mutations failed run 855.
  **MB-75591 signature:** `churn_*` indexes (ddl_churn, index_lifecycle) are left out of the replica check (their
  counts move), but a Ready churn replica holding `churn_replica_double_ratio` (default `[1.8, 2.2]`) times its
  peer's items in every read fails on its own line. The line gives the index, both replicas with their nodes and
  counts, and the time (run 855: `churn_lc_lc_b1_443` on .154 after an INIT_STREAM merge into a rollback gap). **Mutations:** KV and index counts can't be read at
  the same instant while documents are created or deleted, so the KV count is read before and in each read: a
  collection whose count did not move (quiet, or update-only churn: bucket2/bucket5 `docs`, bucket4 `vec`, the
  oracle collection, bucket6) is compared exactly, item counts and replica counts alike; one whose count moves
  (creates/deletes, e.g. bucket1 `mixed`) only within the percentage. The final health check runs after the KV
  churn is stopped, so every collection is compared exactly once. Counts move with the KV churn, so they're read up to 5 times 15s
  apart and only a mismatch in every read fails.
- **Index inventory (`/indexStatus`):** an index present at the previous checkpoint and now gone fails. With `--post_topology`, fewer instances than `numReplica + 1` also fails; `alter_replica` targets only warn.
- **Baseline comparison:** size per item, resident-ratio drop, BHIVE graphs going to 0, scan latency growth, memory growth while data didn't grow, p95 growth.

Each check writes `<state>/checkpoint.json`, including a history of warmups and the index inventory.

SLO profiles: `during_rebalance`, `rebalance_with_kill`, `failover`, `indexer_restart`, `process_kill`, `flush_reload`. When several datasets are targeted, cluster-wide checks use the first target's limits.

## The test (test_gsi_polymorphic.yml)

1. **Setup:** reset state, create collections, load all buckets in parallel, wait for the doc counts, create the indexes, validate plans, run the oracle check. bucket6's `exp.docs` gets its indexes while empty.
2. **Start the background work:**
   - the monitor;
   - query workloads on buckets 1-5;
   - the read-your-writes probe on bucket2;
   - DDL churn on buckets 1-3;
   - KV churn on buckets 1-4. bucket5 is never mutated.
2a. **Settings at setup** (as test_gsi_totoro.yml): `enable_corrupt_index_backup`,
   `plasma.backIndex.enablePageBloomFilter`, `plasma.recovery.enableFullReplayOnError` false,
   `bhive.enableBreakPad`, scan reports on, shard affinity and redistribution on. UDFs created and checked; the
   `cbo_stats` lane starts with the other background work.
2b. **Before the background work starts** (bucket2 and bucket4 still hold exactly the loaded vectors):
   `recall_check --label setup` on bucket4 (4 cases), bucket2 (sparse and dense, 4 cases) and bucket5 (sparse
   composite on size 5), `capture_index_snapshot`, `plan_stability --mode prepared_only` and `prepared_check`,
   `awr_aus --mode enable`.
2c. **Query memory and the bucket6 lane:** `query_memory --mode baseline --label idle_start` before the
   background work starts; `run_workload` on bucket6 (lifecycle) starts with the other lanes, so its drops and
   recreates happen under load (not judged by the health checks; `wait_queries_recover` after each recreate).
3. **Health check over a 10-minute steady window**, then capture the baseline `steady` and
   `query_memory --mode baseline --label steady_load`. Then plan stability
   `ad_hoc` for 10 minutes under the full workload (QUERY_METADATA must grow), `ad_hoc_read_only` for 10 minutes
   (it should not grow), back to `prepared_only`. Then 100k documents
   go into bucket6 `exp.docs`, 30% with a TTL of up to 30 minutes.
4. **Topology steps**, run back to back with health checks during and after each one, and bucket1's oracle
   collection checked against its primary index after each one (3 runs per query):
   - rebalance in S;
   - kill the indexer on A;
   - rebalance out S with an indexer kill at 10%, then `complete_rebalance`;
   - rebalance in S, stopped at 30%, check, complete;
   - rebalance out E;
   - swap: E in, S out. At 20%, bucket6 `life.c0` is dropped with its indexes being moved; after the rebalance
     it's recreated, reloaded and reindexed, then plans and the in-place oracle;
   - after the first three steps: `expiry_check` on `exp.docs`;
   - rebalance two nodes out, then two in. At 20% of the second, bucket6's whole `life` scope is dropped, then
     recreated the same way;
   - kill the projector, memcached and query service;
   - auto-failover B (`cbutil` stop), then start it, full recovery, rebalance;
   - hard failover C, delta recovery;
   - hard failover D, rebalance it out, then back in;
   - rebalance a data node out and back in;
   - drop bucket6 while the other buckets' workloads run (a bucket can't be deleted during a rebalance),
     recreate it with the same settings, reload `life` and `exp.docs` (with TTLs again), reindex, plans, oracle;
   - hard failover a data node, full recovery.
5. **Flush comparison:**
   - stop bucket4's KV churn;
   - `scan_snapshot pre_flush` on bucket4 and bucket5;
   - flush both and reload them;
   - `health_check` with the `flush_reload` profile;
   - `scan_snapshot post_flush --compare_to pre_flush`, adding `--compare_results` for bucket5;
   - restart bucket4's churn;
   - health check over a steady window with `--baseline steady`.
6. **train_list_wait:** create indexes with `--no_wait` on the empty `hyb.tlw` collection, load 50k docs, `wait_indexes`.
   - every rebalance: `wait_rebalance_cleanup` before it starts (and before `complete_rebalance`, which also waits
     for it before each retry; otherwise the indexer refuses it: "cleanup pending from previous failed/aborted
     rebalance") and before the post-topology health check; step 7 kills the projector on
     a data node at 10% (instead of the indexer); that must not fail the rebalance, so it has to finish by itself
     (`complete_rebalance --must_be_done` fails rather than rebalancing again); steps 7-9 and 14b run with scan reports off;
   - setup (first pass): `random_indexer_kills` runs in the background for 20 min x scale (a random index node every
     5-15 min), as test_gsi_totoro.yml runs indexmanager `random_recovery --timeout {{.Scale 1200}} --interval 300`,
     while the scalar-only datasets (polymorphic, poly_multi, lifecycle, expiry) are created and built.
     `stop_random_kills` ends it (waiting until the last killed indexer is Active) before any vector index is
     created, so the initial vector builds never run under kills, as in totoro. `create_indexes` retries a CREATE
     refused while an indexer is down;
   - step 9b: random indexer kills for 1 hour (a random index node every 5-20 min), health check with the
     `process_kill` limits;
   - steps 9c and 15b: `couchbase-server` stopped (30s, under the auto-failover timeout) and started on a data
     node under the full workload; the window is judged with the loose `kv_restart` profile, then
     `wait_queries_recover` (every dataset's queries clean for 2 min within 10 min) and a 2-minute window with
     the default limits;
   - step 13c: graceful failover of a data node, full recovery, rebalance;
   - step 14c: query-node topology as test_idx_neo_integration.yml: a query node rebalanced in, out, swapped,
     hard-failed-over with full recovery, hard-failed-over and rebalanced out, added back (process_kill limits);
   - after step 14: `validate_index_snapshot` (nothing lost since setup), `prepared_check` against setup, AWR/AUS
     still on;
   - step 14b: shard affinity off (`enable_shard_affinity` and `provisioned.enable_shard_affinity`, as in
     test_gsi_totoro.yml), then a rebalance out and a rebalance in with an indexer kill at 10%, both moving
     indexes the DCP way. It stays off for the rest of the test.
7. **Backup:** every bucket's index definitions (`backup_indexes --label all`), `churn_` indexes left out.
8. **Plans and oracle again**, including `expiry_check` on the documents reloaded with TTLs.
   In step 15, recall on bucket4 and bucket5 again after the reload, compared with setup; after its steady
   window, `query_memory --mode check --compare_to steady_load` (same load, hours later: no growth).
   **bucket5 recall after every topology change:** after each rebalance (all steps that call it, including
   recoveries and the shard-affinity-off ones), the indexer kill, the stopped/resumed rebalance and the process
   kills, bucket5's 6 vector cases run for 5 minutes and are averaged, compared with setup: 21 runs in all
   (setup, 18 steps, post-flush, restored), about 1h45m of the test.
9. **Wind-down:** stop the lanes, kill the magmaloader mutation containers, `query_memory --mode check
   --compare_to idle_start` (memory back to the idle band within 30 min of the load stopping), drop every index on all 6 buckets,
   restore the backup, then plans and oracles on every dataset, bucket5 recall against setup, `prepared_check`
   against setup (bucket5 also EXECUTE vs ad hoc rows), UDF results, `validate_index_snapshot`, AWR/AUS check then off, plan stability off (QUERY_METADATA must be
   emptied), prepared statements, UDFs and optimizer statistics dropped, and a final health check.

**Recall is scored on one BHIVE and one composite index per vector type only**, configured the way
test_gsi_totoro.yml validates recall; every other vector index (including all of `vector_variety`) runs in the
workload and the topology steps but is not scored, since recall depends on quantization and nprobe:

| Index | Settings | Cases |
|---|---|---|
| dense BHIVE `bhive_big_part`, `bhive_hyb_dense_part` | `IVF1000,SQ8`, 8 partitions, L2_SQUARED, nprobe 50 (unfiltered) | bucket4 `bhive_part_all`; bucket2 `dense_bhive_part_all`; bucket5 `b5_dense_bhive_part_all` |
| dense composite `cvi_big_size`, `cvi_hyb_dense` | `IVF,SQ8`, nprobe by filter ratio as totoro's `calculate_nprobe` (107 for 1M/5M, 85 for 100k/300k) | bucket4 `composite_size5`; bucket5 `b5_dense_composite_size5` |
| sparse BHIVE `bhive_hyb_sparse` | `IVF1000`, 8 partitions, nprobe 100, topNScan 400, `LIMIT 100` (true top 10 within the 100) | bucket2 `sparse_bhive_all`; bucket5 `b5_sparse_bhive_all` |
| sparse composite `svi_hyb_sparse` | `IVF`, nprobe 100, `LIMIT 100` | bucket2 and bucket5 `sparse_composite_size5` |

**bucket5's recall cases** (never mutated, rows 0..300k): BHIVE dense unfiltered (`bhive_hyb_dense_part`), BHIVE
dense INCLUDE with `country = "USA"` (`bhive_hyb_dense`), composite dense `size = 5` (`cvi_hyb_dense`, rows 0..100k),
partitioned composite dense `type = "Formal"` (`cvi_hyb_dense_part`, rows 100k..300k), BHIVE sparse unfiltered
(`bhive_hyb_sparse`) and composite sparse `size = 5` (`svi_hyb_sparse`), all with ground truth computed at setup.

**Sparse ground truth is always computed** from `/data/sparse/collection.vecs`, the file the loader reads. The
query_manager `base_small.dev.gt` / `base_1M.dev.gt` are for other row sets: a brute force over bucket5's 100k
`size = 5` documents (run 844) agreed with `base_small.dev.gt` on only 46% of the top 10, which made
`sparse_composite_size5` fail at 76% measured recall when its true recall was 85%.

**Filters and ground truth.** A filtered case is only valid if its filter selects exactly the rows its ground truth
covers. DocLoader (couchbaselabs/DocLoader, checked at d350d87) makes that hold: SIFTLoader and MSMARCOLoader split
their workers at fixed step boundaries (SIFT 0/1M/2M/5M/..., MS MARCO 0/100k/1M/8.8M), and each worker's documents
get the scalars of the step range the worker starts in. So:

| Data | Filter | Rows | Ground truth |
|---|---|---|---|
| bucket4 SIFT 0..5M (loaded as 0-1M, 1M-2M, 2M-5M) | none, or `country = "USA"` | 0..5M | `idx_5M` |
| | `size = 5` | 0..1M | `idx_1M` |
| | `color = "Green"` (size 5 and 6) | 0..2M | `idx_2M` |
| bucket2 MS MARCO 0..1M | none, or `country = "USA"` | 0..1M | computed (sparse), `idx_1M` (dense) |
| bucket2 / bucket5 | `size = 5` | 0..100k | computed (sparse) |
| bucket5 MS MARCO 0..300k | none, or `country = "USA"` | 0..300k | computed |
| | `size = 5` / `type = "Formal"` | 0..100k / 100k..300k | computed |

Nothing uses a 1M ground-truth file on bucket5's 300k rows. As a guard, every case states its `rows`, and
`recall_check` first counts what its filter selects (`count_where`, or the whole collection); if that isn't
`hi - lo` documents the case fails and isn't scored. A loader change, a different load range or leftover data
shows up as that failure instead of a wrong recall.

**Recall ground truth** only fits where the data is exactly what was loaded (see `recall.yml`): bucket4 before its
KV churn starts and right after the step-15 reload (the churn shifts the SIFT vectors to other rows), bucket2
before its churn (the MS MARCO churn rotates rows, so keys no longer match rows), and bucket5's rows 0..100k
(`size = 5`) at any time. bucket5's 300k rows have
ground truth computed at setup (`recall_groundtruth`); `tlw` has none.

What `scan_snapshot --compare_to` fails on:

- a changed plan (index set or covering), or a primary scan;
- median latency more than `max_scan_latency_growth_ratio` (3x) higher, ignoring growth under `min_scan_latency_delta_ms`;
- BHIVE `num_centroids_with_graph` still at 0 after `graph_wait_s` (900s);
- with `--compare_results`:
  - scalar rows must match exactly;
  - at least `min_vector_result_overlap` (0.5) of the vector nearest neighbours must match;
  - per-index item counts must match.

If a plan uses a `churn_` index, the plan isn't compared; the check only warns.

### Node selection in the test

The node helpers resolve against the live cluster:

- `NthIndexNode` lists the nodes whose `/nodes/self` reports the index service (in scope order). A node that's been rebalanced out drops off the list, so the numbering shifts.
- `ActiveIndexNode` lists active members only.
- `InActiveNode` returns the first node that isn't an active member. A node added but not yet rebalanced in still counts as inactive, so the second add in the same step uses `NthInActiveNode 1`.

The topology steps are ordered with this in mind. Index nodes in scope order are A–E (nodes 7–11), and S is node 12, which starts outside the cluster. If you reorder steps, recheck which node each expression resolves to.

## magmaloader change

`--mutations_mode` for the SIFT and MS MARCO/hybrid loaders now makes passes until `--mutations_timeout`, each pass with the next `-mutate` offset. Before, it made one pass and exited. Rebuild the image:

```bash
docker build -t sequoiatools/magmaloader containers/magmaloader
```

## Development

The offline tests use fake clusters, so no Couchbase is needed:

```bash
pip install requests PyYAML paramiko numpy pyflakes
cd containers/query_index_manager
python3 dev/test_qim2.py "$PWD"     # params/DDL for every dataset, lanes, monitor, invariants, baseline
python3 dev/test_qim3.py "$PWD"     # multi-keyspace queries, scan_snapshot compare, index loss, topology helpers
python3 dev/test_warmup.py "$PWD"   # indexer.log warmup pairing and judging
python3 dev/test_recovery_points.py "$PWD"   # recovery point / flush wait parsing and judging (CBSE-24096 lines)
python3 dev/test_lifecycle.py "$PWD"   # in-place oracle, expiry_check, drop_keyspace, backup / drop-all / restore
python3 dev/test_checks.py "$PWD"   # scan report, post-topology validations, index snapshot, recall, AWR/AUS, plan stability
python3 dev/test_checkpoint_window.py "$PWD"   # events during a running health check are judged by the next one, once
python3 dev/test_shard_orphans.py "$PWD"   # shard directories in use or orphaned, from shardIds and shard.json
python3 dev/test_recall_count.py "$PWD"   # recall_check leaves the read-your-writes documents out of its row count
python3 dev/test_drop_churn.py "$PWD"   # index_lifecycle forgets the indexes ddl_control --drop_churn dropped
python3 dev/test_second_pass.py "$PWD"   # -repeat pass 2 (lane counters, monitor), CREATE/BUILD retries, lost KV writes, moving collections
python3 dev/test_node_stats.py "$PWD"   # node memory stats from the flat /stats, drop_memory_check
python3 -m pyflakes query_index_manager_unified.py
```

`tests/2i/totoro/test_gsi_polymorphic.yml` is edited by hand.

## Status and open items

- **Not run on a live cluster yet.** These assumptions are unverified:
  - REST stat names (`num_centroids_with_graph`, `num_snapshots`, `avg_scan_latency`);
  - the `/indexStatus` `numReplica` field and the one-entry-per-replica shape;
  - the vector DDL (`train_list`, `train_list_wait`, `IVF1024` for sparse) and passing `nprobe` as a named parameter;
  - planner choices against each query's `expect.index`, especially composite vs BHIVE for filtered KNN;
  - `/pools/default/tasks` rebalance `progress`;
  - `cbutil` stop/start with auto-failover;
  - the error volume of the bucket4 workload during its reload (the `flush_reload` profile allows 50 query errors);
  - completed_requests `requestTime` parsing;
  - recovery point log lines on the build under test (the parsing follows the 8.0.0-3777 lines in CBSE-24096),
    `instId`/`replicaId` in `/indexStatus` (without them a stuck recovery point only warns), and whether the
    30s/120s limits hold during rebalances and after the bucket flush.
- **bucket6 steps:** the indexer backup API's document shape (definitions found by `defnId`/`name`, restore
  POSTs the same `result` back) and whether restored indexes come back deferred or built; dropping a collection
  or scope while its indexes are being moved; magmaloader's `--expiry_mode` key ranges (expiry_check reads the
  TTLs itself, so it doesn't depend on them).
- **DocLoader version:** the magmaloader image clones DocLoader HEAD at build time; the filter-to-rows mapping above
  was read at d350d87. The row-count guard catches a change.
- **Vector variety:** RaBitQ / PQ / SQ4 descriptions and COSINE / EUCLIDEAN_SQUARED / L2 similarities accepted
  by the build under test; `DECODE_VECTOR(embedding, false)` in an index key and in queries; vector indexes on
  `META().xattrs.vectors`; the siftloader image's document shape (only the xattr is used); DocLoader's base64
  encoding of the sparse vector (not indexed here).
- **CBQE-9075 additions:** `/admin/vitals` field names (`uptime` as a Go duration, `memory.usage`,
  `memory.system`); whether the 1.5x / +256 MiB band suits cbq-engine's idle and loaded memory; cluster capacity
  and load / build time for 50M documents in bucket1 (24% bucket RAM, 4 more indexes with a replica); whether the
  magmaloader churn survives a data node's 30s stop (it exits on a failed batch); IN lists of 2000 keys in one
  request.
- **New ports (UDFs, CBO, query topology, ...):** a scoped JS UDF pointing at a global library (`AT "qim_lib"`);
  `N1QL()` inside the library; the plan count growing under `ad_hoc` with this workload (and the memory cost
  totoro warns about); `ActiveQueryNode` following a node re-added with only the query service;
  `/rebalanceCleanupStatus` returning `done` as plain text; `/stats?async=false` key names and `docid_count`
  for vector and BHIVE indexes.
- **Ported checks:** `system:awr`/`system:aus` row shapes and field names (`enable` vs `enabled`, `location`,
  `interval`, `threshold`); `system:prepareds` holding the stored `plan`; EXECUTE errors for a missing prepared
  statement; `/getIndexStatus` `alternateShardIds`, `indexType`, `isVectorIndex`, `definition`; `/stats/storage`
  `MainStore`/`BackStore` names; whether `nprobe` 64 gives 70% recall@100 on these indexes; the recall statements'
  `USE INDEX` being honoured for vector ORDER BY; `collection.vecs` record i being line i (blank lines skipped, as
  the loader reads it), and how long `recall_groundtruth` takes on the 300k sparse rows (parsed in Python).
- **Encryption scope:** not run yet. Unverified: the flush of an encrypted bucket during the flush comparison,
  DEK rotation and expiry on index data during the topology steps, and that ns_server accepts the JSON
  `dekRotationInterval`/`dekLifetime` (seconds) POST for the config and audit targets, as it does for "other"
  (sequoia logs the response as `[ConfigureEncryptionAtRest]`).
- **Images:** not pushed (`sequoiatools/query_index_manager`, rebuilt `sequoiatools/magmaloader`).
- **Not committed:** commits are GPG-signed by the user.
- **Warmup ideas, deferred:**
  - compare each warmup's time against the first steady-state warmup;
  - add a `couchbase-server` restart, two indexers killed at once, and a kill after data growth;
  - fail queries that hang during warmup instead of erroring quickly.
- **DocLoader:** no changes wanted. PolymorphicDoc has no vector field, so polymorphic documents can't carry vectors.

## TODO

- **UI alerts in `health_check`:** read the alerts the Couchbase UI shows (`GET :8091/pools/default`, the `alerts`
  list; not checked yet whether this build returns it there) at every checkpoint and warn on, or fail for, alerts that
  appear during the run. The scan report memory leak was first noticed through a UI alert; no current check reads
  ns_server alerts. Decide which alert types are failures once the alerts of a real run are known.

