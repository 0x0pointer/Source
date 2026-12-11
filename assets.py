#!/usr/bin/env python3
"""Asset assessment for one Source vault: which assets are due for a security test.

    .venv/bin/python assets.py                          # vault = $SOURCE_VAULT or ./source
    .venv/bin/python assets.py --vault ~/eng/source --db ~/eng/index/source.sqlite
    .venv/bin/python assets.py --asset payments-api     # one asset, with plan and scope
    .venv/bin/python assets.py --json
    .venv/bin/python assets.py --propose-dry-run       # what would be proposed to agent-smith's scheduler

What it reads (docs/assets.md has the formats and the formulas):

  <vault>/assets/<slug>.md    one asset: the questionnaire answers as frontmatter
  <vault>/assets/_config.md   optional: overrides for the constants below, and `scan_targets`
  any note with `repo:` and `change:` frontmatter    one change to a repository
  any note tagged `finding` with `asset:` or `repo:` a finding against an asset

and what it keeps, next to the index db (which is rewritten on every build and so cannot hold
it): <db stem>.state.sqlite with every change event ever seen, including those whose note was
deleted since, and the last status of each asset. The state file belongs to one vault: give
--db whenever you give --vault.

The scoring itself is asset_model.py, a port of the draft questionnaire. This module feeds it
three live inputs (days since the last test, change since the last test, findings history)
and, for an asset that lists its repositories, replaces the questionnaire's evidence clock by
one driven by the change events. serve_http.py serves the result at GET /assets and re-runs
it after every rebuild; the command above prints the same thing without a server.

An asset may also declare a `target` and a `depth`. They are only carried along here: what is
done with them (proposing a scan to agent-smith's scheduler, from the HTTP service) is
proposals.py. This command shows the state of those proposals and makes no network calls.

The constants are uncalibrated placeholders.
"""
from __future__ import annotations

import argparse
import dataclasses
import difflib
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import asset_model as M
import source_rag as R

ASSETS_DIR = "assets"
CONFIG_NAME = "_config.md"
STATE_SUFFIX = ".state.sqlite"
STATE_SCHEMA_VERSION = 3
STATE_TIMEOUT_SECONDS = 2      # another process (the CLI next to a server) holds the state file
MAX_FRONTMATTER_LINE_CHARS = 4000   # a longer frontmatter line is skipped, not parsed
MIN_CONSTANT = 1e-6            # the range a constant from assets/_config.md has to be in
MAX_CONSTANT = 1e6             # (0 is also fine for a weight and the size floor)
MAX_SLUG_CHARS = 80
MAX_NAME_CHARS = 160
MAX_REPO_CHARS = 200
MAX_TARGET_CHARS = 400         # of a declared scan target; proposals.py decides what a target may be
MAX_LINES = 999_999_999
MAX_EVIDENCE_PATHS = 10        # note paths listed as evidence for one derived input
MAX_EVENTS_LISTED = 20         # change events listed by GET /assets/<slug>
MAX_WARNINGS = 100             # in one report; and per asset or file, MAX_MESSAGES of a kind
MAX_MESSAGES = 20
MAX_UNKNOWN_KEYS = 50          # of one asset file that get looked at one by one
MAX_QUOTED_CHARS = 60          # of a value from a file, when a message quotes it
MAX_LOG_CHARS = 500
CHANGE_TYPES = ("sensitive", "config", "code", "docs")
SEVERITIES = ("critical", "high", "medium", "low", "info")
RAISING_SEVERITIES = ("critical", "high")   # a linked finding this severe raises the history
FINDING_TAG = "finding"
SPIKE_DAYS = 7                 # the window a change spike is measured over
RATE_DAYS = 30                 # the window the "if change continues like this" rate comes from
FUTURE_GRACE_DAYS = 1          # a declared date this far ahead of the reading clock is still believed

_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]*\Z")
_REPO_VALUE = re.compile(r"[A-Za-z0-9._~:/@+-]+\Z")
_SCHEME_HOST = re.compile(r"[a-z][a-z0-9+.-]*://[^/]*/?")
_SCP_HOST = re.compile(r"[^/@:\s]+@[^/@:\s]+:")           # git@host:group/name
_KEY_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)[ \t]*:(?:[ \t]+(.*)|[ \t]*)\Z")
_ITEM_LINE = re.compile(r"[ \t]*-(?:[ \t]+(.*)|[ \t]*)\Z")
_COMMENT = re.compile(r"(?:^|[ \t])#")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_WHEN = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})(?:[T ]([0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?)"
                   r"(Z|[+-][0-9]{2}(?::?[0-9]{2})?)?)?\Z")
_WHOLE_NUMBER = re.compile(r"[0-9]{1,9}\Z")
_PLAIN_NUMBER = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")


@dataclass(frozen=True)
class Constants:
    """The live evidence clock's numbers. Uncalibrated placeholders; assets/_config.md
    overrides any of them by name."""
    half_life_days: float = 540.0    # H: with no change at all, confidence halves this slowly
    change_capacity: float = 20.0    # C0: this much untested change also halves confidence
    weight_sensitive: float = 3.0    # authentication, authorisation, crypto, session, permissions
    weight_config: float = 2.0       # dependency manifests, API routes, infrastructure or CI config
    weight_code: float = 1.0
    weight_docs: float = 0.2         # docs and tests
    size_scale_lines: float = 50.0   # size factor = log2(1 + lines / this) ...
    size_cap: float = 4.0            # ... but at most this
    size_floor: float = 0.25         # ... and at least this, so a change of unknown size counts
    spike_fraction: float = 0.5      # a spike: this fraction of C0 within SPIKE_DAYS


# ───────────────────────────── frontmatter ─────────────────────────────

@dataclass
class Frontmatter:
    data: dict            # key -> str, or list[str] for `[a, b]` and `- item` lists
    body: str
    problems: list        # lines that could not be read; they are skipped, not fatal
    duplicates: list      # keys given more than once (the last one is in data)
    found: bool


def parse_frontmatter(text: str) -> Frontmatter:
    """Read flat `key: value` frontmatter: scalars, `[a, b]` lists and `- item` block lists.

    Not YAML: no nesting, no block scalars. Tolerant where source_rag's own frontmatter scan
    is not (a BOM, spaces after a `---`, a closing `---` at the very end of the file; CRLF both
    read, once Python has opened the file as text), so a file can be read here and still be
    indexed with its frontmatter as note text; load_asset() warns about that."""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    end = None
    if lines[0].rstrip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None:
        return Frontmatter({}, text, [], [], False)

    data, problems, duplicates = {}, [], []
    open_key = None   # the last key, while it has no value yet: a block list may follow
    for number, line in enumerate(lines[1:end], 2):
        if len(line) > MAX_FRONTMATTER_LINE_CHARS:
            open_key = None
            problems.append(f"line {number}: longer than {MAX_FRONTMATTER_LINE_CHARS} characters, skipped")
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        item = _ITEM_LINE.match(line)
        if item:
            if open_key is None:
                problems.append(f"line {number}: list item without a key")
                continue
            value, problem = _scalar(item.group(1) or "")
            if not isinstance(data[open_key], list):
                data[open_key] = []
            if value:
                data[open_key].append(value)
        else:
            key_line = _KEY_LINE.match(line)
            if not key_line:
                open_key = None
                problems.append(f"line {number}: not a `key: value` line")
                continue
            key = key_line.group(1)
            value, problem = _value(key_line.group(2) or "")
            if key in data:
                duplicates.append(key)
            data[key] = value
            open_key = key if value == "" else None
        if problem:
            problems.append(f"line {number}: {problem}")
    return Frontmatter(data, "\n".join(lines[end + 1:]), _capped(problems), duplicates, True)


def _value(raw: str):
    """(value, problem) for the text after `key:`."""
    raw = raw.strip()
    if not raw or raw.startswith("#"):
        return "", None
    if raw[0] in "{|>":
        return "", "nested mappings and block scalars are not supported"
    if raw[0] != "[":
        return _scalar(raw)
    items, rest = _split_flow_list(raw)
    if rest is None:
        return items, "list is missing its closing ]"
    rest = rest.strip()
    return items, None if not rest or rest.startswith("#") else "text after the closing ]"


def _split_flow_list(raw: str):
    """`[a, "b, c", d] rest` -> (["a", "b, c", "d"], " rest"); rest is None without a `]`."""
    items, current, quote, i = [], [], None, 1
    has_text = False     # whether the item so far holds anything but white space
    while i < len(raw):
        ch = raw[i]
        if quote:
            current.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(raw):
                current.append(raw[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'" and not has_text:
            quote = ch
            current.append(ch)
            has_text = True
        elif ch in ",]":
            item = _scalar("".join(current), comments=False)[0]
            if item:
                items.append(item)
            current, has_text = [], False
            if ch == "]":
                return items, raw[i + 1:]
        else:
            current.append(ch)
            has_text = has_text or not ch.isspace()
        i += 1
    item = _scalar("".join(current), comments=False)[0]
    return (items + [item] if item else items), None


def _scalar(raw: str, comments: bool = True):
    """(text, problem) for one scalar: quotes removed, a trailing ` # comment` dropped."""
    raw = raw.strip()
    if raw[:1] == '"':
        out, i = [], 1
        while i < len(raw) and raw[i] != '"':
            if raw[i] == "\\" and i + 1 < len(raw):
                i += 1
            out.append(raw[i])
            i += 1
        return "".join(out), _after_quote(raw, i)
    if raw[:1] == "'":
        out, i = [], 1
        while i < len(raw):
            if raw[i] == "'":
                if raw[i + 1:i + 2] != "'":     # '' is a literal quote
                    break
                i += 1
            out.append(raw[i])
            i += 1
        return "".join(out), _after_quote(raw, i)
    if comments:
        comment = _COMMENT.search(raw)
        if comment:
            raw = raw[:comment.start()]
    return raw.strip(), None


def _after_quote(raw: str, close: int):
    if close >= len(raw):
        return "quoted value is missing its closing quote"
    rest = raw[close + 1:].strip()
    return None if not rest or rest.startswith("#") else "text after the closing quote"


def _as_list(value) -> list:
    """A frontmatter value as a list: `[a, b]`, a block list, or the scalar `a, b`."""
    if isinstance(value, list):
        return value
    return [part.strip() for part in value.split(",") if part.strip()]


# ───────────────────────────── names ─────────────────────────────

def valid_slug(value) -> bool:
    return isinstance(value, str) and len(value) <= MAX_SLUG_CHARS and bool(_SLUG.match(value))


def normalise_repo(value: str) -> str:
    """The form repository names are compared in: lowercased, without surrounding whitespace,
    a leading scheme and host (`https://host/`, also `git@host:`), or a trailing `.git` or `/`.
    Returns "" when nothing is left."""
    name = value.strip().lower()
    lead = _SCHEME_HOST.match(name) or _SCP_HOST.match(name)
    if lead:
        name = name[lead.end():]
    end = len(name)
    while True:      # one slice at the end, however many suffixes there are
        if name.endswith("/", 0, end):
            end -= 1
        elif name.endswith(".git", 0, end):
            end -= 4
        else:
            break
    return name[:end].strip()


def valid_repo_value(value) -> bool:
    """Whether /ingest may write `value` after `repo:`. One line of URL characters, so it can
    neither break out of its frontmatter line nor be cut short as a comment."""
    return (isinstance(value, str) and 0 < len(value) <= MAX_REPO_CHARS
            and bool(_REPO_VALUE.match(value)) and bool(normalise_repo(value)))


def parse_when(value: str):
    """An ISO date (-> date) or datetime (-> datetime, aware if it had an offset); else None.
    Also None for a datetime at the edge of the calendar that its offset pushes off it
    (0001-01-01T00:00+14:00): nothing can be computed with one."""
    match = _WHEN.match(value.strip())
    if not match:
        return None
    day, clock, offset = match.groups()
    try:
        if clock is None:
            return date.fromisoformat(day)
        if offset in (None, "Z"):
            offset = "" if offset is None else "+00:00"
        elif ":" not in offset:
            offset = offset[:3] + ":" + (offset[3:] or "00")
        parsed = datetime.fromisoformat(f"{day}T{clock}{offset}")
        if parsed.tzinfo is not None:
            parsed.astimezone(timezone.utc)
        return parsed
    except (ValueError, OverflowError):
        return None


# ───────────────────────────── asset definition files ─────────────────────────────

ASSET_KEYS = ("name", "repos", "last_test", "tags", "target", "depth") + M.FIELDS
CONFIG_LIST_KEYS = ("scan_targets",)    # keys of assets/_config.md that are not constants (proposals.py)


@dataclass
class AssetDef:
    slug: str
    path: str                         # relative to the vault
    name: str
    repos: list = field(default_factory=list)       # normalised
    last_test: date | None = None
    answers: dict = field(default_factory=dict)     # field id -> option id, the valid ones
    tags: list = field(default_factory=list)
    target: str | None = None         # as declared, unchecked: what a scan of this asset is aimed at
    depth: str | None = None          # as declared, unchecked
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors


def load_asset(slug: str, path: str, text: str, today: date) -> AssetDef:
    """Read and validate one asset file. Never raises: what is wrong ends up in .errors (the
    asset is then not scored) or .warnings (it still is)."""
    asset = AssetDef(slug=slug, path=path, name=slug)
    fm = parse_frontmatter(text)
    if not fm.found:
        asset.errors.append("no frontmatter: the file must start with a --- block holding the answers")
        return asset
    data = fm.data
    asset.warnings.extend(f"frontmatter {problem}" for problem in fm.problems)
    for key in dict.fromkeys(fm.duplicates):
        asset.errors.append(f"key '{_clip(key)}' appears more than once")
    if data and not R._split_frontmatter(text)[0]:
        asset.warnings.append(
            "the indexer does not recognise this frontmatter (a byte order mark, spaces after a ---, or "
            "no line break after the closing ---), so the answers are indexed as note text and show up in "
            "search; save the file without a BOM and with a line break after the closing ---")

    unknown = [key for key in data if key not in ASSET_KEYS]
    for key in unknown[:MAX_UNKNOWN_KEYS]:
        close = difflib.get_close_matches(key.lower(), ASSET_KEYS, n=1, cutoff=0.8) if len(key) <= 40 else []
        if close:
            asset.errors.append(f"unknown key '{_clip(key)}': did you mean '{close[0]}'?")
        elif key == "days":
            asset.warnings.append("key 'days' ignored: days since the last test come from last_test")
        else:
            asset.warnings.append(f"unknown key '{_clip(key)}' ignored")
    if len(unknown) > MAX_UNKNOWN_KEYS:
        asset.warnings.append(f"{len(unknown) - MAX_UNKNOWN_KEYS} more unknown keys ignored")

    name = data.get("name", "")
    if isinstance(name, list):
        asset.errors.append("name must be one value, not a list")
    elif name:
        asset.name = name

    for raw in _as_list(data.get("repos", [])):
        repo = normalise_repo(raw)
        if not repo:
            asset.errors.append(f"repos: '{_clip(raw)}' is not a repository name")
        elif repo not in asset.repos:
            asset.repos.append(repo)
    asset.tags = _clean_tags(data.get("tags", []))
    # Carried along as declared. Neither makes the asset invalid: a target that cannot be used
    # only means that no scan is proposed for it, and the proposal state says why.
    asset.target = _declared(data.get("target")) or None
    asset.depth = _declared(data.get("depth")) or None

    for field_id in M.FIELDS:
        value = data.get(field_id)
        if isinstance(value, list):
            asset.errors.append(f"{field_id} must be one value, not a list")
        elif value:
            if value in M.OPTIONS[field_id]:
                asset.answers[field_id] = value
            else:
                asset.errors.append(f"{field_id}: '{_clip(value)}' is not one of {', '.join(M.OPTIONS[field_id])}")
    missing = [field_id for field_id in M.FIELDS if not data.get(field_id)]
    if missing:
        asset.errors.append("missing answers: " + ", ".join(missing))

    last_test = data.get("last_test", "")
    if isinstance(last_test, list):
        asset.errors.append("last_test must be one date, not a list")
    elif last_test:
        try:
            parsed = date.fromisoformat(last_test) if _DAY.match(last_test) else None
        except ValueError:
            parsed = None
        if parsed is None:
            asset.errors.append(f"last_test: '{_clip(last_test)}' is not a date (YYYY-MM-DD)")
        elif parsed > today:
            asset.errors.append(f"last_test: {last_test} is in the future")
        else:
            asset.last_test = parsed
    return asset


def load_assets(vault: Path, today: date):
    """(assets sorted by slug, warnings, readable) for <vault>/assets/*.md. Files whose name
    starts with "_" are not assets. `readable` is False when it is not known which assets
    exist: the folder could not be listed, or the vault itself is not there (unmounted, say),
    which must not be taken for "every asset was removed"."""
    folder = vault / ASSETS_DIR
    assets, warnings = [], []
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return assets, warnings, vault.is_dir()
    except OSError as exc:
        return assets, [f"{ASSETS_DIR}/: cannot be read: {_describe(exc)}"], False
    for file_name in names:
        path = folder / file_name
        if not file_name.lower().endswith(".md") or file_name.startswith("_") or not path.is_file():
            continue
        slug, rel = file_name[:-3], f"{ASSETS_DIR}/{file_name}"
        if not valid_slug(slug):
            warnings.append(f"{rel}: not an asset: the file name must be a slug of a-z, 0-9, '.', '_' "
                            f"or '-' (at most {MAX_SLUG_CHARS} characters) followed by .md")
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            asset = AssetDef(slug=slug, path=rel, name=slug, errors=[f"cannot be read: {_describe(exc)}"])
        else:
            asset = load_asset(slug, rel, text, today)
        assets.append(asset)
    return assets, warnings, True


def load_config(vault: Path):
    """(Constants, warnings): the defaults, overridden by assets/_config.md frontmatter.
    A value that makes no sense is ignored with a warning, never an error."""
    rel = f"{ASSETS_DIR}/{CONFIG_NAME}"
    defaults = Constants()
    try:
        text = (vault / ASSETS_DIR / CONFIG_NAME).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return defaults, []
    except OSError as exc:
        return defaults, [f"{rel}: cannot be read, using the defaults: {_describe(exc)}"]
    fm = parse_frontmatter(text)
    if not fm.found:
        return defaults, [f"{rel}: no frontmatter, so the defaults are used: the constants go between two "
                          "--- lines at the top of the file"]
    names = {f.name for f in dataclasses.fields(Constants)}
    warnings = [f"{rel}: {problem}" for problem in fm.problems]
    values = {}
    for key, raw in fm.data.items():
        if key in CONFIG_LIST_KEYS:
            continue
        if key not in names:
            warnings.append(f"{rel}: unknown key '{_clip(key)}' ignored")
            continue
        # plain digits only: float() would also take "1_0", "infinity" and other alphabets' digits
        number = float(raw) if isinstance(raw, str) and _PLAIN_NUMBER.match(raw) else math.nan
        positive = not key.startswith("weight_") and key != "size_floor"    # a weight or the floor may be 0
        if not math.isfinite(number) or number < 0 or (positive and number == 0):
            need = "a number above 0" if positive else "a number of 0 or more"
            warnings.append(f"{rel}: {key} must be {need}; keeping {getattr(defaults, key):g}")
            continue
        if number > MAX_CONSTANT or (number < MIN_CONSTANT and (positive or number > 0)):
            # absurd values overflow the arithmetic further on; no real setting is near these
            warnings.append(f"{rel}: {key} must be between 0.000001 and 1000000{'' if positive else ', or 0'}; "
                            f"keeping {getattr(defaults, key):g}")
            continue
        values[key] = number
    constants = dataclasses.replace(defaults, **values)
    if constants.size_floor > constants.size_cap:
        warnings.append(f"{rel}: size_floor is above size_cap; keeping the defaults for both")
        constants = dataclasses.replace(constants, size_floor=defaults.size_floor, size_cap=defaults.size_cap)
    return constants, warnings


def _declared(value) -> str:
    """One declared value as text; a list is joined, so that it reads as what was written."""
    return ", ".join(value) if isinstance(value, list) else (value or "")


def _clean_tags(value) -> list:
    """Tags the way source_rag reads them: quotes and a leading # dropped."""
    tags = (item.strip().strip("\"'").lstrip("#").strip() for item in _as_list(value))
    return [tag for tag in tags if tag]


def _describe(exc: BaseException) -> str:
    return _clip(" ".join(f"{type(exc).__name__}: {exc}".split()), 200)


def _capped(messages: list, limit: int = MAX_MESSAGES) -> list:
    if len(messages) <= limit:
        return messages
    return messages[:limit] + [f"... and {len(messages) - limit} more"]


def _clip(value, limit: int = MAX_QUOTED_CHARS) -> str:
    """Text that came out of a file, fit to be quoted in a message or a log line: printable
    characters only, and not much of it."""
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return text if len(text) <= limit else text[:limit] + "..."


# ───────────────────────────── notes: change events and findings ─────────────────────────────

@dataclass(frozen=True)
class NoteFacts:
    """What one note says about a repository or an asset; all None/empty for most notes."""
    repo: str | None = None          # normalised
    asset: str | None = None
    severity: str | None = None      # set for a finding note: "critical" ... "info", or ""
    change: str | None = None        # set for a usable change event
    lines: int = 0
    when: str | None = None          # the declared date, unparsed
    sha256: str = ""
    problems: tuple = ()
    modified: float | None = None    # the file's mtime, for a change event that scan_notes() read


def note_facts(raw: bytes) -> NoteFacts:
    """Classify one note from its frontmatter. Never raises."""
    if not raw.lstrip(b"\xef\xbb\xbf").startswith(b"---"):
        return NoteFacts()
    fm = parse_frontmatter(raw.decode("utf-8", errors="replace"))
    data = fm.data
    if not fm.found or not ({"repo", "asset", "change"} & set(data)):
        return NoteFacts()
    problems = []
    repo = data.get("repo")
    if repo is not None:
        repo = normalise_repo(repo) if isinstance(repo, str) else ""
        if not repo:
            repo = None
            problems.append("repo is not a repository name")
    asset = data.get("asset")
    asset = asset if valid_slug(asset) else None
    tags = [tag.lower() for tag in _clean_tags(data.get("tags", []))]
    severity = None
    if FINDING_TAG in tags and (repo or asset):
        severity = next((level for level in SEVERITIES if level in tags), "")

    change, lines, when = data.get("change"), 0, None
    if change is not None:
        change = change.strip().lower() if isinstance(change, str) else ""
        raw_lines, raw_when = data.get("lines", ""), data.get("date", "")
        if change not in CHANGE_TYPES:
            problems.append(f"change '{_clip(data['change'])}' is not one of {', '.join(CHANGE_TYPES)}")
        if raw_lines != "" and not (isinstance(raw_lines, str) and _WHOLE_NUMBER.match(raw_lines)):
            problems.append(f"lines '{_clip(raw_lines)}' is not a whole number of 0 or more")
        if repo is None and "repo" not in data:
            problems.append("change without repo")
        if problems:
            return NoteFacts(repo=repo, asset=asset, severity=severity,
                             problems=tuple(problem + "; change event skipped" for problem in problems))
        lines = int(raw_lines) if raw_lines else 0
        # a date that is no date is reported by _event_time(), which then uses first-seen
        when = (raw_when if isinstance(raw_when, str) else ", ".join(raw_when)) or None
    return NoteFacts(repo=repo, asset=asset, severity=severity, change=change, lines=lines, when=when,
                     sha256=hashlib.sha256(raw).hexdigest() if change else "", problems=tuple(problems))


def scan_notes(vault: Path, cache: dict | None = None) -> dict:
    """relative path -> NoteFacts for every Markdown note the indexer reads, asset files aside.
    A note that is there but cannot be read maps to None (so nothing is concluded from it).
    `cache` (path -> ((mtime_ns, size, ctime_ns), facts)) spares re-reading unchanged files."""
    cache = {} if cache is None else cache
    notes = {}
    for path in R.iter_files(vault, {".md"}):
        rel = str(path.relative_to(vault))
        if Path(rel).parts[0] == ASSETS_DIR:
            continue
        try:
            stat = path.stat()
            signature = (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
            hit = cache.get(rel)
            if hit is not None and hit[0] == signature:
                notes[rel] = hit[1]
                continue
            facts = note_facts(path.read_bytes())
            if facts.change is not None:
                facts = dataclasses.replace(facts, modified=stat.st_mtime)
        except OSError:
            notes[rel] = None
            continue
        cache[rel] = (signature, facts)
        notes[rel] = facts
    for rel in [rel for rel in cache if rel not in notes]:
        del cache[rel]
    return notes


@dataclass(frozen=True)
class ChangeEvent:
    path: str
    repo: str
    change: str
    lines: int
    day: date            # the day the change counts for
    at: str              # the declared date or datetime, or first_seen when none was declared
    first_seen: str


@dataclass(frozen=True)
class Finding:
    path: str
    repo: str | None
    asset: str | None
    severity: str


def _event_time(when: str | None, first_seen: datetime, seen: datetime):
    """(at, day, problem) for a change event: its declared date, else when its note was first
    seen. `seen` is when the note's present content was read. A declared date later than that
    (beyond FUTURE_GRACE_DAYS) cannot be right, and would sit in the "recent change" windows
    for ever, so first-seen is used instead. A date in the past is always believed, also when
    it is later than first-seen: a note posted when a pull request was opened and posted again
    when it was merged carries the later date. The day is worked out here, once, in the
    offset of `seen`; a stored day is never recomputed (the machine's offset moves twice a
    year, and with it the day of an event close to midnight)."""
    seen_day, seen_at = first_seen.date(), first_seen.isoformat(timespec="seconds")
    if when is None:
        return seen_at, seen_day, None
    parsed = parse_when(when)
    if parsed is None:
        return seen_at, seen_day, _NOT_A_DATE.format(_clip(when))
    if isinstance(parsed, datetime) and parsed.tzinfo is not None:
        try:
            day = parsed.astimezone(seen.tzinfo).date()
        except (OverflowError, ValueError):     # the first or the last day of the calendar
            day = parsed.astimezone(timezone.utc).date()
    else:
        day = parsed.date() if isinstance(parsed, datetime) else parsed
    if day > seen.date() + timedelta(days=FUTURE_GRACE_DAYS):
        return seen_at, seen_day, _FUTURE_DATE.format(when)
    return _declared_at(parsed), day, None


_NOT_A_DATE = "date '{}' is not an ISO date or datetime; using the time the note was first seen"
_FUTURE_DATE = "date {} was in the future when the note was read; using the time the note was first seen"


def _declared_at(parsed) -> str:
    return parsed.isoformat(timespec="seconds") if isinstance(parsed, datetime) else parsed.isoformat()


def _kept_date_problem(when: str | None, at: str):
    """The problem _event_time() reported for a note whose stored row is being kept."""
    if when is None:
        return None
    parsed = parse_when(when)
    if parsed is None:
        return _NOT_A_DATE.format(_clip(when))
    return None if _declared_at(parsed) == at else _FUTURE_DATE.format(when)


def _first_seen(facts: NoteFacts, now: datetime, by_file_time: bool) -> datetime:
    """When a note without a log row counts as first seen: now. With `by_file_time`, which is
    for a log that has no memory of the vault (just created, recreated after corruption, or
    unusable), the file's modification time if that is earlier: every note already in the
    vault would otherwise look like a change made this minute."""
    if by_file_time and facts.modified is not None:
        try:
            return min(now, datetime.fromtimestamp(facts.modified, now.tzinfo))
        except (OverflowError, OSError, ValueError):
            pass
    return now


# ───────────────────────────── durable state ─────────────────────────────

STATE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS change_events (path TEXT PRIMARY KEY, repo TEXT NOT NULL, "
    "change TEXT NOT NULL, lines INTEGER NOT NULL, event_at TEXT NOT NULL, event_day TEXT NOT NULL, "
    "first_seen TEXT NOT NULL, sha256 TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS asset_status (asset TEXT PRIMARY KEY, state TEXT NOT NULL, since TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",    # since version 2
    # since version 3: one row per scan proposal made to agent-smith's scheduler (proposals.py).
    # `endpoint` is the scheduler it was made on (its URL, which holds no credentials): what one
    # scheduler did with a proposal says nothing about another.
    "CREATE TABLE IF NOT EXISTS proposals (endpoint TEXT NOT NULL, dedupe_key TEXT NOT NULL, asset TEXT NOT NULL, "
    "status_since TEXT NOT NULL, state TEXT NOT NULL, sched_id TEXT, run_at TEXT NOT NULL, "
    "decided_at TEXT NOT NULL, proposed_at TEXT, posted_at TEXT, resolved_at TEXT, target TEXT NOT NULL, "
    "depth TEXT NOT NULL, label TEXT NOT NULL, body_sha TEXT, fields_sha TEXT, "
    "misses INTEGER NOT NULL DEFAULT 0, detail TEXT, seen_sha TEXT, PRIMARY KEY (endpoint, dedupe_key))",
)
_CORRUPT_CODES = {11, 26}    # SQLITE_CORRUPT, SQLITE_NOTADB


class _ForeignState(sqlite3.DatabaseError):
    """The state file is a SQLite db, but not one this version wrote."""


class _OtherVault(Exception):
    """The state file holds the change log of another vault; .args[0] is that vault."""


def state_path_for(db_path: Path) -> Path:
    """The state file that belongs to an index db: same folder, <stem>.state.sqlite."""
    db_path = Path(db_path)
    return db_path.with_name(db_path.stem + STATE_SUFFIX)


def _is_corruption(exc: sqlite3.Error) -> bool:
    if isinstance(exc, _ForeignState):
        return True
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in _CORRUPT_CODES
    return isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError)


class StateStore:
    """The SQLite file with the change log and the last status per asset.

    Opened per use and closed again: uses are short, and the service builds its state on one
    thread and serves on another. Created on the first write, so a vault without assets or
    change events never gets one. A corrupt file is renamed to <name>.corrupt-<time> and
    started afresh; the change log then holds what the vault still shows."""

    def __init__(self, path: Path, log=None):
        self.path = Path(path)
        self.log = log or (lambda message: None)
        self.fresh = False    # during run(): the file was created by this very transaction

    def exists(self) -> bool:
        return self.path.exists()

    def run(self, work):
        """work(connection) inside one transaction; returns its result."""
        try:
            return self._run(work)
        except sqlite3.Error as exc:
            if not _is_corruption(exc):
                raise
            aside = self.path.with_name(f"{self.path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S}")
            os.replace(self.path, aside)
            self.log(f"assets: state file unusable, moved to {aside.name} and started afresh: {_describe(exc)}")
            return self._run(work)

    def _run(self, work):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: the transaction below is ours. It takes the write lock before
        # the first read, so what work() reads cannot change under it: a second process (the
        # command line next to a server) waits its turn instead of writing the same row.
        con = sqlite3.connect(self.path, timeout=STATE_TIMEOUT_SECONDS, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            try:
                version = con.execute("PRAGMA user_version").fetchone()[0]
                if not 0 <= version <= STATE_SCHEMA_VERSION:
                    raise _ForeignState(f"state schema version {version}, expected {STATE_SCHEMA_VERSION}")
                self.fresh = version == 0
                if version != STATE_SCHEMA_VERSION:      # a new file, or an older one: a table is missing
                    for statement in STATE_SCHEMA:
                        con.execute(statement)
                    con.execute(f"PRAGMA user_version = {STATE_SCHEMA_VERSION}")
                result = work(con)
            except BaseException:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass      # SQLite already rolled back; the error that got us here is the one to raise
                raise
            con.execute("COMMIT")
            return result
        finally:
            con.close()


def bind_vault(con, vault: Path, log=None):
    """Tie the state file to the vault it is the memory of. Raises _OtherVault when it already
    belongs to another vault that is still there: one run with the wrong --db would otherwise
    pour that vault's change events into this log, which never forgets. A vault that was moved
    (its old folder is gone) takes its state file along."""
    here = str(vault)
    row = con.execute("SELECT value FROM meta WHERE key = 'vault'").fetchone()
    if row is not None and row[0] != here:
        try:
            same = os.path.samefile(row[0], here)
        except OSError:
            same = not os.path.exists(row[0])     # gone: moved or renamed, and this is where to
            if same and log is not None:
                log(f"assets: state file follows the vault from {_clip(row[0], 200)} to {_clip(here, 200)}")
        if not same:
            raise _OtherVault(row[0])
    if row is None or row[0] != here:
        con.execute("INSERT INTO meta VALUES ('vault', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (here,))


def sync_change_log(con, notes: dict, now: datetime, by_file_time: bool = False):
    """Bring the change log in line with the vault and return (events, warnings).

    A change-event note that is new is inserted; one whose content or fields changed has its
    row updated in place. A note that turns up at a new path with the very bytes of a logged
    note that is gone from its own path was moved or renamed: its row follows it, date and
    all. Rows are never deleted here: a note that was removed, or rewritten into something
    that is no longer a valid change event, keeps the event it once reported.

    The date of a row is worked out when its content is first read and then kept (see
    _event_time). `by_file_time`: see _first_seen."""
    columns = "path, repo, change, lines, event_at, event_day, first_seen, sha256"
    rows = {row[0]: tuple(row) for row in con.execute(f"SELECT {columns} FROM change_events")}
    gone = {}     # content hash -> paths of logged notes that are no longer where they were
    for path in sorted(rows):
        if path not in notes:
            gone.setdefault(rows[path][7], []).append(path)
    warnings = []
    for rel, facts in notes.items():
        if facts is None or facts.change is None:
            continue
        try:
            old = rows.get(rel)
            if old is None and gone.get(facts.sha256):
                moved_from = gone[facts.sha256].pop(0)
                con.execute("UPDATE change_events SET path = ? WHERE path = ?", (rel, moved_from))
                old = rows[rel] = (rel,) + rows.pop(moved_from)[1:]
            if old is not None and old[7] == facts.sha256:
                at, day, first_seen = old[4], old[5], old[6]
                problem = _kept_date_problem(facts.when, at)
            else:
                seen = _first_seen(facts, now, by_file_time)
                if old is not None:
                    try:
                        seen = datetime.fromisoformat(old[6])
                    except ValueError:
                        pass
                at, day, problem = _event_time(facts.when, seen, now)
                day = day.isoformat()
                first_seen = seen.isoformat(timespec="seconds") if old is None else old[6]
            row = (rel, facts.repo, facts.change, facts.lines, at, day, first_seen, facts.sha256)
            if old is None:
                con.execute("INSERT INTO change_events VALUES (?,?,?,?,?,?,?,?)", row)
            elif old != row:
                con.execute("UPDATE change_events SET repo=?, change=?, lines=?, event_at=?, event_day=?, "
                            "first_seen=?, sha256=? WHERE path=?", row[1:] + (rel,))
            rows[rel] = row
        except sqlite3.Error:
            raise
        except Exception as exc:      # one note must not stop the others from being logged
            warnings.append(f"{rel}: change event skipped: {_describe(exc)}")
            continue
        if problem:
            warnings.append(f"{rel}: {problem}")
    events = []
    for row in rows.values():
        try:
            events.append(ChangeEvent(path=row[0], repo=row[1], change=row[2], lines=int(row[3]),
                                      day=date.fromisoformat(row[5]), at=row[4], first_seen=row[6]))
        except (TypeError, ValueError):
            warnings.append(f"{row[0]}: unreadable change-log row skipped")
    return events, warnings


def events_from_notes(notes: dict, now: datetime):
    """The change events the vault shows right now: what is left when the state file cannot
    be used. A note without a date counts from its file's modification time (see
    _first_seen), which is the best guess there is without the log."""
    events, warnings = [], []
    for rel, facts in notes.items():
        if facts is None or facts.change is None:
            continue
        try:
            seen = _first_seen(facts, now, by_file_time=True)
            at, day, problem = _event_time(facts.when, seen, now)
            events.append(ChangeEvent(path=rel, repo=facts.repo, change=facts.change, lines=facts.lines,
                                      day=day, at=at, first_seen=seen.isoformat(timespec="seconds")))
        except Exception as exc:
            warnings.append(f"{rel}: change event skipped: {_describe(exc)}")
            continue
        if problem:
            warnings.append(f"{rel}: {problem}")
    return events, warnings


def record_statuses(con, tracked: dict, now: datetime, forget_missing: bool):
    """Store each asset's tracked state; returns ({slug: since}, [(slug, old, new)]).

    `since` only moves when the state differs from the stored one, which is what makes a
    transition show up exactly once. `old` is None for an asset seen for the first time and
    `new` is None for one whose file is gone (dropped only when `forget_missing`)."""
    stored = {slug: (state, since) for slug, state, since in
              con.execute("SELECT asset, state, since FROM asset_status")}
    stamp = now.isoformat(timespec="seconds")
    since, transitions = {}, []
    for slug, state in tracked.items():
        old = stored.get(slug)
        if old is not None and old[0] == state:
            since[slug] = old[1]
            continue
        con.execute("INSERT INTO asset_status VALUES (?,?,?) ON CONFLICT(asset) DO UPDATE SET "
                    "state=excluded.state, since=excluded.since", (slug, state, stamp))
        since[slug] = stamp
        transitions.append((slug, None if old is None else old[0], state))
    if forget_missing:
        for slug in stored.keys() - tracked.keys():
            con.execute("DELETE FROM asset_status WHERE asset = ?", (slug,))
            transitions.append((slug, stored[slug][0], None))
    return since, transitions


# ───────────────────────────── change load and the live clock ─────────────────────────────

def size_factor(lines: int, constants: Constants) -> float:
    """How much one change counts for its size: log2(1 + lines/50), between floor and cap."""
    grown = math.log2(1 + max(0, lines) / constants.size_scale_lines)
    return max(constants.size_floor, min(constants.size_cap, grown))


def change_units(event: ChangeEvent, constants: Constants) -> float:
    return getattr(constants, f"weight_{event.change}") * size_factor(event.lines, constants)


def change_load(events, last_test: date | None, today: date, constants: Constants) -> dict:
    """The untested change of one asset: the events of its repositories dated after the last
    test (those on the day of the test count as tested; never tested = all of them), in
    total and within the trailing SPIKE_DAYS and RATE_DAYS days."""
    untested = sorted((e for e in events if last_test is None or e.day > last_test),
                      key=lambda e: (e.day, e.path))

    def total(window_days=None):
        return math.fsum(change_units(e, constants) for e in untested
                         if window_days is None or e.day > today - timedelta(days=window_days))

    return {"untested": total(), "last_7_days": total(SPIKE_DAYS), "last_30_days": total(RATE_DAYS),
            "events": untested}


def live_clock(*, days: float, load: dict, reach: str, lastchange: str, history: str,
               constants: Constants) -> M.Clock:
    """The evidence clock of an asset that lists its repositories.

        m          = (0.75 if internet-reachable else 1) * the history's half-life multiplier
        exponent   = (days / H + C / C0) / m
        confidence = 2 ** -exponent

    so confidence halves every m*H days of nothing happening and with every m*C0 units of
    untested change. days_left solves the same equation for the tier's threshold, with change
    arriving at the trailing-30-day rate; it is 0 when the asset is new or changed
    significantly, because that makes it due whatever the confidence."""
    m = (M.INTERNET_FACTOR if M.is_internet(reach) else 1) * M.history_multipliers(lastchange, history)[1]
    have = days / constants.half_life_days + load["untested"] / constants.change_capacity
    per_day = 1 / constants.half_life_days + load["last_30_days"] / RATE_DAYS / constants.change_capacity

    def days_left(threshold):
        if lastchange in ("sig", "new"):
            return 0
        return max(0, M.js_round((m * math.log2(1 / threshold) - have) / per_day))

    return M.Clock(confidence=math.pow(2, -have / m), days_left=days_left)


# ───────────────────────────── one asset ─────────────────────────────

LIST_KEYS = ("asset", "name", "repos", "valid", "errors", "warnings", "tier", "tier_name", "score",
             "inherent", "clock", "confidence", "deterioration", "status", "change_load", "spike",
             "scan_requested", "request_reasons", "live_inputs", "flags", "drivers")
_STATUS_LIST_KEYS = ("state", "label", "reasons", "threshold", "days_left", "half_life_days", "status_since")


def assess_asset(asset: AssetDef, events, findings, constants: Constants, today: date) -> dict:
    """The full entry for one asset (GET /assets/<slug>); list_entry() cuts it down for
    GET /assets. An asset with errors gets the same keys with null scoring fields."""
    if asset.valid:
        try:
            return _scored_entry(asset, events, findings, constants, today)
        except Exception as exc:    # one asset that cannot be scored must not hide the others
            return _unscored_entry(asset, [f"could not be scored: {_describe(exc)}"])
    return _unscored_entry(asset, [])


def _base_entry(asset: AssetDef) -> dict:
    return {"asset": asset.slug, "name": _clip(asset.name, MAX_NAME_CHARS), "repos": list(asset.repos),
            "valid": True, "errors": [], "warnings": _capped(list(asset.warnings))}


def _unscored_entry(asset: AssetDef, more_errors: list) -> dict:
    entry = _base_entry(asset)
    entry.update(valid=False, errors=_capped(list(asset.errors) + more_errors))
    entry.update({key: None for key in LIST_KEYS if key not in entry})
    entry.update(spike=False, scan_requested=False, request_reasons=[], path=asset.path,
                 last_test=None if asset.last_test is None else asset.last_test.isoformat(),
                 tags=list(asset.tags), **_scan_fields(asset))
    return entry


def _scored_entry(asset: AssetDef, events, findings, constants: Constants, today: date) -> dict:
    entry = _base_entry(asset)
    repos = set(asset.repos)
    load = change_load([e for e in events if e.repo in repos], asset.last_test, today, constants)
    untested = load["events"]
    sensitive = [e.path for e in untested if e.change == "sensitive"]
    linked = [f for f in findings if f.asset == asset.slug or (f.repo is not None and f.repo in repos)]
    severe = sorted(f.path for f in linked if f.severity in RAISING_SEVERITIES)

    declared = asset.answers
    never_tested = asset.last_test is None
    if declared["lastchange"] == "new" or never_tested:
        lastchange = "new"
    elif declared["lastchange"] == "sig" or sensitive:
        lastchange = "sig"
    else:
        lastchange = declared["lastchange"]
    history = "high" if severe and declared["history"] not in ("high", "repeat") else declared["history"]
    days = 0 if never_tested else (today - asset.last_test).days
    answers = {**declared, "lastchange": lastchange, "history": history, "days": days}

    live = bool(asset.repos)
    clock = live_clock(days=days, load=load, reach=answers["reach"], lastchange=lastchange,
                       history=history, constants=constants) if live else None
    out = M.assess(answers, clock)
    status = out["status"]
    confidence = status["conf"]
    if not all(math.isfinite(x) for x in (confidence, load["untested"], load["last_7_days"], load["last_30_days"])):
        raise ValueError("the change load or the confidence is not a finite number; check assets/_config.md")

    spike_level = constants.spike_fraction * constants.change_capacity
    spike = load["last_7_days"] >= spike_level and out["tier"] <= 3 and lastchange != "new"
    request_reasons = list(status["reasons"])
    if spike:
        request_reasons.append(
            f"Change spike: {load['last_7_days']:.1f} change units in the last {SPIKE_DAYS} days, "
            f"at or above the spike level of {spike_level:.1f}.")
    if lastchange == "none" and untested:
        entry["warnings"].append(
            f"lastchange is declared 'none', yet {len(untested)} change event(s) are dated after the last "
            "test; they lower the evidence confidence but do not change the declared answer")
    # The model plans no pentest for an asset declared unchanged, and so gives no reason to
    # test it however low its confidence. Once change has been recorded and the confidence is
    # below the tier's threshold, that declaration is out of date: the status stays the
    # model's, and the scan is requested here.
    changed_while_parked = (status["state"] == "parked" and load["untested"] > 0
                            and confidence < status["threshold"])
    if changed_while_parked:
        request_reasons.append(
            f"Declared unchanged, yet {len(untested)} change event(s) since the last test have taken evidence "
            f"confidence to {M.js_round(confidence * 100)}%, below the {M.js_round(status['threshold'] * 100)}% "
            "this tier needs.")

    days_left = status["daysLeft"]
    entry.update({
        "tier": out["tier"], "tier_name": out["tierName"], "score": out["score"], "inherent": out["inherent"],
        "clock": "live" if live else "declared",
        "confidence": confidence, "deterioration": M.js_round(100 * (1 - confidence)),
        "status": {"state": status["state"], "label": status["label"], "reasons": list(status["reasons"]),
                   "threshold": status["threshold"],
                   "days_left": None if math.isinf(days_left) else max(0, int(days_left)),
                   "half_life_days": status["halfLife"], "status_since": None, "rule": status["rule"]},
        "change_load": {"untested": load["untested"], "last_7_days": load["last_7_days"],
                        "last_30_days": load["last_30_days"], "events": len(untested)},
        "spike": spike, "scan_requested": status["state"] == "due" or spike or changed_while_parked,
        "request_reasons": request_reasons,
        "live_inputs": {
            "days": {"value": None if never_tested else days, "source": "derived",
                     "evidence": {"last_test": None if never_tested else asset.last_test.isoformat()}},
            "lastchange": {"value": lastchange, "declared": declared["lastchange"],
                           "source": "declared" if lastchange == declared["lastchange"] else "derived",
                           "evidence": {"never_tested": never_tested, "sensitive_events": len(sensitive),
                                        "notes": sensitive[:MAX_EVIDENCE_PATHS]}},
            "history": {"value": history, "declared": declared["history"],
                        "source": "declared" if history == declared["history"] else "derived",
                        "evidence": {"linked_findings": len(linked), "high_or_critical": len(severe),
                                     "notes": severe[:MAX_EVIDENCE_PATHS]}},
        },
        "flags": out["flags"], "drivers": out["drivers"],
        # GET /assets/<slug> only, from here on
        "path": asset.path, "last_test": None if never_tested else asset.last_test.isoformat(),
        "tags": list(asset.tags), **_scan_fields(asset), "base_tier": out["baseTier"], "floors": out["floors"],
        "plan": out["plan"], "obligations": out["oblig"], "objectives": out["objectives"],
        "scope": out["scope"], "triggers": out["triggers"], "answers": answers,
        "components": {"technical_impact": out["Itech"], "business_impact": out["F"], "impact": out["I"],
                       "exposure": out["E"], "change": out["C"], "likelihood": out["L"],
                       "assurance": out["A"], "assurance_credit": out["credit"],
                       "loss_band": out["bandName"], "loss_weighted_index": out["index"],
                       "worst_non_financial": out["nfName"], "supports_cif": out["cif"]},
        "change_events": [{"path": e.path, "repo": e.repo, "change": e.change, "lines": e.lines,
                           "date": e.at, "units": change_units(e, constants)}
                          for e in untested[::-1][:MAX_EVENTS_LISTED]],
    })
    return entry


def _scan_fields(asset: AssetDef) -> dict:
    """The declared scan target and depth, fit to be shown; unchecked (see proposals.py)."""
    return {"target": None if asset.target is None else _clip(asset.target, MAX_TARGET_CHARS),
            "depth": None if asset.depth is None else _clip(asset.depth)}


def list_entry(entry: dict) -> dict:
    """The GET /assets view of a full entry."""
    out = {key: entry[key] for key in LIST_KEYS}
    if out["status"] is not None:
        out["status"] = {key: out["status"][key] for key in _STATUS_LIST_KEYS}
    if "proposal" in entry:       # added by proposals.annotate()
        out["proposal"] = entry["proposal"]
    return out


def tracked_state(entry: dict) -> str:
    """What status_since follows: the status, plus what requests the scan where the status
    does not: a spike, or recorded change on a parked asset. So a second spike under an
    unchanged status gets a status_since of its own, and a spike on an asset that is due
    anyway changes nothing."""
    if not entry["valid"]:
        return "invalid"
    state = entry["status"]["state"]
    if state == "due" or not entry["scan_requested"]:
        return state
    return state + ("+spike" if entry["spike"] else "+change")


def _order(entry: dict):
    confidence = entry["confidence"]
    return (not entry["scan_requested"], confidence is None, confidence or 0, entry["asset"])


# ───────────────────────────── one vault ─────────────────────────────

@dataclass
class _Inputs:
    """The change events and findings of one refresh, by what links them to an asset, so that
    scoring an asset looks at its own and not at every event in the log."""
    events: dict        # repo -> [ChangeEvent]
    by_repo: dict       # repo -> [Finding]
    by_asset: dict      # slug -> [Finding]

    @classmethod
    def of(cls, events, findings):
        inputs = cls({}, {}, {})
        for event in events:
            inputs.events.setdefault(event.repo, []).append(event)
        for finding in findings:
            if finding.repo is not None:
                inputs.by_repo.setdefault(finding.repo, []).append(finding)
            if finding.asset is not None:
                inputs.by_asset.setdefault(finding.asset, []).append(finding)
        return inputs

    def assess(self, asset: AssetDef, constants: Constants, today: date) -> dict:
        events = [event for repo in asset.repos for event in self.events.get(repo, ())]
        findings = {finding.path: finding for repo in asset.repos for finding in self.by_repo.get(repo, ())}
        findings.update((finding.path, finding) for finding in self.by_asset.get(asset.slug, ()))
        return assess_asset(asset, events, list(findings.values()), constants, today)


class AssetService:
    """Assessment of one vault, with what has to outlive a single run: the state file, a
    cache of note frontmatter, and the inputs of the last run (for the /health summary)."""

    def __init__(self, vault: Path, db_path: Path, *, now=None, log=None):
        self.vault = Path(vault)
        self.now = now or (lambda: datetime.now().astimezone())
        self.log = log or (lambda message: print(message, file=sys.stderr, flush=True))
        self.store = StateStore(state_path_for(db_path), log=self.say)
        self._note_cache = {}
        self._inputs = None     # _Inputs of the last refresh
        self._refreshes = 0
        self._summary = None    # (what it was computed from, the summary)

    def say(self, message: str):
        try:      # stderr can be gone; that must not fail an assessment
            self.log(message)
        except Exception:
            pass

    def _now(self) -> datetime:
        now = self.now()
        return now if now.tzinfo is not None else now.astimezone()

    def _with_state(self, work):
        """work(connection) in one transaction on this vault's state file. Raises _OtherVault,
        with nothing written, when the file is another vault's."""
        def bound(con):
            bind_vault(con, self.vault, self.say)
            return work(con)
        return self.store.run(bound)

    def refresh(self) -> dict:
        """Read the vault, sync the change log, assess every asset, record status changes.
        Returns the full report: {"generated_at", "constants", "assets": [full entries, most
        urgent first], "warnings"}. Runs after every rebuild and for every GET /assets."""
        now = self._now()
        today = now.date()
        constants, warnings = load_config(self.vault)
        assets, asset_warnings, readable = load_assets(self.vault, today)
        warnings.extend(asset_warnings)
        notes = scan_notes(self.vault, self._note_cache)
        for rel, facts in notes.items():
            if facts is not None:
                warnings.extend(f"{rel}: {problem}" for problem in facts.problems)
        findings = [Finding(path=rel, repo=facts.repo, asset=facts.asset, severity=facts.severity)
                    for rel, facts in notes.items() if facts is not None and facts.severity is not None]
        has_events = any(facts is not None and facts.change is not None for facts in notes.values())

        without_log = ("so change events of deleted notes and status_since are missing, and undated change "
                       "events count from their file's modification time")
        events, state_ok = None, True
        if has_events or self.store.exists():
            try:
                events, sync_warnings = self._with_state(
                    lambda con: sync_change_log(con, notes, now, by_file_time=self.store.fresh))
            except _OtherVault as exc:
                state_ok = False
                warnings.append(f"state file {self.store.path.name} belongs to another vault "
                                f"({_clip(exc.args[0], 200)}) and was left untouched, {without_log}; "
                                "pass the --db that goes with this vault")
            except (sqlite3.Error, OSError) as exc:
                state_ok = False
                warnings.append(f"state file unavailable, {without_log}: {_describe(exc)}")
        if events is None:
            events, sync_warnings = events_from_notes(notes, now)
        warnings.extend(sync_warnings)

        inputs = _Inputs.of(events, findings)
        entries = [inputs.assess(asset, constants, today) for asset in assets]
        self._inputs = inputs
        self._refreshes += 1
        if state_ok and (entries or self.store.exists()):
            tracked = {entry["asset"]: tracked_state(entry) for entry in entries}
            try:
                since, transitions = self._with_state(
                    lambda con: record_statuses(con, tracked, now, forget_missing=readable))
            except (_OtherVault, sqlite3.Error, OSError) as exc:
                since, transitions = {}, []
                warnings.append(f"state file unavailable, so status_since is missing: {_describe(exc)}")
            by_slug = {entry["asset"]: entry for entry in entries}
            for slug, stamp in since.items():
                if by_slug[slug]["status"] is not None:
                    by_slug[slug]["status"]["status_since"] = stamp
            for slug, old, new in transitions:
                self.say(_transition_line(slug, old, new, by_slug.get(slug)))

        listed = {repo for asset in assets for repo in asset.repos}
        unlisted = sorted(inputs.events.keys() - listed)
        if unlisted and assets:
            warnings.append("change events name repositories no asset lists: "
                            + ", ".join(unlisted[:MAX_EVIDENCE_PATHS])
                            + (f" and {len(unlisted) - MAX_EVIDENCE_PATHS} more"
                               if len(unlisted) > MAX_EVIDENCE_PATHS else ""))
        warnings = _capped(warnings, MAX_WARNINGS)
        return {"generated_at": now.isoformat(timespec="seconds"),
                "constants": {**dataclasses.asdict(constants), "spike_days": SPIKE_DAYS,
                              "rate_days": RATE_DAYS, "uncalibrated": True},
                "assets": sorted(entries, key=_order), "warnings": warnings}

    def summary(self) -> dict:
        """{"count", "scan_requested", "invalid"} for /health, cheap enough to be polled: the
        asset files as they are now, scored at the present time against the change events and
        findings of the last refresh. No walk through the vault, nothing written, no status
        change recorded; GET /assets and every rebuild do those. The answer is kept until the
        day, the files in assets/ or the last refresh change."""
        if self._inputs is None:
            self.refresh()
        today = self._now().date()
        key = (today, self._refreshes, _folder_signature(self.vault / ASSETS_DIR))
        if self._summary is None or self._summary[0] != key or key[2] is None:
            constants, _ = load_config(self.vault)
            assets, _, _ = load_assets(self.vault, today)
            entries = [self._inputs.assess(asset, constants, today) for asset in assets]
            self._summary = (key, {"count": len(entries),
                                   "scan_requested": sum(entry["scan_requested"] for entry in entries),
                                   "invalid": sum(not entry["valid"] for entry in entries)})
        return dict(self._summary[1])


def _folder_signature(folder: Path):
    """What tells that a file in `folder` was added, removed or rewritten; None if unknown."""
    try:
        with os.scandir(folder) as found:
            return tuple(sorted((entry.name, stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
                                for entry in found for stat in (entry.stat(),)))
    except FileNotFoundError:
        return ()
    except OSError:
        return None


def _transition_line(slug: str, old, new, entry) -> str:
    if new is None:
        return f"assets: {slug}: {old} -> removed (no asset file any more)"
    reasons = ""
    if entry is not None and entry["request_reasons"]:
        reasons = " ".join(entry["request_reasons"])
    elif entry is not None and entry["errors"]:
        more = len(entry["errors"]) - 1
        reasons = entry["errors"][0] + (f" (and {more} more)" if more else "")
    line = f"assets: {slug}: {new} (first assessment)" if old is None else f"assets: {slug}: {old} -> {new}"
    return _clip(" ".join((line + (f": {reasons}" if reasons else "")).split()), MAX_LOG_CHARS)


def listing(report: dict) -> dict:
    """The GET /assets body for a refresh() report."""
    return {**report, "assets": [list_entry(entry) for entry in report["assets"]]}


def find_entry(report: dict, slug: str):
    """The full entry (GET /assets/<slug>) for a slug, or None."""
    return next((entry for entry in report["assets"] if entry["asset"] == slug), None)


# ───────────────────────────── command line ─────────────────────────────

def format_table(report: dict) -> str:
    rows = [("ASSET", "TIER", "SCORE", "CONF", "STATUS", "DAYS LEFT", "UNTESTED", "7 DAYS", "SCAN")]
    notes = {}
    for entry in report["assets"]:
        if not entry["valid"]:
            rows.append((entry["asset"], "-", "-", "-", "invalid", "-", "-", "-", "-"))
            notes[len(rows) - 1] = [f"  ! {error}" for error in entry["errors"]]
            continue
        status, load = entry["status"], entry["change_load"]
        rows.append((entry["asset"], str(entry["tier"]), str(entry["score"]),
                     f"{M.js_round(entry['confidence'] * 100)}%", status["label"],
                     "-" if status["days_left"] is None else str(status["days_left"]),
                     f"{load['untested']:.2f}", f"{load['last_7_days']:.2f}",
                     "yes" if entry["scan_requested"] else "no"))
        notes[len(rows) - 1] = [f"  - {reason}" for reason in entry["request_reasons"]]
    for number, entry in enumerate(report["assets"], 1):
        line = _proposal_line(entry, report.get("proposals_on", False))
        if line:
            notes[number].append(line)
    if len(rows) == 1:
        lines = [f"no assets (looked for {ASSETS_DIR}/<slug>.md in the vault)"]
    else:
        widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
        lines = []
        for number, row in enumerate(rows):
            lines.append("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())
            lines.extend(notes.get(number, []))
    lines.extend(f"warning: {warning}" for warning in report["warnings"])
    return "\n".join(lines)


def _proposal_line(entry: dict, always: bool):
    """The line under an asset about its scan proposal; None for an asset that has nothing to
    do with proposals (no target, nothing ever proposed) unless the integration is on."""
    block = entry.get("proposal")
    if block is None or not (always or entry.get("target") or block["id"]):
        return None
    parts = [block["state"]]
    if block["id"]:
        parts.append(block["id"])
    if block["run_at"]:
        parts.append(f"run_at {block['run_at']}")
    return "  > proposal: " + ", ".join(parts) + (f": {block['detail']}" if block["detail"] else "")


def format_detail(entry: dict) -> str:
    lines = [format_table({"assets": [entry], "warnings": [], "proposals_on": True})]
    lines.extend(f"warning: {warning}" for warning in entry["warnings"])
    if entry["valid"]:
        for title, key in (("Flags", "flags"), ("Drivers", "drivers"), ("Rules applied", "floors"),
                           ("Objectives", "objectives"), ("Scope", "scope"), ("Obligations", "obligations")):
            if entry[key]:
                lines.extend(["", f"{title}:"] + [f"  - {item}" for item in entry[key]])
        lines.extend(["", "Plan:"] + [f"  {key}: {value}" for key, value in entry["plan"].items()])
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vault", default=os.environ.get(R.VAULT_ENV, str(R.DEFAULT_VAULT)))
    ap.add_argument("--db", default=os.environ.get(R.DB_ENV, str(R.DEFAULT_DB)),
                    help="the index db; only its name is used, to find <stem>.state.sqlite next to it")
    ap.add_argument("--asset", metavar="SLUG", help="show one asset in full")
    ap.add_argument("--json", action="store_true", help="print the GET /assets (or /assets/<slug>) JSON")
    ap.add_argument("--propose-dry-run", action="store_true",
                    help="print what the HTTP service would propose to agent-smith's scheduler with the "
                         "current environment; nothing is sent and the token is not read")
    a = ap.parse_args(argv)

    service = AssetService(Path(a.vault).expanduser().resolve(), Path(a.db).expanduser().resolve())
    report = service.refresh()

    # The state of the scan proposals, from the state file. Only the HTTP service makes the
    # calls; this command never does, and does not read the token.
    import proposals as P      # here, not at the top: proposals.py imports this module
    config = P.Config.from_env(os.environ, read_token=False)
    allow = P.load_allow_list(service.vault, config)
    plan = P.make_plan(report, allow)
    records = P.stored_records(service.vault, Path(a.db).expanduser().resolve(), config.endpoint)
    now = service._now()
    P.annotate(report, plan, records, config, now)
    if a.propose_dry_run:
        print(P.format_dry_run(report, plan, records, config, allow, now))
        return
    if a.asset is None:
        print(json.dumps(listing(report), indent=2) if a.json else format_table({**report, "proposals_on": config.enabled}))
        return
    entry = find_entry(report, a.asset)
    if entry is None:
        raise SystemExit(f"no asset {a.asset!r} in {service.vault / ASSETS_DIR}")
    print(json.dumps(entry, indent=2) if a.json else format_detail(entry))


if __name__ == "__main__":
    main()
