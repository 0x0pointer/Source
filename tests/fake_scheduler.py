"""A loopback stand-in for agent-smith's Scan Scheduler, for the proposals tests.

It answers the producer API the way agent-smith's own code does (its scheduler routes, the
scan request validation, the recurrence validation and the schedule upsert were read for this;
nothing of agent-smith runs here):

  - POST /api/schedule creates a PROPOSAL: 201 {"id", "status": "proposed", "next_fire_at"}.
    A POST under an existing (producer, dedupe_key) rewrites that item in place, status
    included: it is a proposal again, also when it had been accepted or removed.
  - GET /api/schedule answers {"plan": [...], "proposals": [...]}: the plan is what is active
    and still to come within 180 days, with five fields per item; the proposals are this
    producer's, without their dedupe_key.
  - DELETE /api/schedule/{id} is 403 for a producer.
  - a proposal carries a `reason`, cut to 500 characters.

The operator's side (accept, edit, remove) is not HTTP here: tests call accept() and remove().
Faults are switched on with `fault`, for every request or only for the methods in
`fault_methods`. Every request is recorded, headers and all, which is what the tests read to
see what Source sent and where the token went.
"""
from __future__ import annotations

import itertools
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEPTHS = {"recon", "standard", "thorough", "danger"}
CLIENTS = {"claude", "opencode", "codex"}
TARGET_MAX = 2048
LIST_MAX_ITEMS = 128
LIST_ENTRY_MAX = 512
MODEL_MAX = 200
REASON_MAX = 500
PLAN_HORIZON_DAYS = 180
PLAN_FIELDS = ("scheduled_for", "target", "depth", "label", "status")
PROPOSAL_FIELDS = ("id", "producer", "label", "status", "target", "depth", "client", "model", "schedule_kind",
                   "run_at", "recurrence", "reason", "next_fire_at", "created_at")
LIMIT_BOUNDS = {"max_time_minutes": (5, 10080), "max_cost_usd": (0.1, 10000)}
GRACE_MAX = 7 * 24 * 3600
WEEKDAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
RECURRENCE_KINDS = {"daily", "weekly", "monthly", "cron"}
ERR_BAD_SCHEDULE = "invalid schedule request — check target, depth, scope, budgets, and the schedule timing"


def parse_dt(value):
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _string_list(name, value):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list")
    if len(value) > LIST_MAX_ITEMS:
        raise ValueError(f"{name} exceeds {LIST_MAX_ITEMS} entries")
    cleaned = [str(entry or "").strip() for entry in value]
    if any(len(entry) > LIST_ENTRY_MAX for entry in cleaned):
        raise ValueError(f"{name} entry too long")
    return [entry for entry in cleaned if entry]


def validate_timing(body):
    kind = str(body.get("schedule_kind") or "once").strip()
    if kind == "once":
        if parse_dt(body.get("run_at")) is None:
            raise ValueError("one-off schedule needs a valid 'run_at'")
        return kind
    if kind != "recurring":
        raise ValueError("unknown schedule_kind")
    rec = body.get("recurrence")
    if not isinstance(rec, dict):
        raise ValueError("recurring schedule needs a 'recurrence' object")
    rkind = str(rec.get("kind") or "").strip()
    if rkind not in RECURRENCE_KINDS:
        raise ValueError("unknown recurrence kind")
    if rec.get("until") is not None and parse_dt(rec.get("until")) is None:
        raise ValueError("invalid 'until'")
    if rkind == "cron":
        if len(str(rec.get("cron") or "").split()) != 5:
            raise ValueError("cron must be a 5-field expression")
        return kind
    hh, _, mm = str(rec.get("time") or "00:00").partition(":")
    if not (hh.isdigit() and (mm or "0").isdigit() and 0 <= int(hh) <= 23 and 0 <= int(mm or 0) <= 59):
        raise ValueError("invalid time")
    if rkind == "weekly":
        days = rec.get("weekdays")
        if not isinstance(days, list) or not days or any(str(d).strip().lower()[:3] not in WEEKDAYS for d in days):
            raise ValueError("weekly recurrence needs weekdays")
    if rkind == "monthly":
        dom = rec.get("day_of_month", 1)
        if not isinstance(dom, int) or isinstance(dom, bool) or not 1 <= dom <= 31:
            raise ValueError("monthly recurrence needs day_of_month in 1..31")
    return kind


class FakeScheduler:
    def __init__(self, tokens=("producer-token",), sources=("acme-prod",)):
        self.tokens = {token: "source" for token in tokens}     # token -> producer name
        self.sources = set(sources)
        self.items = {}            # id -> the stored schedule; status proposed, active or archived
        self.requests = []         # every request: {"method", "path", "headers", "body", "json"}
        self.fault = None          # see respond() and drip()
        self.fault_methods = None  # e.g. {"POST"}: the fault is for these methods only
        self.plan_shows = PLAN_FIELDS     # a later scheduler might also show "id" or "dedupe_key"
        self.post_status = "proposed"
        self.release = threading.Event()    # set to let a "hang" fault answer
        self.lock = threading.Lock()
        self.now = lambda: datetime.now(timezone.utc)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _answer(self, status, payload=None, headers=()):
                body = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    parsed = json.loads(raw.decode()) if raw else None
                except ValueError:
                    parsed = None
                with fake.lock:
                    fake.requests.append({"method": self.command, "path": self.path,
                                          "headers": {k.lower(): v for k, v in self.headers.items()},
                                          "body": raw, "json": parsed})
                fault = fake.faulty(self.command)
                if fault is not None and fault[0] == "drip":     # ("drip", "head" or "body", seconds per byte)
                    self.close_connection = True
                    fake.drip(self.wfile, fault[1], fault[2])
                    return
                try:
                    self._answer(*fake.respond(self.command, self.path, self.headers.get("Authorization"), parsed))
                except OSError:
                    pass       # the client gave up, as it should on a slow answer

            do_GET = do_POST = do_DELETE = do_PATCH = do_PUT = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        # a short poll: shutdown() waits for one, and every test closes its scheduler
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()

    # ── what the tests read ──

    def calls(self, method=None):
        with self.lock:
            return [r for r in self.requests if method is None or r["method"] == method]

    def posts(self):
        return [r["json"] for r in self.calls("POST")]

    def proposals(self):
        return [item for item in self.items.values() if item["status"] == "proposed"]

    # ── the operator ──

    def edit(self, sched_id, **edits):
        """Edit an item the way the operator's PATCH does (label=, run_at=, target=, ...)."""
        self.items[sched_id].update(edits)

    def accept(self, sched_id, **edits):
        """Accept a proposal, after editing it if the operator wants to."""
        self.edit(sched_id, **edits)
        self.items[sched_id]["status"] = "active"

    def remove(self, sched_id):
        """The operator's delete: a soft one, the item is archived."""
        self.items[sched_id]["status"] = "archived"

    # ── the API ──

    def faulty(self, method):
        """The fault that applies to a request with this method, if any."""
        return self.fault if self.fault_methods is None or method in self.fault_methods else None

    def drip(self, wfile, part, pause):
        """An answer that never ends and never stalls: one byte every `pause` seconds, in the
        status line and headers ("head") or in the body. Until release is set or the client
        has gone."""
        head = b"HTTP/1.1 200 OK\r\n"
        try:
            if part == "head":
                stream = itertools.chain((bytes([byte]) for byte in head + b"X-Pad: "), itertools.repeat(b"a"))
            else:
                wfile.write(head + b"Content-Type: application/json\r\nContent-Length: 100000\r\n\r\n")
                stream = itertools.repeat(b" ")
            for byte in stream:
                if self.release.is_set():
                    return
                wfile.write(byte)
                wfile.flush()
                time.sleep(pause)
        except OSError:
            return

    def respond(self, method, path, authorization, body):
        fault = self.faulty(method)
        if fault is not None:
            kind = fault[0]
            if kind == "hang":             # ("hang", seconds): accept, then say nothing for a while
                self.release.wait(fault[1])
            elif kind == "status":         # ("status", code[, headers[, payload]])
                return fault[1], (fault[3] if len(fault) > 3 else {"error": "fault"}), (fault[2] if len(fault) > 2 else ())
            elif kind == "raw":            # ("raw", code, payload) for a 200 with the wrong body
                return fault[1], fault[2], ()
        token = (authorization or "").removeprefix("Bearer ").strip() if (authorization or "").startswith("Bearer ") else ""
        if token not in self.tokens:
            return 401, {"error": "unauthorized"}, ()
        producer = self.tokens[token]
        if path == "/api/schedule" and method == "GET":
            return 200, self.listing(producer), ()
        if path == "/api/schedule" and method == "POST":
            return self.propose(producer, body)
        if path.startswith("/api/schedule/") and method == "DELETE":
            return 403, {"error": "deletion is operator-only"}, ()
        if path.startswith("/api/schedules") or path.startswith("/api/planner") or path.startswith("/api/producer-tokens"):
            return 403, {"error": "forbidden"}, ()
        return 404, {"error": "not found"}, ()

    def listing(self, producer):
        now = self.now()
        plan, proposals = [], []
        for item in self.items.values():
            if item["status"] == "proposed" and item["producer"] == producer:
                proposals.append({key: item.get(key, "") for key in PROPOSAL_FIELDS})
            elif item["status"] == "active":
                when = parse_dt(item["run_at"])
                if when is None or not now <= when <= now + timedelta(days=PLAN_HORIZON_DAYS):
                    continue           # only what is still to come (recurring items are not projected here)
                view = {"scheduled_for": when.isoformat(), "target": item["target"], "depth": item["depth"],
                        "label": item["label"], "status": "scheduled", "id": item["id"],
                        "dedupe_key": item["dedupe_key"]}
                plan.append({key: view[key] for key in self.plan_shows})
        plan.sort(key=lambda entry: entry["scheduled_for"])
        return {"plan": plan[:500], "proposals": proposals}

    def propose(self, producer, body):
        try:
            item = self.validate(body)
        except ValueError:
            return 400, {"error": ERR_BAD_SCHEDULE}, ()
        item.update(producer=producer, status="proposed")       # also for a key that was accepted or archived
        with self.lock:
            existing = next((old for old in self.items.values()
                             if item["dedupe_key"] and old["producer"] == producer
                             and old["dedupe_key"] == item["dedupe_key"]), None)
            if existing is not None:
                item["id"], item["created_at"] = existing["id"], existing["created_at"]
            else:
                item["id"], item["created_at"] = f"sch_{uuid.uuid4().hex}", self.now().isoformat()
            run_at = parse_dt(item["run_at"])
            item["next_fire_at"] = run_at.isoformat() if run_at is not None and run_at > self.now() else ""
            self.items[item["id"]] = item
        return 201, {"id": item["id"], "status": self.post_status, "next_fire_at": item["next_fire_at"]}, ()

    def validate(self, body):
        if not isinstance(body, dict):
            raise ValueError("request body must be an object")
        target = str(body.get("target") or "").strip()
        depth = str(body.get("depth") or "standard").strip() or "standard"
        if not target or len(target) > TARGET_MAX:
            raise ValueError("target")
        if depth not in DEPTHS:
            raise ValueError("invalid depth")
        scope = _string_list("scope", body.get("scope"))
        out_of_scope = _string_list("out_of_scope", body.get("out_of_scope"))
        source = str(body.get("source") or "").strip()
        if source and source not in self.sources:
            raise ValueError("unknown source")
        client = str(body.get("client") or "").strip().lower()
        if client and client not in CLIENTS:
            raise ValueError("invalid client")
        model = str(body.get("model") or "").strip()
        if len(model) > MODEL_MAX:
            raise ValueError("model too long")
        limits = {}
        for key, (low, high) in LIMIT_BOUNDS.items():
            raw = body.get(key)
            if raw in (None, ""):
                continue
            if isinstance(raw, bool):
                raise ValueError("invalid limit")
            try:
                value = float(raw)
            except (TypeError, ValueError):
                raise ValueError("invalid limit") from None
            if value != 0 and not low <= value <= high:
                raise ValueError("invalid limit")
            limits[key] = value
        kind = validate_timing(body)
        reason = str(body.get("reason") or "").strip()[:REASON_MAX]
        try:
            grace = max(0, min(int(body.get("grace_seconds", 7200)), GRACE_MAX))
        except (TypeError, ValueError):
            grace = 7200
        skills = body.get("skills")
        return {"target": target, "depth": depth, "scope": scope, "out_of_scope": out_of_scope, "source": source,
                "client": client, "model": model, **limits, "schedule_kind": kind,
                "run_at": parse_dt(body.get("run_at")).isoformat() if kind == "once" else "",
                "recurrence": body.get("recurrence") if kind == "recurring" else {},
                "label": str(body.get("label") or "")[:200], "reason": reason, "grace_seconds": grace,
                "skills": [str(s).strip() for s in skills if str(s).strip()][:20] if isinstance(skills, list) else [],
                "dedupe_key": str(body.get("dedupe_key") or "").strip()}
