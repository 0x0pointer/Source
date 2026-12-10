#!/usr/bin/env python3
"""Scan proposals: tell agent-smith's Scan Scheduler which assets are due for a test.

Source runs no scheduler of its own. For an asset whose assessment asks for a scan
(`scan_requested`), the HTTP service PROPOSES a one-off scan to agent-smith:

    POST <SMITH_SCHEDULER_URL>/api/schedule     Authorization: Bearer <producer token>
    {"target", "depth", "schedule_kind": "once", "run_at", "label", "reason", "dedupe_key"}

The proposal lands in the operator's Proposals tab. A person edits, accepts or removes it;
nothing here can start a scan. A proposal is posted once: a second POST under its key would
rewrite the item and with it what the operator set (SMITH_SCHEDULER_UPDATE opts into that).
Each cycle Source reads GET /api/schedule to learn what became of its proposals and keeps that
in the state file next to the index (the `proposals` table of <db stem>.state.sqlite, one row
per scheduler and key), so it survives a restart.

What may leave this machine is decided here and nowhere else:

  target, depth   from the asset file only (`target:`, `depth:`), checked by parse_target()
                  and matched against an allow-list the operator keeps (`scan_targets` in
                  assets/_config.md, SOURCE_SCAN_TARGETS). An empty allow-list proposes nothing.
  label           from the asset's slug and name
  reason          from the assessment's request_reasons, one printable line
  dedupe_key      "source:<slug>:<status_since>"

Nothing a note says reaches any other field. The producer token is read from the environment
(SMITH_PRODUCER_TOKEN or SMITH_PRODUCER_TOKEN_FILE), is sent only in the Authorization header
to the configured host, and is never logged, stored or put in an error. Redirects are not
followed.

Threads: the HTTP service runs requests and ticks on one thread, so one worker thread (Proposer)
makes every outbound call and is the only writer of the `proposals` table. The serving thread hands
it an immutable Plan and reads an immutable View back; see Proposer.

docs/assets.md, "Proposing scans to agent-smith", has the operator's side of this.
"""
from __future__ import annotations

import email.utils
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import sqlite3
import ssl
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import assets as A

ENV_ENABLED = "SMITH_SCHEDULER_ENABLED"
ENV_URL = "SMITH_SCHEDULER_URL"
ENV_TOKEN = "SMITH_PRODUCER_TOKEN"
ENV_TOKEN_FILE = "SMITH_PRODUCER_TOKEN_FILE"
ENV_ALLOW_HTTP = "SMITH_SCHEDULER_ALLOW_HTTP"
ENV_SOURCE_NAME = "SMITH_SOURCE_NAME"
ENV_INTERVAL = "SMITH_SCHEDULER_INTERVAL"
ENV_LEAD_HOURS = "SMITH_SCHEDULER_LEAD_HOURS"
ENV_REEMIT = "SMITH_SCHEDULER_REEMIT"
ENV_UPDATE = "SMITH_SCHEDULER_UPDATE"
ENV_TARGETS = "SOURCE_SCAN_TARGETS"
CONFIG_TARGETS_KEY = "scan_targets"          # in assets/_config.md

DEFAULT_INTERVAL_SECONDS = 300.0             # between cycles; time decay alone moves in days
MIN_INTERVAL_SECONDS, MAX_INTERVAL_SECONDS = 30.0, 86400.0
DEFAULT_LEAD_HOURS = 24.0                    # run_at = the moment of the decision + this
MIN_LEAD_HOURS, MAX_LEAD_HOURS = 1.0, 2160.0
MAX_REEMIT_SECONDS = 30 * 86400.0
REQUEST_TIMEOUT_SECONDS = 10.0               # per socket operation, on the worker thread
MAX_RESPONSE_BYTES = 1_000_000
MIN_BACKOFF_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 3600.0
MIN_CYCLE_GAP_SECONDS = 5.0                  # however often the plan changes
MAX_POSTS_PER_CYCLE = 20
MAX_KEYS_PER_ASSET_PER_DAY = 4               # new proposals for one asset; a status that flaps is held back
MAX_OPEN_PER_ASSET = 3                       # proposals of one asset still in the Proposals tab; more are held back
MAX_OPEN_TOTAL = 1000                        # the same over all assets
REMOVED_COOLDOWN_SECONDS = 86400.0           # after the operator removed one, nothing new for that asset this long
PRUNE_AFTER_DAYS = 180                       # accepted and removed records of keys no longer asked for are dropped
REJECTED_RETRY_SECONDS = 6 * 3600.0          # a refused body is tried again this much later, unchanged
REMOVED_AFTER_MISSES = 2                     # reads in a row that show a proposal nowhere
MAX_LISTED = 5000                            # items of one GET /api/schedule list that are looked at

DEPTHS = ("recon", "standard", "thorough")   # agent-smith also has "danger"; Source never asks for it
DEFAULT_DEPTH = "standard"
MAX_TARGET_CHARS = 300
MAX_HOST_CHARS = 253
MAX_ALLOW_ENTRIES = 500
MAX_TOKEN_CHARS = 4096
MAX_TOKEN_FILE_BYTES = 8192
MAX_REASON_CHARS = 500
MAX_LABEL_NAME_CHARS = 80
MAX_ERROR_CHARS = 200
MAX_ID_CHARS = 100

# lifecycle states of a proposal, as stored and as shown
QUEUED = "queued"            # decided, not confirmed by the scheduler yet
PENDING = "pending"          # in the operator's Proposals tab
ACCEPTED = "accepted"        # seen on the plan
REMOVED = "removed"          # no longer a proposal and not on the plan; never proposed again
WITHDRAWN = "withdrawn"      # Source no longer asks for it and has stopped emitting the key
REJECTED = "rejected"        # the scheduler refused the body
STATES = (QUEUED, PENDING, ACCEPTED, REMOVED, WITHDRAWN, REJECTED)

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"(?:{_LABEL}\.)*{_LABEL}\Z")
_TARGET_URL = re.compile(r"(https?)://([A-Za-z0-9.-]+)(?::([0-9]{1,5}))?(/[A-Za-z0-9._~+/-]*)?\Z")
_TARGET_HOST = re.compile(r"([A-Za-z0-9.-]+)(?::([0-9]{1,5}))?\Z")
_TOKEN = re.compile(r"[\x21-\x7e]+\Z")
_SOURCE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_SCHEDULE_ID = re.compile(r"sch_[A-Za-z0-9_-]+\Z")
_TRUE = {"1", "true", "yes", "on"}
EDITED = "edited on the scheduler by the operator; Source no longer updates it"
OUTDATED = (f"the asset file now asks for something else than was proposed; the proposal is not updated "
            f"({ENV_UPDATE} is off), so correct or remove it on the scheduler")
_COLUMNS = ("dedupe_key", "asset", "status_since", "state", "sched_id", "run_at", "decided_at", "proposed_at",
            "posted_at", "resolved_at", "target", "depth", "label", "body_sha", "fields_sha", "misses", "detail",
            "seen_sha")


# ───────────────────────────── configuration ─────────────────────────────

class Secret:
    """The producer token. Its text comes out of reveal() and nothing else: not repr(), not
    str(), not a dataclass repr, not pickle."""
    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self):
        return "Secret(***)"

    __str__ = __repr__

    def __eq__(self, other):
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self):
        return hash(self._value)

    def __reduce__(self):
        raise TypeError("a Secret is not pickled")


class ConfigError(Exception):
    """A setting cannot be used. The message never quotes a value that may hold a secret."""


@dataclass(frozen=True)
class Endpoint:
    """Where the scheduler is. Holds no credentials: a URL that carries any is refused."""
    scheme: str
    host: str
    port: int
    prefix: str        # a path the API lives under, without a trailing slash; usually ""

    @property
    def display(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}{self.prefix}"


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_endpoint(raw: str, *, allow_http: bool = False) -> Endpoint:
    """The scheduler URL, or ConfigError. http(s) only; no user name or password; no query or
    fragment; plain http only to this machine unless `allow_http`. The message does not quote
    the URL: a refused one may be refused for the password in it."""
    raw = raw.strip()
    if not raw or any(ch.isspace() or not ch.isprintable() for ch in raw):
        raise ConfigError(f"{ENV_URL} is not a URL")
    try:
        parts = urlsplit(raw)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ConfigError(f"{ENV_URL} is not a URL") from None
    if parts.scheme not in ("http", "https"):
        raise ConfigError(f"{ENV_URL} must start with http:// or https://")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ConfigError(f"{ENV_URL} must not carry a user name or password; the token goes in {ENV_TOKEN}")
    if not host:
        raise ConfigError(f"{ENV_URL} has no host")
    if parts.query or parts.fragment or "?" in raw or "#" in raw:
        raise ConfigError(f"{ENV_URL} must not carry a query or a fragment")
    if not re.fullmatch(r"[A-Za-z0-9._~/-]*", parts.path):
        raise ConfigError(f"{ENV_URL} has a path that cannot be used")
    host = host.lower()
    if parts.scheme == "http" and not _is_loopback(host) and not allow_http:
        raise ConfigError(f"{ENV_URL} is plain http to another machine, which would send the token in the "
                          f"clear; use https, or set {ENV_ALLOW_HTTP}=1 on a network you trust")
    return Endpoint(parts.scheme, host, port or (443 if parts.scheme == "https" else 80), parts.path.rstrip("/"))


def check_token(text: str, name: str) -> Secret:
    text = text.strip()
    if not text:
        raise ConfigError(f"{name} is empty")
    if len(text) > MAX_TOKEN_CHARS or not _TOKEN.match(text):
        raise ConfigError(f"{name} does not hold a token: one line of visible ASCII characters")
    return Secret(text)


@dataclass(frozen=True)
class Config:
    """The integration's settings, from the environment. `active` is what counts: enabled, and
    everything it needs is there and usable. Only then is a worker started or a call made."""
    enabled: bool = False
    endpoint: Endpoint | None = None
    token: Secret | None = None           # from SMITH_PRODUCER_TOKEN
    token_file: str | None = None         # SMITH_PRODUCER_TOKEN_FILE: read again for every cycle
    has_token: bool = False               # one of the two is set
    source_name: str | None = None
    interval: float = DEFAULT_INTERVAL_SECONDS
    lead: timedelta = timedelta(hours=DEFAULT_LEAD_HOURS)
    reemit: float = 0.0                   # seconds; 0 = a pending proposal is not posted again unchanged
    update: bool = False                  # SMITH_SCHEDULER_UPDATE: post a pending proposal again when it changed
    timeout: float = REQUEST_TIMEOUT_SECONDS
    env_targets: tuple = ()               # SOURCE_SCAN_TARGETS, unchecked
    problems: tuple = ()                  # why it is enabled and still not active
    warnings: tuple = ()                  # settings that were ignored

    @property
    def configured(self) -> bool:
        return self.endpoint is not None and self.has_token and not self.problems

    @property
    def active(self) -> bool:
        return self.enabled and self.configured

    @classmethod
    def from_env(cls, env, *, read_token: bool = True) -> "Config":
        """`read_token=False` is for the command line, which makes no calls: it notes that a
        token is configured and does not read it."""
        enabled = env.get(ENV_ENABLED, "").strip().lower() in _TRUE
        problems, warnings = [], []
        endpoint = None
        raw_url = env.get(ENV_URL, "")
        if not raw_url.strip():
            problems.append(f"{ENV_URL} is not set")
        else:
            try:
                endpoint = parse_endpoint(raw_url, allow_http=env.get(ENV_ALLOW_HTTP, "").strip().lower() in _TRUE)
            except ConfigError as exc:
                problems.append(str(exc))

        token, token_file = None, env.get(ENV_TOKEN_FILE, "").strip() or None
        direct = env.get(ENV_TOKEN, "")
        has_token = bool(direct.strip()) or token_file is not None
        if not has_token:
            problems.append(f"{ENV_TOKEN} (or {ENV_TOKEN_FILE}) is not set")
        elif direct.strip():
            token_file = None             # the variable wins over the file
            if read_token:
                try:
                    token = check_token(direct, ENV_TOKEN)
                except ConfigError as exc:
                    problems.append(str(exc))

        source_name = env.get(ENV_SOURCE_NAME, "").strip() or None
        if source_name is not None and not _SOURCE_NAME.match(source_name):
            problems.append(f"{ENV_SOURCE_NAME} is not a registry name (letters, digits, '.', '_', '-'; at most 64)")
            source_name = None

        def number(name, default, low, high, zero_ok=False):
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError:
                value = float("nan")
            if (zero_ok and value == 0) or low <= value <= high:
                return value
            warnings.append(f"{name} must be a number from {low:g} to {high:g}; using {default:g}")
            return default

        interval = number(ENV_INTERVAL, DEFAULT_INTERVAL_SECONDS, MIN_INTERVAL_SECONDS, MAX_INTERVAL_SECONDS)
        lead = number(ENV_LEAD_HOURS, DEFAULT_LEAD_HOURS, MIN_LEAD_HOURS, MAX_LEAD_HOURS)
        reemit = number(ENV_REEMIT, 0.0, MIN_INTERVAL_SECONDS, MAX_REEMIT_SECONDS, zero_ok=True)
        targets = tuple(part.strip() for part in env.get(ENV_TARGETS, "").split(",") if part.strip())
        return cls(enabled=enabled, endpoint=endpoint, token=token, token_file=token_file, has_token=has_token,
                   source_name=source_name, interval=interval, lead=timedelta(hours=lead), reemit=reemit,
                   update=env.get(ENV_UPDATE, "").strip().lower() in _TRUE,
                   env_targets=targets, problems=tuple(problems), warnings=tuple(warnings))

    def read_token(self) -> Secret:
        """The token to use now. A token file is read every time, so a rotated token is picked
        up without a restart. Raises ConfigError, which names the variable and never a value."""
        if self.token is not None:
            return self.token
        if self.token_file is None:
            raise ConfigError(f"{ENV_TOKEN} is not set")
        try:
            with open(self.token_file, "rb") as handle:
                raw = handle.read(MAX_TOKEN_FILE_BYTES + 1)
        except OSError as exc:
            raise ConfigError(f"{ENV_TOKEN_FILE} cannot be read: {type(exc).__name__}") from None
        if len(raw) > MAX_TOKEN_FILE_BYTES:
            raise ConfigError(f"{ENV_TOKEN_FILE} is too large to be a token")
        return check_token(raw.decode("utf-8", errors="replace"), ENV_TOKEN_FILE)


# ───────────────────────────── targets and the allow-list ─────────────────────────────

@dataclass(frozen=True)
class Target:
    text: str      # exactly as declared; this is what is sent
    host: str      # lowercased; this is what the allow-list is matched against


def _check_host(host: str) -> str | None:
    """Why `host` (lowercased) is neither a DNS name nor an IPv4 address; None if it is one."""
    if len(host) > MAX_HOST_CHARS or not _HOSTNAME.match(host):
        return "the host is not a DNS name or an IPv4 address"
    if host.rsplit(".", 1)[-1].isdigit():      # 10.0.0.300, 1.2.3, 0x7f.1: numbers that are no address
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return "the host looks like an IP address and is not one"
    return None


def parse_target(value) -> Target:
    """The scan target an asset file declares, or ValueError saying what is wrong with it.

    Accepted, and nothing else:
      https://host[:port][/path]   or http://...; the path of letters, digits and ._~+/-
      host[:port]                  a DNS name (letters, digits, hyphens) or an IPv4 address

    So there is no user name or password, no query or fragment (both carry credentials often
    enough), no percent-escape, no white space or control character, no IPv6 literal and no
    address range. At most MAX_TARGET_CHARS characters."""
    if not isinstance(value, str) or not value:
        raise ValueError("no target")
    if len(value) > MAX_TARGET_CHARS:
        raise ValueError(f"longer than {MAX_TARGET_CHARS} characters")
    if any(ch.isspace() or not ch.isprintable() or ord(ch) > 126 for ch in value):
        raise ValueError("white space, control or non-ASCII characters")
    if "@" in value:
        raise ValueError("a user name or password does not belong in a target")
    match = _TARGET_URL.match(value) if "://" in value else _TARGET_HOST.match(value)
    if not match:
        raise ValueError("not https://host[:port][/path] or host[:port]; no query, fragment or escapes")
    host = match.group(2 if "://" in value else 1).lower()
    port = match.group(3 if "://" in value else 2)
    problem = _check_host(host)
    if problem:
        raise ValueError(problem)
    if port is not None and not 1 <= int(port) <= 65535:
        raise ValueError("the port is not between 1 and 65535")
    return Target(value, host)


@dataclass(frozen=True)
class AllowList:
    """The hosts a scan may be proposed for. Matched against the host of a target only; the
    port and the path are free."""
    hosts: frozenset = frozenset()       # api.example.com, 192.0.2.7
    suffixes: tuple = ()                 # ".example.com" for the entry *.example.com
    networks: tuple = ()                 # ipaddress.IPv4Network for 10.20.0.0/16
    warnings: tuple = ()

    @property
    def empty(self) -> bool:
        return not (self.hosts or self.suffixes or self.networks)

    @property
    def size(self) -> int:
        return len(self.hosts) + len(self.suffixes) + len(self.networks)

    def allows(self, host: str) -> bool:
        if host in self.hosts or any(host.endswith(suffix) for suffix in self.suffixes):
            return True
        if self.networks and host.rsplit(".", 1)[-1].isdigit():
            try:
                address = ipaddress.IPv4Address(host)
            except ValueError:
                return False
            return any(address in network for network in self.networks)
        return False


def parse_allow_list(entries, where: str = "") -> AllowList:
    """Entries are: a host (`api.example.com`, `192.0.2.7`), every sub-domain of a name
    (`*.example.com`, which does not include example.com itself), or an IPv4 range in CIDR
    form (`10.20.0.0/16`). Anything else, a lone `*` included, is ignored with a warning."""
    hosts, suffixes, networks, warnings = set(), [], [], []
    entries = list(entries)
    if len(entries) > MAX_ALLOW_ENTRIES:
        warnings.append(f"{where}more than {MAX_ALLOW_ENTRIES} scan targets listed; the rest is ignored")
    for raw in entries[:MAX_ALLOW_ENTRIES]:
        entry = raw.strip().lower() if isinstance(raw, str) else ""
        if "/" in entry:
            try:
                network = ipaddress.IPv4Network(entry, strict=False)
            except ValueError:
                network = None
            if network is not None and network not in networks:
                networks.append(network)
            if network is not None:
                continue
        elif entry.startswith("*.") and _check_host(entry[2:]) is None and not entry[2:].rsplit(".", 1)[-1].isdigit():
            if entry[1:] not in suffixes:
                suffixes.append(entry[1:])
            continue
        elif entry and _check_host(entry) is None:
            hosts.add(entry)
            continue
        warnings.append(f"{where}scan target '{A._clip(raw)}' is not a host, *.domain or IPv4 range; ignored")
    return AllowList(frozenset(hosts), tuple(suffixes), tuple(networks), tuple(A._capped(warnings)))


def load_allow_list(vault: Path, config: Config) -> AllowList:
    """`scan_targets` of <vault>/assets/_config.md plus SOURCE_SCAN_TARGETS. Both are the
    operator's: /ingest refuses every note id under assets/, so a posted note cannot add a
    target. An unreadable file adds nothing."""
    rel = f"{A.ASSETS_DIR}/{A.CONFIG_NAME}"
    listed, warnings = [], []
    try:
        text = (Path(vault) / A.ASSETS_DIR / A.CONFIG_NAME).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        text = None
    except OSError as exc:
        text = None
        warnings.append(f"{rel}: cannot be read, so it allows no scan target: {type(exc).__name__}")
    if text is not None:
        listed = A._as_list(A.parse_frontmatter(text).data.get(CONFIG_TARGETS_KEY, []))
    from_file = parse_allow_list(listed, f"{rel}: ")
    from_env = parse_allow_list(config.env_targets, f"{ENV_TARGETS}: ")
    return AllowList(from_file.hosts | from_env.hosts,
                     tuple(dict.fromkeys(from_file.suffixes + from_env.suffixes)),
                     tuple(dict.fromkeys(from_file.networks + from_env.networks)),
                     tuple(warnings) + from_file.warnings + from_env.warnings)


# ───────────────────────────── the plan: what Source asks for ─────────────────────────────

@dataclass(frozen=True)
class Candidate:
    """One scan Source wants proposed. Every field is final here; the worker adds run_at."""
    key: str             # the dedupe_key
    asset: str
    status_since: str
    target: str
    depth: str
    label: str
    reason: str


@dataclass(frozen=True)
class Decision:
    """What was decided for one asset: a candidate, or the state that says why there is none."""
    state: str           # "eligible", or one of the not-proposed states below
    detail: str | None
    candidate: Candidate | None = None


@dataclass(frozen=True)
class Plan:
    """Everything one assessment asks of the scheduler. Immutable: it is handed to the worker."""
    decisions: dict      # slug -> Decision
    candidates: dict     # dedupe_key -> Candidate
    unknown: frozenset   # slugs that have no status_since right now: nothing is concluded for them
    digest: str          # changes when a candidate does


def flatten(text, limit: int) -> str:
    """One printable line of at most `limit` characters."""
    line = " ".join("".join(ch if ch.isprintable() else " " for ch in str(text)).split())
    return line if len(line) <= limit else line[:limit - 3].rstrip() + "..."


def dedupe_key(slug: str, status_since: str) -> str:
    return f"source:{slug}:{status_since}"


def label_tag(key: str) -> str:
    """A short mark that goes at the end of a proposal's label, so that the accepted proposal
    can be found on the plan again, where an item may carry neither its id nor its dedupe_key."""
    return "#" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


def decide(entry: dict, allow: AllowList) -> Decision:
    """The decision for one full asset entry (assets.assess_asset). Problems with the asset
    file come first, so that they are seen before the asset is due."""
    slug = entry["asset"]
    if not entry["valid"]:
        return Decision("invalid_asset", "the asset file has errors, so the asset is not assessed")
    if not entry.get("target"):
        return Decision("no_target", "the asset file declares no target")
    try:
        target = parse_target(entry["target"])
    except ValueError as exc:
        return Decision("invalid_target", f"target '{A._clip(entry['target'])}' cannot be used: {exc}")
    depth = entry.get("depth") or DEFAULT_DEPTH
    if depth not in DEPTHS:
        why = ("Source never proposes a danger scan" if depth == "danger"
               else f"'{A._clip(depth)}' is not one of {', '.join(DEPTHS)}")
        return Decision("invalid_depth", f"depth: {why}")
    if not allow.allows(target.host):
        return Decision("not_allowed", "the allow-list is empty, so nothing is proposed" if allow.empty
                        else f"host {target.host} is not on the allow-list")
    if not entry["scan_requested"]:
        return Decision("not_requested", None)
    since = entry["status"]["status_since"]
    if not since:
        return Decision("no_status_since", "the state file cannot be used, so there is no status_since to key on")
    key = dedupe_key(slug, since)
    name = flatten(entry["name"], MAX_LABEL_NAME_CHARS)
    label = (slug if name == slug or not name else f"{name} ({slug})") + " " + label_tag(key)
    reason = flatten(f"Source asset {slug}, {entry['tier_name']}: " + " ".join(entry["request_reasons"]),
                     MAX_REASON_CHARS)
    return Decision("eligible", None, Candidate(key, slug, since, target.text, depth, label, reason))


def make_plan(report: dict, allow: AllowList) -> Plan:
    decisions = {entry["asset"]: decide(entry, allow) for entry in report["assets"]}
    candidates = {d.candidate.key: d.candidate for d in decisions.values() if d.candidate is not None}
    unknown = frozenset(slug for slug, d in decisions.items() if d.state == "no_status_since")
    blob = json.dumps([sorted((c.key, c.target, c.depth, c.label, c.reason) for c in candidates.values()),
                       sorted(unknown), sorted(decisions)])
    return Plan(decisions, candidates, unknown, hashlib.sha256(blob.encode("utf-8")).hexdigest())


def utc_stamp(when: datetime) -> str:
    """The form run_at is sent in: 2026-12-09T12:00:00Z."""
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value) -> datetime | None:
    """An ISO datetime the scheduler sent, as an aware UTC one; a naive one is taken for UTC,
    as agent-smith does. None for anything else."""
    if not isinstance(value, str) or not 10 <= len(value) <= 40:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError):
        return None


def request_body(candidate: Candidate, run_at: str, source_name: str | None) -> dict:
    """The POST /api/schedule body for one candidate: these fields and no others."""
    body = {"target": candidate.target, "depth": candidate.depth, "schedule_kind": "once", "run_at": run_at,
            "label": candidate.label, "reason": candidate.reason, "dedupe_key": candidate.key}
    if source_name:
        body["source"] = source_name
    return body


def _sha(body: dict, without=()) -> str:
    kept = {key: value for key, value in body.items() if key not in without}
    return hashlib.sha256(json.dumps(kept, sort_keys=True).encode("utf-8")).hexdigest()


# ───────────────────────────── stored lifecycle ─────────────────────────────

@dataclass
class Record:
    """One row of the `proposals` table: what became of one dedupe_key."""
    dedupe_key: str
    asset: str
    status_since: str
    state: str
    sched_id: str | None
    run_at: str                  # UTC, as sent; fixed once the scheduler has confirmed the proposal
    decided_at: str
    proposed_at: str | None      # first confirmed by the scheduler
    posted_at: str | None        # last confirmed POST
    resolved_at: str | None      # when it became accepted, removed, withdrawn or rejected
    target: str
    depth: str
    label: str
    body_sha: str | None         # of the last body that was answered, accepted or refused
    fields_sha: str | None       # the same without the reason
    misses: int = 0              # reads in a row that showed it neither as a proposal nor on the plan
    detail: str | None = None    # the scheduler's error, or why it was withdrawn
    seen_sha: str | None = None  # of the proposal as the first read after the last POST listed it

    def public(self) -> dict:
        return {name: getattr(self, name) for name in _COLUMNS}


def read_records(con, endpoint: str) -> dict:
    """The records of the proposals made on one scheduler. A row is bound to the scheduler it
    was made on: that another scheduler does not list a proposal says nothing about it."""
    rows = con.execute(f"SELECT {', '.join(_COLUMNS)} FROM proposals WHERE endpoint = ?", (endpoint,)).fetchall()
    return {row[0]: Record(*row) for row in rows}


def stored_records(vault: Path, db_path: Path, endpoint: Endpoint | None = None) -> dict:
    """The lifecycle records of a vault as plain dicts, for a process that only shows them (the
    command line). Reads the state file if there is one; never creates it. {} when it cannot
    be used or belongs to another vault. Without a configured scheduler the records are shown
    only if they were all made on one."""
    store = A.StateStore(A.state_path_for(db_path))
    if not store.exists():
        return {}

    def work(con):
        A.bind_vault(con, Path(vault))
        if endpoint is not None:
            return read_records(con, endpoint.display)
        known = [row[0] for row in con.execute("SELECT DISTINCT endpoint FROM proposals LIMIT 2")]
        return read_records(con, known[0]) if len(known) == 1 else {}
    try:
        return {key: record.public() for key, record in store.run(work).items()}
    except (A._OtherVault, sqlite3.Error, OSError):
        return {}


# ───────────────────────────── what is shown ─────────────────────────────

def proposal_block(decision: Decision, records: dict, active: bool, why_inactive: str | None,
                   now: datetime, held=None) -> dict:
    """The "proposal" block of one asset: the lifecycle state of its current key, or the reason
    nothing is proposed. `records` is dedupe_key -> Record.public(); `held` is dedupe_key ->
    why that key is held back."""
    held = held or {}
    def block(state, detail=None, record=None, key=None):
        record = record or {}
        return {"state": state, "detail": detail, "id": record.get("sched_id"),
                "dedupe_key": record.get("dedupe_key", key), "proposed_at": record.get("proposed_at"),
                "run_at": record.get("run_at")}

    candidate = decision.candidate
    if candidate is None:
        return block(decision.state, decision.detail)
    record = records.get(candidate.key)
    if record is None:
        if not active:
            return block("disabled", why_inactive, key=candidate.key)
        if candidate.key in held:
            return block(QUEUED, f"held back: {held[candidate.key]}", key=candidate.key)
        return block(QUEUED, "decided; waiting for the next cycle", key=candidate.key)
    detail = record["detail"]
    if record["state"] == PENDING and not detail:
        run_at = parse_utc(record["run_at"])
        if run_at is not None and run_at <= now:
            detail = "run_at has passed while the proposal waits; the operator sets a new time when accepting"
    elif record["state"] == WITHDRAWN:
        detail = "asked for again; it is sent with the next cycle" if active else why_inactive
    elif record["state"] == REMOVED:
        detail = ("no longer a proposal and not on the plan: removed by the operator, or accepted and "
                  "already run; not proposed again until the status changes")
    return block(record["state"], detail, record)


def previous_block(decision: Decision, out: list):
    """For an asset with no candidate: the proposal that is still out for it, if any, shown as
    withdrawn. `out` holds the asset's pending and withdrawn records. None when there is none."""
    if not out:
        return None
    last = max(out, key=lambda r: r["decided_at"])
    detail = decision.detail or {"not_requested": "the asset no longer asks for a scan"}.get(decision.state)
    return {"state": WITHDRAWN, "detail": detail, "id": last["sched_id"], "dedupe_key": last["dedupe_key"],
            "proposed_at": last["proposed_at"], "run_at": last["run_at"]}


def annotate(report: dict, plan: Plan, records: dict, config: Config, now: datetime, held=None):
    """Put a "proposal" block on every entry of a refresh() report."""
    out = {}             # slug -> its records that are still out; one pass, however many rows there are
    for record in records.values():
        if record["state"] in (PENDING, WITHDRAWN):
            out.setdefault(record["asset"], []).append(record)
    why = None
    if not config.enabled:
        why = f"the scheduler integration is off ({ENV_ENABLED} is not set)"
    elif not config.configured:
        why = "the scheduler integration is not configured: " + "; ".join(config.problems)
    for entry in report["assets"]:
        decision = plan.decisions[entry["asset"]]
        block = None
        if decision.candidate is None and decision.state != "no_status_since":
            block = previous_block(decision, out.get(entry["asset"], []))
        entry["proposal"] = block or proposal_block(decision, records, config.active, why, now, held)


def format_dry_run(report: dict, plan: Plan, records: dict, config: Config, allow: AllowList,
                   now: datetime) -> str:
    """What the HTTP service would send with this configuration, asset by asset. For the
    command line: nothing is sent, and the token is not looked at."""
    lines = []
    if not config.enabled:
        lines.append(f"The integration is off ({ENV_ENABLED} is not set): the HTTP service would send nothing.")
    elif not config.configured:
        lines.append("The integration is not configured: " + "; ".join(config.problems))
    else:
        lines.append(f"Scheduler: {config.endpoint.display}")
    if allow.empty:
        lines.append(f"THE ALLOW-LIST IS EMPTY: nothing is proposed. List hosts under {CONFIG_TARGETS_KEY} in "
                     f"{A.ASSETS_DIR}/{A.CONFIG_NAME} or in {ENV_TARGETS}.")
    lines.extend(f"warning: {warning}" for warning in allow.warnings + config.warnings)
    run_at = utc_stamp(now + config.lead)
    for entry in report["assets"]:
        slug = entry["asset"]
        decision = plan.decisions[slug]
        if decision.candidate is None:
            lines.append(f"{slug}: not proposed: {decision.state}"
                         + (f" ({decision.detail})" if decision.detail else ""))
            continue
        record = records.get(decision.candidate.key)
        if record is not None and record["state"] in (ACCEPTED, REMOVED):
            lines.append(f"{slug}: nothing to send: already {record['state']}"
                         + (f" ({record['sched_id']})" if record["sched_id"] else ""))
            continue
        fixed = record is not None and record["sched_id"]
        body = request_body(decision.candidate, record["run_at"] if fixed else run_at, config.source_name)
        if fixed and not config.update:
            # posted once: what follows is what stands on the scheduler, as far as Source sent it
            lines.append(f"{slug}: nothing to send: already proposed ({record['sched_id']}), and a proposal is "
                         f"posted once ({ENV_UPDATE} is off). It asks for:")
        else:
            lines.append(f"{slug}: {'would update the proposal' if fixed else 'would propose'}:")
        lines.append("  " + json.dumps(body, sort_keys=True))
    if not report["assets"]:
        lines.append("no assets")
    return "\n".join(lines)


# ───────────────────────────── the scheduler's API ─────────────────────────────

class CallFailed(Exception):
    """An outbound call did not produce an HTTP response. Carries a class of failure and
    nothing from the request, so it is safe to log."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def call(endpoint: Endpoint, token: Secret, method: str, path: str, body: dict | None = None, *,
         timeout: float = REQUEST_TIMEOUT_SECONDS):
    """One request to the scheduler: (status, Retry-After header or None, body bytes).

    http.client on purpose: it follows no redirect (a 3xx comes back as a status, so the token
    is never sent to a second host) and uses no proxy from the environment. One connection per
    call. The socket timeout bounds one wait; a watchdog bounds the whole call (3 x timeout),
    so that an answer that drips in byte by byte, status line and headers included, ends as a
    timeout too. The watchdog shuts the socket down, which wakes the read that is blocked."""
    if endpoint.scheme == "https":
        # The default context already verifies the certificate chain and the host name; both
        # are set again here so that the requirement is visible and cannot be lost silently.
        context = ssl.create_default_context()
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        con = http.client.HTTPSConnection(endpoint.host, endpoint.port, timeout=timeout,
                                          context=context)
    else:
        con = http.client.HTTPConnection(endpoint.host, endpoint.port, timeout=timeout)
    headers = {"Authorization": "Bearer " + token.reveal(), "Accept": "application/json",
               "User-Agent": "source-proposals", "Connection": "close"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    overdue = threading.Event()

    def give_up():
        overdue.set()
        sock = con.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    watchdog = threading.Timer(3 * timeout, give_up)
    watchdog.daemon = True
    watchdog.start()
    try:
        con.request(method, endpoint.prefix + path, body=data, headers=headers)
        response = con.getresponse()
        chunks, size = [], 0
        while size <= MAX_RESPONSE_BYTES and not overdue.is_set():
            chunk = response.read1(65536)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if overdue.is_set():
            raise CallFailed("timeout")
        return response.status, response.getheader("Retry-After"), b"".join(chunks)
    except CallFailed:
        raise
    except (OSError, http.client.HTTPException) as exc:
        if overdue.is_set() or isinstance(exc, TimeoutError):
            raise CallFailed("timeout") from None
        if isinstance(exc, ConnectionRefusedError):
            raise CallFailed("refused") from None
        raise CallFailed("tls" if isinstance(exc, ssl.SSLError) else "network") from None
    finally:
        watchdog.cancel()
        con.close()


def _retry_after(header, now: datetime) -> float | None:
    """Seconds a Retry-After header asks for (a number, or an HTTP date); None if unreadable."""
    if not isinstance(header, str) or not header.strip() or len(header) > 64:
        return None
    text = header.strip()
    if text.isdigit():
        return float(text)
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - now).total_seconds())


def _json_object(raw: bytes):
    if len(raw) > MAX_RESPONSE_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


# ───────────────────────────── the worker ─────────────────────────────

@dataclass(frozen=True)
class View:
    """What the serving thread may see of the worker: copies, replaced as a whole."""
    records: dict        # dedupe_key -> Record.public()
    status: dict         # last_success, last_error_class, last_error_at, backoff_until, halted
    held: dict                       # dedupe_key -> why a key that is asked for is held back; a copy


class Proposer:
    """Makes the calls and keeps the lifecycle. One worker thread.

    Why a thread, and not bounded timeouts on the server's own tick: the HTTP service handles
    one request at a time, and a cycle is one GET plus up to MAX_POSTS_PER_CYCLE POSTs. With a
    scheduler that accepts connections and then says nothing, even a short timeout per call
    would stall /search and /ingest for minutes in every cycle. On a thread of its own a slow
    scheduler costs the service nothing. (call() also starts a short-lived timer thread per
    request, its deadline; that one makes no call and touches no state.)

    The hand-off, which is all the two threads share:
      serving thread -> worker   submit(plan): an immutable Plan, under the lock. The worker
                                 takes the latest one; plans it never got to are dropped.
      worker -> serving thread   view(): an immutable View, replaced as a whole under the lock.
    The worker alone owns the records and alone writes the `proposals` table, each write in a
    transaction of its own on its own connection, never held across a network call. The
    assessment (AssetService) stays on the serving thread and never touches that table. SQLite
    serialises the two; a state file that is busy or unusable means nothing is sent.

    run_cycle(plan) is the whole unit of work and can be called without the thread (tests,
    with start=False)."""

    def __init__(self, config: Config, vault: Path, db_path: Path, *, now=None, clock=time.monotonic,
                 log=None, start: bool = True, min_gap: float = MIN_CYCLE_GAP_SECONDS):
        self.config = config
        self.vault = Path(vault)
        self.now = now or (lambda: datetime.now().astimezone())
        self.clock = clock
        self.log = log or (lambda message: print(message, file=sys.stderr, flush=True))
        self.min_gap = min_gap
        self.store = A.StateStore(A.state_path_for(db_path), log=self._say)
        self._cond = threading.Condition()
        self._plan = None            # the latest submitted Plan
        self._wake = False           # a cycle is asked for
        self._seen_digest = None
        self._stop = False
        self._records = {}           # dedupe_key -> Record; the worker's once it runs
        self._dirty, self._gone = set(), set()
        self._held = {}              # dedupe_key -> why it is held back
        self.endpoint_id = config.endpoint.display    # the stored records are bound to this scheduler
        self._loaded = False         # the stored records were read; until then nothing is sent
        self._token = None           # the Secret of the latest cycle, to notice a rotated one
        self._halted = None          # why nothing is sent until the token changes or a restart
        self._failures = 0
        self._retry_at = None        # self.clock() time before which no call is made
        self._last_cycle = None
        self._logged_error = None
        self._status = {"last_success": None, "last_error_class": None, "last_error_at": None,
                        "backoff_until": None, "halted": None}
        self._load()                 # if that fails, every cycle tries again and sends nothing until it works
        self._view = self._snapshot()
        self._thread = None
        if start:
            self._thread = threading.Thread(target=self._loop, name="source-proposals", daemon=True)
            self._thread.start()

    # ── both threads ──

    def submit(self, plan: Plan, *, timer: bool = False):
        """Hand the worker what the latest assessment asks for. A cycle follows when the plan
        differs from the last one the worker took, or when `timer` says the interval is up."""
        with self._cond:
            self._plan = plan
            if timer or plan.digest != self._seen_digest:
                self._wake = True
            self._cond.notify()

    def view(self) -> View:
        with self._cond:
            return self._view

    def close(self):
        with self._cond:
            self._stop = True
            self._cond.notify()
        if self._thread is not None:
            self._thread.join(timeout=2)     # a call in flight is not waited for: the thread is a daemon

    # ── the worker thread ──

    def _loop(self):
        while True:
            with self._cond:
                while True:
                    if self._stop:
                        return
                    wait = self._wait_locked()
                    if wait is not None and wait <= 0:
                        break
                    self._cond.wait(wait)
                plan, self._wake, self._seen_digest = self._plan, False, self._plan.digest
            self.run_cycle(plan)

    def _wait_locked(self):
        """Seconds until the next cycle is due; None when nothing is."""
        if self._plan is None:
            return None
        due = []
        if self._wake:
            due.append(0.0 if self._last_cycle is None else self._last_cycle + self.min_gap - self.clock())
        if self._retry_at is not None and self._halted is None:
            due.append(self._retry_at - self.clock())
        return min(due) if due else None

    def _say(self, message: str):
        try:
            self.log(message)
        except Exception:
            pass

    def _now(self) -> datetime:
        now = self.now()
        return now if now.tzinfo is not None else now.astimezone()

    def _snapshot(self) -> View:
        return View({key: record.public() for key, record in self._records.items()}, dict(self._status),
                    dict(self._held))

    def _load(self) -> bool:
        """Read the stored records, once. False while that fails: starting from an empty table
        next to a state file that holds records would propose again what the operator removed
        or accepted, and write over those records."""
        if self._loaded:
            return True
        if self.store.exists():
            try:
                self._records = self._with_state(lambda con: read_records(con, self.endpoint_id))
            except (A._OtherVault, sqlite3.Error, OSError):
                return False
        self._loaded = True
        return True

    def _publish(self):
        view = self._snapshot()
        with self._cond:
            self._view = view

    def _with_state(self, work):
        def bound(con):
            A.bind_vault(con, self.vault)
            return work(con)
        return self.store.run(bound)

    def _persist(self) -> bool:
        """Write what changed. False (and nothing more is sent this cycle) if that fails: a
        proposal Source cannot remember is one it would make twice."""
        if not self._dirty and not self._gone:
            return True
        rows = [(self.endpoint_id,) + tuple(getattr(self._records[key], name) for name in _COLUMNS)
                for key in self._dirty if key in self._records]
        gone = list(self._gone)

        def work(con):
            for key in gone:
                con.execute("DELETE FROM proposals WHERE endpoint = ? AND dedupe_key = ?", (self.endpoint_id, key))
            marks = ",".join("?" * (len(_COLUMNS) + 1))
            for row in rows:
                con.execute(f"INSERT OR REPLACE INTO proposals (endpoint, {', '.join(_COLUMNS)}) VALUES ({marks})",
                            row)
        try:
            self._with_state(work)
        except (A._OtherVault, sqlite3.Error, OSError) as exc:
            self._failed("state", f"the state file cannot be written ({type(exc).__name__}); nothing is sent")
            return False
        self._dirty.clear()
        self._gone.clear()
        self._publish()
        return True

    def _touch(self, record: Record):
        self._dirty.add(record.dedupe_key)

    # failures

    def _error(self, kind: str, message: str, now: datetime):
        self._status.update(last_error_class=kind, last_error_at=now.isoformat(timespec="seconds"))
        if self._logged_error != kind:       # once per kind of failure, not once per cycle
            self._logged_error = kind
            self._say(f"scheduler: {message}")

    def _failed(self, kind: str, message: str, retry_after: float | None = None):
        """A failure that is worth another try: back off, doubling up to the cap."""
        now = self._now()
        self._failures += 1
        delay = min(MAX_BACKOFF_SECONDS, MIN_BACKOFF_SECONDS * 2 ** min(self._failures - 1, 16))
        if retry_after is not None:
            delay = min(MAX_BACKOFF_SECONDS, max(delay, retry_after))
        self._retry_at = self.clock() + delay
        self._status["backoff_until"] = (now + timedelta(seconds=delay)).isoformat(timespec="seconds")
        self._error(kind, f"{message}; next try in {int(delay)}s", now)

    def _halt(self, kind: str, message: str):
        """A failure that trying again cannot fix: nothing is sent until the token changes."""
        self._halted = kind
        self._retry_at = None
        self._status.update(halted=kind, backoff_until=None)
        self._error(kind, f"{message}; nothing more is sent until the token changes or the service is restarted",
                    self._now())

    def _answer_failed(self, what: str, status: int, retry_header) -> None:
        """An HTTP answer to `what` that stops the cycle."""
        if status == 401:
            self._halt("unauthorized", f"{what}: the producer token was refused (401)")
        elif status == 403:
            self._halt("forbidden", f"{what}: the producer token is not allowed to do this (403)")
        elif 300 <= status < 400:
            self._failed("redirect", f"{what}: the scheduler answered with a redirect ({status}), which is not "
                         f"followed; point {ENV_URL} at the scheduler itself")
        elif status in (408, 429) or status >= 500:
            self._failed(f"http_{status}", f"{what}: the scheduler answered {status}",
                         _retry_after(retry_header, self._now()))
        else:
            self._failed(f"http_{status}", f"{what}: unexpected answer {status}")

    def _server_error(self, status: int, raw: bytes, token: Secret) -> str:
        """The scheduler's own error text for a refused body: one bounded printable line, and
        never with the token in it, whatever the server echoed."""
        data = _json_object(raw)
        text = data.get("error") if data is not None and isinstance(data.get("error"), str) else ""
        text = flatten(text.replace(token.reveal(), "[token]"), MAX_ERROR_CHARS)
        return f"HTTP {status}" + (f": {text}" if text else "")

    # one cycle

    def run_cycle(self, plan: Plan):
        """Reconcile, read, post. Never raises."""
        try:
            self._cycle(plan)
        except Exception as exc:
            self._failed("internal", f"cycle failed ({type(exc).__name__})")
        finally:
            self._last_cycle = self.clock()
            self._publish()

    def _cycle(self, plan: Plan):
        now = self._now()
        if self._retry_at is not None and self.clock() >= self._retry_at:
            self._retry_at = None            # the back-off is over; a new failure starts the next one
            self._status["backoff_until"] = None
        if not self._load():
            self._failed("state", "the state file cannot be read, so what was proposed before is not known; "
                         "nothing is sent until it can be")
            return
        self._reconcile_local(plan, now)
        if not self._persist():
            return
        try:
            token = self.config.read_token()
        except ConfigError as exc:           # a token file that is missing or holds no token
            self._status.update(halted="token", backoff_until=None)
            self._error("token", f"{exc}; nothing is sent until it holds a token", now)
            return
        if self._halted is not None and token == self._token:
            return                           # refused with this very token: not tried again
        if self._status["halted"] is not None:
            self._halted, self._failures, self._logged_error = None, 0, None
            self._status["halted"] = None
            self._say("scheduler: the token changed; trying again")
        self._token = token
        if self._retry_at is not None:
            return                           # backing off: no call
        watching = any(record.state in (PENDING, WITHDRAWN) for record in self._records.values())
        if not watching and not self._to_post(plan, now):
            return

        # Always read first. A scheduler that does not answer GET /api/schedule with the
        # proposals shape is not the proposals API (the earlier direct-enqueue API has no such
        # route), and posting to it could schedule a scan nobody approved.
        listing = self._read(token)
        if listing is None:
            return
        self._reconcile_remote(listing, plan, now)
        if not self._persist():
            return
        refused = False
        for candidate, record in self._to_post(plan, now)[:MAX_POSTS_PER_CYCLE]:
            carry_on = self._post(token, candidate, record, now)
            refused = refused or record.detail is not None
            if not self._persist() or not carry_on:
                return
        self._failures, self._retry_at, self._logged_error = 0, None, None
        self._status.update(last_success=now.isoformat(timespec="seconds"), backoff_until=None)
        if not refused:      # a refused body leaves "rejected" standing; the link itself worked
            self._status.update(last_error_class=None, last_error_at=None)

    def _reconcile_local(self, plan: Plan, now: datetime):
        """What follows from the plan alone: new keys are queued (or held back), keys that are
        no longer asked for are withdrawn, a withdrawn key that is asked for again is pending
        again, and old records of keys nobody asks for any more are dropped."""
        stamp = now.isoformat(timespec="seconds")
        by_asset = {}
        for record in self._records.values():
            by_asset.setdefault(record.asset, []).append(record)
        open_total = sum(1 for record in self._records.values() if _open(record))
        held = {}
        for key, candidate in plan.candidates.items():
            record = self._records.get(key)
            if record is None:
                # Each change of status is a new key. A status that is made to flap (anything on
                # this machine can post notes) must not fill the operator's Proposals tab, and
                # must not bring back at once what the operator has just removed.
                why = _hold(by_asset.get(candidate.asset, ()), open_total, now)
                if why is not None:
                    held[key] = why
                    continue
                self._records[key] = record = Record(
                    key, candidate.asset, candidate.status_since, QUEUED, None, utc_stamp(now + self.config.lead),
                    stamp, None, None, None, candidate.target, candidate.depth, candidate.label, None, None)
                by_asset.setdefault(candidate.asset, []).append(record)
                open_total += 1
                self._touch(record)
            elif record.state == WITHDRAWN:
                # It never left the Proposals tab, so nothing has to be sent for it to stand.
                record.state, record.resolved_at, record.detail = PENDING, None, None
                self._touch(record)
                self._say(f"scheduler: {record.asset}: asked for again; {key} is still in the Proposals tab")
            if (record.state == PENDING and record.sched_id is not None and record.fields_sha is not None
                    and not self.config.update and record.detail in (None, OUTDATED)):
                # Without SMITH_SCHEDULER_UPDATE a proposal is posted once. If the asset file has
                # since changed what would be sent, the operator has to know the proposal is old.
                same = _sha(self._body(candidate, record), without=("reason", "run_at")) == record.fields_sha
                detail = None if same else OUTDATED
                if detail != record.detail:
                    record.detail = detail
                    self._touch(record)
        for key in held.keys() - self._held.keys():
            self._say(f"scheduler: {plan.candidates[key].asset}: held back: {held[key]}")
        self._held = held
        for key, record in list(self._records.items()):
            if key in plan.candidates or record.asset in plan.unknown:
                continue
            if record.sched_id is None and record.state in (QUEUED, REJECTED):
                del self._records[key]           # the scheduler never confirmed it: nothing to withdraw
                self._dirty.discard(key)
                self._gone.add(key)
            elif record.state == PENDING:
                decision = plan.decisions.get(record.asset)
                why = "the asset file is gone" if decision is None else (
                    decision.detail or {"not_requested": "the asset no longer asks for a scan",
                                        "eligible": "the status changed, so the request has a new key"}.get(
                                            decision.state, decision.state))
                record.state, record.resolved_at, record.detail = WITHDRAWN, stamp, why
                self._touch(record)
                self._say(f"scheduler: {record.asset}: withdrawn ({why}); {key} is no longer emitted, and "
                          "stays in the Proposals tab until the operator removes it")
            elif record.state in (ACCEPTED, REMOVED) and _age(record.resolved_at, now) > PRUNE_AFTER_DAYS * 86400:
                del self._records[key]           # settled long ago, and nothing asks for this key any more
                self._dirty.discard(key)
                self._gone.add(key)

    def _to_post(self, plan: Plan, now: datetime) -> list:
        """(candidate, record) for every body that has to go out now, oldest decision first."""
        out = []
        for key, candidate in plan.candidates.items():
            record = self._records.get(key)
            if record is None:
                continue
            body = self._body(candidate, record)
            if record.state == QUEUED:
                out.append((candidate, record))
            elif record.state == REJECTED:
                # not hammered: again once the asset file changed what is sent, or much later
                # (the cause may have been fixed on the scheduler's side)
                refused = None if record.resolved_at is None else datetime.fromisoformat(record.resolved_at)
                waited = refused is None or (now - refused).total_seconds() >= REJECTED_RETRY_SECONDS
                if _sha(body, without=("reason", "run_at")) != record.fields_sha or waited:
                    out.append((candidate, record))
            elif record.state == PENDING:
                # A POST under an existing key rewrites the whole item on the scheduler and makes
                # it a proposal again, and with it everything the operator set on it, including
                # what the proposals list does not show (scope, out_of_scope, budgets, skills).
                # So a confirmed proposal is posted once. It is posted again only when the
                # operator of Source asked for that (SMITH_SCHEDULER_UPDATE, or the heartbeat
                # SMITH_SCHEDULER_REEMIT), and then only a proposal that this cycle's read
                # showed, and showed as the first read after the last POST did.
                if record.misses or record.detail in (EDITED, OUTDATED):
                    continue
                run_at = parse_utc(record.run_at)
                if run_at is not None and run_at <= now:
                    continue                     # overdue: left as it is, for the operator to time
                posted = None if record.posted_at is None else datetime.fromisoformat(record.posted_at)
                stale = (self.config.reemit > 0 and posted is not None
                         and (now - posted).total_seconds() >= self.config.reemit)
                changed = self.config.update and _sha(body) != record.body_sha
                if changed or stale:
                    out.append((candidate, record))
        return sorted(out, key=lambda pair: (pair[1].decided_at, pair[1].dedupe_key))

    def _body(self, candidate: Candidate, record: Record) -> dict:
        return request_body(candidate, record.run_at, self.config.source_name)

    def _read(self, token: Secret):
        """GET /api/schedule -> {"plan": [...], "proposals": [...]}, or None after handling."""
        try:
            status, retry_header, raw = call(self.config.endpoint, token, "GET", "/api/schedule",
                                             timeout=self.config.timeout)
        except CallFailed as exc:
            self._failed(exc.kind, f"cannot read the schedule ({exc.kind})")
            return None
        if status != 200:
            self._answer_failed("reading the schedule", status, retry_header)
            return None
        data = _json_object(raw)
        if data is None or not isinstance(data.get("plan"), list) or not isinstance(data.get("proposals"), list):
            self._failed("bad_response", "the scheduler's answer to GET /api/schedule is not the proposals API's "
                         "(no plan and proposals lists); nothing is posted to it")
            return None
        return {name: [item for item in data[name][:MAX_LISTED] if isinstance(item, dict)]
                for name in ("plan", "proposals")}

    def _reconcile_remote(self, listing: dict, plan: Plan, now: datetime):
        """What the scheduler shows: still a proposal, on the plan (accepted), or neither
        (removed, once REMOVED_AFTER_MISSES reads in a row agree)."""
        stamp = now.isoformat(timespec="seconds")
        by_id = {item["id"]: item for item in listing["proposals"] if isinstance(item.get("id"), str)}
        twins = {}           # (target, run_at) -> how many records share it: see on_plan(), rule 4
        for record in self._records.values():
            twins[(record.target, record.run_at)] = twins.get((record.target, record.run_at), 0) + 1
        for record in self._records.values():
            key = record.dedupe_key
            by_time = record.sched_id is not None and twins[(record.target, record.run_at)] == 1
            found = by_id.get(record.sched_id) if record.sched_id is not None else None
            found = found or _listed(record, listing["proposals"])
            if record.sched_id is None:
                # never confirmed, but a POST whose answer did not arrive may have landed
                if record.state not in (QUEUED, REJECTED):
                    continue
                if found is not None and _valid_id(found.get("id")):
                    record.state, record.sched_id, record.proposed_at = PENDING, found["id"], stamp
                    record.posted_at, record.detail, record.resolved_at = stamp, None, None
                    record.body_sha = record.fields_sha = None
                    candidate = plan.candidates.get(key)
                    if candidate is not None:
                        body = self._body(candidate, record)
                        record.body_sha, record.fields_sha = _sha(body), _sha(body, without=("reason", "run_at"))
                    record.seen_sha = _seen_sha(found)
                    self._touch(record)
                elif on_plan(record, listing["plan"], by_time=False):     # ... and may have been accepted since
                    record.state, record.resolved_at, record.detail = ACCEPTED, stamp, None
                    self._touch(record)
                continue
            if record.state in (PENDING, WITHDRAWN):
                if found is not None:
                    detail, seen = record.detail, _seen_sha(found)
                    if record.seen_sha is None:
                        record.seen_sha = seen
                        self._touch(record)
                    if record.state == PENDING and detail in (None, EDITED):
                        detail = EDITED if seen != record.seen_sha or _edited(record, found) else None
                    if record.misses or detail != record.detail:
                        record.misses, record.detail = 0, detail
                        self._touch(record)
                elif on_plan(record, listing["plan"], by_time=by_time):
                    record.state, record.resolved_at, record.misses, record.detail = ACCEPTED, stamp, 0, None
                    self._touch(record)
                    self._say(f"scheduler: {record.asset}: accepted by the operator ({record.sched_id})")
                else:
                    record.misses += 1
                    if record.misses >= REMOVED_AFTER_MISSES:
                        record.state, record.resolved_at, record.detail = REMOVED, stamp, None
                        self._say(f"scheduler: {record.asset}: {record.sched_id} is no longer a proposal and not on "
                                  f"the plan (removed by the operator, or accepted and already run); {key} is not "
                                  "proposed again")
                    self._touch(record)
            elif (record.state == REMOVED and key in plan.candidates
                  and on_plan(record, listing["plan"], by_time=by_time)):
                record.state, record.resolved_at = ACCEPTED, stamp      # it was on the plan after all
                self._touch(record)

    def _post(self, token: Secret, candidate: Candidate, record: Record, now: datetime) -> bool:
        """POST one proposal. False when the cycle has to stop (back-off, or halted)."""
        stamp = now.isoformat(timespec="seconds")
        if record.sched_id is None:
            run_at = parse_utc(record.run_at)
            if run_at is None or run_at <= now + self.config.lead / 2:
                # never confirmed and getting close (the scheduler was unreachable): a fresh lead
                record.run_at = utc_stamp(now + self.config.lead)
                self._touch(record)
        body = self._body(candidate, record)
        try:
            status, retry_header, raw = call(self.config.endpoint, token, "POST", "/api/schedule", body,
                                             timeout=self.config.timeout)
        except CallFailed as exc:
            self._failed(exc.kind, f"cannot propose {candidate.asset} ({exc.kind})")
            return False
        if status in (200, 201):
            data = _json_object(raw)
            if data is None or not _valid_id(data.get("id")):
                self._failed("bad_response", "the scheduler's answer to POST /api/schedule carries no schedule id")
                return False
            first = record.sched_id is None
            record.state, record.sched_id, record.posted_at = PENDING, data["id"], stamp
            record.proposed_at = record.proposed_at or stamp
            record.target, record.depth, record.label = candidate.target, candidate.depth, candidate.label
            record.body_sha, record.fields_sha = _sha(body), _sha(body, without=("reason", "run_at"))
            record.misses, record.detail, record.resolved_at = 0, None, None
            record.seen_sha = None           # the next read shows it as posted: the new base line
            self._touch(record)
            if data.get("status") != "proposed":
                # Not a proposal: this scheduler may run it without anyone approving it.
                record.detail = "the scheduler did not answer with status 'proposed'"
                self._halt("not_proposed", f"proposing {candidate.asset} was answered with a status other than "
                           f"'proposed' (schedule {data['id']}): check that item on the scheduler, it may run "
                           "without approval")
                return False
            self._say(f"scheduler: {candidate.asset}: {'proposed' if first else 'proposal updated'} "
                      f"({data['id']}, run_at {record.run_at})")
            return True
        if status in (401, 403, 408, 429) or not 400 <= status < 500:
            self._answer_failed(f"proposing {candidate.asset}", status, retry_header)
            return False
        # 400 and the other 4xx: this body is refused. Kept with the error, and not sent again
        # until the asset file changes what would be sent.
        detail = self._server_error(status, raw, token)
        record.body_sha, record.fields_sha = _sha(body), _sha(body, without=("reason", "run_at"))
        record.detail = detail if record.sched_id is None else f"the update was refused: {detail}"
        if record.sched_id is None:
            record.state, record.resolved_at = REJECTED, stamp
        self._touch(record)
        self._status.update(last_error_class="rejected", last_error_at=stamp)
        self._say(f"scheduler: {candidate.asset}: the scheduler refused the proposal: {detail}")
        return True


def _valid_id(value) -> bool:
    return isinstance(value, str) and len(value) <= MAX_ID_CHARS and bool(_SCHEDULE_ID.match(value))


def _listed(record: Record, proposals: list):
    """The pending proposal that is this record, found without its id: by its dedupe_key if
    the list shows one (agent-smith's does not), else by the mark in its label."""
    tag = label_tag(record.dedupe_key)
    for item in proposals:
        label = item.get("label")
        if item.get("dedupe_key") == record.dedupe_key or (isinstance(label, str) and tag in label):
            return item
    return None


def _open(record: Record) -> bool:
    """Whether the proposal is, or is about to be, in the operator's Proposals tab."""
    return record.state in (QUEUED, PENDING, WITHDRAWN)


def _age(stamp, now: datetime) -> float:
    """Seconds since an isoformat stamp of ours; 0 for none."""
    return 0.0 if not stamp else (now - datetime.fromisoformat(stamp)).total_seconds()


def _hold(records, open_total: int, now: datetime) -> str | None:
    """Why no new key may be proposed for an asset that has these records; None if one may."""
    if sum(1 for record in records if _age(record.decided_at, now) < 86400) >= MAX_KEYS_PER_ASSET_PER_DAY:
        return f"{MAX_KEYS_PER_ASSET_PER_DAY} proposals were already made for this asset in the last 24 hours"
    if any(record.state == REMOVED and _age(record.resolved_at, now) < REMOVED_COOLDOWN_SECONDS for record in records):
        return (f"a proposal for this asset was removed on the scheduler less than "
                f"{REMOVED_COOLDOWN_SECONDS / 3600:g} hours ago")
    if sum(1 for record in records if _open(record)) >= MAX_OPEN_PER_ASSET:
        return (f"{MAX_OPEN_PER_ASSET} proposals for this asset are still in the Proposals tab; accept or remove "
                "them there")
    if open_total >= MAX_OPEN_TOTAL:
        return f"{MAX_OPEN_TOTAL} proposals are still in the Proposals tab; accept or remove some there"
    return None


def _seen_sha(item: dict) -> str:
    """A listed proposal as one hash, without what changes by itself. The first read after a
    POST sets the base line; a later read that differs means the operator edited something the
    list shows (the client and the model too, and whatever a later scheduler adds)."""
    kept = {key: value for key, value in item.items() if key not in ("next_fire_at", "status")}
    return hashlib.sha256(json.dumps(kept, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _edited(record: Record, item: dict) -> bool:
    """Whether a listed proposal no longer reads as Source last sent it: the operator changed
    the target, the depth, the label or the time. Only fields the list shows are compared."""
    for name in ("target", "depth", "label"):
        if isinstance(item.get(name), str) and item[name] != getattr(record, name):
            return True
    if item.get("schedule_kind") not in (None, "once"):
        return True
    shown = parse_utc(item.get("run_at"))
    return shown is not None and shown != parse_utc(record.run_at)


def on_plan(record: Record, items: list, *, by_time: bool = True) -> bool:
    """Whether one of the plan's items is this proposal, accepted. A plan item is only
    promised to carry scheduled_for, target, depth, label and status, so in order of trust:

      1. its `id` is the proposal's id
      2. its `dedupe_key` is the proposal's key
      3. its `label` still holds the mark Source put there (label_tag)
      4. its `target` is the proposed one and its `scheduled_for` is the proposed run_at

    agent-smith's plan shows neither id nor dedupe_key today, so 3 and 4 do the work: 3 survives
    an operator who changes the time or the target, 4 one who rewrites the label. Rule 4 names
    no proposal, only a target and a time, so the caller switches it off (`by_time`) for a
    record the scheduler never confirmed and for one that shares its target and run_at with
    another record: two assets with the same target that were decided in the same cycle. An
    operator who changes the label and the time leaves a proposal that reads as removed, and so
    does one that was accepted for a time that has passed (the plan lists what is still to
    come), or one of such twins whose label was rewritten. All stop the emitting just the same;
    only the word shown is wrong."""
    tag = label_tag(record.dedupe_key)
    run_at = parse_utc(record.run_at)
    for item in items:
        if record.sched_id is not None and item.get("id") == record.sched_id:
            return True
        if item.get("dedupe_key") == record.dedupe_key:
            return True
        label = item.get("label")
        if isinstance(label, str) and tag in label:
            return True
        if (by_time and item.get("target") == record.target and run_at is not None
                and parse_utc(item.get("scheduled_for")) == run_at):
            return True
    return False


# ───────────────────────────── the serving thread's side ─────────────────────────────

class Integration:
    """What serve_http.ServiceState holds: the configuration, the worker if there is to be
    one, and the timer. Everything here runs on the serving thread and nothing here makes a
    network call. With the integration off or not configured there is no worker at all."""

    def __init__(self, config: Config | None, vault: Path, db_path: Path, *, now=None,
                 clock=time.monotonic, log=None, start: bool = True, min_gap: float = MIN_CYCLE_GAP_SECONDS):
        self.config = config or Config()
        self.vault = Path(vault)
        self.now = now or (lambda: datetime.now().astimezone())
        self.clock = clock
        self.log = log or (lambda message: print(message, file=sys.stderr, flush=True))
        self.allow = AllowList()
        self.plan = None
        self.error = None
        self._timer_due = False
        self._next = self.clock() + self.config.interval
        self._said_empty = False
        self.proposer = None
        if self.config.active:
            self.proposer = Proposer(self.config, self.vault, db_path, now=self.now, clock=clock, log=log,
                                     start=start, min_gap=min_gap)

    def _say(self, message: str):
        try:
            self.log(message)
        except Exception:
            pass

    def _now(self) -> datetime:
        now = self.now()
        return now if now.tzinfo is not None else now.astimezone()

    def close(self):
        if self.proposer is not None:
            self.proposer.close()

    def records(self) -> dict:
        return {} if self.proposer is None else self.proposer.view().records

    def held(self) -> dict:
        return {} if self.proposer is None else self.proposer.view().held

    def after_refresh(self, report: dict):
        """Called with every assessment report: decide, hand the plan to the worker, and put
        the "proposal" block on each entry. Never raises: a failure here costs the blocks and
        must not cost the report."""
        try:
            self.allow = load_allow_list(self.vault, self.config)
            if self.allow.empty and self.config.active and not self._said_empty:
                self._said_empty = True
                self._say(f"scheduler: THE TARGET ALLOW-LIST IS EMPTY, so nothing is proposed: list hosts under "
                          f"{CONFIG_TARGETS_KEY} in {A.ASSETS_DIR}/{A.CONFIG_NAME} or in {ENV_TARGETS}")
            self._said_empty = self._said_empty and self.allow.empty
            self.plan = plan = make_plan(report, self.allow)
            if self.proposer is not None:
                self.proposer.submit(plan, timer=self._timer_due)
                self._timer_due = False
            annotate(report, plan, self.records(), self.config, self._now(), self.held())
            self.error = None
        except Exception as exc:
            self.error = f"{type(exc).__name__}"
            self._say(f"scheduler: could not plan proposals ({self.error})")

    def tick(self, refresh):
        """From the server's idle loop: every `interval`, re-assess (so that time passing is
        enough to make an asset due) and have the worker run a cycle."""
        if self.proposer is None or self.clock() < self._next:
            return False
        self._next = self.clock() + self.config.interval
        self._timer_due = True
        refresh()
        return True

    def startup_lines(self) -> list:
        """What to say on stderr when the service starts. Nothing when the integration is off."""
        config = self.config
        if not config.enabled:
            return []
        lines = [f"scheduler: {warning}" for warning in config.warnings]
        if not config.configured:
            return lines + ["scheduler: enabled but not configured, so nothing is proposed: "
                            + "; ".join(config.problems)]
        return lines + [f"scheduler: proposing scans to {config.endpoint.display} "
                        f"(every {config.interval:g}s, {self.allow.size} allow-list entries)"]

    def health(self) -> dict:
        """The "scheduler" block of /health. No token, and no URL that could hold one."""
        config = self.config
        try:
            allow = load_allow_list(self.vault, config)
        except Exception:
            allow = self.allow
        view = None if self.proposer is None else self.proposer.view()
        records = {} if view is None else view.records
        status = {"last_success": None, "last_error_class": None, "last_error_at": None, "backoff_until": None,
                  "halted": None} if view is None else view.status
        counts = {state: 0 for state in STATES}
        for record in records.values():
            counts[record["state"]] = counts.get(record["state"], 0) + 1
        counts["held"] = 0 if view is None else len(view.held)      # asked for, and held back (see _hold)
        problems = list(config.problems) if config.enabled else []
        if allow.empty and config.enabled:
            problems.append("the target allow-list is empty: nothing is proposed")
        if self.error:
            problems.append(f"planning failed: {self.error}")
        out = {"enabled": config.enabled, "configured": config.configured, "active": config.active,
               "url": None if config.endpoint is None else config.endpoint.display,
               "source": config.source_name, "interval_seconds": config.interval,
               "lead_hours": config.lead.total_seconds() / 3600, "update": config.update,
               "allow_list_empty": allow.empty, "allow_list_entries": allow.size,
               "candidates": 0 if self.plan is None else len(self.plan.candidates),
               "counts": counts, **status,
               "problems": problems, "warnings": list(allow.warnings + config.warnings)[:A.MAX_MESSAGES]}
        return out
