import http.client
import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

import pytest

import asset_model as M
import source_rag as R
from test_assets import DEFAULTS, NOW, asset_text, days_ago, write_asset, write_change
from test_http_service import (
    FakeEmbedder,
    request_json,
    running_server,
    seed_index,
    serve_http_module,  # noqa: F401  (pytest fixture)
)
from test_http_watch import FakeClock
from test_sarif_ingest import result, sarif_log


class Service:
    """A ServiceState on a real (fake-embedder) index, with the assessment's clock and log in
    the test's hands."""

    def __init__(self, serve_http, tmp_path, *, builder=None, watch=False):
        self.serve_http = serve_http
        self.vault = tmp_path / "vault"
        self.vault.mkdir(exist_ok=True)
        self.db = tmp_path / "idx.sqlite"
        self.state_file = tmp_path / "idx.state.sqlite"
        self.now = NOW
        self.lines = []
        self.builds = 0
        self.fake = FakeEmbedder()
        self.builder = builder
        self.watch = watch
        self.watch_clock = FakeClock()
        self.watch_lines = []
        self.state = self.start()

    def start(self):
        def build(vault, db, model, exts, cache_dir, *, log, reranker, full=False):
            self.builds += 1
            return R.build(vault, db, model, exts, cache_dir, log=log, reranker="none", full=full,
                           embedder=self.fake)

        return self.serve_http.ServiceState(
            vault=self.vault, db_path=self.db, builder=self.builder or build,
            index_factory=lambda path: R.Index(path, embedder=self.fake), reranker="none", exts={".md"},
            watch=self.watch, watch_interval=2.0, clock=self.watch_clock, watch_log=self.watch_lines.append,
            now=lambda: self.now, assets_log=self.lines.append)

    def settle(self):
        """Two watcher checks one interval apart: a change is seen, then seen stable."""
        ticks = []
        for _ in range(2):
            self.watch_clock.advance(2.0)
            ticks.append(self.state.watcher.tick())
        return ticks

    def serve(self):
        return running_server(self.serve_http, self.state)

    def change_rows(self):
        con = sqlite3.connect(self.state_file)
        try:
            return con.execute("SELECT path, repo, change, lines, event_day FROM change_events ORDER BY path").fetchall()
        finally:
            con.close()


@pytest.fixture
def service(tmp_path, serve_http_module):
    return Service(serve_http_module, tmp_path)


def strict_json(text: str):
    def refuse(name):
        raise AssertionError(f"{name} is not JSON")
    return json.loads(text, parse_constant=refuse)


def raw_get(base_url: str, path: str):
    """GET a path exactly as written: no client-side normalisation of dots or escapes."""
    target = urlparse(base_url)
    con = http.client.HTTPConnection(target.hostname, target.port, timeout=5)
    try:
        con.request("GET", path)
        response = con.getresponse()
        return response.status, strict_json(response.read().decode())
    finally:
        con.close()


def change_note(note_id="changes/payments-api/pr-412", **fields):
    return {"id": note_id, "title": "PR 412", "text": "Rework of the login flow.",
            "repo": "acme/payments-api", **fields}


# ───────────────────────────── GET /assets ─────────────────────────────

def test_assets_list_shape_order_and_invalid_entry(service):
    write_asset(service.vault, "payments-api", name="Payments API", last_test=days_ago(90))
    write_asset(service.vault, "ledger", repos=("acme/ledger",), last_test=days_ago(700))
    write_asset(service.vault, "onboarding", repos=None, last_test=None)
    write_asset(service.vault, "broken", velocity="warp", extra=("owner: someone",))
    (service.vault / "assets" / "README.md").write_text("# Not an asset\n")
    service.state.instance = "eng-a"

    with service.serve() as base_url:
        status, body = raw_get(base_url, "/assets")
    assert status == 200
    assert list(body) == ["instance", "generated_at", "constants", "assets", "warnings"]
    assert body["instance"] == "eng-a" and body["generated_at"] == "2026-12-08T12:00:00+00:00"
    assert body["constants"] == {
        "half_life_days": 540.0, "change_capacity": 20.0, "weight_sensitive": 3.0, "weight_config": 2.0,
        "weight_code": 1.0, "weight_docs": 0.2, "size_scale_lines": 50.0, "size_cap": 4.0, "size_floor": 0.25,
        "spike_fraction": 0.5, "spike_days": 7, "rate_days": 30, "uncalibrated": True}
    assert len(body["warnings"]) == 1 and body["warnings"][0].startswith("assets/README.md: not an asset")

    # scan requests first, then the lowest confidence; what cannot be scored comes last
    assert [(a["asset"], a["scan_requested"]) for a in body["assets"]] == [
        ("onboarding", True), ("ledger", True), ("payments-api", False), ("broken", False)]
    onboarding, ledger, payments, broken = body["assets"]
    keys = ["asset", "name", "repos", "valid", "errors", "warnings", "tier", "tier_name", "score", "inherent",
            "clock", "confidence", "deterioration", "status", "change_load", "spike", "scan_requested",
            "request_reasons", "live_inputs", "flags", "drivers", "proposal"]
    assert all(list(a) == keys for a in body["assets"])
    # scan proposals are off here: no asset declares a target, and nothing is sent anywhere
    assert {a["proposal"]["state"] for a in body["assets"]} == {"no_target", "invalid_asset"}

    assert payments["name"] == "Payments API" and payments["repos"] == ["acme/payments-api"]
    assert (payments["valid"], payments["errors"], payments["warnings"]) == (True, [], [])
    assert (payments["tier"], payments["tier_name"], payments["score"], payments["inherent"]) == (
        1, "Tier 1 Expert-led", 70, 79)
    assert payments["clock"] == "live" and 0 < payments["confidence"] < 1 and payments["deterioration"] == 14
    assert payments["status"] == {"state": "assured", "label": "Assured", "reasons": [], "threshold": 0.5,
                                  "days_left": 315, "half_life_days": None,
                                  "status_since": "2026-12-08T12:00:00+00:00"}
    assert payments["change_load"] == {"untested": 0.0, "last_7_days": 0.0, "last_30_days": 0.0, "events": 0}
    assert set(payments["live_inputs"]) == {"days", "lastchange", "history"}
    assert payments["flags"] == [] and len(payments["drivers"]) == 4

    assert ledger["status"]["state"] == "due" and ledger["confidence"] < 0.5
    assert ledger["request_reasons"] == ledger["status"]["reasons"] != []
    assert onboarding["clock"] == "declared" and onboarding["confidence"] == 0
    assert onboarding["status"]["half_life_days"] == 135

    assert broken["valid"] is False and broken["warnings"] == ["unknown key 'owner' ignored"]
    assert broken["errors"] == ["velocity: 'warp' is not one of rare, monthly, weekly, daily"]
    assert [broken[key] for key in keys[6:14]] == [None] * 8
    assert broken["spike"] is False and broken["request_reasons"] == []


def test_assets_need_neither_an_index_nor_an_assets_folder(service):
    assert not service.state.ready
    with service.serve() as base_url:
        request_json(f"{base_url}/list", expect_status=503)
        _, empty = request_json(f"{base_url}/assets?unused=1")
        assert empty["assets"] == [] and empty["warnings"] == []
        _, health = request_json(f"{base_url}/health")
        assert health["ready"] is False and health["assets"] == {"count": 0, "scan_requested": 0, "invalid": 0}

        write_asset(service.vault, last_test=days_ago(90))      # no build has run: only the vault matters
        _, body = request_json(f"{base_url}/assets")
        assert [a["asset"] for a in body["assets"]] == ["payments-api"] and body["assets"][0]["score"] == 70
        request_json(f"{base_url}/search?q=x", expect_status=503)
    assert service.builds == 0 and not service.state.ready


def test_asset_detail_adds_the_full_model_output(service):
    write_asset(service.vault, last_test=days_ago(90), extra=("tags: [asset]",))
    write_change(service.vault, "pr-1", lines=50, day=days_ago(3))
    with service.serve() as base_url:
        status, detail = raw_get(base_url, "/assets/payments-api")
        _, listed = raw_get(base_url, "/assets")
    assert status == 200
    entry = listed["assets"][0]
    assert {key: detail[key] for key in entry if key != "status"} == {k: v for k, v in entry.items() if k != "status"}
    assert detail["status"] == {**entry["status"],
                                "rule": "Test-due when evidence confidence drops below 50%, or when a trigger fires."}
    assert detail["instance"] == "source" and detail["generated_at"] == listed["generated_at"]

    expected = M.assess({**DEFAULTS, "days": 90})
    assert detail["plan"] == expected["plan"] and set(detail["plan"]) == {"method", "interval", "between", "env"}
    assert detail["obligations"] == expected["oblig"] and len(detail["obligations"]) == 4
    assert detail["objectives"] == expected["objectives"] and detail["scope"] == expected["scope"]
    assert detail["triggers"] == expected["triggers"] and detail["floors"] == []
    assert detail["answers"] == {**DEFAULTS, "days": 90}
    assert detail["base_tier"] == 1 and detail["last_test"] == days_ago(90) and detail["tags"] == ["asset"]
    assert detail["path"] == "assets/payments-api.md"
    assert detail["components"]["technical_impact"] == expected["Itech"]
    assert detail["components"]["loss_weighted_index"] > 0
    assert detail["change_events"] == [{"path": "changes/pr-1.md", "repo": "acme/payments-api", "change": "code",
                                        "lines": 50, "date": days_ago(3), "units": 1.0}]


def test_asset_detail_for_an_invalid_asset_explains_itself(service):
    write_asset(service.vault, "broken", velocity=None)
    with service.serve() as base_url:
        status, detail = raw_get(base_url, "/assets/broken")
    assert status == 200 and detail["valid"] is False
    assert detail["errors"] == ["missing answers: velocity"] and detail["status"] is None
    assert detail["path"] == "assets/broken.md"


def test_asset_slug_is_validated_and_never_used_as_a_path(service):
    write_asset(service.vault)
    (service.vault / "secret.md").write_text(asset_text())
    (service.vault / "assets" / "_config.md").write_text("---\nhalf_life_days: 100\n---\n")
    with service.serve() as base_url:
        for path in ("/assets/", "/assets/..", "/assets/../payments-api", "/assets/..%2Fsecret",
                     "/assets/%2e%2e%2fsecret", "/assets/payments-api/", "/assets/payments-api/extra",
                     "/assets/Payments-API", "/assets/_config", "/assets/.hidden",
                     "/assets/payments-api.md/../../secret", "/assets/a%00b", "/assets/" + "a" * 81):
            assert raw_get(base_url, path) == (400, {"error": "invalid asset slug"}), path


def test_unknown_asset_is_404(service):
    write_asset(service.vault)
    with service.serve() as base_url:
        for slug in ("nope", "secret", "payments-api.md", "payments"):
            assert raw_get(base_url, f"/assets/{slug}") == (404, {"error": "no such asset"})
        assert raw_get(base_url, "/assetsx")[0] == 404
        assert raw_get(base_url, "/asset/payments-api")[0] == 404


# ───────────────────────────── /health ─────────────────────────────

def test_health_carries_a_small_assets_summary(service):
    write_asset(service.vault, "fine", last_test=days_ago(10))
    write_asset(service.vault, "stale", last_test=days_ago(700))
    write_asset(service.vault, "never", last_test=None)
    write_asset(service.vault, "broken", reach="moon")
    with service.serve() as base_url:
        _, health = request_json(f"{base_url}/health")
        assert health["assets"] == {"count": 4, "scan_requested": 2, "invalid": 1}
        # /list and the other payloads built on the same status stay as they were
        request_json(f"{base_url}/reindex", method="POST")
        _, listing = request_json(f"{base_url}/list")
        assert "assets" not in listing

        service.now = NOW + timedelta(days=500)      # time passes; nothing is re-read for /health
        _, later = request_json(f"{base_url}/health")
        assert later["assets"] == {"count": 4, "scan_requested": 3, "invalid": 1}


def test_health_says_so_while_the_assessment_is_failing(service, monkeypatch):
    """The counts come from the last assessment that worked; a poller has to be told."""
    write_asset(service.vault, last_test=days_ago(10))
    working = service.state.assets.refresh
    with service.serve() as base_url:
        _, health = request_json(f"{base_url}/health")
        assert health["assets"] == {"count": 1, "scan_requested": 0, "invalid": 0}

        monkeypatch.setattr(service.state.assets, "refresh", lambda: 1 / 0)
        request_json(f"{base_url}/assets", expect_status=500)
        _, failing = request_json(f"{base_url}/health")
        assert failing["assets"] == {"count": 1, "scan_requested": 0, "invalid": 0,
                                     "error": "ZeroDivisionError: division by zero"}
        request_json(f"{base_url}/reindex", method="POST")       # a rebuild that cannot assess either
        _, still = request_json(f"{base_url}/health")
        assert still["assets"]["error"] == "ZeroDivisionError: division by zero"

        monkeypatch.setattr(service.state.assets, "refresh", working)
        request_json(f"{base_url}/assets")
        _, healed = request_json(f"{base_url}/health")
        assert healed["assets"] == {"count": 1, "scan_requested": 0, "invalid": 0}


def test_health_survives_a_failing_summary(service, monkeypatch):
    write_asset(service.vault)

    def boom():
        raise RuntimeError("summary\nexploded")

    monkeypatch.setattr(service.state.assets, "summary", boom)
    with service.serve() as base_url:
        _, health = request_json(f"{base_url}/health")
    assert health["ready"] is False
    assert health["assets"] == {"count": None, "scan_requested": None, "error": "RuntimeError: summary exploded"}


# ───────────────────────────── /ingest: change events ─────────────────────────────

def test_ingested_change_events_move_the_change_load(service):
    write_asset(service.vault, last_test=days_ago(30))
    with service.serve() as base_url:
        _, before = request_json(f"{base_url}/assets")
        assert before["assets"][0]["change_load"]["events"] == 0
        assert before["assets"][0]["status"]["state"] == "assured"

        _, body = request_json(f"{base_url}/ingest", method="POST", payload={"notes": [
            change_note("changes/payments-api/pr-410", change="code", lines=100, date="2026-12-01"),
            change_note("changes/payments-api/pr-411", change="config", lines=20, tags=["change"],
                        date="2026-12-07T09:30:00+01:00"),
            change_note("changes/payments-api/pr-412", change="docs"),
            change_note("changes/other/pr-9", repo="https://git.example/acme/other.git", change="code", lines=900),
        ]})
        assert body["ingested"] == 4 and body["format"] == "notes"
        assert (service.vault / "changes" / "payments-api" / "pr-410.md").read_text() == (
            "---\n"
            "repo: acme/payments-api\n"
            "change: code\n"
            "lines: 100\n"
            "date: 2026-12-01\n"
            "---\n"
            "# PR 412\n\n"
            "Rework of the login flow.\n")
        assert (service.vault / "changes" / "payments-api" / "pr-411.md").read_text().startswith(
            "---\ntags: [change]\nrepo: acme/payments-api\nchange: config\nlines: 20\n"
            "date: 2026-12-07T09:30:00+01:00\n---\n# PR 412\n")
        assert (service.vault / "changes" / "payments-api" / "pr-412.md").read_text().startswith(
            "---\nrepo: acme/payments-api\nchange: docs\n---\n")

        # the rebuild that /ingest ran has already put them in the change log
        assert service.change_rows() == [
            ("changes/other/pr-9.md", "acme/other", "code", 900, "2026-12-08"),
            ("changes/payments-api/pr-410.md", "acme/payments-api", "code", 100, "2026-12-01"),
            ("changes/payments-api/pr-411.md", "acme/payments-api", "config", 20, "2026-12-07"),
            ("changes/payments-api/pr-412.md", "acme/payments-api", "docs", 0, "2026-12-08"),
        ]
        _, after = request_json(f"{base_url}/assets")
        load = after["assets"][0]["change_load"]
        assert load["events"] == 3
        assert load["untested"] == pytest.approx(1.5849625 + 2 * 0.4854268 + 0.2 * 0.25)
        assert load["last_7_days"] == pytest.approx(2 * 0.4854268 + 0.05)      # 1 December is 7 days back
        assert after["assets"][0]["confidence"] < before["assets"][0]["confidence"]
        assert after["warnings"] == ["change events name repositories no asset lists: acme/other"]

        # the frontmatter is a filter and a link, never searchable text; the body still is
        _, hit = request_json(f"{base_url}/search?q=login&mode=keyword&tags=change")
        assert [r["path"] for r in hit["results"]] == ["changes/payments-api/pr-411.md"]
        assert "acme/payments-api" not in hit["results"][0]["text"]

        # posting the same note again with other numbers updates the one event
        request_json(f"{base_url}/ingest", method="POST", payload={"notes": [
            change_note("changes/payments-api/pr-410", change="sensitive", lines=150, date="2026-12-01")]})
        _, edited = request_json(f"{base_url}/assets")
        entry = edited["assets"][0]
        assert entry["change_load"]["events"] == 3 and len(service.change_rows()) == 4
        assert entry["live_inputs"]["lastchange"] == {
            "value": "sig", "declared": "minor", "source": "derived",
            "evidence": {"never_tested": False, "sensitive_events": 1,
                         "notes": ["changes/payments-api/pr-410.md"]}}
        assert entry["confidence"] == 0.25 and entry["scan_requested"] is True
    assert service.lines == [
        "assets: payments-api: assured (first assessment)",
        "assets: payments-api: assured -> due: A significant change has invalidated most of the earlier evidence. "
        "Evidence confidence is 25%, below the 50% this tier needs."]


def test_a_change_note_posted_again_with_its_merge_date_counts_from_that_date(service):
    service.now = NOW - timedelta(days=9)
    with service.serve() as base_url:
        request_json(f"{base_url}/ingest", method="POST", payload={"notes": [change_note(change="sensitive", lines=100)]})
        assert service.change_rows() == [("changes/payments-api/pr-412.md", "acme/payments-api", "sensitive", 100, days_ago(9))]
        service.now = NOW
        write_asset(service.vault, last_test=days_ago(5))
        _, before = request_json(f"{base_url}/assets")
        assert before["assets"][0]["change_load"]["events"] == 0 and before["assets"][0]["status"]["state"] == "assured"

        request_json(f"{base_url}/ingest", method="POST", payload={"notes": [
            change_note(change="sensitive", lines=100, date=days_ago(1))]})
        _, after = request_json(f"{base_url}/assets")
        entry = after["assets"][0]
        assert after["warnings"] == [] and entry["change_load"]["events"] == 1
        assert entry["status"]["state"] == "due" and entry["scan_requested"] is True
        assert service.change_rows() == [("changes/payments-api/pr-412.md", "acme/payments-api", "sensitive", 100, days_ago(1))]


def test_a_hand_written_date_at_the_edge_of_the_calendar_does_not_take_assets_down(service):
    write_asset(service.vault, last_test=days_ago(30))
    write_change(service.vault, "first", lines=50, day="0001-01-01T00:00:00+14:00")
    write_change(service.vault, "last", lines=50, day="9999-12-31T23:59:59-14:00")
    with service.serve() as base_url:
        for _ in range(2):
            status, assets = raw_get(base_url, "/assets")
            assert status == 200 and assets["assets"][0]["change_load"]["events"] == 2
            assert len(assets["warnings"]) == 2 and "is not an ISO date or datetime" in assets["warnings"][0]
        status, detail = raw_get(base_url, "/assets/payments-api")
        assert status == 200 and len(detail["change_events"]) == 2
        _, health = request_json(f"{base_url}/health")
        assert health["assets"] == {"count": 1, "scan_requested": 0, "invalid": 0}
    assert service.lines == ["assets: payments-api: assured (first assessment)"]


BAD_LINKS = [
    {"repo": ""}, {"repo": "   "}, {"repo": "acme api"}, {"repo": "acme/api # note"}, {"repo": 7}, {"repo": ["a"]},
    {"repo": "acme/api\nchange: sensitive"}, {"repo": "acme/api\rlines: 9"}, {"repo": "acme/api\u2028x"},
    {"repo": "[acme/api]"}, {"repo": "\"acme/api\""}, {"repo": "https://github.com/"}, {"repo": "a" * 201},
    {"change": "refactor"}, {"change": "Code"}, {"change": "code "}, {"change": ""}, {"change": ["code"]},
    {"change": 1}, {"change": "code\nlines: 5"},
    {"change": "code", "lines": -1}, {"change": "code", "lines": 1.5}, {"change": "code", "lines": "12"},
    {"change": "code", "lines": True}, {"change": "code", "lines": 10 ** 9}, {"change": "code", "lines": [1]},
    {"change": "code", "date": "yesterday"}, {"change": "code", "date": "2026-13-01"}, {"change": "code", "date": 20261201},
    {"change": "code", "date": "2026-12-01\nasset: x"}, {"change": "code", "date": " 2026-12-01"},
    # written like datetimes, yet no moment in time: the offset takes them off the calendar
    {"change": "code", "date": "0001-01-01T00:00:00+14:00"}, {"change": "code", "date": "9999-12-31T23:59:59-14:00"},
    {"lines": 5}, {"date": "2026-12-01"},
    {"asset": "Payments"}, {"asset": "../x"}, {"asset": "a b"}, {"asset": ""}, {"asset": 3}, {"asset": "x\nrepo: y"},
]


def test_bad_link_fields_are_rejected_before_anything_is_written(tmp_path, serve_http_module):
    builds = []
    svc = Service(serve_http_module, tmp_path, builder=lambda *args, **kwargs: builds.append(1) or {"files": 0})
    good = {"id": "changes/good", "title": "Good", "text": "fine", "repo": "acme/api", "change": "code"}
    with svc.serve() as base_url:
        for fields in BAD_LINKS:
            bad = {"id": "changes/bad", "title": "Bad", "text": "x", "repo": "acme/api", **fields}
            # all-or-nothing: the valid note next to it is not written either
            status, body = request_json(f"{base_url}/ingest", method="POST", payload={"notes": [good, bad]},
                                        expect_status=400)
            assert body["error"].startswith("note "), fields
            assert [p for p in svc.vault.rglob("*") if p.is_file()] == [], fields
        # the same checks on the function /ingest calls, with the message each one gives
        validate = serve_http_module.validate_notes
        for fields, message in [({"repo": "a b"}, "note repo must be"), ({"change": "x"}, "note change must be one of"),
                                ({"change": "code", "lines": -1}, "note lines must be"),
                                ({"change": "code", "date": "soon"}, "note date must be"),
                                ({"lines": 3}, "note lines and date need a change"),
                                ({"asset": "A"}, "note asset must be")]:
            with pytest.raises(ValueError, match=message):
                validate([{"id": "x", "title": "X", "text": "x", "repo": "acme/api", **fields}], svc.vault)
    assert builds == [] and not svc.state_file.exists()


def test_change_without_repo_is_rejected(service):
    with service.serve() as base_url:
        _, body = request_json(f"{base_url}/ingest", method="POST", expect_status=400, payload={"notes": [
            {"id": "changes/x", "title": "X", "text": "x", "change": "code"}]})
    assert body == {"error": "note change needs a repo"}
    assert list(service.vault.rglob("*.md")) == []


def test_notes_without_link_fields_are_written_exactly_as_before(service):
    with service.serve() as base_url:
        request_json(f"{base_url}/ingest", method="POST", payload={"notes": [
            {"id": "a", "title": "A", "text": "one", "repo": None, "asset": None, "change": None,
             "lines": None, "date": None},
            {"id": "b", "title": "B", "tags": ["x"], "text": "two"},
            {"id": "c", "title": "C", "text": "three", "repo": "acme/api", "asset": "payments-api"},
        ]})
    assert (service.vault / "a.md").read_text() == "# A\n\none\n"
    assert (service.vault / "b.md").read_text() == "---\ntags: [x]\n---\n# B\n\ntwo\n"
    assert (service.vault / "c.md").read_text() == "---\nrepo: acme/api\nasset: payments-api\n---\n# C\n\nthree\n"
    assert not service.state_file.exists()        # no change event, no asset: nothing to remember


def test_ingest_cannot_write_into_the_assets_folder(service):
    path = write_asset(service.vault)
    before = path.read_text()
    with service.serve() as base_url:
        for note_id in ("assets/payments-api", "assets/new-one", "Assets/payments-api", "assets/sub/note",
                        "assets/_config"):
            _, body = request_json(f"{base_url}/ingest", method="POST", expect_status=400, payload={"notes": [
                {"id": note_id, "title": "Overwrite", "text": "x"}]})
            assert body == {"error": "note ids under assets/ are reserved for asset definitions"}, note_id
        # a note that is merely called "assets" is not in the folder
        request_json(f"{base_url}/ingest", method="POST", payload={"notes": [
            {"id": "assets", "title": "About assets", "text": "A note at the top of the vault."},
            {"id": "assets-review/q4", "title": "Review", "text": "Another folder altogether."}]})
    assert path.read_text() == before
    assert sorted(p.name for p in (service.vault / "assets").iterdir()) == ["payments-api.md"]
    assert (service.vault / "assets.md").exists() and (service.vault / "assets-review" / "q4.md").exists()


# ───────────────────────────── /ingest: SARIF ─────────────────────────────

def test_sarif_findings_are_linked_by_repo_and_asset_and_raise_the_history(service):
    write_asset(service.vault, last_test=days_ago(30))
    write_asset(service.vault, "ledger", repos=("acme/ledger",), last_test=days_ago(30))
    log = {
        "version": "2.1.0",
        "runs": [
            {"tool": {"driver": {"name": "agent-smith"}},
             "versionControlProvenance": [{"repositoryUri": "https://git.example/Acme/Ledger.git", "branch": "main"}],
             "results": [
                 result(properties={"noteId": "findings/ledger-idor", "tags": ["finding", "high"]}),
                 result(ruleId="sqli", message={"text": "SQL injection in search."},
                        properties={"noteId": "findings/payments-sqli", "tags": ["finding", "critical"],
                                    "repo": "acme/payments-api", "asset": "payments-api"}),
                 result(ruleId="hdr", message={"text": "Missing header."},
                        properties={"noteId": "findings/by-asset", "tags": ["finding", "low"],
                                    "repo": "  ", "asset": "ledger"}),
             ]},
            {"tool": {"driver": {"name": "agent-smith"}},
             "results": [result(ruleId="x", message={"text": "No repository on this run."},
                                properties={"noteId": "findings/unlinked", "tags": ["finding", "high"]})]},
        ],
    }
    with service.serve() as base_url:
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=log)
        assert body["ingested"] == 4 and body["format"] == "sarif"
        assert (service.vault / "findings" / "ledger-idor.md").read_text() == (
            "---\n"
            "tags: [finding, high, sarif]\n"
            "repo: https://git.example/Acme/Ledger.git\n"
            "---\n"
            "# SSRF on the admin endpoint.\n\n"
            "- Tool: agent-smith\n"
            "- Rule: ssrf\n"
            "- Level: error\n"
            "\n"
            "SSRF on the admin endpoint.\n")
        assert (service.vault / "findings" / "payments-sqli.md").read_text().startswith(
            "---\ntags: [finding, critical, sarif]\nrepo: acme/payments-api\nasset: payments-api\n---\n")
        # a blank properties.repo falls back to the run's repository
        assert (service.vault / "findings" / "by-asset.md").read_text().startswith(
            "---\ntags: [finding, low, sarif]\nrepo: https://git.example/Acme/Ledger.git\nasset: ledger\n---\n")
        assert (service.vault / "findings" / "unlinked.md").read_text().startswith(
            "---\ntags: [finding, high, sarif]\n---\n")

        _, assets = request_json(f"{base_url}/assets")
        by_slug = {a["asset"]: a for a in assets["assets"]}
        assert by_slug["payments-api"]["live_inputs"]["history"] == {
            "value": "high", "declared": "medium", "source": "derived",
            "evidence": {"linked_findings": 1, "high_or_critical": 1, "notes": ["findings/payments-sqli.md"]}}
        assert by_slug["ledger"]["live_inputs"]["history"]["evidence"] == {
            "linked_findings": 2, "high_or_critical": 1, "notes": ["findings/ledger-idor.md"]}
        assert by_slug["ledger"]["live_inputs"]["history"]["value"] == "high"
        # a worse history shortens the clock (x0.7) and raises likelihood (x1.1)
        assert by_slug["ledger"]["confidence"] == pytest.approx(2 ** -((30 / 540) / (0.75 * 0.7)))
        assert assets["warnings"] == []


class RecordedProjection:
    """What agent-smith's write-back sends, as recorded in tests/fixtures/agent_smith_writeback.json:
    the output of its project_sarif() and project_notes() for exactly the calls the tests below
    make. Recorded, so these tests run whatever a checkout next to this repo holds; the test
    after them compares the recording with such a checkout when it has the hook."""
    _withdrawn = True        # the recording includes retracted findings

    def __init__(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "agent_smith_writeback.json"
        self.calls = json.loads(fixture.read_text())["calls"]

    def _recorded(self, function, args, kwargs):
        for call in self.calls:
            if (call["function"], call["args"], call["kwargs"]) == (function, list(args), kwargs):
                return json.loads(json.dumps(call["result"]))
        raise AssertionError(f"no recorded {function} call with these arguments; add it to the fixture")

    def project_sarif(self, *args, **kwargs):
        return self._recorded("project_sarif", args, kwargs)

    def project_notes(self, *args, **kwargs):
        return self._recorded("project_notes", args, kwargs)


def agent_smith_projection():
    return RecordedProjection()


def live_agent_smith_projection():
    """agent-smith's own SARIF and notes projection, from a checkout next to this repo. It is one
    stdlib-only script, so it loads here without agent-smith's dependencies."""
    import importlib.util
    import inspect

    here = Path(__file__).resolve().parents[1]
    for name in ("Agent-smith", "agent-smith"):
        script = here.parent / name / "scripts" / "build_engagement_digest.py"
        if script.is_file():
            break
    else:
        pytest.skip("no agent-smith checkout next to this repo")
    spec = importlib.util.spec_from_file_location("agent_smith_digest", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    project_sarif = getattr(module, "project_sarif", None)      # a checkout without the hook has neither
    if project_sarif is None or "asset" not in inspect.signature(project_sarif).parameters:
        pytest.skip("the agent-smith checkout next to this repo has no write-back that names the asset")
    return module


def test_findings_agent_smith_writes_back_naming_an_asset_count_against_that_asset(service):
    smith = agent_smith_projection()
    write_asset(service.vault, last_test=days_ago(30))
    write_asset(service.vault, "ledger", repos=("acme/ledger",), last_test=days_ago(30))
    session = {"id": "sess-1", "target": "https://payments.example"}
    high = {"id": "f-1", "title": "SQL injection in search", "severity": "high",
            "target": "https://payments.example/search", "description": "desc", "evidence": "proof"}
    low = {"id": "f-2", "title": "Missing header", "severity": "low", "target": "payments.example:443"}
    with service.serve() as base_url:
        # without the asset the findings are in the vault and count against nothing
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=smith.project_sarif(session, [high]))
        assert body["ingested"] == 1 and body["format"] == "sarif"
        _, assets = request_json(f"{base_url}/assets")
        history = {a["asset"]: a["live_inputs"]["history"] for a in assets["assets"]}
        assert history["payments-api"]["source"] == "declared" and history["ledger"]["source"] == "declared"

        # the same finding again, now naming the asset: the note is replaced
        log = smith.project_sarif(session, [high, low], asset="payments-api")
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=log)
        assert body["ingested"] == 2
        assert (service.vault / "smith-sess-1-finding-f-1.md").read_text().startswith(
            "---\ntags: [agent-smith, finding, high, sarif]\nasset: payments-api\n---\n")
        _, assets = request_json(f"{base_url}/assets")
        by_slug = {a["asset"]: a for a in assets["assets"]}
        assert by_slug["payments-api"]["live_inputs"]["history"] == {
            "value": "high", "declared": "medium", "source": "derived",
            "evidence": {"linked_findings": 2, "high_or_critical": 1, "notes": ["smith-sess-1-finding-f-1.md"]}}
        assert by_slug["ledger"]["live_inputs"]["history"]["source"] == "declared"
        assert assets["warnings"] == []


def test_a_finding_agent_smith_retracts_stops_raising_the_assets_history(service):
    smith = agent_smith_projection()
    if not hasattr(smith, "_withdrawn"):
        pytest.skip("this agent-smith does not retract findings yet")
    write_asset(service.vault, last_test=days_ago(30))
    session = {"id": "sess-1", "target": "https://payments.example"}
    high = {"id": "f-1", "title": "SQL injection in search", "severity": "high", "description": "desc"}
    note = service.vault / "smith-sess-1-finding-f-1.md"

    def history(base_url):
        return request_json(f"{base_url}/assets/payments-api")[1]["live_inputs"]["history"]

    with service.serve() as base_url:
        request_json(f"{base_url}/ingest", method="POST",
                     payload=smith.project_sarif(session, [high], asset="payments-api"))
        assert history(base_url)["value"] == "high" and history(base_url)["source"] == "derived"

        # adjudicated a false positive: the same note id, so the note is replaced
        retracted = smith.project_sarif(session, [{**high, "status": "false_positive"}], asset="payments-api")
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=retracted)
        assert body["ingested"] == 1
        assert note.read_text().startswith("---\ntags: [agent-smith, finding, retracted, sarif]\n---\n")
        assert history(base_url) == {"value": "medium", "declared": "medium", "source": "declared",
                                     "evidence": {"linked_findings": 0, "high_or_critical": 0, "notes": []}}

        # lowered instead of withdrawn: still linked, no longer raising
        lowered = smith.project_sarif(session, [{**high, "severity": "low"}], asset="payments-api")
        request_json(f"{base_url}/ingest", method="POST", payload=lowered)
        assert history(base_url)["source"] == "declared"
        assert history(base_url)["evidence"]["linked_findings"] == 1

        # the notes shape retracts the same way
        notes = smith.project_notes(session, [], kind="finding", finding={**high, "archived_at": "x"},
                                    asset="payments-api")
        request_json(f"{base_url}/ingest", method="POST", payload={"notes": notes})
        assert note.read_text().startswith("---\ntags: [agent-smith, finding, retracted]\n---\n")
        assert history(base_url)["evidence"]["linked_findings"] == 0


def test_agent_smiths_notes_shape_fallback_links_the_asset_too(service):
    smith = agent_smith_projection()
    write_asset(service.vault, last_test=days_ago(30))
    session = {"id": "sess-1", "target": "https://payments.example"}
    finding = {"id": "f-1", "title": "SQL injection in search", "severity": "critical", "description": "desc"}
    notes = smith.project_notes(session, [], kind="finding", finding=finding, asset="payments-api")
    with service.serve() as base_url:
        _, body = request_json(f"{base_url}/ingest", method="POST", payload={"notes": notes})
        assert body["ingested"] == 1 and body["format"] == "notes"
        assert (service.vault / "smith-sess-1-finding-f-1.md").read_text().startswith(
            "---\ntags: [agent-smith, finding, critical]\nasset: payments-api\n---\n")
        _, asset = request_json(f"{base_url}/assets/payments-api")
        assert asset["live_inputs"]["history"]["value"] == "high"
        assert asset["live_inputs"]["history"]["evidence"]["high_or_critical"] == 1


def test_the_recorded_write_back_is_what_the_agent_smith_checkout_produces():
    """Skipped unless a checkout next to this repo has the hook; then the recording must match."""
    smith = live_agent_smith_projection()
    for call in RecordedProjection().calls:
        made = getattr(smith, call["function"])(*json.loads(json.dumps(call["args"])),
                                                **json.loads(json.dumps(call["kwargs"])))
        assert made == call["result"], call["function"]


def test_sarif_repository_that_cannot_be_a_frontmatter_value_is_left_out_not_refused(serve_http_module):
    convert = serve_http_module.sarif_to_notes

    def notes_for(provenance, **properties):
        log = sarif_log(result(properties={"noteId": "findings/x", **properties}))
        if provenance is not None:
            log["runs"][0]["versionControlProvenance"] = provenance
        return convert(log)[0]

    for provenance in (None, [], "x", [None], [{}], [{"repositoryUri": 7}], [{"repositoryUri": ""}],
                       [{"repositoryUri": "https://git.example/has space/x"}],
                       [{"repositoryUri": "https://git.example/a\nchange: sensitive"}]):
        assert "repo" not in notes_for(provenance), provenance
    assert notes_for([{"repositoryUri": "https://git.example/acme/x"}, {"repositoryUri": "other"}])["repo"] == (
        "https://git.example/acme/x")
    # properties.repo wins, and only a string counts
    assert notes_for([{"repositoryUri": "acme/run"}], repo="acme/result")["repo"] == "acme/result"
    assert notes_for([{"repositoryUri": "acme/run"}], repo=42)["repo"] == "acme/run"
    assert "repo" not in notes_for(None, repo=["acme/x"])
    for bad_asset in ("Payments", "../x", "", 3, None, ["a"]):
        assert "asset" not in notes_for(None, asset=bad_asset)
    assert notes_for(None, asset="payments-api")["asset"] == "payments-api"
    # nothing else about the note changes
    assert list(notes_for(None)) == ["id", "title", "tags", "text"]


def test_sarif_properties_repo_is_checked_like_a_notes_repo(service):
    log = sarif_log(result(properties={"noteId": "findings/good"}),
                    result(ruleId="x", properties={"noteId": "findings/bad", "repo": "acme/api\nchange: sensitive"}))
    with service.serve() as base_url:
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=log, expect_status=400)
    assert body["error"].startswith("note repo must be")
    assert [p for p in service.vault.rglob("*") if p.is_file()] == [] and service.builds == 0


# ───────────────────────────── rebuilds keep the assessment current ─────────────────────────────

def test_reindex_syncs_the_change_log_and_logs_the_transition(service):
    write_asset(service.vault, last_test=days_ago(30))
    with service.serve() as base_url:
        request_json(f"{base_url}/reindex", method="POST")
        assert service.lines == ["assets: payments-api: assured (first assessment)"]
        write_change(service.vault, "auth-rework", change="sensitive", lines=300, day=days_ago(1))
        request_json(f"{base_url}/reindex", method="POST")
        assert service.change_rows() == [("changes/auth-rework.md", "acme/payments-api", "sensitive", 300, days_ago(1))]
        assert len(service.lines) == 2 and service.lines[1].startswith(
            "assets: payments-api: assured -> due: A significant change has invalidated most of the earlier evidence.")
        _, health = request_json(f"{base_url}/health")
        assert health["assets"] == {"count": 1, "scan_requested": 1, "invalid": 0}


def test_watcher_rebuild_syncs_the_change_log(tmp_path, serve_http_module):
    (tmp_path / "vault").mkdir()
    write_asset(tmp_path / "vault", last_test=days_ago(30))
    svc = Service(serve_http_module, tmp_path, watch=True)
    assert svc.builds == 1 and svc.lines == ["assets: payments-api: assured (first assessment)"]   # startup build
    note = write_change(svc.vault, "pr-1", change="sensitive", lines=50)
    assert svc.settle() == [False, True]
    # the watcher's own rebuild put the event in the log and reported the new status
    assert svc.change_rows() == [("changes/pr-1.md", "acme/payments-api", "sensitive", 50, "2026-12-08")]
    assert len(svc.lines) == 2 and svc.lines[1].startswith("assets: payments-api: assured -> due: ")

    note.unlink()                      # the watcher indexes the deletion; the event stays
    assert svc.settle() == [False, True]
    entry = svc.state.refresh_assets()["assets"][0]
    assert entry["change_load"]["events"] == 1 and entry["change_load"]["untested"] == 3.0
    assert svc.watch_lines == ["watch: reindexed 1 files", "watch: reindexed 2 files", "watch: reindexed 1 files"]
    assert len(svc.lines) == 2
    svc.state.close()


def test_events_and_status_survive_a_restart_and_a_full_rebuild(service):
    write_asset(service.vault, last_test=days_ago(30), body="# Payments API\n\nOwned by the payments team.")
    with service.serve() as base_url:
        request_json(f"{base_url}/ingest", method="POST", payload={"notes": [change_note(change="code", lines=50)]})
        _, first = request_json(f"{base_url}/assets")
    since = first["assets"][0]["status"]["status_since"]
    assert first["assets"][0]["change_load"]["events"] == 1
    (service.vault / "changes" / "payments-api" / "pr-412.md").unlink()

    R.build(service.vault, service.db, "fake", {".md"}, service.vault / "models", log=lambda *a: None,
            reranker="none", full=True, embedder=service.fake)       # the index db is written anew
    service.now = NOW + timedelta(days=2)
    service.lines.clear()
    service.state = service.start()                                 # a new process, as far as state goes
    with service.serve() as base_url:
        _, second = request_json(f"{base_url}/assets")
        _, listing = request_json(f"{base_url}/list")
    entry = second["assets"][0]
    assert entry["change_load"] == {"untested": 1.0, "last_7_days": 1.0, "last_30_days": 1.0, "events": 1}
    assert entry["status"]["status_since"] == since
    assert [note["path"] for note in listing["notes"]] == ["assets/payments-api.md"]    # the note itself is gone
    assert service.lines == []


def test_startup_without_a_rebuild_still_catches_up_on_status(service):
    write_asset(service.vault, last_test=days_ago(300), body="# Payments API\n\nOwned by the payments team.")
    seed_index(service.vault, service.db, fake=service.fake)
    service.state.close()
    service.state = service.start()
    assert service.lines == ["assets: payments-api: assured (first assessment)"]
    service.state.close()

    service.now = NOW + timedelta(days=200)          # 500 days by now; nobody rebuilt in between
    builds = service.builds
    service.state = service.start()
    assert service.builds == builds and service.state.ready
    assert service.lines[1:] == [
        "assets: payments-api: assured -> due: Evidence confidence is 42%, below the 50% this tier needs."]
    service.state.close()


# ───────────────────────────── failures stay inside the assessment layer ─────────────────────────────

def test_assessment_failure_breaks_neither_ingest_nor_reindex_nor_search(service, monkeypatch):
    write_asset(service.vault)

    def boom():
        raise RuntimeError("assessment\nexploded")

    monkeypatch.setattr(service.state.assets, "refresh", boom)
    service.lines.clear()
    with service.serve() as base_url:
        _, ingested = request_json(f"{base_url}/ingest", method="POST", payload={"notes": [
            change_note(change="sensitive", lines=10)]})
        assert ingested["ingested"] == 1 and ingested["ready"] is True
        _, reindexed = request_json(f"{base_url}/reindex", method="POST")
        assert reindexed["meta"]["files"] == 2
        _, search = request_json(f"{base_url}/search?q=login&mode=keyword")
        assert search["results"][0]["path"] == "changes/payments-api/pr-412.md"
        _, failed = request_json(f"{base_url}/assets", expect_status=500)
        assert failed == {"error": "assessment failed"}
        request_json(f"{base_url}/assets/payments-api", expect_status=500)
        _, health = request_json(f"{base_url}/health")
        assert health["ready"] is True
    assert service.lines == ["assets: assessment failed: RuntimeError: assessment exploded"] * 4


def test_absurd_constants_are_refused_and_assets_stays_strict_json(service):
    write_asset(service.vault, last_test=days_ago(30))
    for i in range(2):
        write_change(service.vault, f"pr-{i}", lines=800, day=days_ago(2))
    (service.vault / "assets" / "_config.md").write_text("---\nweight_code: 1e308\n---\n")
    with service.serve() as base_url:
        status, assets = raw_get(base_url, "/assets")           # raw_get refuses Infinity and NaN
        assert status == 200 and assets["assets"][0]["change_load"]["untested"] == 8.0
        assert assets["constants"]["weight_code"] == 1.0
        assert assets["warnings"] == [
            "assets/_config.md: weight_code must be between 0.000001 and 1000000, or 0; keeping 1"]
        status, detail = raw_get(base_url, "/assets/payments-api")
        assert status == 200 and [e["units"] for e in detail["change_events"]] == [4.0, 4.0]


def test_a_report_json_cannot_hold_is_a_500_not_a_200(service, monkeypatch):
    write_asset(service.vault, last_test=days_ago(10))
    working = service.state.assets.refresh

    def refresh():
        report = working()
        report["assets"][0]["change_load"]["untested"] = float("inf")
        return report

    monkeypatch.setattr(service.state.assets, "refresh", refresh)
    service.lines.clear()
    with service.serve() as base_url:
        for path in ("/assets", "/assets/payments-api"):
            assert raw_get(base_url, path) == (500, {"error": "assessment failed"})
    assert service.lines == ["assets: payments-api: assured (first assessment)"] + [
        "assets: assessment failed: the report holds a number that is not finite"] * 2


def test_watcher_survives_an_assessment_failure(tmp_path, serve_http_module, monkeypatch):
    (tmp_path / "vault").mkdir()
    (tmp_path / "vault" / "guide.md").write_text("# Guide\n\nExisting indexed note about marmots.\n")
    svc = Service(serve_http_module, tmp_path, watch=True)
    monkeypatch.setattr(svc.state.assets, "refresh", lambda: 1 / 0)
    (svc.vault / "new.md").write_text("# New\n\nA note about zebrafish.\n")
    assert svc.settle() == [False, True]
    with svc.serve() as base_url:
        _, hit = request_json(f"{base_url}/search?q=zebrafish&mode=keyword")
    assert [r["path"] for r in hit["results"]] == ["new.md"]
    assert svc.state.watcher.failed_at is None and svc.watch_lines[-1] == "watch: reindexed 2 files"
    assert svc.lines == ["assets: assessment failed: ZeroDivisionError: division by zero"]


def test_corrupt_state_file_does_not_break_ingest(service):
    write_asset(service.vault, last_test=days_ago(30))
    service.state_file.write_bytes(b"\x00garbage, not sqlite\x00" * 100)
    with service.serve() as base_url:
        _, body = request_json(f"{base_url}/ingest", method="POST", payload={"notes": [change_note(change="code", lines=50)]})
        assert body["ingested"] == 1
        _, assets = request_json(f"{base_url}/assets")
    assert assets["assets"][0]["change_load"]["events"] == 1 and assets["warnings"] == []
    assert len(list(service.state_file.parent.glob("idx.state.sqlite.corrupt-*"))) == 1
    assert service.lines[0].startswith("assets: state file unusable, moved to idx.state.sqlite.corrupt-")
    assert service.change_rows() == [("changes/payments-api/pr-412.md", "acme/payments-api", "code", 50, "2026-12-08")]


def test_a_bad_asset_file_does_not_break_ingest_or_the_other_assets(service):
    write_asset(service.vault, "good", last_test=days_ago(30))
    (service.vault / "assets" / "bad.md").write_bytes(b"---\nreach: [\xff\xfe\n: : :\n---\n\x00")
    (service.vault / "assets" / "_config.md").write_bytes(b"---\nhalf_life_days: \xff\n---\n")
    with service.serve() as base_url:
        request_json(f"{base_url}/ingest", method="POST", payload={"notes": [change_note(change="code")]})
        _, assets = request_json(f"{base_url}/assets")
    assert [(a["asset"], a["valid"]) for a in assets["assets"]] == [("good", True), ("bad", False)]
    assert assets["constants"]["half_life_days"] == 540.0
    assert assets["warnings"][0].startswith("assets/_config.md: half_life_days must be a number above 0")


# ───────────────────────────── what search can see of an asset ─────────────────────────────

def test_asset_answers_are_not_searchable_but_the_body_is(service):
    write_asset(service.vault, last_test=days_ago(30), name="Payments API", extra=("tags: [asset, tier-one]",),
                body="# Payments API\n\nOwned by the payments team. Handles marmot transfers.")
    with service.serve() as base_url:
        request_json(f"{base_url}/reindex", method="POST")
        _, body_hit = request_json(f"{base_url}/search?q=marmot&mode=keyword&tags=asset")
        assert [r["path"] for r in body_hit["results"]] == ["assets/payments-api.md"]
        assert body_hit["results"][0]["tags"] == "asset tier-one"
        for answer in ("inetauth", "weekly", "clean", "last_test", "repos", "acme"):
            _, miss = request_json(f"{base_url}/search?q={answer}&mode=keyword")
            assert miss["results"] == [], answer


def test_asset_file_with_a_bom_leaks_its_answers_into_search_and_says_so(service):
    path = write_asset(service.vault, last_test=days_ago(30), body="# Payments API\n\nHandles marmot transfers.")
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    with service.serve() as base_url:
        request_json(f"{base_url}/reindex", method="POST")
        _, leak = request_json(f"{base_url}/search?q=inetauth&mode=keyword")
        assert [r["path"] for r in leak["results"]] == ["assets/payments-api.md"]
        _, assets = request_json(f"{base_url}/assets")
    entry = assets["assets"][0]
    assert entry["valid"] is True and len(entry["warnings"]) == 1 and "show up in search" in entry["warnings"][0]
