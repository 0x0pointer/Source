import hashlib
import http.client
import json
import urllib.error
import urllib.request

import pytest

import source_rag as R
from test_http_service import (
    FakeEmbedder,
    build_service_state,
    request_json,
    running_server,
    seed_index,
    serve_http_module,  # noqa: F401  (pytest fixture)
)


def sarif_log(*results, driver=None, version="2.1.0"):
    return {
        "version": version,
        "runs": [{"tool": {"driver": driver or {"name": "agent-smith"}}, "results": list(results)}],
    }


def result(**overrides):
    base = {"ruleId": "ssrf", "level": "error", "message": {"text": "SSRF on the admin endpoint."}}
    base.update(overrides)
    return base


def post_raw(url, body: bytes, content_type):
    headers = {} if content_type is None else {"Content-Type": content_type}
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def sha12(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# ───────────────────────────── conversion ─────────────────────────────

def test_note_id_from_properties_is_used_verbatim(serve_http_module):
    notes = serve_http_module.sarif_to_notes(
        sarif_log(result(properties={"noteId": "findings/host-1"}))
    )
    assert [note["id"] for note in notes] == ["findings/host-1"]


def test_invalid_note_id_is_left_for_the_note_id_rules(tmp_path, serve_http_module):
    notes = serve_http_module.sarif_to_notes(sarif_log(result(properties={"noteId": "../escape"})))
    assert notes[0]["id"] == "../escape"
    with pytest.raises(ValueError, match="invalid note id"):
        serve_http_module.validate_notes(notes, tmp_path)

    empty = serve_http_module.sarif_to_notes(sarif_log(result(properties={"noteId": ""})))
    with pytest.raises(ValueError, match="non-empty"):
        serve_http_module.validate_notes(empty, tmp_path)


def test_hashed_id_prefers_guid_then_fingerprints_then_content(serve_http_module):
    convert = serve_http_module.sarif_to_notes
    driver = {"name": "Semgrep OSS", "version": "1.2"}

    by_guid = convert(sarif_log(result(guid="abc-123", ruleId="Python/SSRF Check"), driver=driver))
    assert by_guid[0]["id"] == f"sarif/semgrep-oss/python-ssrf-check-{sha12('abc-123')}"

    prints = {"b": "2", "a": "1"}
    by_print = convert(sarif_log(result(partialFingerprints=prints), driver=driver))
    expected = json.dumps({"partialFingerprints": prints}, sort_keys=True)
    assert by_print[0]["id"] == f"sarif/semgrep-oss/ssrf-{sha12(expected)}"
    reordered = convert(sarif_log(result(partialFingerprints={"a": "1", "b": "2"}), driver=driver))
    assert reordered[0]["id"] == by_print[0]["id"]

    location = {"physicalLocation": {"artifactLocation": {"uri": "app/admin.py"}, "region": {"startLine": 42}}}
    by_content = convert(sarif_log(result(locations=[location]), driver=driver))
    identity = "ssrf\nSSRF on the admin endpoint.\napp/admin.py:42"
    assert by_content[0]["id"] == f"sarif/semgrep-oss/ssrf-{sha12(identity)}"

    bare = convert(sarif_log({"message": {"text": "hello"}}, driver=driver))
    assert bare[0]["id"] == f"sarif/semgrep-oss/result-{sha12(chr(10) + 'hello' + chr(10) + ':')}"


def test_hashed_id_is_stable_and_distinguishes_results(tmp_path, serve_http_module):
    convert = serve_http_module.sarif_to_notes
    first = convert(sarif_log(result()))[0]["id"]
    assert convert(sarif_log(result()))[0]["id"] == first
    assert convert(sarif_log(result(level="note")))[0]["id"] == first
    assert convert(sarif_log(result(message={"text": "Different."})))[0]["id"] != first
    serve_http_module.note_path_for_id(tmp_path, first)


def test_slugs_never_escape_or_hide(tmp_path, serve_http_module):
    notes = serve_http_module.sarif_to_notes(sarif_log(
        result(ruleId="../../etc/passwd"),
        result(ruleId=".hidden", message={"text": "two"}),
        result(ruleId="///", message={"text": "three"}),
        result(ruleId="x" * 500, message={"text": "four"}),
        driver={"name": "../Evil Tool"},
    ))
    ids = [note["id"] for note in notes]
    assert ids[0].startswith("sarif/evil-tool/etc-passwd-")
    assert ids[1].startswith("sarif/evil-tool/hidden-")
    assert ids[2].startswith("sarif/evil-tool/result-")
    assert len(ids[3].split("/")[-1]) <= serve_http_module.MAX_SLUG_CHARS + 13
    validated = serve_http_module.validate_notes(notes, tmp_path.resolve())
    for path, _ in validated:
        assert path.is_relative_to(tmp_path.resolve() / "sarif" / "evil-tool")

    dotted = serve_http_module.sarif_to_notes(sarif_log(result(), driver={"name": "..."}))
    assert dotted[0]["id"].startswith("sarif/tool/ssrf-")


def test_title_fallbacks(serve_http_module):
    convert = serve_http_module.sarif_to_notes
    rules = [
        {"id": "other", "shortDescription": {"text": "Other rule"}},
        {"id": "ssrf", "name": "SsrfRule", "shortDescription": {"text": "Server-side\n request   forgery"}},
        {"id": "named", "name": "NamedOnly"},
    ]
    driver = {"name": "agent-smith", "rules": rules}

    def title(res, drv=driver):
        return convert(sarif_log(res, driver=drv))[0]["title"]

    assert title(result(properties={"title": "  Explicit\ntitle "})) == "Explicit title"
    assert title(result()) == "Server-side request forgery"
    assert title(result(ruleId="whatever", ruleIndex=0)) == "Other rule"
    assert title(result(ruleId="ssrf", ruleIndex=99)) == "Server-side request forgery"
    assert title(result(ruleId="ssrf", ruleIndex=True)) == "Server-side request forgery"
    assert title(result(ruleId="named")) == "NamedOnly"
    assert title(result(ruleId="unknown", message={"text": "\nFirst line.\nSecond line."})) == "First line."
    assert title({"ruleId": "only-md", "message": {"markdown": "**bold** finding"}}) == "only-md"
    assert title({"message": {"markdown": "**bold** finding\nmore"}}) == "**bold** finding"
    assert title(result(properties={"title": 7}, ruleId="unknown")) == "SSRF on the admin endpoint."
    long_title = title(result(properties={"title": "word " * 100}))
    assert len(long_title) <= 160 and long_title.startswith("word word")

    by_index_only = convert(sarif_log({"ruleIndex": 2, "message": {"text": "x"}}, driver=driver))[0]
    assert by_index_only["title"] == "NamedOnly"
    assert by_index_only["id"].startswith("sarif/agent-smith/named-")
    assert "- Rule: named" in by_index_only["text"]


def test_tag_slugging_and_defaults(serve_http_module):
    convert = serve_http_module.sarif_to_notes

    def tags(res, driver=None):
        return convert(sarif_log(res, driver=driver))[0]["tags"]

    assert tags(result(properties={"tags": ["security/CWE-918", "finding", "finding", " ", "!!", 5, "a b"]})) == [
        "security-CWE-918", "finding", "a-b", "sarif",
    ]
    assert tags(result(properties={"tags": ["sarif", "x"]})) == ["sarif", "x"]
    assert tags(result(), driver={"name": "Semgrep.Pro"}) == ["semgrep-pro", "error", "sarif"]
    assert tags({"message": {"text": "x"}}) == ["agent-smith", "warning", "sarif"]
    assert tags(result(properties={"tags": "not-a-list"})) == ["agent-smith", "error", "sarif"]
    assert tags(result(properties="nope", level=3)) == ["agent-smith", "warning", "sarif"]
    for tag in tags(result(properties={"tags": ["ok", "we]ird, tag"]})):
        assert serve_http_module.valid_tag(tag)


def test_body_layout_snippet_and_rule_help(serve_http_module):
    log = sarif_log(
        {
            "ruleId": "ssrf",
            "level": "error",
            "message": {"text": "plain text", "markdown": "SSRF on the **admin** endpoint."},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": "app/admin.py"},
                        "region": {"startLine": 42, "snippet": {"text": "requests.get(url)\n"}},
                    },
                    "logicalLocations": [{"fullyQualifiedName": "app.admin.fetch"}, {"name": "ignored"}],
                },
                {"physicalLocation": {"artifactLocation": {"uri": "https://acme.test/admin"}}},
                {
                    "physicalLocation": {"region": {"snippet": {"text": "```\ninner ```` fence\n```"}}},
                },
                "not-a-location",
            ],
            "properties": {"severity": "critical", "cve": "CVE-2026-0001", "unknown": {"x": 1}},
            "somethingElse": [1, 2, 3],
        },
        driver={
            "name": "agent-smith",
            "version": "0.9.0",
            "rules": [{"id": "ssrf", "help": {"text": "plain help", "markdown": "Validate **outbound** URLs."},
                       "fullDescription": {"text": "full"}}],
        },
    )
    [note] = serve_http_module.sarif_to_notes(log)
    assert note["text"] == (
        "- Tool: agent-smith 0.9.0\n"
        "- Rule: ssrf\n"
        "- Level: error\n"
        "- Severity: critical\n"
        "- CVE: CVE-2026-0001\n"
        "- Location: app/admin.py:42\n"
        "- Location: app.admin.fetch\n"
        "- Location: https://acme.test/admin\n"
        "\n"
        "SSRF on the **admin** endpoint.\n"
        "\n"
        "## Snippet\n"
        "\n"
        "```\n"
        "requests.get(url)\n"
        "```\n"
        "\n"
        "`````\n"
        "```\n"
        "inner ```` fence\n"
        "```\n"
        "`````\n"
        "\n"
        "## Rule\n"
        "\n"
        "Validate **outbound** URLs."
    )


def test_body_minimal_and_optional_fields_with_wrong_types_are_ignored(serve_http_module):
    [note] = serve_http_module.sarif_to_notes(sarif_log({"message": {"text": "Just a message."}}))
    assert note["text"] == "- Tool: agent-smith\n- Level: warning\n\nJust a message."

    [note] = serve_http_module.sarif_to_notes(sarif_log(
        {
            "ruleId": 12,
            "ruleIndex": "0",
            "level": ["error"],
            "guid": 5,
            "fingerprints": [],
            "partialFingerprints": "x",
            "message": {"text": "Still fine.", "markdown": 3},
            "locations": {"physicalLocation": {}},
            "properties": {"severity": 9, "cve": "", "tags": [None], "title": [], "noteId": 4},
        },
        driver={"name": "agent-smith", "version": 2, "rules": "nope"},
    ))
    assert note["text"] == "- Tool: agent-smith\n- Level: warning\n\nStill fine."
    assert note["title"] == "Still fine."
    assert note["tags"] == ["agent-smith", "warning", "sarif"]
    assert note["id"].startswith("sarif/agent-smith/result-")

    [note] = serve_http_module.sarif_to_notes(sarif_log(result(
        locations=[{"physicalLocation": {"artifactLocation": {"uri": "a.py\n# injected"}, "region": {"startLine": "7"}}}],
        properties={"severity": "high\n# injected"},
    )))
    assert "- Location: a.py # injected\n" in note["text"]
    assert "- Severity: high # injected\n" in note["text"]
    assert "\n# injected" not in note["text"]


def test_rule_section_falls_back_and_is_skipped_when_same_as_message(serve_http_module):
    convert = serve_http_module.sarif_to_notes
    same = convert(sarif_log(result(), driver={
        "name": "t", "rules": [{"id": "ssrf", "help": {"text": "SSRF on the admin endpoint.\n"}}],
    }))[0]
    assert "## Rule" not in same["text"]

    help_text = convert(sarif_log(result(), driver={
        "name": "t", "rules": [{"id": "ssrf", "help": {"text": "Help text."}, "fullDescription": {"text": "Full."}}],
    }))[0]
    assert help_text["text"].endswith("## Rule\n\nHelp text.")

    full = convert(sarif_log(result(), driver={
        "name": "t", "rules": [{"id": "ssrf", "fullDescription": {"text": "Full."}}],
    }))[0]
    assert full["text"].endswith("## Rule\n\nFull.")


def test_results_from_all_runs_are_converted(serve_http_module):
    log = {
        "version": "2.1.0",
        "runs": [
            {"tool": {"driver": {"name": "one"}}, "results": [result()]},
            {"tool": {"driver": {"name": "two"}}},
            {"tool": {"driver": {"name": "three"}}, "results": [result(), result(message={"text": "b"})]},
        ],
    }
    notes = serve_http_module.sarif_to_notes(log)
    assert [note["id"].split("/")[1] for note in notes] == ["one", "three", "three"]


@pytest.mark.parametrize("log", [
    {"runs": [{"tool": {"driver": {"name": "t"}}, "results": [{"message": {"text": "x"}}]}]},
    sarif_log(result(), version="2.0.0"),
    sarif_log(result(), version=2.1),
    {"version": "2.1.0", "runs": []},
    {"version": "2.1.0", "runs": {}},
    {"version": "2.1.0", "runs": ["nope"]},
    {"version": "2.1.0", "runs": [{"results": [{"message": {"text": "x"}}]}]},
    {"version": "2.1.0", "runs": [{"tool": "x", "results": [{"message": {"text": "x"}}]}]},
    sarif_log(result(), driver={"name": ""}),
    sarif_log(result(), driver={"name": 7}),
    sarif_log(),
    {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "t"}}, "results": "nope"}]},
    sarif_log("not-an-object"),
    sarif_log({"ruleId": "x"}),
    sarif_log({"ruleId": "x", "message": "text"}),
    sarif_log({"ruleId": "x", "message": {"text": "   "}}),
    sarif_log({"ruleId": "x", "message": {"text": 5, "markdown": None}}),
    sarif_log(*[{"message": {"text": f"finding {i}"}} for i in range(101)]),
])
def test_invalid_sarif_raises_value_error(serve_http_module, log):
    with pytest.raises(ValueError):
        serve_http_module.sarif_to_notes(log)


def test_result_limit_spans_runs(serve_http_module):
    def run(start, count):
        return {"tool": {"driver": {"name": "t"}},
                "results": [{"message": {"text": f"finding {i}"}} for i in range(start, start + count)]}

    ok = {"version": "2.1.0", "runs": [run(0, 60), run(60, 40)]}
    assert len(serve_http_module.sarif_to_notes(ok)) == serve_http_module.MAX_NOTES
    with pytest.raises(ValueError, match="too many results"):
        serve_http_module.sarif_to_notes({"version": "2.1.0", "runs": [run(0, 60), run(60, 41)]})


def test_parse_ingest_payload_picks_the_shape(serve_http_module):
    parse = serve_http_module.parse_ingest_payload
    note = {"id": "a", "title": "A", "text": "x"}
    assert parse({"notes": [note]}) == ("notes", [note])
    fmt, notes = parse(sarif_log(result()))
    assert fmt == "sarif" and len(notes) == 1
    with pytest.raises(ValueError, match="not both"):
        parse({**sarif_log(result()), "notes": [note]})
    # the shape of "notes" itself is checked by validate_notes()
    assert parse({"version": "2.1.0"}) == ("notes", None)
    with pytest.raises(ValueError, match="notes must be a list"):
        serve_http_module.validate_notes(None, None)


# ───────────────────────────── HTTP: /ingest ─────────────────────────────

def test_sarif_ingest_end_to_end_then_search(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    db = tmp_path / "idx.sqlite"
    state = build_service_state(serve_http_module, vault, db)
    log = sarif_log(
        result(
            properties={"noteId": "findings/host-1", "title": "Host 1", "tags": ["finding", "critical"]},
            locations=[{"physicalLocation": {"artifactLocation": {"uri": "https://acme.test/admin"}}}],
        ),
        result(ruleId="xss", message={"text": "Reflected XSS in the search box."}),
    )

    with running_server(serve_http_module, state) as base_url:
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=log)
        assert body["ingested"] == 2
        assert body["format"] == "sarif"
        assert body["ready"] is True
        assert body["meta"]["files"] == 2

        assert (vault / "findings" / "host-1.md").read_text() == (
            "---\n"
            "tags: [finding, critical, sarif]\n"
            "---\n"
            "# Host 1\n\n"
            "- Tool: agent-smith\n"
            "- Rule: ssrf\n"
            "- Level: error\n"
            "- Location: https://acme.test/admin\n"
            "\n"
            "SSRF on the admin endpoint.\n"
        )
        [hashed] = list((vault / "sarif" / "agent-smith").glob("xss-*.md"))
        assert hashed.read_text().startswith("---\ntags: [agent-smith, error, sarif]\n---\n# Reflected XSS")

        _, search = request_json(f"{base_url}/search?q=SSRF&mode=keyword")
        assert search["results"][0]["path"] == "findings/host-1.md"
        _, tagged = request_json(f"{base_url}/search?q=XSS&mode=keyword&tags=sarif")
        assert tagged["results"][0]["path"] == f"sarif/agent-smith/{hashed.name}"

        # Re-posting the same log upserts the same files.
        _, again = request_json(f"{base_url}/ingest", method="POST", payload=log)
        assert again["ingested"] == 2
        _, listing = request_json(f"{base_url}/list")
        assert len(listing["notes"]) == 2


def test_sarif_media_type_is_accepted_for_both_shapes(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    state = build_service_state(serve_http_module, vault, tmp_path / "idx.sqlite")

    with running_server(serve_http_module, state) as base_url:
        log = sarif_log(result(properties={"noteId": "findings/a"}))
        status, body = post_raw(f"{base_url}/ingest", json.dumps(log).encode(),
                                "Application/SARIF+JSON; charset=utf-8")
        assert status == 200 and body["format"] == "sarif"
        assert (vault / "findings" / "a.md").exists()

        status, _ = post_raw(f"{base_url}/ingest", json.dumps(log).encode(), "application/xml")
        assert status == 415
        status, _ = post_raw(f"{base_url}/ingest", json.dumps(log).encode(), None)
        assert status == 415


def test_notes_shape_still_works_and_reports_format(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    state = build_service_state(serve_http_module, vault, tmp_path / "idx.sqlite")

    with running_server(serve_http_module, state) as base_url:
        _, body = request_json(
            f"{base_url}/ingest",
            method="POST",
            payload={"notes": [{"id": "digests/week-1", "title": "Week 1", "text": "Free-form *Markdown* digest."}]},
        )
        assert body["ingested"] == 1
        assert body["format"] == "notes"
        assert (vault / "digests" / "week-1.md").read_text() == "# Week 1\n\nFree-form *Markdown* digest.\n"


def test_invalid_sarif_requests_return_400_and_write_nothing(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    db = tmp_path / "idx.sqlite"
    build_calls = []

    def builder(*args, **kwargs):
        build_calls.append(args)
        return {"files": 0, "chunks": 0}

    state = serve_http_module.ServiceState(vault=vault, db_path=db, builder=builder)
    good = result(properties={"noteId": "findings/good"})
    note = {"id": "plain", "title": "Plain", "text": "x"}
    bad_bodies = [
        {**sarif_log(good), "notes": [note]},
        sarif_log(good, version="2.0.0"),
        {"runs": [{"tool": {"driver": {"name": "t"}}, "results": [good]}]},
        {"version": "2.1.0", "runs": []},
        {"version": "2.1.0", "runs": "x"},
        {"version": "2.1.0", "runs": [{"tool": {"driver": {}}, "results": [good]}]},
        sarif_log(),
        sarif_log(*[{"message": {"text": f"finding {i}"}} for i in range(101)]),
        # all-or-nothing: one valid result next to a broken one
        sarif_log(good, {"ruleId": "x"}),
        sarif_log(good, {"ruleId": "x", "message": {"text": ""}}),
        sarif_log(good, "nope"),
        sarif_log(good, result(properties={"noteId": "../escape"})),
        sarif_log(good, result(properties={"noteId": ".hidden/x"})),
        sarif_log(good, result(properties={"noteId": ""})),
        sarif_log(good, good),
        sarif_log(result(), result()),
    ]

    with running_server(serve_http_module, state) as base_url:
        for body in bad_bodies:
            status, payload = request_json(f"{base_url}/ingest", method="POST", payload=body, expect_status=400)
            assert payload["error"]

    assert build_calls == []
    assert [p for p in vault.rglob("*") if p.is_file()] == []
    assert not (tmp_path / "escape.md").exists()


# ───────────────────────────── HTTP: /reindex ─────────────────────────────

def test_reindex_picks_up_files_dropped_into_the_vault(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "guide.md").write_text("# Guide\n\nExisting indexed note.\n")
    db = tmp_path / "idx.sqlite"
    fake = FakeEmbedder()
    seed_index(vault, db, fake=fake)
    state = build_service_state(serve_http_module, vault, db, fake=fake, instance="eng-a")

    with running_server(serve_http_module, state) as base_url:
        (vault / "brain").mkdir()
        (vault / "brain" / "scratch.md").write_text(
            "no heading, no frontmatter, just a loose thought about zebrafish\n"
        )
        _, miss = request_json(f"{base_url}/search?q=zebrafish&mode=keyword")
        assert miss["results"] == []

        # no body and no Content-Length at all
        conn = http.client.HTTPConnection("127.0.0.1", int(base_url.rsplit(":", 1)[1]), timeout=5)
        conn.putrequest("POST", "/reindex")
        conn.endheaders()
        resp = conn.getresponse()
        body = json.loads(resp.read().decode())
        conn.close()
        assert resp.status == 200
        assert body["ready"] is True
        assert body["instance"] == "eng-a"
        assert body["meta"]["files"] == 2
        assert "ingested" not in body

        _, hit = request_json(f"{base_url}/search?q=zebrafish&mode=keyword")
        assert hit["results"][0]["path"] == "brain/scratch.md"

        # a body is tolerated and ignored, whatever its type
        (vault / "later.md").write_text("another loose note about quokkas\n")
        status, body = post_raw(f"{base_url}/reindex", b"ignored, not json", "text/plain")
        assert status == 200 and body["meta"]["files"] == 3
        _, hit = request_json(f"{base_url}/search?q=quokkas&mode=keyword")
        assert hit["results"][0]["path"] == "later.md"

        (vault / "later.md").unlink()
        status, body = post_raw(f"{base_url}/reindex", b"{}", "application/json")
        assert status == 200 and body["meta"]["files"] == 2

        oversized = b"x" * (serve_http_module.MAX_BODY_BYTES + 1)
        status, _ = post_raw(f"{base_url}/reindex", oversized, "text/plain")
        assert status == 413

        request_json(f"{base_url}/reindex", expect_status=404)
        request_json(f"{base_url}/nope", method="POST", payload={}, expect_status=404)


def test_reindex_builds_the_first_index_on_an_instance_that_is_not_ready(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.txt.md").write_text("plain words about capybaras\n")
    state = build_service_state(serve_http_module, vault, tmp_path / "idx.sqlite")

    with running_server(serve_http_module, state) as base_url:
        _, health = request_json(f"{base_url}/health")
        assert health["ready"] is False
        _, body = request_json(f"{base_url}/reindex", method="POST", payload={})
        assert body["ready"] is True
        _, hit = request_json(f"{base_url}/search?q=capybaras&mode=keyword")
        assert hit["results"][0]["path"] == "note.txt.md"


def test_reindex_on_empty_vault_builds_an_empty_index(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    state = build_service_state(serve_http_module, vault, tmp_path / "idx.sqlite")

    with running_server(serve_http_module, state) as base_url:
        _, body = request_json(f"{base_url}/reindex", method="POST", payload={})
        assert body["ready"] is True
        assert body["meta"]["files"] == 0 and body["meta"]["chunks"] == 0

        _, search = request_json(f"{base_url}/search?q=axolotls&mode=keyword")
        assert search["results"] == []

        (vault / "note.md").write_text("now there is something about axolotls\n")
        _, body = request_json(f"{base_url}/reindex", method="POST", payload={})
        assert body["meta"]["files"] == 1


def test_reindex_without_a_vault_folder_returns_409_and_server_survives(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("something about axolotls\n")
    state = build_service_state(serve_http_module, vault, tmp_path / "idx.sqlite")

    with running_server(serve_http_module, state) as base_url:
        request_json(f"{base_url}/reindex", method="POST", payload={})
        (vault / "note.md").unlink()
        vault.rmdir()
        _, body = request_json(f"{base_url}/reindex", method="POST", payload={}, expect_status=409)
        assert body == {"error": "vault is not a directory"}

        # still serving, with the index it had
        _, search = request_json(f"{base_url}/search?q=axolotls&mode=keyword")
        assert search["results"][0]["path"] == "note.md"

        vault.mkdir()
        (vault / "back.md").write_text("now about ibexes\n")
        _, body = request_json(f"{base_url}/reindex", method="POST", payload={})
        assert body["meta"]["files"] == 1


def test_system_exit_from_builder_does_not_kill_the_server(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "guide.md").write_text("# Guide\n\nExisting indexed note.\n")
    db = tmp_path / "idx.sqlite"
    fake = FakeEmbedder()
    seed_index(vault, db, fake=fake)

    def exiting_builder(*args, **kwargs):
        raise SystemExit("boom")

    state = serve_http_module.ServiceState(
        vault=vault,
        db_path=db,
        builder=exiting_builder,
        index_factory=lambda path: R.Index(path, embedder=fake),
        reranker="none",
    )

    with running_server(serve_http_module, state) as base_url:
        _, body = request_json(f"{base_url}/reindex", method="POST", payload={}, expect_status=500)
        assert body == {"error": "rebuild failed"}
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=sarif_log(result()), expect_status=500)
        assert body == {"error": "rebuild failed"}
        request_json(
            f"{base_url}/ingest",
            method="POST",
            payload={"notes": [{"id": "new", "title": "New", "text": "fresh"}]},
            expect_status=500,
        )

        # still serving, old index intact
        _, health = request_json(f"{base_url}/health")
        assert health["ready"] is True
        _, search = request_json(f"{base_url}/search?q=Existing&mode=keyword")
        assert search["results"][0]["path"] == "guide.md"


def test_ingest_with_no_indexable_extension_writes_the_note_into_an_empty_index(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    fake = FakeEmbedder()

    def builder(selected_vault, selected_db, model, exts, cache_dir, *, log, reranker, full=False):
        return R.build(selected_vault, selected_db, model, exts, cache_dir,
                       log=log, reranker="none", full=full, embedder=fake)

    state = serve_http_module.ServiceState(
        vault=vault,
        db_path=tmp_path / "idx.sqlite",
        builder=builder,
        index_factory=lambda path: R.Index(path, embedder=fake),
        reranker="none",
        exts={".txt"},
    )

    with running_server(serve_http_module, state) as base_url:
        # the note is a .md file; this instance indexes .txt only, so the build finds nothing
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=sarif_log(result()))
        assert body["ingested"] == 1
        assert body["meta"]["files"] == 0
        assert len(list(vault.rglob("*.md"))) == 1
        _, health = request_json(f"{base_url}/health")
        assert health["ready"] is True


# ───────────────────────────── review regressions ─────────────────────────────

@pytest.mark.parametrize("tool", ["env", "ENV", "venv", "node_modules", "site-packages", "__pycache__"])
def test_tool_named_like_a_skipped_directory_is_still_indexed(tmp_path, serve_http_module, tool):
    vault = tmp_path / "vault"
    vault.mkdir()
    state = build_service_state(serve_http_module, vault, tmp_path / "idx.sqlite")

    with running_server(serve_http_module, state) as base_url:
        log = sarif_log(result(message={"text": "Pangolin finding."}), driver={"name": tool})
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=log)
        assert body["ingested"] == 1 and body["meta"]["files"] == 1
        _, hit = request_json(f"{base_url}/search?q=Pangolin&mode=keyword")
        assert hit["results"][0]["path"].startswith(f"sarif/tool-{tool.lower()}/ssrf-")
        # the fallback tag keeps the plain tool slug
        _, tagged = request_json(f"{base_url}/search?q=Pangolin&mode=keyword&tags={tool.lower()}")
        assert len(tagged["results"]) == 1


def test_note_ids_inside_skipped_directories_are_rejected(tmp_path, serve_http_module):
    path_for = serve_http_module.note_path_for_id
    for bad in ["env/foo", "a/node_modules/b", "VENV/x", "site-packages/x", "__pycache__/x"]:
        with pytest.raises(ValueError, match="invalid note id"):
            path_for(tmp_path.resolve(), bad)
    # only directories are skipped by the indexer; a note may be called env.md
    assert path_for(tmp_path.resolve(), "env").name == "env.md"
    assert path_for(tmp_path.resolve(), "notes/venv").name == "venv.md"


def test_over_long_note_ids_are_rejected_before_any_write(tmp_path, serve_http_module):
    path_for = serve_http_module.note_path_for_id
    limit = serve_http_module.MAX_SEGMENT_CHARS
    assert path_for(tmp_path.resolve(), "x" * limit).name == "x" * limit + ".md"
    for bad in ["x" * (limit + 1), "dir/" + "x" * 300, "y" * 300 + "/leaf", "/".join(["ab"] * 400)]:
        with pytest.raises(ValueError, match="invalid note id"):
            path_for(tmp_path.resolve(), bad)


def test_unencodable_or_unwritable_sarif_returns_400_and_leaves_vault_alone(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "keep.md").write_text("# Keep\n\nOriginal content.\n")
    db = tmp_path / "idx.sqlite"
    fake = FakeEmbedder()
    seed_index(vault, db, fake=fake)
    state = build_service_state(serve_http_module, vault, db, fake=fake)
    first = result(properties={"noteId": "first-ok"})

    def second(**fields):
        base = result(message={"text": "second"}, properties={"noteId": "keep"})
        base.update(fields)
        return base

    surrogate = "bad \ud800"
    bad_logs = [
        sarif_log(first, second(message={"text": surrogate})),
        sarif_log(first, second(message={"markdown": surrogate})),
        sarif_log(first, second(level=surrogate)),
        sarif_log(first, second(properties={"noteId": "keep", "title": surrogate})),
        sarif_log(first, second(locations=[{"physicalLocation": {
            "artifactLocation": {"uri": surrogate}, "region": {"snippet": {"text": surrogate}}}}])),
        sarif_log(first, second(), driver={"name": surrogate}),
        sarif_log(first, second(), driver={"name": "t", "rules": [{"id": "ssrf", "help": {"text": surrogate}}]}),
        sarif_log(first, second(properties={"noteId": "x" * 300})),
        sarif_log(first, second(properties={"noteId": "env/keep"})),
    ]

    with running_server(serve_http_module, state) as base_url:
        for log in bad_logs:
            # ensure_ascii keeps the lone surrogate as a \ud800 escape on the wire
            _, body = request_json(f"{base_url}/ingest", method="POST", payload=log, expect_status=400)
            assert body["error"] in {"note text must be valid UTF-8", "invalid note id"}
        request_json(
            f"{base_url}/ingest",
            method="POST",
            payload={"notes": [{"id": "first-ok", "title": "ok", "text": "fine"},
                               {"id": "keep", "title": "t", "text": surrogate}]},
            expect_status=400,
        )

        # a surrogate that only feeds the id hash is not written anywhere: accepted, stable id
        _, body = request_json(f"{base_url}/ingest", method="POST", payload=sarif_log(result(guid=surrogate)))
        assert body["ingested"] == 1
        _, again = request_json(f"{base_url}/ingest", method="POST", payload=sarif_log(result(guid=surrogate)))
        assert again["meta"]["files"] == body["meta"]["files"] == 2

    assert (vault / "keep.md").read_text() == "# Keep\n\nOriginal content.\n"
    assert not (vault / "first-ok.md").exists()
    assert [p.name for p in vault.rglob("*") if p.is_file() and p.name.startswith(".")] == []


def test_failed_write_does_not_truncate_an_existing_note(tmp_path, serve_http_module, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "keep.md").write_text("# Keep\n\nOriginal content.\n")
    state = build_service_state(serve_http_module, vault, tmp_path / "idx.sqlite")

    def failing_replace(src, dst):
        raise OSError("disk says no")

    with running_server(serve_http_module, state) as base_url:
        monkeypatch.setattr(serve_http_module.os, "replace", failing_replace)
        request_json(f"{base_url}/ingest", method="POST",
                     payload=sarif_log(result(properties={"noteId": "keep"})), expect_status=500)
        monkeypatch.undo()
        assert (vault / "keep.md").read_text() == "# Keep\n\nOriginal content.\n"
        assert sorted(p.name for p in vault.iterdir()) == ["keep.md"]

        request_json(f"{base_url}/ingest", method="POST", payload=sarif_log(result(properties={"noteId": "keep"})))
        assert "SSRF on the admin endpoint." in (vault / "keep.md").read_text()
        assert sorted(p.name for p in vault.iterdir()) == ["keep.md"]


def test_stalled_request_body_times_out_instead_of_blocking_the_server(tmp_path, serve_http_module, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "guide.md").write_text("# Guide\n\nExisting indexed note.\n")
    state = build_service_state(serve_http_module, vault, tmp_path / "idx.sqlite")
    monkeypatch.setattr(serve_http_module, "REQUEST_TIMEOUT_SECONDS", 0.3)

    with running_server(serve_http_module, state) as base_url:
        port = int(base_url.rsplit(":", 1)[1])
        for path, content_type in [("/reindex", None), ("/ingest", "application/json")]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("POST", path)
            conn.putheader("Content-Length", "50")
            if content_type:
                conn.putheader("Content-Type", content_type)
            conn.endheaders()  # ... and never send the 50 bytes
            resp = conn.getresponse()
            assert resp.status == 408
            assert json.loads(resp.read().decode())["error"]
            conn.close()
            _, health = request_json(f"{base_url}/health")
            assert health["instance"] == "source"

    assert sorted(p.name for p in vault.iterdir()) == ["guide.md"]


def test_reindex_refuses_requests_sent_by_a_web_page(tmp_path, serve_http_module):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "guide.md").write_text("# Guide\n\nExisting indexed note.\n")
    build_calls = []

    def builder(*args, **kwargs):
        build_calls.append(args)
        raise AssertionError("must not rebuild")

    state = serve_http_module.ServiceState(vault=vault, db_path=tmp_path / "idx.sqlite", builder=builder)

    def post(headers):
        req = urllib.request.Request(f"{base_url}/reindex", data=b"", headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            assert json.loads(exc.read().decode())["error"]
            return exc.code

    with running_server(serve_http_module, state) as base_url:
        assert post({"Origin": "https://evil.example"}) == 403
        assert post({"Origin": "null"}) == 403
        assert post({"Sec-Fetch-Site": "cross-site"}) == 403
        assert post({"Sec-Fetch-Site": "same-site"}) == 403
        assert build_calls == []
        # non-browser callers (curl, Smith) send neither header; "none" is a user-typed navigation
        assert post({"Sec-Fetch-Site": "none"}) == 500
        assert len(build_calls) == 1
