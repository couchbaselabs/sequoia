#!/usr/bin/env python3
"""
query_index_manager_unified: one container for a dataset's indexes, its concurrent workloads and the health
checks that must fail a run when queries or the indexer misbehave. A dataset is a folder under datasets/:

  dataset.yml   scope, keyspaces (role -> collection), oracle and read-your-writes settings
  indexes.yml   index DDL per keyspace ({ks}, {with}), primary indexes, background DDL (ddl_churn)
  queries.yml   weighted queries per keyspace, their parameters and the plan each must use
  slo.yml       health limits, with profiles for rebalance / failover / indexer restart / flush windows

Setup actions:
  reset_state        clear the state directory shared by all containers (volume)
  setup_collections  create the scope and collections, wait until every query node sees them
  wait_for_docs      wait until each keyspace holds at least --expect role=count docs (barrier after parallel loads)
  create_indexes     create every index deferred, build, wait online; fail past --build_timeout
  drop_indexes       drop the dataset's indexes
  validate_plans     EXPLAIN every query: no primary/sequential scan, expected index, covering, group pushdown
  oracle_check       oracle keyspace: same query through the indexes and through the primary index must match
                     (oracle.in_place: every keyspace against itself); --until_match_s retries until they do
  expiry_check       after the last TTL in the keyspace: documents expired, and oracle_check in place converges
  drop_keyspace      drop a collection / the scope / the bucket (--recreate) and check its indexes are gone
  backup_indexes     save the index definitions of --buckets (indexer backup API, ddl_churn's left out)
  drop_all_indexes   drop every GSI index of --buckets and check none is left
  restore_indexes    restore a backup, build, wait online, compare with the backup (keyspace, replicas)
  wait_indexes       build what is deferred and wait until the indexes on --keyspaces are online

Background lanes (run until stop_workload; each writes counters to the state directory):
  run_workload       weighted query mix (per-query timeout / request_plus), plan checked on every execution
  ryw_probe          UPSERT then read it back with request_plus: latency, timeouts, stale reads
  index_lifecycle    overlapping create / build / drop / ALTER replica threads over plasma, BHIVE and sparse indexes
                     (a drop can hit an index that is deferred or building; replicas removed only from >= 2)
  ddl_churn          create/build/drop indexes (scalar, array, partitioned, vector), ALTER replica count,
                     UPDATE STATISTICS; DDL refused during a rebalance is retried, not counted as failure
  monitor            samples every indexer every few seconds, cluster wide (all buckets): snapshot stalls
                     (backlog but no new snapshot), scan timeouts/errors, memory over quota, indexer not Active

Checks:
  stop_workload      stop every lane and wait for them to exit
  capture_baseline   save per-index size/item, resident ratio, memory and per-query latency as a named baseline
  scan_snapshot      plans, latencies and rows of every query plus per-index stats (--label); with --compare_to,
                     the same queries and parameters again, compared (bucket flush + reload)

Topology helpers (so the test needs no fixed sleeps):
  rebalance_control  wait for a running rebalance to reach --at_pct, optionally --stop it there
  wait_node          wait for --target_node to be failed over, up again or an active member
  complete_rebalance after a rebalance a killed process may have failed: rebalance again if nodes are pending
  health_check       judges everything since the previous checkpoint against slo.yml, for one or more
                     datasets (--targets dataset:bucket,...); --baseline compares with a captured baseline.
                     Indexer warmups (Warmup -> Active in indexer.log*, read over SSH) since the previous
                     checkpoint must finish within max_warmup_s; an unexpected one is an indexer restart.
                     Recovery points (Created recovery point (took d) in the same logs) must finish within
                     max_bhive/plasma_recovery_point_s, and no bucket flush may wait over max_flush_wait_s.
"""
import argparse
import json
import logging
import math
import os
import random
import re
import shutil
import socket
import struct
import sys
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import requests
import urllib3
import yaml

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

log = logging.getLogger("qim")
HERE = os.path.dirname(os.path.abspath(__file__))
LAT_EDGES_MS = [2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 30000, 60000, 120000]
SCAN_OPS = ("IndexScan", "IndexScan2", "IndexScan3", "IndexCountScan", "IndexCountScan2",
            "IndexCountDistinctScan2", "IndexFtsSearch")
TIMEOUT_CODES = {1080}
PARAM_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
KS_ALIAS_RE = re.compile(r"\{ks\}\s+AS\s+(\w+)", re.IGNORECASE)
USE_INDEX_RE = re.compile(r"\s+USE\s+INDEX\s*\([^)]*\)", re.IGNORECASE)
LIFECYCLE_PREFIX = "churn_lc_"  # index_lifecycle's indexes: churn_ (left out of snapshots and plan checks), lc_ for the lane
DDL_PAUSE_FILE = "DDL_PAUSE"  # ddl_control --mode pause; ddl_churn workers park while it exists
CHURN_DROPPED_FILE = "churn_dropped.json"  # {"time": when ddl_control --drop_churn had dropped every churn index}
REBALANCE_DDL_HINTS = ("rebalance", "rebalancing", "build already in progress", "retry", "another index build",
                       "being moved", "index creation will be retried", "will retry building",
                       "another concurrent",  # "...cannot proceed due to another concurrent create index request"
                       # run 857, while an indexer was killed: "Create index or Alter replica cannot proceed due to
                       # network partition, node failover or indexer failure." (common.ErrNetworkPartition)
                       "network partition",
                       # run 857: BUILD "Encountered transient error. Some index will be retried building in the
                       # background." (manager/lifecycle.go): accepted, the server builds it later
                       "will be retried building",
                       # run 861: CREATE during random_indexer_kills hit "Unable to read index layout from cluster
                       # ... dial tcp ...:9102: connect: connection refused" (the planning indexer was down); the
                       # server never retries this one, so without this hint the CREATE was given up on after one
                       # try and the index (ix_txn_store_start on bucket3.multi.c7) never existed for the rest of
                       # the run, leaving c7 on a sequential scan
                       "connection refused", "dial tcp")
INDEX_FIELDS = ("num_scan_timeouts", "num_scan_errors", "num_requests", "avg_scan_latency", "num_docs_pending",
                "num_docs_queued", "items_count", "num_snapshots", "data_size", "disk_size", "resident_percent",
                "num_centroids_with_graph", "index_state")
# GSI common.IndexState values in the indexer's flat /stats (index_state): Created and Ready are never built
INDEX_STATE_CREATED, INDEX_STATE_READY = 0, 1


def graph_stat(st):
    """num_centroids_with_graph of one index instance in the flat /stats, on builds that report it there. 8.5
    reports it only per partition in /stats/storage (storage_graphs), which overrides this when it answers."""
    return st.get("num_centroids_with_graph")


def storage_graphs(cluster, buckets=None):
    """{(bucket, scope, collection, index): {"graphs": n, "centroids": m}}: BHIVE num_centroids_with_graph and
    num_centroids from /stats/storage (Stats.MainStore.lssStats, per partition), summed over partitions, replicas
    and index nodes. Indexes without those stats (not BHIVE) are left out; {} when no node answers."""
    out = {}
    try:
        nodes = cluster.service_nodes("index")
    except (requests.exceptions.RequestException, ValueError):
        return out
    for n in nodes:
        try:
            r = requests.get(f"{cluster.scheme}://{n}:{cluster.index_port}/stats/storage", auth=cluster.auth,
                             timeout=300, verify=False)
            entries = r.json() if r.ok else []
        except (requests.exceptions.RequestException, ValueError):
            continue
        for e in entries or []:
            parts = str(e.get("Index", "")).split(":")
            if len(parts) < 4 or (buckets and parts[0] not in buckets):
                continue
            main = (e.get("Stats") or {}).get("MainStore")
            lss = main.get("lssStats") if isinstance(main, dict) else None
            if not isinstance(lss, dict) or lss.get("num_centroids_with_graph") is None:
                continue
            a = out.setdefault((parts[0], parts[1], parts[2], index_base_name(parts[3])), {"graphs": 0, "centroids": 0})
            a["graphs"] += lss.get("num_centroids_with_graph") or 0
            a["centroids"] += lss.get("num_centroids") or 0
    return out


# ====================================================================== helpers

def now_ts():
    return time.time()


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_yaml(path):
    with open(path) as f:
        return yaml.safe_load(f) or {}


def write_json_atomic(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True, default=str)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def print_table(header, rows):
    if not rows:
        return
    widths = [max(len(str(x)) for x in col) for col in zip(header, *rows)]
    line = "  ".join(f"{{:<{w}}}" for w in widths)
    out = [line.format(*header), line.format(*["-" * w for w in widths])]
    out += [line.format(*[str(c) for c in row]) for row in rows]
    log.info("\n" + "\n".join(out))


def hist_bucket(ms):
    for i, edge in enumerate(LAT_EDGES_MS):
        if ms <= edge:
            return str(i)
    return str(len(LAT_EDGES_MS))


def percentile_from_hist(hist, pct):
    """hist: {bucket index(str): count}; returns the bucket's upper edge in ms (inf above the last edge)."""
    total = sum(hist.values())
    if not total:
        return None
    need, seen = total * pct / 100.0, 0
    for i in range(len(LAT_EDGES_MS) + 1):
        seen += hist.get(str(i), 0)
        if seen >= need:
            return LAT_EDGES_MS[i] if i < len(LAT_EDGES_MS) else float("inf")
    return float("inf")


def diff_counts(cur, prev):
    """cur - prev for nested dicts of numbers (missing prev counts as 0)."""
    if isinstance(cur, dict):
        prev = prev if isinstance(prev, dict) else {}
        return {k: diff_counts(v, prev.get(k)) for k, v in cur.items()}
    if isinstance(cur, (int, float)) and not isinstance(cur, bool):
        p = prev if isinstance(prev, (int, float)) and not isinstance(prev, bool) else 0
        return cur - p
    return cur


def index_base_name(key):
    """'bucket:scope:coll:name (replica 1)' or 'bucket:scope:coll:name 3' (partition) -> 'name'."""
    return key.split(":")[-1].split(" ")[0]


# Scan problems (slow and timed-out scans/queries) are what hurts applications in production, so every report shows
# them first, in a block of their own, and the step's exit line (what sequoia prints) starts with their counts.
SCAN_KINDS = (("query_timeout", "query timeouts"), ("ryw_timeout", "read-your-writes timeouts"),
              ("scan_timeout", "index scan timeouts"), ("scan_error", "index scan errors"),
              ("slow_scan", "index instances with slow scans"), ("slow_query", "slow-query breaches"),
              ("latency_regression", "scan latency regressions"), ("stall", "workload stalls"))


class Checks:
    def __init__(self, action):
        self.action, self.failures, self.warnings = action, [], []
        self.scan = []  # (kind, count, msg, where): the subset of failures that are scan problems

    def fail(self, msg):
        self.failures.append(msg)
        log.error(f"[{self.action}] FAIL {msg}")

    def scan_fail(self, kind, msg, count=1, where=None):
        """A failure that is a scan problem (see SCAN_KINDS): reported in the scan block and the exit line.
        where: {"bucket": ..., "node": ...} to roll the kind up per bucket and per node."""
        self.scan.append((kind, count, msg, where or {}))
        self.fail(f"[SCAN] {msg}")

    def scan_totals(self):
        totals = {}
        for kind, count, _, _ in self.scan:
            totals[kind] = totals.get(kind, 0) + count
        return totals

    def scan_headline(self, totals=None):
        totals = self.scan_totals() if totals is None else totals
        return ", ".join(f"{totals[k]} {label}" for k, label in SCAN_KINDS if totals.get(k))

    def warn(self, msg):
        self.warnings.append(msg)
        log.warning(f"[{self.action}] WARN {msg}")

    def check(self, strict, msg):
        (self.fail if strict else self.warn)(msg)

    def report(self, warn_only=False, run_so_far=None):
        if self.scan:
            bar = "!" * 100
            log.info(f"[{self.action}] {bar}")
            log.info(f"[{self.action}] !!! SCAN PROBLEMS: {self.scan_headline()}")
            if run_so_far:
                log.info(f"[{self.action}] !!! run so far: {run_so_far}")
            for kind, label in SCAN_KINDS:
                items = sorted((s for s in self.scan if s[0] == kind), key=lambda s: -s[3].get("severity", s[1]))
                if not items:
                    continue
                log.info(f"[{self.action}] !!! {label} ({sum(s[1] for s in items)}):")
                for dim in ("bucket", "node"):
                    rollup = {}
                    for s in items:
                        if s[3].get(dim):
                            rollup[s[3][dim]] = rollup.get(s[3][dim], 0) + s[1]
                    if len(rollup) > 1 or (rollup and len(items) > 1):
                        log.info(f"[{self.action}] !!!   by {dim}: "
                                 + ", ".join(f"{k} {v}" for k, v in sorted(rollup.items(), key=lambda x: -x[1])))
                for _, _, msg, _ in items[:15]:
                    log.info(f"[{self.action}] !!!     {msg}")
                if len(items) > 15:
                    log.info(f"[{self.action}] !!!     ... {len(items) - 15} more")
            log.info(f"[{self.action}] {bar}")
        log.info(f"[{self.action}] ===== {len(self.failures)} failure(s), {len(self.warnings)} warning(s) =====")
        for f in self.failures:
            log.info(f"[{self.action}]   FAIL {f}")
        for w in self.warnings:
            log.info(f"[{self.action}]   WARN {w}")
        if self.failures and not warn_only:
            scan = f"SCAN PROBLEMS: {self.scan_headline()}; " if self.scan else ""
            raise SystemExit(f"{self.action}: {scan}{len(self.failures)} failure(s)")


# ====================================================================== cluster REST

class Cluster:
    def __init__(self, host, username, password, tls=False):
        self.host = host.split(":")[0]
        self.auth = (username, password)
        self.scheme = "https" if tls else "http"
        self.mgmt_port = 18091 if tls else 8091
        self.query_port = 18093 if tls else 8093
        self.index_port = 19102 if tls else 9102
        self._query_nodes, self._query_nodes_at = None, 0
        self._lock = threading.Lock()

    def mgmt(self, method, path, host=None, timeout=60, **kwargs):
        url = f"{self.scheme}://{host or self.host}:{self.mgmt_port}{path}"
        return requests.request(method, url, auth=self.auth, timeout=timeout, verify=False, **kwargs)

    def default_query_host(self):
        """-n when it runs the query service, else the first active query node: the test passes the orchestrator,
        a data-only node, as -n."""
        nodes = self.query_nodes()
        return self.host if self.host in nodes else nodes[0]

    def query(self, statement, host=None, timeout=300, params=None, session=None):
        """Returns (ok, rows, body, elapsed_s). Never raises."""
        url = f"{self.scheme}://{host or self.default_query_host()}:{self.query_port}/query/service"
        payload = {"statement": statement, "timeout": f"{timeout}s", "scan_consistency": "request_plus"}
        payload.update(params or {})
        start = time.perf_counter()
        try:
            response = (session or requests).post(url, json=payload, auth=self.auth, timeout=timeout + 15,
                                                  verify=False)
            body = response.json()
        except requests.exceptions.Timeout as e:
            return False, [], {"status": "timeout", "errors": [{"code": "client_timeout", "msg": str(e)[:300]}]}, \
                time.perf_counter() - start
        except (requests.exceptions.RequestException, ValueError) as e:
            return False, [], {"status": "error", "errors": [{"code": "connection", "msg": str(e)[:300]}]}, \
                time.perf_counter() - start
        ok = response.status_code == 200 and body.get("status") == "success"
        return ok, body.get("results", []), body, time.perf_counter() - start

    @staticmethod
    def errors(body):
        return " | ".join(f"{e.get('code')}: {e.get('msg')}" for e in (body or {}).get("errors", []))

    @staticmethod
    def error_codes(body):
        return {e.get("code") for e in (body or {}).get("errors", [])}

    def nodes(self):
        response = self.mgmt("GET", "/pools/default")
        response.raise_for_status()
        return response.json().get("nodes", [])

    def service_nodes(self, service):
        return [n["hostname"].rsplit(":", 1)[0].strip("[]") for n in self.nodes()
                if service in n.get("services", []) and n.get("clusterMembership") == "active"]

    def query_nodes(self, refresh_s=30):
        with self._lock:
            if self._query_nodes is None or now_ts() - self._query_nodes_at > refresh_s:
                try:
                    self._query_nodes = self.service_nodes("n1ql") or [self.host]
                except (requests.exceptions.RequestException, ValueError):
                    self._query_nodes = self._query_nodes or [self.host]
                self._query_nodes_at = now_ts()
            return self._query_nodes

    def rebalance_running(self):
        try:
            r = self.mgmt("GET", "/pools/default/rebalanceProgress", timeout=30)
            return r.ok and r.json().get("status") == "running"
        except (requests.exceptions.RequestException, ValueError):
            return False

    def indexer_stats(self, node):
        """Raw /api/v1/stats of one index node, or None when it does not answer."""
        url = f"{self.scheme}://{node}:{self.index_port}/api/v1/stats"
        try:
            r = requests.get(url, auth=self.auth, timeout=60, verify=False)
            return r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            return None

    def flat_node_stats(self, node):
        """The indexer's flat /stats of one index node (node-wide keys at the top level), or None."""
        url = f"{self.scheme}://{node}:{self.index_port}/stats?skipEmpty=true&partition=false"
        try:
            r = requests.get(url, auth=self.auth, timeout=60, verify=False)
            return r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            return None

    def local_index_metadata(self, node):
        """/getLocalIndexMetadata of one index node (its topologies, with the shardIds of every instance) or None."""
        url = f"{self.scheme}://{node}:{self.index_port}/getLocalIndexMetadata"
        try:
            r = requests.get(url, auth=self.auth, timeout=60, verify=False)
            return r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            return None

    def query_vitals(self, node):
        """/admin/vitals of one query node (uptime, memory.usage, memory.system, ...) or None."""
        try:
            r = requests.get(f"{self.scheme}://{node}:{self.query_port}/admin/vitals", auth=self.auth, timeout=30,
                             verify=False)
            return r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            return None

    def index_status(self):
        r = self.mgmt("GET", "/indexStatus", timeout=60)
        r.raise_for_status()
        return r.json().get("indexes", [])


# ====================================================================== dataset

class Dataset:
    def __init__(self, name, bucket, datasets_dir):
        root = os.path.join(datasets_dir, name)
        if not os.path.isdir(root):
            have = sorted(os.listdir(datasets_dir)) if os.path.isdir(datasets_dir) else []
            raise SystemExit(f"dataset '{name}' not found under {datasets_dir}: {have}")
        self.name, self.bucket = name, bucket
        self.meta = load_yaml(os.path.join(root, "dataset.yml"))
        self.index_spec = load_yaml(os.path.join(root, "indexes.yml"))
        self.query_spec = load_yaml(os.path.join(root, "queries.yml"))
        self.slo_spec = load_yaml(os.path.join(root, "slo.yml"))
        self.scope = self.meta["scope"]
        self.keyspaces = dict(self.meta["keyspaces"])
        self.default_keyspace = self.meta.get("default_keyspace") or next(iter(self.keyspaces))
        self.oracle = self.meta.get("oracle")
        self.ryw = self.meta.get("ryw")
        # {role: [field, ...]}: every document wait_for_docs samples must have these top-level fields
        self.doc_fields = self.meta.get("doc_fields", {})
        self.indexes = self.index_spec.get("indexes", [])
        self.default_index_keyspaces = self.index_spec.get("default_keyspaces", [self.default_keyspace])
        self.primary = self.index_spec.get("primary", [])
        self.ddl_churn = self.index_spec.get("ddl_churn", [])
        self.lifecycle = self.index_spec.get("lifecycle", [])
        self.queries = self.query_spec.get("queries", [])
        self.params = self.query_spec.get("params", {})
        for q in self.queries:
            # "keyspaces: [a, b, ...]" runs the query on one of them per execution (the same indexes on many
            # collections); "keyspace: a" on one
            q["roles"] = list(q.get("keyspaces") or [q.get("keyspace", self.default_keyspace)])
            q["keyspace"] = q["roles"][0]
        for role in [r for q in self.queries for r in q["roles"]] + \
                [r for i in self.indexes for r in self.index_keyspaces(i)]:
            if role not in self.keyspaces:
                raise SystemExit(f"{name}: keyspace role '{role}' is not in dataset.yml keyspaces")

    @property
    def tag(self):
        return f"{self.name}@{self.bucket}"

    def ks(self, role):
        return f"`{self.bucket}`.`{self.scope}`.`{self.keyspaces[role]}`"

    def index_keyspaces(self, idx):
        return idx.get("keyspaces", self.default_index_keyspaces)

    def indexes_on(self, role):
        return [i for i in self.indexes if role in self.index_keyspaces(i)]

    def index_names(self):
        return sorted({i["name"] for i in self.indexes} | ({"#primary"} if self.primary else set()))

    def slo(self, profile=None):
        merged = dict(self.slo_spec.get("default", {}))
        if profile:
            profiles = self.slo_spec.get("profiles", {})
            if profile not in profiles:
                raise SystemExit(f"slo profile '{profile}' not in {self.name}/slo.yml: {sorted(profiles)}")
            merged.update(profiles[profile])
        return merged

    def select_queries(self, ids="", roles=""):
        queries = self.queries
        if ids:
            wanted = set(ids.split(","))
            unknown = wanted - {q["id"] for q in queries}
            if unknown:
                raise SystemExit(f"unknown query ids: {sorted(unknown)}")
            queries = [q for q in queries if q["id"] in wanted]
        if roles:
            wanted = set(roles.split(","))
            queries = [q for q in queries if wanted & set(q["roles"])]
        return queries

    def with_clause(self, num_replica, extra=None):
        w = {"defer_build": True, "num_replica": num_replica}
        w.update(extra or {})
        return "WITH " + json.dumps(w)


class ParamSource:
    """Fills a query's $parameters. Sampled parameters are read from their keyspace and refreshed periodically;
    a refresh that comes back empty keeps the previous values (e.g. while a flushed bucket is reloaded)."""

    def __init__(self, cluster, dataset, role_map=None, refresh_s=600, rng=None):
        self.cluster, self.dataset, self.refresh_s = cluster, dataset, refresh_s
        self.role_map = role_map or {}
        self.rng = rng or random.Random()
        self.samples, self.sampled_at, self.lock = {}, 0, threading.Lock()

    def _role(self, spec):
        role = spec.get("keyspace", self.dataset.default_keyspace)
        return self.role_map.get(role, role)

    def refresh(self, force=False):
        with self.lock:
            if not force and self.sampled_at and now_ts() - self.sampled_at < self.refresh_s:
                return
            for name, spec in self.dataset.params.items():
                if "sample" not in spec:
                    continue
                stmt = spec["sample"].replace("{ks}", self.dataset.ks(self._role(spec)))
                ok, rows, body, _ = self.cluster.query(stmt, timeout=120, params={"scan_consistency": "not_bounded"})
                values = [r for r in rows if r is not None] if ok else []
                if values:
                    self.samples[name] = values
                elif name not in self.samples:
                    log.warning(f"[params] sample for ${name} returned nothing "
                                f"({self.cluster.errors(body) if not ok else 'no rows'}); using defaults")
                    self.samples[name] = list(spec.get("default", []))
            self.sampled_at = now_ts()

    def value(self, name, rng=None):
        spec = self.dataset.params.get(name)
        if spec is None:
            raise KeyError(f"no parameter definition for ${name}")
        r = rng or self.rng
        if "sample" in spec:
            self.refresh()
            values = self.samples.get(name) or spec.get("default", [])
            return r.choice(values) if values else None
        if "list" in spec:
            of, n = spec["list"]["of"], int(spec["list"]["n"])
            out, seen = [], set()
            for _ in range(n * 3):
                v = self.value(of, r)
                key = json.dumps(v, sort_keys=True)
                if v is not None and key not in seen:
                    seen.add(key)
                    out.append(v)
                    if len(out) == n:
                        break
            return out
        if "choice" in spec:
            return r.choice(spec["choice"])
        if "int" in spec:
            v = r.randint(*spec["int"])
            return spec["fmt"] % v if "fmt" in spec else v
        if "float" in spec:
            return round(r.uniform(*spec["float"]), 4)
        raise KeyError(f"parameter ${name} has no generator: {spec}")

    def for_statement(self, stmt, rng=None):
        r = rng or self.rng
        out = {}
        for name in sorted(set(PARAM_RE.findall(stmt))):
            if name in out:
                continue
            base = name.rsplit("_", 1)[0] if name.endswith(("_from", "_to")) else None
            spec = self.dataset.params.get(base) if base else None
            if spec and "date_range" in spec:
                dr = spec["date_range"]
                start, end = date.fromisoformat(dr["start"]), date.fromisoformat(dr["end"])
                span = int(dr.get("span_days", 7))
                first = start + timedelta(days=r.randint(0, max(0, (end - start).days - span)))
                out[f"{base}_from"] = first.isoformat()
                out[f"{base}_to"] = (first + timedelta(days=span)).isoformat()
                continue
            out[name] = self.value(name, r)
        return out


# ====================================================================== plan checks

def walk_plan(plan):
    """Returns scans [(op, index, covered, group_aggs)], fetch count, primary/sequential scans."""
    scans, primaries, fetches = [], [], [0]

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        op = node.get("#operator", "")
        if op in SCAN_OPS:
            scans.append((op, node.get("index", ""), bool(node.get("covers")), bool(node.get("index_group_aggs"))))
        elif op.startswith("PrimaryScan"):
            primaries.append(node.get("index", "#primary") or "#primary")
        elif op == "Fetch":
            fetches[0] += 1
        for value in node.values():
            if isinstance(value, (dict, list)):
                walk(value)

    walk(plan)
    return scans, fetches[0], primaries


def explain_violations(plan, expect):
    expect = expect or {}
    scans, fetches, primaries = walk_plan(plan)
    problems = []
    if primaries:
        problems.append(f"primary/sequential scan: {primaries}")
    # index: the plan must scan at least one of these; also: may be scanned next to them (an IntersectScan the
    # rule-based planner builds), but never instead of them
    expected, used = set(expect.get("index", [])), {s[1] for s in scans}
    allowed = expected | set(expect.get("also", []))
    churn = {u for u in used if u.startswith("churn_")}  # ddl_churn indexes are valid choices while they exist
    used -= churn
    if not scans:
        problems.append("no index scan in the plan")
    elif expected and used:
        if used - allowed:
            problems.append(f"unexpected index {sorted(used - allowed)} (allowed {sorted(allowed)})")
        if not used & expected:
            problems.append(f"none of the expected indexes {sorted(expected)} used (used {sorted(used)})")
    if expect.get("covered") and fetches:
        problems.append("expected a covered plan but it fetches documents")
    if expect.get("group_aggs") and not any(s[3] for s in scans):
        problems.append("expected GROUP BY/aggregates pushed to the index (no index_group_aggs)")
    return problems


def runtime_violations(profile, expect):
    """Problems visible in profile=phases phaseOperators of one execution."""
    if not profile:
        return []
    ops = profile.get("phaseOperators") or {}
    problems = []
    prim = [k for k in ops if k.lower().startswith("primaryscan")]
    if prim:
        problems.append(f"primary/sequential scan at runtime: {prim}")
    if not any(k.lower().startswith(("indexscan", "indexcountscan")) for k in ops):
        problems.append(f"no index scan at runtime: {sorted(ops)}")
    if (expect or {}).get("covered") and ops.get("fetch"):
        problems.append("expected covered, fetched documents at runtime")
    return problems


GSI_SCAN_PREFIXES = ("IndexScan", "PrimaryScan", "IndexCountScan", "IndexCountDistinctScan", "IndexFtsSearch")


def gsi_scans(node, found=None):
    """Every GSI scan operator in an executionTimings tree (also under DistinctScan / UnionScan / subqueries)."""
    found = [] if found is None else found
    if isinstance(node, dict):
        if str(node.get("#operator", "")).startswith(GSI_SCAN_PREFIXES) and node.get("using", "gsi") == "gsi":
            found.append(node)
        for v in node.values():
            gsi_scans(v, found)
    elif isinstance(node, list):
        for v in node:
            gsi_scans(v, found)
    return found


def index_stats_problem(stats):
    """The scan report of one scan (#indexStats), as query_manager validates it."""
    if not stats:
        return "no #indexStats (scan report missing)"
    if not isinstance(stats.get("defn"), list):
        return f"defn is not a list: {stats.get('defn')!r}"
    if not isinstance(stats.get("num_scans"), int) or stats["num_scans"] <= 0:
        return f"num_scans {stats.get('num_scans')!r} is not a positive integer"
    # 8.5 leaves zero values out: a scan that returns no rows carries srvr_total_counts {}, a scan that did not
    # wait has no srvr_avg_ns.wait (seen in run 844 on scalar scans)
    for key, required, optional in (("srvr_avg_ns", ("scan", "total"), ("wait",)),
                                    ("srvr_total_counts", (), ("bytesRead", "rowsReturn", "rowsScan"))):
        group = stats.get(key)
        if not isinstance(group, dict):
            return f"{key} missing"
        for f in required + optional:
            v = group.get(f, 0 if f in optional else None)
            if not isinstance(v, (int, float)) or v < 0:
                return f"{key}.{f} {group.get(f)!r} is not a number >= 0"
    return None


def scan_report_problems(profile, waited=True):
    """profile=timings of one execution: every GSI scan that ran must carry a valid scan report (#indexStats).
    A scan with no #stats never ran (the inner side of a join whose outer side matched nothing): no report.
    The indexer sends the report after the rows, and without scanreport_wait the query service only includes it
    if it has already arrived (run 844: about 5% of partitioned BHIVE scans under load, none with a 15s wait), so a
    missing report only counts with waited=True; a report that is there is always validated."""
    timings = (profile or {}).get("executionTimings")
    if not timings:
        return ["no executionTimings in profile=timings"]
    scans = gsi_scans(timings)
    if not scans:
        return ["no GSI scan operator in executionTimings"]
    out = []
    for scan in scans:
        stats = scan.get("#indexStats")
        if not scan.get("#stats") or (not stats and not waited):
            continue
        problem = index_stats_problem(stats)
        if problem:
            out.append(f"{scan.get('#operator')} on {scan.get('index')}: {problem}")
    return out


# ====================================================================== setup actions

def reset_state(cluster, ds, args):
    if os.path.isdir(args.state_dir):
        shutil.rmtree(args.state_dir)
    os.makedirs(os.path.join(args.state_dir, "lanes"), exist_ok=True)
    log.info(f"[reset_state] {args.state_dir} cleared")


def setup_collections(cluster, ds, args):
    checks = Checks("setup_collections")
    base = f"/pools/default/buckets/{ds.bucket}/scopes"
    r = cluster.mgmt("POST", base, data={"name": ds.scope})
    if not r.ok and "already exists" not in r.text.lower():
        checks.fail(f"create scope {ds.scope}: {r.status_code} {r.text[:200]}")
    for coll in ds.keyspaces.values():
        r = cluster.mgmt("POST", f"{base}/{ds.scope}/collections", data={"name": coll})
        if not r.ok and "already exists" not in r.text.lower():
            checks.fail(f"create collection {ds.scope}.{coll}: {r.status_code} {r.text[:200]}")
    checks.report()
    wanted = set(ds.keyspaces.values())
    deadline = now_ts() + args.timeout
    stmt = 'SELECT RAW k.name FROM system:keyspaces AS k WHERE k.`bucket` = $b AND k.`scope` = $s'
    pending = set(cluster.query_nodes(refresh_s=0))
    while pending and now_ts() < deadline:
        for node in sorted(pending):
            ok, rows, _, _ = cluster.query(stmt, host=node, timeout=30, params={"$b": ds.bucket, "$s": ds.scope})
            if ok and wanted <= set(rows):
                pending.discard(node)
        if pending:
            time.sleep(2)
    if pending:
        raise SystemExit(f"setup_collections: query nodes {sorted(pending)} still do not see "
                         f"{ds.scope}.{sorted(wanted)} after {args.timeout}s")
    log.info(f"[setup_collections] {ds.bucket}.{ds.scope}.{sorted(wanted)} visible on every query node")


def collection_counts(cluster, ds):
    """{role: item count}. COUNT(*) without a WHERE clause is answered from the keyspace count (CountScan),
    so it needs no index."""
    out = {}
    for role in ds.keyspaces:
        ok, rows, _, _ = cluster.query(f"SELECT RAW COUNT(*) FROM {ds.ks(role)}", timeout=120,
                                       params={"scan_consistency": "not_bounded"})
        out[role] = rows[0] if ok and rows else 0
    return out


def doc_shape_problem(cluster, ds, role, sample=20):
    """None when the sampled documents of role all have dataset.yml doc_fields[role], else what is wrong. A loader
    that falls back to another template (run 844: a stale magmaloader image wrote DocLoader Person documents into
    the PolymorphicDoc collections) loads the right count, so the count alone does not catch it. No index needed:
    without a WHERE clause the query is a sequential scan. An unreadable sample is not treated as a problem."""
    want = ds.doc_fields.get(role)
    if not want:
        return None
    ok, rows, body, _ = cluster.query(f"SELECT RAW OBJECT_NAMES(d) FROM {ds.ks(role)} AS d LIMIT {sample}",
                                      timeout=120, params={"scan_consistency": "not_bounded"})
    if not ok or not rows:
        log.warning(f"[wait_for_docs] {ds.tag} {role}: could not sample documents ({cluster.errors(body)[:200]}); "
                    f"shape not checked")
        return None
    bad = [names for names in rows if not set(want) <= set(names or [])]
    if not bad:
        return None
    return (f"{role}: {len(bad)} of {len(rows)} sampled documents lack {sorted(set(want) - set(bad[0] or []))} "
            f"(fields of one: {sorted(bad[0] or [])}): the loader wrote another document template")


def wait_for_docs(cluster, ds, args):
    """Barrier after loads that run in parallel: every listed keyspace reaches its count. As soon as a keyspace has
    documents, a sample is checked against dataset.yml doc_fields (fails at once on the wrong document template)."""
    expect = dict(item.split("=") for item in args.expect.split(",") if item)
    deadline = now_ts() + args.timeout
    shape_checked = set()
    while True:
        counts = collection_counts(cluster, ds)
        for role in expect:
            if role not in shape_checked and counts.get(role, 0) >= 100:
                shape_checked.add(role)
                problem = doc_shape_problem(cluster, ds, role)
                if problem:
                    raise SystemExit(f"wait_for_docs: {ds.tag} {problem}")
        short = {r: (counts.get(r, 0), int(n)) for r, n in expect.items() if counts.get(r, 0) < int(n)}
        if not short:
            log.info(f"[wait_for_docs] {ds.tag}: {counts}")
            return
        if now_ts() > deadline:
            raise SystemExit(f"wait_for_docs: after {args.timeout}s (have, want): {short}")
        log.info(f"[wait_for_docs] waiting (have, want): {short}")
        time.sleep(30)


def read_index_states(cluster, ds, role):
    """{name: state} of the indexes on role; None when system:indexes could not be read."""
    stmt = ('SELECT i.name, i.state FROM system:indexes AS i WHERE i.bucket_id = $b AND i.scope_id = $s '
            'AND i.keyspace_id = $c AND i.`using` = "gsi"')
    params = {"$b": ds.bucket, "$s": ds.scope, "$c": ds.keyspaces[role], "scan_consistency": "not_bounded"}
    ok, rows, _, _ = cluster.query(stmt, timeout=60, params=params)
    return {r["name"]: r.get("state") for r in rows} if ok else None


def index_states(cluster, ds, role):
    return read_index_states(cluster, ds, role) or {}


def errored_indexes(cluster, ds, role, names):
    """Names whose /indexStatus status is Error (system:indexes shows those as "deferred")."""
    try:
        status = cluster.index_status()
    except (requests.exceptions.RequestException, ValueError):
        return set()
    return {str(i.get("index", "")).split(" (replica")[0] for i in status
            if i.get("bucket") == ds.bucket and i.get("scope") == ds.scope
            and i.get("collection") == ds.keyspaces[role] and i.get("status") == "Error"} & set(names)


def wait_online(cluster, ds, role, names, timeout, error_grace_s=60):
    """{} once every index is online, else {name: state}; an index in Error (/indexStatus) for error_grace_s
    ends the wait early as "error" instead of waiting out the timeout."""
    deadline, states, errored_since = now_ts() + timeout, {}, {}
    while now_ts() < deadline:
        states = index_states(cluster, ds, role) or states
        if all(states.get(n) == "online" for n in names):
            return {}
        pending = [n for n in names if states.get(n) != "online"]
        errored = errored_indexes(cluster, ds, role, pending)
        errored_since = {n: errored_since.get(n, now_ts()) for n in errored}
        if errored and all(now_ts() - t >= error_grace_s for t in errored_since.values()) and \
                set(errored) == set(pending):
            return {n: "error (/indexStatus Error)" for n in pending}
        time.sleep(5)
    return {n: states.get(n, "missing") for n in names if states.get(n) != "online"}


def build_deferred(cluster, ds, role, names, attempts=60):
    """BUILD the deferred ones among names; retries while a rebalance/another build blocks it or system:indexes cannot
    be read, and looks again a few times for a name that is not listed yet. None, or the last error."""
    ks, err, looks = ds.ks(role), None, 3
    for _ in range(attempts):
        states = read_index_states(cluster, ds, role)
        if states is None:  # not "nothing is deferred": returning here would leave the indexes unbuilt
            err = "system:indexes could not be read"
        else:
            deferred = [n for n in names if states.get(n) == "deferred"]
            ok, body = True, {}
            if deferred:
                ok, _, body, _ = cluster.query(f"BUILD INDEX ON {ks}({', '.join(f'`{n}`' for n in deferred)})",
                                               timeout=600)
            if ok:
                err = None
                missing = [n for n in names if n not in states]
                if not missing or not looks:
                    return None
                looks -= 1
                log.info(f"[build] {ds.tag} {role}: not listed yet, looking again: {missing}")
                time.sleep(20)
                continue
            err = cluster.errors(body) or "BUILD INDEX failed without an error message"
        log.warning(f"[build] {ds.tag} {role}: {err[:300]}")
        time.sleep(20)
    return err


RETRIED_CREATE_HINTS = ("will be retried in background", "index creation will be retried")


def wait_defined(cluster, ds, role, name, timeout=600):
    """True once system:indexes lists name on role (an index whose CREATE the server retries in the background)."""
    deadline = now_ts() + timeout
    while now_ts() < deadline:
        if name in index_states(cluster, ds, role):
            return True
        time.sleep(10)
    return False


def create_indexes(cluster, ds, args):
    checks = Checks("create_indexes")
    roles = args.keyspaces.split(",") if args.keyspaces else list(ds.keyspaces)
    for role in roles:
        ks, names = ds.ks(role), []
        todo = [(idx["name"], idx["ddl"].replace("{ks}", ks)
                 .replace("{with}", ds.with_clause(args.num_replica, idx.get("with")))) for idx in ds.indexes_on(role)]
        if role in ds.primary:
            todo.append(("#primary", f"CREATE PRIMARY INDEX ON {ks} {ds.with_clause(args.num_replica)}"))
        for name, ddl in todo:
            for _ in range(40):
                ok, _, body, _ = cluster.query(ddl, timeout=300)
                err = cluster.errors(body)
                # refused, not failed: an indexer is down (random_indexer_kills runs during the builds), a
                # rebalance or another CREATE is in progress. RETRIED_CREATE_HINTS are handled below.
                if ok or "already exist" in err.lower() or any(h in err.lower() for h in RETRIED_CREATE_HINTS) \
                        or not any(h in err.lower() for h in REBALANCE_DDL_HINTS):
                    break
                log.warning(f"[create] {ds.tag} {role}: {name} refused, retrying in 15s: {err[:200]}")
                time.sleep(15)
            if ok or "already exist" in err.lower():
                names.append(name)
            elif any(h in err.lower() for h in RETRIED_CREATE_HINTS):
                # run 846: "Encountered transient error. Index creation will be retried in background ... Shard with
                # alternateId ... not matching group or config" after bucket6.life was dropped and recreated. The
                # server did create it, deferred; leaving it out of the BUILD below left it Created for 30 hours
                if wait_defined(cluster, ds, role, name):
                    checks.warn(f"{role}: {name}: CREATE retried in the background by the server, building it "
                                f"with the rest: {err[:300]}")
                    names.append(name)
                else:
                    checks.fail(f"{role}: {name}: CREATE was to be retried in the background, but the index "
                                f"did not appear in 600s: {err}")
            else:
                checks.fail(f"{role}: {name}: {err}")
        if not names:
            continue
        if args.no_wait:
            log.info(f"[create_indexes] {ds.tag} {role}: created {names}, not waiting (--no_wait)")
            continue
        start = now_ts()
        err = build_deferred(cluster, ds, role, names)
        if err:
            checks.fail(f"{role}: BUILD INDEX kept failing: {err}")
        not_online = wait_online(cluster, ds, role, names, args.build_timeout)
        if not_online:
            checks.fail(f"{role}: not online after {args.build_timeout}s: {not_online}")
        else:
            log.info(f"[create_indexes] {ds.tag} {role}: {len(names)} indexes online, build took {now_ts() - start:.0f}s")
    checks.report()


def indexes_ready(cluster, ds, args):
    """A pure check, for datasets the health checks leave out (bucket6): every dataset index listed in /indexStatus
    must be Ready, and every indexer Active, within --timeout. Nothing is built or repaired, so an index stuck in
    Created or Error fails here instead of going unnoticed."""
    checks = Checks(f"indexes_ready:{ds.tag}")
    deadline = now_ts() + args.timeout
    problems = not_ready(cluster, [ds])
    while problems and now_ts() < deadline:
        time.sleep(10)
        problems = not_ready(cluster, [ds])
    for p in problems[:10]:
        checks.fail(f"not ready after {args.timeout}s: {p}")
    if not problems:
        log.info(f"[indexes_ready] {ds.tag}: every index Ready")
    checks.report()


def wait_indexes(cluster, ds, args):
    """Build what is deferred and wait until every dataset index on --keyspaces is online (e.g. indexes created
    with train_list_wait on an empty collection, once the data is there)."""
    checks = Checks("wait_indexes")
    roles = args.keyspaces.split(",") if args.keyspaces else list(ds.keyspaces)
    for role in roles:
        names = [i["name"] for i in ds.indexes_on(role)] + (["#primary"] if role in ds.primary else [])
        if not names:
            continue
        start = now_ts()
        err = build_deferred(cluster, ds, role, names)
        if err:
            checks.fail(f"{role}: BUILD INDEX kept failing: {err}")
        not_online = wait_online(cluster, ds, role, names, args.build_timeout)
        if not_online:
            checks.fail(f"{role}: not online after {args.build_timeout}s: {not_online}")
        else:
            log.info(f"[wait_indexes] {ds.tag} {role}: {len(names)} indexes online after {now_ts() - start:.0f}s")
    checks.report()


def drop_indexes(cluster, ds, args):
    checks = Checks("drop_indexes")
    roles = args.keyspaces.split(",") if args.keyspaces else list(ds.keyspaces)
    for role in roles:
        ks = ds.ks(role)
        stmts = [f"DROP INDEX `{i['name']}` ON {ks}" for i in ds.indexes_on(role)]
        stmts += [f"DROP PRIMARY INDEX ON {ks}"] if role in ds.primary else []
        for stmt in stmts:
            ok, _, body, _ = cluster.query(stmt, timeout=300)
            if not ok and "not found" not in cluster.errors(body).lower():
                checks.fail(f"{stmt}: {cluster.errors(body)}")
    checks.report()


# ====================================================================== plans and oracle

def validate_plans(cluster, ds, args):
    checks = Checks(f"validate_plans:{ds.tag}")
    params = ParamSource(cluster, ds, rng=random.Random(args.seed))
    rows = []
    for q in ds.select_queries(args.queries, args.keyspaces):
        for role in q["roles"]:
            qid = q["id"] if len(q["roles"]) == 1 else f"{q['id']}@{role}"
            stmt = q["stmt"].replace("{ks}", ds.ks(role))
            values = {f"${k}": v for k, v in params.for_statement(stmt).items()}
            ok, res, body, _ = cluster.query("EXPLAIN " + stmt, timeout=120, params=values)
            if not ok:
                checks.fail(f"{qid}: EXPLAIN failed: {cluster.errors(body)[:300]}")
                rows.append((qid, "-", "EXPLAIN failed"))
                continue
            plan = res[0].get("plan", res[0]) if res else {}
            scans, _, _ = walk_plan(plan)
            problems = explain_violations(plan, q.get("expect"))
            for p in problems:
                checks.fail(f"{qid}: {p}")
            rows.append((qid, ",".join(sorted({s[1] for s in scans})) or "-", "; ".join(problems) or "ok"))
    print_table(["query", "indexes scanned", "result"], rows)
    checks.report()


def normalize(value):
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    return value


def values_close(x, y):
    if isinstance(x, dict) and isinstance(y, dict):
        return x.keys() == y.keys() and all(values_close(x[k], y[k]) for k in x)
    if isinstance(x, list) and isinstance(y, list):
        return len(x) == len(y) and all(values_close(i, j) for i, j in zip(x, y))
    nums = (int, float)
    if isinstance(x, nums) and isinstance(y, nums) and not isinstance(x, bool) and not isinstance(y, bool):
        if isinstance(x, int) and isinstance(y, int):
            return x == y
        return math.isclose(x, y, rel_tol=1e-9, abs_tol=1e-6)
    return x == y


def rows_equal(a, b, ordered):
    def key(r):
        return json.dumps(normalize(r), sort_keys=True, ensure_ascii=False)
    if len(a) != len(b):
        return False
    if not ordered:
        a, b = sorted(a, key=key), sorted(b, key=key)
    return all(values_close(x, y) for x, y in zip(a, b))


def oracle_pairs(ds, args):
    """[(keyspace role queried, role whose queries it runs)]: the oracle keyspace mirroring another one, or with
    oracle.in_place every keyspace (--keyspaces) against its own queries."""
    if ds.oracle.get("in_place"):
        roles = args.keyspaces.split(",") if args.keyspaces else list(ds.keyspaces)
        return [(r, r) for r in roles]
    return [(ds.oracle["keyspace"], ds.oracle["mirrors"])]


def run_oracle(cluster, ds, role, mirrors, args, checks, rows_out):
    """The queries of keyspace `mirrors` on keyspace `role`, through the indexes and through #primary (which
    fetches every document), oracle_runs times each with sampled parameters; mismatches go to checks."""
    params = ParamSource(cluster, ds, role_map={mirrors: role} if mirrors != role else None,
                         rng=random.Random(args.seed))
    ks = ds.ks(role)
    for q in ds.select_queries(args.queries):
        if mirrors not in q["roles"] or q.get("oracle") is False or VECTOR_FN_RE.search(q["stmt"]):
            continue
        qid = q["id"] if role == mirrors and len(ds.keyspaces) == 1 or not ds.oracle.get("in_place") else \
            f"{q['id']}@{role}"
        stmt = q["stmt"].replace("{ks}", ks)
        # a query pinned with its own USE INDEX loses that hint here: two USE INDEX clauses are a syntax error
        unpinned = USE_INDEX_RE.sub("", q["stmt"])
        reference = KS_ALIAS_RE.sub(lambda m: f"{ks} AS {m.group(1)} USE INDEX (`#primary` USING GSI)", unpinned)
        mismatches, empty_both, errors = 0, 0, 0
        for _ in range(args.oracle_runs):
            values = {f"${k}": v for k, v in params.for_statement(stmt).items()}
            ok1, got, body1, _ = cluster.query(stmt, timeout=args.query_timeout or 300, params=values)
            ok2, want, body2, _ = cluster.query(reference, timeout=args.query_timeout or 300, params=values)
            if not ok1 or not ok2:
                errors += 1
                checks.fail(f"{qid}: {'index' if not ok1 else 'reference'} query failed {values}: "
                            f"{cluster.errors(body1 if not ok1 else body2)[:300]}")
                continue
            if not want and not got:
                empty_both += 1
            if not rows_equal(got, want, q.get("ordered", False)):
                mismatches += 1
                checks.fail(f"{qid}: index returned {len(got)} rows, primary {len(want)} for {values}; "
                            f"index {json.dumps(got[:3])[:300]} primary {json.dumps(want[:3])[:300]}")
        if empty_both == args.oracle_runs:
            checks.warn(f"{qid}: every run returned no rows on both sides; the parameters miss the data")
        rows_out.append((qid, args.oracle_runs, mismatches, errors, empty_both))


def oracle_check(cluster, ds, args):
    """Index results must match the primary index's on the oracle keyspace (see oracle_pairs). With
    --until_match_s, rerun until they match or that time is up (indexes still catching up, e.g. expirations)."""
    if not ds.oracle:
        log.info(f"[oracle_check] {ds.tag} has no oracle keyspace")
        return
    deadline = now_ts() + args.until_match_s
    attempt = 0
    while True:
        attempt += 1
        checks, rows_out = Checks(f"oracle_check:{ds.tag}"), []
        for role, mirrors in oracle_pairs(ds, args):
            run_oracle(cluster, ds, role, mirrors, args, checks, rows_out)
        if not checks.failures or now_ts() >= deadline:
            break
        log.info(f"[oracle_check] attempt {attempt}: {len(checks.failures)} mismatches/errors, retrying "
                 f"(until {iso(deadline)})")
        time.sleep(30)
    print_table(["query", "runs", "mismatches", "errors", "empty"], rows_out)
    checks.report()


def expiry_check(cluster, ds, args):
    """Documents with a TTL must leave the indexes: wait until the latest TTL in the keyspace has passed, check
    documents did expire (fewer live documents than loaded), then oracle_check in place until every covered index
    scan matches the same query through #primary (which fetches, and KV returns no expired document)."""
    checks = Checks(f"expiry_check:{ds.tag}")
    role = (args.keyspaces or ds.default_keyspace).split(",")[0]
    ks = ds.ks(role)
    primary = f"{ks} AS d USE INDEX (`#primary` USING GSI)"
    ok, rows, body, _ = cluster.query(f"SELECT MAX(META(d).expiration) AS mx, COUNT(1) AS n FROM {primary}",
                                      timeout=600)
    if not ok or not rows:
        raise SystemExit(f"expiry_check: {ks}: {cluster.errors(body)[:300]}")
    latest, loaded = rows[0].get("mx") or 0, rows[0].get("n") or 0
    # --expect role=n: how many documents were loaded. Without it the live count now stands in for it, which
    # misses the documents that already expired (run 846: all 30% with a TTL were gone before the check ran)
    expected = int(dict(i.split("=") for i in args.expect.split(",") if i).get(role, 0)) if args.expect else 0
    if not latest:
        if expected and loaded < expected:
            log.info(f"[expiry_check] {ks}: no TTL left: {expected - loaded} of {expected} documents already "
                     f"expired before this check; checking the indexes dropped them")
            args.keyspaces, args.until_match_s = role, max(args.until_match_s, 1800)
            oracle_check(cluster, ds, args)
            return
        checks.fail(f"{ks}: none of the {loaded} documents has a TTL (was it loaded with --expiry_mode true?)")
        checks.report()
    loaded = max(loaded, expected)
    wait_s = latest + args.expiry_grace_s - now_ts()
    log.info(f"[expiry_check] {ks}: {loaded} documents, last TTL at {iso(latest)}; waiting {max(wait_s, 0):.0f}s")
    if wait_s > args.timeout:
        raise SystemExit(f"expiry_check: the last TTL in {ks} is {wait_s:.0f}s away, over --timeout {args.timeout}s")
    if wait_s > 0:
        time.sleep(wait_s)
    # fetching every document through #primary also makes KV expire the ones it still holds (DCP expirations)
    ok, rows, body, _ = cluster.query(f"SELECT RAW COUNT(1) FROM {primary} WHERE META(d).expiration >= 0",
                                      timeout=600)
    if not ok:
        raise SystemExit(f"expiry_check: {ks}: {cluster.errors(body)[:300]}")
    live = rows[0] if rows else 0
    log.info(f"[expiry_check] {ks}: {loaded} documents before, {live} live after the last TTL "
             f"({loaded - live} expired)")
    if live >= loaded:
        checks.fail(f"{ks}: no document expired ({loaded} before, {live} after the last TTL)")
    checks.report()
    args.keyspaces, args.until_match_s = role, max(args.until_match_s, 1800)
    oracle_check(cluster, ds, args)


# ---------------------------------------------------------------------- drop and recreate keyspaces
BUCKET_RECREATE_FIELDS = ("replicaNumber", "evictionPolicy", "storageBackend", "durabilityMinLevel",
                          "compressionMode", "maxTTL", "numVBuckets", "encryptionAtRestKeyId",
                          "encryptionAtRestDekRotationInterval", "encryptionAtRestDekLifetime")


def bucket_settings(cluster, bucket):
    """The settings a dropped bucket is recreated with (POST /pools/default/buckets form fields)."""
    r = cluster.mgmt("GET", f"/pools/default/buckets/{bucket}")
    r.raise_for_status()
    j = r.json()
    out = {"name": bucket, "bucketType": "couchbase" if j.get("bucketType") == "membase" else j.get("bucketType"),
           "ramQuota": int(j["quota"]["rawRAM"] // (1024 * 1024)),
           "flushEnabled": 1 if "flush" in (j.get("controllers") or {}) else 0}
    for k in BUCKET_RECREATE_FIELDS:
        if j.get(k) is not None and not (k == "encryptionAtRestKeyId" and j[k] in (-1, "-1")):
            out[k] = j[k]
    if "encryptionAtRestKeyId" not in out:
        out.pop("encryptionAtRestDekRotationInterval", None)
        out.pop("encryptionAtRestDekLifetime", None)
    return out


def leftover_indexes(cluster, bucket, scope=None, collections=None):
    """Index entries /indexStatus still lists for a dropped bucket / scope / collections."""
    left = []
    for i in cluster.index_status():
        if i.get("bucket") != bucket or (scope and i.get("scope") != scope) or \
                (collections and i.get("collection") not in collections):
            continue
        left.append(f"{i.get('bucket')}.{i.get('scope')}.{i.get('collection')}.{i.get('index')}")
    return left


def drop_keyspace(cluster, ds, args):
    """Drop --drop collection (--keyspaces roles), scope or bucket of the dataset, indexes included, and check
    the indexes go away (no metadata left in /indexStatus within --timeout). With --recreate (bucket only),
    create the bucket again with the same settings (RAM, storage, eviction, replicas, encryption at rest)."""
    checks = Checks(f"drop_keyspace:{ds.tag}")
    b, s = ds.bucket, ds.scope
    colls = None
    if args.drop == "collection":
        roles = args.keyspaces.split(",") if args.keyspaces else list(ds.keyspaces)
        colls = [ds.keyspaces[r] for r in roles]
        for c in colls:
            r = cluster.mgmt("DELETE", f"/pools/default/buckets/{b}/scopes/{s}/collections/{c}")
            if not r.ok:
                checks.fail(f"drop collection {b}.{s}.{c}: {r.status_code} {r.text[:200]}")
    elif args.drop == "scope":
        r = cluster.mgmt("DELETE", f"/pools/default/buckets/{b}/scopes/{s}")
        if not r.ok:
            checks.fail(f"drop scope {b}.{s}: {r.status_code} {r.text[:200]}")
    else:
        settings = bucket_settings(cluster, b)
        write_json_atomic(os.path.join(args.state_dir, f"bucket_{b}.json"), settings)
        log.info(f"[drop_keyspace] {b} settings saved for recreation: {settings}")
        r = cluster.mgmt("DELETE", f"/pools/default/buckets/{b}", timeout=300)
        if not r.ok:
            checks.fail(f"drop bucket {b}: {r.status_code} {r.text[:200]}")
        s = None
    what = f"{b}" + (f".{s}" if s else "") + (f".{colls}" if colls else "")
    start, deadline, left = now_ts(), now_ts() + args.timeout, []
    while now_ts() < deadline:
        try:
            left = leftover_indexes(cluster, b, s, colls)
        except (requests.exceptions.RequestException, ValueError) as e:
            left = [f"/indexStatus unavailable: {e}"]
        if not left:
            break
        time.sleep(5)
    if left:
        checks.fail(f"{len(left)} index entries still listed {args.timeout}s after dropping {what}: {left[:10]}")
    else:
        log.info(f"[drop_keyspace] {what} dropped, its indexes gone after {now_ts() - start:.0f}s")
    if args.drop == "bucket" and args.recreate:
        recreate_bucket(cluster, b, args, checks)
    checks.report()


def recreate_bucket(cluster, bucket, args, checks):
    settings = read_json(os.path.join(args.state_dir, f"bucket_{bucket}.json"))
    if not settings:
        checks.fail(f"no saved settings to recreate {bucket}")
        return
    deadline = now_ts() + args.timeout
    while now_ts() < deadline and cluster.mgmt("GET", f"/pools/default/buckets/{bucket}").status_code != 404:
        time.sleep(5)
    r = cluster.mgmt("POST", "/pools/default/buckets", data=settings, timeout=300)
    if not r.ok:
        checks.fail(f"recreate bucket {bucket} with {settings}: {r.status_code} {r.text[:300]}")
        return
    while now_ts() < deadline:
        r = cluster.mgmt("GET", f"/pools/default/buckets/{bucket}")
        nodes = r.json().get("nodes", []) if r.ok else []
        if nodes and all(n.get("status") == "healthy" for n in nodes) and \
                cluster.mgmt("GET", f"/pools/default/buckets/{bucket}/scopes").ok:
            log.info(f"[drop_keyspace] {bucket} recreated and healthy on {len(nodes)} nodes")
            return
        time.sleep(5)
    checks.fail(f"recreated bucket {bucket} not healthy after {args.timeout}s")


# ---------------------------------------------------------------------- backup / restore of index definitions
# The indexer's own backup API (what cbbackupmgr uses for index definitions): GET returns the definitions of a
# bucket's indexes, POST of the same document creates the ones that are missing.
def index_defs(doc):
    """Index definitions (dicts with defnId and name) anywhere in a backup document."""
    found = []
    if isinstance(doc, dict):
        if "defnId" in doc and "name" in doc:
            found.append(doc)
        for v in doc.values():
            found.extend(index_defs(v))
    elif isinstance(doc, list):
        for v in doc:
            found.extend(index_defs(v))
    return found


def strip_churn(doc):
    """The backup document without ddl_churn's indexes (churn_*): list entries holding only those go."""
    if isinstance(doc, dict):
        return {k: strip_churn(v) for k, v in doc.items()}
    if isinstance(doc, list):
        out = []
        for v in doc:
            defs = index_defs(v)
            if defs and all(str(d.get("name", "")).startswith("churn_") for d in defs):
                continue
            out.append(strip_churn(v))
        return out
    return doc


def def_key(d):
    # metadata[].definitions spell Scope/Collection; metadata[].topologies[].definitions spell scope/collection
    return (d.get("bucket"), d.get("Scope") or d.get("scope") or "_default",
            d.get("Collection") or d.get("collection") or "_default", d.get("name"))


def unique_defs(defs):
    """{def_key: definition}, preferring the full definition (numReplica, secExprs) over the topology entry of
    the same index, which carries neither."""
    out = {}
    for d in defs:
        k = def_key(d)
        if k not in out or ("numReplica" in d and "numReplica" not in out[k]):
            out[k] = d
    return out


def index_backup_url(cluster, bucket):
    node = cluster.service_nodes("index")[0]
    return f"{cluster.scheme}://{node}:{cluster.index_port}/api/v1/bucket/{bucket}/backup"


def backup_indexes(cluster, ds, args):
    """Save every bucket's index definitions (--buckets, ddl_churn's left out) as index_backup_<label>.json, with
    each index's full set of partition ids. The backup must hold every index /indexStatus lists for the bucket
    (churn_ and _system left out): restore_indexes compares against the backup, so an index the backup missed
    would never be noticed as lost."""
    checks = Checks("backup_indexes")
    out = {}
    layout = replica_partitions(cluster.index_status())
    for b in args.buckets.split(","):
        r = requests.get(index_backup_url(cluster, b), auth=cluster.auth, timeout=300, verify=False)
        body = r.json() if r.ok else {}
        if not r.ok or body.get("code") not in (None, "success"):
            checks.fail(f"{b}: backup failed: {r.status_code} {r.text[:300]}")
            continue
        result = strip_churn(body.get("result", body))
        # _system._query.ix_system_query belongs to Query (drop_all_indexes leaves it alone too)
        defs = {k: d for k, d in unique_defs(index_defs(result)).items() if k[1] != "_system"}
        keys = sorted(defs)
        if not keys:
            checks.fail(f"{b}: the backup holds no index definitions")
        live = {k for k in layout if k[0] == b}
        missing = sorted(live - set(defs))
        if missing:
            checks.fail(f"{b}: {len(missing)} indexes in /indexStatus are not in the backup: "
                        f"{['.'.join(k) for k in missing[:10]]}")
        parts = {k: sorted(set().union(*layout[k].values())) for k in live}
        out[b] = {"result": result, "indexes": [list(k) + [d.get("numReplica", 0)] for k, d in sorted(defs.items())],
                  "partitions": [{"identity": list(k), "partitions": v} for k, v in sorted(parts.items())]}
        log.info(f"[backup_indexes] {b}: {len(keys)} index definitions, {len(live)} indexes live, "
                 f"{sum(1 for v in parts.values() if len(v) > 1)} partitioned")
    write_json_atomic(os.path.join(args.state_dir, f"index_backup_{args.label}.json"), out)
    checks.report()


def gsi_indexes(cluster, buckets):
    """GSI indexes of the buckets from system:indexes. An index on a bucket's default collection has no bucket_id
    (keyspace_id is the bucket). The _system scope is left out: Query owns _system._query.ix_system_query and
    creates it again when it is dropped."""
    stmt = ('SELECT i.name, i.is_primary, i.state, i.bucket_id, i.scope_id, i.keyspace_id '
            'FROM system:indexes AS i WHERE i.`using` = "gsi" AND IFMISSING(i.bucket_id, i.keyspace_id) IN $bs '
            'AND IFMISSING(i.scope_id, "_default") != "_system"')
    ok, rows, body, _ = cluster.query(stmt, timeout=120, params={"$bs": buckets})
    if not ok:
        raise SystemExit(f"system:indexes: {cluster.errors(body)[:300]}")
    out = []
    for r in rows:
        nested = bool(r.get("bucket_id"))
        out.append({"name": r["name"], "primary": bool(r.get("is_primary")), "state": r.get("state"),
                    "bucket": r["bucket_id"] if nested else r["keyspace_id"],
                    "scope": r.get("scope_id") if nested else "_default",
                    "collection": r["keyspace_id"] if nested else "_default"})
    return out


def ks_of(i):
    return f"`{i['bucket']}`.`{i['scope']}`.`{i['collection']}`"


def drop_all_indexes(cluster, ds, args):
    """Drop every GSI index of --buckets and check none is left (system:indexes and /indexStatus)."""
    checks = Checks("drop_all_indexes")
    buckets = args.buckets.split(",")
    indexes = gsi_indexes(cluster, buckets)
    for i in indexes:
        stmt = f"DROP PRIMARY INDEX ON {ks_of(i)}" if i["primary"] and i["name"] == "#primary" else \
            f"DROP INDEX `{i['name']}` ON {ks_of(i)}"
        ok, _, body, _ = cluster.query(stmt, timeout=300)
        if not ok and "not found" not in cluster.errors(body).lower():
            checks.fail(f"{stmt}: {cluster.errors(body)[:300]}")
    deadline, left = now_ts() + args.timeout, []
    while now_ts() < deadline:
        left = [f"{i['bucket']}.{i['scope']}.{i['collection']}.{i['name']}" for i in gsi_indexes(cluster, buckets)]
        left += [x for b in buckets for x in leftover_indexes(cluster, b) if x.split(".")[1] != "_system"]
        if not left:
            break
        time.sleep(5)
    if left:
        checks.fail(f"{len(left)} indexes still listed {args.timeout}s after dropping them: {sorted(set(left))[:10]}")
    log.info(f"[drop_all_indexes] dropped {len(indexes)} indexes on {buckets}")
    checks.report()


def restore_indexes(cluster, ds, args):
    """Restore index_backup_<label>.json bucket by bucket, build what is deferred, wait until every restored
    index is online, then compare with the backup: every index back, on the same keyspace, same replica count,
    and all its replicas placed (/indexStatus)."""
    checks = Checks("restore_indexes")
    backup = read_json(os.path.join(args.state_dir, f"index_backup_{args.label}.json"))
    if not backup:
        raise SystemExit(f"no index backup {args.label}: run -a backup_indexes --label {args.label} first")
    buckets = [b for b in args.buckets.split(",") if b in backup] if args.buckets else list(backup)
    for b in buckets:
        r = requests.post(index_backup_url(cluster, b), auth=cluster.auth, json=backup[b]["result"], timeout=600,
                          verify=False)
        body = r.json() if r.ok else {}
        if not r.ok or body.get("code") not in (None, "success"):
            checks.fail(f"{b}: restore failed: {r.status_code} {r.text[:300]}")
    want = {tuple(x[:4]): x[4] for b in buckets for x in backup[b]["indexes"]}
    start, deadline = now_ts(), now_ts() + args.build_timeout
    states = {}
    while now_ts() < deadline:
        found = {(i["bucket"], i["scope"], i["collection"], i["name"]): i for i in gsi_indexes(cluster, buckets)}
        states = {k: (found[k]["state"] if k in found else "missing") for k in want}
        deferred = {}
        for k, st in states.items():
            if st in ("deferred", "created"):
                deferred.setdefault(ks_of(found[k]), []).append(k[3])
        for ks, names in deferred.items():
            ok, _, body, _ = cluster.query(f"BUILD INDEX ON {ks}({', '.join(f'`{n}`' for n in names)})", timeout=600)
            if not ok:
                log.warning(f"[restore_indexes] build on {ks}: {cluster.errors(body)[:200]}")
        if all(st == "online" for st in states.values()):
            break
        time.sleep(20)
    not_online = {".".join(k): st for k, st in states.items() if st != "online"}
    if not_online:
        checks.fail(f"{len(not_online)} restored indexes not online after {args.build_timeout}s: "
                    f"{dict(list(not_online.items())[:10])}")
    else:
        log.info(f"[restore_indexes] {len(want)} indexes restored and online after {now_ts() - start:.0f}s")
    placed = {}
    for i in cluster.index_status():
        k = (i.get("bucket"), i.get("scope"), i.get("collection"), index_base_name(i.get("index", "")))
        e = placed.setdefault(k, {"instances": 0, "num_replica": i.get("numReplica", 0) or 0})
        e["instances"] += 1
    for k, num_replica in sorted(want.items()):
        e = placed.get(k)
        if not e:
            checks.fail(f"{'.'.join(k)}: in the backup, not in /indexStatus after the restore")
        elif e["num_replica"] != num_replica:
            checks.fail(f"{'.'.join(k)}: num_replica {num_replica} in the backup, {e['num_replica']} restored")
        elif e["instances"] < num_replica + 1:
            checks.fail(f"{'.'.join(k)}: {e['instances']} instance(s) restored, num_replica {num_replica}")
    # every restored replica must hold every partition the index had at backup time (older backups: no check)
    expected = {tuple(p["identity"]): p["partitions"] for b in buckets for p in backup[b].get("partitions", [])}
    for x in partition_losses(expected, replica_partitions(cluster.index_status()))[:30]:
        checks.fail(f"after the restore: {x}")
    checks.report()


# ====================================================================== background lanes

class LaneStats:
    """Cumulative per-operation counters of one background lane, written to <state>/lanes/<run_id>.json."""

    def __init__(self, run_id, kind, ds):
        self.lock = threading.Lock()
        self.run_id, self.kind, self.ds = run_id, kind, ds
        self.started = now_ts()
        self.ops, self.error_codes, self.recent, self.extra = {}, {}, [], {}

    def record(self, op, elapsed_ms, kind, slow_ms=None, detail=None):
        with self.lock:
            s = self.ops.setdefault(op, {"n": 0, "ok": 0, "errors": 0, "timeouts": 0, "slow": 0, "plan_violations": 0,
                                         "stale": 0, "deferred": 0, "scan_report": 0, "hist": {}, "max_ms": 0})
            s["n"] += 1
            if kind in ("ok", "plan", "scan_report"):
                s["ok"] += 1
                b = hist_bucket(elapsed_ms)
                s["hist"][b] = s["hist"].get(b, 0) + 1
                s["max_ms"] = max(s["max_ms"], round(elapsed_ms))
                if slow_ms is not None and elapsed_ms > slow_ms:
                    s["slow"] += 1
                if kind == "plan":
                    s["plan_violations"] += 1
                if kind == "scan_report":
                    s["scan_report"] = s.get("scan_report", 0) + 1
            elif kind == "timeout":
                s["timeouts"] += 1
                if (detail or {}).get("consistency") == "request_plus":
                    s["timeouts_rp"] = s.get("timeouts_rp", 0) + 1
            elif kind == "stale":
                s["stale"] += 1
            elif kind == "deferred":
                s["deferred"] += 1
            else:
                s["errors"] += 1
            if detail:
                code = str(detail.get("code", kind))
                self.error_codes[code] = self.error_codes.get(code, 0) + 1
                self.recent.append({"t": iso(now_ts()), "op": op, "kind": kind, **detail})
                self.recent = self.recent[-50:]

    def snapshot(self, alive):
        with self.lock:
            return {"run_id": self.run_id, "kind": self.kind, "dataset": self.ds.name, "bucket": self.ds.bucket,
                    "host": socket.gethostname(), "started": self.started, "updated": now_ts(), "alive": alive,
                    "ops": json.loads(json.dumps(self.ops)), "error_codes": dict(self.error_codes),
                    "recent": list(self.recent), "extra": dict(self.extra)}


def stop_file_path(args):
    """The STOP file every background lane watches; one left over from an earlier stop_workload (the previous pass of a
    -repeat run) is removed first, or the lane would exit at once."""
    path = os.path.join(args.state_dir, "STOP")
    if os.path.exists(path) and os.path.getmtime(path) < now_ts() - 5:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass  # another lane starting now removed it first
    return path


def run_lane(args, stats, worker, threads_n, join_timeout=180):
    """Start threads_n workers, flush stats every --flush_interval s, stop on --duration or the STOP file."""
    path = os.path.join(args.state_dir, "lanes", f"{stats.run_id}.json")
    stop_file = stop_file_path(args)
    stop = threading.Event()
    deadline = now_ts() + args.duration if args.duration > 0 else float("inf")
    threads = [threading.Thread(target=worker, args=(n, stop), daemon=True) for n in range(threads_n)]
    for t in threads:
        t.start()
    last_flush = 0
    try:
        while now_ts() < deadline and not os.path.exists(stop_file):
            if now_ts() - last_flush >= args.flush_interval:
                write_json_atomic(path, stats.snapshot(alive=True))
                last_flush = now_ts()
            time.sleep(1)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=join_timeout)
        write_json_atomic(path, stats.snapshot(alive=False))
    log.info(f"[{stats.kind}] {stats.run_id} finished: "
             f"{ {op: {k: v for k, v in s.items() if k not in ('hist',)} for op, s in stats.ops.items()} }")


def classify_failure(cluster, body):
    codes = cluster.error_codes(body)
    timeout = body.get("status") == "timeout" or codes & TIMEOUT_CODES or "client_timeout" in codes
    return ("timeout" if timeout else "error"), codes


def run_workload(cluster, ds, args):
    queries = ds.select_queries(args.queries, args.keyspaces)
    slo = ds.slo()
    run_id = args.run_id or f"wl-{ds.name}-{uuid.uuid4().hex[:6]}"
    stats = LaneStats(run_id, "query", ds)
    weights = [q.get("weight", 1) for q in queries]
    params = ParamSource(cluster, ds, refresh_s=args.sample_refresh)
    params.refresh(force=True)
    log.info(f"[run_workload] {run_id}: {len(queries)} queries on {ds.tag}, concurrency {args.concurrency}, "
             f"request_plus {args.request_plus_pct}%")

    def worker(n, stop):
        session, rng, seq = requests.Session(), random.Random(f"{run_id}-{n}"), 0
        while not stop.is_set():
            q = rng.choices(queries, weights=weights)[0]
            stmt = q["stmt"].replace("{ks}", ds.ks(rng.choice(q["roles"])))
            timeout_s = q.get("timeout_s") or args.query_timeout or slo["client_timeout_s"]
            seq += 1
            payload = {f"${k}": v for k, v in params.for_statement(stmt, rng).items()}
            rp = q.get("consistency") == "request_plus" or rng.random() * 100 < args.request_plus_pct
            report = rng.random() * 100 < args.scan_report_pct and scan_report_on(args.state_dir)
            payload.update({"profile": "timings" if report else "phases", "client_context_id": f"qim-{run_id}-{n}-{seq}",
                            "scan_consistency": "request_plus" if rp else "not_bounded"})
            if report and rng.getrandbits(1):
                payload["scanreport_wait"] = f"{rng.randint(1, 15)}s"  # the server caps it at 15s
            node = rng.choice(cluster.query_nodes())
            ok, _, body, elapsed = cluster.query(stmt, host=node, timeout=timeout_s, params=payload, session=session)
            ms = elapsed * 1000
            short = {k: (v if not isinstance(v, list) or len(v) < 8 else f"<{len(v)} values>")
                     for k, v in payload.items() if k.startswith("$")}
            if ok:
                problems = runtime_violations(body.get("profile"), q.get("expect"))
                bad_report = (scan_report_problems(body.get("profile"), waited="scanreport_wait" in payload)
                              if report and not problems else [])
                if problems:
                    stats.record(q["id"], ms, "plan", slo["slow_query_ms"],
                                 {"code": "plan", "msg": "; ".join(problems), "node": node, "params": short})
                elif bad_report:
                    stats.record(q["id"], ms, "scan_report", slo["slow_query_ms"],
                                 {"code": "scan_report", "msg": "; ".join(bad_report)[:400], "node": node,
                                  "client_context_id": payload["client_context_id"], "params": short})
                else:
                    stats.record(q["id"], ms, "ok", slo["slow_query_ms"])
            else:
                kind, codes = classify_failure(cluster, body)
                stats.record(q["id"], ms, kind, None,
                             {"code": ",".join(str(c) for c in sorted(codes, key=str)) or kind,
                              "msg": cluster.errors(body)[:400], "node": node, "consistency": payload["scan_consistency"],
                              "client_context_id": payload["client_context_id"], "params": short,
                              "elapsed_ms": round(ms)})

    run_lane(args, stats, worker, args.concurrency)


def ryw_kv_version(cluster, ks, key, node, timeout_s, session):
    """(exists, v) of a read-your-writes document, read through the key-value service (USE KEYS, no index):
    (False, None) when it is gone, (True, v) when it is there, (None, None) when it cannot be told. Run 861: 33 BHIVE
    reads after a memcached kill missed a write; whether the key-value service still held that write was unknown."""
    ok, rows, _, _ = cluster.query(f"SELECT RAW d.v FROM {ks} AS d USE KEYS [$k]", host=node,
                                   timeout=timeout_s, session=session,
                                   params={"$k": key, "scan_consistency": "not_bounded"})
    if not ok:
        return None, None
    return (True, rows[0]) if rows else (False, None)


def ryw_reread(cluster, stmt, vec, nprobe, key, node, timeout_s, session, context_id):
    """Repeat a read-your-writes read that missed its key (request_plus, profile=timings). Returns ("found" /
    "missing" / "failed: ...", the indexes the GSI scans used)."""
    ok, rows, body, _ = cluster.query(stmt, host=node, timeout=timeout_s, session=session,
                                      params={"$qvec": vec, "$nprobe": nprobe, "scan_consistency": "request_plus",
                                              "profile": "timings", "client_context_id": context_id})
    if not ok:
        return f"failed: {cluster.errors(body)[:120]}", []
    timings = (body.get("profile") or {}).get("executionTimings")
    used = sorted({str(s.get("index")) for s in gsi_scans(timings)}) if timings else []
    return ("found" if key in [r.get("id") for r in rows] else "missing"), used


def ryw_probe(cluster, ds, args):
    """Read-your-writes: write a document, then read it back at once with request_plus through the index (a
    common application pattern). --ryw_ops picks what is written: upsert (a new or repeated key), update (a key this
    thread wrote: the read must show the new value, not the old one) and delete (the read must not return the key).
    A read that times out, misses the write or returns a stale value is the failure."""
    if not ds.ryw:
        raise SystemExit(f"{ds.name}: dataset.yml has no ryw section")
    if ds.ryw.get("kind") == "vector":
        return ryw_probe_vector(cluster, ds, args)
    slo = ds.slo()
    run_id = args.run_id or f"ryw-{ds.name}-{uuid.uuid4().hex[:6]}"
    stats = LaneStats(run_id, "ryw", ds)
    ks = ds.ks(ds.ryw["keyspace"])
    timeout_s = args.query_timeout or slo.get("ryw_timeout_s", 30)
    write = f"UPSERT INTO {ks} (KEY, VALUE) VALUES ($k, $doc)"
    update = f"UPDATE {ks} USE KEYS $k SET v = $v, ts = $ts"
    delete = f"DELETE FROM {ks} USE KEYS $k"
    read = (f"SELECT META(d).id, d.v FROM {ks} AS d WHERE META(d).id >= $k AND META(d).id < $k || \"~\"")
    pad = "x" * 512
    ops = [o for o in args.ryw_ops.split(",") if o]
    unknown = set(ops) - {"upsert", "update", "delete"}
    if unknown or not ops:
        raise SystemExit(f"--ryw_ops {args.ryw_ops!r}: use upsert, update, delete")

    def worker(n, stop):
        session, rng, seq = requests.Session(), random.Random(f"{run_id}-{n}"), 0
        interval = args.concurrency / args.rate if args.rate > 0 else 0
        live = set()  # keys this thread wrote and did not delete: only it touches them, so their state is known
        while not stop.is_set():
            t0 = now_ts()
            seq += 1
            op = rng.choice(ops) if live else "upsert"
            if op == "upsert":
                key = f"ryw::{run_id}::{n}::{rng.randint(0, args.ryw_keys)}"
                statement = write
                params = {"$k": key, "$doc": {"_type": "checkpoint", "v": seq, "writer": run_id, "ts": t0, "pad": pad},
                          "scan_consistency": "not_bounded"}
            elif op == "update":
                key = rng.choice(sorted(live))
                statement, params = update, {"$k": key, "$v": seq, "$ts": t0, "scan_consistency": "not_bounded"}
            else:
                key = rng.choice(sorted(live))
                statement, params = delete, {"$k": key, "scan_consistency": "not_bounded"}
            node = rng.choice(cluster.query_nodes())
            ok, _, body, el = cluster.query(statement, host=node, timeout=timeout_s, session=session, params=params)
            if not ok:
                live.discard(key)  # outcome unknown: do not judge a read of it
                kind, codes = classify_failure(cluster, body)
                stats.record("ryw_write", el * 1000, kind, None, {"code": ",".join(map(str, codes)) or kind,
                                                                  "msg": cluster.errors(body)[:300], "node": node,
                                                                  "op": op})
                time.sleep(1)
                continue
            stats.record("ryw_write", el * 1000, "ok")
            if op != "upsert" and not (body.get("metrics") or {}).get("mutationCount"):
                live.discard(key)  # the key is gone (the keyspace was flushed): nothing to read back
                continue
            if op == "delete":
                live.discard(key)
            else:
                live.add(key)
            ok, rows, body, el = cluster.query(read, host=node, timeout=timeout_s, session=session,
                                               params={"$k": key, "scan_consistency": "request_plus",
                                                       "profile": "phases",
                                                       "client_context_id": f"qim-{run_id}-{n}-{seq}"})
            ms = el * 1000
            if not ok:
                kind, codes = classify_failure(cluster, body)
                stats.record("ryw_read", ms, kind, None,
                             {"code": ",".join(map(str, codes)) or kind, "msg": cluster.errors(body)[:300],
                              "node": node, "key": key, "elapsed_ms": round(ms), "op": op,
                              "client_context_id": f"qim-{run_id}-{n}-{seq}"})
            elif op == "delete" and any(r.get("id") == key for r in rows) and \
                    ryw_kv_version(cluster, ks, key, node, timeout_s, session)[0]:
                log.warning(f"[{run_id}] delete of {key}: the key-value service still holds it at {iso(t0)} (delete "
                            f"lost in KV, not a stale index) client_context_id=qim-{run_id}-{n}-{seq}")
            elif op == "delete" and any(r.get("id") == key for r in rows):
                stats.record("ryw_read", ms, "stale", None, {"code": "stale_delete", "node": node, "key": key,
                                                             "msg": f"deleted, still read {rows[:2]}", "op": op})
            elif op != "delete" and not any(r.get("id") == key and r.get("v") == seq for r in rows):
                exists, kv_v = ryw_kv_version(cluster, ks, key, node, timeout_s, session)
                if exists is False:
                    live.discard(key)  # flushed between the write and the read: nothing to compare
                elif exists and kv_v is not None and kv_v != seq:
                    # the key-value service no longer holds this write (lost on a memcached restart / rollback):
                    # the index is right not to return it, so it is not a stale read
                    live.discard(key)
                    log.warning(f"[{run_id}] {op} v={seq} of {key}: the key-value service holds v={kv_v} at "
                                f"{iso(t0)} (write lost in KV, not a stale index) "
                                f"client_context_id=qim-{run_id}-{n}-{seq}")
                else:
                    stats.record("ryw_read", ms, "stale", None, {"code": "stale", "node": node, "key": key, "op": op,
                                                                 "msg": f"{op} v={seq}, read {rows[:2]}; KV v={kv_v}"})
            else:
                problems = runtime_violations(body.get("profile"), {"index": [ds.ryw.get("index")]})
                stats.record("ryw_read", ms, "plan" if problems else "ok", slo.get("slow_query_ms"),
                             {"code": "plan", "msg": "; ".join(problems), "node": node} if problems else None)
            if interval:
                time.sleep(max(0.0, interval - (now_ts() - t0)))

    run_lane(args, stats, worker, args.concurrency, join_timeout=timeout_s + 30)


def ryw_probe_vector(cluster, ds, args):
    """Read-your-writes through the vector indexes (dataset.yml ryw kind: vector). A document with a random embedding is
    written, then the nearest neighbours of that very vector are asked for with request_plus through one of the
    dataset's vector indexes (ryw.reads, in turn): the key must be among the top_k. update gives it a new embedding
    (the read uses the new one: an index that still holds the old vector misses it), delete removes it (the key must not
    come back). A BHIVE index holds the keyspace flush while it takes a recovery point (MB-75223), so this is where a
    write that no index sees in time shows."""
    cfg = ds.ryw
    slo = ds.slo()
    run_id = args.run_id or f"ryw-{ds.name}-{uuid.uuid4().hex[:6]}"
    stats = LaneStats(run_id, "ryw", ds)
    ks = ds.ks(cfg["keyspace"])
    timeout_s = args.query_timeout or slo.get("ryw_timeout_s", 30)
    dim, nprobe, top_k = int(cfg.get("dim", 128)), int(cfg.get("nprobe", 20)), int(cfg.get("top_k", 10))
    ops = [o for o in args.ryw_ops.split(",") if o]
    if set(ops) - {"upsert", "update", "delete"} or not ops:
        raise SystemExit(f"--ryw_ops {args.ryw_ops!r}: use upsert, update, delete")
    write = f"UPSERT INTO {ks} (KEY, VALUE) VALUES ($k, $doc)"
    update = f"UPDATE {ks} USE KEYS $k SET embedding = $vec, v = $v, ts = $ts"
    delete = f"DELETE FROM {ks} USE KEYS $k"
    reads = [(f"SELECT META(d).id FROM {ks} AS d {'WHERE ' + r['where'] + ' ' if r.get('where') else ''}"
              f"ORDER BY APPROX_VECTOR_DISTANCE(d.embedding, $qvec, \"L2_SQUARED\", $nprobe) LIMIT {top_k}", r["index"])
             for r in cfg["reads"]]

    def worker(n, stop):
        session, rng, seq = requests.Session(), random.Random(f"{run_id}-{n}"), 0
        interval = args.concurrency / args.rate if args.rate > 0 else 0
        live = {}  # key -> the embedding it holds: only this thread touches its keys, so their state is known
        while not stop.is_set():
            t0 = now_ts()
            seq += 1
            op = rng.choice(ops) if live else "upsert"
            vec = [float(rng.randint(0, 255)) for _ in range(dim)]
            if op == "upsert":
                key = f"ryw::{run_id}::{n}::{rng.randint(0, args.ryw_keys)}"
                doc = {**cfg.get("fields", {}), "_type": "ryw", "embedding": vec, "v": seq, "writer": run_id, "ts": t0}
                statement, params = write, {"$k": key, "$doc": doc, "scan_consistency": "not_bounded"}
            elif op == "update":
                key = rng.choice(sorted(live))
                statement = update
                params = {"$k": key, "$vec": vec, "$v": seq, "$ts": t0, "scan_consistency": "not_bounded"}
            else:
                key = rng.choice(sorted(live))
                vec = live[key]
                statement, params = delete, {"$k": key, "scan_consistency": "not_bounded"}
            node = rng.choice(cluster.query_nodes())
            ok, _, body, el = cluster.query(statement, host=node, timeout=timeout_s, session=session, params=params)
            if not ok:
                live.pop(key, None)  # outcome unknown: do not judge a read of it
                kind, codes = classify_failure(cluster, body)
                stats.record("ryw_write", el * 1000, kind, None, {"code": ",".join(map(str, codes)) or kind,
                                                                  "msg": cluster.errors(body)[:300], "node": node,
                                                                  "op": op})
                time.sleep(1)
                continue
            stats.record("ryw_write", el * 1000, "ok")
            if op != "upsert" and not (body.get("metrics") or {}).get("mutationCount"):
                live.pop(key, None)  # the key is gone (the keyspace was flushed): nothing to read back
                continue
            if op == "delete":
                live.pop(key, None)
            else:
                live[key] = vec
            stmt, expected = rng.choice(reads)
            ok, rows, body, el = cluster.query(stmt, host=node, timeout=timeout_s, session=session,
                                               params={"$qvec": vec, "$nprobe": nprobe,
                                                       "scan_consistency": "request_plus", "profile": "phases",
                                                       "client_context_id": f"qim-{run_id}-{n}-{seq}"})
            ms = el * 1000
            ids = [r.get("id") for r in rows]
            if not ok:
                kind, codes = classify_failure(cluster, body)
                stats.record("ryw_read", ms, kind, None,
                             {"code": ",".join(map(str, codes)) or kind, "msg": cluster.errors(body)[:300],
                              "node": node, "key": key, "elapsed_ms": round(ms), "op": op,
                              "client_context_id": f"qim-{run_id}-{n}-{seq}"})
            elif op == "delete" and key in ids and ryw_kv_version(cluster, ks, key, node, timeout_s, session)[0]:
                log.warning(f"[{run_id}] delete of {key}: the key-value service still holds it at {iso(t0)} (delete "
                            f"lost in KV, not a stale index) client_context_id=qim-{run_id}-{n}-{seq}")
            elif op == "delete" and key in ids:
                stats.record("ryw_read", ms, "stale", None, {"code": "stale_delete", "node": node, "key": key,
                                                             "msg": f"deleted, still in the top {top_k}", "op": op})
            elif op != "delete" and key not in ids:
                exists, kv_v = ryw_kv_version(cluster, ks, key, node, timeout_s, session)
                if exists is False:
                    live.pop(key, None)  # flushed between the write and the read: nothing to compare
                elif exists and kv_v is not None and kv_v != seq:
                    # the key-value service no longer holds this write (lost on a memcached restart / rollback):
                    # the index is right not to return it, so it is not a stale read
                    live.pop(key, None)
                    log.warning(f"[{run_id}] {op} v={seq} of {key}: the key-value service holds v={kv_v} at "
                                f"{iso(t0)} (write lost in KV, not an index miss) "
                                f"client_context_id=qim-{run_id}-{n}-{seq}")
                else:
                    # read again, still request_plus, with profile=timings: tells a miss that clears on its own
                    # from one that stays, and which index served it
                    again, used = ryw_reread(cluster, stmt, vec, nprobe, key, node, timeout_s, session,
                                             f"qim-{run_id}-{n}-{seq}-retry")
                    stats.record("ryw_read", ms, "stale", None,
                                 {"code": "stale", "node": node, "key": key, "op": op,
                                  "msg": f"{op} v={seq}: not in the top {top_k} of its own vector ({len(ids)} rows) "
                                         f"via {expected}; KV v={kv_v}; written {iso(t0)}; "
                                         f"re-read {again} via {used}; "
                                         f"client_context_id=qim-{run_id}-{n}-{seq}"})
            else:
                problems = runtime_violations(body.get("profile"), {"index": expected})
                stats.record("ryw_read", ms, "plan" if problems else "ok", slo.get("slow_query_ms"),
                             {"code": "plan", "msg": "; ".join(problems), "node": node} if problems else None)
            if interval:
                time.sleep(max(0.0, interval - (now_ts() - t0)))

    run_lane(args, stats, worker, args.concurrency, join_timeout=timeout_s + 30)


def ddl_churn(cluster, ds, args):
    """Index DDL and maintenance in a loop while everything else runs. Each op is timed; DDL the server
    refuses because a rebalance or another build is running is retried later and counted as deferred."""
    if not ds.ddl_churn:
        raise SystemExit(f"{ds.name}: indexes.yml has no ddl_churn section")
    slo = ds.slo()
    run_id = args.run_id or f"ddl-{ds.name}-{uuid.uuid4().hex[:6]}"
    stats = LaneStats(run_id, "ddl", ds)
    stats.extra["pausable"] = True  # ddl_control waits for these lanes only (cbo_stats is also kind "ddl")
    prefix = f"churn_{re.sub(r'[^A-Za-z0-9]', '_', run_id)}"
    max_build = slo.get("max_ddl_build_s", 1800)

    def refused(body):
        return any(h in cluster.errors(body).lower() for h in REBALANCE_DDL_HINTS)

    orphans = {}  # name -> role: churn indexes that may exist but were not dropped; dropped before each op
    orphans_lock = threading.Lock()

    def drop_orphans():
        with orphans_lock:
            pending = dict(orphans)
        for name, role in pending.items():
            ok, _, body, _ = cluster.query(f"DROP INDEX `{name}` ON {ds.ks(role)}", timeout=300)
            if ok or "not found" in cluster.errors(body).lower():
                with orphans_lock:
                    orphans.pop(name, None)
                stats.record("drop_orphan", 0, "ok")
        stats.extra["orphans"] = sorted(orphans)

    def create_drop(op, n, rng):
        role = op["keyspace"]
        ks, name = ds.ks(role), f"{prefix}_{n}"
        # always one replica: an index without one makes failing over its node unsafe, and ns_server then refuses
        # auto-failover (run 846: seven churn indexes with num_replica 0 blocked the step 10 auto-failover of .154)
        with_clause = ds.with_clause(1, op.get("with"))
        t0 = now_ts()
        ok, _, body, _ = cluster.query(op["ddl"].replace("{ks}", ks).replace("{name}", name)
                                       .replace("{with}", with_clause), timeout=300)
        if not ok:
            err = cluster.errors(body)
            retried = any(h in err.lower() for h in RETRIED_CREATE_HINTS)
            # "Error creating slice" is kept whole: run 846 cut it at 300 characters and lost the reason
            stats.record("create", (now_ts() - t0) * 1000, "deferred" if refused(body) or retried else "error", None,
                         {"code": "create", "msg": err if "error creating slice" in err.lower() else err[:300],
                          "index": name})
            if not retried:
                return
            # the server creates it in the background (run 846: five such churn indexes were never dropped):
            # carry on once it exists, so it is built and dropped like any other; otherwise drop it later
            if not wait_defined(cluster, ds, role, name, timeout=300):
                with orphans_lock:
                    orphans[name] = role
                return
        else:
            stats.record("create", (now_ts() - t0) * 1000, "ok")
        t0 = now_ts()
        err = build_deferred(cluster, ds, role, [name], attempts=max(1, max_build // 20))
        missing = wait_online(cluster, ds, role, [name], max_build) if not err else {name: "build failed"}
        took = now_ts() - t0
        if err or missing:
            stats.record("build", took * 1000, "timeout" if not err else "error", None,
                         {"code": "build", "msg": (err or f"not online after {max_build}s: {missing}")[:300],
                          "index": name})
        else:
            stats.record("build", took * 1000, "ok")
            stats.extra["max_build_s"] = max(stats.extra.get("max_build_s", 0), round(took))
        for attempt in range(30):
            t0 = now_ts()
            ok, _, body, _ = cluster.query(f"DROP INDEX `{name}` ON {ks}", timeout=300)
            if ok or "not found" in cluster.errors(body).lower():
                stats.record("drop", (now_ts() - t0) * 1000, "ok")
                return
            if not refused(body):
                stats.record("drop", (now_ts() - t0) * 1000, "error", None,
                             {"code": "drop", "msg": cluster.errors(body)[:300], "index": name})
                with orphans_lock:
                    orphans[name] = role
                return
            time.sleep(20)
        stats.record("drop", 0, "error", None, {"code": "drop", "msg": "drop kept being refused", "index": name})
        with orphans_lock:
            orphans[name] = role

    def current_replicas(op):
        """numReplica of op's index from /getIndexStatus, None when it can't be read or isn't Ready everywhere."""
        coll = ds.keyspaces[op["keyspace"]]
        for node in cluster.service_nodes("index"):
            try:
                r = requests.get(f"{cluster.scheme}://{node}:{cluster.index_port}/getIndexStatus",
                                 auth=cluster.auth, timeout=60, verify=False)
                entries = [i for i in r.json().get("status", []) if i.get("bucket") == ds.bucket
                           and i.get("scope") == ds.scope and i.get("collection") == coll
                           and i.get("name") == op["index"]]
            except (requests.exceptions.RequestException, ValueError):
                continue
            if entries and all(i.get("status") == "Ready" for i in entries):
                return entries[0].get("numReplica")
            return None
        return None

    def alter_replica(op, rng):
        # always change the count: ALTER to the current numReplica is refused ("Index already has N number of
        # replica"); not Ready (building, moving) counts as deferred
        current = current_replicas(op)
        choices = [c for c in op["counts"] if c != current]
        if current is None or not choices:
            stats.record("alter_replica", 0, "deferred")
            return
        count = rng.choice(choices)
        stmt = (f"ALTER INDEX `{op['index']}` ON {ds.ks(op['keyspace'])} "
                f"WITH {json.dumps({'action': 'replica_count', 'num_replica': count})}")
        ok, _, body, el = cluster.query(stmt, timeout=300)
        err = cluster.errors(body).lower()
        # a no-op ALTER: "Index already has 1 number of replica." (8.5)
        if ok or "same as" in err or "no change" in err or "already has" in err:
            stats.record("alter_replica", el * 1000, "ok")
        else:
            stats.record("alter_replica", el * 1000, "deferred" if refused(body) or "enough" in err else "error",
                         None, {"code": "alter", "msg": cluster.errors(body)[:300], "index": op["index"]})

    def update_statistics(op):
        stmt = f"UPDATE STATISTICS FOR {ds.ks(op['keyspace'])} INDEX ALL"
        ok, _, body, el = cluster.query(stmt, timeout=1800)
        stats.record("update_statistics", el * 1000, "ok" if ok else stats_failure_kind(body), None,
                     None if ok else {"code": "stats", "msg": cluster.errors(body)[:300]})

    # leftovers of an earlier run of this lane
    for role in ds.keyspaces:
        for name in index_states(cluster, ds, role):
            if name.startswith("churn_") and not name.startswith(LIFECYCLE_PREFIX):
                cluster.query(f"DROP INDEX `{name}` ON {ds.ks(role)}", timeout=300)

    counter = [0]
    counter_lock = threading.Lock()
    pause_file = os.path.join(args.state_dir, DDL_PAUSE_FILE)
    paused = set()  # workers parked on the pause file, between ops

    def worker(n, stop):
        rng = random.Random(f"{run_id}-{n}")
        while not stop.is_set():
            # ddl_control --mode pause: no DDL may start while a rebalance is being started or runs (the shard
            # rebalancer refuses to start while an index build is in progress)
            while os.path.exists(pause_file) and not stop.is_set():
                with counter_lock:
                    paused.add(n)
                    stats.extra["paused"] = len(paused) == args.concurrency
                stop.wait(2)
            with counter_lock:
                paused.discard(n)
                stats.extra["paused"] = False
            if stop.is_set():
                break
            op = rng.choice(ds.ddl_churn)
            with counter_lock:
                counter[0] += 1
                i = counter[0]
            try:
                if orphans:
                    drop_orphans()
                if op["op"] == "create_drop":
                    create_drop(op, i, rng)
                elif op["op"] == "alter_replica":
                    alter_replica(op, rng)
                elif op["op"] == "update_statistics":
                    update_statistics(op)
            except (requests.exceptions.RequestException, ValueError, KeyError) as e:
                stats.record(op["op"], 0, "error", None, {"code": "exception", "msg": str(e)[:300]})
            stop.wait(args.ddl_pause)

    run_lane(args, stats, worker, args.concurrency, join_timeout=max_build + 300)


def index_lifecycle(cluster, ds, args):
    """Random index lifecycle on one bucket: independent create, build, drop and alter threads over a shared set of
    churn_lc_ indexes of every kind in indexes.yml `lifecycle` (plasma, bhive, sparse). Unlike ddl_churn (one index
    at a time: create, build, wait online, drop) the threads overlap on purpose: an index is dropped while it is
    deferred or building, others are built and altered meanwhile, all under the KV churn, request_plus scans and
    flushes of the same keyspaces (BHIVE drop racing the keyspace flush; CBSE-24096 / MB-75223 variants).
    Replicas: every index has at least one. ALTER may add a replica (up to --lifecycle_max_replicas), and may
    remove one (decrease, drop_replica) only from an index that has numReplica >= 2.
    Judged by health_check like ddl_churn: DDL errors, and a DROP over max_ddl_drop_s (default 120) or an index
    still not online max_ddl_build_s after its BUILD count as timeouts."""
    kinds = {k for k in args.lifecycle_kinds.split(",") if k}
    specs = [sp for sp in ds.lifecycle if not kinds or sp.get("kind") in kinds]
    if not specs:
        raise SystemExit(f"{ds.name}: indexes.yml has no lifecycle entry"
                         f"{' of kind ' + args.lifecycle_kinds if kinds else ''}")
    for sp in specs:
        for role in sp.get("keyspaces") or [sp["keyspace"]]:
            if role not in ds.keyspaces:
                raise SystemExit(f"{ds.name}: lifecycle keyspace role '{role}' is not in dataset.yml keyspaces")
    slo = ds.slo()
    run_id = args.run_id or f"lc-{ds.name}-{uuid.uuid4().hex[:6]}"
    stats = LaneStats(run_id, "ddl", ds)
    stats.extra["pausable"] = True  # ddl_control parks this lane like ddl_churn
    stats.extra["kinds"] = sorted({sp.get("kind", "?") for sp in specs})
    prefix = f"{LIFECYCLE_PREFIX}{re.sub(r'[^A-Za-z0-9]', '_', run_id)}"
    max_build, max_drop = slo.get("max_ddl_build_s", 1800), slo.get("max_ddl_drop_s", 120)
    live, lock, counter = {}, threading.Lock(), [0]  # name -> {role, kind, replicas, created, dropping, ...}
    paused, pause_file = set(), os.path.join(args.state_dir, DDL_PAUSE_FILE)

    def refused(body):
        return any(h in cluster.errors(body).lower() for h in REBALANCE_DDL_HINTS)

    def index_nodes():
        try:
            return len(cluster.service_nodes("index"))
        except (requests.exceptions.RequestException, ValueError, KeyError):
            return 2

    def forget_dropped():
        """After a pause: ddl_control --drop_churn may have dropped this lane's indexes meanwhile. They are not lost
        and not slow to build, so they leave the set; an index missing for any other reason stays in it."""
        dropped_at = (read_json(os.path.join(args.state_dir, CHURN_DROPPED_FILE)) or {}).get("time", 0)
        with lock:
            gone = sorted(n for n, e in live.items() if e["created"] < dropped_at)
            for n in gone:
                del live[n]
        if gone:
            log.info(f"[index_lifecycle] {run_id}: {len(gone)} indexes dropped by --drop_churn, no longer tracked: {gone}")

    def snapshot_states():
        """{name: state} of the live indexes, read once per keyspace."""
        with lock:
            roles = {e["role"] for e in live.values()}
        out = {}
        for role in roles:
            out.update(index_states(cluster, ds, role))
        return out

    def replicas_of(name):
        """(numReplica, [replicaId]) once every instance of the index is Ready, else None."""
        try:
            entries = [i for i in cluster.index_status()
                       if i.get("bucket") == ds.bucket and i.get("scope") == ds.scope
                       and str(i.get("index", "")).split(" (replica")[0] == name]
        except (requests.exceptions.RequestException, ValueError):
            return None
        if not entries or any(i.get("status") != "Ready" for i in entries):
            return None
        return entries[0].get("numReplica"), sorted({i.get("replicaId", 0) for i in entries})

    def create(rng):
        with lock:
            if len(live) >= args.lifecycle_max:
                return
            counter[0] += 1
            n = counter[0]
        sp = rng.choice(specs)
        role = rng.choice(sp.get("keyspaces") or [sp["keyspace"]])
        name = f"{prefix}_{n}_{sp.get('kind', 'idx')}"
        replicas = min(rng.choice(sp.get("replicas", [1, 2])), max(1, index_nodes() - 1))
        t0 = now_ts()
        ok, _, body, _ = cluster.query(sp["ddl"].replace("{ks}", ds.ks(role)).replace("{name}", name)
                                       .replace("{with}", ds.with_clause(replicas, sp.get("with"))), timeout=300)
        err = cluster.errors(body)
        if not ok:
            retried = any(h in err.lower() for h in RETRIED_CREATE_HINTS)
            deferred = refused(body) or retried or "enough" in err.lower()
            stats.record("create", (now_ts() - t0) * 1000, "deferred" if deferred else "error", None,
                         {"code": "create", "msg": err[:300], "index": name, "kind": sp.get("kind")})
            if not (retried and wait_defined(cluster, ds, role, name, timeout=300)):
                return
        else:
            stats.record("create", (now_ts() - t0) * 1000, "ok")
        with lock:
            live[name] = {"role": role, "kind": sp.get("kind"), "replicas": replicas, "created": now_ts(),
                          "dropping": False, "build_at": None, "timed_out": False, "drop_fails": 0}

    def build(rng):
        states = snapshot_states()
        with lock:
            todo = {}
            for name, e in live.items():
                if e["build_at"] is None and not e["dropping"] and states.get(name) == "deferred":
                    todo.setdefault(e["role"], []).append(name)
        for role, names in todo.items():
            names = rng.sample(names, rng.randint(1, len(names)))  # a subset: some stay deferred for the drops
            ok, _, body, el = cluster.query(f"BUILD INDEX ON {ds.ks(role)}({', '.join(f'`{n}`' for n in names)})",
                                            timeout=600)
            err = cluster.errors(body).lower()
            if ok:
                with lock:
                    for n in names:
                        if n in live:
                            live[n]["build_at"] = now_ts()
                stats.record("build_issue", el * 1000, "ok")
            elif "will be retried building" in err:
                # accepted: the server builds them in the background, so time their builds like an ok BUILD
                with lock:
                    for n in names:
                        if n in live:
                            live[n]["build_at"] = now_ts()
                stats.record("build_issue", el * 1000, "deferred")
            elif refused(body) or "not found" in err or "dropped" in err:
                stats.record("build_issue", el * 1000, "deferred")  # a drop got there first, or a rebalance
            else:
                stats.record("build_issue", el * 1000, "error", None,
                             {"code": "build", "msg": cluster.errors(body)[:300], "index": ",".join(names)[:200]})
        # indexes whose BUILD was issued: online -> build time, still not online after max_build -> timeout (once)
        states = snapshot_states()
        with lock:
            for name, e in live.items():
                if e["build_at"] and not e["timed_out"]:
                    took = now_ts() - e["build_at"]
                    if states.get(name) == "online":
                        e["build_at"], e["timed_out"] = None, False
                        e["online"] = True
                        stats.record("build", took * 1000, "ok")
                        stats.extra["max_build_s"] = max(stats.extra.get("max_build_s", 0), round(took))
                    elif took > max_build:
                        e["timed_out"] = True
                        stats.record("build", took * 1000, "timeout", None,
                                     {"code": "build", "msg": f"not online {max_build}s after BUILD INDEX "
                                                              f"(state {states.get(name)})", "index": name})

    def drop_one(name):
        with lock:
            e = live.get(name)
            if not e or e["dropping"]:
                return False
            e["dropping"] = True
            role = e["role"]
        t0 = now_ts()
        ok, _, body, el = cluster.query(f"DROP INDEX `{name}` ON {ds.ks(role)}", timeout=max_drop + 60)
        err = cluster.errors(body).lower()
        if ok or "not found" in err:
            with lock:
                live.pop(name, None)
            if el > max_drop:
                stats.record("drop", el * 1000, "timeout", None,
                             {"code": "drop", "msg": f"DROP took {el:.0f}s (limit {max_drop}s)", "index": name})
            else:
                stats.record("drop", el * 1000, "ok")
            return True
        with lock:
            if name in live:
                live[name]["dropping"] = False
                live[name]["drop_fails"] += 1
        if body.get("status") == "timeout":
            stats.record("drop", (now_ts() - t0) * 1000, "timeout", None,
                         {"code": "drop", "msg": f"DROP not finished after {max_drop + 60}s", "index": name})
        elif refused(body):
            stats.record("drop", el * 1000, "deferred")
        else:
            stats.record("drop", el * 1000, "error", None, {"code": "drop", "msg": err[:300], "index": name})
        return False

    def drop(rng):
        states = snapshot_states()
        with lock:
            old = [n for n, e in live.items() if not e["dropping"] and now_ts() - e["created"] >= args.lifecycle_min_age]
            # half the drops go for an index that is deferred or building: the DROP races the build and the flush
            busy = [n for n in old if states.get(n) != "online"]
        pool = busy if busy and rng.random() < 0.5 else old
        if pool:
            drop_one(rng.choice(pool))

    def alter(rng):
        states = snapshot_states()
        with lock:
            online = [n for n, e in live.items() if not e["dropping"] and states.get(n) == "online"]
        if not online:
            return
        name = rng.choice(online)
        with lock:
            e = live.get(name)
            role = e["role"] if e else None
        info = replicas_of(name) if role else None
        if not info or info[0] is None:
            stats.record("alter", 0, "deferred")
            return
        num, ids = info
        choices = []
        if num < args.lifecycle_max_replicas and num + 1 <= index_nodes() - 1:
            choices.append("increase_replica_count")
        if num >= 2:  # never take an index to zero replicas: it blocks auto-failover of its node (run 846)
            choices += ["decrease_replica_count", "drop_replica"]
        if not choices:
            stats.record("alter", 0, "deferred")
            return
        action = rng.choice(choices)
        with_ = ({"action": "replica_count", "num_replica": num + 1} if action == "increase_replica_count" else
                 {"action": "replica_count", "num_replica": num - 1} if action == "decrease_replica_count" else
                 {"action": "drop_replica", "replicaId": rng.choice(ids)})
        ok, _, body, el = cluster.query(f"ALTER INDEX `{name}` ON {ds.ks(role)} WITH {json.dumps(with_)}", timeout=300)
        err = cluster.errors(body).lower()
        if ok or "already has" in err or "same as" in err or "no change" in err:
            stats.record(f"alter_{action}", el * 1000, "ok")
        else:
            gone = "not found" in err or "dropped" in err or "does not exist" in err
            stats.record(f"alter_{action}", el * 1000, "deferred" if refused(body) or gone or "enough" in err else "error",
                         None, {"code": "alter", "msg": cluster.errors(body)[:300], "index": name})

    # (operation, pause between runs of it as a multiple of --ddl_pause)
    ops = [("create", create, 1.0), ("build", build, 1.0), ("drop", drop, 2.0), ("alter", alter, 3.0)]

    def worker(n, stop):
        _, fn, mult = ops[n]
        rng = random.Random(f"{run_id}-{n}")
        if n > 0 and stop.wait(args.lifecycle_warmup):  # let the create thread fill the set first
            return
        while not stop.is_set():
            while os.path.exists(pause_file) and not stop.is_set():
                with lock:
                    paused.add(n)
                    stats.extra["paused"] = len(paused) == len(ops)
                stop.wait(2)
            with lock:
                paused.discard(n)
                stats.extra["paused"] = False
            if stop.is_set():
                break
            forget_dropped()
            try:
                fn(rng)
            except (requests.exceptions.RequestException, ValueError, KeyError) as ex:
                stats.record(ops[n][0], 0, "error", None, {"code": "exception", "msg": str(ex)[:300]})
            stop.wait(args.ddl_pause * mult * rng.uniform(0.5, 1.5))

    # leftovers of an earlier run of this lane
    for role in {r for sp in specs for r in (sp.get("keyspaces") or [sp["keyspace"]])}:
        for name in index_states(cluster, ds, role):
            if name.startswith(LIFECYCLE_PREFIX):
                cluster.query(f"DROP INDEX `{name}` ON {ds.ks(role)}", timeout=300)

    run_lane(args, stats, worker, len(ops), join_timeout=max_drop + 600)

    # the lane's indexes do not outlive it (a rebalance refuses while a drop is queued: retry)
    for _ in range(30):
        with lock:
            left = list(live)
        if not left:
            break
        for name in left:
            with lock:
                if name in live:
                    live[name]["dropping"] = False
            drop_one(name)
        time.sleep(10)
    with lock:
        if live:
            log.warning(f"[index_lifecycle] {run_id}: left behind {sorted(live)}")


def drop_churn_indexes(cluster, state_dir, wait_s=600):
    """DROP every churn index of every bucket (ddl_churn's and index_lifecycle's, all named churn_*; each DROP removes
    all its replicas) and wait until /getIndexStatus lists none. The churn lanes are parked when this runs. Used
    before a step that needs every index to have a ready copy on a second node: run 855's auto-failover of an index
    node was refused ("would lose bucket1.poly.churn.churn_lc_lc_b1_268_plasma partitions ...") because a churn index
    had just been created, so nothing failed over and every later step failed with it. The time is saved for
    index_lifecycle, which then stops tracking the indexes it created before it."""
    def churn():
        seen = {}
        for i in indexer_index_status(cluster):
            if str(i.get("name", "")).startswith("churn_"):
                seen[(i.get("bucket"), i.get("scope"), i.get("collection"), i.get("name"))] = i.get("status")
        return seen
    found = churn()
    log.info(f"[ddl_control] dropping {len(found)} churn indexes")
    for (bucket, scope, collection, name), status in sorted(found.items()):
        ok, _, body, _ = cluster.query(f"DROP INDEX `{name}` ON `{bucket}`.`{scope}`.`{collection}`", timeout=300,
                                       params={"scan_consistency": "not_bounded"})
        if not ok and "not found" not in cluster.errors(body).lower():  # a drop that finds it gone is fine
            log.warning(f"[ddl_control] DROP {name} on {bucket}.{scope}.{collection} ({status}): "
                        f"{cluster.errors(body)[:200]}")
    deadline = now_ts() + wait_s
    while now_ts() < deadline:
        left = churn()
        if not left:
            write_json_atomic(os.path.join(state_dir, CHURN_DROPPED_FILE), {"time": now_ts()})
            log.info("[ddl_control] no churn index left")
            return
        time.sleep(5)
    raise SystemExit(f"ddl_control: {len(left)} churn indexes still listed after {wait_s}s: "
                     f"{[k[3] for k in list(left)[:10]]}")


def ddl_control(cluster, ds, args):
    """pause: create the DDL_PAUSE file, wait until every live ddl_churn lane has parked its workers between ops
    and no index (churn's, or a replica an ALTER added) is still building, by /getIndexStatus and by the indexer's own
    DDL-in-progress rule (local_ddl_in_progress: a BHIVE graph still building counts). With --drop_churn the churn
    indexes are dropped once it is quiet (drop_churn_indexes), so a node can be failed over. resume: remove the file.
    Put pause before every rebalance and resume after its wait_rebalance_cleanup."""
    pause_file = os.path.join(args.state_dir, DDL_PAUSE_FILE)
    if args.mode == "resume":
        if os.path.exists(pause_file):
            os.remove(pause_file)
        log.info("[ddl_control] DDL churn resumed")
        return
    if args.mode != "pause":
        raise SystemExit("ddl_control: --mode pause|resume")
    os.makedirs(args.state_dir, exist_ok=True)
    with open(pause_file, "w") as f:
        f.write(iso(now_ts()))
    since = os.path.getmtime(pause_file)
    deadline, start = now_ts() + args.timeout, now_ts()
    busy, building = [], []
    while now_ts() < deadline:
        # only ddl_churn lanes park (extra.pausable); cbo_stats is also kind "ddl" but runs UPDATE STATISTICS,
        # which builds no index, and never parks (run 846: every pause waited out its hour on the cbo lane)
        busy = [w["run_id"] for w in load_lanes(args.state_dir)
                if w.get("extra", {}).get("pausable") and w.get("alive") and now_ts() - w.get("updated", 0) < 120
                and not (w.get("extra", {}).get("paused") and w.get("updated", 0) > since)]
        building = []
        if not busy:
            try:
                building = [f"{i.get('bucket')}.{i.get('scope')}.{i.get('collection')}.{i.get('name')}"
                            f" (replica {i.get('replicaId', 0)}) {i.get('status')}"
                            for i in indexer_index_status(cluster)
                            if str(i.get("status", "")).lower() in ("building", "moving")]
            except SystemExit as e:
                building = [str(e)]
            if not building:  # the indexer's own view: a BHIVE graph still building is Ready in /getIndexStatus
                building = local_ddl_in_progress(cluster)
        if not busy and not building:
            log.info(f"[ddl_control] DDL churn paused, no index building, after {now_ts() - start:.0f}s")
            if args.drop_churn:
                drop_churn_indexes(cluster, args.state_dir)
            return
        time.sleep(5)
    raise SystemExit(f"ddl_control: not quiet after {args.timeout}s: lanes still in an op {busy}, "
                     f"building {building[:10]}")


# ====================================================================== monitor

def summarize_node(raw):
    indexer = (raw or {}).get("indexer", {})
    return {"indexer_state": indexer.get("indexer_state"), "memory_used": indexer.get("memory_used"),
            "memory_quota": indexer.get("memory_quota"), "memory_used_storage": indexer.get("memory_used_storage"),
            "avg_resident_percent": indexer.get("avg_resident_percent"), "memory_rss": indexer.get("memory_rss")}


def monitor(cluster, ds, args):
    """Cluster-wide sampler. Emits events to <state>/monitor.json that health_check judges."""
    path = os.path.join(args.state_dir, "monitor.json")
    stop_file = stop_file_path(args)
    slo = ds.slo()
    stall_s = slo.get("snapshot_stall_s", 30)
    state = {"events": [], "started": now_ts(), "samples": 0}
    snaps = {}    # (node, key) -> {"num_snapshots", "changed_at", "stalled"}
    last = {}     # (node, key) -> previous counters
    episodes = {}  # (type, node) -> start ts, for node-level conditions
    deadline = now_ts() + args.duration if args.duration > 0 else float("inf")

    def event(kind, **kw):
        e = {"t": now_ts(), "time": iso(now_ts()), "type": kind, **kw}
        state["events"].append(e)
        state["events"] = state["events"][-2000:]
        log.warning(f"[monitor] {kind} {kw}")

    def node_condition(kind, node, active, **kw):
        k = (kind, node)
        if active and k not in episodes:
            episodes[k] = now_ts()
            event(kind, node=node, **kw)
        elif not active and k in episodes:
            event(f"{kind}_end", node=node, seconds=round(now_ts() - episodes.pop(k)), **kw)

    uptimes = {}  # query node -> last uptime seconds
    qmem_pct = slo.get("max_query_mem_pct", 50)
    while now_ts() < deadline and not os.path.exists(stop_file):
        t0 = now_ts()
        try:
            nodes = cluster.service_nodes("index")
            all_nodes = cluster.nodes()
        except (requests.exceptions.RequestException, ValueError):
            nodes, all_nodes = [], []
        ram = {n["hostname"].rsplit(":", 1)[0].strip("[]"): n.get("memoryTotal") or 0 for n in all_nodes}
        state["query_nodes"] = {}
        for qn in [n["hostname"].rsplit(":", 1)[0].strip("[]") for n in all_nodes
                   if "n1ql" in n.get("services", []) and n.get("clusterMembership") == "active"]:
            v = cluster.query_vitals(qn)
            node_condition("query_unreachable", qn, v is None)
            if v is None:
                continue
            up = parse_go_duration(str(v.get("uptime", ""))) or 0
            if qn in uptimes and up + 5 < uptimes[qn]:
                event("query_restart", node=qn, uptime_s=round(up), previous_uptime_s=round(uptimes[qn]))
            uptimes[qn] = up
            mem_sys, mem_use = v.get("memory.system") or 0, v.get("memory.usage") or 0
            state["query_nodes"][qn] = {"uptime_s": round(up), "memory_usage": mem_use, "memory_system": mem_sys,
                                        "active_requests": v.get("request.active.count")}
            node_condition("query_memory_high", qn, bool(ram.get(qn)) and mem_sys > ram[qn] * qmem_pct / 100.0,
                           system_gib=round(mem_sys / 2**30, 2), node_ram_gib=round((ram.get(qn) or 0) / 2**30, 1))
        state["nodes"] = {}
        for node in nodes:
            raw = cluster.indexer_stats(node)
            node_condition("stats_unreachable", node, raw is None)
            if raw is None:
                continue
            summary = summarize_node(raw)
            state["nodes"][node] = summary
            node_condition("indexer_not_active", node, summary["indexer_state"] != "Active",
                           state=summary["indexer_state"])
            used, quota = summary["memory_used"] or 0, summary["memory_quota"] or 0
            node_condition("memory_over_quota", node, bool(quota) and used > quota,
                           used_gib=round(used / 2**30, 1), quota_gib=round(quota / 2**30, 1))
            for key, st in raw.items():
                if key == "indexer" or not isinstance(st, dict) or "num_snapshots" not in st:
                    continue
                k = (node, key)
                backlog = (st.get("num_docs_queued") or 0) + (st.get("num_docs_pending") or 0)
                ns = st.get("num_snapshots") or 0
                s = snaps.get(k)
                if s is None or ns != s["num_snapshots"] or backlog == 0:
                    if s and s.get("stalled"):
                        event("snapshot_stall_end", node=node, index=key, seconds=round(now_ts() - s["changed_at"]))
                    snaps[k] = {"num_snapshots": ns, "changed_at": now_ts(), "stalled": False}
                elif not s["stalled"] and now_ts() - s["changed_at"] >= stall_s:
                    s["stalled"] = True
                    event("snapshot_stall", node=node, index=key, seconds=round(now_ts() - s["changed_at"]),
                          backlog=backlog, bucket=key.split(":")[0])
                p = last.get(k)
                if p:
                    for field, kind in (("num_scan_timeouts", "scan_timeouts"), ("num_scan_errors", "scan_errors")):
                        d = (st.get(field) or 0) - (p.get(field) or 0)
                        if d > 0:
                            event(kind, node=node, index=key, count=d)
                last[k] = {f: st.get(f) for f in ("num_scan_timeouts", "num_scan_errors")}
        state["samples"] += 1
        state["updated"], state["alive"] = now_ts(), True
        write_json_atomic(path, state)
        time.sleep(max(0.0, args.monitor_interval - (now_ts() - t0)))
    state["updated"], state["alive"] = now_ts(), False
    write_json_atomic(path, state)
    log.info(f"[monitor] stopped after {state['samples']} samples, {len(state['events'])} events")


# ====================================================================== stop

def load_lanes(state_dir):
    d = os.path.join(state_dir, "lanes")
    if not os.path.isdir(d):
        return []
    return [w for w in (read_json(os.path.join(d, f)) for f in sorted(os.listdir(d)) if f.endswith(".json")) if w]


def stop_workload(cluster, ds, args):
    os.makedirs(args.state_dir, exist_ok=True)
    with open(os.path.join(args.state_dir, "STOP"), "w") as f:
        f.write(iso(now_ts()))
    deadline = now_ts() + args.timeout
    alive = []
    while now_ts() < deadline:
        alive = [w["run_id"] for w in load_lanes(args.state_dir) if w.get("alive")]
        mon = read_json(os.path.join(args.state_dir, "monitor.json"), {})
        if mon.get("alive") and now_ts() - mon.get("updated", 0) < 120:
            alive.append("monitor")
        if not alive:
            log.info("[stop_workload] every lane has stopped")
            return
        time.sleep(2)
    raise SystemExit(f"stop_workload: still running after {args.timeout}s: {alive}")


# ====================================================================== health

# node-wide stats the "indexer" section of /api/v1/stats lacks (8.5.0-1624); the flat /stats has them
FLAT_NODE_STATS = ("memory_used_storage", "memory_rss", "avg_resident_percent")


def collect_indexer(cluster, datasets, node_stats=False):
    """Per node: indexer summary, node-wide resident ratio from all indexes, and the datasets' index stats.
    node_stats: also read FLAT_NODE_STATS from the flat /stats (over a second per node, so not in polling loops)."""
    snap = {}
    for node in cluster.service_nodes("index"):
        raw = cluster.indexer_stats(node)
        if raw is None:
            snap[node] = None
            continue
        summary = summarize_node(raw)
        if node_stats and any(summary[k] is None for k in FLAT_NODE_STATS):
            flat = cluster.flat_node_stats(node) or {}
            summary.update({k: flat.get(k) for k in FLAT_NODE_STATS if summary[k] is None})
        items, weighted = 0, 0.0
        for key, st in raw.items():
            if key != "indexer" and isinstance(st, dict) and st.get("items_count") and \
                    st.get("resident_percent") is not None:
                items += st["items_count"]
                weighted += st["items_count"] * st["resident_percent"]
        summary["weighted_index_resident_percent"] = round(weighted / items, 1) if items else None
        summary["bucket_rr"] = bucket_resident_percent(raw)
        summary["indexes"] = {}
        for ds in datasets:
            prefix, names = f"{ds.bucket}:{ds.scope}:", set(ds.index_names())
            for key, st in raw.items():
                if key.startswith(prefix) and isinstance(st, dict) and index_base_name(key) in names:
                    summary["indexes"][key] = {f: st.get(f) for f in INDEX_FIELDS}
        snap[node] = summary
    return snap


def bucket_resident_percent(raw):
    """{bucket: resident_percent weighted by data_size} over every index instance on the node (all buckets, not
    only the datasets'). Instances with no items or no data (empty, never built) are left out: they report 0% and
    pull an unweighted mean down. None for a bucket whose instances all have no data."""
    acc = {}
    for key, st in (raw or {}).items():
        if key == "indexer" or not isinstance(st, dict):
            continue
        size, rr = st.get("data_size") or 0, st.get("resident_percent")
        if not st.get("items_count") or size <= 0 or rr is None:
            continue
        a = acc.setdefault(key.split(":", 1)[0], [0, 0.0])
        a[0] += size
        a[1] += size * rr
    return {b: round(w / n, 1) for b, (n, w) in sorted(acc.items()) if n}


def never_built(st):
    """An index instance that was never built (deferred, or an ALTER replica instance waiting for its build) reports
    only num_docs_pending, avg_disk_bps and progress_stat_time: no items_count and no queue. Its num_docs_pending
    is the bucket's high seqno, not a backlog the indexer is working through. Once a rebalance has moved such an
    instance it reports those stats as 0 instead of leaving them out (run 859: deferred churn_lc_lc_b1_156_plasma at
    95M pending per copy gave a 154M "stuck backlog"), so its index_state (Created / Ready) decides when present."""
    state = st.get("index_state")
    if state is not None:
        return state in (INDEX_STATE_CREATED, INDEX_STATE_READY)
    return st.get("items_count") is None and st.get("num_docs_queued") is None and \
        st.get("num_snapshots") is None


def backlog(snap, skipped=None):
    """Sum of num_docs_pending + num_docs_queued over the datasets' built instances. Never built instances are left
    out (run 855: 100M "stuck backlog" from unbuilt replica instances); their keys go to `skipped` if given."""
    total = 0
    for node, n in (snap or {}).items():
        for key, st in (n or {}).get("indexes", {}).items():
            if never_built(st):
                if skipped is not None:
                    skipped.add(f"{node} {key}")
                continue
            total += (st.get("num_docs_pending") or 0) + (st.get("num_docs_queued") or 0)
    return total


def not_ready(cluster, datasets):
    problems = []
    try:
        status = cluster.index_status()
    except (requests.exceptions.RequestException, ValueError) as e:
        return [f"/indexStatus unavailable: {e}"]
    for ds in datasets:
        names = set(ds.index_names())
        for i in status:
            if i.get("bucket") == ds.bucket and i.get("scope") == ds.scope and \
                    index_base_name(i.get("index", "")) in names and i.get("status") != "Ready":
                problems.append(f"{ds.bucket}.{i.get('collection')}.{i.get('index')} {i.get('status')} on {i.get('hosts')}")
    for node in cluster.service_nodes("index"):
        raw = cluster.indexer_stats(node)
        state = (raw or {}).get("indexer", {}).get("indexer_state") if raw else "unreachable"
        if state != "Active":
            problems.append(f"indexer on {node} is {state}")
    return problems


def wait_ready(cluster, datasets, slo, checks, args):
    if args.expect_disruption_s:
        deadline, seen = now_ts() + args.expect_disruption_s, False
        while now_ts() < deadline and not seen:
            seen = bool(not_ready(cluster, datasets))
            if not seen:
                time.sleep(2)
        if not seen:
            checks.warn(f"no indexer or index left Ready/Active within {args.expect_disruption_s}s")
    start = now_ts()
    deadline = start + slo["ready_timeout_s"]
    problems = not_ready(cluster, datasets)
    while problems and now_ts() < deadline:
        time.sleep(5)
        problems = not_ready(cluster, datasets)
    took = now_ts() - start
    if problems:
        checks.fail(f"not ready after {slo['ready_timeout_s']}s: {problems[:10]}")
    else:
        log.info(f"[health] indexes and indexers ready after {took:.0f}s")
        if took > slo["max_warmup_s"]:
            checks.fail(f"indexes took {took:.0f}s to become Ready again (limit {slo['max_warmup_s']}s)")


def wait_drain(cluster, datasets, slo, checks):
    limit = slo.get("max_backlog_docs", 20000)
    start = now_ts()
    best, best_at, reported_skip = None, start, False
    while True:
        skipped = set()
        b = backlog(collect_indexer(cluster, datasets), skipped)
        if skipped and not reported_skip:
            reported_skip = True
            log.info(f"[health] backlog: {len(skipped)} never built instance(s) left out (only num_docs_pending, "
                     f"no items or queue), e.g. {sorted(skipped)[:3]}")
        if b <= limit:
            log.info(f"[health] index backlog {b} docs (limit {limit}) after {now_ts() - start:.0f}s")
            return
        if best is None or b < best:
            best, best_at = b, now_ts()
        if now_ts() - best_at > slo["stall_window_s"]:
            checks.fail(f"index backlog stuck at {b} docs: no progress for {slo['stall_window_s']}s (ingest stall)")
            return
        if now_ts() - start > slo["drain_timeout_s"]:
            checks.fail(f"index backlog still {b} docs after {slo['drain_timeout_s']}s")
            return
        time.sleep(10)


def lanes_total(state_dir, kind="query"):
    return sum(s.get("n", 0) for w in load_lanes(state_dir) if w.get("kind") == kind for s in w.get("ops", {}).values())


def observe(cluster, slo, checks, args):
    if args.during_rebalance:
        deadline = now_ts() + args.rebalance_start_timeout
        while not cluster.rebalance_running() and now_ts() < deadline:
            time.sleep(2)
        if not cluster.rebalance_running():
            checks.warn(f"no rebalance seen running within {args.rebalance_start_timeout}s")
            return
        log.info("[health] rebalance running, observing until it ends")
    start = now_ts()
    end = start + args.window if args.window else float("inf")
    last_total, last_progress = lanes_total(args.state_dir), now_ts()
    stall_s = slo.get("max_query_stall_s", 120)
    while now_ts() < end:
        if args.during_rebalance and not cluster.rebalance_running():
            log.info(f"[health] rebalance finished after {now_ts() - start:.0f}s of observation")
            break
        time.sleep(15)
        total = lanes_total(args.state_dir)
        if total > last_total:
            last_total, last_progress = total, now_ts()
        elif any(w.get("alive") and w.get("kind") == "query" for w in load_lanes(args.state_dir)) and \
                now_ts() - last_progress > stall_s:
            checks.scan_fail("stall", f"query workload made no progress for {now_ts() - last_progress:.0f}s")
            last_progress = now_ts()


def judge_lanes(slo_by_tag, checks, prev, lanes, window_s, args):
    """Workload / RYW / DDL counters since the previous checkpoint. Returns per-op window summaries."""
    prev_by_id = {w["run_id"]: w for w in (prev or {}).get("lanes", [])}
    rows, summary = [], {}
    totals = {}
    for w in lanes:
        tag = f"{w.get('dataset')}@{w.get('bucket')}"
        slo = slo_by_tag.get(tag)
        if slo is None:
            continue
        kind = w.get("kind", "query")
        if w.get("alive") and now_ts() - w.get("updated", 0) > max(60, 4 * args.flush_interval):
            checks.fail(f"{kind} lane {w['run_id']} has not reported for {now_ts() - w.get('updated', 0):.0f}s")
        p = prev_by_id.get(w["run_id"], {})
        if p.get("started") != w.get("started"):
            p = {}  # started again since then (second pass of -repeat): its counters began at 0
        t = totals.setdefault((tag, kind), {"n": 0, "ok": 0, "errors": 0, "timeouts": 0, "slow": 0,
                                            "plan_violations": 0, "stale": 0, "deferred": 0, "scan_report": 0,
                                            "timeouts_rp": 0, "alive": False, "timed_out_ops": {}, "ran_s": 0})
        t["alive"] = t["alive"] or bool(w.get("alive"))
        # seconds of the window this lane was there for: throughput is not measured over the time before it started
        t["ran_s"] = max(t["ran_s"], min(window_s, w.get("updated", 0) - w.get("started", 0)))
        for op, s in w.get("ops", {}).items():
            d = diff_counts(s, p.get("ops", {}).get(op))
            for k in ("n", "ok", "errors", "timeouts", "slow", "plan_violations", "stale", "deferred", "scan_report",
                      "timeouts_rp"):
                t[k] += d.get(k, 0)
            if d.get("timeouts"):
                t["timed_out_ops"][op] = d["timeouts"]
            if d.get("n", 0) == 0:
                continue
            p95 = percentile_from_hist(d.get("hist", {}), 95)
            p99 = percentile_from_hist(d.get("hist", {}), 99)
            summary[f"{tag}/{op}"] = {"n": d["n"], "p95": p95, "p99": p99}
            rows.append((tag, kind, op, d["n"], d["errors"], d["timeouts"], d["slow"], d["plan_violations"],
                         d["stale"], d["deferred"], "-" if p95 is None else p95, "-" if p99 is None else p99))
            if kind == "query" and d["ok"] >= 20:
                if p95 is not None and p95 > slo["max_p95_ms"]:
                    checks.scan_fail("slow_query", f"{tag} {op}: p95 {p95} ms > {slo['max_p95_ms']} ms over {d['ok']} runs")
                if p99 is not None and p99 > slo.get("max_p99_ms", float("inf")):
                    checks.scan_fail("slow_query", f"{tag} {op}: p99 {p99} ms > {slo['max_p99_ms']} ms over {d['ok']} runs")
            if kind == "ryw" and op == "ryw_read" and d["ok"] >= 20 and p99 is not None and \
                    p99 > slo.get("max_ryw_p99_ms", float("inf")):
                checks.scan_fail("slow_query", f"{tag} read-your-writes p99 {p99} ms > {slo['max_ryw_p99_ms']} ms over "
                                 f"{d['ok']} reads")
        since = iso(p.get("updated", 0)) if p else ""
        for e in [e for e in w.get("recent", []) if e.get("t", "") >= since][-5:]:
            rp = " request_plus" if e.get("consistency") == "request_plus" else ""
            took = f" after {e['elapsed_ms']} ms" if e.get("elapsed_ms") else ""
            cap = 3000 if e.get("code") == "stats" else 200  # cbo_stats keeps the full error JSON with its cause
            log.info(f"[health]   {w['run_id']} {e.get('kind')}{rp}{took} {e.get('op')} {e.get('code')} "
                     f"node={e.get('node')} {str(e.get('msg', ''))[:cap]} "
                     f"{e.get('params') or e.get('key') or e.get('index') or ''}")
    print_table(["dataset", "lane", "op", "runs", "errors", "timeouts", "slow", "plan", "stale", "deferred",
                 "p95_ms", "p99_ms"], rows)
    for (tag, kind), t in sorted(totals.items()):
        slo = slo_by_tag[tag]
        if kind == "query":
            if t["errors"] > slo["max_query_errors"]:
                checks.fail(f"{tag}: {t['errors']} query errors (limit {slo['max_query_errors']})")
            if t["timeouts"] > slo["max_query_timeouts"]:
                worst = sorted(t["timed_out_ops"].items(), key=lambda x: -x[1])[:5]
                checks.scan_fail("query_timeout", f"{tag}: {t['timeouts']} query timeouts ({t['timeouts_rp']} request_plus) "
                                 f"of {t['n']} queries (limit {slo['max_query_timeouts']}); most: "
                                 f"{', '.join(f'{o} {c}' for o, c in worst)}", t["timeouts"],
                                 {"bucket": tag.split("@", 1)[-1]})
            if t["plan_violations"] > slo["max_plan_violations"]:
                checks.fail(f"{tag}: {t['plan_violations']} executions with a wrong plan")
            if t["scan_report"] > slo.get("max_scan_report_errors", 0):
                checks.fail(f"{tag}: {t['scan_report']} executions with a bad scan report (#indexStats of a GSI "
                            f"scan missing or invalid in profile=timings)")
            if t["ok"] and 100.0 * t["slow"] / t["ok"] > slo["max_slow_pct"]:
                checks.scan_fail("slow_query", f"{tag}: {t['slow']} of {t['ok']} queries slower than "
                                 f"{slo['slow_query_ms']} ms")
            if t["alive"] and t["ran_s"] >= 60 and t["n"] * 60.0 / t["ran_s"] < slo["min_queries_per_min"]:
                checks.fail(f"{tag}: query throughput {t['n'] * 60.0 / t['ran_s']:.0f}/min over {t['ran_s']:.0f}s "
                            f"(minimum {slo['min_queries_per_min']}/min)")
        elif kind == "ryw":
            if t["timeouts"] > slo.get("max_ryw_timeouts", 0):
                checks.scan_fail("ryw_timeout", f"{tag}: {t['timeouts']} read-your-writes timeouts (request_plus scans "
                                 f"waiting for a snapshot)", t["timeouts"])
            if t["errors"] > slo.get("max_ryw_errors", 0):
                checks.fail(f"{tag}: {t['errors']} read-your-writes errors")
            if t["stale"] > slo.get("max_stale_reads", 0):
                checks.fail(f"{tag}: {t['stale']} request_plus reads missed the document just written")
        elif kind == "ddl":
            if t["errors"] + t["timeouts"] > slo.get("max_ddl_errors", 0):
                checks.fail(f"{tag}: {t['errors']} DDL errors, {t['timeouts']} index builds over "
                            f"{slo.get('max_ddl_build_s')}s")
    if args.expect_workload and not any(t["alive"] for (tag, kind), t in totals.items() if kind == "query"):
        checks.fail("no running query workload found in the state directory")
    return summary


def judge_indexer(slo, checks, prev, cur):
    rows = []
    prev_nodes = (prev or {}).get("indexer", {})
    for node, snap in sorted(cur.items()):
        if snap is None:
            checks.check(slo["require_indexer_active"], f"indexer on {node} not reachable")
            continue
        if slo["require_indexer_active"] and snap.get("indexer_state") != "Active":
            checks.fail(f"indexer on {node} is {snap.get('indexer_state')}")
        used, quota = snap.get("memory_used") or 0, snap.get("memory_quota") or 0
        if quota and 100.0 * used / quota > slo["max_memory_pct"]:
            checks.fail(f"indexer on {node} uses {used / 2**30:.1f} GiB, {100.0 * used / quota:.0f}% of quota")
        storage = snap.get("memory_used_storage")
        if quota and storage is not None and 100.0 * (used - storage) / quota > slo.get("max_non_storage_mem_pct", 100):
            checks.fail(f"indexer on {node}: {(used - storage) / 2**30:.1f} GiB used outside the storage layer "
                        f"({100.0 * (used - storage) / quota:.0f}% of quota): leak or unbounded cache (MB-75075)")
        avg_rr, weighted = snap.get("avg_resident_percent"), snap.get("weighted_index_resident_percent")
        if avg_rr is not None and weighted is not None and abs(avg_rr - weighted) > slo.get("max_rr_disagreement_pct", 100):
            checks.fail(f"indexer on {node}: avg_resident_percent {avg_rr}% but the indexes report {weighted}% "
                        f"(item-weighted resident_percent): resident stats disagree (MB-75134)")
        prev_idx = ((prev_nodes.get(node) or {}).get("indexes")) or {}
        for key, st in sorted(snap.get("indexes", {}).items()):
            p = prev_idx.get(key, {})

            def delta(field):
                c, before = st.get(field) or 0, p.get(field) or 0
                return c if key not in prev_idx or c < before else c - before
            dto, der, dreq = delta("num_scan_timeouts"), delta("num_scan_errors"), delta("num_requests")
            lat_ms = (st.get("avg_scan_latency") or 0) / 1e6
            if dto or der or dreq:
                rows.append((node, key.split(":", 1)[-1], dreq, dto, der, f"{lat_ms:.1f}",
                             (st.get("num_docs_pending") or 0) + (st.get("num_docs_queued") or 0),
                             st.get("resident_percent")))
            backlog = (st.get("num_docs_pending") or 0) + (st.get("num_docs_queued") or 0)
            where = {"bucket": key.split(":", 1)[0], "node": node}
            if dto > slo["max_scan_timeouts"]:
                checks.scan_fail("scan_timeout", f"{node} {key}: {dto} scan timeouts of {dreq} scans "
                                 f"(backlog {backlog} docs)", dto, where)
            if der > slo["max_scan_errors"]:
                checks.scan_fail("scan_error", f"{node} {key}: {der} scan errors of {dreq} scans", der, where)
            if dreq > 0 and lat_ms > slo["max_avg_scan_latency_ms"]:
                checks.scan_fail("slow_scan", f"{node} {key}: avg scan latency {lat_ms:.0f} ms > "
                                 f"{slo['max_avg_scan_latency_ms']} ms over {dreq} scans",
                                 where=dict(where, severity=lat_ms))
    print_table(["node", "index", "scans", "timeouts", "errors", "avg_lat_ms", "backlog", "rr%"], rows)


def judge_resident_ratio(slo, checks, prev, cur):
    """One [health] rr line per index node: avg_resident_percent, memory used / quota, storage and RSS, and the
    resident ratio of each bucket weighted by data_size. The test sizes the index data so every node runs in the
    rr_band_pct band (default 10-30%); a node outside it for rr_band_checkpoints checkpoints in a row is a warning
    (the load does not stress the indexer as intended, or a node got too much), or a failure with
    rr_band_fail: true. avg_resident_percent missing (not logged every hour) falls back to the weighted one.
    The streak is kept in the checkpoint (indexer.<node>.rr_out_streak)."""
    band = slo.get("rr_band_pct", [10, 30])
    need = int(slo.get("rr_band_checkpoints", 2))
    prev_nodes = (prev or {}).get("indexer", {})
    gib = 2 ** 30
    for node, snap in sorted(cur.items()):
        if snap is None:
            continue
        rr = snap.get("avg_resident_percent")
        if rr is None:
            rr = snap.get("weighted_index_resident_percent")
        used, quota = snap.get("memory_used") or 0, snap.get("memory_quota") or 0
        storage, rss = snap.get("memory_used_storage"), snap.get("memory_rss")
        buckets = " ".join(f"{b}={v}" for b, v in (snap.get("bucket_rr") or {}).items())
        log.info(f"[health] rr {node}: avg_resident_percent {snap.get('avg_resident_percent')} (item-weighted "
                 f"{snap.get('weighted_index_resident_percent')}), memory {used / gib:.1f}/{quota / gib:.1f} GiB "
                 f"({100.0 * used / quota if quota else 0:.0f}%), storage "
                 f"{'-' if storage is None else f'{storage / gib:.1f}'} GiB, rss "
                 f"{'-' if rss is None else f'{rss / gib:.1f}'} GiB; per bucket (data-size weighted): {buckets or '-'}")
        if not band or rr is None:
            snap["rr_out_streak"] = 0
            continue
        out = not band[0] <= rr <= band[1]
        snap["rr_out_streak"] = (((prev_nodes.get(node) or {}).get("rr_out_streak") or 0) + 1) if out else 0
        if snap["rr_out_streak"] >= need:
            msg = (f"indexer on {node}: resident ratio {rr}% outside the {band[0]}-{band[1]}% target for "
                   f"{snap['rr_out_streak']} checkpoints in a row (memory {used / gib:.1f}/{quota / gib:.1f} GiB)")
            checks.fail(msg) if slo.get("rr_band_fail") else checks.warn(msg)


# ---------------------------------------------------------------------- indexer warmups from indexer.log
# Same parsing as indexmanager report_indexer_warmup_times: pair each "Indexer::NewIndexer Status Warmup" line with
# the next "Status Active" line in indexer.log* on every index node, so warmup time comes from the indexer's own
# timestamps rather than from when this check noticed the restart.
WARMUP_MARKER = "Indexer::NewIndexer Status Warmup"
ACTIVE_MARKER = "Indexer::NewIndexer Status Active"
LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?")


def parse_log_timestamp(line):
    """Leading ISO-8601 timestamp of an indexer.log line (2026-10-14T10:00:00.123+00:00) as epoch seconds."""
    m = LOG_TS_RE.match(line)
    if not m:
        return None
    base, frac, tz = m.groups()
    frac = (frac or "0")[:6].ljust(6, "0")
    if not tz or tz == "Z":
        tz = "+00:00"
    elif ":" not in tz:
        tz = tz[:3] + ":" + tz[3:]
    try:
        return datetime.fromisoformat(f"{base}.{frac}{tz}").timestamp()
    except ValueError:
        return None


def pair_warmups(node, lines):
    """[(node, start, end or None, status)] from indexer.log lines holding the warmup/active markers."""
    events = set()
    for line in lines:
        ts = parse_log_timestamp(line)
        if ts is None:
            continue
        if WARMUP_MARKER in line:
            events.add((ts, "warmup"))
        elif ACTIVE_MARKER in line:
            events.add((ts, "active"))
    warmups, start = [], None
    for ts, kind in sorted(events):
        if kind == "warmup":
            if start is not None:
                warmups.append((node, start, None, "interrupted"))
            start = ts
        elif start is not None:
            warmups.append((node, start, ts, "done"))
            start = None
    if start is not None:
        warmups.append((node, start, None, "incomplete"))
    return warmups


def ssh_exec(node, command, args, timeout=300):
    import paramiko  # only health_check needs it
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        ssh.connect(node, username=args.ssh_user, password=args.ssh_password, timeout=10)
        stdin, stdout, stderr = ssh.exec_command(command, timeout=timeout)
        try:
            out = stdout.read().decode(errors="replace")
            err = stderr.read().decode(errors="replace")
            return stdout.channel.recv_exit_status(), out, err
        finally:
            # close the channel files before the client: left to the garbage collector after the transport is
            # gone, BufferedFile.__del__ prints "Exception ignored ... 'NoneType' object has no attribute 'time'"
            for f in (stdin, stdout, stderr):
                f.close()
    finally:
        ssh.close()


INDEXER_LOG_GREP = (WARMUP_MARKER, ACTIVE_MARKER, "Creating recovery point", "Created recovery point",
                    "Waiting for flush to finish", "Waiting for Node Alloc")


def read_indexer_logs(cluster, args):
    """One SSH pass per index node: the node's clock and the indexer.log* lines the warmup and recovery point
    checks need. Lines logged from node_now on (while the logs were being read) are left to the next check, which
    starts at node_now. Returns ({node: (node_now, lines)}, [nodes whose logs could not be read])."""
    greps = " ".join(f"-e '{m}'" for m in INDEXER_LOG_GREP)
    # -a: an indexer.log can hold NUL bytes (run 847, node .153); without -a grep treats the whole stream as binary,
    # prints "binary file matches" and drops every later line, so a "Creating recovery point" looked unfinished
    cmd = (f"date +%s; cd {args.indexer_log_dir} || exit 2; for f in indexer.log*; do "
           f"case \"$f\" in *.gz) zcat \"$f\" ;; *) cat \"$f\" ;; esac; done | grep -a -F {greps}")
    logs, unreadable = {}, []
    for node in cluster.service_nodes("index"):
        try:
            rc, out, err = ssh_exec(node, cmd, args)
        except Exception as e:  # noqa: BLE001 - any SSH failure only makes these checks unavailable
            unreadable.append(f"{node}: {e}")
            continue
        lines = out.splitlines()
        if rc not in (0, 1) or not lines or not lines[0].strip().isdigit():
            unreadable.append(f"{node}: rc={rc} {err.strip()[:200]}")
            continue
        node_now = int(lines[0].strip())
        logs[node] = (node_now, [x for x in lines[1:] if (parse_log_timestamp(x) or 0) < node_now])
    return logs, unreadable


def read_warmups(cluster, args, logs=None):
    """All warmups in indexer.log* of every index node. Returns (warmups, nodes whose logs could not be read)."""
    logs, unreadable = logs if logs is not None else read_indexer_logs(cluster, args)
    return [w for node, (_, lines) in logs.items() for w in pair_warmups(node, lines)], unreadable


def judge_warmups(cluster, slo, checks, prev, args, since, logs=None, node_since=None):
    """Every indexer warmup that started since the previous checkpoint must reach Active within max_warmup_s.
    A warmup nobody caused (no --expect_disruption_s, profile does not tolerate indexer_restart) on a node that
    was already an index node at the previous checkpoint is an indexer crash/restart and fails too."""
    if args.skip_warmup_logs:
        return []
    warmups, unreadable = read_warmups(cluster, args, logs)
    for u in unreadable:
        checks.warn(f"indexer.log unreadable, warmup and recovery point times not checked: {u}")
    limit = slo["max_warmup_s"]
    restart_expected = bool(args.expect_disruption_s) or "indexer_restart" in set(slo.get("tolerate_events", []))
    known_nodes = set(((prev or {}).get("indexer") or {}).keys())
    recent, now = [], now_ts()
    for node, start, end, status in sorted(warmups, key=lambda w: w[1]):
        # a warmup still running at the previous checkpoint is judged now (run 857: .154's warmup, 25 s old when
        # the check ran, failed as "not reached Active" and was never looked at again)
        seen_until = (node_since or {}).get(node, since)
        carried = start < seen_until
        if carried and not (status == "incomplete" or (end is not None and end >= seen_until)):
            continue
        took = (end if end is not None else now) - start
        recent.append({"node": node, "start": iso(start), "took_s": round(took, 1), "status": status})
        what = f"indexer warmup on {node} started {iso(start)}"
        if status == "done":
            log.info(f"[health] {what}: Active after {took:.1f}s")
            if took > limit:
                checks.fail(f"{what} took {took:.1f}s to reach Active (limit {limit}s)")
        elif status == "interrupted":
            checks.fail(f"{what} was interrupted by another warmup before reaching Active (indexer restarted again)")
        elif took > limit:
            checks.fail(f"{what} has not reached Active after {took:.1f}s (limit {limit}s)")
        else:
            checks.warn(f"{what} still warming up after {took:.1f}s (limit {limit}s), judged again at the next check")
        if not carried and not restart_expected and node in known_nodes:
            checks.fail(f"{what}: unexpected indexer restart (no restart was caused in this window)")
    if not recent:
        log.info("[health] no indexer warmups since the last checkpoint")
    return recent


# ---------------------------------------------------------------------- recovery points from indexer.log
# Every few minutes each index slice writes a recovery point (its on-disk state). All recovery points of a node
# take turns on one mutex (plasmaPersistenceMutex), so one slow store delays the others. A BHIVE recovery point
# holds its keyspace's flush while it waits (MB-75223, CBSE-24096): no new snapshot for any index of that bucket,
# and request_plus scans on it wait until they time out. The indexer logs the wait as
#   Timekeeper::flushMonitor Waiting for flush to finish for 161 seconds. Stream MAINT_STREAM KeyspaceId b1.
RP_SLICE_RE = re.compile(r"\b(PlasmaSlice|bhiveSlice)\b.*?IndexInstId (\d+),?\s+PartitionId (\d+)\s+SnapshotId (\d+)")
RP_TOOK_RE = re.compile(r"Created recovery point \(took ([^)]+)\)")
FLUSH_WAIT_RE = re.compile(r"Waiting for flush to finish for (\d+) seconds\.?\s+Stream (\S+)\s+"
                           r"KeyspaceId (\S+?)\.?\s*$")
GO_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(h|ms|us|\u00b5s|\u03bcs|ns|m|s)")
GO_DURATION_UNITS = {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6, "\u00b5s": 1e-6, "\u03bcs": 1e-6, "ns": 1e-9}


def parse_go_duration(text):
    """Go time.Duration string (5m33.429s, 208.29ms, 1h2m, 684ns) as seconds, None if it is not one."""
    text, total, pos = text.strip(), 0.0, 0
    for m in GO_DURATION_RE.finditer(text):
        if m.start() != pos:
            return None
        total += float(m.group(1)) * GO_DURATION_UNITS[m.group(2)]
        pos = m.end()
    return total if pos and pos == len(text) else None


def pair_recovery_points(node, lines):
    """[{node, kind, inst, partn, snap, start, end, took_s, status}] from indexer.log lines: each "Created recovery
    point (took d)" closes the "Creating recovery point" of the same slice and snapshot; "Creating" lines without one
    are in progress, or "abandoned" when the indexer restarted (Warmup) after they started."""
    restarts, events = [], []
    for line in set(lines):
        ts = parse_log_timestamp(line)
        if ts is None:
            continue
        if WARMUP_MARKER in line:
            restarts.append(ts)
            continue
        m = RP_SLICE_RE.search(line)
        if not m:
            continue
        key = (m.group(2), m.group(3), m.group(4))
        kind = "bhive" if m.group(1) == "bhiveSlice" else "plasma"
        if "Created recovery point" in line:
            took = RP_TOOK_RE.search(line)
            took_s = parse_go_duration(took.group(1)) if took else None
            events.append((ts, 1, key, kind, took_s))
        elif "Creating recovery point" in line:
            events.append((ts, 0, key, kind, None))
    out, open_rps = [], {}
    for ts, created, key, kind, took_s in sorted(events, key=lambda e: (e[0], e[1])):
        if not created:
            open_rps[key] = (ts, kind)
            continue
        start = open_rps.pop(key, (None, kind))[0]
        if took_s is None and start is not None:
            took_s = ts - start
        out.append({"node": node, "kind": kind, "inst": key[0], "partn": key[1], "snap": key[2],
                    "start": start if start is not None else (ts - took_s if took_s is not None else ts),
                    "end": ts, "took_s": took_s, "status": "done"})
    for key, (ts, kind) in open_rps.items():
        restarted = any(r > ts for r in restarts)
        out.append({"node": node, "kind": kind, "inst": key[0], "partn": key[1], "snap": key[2], "start": ts,
                    "end": None, "took_s": None, "status": "abandoned" if restarted else "in_progress"})
    return out


def parse_flush_waits(node, lines):
    """[(node, ts, seconds, stream, keyspace)] from the Timekeeper::flushMonitor warnings."""
    out = []
    for line in set(lines):
        m = FLUSH_WAIT_RE.search(line)
        ts = parse_log_timestamp(line) if m else None
        if ts is not None:
            out.append((node, ts, int(m.group(1)), m.group(2), m.group(3)))
    return sorted(out, key=lambda w: w[1])


def index_inst_names(cluster):
    """{instId: bucket.scope.collection.index (replica r)} from /indexStatus; {} when it has no instId."""
    names = {}
    try:
        for i in cluster.index_status():
            if i.get("instId") is not None:
                rep = f" (replica {i['replicaId']})" if i.get("replicaId") else ""
                names[str(i["instId"])] = (f"{i.get('bucket')}.{i.get('scope')}.{i.get('collection')}."
                                           f"{i.get('indexName') or index_base_name(i.get('index', ''))}{rep}")
    except (requests.exceptions.RequestException, ValueError):
        pass
    return names


def judge_recovery_points(cluster, slo, checks, args, since, logs, node_since=None):
    """Recovery points finished since the previous checkpoint must be faster than max_bhive_recovery_point_s (BHIVE:
    it holds its bucket's flush) or max_plasma_recovery_point_s (plasma: it holds the node's persistence mutex, so it
    delays the BHIVE ones); one still running for longer fails too. A flushMonitor wait over max_flush_wait_s means a
    bucket took no snapshots that long (request_plus scans wait). The profile's tolerate_events can turn
    slow_recovery_point or flush_blocked into warnings."""
    if logs is None:
        return {}
    logs, _ = logs
    tolerated = set(slo.get("tolerate_events", []))
    limits = {"bhive": slo.get("max_bhive_recovery_point_s", 30), "plasma": slo.get("max_plasma_recovery_point_s", 120)}
    flush_limit = slo.get("max_flush_wait_s", 30)
    names = index_inst_names(cluster)
    name = lambda rp: f"{names.get(rp['inst'], 'instId ' + rp['inst'])} partition {rp['partn']}"  # noqa: E731
    done, slow, flush = [], [], {}
    for node, (node_now, lines) in sorted(logs.items()):
        seen_until = (node_since or {}).get(node, since)
        for rp in pair_recovery_points(node, lines):
            limit = limits[rp["kind"]]
            if rp["status"] == "done" and rp["end"] >= seen_until and rp["took_s"] is not None:
                done.append(rp)
                if rp["took_s"] > limit:
                    slow.append(rp)
                    checks.check("slow_recovery_point" not in tolerated,
                                 f"{rp['kind']} recovery point of {name(rp)} on {node} took {rp['took_s']:.1f}s, "
                                 f"finished {iso(rp['end'])} (limit {limit}s)")
            elif rp["status"] == "in_progress" and node_now - rp["start"] > limit:
                msg = (f"{rp['kind']} recovery point of {name(rp)} on {node} started {iso(rp['start'])} and has not "
                       f"finished after {node_now - rp['start']:.0f}s (limit {limit}s)")
                if names and rp["inst"] not in names:
                    continue  # index dropped while it was writing (ddl_churn)
                checks.check("slow_recovery_point" not in tolerated and bool(names),
                             msg if names else msg + "; index names unavailable, it may have been dropped")
        for _, ts, secs, stream, keyspace in parse_flush_waits(node, lines):
            if ts < seen_until:
                continue
            f = flush.setdefault((node, keyspace, stream), {"max": 0, "first": ts, "last": ts})
            f["max"], f["last"] = max(f["max"], secs), ts
    for (node, keyspace, stream), f in sorted(flush.items()):
        msg = (f"flush of {keyspace} ({stream}) on {node} waited up to {f['max']}s between {iso(f['first'])} and "
               f"{iso(f['last'])}: no new snapshots for its indexes, request_plus scans wait")
        if f["max"] > flush_limit:
            checks.check("flush_blocked" not in tolerated, msg + f" (limit {flush_limit}s)")
        else:
            checks.warn(msg)
    top = sorted(done, key=lambda rp: -rp["took_s"])[:5]
    for rp in top:
        log.info(f"[health] recovery point {rp['kind']} {name(rp)} on {rp['node']}: {rp['took_s']:.2f}s "
                 f"(finished {iso(rp['end'])})")
    log.info(f"[health] recovery points since the last checkpoint: {len(done)}, over the limit {len(slow)}, "
             f"flush waits {len(flush)}")
    return {"count": len(done), "slow": len(slow),
            "slowest": [{"node": rp["node"], "kind": rp["kind"], "index": name(rp), "took_s": round(rp["took_s"], 2),
                         "end": iso(rp["end"])} for rp in top],
            "flush_waits": [{"node": n, "keyspace": k, "max_s": f["max"], "first": iso(f["first"]),
                             "last": iso(f["last"])} for (n, k, _), f in sorted(flush.items())]}


# ---------------------------------------------------------------------- shards and memory left behind by drops
# The indexer destroys a shard once no index instance uses it (storageMgr.handleDestroyEmptyShards). A dropped index
# that leaves its shard behind keeps disk space and memory, and a deleted shard file the indexer still holds open
# keeps the space as well. Every index node is looked at in each checkpoint: shard directories (plasma: shards/,
# BHIVE: @bhive/bhive-shards/) that no instance in /getLocalIndexMetadata lists, and deleted files under a shard that
# the indexer process still has open. A finding fails only after it has been there max_orphan_shard_s /
# max_deleted_open_s: a shard is on disk for a while when a rebalance restores it or the destroy has not run yet.
# The indexer sweeps empty shards every indexer.empty_shard_destroy_interval minutes (default 30; run 854, 8.5.0-1528:
# :28:31 and :20:37 every 30 minutes, plus a sweep after some rebalance steps), so an empty shard legitimately lives
# that long. The test sets the interval to 5 minutes (as testrunner base_gsi does), which is why 900 s is enough:
# without that setting use max_orphan_shard_s of 2400 in slo.yml.
SHARD_DIR_RE = re.compile(r"^shard(\d+)$")
SHARD_INSTANCE_RE = re.compile(r"^_(\d+)_(\d+)\.index$")


def collect_shard_ids(metadata):
    """Every shard id under a "shardIds" key anywhere in a /getLocalIndexMetadata reply, as strings."""
    found = set()

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if str(k).lower() == "shardids" and isinstance(v, list):
                    found.update(str(i) for i in v if isinstance(i, (int, str)))
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(metadata)
    return found


def read_shard_state(node, args):
    """{"plasma": {id}, "bhive": {id}, "deleted": [path]} read over SSH from the index node; None when unreadable.
    deleted: files the indexer holds open that no longer exist, under a shard directory."""
    cmd = (f"cd {args.indexer_data_dir} 2>/dev/null || exit 2; echo '#plasma'; ls -1 shards 2>/dev/null; "
           f"echo '#bhive'; ls -1 @bhive/bhive-shards 2>/dev/null; echo '#deleted'; "
           f"pid=$(pgrep -x indexer | head -n 1); "
           f"[ -n \"$pid\" ] && ls -l /proc/$pid/fd 2>/dev/null | grep '(deleted)' | sed 's/.* -> //'; true")
    try:
        rc, out, _ = ssh_exec(node, cmd, args)
    except Exception as e:  # noqa: BLE001 - any SSH failure only makes this check unavailable
        log.warning(f"[shards] {node}: SSH failed, shard directories not checked: {e}")
        return None
    if rc != 0:
        log.warning(f"[shards] {node}: {args.indexer_data_dir} not readable (rc={rc}), shard directories not checked")
        return None
    state, section = {"plasma": set(), "bhive": set(), "deleted": []}, None
    for line in out.splitlines():
        line = line.strip()
        if line in ("#plasma", "#bhive", "#deleted"):
            section = line[1:]
        elif section in ("plasma", "bhive"):
            m = SHARD_DIR_RE.match(line)
            if m:
                state[section].add(m.group(1))
        elif section == "deleted" and "shard" in line:
            state["deleted"].append(line.replace(" (deleted)", ""))
    return state


def shard_evidence(node, sid, kind, args):
    """One line of what is on the node about an orphan shard, read when it is first seen: directory mtime, size and
    file count, indexer file handles under it, and the first and last indexer.log* lines that name it. indexer.log
    rotates every 15 to 30 minutes, so a shard flagged hours later has no log left (run 855: six non-empty shards
    left on .157 at 13:32, found at 20:50 with the log of their creation gone)."""
    sub = "shards" if kind == "plasma" else "@bhive/bhive-shards"
    d = f"{args.indexer_data_dir}/{sub}/shard{sid}"
    cmd = f'''d={d}; echo "dir mtime=$(stat -c %y $d 2>/dev/null | cut -c1-19) size=$(du -sh $d 2>/dev/null | cut -f1) files=$(find $d -type f 2>/dev/null | wc -l)"; pid=$(pgrep -x indexer | head -n 1); echo "open_fds=$(ls -l /proc/$pid/fd 2>/dev/null | grep -c shard{sid})"; cd {args.indexer_log_dir} 2>/dev/null && for f in $(ls indexer.log* 2>/dev/null | sort -t. -k3 -n -r); do case "$f" in *.gz) zcat "$f" ;; *) cat "$f" ;; esac; done | grep -a -F shard{sid} | cut -c1-170 | sed -n '1,2p;$p' '''
    try:
        rc, out, _ = ssh_exec(node, cmd, args)
    except Exception as e:  # noqa: BLE001 - evidence is best effort
        return f"evidence unavailable: {e}"
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return " | ".join(lines[:2]) + (" | log: " + " ... ".join(lines[2:]) if len(lines) > 2 else " | log: no line names it")


def live_instance_partitions(metadata):
    """{(instance id, partition id)} of every index instance in a /getLocalIndexMetadata reply, as strings. A
    non-partitioned index has no partId: its files use partition 0."""
    return {(str(i.get("instId")), str(p.get("partId", 0)))
            for t in (metadata or {}).get("topologies") or [] for d in t.get("definitions") or []
            for i in d.get("instances") or [] for p in i.get("partitions") or []}


def read_shard_instances(node, shards, args):
    """{shard id: {(instance id, partition id)}} from the shard's own meta/shard.json, for shards = {id: kind}; None
    for a shard whose file cannot be read. Plasma lists its index paths under "Instances", BHIVE under "BhiveIds";
    a few binary bytes come before the JSON, so the paths (..._<instance>_<partition>.index/...) are picked out."""
    found = {sid: None for sid in shards}
    cmd = f"cd {args.indexer_data_dir} || exit 2; "
    for sid, kind in sorted(shards.items()):
        path = f"{'shards' if kind == 'plasma' else '@bhive/bhive-shards'}/shard{sid}/meta/shard.json"
        cmd += f"echo '#{sid}'; grep -a -oE '_[0-9]+_[0-9]+[.]index' {path} 2>/dev/null; [ $? -le 1 ] && echo '#read'; "
    try:
        rc, out, _ = ssh_exec(node, cmd + "true", args)
    except Exception as e:  # noqa: BLE001 - unreadable shards stay reported, with a note
        log.warning(f"[shards] {node}: SSH failed, shard.json of {len(shards)} shards not read: {e}")
        return found
    sid, paths = None, set()
    for line in out.splitlines() if rc == 0 else []:
        line = line.strip()
        if line == "#read":
            found[sid] = paths
        elif line.startswith("#"):
            sid, paths = line[1:], set()
        elif SHARD_INSTANCE_RE.match(line):
            paths.add(SHARD_INSTANCE_RE.match(line).groups())
    return found


# TODO: confirm on a run that flushes a bucket. In run 855 live shards were reported as orphans, because the check used
# only the shardIds in /getLocalIndexMetadata: _system instances had none, and for about 30 minutes after a flush the
# recreated instances still named their old shards. A shard missing there now also has to list no live instance in its
# own meta/shard.json. On 8.5.0-1624 (2026-12-22) all 431 shard.json files of the 5 index nodes agreed with the
# metadata and _system instances had shardIds; no flushed bucket or dropped index was there to check.
def shard_orphans_on(cluster, node, args):
    """{"orphans": {id: kind}, "unread": [id], "deleted_open": [path], "dirs": n} for one index node: shard directories
    no index instance lists and whose own shard.json names no live instance either (unread: the orphans whose
    shard.json could not be read), and deleted shard files still held open. None when the node cannot be read. A node whose shard
    ids cannot be read (no shardIds in /getLocalIndexMetadata) reports no orphans rather than calling every
    directory one."""
    state = read_shard_state(node, args)
    if state is None:
        return None
    disk = {sid: "plasma" for sid in state["plasma"]}
    disk.update({sid: "bhive" for sid in state["bhive"]})
    meta = cluster.local_index_metadata(node)
    live = collect_shard_ids(meta) if meta else set()
    if not live and disk:
        log.warning(f"[shards] {node}: no shardIds in /getLocalIndexMetadata, {len(disk)} shard directories "
                    f"not checked for orphans")
        orphans = {}
    else:
        orphans = {sid: kind for sid, kind in disk.items() if sid not in live}
    unread = []
    if orphans:
        in_shard, instances = read_shard_instances(node, orphans, args), live_instance_partitions(meta)
        used = sorted(sid for sid in orphans if (in_shard[sid] or set()) & instances)
        if used:
            log.info(f"[shards] {node}: {len(used)} shards are not in shardIds but hold a live index, not orphans: "
                     f"{used[:8]}")
        orphans = {sid: kind for sid, kind in orphans.items() if sid not in used}
        unread = sorted(sid for sid in orphans if in_shard[sid] is None)
    return {"orphans": orphans, "unread": unread, "deleted_open": sorted(set(state["deleted"])), "dirs": len(disk)}


def shard_findings(cluster, args):
    """{node: shard_orphans_on(node)} for every active index node that could be read."""
    out = {}
    for node in cluster.service_nodes("index"):
        f = shard_orphans_on(cluster, node, args)
        if f is not None:
            out[node] = f
    return out


def destroy_empty_shards(cluster, node):
    """POST /destroyEmptyShards on the node: the indexer destroys the shards plasma reports empty (it ignores the call
    while a rebalance runs). True when the node answered 200."""
    try:
        r = requests.post(f"{cluster.scheme}://{node}:{cluster.index_port}/destroyEmptyShards", auth=cluster.auth,
                          timeout=60, verify=False)
        return r.ok
    except requests.exceptions.RequestException as e:
        log.warning(f"[shards] {node}: POST /destroyEmptyShards failed: {e}")
        return False


def judge_shards(cluster, slo, checks, prev, args):
    """Fail on a shard directory no index uses, or a deleted shard file the indexer holds open, that is still there
    max_orphan_shard_s / max_deleted_open_s (default 900 / 1800) after it was first seen. An orphan past its limit
    gets one on-demand POST /destroyEmptyShards (not while a rebalance runs) and a re-read, once per shard: gone
    afterwards means the periodic sweep had not removed it, still there means plasma does not report it empty (run
    855: six non-empty shards of a dropped scope, never listed by any sweep). Returns what the next checkpoint
    needs: {node: {"orphans": {id: first_seen}, "deleted_open": {path: first_seen}, "dirs": n,
    "destroy_tried": {id: when}}}."""
    if args.skip_shard_check:
        return None
    found, now = shard_findings(cluster, args), now_ts()
    before = (prev or {}).get("shards") or {}
    orphan_limit, deleted_limit = slo.get("max_orphan_shard_s", 900), slo.get("max_deleted_open_s", 1800)
    state = {}
    for node, f in sorted(found.items()):
        old = before.get(node) or {}
        orphans = {sid: (old.get("orphans") or {}).get(sid, now) for sid in f["orphans"]}
        for sid in [i for i in f["orphans"] if i not in (old.get("orphans") or {})][:10]:  # first seen: keep the evidence
            log.info(f"[shards] {node}: new orphan {f['orphans'][sid]} shard {sid}: "
                     f"{shard_evidence(node, sid, f['orphans'][sid], args)}")
        tried = {sid: t for sid, t in (old.get("destroy_tried") or {}).items() if sid in orphans}
        late = [sid for sid, first in orphans.items() if now - first > orphan_limit and sid not in tried]
        cleared = []
        if late and not cluster.rebalance_running():  # the indexer skips the call while a rebalance runs
            if destroy_empty_shards(cluster, node):
                time.sleep(15)
                again = shard_orphans_on(cluster, node, args)
                for sid in late:
                    tried[sid] = now
                    if again is not None and sid not in again["orphans"]:
                        cleared.append(sid)
                log.info(f"[shards] {node}: POST /destroyEmptyShards for {len(late)} late orphans: "
                         f"{len(cleared)} removed, {len(late) - len(cleared)} still there")
        for sid in cleared:
            checks.fail(f"{node}: {f['orphans'][sid]} shard {sid} was on disk with no index instance for "
                        f"{now - orphans[sid]:.0f}s (limit {orphan_limit}s) and went only when POST /destroyEmptyShards "
                        f"ran: the periodic sweep had not removed it")
            orphans.pop(sid)
            tried.pop(sid, None)
        deleted = {p: (old.get("deleted_open") or {}).get(p, now) for p in f["deleted_open"]}
        state[node] = {"orphans": orphans, "deleted_open": deleted, "dirs": f["dirs"], "destroy_tried": tried}
        for sid, first in sorted(orphans.items(), key=lambda kv: kv[1])[:10]:
            if now - first > orphan_limit:
                after = (f", POST /destroyEmptyShards at {iso(tried[sid])} did not remove it" if sid in tried else "")
                after += " (its shard.json could not be read)" if sid in f["unread"] else ""
                checks.fail(f"{node}: {f['orphans'][sid]} shard {sid} is on disk but no index instance lists it, "
                            f"for {now - first:.0f}s (limit {orphan_limit}s): no sweep removed it{after}")
        for path, first in sorted(deleted.items(), key=lambda kv: kv[1])[:5]:
            if now - first > deleted_limit:
                checks.fail(f"{node}: the indexer still holds {path} open, {now - first:.0f}s after it was deleted "
                            f"(limit {deleted_limit}s)")
        log.info(f"[shards] {node}: {f['dirs']} shard directories, {len(orphans)} not used by any index, "
                 f"{len(deleted)} deleted files held open")
    return state


# TODO (run 855, 2026-11-26): give shard_check failures evidence, like the health-check detector already has.
# shard_check after drop_all_indexes flagged shard 6026288111956618161 on .155 at 2026-11-26 16:28 PST. It turned out
# to host the live bucket4 _system ix_system_query (shard_orphans_on now looks for that in shard.json), but finding that took
# manual log-digging. For each flagged shard, before failing:
#   1. log shard_evidence(node, sid, kind, args) (mtime, size, files, open fds, first/last indexer.log lines);
#   2. grep the node's indexer.log for "handleDestroyEmptyShards destroying empty shards" during the wait and say
#      whether the shard ever appeared in a list (never listed = plasma does not consider it empty);
#   3. call destroy_empty_shards(cluster, node) once (not during a rebalance), re-read, and report gone / still there.
# A longer --timeout does not help for a shard that holds a live instance. Related: parked orphan finding (row 38,
# .157 six shards).
def shard_check(cluster, ds, args):
    """Wait until no shard directory is left without an index and no deleted shard file is held open on any index
    node, for --timeout seconds at most. Run it after drop_all_indexes: once every user index is gone, the shards
    that remain are the ones of the _system indexes, which stay listed in /getLocalIndexMetadata."""
    checks = Checks("shard_check")
    deadline, found = now_ts() + args.timeout, {}
    while True:
        found = shard_findings(cluster, args)
        bad = {n: f for n, f in found.items() if f["orphans"] or f["deleted_open"]}
        if not bad or now_ts() >= deadline:
            break
        time.sleep(30)
    if not found:
        checks.fail("no index node could be read: shard directories not checked")
    for node, f in sorted(bad.items()):
        if f["orphans"]:
            checks.fail(f"{node}: {len(f['orphans'])} shard directories no index uses after {args.timeout}s: "
                        f"{sorted(f['orphans'].items())[:8]}"
                        + (f", shard.json not readable for {f['unread'][:8]}" if f["unread"] else ""))
        if f["deleted_open"]:
            checks.fail(f"{node}: {len(f['deleted_open'])} deleted shard files still held open: "
                        f"{f['deleted_open'][:4]}")
    log.info(f"[shard_check] {{node: shard directories}} {({n: f['dirs'] for n, f in found.items()})}")
    checks.report()


def drop_memory_check(cluster, ds, args):
    """After drop_all_indexes: the index storage memory (memory_used_storage) of every node must be under
    --max_storage_mb within --timeout seconds. Memory the dropped indexes do not give back is the leak. A node whose
    storage memory cannot be read by then fails too."""
    checks = Checks("drop_memory_check")
    limit, deadline, used = args.max_storage_mb * 2 ** 20, now_ts() + args.timeout, {}
    while True:
        used = {n: (s or {}).get("memory_used_storage") for n, s in collect_indexer(cluster, [], node_stats=True).items()}
        over = {n: u for n, u in used.items() if u is not None and u > limit}
        unread = sorted(n for n, u in used.items() if u is None)
        if (used and not over and not unread) or now_ts() >= deadline:
            break
        time.sleep(15)
    if not used:
        checks.fail("no index node answered: index storage memory not checked")
    if unread:
        checks.fail(f"no memory_used_storage from {unread} within {args.timeout}s: storage memory not checked there")
    if over:
        checks.fail(f"index storage memory still over {args.max_storage_mb} MB {args.timeout}s after every index was "
                    f"dropped: " + ", ".join(f"{n} {u / 2 ** 20:.0f} MB" for n, u in sorted(over.items())))
    log.info(f"[drop_memory_check] storage memory MB "
             f"{({n: None if u is None else round(u / 2 ** 20) for n, u in used.items()})}")
    checks.report()


# ---------------------------------------------------------------------- memory quota not honoured (CBSE-24168)
# Apple, 8.0.3: after an indexer restart Plasma's active quota stayed at an old 460 MB on one index node while the others
# ran at 400 GB (MB-75449: recovery restores the quota saved in a checkpoint and the memory tuner misses it). The
# mutation queue of that node was full ("Waiting for Node Alloc for 276000 Milliseconds") and its index builds sat
# at under 1%. No quota is changed here; the same state is looked for in every checkpoint, after the indexer restarts
# the test already causes: (1) a node whose Plasma active quota is a small share of its own index quota or of its
# peers' that stays at one value (within plasma_quota_stuck_pct) for max_low_plasma_quota_s, and (2) a mutation queue
# that waits minutes for memory. Normal in run 847: Plasma quota 0.70-1.0 x the median of the other nodes, mutation
# queue waits up to 18 s. A low quota alone is not enough: on 8.5 index_storage_current_quota is only Plasma's share of
# the storage quota, which the memory tuner splits with BHIVE. Run 859: .153/.154 hold the big BHIVE indexes, the tuner
# gave BHIVE ~22 of ~27 GB and Plasma 4.1-5.8 GB (about its working set), retuned every few minutes; MB-75449 is a
# quota that does not move.
PLASMA_QUOTA_RE = re.compile(r"^index_storage_current_quota\s+([0-9.eE+]+)\s*$", re.MULTILINE)
ALLOC_WAIT_RE = re.compile(r"Waiting for Node Alloc for (\d+) Milliseconds KeyspaceId (\S+)")


def plasma_current_quota(cluster, node):
    """Plasma's active memory quota of one index node (index_storage_current_quota, bytes) or None."""
    url = f"{cluster.scheme}://{node}:{cluster.index_port}/_prometheusMetrics"
    try:
        r = requests.get(url, auth=cluster.auth, timeout=30, verify=False)
    except requests.exceptions.RequestException:
        return None
    m = PLASMA_QUOTA_RE.search(r.text) if r.ok else None
    return int(float(m.group(1))) if m else None


def judge_plasma_quota(cluster, slo, checks, prev, indexer):
    """Fail when a node's Plasma active quota is under min_plasma_quota_pct (5) of its index quota, or under
    min_plasma_quota_peer_ratio (0.25) of the median of the other index nodes', and stays within
    plasma_quota_stuck_pct (1) of the value first seen low for max_low_plasma_quota_s (300). A low quota that the
    tuner keeps moving (BHIVE/Plasma split) is only logged. Returns {node: [first seen low, quota then]} for the
    next checkpoint."""
    limit_s, min_pct = slo.get("max_low_plasma_quota_s", 300), slo.get("min_plasma_quota_pct", 5.0)
    peer_ratio, now = slo.get("min_plasma_quota_peer_ratio", 0.25), now_ts()
    stuck_pct = slo.get("plasma_quota_stuck_pct", 1.0)
    plasma = {n: plasma_current_quota(cluster, n) for n in cluster.service_nodes("index")}
    before, state = (prev or {}).get("plasma_quota") or {}, {}
    for node, p in sorted(plasma.items()):
        if not p:
            continue
        quota = ((indexer or {}).get(node) or {}).get("memory_quota")
        others = sorted(v for k, v in plasma.items() if k != node and v)
        why = None
        if quota and p < quota * min_pct / 100:
            why = f"{p / 2 ** 20:.0f} MB, {100.0 * p / quota:.1f}% of its {quota / 2 ** 20:.0f} MB index quota (limit {min_pct}%)"
        elif len(others) >= 2 and p < others[len(others) // 2] * peer_ratio:
            why = (f"{p / 2 ** 20:.0f} MB, under {peer_ratio:.0%} of the other index nodes' median "
                   f"{others[len(others) // 2] / 2 ** 20:.0f} MB")
        if why:
            seen = before.get(node)
            # older state files kept only the first-seen time
            if isinstance(seen, list) and len(seen) == 2 and abs(p - seen[1]) <= seen[1] * stuck_pct / 100:
                state[node] = seen
            else:
                state[node] = [now, p]
                if isinstance(seen, list) and len(seen) == 2:
                    log.info(f"[plasma_quota] {node}: low but retuned {seen[1] / 2 ** 20:.0f} -> "
                             f"{p / 2 ** 20:.0f} MB (BHIVE/Plasma split), not stuck")
            if now - state[node][0] > limit_s:
                checks.fail(f"{node}: Plasma's active memory quota is {why}, unchanged for {now - state[node][0]:.0f}s "
                            f"(limit {limit_s}s): left low by the tuner or recovery (CBSE-24168 / MB-75449)")
    log.info(f"[plasma_quota] MB per node: {({n: round(p / 2 ** 20) for n, p in sorted(plasma.items()) if p})}")
    return state


def judge_alloc_waits(logs, slo, checks, since, node_since=None):
    """Fail on a mutation queue that waited max_mutation_alloc_wait_ms (120000) or more for memory since the last
    checkpoint: ingest on that keyspace is starved and its index builds stall."""
    if logs is None:
        return
    logs, _ = logs
    limit = slo.get("max_mutation_alloc_wait_ms", 120000)
    for node, (_, lines) in sorted(logs.items()):
        hits = []
        for line in set(lines):
            m = ALLOC_WAIT_RE.search(line)
            ts = parse_log_timestamp(line) if m else None
            if ts is not None and ts >= (node_since or {}).get(node, since) and int(m.group(1)) >= limit:
                hits.append((int(m.group(1)), ts, m.group(2)))
        for wait, ts, keyspace in sorted(hits, reverse=True)[:3]:
            checks.fail(f"{node}: {iso(ts)} the mutation queue of {keyspace} waited {wait / 1000:.0f}s for memory "
                        f"(limit {limit / 1000:.0f}s): ingest starved, index builds stall (CBSE-24168)")


def judge_monitor(slo, checks, prev, args):
    """Monitor events since the previous checkpoint. Returns how far monitor.json was read (its `updated`): the next
    check starts there, so an event written while this check still runs is judged then."""
    since = (prev or {}).get("monitor_read") or (prev or {}).get("time", 0)
    mon = read_json(os.path.join(args.state_dir, "monitor.json"))
    if not mon:
        checks.check(args.expect_monitor, "no monitor state: start -a monitor in the background")
        return since
    if mon.get("alive") and now_ts() - mon.get("updated", 0) > max(120, 4 * args.monitor_interval):
        checks.fail(f"monitor has not reported for {now_ts() - mon.get('updated', 0):.0f}s")
    if args.expect_monitor and not mon.get("alive"):
        checks.fail(f"the monitor is not running: it stopped at {iso(mon.get('updated', 0))}")
    tolerated = set(slo.get("tolerate_events", []))
    counts = {}
    for e in mon.get("events", []):
        if e["t"] < since or e["type"].endswith("_end"):
            continue
        counts[e["type"]] = counts.get(e["type"], 0) + 1
        msg = (f"{e['type']} at {e['time']} node={e.get('node')} {e.get('index', '')} "
               f"{ {k: v for k, v in e.items() if k not in ('t', 'time', 'type', 'node', 'index')} }")
        checks.check(e["type"] not in tolerated, msg)
    log.info(f"[health] monitor events since the last checkpoint: {counts or 'none'}")
    return mon.get("updated") or since


def server_side_requests(cluster, since_ts, checks):
    stmt = ('SELECT c.requestTime, c.elapsedTime, c.state, c.node, c.clientContextID, c.scanConsistency, '
            'SUBSTR(c.statement, 0, 100) AS stmt FROM system:completed_requests AS c '
            'WHERE c.clientContextID LIKE "qim-%" AND STR_TO_MILLIS(c.requestTime) >= $since '
            'AND (c.state != "completed" OR c.errorCount > 0) ORDER BY c.requestTime DESC LIMIT 20')
    ok, rows, body, _ = cluster.query(stmt, timeout=120, params={"$since": int(since_ts * 1000),
                                                                  "scan_consistency": "not_bounded"})
    if not ok:
        checks.warn(f"system:completed_requests unreadable: {cluster.errors(body)[:200]}")
        return
    for r in rows:
        log.info(f"[health]   server-side {r.get('state')} {r.get('elapsedTime')} {r.get('scanConsistency')} "
                 f"node={r.get('node')} ctx={r.get('clientContextID')} {r.get('stmt')}")


def baseline_snapshot(indexer, window_summary, graphs=None):
    """Per index name (all instances, all nodes) and per node figures that must not drift without cause. graphs
    (storage_graphs) gives the BHIVE graph counts where the flat /stats has none (8.5)."""
    per_index = {}
    for node, snap in (indexer or {}).items():
        for key, st in (snap or {}).get("indexes", {}).items():
            bucket = key.split(":")[0]
            name = f"{bucket}:{index_base_name(key)}"
            a = per_index.setdefault(name, {"items": 0, "data_size": 0, "disk_size": 0, "rr_weighted": 0.0,
                                            "graphs": None, "latency_ns": []})
            items = st.get("items_count") or 0
            a["items"] += items
            a["data_size"] += st.get("data_size") or 0
            a["disk_size"] += st.get("disk_size") or 0
            a["rr_weighted"] += items * (st.get("resident_percent") or 0)
            if graph_stat(st) is not None:
                a["graphs"] = (a["graphs"] or 0) + graph_stat(st)
            if st.get("avg_scan_latency"):
                a["latency_ns"].append(st["avg_scan_latency"])
    for (b, _, _, name), g in (graphs or {}).items():
        if f"{b}:{name}" in per_index:
            per_index[f"{b}:{name}"]["graphs"] = g["graphs"]
    for a in per_index.values():
        a["rr"] = a.pop("rr_weighted") / a["items"] if a["items"] else None
        a["bytes_per_item"] = a["data_size"] / a["items"] if a["items"] else None
        lat = a.pop("latency_ns")
        a["avg_scan_latency_ms"] = sum(lat) / len(lat) / 1e6 if lat else None
    nodes = {n: {k: (s or {}).get(k) for k in ("memory_used", "memory_used_storage", "avg_resident_percent")}
             for n, s in (indexer or {}).items()}
    return {"indexes": per_index, "nodes": nodes, "queries": window_summary or {}}


def capture_baseline(cluster, ds, args):
    datasets = target_datasets(ds, args)
    cp = read_json(os.path.join(args.state_dir, "checkpoint.json"), {})
    snap = baseline_snapshot(collect_indexer(cluster, datasets, node_stats=True), cp.get("window_summary"),
                             storage_graphs(cluster, {d.bucket for d in datasets}))
    snap.update({"label": args.label, "time": now_ts(), "from_checkpoint": cp.get("label")})
    write_json_atomic(os.path.join(args.state_dir, f"baseline_{args.label}.json"), snap)
    log.info(f"[capture_baseline] {args.label}: {len(snap['indexes'])} indexes, {len(snap['queries'])} query windows "
             f"(from checkpoint {cp.get('label')})")


def judge_baseline(slo, checks, baseline, current):
    """MB-75134 class: same items and workload, but size per item, resident ratio, memory or latency moved."""
    size_ratio = slo.get("max_size_per_item_ratio", 2.0)
    rows = []
    for name, b in sorted(baseline["indexes"].items()):
        c = current["indexes"].get(name)
        if not c or not b.get("items") or not c.get("items"):
            continue
        if b.get("bytes_per_item") and c.get("bytes_per_item"):
            r = c["bytes_per_item"] / b["bytes_per_item"]
            if r > size_ratio or r < 1.0 / size_ratio:
                checks.fail(f"{name}: data size per item {b['bytes_per_item']:.0f} -> {c['bytes_per_item']:.0f} bytes "
                            f"(x{r:.2f}) with {b['items']} -> {c['items']} items")
        if b.get("rr") and c.get("rr") is not None and c["rr"] < b["rr"] / slo.get("max_rr_drop_ratio", 3.0):
            checks.fail(f"{name}: resident ratio {b['rr']:.0f}% -> {c['rr']:.0f}%")
        if b.get("graphs") and c.get("graphs") == 0:
            checks.fail(f"{name}: num_centroids_with_graph {b['graphs']} -> 0 (BHIVE graphs not rebuilt, MB-75135)")
        lb, lc = b.get("avg_scan_latency_ms"), c.get("avg_scan_latency_ms")
        if lb and lc and lc > lb * slo.get("max_p95_growth_ratio", 3.0) and lc > 5:
            checks.scan_fail("latency_regression", f"{name}: avg scan latency {lb:.1f} -> {lc:.1f} ms")
        rows.append((name, b["items"], c["items"], f"{(b.get('bytes_per_item') or 0):.0f}",
                     f"{(c.get('bytes_per_item') or 0):.0f}", f"{(b.get('rr') or 0):.0f}", f"{(c.get('rr') or 0):.0f}",
                     b.get("graphs"), c.get("graphs")))
    print_table(["index", "items_b", "items_now", "B/item_b", "B/item_now", "rr_b", "rr_now", "graphs_b", "graphs_now"],
                rows)
    mem_b = [n.get("memory_used") or 0 for n in baseline["nodes"].values()]
    mem_c = [n.get("memory_used") or 0 for n in current["nodes"].values()]
    data_b = sum(i["data_size"] for i in baseline["indexes"].values())
    data_c = sum(i["data_size"] for i in current["indexes"].values())
    if mem_b and mem_c and sum(mem_b) and data_b:
        mem_ratio = (sum(mem_c) / len(mem_c)) / (sum(mem_b) / len(mem_b))
        if mem_ratio > slo.get("max_mem_growth_ratio", 1.3) and data_c <= data_b:
            checks.fail(f"indexer memory up x{mem_ratio:.2f} while index data went {data_b / 2**30:.1f} -> "
                        f"{data_c / 2**30:.1f} GiB")
    for q, b in sorted(baseline.get("queries", {}).items()):
        c = current["queries"].get(q)
        if not c or b.get("n", 0) < 20 or c.get("n", 0) < 20 or not b.get("p95") or not c.get("p95"):
            continue
        if c["p95"] > b["p95"] * slo.get("max_p95_growth_ratio", 3.0) and c["p95"] > 50:
            checks.fail(f"{q}: p95 {b['p95']} -> {c['p95']} ms under the same workload")


def target_datasets(ds, args):
    if not args.targets:
        return [ds]
    out = []
    for item in args.targets.split(","):
        name, bucket = item.split(":")
        out.append(Dataset(name, bucket, args.datasets_dir))
    return out


def health_check(cluster, ds, args):
    datasets = target_datasets(ds, args)
    label = args.label or "checkpoint"
    slo_by_tag = {d.tag: d.slo(args.profile) for d in datasets}
    slo = slo_by_tag[datasets[0].tag]  # cluster-wide limits (indexer, monitor) come from the first target
    checks = Checks(f"health:{label}")
    cp_path = os.path.join(args.state_dir, "checkpoint.json")
    prev = read_json(cp_path)
    started = now_ts()
    log.info(f"[health] {label}: {[d.tag for d in datasets]} profile {args.profile or 'default'}, previous "
             f"checkpoint {prev.get('label') + ' at ' + iso(prev['time']) if prev else 'none'}")
    if args.during_rebalance or args.window:
        observe(cluster, slo, checks, args)
    if args.post_topology or args.expect_disruption_s:
        wait_ready(cluster, datasets, slo, checks, args)
        wait_drain(cluster, datasets, slo, checks)
        if args.post_topology:
            judge_post_topology(cluster, datasets, slo, checks)
    elif slo["require_indexes_ready"]:
        for p in not_ready(cluster, datasets)[:10]:
            checks.fail(p)

    # the checkpoint's time: what happens from here on, while the checks below still run, belongs to the next check
    read_at = now_ts()
    lanes = load_lanes(args.state_dir)
    indexer = collect_indexer(cluster, datasets, node_stats=True)
    try:
        inventory = index_inventory(cluster, datasets)
        judge_inventory(checks, prev, inventory, datasets, args)
    except (requests.exceptions.RequestException, ValueError) as e:
        checks.fail(f"/indexStatus unavailable, index loss not checked: {e}")
        inventory = (prev or {}).get("inventory")
    since = prev["time"] if prev else started
    window_s = read_at - since
    window_summary = judge_lanes(slo_by_tag, checks, prev, lanes, window_s, args)
    judge_indexer(slo, checks, prev, indexer)
    judge_resident_ratio(slo, checks, prev, indexer)
    monitor_read = judge_monitor(slo, checks, prev, args)
    logs = None if args.skip_warmup_logs else read_indexer_logs(cluster, args)
    # {node: its clock when its logs were last read}; a node whose logs could not be read now keeps the old value
    node_since = (prev or {}).get("logs_read") or {}
    logs_read = {n: t for n, t in node_since.items() if n in indexer}
    logs_read.update({n: node_now for n, (node_now, _) in (logs[0] if logs else {}).items()})
    warmups = judge_warmups(cluster, slo, checks, prev, args, since, logs, node_since)
    recovery_points = judge_recovery_points(cluster, slo, checks, args, since, logs, node_since)
    shards = judge_shards(cluster, slo, checks, prev, args)
    plasma_quota = judge_plasma_quota(cluster, slo, checks, prev, indexer)
    judge_alloc_waits(logs, slo, checks, since, node_since)
    server_side_requests(cluster, since, checks)
    if args.baseline:
        baseline = read_json(os.path.join(args.state_dir, f"baseline_{args.baseline}.json"))
        if not baseline:
            checks.fail(f"baseline {args.baseline} not found: run -a capture_baseline --label {args.baseline}")
        else:
            judge_baseline(slo, checks, baseline, baseline_snapshot(
                indexer, window_summary, storage_graphs(cluster, {d.bucket for d in datasets})))

    history = (prev or {}).get("history", [])
    history.append({"label": label, "time": now_ts(), "failures": len(checks.failures), "warnings": len(checks.warnings),
                    "warmups": warmups, "recovery_points": recovery_points, "scan": checks.scan_totals()})
    write_json_atomic(cp_path, {"label": label, "time": read_at, "lanes": lanes, "indexer": indexer,
                                "monitor_read": monitor_read, "logs_read": logs_read,
                                "inventory": inventory, "shards": shards, "plasma_quota": plasma_quota,
                                "window_summary": window_summary, "history": history[-200:]})
    checks.report(warn_only=args.warn_only, run_so_far=scan_run_so_far(history))


def scan_run_so_far(history):
    """'N of M checkpoints had scan problems (labels); totals ...' over the run's health checkpoints."""
    hit = [h for h in history if h.get("scan")]
    if not hit:
        return None
    totals = {}
    for h in hit:
        for k, v in h["scan"].items():
            totals[k] = totals.get(k, 0) + v
    labels = [h["label"] for h in hit]
    shown = ", ".join(labels[-8:]) + (f" (+{len(labels) - 8} earlier)" if len(labels) > 8 else "")
    return (f"{len(hit)} of {len(history)} checkpoints had scan problems ({shown}); totals: "
            f"{Checks('x').scan_headline(totals)}")


# ---------------------------------------------------------------------- vector recall against ground truth
# File formats as in query_manager: .ivecs / .bvecs rows of (int32 dim, dim x int32 | uint8); .gt header
# (int32 queries, int32 k) then queries x k int32 ids; .csr header 3 x uint64 (rows, cols, nnz), indptr
# (rows+1) x uint64, nnz x uint32 indices, nnz x float32 values. Only the rows needed are read.
def read_vec_rows(path, rows, dtype):
    """{row: list} from an .ivecs (dtype 'i') or .bvecs (dtype 'B') file."""
    size = 4 if dtype == "i" else 1
    out = {}
    with open(path, "rb") as f:
        dim = struct.unpack("<i", f.read(4))[0]
        for r in rows:
            f.seek(r * (4 + dim * size) + 4)
            out[r] = list(struct.unpack(f"<{dim}{dtype}", f.read(dim * size)))
    return out


def read_gt_rows(path, rows):
    """{row: ids} from a .gt file (MS MARCO sparse ground truth)."""
    out = {}
    with open(path, "rb") as f:
        nq, k = struct.unpack("<ii", f.read(8))
        for r in rows:
            if r >= nq:
                raise SystemExit(f"{path} has {nq} queries, row {r} asked")
            f.seek(8 + r * k * 4)
            out[r] = list(struct.unpack(f"<{k}i", f.read(k * 4)))
    return out


def read_csr_rows(path, rows):
    """{row: [[indices], [values]]} from a .csr file (sparse query vectors)."""
    out = {}
    with open(path, "rb") as f:
        n, _, nnz = struct.unpack("<QQQ", f.read(24))
        indptr_at, indices_at = 24, 24 + (n + 1) * 8
        values_at = indices_at + nnz * 4
        for r in rows:
            f.seek(indptr_at + r * 8)
            start, end = struct.unpack("<QQ", f.read(16))
            f.seek(indices_at + start * 4)
            idx = list(struct.unpack(f"<{end - start}I", f.read((end - start) * 4)))
            f.seek(values_at + start * 4)
            val = [round(v, 6) for v in struct.unpack(f"<{end - start}f", f.read((end - start) * 4))]
            out[r] = [idx, val]
    return out


def read_queries(path, rows):
    if path.endswith(".csr"):
        return read_csr_rows(path, rows)
    return {r: [float(x) for x in v] for r, v in read_vec_rows(path, rows, "B" if path.endswith(".bvecs") else "f").items()}


def read_groundtruth(path, rows, k):
    gt = read_gt_rows(path, rows) if path.endswith(".gt") else read_vec_rows(path, rows, "i")
    return {r: ids[:k] for r, ids in gt.items()}


def recall_rows(ds, case, args):
    """The fixed query-file rows of a case (same rows every run, so labels and computed ground truth agree)."""
    return sorted(random.Random(f"{ds.name}:{case['id']}").sample(range(args.recall_query_pool), args.recall_queries))


def gt_path(args, ds, case):
    return os.path.join(args.state_dir, f"gt_{ds.name}_{case['id']}.json")


# ground truth computed from the base files (cases with `groundtruth: computed`): exact top-k of the query rows
# over the base rows [lo, hi) the case's filter selects. Dense: bigann_base.bvecs rows (132-byte records), L2.
# Sparse: collection.vecs lines "<id>\t[indices]\t[values]" (record i = line i), inner product (DOT).
def dense_base_rows(path, lo, hi):
    import numpy as np
    with open(path, "rb") as f:
        f.seek(lo * 132)
        raw = np.frombuffer(f.read((hi - lo) * 132), dtype=np.uint8)
    return raw.reshape(hi - lo, 132)[:, 4:].astype(np.float32)


def sparse_base_rows(path, lo, hi):
    """(row, indices, values) for lines lo..hi-1 of a collection.vecs file."""
    import numpy as np
    with open(path, encoding="utf-8") as f:
        row = 0
        for line in f:
            if not line.strip():
                continue
            if row >= hi:
                break
            if row >= lo:
                _, idx, val = line.rstrip("\n").split("\t")[:3]
                idx, val = idx.strip()[1:-1], val.strip()[1:-1]
                yield (row, np.array(idx.split(","), dtype=np.int64) if idx else np.zeros(0, np.int64),
                       np.array(val.split(","), dtype=np.float32) if val else np.zeros(0, np.float32))
            row += 1


def merge_topk(best, rows, scores, k, largest):
    """best: (rows (nq, k), scores (nq, k)) so far; rows/scores of a new chunk (nq, n). Keeps the k best per query."""
    import numpy as np
    if best is not None:
        rows, scores = np.concatenate([best[0], rows], axis=1), np.concatenate([best[1], scores], axis=1)
    order = np.argsort(-scores if largest else scores, axis=1, kind="stable")[:, :k]
    return np.take_along_axis(rows, order, axis=1), np.take_along_axis(scores, order, axis=1)


def compute_dense_gt(base, lo, hi, queries, k, chunk=20000):
    import numpy as np
    q = np.array(queries, dtype=np.float32)
    qq, best = (q * q).sum(1), None
    for start in range(lo, hi, chunk):
        x = dense_base_rows(base, start, min(hi, start + chunk))
        d = (x * x).sum(1)[None, :] - 2 * q @ x.T + qq[:, None]
        rows = np.broadcast_to(np.arange(start, start + len(x)), d.shape)
        best = merge_topk(best, rows, d, k, largest=False)
    return best[0].tolist()


def compute_sparse_gt(base, lo, hi, queries, k, chunk=10000):
    import numpy as np
    vocab = np.array(sorted({t for qi, _ in queries for t in qi}), dtype=np.int64)
    qm = np.zeros((len(vocab), len(queries)), dtype=np.float32)
    for j, (qi, qv) in enumerate(queries):
        qm[np.searchsorted(vocab, qi), j] = qv
    best, rows, scores = None, [], []
    for row, idx, val in sparse_base_rows(base, lo, hi):
        cols = np.searchsorted(vocab, idx)
        ok = cols < len(vocab)
        ok[ok] = vocab[cols[ok]] == idx[ok]
        rows.append(row)
        scores.append(val[ok] @ qm[cols[ok]] if ok.any() else np.zeros(len(queries), np.float32))
        if len(rows) == chunk:
            best = merge_topk(best, np.broadcast_to(np.array(rows), (len(queries), len(rows))),
                              np.array(scores).T, k, largest=True)
            rows, scores = [], []
    if rows:
        best = merge_topk(best, np.broadcast_to(np.array(rows), (len(queries), len(rows))), np.array(scores).T, k,
                          largest=True)
    return best[0].tolist()


def recall_groundtruth(cluster, ds, args):
    """Exact ground truth for the recall.yml cases with `groundtruth: computed` (--cases): each case's fixed query
    rows against the base rows its filter selects, from --bigann_base (dense, L2) or --sparse_vecs (sparse, DOT).
    Saved to the state dir; recall_check reads it. Run once: the bucket's data must stay what was loaded."""
    spec = load_yaml(os.path.join(args.datasets_dir, ds.name, "recall.yml"))
    wanted = set(args.cases.split(",")) if args.cases else None
    for c in spec["cases"]:
        if c.get("groundtruth") != "computed" or (wanted and c["id"] not in wanted):
            continue
        k, (lo, hi) = c.get("k", spec.get("k", 10)), c["rows"]
        rows = recall_rows(ds, c, args)
        queries = read_queries(c.get("query_file", spec.get("query_file")), rows)
        start = now_ts()
        if c["vector"] == "dense":
            gt = compute_dense_gt(args.bigann_base, lo, hi, [queries[r] for r in rows], k)
        else:
            gt = compute_sparse_gt(args.sparse_vecs, lo, hi, [queries[r] for r in rows], k)
        write_json_atomic(gt_path(args, ds, c), {"case": c["id"], "rows": rows, "k": k, "base_rows": [lo, hi],
                                                 "gt": {str(r): ids for r, ids in zip(rows, gt)}})
        log.info(f"[recall_groundtruth] {c['id']}: top {k} of {len(rows)} queries over rows {lo}..{hi} "
                 f"in {now_ts() - start:.0f}s")


def recall_check(cluster, ds, args):
    """Recall of each case in the dataset's recall.yml (--cases to choose): fixed query rows, through the index the
    case names, recall@k against exact ground truth (a file, or `computed` by recall_groundtruth). With
    --recall_duration_s the cases are queried round robin until that time is up (at least one full pass) and each
    case's recall is averaged over every execution. Fails under slo min_mean_recall, when more than
    max_low_recall_pct of the executions are under low_recall, on errors, and with --compare_to when a case's mean
    dropped by more than max_recall_drop points."""
    spec = load_yaml(os.path.join(args.datasets_dir, ds.name, "recall.yml"))
    slo = ds.slo(args.profile)
    checks = Checks(f"recall_check:{ds.tag}:{args.label}")
    wanted = set(args.cases.split(",")) if args.cases else None
    cases = [c for c in spec["cases"] if wanted is None or c["id"] in wanted]
    if wanted and wanted - {c["id"] for c in cases}:
        raise SystemExit(f"unknown recall cases {sorted(wanted - {c['id'] for c in cases})}")
    role = (args.keyspaces or ds.default_keyspace).split(",")[0]
    min_mean, low, max_low = (slo.get("min_mean_recall", 70), slo.get("low_recall", 70),
                              slo.get("max_low_recall_pct", 20))
    prepared = []
    counted = {}
    # a ryw_probe on this keyspace keeps its own documents there (random vectors, not base rows): not counted
    no_probe = 'META(d).id NOT LIKE "ryw::%"' if (ds.ryw or {}).get("keyspace") == role else None
    for c in list(cases):
        lo, hi = c["rows"]
        where = c.get("count_where")
        if where not in counted:
            conditions = " AND ".join(x for x in (f"({where})" if where else None, no_probe) if x)
            stmt = f"SELECT RAW COUNT(1) FROM {ds.ks(role)} AS d" + (f" WHERE {conditions}" if conditions else "")
            ok, res, body, _ = cluster.query(stmt, timeout=600, params={"scan_consistency": "request_plus"})
            counted[where] = res[0] if ok and res else f"error: {cluster.errors(body)[:200]}"
        n = counted[where]
        if n != hi - lo:
            checks.fail(f"{c['id']}: {'WHERE ' + where if where else 'the collection'} selects {n} documents, but its "
                        f"ground truth covers rows {lo}..{hi} ({hi - lo}): the data is not what the ground truth "
                        f"assumes, case not scored")
            cases.remove(c)
    if not cases:
        checks.report()
        return
    for c in cases:
        k, nprobe = c.get("k", spec.get("k", 10)), c.get("nprobe", spec.get("nprobe", 64))
        rows = recall_rows(ds, c, args)
        if c["groundtruth"] == "computed":
            saved = read_json(gt_path(args, ds, c))
            if not saved or saved["rows"] != rows or saved["k"] < k:
                raise SystemExit(f"recall_check: no computed ground truth for {c['id']} with these query rows: run "
                                 f"-a recall_groundtruth --cases {c['id']} (same --recall_queries) first")
            gt = {r: saved["gt"][str(r)][:k] for r in rows}
        else:
            gt = read_groundtruth(c["groundtruth"], rows, k)
        prepared.append({"case": c, "k": k, "nprobe": nprobe, "rows": rows, "gt": gt,
                         "qvecs": read_queries(c.get("query_file", spec.get("query_file")), rows),
                         "stmt": c["stmt"].replace("{ks}", ds.ks(role)), "recalls": [], "errors": 0})
    order = [(p, p["rows"][i]) for i in range(max(len(p["rows"]) for p in prepared)) for p in prepared
             if i < len(p["rows"])]
    start, passes = now_ts(), 0
    while True:
        for p, r in order:
            ok, res, body, _ = cluster.query(p["stmt"], timeout=args.query_timeout or 120,
                                             params={"$qvec": p["qvecs"][r], "$nprobe": p["nprobe"],
                                                     "scan_consistency": "not_bounded"})
            if not ok:
                p["errors"] += 1
                if p["errors"] <= 3:
                    checks.warn(f"{p['case']['id']}: query vector {r}: {cluster.errors(body)[:300]}")
                p["recalls"].append(0.0)
                continue
            ids = {x.get("id") for x in res if isinstance(x, dict)}
            p["recalls"].append(100.0 * len(set(p["gt"][r]) & ids) / p["k"])
        passes += 1
        if now_ts() - start >= args.recall_duration_s:
            break
    rows_out, results = [], {}
    for p in prepared:
        cid, rec, n = p["case"]["id"], p["recalls"], len(p["recalls"])
        mean = sum(rec) / n
        low_pct = 100.0 * sum(1 for x in rec if x < low) / n
        results[cid] = {"mean": round(mean, 2), "low_pct": round(low_pct, 2), "errors": p["errors"],
                        "min": min(rec), "executions": n, "queries": len(p["rows"])}
        if p["errors"] > max(3, n // 100):
            checks.fail(f"{cid}: {p['errors']} of {n} recall queries failed")
        if mean < min_mean:
            checks.fail(f"{cid}: mean recall@{p['k']} {mean:.1f}% < {min_mean}% over {n} executions")
        if low_pct > max_low:
            checks.fail(f"{cid}: {low_pct:.0f}% of {n} executions have recall@{p['k']} under {low}% "
                        f"(limit {max_low}%)")
        rows_out.append((cid, p["k"], p["nprobe"], len(p["rows"]), n, f"{mean:.1f}", f"{min(rec):.0f}",
                         f"{low_pct:.0f}", p["errors"]))
    path = lambda label: os.path.join(args.state_dir, f"recall_{label}_{ds.name}_{ds.bucket}.json")  # noqa: E731
    write_json_atomic(path(args.label), {"label": args.label, "time": now_ts(), "seconds": round(now_ts() - start),
                                         "passes": passes, "cases": results})
    log.info(f"[recall_check] {passes} pass(es) over {len(order)} queries in {now_ts() - start:.0f}s")
    print_table(["case", "k", "nprobe", "queries", "executions", "mean %", "min %", f"< {low}% (%)", "errors"],
                rows_out)
    if args.compare_to:
        base = read_json(path(args.compare_to))
        if not base:
            checks.fail(f"no recall result {args.compare_to} to compare with")
        else:
            drop = slo.get("max_recall_drop", 10)
            for cid, r in results.items():
                b = (base.get("cases") or {}).get(cid)
                if b and b["mean"] - r["mean"] > drop:
                    checks.fail(f"{cid}: mean recall {b['mean']}% at {args.compare_to} -> {r['mean']}% "
                                f"(dropped more than {drop} points)")
    checks.report()


# ---------------------------------------------------------------------- AWR / AUS and plan stability (query_manager)
def unwrap_row(rows):
    """First row of SELECT * FROM system:x (nested under the keyspace name) as a plain dict."""
    row = rows[0] if rows else {}
    if isinstance(row, dict) and len(row) == 1 and isinstance(next(iter(row.values())), dict):
        return next(iter(row.values()))
    return row


def run_statements(cluster, checks, statements):
    for stmt in statements:
        ok, _, body, _ = cluster.query(stmt, timeout=120, params={"scan_consistency": "not_bounded"})
        if not ok:
            checks.fail(f"{stmt[:120]}: {cluster.errors(body)[:300]}")


def awr_aus(cluster, ds, args):
    """--mode enable: Auto Update Statistics (all buckets, change_percentage 20) in a schedule window that starts
    in 2 minutes (UTC, every day, --aus_window_h hours) and the Workload Repository (reports into this
    bucket's default collection every --awr_interval, statements slower than --awr_threshold); read back, the
    settings must hold. --mode check: settings still enabled, and AWR wrote reports since it was enabled (a
    warning when none: no statement may have been slower than the threshold). --mode disable: both off, read
    back off. As query_manager set_awr_aus / disable_awr_aus, plus the read-back."""
    checks = Checks(f"awr_aus:{args.mode}")
    state_path = os.path.join(args.state_dir, "awr_aus.json")
    if args.mode == "enable":
        start = datetime.now(timezone.utc) + timedelta(minutes=2)
        end = start + timedelta(hours=args.aus_window_h)
        if end.date() != start.date():
            # a window that crosses midnight is refused (start_time must be earlier than end_time by 30 minutes;
            # run 855 started at 18:23 UTC with a 6 hour window): it starts at 00:00 UTC instead and runs every day
            start = start.replace(hour=0, minute=0)
            end = start + timedelta(hours=args.aus_window_h)
        days = '["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]'
        run_statements(cluster, checks, [
            f'UPDATE system:aus SET enable = true, change_percentage = 20, all_buckets = true, schedule = '
            f'{{"start_time": "{start:%H:%M}", "end_time": "{end:%H:%M}", "timezone": "UTC", "days": {days}}}',
            f"UPDATE system:awr SET location = '{ds.bucket}', interval = '{args.awr_interval}', "
            f"threshold = '{args.awr_threshold}'",
            "UPDATE system:awr SET enabled = true"])
        write_json_atomic(state_path, {"enabled_at": now_ts(), "location": ds.bucket})
    elif args.mode == "disable":
        run_statements(cluster, checks, ["UPDATE system:aus SET enable = false", "UPDATE system:awr SET enabled = false"])
    on = args.mode != "disable"
    for ks, flag in (("system:aus", "enable"), ("system:awr", "enabled")):
        ok, rows, body, _ = cluster.query(f"SELECT * FROM {ks}", timeout=120, params={"scan_consistency": "not_bounded"})
        settings = unwrap_row(rows) if ok else {}
        log.info(f"[awr_aus] {ks}: {json.dumps(settings)[:500]}")
        if not ok:
            checks.fail(f"{ks} unreadable: {cluster.errors(body)[:300]}")
        elif bool(settings.get(flag)) != on:
            checks.fail(f"{ks} {flag} is {settings.get(flag)!r}, expected {on}")
    if args.mode == "enable":
        ok, rows, _, _ = cluster.query("SELECT * FROM system:awr", timeout=120)
        awr = unwrap_row(rows) if ok else {}
        # read back as `default`:`bucket` and Go durations ("10m" -> "10m0s")
        got_loc = str(awr.get("location", "")).replace("`", "").split(":")[-1]
        if "location" in awr and got_loc != ds.bucket:
            checks.fail(f"system:awr location is {awr['location']!r}, set {ds.bucket!r}")
        for key, want in (("interval", args.awr_interval), ("threshold", args.awr_threshold)):
            if key in awr and parse_go_duration(str(awr[key])) != parse_go_duration(want):
                checks.fail(f"system:awr {key} is {awr[key]!r}, set {want!r}")
    if args.mode == "check":
        saved = read_json(state_path) or {}
        ok, rows, body, _ = cluster.query(f"SELECT RAW COUNT(*) FROM `{saved.get('location', ds.bucket)}` AS d "
                                          f'WHERE META(d).id LIKE "awrs::%"', timeout=300,
                                          params={"scan_consistency": "not_bounded"})
        reports = rows[0] if ok and rows else 0
        log.info(f"[awr_aus] {reports} AWR documents in {saved.get('location', ds.bucket)}")
        if not ok:
            checks.fail(f"AWR location unreadable: {cluster.errors(body)[:300]}")
        elif not reports:
            checks.warn("AWR wrote no reports since it was enabled (no statement over the threshold?)")
    checks.report()


def plan_stability(cluster, ds, args):
    """Set the Query plan_stability mode (prepared_only, ad_hoc, ad_hoc_read_only, off) and read it back. With
    off, QUERY_METADATA._system._query must be empty afterwards (as query_manager verify_query_metadata)."""
    checks = Checks(f"plan_stability:{args.mode}")
    state = os.path.join(args.state_dir, "plan_stability.json")
    if args.check_metadata:
        before = (read_json(state) or {}).get("count")
        now = query_metadata_count(cluster, checks)
        log.info(f"[plan_stability] QUERY_METADATA plans: {before} when the previous mode was set, {now} now")
        if args.check_metadata == "grew" and before is not None and now is not None and now <= before:
            checks.fail(f"QUERY_METADATA did not grow ({before} -> {now}) while ad hoc queries ran under the previous "
                        f"mode (ad_hoc stores their plans)")
        if args.check_metadata == "same" and before is not None and now is not None and now != before:
            checks.warn(f"QUERY_METADATA changed ({before} -> {now}) under the previous mode (ad_hoc_read_only "
                        f"should not store new plans)")
    run_statements(cluster, checks, [f'UPDATE system:settings SET plan_stability.mode = "{args.mode}"'])
    ok, rows, body, _ = cluster.query("SELECT plan_stability FROM system:settings", timeout=120,
                                      params={"scan_consistency": "not_bounded"})
    mode = ((rows[0] if ok and rows else {}).get("plan_stability") or {}).get("mode")
    if mode != args.mode:
        checks.fail(f"plan_stability.mode is {mode!r} after setting {args.mode!r} ({cluster.errors(body)[:200]})")
    write_json_atomic(state, {"mode": args.mode, "count": query_metadata_count(cluster, checks), "time": now_ts()})
    if args.mode == "off":
        count = query_metadata_count(cluster, checks)
        if count:
            checks.fail(f"QUERY_METADATA._system._query still holds {count} plans after plan stability was turned off")
    checks.report()


def query_metadata_count(cluster, checks):
    # plans only: AUS keeps its own coordination documents (aus_coord::, aus_coord_cleanup::) here
    ok, rows, body, _ = cluster.query('SELECT RAW COUNT(*) FROM QUERY_METADATA._system._query AS q '
                                      'WHERE META(q).id NOT LIKE "aus\\\\_coord%"', timeout=120,
                                      params={"scan_consistency": "not_bounded"})
    if not ok:
        if any(t in cluster.errors(body).lower() for t in ("keyspace not found", "no bucket named")):
            return 0
        checks.fail(f"QUERY_METADATA._system._query unreadable: {cluster.errors(body)[:300]}")
        return None
    return rows[0] if rows else 0


def prepared_name(ds, qid, role):
    return re.sub(r"[^A-Za-z0-9_]", "_", f"qim_{ds.name}_{ds.bucket}_{qid}_{role}")


def prepared_check(cluster, ds, args):
    """Plan stability on the dataset's queries: PREPARE each one (named) on its first run, then EXECUTE them with
    sampled parameters: no errors, and the indexes of the stored plan (system:prepareds) must be the same as at
    --compare_to (ddl_churn indexes only warn). After the first label QUERY_METADATA must hold the plans."""
    checks = Checks(f"prepared_check:{ds.tag}:{args.label}")
    params = ParamSource(cluster, ds, rng=random.Random(args.seed))
    plans, rows_out = {}, []
    for q in ds.select_queries(args.queries, args.keyspaces):
        for role in q["roles"]:
            name = prepared_name(ds, q["id"], role)
            stmt = q["stmt"].replace("{ks}", ds.ks(role))
            values = {f"${k}": v for k, v in params.for_statement(stmt).items()}
            ok, rows, body, _ = cluster.query(f"EXECUTE `{name}`", timeout=args.query_timeout or 120, params=values)
            if not ok and any(t in cluster.errors(body).lower() for t in ("no such prepared", "not found", "4040")):
                okp, _, bodyp, _ = cluster.query(f"PREPARE `{name}` FROM {stmt}", timeout=120)
                if not okp and "already" not in cluster.errors(bodyp).lower():
                    checks.fail(f"PREPARE {name}: {cluster.errors(bodyp)[:300]}")
                    continue
                ok, rows, body, _ = cluster.query(f"EXECUTE `{name}`", timeout=args.query_timeout or 120,
                                                  params=values)
            # system:prepareds holds the plan only as encoded_plan; META(p).plan decodes it ({"plan": {...}})
            okp, prow, _, _ = cluster.query("SELECT RAW META(p).`plan` FROM system:prepareds AS p WHERE p.name = $n",
                                            timeout=120, params={"$n": name, "scan_consistency": "not_bounded"})
            stored = next((p for p in (prow if okp else []) if p), None)
            scans, _, primaries = walk_plan(stored or {})
            used = sorted({sc[1] for sc in scans} | set(primaries))
            if stored is None:
                checks.fail(f"{name}: no stored plan in system:prepareds")
            plans[name] = used
            if not ok:
                (checks.warn if any(u.startswith("churn_") for u in used) else checks.fail)(
                    f"EXECUTE {name}: {cluster.errors(body)[:300]}")
            same = "-"
            if ok and args.compare_results and not VECTOR_FN_RE.search(stmt):
                oka, adhoc, bodya, _ = cluster.query(stmt, timeout=args.query_timeout or 120, params=values)
                same = "same" if oka and rows_equal(rows, adhoc, q.get("ordered", False)) else "DIFFERENT"
                if not oka:
                    checks.fail(f"ad hoc {name}: {cluster.errors(bodya)[:300]}")
                elif same != "same":
                    checks.fail(f"{name}: EXECUTE returned {len(rows)} rows, the same query ad hoc {len(adhoc)} "
                                f"for {values}: {json.dumps(rows[:2])[:200]} vs {json.dumps(adhoc[:2])[:200]}")
            rows_out.append((name, ",".join(used) or "-", "ok" if ok else "error", same))
    path = lambda label: os.path.join(args.state_dir, f"prepared_{label}_{ds.name}_{ds.bucket}.json")  # noqa: E731
    write_json_atomic(path(args.label), plans)
    print_table(["prepared", "indexes in the stored plan", "execute", "vs ad hoc"], rows_out)
    if args.compare_to:
        base = read_json(path(args.compare_to)) or {}
        for name, used in plans.items():
            before = base.get(name)
            if before is None or before == used:
                continue
            if any(u.startswith("churn_") for u in before + used):
                checks.warn(f"{name}: stored plan {before} -> {used} (a ddl_churn index was involved)")
            else:
                checks.fail(f"{name}: stored plan changed {before} -> {used} under plan stability")
    count = query_metadata_count(cluster, checks)
    log.info(f"[prepared_check] QUERY_METADATA._system._query holds {count} plans")
    if count == 0 and args.expect_metadata:
        checks.fail("QUERY_METADATA._system._query is empty: plan stability stored no plans")
    checks.report()



def prepared_drop(cluster, ds, args):
    """Delete this test's prepared statements (qim_*) from system:prepareds and check none is left."""
    checks = Checks("prepared_drop")
    run_statements(cluster, checks, ['DELETE FROM system:prepareds WHERE name LIKE "qim_%"'])
    ok, rows, _, _ = cluster.query('SELECT RAW COUNT(*) FROM system:prepareds WHERE name LIKE "qim_%"', timeout=120,
                                   params={"scan_consistency": "not_bounded"})
    if ok and rows and rows[0]:
        checks.fail(f"{rows[0]} prepared statements left after deleting them")
    checks.report()


# ---------------------------------------------------------------------- UDFs (query_manager create_udf/run/drop)
UDF_LIB = "qim_lib"
UDF_LIB_JS = """function qim_add(a, b) { return a + b; }
function qim_mul(a, b) { return a * b; }
function qim_count_type(bkt, scp, coll, t) {
    var q = N1QL("SELECT RAW COUNT(*) FROM `" + bkt + "`.`" + scp + "`.`" + coll + "` WHERE _type = " + JSON.stringify(t));
    var n = 0;
    for (const row of q) { n = row; }
    q.close();
    return n;
}
"""


def udf_names(ds):
    scope = f"default:`{ds.bucket}`.`{ds.scope}`"
    return {"add_sql": f"{scope}.qim_add_sql", "add_js": f"{scope}.qim_add_js", "mul_js": f"{scope}.qim_mul_js",
            "count_js": f"{scope}.qim_count_type"}


def udf(cluster, ds, args):
    """--mode create: a JavaScript library (add, mul, and one that runs N1QL) and scoped UDFs on the dataset's
    scope: an inline SQL++ one and JavaScript ones; system:functions must list them. --mode run: --udf_runs rounds
    of UDF queries whose results are checked: SQL++ and JS UDFs against plain arithmetic (also in a projection
    over an index scan of the oracle collection), the N1QL-running JS UDF against the same COUNT run directly.
    --mode drop: drop the functions and the library, none may be left. (query_manager runs UDFs and only counts
    errors.)"""
    checks = Checks(f"udf:{args.mode}")
    names = udf_names(ds)
    qbase = f"{cluster.scheme}://{cluster.default_query_host()}:{cluster.query_port}/evaluator/v1/libraries/{UDF_LIB}"
    if args.mode == "create":
        r = requests.post(qbase, data=UDF_LIB_JS, headers={"Content-Type": "application/json"}, auth=cluster.auth,
                          timeout=120, verify=False)
        if not r.ok:
            checks.fail(f"library {UDF_LIB}: {r.status_code} {r.text[:300]}")
        run_statements(cluster, checks, [
            f"CREATE OR REPLACE FUNCTION {names['add_sql']}(a, b) {{ a + b }}",
            f'CREATE OR REPLACE FUNCTION {names["add_js"]}(a, b) LANGUAGE JAVASCRIPT AS "qim_add" AT "{UDF_LIB}"',
            f'CREATE OR REPLACE FUNCTION {names["mul_js"]}(a, b) LANGUAGE JAVASCRIPT AS "qim_mul" AT "{UDF_LIB}"',
            f'CREATE OR REPLACE FUNCTION {names["count_js"]}(bkt, scp, coll, t) LANGUAGE JAVASCRIPT AS '
            f'"qim_count_type" AT "{UDF_LIB}"'])
    listed = udf_listed(cluster, ds)
    if args.mode == "create" and len(listed) < len(names):
        checks.fail(f"system:functions lists {sorted(listed)} after creating {len(names)} UDFs")
    if args.mode == "run":
        rng = random.Random(args.seed)
        coll = ds.keyspaces[(ds.oracle or {}).get("keyspace", ds.default_keyspace)]
        ks = ds.ks((ds.oracle or {}).get("keyspace", ds.default_keyspace))
        bad = 0
        for i in range(args.udf_runs):
            a, b = rng.randint(1, 1000), rng.randint(1, 1000)
            for fn, want in (("add_sql", a + b), ("add_js", a + b), ("mul_js", a * b)):
                ok, rows, body, _ = cluster.query(f"SELECT RAW {names[fn]}({a}, {b})", timeout=120)
                if not ok or not rows or rows[0] != want:
                    bad += 1
                    checks.fail(f"{fn}({a}, {b}) returned {rows[:1] if ok else cluster.errors(body)[:200]}, "
                                f"expected {want}")
            t = rng.choice(["profile", "transaction", "mobile", "media_element", "catalogItem"])
            ok1, direct, b1, _ = cluster.query(f"SELECT RAW COUNT(*) FROM {ks} WHERE _type = $t", timeout=300,
                                               params={"$t": t})
            ok2, via, b2, _ = cluster.query(f'SELECT RAW {names["count_js"]}("{ds.bucket}", "{ds.scope}", '
                                            f'"{coll}", $t)', timeout=300, params={"$t": t})
            if not ok1 or not ok2 or direct != via:
                bad += 1
                checks.fail(f"count of {t}: directly {direct if ok1 else cluster.errors(b1)[:200]}, through the "
                            f"N1QL UDF {via if ok2 else cluster.errors(b2)[:200]}")
            store = f"S-{rng.randint(1, 499):03d}"
            ok, rows, body, _ = cluster.query(
                f"SELECT {names['add_sql']}(d.`Transaction`.Total._value, {a}) AS v1, {names['add_js']}("
                f"d.`Transaction`.Total._value, {a}) AS v2, d.`Transaction`.Total._value + {a} AS v3 FROM {ks} AS d "
                f'WHERE d._type = "transaction" AND d.storeId = $store LIMIT 50', timeout=300,
                params={"$store": store})
            wrong = [r for r in rows if not (values_close(r.get("v1"), r.get("v3")) and
                                             values_close(r.get("v2"), r.get("v3")))] if ok else []
            if not ok or wrong:
                bad += 1
                checks.fail(f"UDFs in a projection for {store}: {cluster.errors(body)[:200] if not ok else wrong[:2]}")
        log.info(f"[udf] {args.udf_runs} rounds, {bad} failures")
    if args.mode == "drop":
        run_statements(cluster, checks, [f"DROP FUNCTION {n}" for n in names.values()])
        r = requests.delete(qbase, auth=cluster.auth, timeout=120, verify=False)
        if not r.ok and r.status_code != 404:  # 404: already dropped (the library is global, shared by datasets)
            checks.fail(f"delete library {UDF_LIB}: {r.status_code} {r.text[:300]}")
        left = udf_listed(cluster, ds)
        if left:
            checks.fail(f"UDFs left after dropping them: {sorted(left)}")
    checks.report()


def udf_listed(cluster, ds):
    ok, rows, _, _ = cluster.query(
        'SELECT RAW f.identity.name FROM system:functions AS f WHERE f.identity.`bucket` = $b AND '
        'f.identity.`scope` = $s AND f.identity.name LIKE "qim_%"', timeout=120,
        params={"$b": ds.bucket, "$s": ds.scope, "scan_consistency": "not_bounded"})
    return set(rows) if ok else set()


# ---------------------------------------------------------------------- optimizer statistics (indexmanager enable_cbo)
def stats_failure_kind(body):
    """"deferred" for an UPDATE STATISTICS the cluster could not run at that moment: refused during a rebalance, a
    keyspace dropped meanwhile, or a statistics document the key-value service could not write with its durability
    level because a data node was down or failing over (DURABILITY_IMPOSSIBLE; query wraps it as "DML Error,
    possible causes include concurrent modification", which it is not: run 855, 57 of 84 such errors, all at a
    data-node restart, failover or rebalance). Anything else is "error"."""
    text = json.dumps((body or {}).get("errors", []), default=str).lower()
    hints = ("rebalance", "not found", "durability_impossible", "durability_ambiguous")
    return "deferred" if any(h in text for h in hints) else "error"


def gsi_keyspaces(cluster, buckets):
    ok, rows, _, _ = cluster.query(
        "SELECT DISTINCT RAW '`' || i.bucket_id || '`.`' || i.scope_id || '`.`' || i.keyspace_id || '`' "
        "FROM system:all_indexes AS i WHERE i.`using` = 'gsi' AND i.bucket_id IN $bs", timeout=120,
        params={"$bs": buckets, "scan_consistency": "not_bounded"})
    return sorted(rows) if ok else []


def cbo_stats(cluster, ds, args):
    """Background lane, as indexmanager enable_cbo: every --cbo_interval_s, UPDATE STATISTICS ... INDEX ALL on
    --cbo_ratio percent of the collections with GSI indexes in --buckets (the same sample each pass). Errors count
    as DDL errors in the health checks; statements refused during a rebalance are deferred."""
    run_id = args.run_id or f"cbo-{uuid.uuid4().hex[:6]}"
    stats = LaneStats(run_id, "ddl", ds)
    buckets = args.buckets.split(",")

    def worker(n, stop):
        rng = random.Random(f"{run_id}-{n}")
        while not stop.is_set():
            keyspaces = gsi_keyspaces(cluster, buckets)
            sample = rng.sample(keyspaces, int(len(keyspaces) * args.cbo_ratio / 100)) if keyspaces else []
            for ks in sample:
                if stop.is_set():
                    break
                ok, _, body, el = cluster.query(f"UPDATE STATISTICS FOR {ks} INDEX ALL WITH "
                                                f'{{"update_statistics_timeout": 0}}', timeout=1800)
                kind = "ok" if ok else stats_failure_kind(body)
                # the full error JSON (code, msg and the nested cause, e.g. the KV status of a 12009), not the
                # 300 character summary; a spill-file error (5360) carries a long sort value, so cap the length
                full = json.dumps((body or {}).get("errors", []), default=str)
                stats.record("cbo_update_statistics", el * 1000, kind, None,
                             None if ok else {"code": "stats", "msg": full[:6000], "keyspace": ks})
                stop.wait(2)
            stop.wait(args.cbo_interval_s)

    run_lane(args, stats, worker, 1, join_timeout=2000)


def cbo_delete(cluster, ds, args):
    """UPDATE STATISTICS ... DELETE ALL on every collection with GSI indexes in --buckets (indexmanager
    delete_statistics), then system:dictionary should hold none for them."""
    checks = Checks("cbo_delete")
    buckets = args.buckets.split(",")
    run_statements(cluster, checks, [f"UPDATE STATISTICS FOR {ks} DELETE ALL" for ks in gsi_keyspaces(cluster, buckets)])
    ok, rows, body, _ = cluster.query("SELECT RAW COUNT(*) FROM system:dictionary AS d WHERE d.`bucket` IN $bs",
                                      timeout=120, params={"$bs": buckets, "scan_consistency": "not_bounded"})
    if ok and rows and rows[0]:
        checks.warn(f"system:dictionary still holds {rows[0]} entries for {buckets} after deleting the statistics")
    elif not ok:
        checks.warn(f"system:dictionary unreadable: {cluster.errors(body)[:200]}")
    checks.report()



# ---------------------------------------------------------------------- query service memory soak (CBQE-9075)
def query_memory_sample(cluster, seconds, interval=5):
    """Per query node median of /admin/vitals memory.usage (heap in use) and memory.system over `seconds`."""
    samples = {}
    end = now_ts() + seconds
    while True:
        for qn in cluster.service_nodes("n1ql"):
            v = cluster.query_vitals(qn)
            if v:
                samples.setdefault(qn, []).append((v.get("memory.usage") or 0, v.get("memory.system") or 0))
        if now_ts() >= end:
            break
        time.sleep(interval)
    return {qn: {"usage": median([x[0] for x in xs]), "system": median([x[1] for x in xs])}
            for qn, xs in samples.items() if xs}


def query_memory(cluster, ds, args):
    """Query service memory over the run: --mode baseline --label L samples every query node for --sample_s and
    saves the median memory.usage per node; --mode check --compare_to L samples again (every --sample_s, for up to
    --within_s) until the mean per-node usage is back within max_query_mem_growth_ratio of L (or L + slack): no
    steady growth under the same load, and memory returning to the idle band once the load stops. Query nodes
    change with the topology steps, so means per node are compared."""
    path = lambda label: os.path.join(args.state_dir, f"query_memory_{label}.json")  # noqa: E731
    if args.mode == "baseline":
        nodes = query_memory_sample(cluster, args.sample_s)
        if not nodes:
            raise SystemExit("query_memory: no query node answered /admin/vitals")
        mean = sum(n["usage"] for n in nodes.values()) / len(nodes)
        write_json_atomic(path(args.label), {"time": now_ts(), "nodes": nodes, "mean_usage": mean})
        log.info(f"[query_memory] {args.label}: mean memory.usage {mean / 2**20:.0f} MiB per query node {nodes}")
        return
    slo = ds.slo(args.profile)
    checks = Checks(f"query_memory:{args.compare_to}")
    base = read_json(path(args.compare_to))
    if not base:
        raise SystemExit(f"no query memory baseline {args.compare_to}: run -a query_memory --mode baseline first")
    ratio, slack = slo.get("max_query_mem_growth_ratio", 1.5), slo.get("query_mem_slack_mb", 256) * 2**20
    limit = max(base["mean_usage"] * ratio, base["mean_usage"] + slack)
    deadline, history = now_ts() + args.within_s, []
    while True:
        nodes = query_memory_sample(cluster, args.sample_s)
        mean = sum(n["usage"] for n in nodes.values()) / len(nodes) if nodes else None
        history.append(round(mean / 2**20) if mean is not None else None)
        log.info(f"[query_memory] mean memory.usage {history[-1]} MiB per node, limit {limit / 2**20:.0f} MiB "
                 f"({args.compare_to} {base['mean_usage'] / 2**20:.0f} MiB)")
        if mean is not None and mean <= limit:
            break
        if now_ts() >= deadline:
            checks.fail(f"query service memory did not come back within {args.within_s}s: mean memory.usage per query "
                        f"node {history[-1]} MiB vs {base['mean_usage'] / 2**20:.0f} MiB at {args.compare_to} "
                        f"(limit {limit / 2**20:.0f} MiB; samples {history}; nodes {nodes})")
            break
    checks.report()


# ---------------------------------------------------------------------- query recovery after KV / keyspace changes
def wait_queries_recover(cluster, ds, args):
    """After a data node restart or a keyspace recreated under load (stale KV connections, stale collection
    manifest): the datasets' queries (--targets, or the dataset) must run without an error for --stable_s in a row
    within --within_s. Fails with the last errors otherwise; logs how long recovery took."""
    datasets = target_datasets(ds, args)
    checks = Checks("wait_queries_recover")
    work = []
    for d in datasets:
        params = ParamSource(cluster, d, rng=random.Random(args.seed))
        for q in d.select_queries(args.queries, args.keyspaces):
            for role in q["roles"]:
                work.append((d, params, q, role))
    if not work:
        raise SystemExit("wait_queries_recover: no queries")
    rng = random.Random(args.seed)
    start = now_ts()
    clean_since, errors, n = None, [], 0
    while now_ts() - start < args.within_s:
        d, params, q, role = rng.choice(work)
        stmt = q["stmt"].replace("{ks}", d.ks(role))
        values = {f"${k}": v for k, v in params.for_statement(stmt).items()}
        ok, _, body, _ = cluster.query(stmt, timeout=30, params=values)
        n += 1
        if ok:
            clean_since = clean_since or now_ts()
            if now_ts() - clean_since >= args.stable_s:
                log.info(f"[wait_queries_recover] {n} queries; clean for {args.stable_s}s after "
                         f"{clean_since - start:.0f}s ({len(errors)} errors before)")
                return
        else:
            clean_since = None
            errors.append(f"{iso(now_ts())} {d.tag} {q['id']}@{role}: {cluster.errors(body)[:200]}")
    checks.fail(f"queries did not run clean for {args.stable_s}s within {args.within_s}s ({len(errors)} errors in "
                f"{n} queries); last: {errors[-3:]}")
    checks.report()



# ---------------------------------------------------------------------- post-topology validations (indexmanager)
# indexes with several entries per document; PAIRS: adaptive indexes (DISTINCT PAIRS(self))
ARRAY_INDEX_RE = re.compile(r"\b(ARRAY|FLATTEN_KEYS|PAIRS)\b", re.IGNORECASE)


def indexer_index_status(cluster):
    """status[] of the indexer's /getIndexStatus (defnId, instId, replicaId, hosts, alternateShardIds, ...)."""
    for node in cluster.service_nodes("index"):
        try:
            r = requests.get(f"{cluster.scheme}://{node}:{cluster.index_port}/getIndexStatus", auth=cluster.auth,
                             timeout=120, verify=False)
            if r.ok:
                return r.json().get("status", [])
        except (requests.exceptions.RequestException, ValueError):
            continue
    raise SystemExit("no index node answered /getIndexStatus")


IDX_STATE_INITIAL, IDX_STATE_CATCHUP, IDX_STATE_ACTIVE = 2, 3, 4  # common.IndexState in the local metadata


def local_ddl_in_progress(cluster):
    """What the indexer itself counts as DDL in progress (indexer.go checkDDLInProgress), per index node from
    /getLocalIndexMetadata: an instance in INITIAL or CATCHUP, and a BHIVE instance that is ACTIVE but has a
    partition whose graph is not ready (bhiveGraphReady is omitted while false). /getIndexStatus shows such a BHIVE
    index as Ready, yet a rebalance is refused while one is listed ("index build is in progress for indexes",
    run 854: four rebalances failed within seconds on churn_lc_*_sparse). A node that does not answer is skipped."""
    out = []
    for node in cluster.service_nodes("index"):
        try:
            r = requests.get(f"{cluster.scheme}://{node}:{cluster.index_port}/getLocalIndexMetadata",
                             auth=cluster.auth, timeout=120, verify=False)
            meta = r.json() if r.ok else {}
        except (requests.exceptions.RequestException, ValueError):
            continue
        bhive = {d.get("defnId") for d in meta.get("definitions") or [] if (d.get("vectorMeta") or {}).get("isBhive")}
        for t in meta.get("topologies") or []:
            for d in t.get("definitions") or []:
                for i in d.get("instances") or []:
                    state, partns = i.get("state"), i.get("partitions") or []
                    if state in (IDX_STATE_INITIAL, IDX_STATE_CATCHUP):
                        why = "initial build" if state == IDX_STATE_INITIAL else "catchup"
                    elif state == IDX_STATE_ACTIVE and d.get("defnId") in bhive \
                            and not all(p.get("bhiveGraphReady") is True for p in partns):
                        why = "BHIVE graph not ready"
                    else:
                        continue
                    out.append(f"{t.get('bucket')}.{t.get('scope')}.{t.get('collection')}.{d.get('name')} "
                               f"inst {i.get('instId')} on {node}: {why}")
    return out


def flat_index_stats(cluster, node):
    """The indexer's flat /stats ("bucket:scope:collection:index[ (replica n)]:stat" keys), as indexmanager reads it;
    None when the node does not answer."""
    try:
        r = requests.get(f"{cluster.scheme}://{node}:{cluster.index_port}/stats?async=false", auth=cluster.auth,
                         timeout=120, verify=False)
        return r.json() if r.ok else None
    except (requests.exceptions.RequestException, ValueError):
        return None


def stat_prefix(i):
    """Indexer stat key prefix of one index instance (default collection keys have no scope/collection)."""
    base = f"{i['bucket']}:" if i.get("scope", "_default") == "_default" and \
        i.get("collection", "_default") == "_default" else f"{i['bucket']}:{i['scope']}:{i['collection']}:"
    return base + i.get("name", i.get("indexName", ""))


def replica_count_mismatches(status, node_stats, wanted, pct, stable=frozenset()):
    """Indexes whose replicas hold different item counts (items_count summed over nodes per replica; replicas
    reporting 0 are left out, as indexmanager does for MB-63795)."""
    groups = {}
    for i in status:
        if (i.get("bucket"), i.get("scope")) not in wanted or str(i.get("indexName", "")).startswith("churn_"):
            continue
        key = (i["bucket"], i["scope"], i["collection"], i.get("indexName") or i.get("name"))
        groups.setdefault(key, set()).add(stat_prefix(i))
    out = {}
    for key, prefixes in groups.items():
        if len(prefixes) < 2:
            continue
        counts = {}
        for prefix in prefixes:
            c = sum((stats or {}).get(f"{prefix}:items_count", 0) or 0 for stats in node_stats.values())
            if c:
                counts[prefix.split(":")[-1]] = c
        limit = 0 if key[:3] in stable else max(counts.values() or [0]) * pct / 100.0
        if len(counts) > 1 and max(counts.values()) - min(counts.values()) > limit:
            out[".".join(key)] = counts
    return out


def churn_replica_doubling(status, node_stats, wanted, ratio=(1.8, 2.2)):
    """MB-75591 signature on the churn_* indexes (ddl_churn / index_lifecycle), which replica_count_mismatches
    leaves out: a Ready replica holding ratio[0]-ratio[1] times the items of its peer (run 855, churn_lc_lc_b1_443
    on .154 after an INIT_STREAM merge into a rollback gap). Replicas reporting 0 items (building) are left out.
    {index: {big, small, big_n, small_n, ratio, big_nodes, small_nodes}}"""
    groups = {}
    for i in status:
        if (i.get("bucket"), i.get("scope")) not in wanted or not str(i.get("indexName", "")).startswith("churn_") \
                or i.get("status") != "Ready":
            continue
        key = (i["bucket"], i["scope"], i["collection"], i.get("indexName") or i.get("name"))
        groups.setdefault(key, set()).add(stat_prefix(i))
    out = {}
    for key, prefixes in groups.items():
        if len(prefixes) < 2:
            continue
        counts, nodes = {}, {}
        for prefix in prefixes:
            for node, stats in node_stats.items():
                c = (stats or {}).get(f"{prefix}:items_count", 0) or 0
                if c:
                    counts[prefix] = counts.get(prefix, 0) + c
                    nodes.setdefault(prefix, []).append(node)
        if len(counts) < 2:
            continue
        big = max(counts, key=counts.get)
        small = min(counts, key=counts.get)
        r = counts[big] / counts[small]
        if ratio[0] <= r <= ratio[1]:
            out[".".join(key)] = {"big": big.rsplit(":", 1)[-1], "small": small.rsplit(":", 1)[-1], "big_n": counts[big],
                                  "small_n": counts[small], "ratio": r, "big_nodes": sorted(nodes[big]),
                                  "small_nodes": sorted(nodes[small])}
    return out


def store_count_mismatches(storage, status, wanted):
    """Index slices whose MainStore and BackStore item counts differ (/stats/storage); array indexes are left out
    (one main store entry per array element)."""
    skip = {(i["bucket"], i["scope"], i["collection"], i.get("indexName") or i.get("name"))
            for i in status if ARRAY_INDEX_RE.search(i.get("definition", "")) or
            str(i.get("indexName", "")).startswith("churn_")}
    out = {}
    for node, entries in storage.items():
        for e in entries or []:
            parts = str(e.get("Index", "")).split(":")
            if len(parts) < 4 or (parts[0], parts[1]) not in wanted or \
                    (parts[0], parts[1], parts[2], parts[3].split(" ")[0]) in skip:
                continue
            st = e.get("Stats") or {}
            main, back = st.get("MainStore") or {}, st.get("BackStore")
            if back is None:
                continue
            mc = main.get("items_count", main.get("item_count"))
            bc = back.get("items_count", back.get("item_count"))
            if mc != bc:
                out[f"{node} {e.get('Index')} partition {e.get('PartitionId', 0)}"] = (mc, bc)
    return out


def shard_category_mixes(status):
    """Shards (alternateShardIds) holding more than one category of index: scalar, composite vector, BHIVE."""
    shards = {}
    for i in status:
        cat = "bhive" if i.get("indexType") == "Hyperscale Vector Index" else \
            "vector" if i.get("isVectorIndex") else "scalar"
        name = f"{i.get('bucket')}.{i.get('scope')}.{i.get('collection')}.{i.get('name')}"
        for host, partitions in (i.get("alternateShardIds") or {}).items():
            for _, ids in (partitions or {}).items():
                if ids:
                    e = shards.setdefault(str(ids[0])[:-2], {"categories": set(), "indexes": set()})
                    e["categories"].add(cat)
                    e["indexes"].add(name)
    return {k: v for k, v in shards.items() if len(v["categories"]) > 1}


FULL_INDEX_SKIP_RE = re.compile(r"\b(WHERE|ARRAY|FLATTEN_KEYS|PAIRS)\b", re.IGNORECASE)


def full_indexes(datasets):
    """{(bucket, scope, collection, index): None} of the indexes that hold one entry per document of their
    collection: primary indexes and indexes whose DDL has no WHERE, ARRAY or FLATTEN_KEYS (indexes.yml
    `count_check: false` opts one out). Their item count must equal the collection's document count."""
    out = {}
    for d in datasets:
        for idx in d.indexes:
            if idx.get("count_check") is False or FULL_INDEX_SKIP_RE.search(idx["ddl"].replace("{with}", "")):
                continue
            for role in d.index_keyspaces(idx):
                out[(d.bucket, d.scope, d.keyspaces[role], idx["name"])] = None
        for role in d.primary:
            out[(d.bucket, d.scope, d.keyspaces[role], "#primary")] = None
    return out


# TODO (run 855): when the index-vs-KV check fails, log the extra and missing doc IDs (index keys vs KV keys), so a real
# loss shows up with evidence instead of a bare count.
def item_count_mismatches(status, node_stats, kv_counts, full, pct, stable=frozenset(), abs_tol=0):
    """Full indexes whose item count (docid_count, else items_count, summed over the nodes holding the first
    instance's partitions) differs from the collection's document count: at all on a collection in `stable` (its
    document count did not move between reads: no creates or deletes, only updates or nothing), by more than pct
    percent on the others (creates/deletes running: KV and index can't be read at the same instant), but never
    less than abs_tol items: on a small collection with a read-your-writes probe (checkpoints, a few hundred docs at
    40 writes/s) 0.5% is under one document, so mutations in flight would fail it (run 855, idx_ckpt_key)."""
    out = {}
    for i in status:
        key = (i.get("bucket"), i.get("scope"), i.get("collection"), i.get("indexName") or i.get("name"))
        if key not in full or "(replica" in str(i.get("name", "")) or key[:3] not in kv_counts:
            continue
        prefix = stat_prefix(i)
        n = 0
        for stats in node_stats.values():
            stats = stats or {}
            n += stats.get(f"{prefix}:docid_count", stats.get(f"{prefix}:items_count", 0)) or 0
        kv = kv_counts[key[:3]]
        limit = 0 if key[:3] in stable else max(max(kv, n) * pct / 100.0, abs_tol)
        if isinstance(kv, int) and abs(n - kv) > limit:
            out[".".join(key)] = (n, kv, "exact" if key[:3] in stable else f"{pct}% or {abs_tol} items")
    return out


def kv_document_counts(cluster, collections):
    """{(bucket, scope, collection): document count} (COUNT(*) without a WHERE: the KV count, no index)."""
    out = {}
    for b, sc, c in collections:
        ok, rows, _, _ = cluster.query(f"SELECT RAW COUNT(*) FROM `{b}`.`{sc}`.`{c}`", timeout=120,
                                       params={"scan_consistency": "not_bounded"})
        if ok and rows:
            out[(b, sc, c)] = rows[0]
    return out


def judge_post_topology(cluster, datasets, slo, checks, reads=5, pause_s=15):
    """After a topology change, as indexmanager post_topology_change_validations: replicas of an index hold the
    same item count, main and back store of each slice agree, and no shard mixes index categories. Counts move
    with the KV churn, so each read is retried; only a mismatch seen in every read fails."""
    wanted = {(d.bucket, d.scope) for d in datasets}
    pct = slo.get("max_replica_count_diff_pct", 0.5)
    kv_pct = slo.get("max_item_count_diff_pct", 0.5)
    kv_abs = slo.get("max_item_count_diff_abs", 15)
    ratio = slo.get("churn_replica_double_ratio", [1.8, 2.2])
    full = full_indexes(datasets)
    replica, store, items, doubled = None, None, None, None
    collections = {k[:3] for k in full} | {
        (i.get("bucket"), i.get("scope"), i.get("collection")) for i in indexer_index_status(cluster)
        if (i.get("bucket"), i.get("scope")) in wanted}
    prev_kv = kv_document_counts(cluster, collections)
    # compared exactly: collections whose document count did not move in any read so far. Never a ryw_probe's: its
    # creates and deletes often cancel out between two reads while the contents change (run 855, idx_ckpt_key)
    probed = {(d.bucket, d.scope, d.keyspaces[d.ryw["keyspace"]]) for d in datasets if d.ryw}
    stable = set(prev_kv) - probed
    status = []
    for attempt in range(reads):
        status = indexer_index_status(cluster)
        nodes = cluster.service_nodes("index")
        node_stats = {n: flat_index_stats(cluster, n) for n in nodes}
        storage = {}
        for n in nodes:
            try:
                r = requests.get(f"{cluster.scheme}://{n}:{cluster.index_port}/stats/storage", auth=cluster.auth,
                                 timeout=300, verify=False)
                storage[n] = r.json() if r.ok else []
            except (requests.exceptions.RequestException, ValueError):
                storage[n] = []
        kv_counts = kv_document_counts(cluster, collections)
        stable = {c for c in stable if c in kv_counts and prev_kv.get(c) == kv_counts[c]}
        prev_kv = kv_counts
        rm = replica_count_mismatches(status, node_stats, wanted, pct, stable)
        sm = store_count_mismatches(storage, status, wanted)
        im = item_count_mismatches(status, node_stats, kv_counts, full, kv_pct, stable, kv_abs)
        dm = churn_replica_doubling(status, node_stats, wanted, ratio)
        replica = rm if replica is None else {k: v for k, v in rm.items() if k in replica}
        store = sm if store is None else {k: v for k, v in sm.items() if k in store}
        items = im if items is None else {k: v for k, v in im.items() if k in items}
        doubled = dm if doubled is None else {k: v for k, v in dm.items() if k in doubled}
        if not replica and not store and not items and not doubled:
            break
        if attempt < reads - 1:
            time.sleep(pause_s)
    for k, v in sorted((replica or {}).items())[:20]:
        checks.fail(f"replica item counts differ for {k}: {v} (limit {pct}%, in all {reads} reads)")
    for k, v in sorted((doubled or {}).items())[:20]:
        checks.fail(f"MB-75591 signature: churn index {k}: replica {v['big']} on {v['big_nodes']} holds {v['big_n']} "
                    f"items, {v['ratio']:.2f}x replica {v['small']} on {v['small_nodes']} ({v['small_n']}); seen "
                    f"{iso(now_ts())} in all {reads} reads (merge into a rollback gap after INIT_STREAM)")
    for k, v in sorted((store or {}).items())[:20]:
        checks.fail(f"main store {v[0]} != back store {v[1]} items for {k} (in all {reads} reads)")
    for k, v in sorted((items or {}).items())[:20]:
        checks.fail(f"index {k} holds {v[0]} items, the collection {v[1]} documents (allowed difference: "
                    f"{'none, the collection count is not moving' if v[2] == 'exact' else v[2]}; in all {reads} reads)")
    for shard, v in sorted(shard_category_mixes(status).items())[:20]:
        checks.fail(f"shard {shard} mixes index categories {sorted(v['categories'])}: {sorted(v['indexes'])[:6]}")
    log.info(f"[health] post-topology validations: replica count mismatches {len(replica or {})}, "
             f"churn replicas at ~2x (MB-75591) {len(doubled or {})}, store mismatches {len(store or {})}, index vs KV count mismatches {len(items or {})} "
             f"({len(full)} full indexes; collections with a steady count, compared exactly: {len(stable)})")


def wait_rebalance_cleanup(cluster, ds, args):
    """After a rebalance, every index node's /rebalanceCleanupStatus must say done within --timeout (indexmanager
    wait_until_rebalance_cleanup_done)."""
    checks = Checks("wait_rebalance_cleanup")
    pending = wait_cleanup_done(cluster, now_ts() + args.timeout)
    if pending:
        checks.fail(f"rebalance cleanup not done after {args.timeout}s: {pending}")
    checks.report()


def wait_cleanup_done(cluster, deadline, tag="wait_rebalance_cleanup"):
    """Poll every index node's /rebalanceCleanupStatus until all say done (it says progress while a rebalance
    runs or its cleanup is pending) or the deadline passes. Returns {node: status} still pending, {} when done."""
    start, pending = now_ts(), {}
    while True:
        pending = {}
        for node in cluster.service_nodes("index"):
            try:
                r = requests.get(f"{cluster.scheme}://{node}:{cluster.index_port}/rebalanceCleanupStatus",
                                 auth=cluster.auth, timeout=60, verify=False)
                if r.text.strip().strip('"') != "done":
                    pending[node] = r.text.strip()[:100] or str(r.status_code)
            except requests.exceptions.RequestException as e:
                pending[node] = str(e)[:100]
        if not pending:
            log.info(f"[{tag}] every index node done after {now_ts() - start:.0f}s")
            return {}
        if now_ts() >= deadline:
            return pending
        time.sleep(15)


SCAN_REPORT_STATE = "scan_report.json"


def scan_report(cluster, ds, args):
    """--mode on|off: set indexer.settings.generateScanReport and tell the run_workload lanes (state file) whether
    to validate scan reports. Off phases check that queries keep working without them."""
    on = args.mode == "on"
    checks = Checks(f"scan_report:{args.mode}")
    nodes = cluster.service_nodes("index")
    r = requests.post(f"{cluster.scheme}://{nodes[0]}:{cluster.index_port}/settings", auth=cluster.auth,
                      json={"indexer.settings.generateScanReport": on}, timeout=60, verify=False)
    if not r.ok:
        checks.fail(f"setting generateScanReport={on}: {r.status_code} {r.text[:200]}")
    write_json_atomic(os.path.join(args.state_dir, SCAN_REPORT_STATE), {"on": on, "time": now_ts()})
    log.info(f"[scan_report] generateScanReport {on}; lanes validate scan reports: {on}")
    checks.report()


_scan_report_cache = {"at": 0, "on": False}


def scan_report_on(state_dir):
    """Whether lanes should validate scan reports now (state file written by scan_report, read every 30s). No state
    file: no scan_report --mode on yet, so generateScanReport may be off; don't validate."""
    if now_ts() - _scan_report_cache["at"] > 30:
        st = read_json(os.path.join(state_dir, SCAN_REPORT_STATE)) or {}
        _scan_report_cache.update(at=now_ts(), on=st.get("on", False))
    return _scan_report_cache["on"]


def random_indexer_kills(cluster, ds, args):
    """indexmanager random_recovery: for --duration_s, kill the indexer (SIGKILL over SSH) on a random index node
    every --min_interval_s..--max_interval_s, waiting for it to be Active again before the next one. Each kill
    is logged; the health check after it judges warmups and query errors with the indexer_restart profile."""
    checks = Checks("random_indexer_kills")
    rng = random.Random(args.seed)
    end, kills = now_ts() + args.duration_s, []
    stop_file = os.path.join(args.state_dir, RANDOM_KILLS_STOP_FILE)
    done_file = os.path.join(args.state_dir, RANDOM_KILLS_DONE_FILE)
    for f in (stop_file, done_file):
        if os.path.exists(f):
            os.remove(f)
    try:
        _random_indexer_kill_loop(cluster, args, checks, rng, end, kills, stop_file)
    finally:
        with open(done_file, "w") as fh:
            fh.write(json.dumps(kills))
    log.info(f"[random_indexer_kills] {len(kills)} kills: {kills}")
    if not kills:
        checks.warn("no kill happened (duration shorter than the interval, or stopped first)")
    checks.report()


def _random_indexer_kill_loop(cluster, args, checks, rng, end, kills, stop_file):
    """The kills of random_indexer_kills; returns early once stop_random_kills created stop_file (checked while
    waiting between kills; the indexer killed last is always waited for until it is Active again)."""
    while True:
        wait = rng.uniform(args.min_interval_s, args.max_interval_s)
        if now_ts() + wait > end:
            return
        wake = now_ts() + wait
        while now_ts() < wake and not os.path.exists(stop_file):
            time.sleep(5)
        if os.path.exists(stop_file):
            log.info("[random_indexer_kills] stopped by stop_random_kills")
            return
        node = rng.choice(cluster.service_nodes("index"))
        try:
            rc, out, err = ssh_exec(node, "kill -SIGKILL $(pgrep -f /opt/couchbase/bin/indexer)", args, timeout=60)
        except Exception as e:  # noqa: BLE001
            checks.fail(f"kill on {node}: {e}")
            continue
        kills.append({"node": node, "time": iso(now_ts())})
        log.info(f"[random_indexer_kills] indexer killed on {node} (rc {rc})")
        deadline = now_ts() + 600
        time.sleep(10)
        while now_ts() < deadline:
            snap = summarize_node(cluster.indexer_stats(node))
            if snap and snap.get("indexer_state") == "Active":
                break
            time.sleep(5)
        else:
            checks.fail(f"indexer on {node} not Active 600s after the kill")


RANDOM_KILLS_STOP_FILE = "RANDOM_KILLS_STOP"
RANDOM_KILLS_DONE_FILE = "RANDOM_KILLS_DONE"


def stop_random_kills(cluster, ds, args):
    """Stop a background random_indexer_kills (test_gsi_totoro.yml runs indexmanager random_recovery the same way,
    in the background during the index builds): ask it to stop, then wait (--timeout) until it has finished, the
    indexer it killed last being Active again, so the steps after it start on a whole cluster."""
    checks = Checks("stop_random_kills")
    with open(os.path.join(args.state_dir, RANDOM_KILLS_STOP_FILE), "w") as fh:
        fh.write(iso(now_ts()))
    done_file, deadline = os.path.join(args.state_dir, RANDOM_KILLS_DONE_FILE), now_ts() + args.timeout
    while now_ts() < deadline and not os.path.exists(done_file):
        time.sleep(5)
    if os.path.exists(done_file):
        with open(done_file) as fh:
            log.info(f"[stop_random_kills] random_indexer_kills finished; kills: {fh.read()}")
    else:
        checks.fail(f"random_indexer_kills did not finish within {args.timeout}s of the stop request")
    checks.report()


# ---------------------------------------------------------------------- whole-run index snapshot (indexmanager)
def index_identity(i):
    return (i.get("bucket", "unknown"), i.get("scope", "unknown"), i.get("collection", "unknown"),
            i.get("indexName") or index_base_name(i.get("index") or i.get("name") or ""))


def replica_partitions(status):
    """{identity: {replicaId: {partition ids}}} from /getIndexStatus or /indexStatus entries. An instance can show
    up as several entries while its partitions move (shard rebalance proxies hold some of them), so the partition
    ids of all entries of the same index and replicaId are merged. _system and churn_ indexes are left out."""
    out = {}
    for i in status:
        ident = index_identity(i)
        if ident[1] == "_system" or str(ident[3]).startswith("churn_"):
            continue
        parts = out.setdefault(ident, {}).setdefault(int(i.get("replicaId") or 0), set())
        for ids in (i.get("partitionMap") or {}).values():
            parts.update(int(p) for p in (ids or []))
    return out


def partition_losses(expected, layout):
    """'b.s.c.name replica r: partitions [..] of N missing' for each index in expected ({identity: [partition ids]},
    the full set it had) whose replicas present in layout (replica_partitions) do not hold every partition. An
    index or replica that is gone entirely is the instance check's business, not this one's."""
    out = []
    for ident, parts in sorted(expected.items()):
        want = set(parts)
        for rid, have in sorted(layout.get(ident, {}).items()):
            missing = sorted(want - have)
            if missing:
                out.append(f"{'.'.join(ident)} replica {rid}: partitions {missing} of {len(want)} missing "
                           f"(holds {sorted(have)})")
    return out


def capture_index_snapshot(cluster, ds, args):
    """Every index instance (instId) now, as indexmanager capture_index_names (ddl_churn's and _system left out),
    and the full set of partition ids of every index (all replicas together), for the partition loss check."""
    raw = indexer_index_status(cluster)
    status = [i for i in raw
              if i.get("scope") != "_system" and not str(i.get("indexName", "")).startswith("churn_")]
    parts = {ident: sorted(set().union(*reps.values())) for ident, reps in replica_partitions(raw).items()}
    snap = {"time": now_ts(), "instances": [{"instId": i.get("instId"), "identity": list(index_identity(i)),
                                             "numReplica": i.get("numReplica", 0)} for i in status],
            "partitions": [{"identity": list(k), "partitions": v} for k, v in sorted(parts.items())]}
    write_json_atomic(os.path.join(args.state_dir, f"index_snapshot_{args.label}.json"), snap)
    log.info(f"[capture_index_snapshot] {len(status)} index instances saved as {args.label} "
             f"({sum(1 for v in parts.values() if len(v) > 1)} partitioned indexes)")


def validate_index_snapshot(cluster, ds, args):
    """Index instances of the snapshot that are gone now, with indexmanager validate_index_names' allowances: an
    index with as many instances as before (instIds reassigned, e.g. rebuilt or restored) is fine, and so is one
    with as many as the index nodes allow. --keyspaces drops: bucket.scope prefixes dropped on purpose and not
    recreated are left out with --ignore_dropped."""
    snap = read_json(os.path.join(args.state_dir, f"index_snapshot_{args.label}.json"))
    if not snap:
        raise SystemExit(f"no index snapshot {args.label}: run -a capture_index_snapshot --label {args.label}")
    checks = Checks(f"validate_index_snapshot:{args.label}")
    before, now = {}, {}
    for i in snap["instances"]:
        before.setdefault(tuple(i["identity"]), set()).add(i["instId"])
    raw = indexer_index_status(cluster)
    for i in raw:
        if i.get("scope") != "_system":
            now.setdefault(index_identity(i), set()).add(i.get("instId"))
    # partitions: every replica still there must hold every partition the index had (snapshots taken before this
    # check was added have no "partitions" and skip it)
    expected = {tuple(p["identity"]): p["partitions"] for p in snap.get("partitions", [])}
    for x in partition_losses(expected, replica_partitions(raw))[:30]:
        checks.fail(f"index partitions lost since {iso(snap['time'])}: {x}")
    index_nodes = len(cluster.service_nodes("index"))
    lost = []
    for ident, ids in sorted(before.items()):
        cur = now.get(ident, set())
        if not ids - cur or len(cur) >= len(ids) or len(cur) >= min(len(ids), index_nodes):
            continue
        lost.append(f"{'.'.join(ident)}: {len(ids)} instance(s) at {args.label}, {len(cur)} now")
    for x in lost[:30]:
        checks.fail(f"index instances lost since {iso(snap['time'])}: {x}")
    added = sorted(set(now) - set(before))
    log.info(f"[validate_index_snapshot] {len(before)} indexes at {args.label}, {len(now)} now, lost {len(lost)}, "
             f"new {len(added)}")
    checks.report()


# ---------------------------------------------------------------------- index and replica loss
def index_inventory(cluster, datasets):
    """{"bucket.scope.collection.name": {"instances": n, "num_replica": r}} for the datasets' indexes, from
    /indexStatus (one entry per replica). churn_ indexes come and go on purpose and are left out."""
    status = cluster.index_status()
    wanted = {(d.bucket, d.scope) for d in datasets}
    inv = {}
    for i in status:
        if (i.get("bucket"), i.get("scope")) not in wanted:
            continue
        name = index_base_name(i.get("index", ""))
        if not name or name.startswith("churn_"):
            continue
        key = f"{i.get('bucket')}.{i.get('scope')}.{i.get('collection')}.{name}"
        e = inv.setdefault(key, {"instances": 0, "num_replica": i.get("numReplica", 0) or 0})
        e["instances"] += 1
        e["num_replica"] = max(e["num_replica"], i.get("numReplica", 0) or 0)
    return inv


def judge_inventory(checks, prev, inv, datasets, args):
    """An index present at the previous checkpoint must still be there; after a topology change every index must
    have all its replicas (ALTER replica_count targets of ddl_churn are in flux and only warn)."""
    altered = {f"{d.bucket}.{d.scope}.{d.keyspaces[c['keyspace']]}.{c['index']}"
               for d in datasets for c in d.ddl_churn if c.get("op") == "alter_replica"}
    before = (prev or {}).get("inventory") or {}
    lost = sorted(set(before) - set(inv))
    for key in lost:
        checks.fail(f"index lost: {key} existed at the previous checkpoint and is gone now")
    if args.post_topology:
        for key, e in sorted(inv.items()):
            if e["instances"] < e["num_replica"] + 1:
                checks.check(key not in altered, f"replica lost: {key} has {e['instances']} instance(s), "
                                                 f"num_replica {e['num_replica']}")
    log.info(f"[health] index inventory: {len(inv)} indexes, {sum(e['instances'] for e in inv.values())} instances"
             f"{', lost ' + str(len(lost)) if lost else ''}")


# ---------------------------------------------------------------------- scan snapshot / compare (bucket flush)
VECTOR_FN_RE = re.compile(r"VECTOR_DISTANCE\s*\(", re.IGNORECASE)


def dataset_index_stats(cluster, ds):
    """Per collection.index (all instances, all nodes): items, data size, BHIVE graphs, worst avg scan latency."""
    agg = {}
    for snap in collect_indexer(cluster, [ds]).values():
        for key, st in ((snap or {}).get("indexes") or {}).items():
            parts = key.split(":")
            name = f"{parts[2] if len(parts) > 3 else '_default'}.{index_base_name(key)}"
            a = agg.setdefault(name, {"items": 0, "data_size": 0, "graphs": None, "avg_scan_latency_ms": 0.0,
                                      "instances": 0})
            a["instances"] += 1
            a["items"] += st.get("items_count") or 0
            a["data_size"] += st.get("data_size") or 0
            if graph_stat(st) is not None:
                a["graphs"] = (a["graphs"] or 0) + graph_stat(st)
            a["avg_scan_latency_ms"] = max(a["avg_scan_latency_ms"], (st.get("avg_scan_latency") or 0) / 1e6)
    for (b, sc, coll, name), g in storage_graphs(cluster, {ds.bucket}).items():
        if sc == ds.scope and f"{coll}.{name}" in agg:
            agg[f"{coll}.{name}"].update(graphs=g["graphs"], centroids=g["centroids"])
    return agg


def plan_signature(cluster, stmt, values):
    ok, res, body, _ = cluster.query("EXPLAIN " + stmt, timeout=120,
                                     params={**values, "scan_consistency": "not_bounded"})
    if not ok:
        return {"error": cluster.errors(body)[:300]}
    scans, fetches, primaries = walk_plan(res[0].get("plan", res[0]) if res else {})
    return {"indexes": sorted({sc[1] for sc in scans if not sc[1].startswith("churn_")}),
            "churn": any(sc[1].startswith("churn_") for sc in scans),
            "primary": sorted(set(primaries)), "covered": not fetches, "ops": sorted({sc[0] for sc in scans})}


def run_scan_snapshot(cluster, ds, args, stored=None):
    """Every query on each of its keyspaces with --scan_samples parameter sets (or the sets of a stored
    snapshot), --scan_runs timed runs each after one warm-up run: plan, latencies and result rows."""
    rng = random.Random(args.seed if args.seed is not None else 7)
    params = ParamSource(cluster, ds, rng=rng)
    timeout = args.query_timeout or ds.slo()["client_timeout_s"]
    entries = {}
    for q in ds.select_queries(args.queries, args.keyspaces):
        for role in q["roles"]:
            stmt = q["stmt"].replace("{ks}", ds.ks(role))
            for n in range(args.scan_samples):
                key = f"{q['id']}@{role}#{n}"
                if stored is not None:
                    if key not in stored:
                        continue
                    values = stored[key]["params"]
                else:
                    values = {f"${k}": v for k, v in params.for_statement(stmt, rng).items()}
                e = {"query": q["id"], "role": role, "params": values, "plan": plan_signature(cluster, stmt, values),
                     "vector": bool(VECTOR_FN_RE.search(stmt)), "ordered": bool(q.get("ordered")),
                     "latencies_ms": [], "errors": [], "rows": None}
                for run in range(args.scan_runs + 1):
                    ok, rows, body, el = cluster.query(stmt, timeout=timeout,
                                                       params={**values, "scan_consistency": "not_bounded"})
                    if not ok:
                        e["errors"].append(cluster.errors(body)[:300])
                        continue
                    if run == 0:
                        e["rows"] = normalize(rows)
                    else:
                        e["latencies_ms"].append(round(el * 1000, 2))
                entries[key] = e
    return entries


def median(values):
    v = sorted(values)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2


def row_overlap(a, b):
    def key(r):
        return json.dumps(r, sort_keys=True, ensure_ascii=False)
    sa, sb = {key(r) for r in a or []}, {key(r) for r in b or []}
    if not sa and not sb:
        return 1.0
    return len(sa & sb) / max(len(sa), len(sb))


def wait_graphs(cluster, ds, before, slo, checks):
    """BHIVE graphs (num_centroids_with_graph) that existed before must come back, on every centroid
    (num_centroids, when /stats/storage reports it); give them graph_wait_s."""
    want = [n for n, b in before.items() if b.get("graphs")]
    deadline = now_ts() + slo.get("graph_wait_s", 900)

    def rebuilt(st):
        st = st or {}
        return bool(st.get("graphs")) and (not st.get("centroids") or st["graphs"] >= st["centroids"])
    stats = dataset_index_stats(cluster, ds)
    while want and now_ts() < deadline and not all(rebuilt(stats.get(n)) for n in want):
        time.sleep(15)
        stats = dataset_index_stats(cluster, ds)
    for n in want:
        st = stats.get(n) or {}
        if not rebuilt(st):
            checks.fail(f"{n}: num_centroids_with_graph {before[n]['graphs']} before, {st.get('graphs')} of "
                        f"{st.get('centroids')} centroids after {slo.get('graph_wait_s', 900)}s "
                        f"(BHIVE graphs not rebuilt)")
    return stats


def scan_snapshot(cluster, ds, args):
    """Plans, latencies and results of every query, plus per-index stats, saved as scans_<label>.
    With --compare_to <label>: same queries and parameters again, then compared with that snapshot
    (a bucket flush + reload must give the same plans, similar latencies and, with --compare_results on
    unchanged data, the same rows; BHIVE graphs must be rebuilt)."""
    slo = ds.slo(args.profile)
    path = lambda label: os.path.join(args.state_dir, f"scans_{label}_{ds.name}_{ds.bucket}.json")  # noqa: E731
    checks = Checks(f"scan_snapshot:{ds.tag}:{args.label}")
    base = read_json(path(args.compare_to)) if args.compare_to else None
    if args.compare_to and not base:
        raise SystemExit(f"no scan snapshot {args.compare_to} for {ds.tag}: run -a scan_snapshot --label "
                         f"{args.compare_to} first")
    problems = not_ready(cluster, [ds])
    deadline = now_ts() + args.timeout
    while problems and now_ts() < deadline:
        time.sleep(10)
        problems = not_ready(cluster, [ds])
    for p in problems[:10]:
        checks.fail(f"not ready after {args.timeout}s: {p}")
    stats = wait_graphs(cluster, ds, base["index_stats"], slo, checks) if base else dataset_index_stats(cluster, ds)
    entries = run_scan_snapshot(cluster, ds, args, stored=base["entries"] if base else None)
    write_json_atomic(path(args.label), {"label": args.label, "time": now_ts(), "dataset": ds.name,
                                         "bucket": ds.bucket, "entries": entries, "index_stats": stats})
    for key, e in entries.items():
        for err in e["errors"]:
            checks.fail(f"{key}: {err}")
        if e["plan"].get("primary"):
            checks.fail(f"{key}: primary/sequential scan {e['plan']['primary']}")
    if not base:
        print_table(["query", "indexes", "median ms", "rows"],
                    [(k, ",".join(e["plan"].get("indexes", [])), median(e["latencies_ms"]),
                      len(e["rows"] or [])) for k, e in sorted(entries.items())])
        checks.report(warn_only=args.warn_only)
        return

    ratio, floor = slo.get("max_scan_latency_growth_ratio", 3.0), slo.get("min_scan_latency_delta_ms", 50)
    min_overlap = slo.get("min_vector_result_overlap", 0.5)
    rows_out, per_query = [], {}
    for key, b in sorted(base["entries"].items()):
        a = entries.get(key)
        if a is None:
            checks.fail(f"{key}: not run after (query removed?)")
            continue
        pb, pa = b["plan"], a["plan"]
        if pb.get("churn") or pa.get("churn"):
            checks.warn(f"{key}: a ddl_churn index was chosen ({pb.get('indexes')} -> {pa.get('indexes')}); "
                        f"plan not compared")
        elif pa.get("indexes") != pb.get("indexes") or pa.get("covered") != pb.get("covered"):
            checks.fail(f"{key}: plan changed: {pb.get('indexes')} covered={pb.get('covered')} -> "
                        f"{pa.get('indexes')} covered={pa.get('covered')}")
        result = "-"
        if args.compare_results and b["rows"] is not None and a["rows"] is not None:
            if b["vector"]:
                ov = row_overlap(b["rows"], a["rows"])
                result = f"overlap {ov:.2f}"
                if ov < min_overlap:
                    checks.fail(f"{key}: only {ov:.0%} of the nearest neighbours match the result before "
                                f"({len(b['rows'])} -> {len(a['rows'])} rows; limit {min_overlap:.0%})")
            else:
                same = rows_equal(a["rows"], b["rows"], b["ordered"])
                result = "same" if same else f"DIFFERENT {len(b['rows'])} -> {len(a['rows'])} rows"
                if not same:
                    checks.fail(f"{key}: result changed: {len(b['rows'])} -> {len(a['rows'])} rows, before "
                                f"{json.dumps(b['rows'][:2])[:200]} after {json.dumps(a['rows'][:2])[:200]}")
        q = per_query.setdefault(b["query"], {"before": [], "after": []})
        q["before"] += b["latencies_ms"]
        q["after"] += a["latencies_ms"]
        rows_out.append((key, ",".join(pb.get("indexes", [])), ",".join(pa.get("indexes", [])),
                         median(b["latencies_ms"]), median(a["latencies_ms"]), result))
    print_table(["query", "plan before", "plan after", "median ms before", "after", "result"], rows_out)
    for qid, q in sorted(per_query.items()):
        mb, ma = median(q["before"]), median(q["after"])
        if mb is not None and ma is not None and ma > mb * ratio and ma - mb > floor:
            checks.fail(f"{qid}: median latency {mb:.1f} -> {ma:.1f} ms (x{ma / mb:.1f}, limit x{ratio})")
    for name, b in sorted(base["index_stats"].items()):
        a = stats.get(name) or {}
        lb, la = b.get("avg_scan_latency_ms"), a.get("avg_scan_latency_ms")
        if lb and la and la > lb * ratio and la - lb > floor / 10:
            checks.fail(f"{name}: avg scan latency {lb:.1f} -> {la:.1f} ms")
        if args.compare_results and b.get("items") and a.get("items") is not None and a["items"] != b["items"]:
            checks.fail(f"{name}: {b['items']} items before, {a['items']} after reloading the same data")
    print_table(["index", "items before", "after", "graphs before", "after", "scan ms before", "after"],
                [(n, b.get("items"), (stats.get(n) or {}).get("items"), b.get("graphs"),
                  (stats.get(n) or {}).get("graphs"), round(b.get("avg_scan_latency_ms") or 0, 2),
                  round((stats.get(n) or {}).get("avg_scan_latency_ms") or 0, 2))
                 for n, b in sorted(base["index_stats"].items())])
    checks.report(warn_only=args.warn_only)


# ---------------------------------------------------------------------- topology helpers (no fixed sleeps)
def rebalance_task(cluster):
    try:
        r = cluster.mgmt("GET", "/pools/default/tasks", timeout=30)
        for t in r.json() if r.ok else []:
            if t.get("type") == "rebalance":
                return t
    except (requests.exceptions.RequestException, ValueError):
        pass
    return {}


def rebalance_control(cluster, ds, args):
    """Wait until a rebalance is running and has reached --at_pct; with --stop, stop it there and wait until it
    has stopped. Used to kill a process or stop the rebalance part way through, without a fixed sleep."""
    deadline, seen = now_ts() + args.timeout, False
    task = rebalance_task(cluster)
    while now_ts() < deadline and not (task.get("status") == "running" and (task.get("progress") or 0) >= args.at_pct):
        seen = seen or task.get("status") == "running"
        if seen and task.get("status") != "running":
            log.warning(f"[rebalance_control] the rebalance ended before reaching {args.at_pct}%")
            return
        time.sleep(2)
        task = rebalance_task(cluster)
    if task.get("status") != "running":
        raise SystemExit(f"rebalance_control: no running rebalance at >= {args.at_pct}% within {args.timeout}s "
                         f"(last: {task.get('status')} {task.get('progress')})")
    log.info(f"[rebalance_control] rebalance at {task.get('progress', 0):.1f}%")
    if not args.stop:
        return
    r = cluster.mgmt("POST", "/controller/stopRebalance")
    if not r.ok:
        raise SystemExit(f"rebalance_control: stopRebalance {r.status_code} {r.text[:200]}")
    while now_ts() < deadline and cluster.rebalance_running():
        time.sleep(2)
    if cluster.rebalance_running():
        raise SystemExit("rebalance_control: rebalance still running after stopRebalance")
    log.info("[rebalance_control] rebalance stopped")


def complete_rebalance(cluster, ds, args):
    """After a rebalance that may have failed (a process was killed during it): wait for it to end, then, when
    nodes are still pending (added but not rebalanced in, or in --eject but still members) or the cluster is
    not balanced, rebalance again and check that it finished. Does nothing when the first rebalance succeeded."""
    deadline = now_ts() + args.timeout
    while cluster.rebalance_running() and now_ts() < deadline:
        time.sleep(5)

    def state():
        r = cluster.mgmt("GET", "/pools/default")
        r.raise_for_status()
        info = r.json()
        hosts = {n["hostname"].rsplit(":", 1)[0].strip("[]"): n for n in info.get("nodes", [])}
        return info, hosts
    eject = {h.strip().split(":")[0] for h in args.eject.split(",") if h.strip() and "node_not_found" not in h}
    info, hosts = state()
    ejected = [hosts[h]["otpNode"] for h in eject if h in hosts]
    pending = [h for h, n in hosts.items() if n.get("clusterMembership") == "inactiveAdded"]
    if not ejected and not pending and info.get("balanced", True):
        log.info("[complete_rebalance] the cluster is balanced, nothing to complete")
        return
    if args.must_be_done:
        raise SystemExit(f"complete_rebalance: the rebalance did not finish by itself (pending {pending}, still to "
                         f"eject {sorted(eject & set(hosts))}, balanced {info.get('balanced')}); the process killed "
                         f"during it must not fail it")
    # one retry is not enough when the killed process is still coming back (run 847: the cluster was reported
    # unbalanced right after the retry ended, with the node already ejected): retry up to 3 times and give
    # `balanced` a grace period to settle before judging an attempt
    attempts, last = 3, ""
    for attempt in range(1, attempts + 1):
        log.info(f"[complete_rebalance] rebalancing again ({attempt}/{attempts}): pending {pending}, eject "
                 f"{sorted(eject & set(hosts))}, balanced {info.get('balanced')}")
        # the failed rebalance (and an indexer restarted during it) leaves a cleanup the indexer must finish
        # first, or it refuses the new rebalance: "cleanup pending from previous failed/aborted
        # rebalance/failover/move index" (run 857: all 3 retries refused within 15 s)
        left_cleanup = wait_cleanup_done(cluster, deadline, tag="complete_rebalance")
        if left_cleanup:
            last = f"rebalance cleanup still pending: {left_cleanup}"
            break
        info, hosts = state()
        known = [n["otpNode"] for n in hosts.values()]
        ejected = [hosts[h]["otpNode"] for h in eject if h in hosts]
        r = cluster.mgmt("POST", "/controller/rebalance",
                         data={"knownNodes": ",".join(known), "ejectedNodes": ",".join(ejected)})
        if not r.ok:
            last = f"{r.status_code} {r.text[:300]}"
            log.info(f"[complete_rebalance] rebalance refused: {last}")
        else:
            time.sleep(5)
            while cluster.rebalance_running() and now_ts() < deadline:
                time.sleep(10)
            settle = min(now_ts() + 90, deadline)
            while True:
                info, hosts = state()
                left = sorted(eject & set(hosts)) + [h for h, n in hosts.items()
                                                     if n.get("clusterMembership") == "inactiveAdded"]
                if cluster.rebalance_running() or left or info.get("balanced", True) or now_ts() >= settle:
                    break
                time.sleep(5)
            if not cluster.rebalance_running() and not left and info.get("balanced", True):
                log.info("[complete_rebalance] rebalance completed")
                return
            last = (f"running {cluster.rebalance_running()}, nodes not done {left}, "
                    f"balanced {info.get('balanced')}")
            log.info(f"[complete_rebalance] attempt {attempt} did not complete: {last}")
        if now_ts() >= deadline:
            break
        info, hosts = state()
        pending = [h for h, n in hosts.items() if n.get("clusterMembership") == "inactiveAdded"]
    raise SystemExit(f"complete_rebalance: rebalance did not complete ({last})")


def wait_node(cluster, ds, args):
    """--target_node reaches --node_state: failed (failed over, e.g. by auto-failover), up (REST answers again,
    e.g. after couchbase-server is started), active (an active cluster member)."""
    host = args.target_node.split(":")[0]
    deadline, state = now_ts() + args.timeout, None
    while now_ts() < deadline:
        if args.node_state == "up":
            try:
                state = "up" if requests.get(f"{cluster.scheme}://{host}:{cluster.mgmt_port}/pools", auth=cluster.auth,
                                             timeout=10, verify=False).ok else "down"
            except requests.exceptions.RequestException:
                state = "down"
        else:
            try:
                member = {n["hostname"].rsplit(":", 1)[0].strip("[]"): n.get("clusterMembership")
                          for n in cluster.nodes()}.get(host)
            except (requests.exceptions.RequestException, ValueError):
                member = None
            state = {"inactiveFailed": "failed", "active": "active"}.get(member, member)
        if state == args.node_state:
            log.info(f"[wait_node] {host} is {state}")
            return
        time.sleep(3)
    raise SystemExit(f"wait_node: {host} is {state}, not {args.node_state}, after {args.timeout}s")


# ====================================================================== main

ACTIONS = {
    "reset_state": reset_state, "setup_collections": setup_collections, "wait_for_docs": wait_for_docs,
    "create_indexes": create_indexes, "drop_indexes": drop_indexes, "validate_plans": validate_plans,
    "oracle_check": oracle_check, "run_workload": run_workload, "ryw_probe": ryw_probe, "ddl_churn": ddl_churn,
    "ddl_control": ddl_control, "index_lifecycle": index_lifecycle,
    "monitor": monitor, "stop_workload": stop_workload, "capture_baseline": capture_baseline,
    "health_check": health_check, "wait_indexes": wait_indexes, "indexes_ready": indexes_ready,
    "scan_snapshot": scan_snapshot,
    "rebalance_control": rebalance_control, "wait_node": wait_node, "complete_rebalance": complete_rebalance,
    "expiry_check": expiry_check, "drop_keyspace": drop_keyspace, "backup_indexes": backup_indexes,
    "drop_all_indexes": drop_all_indexes, "restore_indexes": restore_indexes,
    "capture_index_snapshot": capture_index_snapshot, "validate_index_snapshot": validate_index_snapshot,
    "recall_check": recall_check, "recall_groundtruth": recall_groundtruth, "awr_aus": awr_aus,
    "plan_stability": plan_stability,
    "prepared_check": prepared_check, "wait_rebalance_cleanup": wait_rebalance_cleanup, "scan_report": scan_report,
    "random_indexer_kills": random_indexer_kills, "stop_random_kills": stop_random_kills, "prepared_drop": prepared_drop, "udf": udf,
    "cbo_stats": cbo_stats, "cbo_delete": cbo_delete, "query_memory": query_memory,
    "wait_queries_recover": wait_queries_recover, "shard_check": shard_check, "drop_memory_check": drop_memory_check,
}


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-n", "--node", required=True, help="any cluster node (host or host:port)")
    p.add_argument("-u", "--username", default="Administrator")
    p.add_argument("-p", "--password", default="password")
    p.add_argument("-b", "--bucket", default="", help="bucket of --dataset (or use --targets)")
    p.add_argument("-a", "--action", required=True, choices=sorted(ACTIONS))
    p.add_argument("--dataset", default="polymorphic")
    p.add_argument("--targets", default="", help="health_check/capture_baseline: dataset:bucket,dataset:bucket")
    p.add_argument("--datasets_dir", default=os.path.join(HERE, "datasets"))
    p.add_argument("--state_dir", default="/data/qim", help="shared between containers through a volume")
    p.add_argument("--tls", action="store_true")
    p.add_argument("--log_level", default="INFO")
    p.add_argument("--timeout", type=int, default=600, help="setup_collections / wait_for_docs / stop_workload")
    p.add_argument("--drop_churn", action="store_true",
                   help="ddl_control --mode pause: once quiet, DROP every churn_* index (before an auto-failover)")
    p.add_argument("--expect", default="", help="wait_for_docs: role=count,role=count")
    p.add_argument("--keyspaces", default="", help="limit to these keyspace roles")
    p.add_argument("--num_replica", type=int, default=1)
    p.add_argument("--build_timeout", type=int, default=7200)
    p.add_argument("--no_wait", action="store_true", help="create_indexes: create, do not build or wait")
    p.add_argument("--queries", default="", help="comma separated query ids (default all)")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--oracle_runs", type=int, default=5)
    p.add_argument("--until_match_s", type=int, default=0,
                   help="oracle_check: rerun until index and primary results match, for up to this long")
    p.add_argument("--expiry_grace_s", type=int, default=60, help="expiry_check: wait this long past the last TTL")
    p.add_argument("--drop", default="collection", choices=["collection", "scope", "bucket"],
                   help="drop_keyspace: what to drop (collection: --keyspaces roles)")
    p.add_argument("--recreate", action="store_true", help="drop_keyspace --drop bucket: create it again")
    p.add_argument("--buckets", default="", help="backup_indexes / drop_all_indexes / restore_indexes: b1,b2,...")
    p.add_argument("--cases", default="", help="recall_check: case ids of recall.yml (default all)")
    p.add_argument("--recall_queries", type=int, default=100, help="recall_check: query vectors per case")
    p.add_argument("--recall_query_pool", type=int, default=6980,
                   help="recall_check: rows 0..N-1 of the query file to sample from (fixed per case)")
    p.add_argument("--recall_duration_s", type=int, default=0,
                   help="recall_check: query the cases round robin this long (at least one pass), then average")
    p.add_argument("--bigann_base", default="/data/bigann/bigann_base.bvecs", help="recall_groundtruth: dense base")
    p.add_argument("--sparse_vecs", default="/data/sparse/collection.vecs", help="recall_groundtruth: sparse base")
    p.add_argument("--mode", default="", help="ddl_control: pause|resume; awr_aus: enable|check|disable; plan_stability: prepared_only|"
                                              "ad_hoc|ad_hoc_read_only|off")
    p.add_argument("--aus_window_h", type=int, default=6, help="awr_aus enable: AUS schedule window length")
    p.add_argument("--awr_interval", default="10m")
    p.add_argument("--awr_threshold", default="1s")
    p.add_argument("--expect_metadata", action="store_true", help="prepared_check: QUERY_METADATA must hold plans")
    p.add_argument("--duration_s", type=int, default=3600, help="random_indexer_kills: how long")
    p.add_argument("--check_metadata", default="", choices=["", "grew", "same"],
                   help="plan_stability: QUERY_METADATA since the previous mode was set must have grown / stayed")
    p.add_argument("--udf_runs", type=int, default=20, help="udf --mode run: rounds of checked UDF queries")
    p.add_argument("--sample_s", type=int, default=60, help="query_memory: seconds sampled per measurement")
    p.add_argument("--within_s", type=int, default=600,
                   help="query_memory check / wait_queries_recover: how long to wait for it")
    p.add_argument("--stable_s", type=int, default=60, help="wait_queries_recover: error-free seconds in a row")
    p.add_argument("--cbo_ratio", type=int, default=50, help="cbo_stats: percent of collections to keep stats on")
    p.add_argument("--cbo_interval_s", type=int, default=900, help="cbo_stats: seconds between passes")
    p.add_argument("--min_interval_s", type=int, default=300, help="random_indexer_kills: shortest gap between kills")
    p.add_argument("--max_interval_s", type=int, default=1200, help="random_indexer_kills: longest gap between kills")
    p.add_argument("--query_timeout", type=int, default=0, help="override slo client_timeout_s / per-query timeout_s")
    # lanes
    p.add_argument("--duration", type=int, default=0, help="seconds; 0 runs until stop_workload")
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument("--request_plus_pct", type=float, default=10.0)
    p.add_argument("--scan_report_pct", type=float, default=20.0,
                   help="run_workload: share of executions with profile=timings (half with scanreport_wait), "
                        "whose scan report (#indexStats) is validated")
    p.add_argument("--sample_refresh", type=int, default=600)
    p.add_argument("--flush_interval", type=int, default=10)
    p.add_argument("--run_id", default="")
    p.add_argument("--rate", type=float, default=50.0, help="ryw_probe: write+read pairs per second (all threads)")
    p.add_argument("--ryw_keys", type=int, default=5000, help="ryw_probe: distinct keys per thread")
    p.add_argument("--ryw_ops", default="upsert",
                   help="ryw_probe: comma list of upsert, update, delete; the write that is read back at once")
    p.add_argument("--ddl_pause", type=float, default=5.0, help="ddl_churn: seconds between ops per thread")
    p.add_argument("--lifecycle_kinds", default="", help="index_lifecycle: only these indexes.yml lifecycle kinds "
                   "(plasma,bhive,sparse); default all")
    p.add_argument("--lifecycle_max", type=int, default=8, help="index_lifecycle: indexes alive at once")
    p.add_argument("--lifecycle_max_replicas", type=int, default=2, help="index_lifecycle: ALTER never goes above "
                   "this many replicas (and never to zero: replicas are removed only from numReplica >= 2)")
    p.add_argument("--lifecycle_min_age", type=float, default=15.0, help="index_lifecycle: seconds before an index "
                   "may be dropped")
    p.add_argument("--lifecycle_warmup", type=float, default=60.0, help="index_lifecycle: seconds the create thread "
                   "runs alone before build/drop/alter start")
    p.add_argument("--monitor_interval", type=int, default=5)
    # health
    p.add_argument("--label", default="")
    p.add_argument("--profile", default="", help="slo.yml profile: during_rebalance, failover, indexer_restart, flush_reload")
    p.add_argument("--window", type=int, default=0, help="observe this many seconds before judging")
    p.add_argument("--during_rebalance", action="store_true", help="wait for a rebalance, observe until it ends")
    p.add_argument("--rebalance_start_timeout", type=int, default=300)
    p.add_argument("--post_topology", action="store_true", help="wait for Ready and backlog drain before judging")
    p.add_argument("--expect_disruption_s", type=int, default=0, help="first see an indexer/index go not-ready")
    p.add_argument("--expect_workload", action="store_true")
    p.add_argument("--expect_monitor", action="store_true")
    p.add_argument("--baseline", default="", help="health_check: compare with this captured baseline")
    p.add_argument("--warn_only", action="store_true")
    # scan_snapshot
    p.add_argument("--compare_to", default="", help="scan_snapshot: compare with this earlier scan snapshot")
    p.add_argument("--compare_results", action="store_true",
                   help="scan_snapshot: the data is the same as at --compare_to, so the rows must match too; "
                        "prepared_check: EXECUTE rows must equal the same query's rows ad hoc")
    p.add_argument("--scan_samples", type=int, default=3, help="scan_snapshot: parameter sets per query and keyspace")
    p.add_argument("--scan_runs", type=int, default=5, help="scan_snapshot: timed runs per parameter set")
    # topology helpers
    p.add_argument("--at_pct", type=float, default=10.0, help="rebalance_control: rebalance progress to wait for")
    p.add_argument("--stop", action="store_true", help="rebalance_control: stop the rebalance at --at_pct")
    p.add_argument("--target_node", default="", help="wait_node: host")
    p.add_argument("--eject", default="", help="complete_rebalance: hosts the interrupted rebalance was removing")
    p.add_argument("--node_state", default="failed", choices=["failed", "up", "active"])
    p.add_argument("--must_be_done", action="store_true",
                   help="complete_rebalance: fail instead of rebalancing again (a kill that must not fail it)")
    p.add_argument("--ssh_user", default="root", help="health_check: SSH to index nodes to read indexer.log")
    p.add_argument("--ssh_password", default="couchbase")
    p.add_argument("--indexer_log_dir", default="/opt/couchbase/var/lib/couchbase/logs")
    p.add_argument("--skip_warmup_logs", action="store_true",
                   help="health_check: no SSH, skip the warmup and recovery point checks")
    p.add_argument("--indexer_data_dir", default="/data/@2i",
                   help="health_check, shard_check: the indexer storage directory on the index nodes (shards/ and "
                        "@bhive/bhive-shards/ are read from it over SSH)")
    p.add_argument("--skip_shard_check", action="store_true",
                   help="health_check: no SSH, skip the shards left behind and deleted-but-open file checks")
    p.add_argument("--max_storage_mb", type=int, default=256,
                   help="drop_memory_check: index storage memory allowed per node after every index is dropped")
    args = p.parse_args(argv)
    if not args.bucket and not args.targets:
        p.error("-b/--bucket or --targets is required")
    if args.action in ("capture_baseline", "scan_snapshot", "backup_indexes", "restore_indexes",
                       "capture_index_snapshot", "validate_index_snapshot", "recall_check",
                       "prepared_check") and not args.label:
        p.error(f"{args.action} needs --label")
    if args.action == "wait_node" and not args.target_node:
        p.error("wait_node needs --target_node")
    if args.action == "awr_aus" and args.mode not in ("enable", "check", "disable"):
        p.error("awr_aus needs --mode enable|check|disable")
    if args.action == "query_memory" and (args.mode not in ("baseline", "check") or
                                          (args.mode == "baseline" and not args.label) or
                                          (args.mode == "check" and not args.compare_to)):
        p.error("query_memory needs --mode baseline --label L, or --mode check --compare_to L")
    if args.action == "udf" and args.mode not in ("create", "run", "drop"):
        p.error("udf needs --mode create|run|drop")
    if args.action in ("cbo_stats", "cbo_delete") and not args.buckets:
        p.error(f"{args.action} needs --buckets")
    if args.action == "scan_report" and args.mode not in ("on", "off"):
        p.error("scan_report needs --mode on|off")
    if args.action == "plan_stability" and args.mode not in ("prepared_only", "ad_hoc", "ad_hoc_read_only", "off"):
        p.error("plan_stability needs --mode prepared_only|ad_hoc|ad_hoc_read_only|off")
    if args.action in ("backup_indexes", "drop_all_indexes") and not args.buckets:
        p.error(f"{args.action} needs --buckets")
    return args


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    if args.bucket:
        ds = Dataset(args.dataset, args.bucket, args.datasets_dir)
    else:
        ds = target_datasets(None, args)[0]
    cluster = Cluster(args.node, args.username, args.password, tls=args.tls)
    log.info(f"[{args.action}] {ds.tag} node {cluster.host}")
    ACTIONS[args.action](cluster, ds, args)


if __name__ == "__main__":
    main()
