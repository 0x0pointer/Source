"""Multi-vault ("namespace") mode: serve_http.Registry + the /v/<ns>/… routes.

One running instance hosts many isolated namespaces, each with its own ServiceState (own vault,
embedding index, change log and assets). These tests inject a fake embedder and a fake builder, so
no real model is loaded, and cover: isolation, per-namespace rebuild, create (POST /v and
auto-discovery), slug/traversal rejection, the Origin guard, cross-thread concurrency, backward
compatibility of single mode, and health.
"""
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest

import source_rag as R


class FakeEmbedder:
    model_name = "fake"
    dim = 16

    def _vec(self, text: str) -> np.ndarray:
        seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")
        v = np.random.default_rng(seed).standard_normal(self.dim).astype(np.float32)
        return v / (np.linalg.norm(v) or 1.0)

    def passages(self, texts):
        return (np.vstack([self._vec(t) for t in texts]) if texts
                else np.zeros((0, self.dim), dtype=np.float32))

    def query(self, text):
        return self._vec(text)


@pytest.fixture
def serve_http_module():
    import serve_http

    return serve_http


def _build_index_fn(fake):
    def build_index(vault, db, model, exts, cache_dir, *, log, reranker, full=False):
        return R.build(vault, db, model, exts, cache_dir,
                       log=log, reranker="none", full=full, embedder=fake)
    return build_index


def make_registry(serve_http_module, vaults_root, index_root=None, *, fake=None, builder=None,
                  discover_interval=0.03, watch_interval=0.03):
    fake = fake or FakeEmbedder()
    return serve_http_module.Registry(
        vaults_root=vaults_root,
        index_root=index_root,
        discover_interval=discover_interval,
        state_kwargs=dict(
            instance="multi",
            reranker="none",
            exts={".md"},
            builder=builder or _build_index_fn(fake),
            index_factory=lambda path: R.Index(path, embedder=fake),
            watch_interval=watch_interval,
        ),
    )


@contextmanager
def running_registry(serve_http_module, registry):
    server = serve_http_module.make_server(registry=registry, port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        registry.close()


def request_json(url, *, method="GET", payload=None, headers=None, expect_status=200):
    data = None if payload is None else json.dumps(payload).encode()
    hdrs = dict(headers or {})
    if payload is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = resp.read()
            assert resp.status == expect_status, body.decode()
            return resp.status, json.loads(body.decode())
    except urllib.error.HTTPError as exc:
        with exc:
            body = exc.read()
        assert exc.code == expect_status, body.decode()
        return exc.code, json.loads(body.decode())


# chunk_file drops a section shorter than 20 chars, so every body is padded past that.
BODY_PAD = " appears in the note body so the search index keeps this chunk."


def note_payload(note_id, title, text):
    return {"notes": [{"id": note_id, "title": title, "text": text + BODY_PAD}]}


def ingest(base_url, ns, note_id, title, text):
    return request_json(f"{base_url}/v/{ns}/ingest", method="POST",
                        payload=note_payload(note_id, title, text))


def search_paths(base_url, ns, query, mode="hybrid"):
    _, body = request_json(f"{base_url}/v/{ns}/search?q={query}&mode={mode}")
    return {hit["path"] for hit in body["results"]}


def list_paths(base_url, ns):
    _, body = request_json(f"{base_url}/v/{ns}/list")
    return {note["path"] for note in body["notes"]}


def wait_until(fn, timeout=6.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    return fn()


def mkns(vaults_root, *names):
    for name in names:
        (vaults_root / name).mkdir(parents=True, exist_ok=True)


# ───────────────────────────── isolation ─────────────────────────────

def test_namespaces_have_separate_indexes_and_isolated_search(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    mkns(vaults_root, "ns1", "ns2")
    registry = make_registry(serve_http_module, vaults_root)
    with running_registry(serve_http_module, registry) as base_url:
        ingest(base_url, "ns1", "a", "Alpha", "zzyalpha token in namespace one")
        ingest(base_url, "ns2", "b", "Beta", "zzybeta token in namespace two")

        # Each index holds only its own note (vector search always returns a nearest neighbour,
        # so isolation is proved with /list and with keyword search, which matches exact terms).
        assert list_paths(base_url, "ns1") == {"a.md"}
        assert list_paths(base_url, "ns2") == {"b.md"}
        assert "a.md" in search_paths(base_url, "ns1", "zzyalpha")
        assert search_paths(base_url, "ns2", "zzyalpha", mode="keyword") == set()
        assert "b.md" in search_paths(base_url, "ns2", "zzybeta")
        assert search_paths(base_url, "ns1", "zzybeta", mode="keyword") == set()

    idx1 = vaults_root / ".index" / "ns1.sqlite"
    idx2 = vaults_root / ".index" / "ns2.sqlite"
    assert idx1.exists() and idx2.exists() and idx1 != idx2
    assert idx1.read_bytes() != idx2.read_bytes()


def test_custom_index_root_keeps_indexes_outside_the_vaults_root(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    index_root = tmp_path / "idx"
    mkns(vaults_root, "ns1")
    registry = make_registry(serve_http_module, vaults_root, index_root=index_root)
    with running_registry(serve_http_module, registry) as base_url:
        ingest(base_url, "ns1", "a", "Alpha", "zzyalpha token")
        assert "a.md" in search_paths(base_url, "ns1", "zzyalpha")
    assert (index_root / "ns1.sqlite").exists()
    assert not (vaults_root / ".index").exists()           # indexes live outside the vaults root


# ───────────────────────────── per-namespace rebuild ─────────────────────────────

def test_writing_one_namespace_leaves_another_untouched(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    mkns(vaults_root, "ns1", "ns2")
    registry = make_registry(serve_http_module, vaults_root, watch_interval=0.03)
    with running_registry(serve_http_module, registry) as base_url:
        # A file dropped into ns1 is rebuilt by ns1's own watcher; ns2 never rebuilds.
        (vaults_root / "ns1" / "note.md").write_text("# Note\n\nzzygamma token in ns1\n")

        def ns1_ready():
            _, body = request_json(f"{base_url}/v")
            entry = next(e for e in body["namespaces"] if e["name"] == "ns1")
            return entry if entry["ready"] and entry["rebuilt_at"] else None

        assert wait_until(ns1_ready) is not None

        _, body = request_json(f"{base_url}/v")
        ns2 = next(e for e in body["namespaces"] if e["name"] == "ns2")
        assert ns2["ready"] is False
        assert ns2["chunks"] is None
        assert ns2["rebuilt_at"] is None
        assert "note.md" in search_paths(base_url, "ns1", "zzygamma")


# ───────────────────────────── create ─────────────────────────────

def test_create_via_post_then_ingest_and_search(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    registry = make_registry(serve_http_module, vaults_root)
    with running_registry(serve_http_module, registry) as base_url:
        status, body = request_json(f"{base_url}/v", method="POST",
                                    payload={"name": "alpha"}, expect_status=201)
        assert body["name"] == "alpha"
        assert (vaults_root / "alpha").is_dir()

        # 409 on re-create
        request_json(f"{base_url}/v", method="POST", payload={"name": "alpha"}, expect_status=409)

        ingest(base_url, "alpha", "n", "N", "zzydelta token")
        assert "n.md" in search_paths(base_url, "alpha", "zzydelta")


def test_auto_discovery_registers_and_unregisters(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    registry = make_registry(serve_http_module, vaults_root, discover_interval=0.03)
    with running_registry(serve_http_module, registry) as base_url:
        # A brand-new subdirectory with a note is picked up by the watch loop.
        (vaults_root / "beta").mkdir(parents=True)
        (vaults_root / "beta" / "note.md").write_text("# Note\n\nzzyepsilon token in a note long enough to index\n")

        def beta_searchable():
            try:
                return "note.md" in search_paths(base_url, "beta", "zzyepsilon")
            except AssertionError:
                return False

        assert wait_until(beta_searchable) is True

        # Removing the subdirectory unregisters the namespace.
        import shutil
        shutil.rmtree(vaults_root / "beta")

        def beta_gone():
            _, body = request_json(f"{base_url}/v")
            return all(e["name"] != "beta" for e in body["namespaces"])

        assert wait_until(beta_gone) is True
        request_json(f"{base_url}/v/beta/health", expect_status=404)


# ───────────────────────────── slug / traversal ─────────────────────────────

@pytest.mark.parametrize("name", [
    "..", "../evil", "a/b", "/abs", "a" * 81, ".hidden", "_private", "", "has space", "CAP", "x\x00y",
])
def test_create_rejects_bad_names(tmp_path, serve_http_module, name):
    vaults_root = tmp_path / "vaults"
    registry = make_registry(serve_http_module, vaults_root)
    before = {p.name for p in vaults_root.iterdir()}
    with running_registry(serve_http_module, registry) as base_url:
        request_json(f"{base_url}/v", method="POST", payload={"name": name}, expect_status=400)
    after = {p.name for p in vaults_root.iterdir()}
    assert after == before                                  # nothing created, in or out of root
    assert not (tmp_path / "evil").exists()
    assert not (tmp_path / "abs").exists()


def test_unknown_namespace_is_404(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    mkns(vaults_root, "ns1")
    registry = make_registry(serve_http_module, vaults_root)
    with running_registry(serve_http_module, registry) as base_url:
        request_json(f"{base_url}/v/nope/search?q=x", expect_status=404)
        request_json(f"{base_url}/v/nope/ingest", method="POST",
                     payload=note_payload("n", "N", "t"), expect_status=404)
        request_json(f"{base_url}/v/../search?q=x", expect_status=404)


# ───────────────────────────── Origin guard ─────────────────────────────

def test_origin_guard_on_create_and_ingest(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    mkns(vaults_root, "ns1")
    registry = make_registry(serve_http_module, vaults_root)
    page = {"Sec-Fetch-Site": "cross-site", "Origin": "http://evil.example"}
    with running_registry(serve_http_module, registry) as base_url:
        request_json(f"{base_url}/v", method="POST", payload={"name": "nope"},
                     headers=page, expect_status=403)
        assert not (vaults_root / "nope").exists()
        request_json(f"{base_url}/v/ns1/ingest", method="POST",
                     payload=note_payload("n", "N", "t"), headers=page, expect_status=403)


# ───────────────────────────── concurrency ─────────────────────────────

def test_slow_rebuild_in_one_namespace_does_not_block_another(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    mkns(vaults_root, "ns1", "ns2")
    fake = FakeEmbedder()
    real_build = _build_index_fn(fake)
    slow = 1.0

    def slow_builder(vault, db, model, exts, cache_dir, *, log, reranker, full=False):
        if Path(vault).name == "ns1":
            time.sleep(slow)
        return real_build(vault, db, model, exts, cache_dir, log=log, reranker=reranker, full=full)

    # Watcher idle during the test, so only the explicit reindex rebuilds ns1.
    registry = make_registry(serve_http_module, vaults_root, fake=fake, builder=slow_builder,
                             watch_interval=1000.0, discover_interval=1000.0)
    with running_registry(serve_http_module, registry) as base_url:
        ingest(base_url, "ns1", "a", "Alpha", "zzyalpha token")       # sleeps once (setup)
        ingest(base_url, "ns2", "b", "Beta", "zzybeta token")

        errors = []

        def reindex_ns1():
            try:
                request_json(f"{base_url}/v/ns1/reindex", method="POST")
            except Exception as exc:                                  # noqa: BLE001
                errors.append(exc)

        rebuild = threading.Thread(target=reindex_ns1, daemon=True)
        rebuild.start()
        time.sleep(0.15)                                             # let ns1's rebuild enter its sleep

        # ns2 answers promptly even though ns1 is mid-rebuild.
        t0 = time.monotonic()
        assert "b.md" in search_paths(base_url, "ns2", "zzybeta")
        assert time.monotonic() - t0 < slow * 0.6

        # ns1's own search returns a coherent (pre-swap) result during the rebuild.
        assert "a.md" in search_paths(base_url, "ns1", "zzyalpha")

        # Hammer both namespaces concurrently: no cross-thread SQLite errors.
        results = []

        def hammer(ns, token, path):
            try:
                results.append(path in search_paths(base_url, ns, token))
            except Exception as exc:                                  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=hammer, args=args, daemon=True)
                   for args in [("ns2", "zzybeta", "b.md")] * 6 + [("ns1", "zzyalpha", "a.md")] * 6]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5)

        rebuild.join(timeout=5)
        assert errors == []
        assert results and all(results)
        assert "a.md" in search_paths(base_url, "ns1", "zzyalpha")    # post-swap still coherent


# ───────────────────────────── teardown vs. in-flight readers ─────────────────────────────

def test_close_defers_until_in_flight_reader_releases(tmp_path, serve_http_module):
    # ServiceState.close() (run by Registry.discover() when a namespace's directory is removed, and
    # by registry.close() at shutdown) must honour the reader refcount: a /v/<ns>/search that is
    # mid-query holds the Index via acquire_index(), and close() must not shut its sqlite connection.
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "g.md").write_text("# G\n\nzzyalpha token in a body long enough to index here\n")
    db = tmp_path / "idx.sqlite"
    fake = FakeEmbedder()
    R.build(vault, db, "fake", {".md"}, vault / "models", log=lambda *a: None,
            reranker="none", embedder=fake)
    state = serve_http_module.ServiceState(
        vault=vault, db_path=db, reranker="none",
        builder=_build_index_fn(fake), index_factory=lambda path: R.Index(path, embedder=fake))

    index = state.acquire_index()                    # stand in for an in-flight search
    try:
        state.close()                                # teardown while a reader still holds the index
        assert state.index is None
        # the retired index this reader holds is still open and usable, not closed under it
        hits = index.search("zzyalpha", 3, "keyword")
        assert any(hit["path"] == "g.md" for hit in hits)
    finally:
        state.release_index()                        # last reader out -> now the index is closed
    with pytest.raises(Exception):
        index.search("zzyalpha", 3, "keyword")


# ───────────────────────────── create race ─────────────────────────────

def test_create_maps_lost_mkdir_race_to_exists(tmp_path, serve_http_module, monkeypatch):
    # If the namespace directory appears between create()'s exists() check and its mkdir() (another
    # process, or an operator dropping the dir for auto-discovery), mkdir() raises FileExistsError.
    # create() must map that to "exists" (-> 409), not let it propagate (-> 500).
    vaults_root = tmp_path / "vaults"
    registry = make_registry(serve_http_module, vaults_root,
                             watch_interval=1000.0, discover_interval=1000.0)
    real_mkdir = Path.mkdir

    def racing_mkdir(self, *args, **kwargs):
        if self.name == "racy":
            real_mkdir(self, *args, **kwargs)        # the racing process wins the create
            raise FileExistsError(17, "File exists", str(self))
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)
    assert registry.create("racy") == "exists"
    registry.close()


# ───────────────────────────── backward compatibility ─────────────────────────────

def test_single_mode_has_no_v_routes_and_still_searches(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "guide.md").write_text("# Guide\n\nzzyomega token here in a body long enough to index\n")
    db = tmp_path / "idx.sqlite"
    fake = FakeEmbedder()
    R.build(vault, db, "fake", {".md"}, vault / "models", log=lambda *a: None,
            reranker="none", embedder=fake)
    state = serve_http_module.ServiceState(
        vault=vault, db_path=db, instance="single", reranker="none",
        builder=_build_index_fn(fake), index_factory=lambda path: R.Index(path, embedder=fake))
    server = serve_http_module.make_server(state, port=0)
    assert server.registry is None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        _, health = request_json(f"{base_url}/health")
        assert health["instance"] == "single" and health["ready"] is True
        assert "mode" not in health                                  # not the multi summary
        _, body = request_json(f"{base_url}/search?q=zzyomega")
        assert any(hit["path"] == "guide.md" for hit in body["results"])
        request_json(f"{base_url}/v", expect_status=404)
        request_json(f"{base_url}/v/ns/search?q=x", expect_status=404)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        state.close()


# ───────────────────────────── health & route guidance ─────────────────────────────

def test_root_health_summary_and_per_namespace_health(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    mkns(vaults_root, "ns1", "ns2")
    registry = make_registry(serve_http_module, vaults_root)
    with running_registry(serve_http_module, registry) as base_url:
        ingest(base_url, "ns1", "a", "Alpha", "zzyalpha token")

        _, root = request_json(f"{base_url}/health")
        assert root["mode"] == "multi"
        assert root["count"] == 2
        assert {e["name"] for e in root["namespaces"]} == {"ns1", "ns2"}

        _, ns_health = request_json(f"{base_url}/v/ns1/health")
        # same shape as the single-vault /health
        for key in ("ready", "instance", "vault", "db", "assets", "scheduler", "watch"):
            assert key in ns_health
        assert ns_health["ready"] is True
        assert ns_health["vault"].endswith("ns1")


def test_unprefixed_data_routes_are_400_in_multi_mode(tmp_path, serve_http_module):
    vaults_root = tmp_path / "vaults"
    mkns(vaults_root, "ns1")
    registry = make_registry(serve_http_module, vaults_root)
    with running_registry(serve_http_module, registry) as base_url:
        request_json(f"{base_url}/search?q=x", expect_status=400)
        request_json(f"{base_url}/assets", expect_status=400)
        request_json(f"{base_url}/list", expect_status=400)
        request_json(f"{base_url}/ingest", method="POST",
                     payload=note_payload("n", "N", "t"), expect_status=400)
        request_json(f"{base_url}/reindex", method="POST", expect_status=400)
        # /health and /v keep working
        request_json(f"{base_url}/health")
        request_json(f"{base_url}/v")
