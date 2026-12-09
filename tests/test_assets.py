import json
import math
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

import asset_model as M
import assets as A
import source_rag as R
from test_http_service import FakeEmbedder

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
TODAY = NOW.date()
DEFAULTS = {field: spec["def"] for field, spec in M.MODEL["fields"].items()}
LOWEST = {field: options[0] for field, options in M.OPTIONS.items()}
C = A.Constants()


def days_ago(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


def asset_text(*, repos=("acme/payments-api",), last_test=days_ago(90), name=None, body="", answers=None,
               extra=(), **overrides) -> str:
    """An asset file: the questionnaire's example answers unless overridden (None drops a key)."""
    values = {**(answers or DEFAULTS), **overrides}
    lines = ["---"]
    if name:
        lines.append(f"name: {name}")
    if repos:
        lines.append(f"repos: [{', '.join(repos)}]")
    if last_test:
        lines.append(f"last_test: {last_test}")
    lines.extend(f"{key}: {value}" for key, value in values.items() if value is not None)
    lines.extend(extra)
    return "\n".join(lines + ["---", body]) + "\n"


def write_asset(vault, slug="payments-api", **kwargs):
    (vault / "assets").mkdir(parents=True, exist_ok=True)
    path = vault / "assets" / f"{slug}.md"
    path.write_text(asset_text(**kwargs), encoding="utf-8")
    return path


def write_change(vault, name, *, change="code", lines=None, day=None, repo="acme/payments-api", folder="changes"):
    (vault / folder).mkdir(parents=True, exist_ok=True)
    front = [f"repo: {repo}", f"change: {change}"]
    if lines is not None:
        front.append(f"lines: {lines}")
    if day is not None:
        front.append(f"date: {day}")
    path = vault / folder / f"{name}.md"
    path.write_text("---\n" + "\n".join(front) + f"\n---\n# Change {name}\n\nMerged pull request {name}.\n")
    return path


def write_finding(vault, name, *, tags="finding, high", asset=None, repo=None):
    (vault / "findings").mkdir(parents=True, exist_ok=True)
    front = [f"tags: [{tags}]"]
    if asset:
        front.append(f"asset: {asset}")
    if repo:
        front.append(f"repo: {repo}")
    path = vault / "findings" / f"{name}.md"
    path.write_text("---\n" + "\n".join(front) + f"\n---\n# Finding {name}\n\nSomething is broken here.\n")
    return path


def set_file_time(path, when: datetime):
    os.utime(path, (when.timestamp(), when.timestamp()))


class World:
    """A vault, a state file and an AssetService whose clock the test moves."""

    def __init__(self, tmp_path):
        self.vault = tmp_path / "vault"
        self.vault.mkdir()
        self.db = tmp_path / "idx.sqlite"
        self.state_file = tmp_path / "idx.state.sqlite"
        self.now = NOW
        self.lines = []
        self.service = self.new_service()

    def new_service(self):
        return A.AssetService(self.vault, self.db, now=lambda: self.now, log=self.lines.append)

    def refresh(self):
        report = self.service.refresh()
        json.dumps(report, allow_nan=False)     # every report must be strict JSON
        return report

    def entry(self, slug="payments-api"):
        return A.find_entry(self.refresh(), slug)

    def rows(self):
        con = sqlite3.connect(self.state_file)
        try:
            return con.execute("SELECT path, repo, change, lines, event_day, first_seen FROM change_events "
                               "ORDER BY path").fetchall()
        finally:
            con.close()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def event(day, change="code", lines=0, repo="acme/payments-api", path="changes/x.md"):
    return A.ChangeEvent(path=path, repo=repo, change=change, lines=lines, day=day,
                         at=day.isoformat(), first_seen=NOW.isoformat())


# ───────────────────────────── frontmatter parser ─────────────────────────────

def test_frontmatter_scalars_quotes_comments_and_blank_lines():
    fm = A.parse_frontmatter(
        "---\n"
        "# a comment line\n"
        "name: Payments API   # trailing comment\n"
        "\n"
        "plain: a#b c\n"
        "double: \"quoted # not a comment: really\"  # but this is\n"
        "single: 'it''s'\n"
        "escaped: \"say \\\"hi\\\"\"\n"
        "url: https://git.example/acme/api.git\n"
        "when: 2026-12-01T10:00:00+01:00\n"
        "empty:\n"
        "spaced   :   value  \n"
        "---\n"
        "# Title\n\nBody --- with\n---\ndashes\n")
    assert fm.found and fm.problems == [] and fm.duplicates == []
    assert fm.data == {
        "name": "Payments API", "plain": "a#b c", "double": "quoted # not a comment: really",
        "single": "it's", "escaped": 'say "hi"', "url": "https://git.example/acme/api.git",
        "when": "2026-12-01T10:00:00+01:00", "empty": "", "spaced": "value",
    }
    assert fm.body == "# Title\n\nBody --- with\n---\ndashes\n"


def test_frontmatter_flow_and_block_lists():
    fm = A.parse_frontmatter(
        "---\n"
        "repos: [acme/api, \"acme/web, old\", 'x' ,, ]  # two repos\n"
        "tags:\n"
        "  - finding\n"
        "\n"
        "  # a comment between items\n"
        "  - \"high\"   # quoted\n"
        "- flush\n"
        "none: []\n"
        "after: scalar\n"
        "---\n")
    assert fm.data == {"repos": ["acme/api", "acme/web, old", "x"], "tags": ["finding", "high", "flush"],
                       "none": [], "after": "scalar"}
    assert fm.problems == []


def test_frontmatter_tolerates_bom_and_crlf():
    fm = A.parse_frontmatter("\ufeff---\r\nreach: internal\r\nrepos:\r\n  - a\r\n---\r\nBody\r\n")
    assert fm.found and fm.data == {"reach": "internal", "repos": ["a"]}
    assert fm.body == "Body\n"
    # a closing --- at the very end of the file, and trailing spaces on the fences
    assert A.parse_frontmatter("--- \nkey: v\n---").data == {"key": "v"}


@pytest.mark.parametrize("text", ["", "# Just a note\n", "---\nkey: v\nno closing fence\n", "text\n---\nkey: v\n---\n",
                                  " ---\nkey: v\n---\n", "----\nkey: v\n----\n"])
def test_frontmatter_absent_or_unclosed_is_not_frontmatter(text):
    fm = A.parse_frontmatter(text)
    assert not fm.found and fm.data == {} and fm.body == text


def test_frontmatter_reports_what_it_cannot_read_and_carries_on():
    fm = A.parse_frontmatter(
        "---\n"
        "good: 1\n"
        "  indented: no\n"
        "- stray item\n"
        "nested: {a: 1}\n"
        "block: |\n"
        "   text of the block\n"
        "open: [a, b\n"
        "quote: \"unterminated\n"
        "junk after: \"x\" y\n"
        "no colon here\n"
        "good: 2\n"
        "last: ok\n"
        "---\n")
    assert fm.data["good"] == "2" and fm.duplicates == ["good"]
    assert fm.data["last"] == "ok" and fm.data["open"] == ["a", "b"] and fm.data["quote"] == "unterminated"
    assert fm.problems == [
        "line 3: not a `key: value` line",
        "line 4: list item without a key",
        "line 5: nested mappings and block scalars are not supported",
        "line 6: nested mappings and block scalars are not supported",
        "line 7: not a `key: value` line",
        "line 8: list is missing its closing ]",
        "line 9: quoted value is missing its closing quote",
        "line 10: not a `key: value` line",
        "line 11: not a `key: value` line",
    ]


def test_frontmatter_line_that_is_too_long_is_skipped_and_reported():
    text = "---\nname: Payments\nrepos: [" + "a, " * 70_000 + "a]\nreach: internal\n---\nbody\n"
    fm = A.parse_frontmatter(text)
    assert fm.found and fm.data == {"name": "Payments", "reach": "internal"} and fm.body == "body\n"
    assert fm.problems == ["line 3: longer than 4000 characters, skipped"]
    # a block list does not attach itself to the key before the skipped line
    fm = A.parse_frontmatter("---\nname: x\nrepos: " + "y" * 5000 + "\n- stray\n---\n")
    assert fm.data == {"name": "x"} and fm.problems[1] == "line 4: list item without a key"
    asset = A.load_asset("big", "assets/big.md", asset_text(extra=("tags: [" + "t, " * 2000 + "t]",)), TODAY)
    assert asset.valid and asset.warnings == ["frontmatter line 31: longer than 4000 characters, skipped"]


def test_flow_lists_and_repository_names_parse_in_one_pass():
    """Each of these took time quadratic in its length: minutes, at these sizes."""
    quotes = "'" * 400_000
    items, rest = A._split_flow_list("[a" + quotes + ", b]")
    assert items == ["a" + quotes, "b"] and rest == ""
    items, rest = A._split_flow_list("[a" + quotes)
    assert items == ["a" + quotes] and rest is None
    assert A._split_flow_list("[ 'a, b' , \"c\" ,  d'e , ]#x") == (["a, b", "c", "d'e"], "#x")
    assert A.normalise_repo("acme/api" + "/" * 2_000_000) == "acme/api"
    assert A.normalise_repo("acme/api" + ".git/" * 400_000) == "acme/api"
    assert A.normalise_repo("/" * 100_000) == "" and A.normalise_repo(".git" * 100_000) == ""


def test_source_rag_tag_parsing_is_untouched_by_the_new_parser():
    text = "---\ntags: [finding, high]\nrepo: acme/api\nchange: code\n---\n# T\n\nBody text long enough.\n"
    fm, body = R._split_frontmatter(text)
    assert R._parse_tags(fm) == ["finding", "high"] and body.startswith("# T")
    assert R.clean_markdown(text) == "# T\n\nBody text long enough.\n"


# ───────────────────────────── repository names ─────────────────────────────

@pytest.mark.parametrize("raw, expected", [
    ("acme/payments-api", "acme/payments-api"),
    ("  Acme/Payments-API  ", "acme/payments-api"),
    ("https://github.com/Acme/Payments-API.git", "acme/payments-api"),
    ("https://github.com/acme/payments-api/", "acme/payments-api"),
    ("HTTPS://GitHub.com/acme/payments-api.git/", "acme/payments-api"),
    ("ssh://git@git.example:2222/acme/payments-api.git", "acme/payments-api"),
    ("git@github.com:acme/payments-api.git", "acme/payments-api"),
    ("payments-api.git", "payments-api"),
    ("github.com/acme/payments-api", "github.com/acme/payments-api"),     # no scheme: kept as written
    ("acme/widget.github", "acme/widget.github"),
    ("https://github.com/", ""),
    (".git", ""),
    ("   ", ""),
])
def test_normalise_repo(raw, expected):
    assert A.normalise_repo(raw) == expected


@pytest.mark.parametrize("value, ok", [
    ("acme/payments-api", True), ("https://github.com/acme/api.git", True), ("git@github.com:acme/api.git", True),
    ("", False), ("acme api", False), ("acme/api # x", False), ("acme/api\nchange: sensitive", False),
    ("acme/api\r", False), ("[a, b]", False), ('"acme"', False), ("https://github.com/", False),
    ("a" * 201, False), (None, False), (7, False), (["acme/api"], False),
])
def test_valid_repo_value_for_ingest(value, ok):
    assert A.valid_repo_value(value) is ok


@pytest.mark.parametrize("value, ok", [
    ("payments-api", True), ("a", True), ("api.v2_x-1", True), ("9lives", True),
    ("", False), ("Payments", False), ("_config", False), (".hidden", False), ("..", False), ("a/b", False),
    ("a b", False), ("a%2fb", False), ("x" * 81, False), (None, False), (3, False),
])
def test_valid_slug(value, ok):
    assert A.valid_slug(value) is ok


@pytest.mark.parametrize("value, expected", [
    ("2026-12-01", date(2026, 12, 1)),
    ("2026-12-01T10:30", datetime(2026, 12, 1, 10, 30)),
    ("2026-12-01 10:30:15", datetime(2026, 12, 1, 10, 30, 15)),
    ("2026-12-01T10:30:15Z", datetime(2026, 12, 1, 10, 30, 15, tzinfo=timezone.utc)),
    ("2026-12-01T10:30:15.250+01:00", datetime(2026, 12, 1, 10, 30, 15, 250000, tzinfo=timezone(timedelta(hours=1)))),
    ("2026-12-01T10:30:15-0530", datetime(2026, 12, 1, 10, 30, 15, tzinfo=timezone(-timedelta(hours=5, minutes=30)))),
    ("2026-12-01T10:30+02", datetime(2026, 12, 1, 10, 30, tzinfo=timezone(timedelta(hours=2)))),
])
def test_parse_when_accepts_iso_dates_and_datetimes(value, expected):
    assert A.parse_when(value) == expected


def test_parse_when_rejects_a_datetime_its_offset_pushes_off_the_calendar():
    assert A.parse_when("0001-01-01T00:00:00+14:00") is None
    assert A.parse_when("9999-12-31T23:59:59-14:00") is None
    assert A.parse_when("0001-01-01T00:00:00-14:00") is not None and A.parse_when("9999-12-31T23:59:59Z") is not None
    assert A.parse_when("0001-01-01") == date(1, 1, 1) and A.parse_when("9999-12-31T23:59:59") is not None


@pytest.mark.parametrize("value", ["", "yesterday", "2026-13-01", "2026-02-30", "01-12-2026", "2026-12-01T25:00",
                                   "2026-12-01\nchange: code", "2026-12-1", "20261201"])
def test_parse_when_rejects_everything_else(value):
    assert A.parse_when(value) is None


# ───────────────────────────── asset files ─────────────────────────────

def test_complete_asset_is_valid_and_normalised():
    text = asset_text(name="Payments API", repos=("https://git.example/Acme/Payments-API.git", "acme/payments-api",
                                                  "acme/payments-web"),
                      extra=("tags: [asset, payments]",), body="# Payments API\n\nOwned by the payments team.")
    asset = A.load_asset("payments-api", "assets/payments-api.md", text, TODAY)
    assert asset.valid and asset.errors == [] and asset.warnings == []
    assert asset.name == "Payments API"
    assert asset.repos == ["acme/payments-api", "acme/payments-web"]     # normalised, no duplicate
    assert asset.last_test == TODAY - timedelta(days=90)
    assert asset.answers == DEFAULTS and asset.tags == ["asset", "payments"]


def test_asset_defaults_name_to_slug_and_takes_repos_as_scalar_or_block_list():
    scalar = A.load_asset("api", "assets/api.md", asset_text(repos=None, extra=("repos: acme/a, acme/b",)), TODAY)
    assert scalar.valid and scalar.name == "api" and scalar.repos == ["acme/a", "acme/b"]
    block = A.load_asset("api", "assets/api.md", asset_text(repos=None, extra=("repos:", "  - acme/a", "  - acme/b")), TODAY)
    assert block.valid and block.repos == ["acme/a", "acme/b"]
    none = A.load_asset("api", "assets/api.md", asset_text(repos=None, last_test=None), TODAY)
    assert none.valid and none.repos == [] and none.last_test is None


def test_asset_errors_are_listed_and_never_raised():
    text = asset_text(reach="moon", velocity=None, history=None,
                      last_test="2026-02-30", extra=("velocty: weekly", "owner: someone", "days: 12",
                                                     "reach: internal", "ai: [rag, agent]"))
    asset = A.load_asset("bad", "assets/bad.md", text, TODAY)
    assert not asset.valid
    assert asset.errors == [
        "key 'reach' appears more than once",
        "key 'ai' appears more than once",
        "unknown key 'velocty': did you mean 'velocity'?",
        "ai must be one value, not a list",
        "missing answers: velocity, history",
        "last_test: '2026-02-30' is not a date (YYYY-MM-DD)",
    ]
    assert asset.warnings == ["unknown key 'owner' ignored",
                              "key 'days' ignored: days since the last test come from last_test"]


@pytest.mark.parametrize("key, hint", [("repo", "repos"), ("last_tested", "last_test"), ("Reach", "reach"),
                                       ("tag", "tags"), ("threats", "threat"), ("integrty", "integrity")])
def test_key_that_looks_like_a_typo_is_an_error_with_a_hint(key, hint):
    asset = A.load_asset("a", "assets/a.md", asset_text(extra=(f"{key}: x",)), TODAY)
    assert asset.errors == [f"unknown key '{key}': did you mean '{hint}'?"]


def test_unknown_option_names_the_allowed_ones():
    asset = A.load_asset("a", "assets/a.md", asset_text(velocity="hourly"), TODAY)
    assert asset.errors == ["velocity: 'hourly' is not one of rare, monthly, weekly, daily"]
    assert "velocity" not in asset.answers


def test_no_silent_defaults_for_missing_answers():
    asset = A.load_asset("a", "assets/a.md", "---\nname: Only a name\n---\n", TODAY)
    assert asset.errors == ["missing answers: " + ", ".join(M.FIELDS)]
    empty = A.load_asset("a", "assets/a.md", asset_text(reach=""), TODAY)     # `reach:` with no value
    assert empty.errors == ["missing answers: reach"]


@pytest.mark.parametrize("value, error", [
    ("yesterday", "last_test: 'yesterday' is not a date (YYYY-MM-DD)"),
    ("2026-12-08T10:00", "last_test: '2026-12-08T10:00' is not a date (YYYY-MM-DD)"),
    ("08-12-2026", "last_test: '08-12-2026' is not a date (YYYY-MM-DD)"),
    ("2026-12-09", "last_test: 2026-12-09 is in the future"),
    ("2099-01-01", "last_test: 2099-01-01 is in the future"),
])
def test_bad_and_future_last_test_dates(value, error):
    asset = A.load_asset("a", "assets/a.md", asset_text(last_test=value), TODAY)
    assert asset.errors == [error] and asset.last_test is None


def test_last_test_today_is_fine_and_quotes_are_accepted():
    asset = A.load_asset("a", "assets/a.md", asset_text(last_test=f'"{TODAY.isoformat()}"'), TODAY)
    assert asset.valid and asset.last_test == TODAY


def test_file_without_frontmatter_is_an_invalid_asset():
    asset = A.load_asset("notes", "assets/notes.md", "# Notes\n\nNo answers here.\n", TODAY)
    assert asset.errors == ["no frontmatter: the file must start with a --- block holding the answers"]


@pytest.mark.parametrize("spoil", [
    lambda text: "\ufeff" + text,                                  # a byte order mark
    lambda text: text.replace("---\n", "--- \n", 1),               # spaces after the opening fence
    lambda text: text.rstrip("\n"),                                # nothing after the closing fence
    lambda text: text.replace("\n", "\r\n"),                       # CRLF that was not opened as text
])
def test_asset_the_indexer_cannot_strip_is_scored_but_warns_that_its_answers_are_searchable(spoil):
    text = spoil(asset_text())
    asset = A.load_asset("a", "assets/a.md", text, TODAY)
    assert asset.valid and asset.answers == DEFAULTS
    assert len(asset.warnings) == 1 and "show up in search" in asset.warnings[0]
    assert R._split_frontmatter(text) == ("", text)      # which is why: the indexer sees no frontmatter


def test_crlf_asset_file_reads_like_any_other(tmp_path):
    path = write_asset(tmp_path)
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    [asset], warnings, _ = A.load_assets(tmp_path, TODAY)
    assert asset.valid and asset.warnings == [] and warnings == []
    assert R.file_tags(path) == [] and R.clean_markdown(R.read_text(path)) == "\n"    # the indexer strips it too


def test_load_assets_picks_slug_files_and_skips_the_rest(tmp_path):
    folder = tmp_path / "assets"
    folder.mkdir()
    (folder / "payments-api.md").write_text(asset_text())
    (folder / "broken.md").write_text("---\nreach: internal\n---\n")
    (folder / "garbage.md").write_bytes(b"\xff\xfe\x00---\x00\n")
    (folder / "_config.md").write_text("---\nhalf_life_days: 100\n---\n")
    (folder / "_notes.md").write_text("# Not an asset\n")
    (folder / "README.md").write_text("# About this folder\n")
    (folder / "data.txt").write_text("not markdown")
    (folder / "sub").mkdir()
    (folder / "sub" / "nested.md").write_text(asset_text())

    assets, warnings, readable = A.load_assets(tmp_path, TODAY)
    assert readable
    assert [(asset.slug, asset.valid) for asset in assets] == [("broken", False), ("garbage", False),
                                                               ("payments-api", True)]
    assert len(warnings) == 1 and warnings[0].startswith("assets/README.md: not an asset")
    assert assets[2].path == "assets/payments-api.md"


def test_messages_about_a_hostile_file_stay_short_and_printable(world):
    junk = "\x1b[31m" + "A" * 3000
    lines = ["---", f"name: {junk}", f"reach: {junk}", f"last_test: {junk}", f"repos: [{'/' * 300}]"]
    lines += [f"key{i}: {junk}" for i in range(300)] + [f"not a line {i}" for i in range(300)] + ["---"]
    (world.vault / "assets").mkdir()
    (world.vault / "assets" / "hostile.md").write_text("\n".join(lines) + "\n")
    write_change(world.vault, "pr-1", change=junk)
    report = world.refresh()
    entry = report["assets"][0]
    assert entry["valid"] is False and len(entry["name"]) <= 163
    assert entry["errors"][0] == "repos: '" + "/" * 60 + "...' is not a repository name"
    assert entry["errors"][1] == "reach: '?[31m" + "A" * 55 + "...' is not one of isolated, internal, partner, inetauth, inetopen"
    assert len(entry["errors"]) <= 21 and len(entry["warnings"]) == 21 and entry["warnings"][-1].startswith("... and ")
    everything = json.dumps(report) + "\n".join(world.lines)
    assert "\x1b" not in everything and "\\u001b" not in everything and len(everything) < 20_000
    assert all(len(line) <= 503 for line in world.lines)


def test_no_assets_folder_is_an_empty_list(tmp_path):
    assert A.load_assets(tmp_path, TODAY) == ([], [], True)
    assert A.load_assets(tmp_path / "missing", TODAY) == ([], [], False)     # no vault: nothing is known


def test_a_vault_that_is_gone_for_a_moment_does_not_forget_the_statuses(world):
    write_asset(world.vault, last_test=days_ago(90))
    since = world.entry()["status"]["status_since"]
    away = world.vault.rename(world.vault.with_name("unmounted"))
    world.now = NOW + timedelta(days=1)
    assert world.refresh()["assets"] == []
    away.rename(world.vault)
    world.now = NOW + timedelta(days=2)
    assert world.entry()["status"]["status_since"] == since
    assert world.lines == ["assets: payments-api: assured (first assessment)"]


# ───────────────────────────── constants and _config.md ─────────────────────────────

def test_default_constants(tmp_path):
    assert A.load_config(tmp_path) == (A.Constants(), [])
    assert (C.half_life_days, C.change_capacity, C.spike_fraction) == (540, 20, 0.5)
    assert (C.weight_sensitive, C.weight_config, C.weight_code, C.weight_docs) == (3, 2, 1, 0.2)
    assert (C.size_scale_lines, C.size_cap, C.size_floor) == (50, 4, 0.25)


def test_config_overrides_and_ignores_bad_values_with_a_warning(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "_config.md").write_text(
        "---\n"
        "half_life_days: 270\n"
        "change_capacity: 0\n"
        "weight_code: 2.5   # heavier\n"
        "weight_docs: 0\n"
        "weight_config: -1\n"
        "spike_fraction: lots\n"
        "size_cap: inf\n"
        "colour: blue\n"
        "---\n# Constants\n\nWhy we changed them.\n")
    constants, warnings = A.load_config(tmp_path)
    assert constants == A.Constants(half_life_days=270, weight_code=2.5, weight_docs=0)
    assert warnings == [
        "assets/_config.md: change_capacity must be a number above 0; keeping 20",
        "assets/_config.md: weight_config must be a number of 0 or more; keeping 2",
        "assets/_config.md: spike_fraction must be a number above 0; keeping 0.5",
        "assets/_config.md: size_cap must be a number above 0; keeping 4",
        "assets/_config.md: unknown key 'colour' ignored",
    ]


def test_config_floor_above_cap_keeps_both_defaults(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "_config.md").write_text("---\nsize_floor: 5\nsize_cap: 3\n---\n")
    constants, warnings = A.load_config(tmp_path)
    assert (constants.size_floor, constants.size_cap) == (0.25, 4)
    assert warnings == ["assets/_config.md: size_floor is above size_cap; keeping the defaults for both"]


def test_config_without_frontmatter_fences_says_so(tmp_path):
    (tmp_path / "assets").mkdir()
    config = tmp_path / "assets" / "_config.md"
    for text in ("half_life_days: 10\n", "", "\x00\x01 not text at all"):
        config.write_text(text)
        assert A.load_config(tmp_path) == (A.Constants(), [
            "assets/_config.md: no frontmatter, so the defaults are used: the constants go between two --- lines "
            "at the top of the file"])
    config.write_text("---\n---\nNothing overridden, on purpose.\n")
    assert A.load_config(tmp_path) == (A.Constants(), [])


def test_config_takes_plain_numbers_in_a_sane_range_only(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "_config.md").write_text(
        "---\n"
        "half_life_days: 1_0\n"                         # float() reads this as 10
        "change_capacity: \u0661\u0662\n"               # ... and this as 12
        "weight_code: 1e308\n"
        "weight_config: 1e-9\n"
        "size_cap: 2000000\n"
        "spike_fraction: 0.0000001\n"
        "weight_docs: 0\n"
        "weight_sensitive: 2.5e0\n"
        "size_scale_lines: .5\n"
        "---\n", encoding="utf-8")
    constants, warnings = A.load_config(tmp_path)
    assert constants == A.Constants(weight_docs=0, weight_sensitive=2.5, size_scale_lines=0.5)
    assert warnings == [
        "assets/_config.md: half_life_days must be a number above 0; keeping 540",
        "assets/_config.md: change_capacity must be a number above 0; keeping 20",
        "assets/_config.md: weight_code must be between 0.000001 and 1000000, or 0; keeping 1",
        "assets/_config.md: weight_config must be between 0.000001 and 1000000, or 0; keeping 2",
        "assets/_config.md: size_cap must be between 0.000001 and 1000000; keeping 4",
        "assets/_config.md: spike_fraction must be between 0.000001 and 1000000; keeping 0.5",
    ]


def test_absurd_constants_cannot_put_infinity_into_the_report(world):
    write_asset(world.vault, last_test=days_ago(30))
    for i in range(2):
        write_change(world.vault, f"pr-{i}", lines=800, day=days_ago(2))
    (world.vault / "assets" / "_config.md").write_text("---\nweight_code: 1e308\nsize_cap: 1e308\nsize_floor: 1e308\n---\n")
    report = world.refresh()          # which also checks that the report is strict JSON
    entry = report["assets"][0]
    assert entry["valid"] is True and entry["change_load"]["untested"] == 8.0      # the defaults: 2 x 1 x 4
    assert len(report["warnings"]) == 3 and report["constants"]["weight_code"] == 1.0
    # at the largest values that are accepted the numbers are still numbers
    (world.vault / "assets" / "_config.md").write_text(
        "---\nweight_code: 1000000\nsize_cap: 1000000\nsize_scale_lines: 0.000001\nhalf_life_days: 0.000001\n"
        "change_capacity: 0.000001\n---\n")
    report = world.refresh()
    entry = report["assets"][0]
    assert report["warnings"] == [] and entry["valid"] is True and entry["confidence"] == 0
    assert entry["scan_requested"] is True and math.isfinite(entry["change_load"]["untested"])


def test_a_load_that_is_not_a_number_leaves_the_asset_unscored_and_the_report_valid(world, monkeypatch):
    write_asset(world.vault, last_test=days_ago(30))
    write_asset(world.vault, "other", repos=("acme/other",), last_test=days_ago(30))
    write_change(world.vault, "pr-1", lines=50, day=days_ago(2))
    monkeypatch.setattr(A, "change_units", lambda event, constants: math.inf)
    report = world.refresh()
    by_slug = {entry["asset"]: entry for entry in report["assets"]}
    assert by_slug["payments-api"]["valid"] is False and by_slug["payments-api"]["scan_requested"] is False
    assert by_slug["payments-api"]["errors"] == [
        "could not be scored: ValueError: the change load or the confidence is not a finite number; check "
        "assets/_config.md"]
    assert by_slug["other"]["valid"] is True


def test_config_changes_the_clock_and_is_reported(world):
    write_asset(world.vault)
    for i in range(13):
        write_change(world.vault, f"pr-{i}", lines=21, day=days_ago(60))
    before = world.entry()["confidence"]
    (world.vault / "assets" / "_config.md").write_text("---\nhalf_life_days: 270\nchange_capacity: 10\nbogus: 1\n---\n")
    report = world.refresh()
    assert report["constants"]["half_life_days"] == 270 and report["constants"]["change_capacity"] == 10
    assert report["constants"]["uncalibrated"] is True
    assert report["warnings"] == ["assets/_config.md: unknown key 'bogus' ignored"]
    load = 13 * math.log2(1 + 21 / 50)
    assert report["assets"][0]["confidence"] == pytest.approx(2 ** -((90 / 270 + load / 10) / 0.75))
    assert report["assets"][0]["confidence"] < before


# ───────────────────────────── notes: change events and findings ─────────────────────────────

def facts(text: str) -> A.NoteFacts:
    return A.note_facts(text.encode())


def test_change_event_note():
    f = facts("---\nrepo: https://git.example/Acme/API.git\nchange: Sensitive\nlines: 180\ndate: 2026-12-01\n---\n# PR\n")
    assert (f.repo, f.change, f.lines, f.when, f.problems) == ("acme/api", "sensitive", 180, "2026-12-01", ())
    assert len(f.sha256) == 64 and f.severity is None

    minimal = facts("---\nrepo: acme/api\nchange: docs\n---\n")
    assert (minimal.change, minimal.lines, minimal.when) == ("docs", 0, None)


@pytest.mark.parametrize("front, problem", [
    ("repo: acme/api\nchange: refactor", "change 'refactor' is not one of sensitive, config, code, docs; change event skipped"),
    ("repo: acme/api\nchange:", "change '' is not one of sensitive, config, code, docs; change event skipped"),
    ("repo: acme/api\nchange: [code, docs]", "change '['code', 'docs']' is not one of sensitive, config, code, docs; change event skipped"),
    ("repo: acme/api\nchange: code\nlines: -5", "lines '-5' is not a whole number of 0 or more; change event skipped"),
    ("repo: acme/api\nchange: code\nlines: 12.5", "lines '12.5' is not a whole number of 0 or more; change event skipped"),
    ("repo: acme/api\nchange: code\nlines: many", "lines 'many' is not a whole number of 0 or more; change event skipped"),
    ("repo: acme/api\nchange: code\nlines: 1234567890", "lines '1234567890' is not a whole number of 0 or more; change event skipped"),
    ("change: code\nlines: 5", "change without repo; change event skipped"),
    ("repo: https://github.com/\nchange: code", "repo is not a repository name; change event skipped"),
])
def test_invalid_change_events_are_skipped_with_a_reason(front, problem):
    f = facts(f"---\n{front}\n---\n# Note\n")
    assert f.change is None and f.problems == (problem,)


def test_notes_that_say_nothing_about_assets_cost_nothing():
    assert facts("# Plain note\n\nrepo: acme/api\nchange: code\n") == A.NoteFacts()
    assert facts("---\ntags: [finding, high]\n---\n# Unlinked finding\n") == A.NoteFacts()
    assert A.note_facts(b"\xff\xfe binary") == A.NoteFacts()
    assert A.note_facts(b"") == A.NoteFacts()


@pytest.mark.parametrize("tags, severity", [
    ("[finding, critical]", "critical"), ("[finding, low, HIGH, sarif]", "high"), ("finding, medium", "medium"),
    ("[finding, info]", "info"), ("[finding]", ""), ("[\"#finding\", '#low']", "low"),
    ("[critical]", None), ("[findings, high]", None),
])
def test_finding_severity_is_the_most_severe_severity_tag(tags, severity):
    f = facts(f"---\ntags: {tags}\nasset: payments-api\n---\n# Finding\n")
    assert f.severity == severity and f.asset == "payments-api"


def test_finding_links_by_repo_or_asset_and_ignores_bad_slugs():
    by_repo = facts("---\ntags:\n  - finding\n  - high\nrepo: git@github.com:Acme/API.git\n---\n")
    assert (by_repo.repo, by_repo.asset, by_repo.severity) == ("acme/api", None, "high")
    bad_slug = facts("---\ntags: [finding, high]\nasset: ../etc\n---\n")
    assert bad_slug.asset is None and bad_slug.severity is None     # linked to nothing


def test_scan_notes_reads_the_indexers_files_and_caches_by_mtime_and_size(tmp_path, monkeypatch):
    vault = tmp_path
    write_change(vault, "pr-1", lines=10)
    (vault / "guide.md").write_text("# Guide\n\nNothing about repositories.\n")
    (vault / "notes.txt").write_text("---\nrepo: acme/api\nchange: code\n---\n")
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "x.md").write_text("---\nrepo: acme/api\nchange: code\n---\n")
    write_asset(vault)
    cache = {}
    notes = A.scan_notes(vault, cache)
    assert sorted(notes) == ["changes/pr-1.md", "guide.md"]
    assert notes["changes/pr-1.md"].change == "code" and notes["guide.md"] == A.NoteFacts()

    reads = []
    real = A.note_facts
    monkeypatch.setattr(A, "note_facts", lambda raw: reads.append(1) or real(raw))
    assert A.scan_notes(vault, cache) == notes and reads == []          # nothing re-read
    write_change(vault, "pr-1", lines=1000)
    assert A.scan_notes(vault, cache)["changes/pr-1.md"].lines == 1000 and reads == [1]
    (vault / "changes" / "pr-1.md").unlink()
    assert sorted(A.scan_notes(vault, cache)) == ["guide.md"] and "changes/pr-1.md" not in cache


# ───────────────────────────── change maths ─────────────────────────────

@pytest.mark.parametrize("lines, factor", [
    (0, 0.25), (1, 0.25), (9, 0.25), (10, math.log2(1.2)), (21, math.log2(1.42)), (50, 1.0), (100, math.log2(3)),
    (150, 2.0), (350, 3.0), (750, 4.0), (751, 4.0), (1_000_000, 4.0),
])
def test_size_factor_is_log2_with_floor_and_cap(lines, factor):
    assert A.size_factor(lines, C) == pytest.approx(factor, abs=1e-12)


def test_size_factor_floor_starts_where_the_log_falls_below_it():
    assert math.log2(1 + 9 / 50) < 0.25 < math.log2(1 + 10 / 50)
    assert A.size_factor(749, C) < 4.0


@pytest.mark.parametrize("change, lines, units", [
    ("sensitive", 150, 6.0), ("config", 150, 4.0), ("code", 150, 2.0), ("docs", 150, 0.4),
    ("sensitive", 0, 0.75), ("docs", 0, 0.05), ("code", 10_000, 4.0), ("sensitive", 10_000, 12.0),
])
def test_change_units_are_weight_times_size(change, lines, units):
    assert A.change_units(event(TODAY, change, lines), C) == pytest.approx(units)


def test_change_load_windows_and_last_test_boundary():
    last_test = TODAY - timedelta(days=40)
    events = [
        event(last_test - timedelta(days=1), lines=50, path="a"),     # before the test: tested
        event(last_test, "sensitive", 750, path="b"),                 # on the day of the test: tested
        event(last_test + timedelta(days=1), lines=50, path="c"),     # 39 days ago: untested, in no window
        event(TODAY - timedelta(days=30), lines=150, path="d"),       # just outside the 30-day window
        event(TODAY - timedelta(days=29), "config", 50, path="e"),    # inside it
        event(TODAY - timedelta(days=7), lines=50, path="f"),         # just outside the 7-day window
        event(TODAY - timedelta(days=6), "docs", 50, path="g"),       # inside it
        event(TODAY, lines=0, path="h"),                              # today, unknown size
    ]
    load = A.change_load(events, last_test, TODAY, C)
    assert [e.path for e in load["events"]] == ["c", "d", "e", "f", "g", "h"]
    assert load["untested"] == pytest.approx(1 + 2 + 2 + 1 + 0.2 + 0.25)
    assert load["last_30_days"] == pytest.approx(2 + 1 + 0.2 + 0.25)
    assert load["last_7_days"] == pytest.approx(0.2 + 0.25)


def test_change_load_never_tested_counts_everything_and_recent_windows_stay_untested_only():
    events = [event(TODAY - timedelta(days=400), lines=50, path="old"), event(TODAY - timedelta(days=2), lines=50, path="new")]
    assert A.change_load(events, None, TODAY, C)["untested"] == pytest.approx(2.0)
    # tested yesterday: the change of two days ago is covered, so it is in no window either
    tested = A.change_load(events, TODAY - timedelta(days=1), TODAY, C)
    assert (tested["untested"], tested["last_7_days"], tested["last_30_days"], tested["events"]) == (0, 0, 0, [])


# ───────────────────────────── the durable change log ─────────────────────────────

def test_change_event_is_logged_once_and_an_edit_updates_its_row(world):
    write_asset(world.vault)
    note = write_change(world.vault, "pr-1", lines=50)
    assert world.entry()["change_load"] == {"untested": 1.0, "last_7_days": 1.0, "last_30_days": 1.0, "events": 1}
    first_seen = NOW.isoformat(timespec="seconds")
    assert world.rows() == [("changes/pr-1.md", "acme/payments-api", "code", 50, TODAY.isoformat(), first_seen)]

    world.now = NOW + timedelta(days=3)
    assert world.entry()["change_load"]["untested"] == 1.0           # same note, later: still one event
    write_change(world.vault, "pr-1", change="config", lines=150)    # edited
    assert note.exists()
    entry = world.entry()
    assert entry["change_load"]["events"] == 1 and entry["change_load"]["untested"] == 4.0
    # one row, updated in place; the event keeps the day it was first seen
    assert world.rows() == [("changes/pr-1.md", "acme/payments-api", "config", 150, TODAY.isoformat(), first_seen)]


def test_deleted_note_keeps_its_event(world):
    write_asset(world.vault)
    note = write_change(world.vault, "pr-1", lines=50)
    write_change(world.vault, "pr-2", lines=50)
    assert world.entry()["change_load"]["events"] == 2
    note.unlink()
    entry = world.entry()
    assert entry["change_load"]["events"] == 2 and entry["change_load"]["untested"] == 2.0
    assert [row[0] for row in world.rows()] == ["changes/pr-1.md", "changes/pr-2.md"]


def test_note_rewritten_into_something_else_keeps_its_event(world):
    write_asset(world.vault)
    note = write_change(world.vault, "pr-1", change="config", lines=150)
    assert world.entry()["change_load"]["untested"] == 4.0
    note.write_text("# PR 1\n\nNo frontmatter any more.\n")
    assert world.entry()["change_load"]["untested"] == 4.0
    note.write_text("---\nrepo: acme/payments-api\nchange: nonsense\n---\n")
    report = world.refresh()
    assert report["assets"][0]["change_load"]["untested"] == 4.0
    assert report["warnings"] == ["changes/pr-1.md: change 'nonsense' is not one of sensitive, config, code, docs; "
                                  "change event skipped"]


def test_event_date_defaults_to_first_seen_and_declared_dates_are_kept(world):
    write_asset(world.vault, last_test=days_ago(200))
    write_change(world.vault, "undated", lines=50)
    write_change(world.vault, "dated", lines=50, day="2026-11-01")
    write_change(world.vault, "stamped", lines=50, day="2026-11-30T23:30:00-05:00")    # 04:30 on 1 Dec in UTC
    world.refresh()
    assert [(row[0], row[4]) for row in world.rows()] == [
        ("changes/dated.md", "2026-11-01"), ("changes/stamped.md", "2026-12-01"),
        ("changes/undated.md", "2026-12-08")]
    world.now = NOW + timedelta(days=20)
    world.refresh()
    assert [row[4] for row in world.rows()] == ["2026-11-01", "2026-12-01", "2026-12-08"]   # none moved


def test_impossible_and_unreadable_dates_fall_back_to_first_seen_with_a_warning(world):
    write_asset(world.vault)
    write_change(world.vault, "future", lines=50, day="2031-01-01")
    write_change(world.vault, "tomorrow", lines=50, day=(TODAY + timedelta(days=1)).isoformat())   # clocks differ
    write_change(world.vault, "garbled", lines=50, day="last tuesday")
    report = world.refresh()
    assert sorted(report["warnings"]) == [
        "changes/future.md: date 2031-01-01 was in the future when the note was read; using the time the note "
        "was first seen",
        "changes/garbled.md: date 'last tuesday' is not an ISO date or datetime; using the time the note was first seen",
    ]
    assert [(row[0], row[4]) for row in world.rows()] == [
        ("changes/future.md", "2026-12-08"), ("changes/garbled.md", "2026-12-08"), ("changes/tomorrow.md", "2026-12-09")]
    assert report["assets"][0]["change_load"]["events"] == 3


def test_moved_and_renamed_notes_keep_their_event(world):
    """Two undated notes, first seen 60 days ago, on an asset tested 20 days ago."""
    world.now = NOW - timedelta(days=60)
    write_change(world.vault, "pr-1", change="sensitive", lines=100)
    write_change(world.vault, "pr-2", change="config", lines=100)
    world.refresh()
    logged = world.rows()
    assert [row[4] for row in logged] == [days_ago(60), days_ago(60)]
    world.now = NOW
    write_asset(world.vault, last_test=days_ago(20))
    entry = world.entry()
    assert entry["change_load"]["events"] == 0 and entry["status"]["state"] == "assured"

    (world.vault / "changes").rename(world.vault / "changes-2026")                                  # a folder is moved
    (world.vault / "changes-2026" / "pr-2.md").rename(world.vault / "changes-2026" / "deps.md")    # a note renamed
    report = world.refresh()
    entry = report["assets"][0]
    assert report["warnings"] == []
    assert entry["change_load"] == {"untested": 0, "last_7_days": 0, "last_30_days": 0, "events": 0}
    assert entry["live_inputs"]["lastchange"]["value"] == "minor"
    assert entry["status"]["state"] == "assured" and entry["spike"] is False and entry["scan_requested"] is False
    # the same two rows under their new paths: first seen, and so tested, as before
    assert world.rows() == [("changes-2026/deps.md",) + logged[1][1:], ("changes-2026/pr-1.md",) + logged[0][1:]]
    assert world.lines == ["assets: payments-api: assured (first assessment)"]


def test_renaming_a_note_twice_does_not_multiply_its_load(world):
    write_asset(world.vault, last_test=days_ago(20))
    note = write_change(world.vault, "pr-1", lines=50, day=days_ago(3))
    assert world.entry()["change_load"]["untested"] == 1.0
    for name in ("a.md", "b.md"):
        note = note.rename(note.with_name(name))
        assert world.entry()["change_load"] == {"untested": 1.0, "last_7_days": 1.0, "last_30_days": 1.0, "events": 1}
    assert [row[0] for row in world.rows()] == ["changes/b.md"]


def test_a_copy_is_a_second_event_and_so_is_a_note_moved_and_edited_at_once(world):
    write_asset(world.vault, last_test=days_ago(20))
    note = write_change(world.vault, "pr-1", lines=50, day=days_ago(3))
    world.refresh()
    note.with_name("copy.md").write_bytes(note.read_bytes())
    assert world.entry()["change_load"]["events"] == 2       # the original is still there: two notes, two changes
    note.unlink()
    write_change(world.vault, "pr-1-final", lines=60, day=days_ago(3))     # other bytes: nothing says it is pr-1
    assert world.entry()["change_load"]["events"] == 3
    assert [row[0] for row in world.rows()] == ["changes/copy.md", "changes/pr-1-final.md", "changes/pr-1.md"]


def test_a_note_posted_again_with_a_later_date_moves_its_event_to_that_date(world):
    """Posted undated when the pull request was opened, again with its date when it was merged."""
    world.now = NOW - timedelta(days=9)
    write_change(world.vault, "pr-1", change="sensitive", lines=100)
    world.refresh()
    first_seen = world.rows()[0][5]
    world.now = NOW
    write_asset(world.vault, last_test=days_ago(5))
    entry = world.entry()
    assert entry["change_load"]["events"] == 0 and entry["status"]["state"] == "assured"

    write_change(world.vault, "pr-1", change="sensitive", lines=100, day=days_ago(1))
    report = world.refresh()
    entry = report["assets"][0]
    assert report["warnings"] == []
    assert world.rows() == [("changes/pr-1.md", "acme/payments-api", "sensitive", 100, days_ago(1), first_seen)]
    assert entry["change_load"]["events"] == 1 and entry["live_inputs"]["lastchange"]["value"] == "sig"
    assert entry["status"]["state"] == "due" and entry["scan_requested"] is True

    # a date that is still to come is not believed, and the note goes back to when it was first seen
    ahead = (TODAY + timedelta(days=30)).isoformat()
    warning = (f"changes/pr-1.md: date {ahead} was in the future when the note was read; using the time the note "
               "was first seen")
    write_change(world.vault, "pr-1", change="sensitive", lines=100, day=ahead)
    assert world.refresh()["warnings"] == [warning]
    assert world.rows()[0][4] == days_ago(9)
    world.now = NOW + timedelta(days=60)      # the row is kept as it was read, and the warning with it
    assert world.refresh()["warnings"] == [warning]
    assert world.rows()[0][4] == days_ago(9)


def test_an_event_keeps_its_day_when_the_machines_utc_offset_changes(world):
    summer, winter = timezone(timedelta(hours=2)), timezone(timedelta(hours=1))
    world.now = datetime(2026, 7, 1, 0, 30, tzinfo=summer)
    write_change(world.vault, "undated", lines=50)
    write_change(world.vault, "stamped", lines=50, day="2026-06-30T22:10:00Z")       # 00:10 on 1 July, summer time
    write_asset(world.vault, last_test="2026-06-30")
    assert world.entry()["change_load"]["events"] == 2
    rows = world.rows()
    assert [(row[0], row[4]) for row in rows] == [("changes/stamped.md", "2026-07-01"), ("changes/undated.md", "2026-07-01")]

    world.now = datetime(2026, 11, 20, 9, 0, tzinfo=winter)      # in winter time both moments are on 30 June
    assert world.entry()["change_load"]["events"] == 2
    assert world.rows() == rows
    write_change(world.vault, "undated", lines=75)               # an edit that leaves it undated: the same day still
    assert world.entry()["change_load"]["events"] == 2
    assert world.rows()[1][3:] == (75, "2026-07-01", "2026-07-01T00:30:00+02:00")


def test_undated_events_keep_their_date_when_the_state_file_is_lost(world):
    """Without the log, the file's modification time is the best there is: 'now' would turn
    every old undated note into a change made this minute."""
    world.now = NOW - timedelta(days=60)
    notes = [write_change(world.vault, f"pr-{i}", change="config", lines=400) for i in range(5)]
    world.refresh()
    for note in notes:
        set_file_time(note, NOW - timedelta(days=60))      # as old as the notes really are
    world.now = NOW
    write_asset(world.vault, last_test=days_ago(20))
    assert world.entry()["scan_requested"] is False

    for lose in (world.state_file.unlink, lambda: world.state_file.write_bytes(b"not a database " * 99)):
        lose()
        world.service = world.new_service()
        report = world.refresh()
        entry = report["assets"][0]
        assert report["warnings"] == []
        assert entry["change_load"]["events"] == 0 and entry["status"]["state"] == "assured"
        assert entry["spike"] is False and entry["scan_requested"] is False
        assert [row[4] for row in world.rows()] == [days_ago(60)] * 5

    # with the log in place, a note counts from when Source first sees it, whatever its file says
    late = write_change(world.vault, "late", lines=50)
    set_file_time(late, NOW - timedelta(days=300))
    assert world.entry()["change_load"]["events"] == 1
    assert world.rows()[0][0] == "changes/late.md" and world.rows()[0][4] == TODAY.isoformat()


def test_file_time_is_used_when_the_state_file_cannot_be_used_and_never_a_future_one(world, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the state folder should be")
    service = A.AssetService(world.vault, blocker / "idx.sqlite", now=lambda: NOW, log=world.lines.append)
    write_asset(world.vault, last_test=days_ago(20))
    set_file_time(write_change(world.vault, "old", lines=50), NOW - timedelta(days=60))
    set_file_time(write_change(world.vault, "ahead", lines=50), NOW + timedelta(days=5))
    report = service.refresh()
    entry = A.find_entry(report, "payments-api")
    assert entry["change_load"]["events"] == 1 and entry["status"]["status_since"] is None
    assert [(e["path"], e["date"]) for e in entry["change_events"]] == [("changes/ahead.md", "2026-12-08T12:00:00+00:00")]
    assert len(report["warnings"]) == 1 and report["warnings"][0].startswith(
        "state file unavailable, so change events of deleted notes and status_since are missing, and undated "
        "change events count from their file's modification time: ")


def test_a_date_at_the_edge_of_the_calendar_is_a_warning_not_a_failure(world):
    world.now = NOW.astimezone(timezone(timedelta(hours=-5)))     # the year 1 in UTC is the year 0 here
    write_asset(world.vault, last_test=days_ago(30))
    write_change(world.vault, "first", lines=50, day="0001-01-01T00:00:00+14:00")
    write_change(world.vault, "last", lines=50, day="9999-12-31T23:59:59-14:00")
    write_change(world.vault, "early", lines=50, day="0001-01-01T00:00:00Z")       # a real moment, long before any test
    write_change(world.vault, "fine", lines=50, day=days_ago(3))
    report = world.refresh()
    assert report["warnings"] == [
        "changes/first.md: date '0001-01-01T00:00:00+14:00' is not an ISO date or datetime; using the time the note "
        "was first seen",
        "changes/last.md: date '9999-12-31T23:59:59-14:00' is not an ISO date or datetime; using the time the note "
        "was first seen"]
    assert [(row[0], row[4]) for row in world.rows()] == [
        ("changes/early.md", "0001-01-01"), ("changes/fine.md", days_ago(3)),
        ("changes/first.md", TODAY.isoformat()), ("changes/last.md", TODAY.isoformat())]
    assert report["assets"][0]["change_load"]["events"] == 3
    assert world.refresh()["warnings"] == report["warnings"]       # and again on the next run, from the kept rows


def test_one_note_that_cannot_be_logged_does_not_stop_the_others(world, monkeypatch, tmp_path):
    write_asset(world.vault, last_test=days_ago(30))
    write_change(world.vault, "pr-1", lines=50, day=days_ago(2))
    write_change(world.vault, "cursed", lines=50, day="2026-12-01")
    write_change(world.vault, "pr-2", lines=50, day=days_ago(2))
    real = A._event_time

    def event_time(when, first_seen, seen):
        if when == "2026-12-01":
            raise OverflowError("date value out of range")
        return real(when, first_seen, seen)

    monkeypatch.setattr(A, "_event_time", event_time)
    skipped = ["changes/cursed.md: change event skipped: OverflowError: date value out of range"]
    report = world.refresh()
    assert report["warnings"] == skipped and report["assets"][0]["change_load"]["events"] == 2
    assert [row[0] for row in world.rows()] == ["changes/pr-1.md", "changes/pr-2.md"]
    # the same when the events come straight from the notes
    events, warnings = A.events_from_notes(A.scan_notes(world.vault), NOW)
    assert sorted(e.path for e in events) == ["changes/pr-1.md", "changes/pr-2.md"] and warnings == skipped


def test_state_work_runs_under_the_write_lock_and_all_or_nothing(world):
    """Read-then-write has to be one step: the command line may run next to the server."""
    write_asset(world.vault)
    write_change(world.vault, "pr-1")
    world.refresh()

    def work(con):
        con.execute("SELECT count(*) FROM change_events").fetchone()       # nothing written yet
        other = sqlite3.connect(world.state_file, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        finally:
            other.close()
        return "done"

    assert world.service.store.run(work) == "done"

    def half(con):
        con.execute("INSERT INTO asset_status VALUES ('half', 'due', 'now')")
        raise RuntimeError("stopped half way")

    with pytest.raises(RuntimeError):
        world.service.store.run(half)
    con = sqlite3.connect(world.state_file)
    assert con.execute("SELECT asset FROM asset_status").fetchall() == [("payments-api",)]
    con.close()


def test_state_file_held_by_another_writer_is_waited_for_then_done_without(world, monkeypatch):
    write_asset(world.vault)
    write_change(world.vault, "pr-1", lines=50)
    since = world.entry()["status"]["status_since"]
    monkeypatch.setattr(A, "STATE_TIMEOUT_SECONDS", 0.05)
    other = sqlite3.connect(world.state_file, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        report = world.refresh()
    finally:
        other.execute("ROLLBACK")
        other.close()
    entry = report["assets"][0]
    assert entry["change_load"]["events"] == 1 and entry["status"]["status_since"] is None
    assert len(report["warnings"]) == 1 and report["warnings"][0].startswith("state file unavailable, ")
    assert not list(world.state_file.parent.glob("*.corrupt-*"))        # busy is not broken
    assert world.entry()["status"]["status_since"] == since


def test_state_file_of_the_first_layout_is_taken_over_not_moved_aside(world):
    con = sqlite3.connect(world.state_file)
    con.execute("CREATE TABLE change_events (path TEXT PRIMARY KEY, repo TEXT NOT NULL, change TEXT NOT NULL, "
                "lines INTEGER NOT NULL, event_at TEXT NOT NULL, event_day TEXT NOT NULL, first_seen TEXT NOT NULL, "
                "sha256 TEXT NOT NULL)")
    con.execute("CREATE TABLE asset_status (asset TEXT PRIMARY KEY, state TEXT NOT NULL, since TEXT NOT NULL)")
    con.execute("INSERT INTO change_events VALUES ('changes/gone.md', 'acme/payments-api', 'code', 50, '2026-12-01', "
                "'2026-12-01', '2026-12-01T10:00:00+00:00', 'abc')")
    con.execute("PRAGMA user_version = 1")
    con.commit()
    con.close()
    write_asset(world.vault, last_test=days_ago(30))
    late = write_change(world.vault, "late", lines=50)
    set_file_time(late, NOW - timedelta(days=300))
    entry = world.entry()
    assert entry["change_load"]["events"] == 2          # the logged one, and the new one from today: it has a memory
    assert not list(world.state_file.parent.glob("*.corrupt-*"))


def test_state_file_of_another_vault_is_left_untouched(world, tmp_path):
    """One run with the wrong --db must not pour a vault's events into another vault's log."""
    write_asset(world.vault, last_test=days_ago(20))
    write_change(world.vault, "pr-1", lines=50, day=days_ago(30))
    first = world.entry()
    assert first["status"]["state"] == "assured" and first["change_load"]["events"] == 0
    rows = world.rows()

    other = tmp_path / "other-vault"
    other.mkdir()
    write_asset(other, "ledger", last_test=days_ago(20))            # even with the same repository name
    for i in range(6):
        write_change(other, f"x-{i}", change="config", lines=750, day=days_ago(1))
    lines = []
    report = A.AssetService(other, world.db, now=lambda: NOW, log=lines.append).refresh()
    json.dumps(report, allow_nan=False)
    entry = report["assets"][0]
    assert entry["change_load"]["events"] == 6 and entry["scan_requested"] is True      # assessed, from its own notes
    assert entry["status"]["status_since"] is None
    assert report["warnings"] == [
        f"state file idx.state.sqlite belongs to another vault ({world.vault}) and was left untouched, so change "
        "events of deleted notes and status_since are missing, and undated change events count from their file's "
        "modification time; pass the --db that goes with this vault"]
    assert lines == []                                              # no transition recorded against the wrong memory

    assert world.rows() == rows
    again = world.entry()
    assert again["change_load"]["events"] == 0 and again["status"]["state"] == "assured"
    assert again["status"]["status_since"] == first["status"]["status_since"]
    assert world.lines == ["assets: payments-api: assured (first assessment)"]


def test_state_file_follows_a_vault_that_was_moved(world, tmp_path):
    write_asset(world.vault, last_test=days_ago(20))
    note = write_change(world.vault, "pr-1", lines=50, day=days_ago(3))
    since = world.entry()["status"]["status_since"]
    note.unlink()
    moved = world.vault.rename(tmp_path / "renamed-vault")
    service = A.AssetService(moved, world.db, now=lambda: NOW + timedelta(days=1), log=world.lines.append)
    for _ in range(2):
        report = service.refresh()
        entry = report["assets"][0]
        assert report["warnings"] == []
        assert entry["change_load"]["events"] == 1 and entry["status"]["status_since"] == since
    assert world.lines[1:] == [f"assets: state file follows the vault from {world.vault} to {moved}"]


def test_state_survives_a_full_index_rebuild_and_a_new_service(world):
    write_asset(world.vault)
    note = write_change(world.vault, "pr-1", lines=50)
    since = world.entry()["status"]["status_since"]
    note.unlink()

    fake = FakeEmbedder()
    for _ in range(2):       # the index db is rewritten from scratch; the state file is not part of it
        R.build(world.vault, world.db, "fake", {".md"}, world.vault / "models", log=lambda *a: None,
                reranker="none", full=True, embedder=fake)
    assert world.db.exists() and world.state_file.exists()

    world.now = NOW + timedelta(days=1)
    world.service = world.new_service()      # a restart: nothing in memory
    entry = world.entry()
    assert entry["change_load"]["events"] == 1 and entry["change_load"]["untested"] == 1.0
    assert entry["status"]["status_since"] == since
    assert world.lines == ["assets: payments-api: assured (first assessment)"]      # and nothing after the restart


def test_no_state_file_for_a_vault_without_assets_or_change_events(world):
    (world.vault / "guide.md").write_text("# Guide\n\nJust a note.\n")
    report = world.refresh()
    assert report["assets"] == [] and report["warnings"] == []
    assert not world.state_file.exists()
    write_change(world.vault, "pr-1")
    world.refresh()
    assert world.state_file.exists() and len(world.rows()) == 1     # logged before any asset exists


def test_change_events_are_logged_before_the_asset_is_defined(world):
    write_change(world.vault, "pr-1", lines=50)
    world.refresh()
    (world.vault / "changes" / "pr-1.md").unlink()
    world.now = NOW + timedelta(days=5)
    write_asset(world.vault, last_test=days_ago(30))
    assert world.entry()["change_load"] == {"untested": 1.0, "last_7_days": 1.0, "last_30_days": 1.0, "events": 1}


def test_corrupt_state_file_is_moved_aside_and_recreated(world):
    write_asset(world.vault)
    write_change(world.vault, "pr-1", lines=50)
    world.state_file.write_bytes(b"this is not a sqlite database, " * 40)
    entry = world.entry()
    assert entry["change_load"]["events"] == 1 and entry["status"]["status_since"] is not None
    aside = [p.name for p in world.state_file.parent.glob("idx.state.sqlite.corrupt-*")]
    assert len(aside) == 1
    assert world.lines[0].startswith(f"assets: state file unusable, moved to {aside[0]} and started afresh")
    assert len(world.rows()) == 1


def test_state_file_damaged_past_its_header_is_moved_aside_too(world):
    write_asset(world.vault)
    for i in range(300):
        write_change(world.vault, f"pr-{i}", lines=50)
    world.refresh()
    data = bytearray(world.state_file.read_bytes())
    assert len(data) > 8192
    data[4096:] = b"\x5a" * (len(data) - 4096)          # the first page still says "SQLite"
    world.state_file.write_bytes(bytes(data))
    world.service = world.new_service()
    report = world.refresh()
    assert report["warnings"] == [] and report["assets"][0]["change_load"]["events"] == 300
    assert len(list(world.state_file.parent.glob("idx.state.sqlite.corrupt-*"))) == 1
    assert len(world.rows()) == 300


def test_state_file_from_another_schema_version_is_moved_aside(world):
    con = sqlite3.connect(world.state_file)
    con.execute("CREATE TABLE change_events (something TEXT)")
    con.execute("PRAGMA user_version = 99")
    con.commit()
    con.close()
    write_asset(world.vault)
    write_change(world.vault, "pr-1", lines=50)
    assert world.entry()["change_load"]["events"] == 1
    assert len(list(world.state_file.parent.glob("idx.state.sqlite.corrupt-*"))) == 1


def test_unusable_state_location_still_assesses_from_the_vault(world, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the state folder should be")
    service = A.AssetService(world.vault, blocker / "idx.sqlite", now=lambda: NOW, log=world.lines.append)
    write_asset(world.vault)
    write_change(world.vault, "pr-1", lines=50)
    report = service.refresh()
    entry = report["assets"][0]
    assert entry["change_load"]["events"] == 1 and entry["status"]["status_since"] is None
    assert len(report["warnings"]) == 1 and report["warnings"][0].startswith("state file unavailable")


def test_events_for_repositories_no_asset_lists_are_pointed_out(world):
    write_asset(world.vault)
    write_change(world.vault, "pr-1", repo="acme/other")
    write_change(world.vault, "pr-2", repo="payments-api")       # the short name is another name
    report = world.refresh()
    assert report["assets"][0]["change_load"]["events"] == 0
    assert report["warnings"] == ["change events name repositories no asset lists: acme/other, payments-api"]


# ───────────────────────────── live inputs: raise-only ─────────────────────────────

def test_days_come_from_last_test(world):
    write_asset(world.vault, last_test=days_ago(90))
    entry = world.entry()
    assert entry["live_inputs"]["days"] == {"value": 90, "source": "derived",
                                            "evidence": {"last_test": days_ago(90)}}
    assert entry["answers"]["days"] == 90 and entry["last_test"] == days_ago(90)
    world.now = NOW + timedelta(days=10, hours=11)       # whole days: 23:00 on the 100th day
    assert world.entry()["live_inputs"]["days"]["value"] == 100
    world.now = NOW + timedelta(days=10, hours=12)
    assert world.entry()["live_inputs"]["days"]["value"] == 101


def test_never_tested_asset_is_new_whatever_it_declares(world):
    write_asset(world.vault, last_test=None, lastchange="minor")
    entry = world.entry()
    assert entry["live_inputs"]["lastchange"] == {
        "value": "new", "declared": "minor", "source": "derived",
        "evidence": {"never_tested": True, "sensitive_events": 0, "notes": []}}
    assert entry["live_inputs"]["days"] == {"value": None, "source": "derived", "evidence": {"last_test": None}}
    assert entry["confidence"] == 0 and entry["deterioration"] == 100
    assert entry["status"]["state"] == "due" and entry["status"]["reasons"] == ["New asset with no test evidence."]
    assert entry["scan_requested"] is True and entry["status"]["days_left"] == 0


def test_sensitive_change_after_the_last_test_raises_lastchange_to_sig(world):
    write_asset(world.vault, last_test=days_ago(10), lastchange="minor")
    write_change(world.vault, "before", change="sensitive", lines=500, day=days_ago(11))
    write_change(world.vault, "same-day", change="sensitive", lines=500, day=days_ago(10))
    write_change(world.vault, "code", change="code", lines=500, day=days_ago(5))
    entry = world.entry()
    assert entry["live_inputs"]["lastchange"]["value"] == "minor"
    assert entry["live_inputs"]["lastchange"]["source"] == "declared"

    write_change(world.vault, "auth", change="sensitive", lines=5, day=days_ago(9))
    entry = world.entry()
    assert entry["live_inputs"]["lastchange"] == {
        "value": "sig", "declared": "minor", "source": "derived",
        "evidence": {"never_tested": False, "sensitive_events": 1, "notes": ["changes/auth.md"]}}
    assert entry["answers"]["lastchange"] == "sig"


@pytest.mark.parametrize("declared, sensitive, last_test, expected, source", [
    ("none", False, days_ago(10), "none", "declared"),
    ("minor", False, days_ago(10), "minor", "declared"),
    ("sig", False, days_ago(10), "sig", "declared"),       # derived inputs never lower a declared answer
    ("new", False, days_ago(10), "new", "declared"),
    ("none", True, days_ago(10), "sig", "derived"),
    ("sig", True, days_ago(10), "sig", "declared"),
    ("new", True, days_ago(10), "new", "declared"),
    ("sig", False, None, "new", "derived"),
    ("new", False, None, "new", "declared"),
])
def test_lastchange_is_raise_only(world, declared, sensitive, last_test, expected, source):
    write_asset(world.vault, last_test=last_test, lastchange=declared)
    if sensitive:
        write_change(world.vault, "auth", change="sensitive", day=days_ago(1))
    live = world.entry()["live_inputs"]["lastchange"]
    assert (live["value"], live["declared"], live["source"]) == (expected, declared, source)


@pytest.mark.parametrize("declared, tags, expected, source", [
    ("medium", "finding, high", "high", "derived"),
    ("medium", "finding, critical", "high", "derived"),
    ("nohist", "finding, high", "high", "derived"),
    ("clean2", "finding, critical", "high", "derived"),
    ("clean1", "finding, medium", "clean1", "declared"),
    ("medium", "finding, low, info", "medium", "declared"),
    ("medium", "finding", "medium", "declared"),
    ("medium", "high", "medium", "declared"),              # not tagged as a finding
    ("high", "finding, critical", "high", "declared"),
    ("repeat", "finding, high", "repeat", "declared"),     # never lowered to "high"
])
def test_history_is_raise_only(world, declared, tags, expected, source):
    write_asset(world.vault, history=declared)
    write_finding(world.vault, "f1", tags=tags, asset="payments-api")
    live = world.entry()["live_inputs"]["history"]
    assert (live["value"], live["declared"], live["source"]) == (expected, declared, source)


def test_findings_link_by_asset_slug_or_by_repo_and_not_otherwise(world):
    write_asset(world.vault)
    write_finding(world.vault, "other-asset", asset="billing")
    write_finding(world.vault, "other-repo", repo="acme/billing")
    write_finding(world.vault, "unlinked")
    assert world.entry()["live_inputs"]["history"]["evidence"] == {
        "linked_findings": 0, "high_or_critical": 0, "notes": []}

    write_finding(world.vault, "by-repo", repo="https://git.example/acme/payments-api.git")
    write_finding(world.vault, "by-slug", tags="finding, critical", asset="payments-api")
    write_finding(world.vault, "minor", tags="finding, low", asset="payments-api")
    entry = world.entry()
    assert entry["live_inputs"]["history"] == {
        "value": "high", "declared": "medium", "source": "derived",
        "evidence": {"linked_findings": 3, "high_or_critical": 2,
                     "notes": ["findings/by-repo.md", "findings/by-slug.md"]}}
    # the raised history runs through the model: its driver appears, and likelihood goes up
    assert any(d.startswith("Past vulnerabilities: regression pentest") for d in entry["drivers"])
    assert entry["answers"]["history"] == "high"


def test_evidence_note_paths_are_capped_at_ten(world):
    write_asset(world.vault, last_test=days_ago(5))
    for i in range(14):
        write_change(world.vault, f"auth-{i:02d}", change="sensitive", day=days_ago(2))
        write_finding(world.vault, f"f-{i:02d}", asset="payments-api")
    live = world.entry()["live_inputs"]
    assert live["lastchange"]["evidence"]["sensitive_events"] == 14
    assert len(live["lastchange"]["evidence"]["notes"]) == 10
    assert live["history"]["evidence"]["high_or_critical"] == 14 and len(live["history"]["evidence"]["notes"]) == 10


def test_declared_unchanged_with_change_events_gets_a_warning(world):
    write_asset(world.vault, last_test=days_ago(10), lastchange="none")
    write_change(world.vault, "pr-1", day=days_ago(2))
    entry = world.entry()
    assert entry["live_inputs"]["lastchange"]["value"] == "none"
    assert len(entry["warnings"]) == 1 and entry["warnings"][0].startswith("lastchange is declared 'none', yet 1 change")


def test_recorded_change_on_a_parked_asset_requests_a_scan(world):
    """The model plans no pentest for an asset declared unchanged; the change log disagrees."""
    parked = {**LOWEST, "cif": "indirect"}
    write_asset(world.vault, answers=parked, last_test=days_ago(100))
    entry = world.entry()
    assert entry["status"]["state"] == "parked" and entry["tier"] == 2
    assert entry["scan_requested"] is False and entry["request_reasons"] == [] and entry["warnings"] == []
    assert A.tracked_state(entry) == "parked"

    for i in range(50):
        write_change(world.vault, f"pr-{i}", lines=5000, day=days_ago(40))
    entry = world.entry()
    # the model's own answer is untouched ...
    assert (entry["status"]["state"], entry["status"]["label"], entry["status"]["reasons"]) == ("parked", "No pentest", [])
    assert entry["live_inputs"]["lastchange"] == {
        "value": "none", "declared": "none", "source": "declared",
        "evidence": {"never_tested": False, "sensitive_events": 0, "notes": []}}
    assert entry["change_load"]["untested"] == 200.0 and entry["spike"] is False
    assert entry["confidence"] < 0.001 and entry["status"]["threshold"] == 0.35
    # ... and the scan is requested all the same
    assert entry["scan_requested"] is True
    assert entry["request_reasons"] == [
        "Declared unchanged, yet 50 change event(s) since the last test have taken evidence confidence to 0%, "
        "below the 35% this tier needs."]
    assert len(entry["warnings"]) == 1 and entry["warnings"][0].startswith("lastchange is declared 'none'")
    assert A.tracked_state(entry) == "parked+change"
    assert world.lines[-1] == "assets: payments-api: parked -> parked+change: " + entry["request_reasons"][0]
    assert world.service.summary()["scan_requested"] == 1


def test_a_parked_asset_stays_parked_without_change_or_above_its_threshold(world):
    parked = {**LOWEST, "cif": "indirect"}
    write_asset(world.vault, "old", answers=parked, repos=("acme/old",), last_test=days_ago(3000))
    write_asset(world.vault, "calm", answers=parked, repos=("acme/calm",), last_test=days_ago(100))
    write_asset(world.vault, "paper", answers=parked, repos=("acme/paper",), last_test=days_ago(3000))
    write_change(world.vault, "calm-1", repo="acme/calm", lines=50, day=days_ago(40))
    write_change(world.vault, "paper-1", repo="acme/paper", change="docs", lines=50, day=days_ago(40))
    (world.vault / "assets" / "_config.md").write_text("---\nweight_docs: 0\n---\n")
    by_slug = {entry["asset"]: entry for entry in world.refresh()["assets"]}
    # time alone: that is what "parked" means, and the model's call
    assert by_slug["old"]["confidence"] < 0.35 and by_slug["old"]["scan_requested"] is False
    # change, but the evidence still holds
    assert by_slug["calm"]["confidence"] > 0.35 and by_slug["calm"]["scan_requested"] is False
    assert len(by_slug["calm"]["warnings"]) == 1
    # events that weigh nothing are no change
    assert by_slug["paper"]["change_load"] == {"untested": 0.0, "last_7_days": 0, "last_30_days": 0, "events": 1}
    assert by_slug["paper"]["scan_requested"] is False
    assert {entry["status"]["state"] for entry in by_slug.values()} == {"parked"}


# ───────────────────────────── the live clock: hand-computed ─────────────────────────────

def test_clock_example_asset_90_days_13_small_code_changes(world):
    """reach inetauth (m = 0.75 x 1), 90 days, 13 code events of 21 lines:
       C = 13 x log2(1 + 21/50) = 6.5766; exponent = (90/540 + 6.5766/20) / 0.75 = 0.66066."""
    write_asset(world.vault, last_test=days_ago(90))
    for i in range(13):
        write_change(world.vault, f"pr-{i:02d}", lines=21, day=days_ago(80 - i))
    entry = world.entry()
    assert entry["clock"] == "live" and entry["answers"]["reach"] == "inetauth"
    assert entry["change_load"]["untested"] == pytest.approx(6.576582086489445)
    assert entry["change_load"]["events"] == 13
    assert entry["confidence"] == pytest.approx(0.6325883850991798, abs=1e-12)
    assert entry["confidence"] == pytest.approx(0.633, abs=5e-4)          # about 63.3%
    assert entry["deterioration"] == 37
    assert (entry["tier"], entry["score"], entry["inherent"]) == (1, 70, 79)
    assert entry["status"]["state"] == "assured" and entry["status"]["threshold"] == 0.5
    assert entry["status"]["half_life_days"] is None
    # no change in the last 30 days: (0.75 x log2(1/0.5) - 0.495496) x 540 = 137.4
    assert entry["status"]["days_left"] == 137
    assert entry["spike"] is False and entry["scan_requested"] is False and entry["request_reasons"] == []


def test_clock_same_asset_30_days_with_a_lot_of_change_is_due(world):
    """12 code events of 100 lines + 2 config events of 20 lines:
       C = 12 x log2(3) + 2 x 2 x log2(1.4) = 20.9613; confidence = 2 ** -((30/540 + C/20) / 0.75) = 0.3606."""
    write_asset(world.vault, last_test=days_ago(30))
    for i in range(12):
        write_change(world.vault, f"pr-{i:02d}", lines=100, day=days_ago(29 - i))
    for i in range(2):
        write_change(world.vault, f"deps-{i}", change="config", lines=20, day=days_ago(15 - i))
    entry = world.entry()
    assert entry["change_load"]["untested"] == pytest.approx(20.96125731733484)
    assert entry["change_load"]["untested"] == pytest.approx(20.96, abs=5e-3)
    assert entry["confidence"] == pytest.approx(0.36060936559443746, abs=1e-12)
    assert entry["deterioration"] == 64
    assert entry["tier"] == 1
    assert entry["status"]["state"] == "due" and entry["status"]["label"] == "Test now"
    assert entry["status"]["reasons"] == ["Evidence confidence is 36%, below the 50% this tier needs."]
    assert entry["status"]["days_left"] == 0
    assert entry["scan_requested"] is True
    assert entry["request_reasons"] == ["Evidence confidence is 36%, below the 50% this tier needs."]
    assert entry["live_inputs"]["lastchange"]["value"] == "minor"       # no sensitive change involved


def test_clock_one_sensitive_change_caps_confidence_at_25_percent_and_is_due(world):
    """10 days, one sensitive event of 180 lines: C = 3 x log2(4.6) = 6.6049 and the clock alone
       would say 72%, but the event makes the change significant, which caps confidence at 25%."""
    write_asset(world.vault, last_test=days_ago(10))
    write_change(world.vault, "auth", change="sensitive", lines=180, day=days_ago(3))
    entry = world.entry()
    assert entry["change_load"]["untested"] == pytest.approx(6.604901583508951)
    assert 2 ** -((10 / 540 + entry["change_load"]["untested"] / 20) / 0.75) == pytest.approx(0.7244619729517917)
    assert entry["confidence"] == 0.25 and entry["deterioration"] == 75
    assert entry["live_inputs"]["lastchange"]["value"] == "sig"
    assert entry["status"]["state"] == "due"
    assert entry["status"]["reasons"] == ["A significant change has invalidated most of the earlier evidence.",
                                          "Evidence confidence is 25%, below the 50% this tier needs."]
    assert entry["status"]["days_left"] == 0
    assert entry["scan_requested"] is True
    assert "Significant change: delta test on the changed components before release." in entry["flags"]
    assert "Significant change: delta pentest on the changed components." in entry["drivers"]


def test_clock_multiplier_follows_reach_and_effective_history(world):
    write_asset(world.vault, "inet", last_test=days_ago(90), reach="inetopen")
    write_asset(world.vault, "inside", last_test=days_ago(90), reach="internal")
    write_asset(world.vault, "clean", last_test=days_ago(90), reach="internal", history="clean2")
    write_asset(world.vault, "bad", last_test=days_ago(90), reach="internal", history="repeat")
    write_asset(world.vault, "raised", last_test=days_ago(90), reach="internal", history="clean2")
    write_finding(world.vault, "f1", asset="raised")                     # clean2 -> high: 0.7, not 2
    write_asset(world.vault, "voided", last_test=days_ago(90), reach="internal", history="clean2", lastchange="sig")
    report = world.refresh()
    confidence = {entry["asset"]: entry["confidence"] for entry in report["assets"]}
    base = 90 / 540 + 0 / 20
    assert confidence["inet"] == pytest.approx(2 ** -(base / 0.75))
    assert confidence["inside"] == pytest.approx(2 ** -(base / 1))
    assert confidence["clean"] == pytest.approx(2 ** -(base / 2))
    assert confidence["bad"] == pytest.approx(2 ** -(base / 0.5))
    assert confidence["raised"] == pytest.approx(2 ** -(base / 0.7))
    assert confidence["voided"] == 0.25       # clean history ignored after a significant change (m = 1), then capped
    assert 2 ** -(base / 1) > 0.25


def test_asset_without_repos_keeps_the_questionnaires_own_clock_exactly(world):
    for slug, days, overrides in [("a", 90, {}), ("b", 400, {"velocity": "rare", "reach": "internal"}),
                                  ("c", 200, {"history": "clean2", "velocity": "monthly"}),
                                  ("d", 10, {"lastchange": "sig"}), ("e", 700, LOWEST)]:
        write_asset(world.vault, slug, repos=None, last_test=days_ago(days), **overrides)
        write_change(world.vault, f"noise-{slug}", change="sensitive", lines=500, day=days_ago(1))    # no repo of its own
        expected = M.assess({**DEFAULTS, **overrides, "days": days})
        entry = world.entry(slug)
        assert entry["clock"] == "declared" and entry["repos"] == []
        assert entry["confidence"] == expected["status"]["conf"]
        assert entry["status"]["half_life_days"] == expected["status"]["halfLife"]
        assert entry["status"]["state"] == expected["status"]["state"]
        assert entry["status"]["reasons"] == expected["status"]["reasons"]
        left = expected["status"]["daysLeft"]
        assert entry["status"]["days_left"] == (None if math.isinf(left) else max(0, left))
        assert (entry["tier"], entry["score"], entry["inherent"]) == (expected["tier"], expected["score"], expected["inherent"])
        assert entry["flags"] == expected["flags"] and entry["drivers"] == expected["drivers"]
        assert entry["change_load"] == {"untested": 0.0, "last_7_days": 0.0, "last_30_days": 0.0, "events": 0}
        assert entry["spike"] is False


def test_live_and_declared_clocks_share_every_other_code_path(world):
    """Same answers, same days: only confidence, half-life and days-left may differ."""
    write_asset(world.vault, "live", last_test=days_ago(90))
    write_asset(world.vault, "declared", repos=None, last_test=days_ago(90))
    live, declared = world.entry("live"), world.entry("declared")
    for key in ("tier", "tier_name", "inherent", "flags", "drivers", "plan", "obligations", "objectives",
                "scope", "triggers", "floors", "answers"):
        assert live[key] == declared[key], key
    assert live["confidence"] == pytest.approx(2 ** -((90 / 540) / 0.75))
    assert declared["confidence"] == pytest.approx(0.5 ** (90 / 135))


def test_days_left_solves_for_the_threshold_at_the_trailing_30_day_rate(world):
    """20 days, 8 code events of 50 lines in the last 30 days: C = C30 = 8.
       left = (0.75 x 1 - (20/540 + 8/20)) / (1/540 + (8/30)/20) = 20.6 -> 21 days: drifting."""
    write_asset(world.vault, last_test=days_ago(20))
    for i in range(8):
        write_change(world.vault, f"pr-{i}", lines=50, day=days_ago(19 - 2 * i))
    entry = world.entry()
    assert entry["change_load"]["untested"] == 8.0 and entry["change_load"]["last_30_days"] == 8.0
    assert entry["confidence"] == pytest.approx(0.6677055562363565)
    assert entry["status"]["days_left"] == 21
    assert entry["status"]["state"] == "watch" and entry["status"]["label"] == "Drifting"
    assert entry["scan_requested"] is False

    # the same load without a recent rate lasts longer: (0.75 - 0.837037...) is negative only when below
    clock = A.live_clock(days=20, load={"untested": 8.0, "last_30_days": 0.0}, reach="inetauth",
                         lastchange="minor", history="medium", constants=C)
    assert clock.days_left(0.5) == M.js_round((0.75 - (20 / 540 + 8 / 20)) * 540) == 169
    assert clock.days_left(0.35) > clock.days_left(0.5) and clock.half_life is None
    below = A.live_clock(days=400, load={"untested": 8.0, "last_30_days": 0.0}, reach="inetauth",
                         lastchange="minor", history="medium", constants=C)
    assert below.confidence < 0.5 and below.days_left(0.5) == 0
    for capped in ("sig", "new"):
        assert A.live_clock(days=0, load={"untested": 0.0, "last_30_days": 0.0}, reach="internal",
                            lastchange=capped, history="medium", constants=C).days_left(0.5) == 0


def test_days_left_is_null_for_tier_four(world):
    write_asset(world.vault, last_test=days_ago(900), answers=LOWEST)
    entry = world.entry()
    assert entry["tier"] == 4 and entry["status"]["state"] == "baseline"
    assert entry["status"]["days_left"] is None and entry["status"]["threshold"] == 0
    assert entry["scan_requested"] is False


# ───────────────────────────── spike ─────────────────────────────

def test_spike_requests_a_scan_while_the_status_is_not_due(world):
    """3 config events of 150 lines in the last week: C7 = 3 x 2 x 2 = 12 >= 0.5 x 20."""
    write_asset(world.vault, last_test=days_ago(20))
    for i in range(3):
        write_change(world.vault, f"deps-{i}", change="config", lines=150, day=days_ago(i))
    entry = world.entry()
    assert entry["change_load"] == {"untested": 12.0, "last_7_days": 12.0, "last_30_days": 12.0, "events": 3}
    assert entry["confidence"] == pytest.approx(0.5550221618087589)
    assert entry["status"]["state"] == "watch" and entry["status"]["reasons"] == []
    assert entry["spike"] is True and entry["scan_requested"] is True
    assert entry["request_reasons"] == [
        "Change spike: 12.0 change units in the last 7 days, at or above the spike level of 10.0."]
    assert A.tracked_state(entry) == "watch+spike"
    # on an asset that is due anyway a spike is not a status of its own
    assert A.tracked_state({"valid": True, "spike": True, "status": {"state": "due"}}) == "due"
    assert A.tracked_state({"valid": False}) == "invalid"


def test_spike_level_is_inclusive_and_the_window_is_seven_days(world):
    write_asset(world.vault, "at-level", repos=("acme/a",), last_test=days_ago(20))
    write_asset(world.vault, "just-under", repos=("acme/b",), last_test=days_ago(20))
    write_asset(world.vault, "too-old", repos=("acme/c",), last_test=days_ago(20))
    for i in range(5):
        write_change(world.vault, f"a-{i}", repo="acme/a", change="config", lines=50, day=days_ago(6))      # 5 x 2.0
        write_change(world.vault, f"c-{i}", repo="acme/c", change="config", lines=150, day=days_ago(7))     # a day too old
    for i in range(4):
        write_change(world.vault, f"b-{i}", repo="acme/b", change="config", lines=50, day=days_ago(0))      # 4 x 2.0
    report = world.refresh()
    by_slug = {entry["asset"]: entry for entry in report["assets"]}
    assert by_slug["at-level"]["change_load"]["last_7_days"] == 10.0 and by_slug["at-level"]["spike"] is True
    assert by_slug["just-under"]["change_load"]["last_7_days"] == 8.0 and by_slug["just-under"]["spike"] is False
    assert by_slug["too-old"]["change_load"]["last_7_days"] == 0.0 and by_slug["too-old"]["spike"] is False
    assert by_slug["too-old"]["change_load"]["untested"] == 20.0


def test_no_spike_for_tier_four_or_a_new_asset(world):
    write_asset(world.vault, "baseline", repos=("acme/low",), last_test=days_ago(20), answers=LOWEST)
    write_asset(world.vault, "fresh", repos=("acme/new",), last_test=None)
    for i in range(6):
        write_change(world.vault, f"low-{i}", repo="acme/low", change="config", lines=750, day=days_ago(1))
        write_change(world.vault, f"new-{i}", repo="acme/new", change="config", lines=750, day=days_ago(1))
    baseline, fresh = world.entry("baseline"), world.entry("fresh")
    assert baseline["tier"] == 4 and baseline["change_load"]["last_7_days"] == 48.0
    assert baseline["spike"] is False and baseline["scan_requested"] is False
    assert baseline["status"]["state"] == "baseline"
    assert fresh["change_load"]["last_7_days"] == 48.0 and fresh["spike"] is False
    assert fresh["scan_requested"] is True and fresh["request_reasons"] == ["New asset with no test evidence."]


def test_spike_fraction_comes_from_the_config(world):
    write_asset(world.vault, last_test=days_ago(20))
    write_change(world.vault, "deps", change="config", lines=150, day=days_ago(1))      # 4 units
    assert world.entry()["spike"] is False
    (world.vault / "assets" / "_config.md").write_text("---\nspike_fraction: 0.2\n---\n")
    entry = world.entry()
    assert entry["spike"] is True
    assert entry["request_reasons"] == [
        "Change spike: 4.0 change units in the last 7 days, at or above the spike level of 4.0."]


# ───────────────────────────── report, ordering, status transitions ─────────────────────────────

def test_report_orders_scan_requests_first_then_lowest_confidence_then_invalid(world):
    write_asset(world.vault, "assured-high", last_test=days_ago(5))
    write_asset(world.vault, "assured-low", last_test=days_ago(100))
    write_asset(world.vault, "due-stale", last_test=days_ago(700))
    write_asset(world.vault, "due-new", last_test=None)
    write_asset(world.vault, "broken", reach="moon")
    write_asset(world.vault, "also-broken", velocity=None)
    report = world.refresh()
    assert [entry["asset"] for entry in report["assets"]] == [
        "due-new", "due-stale", "assured-low", "assured-high", "also-broken", "broken"]
    assert [entry["scan_requested"] for entry in report["assets"]] == [True, True, False, False, False, False]
    confidences = [entry["confidence"] for entry in report["assets"]]
    assert confidences[0] == 0 and confidences[1] < confidences[2] < confidences[3] and confidences[4:] == [None, None]
    assert report["generated_at"] == "2026-12-08T12:00:00+00:00"


def test_list_view_has_the_documented_keys_and_the_detail_view_adds_the_rest(world):
    write_asset(world.vault)
    write_asset(world.vault, "broken", reach="moon")
    report = world.refresh()
    listed = A.listing(report)
    assert list(listed) == ["generated_at", "constants", "assets", "warnings"]
    valid, invalid = listed["assets"]
    assert tuple(valid) == A.LIST_KEYS == tuple(invalid)
    assert list(valid["status"]) == ["state", "label", "reasons", "threshold", "days_left", "half_life_days", "status_since"]
    assert invalid["valid"] is False and invalid["errors"] == [
        "reach: 'moon' is not one of isolated, internal, partner, inetauth, inetopen"]
    for key in ("tier", "tier_name", "score", "inherent", "clock", "confidence", "deterioration", "status",
                "change_load", "live_inputs", "flags", "drivers"):
        assert invalid[key] is None, key
    assert (invalid["spike"], invalid["scan_requested"], invalid["request_reasons"]) == (False, False, [])

    full = A.find_entry(report, "payments-api")
    expected = M.assess(full["answers"], M.Clock(confidence=full["confidence"], days_left=lambda thr: 0))
    for key, model_key in (("plan", "plan"), ("obligations", "oblig"), ("objectives", "objectives"),
                           ("scope", "scope"), ("triggers", "triggers"), ("floors", "floors")):
        assert full[key] == expected[model_key], key
        assert full[key] or key == "floors", key        # no rule had to raise this asset's tier
    assert full["status"]["rule"] == "Test-due when evidence confidence drops below 50%, or when a trigger fires."
    assert full["components"]["loss_band"] == "€10M or more" and full["components"]["supports_cif"] is True
    assert full["base_tier"] == 1 and full["path"] == "assets/payments-api.md"
    assert A.find_entry(report, "nope") is None


def test_status_transition_is_logged_once_and_dated_once(world):
    write_asset(world.vault, last_test=days_ago(90))
    first = world.entry()
    assert first["status"]["state"] == "assured"
    assert first["status"]["status_since"] == "2026-12-08T12:00:00+00:00"
    assert world.lines == ["assets: payments-api: assured (first assessment)"]

    world.now = NOW + timedelta(days=30)
    again = world.entry()
    assert again["status"]["state"] == "assured" and again["status"]["status_since"] == first["status"]["status_since"]
    assert len(world.lines) == 1

    # time alone does it: 420 days after the test, 2 ** -((420/540) / 0.75) = 0.487 is below 50%
    world.now = NOW + timedelta(days=330)
    due = world.entry()
    assert due["status"]["state"] == "due" and due["confidence"] == pytest.approx(2 ** -((420 / 540) / 0.75))
    assert due["status"]["status_since"] == "2027-11-03T12:00:00+00:00"
    assert world.lines[1:] == ["assets: payments-api: assured -> due: Evidence confidence is 49%, below the 50% this tier needs."]

    world.now = NOW + timedelta(days=340)
    for _ in range(3):
        later = world.entry()
    assert later["status"]["status_since"] == "2027-11-03T12:00:00+00:00" and len(world.lines) == 2

    # someone records the retest: back to assured, logged once more
    write_asset(world.vault, last_test=(world.now.date() - timedelta(days=1)).isoformat())
    assert world.entry()["status"]["state"] == "assured"
    assert world.lines[2:] == ["assets: payments-api: due -> assured"]


def test_drifting_is_a_transition_of_its_own(world):
    write_asset(world.vault, last_test=days_ago(90))
    world.refresh()
    world.now = NOW + timedelta(days=290)      # 380 days since the test; below 50% at 0.75 x 540 = 405
    entry = world.entry()
    assert entry["status"]["state"] == "watch" and entry["status"]["days_left"] == 25
    assert entry["confidence"] > 0.5 and entry["scan_requested"] is False
    assert world.lines[1:] == ["assets: payments-api: assured -> watch"]


def test_a_second_spike_under_the_same_status_gets_a_new_status_since(world):
    """status_since is the consumer's dedup key, so each spike needs one of its own."""
    spike_reason = "Change spike: 1.0 change units in the last 7 days, at or above the spike level of 1.0."
    write_asset(world.vault, last_test=days_ago(1))
    (world.vault / "assets" / "_config.md").write_text("---\nspike_fraction: 0.05\n---\n")    # spikes that stay small
    assert world.entry()["status"]["status_since"] == "2026-12-08T12:00:00+00:00"

    write_change(world.vault, "pr-1", lines=50)
    world.now = NOW + timedelta(days=1)
    first = world.entry()
    assert first["spike"] is True and first["status"]["state"] == "assured" and first["scan_requested"] is True
    assert first["status"]["reasons"] == [] and first["request_reasons"] == [spike_reason]
    assert first["status"]["status_since"] == "2026-12-09T12:00:00+00:00"

    world.now = NOW + timedelta(days=9)        # the week is over
    calm = world.entry()
    assert calm["spike"] is False and calm["status"]["state"] == "assured" and calm["scan_requested"] is False
    assert calm["status"]["status_since"] == "2026-12-17T12:00:00+00:00"

    write_change(world.vault, "pr-2", lines=50)
    world.now = NOW + timedelta(days=10)
    second = world.entry()
    assert second["spike"] is True and second["status"]["state"] == "assured"     # the same status as the first time
    assert second["status"]["status_since"] == "2026-12-18T12:00:00+00:00"        # yet a new key
    assert world.lines[1:] == [
        f"assets: payments-api: assured -> assured+spike: {spike_reason}",
        "assets: payments-api: assured+spike -> assured",
        f"assets: payments-api: assured -> assured+spike: {spike_reason}"]


def test_invalid_and_removed_assets_are_transitions_too(world):
    path = write_asset(world.vault, last_test=days_ago(90))
    world.refresh()
    write_asset(world.vault, last_test=days_ago(90), reach="moon", velocity="warp")
    assert world.entry()["valid"] is False
    path.unlink()
    assert world.refresh()["assets"] == []
    assert world.lines == [
        "assets: payments-api: assured (first assessment)",
        "assets: payments-api: assured -> invalid: reach: 'moon' is not one of isolated, internal, partner, "
        "inetauth, inetopen (and 1 more)",
        "assets: payments-api: invalid -> removed (no asset file any more)"]


def test_an_asset_that_cannot_be_scored_does_not_hide_the_others(world, monkeypatch):
    write_asset(world.vault, "good")
    write_asset(world.vault, "cursed")
    real = M.assess

    def assess(answers, clock=None):
        if answers["days"] == 90 and clock is not None and world.cursed:
            world.cursed = False
            raise RuntimeError("boom")
        return real(answers, clock)

    world.cursed = True
    monkeypatch.setattr(M, "assess", assess)
    report = world.refresh()
    by_slug = {entry["asset"]: entry for entry in report["assets"]}
    assert by_slug["cursed"]["valid"] is False
    assert by_slug["cursed"]["errors"] == ["could not be scored: RuntimeError: boom"]
    assert by_slug["good"]["valid"] is True and by_slug["good"]["score"] == 70


def test_summary_rescores_the_last_inputs_at_the_present_time(world, monkeypatch):
    write_asset(world.vault, last_test=days_ago(90))
    write_asset(world.vault, "broken", reach="moon")
    assert world.service.summary() == {"count": 2, "scan_requested": 0, "invalid": 1}

    monkeypatch.setattr(A, "scan_notes", lambda *args, **kwargs: pytest.fail("summary must not walk the vault"))
    monkeypatch.setattr(world.service.store, "run", lambda work: pytest.fail("summary must not touch the state file"))
    lines = len(world.lines)
    world.now = NOW + timedelta(days=400)
    assert world.service.summary() == {"count": 2, "scan_requested": 1, "invalid": 1}
    assert len(world.lines) == lines            # and it records no transition: GET /assets does

    write_asset(world.vault, "third", last_test=None)       # the asset files themselves are read anew
    assert world.service.summary() == {"count": 3, "scan_requested": 2, "invalid": 1}


def test_summary_is_kept_until_the_day_the_asset_files_or_the_inputs_change(world, monkeypatch):
    write_asset(world.vault, last_test=days_ago(90))
    assert world.service.summary() == {"count": 1, "scan_requested": 0, "invalid": 0}
    loads = []
    real = A.load_assets
    monkeypatch.setattr(A, "load_assets", lambda vault, today: loads.append(1) or real(vault, today))
    for _ in range(3):
        world.service.summary()["count"] = 99          # the caller's copy: /health adds to it
    assert world.service.summary() == {"count": 1, "scan_requested": 0, "invalid": 0}
    assert loads == []                                 # polled four times, nothing read again

    write_asset(world.vault, "second", last_test=None)
    assert world.service.summary() == {"count": 2, "scan_requested": 1, "invalid": 0} and len(loads) == 1
    (world.vault / "assets" / "_config.md").write_text("---\nhalf_life_days: 1\n---\n")
    assert world.service.summary()["scan_requested"] == 2 and len(loads) == 2
    world.now = NOW + timedelta(days=1)
    world.service.summary()
    assert len(loads) == 3
    world.refresh()                                    # new inputs (and one read of its own)
    world.service.summary()
    world.service.summary()
    assert len(loads) == 5


def test_each_asset_is_scored_on_its_own_events_and_findings(world):
    write_asset(world.vault, "one", repos=("acme/one", "acme/shared", "ACME/One.git"), last_test=days_ago(30))
    write_asset(world.vault, "two", repos=("acme/two", "acme/shared"), last_test=days_ago(30))
    write_asset(world.vault, "none", repos=(), last_test=days_ago(30))
    write_change(world.vault, "a", repo="acme/one", lines=50, day=days_ago(2))
    write_change(world.vault, "b", repo="acme/shared", lines=50, day=days_ago(2))
    write_change(world.vault, "c", repo="acme/two", lines=50, day=days_ago(2))
    write_change(world.vault, "d", repo="acme/elsewhere", lines=50, day=days_ago(2))
    write_finding(world.vault, "both", asset="one", repo="acme/one")        # two links, one finding
    write_finding(world.vault, "shared", repo="acme/shared")
    write_finding(world.vault, "by-slug", asset="none")
    by_slug = {entry["asset"]: entry for entry in world.refresh()["assets"]}
    assert [e["path"] for e in by_slug["one"]["change_events"]] == ["changes/b.md", "changes/a.md"]
    assert [e["path"] for e in by_slug["two"]["change_events"]] == ["changes/c.md", "changes/b.md"]
    assert by_slug["none"]["change_events"] == []
    assert by_slug["one"]["live_inputs"]["history"]["evidence"]["notes"] == ["findings/both.md", "findings/shared.md"]
    assert by_slug["two"]["live_inputs"]["history"]["evidence"]["notes"] == ["findings/shared.md"]
    assert by_slug["none"]["live_inputs"]["history"]["evidence"]["notes"] == ["findings/by-slug.md"]


def test_naive_clock_is_taken_as_local_time(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    write_asset(vault, last_test=days_ago(90))
    service = A.AssetService(vault, tmp_path / "idx.sqlite", now=lambda: datetime(2026, 12, 8, 12, 0), log=lambda m: None)
    report = service.refresh()
    assert report["assets"][0]["live_inputs"]["days"]["value"] == 90
    assert datetime.fromisoformat(report["generated_at"]).tzinfo is not None


# ───────────────────────────── command line ─────────────────────────────

def test_cli_prints_the_table_and_json(tmp_path, capsys):
    vault = tmp_path / "vault"
    vault.mkdir()
    today = date.today()
    write_asset(vault, last_test=(today - timedelta(days=30)).isoformat())
    write_asset(vault, "fresh", repos=("acme/new",), last_test=None)
    write_asset(vault, "broken", reach="moon")
    write_change(vault, "pr-1", lines=50)
    args = ["--vault", str(vault), "--db", str(tmp_path / "idx.sqlite")]

    A.main(args)
    out = capsys.readouterr()
    rows = out.out.splitlines()
    assert rows[0].split() == ["ASSET", "TIER", "SCORE", "CONF", "STATUS", "DAYS", "LEFT", "UNTESTED", "7", "DAYS", "SCAN"]
    assert rows[1].split() == ["fresh", "1", "76", "0%", "Test", "now", "0", "0.00", "0.00", "yes"]
    assert rows[2] == "  - New asset with no test evidence."
    assert rows[3].split()[:3] == ["payments-api", "1", "70"] and rows[3].split()[-3:] == ["1.00", "1.00", "no"]
    assert rows[4].split() == ["broken", "-", "-", "-", "invalid", "-", "-", "-", "-"]
    assert rows[5] == "  ! reach: 'moon' is not one of isolated, internal, partner, inetauth, inetopen"
    assert "first assessment" in out.err and (tmp_path / "idx.state.sqlite").exists()

    A.main(args + ["--json"])
    listed = json.loads(capsys.readouterr().out)
    assert [entry["asset"] for entry in listed["assets"]] == ["fresh", "payments-api", "broken"]

    A.main(args + ["--asset", "payments-api"])
    detail = capsys.readouterr().out
    assert "Scope:" in detail and "Plan:" in detail and "  method: Manual pentest by senior testers" in detail
    A.main(args + ["--asset", "payments-api", "--json"])
    assert json.loads(capsys.readouterr().out)["plan"]["interval"] == "12 months at most."

    with pytest.raises(SystemExit, match="no asset 'nope'"):
        A.main(args + ["--asset", "nope"])


def test_cli_with_another_vaults_db_warns_and_changes_nothing(tmp_path, capsys):
    """`assets.py --vault OTHER` with the default --db: the mistake the state file guards against."""
    mine, other, db = tmp_path / "mine", tmp_path / "other", tmp_path / "index" / "source.sqlite"
    for vault in (mine, other):
        vault.mkdir()
        write_asset(vault, last_test=(date.today() - timedelta(days=20)).isoformat())
    for i in range(6):
        write_change(other, f"x-{i}", change="config", lines=750)
    A.main(["--vault", str(mine), "--db", str(db)])
    state = db.with_name("source.state.sqlite")
    before = state.read_bytes()
    assert "payments-api  1" in capsys.readouterr().out

    A.main(["--vault", str(other), "--db", str(db)])
    captured = capsys.readouterr()
    assert "Test now" in captured.out and "warning: state file source.state.sqlite belongs to another vault" in captured.out
    assert captured.err == "" and state.read_bytes() == before

    A.main(["--vault", str(mine), "--db", str(db), "--json"])
    mine_again = json.loads(capsys.readouterr().out)["assets"][0]
    assert mine_again["change_load"]["events"] == 0 and mine_again["status"]["state"] == "assured"


def test_cli_without_assets_says_so(tmp_path, capsys):
    (tmp_path / "vault").mkdir()
    A.main(["--vault", str(tmp_path / "vault"), "--db", str(tmp_path / "idx.sqlite")])
    assert capsys.readouterr().out == "no assets (looked for assets/<slug>.md in the vault)\n"
    assert not (tmp_path / "idx.state.sqlite").exists()
