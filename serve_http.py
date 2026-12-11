#!/usr/bin/env python3
"""Local JSON HTTP service for one Source vault/index pair (FastAPI, served by uvicorn).

Endpoints:
  GET  /health
  GET  /list
  GET  /search?q=...&k=...&mode=...&path=...&tags=a,b&min_score=...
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
import asyncio
import contextlib
import hashlib
import json
import math
import os
import socket
import sys
import threading
import time
import traceback
import weakref
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from starlette.concurrency import run_in_threadpool
from uvicorn.protocols.http.h11_impl import H11Protocol

import assets as A
import proposals as P
import source_rag as R

HOST = "127.0.0.1"
SERVER_HEADER = f"SourceHTTP/0.1 Python/{sys.version.split()[0]}"   # as http.server sent it
LISTEN_BACKLOG = 128
MULTI_REQUEST_THREADS = 64    # multi mode: requests in progress at once; more wait their turn
MULTI_LIGHT_THREADS = 4       # ... plus these, for the answers that take no namespace's time
NAMESPACE_WAITING_THREADS = 4  # ... of which one namespace's build lock may hold up this many
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})    # the Host names a request may carry
ALLOWED_HOSTS_ENV = "SOURCE_ALLOWED_HOSTS"                      # more of them, comma separated
MAX_BODY_BYTES = 1_000_000
MAX_NOTES = 100
MAX_TITLE_CHARS = 160
MAX_SLUG_CHARS = 80
MAX_SEGMENT_CHARS = 200       # one path segment of a note id (the file name gains ".md")
MAX_NOTE_ID_CHARS = 512
REQUEST_TIMEOUT_SECONDS = 10  # a client that stalls in its request body is answered 408
IDLE_CONNECTION_TIMEOUT_SECONDS = 2  # ... and one that has not even sent its headers is dropped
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
        # Concurrency (multi-vault mode serves requests on several worker threads; single mode
        # runs requests and ticks on one, which leaves both locks uncontended). `_build_lock`
        # serialises this namespace's two rebuild sources — a watcher tick on the tick thread and
        # an /ingest|/reindex on a request thread — plus every refresh_assets, restoring the
        # single-writer invariant per index; it is re-entrant because rebuild_and_reload calls
        # refresh_assets. `_index_lock` guards only the short index-reference swap and an in-flight
        # reader count: a search takes it just long enough to grab the current Index, so a long
        # rebuild never blocks a search, and a retired index is closed only once the last reader
        # still holding it is done (deferred close).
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
            # unregistering a namespace (Registry.discover() for a removed subdirectory, on the tick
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

    Not a thread. The server calls tick() from service_actions(), in single mode on the one
    worker thread that also runs every request, in between requests. That is what keeps the
    index single-writer: a watcher rebuild cannot overlap an /ingest or /reindex rebuild, and
    the index swap cannot close an Index a /search is still reading, with no locks to get
    wrong. The cost is the one /ingest already has: requests wait while a rebuild runs.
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

    tick() runs on the server's one tick thread, from service_actions(): it ticks every
    namespace's watcher (so each rebuilds only when ITS files change) and, every `discover_interval`
    seconds, re-scans `vaults_root` to register a new subdirectory and unregister a removed one.
    Requests are served on other threads, so a slow rebuild here never blocks another namespace.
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
        """Called from the server's service_actions(), on its one tick thread: never twice at once."""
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


class Refusal(Exception):
    """An answer that ends the request: a status and the message of its {"error": ...} body."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = message


def json_response(status: int, payload: dict) -> Response:
    # json.dumps, not JSONResponse: ASCII-escaped, NaN allowed, exactly "application/json"
    return body_response(status, json.dumps(payload).encode())


def body_response(status: int, body: bytes) -> Response:
    return Response(content=body, status_code=int(status), media_type="application/json")


def error_response(status: int, message: str) -> Response:
    return json_response(status, {"error": message})


def split_namespace(path: str):
    """"/v/<ns>/<tail>" -> ("<ns>", "/<tail>"). tail is "/" for "/v/<ns>"."""
    segments = path.split("/")          # ["", "v", ns, ...tail]
    name = segments[2] if len(segments) > 2 else ""
    tail = "/" + "/".join(segments[3:])
    return name, tail


def check_same_origin(request: Request) -> None:
    """Refuse (403) a request a browser marks as coming from a page. Browsers label such
    requests; curl and other local clients do not. The body that came with it is not read."""
    fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    if _first_header(request.scope, b"origin") is None and fetch_site in {"", "none", "same-origin"}:
        return
    raise Refusal(HTTPStatus.FORBIDDEN, "cross-origin requests are not allowed")


def _first_header(scope, name: bytes):
    for key, value in scope["headers"]:
        if key == name:
            return value.decode("latin-1")
    return None


async def read_body(request: Request, *, missing_length_is_empty: bool = False) -> bytes:
    """The request body, read on the event loop with a limit on its size and on every wait."""
    raw_len = _first_header(request.scope, b"content-length")
    if raw_len is None and missing_length_is_empty:
        return b""
    declared = None
    if raw_len is not None:
        try:
            declared = int(raw_len)
        except ValueError:
            raise Refusal(HTTPStatus.BAD_REQUEST, "invalid Content-Length")
    too_large = declared is not None and declared > MAX_BODY_BYTES
    chunks, size = [], 0
    while True:
        try:
            message = await asyncio.wait_for(request.receive(), REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            raise Refusal(HTTPStatus.REQUEST_TIMEOUT, "timed out reading the request body")
        if message["type"] != "http.request":       # http.disconnect: what was sent is all there is
            break
        data = message.get("body", b"")
        size += len(data)
        if size > MAX_BODY_BYTES:
            too_large = True
        if too_large:
            chunks = []                             # drained, not kept
        else:
            chunks.append(data)
        if not message.get("more_body", False):
            break
    if too_large:
        raise Refusal(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body too large")
    return b"".join(chunks)


async def read_json(request: Request) -> dict:
    raw = await read_body(request)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Refusal(HTTPStatus.BAD_REQUEST, "malformed JSON") from exc
    except ValueError as exc:       # not a decode error: an integer of more digits than int() takes
        raise Refusal(HTTPStatus.BAD_REQUEST, str(exc)) from None
    if not isinstance(data, dict):
        raise Refusal(HTTPStatus.BAD_REQUEST, "JSON body must be an object")
    return data


def health_payload(state: ServiceState) -> dict:
    payload = state.status_payload()
    payload["assets"] = state.assets_summary()
    payload["scheduler"] = state.scheduler.health()
    return payload


def answer_health(state: ServiceState) -> Response:
    return json_response(HTTPStatus.OK, health_payload(state))


def answer_list(state: ServiceState) -> Response:
    index = state.acquire_index()
    try:
        if index is None:
            return error_response(HTTPStatus.SERVICE_UNAVAILABLE, "index not ready")
        payload = state.status_payload()
        payload["notes"] = index.list_notes()
    finally:
        state.release_index()
    return json_response(HTTPStatus.OK, payload)


def answer_assets(state: ServiceState, slug) -> Response:
    # needs the vault and the state file, not the index: no readiness check.
    # the slug is only ever compared with the assets that were loaded, never made a path
    if slug is not None and not A.valid_slug(slug):
        return error_response(HTTPStatus.BAD_REQUEST, "invalid asset slug")
    report = state.refresh_assets()
    if report is None:
        return error_response(HTTPStatus.INTERNAL_SERVER_ERROR, "assessment failed")
    if slug is None:
        payload = {"instance": state.instance, **A.listing(report)}
    else:
        entry = A.find_entry(report, slug)
        if entry is None:
            return error_response(HTTPStatus.NOT_FOUND, "no such asset")
        payload = {"instance": state.instance, "generated_at": report["generated_at"], **entry}
    try:
        body = json.dumps(payload, allow_nan=False).encode()
    except ValueError:
        # a number that JSON cannot hold (Infinity, NaN) must not go out as a 200
        state.assets.say("assets: assessment failed: the report holds a number that is not finite")
        return error_response(HTTPStatus.INTERNAL_SERVER_ERROR, "assessment failed")
    return body_response(HTTPStatus.OK, body)


def answer_search(state: ServiceState, query_string: str) -> Response:
    if not state.ready:
        return error_response(HTTPStatus.SERVICE_UNAVAILABLE, "index not ready")
    params = parse_qs(query_string, keep_blank_values=True)
    query = (params.get("q", [""])[0] or "").strip()
    if not query:
        return error_response(HTTPStatus.BAD_REQUEST, "q is required")
    raw_k = params.get("k", [None])[0]
    if raw_k in (None, ""):
        k = 3
    else:
        try:
            k = int(raw_k)
        except ValueError:
            return error_response(HTTPStatus.BAD_REQUEST, "k must be an integer")
        k = max(1, min(k, 20))
    mode = (params.get("mode", ["hybrid"])[0] or "hybrid").strip()
    if mode not in ALLOWED_MODES:
        return error_response(HTTPStatus.BAD_REQUEST, "mode must be hybrid, vector, or keyword")
    path_filter = params.get("path", [None])[0]
    tags = []
    for raw in params.get("tags", []):
        tags.extend(tag.strip() for tag in raw.split(",") if tag.strip())
    tags = tags or None
    extra = {}
    raw_floor = params.get("min_score", [None])[0]
    if raw_floor not in (None, ""):
        try:
            floor = float(raw_floor)
        except ValueError:
            floor = math.nan
        if not math.isfinite(floor):
            return error_response(HTTPStatus.BAD_REQUEST, "min_score must be a finite number")
        extra["min_score"] = floor
    # Hold a reader reference across the whole query: a concurrent rebuild may swap the
    # index, but the old one is kept open until this read finishes (deferred close), so a
    # search returns a coherent old-index or post-swap result, never a half-closed one.
    index = state.acquire_index()
    try:
        if index is None:
            return error_response(HTTPStatus.SERVICE_UNAVAILABLE, "index not ready")
        hits = index.search(query, k, mode, path_filter, rerank=True, tags=tags, **extra)
    finally:
        state.release_index()
    results = []
    for rank, hit in enumerate(hits, 1):
        results.append({"rank": rank, **hit, "display": R.format_search_hit(hit, rank)})
    return json_response(HTTPStatus.OK, {"results": results, "display": R.format_search_hits(results)})


def rebuild(state: ServiceState, before=None):
    """Run `before` (writes), then rebuild + reload. Returns the build meta, or raises the
    Refusal to answer with. source_rag.build() raises SystemExit, which must never leave this
    function: on a worker thread it would be taken for a crash, on the event loop it would
    stop the whole server."""
    try:
        if before is not None:
            before()
        return state.rebuild_and_reload()
    except SystemExit as exc:
        if not state.vault.is_dir():
            raise Refusal(HTTPStatus.CONFLICT, "vault is not a directory") from None
        if not state.has_indexable_files():
            message = exc.code if isinstance(exc.code, str) and exc.code else "vault has no indexable files"
            raise Refusal(HTTPStatus.CONFLICT, message) from None
        raise Refusal(HTTPStatus.INTERNAL_SERVER_ERROR, "rebuild failed") from None
    except Exception:
        raise Refusal(HTTPStatus.INTERNAL_SERVER_ERROR, "rebuild failed") from None


def answer_ingest(state: ServiceState, payload: dict) -> Response:
    try:
        fmt, notes = parse_ingest_payload(payload)
        validated = validate_notes(notes, state.vault)
    except ValueError as exc:
        return error_response(HTTPStatus.BAD_REQUEST, str(exc))

    def write_notes():
        for note_path, note in validated:
            write_note_file(note_path, render_markdown(note).encode("utf-8"))

    meta = rebuild(state, write_notes)
    response = state.status_payload()
    response.update({"ingested": len(validated), "format": fmt, "meta": meta})
    return json_response(HTTPStatus.OK, response)


def answer_reindex(state: ServiceState) -> Response:
    meta = rebuild(state)
    response = state.status_payload()
    response["meta"] = meta
    return json_response(HTTPStatus.OK, response)


def answer_create(registry: "Registry", payload: dict) -> Response:
    name = payload.get("name")
    if not A.valid_slug(name):
        return error_response(HTTPStatus.BAD_REQUEST,
                              "name must be a slug: lowercase letters, digits, '.', '_', '-', "
                              "starting with a letter or digit, at most 80 characters")
    if registry.create(name) == "exists":
        return error_response(HTTPStatus.CONFLICT, "namespace already exists")
    return json_response(HTTPStatus.CREATED, {"created": True, **registry.entry(name)})


def _contained(fn, *args):
    """Run fn on a worker thread. A SystemExit must not reach the event loop: it would stop it."""
    try:
        return fn(*args)
    except SystemExit as exc:
        raise RuntimeError(f"SystemExit({exc.code!r}) in a request handler") from None


class Background:
    """The threads behind the app: where the blocking work of a request runs, and the periodic
    service_actions() that used to run in HTTPServer.serve_forever().

    Single mode: ONE worker thread runs every request body and every tick, in arrival order, so
    requests wait while a rebuild runs and nothing overlaps (as with the one-thread HTTPServer).
    Multi mode: requests run on a pool; registry.tick() runs on one thread of its own. Two
    things keep one namespace from taking the whole pool while its build lock is held (a GET
    /v/<ns>/assets waits for a rebuild, and any web page can send those): the answers that
    need no namespace's time (root /health, GET /v, the namespace lookup) have a few threads
    of their own, and no more than NAMESPACE_WAITING_THREADS requests of one namespace wait
    for its build lock on a thread; the rest wait on the event loop, which costs no thread."""

    def __init__(self, state, registry):
        self.state = state
        self.registry = registry
        self.poll_interval = 0.5
        self._requests = None
        self._ticks = None
        self._light = None
        self._slots = weakref.WeakKeyDictionary()   # ServiceState -> asyncio.Semaphore
        self._task = None
        self._kick = None
        self._stopping = False
        self.failure = None         # what a tick raised
        self.on_failure = None      # set by SourceServer: stop serving

    def service_actions(self):
        if self.registry is not None:
            self.registry.tick()
            return
        watcher = self.state.watcher
        if watcher is not None:
            watcher.tick()
        self.state.scheduler.tick(self.state.refresh_assets)

    def _tick(self):
        try:
            self.service_actions()
        except BaseException as exc:    # as with http.server: a tick that raises ends serve_forever()
            self._stopping = True
            self.failure = exc
            if self.on_failure is not None:
                self.on_failure()
            else:
                traceback.print_exc()

    async def start(self):
        self._stopping = False
        self.failure = None
        self._kick = asyncio.Event()
        if self.registry is None:
            self._requests = self._ticks = ThreadPoolExecutor(1, thread_name_prefix="source-http")
        else:
            self._requests = ThreadPoolExecutor(MULTI_REQUEST_THREADS, thread_name_prefix="source-http")
            self._ticks = ThreadPoolExecutor(1, thread_name_prefix="source-http-tick")
            self._light = ThreadPoolExecutor(MULTI_LIGHT_THREADS, thread_name_prefix="source-http-light")
        self._slots = weakref.WeakKeyDictionary()   # semaphores belong to the loop that runs now
        self._task = asyncio.create_task(self._tick_forever())

    async def _tick_forever(self):
        loop = asyncio.get_running_loop()
        while not self._stopping:
            self._kick.clear()
            await loop.run_in_executor(self._ticks, self._tick)
            if self._stopping:
                break
            try:
                await asyncio.wait_for(self._kick.wait(), self.poll_interval)
            except asyncio.TimeoutError:
                pass

    async def stop(self):
        self._stopping = True
        if self._kick is not None:
            self._kick.set()
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self.close()

    def close(self):
        self._stopping = True
        for pool in {self._requests, self._ticks, self._light} - {None}:
            pool.shutdown(wait=True)
        self._requests = self._ticks = self._light = None

    async def run(self, fn, *args):
        return await self._run_on(self._requests, fn, *args)

    async def run_light(self, fn, *args):
        """For work that waits for no build lock. Multi mode: on threads of its own, so it is
        answered while every request thread is busy. Single mode: the one worker, as run()."""
        return await self._run_on(self._light or self._requests, fn, *args)

    async def run_waiting(self, request, fn, state, *args):
        """fn(state, *args), for work that waits for state's build lock. Multi mode: at most
        NAMESPACE_WAITING_THREADS such calls per namespace hold a thread at once."""
        if self.registry is None or self._requests is None:
            return await self.run(fn, state, *args)
        slot = self._slots.get(state)
        if slot is None:
            slot = self._slots[state] = asyncio.Semaphore(NAMESPACE_WAITING_THREADS)
        async with slot:
            # a read nobody waits for any more is not run; a write is, as it always was
            if request.method == "GET" and await request.is_disconnected():
                raise Refusal(HTTPStatus.SERVICE_UNAVAILABLE, "the client has gone")
            return await self.run(fn, state, *args)

    async def _run_on(self, pool, fn, *args):
        if pool is None:                    # app used without its lifespan
            return await run_in_threadpool(_contained, fn, *args)
        return await asyncio.get_running_loop().run_in_executor(pool, _contained, fn, *args)

    def request_done(self):
        if self._kick is not None:
            self._kick.set()                # stdlib ran service_actions() after every request


class Gate:
    """Outermost ASGI layer; what BaseHTTPRequestHandler did before any route ran: only GET and
    POST exist, the Host header must name this machine, and routing sees the raw request path."""

    def __init__(self, app, *, local_hosts, background):
        self.app = app
        self.local_hosts = local_hosts
        self.background = background

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)        # lifespan
            return
        try:
            response = self.refusal(scope)
            if response is not None:
                await response(scope, receive, send)
                return
            target = scope.get("raw_path", scope["path"].encode()).decode("latin-1")
            if scope["query_string"]:
                target += "?" + scope["query_string"].decode("latin-1")
            if target.startswith("//"):                 # http.server did this (gh-87389): without
                target = "/" + target.lstrip("/")       # it urlparse() reads "//x/..." as a host
            try:
                parsed = urlparse(target)               # what do_GET/do_POST routed on
            except ValueError:                          # "http://[/health": not a URL at all
                await error_response(HTTPStatus.BAD_REQUEST, "bad request")(scope, receive, send)
                return
            scope = dict(scope, path=parsed.path, query_string=parsed.query.encode("latin-1"))
            await self.app(scope, receive, send)
        finally:
            self.background.request_done()

    def refusal(self, scope):
        """The answer to a request that goes no further, or None.

        501 for anything but GET and POST: no OPTIONS, so no CORS preflight ever succeeds.

        403 for a request that a web page could have sent. The service has no authentication
        and listens on this machine only. A page in the operator's browser can still reach it:
        by pointing its own host name at 127.0.0.1 (DNS rebinding) it becomes same-origin,
        reads /assets and /health and posts notes to /ingest, which can make an asset due and
        so make Source propose a scan. Such a request carries the page's host name, so every
        route refuses a Host that is not this machine's. A request without a Host header is
        not from a browser."""
        method = scope["method"]
        if method not in ("GET", "POST"):
            if method == "HEAD":
                return Response(status_code=HTTPStatus.NOT_IMPLEMENTED, media_type="application/json")
            return error_response(HTTPStatus.NOT_IMPLEMENTED, f"Unsupported method ({method!r})")
        header = _first_header(scope, b"host")
        if header is None or host_name(header) in self.local_hosts:
            return None
        return error_response(HTTPStatus.FORBIDDEN, f"this service answers on this machine only; the Host header "
                              f"names another host (see {ALLOWED_HOSTS_ENV})")


def create_app(state: ServiceState | None = None, *, registry: "Registry | None" = None,
               host: str = HOST, allowed_hosts=()) -> FastAPI:
    """The FastAPI application for one ServiceState (single mode) or one Registry (multi mode)."""
    local_hosts = LOCAL_HOSTS | {host.lower()} | {name.lower() for name in allowed_hosts}
    background = Background(state, registry)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        await background.start()
        try:
            yield
        finally:
            await background.stop()

    app = FastAPI(title="Source", docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False, lifespan=lifespan)
    app.state.background = background
    app.add_middleware(Gate, local_hosts=local_hosts, background=background)
    run, run_light, run_waiting = background.run, background.run_light, background.run_waiting

    def not_found(request, exc):
        return error_response(HTTPStatus.NOT_FOUND, "not found")

    app.add_exception_handler(404, not_found)
    app.add_exception_handler(405, not_found)       # a known path with the wrong method: as before
    app.add_exception_handler(Refusal, lambda request, exc: error_response(exc.status, exc.message))
    app.add_exception_handler(Exception, lambda request, exc: error_response(
        HTTPStatus.INTERNAL_SERVER_ERROR, "internal error"))

    # ---- the routes of one vault; mounted at / (single) or /v/{namespace} (multi)
    if registry is None:
        async def vault() -> ServiceState:
            return state
    else:
        async def vault(namespace: str) -> ServiceState:
            found = await background.run_light(registry.get, namespace)   # Registry._lock: not on the loop
            if found is None:
                raise Refusal(HTTPStatus.NOT_FOUND, "no such namespace")
            return found

    routes = APIRouter()

    @routes.get("/health")
    async def health(state: ServiceState = Depends(vault)):
        return await run(answer_health, state)

    @routes.get("/list")
    async def list_notes(state: ServiceState = Depends(vault)):
        return await run(answer_list, state)

    @routes.get("/search")
    async def search(request: Request, state: ServiceState = Depends(vault)):
        return await run(answer_search, state, request.scope["query_string"].decode("latin-1"))

    @routes.get("/assets")
    async def assets(request: Request, state: ServiceState = Depends(vault)):
        return await run_waiting(request, answer_assets, state, None)

    @routes.get("/assets/{slug:path}")
    async def asset(request: Request, slug: str, state: ServiceState = Depends(vault)):
        return await run_waiting(request, answer_assets, state, slug)

    @routes.post("/ingest")
    async def ingest(request: Request, state: ServiceState = Depends(vault)):
        # A page cannot post JSON across origins without a preflight, which is not answered
        # here; this is the same rule as /reindex, for a note can make Source propose a scan.
        check_same_origin(request)
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type not in INGEST_MEDIA_TYPES:
            raise Refusal(HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                          "Content-Type must be application/json or application/sarif+json")
        payload = await read_json(request)
        return await run_waiting(request, answer_ingest, state, payload)

    @routes.post("/reindex")
    async def reindex(request: Request, state: ServiceState = Depends(vault)):
        # A body-less POST is a CORS "simple request", so any web page could fire it at
        # 127.0.0.1.
        check_same_origin(request)
        await read_body(request, missing_length_is_empty=True)
        return await run_waiting(request, answer_reindex, state)

    if registry is None:
        app.include_router(routes)
        return app

    # ---- multi mode
    @app.get("/health")
    async def registry_health():
        return await run_light(lambda: json_response(HTTPStatus.OK, registry.health()))

    @app.get("/v")
    @app.get("/v/")
    async def namespaces():
        return await run_light(lambda: json_response(HTTPStatus.OK, {"namespaces": registry.listing()}))

    @app.post("/v")
    @app.post("/v/")
    async def create_namespace(request: Request):
        # Same cross-origin guard as /ingest and /reindex: creating a namespace is a write.
        check_same_origin(request)
        payload = await read_json(request)
        return await run(answer_create, registry, payload)

    app.include_router(routes, prefix="/v/{namespace}")

    @app.api_route("/v/{rest:path}", methods=["GET", "POST"])
    async def unknown_in_namespace(request: Request):
        name, _tail = split_namespace(request.scope["path"])
        if await run_light(registry.get, name) is None:
            raise Refusal(HTTPStatus.NOT_FOUND, "no such namespace")
        raise Refusal(HTTPStatus.NOT_FOUND, "not found")

    async def use_a_namespace():
        raise Refusal(HTTPStatus.BAD_REQUEST, "multi-vault mode: use /v/<namespace>/… instead")

    for route in sorted(NAMESPACE_ROUTES):
        app.add_api_route(route, use_a_namespace, methods=["GET", "POST"])
    app.add_api_route("/assets/{rest:path}", use_a_namespace, methods=["GET"])
    return app


class SourceProtocol(H11Protocol):
    """uvicorn's HTTP/1.1 protocol plus what the socket timeouts of http.server gave:
    a connection that is silent before its request is complete is closed, a client that
    half-closes still gets its answer, a request h11 refuses is answered in JSON, and a client
    that does not read its answer is dropped."""

    _idle = None

    def _arm_idle(self):
        if self._idle is not None:
            self._idle.cancel()
        delay = min(IDLE_CONNECTION_TIMEOUT_SECONDS, REQUEST_TIMEOUT_SECONDS)   # read now: tests patch them
        self._idle = self.loop.call_later(delay, self._idle_expired)

    def _disarm_idle(self):
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None

    def _idle_expired(self):
        self._idle = None
        if self.cycle is None and not self.transport.is_closing():
            self.transport.close()                      # silently, as the socket timeout did

    def connection_made(self, transport):
        super().connection_made(transport)
        self._arm_idle()

    def data_received(self, data):
        super().data_received(data)
        if self.cycle is None and not self.transport.is_closing():
            self._arm_idle()                            # per read, not a total deadline
        else:
            self._disarm_idle()

    def connection_lost(self, exc):
        self._disarm_idle()
        super().connection_lost(exc)

    def eof_received(self):
        cycle = self.cycle
        if cycle is None or cycle.response_complete:
            return False                                # nothing in flight: close
        if cycle.more_body:                             # a short body is all there is (rfile.read())
            cycle.more_body = False
            cycle.message_event.set()
        return True                                     # keep the write side open for the answer

    def send_400_response(self, msg):
        reason = str(sys.exception() or "")
        text = "invalid Content-Length" if "content-length" in reason.lower() else "bad request"
        body = json.dumps({"error": text}).encode()
        head = (f"HTTP/1.1 400 Bad Request\r\nServer: {SERVER_HEADER}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode("latin-1")
        self.transport.write(head + body)
        self.transport.close()

    def shutdown(self):
        super().shutdown()                              # finishes a request in flight
        cycle = self.cycle
        if (cycle is not None and not cycle.response_complete and cycle.more_body
                and not self.transport.is_closing()):
            # a request still being sent is not work in flight: a client that trickles its body
            # would otherwise hold up SIGTERM, Ctrl-C and shutdown() for as long as it likes
            self.transport.close()

    def on_response_complete(self):
        super().on_response_complete()
        if self.transport.is_closing():                 # http.server bounded its writes the same way
            self.loop.call_later(REQUEST_TIMEOUT_SECONDS, self.transport.abort)


class SourceServer:
    """What make_server() returns: the part of http.server.HTTPServer that callers use
    (server_port, serve_forever, shutdown, server_close, service_actions), over uvicorn."""

    def __init__(self, state, registry, *, host, port, allowed_hosts):
        self.source_state = state
        self.registry = registry
        self.app = create_app(state, registry=registry, host=host, allowed_hosts=allowed_hosts)
        self._background = self.app.state.background
        self._lock = threading.Lock()
        self._uvicorn = None
        self._shutdown_request = False
        self._is_shut_down = threading.Event()
        # bound and listening from here on, as HTTPServer was: port 0 is resolved now, and a
        # client that connects before serve_forever() runs waits in the backlog
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.socket.bind((host, port))
            self.socket.listen(LISTEN_BACKLOG)
        except BaseException:
            self.socket.close()
            raise
        self.server_address = self.socket.getsockname()
        self.server_port = self.server_address[1]

    def service_actions(self):
        self._background.service_actions()

    def fileno(self):
        return self.socket.fileno()

    def serve_forever(self, poll_interval=0.5):
        config = uvicorn.Config(
            self.app, http=SourceProtocol, ws="none", loop="asyncio", lifespan="on",
            log_config=None, log_level="error", access_log=False, server_header=False, proxy_headers=False,
            headers=[("Server", SERVER_HEADER), ("Connection", "close")],
            backlog=LISTEN_BACKLOG, timeout_graceful_shutdown=None,
        )
        self._background.poll_interval = poll_interval
        with self._lock:
            self._is_shut_down.clear()
            server = self._uvicorn = uvicorn.Server(config)
            server.should_exit = self._shutdown_request
        self._background.on_failure = lambda: setattr(server, "should_exit", True)
        try:
            # uvicorn closes the sockets it is given, so it gets a duplicate; ours stays open
            # until server_close(). The duplicate is closed here as well: an older uvicorn
            # (0.31) leaves it open, and listening, when the stop request beats its startup.
            listener = self.socket.dup()
            try:
                server.run(sockets=[listener])
            finally:
                listener.close()
            failure, self._background.failure = self._background.failure, None
            if failure is not None:
                raise failure
        finally:
            self._background.close()
            with self._lock:
                self._uvicorn = None
                self._shutdown_request = False
            self._is_shut_down.set()

    def shutdown(self):
        """Stop serve_forever() and wait until it has returned. Call it from another thread."""
        with self._lock:
            self._shutdown_request = True
            if self._uvicorn is not None:
                self._uvicorn.should_exit = True
        self._is_shut_down.wait()

    def server_close(self):
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.server_close()


def make_server(state: ServiceState | None = None, *, host: str = HOST, port: int = 8000,
                allowed_hosts=(), registry: "Registry | None" = None) -> SourceServer:
    """The service, bound and listening on (host, port) but not yet serving.

    Single mode (registry is None): one ServiceState; one worker thread runs every request and
    every watcher/scheduler tick, one at a time. Multi mode (registry given): /v/<ns>/... routes
    to per-namespace states on a pool of worker threads, and registry.tick() runs on a thread
    of its own; the same routes serve both, so a single-vault route and its /v/<ns>/ twin
    behave identically."""
    return SourceServer(None if registry is not None else state, registry,
                        host=host, port=port, allowed_hosts=allowed_hosts)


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
        # the watcher runs once per poll, so the poll must not be longer than its interval
        server.serve_forever(poll_interval=min(0.5, a.interval) if a.watch else 0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        state.close()


if __name__ == "__main__":
    main()
