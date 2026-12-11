# Multi-vault mode (namespaces)

One running Source instance can host many isolated vaults, called **namespaces**. Each namespace
has its own vault folder, its own embedding index, its own change log and its own asset assessment,
so concurrent scans bound to different namespaces never share an index or a rebuild loop.

Single-vault mode (`--vault`/`--db`) is unchanged: this is an additive, opt-in mode selected with
`--vaults-root`. When `--vaults-root` is absent, nothing on this page applies.

Contents: [model](#the-model) · [starting it](#starting-it) · [routes](#routes) ·
[creating namespaces](#creating-namespaces) · [isolation](#isolation-guarantee) ·
[concurrency](#concurrency-model) · [security](#security) · [agent-smith](#binding-a-namespace-in-agent-smith) ·
[limits](#what-is-not-isolated-or-supported)

## The model

A namespace is an **immediate subdirectory of the vaults-root** whose name is a valid slug: lowercase
letters, digits, `.`, `_`, `-`, starting with a letter or digit, at most 80 characters (the same rule
`assets.valid_slug` uses for asset slugs). Names starting with `.` or `_` are skipped, so the index
directory (`.index` by default) and any `_scratch` folder are ignored.

For a namespace `ns`:

| | path |
|---|---|
| vault | `<vaults-root>/<ns>/` |
| index | `<index-root>/<ns>.sqlite` |
| change-log / asset state | `<index-root>/<ns>.state.sqlite` |

`<index-root>` defaults to `<vaults-root>/.index`. Each namespace is served by its own
`ServiceState` — the same class single mode uses — built with `watch=True` and **no scheduler**
(scan proposals are off for namespaces, so no worker thread and no network call). Its index, change
log and asset assessment all come along unchanged.

## Starting it

```
serve_http.py --vaults-root DIR [--index-root DIR] [--port N] [--interval SECONDS]
```

`--vaults-root DIR` selects multi mode and serves every current subdirectory of `DIR` as a
namespace. `--index-root DIR` overrides where per-namespace indexes live (default
`<vaults-root>/.index`). `--interval` is the watch / auto-discovery cadence (at least 0.1s);
`--vault`, `--db` and `--watch` are ignored in multi mode.

In multi mode requests run on a pool of worker threads (up to 64 at once), so a slow request or a
rebuild in one namespace does not block requests to another. Root `/health` and `GET /v` have a few
threads of their own and answer even when all 64 are busy.

## Routes

Everything a single vault serves is available per namespace under `/v/<ns>/…`, using the *same*
handler code, so a `/v/<ns>/search` behaves exactly like a single-vault `/search`.

| route | does |
|---|---|
| `GET /health` | instance summary: `{mode: "multi", count, namespaces: [{name, files, chunks, ready, rebuilt_at}]}` |
| `GET /v` | list namespaces: `[{name, files, chunks, ready, rebuilt_at}]` |
| `POST /v` | create a namespace, body `{"name": "<slug>"}` → `201`; `409` if it exists, `400` for a bad name |
| `GET /v/<ns>/search` | search that namespace (`q`, `k`, `mode`, `path`, `tags`, `min_score` as in single mode) |
| `GET /v/<ns>/list` | that namespace's notes |
| `POST /v/<ns>/ingest` | ingest notes or a SARIF log into that namespace |
| `POST /v/<ns>/reindex` | rebuild that namespace from its vault folder |
| `GET /v/<ns>/assets`, `GET /v/<ns>/assets/<slug>` | that namespace's asset assessment |
| `GET /v/<ns>/health` | that namespace's health, identical in shape to single-vault `/health` |

An unknown `<ns>` is `404`. In multi mode the **unprefixed** data routes (`/search`, `/ingest`,
`/reindex`, `/assets`, `/list`) answer `400` with a pointer to use `/v/<ns>/…`; `/health` and `/v`
keep working.

## Creating namespaces

Two ways, both without restarting:

1. **`POST /v {"name": "<slug>"}`** — makes the directory, registers an (empty) `ServiceState`, and
   returns `201`. A freshly created namespace has no index yet (`ready: false`); it becomes
   searchable after its first `POST /v/<ns>/ingest` (or after a file is dropped into its folder and
   the watcher rebuilds it). This matches the indexer: `source_rag.build()` refuses a vault with no
   indexable files, so "create" cannot mean "build an empty index".
2. **Auto-discovery** — a new valid subdirectory appearing under the vaults-root is registered by
   the watch loop within one `--interval`; a removed subdirectory is unregistered (and its state
   closed). Discovery runs on the service's tick thread, apart from request handling.

Each namespace keeps its **own** per-vault watcher, so a tick rebuilds only the namespace whose
files changed — never the whole set.

## Isolation guarantee

Different namespaces are different `ServiceState` objects with different SQLite files. A note
ingested into `ns1` is searchable only in `ns1` and is absent from `ns1.sqlite`'s neighbours: the
indexes are separate files, the change logs are separate `*.state.sqlite` files, and the asset
assessments are independent. Writing one namespace changes only that namespace's `chunks` /
`rebuilt_at`; the others are untouched.

(Note: vector and hybrid search always return the nearest chunks *within a namespace*, so a query
with no good match still returns that namespace's closest notes — it never reaches another
namespace's index.)

## Concurrency model

Multi mode runs each request on a thread from a worker pool (at most 64 in progress; more wait their
turn). Two limits keep one namespace from using up that pool while it rebuilds:

- Root `/health`, `GET /v` and the lookup of a namespace's name run on 4 threads of their own.
- The requests that wait for a namespace's `build_lock` (`/assets`, `/assets/<slug>`, `/ingest`,
  `/reindex`) hold at most 4 pool threads per namespace. Further ones wait without a thread, and a
  waiting `GET` whose client has gone is dropped instead of run. These requests run one at a time
  under the lock anyway, so the limit costs no throughput.

So root `/health` always answers, and other namespaces answer unless 16 or more namespaces are
rebuilding with requests queued behind each. Isolation and safety come from per-namespace locking
plus an atomic index swap:

- **`build_lock`** (per namespace) is held for the whole write + build + index swap of
  `rebuild_and_reload`, and around `refresh_assets`. It serialises a namespace's two rebuild sources
  — the watcher tick (tick thread) and `POST /v/<ns>/ingest`/`reindex` (request thread) — restoring
  the single-writer-per-index invariant. Different namespaces hold different locks, so their
  rebuilds run in parallel.
- **Search is never blocked by a rebuild.** A search takes a short `index_lock` only long enough to
  grab the current `Index` reference and bump an in-flight reader count, then reads outside any lock.
  A rebuild builds the new index on a temp file, `os.replace`s it (the same atomic swap the index
  already used), opens a fresh read-only connection, and publishes it under `index_lock`. If a reader
  still holds the old index, it is *retired* and closed only once the last reader releases it
  (deferred close). So a `/v/<ns>/search` issued during that namespace's rebuild returns a coherent
  old-index (pre-swap) or post-swap result — never a half-closed or partial one.
- **SQLite across threads.** Each namespace has its own connections, so nothing is shared across
  namespaces. `sqlite3.threadsafety == 3` (serialized) and `Index` opens its read-only connection
  with `check_same_thread=False`, so concurrent searches on one namespace are safe and there are no
  "SQLite objects created in a thread" errors. The asset state file is opened per transaction with
  `BEGIN IMMEDIATE` and a busy timeout, so a second writer waits rather than corrupts.

**Single mode is serialised as before.** One worker thread runs every request and every watcher or
scheduler tick, one at a time. Both locks are uncontended there and the retired-index list is always
empty at swap time, so the old index still closes immediately.

## Security

Everything the single-vault routes enforce carries over per namespace:

- The `Host` guard (this machine only) applies to every route.
- The `Origin` / `Sec-Fetch-Site` guard that `/ingest` and `/reindex` use also applies to
  `POST /v` (create) and to `POST /v/<ns>/ingest` and `/v/<ns>/reindex`.
- `/v/<ns>/ingest` keeps the UTF-8 / id checks and keeps refusing note ids under `assets/`.
- A namespace name can never escape the vaults-root: the slug rule rejects absolute paths, `..`,
  `/` and bad characters; create makes a fresh directory inside the root; and discovery skips
  symlinks, so a namespace never resolves outside the vaults-root. `POST /v` with a bad name creates
  no file anywhere.
- Request sizes are bounded exactly as in single mode.

## Binding a namespace in agent-smith

A namespace is addressed by an ordinary registry URL that carries the path:

```
http://127.0.0.1:<port>/v/<ns>
```

**No agent-smith change is needed.** `core/sources.py` `_validate_source_url` preserves the path
(`path = parsed.path.rstrip('/')`; it returns `scheme://netloc+path`), and `core/source_client.py`
appends `/search` and `/ingest` with `f"{url.rstrip('/')}/search"`. So a registry URL
`http://127.0.0.1:<port>/v/<ns>` round-trips to `…/v/<ns>/search` and `…/v/<ns>/ingest` unchanged.

## What is NOT isolated or supported

This is a prototype. Known limits:

- **Scan proposals are off for namespaces.** They are a per-instance integration with a single
  scheduler worker; namespaces are built with `scheduler=None`, so `/v/<ns>/health` reports an
  inactive scheduler and no proposals are made. Only single mode proposes scans.
- **Asset calls wait behind a rebuild.** `refresh_assets` shares the namespace's `build_lock`
  (AssetService is not thread-safe), so a `GET /v/<ns>/assets` issued while that namespace is
  rebuilding waits for the rebuild to finish. Cross-namespace, it does not wait. At most 4 such
  waiting requests per namespace hold a worker thread (see the concurrency model).
- **Embedding / reranker model thread-safety** under concurrent same-namespace searches is not
  verified for the real fastembed models; cross-namespace isolation is the goal here, and the tests
  use injected fake embedders with no reranker.
- **No per-namespace resource limits** (memory, disk, index size) and no authentication between
  namespaces beyond the shared Host/Origin guards — any local caller may reach any namespace.
