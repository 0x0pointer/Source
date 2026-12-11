import os
import socket
import threading
import time
from contextlib import contextmanager

import pytest

import source_rag as R
from test_http_service import (
    FakeEmbedder,
    request_json,
    seed_index,
    serve_http_module,  # noqa: F401  (pytest fixture)
)


@contextmanager
def running_server(serve_http, state):
    """Like test_http_service.running_server, but the state stays open afterwards so a test
    can keep ticking the watcher and serve again."""
    server = serve_http.make_server(state, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Harness:
    """A watching ServiceState driven by a fake clock; tick() is called by the test."""

    def __init__(self, serve_http, vault, db, *, builder=None, interval=2.0, snapshot=None, watch=True):
        self.serve_http = serve_http
        self.vault = vault
        self.clock = FakeClock()
        self.interval = interval
        self.builds = 0
        self.fail_with = None
        self.lines = []
        fake = FakeEmbedder()

        def default_builder(selected_vault, selected_db, model, exts, cache_dir, *, log, reranker, full=False):
            self.builds += 1
            if self.fail_with is not None:
                raise self.fail_with
            return R.build(selected_vault, selected_db, model, exts, cache_dir,
                           log=log, reranker="none", full=full, embedder=fake)

        self.state = serve_http.ServiceState(
            vault=vault, db_path=db, builder=builder or default_builder,
            index_factory=lambda path: R.Index(path, embedder=fake), reranker="none", exts={".md"},
            watch=watch, watch_interval=interval, clock=self.clock, snapshot=snapshot,
            watch_log=self.lines.append,
        )

    @property
    def watcher(self):
        return self.state.watcher

    def tick_after_interval(self):
        self.clock.advance(self.interval)
        return self.watcher.tick()

    def settle(self):
        """Two checks one interval apart: enough to see a change and then see it stable."""
        return [self.tick_after_interval(), self.tick_after_interval()]

    def keyword_paths(self, query):
        with running_server(self.serve_http, self.state) as base_url:
            _, body = request_json(f"{base_url}/search?q={query}&mode=keyword")
        return [hit["path"] for hit in body["results"]]


@pytest.fixture
def vault(tmp_path):
    path = tmp_path / "vault"
    path.mkdir()
    (path / "guide.md").write_text("# Guide\n\nExisting indexed note about marmots.\n")
    return path


def touch_later(path, seconds=5):
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + int(seconds * 1e9)))


def test_new_file_is_picked_up_and_searchable(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    assert h.builds == 1 and h.state.ready    # startup build
    (vault / "brain").mkdir()
    (vault / "brain" / "scratch.md").write_text("no heading, just a loose thought about zebrafish\n")

    assert h.settle() == [False, True]
    assert h.builds == 2
    with running_server(serve_http_module, h.state) as base_url:
        _, hit = request_json(f"{base_url}/search?q=zebrafish&mode=keyword")
        assert hit["results"][0]["path"] == "brain/scratch.md"
        _, health = request_json(f"{base_url}/health")
        assert health["watch"] is True
        assert health["meta"]["files"] == 2
        assert time.strptime(health["watch_rebuilt_at"], "%Y-%m-%d %H:%M:%S")
        assert "watch_failed_at" not in health and "watch_error" not in health
    assert h.builds == 2    # the serve loop's own ticks found nothing to do


def test_edit_is_picked_up(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    (vault / "guide.md").write_text("# Guide\n\nRewritten note about wombats.\n")
    assert h.settle() == [False, True]
    assert h.keyword_paths("wombats") == ["guide.md"]
    assert h.keyword_paths("marmots") == []


def test_edit_that_keeps_the_size_is_detected_by_mtime(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    (vault / "guide.md").write_text("# Guide\n\nExisting indexed note about wombats.\n")
    touch_later(vault / "guide.md")
    assert h.settle() == [False, True]
    assert h.keyword_paths("wombats") == ["guide.md"]


def test_delete_removes_the_note(tmp_path, vault, serve_http_module):
    (vault / "gone.md").write_text("a note about quokkas that will be deleted\n")
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    assert h.keyword_paths("quokkas") == ["gone.md"]
    (vault / "gone.md").unlink()
    assert h.settle() == [False, True]
    assert h.keyword_paths("quokkas") == []
    assert h.state.index.list_notes() == [{"path": "guide.md", "chunks": 1}]


def test_no_rebuild_when_nothing_changed(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    index = h.state.index
    assert h.lines == ["watch: reindexed 1 files"]      # the startup build
    for _ in range(5):
        assert h.tick_after_interval() is False
    (vault / "ignored.txt").write_text("not an indexed extension here\n")
    (vault / ".hidden").mkdir()
    (vault / ".hidden" / "x.md").write_text("hidden folders are skipped\n")
    assert h.settle() == [False, False]
    assert h.builds == 1
    assert h.state.index is index


def test_does_not_check_more_often_than_the_interval(tmp_path, vault, serve_http_module):
    calls = []

    def snapshot():
        calls.append(1)
        return serve_http_module.vault_snapshot(vault.resolve(), {".md"})

    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite", snapshot=snapshot)
    before = len(calls)
    (vault / "new.md").write_text("a new note about narwhals\n")
    for _ in range(10):
        assert h.watcher.tick() is False        # clock has not moved
    h.clock.advance(h.interval - 0.01)
    assert h.watcher.tick() is False
    assert len(calls) == before
    h.clock.advance(0.01)
    assert h.watcher.tick() is False            # first sighting of the change
    assert len(calls) == before + 1
    assert h.watcher.tick() is False            # same instant: no second check
    assert len(calls) == before + 1


def test_debounce_waits_until_the_file_stops_changing(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    growing = vault / "growing.md"
    growing.write_text("first half about pelicans")
    assert h.tick_after_interval() is False     # change seen
    growing.write_text("first half about pelicans, second half about herons\n")
    assert h.tick_after_interval() is False     # changed again: keep waiting
    assert h.builds == 1
    assert h.tick_after_interval() is True      # stable for one interval
    assert h.builds == 2
    assert h.keyword_paths("herons") == ["growing.md"]
    assert h.settle() == [False, False]

    # a change that is undone before it settles never triggers a rebuild
    (vault / "blip.md").write_text("here and gone\n")
    assert h.tick_after_interval() is False
    (vault / "blip.md").unlink()
    assert h.settle() == [False, False]
    assert h.builds == 2


@pytest.mark.parametrize("failure", [RuntimeError("model\nexploded"), SystemExit("no files"), SystemExit(3)])
def test_rebuild_failure_keeps_old_index_and_waits_for_the_next_change(tmp_path, vault, serve_http_module, failure):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    index = h.state.index
    h.lines.clear()
    h.fail_with = failure
    (vault / "new.md").write_text("a new note about narwhals\n")

    assert h.settle() == [False, True]          # the attempt itself does not raise
    assert h.builds == 2
    assert len(h.lines) == 1 and h.lines[0].startswith("watch: rebuild failed") and "\n" not in h.lines[0]
    for _ in range(5):                          # no hot loop
        assert h.tick_after_interval() is False
    assert h.builds == 2 and len(h.lines) == 1
    assert h.state.index is index

    with running_server(serve_http_module, h.state) as base_url:
        _, old = request_json(f"{base_url}/search?q=marmots&mode=keyword")
        assert old["results"][0]["path"] == "guide.md"
        _, miss = request_json(f"{base_url}/search?q=narwhals&mode=keyword")
        assert miss["results"] == []
        _, health = request_json(f"{base_url}/health")
        assert health["ready"] is True and health["watch"] is True
        assert time.strptime(health["watch_failed_at"], "%Y-%m-%d %H:%M:%S")
        assert health["watch_error"]
    assert h.builds == 2

    # the next change is retried, and a success clears the failure
    h.fail_with = None
    (vault / "other.md").write_text("another note about ocelots\n")
    assert h.settle() == [False, True]
    assert h.builds == 3
    assert sorted(h.keyword_paths("narwhals") + h.keyword_paths("ocelots")) == ["new.md", "other.md"]
    assert set(h.watcher.status()) == {"watch_rebuilt_at"}
    h.state.close()


def test_emptied_vault_is_reindexed_as_empty_and_recovers(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    h.lines.clear()
    (vault / "guide.md").unlink()
    assert h.settle() == [False, True]          # an empty vault builds an empty index
    assert h.settle() == [False, False]
    assert h.lines == ["watch: reindexed 0 files"]
    assert h.state.ready and h.state.meta["files"] == 0
    (vault / "back.md").write_text("a brand new note about ibexes\n")
    assert h.settle() == [False, True]
    assert h.keyword_paths("ibexes") == ["back.md"]


def test_ingest_and_reindex_do_not_cause_a_redundant_watcher_rebuild(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    h.lines.clear()
    with running_server(serve_http_module, h.state) as base_url:
        request_json(f"{base_url}/ingest", method="POST",
                     payload={"notes": [{"id": "findings/host-1", "title": "Host 1", "text": "SSRF here."}]})
        assert h.builds == 2
        (vault / "dropped.md").write_text("dropped in by hand, about tapirs\n")
        request_json(f"{base_url}/reindex", method="POST", payload={})
        assert h.builds == 3
    assert h.settle() == [False, False]
    assert h.builds == 3
    assert h.lines == []

    # a failed /reindex is not repeated by the watcher either
    h.fail_with = RuntimeError("boom")
    (vault / "more.md").write_text("more notes about okapis\n")
    with running_server(serve_http_module, h.state) as base_url:
        request_json(f"{base_url}/reindex", method="POST", payload={}, expect_status=500)
    assert h.settle() == [False, False]
    assert h.builds == 4


def test_file_changed_during_a_rebuild_is_caught_afterwards(tmp_path, vault, serve_http_module):
    fake = FakeEmbedder()
    late = vault / "late.md"
    builds = []

    def builder(selected_vault, selected_db, model, exts, cache_dir, *, log, reranker, full=False):
        meta = R.build(selected_vault, selected_db, model, exts, cache_dir,
                       log=log, reranker="none", full=full, embedder=fake)
        builds.append(meta["files"])
        if len(builds) == 1:
            late.write_text("written while the startup build ran, about lemurs\n")
        return meta

    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite", builder=builder)
    assert builds == [1]
    assert h.settle() == [False, True]
    assert builds == [1, 2]
    assert h.keyword_paths("lemurs") == ["late.md"]


def test_startup_builds_missing_index_and_refreshes_a_stale_one(tmp_path, vault, serve_http_module):
    db = tmp_path / "idx.sqlite"
    h = Harness(serve_http_module, vault, db)
    assert h.state.ready and db.exists() and h.builds == 1
    h.state.close()

    (vault / "offline.md").write_text("added while no server was running, about gibbons\n")
    again = Harness(serve_http_module, vault, db)
    assert again.keyword_paths("gibbons") == ["offline.md"]


def test_startup_with_an_empty_vault_waits_for_the_first_file(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    assert h.builds == 0 and not h.state.ready and h.lines == []
    assert h.settle() == [False, False]
    (vault / "first.md").write_text("the very first note, about pangolins\n")
    assert h.settle() == [False, True]
    assert h.state.ready
    assert h.keyword_paths("pangolins") == ["first.md"]


def test_startup_build_failure_falls_back_to_the_existing_index(tmp_path, vault, serve_http_module):
    db = tmp_path / "idx.sqlite"
    seed_index(vault, db)

    def failing_builder(*args, **kwargs):
        raise SystemExit("boom")

    h = Harness(serve_http_module, vault, db, builder=failing_builder)
    assert h.state.ready
    assert h.lines == ["watch: rebuild failed, keeping the current index: boom"]
    assert h.settle() == [False, False]
    assert h.keyword_paths("marmots") == ["guide.md"]


def test_snapshot_skips_files_that_vanish_between_walk_and_stat(tmp_path, vault, serve_http_module, monkeypatch):
    root = vault.resolve()
    (root / "sub").mkdir()
    (root / "sub" / "kept.md").write_text("kept\n")
    (root / "dangling.md").symlink_to(root / "nowhere.md")
    real_iter = R.iter_files

    def iter_with_ghost(selected_root, exts):
        yield selected_root / "ghost.md"
        yield from real_iter(selected_root, exts)

    monkeypatch.setattr(R, "iter_files", iter_with_ghost)
    snap = serve_http_module.vault_snapshot(root, {".md"})
    assert sorted(snap) == ["dangling.md", "guide.md", os.path.join("sub", "kept.md")]
    assert snap["dangling.md"] is None      # listed but unreadable: the builder will trip on it
    stat = (root / "guide.md").stat()
    assert snap["guide.md"] == (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
    assert serve_http_module.vault_snapshot(tmp_path / "missing", {".md"}) == {}


def test_failing_snapshot_is_logged_once_and_never_raises(tmp_path, vault, serve_http_module):
    broken = []

    def snapshot():
        if broken:
            raise OSError("disk says no")
        return serve_http_module.vault_snapshot(vault.resolve(), {".md"})

    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite", snapshot=snapshot)
    h.lines.clear()
    broken.append(True)
    assert h.settle() == [False, False]
    assert len(h.lines) == 1 and "cannot scan" in h.lines[0]
    broken.clear()
    (vault / "new.md").write_text("a new note about narwhals\n")
    assert h.settle() == [False, True]
    assert h.keyword_paths("narwhals") == ["new.md"]


def test_watch_off_does_nothing(tmp_path, vault, serve_http_module):
    db = tmp_path / "idx.sqlite"
    h = Harness(serve_http_module, vault, db, watch=False)
    assert h.watcher is None
    assert h.builds == 0 and not h.state.ready      # no startup build without --watch

    seed_index(vault, db)
    h = Harness(serve_http_module, vault, db, watch=False)
    (vault / "new.md").write_text("a new note about narwhals\n")
    with running_server(serve_http_module, h.state) as base_url:
        _, health = request_json(f"{base_url}/health")
        assert health["watch"] is False
        assert not any(key.startswith("watch_") for key in health)
        for _ in range(3):
            _, miss = request_json(f"{base_url}/search?q=narwhals&mode=keyword")
            assert miss["results"] == []
    assert h.builds == 0


def test_running_server_reindexes_on_its_own(tmp_path, vault, serve_http_module):
    """End to end with the real clock: nothing but the serve loop calls tick()."""
    fake = FakeEmbedder()

    def builder(selected_vault, selected_db, model, exts, cache_dir, *, log, reranker, full=False):
        return R.build(selected_vault, selected_db, model, exts, cache_dir,
                       log=log, reranker="none", full=full, embedder=fake)

    state = serve_http_module.ServiceState(
        vault=vault, db_path=tmp_path / "idx.sqlite", builder=builder,
        index_factory=lambda path: R.Index(path, embedder=fake), reranker="none",
        watch=True, watch_interval=0.05, watch_log=lambda message: None,
    )
    with running_server(serve_http_module, state) as base_url:
        (vault / "live.md").write_text("dropped into the live vault, about axolotls\n")
        deadline = time.monotonic() + 10
        paths = []
        while not paths and time.monotonic() < deadline:
            time.sleep(0.03)    # every request also gives the serve loop a turn
            _, body = request_json(f"{base_url}/search?q=axolotls&mode=keyword")
            paths = [hit["path"] for hit in body["results"]]
        assert paths == ["live.md"]


@pytest.mark.parametrize("interval", ["0", "-1", "0.001", "1e-9", "inf", "nan"])
def test_cli_rejects_an_unusable_interval(serve_http_module, capsys, monkeypatch, interval):
    def no_state(**kwargs):
        raise AssertionError("must be rejected before the service starts")

    monkeypatch.setattr(serve_http_module, "ServiceState", no_state)
    with pytest.raises(SystemExit) as exit_info:
        serve_http_module.main(["--watch", f"--interval={interval}"])
    assert exit_info.value.code == 2
    assert "--interval must be a number of seconds, at least 0.1" in capsys.readouterr().err


def test_failed_rebuild_is_retried_when_a_dangling_symlink_is_removed(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    h.lines.clear()
    (vault / "dangling.md").symlink_to(vault / "nowhere.md")
    (vault / "new.md").write_text("a new note about narwhals\n")
    assert h.settle() == [False, True]          # the real builder cannot read dangling.md
    assert len(h.lines) == 1 and h.lines[0].startswith("watch: rebuild failed")
    assert "watch_error" in h.watcher.status()
    assert h.settle() == [False, False]         # no retry while nothing changes
    assert h.keyword_paths("narwhals") == []

    (vault / "dangling.md").unlink()            # the repair touches no indexable file
    assert h.settle() == [False, True]
    assert h.keyword_paths("narwhals") == ["new.md"]
    assert set(h.watcher.status()) == {"watch_rebuilt_at"}
    h.state.close()


def test_failed_rebuild_is_retried_when_a_symlink_target_appears(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    (tmp_path / "outside").mkdir()
    (vault / "linked.md").symlink_to(tmp_path / "outside" / "target.md")
    assert h.settle() == [False, True]
    assert "watch_error" in h.watcher.status()

    (tmp_path / "outside" / "target.md").write_text("a linked note about pangolins\n")
    assert h.settle() == [False, True]
    assert h.keyword_paths("pangolins") == ["linked.md"]
    assert set(h.watcher.status()) == {"watch_rebuilt_at"}
    h.state.close()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs file permissions that bind")
def test_failed_rebuild_is_retried_when_permissions_are_restored(tmp_path, vault, serve_http_module):
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    h.lines.clear()
    secret = vault / "secret.md"
    secret.write_text("a locked note about quokkas\n")
    secret.chmod(0o000)
    try:
        assert h.settle() == [False, True]
        assert len(h.lines) == 1 and "PermissionError" in h.lines[0]
        assert h.settle() == [False, False]
    finally:
        secret.chmod(0o644)                     # changes neither mtime nor size
    assert h.settle() == [False, True]
    assert h.keyword_paths("quokkas") == ["secret.md"]
    assert set(h.watcher.status()) == {"watch_rebuilt_at"}
    h.state.close()


def test_a_failing_log_does_not_escape_tick(tmp_path, vault, serve_http_module):
    broken = []

    def snapshot():
        if broken:
            raise OSError("disk says no")
        return serve_http_module.vault_snapshot(vault.resolve(), {".md"})

    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite", snapshot=snapshot)
    index = h.state.index

    def gone(message):
        raise BrokenPipeError(32, "Broken pipe")

    h.watcher.log = gone
    (vault / "new.md").write_text("a new note about narwhals\n")
    assert h.settle() == [False, True]          # the success line
    assert h.state.index is not index
    assert h.keyword_paths("narwhals") == ["new.md"]
    assert "watch_rebuilt_at" in h.watcher.status()

    h.fail_with = RuntimeError("boom")          # the failure line
    (vault / "other.md").write_text("another note about ocelots\n")
    assert h.settle() == [False, True]
    assert h.watcher.status()["watch_error"] == "RuntimeError: boom"

    broken.append(True)                         # the cannot-scan line
    assert h.settle() == [False, False]
    h.state.close()


def test_serve_loop_survives_a_failing_watch_log(tmp_path, vault, serve_http_module):
    fake = FakeEmbedder()

    def builder(selected_vault, selected_db, model, exts, cache_dir, *, log, reranker, full=False):
        return R.build(selected_vault, selected_db, model, exts, cache_dir,
                       log=log, reranker="none", full=full, embedder=fake)

    def gone(message):
        raise BrokenPipeError(32, "Broken pipe")

    state = serve_http_module.ServiceState(
        vault=vault, db_path=tmp_path / "idx.sqlite", builder=builder,
        index_factory=lambda path: R.Index(path, embedder=fake), reranker="none",
        watch=True, watch_interval=0.05, watch_log=gone,
    )
    with running_server(serve_http_module, state) as base_url:
        (vault / "live.md").write_text("dropped into the live vault, about axolotls\n")
        deadline = time.monotonic() + 10
        paths = []
        while not paths and time.monotonic() < deadline:
            time.sleep(0.03)
            _, body = request_json(f"{base_url}/search?q=axolotls&mode=keyword")
            paths = [hit["path"] for hit in body["results"]]
        assert paths == ["live.md"]
    state.close()


def test_idle_connection_is_dropped_before_the_request_timeout(tmp_path, vault, serve_http_module, monkeypatch):
    monkeypatch.setattr(serve_http_module, "IDLE_CONNECTION_TIMEOUT_SECONDS", 0.2)
    assert serve_http_module.REQUEST_TIMEOUT_SECONDS >= 10
    h = Harness(serve_http_module, vault, tmp_path / "idx.sqlite")
    with running_server(serve_http_module, h.state) as base_url:
        port = int(base_url.rsplit(":", 1)[1])
        idle = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(3)]
        try:
            started = time.monotonic()
            _, health = request_json(f"{base_url}/health")   # queued behind the silent three
            waited = time.monotonic() - started
        finally:
            for conn in idle:
                conn.close()
        assert health["watch"] is True
        assert waited < 4                       # 3 x 0.2 s, not 3 x 10 s
    h.state.close()
