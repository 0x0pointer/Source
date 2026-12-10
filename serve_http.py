#!/usr/bin/env python3
"""Local JSON HTTP service for one Source vault/index pair.

Endpoints:
  GET  /health
  GET  /list
  GET  /search?q=...&k=...&mode=...&path=...&tags=a,b
  GET  /assets          every asset in <vault>/assets/, assessed now; "scan_requested" per asset
  GET  /assets/<slug>   one asset in full: plus plan, scope, obligations, effective answers
  POST /ingest   one of two JSON bodies:
                   {"notes": [{"id", "title", "tags", "text"}, ...]}   free-form Markdown notes
                   {"version": "2.1.0", "runs": [...]}                 SARIF 2.1.0 log
  POST /reindex  no body; index whatever is in the vault folder right now

SARIF ingest turns every result into one Markdown note, e.g.

  {"version": "2.1.0",
   "runs": [{"tool": {"driver": {"name": "agent-smith"}},
             "results": [{"ruleId": "ssrf", "level": "error",
                          "message": {"text": "SSRF on the admin endpoint."},
                          "properties": {"noteId": "findings/host-1", "tags": ["finding"]}}]}]}

`{"notes": [...]}` stays for anything that is not a finding (digests, brain notes, ...).
A note may also carry "repo" and, to report one change to that repository, "change"
(sensitive | config | code | docs), "lines" and "date"; they become the note's frontmatter:

  {"notes": [{"id": "changes/payments-api/pr-412", "title": "PR 412", "text": "...",
              "repo": "acme/payments-api", "change": "sensitive", "lines": 180}]}

A SARIF result gets `repo` from properties.repo, else from the run's
versionControlProvenance[0].repositoryUri, and `asset` from properties.asset.

Asset assessment (assets.py, docs/assets.md): the change events and findings above feed a
per-asset evidence clock. It is re-run after every rebuild, which also syncs the durable
change log in <db stem>.state.sqlite next to the db, and for every GET /assets, so the time
that has passed always counts. A failure there is logged in one line and never fails
/ingest, /reindex, /search or the watcher; while it lasts, GET /assets answers 500 and the
"assets" summary of /health carries an "error" next to counts that are then out of date.

Scan proposals (proposals.py, docs/assets.md): off unless SMITH_SCHEDULER_ENABLED=1 with
SMITH_SCHEDULER_URL and SMITH_PRODUCER_TOKEN (or SMITH_PRODUCER_TOKEN_FILE) in the environment.
Then every asset that asks for a scan, declares a `target` and is on the operator's allow-list
is proposed to agent-smith's Scan Scheduler, where a person accepts or removes it. The calls
are made by one worker thread, after every assessment and every SMITH_SCHEDULER_INTERVAL
seconds (default 300); /health reports them under "scheduler" and each asset under "proposal".

Who may call: any program on this machine, and no web page. A request whose Host header is not
127.0.0.1, localhost or [::1] (or a name in SOURCE_ALLOWED_HOSTS) gets 403 on every route, and
/ingest and /reindex refuse a request that a browser marks as coming from a page.

The vault itself needs no format at all: any .md/.txt file dropped into it is indexed by
POST /reindex on a running instance, or without any call when the service runs with --watch:

  serve_http.py --vault DIR --db FILE --port N --watch [--interval SECONDS]

--watch makes this process poll the whole vault folder (every sub-folder the indexer reads;
no special folder, file name or format) and run the same incremental rebuild + in-place
reload when a file was added, edited or deleted. --interval is at least 0.1 seconds. Do not
also run `build_index.py --watch` (or any other builder) against the same --db: the index
must have a single writer.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import assets as A
import proposals as P
import source_rag as R

HOST = "127.0.0.1"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})    # the Host names a request may carry
ALLOWED_HOSTS_ENV = "SOURCE_ALLOWED_HOSTS"                      # more of them, comma separated
MAX_BODY_BYTES = 1_000_000
MAX_NOTES = 100
MAX_TITLE_CHARS = 160
MAX_SLUG_CHARS = 80
MAX_SEGMENT_CHARS = 200       # one path segment of a note id (the file name gains ".md")
MAX_NOTE_ID_CHARS = 512
REQUEST_TIMEOUT_SECONDS = 10  # a stalled client must not hold the single-threaded server
IDLE_CONNECTION_TIMEOUT_SECONDS = 2  # ... and one that has not even sent its headers, less so
DEFAULT_WATCH_INTERVAL = 2.0  # seconds between --watch checks; also the debounce window
MIN_WATCH_INTERVAL = 0.1      # every check walks and stats the whole vault
MAX_WATCH_ERROR_CHARS = 200
SARIF_VERSION = "2.1.0"
INGEST_MEDIA_TYPES = {"application/json", "application/sarif+json"}
ALLOWED_MODES = {"hybrid", "vector", "keyword"}
SKIP_DIR_NAMES = frozenset(name.lower() for name in R.SKIP_DIRS)
SLUG_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789._-")
SEGMENT_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
TAG_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
LINK_FIELDS = ("repo", "asset", "change", "lines", "date")   # note frontmatter besides tags, in this order

# Multi-vault ("namespace") mode. A namespace is an immediate subdirectory of --vaults-root whose
# name is a valid slug (assets.valid_slug: lowercase, starts alnum, ._- only, <=80 chars; that rule
# already rejects a leading '.' or '_', "..", "/" and absolute paths). Each namespace gets its own
# ServiceState -> its own vault, embedding index, change log and assets, served under /v/<ns>/....
NAMESPACE_INDEX_DIR = ".index"                 # default --index-root is <vaults-root>/.index
# In multi mode these unprefixed routes answer 400: the caller must use /v/<ns>/... instead.
NAMESPACE_ROUTES = frozenset({"/search", "/ingest", "/reindex", "/assets", "/list"})


class ServiceState:
    def __init__(self, vault: Path, db_path: Path, *, instance: str = R.INSTANCE,
                 model: str = R.DEFAULT_MODEL, reranker: str = R.DEFAULT_RERANKER,
                 exts: set[str] | None = None, cache_dir: Path = R.DEFAULT_MODELS,
                 builder=R.build, index_factory=R.Index, log=None,
                 watch: bool = False, watch_interval: float = DEFAULT_WATCH_INTERVAL,
                 clock=time.monotonic, snapshot=None, watch_log=None, now=None, assets_log=None,
                 scheduler: P.Config | None = None, scheduler_clock=time.monotonic):
        self.vault = Path(vault).expanduser().resolve()
        self.db_path = Path(db_path).expanduser().resolve()
        self.instance = instance
        self.model = model
        self.reranker = reranker
        self.exts = exts or set(R.DEFAULT_EXTS)
        self.cache_dir = Path(cache_dir).expanduser().resolve()
        self.builder = builder
        self.index_factory = index_factory
        self.log = log or (lambda *args: None)
        self.index = None
        self.meta = None
        self.watcher = None
        # Concurrency (multi-vault mode runs on a threaded server; single mode leaves both locks
        # uncontended, so behaviour is unchanged). `_build_lock` serialises this namespace's two
        # rebuild sources — a watcher tick on the serve thread and an /ingest|/reindex on a request
        # thread — plus every refresh_assets, restoring the single-writer invariant per index; it is
        # re-entrant because rebuild_and_reload calls refresh_assets. `_index_lock` guards only the
        # short index-reference swap and an in-flight reader count: a search takes it just long
        # enough to grab the current Index, so a long rebuild never blocks a search, and a retired
        # index is closed only once the last reader still holding it is done (deferred close).
        self._build_lock = threading.RLock()
        self._index_lock = threading.Lock()
        self._readers = 0
        self._retired = []
        # `now` (-> datetime) is what the asset assessment counts days from; tests inject it
        self.assets = A.AssetService(self.vault, self.db_path, now=now, log=assets_log)
        self.assets_error = None    # why the last assessment failed; None when it worked
        # Scan proposals to agent-smith's scheduler. Off (no thread, no call) unless `scheduler`
        # is an active configuration; main() reads it from the environment.
        self.scheduler = P.Integration(scheduler, self.vault, self.db_path, now=now, clock=scheduler_clock,
                                       log=assets_log)
        if watch:
            # The baseline is taken before the startup build/reload below, so an edit made
            # while that runs still differs from it and is picked up by a later tick.
            self.watcher = VaultWatcher(
                self, interval=watch_interval, clock=clock,
                snapshot=snapshot or (lambda: vault_snapshot(self.vault, self.exts)),
                log=watch_log)
            if self.watcher.baseline and self.watcher.sync():
                return
        if self.db_path.exists():
            self.reload_index()
        self.refresh_assets()   # no build ran, but assets may have gone stale while we were down

    @property
    def ready(self) -> bool:
        return self.index is not None

    def close(self):
        self.scheduler.close()
        with self._index_lock:
            # Honour the reader refcount, exactly as set_index() does: if a search still holds the
            # current index, retire it and let the last release_index() close it. Otherwise
            # unregistering a namespace (Registry.discover() for a removed subdirectory, on the serve
            # thread) would close the sqlite connection out from under an in-flight /v/<ns>/search.
            if self.index is not None and self.index not in self._retired:
                self._retired.append(self.index)
            self.index = None
            if self._readers == 0:
                retired, self._retired = self._retired, []
                for index in retired:
                    try:
                        index.close()
                    except Exception:
                        pass

    def acquire_index(self):
        """The current index, with this reader counted so a concurrent swap will not close it
        from under us. Pair every call with release_index() in a finally."""
        with self._index_lock:
            self._readers += 1
            return self.index

    def release_index(self):
        with self._index_lock:
            self._readers -= 1
            if self._readers == 0 and self._retired:
                retired, self._retired = self._retired, []
                for index in retired:
                    try:
                        index.close()
                    except Exception:
                        pass

    def set_index(self, index):
        """Publish a new index. The old one is closed now if no reader holds it, else retired for
        the last reader to close (single mode: no reader ever holds it, so it closes immediately)."""
        with self._index_lock:
            old = self.index
            self.index = index
            self.meta = getattr(index, "meta", None)
            if old is not None and old is not index:
                if self._readers == 0:
                    old.close()
                else:
                    self._retired.append(old)

    def reload_index(self):
        new_index = self.index_factory(self.db_path)
        self.set_index(new_index)

    def rebuild_and_reload(self):
        # Held for the whole write+build+swap so the watcher tick and an /ingest|/reindex cannot
        # overlap on one namespace; cross-namespace rebuilds hold different locks and run freely.
        with self._build_lock:
            # Snapshot before the build: a file edited while it runs then still differs from the
            # baseline. Recorded whether the build works or not, so the watcher neither repeats a
            # rebuild /ingest or /reindex just did nor retries a failed one until a file changes.
            seen = self.watcher.capture() if self.watcher is not None else None
            try:
                meta = self.builder(self.vault, self.db_path, self.model, self.exts, self.cache_dir,
                                    log=self.log, reranker=self.reranker, full=False)
                self.reload_index()
            finally:
                if seen is not None:
                    self.watcher.mark(seen)
            self.meta = meta
            if self.watcher is not None:
                self.watcher.clear_failure()
            self.refresh_assets()
            return meta

    def refresh_assets(self):
        """Sync the change log with the vault, assess every asset, record status changes.
        Returns the report, or None after logging one line: whatever goes wrong in the
        assessment layer must not fail the rebuild, request or watcher tick that got here.
        Held under the build lock because AssetService and its state file are not thread-safe."""
        with self._build_lock:
            try:
                report = self.assets.refresh()
            except Exception as exc:
                self.assets_error = _describe(exc)
                self.assets.say(f"assets: assessment failed: {self.assets_error}")
                return None
            self.assets_error = None
            self.scheduler.after_refresh(report)    # the "proposal" blocks, and the worker's plan
            return report

    def assets_summary(self) -> dict:
        """The /health view: counts from the last refresh's inputs, scored at this moment.
        While the assessment is failing those inputs are old, and "error" says so: a poller
        must not take the counts for the present state."""
        try:
            summary = self.assets.summary()
        except Exception as exc:
            return {"count": None, "scan_requested": None, "error": _describe(exc)}
        if self.assets_error is not None:
            summary["error"] = self.assets_error
        return summary

    def has_indexable_files(self) -> bool:
        return any(True for _ in R.iter_files(self.vault, self.exts))

    def status_payload(self) -> dict:
        payload = {
            "ready": self.ready,
            "instance": self.instance,
            "vault": str(self.vault),
            "db": str(self.db_path),
            "watch": self.watcher is not None,
        }
        if self.watcher is not None:
            payload.update(self.watcher.status())
        if self.meta is not None:
            payload["meta"] = self.meta
        return payload


def vault_snapshot(vault: Path, exts: set[str]) -> dict[str, tuple[int, int, int] | None]:
    """relative path -> (mtime_ns, size, ctime_ns) for every file the indexer would read.

    It has to see whatever makes a build fail, or the repair would go unnoticed and the failed
    build would never be retried: ctime changes on a chmod, and a file that is listed but
    cannot be followed (a dangling symlink) is recorded as None. Only a file that vanishes
    between the directory walk and the stat is skipped."""
    snap = {}
    for path in R.iter_files(vault, exts):
        try:
            stat = path.stat()
        except OSError:
            try:
                path.lstat()
            except OSError:
                continue
            snap[os.path.relpath(path, vault)] = None
            continue
        snap[os.path.relpath(path, vault)] = (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
    return snap


class VaultWatcher:
    """--watch: notice added, edited and deleted vault files and rebuild + reload.

    Not a thread. The server calls tick() from HTTPServer.service_actions(), i.e. on the one
    thread that also handles requests, in between requests. That is what keeps the index
    single-writer: a watcher rebuild cannot overlap an /ingest or /reindex rebuild, and the
    index swap cannot close an Index a /search is still reading, with no locks to get wrong.
    The cost is the one /ingest already has: requests wait while a rebuild runs.
    """

    def __init__(self, state: ServiceState, *, interval: float = DEFAULT_WATCH_INTERVAL,
                 clock=time.monotonic, snapshot, log=None):
        self.state = state
        self.interval = interval
        self.clock = clock
        self.snapshot = snapshot
        self.log = log or (lambda message: print(message, file=sys.stderr, flush=True))
        self.rebuilt_at = None      # last successful watcher rebuild
        self.failed_at = None       # set while the latest rebuild attempt is a failed one
        self.error = None
        self._snapshot_error = None
        self.pending = None         # a changed snapshot, waiting to be seen unchanged once more
        self.baseline = self.capture() or {}   # what the last rebuild attempt saw
        self.next_check = self.clock() + self.interval

    def _say(self, message: str):
        # stderr can be gone (a closed pipe, a dead terminal); that must not stop the server
        try:
            self.log(message)
        except Exception:
            pass

    def capture(self):
        """The current snapshot, or None (logged once per distinct error) if it cannot be taken."""
        try:
            snap = self.snapshot()
        except Exception as exc:
            message = _describe(exc)
            if message != self._snapshot_error:
                self._snapshot_error = message
                self._say(f"watch: cannot scan {self.state.vault}: {message}")
            return None
        self._snapshot_error = None
        return snap

    def mark(self, snap):
        """A rebuild was attempted for `snap`: nothing to do until the vault differs from it."""
        self.baseline = snap
        self.pending = None
        self.next_check = self.clock() + self.interval

    def clear_failure(self):
        self.failed_at = self.error = None

    def tick(self) -> bool:
        """One poll; never raises. Returns True if it attempted a rebuild.

        Checks at most once per interval, and rebuilds only when two checks in a row saw the
        same changed snapshot, so a file that is still being written is left alone."""
        if self.clock() < self.next_check:
            return False
        self.next_check = self.clock() + self.interval
        current = self.capture()
        if current is None:
            return False
        if current == self.baseline:
            self.pending = None
            return False
        if current != self.pending:
            self.pending = current
            return False
        self.mark(current)   # before the attempt: a failure is not retried until a file changes
        self.sync()
        return True

    def sync(self) -> bool:
        """Rebuild + reload now. A failure (source_rag.build() raises SystemExit, e.g. for an
        empty vault) is logged in one line and kept out of the serve loop; the old index stays."""
        try:
            meta = self.state.rebuild_and_reload()
        except (Exception, SystemExit) as exc:
            self.failed_at = _now()
            self.error = _describe(exc)
            self._say(f"watch: rebuild failed, keeping the current index: {self.error}")
            return False
        self.rebuilt_at = _now()
        files = meta.get("files") if isinstance(meta, dict) else None
        self._say("watch: reindexed" + ("" if files is None else f" {files} files"))
        return True

    def status(self) -> dict:
        out = {}
        if self.rebuilt_at is not None:
            out["watch_rebuilt_at"] = self.rebuilt_at
        if self.failed_at is not None:
            out["watch_failed_at"] = self.failed_at
            out["watch_error"] = self.error
        return out


class Registry:
    """Multi-vault mode: one Source instance hosting many isolated namespaces.

    A namespace is an immediate subdirectory of `vaults_root` whose name is a valid slug. Each one
    gets its own ServiceState (own vault + <index_root>/<ns>.sqlite index + <ns>.state.sqlite + own
    per-vault VaultWatcher), so concurrent scans bound to different namespaces never share an index
    or a rebuild loop. Scan proposals are off for namespaces (scheduler=None, so no worker thread).

    tick() runs on the serve thread from the threaded server's service_actions(): it ticks every
    namespace's watcher (so each rebuilds only when ITS files change) and, every `discover_interval`
    seconds, re-scans `vaults_root` to register a new subdirectory and unregister a removed one.
    Requests are served on their own threads, so a slow rebuild here never blocks another namespace.
    """

    def __init__(self, vaults_root, index_root=None, *, state_kwargs=None, log=None,
                 clock=time.monotonic, discover_interval=DEFAULT_WATCH_INTERVAL):
        self.vaults_root = Path(vaults_root).expanduser().resolve()
        self.index_root = (Path(index_root).expanduser().resolve() if index_root is not None
                           else self.vaults_root / NAMESPACE_INDEX_DIR)
        self.state_kwargs = dict(state_kwargs or {})
        self.log = log or (lambda message: print(message, file=sys.stderr, flush=True))
        self.clock = clock
        self.discover_interval = discover_interval
        self._lock = threading.Lock()
        self.namespaces = {}            # name -> ServiceState
        self._discover_next = self.clock() + self.discover_interval
        self.vaults_root.mkdir(parents=True, exist_ok=True)
        self.index_root.mkdir(parents=True, exist_ok=True)
        self.discover()

    def _say(self, message: str):
        try:
            self.log(message)
        except Exception:
            pass

    def _is_namespace_dir(self, name: str) -> bool:
        # valid_slug already bars a leading '.'/'_', '..', '/' and absolute paths; a symlink is
        # skipped so a namespace can never resolve outside vaults_root.
        if name.startswith((".", "_")) or not A.valid_slug(name):
            return False
        full = self.vaults_root / name
        return not full.is_symlink() and full.is_dir()

    def _build_state(self, name: str) -> ServiceState:
        return ServiceState(
            vault=self.vaults_root / name,
            db_path=self.index_root / f"{name}.sqlite",
            watch=True,
            scheduler=None,               # proposals off for namespaces: no worker thread
            **self.state_kwargs,
        )

    def get(self, name):
        with self._lock:
            return self.namespaces.get(name)

    def names(self):
        with self._lock:
            return sorted(self.namespaces)

    def create(self, name: str) -> str:
        """Make and register a namespace. Returns "created", or "exists" if its directory is
        already present (409). `name` must already be a valid slug (the caller checks)."""
        with self._lock:
            if name in self.namespaces:
                return "exists"
            vault = self.vaults_root / name
            if vault.exists() or vault.is_symlink():
                return "exists"
            try:
                vault.mkdir()             # fresh, empty, inside vaults_root: cannot escape it
            except FileExistsError:
                # The directory appeared between exists() and mkdir() (auto-discovery supports
                # dropping a subdirectory, so another process can create it in that window). Treat
                # it as an already-present namespace (409), never let it propagate as a 500.
                return "exists"
            self.namespaces[name] = self._build_state(name)
            self._say(f"namespace: created {name}")
            return "created"

    def discover(self):
        """Register new valid subdirectories, unregister removed ones. Builds states outside the
        registry lock so a populated namespace's initial build never blocks get()/list()."""
        try:
            names = os.listdir(self.vaults_root)
        except OSError as exc:
            self._say(f"namespace: cannot scan {self.vaults_root}: {_describe(exc)}")
            return
        present = {name for name in names if self._is_namespace_dir(name)}
        with self._lock:
            to_add = [name for name in present if name not in self.namespaces]
            to_remove = [name for name in self.namespaces if name not in present]
        for name in to_add:
            try:
                state = self._build_state(name)
            except Exception as exc:
                self._say(f"namespace: could not register {name}: {_describe(exc)}")
                continue
            with self._lock:
                if name in self.namespaces:   # create() won the race
                    state.close()
                else:
                    self.namespaces[name] = state
                    self._say(f"namespace: registered {name}")
        for name in to_remove:
            with self._lock:
                state = self.namespaces.pop(name, None)
            if state is not None:
                state.close()
                self._say(f"namespace: unregistered {name}")

    def tick(self):
        """Called from the threaded server's service_actions() on the serve thread."""
        for state in list(self.namespaces.values()):
            if state.watcher is not None:
                state.watcher.tick()
        if self.clock() >= self._discover_next:
            self._discover_next = self.clock() + self.discover_interval
            self.discover()

    def entry(self, name: str) -> dict:
        """The GET /v list row for one namespace: {name, files, chunks, ready, rebuilt_at}."""
        state = self.get(name)
        if state is None:
            return {"name": name}
        meta = state.meta if isinstance(state.meta, dict) else {}
        return {
            "name": name,
            "files": meta.get("files"),
            "chunks": meta.get("chunks"),
            "ready": state.ready,
            "rebuilt_at": state.watcher.rebuilt_at if state.watcher is not None else None,
        }

    def listing(self) -> list:
        return [self.entry(name) for name in self.names()]

    def health(self) -> dict:
        names = self.names()
        return {
            "mode": "multi",
            "instance": self.state_kwargs.get("instance", R.INSTANCE),
            "vaults_root": str(self.vaults_root),
            "index_root": str(self.index_root),
            "count": len(names),
            "namespaces": [self.entry(name) for name in names],
        }

    def close(self):
        with self._lock:
            states = list(self.namespaces.values())
            self.namespaces = {}
        for state in states:
            try:
                state.close()
            except Exception:
                pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _describe(exc: BaseException) -> str:
    if isinstance(exc, SystemExit):
        text = exc.code if isinstance(exc.code, str) and exc.code else "rebuild exited"
    else:
        text = f"{type(exc).__name__}: {exc}"
    return " ".join(text.split())[:MAX_WATCH_ERROR_CHARS]


def host_name(header: str) -> str:
    """The host of a Host header, lowercased and without the port; an IPv6 literal keeps its brackets."""
    name = header.strip().lower()
    if name.startswith("["):
        return name.split("]", 1)[0] + "]"
    return name.rsplit(":", 1)[0] if ":" in name else name


def extra_hosts(env) -> tuple:
    """Host names from SOURCE_ALLOWED_HOSTS, for a client that reaches the service under another
    name than this machine's own (a port forward, a container's name for its host)."""
    return tuple(part.strip().lower() for part in env.get(ALLOWED_HOSTS_ENV, "").split(",") if part.strip())


def make_server(state: ServiceState | None = None, *, host: str = HOST, port: int = 8000,
                allowed_hosts=(), registry: "Registry | None" = None) -> HTTPServer:
    """Single mode (registry is None): exactly as before — one ServiceState, a plain HTTPServer
    whose one thread serves and ticks the watcher/scheduler. Multi mode (registry given): a
    threaded server routing /v/<ns>/... to per-namespace states; the same handler bodies serve
    both, so a single-vault route and its /v/<ns>/ twin behave identically."""
    local_hosts = LOCAL_HOSTS | {host.lower()} | {name.lower() for name in allowed_hosts}

    class Handler(BaseHTTPRequestHandler):
        server_version = "SourceHTTP/0.1"

        def _refused(self) -> bool:
            """Answer 403 to a request that a web page could have sent, and say so.

            The service has no authentication and listens on this machine only. A page in the
            operator's browser can still reach it: by pointing its own host name at 127.0.0.1
            (DNS rebinding) it becomes same-origin, reads /assets and /health and posts notes
            to /ingest, which can make an asset due and so make Source propose a scan. Such a
            request carries the page's host name, so every route refuses a Host that is not
            this machine's. A request without a Host header is not from a browser."""
            header = self.headers.get("Host")
            if header is None or host_name(header) in local_hosts:
                return False
            self.close_connection = True         # a body that was sent with it is not read
            self._error(HTTPStatus.FORBIDDEN, f"this service answers on this machine only; the Host header "
                        f"names another host (see {ALLOWED_HOSTS_ENV})")
            return True

        def _cross_origin(self) -> bool:
            """Answer 403 to a request a browser marks as coming from a page. Browsers label such
            requests; curl and other local clients do not."""
            fetch_site = self.headers.get("Sec-Fetch-Site", "").strip().lower()
            if self.headers.get("Origin") is None and fetch_site in {"", "none", "same-origin"}:
                return False
            self.close_connection = True
            self._error(HTTPStatus.FORBIDDEN, "cross-origin requests are not allowed")
            return True

        def setup(self):
            # Nothing else runs while this thread waits for a client: no other request and no
            # --watch check. So a connection gets less time to send its request line and
            # headers than a request that has started gets to send its body.
            self.timeout = min(IDLE_CONNECTION_TIMEOUT_SECONDS, REQUEST_TIMEOUT_SECONDS)
            super().setup()

        def parse_request(self):
            ok = super().parse_request()
            self.connection.settimeout(REQUEST_TIMEOUT_SECONDS)
            return ok

        def log_message(self, format, *args):
            return

        @property
        def state(self) -> ServiceState:
            return self.server.source_state

        @property
        def registry(self):
            return getattr(self.server, "registry", None)

        def _send_json(self, status: int, payload: dict):
            self._send_body(status, json.dumps(payload).encode())

        def _send_body(self, status: int, body: bytes):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status: int, message: str):
            self._send_json(status, {"error": message})

        def _json_media_type(self) -> str:
            return self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()

        def _read_body(self, *, missing_length_is_empty: bool = False) -> bytes:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None and missing_length_is_empty:
                return b""
            if raw_len is not None:
                try:
                    content_length = int(raw_len)
                except ValueError:
                    raise ValueError("invalid Content-Length")
                if content_length > MAX_BODY_BYTES:
                    remaining = content_length
                    while remaining > 0:
                        chunk = self.rfile.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                    raise OverflowError("request body too large")
                return self.rfile.read(max(content_length, 0))
            raw = self.rfile.read(MAX_BODY_BYTES + 1)
            if len(raw) > MAX_BODY_BYTES:
                raise OverflowError("request body too large")
            return raw

        def _read_json(self):
            raw = self._read_body()
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("malformed JSON") from exc
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _require_ready(self, state: ServiceState) -> bool:
            if state.ready:
                return True
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "index not ready")
            return False

        def _health_payload(self, state: ServiceState) -> dict:
            payload = state.status_payload()
            payload["assets"] = state.assets_summary()
            payload["scheduler"] = state.scheduler.health()
            return payload

        def _split_namespace(self, path: str):
            """"/v/<ns>/<tail>" -> ("<ns>", "/<tail>"). tail is "/" for "/v/<ns>"."""
            segments = path.split("/")          # ["", "v", ns, ...tail]
            name = segments[2] if len(segments) > 2 else ""
            tail = "/" + "/".join(segments[3:])
            return name, tail

        def do_GET(self):
            if self._refused():
                return
            parsed = urlparse(self.path)
            registry = self.registry
            if registry is None:
                if not self._get_route(self.state, parsed):
                    self._error(HTTPStatus.NOT_FOUND, "not found")
                return
            path = parsed.path
            if path == "/health":
                self._send_json(HTTPStatus.OK, registry.health())
                return
            if path in ("/v", "/v/"):
                self._send_json(HTTPStatus.OK, {"namespaces": registry.listing()})
                return
            if path.startswith("/v/"):
                name, tail = self._split_namespace(path)
                state = registry.get(name)
                if state is None:
                    self._error(HTTPStatus.NOT_FOUND, "no such namespace")
                    return
                if not self._get_route(state, parsed._replace(path=tail)):
                    self._error(HTTPStatus.NOT_FOUND, "not found")
                return
            if path in NAMESPACE_ROUTES or path.startswith("/assets/"):
                self._error(HTTPStatus.BAD_REQUEST, "multi-vault mode: use /v/<namespace>/… instead")
                return
            self._error(HTTPStatus.NOT_FOUND, "not found")

        def _get_route(self, state: ServiceState, parsed) -> bool:
            """A GET on one namespace's state. Shared by the single-vault routes and /v/<ns>/....
            Returns True when the route matched (and a response was sent)."""
            path = parsed.path
            if path == "/health":
                self._send_json(HTTPStatus.OK, self._health_payload(state))
                return True
            if path == "/assets" or path.startswith("/assets/"):
                # needs the vault and the state file, not the index: no _require_ready()
                self._handle_assets(state, path)
                return True
            if path == "/list":
                index = state.acquire_index()
                try:
                    if index is None:
                        self._error(HTTPStatus.SERVICE_UNAVAILABLE, "index not ready")
                        return True
                    payload = state.status_payload()
                    payload["notes"] = index.list_notes()
                finally:
                    state.release_index()
                self._send_json(HTTPStatus.OK, payload)
                return True
            if path == "/search":
                if not self._require_ready(state):
                    return True
                self._handle_search(state, parsed.query)
                return True
            return False

        def _handle_assets(self, state: ServiceState, path: str):
            slug = None if path == "/assets" else path[len("/assets/"):]
            # the slug is only ever compared with the assets that were loaded, never made a path
            if slug is not None and not A.valid_slug(slug):
                self._error(HTTPStatus.BAD_REQUEST, "invalid asset slug")
                return
            report = state.refresh_assets()
            if report is None:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "assessment failed")
                return
            if slug is None:
                payload = {"instance": state.instance, **A.listing(report)}
            else:
                entry = A.find_entry(report, slug)
                if entry is None:
                    self._error(HTTPStatus.NOT_FOUND, "no such asset")
                    return
                payload = {"instance": state.instance, "generated_at": report["generated_at"], **entry}
            try:
                body = json.dumps(payload, allow_nan=False).encode()
            except ValueError:
                # a number that JSON cannot hold (Infinity, NaN) must not go out as a 200
                state.assets.say("assets: assessment failed: the report holds a number that is not finite")
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "assessment failed")
                return
            self._send_body(HTTPStatus.OK, body)

        def _handle_search(self, state: ServiceState, query_string: str):
            params = parse_qs(query_string, keep_blank_values=True)
            query = (params.get("q", [""])[0] or "").strip()
            if not query:
                self._error(HTTPStatus.BAD_REQUEST, "q is required")
                return

            raw_k = params.get("k", [None])[0]
            if raw_k in (None, ""):
                k = 3
            else:
                try:
                    k = int(raw_k)
                except ValueError:
                    self._error(HTTPStatus.BAD_REQUEST, "k must be an integer")
                    return
                k = max(1, min(k, 20))

            mode = (params.get("mode", ["hybrid"])[0] or "hybrid").strip()
            if mode not in ALLOWED_MODES:
                self._error(HTTPStatus.BAD_REQUEST, "mode must be hybrid, vector, or keyword")
                return

            path_filter = params.get("path", [None])[0]
            tags = []
            for raw in params.get("tags", []):
                tags.extend(tag.strip() for tag in raw.split(",") if tag.strip())
            tags = tags or None

            # Hold a reader reference across the whole query: a concurrent rebuild may swap the
            # index, but the old one is kept open until this read finishes (deferred close), so a
            # search returns a coherent old-index or post-swap result, never a half-closed one.
            index = state.acquire_index()
            try:
                if index is None:
                    self._error(HTTPStatus.SERVICE_UNAVAILABLE, "index not ready")
                    return
                hits = index.search(query, k, mode, path_filter, rerank=True, tags=tags)
            finally:
                state.release_index()
            results = []
            for rank, hit in enumerate(hits, 1):
                item = {"rank": rank, **hit, "display": R.format_search_hit(hit, rank)}
                results.append(item)
            self._send_json(HTTPStatus.OK, {"results": results, "display": R.format_search_hits(results)})

        def do_POST(self):
            if self._refused():
                return
            parsed = urlparse(self.path)
            registry = self.registry
            try:
                if registry is None:
                    if not self._post_route(self.state, parsed):
                        self._error(HTTPStatus.NOT_FOUND, "not found")
                    return
                path = parsed.path
                if path in ("/v", "/v/"):
                    self._handle_create(registry)
                    return
                if path.startswith("/v/"):
                    name, tail = self._split_namespace(path)
                    state = registry.get(name)
                    if state is None:
                        self._error(HTTPStatus.NOT_FOUND, "no such namespace")
                        return
                    if not self._post_route(state, parsed._replace(path=tail)):
                        self._error(HTTPStatus.NOT_FOUND, "not found")
                    return
                if path in NAMESPACE_ROUTES:
                    self._error(HTTPStatus.BAD_REQUEST, "multi-vault mode: use /v/<namespace>/… instead")
                    return
                self._error(HTTPStatus.NOT_FOUND, "not found")
            except TimeoutError:
                # e.g. a Content-Length larger than the body that was sent
                self.close_connection = True
                try:
                    self._error(HTTPStatus.REQUEST_TIMEOUT, "timed out reading the request body")
                except OSError:
                    pass

        def _post_route(self, state: ServiceState, parsed) -> bool:
            """A POST on one namespace's state. Shared by the single-vault routes and /v/<ns>/....
            Returns True when the route matched (and a response was sent)."""
            path = parsed.path
            if path == "/ingest":
                self._handle_ingest(state)
                return True
            if path == "/reindex":
                self._handle_reindex(state)
                return True
            return False

        def _handle_create(self, registry):
            # Same cross-origin guard as /ingest and /reindex: creating a namespace is a write.
            if self._cross_origin():
                return
            try:
                payload = self._read_json()
            except OverflowError as exc:
                self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
                return
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            name = payload.get("name")
            if not A.valid_slug(name):
                self._error(HTTPStatus.BAD_REQUEST,
                            "name must be a slug: lowercase letters, digits, '.', '_', '-', "
                            "starting with a letter or digit, at most 80 characters")
                return
            if registry.create(name) == "exists":
                self._error(HTTPStatus.CONFLICT, "namespace already exists")
                return
            self._send_json(HTTPStatus.CREATED, {"created": True, **registry.entry(name)})

        def _rebuild(self, state: ServiceState, before=None):
            """Run `before` (writes), then rebuild + reload. Returns the build meta, or None
            after sending the error response. source_rag.build() raises SystemExit, which
            would otherwise stop the whole server."""
            try:
                if before is not None:
                    before()
                return state.rebuild_and_reload()
            except SystemExit as exc:
                if not state.vault.is_dir():
                    self._error(HTTPStatus.CONFLICT, "vault is not a directory")
                elif not state.has_indexable_files():
                    message = exc.code if isinstance(exc.code, str) and exc.code else "vault has no indexable files"
                    self._error(HTTPStatus.CONFLICT, message)
                else:
                    self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "rebuild failed")
            except Exception:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "rebuild failed")
            return None

        def _handle_ingest(self, state: ServiceState):
            # A page cannot post JSON across origins without a preflight, which is not answered
            # here; this is the same rule as /reindex, for a note can make Source propose a scan.
            if self._cross_origin():
                return
            if self._json_media_type() not in INGEST_MEDIA_TYPES:
                self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                            "Content-Type must be application/json or application/sarif+json")
                return
            try:
                payload = self._read_json()
            except OverflowError as exc:
                self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
                return
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, str(exc))
                return

            try:
                fmt, notes = parse_ingest_payload(payload)
                validated = validate_notes(notes, state.vault)
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, str(exc))
                return

            def write_notes():
                for note_path, note in validated:
                    write_note_file(note_path, render_markdown(note).encode("utf-8"))

            meta = self._rebuild(state, write_notes)
            if meta is None:
                return
            response = state.status_payload()
            response.update({"ingested": len(validated), "format": fmt, "meta": meta})
            self._send_json(HTTPStatus.OK, response)

        def _handle_reindex(self, state: ServiceState):
            # A body-less POST is a CORS "simple request", so any web page could fire it at
            # 127.0.0.1.
            if self._cross_origin():
                return
            try:
                self._read_body(missing_length_is_empty=True)
            except OverflowError as exc:
                self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
                return
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            meta = self._rebuild(state)
            if meta is None:
                return
            response = state.status_payload()
            response["meta"] = meta
            self._send_json(HTTPStatus.OK, response)

    class Server(HTTPServer):
        def service_actions(self):
            # serve_forever() calls this on the serving thread after every poll and request.
            watcher = self.source_state.watcher
            if watcher is not None:
                watcher.tick()
            # every SMITH_SCHEDULER_INTERVAL: re-assess, so that time alone can make an asset
            # due, and let the worker thread run a cycle. No network call is made here.
            self.source_state.scheduler.tick(self.source_state.refresh_assets)

    class MultiServer(ThreadingHTTPServer):
        # Multi mode: each request on its own thread, so a slow request or a rebuild in one
        # namespace does not block another. service_actions() still runs on the serve thread
        # between polls, ticking every namespace's watcher and auto-discovery.
        daemon_threads = True

        def service_actions(self):
            self.registry.tick()

    if registry is not None:
        server = MultiServer((host, port), Handler)
        server.source_state = None
        server.registry = registry
        return server

    server = Server((host, port), Handler)
    server.source_state = state
    server.registry = None
    return server


def parse_ingest_payload(payload: dict) -> tuple[str, list]:
    """Return (format, notes) for either accepted /ingest body shape."""
    if "runs" in payload:
        if "notes" in payload:
            raise ValueError("send either notes or a SARIF log (runs), not both")
        return "sarif", sarif_to_notes(payload)
    return "notes", payload.get("notes")    # validate_notes() checks that it is a list of notes


# ───────────────────────────── SARIF → notes ─────────────────────────────

def sarif_to_notes(log: dict) -> list[dict]:
    """Convert a SARIF 2.1.0 log into {"id", "title", "tags", "text"} notes, one per result.
    Raises ValueError for anything /ingest should answer with 400."""
    if not isinstance(log, dict):
        raise ValueError("SARIF log must be an object")
    if log.get("version") != SARIF_VERSION:
        raise ValueError(f"SARIF version must be {SARIF_VERSION}")
    runs = log.get("runs")
    if not isinstance(runs, list) or not runs:
        raise ValueError("runs must be a non-empty list")
    notes = []
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError("each run must be an object")
        driver = _dig(run, "tool", "driver")
        if not isinstance(driver, dict) or _text(driver.get("name")) is None:
            raise ValueError("each run needs tool.driver.name")
        results = run.get("results")
        if results is None:
            continue
        if not isinstance(results, list):
            raise ValueError("run results must be a list")
        if len(notes) + len(results) > MAX_NOTES:
            raise ValueError(f"too many results; max {MAX_NOTES}")
        notes.extend(_sarif_result_to_note(result, driver, run) for result in results)
    if not notes:
        raise ValueError("SARIF log has no results")
    return notes


def _sarif_result_to_note(result, driver: dict, run: dict) -> dict:
    if not isinstance(result, dict):
        raise ValueError("each result must be an object")
    message_text = _text(_dig(result, "message", "text"))
    message_markdown = _text(_dig(result, "message", "markdown"))
    if message_text is None and message_markdown is None:
        raise ValueError("each result needs message.text or message.markdown")
    message = message_markdown or message_text

    rule = _sarif_rule(result, driver)
    rule_id = _text(result.get("ruleId")) or _text(rule.get("id"))
    level = _text(result.get("level")) or "warning"
    props = result.get("properties") if isinstance(result.get("properties"), dict) else {}
    locations = [loc for loc in _list(result.get("locations")) if isinstance(loc, dict)]
    tool_slug = _slug(driver["name"], "tool")
    # the indexer never descends into SKIP_DIRS, so such a tool gets another folder name
    tool_dir = f"tool-{tool_slug}" if tool_slug in SKIP_DIR_NAMES else tool_slug

    note_id = props.get("noteId")
    if not isinstance(note_id, str):
        identity = _sarif_identity(result, rule_id, message_text or message_markdown, locations)
        digest = hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        note_id = f"sarif/{tool_dir}/{_slug(rule_id or '', 'result')}-{digest}"

    title = (_text(props.get("title"))
             or _text(_dig(rule, "shortDescription", "text"))
             or _text(rule.get("name"))
             or _first_line(message_text)
             or rule_id
             or _first_line(message_markdown)
             or "SARIF result")

    tags = _unique(_tag_slug(tag) for tag in _list(props.get("tags")) if isinstance(tag, str))
    if not tags:
        tags = _unique([_tag_slug(tool_slug), _tag_slug(level)])
    if "sarif" not in tags:
        tags.append("sarif")

    note = {
        "id": note_id,
        "title": _one_line(title)[:MAX_TITLE_CHARS].rstrip(),
        "tags": tags,
        "text": _sarif_body(driver, rule, rule_id, level, props, locations, message),
    }
    # Links for the asset assessment. properties.* are Source's own and checked like a note's
    # (a bad repo is a 400); the run's repository URI comes from any tool, so one that would
    # not survive as a frontmatter value is left out instead.
    repo = props.get("repo") if _text(props.get("repo")) is not None else None
    if repo is None:
        provenance = _list(run.get("versionControlProvenance"))
        uri = _dig(provenance[0], "repositoryUri") if provenance else None
        repo = uri if A.valid_repo_value(uri) else None
    if repo is not None:
        note["repo"] = repo
    if A.valid_slug(props.get("asset")):
        note["asset"] = props["asset"]
    return note


def _sarif_rule(result: dict, driver: dict) -> dict:
    rules = _list(driver.get("rules"))
    index = result.get("ruleIndex")
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(rules):
        if isinstance(rules[index], dict):
            return rules[index]
    rule_id = _text(result.get("ruleId"))
    if rule_id is not None:
        for rule in rules:
            if isinstance(rule, dict) and rule.get("id") == rule_id:
                return rule
    return {}


def _sarif_identity(result: dict, rule_id, message: str, locations: list[dict]) -> str:
    guid = _text(result.get("guid"))
    if guid is not None:
        return guid
    prints = {key: result[key] for key in ("partialFingerprints", "fingerprints")
              if isinstance(result.get(key), dict) and result[key]}
    if prints:
        return json.dumps(prints, sort_keys=True)
    uri, line = _sarif_physical(locations[0]) if locations else (None, None)
    return f"{rule_id or ''}\n{message}\n{uri or ''}:{'' if line is None else line}"


def _sarif_physical(location: dict) -> tuple[str | None, int | None]:
    uri = _text(_dig(location, "physicalLocation", "artifactLocation", "uri"))
    line = _dig(location, "physicalLocation", "region", "startLine")
    if not isinstance(line, int) or isinstance(line, bool):
        line = None
    return uri, line


def _sarif_body(driver: dict, rule: dict, rule_id, level: str, props: dict,
                locations: list[dict], message: str) -> str:
    version = _text(driver.get("version"))
    lines = [f"- Tool: {_one_line(driver['name'])}" + (f" {_one_line(version)}" if version else "")]
    if rule_id:
        lines.append(f"- Rule: {_one_line(rule_id)}")
    lines.append(f"- Level: {_one_line(level)}")
    if isinstance(props.get("severity"), str):
        lines.append(f"- Severity: {_one_line(props['severity'])}")
    if _text(props.get("cve")) is not None:
        lines.append(f"- CVE: {_one_line(props['cve'])}")
    snippets = []
    for location in locations:
        uri, line = _sarif_physical(location)
        if uri is not None:
            lines.append(f"- Location: {_one_line(uri)}" + ("" if line is None else f":{line}"))
        for logical in _list(location.get("logicalLocations")):
            fqn = _text(_dig(logical, "fullyQualifiedName"))
            if fqn is not None:
                lines.append(f"- Location: {_one_line(fqn)}")
        snippet = _text(_dig(location, "physicalLocation", "region", "snippet", "text"))
        if snippet is not None:
            snippets.append(snippet)

    lines.extend(["", message.strip()])
    if snippets:
        lines.extend(["", "## Snippet"])
        for snippet in snippets:
            fence = _fence_for(snippet)
            lines.extend(["", fence, snippet.strip("\n"), fence])
    rule_help = (_text(_dig(rule, "help", "markdown"))
                 or _text(_dig(rule, "help", "text"))
                 or _text(_dig(rule, "fullDescription", "text")))
    if rule_help is not None and rule_help.strip() != message.strip():
        lines.extend(["", "## Rule", "", rule_help.strip()])
    return "\n".join(lines)


def _fence_for(text: str) -> str:
    longest = run = 0
    for ch in text:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    return "`" * max(3, longest + 1)


def _dig(obj, *keys):
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _text(value) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _first_line(value: str | None) -> str | None:
    for line in (value or "").splitlines():
        if line.strip():
            return line.strip()
    return None


def _unique(items) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


def _slug(value: str, fallback: str) -> str:
    slug = "".join(ch if ch in SLUG_CHARS else "-" for ch in value.lower())
    slug = slug[:MAX_SLUG_CHARS].strip("-").lstrip(".-")
    return slug or fallback


def _tag_slug(value: str) -> str:
    return "".join(ch if ch in TAG_CHARS else "-" for ch in value.strip()).strip("-")


# ───────────────────────────── notes → files ─────────────────────────────

def validate_notes(notes, vault: Path) -> list[tuple[Path, dict]]:
    if not isinstance(notes, list):
        raise ValueError("notes must be a list")
    if not notes:
        raise ValueError("notes must not be empty")
    if len(notes) > MAX_NOTES:
        raise ValueError(f"too many notes; max {MAX_NOTES}")
    seen_ids = set()
    seen_paths = set()
    out = []
    for note in notes:
        if not isinstance(note, dict):
            raise ValueError("each note must be an object")
        note_id = note.get("id")
        title = note.get("title")
        text = note.get("text")
        tags = note.get("tags", [])
        if not isinstance(note_id, str) or not note_id:
            raise ValueError("note id must be a non-empty string")
        if note_id in seen_ids:
            raise ValueError("duplicate note ids")
        seen_ids.add(note_id)
        if not isinstance(title, str) or not title.strip():
            raise ValueError("note title must be a non-empty string")
        if not isinstance(text, str):
            raise ValueError("note text must be a string")
        if tags is None:
            tags = []
        if not isinstance(tags, list) or not all(isinstance(tag, str) and valid_tag(tag) for tag in tags):
            raise ValueError("note tags must be slug strings")
        note_path = note_path_for_id(vault, note_id)
        if note_path in seen_paths:
            raise ValueError("duplicate note targets")
        seen_paths.add(note_path)
        clean = {"id": note_id, "title": title.strip(), "text": text, "tags": tags}
        clean.update(note_links(note))
        try:
            # e.g. a lone surrogate from a "\ud800" JSON escape: refuse before any file is touched
            render_markdown(clean).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("note text must be valid UTF-8") from exc
        out.append((note_path, clean))
    return out


def note_links(note: dict) -> dict:
    """The optional repo / asset / change / lines / date of a note, checked for /ingest.
    Each is written on a frontmatter line of its own, so each has to be a value that can
    neither end that line early nor read back as something else. Raises ValueError (-> 400)."""
    out = {}
    repo = note.get("repo")
    if repo is not None:
        if not A.valid_repo_value(repo):
            raise ValueError("note repo must be a repository name or URL made of letters, digits and ._~:/@+-")
        out["repo"] = repo
    asset = note.get("asset")
    if asset is not None:
        if not A.valid_slug(asset):
            raise ValueError("note asset must be an asset slug")
        out["asset"] = asset
    change = note.get("change")
    if change is not None:
        if not isinstance(change, str) or change not in A.CHANGE_TYPES:
            raise ValueError(f"note change must be one of {', '.join(A.CHANGE_TYPES)}")
        if "repo" not in out:
            raise ValueError("note change needs a repo")
        out["change"] = change
    lines = note.get("lines")
    if lines is not None:
        if isinstance(lines, bool) or not isinstance(lines, int) or not 0 <= lines <= A.MAX_LINES:
            raise ValueError("note lines must be a whole number of 0 or more")
        out["lines"] = lines
    when = note.get("date")
    if when is not None:
        if not isinstance(when, str) or when != when.strip() or A.parse_when(when) is None:
            raise ValueError("note date must be an ISO date or datetime")
        out["date"] = when
    if ("lines" in out or "date" in out) and "change" not in out:
        raise ValueError("note lines and date need a change")
    return out


def valid_tag(tag: str) -> bool:
    return bool(tag) and all(ch in TAG_CHARS for ch in tag)


def note_path_for_id(vault: Path, note_id: str) -> Path:
    if "\\" in note_id or "\x00" in note_id:
        raise ValueError("invalid note id")
    if note_id.startswith("/") or len(note_id) > MAX_NOTE_ID_CHARS:
        raise ValueError("invalid note id")
    parts = note_id.split("/")
    if not parts:
        raise ValueError("invalid note id")
    for part in parts:
        if part in {"", ".", ".."} or part.startswith(".") or any(ch not in SEGMENT_CHARS for ch in part):
            raise ValueError("invalid note id")
        if len(part) > MAX_SEGMENT_CHARS:
            raise ValueError("invalid note id")
    # a note below a directory the indexer skips would be written but never indexed
    if any(part.lower() in SKIP_DIR_NAMES for part in parts[:-1]):
        raise ValueError("invalid note id")
    note_path = (vault.joinpath(*parts[:-1]) / f"{parts[-1]}.md").resolve()
    try:
        relative = note_path.relative_to(vault)
    except ValueError as exc:
        raise ValueError("invalid note id") from exc
    # asset definitions hold answers a person gave; a posted note must not replace one
    if relative.parts[0].lower() == A.ASSETS_DIR:
        raise ValueError("note ids under assets/ are reserved for asset definitions")
    return note_path


def write_note_file(note_path: Path, data: bytes):
    """Write via a temp file + rename, so a failed write cannot truncate an existing note.
    The temp name starts with "." and has no indexable extension, so the indexer ignores it."""
    note_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = note_path.parent / f".ingest-{os.getpid()}.tmp"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o666)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, note_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def render_markdown(note: dict) -> str:
    front = [f"tags: [{', '.join(note['tags'])}]"] if note["tags"] else []
    front.extend(f"{key}: {note[key]}" for key in LINK_FIELDS if note.get(key) is not None)
    lines = ["---", *front, "---"] if front else []
    lines.extend([f"# {note['title']}", "", note["text"]])
    return "\n".join(lines).rstrip() + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--vault", default=os.environ.get(R.VAULT_ENV, str(R.DEFAULT_VAULT)))
    ap.add_argument("--db", default=os.environ.get(R.DB_ENV, str(R.DEFAULT_DB)))
    ap.add_argument("--port", type=int, default=7801)
    ap.add_argument("--model", default=R.DEFAULT_MODEL)
    ap.add_argument("--reranker", default=R.DEFAULT_RERANKER)
    ap.add_argument("--ext", default=",".join(sorted(R.DEFAULT_EXTS)))
    ap.add_argument("--watch", action="store_true",
                    help="index files added, edited or deleted in the vault while serving")
    ap.add_argument("--interval", type=float, default=DEFAULT_WATCH_INTERVAL,
                    help=f"--watch poll interval in seconds (at least {MIN_WATCH_INTERVAL})")
    ap.add_argument("--vaults-root", default=None,
                    help="multi-vault mode: serve every namespace (immediate subdirectory) under "
                         "this directory at /v/<namespace>/…; --vault/--db are ignored")
    ap.add_argument("--index-root", default=None,
                    help=f"where per-namespace indexes live (default <vaults-root>/{NAMESPACE_INDEX_DIR})")
    a = ap.parse_args(argv)

    exts = {e if e.startswith(".") else f".{e}" for e in a.ext.lower().split(",") if e}

    if a.vaults_root is not None:
        # Multi mode. Each namespace is watched (so a new subdirectory is auto-discovered and a
        # changed one is rebuilt), so --interval governs the discovery/watch cadence here too.
        if not (math.isfinite(a.interval) and a.interval >= MIN_WATCH_INTERVAL):
            ap.error(f"--interval must be a number of seconds, at least {MIN_WATCH_INTERVAL}")
        registry = Registry(
            vaults_root=Path(a.vaults_root),
            index_root=Path(a.index_root) if a.index_root is not None else None,
            discover_interval=a.interval,
            state_kwargs=dict(instance=R.INSTANCE, model=a.model, reranker=a.reranker,
                              exts=exts, watch_interval=a.interval),
        )
        server = make_server(port=a.port, allowed_hosts=extra_hosts(os.environ), registry=registry)
        print(f"serving {R.INSTANCE} (multi-vault) on http://{HOST}:{server.server_port}")
        print(f"hosting {len(registry.names())} namespaces under {registry.vaults_root} "
              f"(indexes in {registry.index_root})")
        try:
            server.serve_forever(poll_interval=min(0.5, a.interval))
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            registry.close()
        return

    if a.watch and not (math.isfinite(a.interval) and a.interval >= MIN_WATCH_INTERVAL):
        ap.error(f"--interval must be a number of seconds, at least {MIN_WATCH_INTERVAL}")

    state = ServiceState(
        vault=Path(a.vault),
        db_path=Path(a.db),
        instance=R.INSTANCE,
        model=a.model,
        reranker=a.reranker,
        exts=exts,
        watch=a.watch,
        watch_interval=a.interval,
        # from the environment only: a token on the command line would show in the process list
        scheduler=P.Config.from_env(os.environ),
    )
    server = make_server(state, port=a.port, allowed_hosts=extra_hosts(os.environ))
    print(f"serving {state.instance} on http://{HOST}:{server.server_port}")
    for line in state.scheduler.startup_lines():
        print(line, file=sys.stderr, flush=True)
    if a.watch:
        print(f"watching {state.vault} (every {a.interval}s)")
    try:
        # the watcher runs between polls, so the poll must not be longer than its interval
        server.serve_forever(poll_interval=min(0.5, a.interval) if a.watch else 0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        state.close()


if __name__ == "__main__":
    main()
