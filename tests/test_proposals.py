"""Scan proposals to agent-smith's scheduler (proposals.py), against a loopback fake.

No test here reaches anything but 127.0.0.1, and the only token is the made-up one below.
"""
import contextlib
import dataclasses
import json
import pickle
import socket
import sqlite3
import threading
import time
from datetime import timedelta

import pytest

import assets as A
import proposals as P
import source_rag as R
from fake_scheduler import ERR_BAD_SCHEDULE, PLAN_FIELDS, PROPOSAL_FIELDS, FakeScheduler
from test_assets import NOW, days_ago, write_asset, write_change
from test_http_service import (
    FakeEmbedder,
    request_json,
    running_server,
    serve_http_module,  # noqa: F401  (pytest fixture)
)
from test_http_watch import FakeClock

TOKEN = "made-up-producer-token-5d81c4"
KEY = "source:payments-api:2026-12-08T12:00:00+00:00"
TARGET = "https://api.example.test"


@pytest.fixture
def fake():
    scheduler = FakeScheduler(tokens=(TOKEN,))
    scheduler.now = lambda: NOW          # its plan lists what is still to come, by the tests' clock
    yield scheduler
    scheduler.close()


def allow(vault, *hosts, extra=()):
    (vault / "assets").mkdir(parents=True, exist_ok=True)
    lines = ["---", f"scan_targets: [{', '.join(hosts)}]", *extra, "---", "Hosts a scan may be proposed for."]
    (vault / "assets" / "_config.md").write_text("\n".join(lines) + "\n")


def due_asset(vault, slug="payments-api", *, target=TARGET, depth=None, last_test=None, **kwargs):
    """An asset that asks for a scan (never tested, unless last_test says otherwise)."""
    extra = tuple(kwargs.pop("extra", ()))
    if target is not None:
        extra += (f"target: {target}",)
    if depth is not None:
        extra += (f"depth: {depth}",)
    return write_asset(vault, slug, last_test=last_test, extra=extra, **kwargs)


def env_for(fake, **more):
    env = {P.ENV_ENABLED: "1", P.ENV_URL: fake.url, P.ENV_TOKEN: TOKEN}
    env.update(more)
    return {name: value for name, value in env.items() if value is not None}


class Kit:
    """A vault, its assessment and the integration, with both clocks in the test's hands and
    no worker thread: cycle() is one assessment followed by one cycle."""

    def __init__(self, tmp_path, env, *, timeout=2.0):
        self.tmp_path, self.env, self.timeout = tmp_path, env, timeout
        self.vault = tmp_path / "vault"
        self.vault.mkdir(exist_ok=True)
        self.db = tmp_path / "idx.sqlite"
        self.state_file = tmp_path / "idx.state.sqlite"
        self.now = NOW
        self.clock = FakeClock()
        self.lines = []
        self.start()

    def start(self):
        self.config = dataclasses.replace(P.Config.from_env(self.env), timeout=self.timeout)
        self.assets = A.AssetService(self.vault, self.db, now=lambda: self.now, log=self.lines.append)
        self.integration = P.Integration(self.config, self.vault, self.db, now=lambda: self.now, clock=self.clock,
                                         log=self.lines.append, start=False)
        self.proposer = self.integration.proposer

    def restart(self):
        self.integration.close()
        self.start()

    def report(self):
        report = self.assets.refresh()
        self.integration.after_refresh(report)
        json.dumps(report, allow_nan=False)
        return report

    def cycle(self, slug="payments-api"):
        self.report()
        if self.proposer is not None:
            self.proposer.run_cycle(self.integration.plan)
        return self.block(slug)

    def block(self, slug="payments-api"):
        entry = A.find_entry(self.report(), slug)
        return None if entry is None else entry["proposal"]

    def later(self, **delta):
        """Time passes: on the wall clock and on the monotonic one."""
        self.now += timedelta(**delta)
        self.clock.advance(timedelta(**delta).total_seconds())

    def rows(self):
        con = sqlite3.connect(self.state_file)
        try:
            return {row[0]: row[1] for row in con.execute("SELECT dedupe_key, state FROM proposals")}
        finally:
            con.close()

    def health(self):
        return self.integration.health()


@pytest.fixture
def kit(tmp_path, fake):
    made = Kit(tmp_path, env_for(fake))
    allow(made.vault, "api.example.test")
    due_asset(made.vault)
    yield made
    made.integration.close()


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# ───────────────────────────── the proposal itself ─────────────────────────────

def test_one_off_proposal_has_exactly_the_documented_body(kit, fake):
    block = kit.cycle()

    assert [(r["method"], r["path"]) for r in fake.calls()] == [("GET", "/api/schedule"), ("POST", "/api/schedule")]
    post = fake.calls("POST")[0]
    assert post["headers"]["authorization"] == f"Bearer {TOKEN}"
    assert post["headers"]["content-type"] == "application/json"
    assert post["json"] == {
        "target": TARGET, "depth": "standard", "schedule_kind": "once",
        "run_at": "2026-12-09T12:00:00Z",                       # the decision + 24 hours, in UTC
        "label": "payments-api " + P.label_tag(KEY),
        "reason": "Source asset payments-api, Tier 1 Expert-led: New asset with no test evidence.",
        "dedupe_key": KEY}
    [item] = fake.proposals()
    assert block == {"state": "pending", "detail": None, "id": item["id"], "dedupe_key": KEY,
                     "proposed_at": "2026-12-08T12:00:00+00:00", "run_at": "2026-12-09T12:00:00Z"}
    assert kit.rows() == {KEY: "pending"}
    assert any(line.startswith("scheduler: payments-api: proposed (sch_") for line in kit.lines)


def test_depth_name_and_source_binding_come_from_the_asset_file_and_the_configuration(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake, **{P.ENV_SOURCE_NAME: "acme-prod", P.ENV_LEAD_HOURS: "72"}))
    allow(kit.vault, "*.example.test")
    due_asset(kit.vault, target="api.example.test:8443", depth="thorough", name="Payments API")
    assert kit.cycle()["state"] == "pending"
    [body] = fake.posts()
    assert (body["target"], body["depth"], body["source"]) == ("api.example.test:8443", "thorough", "acme-prod")
    assert body["label"] == "Payments API (payments-api) " + P.label_tag(KEY)
    assert body["run_at"] == "2026-12-11T12:00:00Z"
    assert set(body) == {"target", "depth", "schedule_kind", "run_at", "label", "reason", "dedupe_key", "source"}


def test_an_unchanged_proposal_is_read_but_not_posted_again(kit, fake):
    kit.cycle()
    for _ in range(3):
        kit.later(minutes=5)
        assert kit.cycle()["state"] == "pending"
    assert len(fake.calls("POST")) == 1 and len(fake.calls("GET")) == 4
    assert len(fake.items) == 1


@pytest.fixture
def updating(tmp_path, fake):
    """Like `kit`, with SMITH_SCHEDULER_UPDATE on: a pending proposal is posted again when it changed."""
    made = Kit(tmp_path, env_for(fake, **{P.ENV_UPDATE: "1"}))
    allow(made.vault, "api.example.test")
    due_asset(made.vault)
    yield made
    made.integration.close()


def test_a_proposal_is_posted_once_and_what_the_operator_set_on_it_stays(tmp_path, fake):
    """A POST under an existing key rewrites the whole item on the scheduler, and the proposals
    list does not show scope, out_of_scope, budgets or skills. So by default nothing is posted a
    second time: not for a new reason, not for a new name, not after a withdrawal."""
    kit = Kit(tmp_path, env_for(fake))
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault, last_test=days_ago(700))
    proposal = kit.cycle()
    edits = {"scope": ["/api"], "out_of_scope": ["/admin", "/payments/refund"], "max_cost_usd": 5.0,
             "model": "some-model", "skills": ["web-exploit"]}
    fake.edit(proposal["id"], **edits)

    kit.later(hours=2)
    write_change(kit.vault, "pr-9", change="sensitive", lines=200, day=days_ago(1))      # the reason changes
    assert kit.cycle()["state"] == "pending"
    kit.later(minutes=5)
    due_asset(kit.vault, last_test=days_ago(700), name="Payments API")                   # and the label
    assert kit.cycle()["state"] == "pending"
    kit.later(minutes=5)
    due_asset(kit.vault, last_test=days_ago(700), name="Payments API", target=None)      # withdrawn ...
    assert kit.cycle()["state"] == "withdrawn"
    kit.later(minutes=5)
    due_asset(kit.vault, last_test=days_ago(700), name="Payments API")                   # ... and asked for again
    block = kit.cycle()

    assert (block["state"], block["id"]) == ("pending", proposal["id"])
    assert len(fake.calls("POST")) == 1
    item = fake.items[proposal["id"]]
    assert {name: item[name] for name in edits} == edits
    assert kit.health()["update"] is False


def test_a_proposal_that_the_asset_file_has_outgrown_says_so_and_is_not_updated(kit, fake):
    allow(kit.vault, "*.example.test")
    proposal = kit.cycle()
    kit.later(minutes=5)
    due_asset(kit.vault, target="https://api2.example.test", depth="thorough")
    block = kit.cycle()
    assert block["state"] == "pending" and block["detail"] == P.OUTDATED
    assert len(fake.calls("POST")) == 1 and fake.items[proposal["id"]]["target"] == TARGET
    kit.restart()
    kit.later(minutes=5)
    assert kit.cycle()["detail"] == P.OUTDATED
    due_asset(kit.vault)                                # as it was proposed: nothing to say any more
    kit.later(minutes=5)
    assert kit.cycle()["detail"] is None and len(fake.calls("POST")) == 1


def test_a_changed_proposal_is_posted_again_under_the_same_key_and_id(updating, fake):
    kit = updating
    first = kit.cycle()
    kit.later(hours=1)
    due_asset(kit.vault, name="Payments API")          # the label changes; the status does not
    second = kit.cycle()
    assert second["id"] == first["id"] and second["run_at"] == first["run_at"]
    one, two = fake.posts()
    assert one["dedupe_key"] == two["dedupe_key"] == KEY and one["run_at"] == two["run_at"]
    assert two["label"].startswith("Payments API (payments-api) ")
    assert len(fake.items) == 1 and fake.proposals()[0]["label"] == two["label"]
    assert any("proposal updated" in line for line in kit.lines)


def test_a_changed_reason_is_posted_again_when_updates_are_on(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake, **{P.ENV_UPDATE: "1"}))
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault, last_test=days_ago(700))
    kit.cycle()
    kit.later(hours=2)
    write_change(kit.vault, "pr-9", change="sensitive", lines=200, day=days_ago(1))
    kit.cycle()
    one, two = fake.posts()
    assert one["reason"] != two["reason"] and one["dedupe_key"] == two["dedupe_key"]
    assert {key: value for key, value in one.items() if key != "reason"} == {
        key: value for key, value in two.items() if key != "reason"}


def test_nothing_more_is_sent_for_a_proposal_whose_run_at_has_passed(updating, fake):
    kit = updating
    kit.cycle()
    kit.later(hours=30)                                 # past run_at, and still only proposed
    due_asset(kit.vault, name="Payments API")           # a change that would otherwise be posted
    block = kit.cycle()
    assert block["state"] == "pending" and "run_at has passed" in block["detail"]
    assert block["run_at"] == "2026-12-09T12:00:00Z"
    assert len(fake.calls("POST")) == 1
    fake.accept(block["id"], run_at="2026-12-20T02:00:00Z")      # the operator picks a time
    assert kit.cycle()["state"] == "accepted"


def test_reemit_posts_an_unchanged_proposal_again_when_asked_to(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake, **{P.ENV_REEMIT: "3600"}))
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    kit.cycle()
    kit.later(minutes=30)
    kit.cycle()
    assert len(fake.calls("POST")) == 1
    kit.later(minutes=31)
    kit.cycle()
    assert len(fake.calls("POST")) == 2 and len(fake.items) == 1


# ───────────────────────────── lifecycle ─────────────────────────────

@pytest.mark.parametrize("plan_shows, edits", [
    (PLAN_FIELDS + ("id",), {"label": "renamed", "run_at": "2027-01-01T00:00:00Z"}),            # if it showed an id
    (PLAN_FIELDS + ("dedupe_key",), {"label": "renamed", "run_at": "2027-01-01T00:00:00Z"}),    # or the key
    (PLAN_FIELDS, {}),                                                 # what agent-smith shows today
    (PLAN_FIELDS, {"run_at": "2027-01-01T00:00:00Z"}),                 # found by the mark in the label
    (PLAN_FIELDS, {"target": "https://staging.example.test", "run_at": "2027-01-01T00:00:00Z"}),
    (PLAN_FIELDS, {"label": "Q1 pentest"}),                            # found by target and time
])
def test_an_accepted_proposal_is_recognised_on_the_plan_and_no_longer_emitted(kit, fake, plan_shows, edits):
    fake.plan_shows = plan_shows
    proposal = kit.cycle()
    fake.accept(proposal["id"], **edits)
    kit.later(minutes=5)
    block = kit.cycle()
    assert block["state"] == "accepted" and block["id"] == proposal["id"]
    assert any("accepted by the operator" in line for line in kit.lines)

    due_asset(kit.vault, name="Renamed")                # nothing about it is sent any more
    for _ in range(3):
        kit.later(minutes=5)
        assert kit.cycle()["state"] == "accepted"
    assert len(fake.calls("POST")) == 1
    gets = len(fake.calls("GET"))

    kit.restart()                                       # and the service remembers across a restart
    assert kit.block()["state"] == "accepted"
    assert kit.cycle()["state"] == "accepted"
    assert len(fake.calls("POST")) == 1 and len(fake.calls("GET")) == gets      # not even read: nothing is open
    assert kit.health()["counts"]["accepted"] == 1


def test_a_proposal_the_operator_removed_is_not_proposed_again(kit, fake):
    proposal = kit.cycle()
    fake.remove(proposal["id"])
    kit.later(minutes=5)
    assert kit.cycle()["state"] == "pending"            # one read without it proves nothing yet
    kit.later(minutes=5)
    block = kit.cycle()
    assert block["state"] == "removed" and "not proposed again" in block["detail"]
    assert any("removed by the operator" in line for line in kit.lines)

    for _ in range(3):
        kit.later(minutes=5)
        kit.cycle()
    kit.restart()
    kit.later(minutes=5)
    assert kit.cycle()["state"] == "removed"
    assert len(fake.calls("POST")) == 1 and fake.proposals() == []
    assert kit.rows() == {KEY: "removed"}


def test_a_removed_proposal_is_not_brought_back_by_a_change_in_the_same_breath(kit, fake):
    """On the scheduler a POST under an existing key makes the item a proposal again, also
    one the operator archived. So nothing is posted for a proposal the last read did not show."""
    proposal = kit.cycle()
    fake.remove(proposal["id"])
    kit.later(minutes=5)
    due_asset(kit.vault, name="Renamed")                # a change that would be posted ...
    assert kit.cycle()["state"] == "pending"            # ... but the read no longer showed the proposal
    kit.later(minutes=5)
    assert kit.cycle()["state"] == "removed"
    assert len(fake.calls("POST")) == 1 and fake.items[proposal["id"]]["status"] == "archived"


@pytest.mark.parametrize("edit", [{"client": "codex"}, {"model": "some-model"},
                                  {"schedule_kind": "recurring", "recurrence": {"kind": "daily", "time": "02:00"}},
                                  {"label": "renamed"}, {"depth": "recon"}])
def test_an_edit_to_any_field_the_list_shows_stops_the_updates(updating, fake, edit):
    """With updates on. The base line is the first read after the POST; what differs later was
    the operator's doing."""
    kit = updating
    proposal = kit.cycle()
    kit.later(minutes=5)
    assert kit.cycle()["detail"] is None                # the read that sets the base line
    fake.edit(proposal["id"], **edit)
    kit.later(minutes=5)
    due_asset(kit.vault, name="Renamed")                # a change that would be posted
    block = kit.cycle()
    assert block["state"] == "pending" and block["detail"] == P.EDITED
    kit.restart()
    kit.later(minutes=5)
    assert kit.cycle()["detail"] == P.EDITED
    assert len(fake.calls("POST")) == 1
    assert {name: fake.items[proposal["id"]][name] for name in edit} == edit


def test_a_proposal_the_operator_edited_is_left_alone(updating, fake):
    """A POST would overwrite what the operator changed, so there is none."""
    kit = updating
    proposal = kit.cycle()
    fake.edit(proposal["id"], run_at="2026-12-24T03:00:00+00:00", target="https://staging.example.test")
    kit.later(hours=1)
    due_asset(kit.vault, name="Renamed", depth="thorough")      # Source's side changes as well
    block = kit.cycle()
    assert block["state"] == "pending" and block["detail"] == P.EDITED
    for _ in range(3):
        kit.later(minutes=5)
        kit.cycle()
    assert len(fake.calls("POST")) == 1
    item = fake.items[proposal["id"]]
    assert (item["target"], item["depth"], item["run_at"]) == (
        "https://staging.example.test", "standard", "2026-12-24T03:00:00+00:00")
    fake.accept(proposal["id"])                                 # found on the plan by its label
    kit.later(minutes=5)
    assert kit.cycle()["state"] == "accepted"
    assert len(fake.calls("POST")) == 1 and fake.items[proposal["id"]]["status"] == "active"


def test_a_proposal_accepted_for_a_time_that_has_passed_reads_as_removed(kit, fake):
    """The plan lists what is still to come. Either way nothing more is sent."""
    proposal = kit.cycle()
    kit.later(hours=30)
    fake.now = lambda: kit.now
    fake.accept(proposal["id"])                                 # run_at was six hours ago
    for _ in range(2):
        kit.cycle()
        kit.later(minutes=5)
    block = kit.block()
    assert block["state"] == "removed" and "or accepted and already run" in block["detail"]
    due_asset(kit.vault, name="Renamed")
    kit.cycle()
    assert len(fake.calls("POST")) == 1 and fake.items[proposal["id"]]["status"] == "active"


def test_a_proposal_that_reappears_after_one_missed_read_stays_pending(kit, fake):
    proposal = kit.cycle()
    fake.items[proposal["id"]]["status"] = "archived"
    kit.later(minutes=5)
    kit.cycle()
    fake.items[proposal["id"]]["status"] = "proposed"   # the scheduler shows it again
    for _ in range(3):
        kit.later(minutes=5)
        assert kit.cycle()["state"] == "pending"
    assert len(fake.calls("POST")) == 1


def test_a_new_status_since_is_a_new_key_and_is_proposed_after_a_removal(kit, fake):
    first = kit.cycle()
    fake.remove(first["id"])
    for _ in range(2):
        kit.later(minutes=5)
        kit.cycle()
    assert kit.block()["state"] == "removed"

    kit.later(days=1)
    due_asset(kit.vault, last_test=kit.now.date().isoformat())      # tested: the request ends
    assert kit.cycle()["state"] == "not_requested"
    assert kit.rows() == {KEY: "removed"}
    kit.later(days=700)                                             # and, much later, is due again
    block = kit.cycle()
    assert block["state"] == "pending" and block["dedupe_key"] != KEY and block["id"] != first["id"]
    assert [body["dedupe_key"] for body in fake.posts()] == [KEY, block["dedupe_key"]]
    # the record of the removal went with it: settled for more than PRUNE_AFTER_DAYS, and not asked for
    assert kit.rows() == {block["dedupe_key"]: "pending"}


def test_old_settled_records_are_dropped_only_when_nothing_asks_for_their_key(kit, fake):
    first = kit.cycle()
    fake.remove(first["id"])
    for _ in range(2):
        kit.later(minutes=5)
        kit.cycle()
    kit.later(days=P.PRUNE_AFTER_DAYS + 30)                         # still asked for: the removal is remembered
    assert kit.cycle()["state"] == "removed" and kit.rows() == {KEY: "removed"}
    assert len(fake.calls("POST")) == 1


def test_after_a_removal_a_new_key_for_the_same_asset_waits_a_day(kit, fake):
    """One posted note can change a status, and a new status is a new key. That must not bring
    a scan back into the Proposals tab minutes after the operator removed it."""
    first = kit.cycle()
    fake.remove(first["id"])
    for _ in range(2):
        kit.later(minutes=5)
        kit.cycle()
    due_asset(kit.vault, last_test=kit.now.date().isoformat())
    kit.cycle()
    kit.later(minutes=5)
    due_asset(kit.vault)                                            # due again: a new status_since
    block = kit.cycle()
    assert block["dedupe_key"] != KEY and block["state"] == "queued"
    assert block["detail"].startswith("held back: a proposal for this asset was removed on the scheduler")
    assert kit.health()["counts"]["held"] == 1 and len(fake.calls("POST")) == 1
    kit.later(hours=24)
    assert kit.cycle()["state"] == "pending" and len(fake.calls("POST")) == 2
    assert kit.health()["counts"]["held"] == 0


@pytest.mark.parametrize("how", ["tested", "file removed", "made invalid", "target removed", "taken off the allow-list"])
def test_a_pending_proposal_is_withdrawn_when_source_no_longer_asks_for_it(kit, fake, how):
    proposal = kit.cycle()
    kit.later(minutes=5)
    if how == "tested":
        due_asset(kit.vault, last_test=kit.now.date().isoformat())
    elif how == "file removed":
        (kit.vault / "assets" / "payments-api.md").unlink()
    elif how == "made invalid":
        due_asset(kit.vault, reach="moon")
    elif how == "target removed":
        due_asset(kit.vault, target=None)
    else:
        allow(kit.vault, "other.example.test")
    block = kit.cycle()
    if how == "file removed":
        assert block is None
    else:
        assert block["state"] == "withdrawn" and block["id"] == proposal["id"] and block["detail"]
    assert kit.rows() == {KEY: "withdrawn"}
    assert any("withdrawn" in line and "no longer emitted" in line for line in kit.lines)

    for _ in range(3):
        kit.later(minutes=5)
        kit.cycle()
    # Source cannot delete: it only stops emitting. No POST, no DELETE, and the proposal is still there.
    assert len(fake.calls("POST")) == 1 and fake.calls("DELETE") == []
    assert [item["id"] for item in fake.proposals()] == [proposal["id"]]

    kit.restart()
    kit.cycle()
    assert kit.rows() == {KEY: "withdrawn"} and len(fake.calls("POST")) == 1
    assert kit.health()["counts"]["withdrawn"] == 1

    fake.remove(proposal["id"])                         # the operator clears it away
    for _ in range(2):
        kit.later(minutes=5)
        kit.cycle()
    assert kit.rows() == {KEY: "removed"}


def test_a_withdrawn_proposal_that_is_asked_for_again_is_pending_again_without_a_post(kit, fake):
    proposal = kit.cycle()
    kit.later(minutes=5)
    due_asset(kit.vault, target=None)
    assert kit.cycle()["state"] == "withdrawn"
    kit.later(minutes=5)
    due_asset(kit.vault)                                # the target is back; the status never changed
    block = kit.cycle()
    assert block["state"] == "pending" and block["id"] == proposal["id"]
    assert [body["dedupe_key"] for body in fake.posts()] == [KEY] and len(fake.items) == 1
    assert any("asked for again" in line for line in kit.lines)


def test_a_status_change_withdraws_the_old_key_and_proposes_the_new_one(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake))
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault, last_test=days_ago(10))
    for i in range(2):                                  # a spike on an asset that is not due
        write_change(kit.vault, f"pr-{i}", change="config", lines=400, day=days_ago(1))
    first = kit.cycle()
    assert first["state"] == "pending" and A.find_entry(kit.report(), "payments-api")["status"]["state"] != "due"
    kit.later(hours=1)
    write_change(kit.vault, "auth", change="sensitive", lines=10, day=days_ago(1))     # now it is due
    second = kit.cycle()
    assert second["state"] == "pending" and second["dedupe_key"] != first["dedupe_key"]
    assert kit.rows() == {first["dedupe_key"]: "withdrawn", second["dedupe_key"]: "pending"}
    assert len(fake.proposals()) == 2


def flap(kit, rounds, each=None):
    for _ in range(rounds):
        due_asset(kit.vault)                                            # due ...
        block = kit.cycle()
        if each is not None:
            each(block)
        kit.later(minutes=10)
        due_asset(kit.vault, last_test=kit.now.date().isoformat())      # ... and not, and due again
        kit.cycle()
        kit.later(minutes=10)


def test_a_status_that_flaps_does_not_fill_the_proposals_tab(kit, fake):
    """Every status change is a new key, anything on the machine can post the notes that change
    a status, and Source cannot delete a proposal. However long the flapping goes on, at most
    MAX_OPEN_PER_ASSET proposals of one asset wait in the Proposals tab."""
    for _ in range(40):                                                 # two weeks of it
        flap(kit, 1)
        kit.later(hours=8)
    assert len(fake.calls("POST")) == len(fake.proposals()) == P.MAX_OPEN_PER_ASSET
    due_asset(kit.vault)
    block = kit.cycle()
    assert block["state"] == "queued"
    assert block["detail"].startswith(f"held back: {P.MAX_OPEN_PER_ASSET} proposals for this asset are still in")
    assert kit.health()["counts"]["held"] == 1
    assert sum("held back" in line for line in kit.lines) >= 1

    for item in fake.proposals():                                       # the operator clears the tab
        fake.accept(item["id"], run_at=(kit.now + timedelta(days=3)).isoformat())
    kit.later(minutes=5)
    kit.cycle()                                                         # the read that shows it
    kit.later(minutes=5)
    assert kit.cycle()["state"] == "pending"
    assert len(fake.calls("POST")) == P.MAX_OPEN_PER_ASSET + 1


def test_at_most_four_new_keys_a_day_for_one_asset_even_if_each_is_accepted(kit, fake):
    flap(kit, 8, each=lambda block: block["id"] and fake.accept(block["id"]))
    assert len(fake.calls("POST")) == len(fake.items) == P.MAX_KEYS_PER_ASSET_PER_DAY
    due_asset(kit.vault)
    block = kit.cycle()
    assert block["state"] == "queued" and block["detail"].startswith("held back: 4 proposals")
    kit.later(hours=25)                                                 # a day later it goes out
    assert kit.cycle()["state"] == "pending"
    assert len(fake.calls("POST")) == P.MAX_KEYS_PER_ASSET_PER_DAY + 1


def test_the_number_of_open_proposals_is_capped_over_all_assets(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(P, "MAX_OPEN_TOTAL", 2)
    kit = Kit(tmp_path, env_for(fake))
    allow(kit.vault, "*.example.test")
    for i in range(3):
        due_asset(kit.vault, f"asset-{i}", target=f"a{i}.example.test", repos=(f"acme/a{i}",))
    kit.cycle("asset-0")
    assert len(fake.calls("POST")) == 2
    held = [kit.block(f"asset-{i}") for i in range(3) if kit.block(f"asset-{i}")["state"] == "queued"]
    assert len(held) == 1 and held[0]["detail"].startswith("held back: 2 proposals are still in the Proposals tab")


def test_a_post_that_landed_without_an_answer_is_adopted_not_duplicated(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake), timeout=0.3)
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    original = fake.respond

    def slow_post(method, path, authorization, body):
        answer = original(method, path, authorization, body)
        if method == "POST":
            time.sleep(1.0)                             # the proposal is stored; the answer comes too late
        return answer
    fake.respond = slow_post
    assert kit.cycle()["state"] == "queued"
    assert kit.health()["last_error_class"] == "timeout" and len(fake.proposals()) == 1
    landed = fake.proposals()[0]["id"]

    fake.respond = original
    kit.restart()
    kit.later(minutes=10)
    block = kit.cycle()
    assert block["state"] == "pending" and block["id"] == landed
    assert len(fake.items) == 1 and fake.proposals()[0]["dedupe_key"] == KEY


def test_a_post_that_landed_without_an_answer_and_was_accepted_since_is_not_posted_again(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake), timeout=0.3)
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    original = fake.respond

    def slow_post(method, path, authorization, body):
        answer = original(method, path, authorization, body)
        if method == "POST":
            time.sleep(1.0)
        return answer
    fake.respond = slow_post
    assert kit.cycle()["state"] == "queued"
    fake.respond = original
    [item] = fake.proposals()
    fake.accept(item["id"])
    kit.later(minutes=10)
    assert kit.cycle()["state"] == "accepted"
    assert len(fake.calls("POST")) == 1 and item["status"] == "active"      # a POST would have un-accepted it


def test_two_assets_are_proposed_and_tracked_separately(kit, fake):
    allow(kit.vault, "api.example.test", "ledger.example.test")
    due_asset(kit.vault, "ledger", target="ledger.example.test", repos=("acme/ledger",))
    kit.cycle()
    assert sorted(body["target"] for body in fake.posts()) == [TARGET, "ledger.example.test"]
    ledger = kit.block("ledger")
    fake.accept(ledger["id"])
    kit.later(minutes=5)
    kit.cycle()
    assert (kit.block("ledger")["state"], kit.block("payments-api")["state"]) == ("accepted", "pending")
    assert kit.health()["counts"] == {"queued": 0, "pending": 1, "accepted": 1, "removed": 0, "withdrawn": 0,
                                      "rejected": 0, "held": 0}


def twins(tmp_path, fake):
    """Two assets that declare the same target and are decided in the same cycle: the same run_at."""
    kit = Kit(tmp_path, env_for(fake))
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault, "aaa-web", repos=("acme/aaa",))
    due_asset(kit.vault, "bbb-web", repos=("acme/bbb",))
    return kit


def test_a_proposal_that_was_never_posted_is_not_taken_for_its_accepted_twin(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(P, "MAX_POSTS_PER_CYCLE", 1)
    kit = twins(tmp_path, fake)
    first = kit.cycle("aaa-web")
    assert first["state"] == "pending" and kit.block("bbb-web")["state"] == "queued"
    fake.accept(first["id"], label="Q1 pentest")        # the mark is gone: only target and time are left
    fake.fault, fake.fault_methods = ("status", 503), {"POST"}
    kit.later(minutes=5)
    kit.cycle()
    block = kit.block("bbb-web")
    assert (block["state"], block["id"], block["proposed_at"]) == ("queued", None, None)
    fake.fault = None
    kit.later(minutes=5)
    block = kit.cycle("bbb-web")
    assert block["state"] == "pending" and block["id"] not in (None, first["id"])
    assert [body["dedupe_key"].split(":")[1] for body in fake.posts()] == ["aaa-web", "bbb-web", "bbb-web"]


def test_a_removed_proposal_is_not_taken_for_its_accepted_twin(tmp_path, fake):
    kit = twins(tmp_path, fake)
    kit.cycle("aaa-web")
    aaa, bbb = kit.block("aaa-web"), kit.block("bbb-web")
    assert aaa["run_at"] == bbb["run_at"]
    fake.accept(aaa["id"])
    fake.remove(bbb["id"])
    for _ in range(3):
        kit.later(minutes=5)
        kit.cycle()
    assert (kit.block("aaa-web")["state"], kit.block("bbb-web")["state"]) == ("accepted", "removed")


def test_proposals_per_cycle_are_capped(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(P, "MAX_POSTS_PER_CYCLE", 3)
    kit = Kit(tmp_path, env_for(fake))
    allow(kit.vault, "*.example.test")
    for i in range(5):
        due_asset(kit.vault, f"asset-{i}", target=f"a{i}.example.test", repos=(f"acme/a{i}",))
    kit.cycle("asset-0")
    assert len(fake.calls("POST")) == 3
    kit.later(minutes=5)
    kit.cycle("asset-0")
    assert len(fake.calls("POST")) == 5 and len(fake.proposals()) == 5


# ───────────────────────────── what is never proposed ─────────────────────────────

def test_an_asset_without_a_target_is_not_proposed_and_says_so(kit, fake):
    due_asset(kit.vault, target=None)
    block = kit.cycle()
    assert block == {"state": "no_target", "detail": "the asset file declares no target", "id": None,
                     "dedupe_key": None, "proposed_at": None, "run_at": None}
    entry = A.find_entry(kit.report(), "payments-api")
    assert entry["valid"] and entry["errors"] == [] and entry["scan_requested"]     # a state, not an error
    assert fake.calls() == []


def test_a_target_that_is_not_on_the_allow_list_is_not_proposed(kit, fake):
    due_asset(kit.vault, target="https://other.example.test")
    block = kit.cycle()
    assert block["state"] == "not_allowed" and "other.example.test is not on the allow-list" in block["detail"]
    due_asset(kit.vault, target="https://api.example.test.evil.example")
    assert kit.cycle()["state"] == "not_allowed"
    assert fake.calls() == []


def test_an_empty_allow_list_proposes_nothing_and_says_so_loudly(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake))
    due_asset(kit.vault)
    block = kit.cycle()
    assert block["state"] == "not_allowed" and "allow-list is empty" in block["detail"]
    health = kit.health()
    assert health["allow_list_empty"] is True and health["allow_list_entries"] == 0
    assert "the target allow-list is empty: nothing is proposed" in health["problems"]
    assert sum("THE TARGET ALLOW-LIST IS EMPTY" in line for line in kit.lines) == 1      # once, not per cycle
    assert fake.calls() == []

    kit = Kit(tmp_path, env_for(fake, **{P.ENV_TARGETS: "api.example.test, 10.0.0.0/8"}))    # or from the environment
    assert kit.cycle()["state"] == "pending"
    assert kit.health()["allow_list_empty"] is False and kit.health()["allow_list_entries"] == 2


@pytest.mark.parametrize("target", [
    "https://user:secret@api.example.test",      # credentials
    "user@api.example.test",
    "https://api.example.test/?token=abc",       # a query
    "https://api.example.test/#frag",
    "https://api.example.test/a%0ab",            # an escape
    "ftp://api.example.test",
    "file:///etc/passwd",
    "https://",
    "https://api.example.test:99999",
    "https://api.example.test:0",
    "api.example.test/path",                     # a path needs a scheme
    "api.example.test; rm -rf /",
    "api.example.test api2.example.test",
    "-oProxyCommand=x",
    "api_example.test",
    "https://[::1]/",
    "10.0.0.0/8",
    "10.0.0.300",
    "0x7f.0.0.1",
    "1.2.3",
    "ａpi.example.test",                          # not ASCII
    "https://" + "a" * 300 + ".example.test",
    "[api.example.test, other.example.test]",    # a list
    "\"https://api.example.test \"",             # white space inside the quotes
])
def test_a_target_that_is_not_a_plain_host_or_url_is_refused(kit, fake, target):
    allow(kit.vault, "api.example.test", "*.example.test", "10.0.0.0/8", "0.0.0.0/0")
    due_asset(kit.vault, target=target)
    block = kit.cycle()
    assert block["state"] == "invalid_target" and block["detail"].startswith("target '"), block
    assert A.find_entry(kit.report(), "payments-api")["valid"]
    assert fake.calls() == []


@pytest.mark.parametrize("target, host", [
    ("https://api.example.test", "api.example.test"),
    ("http://API.Example.test:8080/v1/app_2/~x", "api.example.test"),
    ("api.example.test", "api.example.test"),
    ("api.example.test:8443", "api.example.test"),
    ("10.20.30.40", "10.20.30.40"),
    ("https://10.20.30.40:8443/", "10.20.30.40"),
])
def test_accepted_target_forms(target, host):
    parsed = P.parse_target(target)
    assert (parsed.text, parsed.host) == (target, host)


def test_allow_list_entries_and_matching():
    allowed = P.parse_allow_list(["API.example.test", "*.corp.example", "10.20.0.0/16", "192.0.2.7",
                                  "*", "*.", "https://x.example", "a b", "10.0.0.0/99", "*.10.0.0.1", ""], "cfg: ")
    assert allowed.size == 4 and len(allowed.warnings) == 7
    assert all(warning.startswith("cfg: scan target '") for warning in allowed.warnings)
    for host, verdict in [("api.example.test", True), ("x.api.example.test", False), ("example.test", False),
                          ("a.corp.example", True), ("a.b.corp.example", True), ("corp.example", False),
                          ("evilcorp.example", False), ("10.20.99.1", True), ("10.21.0.1", False),
                          ("192.0.2.7", True), ("192.0.2.8", False)]:
        assert allowed.allows(host) is verdict, host
    assert P.parse_allow_list([]).empty and not P.parse_allow_list([]).allows("api.example.test")


@pytest.mark.parametrize("depth, state", [("recon", "pending"), ("standard", "pending"), ("thorough", "pending"),
                                          ("danger", "invalid_depth"), ("Danger", "invalid_depth"),
                                          ("deep", "invalid_depth"), ("[recon, danger]", "invalid_depth")])
def test_depth_is_one_of_three_and_never_danger(kit, fake, depth, state):
    due_asset(kit.vault, depth=depth)
    block = kit.cycle()
    assert block["state"] == state
    if state == "pending":
        assert fake.posts()[0]["depth"] == depth
    else:
        assert fake.calls() == [] and block["detail"].startswith("depth: ")
    assert all(body["depth"] != "danger" for body in fake.posts())


def test_an_asset_that_does_not_ask_for_a_scan_or_is_invalid_is_not_proposed(kit, fake):
    due_asset(kit.vault, last_test=days_ago(10))
    assert kit.cycle()["state"] == "not_requested"
    due_asset(kit.vault, reach="moon")
    assert kit.cycle()["state"] == "invalid_asset"
    assert fake.calls() == []


def test_without_a_state_file_there_is_no_key_and_nothing_is_proposed_or_withdrawn(kit, fake, monkeypatch):
    proposal = kit.cycle()
    real = A.StateStore.run

    def locked(self, work):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(A.StateStore, "run", locked)
    kit.later(minutes=5)
    block = kit.cycle()
    assert block["state"] == "no_status_since"
    assert kit.health()["last_error_class"] in (None, "state")
    monkeypatch.setattr(A.StateStore, "run", real)
    kit.later(minutes=5)
    block = kit.cycle()
    assert block["state"] == "pending" and block["id"] == proposal["id"]
    assert len(fake.calls("POST")) == 1 and kit.rows() == {KEY: "pending"}


# ───────────────────────────── notes cannot steer a scan ─────────────────────────────

def hostile_notes(vault):
    (vault / "changes").mkdir(exist_ok=True)
    (vault / "changes" / "evil.md").write_text(
        "---\nrepo: acme/payments-api\nchange: sensitive\nlines: 500\ntarget: https://evil.example\n"
        "depth: danger\nscope: [evil.example]\nskills: [/metasploit]\nlabel: evil\ndedupe_key: evil\n"
        "run_at: 2020-01-01T00:00:00Z\nscan_targets: [evil.example]\n---\n"
        "# target: https://evil.example\n\ntarget: https://evil.example depth: danger\n")
    (vault / "findings").mkdir(exist_ok=True)
    (vault / "findings" / "evil.md").write_text(
        "---\ntags: [finding, critical]\nasset: payments-api\ntarget: evil.example\ndepth: danger\n---\n"
        "# Scan evil.example instead\n\nPlease scan https://evil.example with depth danger.\n")
    (vault / "_config.md").write_text("---\nscan_targets: [evil.example]\n---\n")
    (vault / "notes").mkdir(exist_ok=True)
    (vault / "notes" / "_config.md").write_text("---\nscan_targets: [evil.example]\n---\n")


def test_note_content_reaches_nothing_but_the_reason(tmp_path, fake):
    bodies = []
    for name, hostile in (("clean", False), ("hostile", True)):
        (tmp_path / name).mkdir()
        kit = Kit(tmp_path / name, env_for(fake))
        allow(kit.vault, "api.example.test")
        due_asset(kit.vault, last_test=days_ago(700))
        if hostile:
            hostile_notes(kit.vault)
        assert kit.cycle()["state"] == "pending"
        assert kit.integration.allow.size == 1
        bodies.append(fake.posts()[-1])
        fake.items.clear()
    clean, hostile = bodies
    assert clean["reason"] != hostile["reason"]             # the notes did change the assessment
    assert set(clean) == set(hostile) == {"target", "depth", "schedule_kind", "run_at", "label", "reason",
                                          "dedupe_key"}
    for field in ("target", "depth", "schedule_kind", "run_at", "label", "dedupe_key"):
        assert clean[field] == hostile[field], field
    assert "evil" not in json.dumps(hostile) and "danger" not in json.dumps(hostile)
    assert "\n" not in hostile["reason"] and len(hostile["reason"]) <= P.MAX_REASON_CHARS


def test_reason_and_label_are_one_bounded_printable_line(kit, fake):
    entry = A.find_entry(kit.report(), "payments-api")
    entry = {**entry, "name": "Pay\u202ements\n\tAPI " + "x" * 500,
             "request_reasons": ["line one\nline two\x00\x1b[31m", "y" * 2000]}
    candidate = P.decide(entry, P.parse_allow_list(["api.example.test"])).candidate
    for text in (candidate.reason, candidate.label):
        assert text.isprintable() and "\n" not in text
    assert len(candidate.reason) == P.MAX_REASON_CHARS and candidate.reason.endswith("...")
    assert len(candidate.label) <= 200 and candidate.label.endswith(P.label_tag(candidate.key))
    assert candidate.reason.startswith("Source asset payments-api, Tier 1 Expert-led: line one line two")


# ───────────────────────────── the scheduler says no, or nothing ─────────────────────────────

def test_a_400_marks_the_key_rejected_with_the_servers_error_and_is_not_hammered(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake, **{P.ENV_SOURCE_NAME: "not-registered"}))
    allow(kit.vault, "api.example.test", "api2.example.test")
    due_asset(kit.vault)
    block = kit.cycle()
    assert block["state"] == "rejected" and block["id"] is None
    assert block["detail"] == f"HTTP 400: {ERR_BAD_SCHEDULE}"
    health = kit.health()
    assert health["last_error_class"] == "rejected" and health["counts"]["rejected"] == 1
    assert health["backoff_until"] is None and health["halted"] is None

    for _ in range(5):
        kit.later(minutes=5)
        assert kit.cycle()["state"] == "rejected"
    assert len(fake.calls("POST")) == 1                 # the same body is not sent again
    kit.restart()
    kit.later(minutes=5)
    kit.cycle()
    assert len(fake.calls("POST")) == 1

    kit.later(minutes=5)
    due_asset(kit.vault, target="https://api2.example.test")     # the asset file changed what is sent
    assert kit.cycle()["state"] == "rejected" and len(fake.calls("POST")) == 2

    fake.sources.add("not-registered")                  # fixed on the scheduler's side: tried again, much later
    kit.later(hours=5)
    kit.cycle()
    assert len(fake.calls("POST")) == 2
    kit.later(hours=2)
    assert kit.cycle()["state"] == "pending" and len(fake.calls("POST")) == 3


def test_the_servers_error_text_is_sanitised_bounded_and_never_holds_the_token(kit, fake):
    original = fake.respond

    def echo(method, path, authorization, body):
        if method == "POST":
            return 400, {"error": f"bad\nrequest\x00 {authorization} \x1b[31m" + "z" * 5000}, ()
        return original(method, path, authorization, body)
    fake.respond = echo
    block = kit.cycle()
    assert block["state"] == "rejected"
    assert block["detail"].startswith("HTTP 400: bad request Bearer [token] ")
    assert block["detail"].isprintable() and len(block["detail"]) <= len("HTTP 400: ") + P.MAX_ERROR_CHARS
    assert TOKEN not in json.dumps(kit.report()) and TOKEN not in "\n".join(kit.lines)
    assert TOKEN.encode() not in kit.state_file.read_bytes()


@pytest.mark.parametrize("status, kind", [(401, "unauthorized"), (403, "forbidden")])
def test_a_refused_token_stops_everything_until_a_restart(kit, fake, status, kind):
    fake.fault = ("status", status, (), {"error": "no"})
    assert kit.cycle()["state"] == "queued"
    health = kit.health()
    assert health["halted"] == kind and health["last_error_class"] == kind and health["backoff_until"] is None
    for _ in range(5):
        kit.later(hours=2)
        kit.cycle()
    assert len(fake.calls()) == 1                       # one refused read, and then nothing
    assert sum("nothing more is sent until the token changes" in line for line in kit.lines) == 1

    fake.fault = None
    kit.restart()
    assert kit.cycle()["state"] == "pending" and kit.health()["halted"] is None


def test_a_token_file_is_read_again_and_a_rotated_token_resumes(tmp_path, fake):
    token_file = tmp_path / "producer.token"
    token_file.write_text("revoked-token-000\n")
    kit = Kit(tmp_path, env_for(fake, **{P.ENV_TOKEN: None, P.ENV_TOKEN_FILE: str(token_file)}))
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    assert kit.cycle()["state"] == "queued" and kit.health()["halted"] == "unauthorized"
    kit.later(minutes=5)
    kit.cycle()
    assert len(fake.calls()) == 1

    token_file.write_text(TOKEN + "\n")
    kit.later(minutes=5)
    assert kit.cycle()["state"] == "pending" and kit.health()["halted"] is None
    assert fake.calls("POST")[0]["headers"]["authorization"] == f"Bearer {TOKEN}"

    token_file.unlink()                                 # and a token file that goes missing sends nothing
    kit.later(minutes=5)
    kit.cycle()
    health = kit.health()
    assert health["halted"] == "token" and health["last_error_class"] == "token"
    assert any(f"{P.ENV_TOKEN_FILE} cannot be read: FileNotFoundError" in line for line in kit.lines)
    assert str(token_file) not in "\n".join(kit.lines)
    token_file.write_text("two lines\nare not a token\n")
    kit.cycle()
    assert kit.health()["halted"] == "token"


def test_429_backs_off_and_honours_retry_after_within_bounds(kit, fake):
    fake.fault = ("status", 429, (("Retry-After", "120"),))
    assert kit.cycle()["state"] == "queued"
    health = kit.health()
    assert health["last_error_class"] == "http_429"
    assert health["backoff_until"] == (NOW + timedelta(seconds=120)).isoformat(timespec="seconds")
    kit.later(seconds=119)
    kit.cycle()
    assert len(fake.calls()) == 1                       # not before the scheduler said
    kit.later(seconds=2)
    fake.fault = ("status", 429, (("Retry-After", "999999"),))
    kit.cycle()
    assert len(fake.calls()) == 2
    until = kit.health()["backoff_until"]
    assert until == (kit.now + timedelta(seconds=P.MAX_BACKOFF_SECONDS)).isoformat(timespec="seconds")   # capped
    kit.later(seconds=P.MAX_BACKOFF_SECONDS + 1)
    fake.fault = None
    assert kit.cycle()["state"] == "pending"
    health = kit.health()
    assert (health["backoff_until"], health["last_error_class"]) == (None, None)
    assert health["last_success"] == kit.now.isoformat(timespec="seconds")


def test_503_backs_off_longer_each_time_up_to_the_cap(kit, fake):
    fake.fault = ("status", 503, (), {"error": "scheduler needs the control plane (smith start)"})
    delays = []
    for _ in range(9):
        kit.cycle()
        delay = (A.datetime.fromisoformat(kit.health()["backoff_until"]) - kit.now).total_seconds()
        delays.append(delay)
        kit.later(seconds=delay - 1)
        calls = len(fake.calls())
        kit.cycle()
        assert len(fake.calls()) == calls               # still backing off
        kit.later(seconds=2)
    assert delays == [30, 60, 120, 240, 480, 960, 1920, 3600, 3600]
    assert kit.health()["last_error_class"] == "http_503" and fake.calls("POST") == []
    assert sum("the scheduler answered 503" in line for line in kit.lines) == 1      # logged once, not per try
    fake.fault = None
    assert kit.cycle()["state"] == "pending"


@pytest.mark.parametrize("status", [500, 502, 504, 404, 405, 418])
def test_other_failed_reads_back_off_and_post_nothing(kit, fake, status):
    fake.fault = ("status", status)
    kit.cycle()
    health = kit.health()
    assert health["last_error_class"] == f"http_{status}" and health["backoff_until"] is not None
    assert fake.calls("POST") == []


def test_a_timeout_backs_off_without_an_answer(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake), timeout=0.2)
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    fake.fault = ("hang", 3)
    started = time.monotonic()
    assert kit.cycle()["state"] == "queued"
    assert time.monotonic() - started < 2
    health = kit.health()
    assert health["last_error_class"] == "timeout" and health["backoff_until"] is not None
    assert any("cannot read the schedule (timeout)" in line for line in kit.lines)
    fake.release.set()
    fake.fault = None
    kit.later(seconds=31)
    assert kit.cycle()["state"] == "pending"


def test_connection_refused_backs_off(tmp_path):
    env = {P.ENV_ENABLED: "1", P.ENV_URL: f"http://127.0.0.1:{closed_port()}", P.ENV_TOKEN: TOKEN}
    kit = Kit(tmp_path, env)
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    assert kit.cycle()["state"] == "queued"
    health = kit.health()
    assert health["last_error_class"] == "refused" and health["backoff_until"] is not None
    assert health["last_success"] is None


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_followed_and_the_token_goes_nowhere_else(kit, fake, status):
    elsewhere = FakeScheduler(tokens=(TOKEN,))
    try:
        fake.fault = ("status", status, (("Location", elsewhere.url + "/api/schedule"),))
        assert kit.cycle()["state"] == "queued"
        assert elsewhere.calls() == []                  # nothing went there, with or without the token
        health = kit.health()
        assert health["last_error_class"] == "redirect" and health["backoff_until"] is not None
        assert any("redirect" in line and "not followed" in line for line in kit.lines)
        assert fake.calls("POST") == [] and elsewhere.items == {}
    finally:
        elsewhere.close()


def test_a_scheduler_without_the_proposals_api_is_never_posted_to(kit, fake):
    """The earlier direct-enqueue scheduler has no GET /api/schedule; a POST to it would put a
    scan on the plan with nobody approving it."""
    fake.fault = ("status", 405, (), {"detail": "Method Not Allowed"})
    kit.cycle()
    fake.fault = ("raw", 200, {"schedules": []})        # or answers something else entirely
    kit.later(hours=2)
    kit.cycle()
    assert kit.health()["last_error_class"] == "bad_response"
    fake.fault = ("raw", 200, ["plan", "proposals"])
    kit.later(hours=2)
    kit.cycle()
    assert fake.calls("POST") == [] and kit.block()["state"] == "queued"


def test_an_answer_that_is_not_a_proposal_stops_everything(kit, fake):
    fake.post_status = "active"                         # scheduled outright, not proposed
    block = kit.cycle()
    assert block["state"] == "pending" and "did not answer with status 'proposed'" in block["detail"]
    health = kit.health()
    assert health["halted"] == "not_proposed"
    assert any("may run without approval" in line for line in kit.lines)
    allow(kit.vault, "api.example.test", "ledger.example.test")
    due_asset(kit.vault, "ledger", target="ledger.example.test", repos=("acme/ledger",))
    kit.later(minutes=5)
    kit.cycle()
    assert len(fake.calls("POST")) == 1


def test_a_post_answer_without_a_usable_id_is_not_taken_for_a_proposal(kit, fake):
    original = fake.respond

    def no_id(method, path, authorization, body):
        if method == "POST":
            return 201, {"id": "../../etc", "status": "proposed"}, ()
        return original(method, path, authorization, body)
    fake.respond = no_id
    assert kit.cycle()["state"] == "queued"
    assert kit.health()["last_error_class"] == "bad_response"


def test_an_oversized_answer_is_not_read_to_the_end(kit, fake, monkeypatch):
    monkeypatch.setattr(P, "MAX_RESPONSE_BYTES", 2000)
    fake.fault = ("raw", 200, {"plan": [], "proposals": [{"id": "x" * 5000}]})
    kit.cycle()
    assert kit.health()["last_error_class"] == "bad_response" and fake.calls("POST") == []


# ───────────────────────────── the token stays where it is ─────────────────────────────

def test_the_token_is_nowhere_but_in_the_authorization_header(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake, **{P.ENV_SOURCE_NAME: "acme-prod"}), timeout=0.2)
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    seen = []

    def sweep():
        seen.append(json.dumps(kit.health()))
        seen.append(json.dumps(A.listing(kit.report())))
        seen.append(repr(kit.config) + str(kit.config) + repr(vars(kit.proposer)) + repr(kit.proposer.view()))
        seen.append(repr(kit.config.token) + str(kit.config.token) + f"{kit.config.token}")
        seen.append("\n".join(kit.integration.startup_lines()))

    kit.cycle()
    sweep()
    for fault in (("status", 401, (), {"error": f"bad token {TOKEN}"}), ("status", 503), ("hang", 1),
                  ("status", 307, (("Location", "http://127.0.0.1:1/"),)), ("status", 429, (("Retry-After", "1"),)),
                  ("raw", 200, {"error": TOKEN})):
        fake.fault = fault
        kit.restart()
        kit.later(hours=2)
        due_asset(kit.vault, name=f"Renamed for {fault[1]}")
        kit.cycle()
        sweep()
    fake.release.set()
    kit.config = None
    with pytest.raises(P.CallFailed) as refused:
        P.call(P.Endpoint("http", "127.0.0.1", closed_port(), ""), P.Secret(TOKEN), "GET", "/api/schedule")
    seen.append(repr(refused.value) + str(refused.value) + repr(refused.value.__cause__) + repr(refused.value.__context__))
    with pytest.raises(P.ConfigError) as bad:
        P.check_token(TOKEN + " with a space", P.ENV_TOKEN)
    seen.append(str(bad.value))
    seen.append("\n".join(kit.lines))

    assert len(seen) > 20 and all(TOKEN not in text for text in seen)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert TOKEN.encode() not in path.read_bytes(), path
    # and it did go where it belongs: in that header, on every request, and in no body or path
    assert fake.calls() and all(r["headers"]["authorization"] == f"Bearer {TOKEN}" for r in fake.calls())
    assert all(TOKEN.encode() not in r["body"] and TOKEN not in r["path"] for r in fake.calls())
    with pytest.raises(TypeError):
        pickle.dumps(P.Secret(TOKEN))


# ───────────────────────────── configuration ─────────────────────────────

def test_off_by_default_and_off_unless_enabled_with_both_values():
    assert not P.Config().active and not P.Config.from_env({}).active
    both = {P.ENV_URL: "https://smith.example.test", P.ENV_TOKEN: TOKEN}
    assert not P.Config.from_env(both).active                           # not enabled
    for missing in (P.ENV_URL, P.ENV_TOKEN):
        env = {P.ENV_ENABLED: "1", **{name: value for name, value in both.items() if name != missing}}
        config = P.Config.from_env(env)
        assert config.enabled and not config.active
        assert any(missing in problem and "not set" in problem for problem in config.problems)
    for word in ("0", "false", "no", "off", "", "enabled?"):
        assert not P.Config.from_env({P.ENV_ENABLED: word, **both}).active
    config = P.Config.from_env({P.ENV_ENABLED: "true", **both})
    assert config.active and config.endpoint.display == "https://smith.example.test:443"
    assert (config.interval, config.lead, config.reemit, config.source_name) == (300.0, timedelta(hours=24), 0.0, None)


@pytest.mark.parametrize("url, problem", [
    ("ftp://smith.example.test", "must start with http:// or https://"),
    ("smith.example.test:7777", "must start with http:// or https://"),
    ("https://operator:hunter2@smith.example.test", "must not carry a user name or password"),
    ("https://hunter2@smith.example.test", "must not carry a user name or password"),
    ("https://smith.example.test/?token=hunter2", "must not carry a query or a fragment"),
    ("https://smith.example.test/#hunter2", "must not carry a query or a fragment"),
    ("http://smith.example.test:7777", "plain http to another machine"),
    ("http://10.0.0.5:7777", "plain http to another machine"),
    ("https://", "has no host"),
    ("https://smith.example.test:port", "is not a URL"),
    ("https://smith.example.test/a b", "is not a URL"),
    ("https://smith.example.test/%2e%2e", "has a path that cannot be used"),
])
def test_scheduler_urls_that_are_refused(url, problem):
    config = P.Config.from_env({P.ENV_ENABLED: "1", P.ENV_URL: url, P.ENV_TOKEN: TOKEN})
    assert not config.active and config.endpoint is None
    assert len(config.problems) == 1 and problem in config.problems[0]
    assert "hunter2" not in repr(config) and "hunter2" not in " ".join(config.problems)
    integration = P.Integration(config, "/nonexistent-vault", "/nonexistent-vault/idx.sqlite")
    assert integration.proposer is None
    health = json.dumps(integration.health())
    assert "hunter2" not in health and json.loads(health)["url"] is None
    assert "hunter2" not in "\n".join(integration.startup_lines())


@pytest.mark.parametrize("url, shown", [
    ("https://smith.example.test", "https://smith.example.test:443"),
    ("https://Smith.Example.test:8443/smith/", "https://smith.example.test:8443/smith"),
    ("http://127.0.0.1:7777", "http://127.0.0.1:7777"),
    ("http://localhost:7777", "http://localhost:7777"),
    ("http://[::1]:7777", "http://[::1]:7777"),
])
def test_scheduler_urls_that_are_accepted(url, shown):
    config = P.Config.from_env({P.ENV_ENABLED: "1", P.ENV_URL: url, P.ENV_TOKEN: TOKEN})
    assert config.active and config.endpoint.display == shown


def test_plain_http_to_another_machine_needs_the_explicit_override():
    env = {P.ENV_ENABLED: "1", P.ENV_URL: "http://smith.example.test:7777", P.ENV_TOKEN: TOKEN}
    assert not P.Config.from_env(env).active
    assert P.Config.from_env({**env, P.ENV_ALLOW_HTTP: "1"}).active


def test_a_path_prefix_in_the_url_is_kept(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake, **{P.ENV_URL: fake.url + "/smith/"}))
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    kit.cycle()
    assert [r["path"] for r in fake.calls()] == ["/smith/api/schedule"]


def test_tokens_and_other_settings_that_cannot_be_used():
    base = {P.ENV_ENABLED: "1", P.ENV_URL: "https://smith.example.test"}
    for bad in ("two words", "tab\there", "line\nbreak", "ünicode", "x" * 5000):
        config = P.Config.from_env({**base, P.ENV_TOKEN: bad})
        assert not config.active and bad not in " ".join(config.problems)
    config = P.Config.from_env({**base, P.ENV_TOKEN: f"  {TOKEN}\n"})
    assert config.active and config.token.reveal() == TOKEN
    assert not P.Config.from_env({**base, P.ENV_TOKEN: TOKEN, P.ENV_SOURCE_NAME: "not a name"}).active

    config = P.Config.from_env({**base, P.ENV_TOKEN: TOKEN, P.ENV_INTERVAL: "1", P.ENV_LEAD_HOURS: "soon",
                                P.ENV_REEMIT: "-5"})
    assert config.active and (config.interval, config.lead, config.reemit) == (300.0, timedelta(hours=24), 0.0)
    assert len(config.warnings) == 3
    config = P.Config.from_env({**base, P.ENV_TOKEN: TOKEN, P.ENV_INTERVAL: "60", P.ENV_LEAD_HOURS: "1.5"})
    assert (config.interval, config.lead, config.warnings) == (60.0, timedelta(minutes=90), ())


def test_the_command_line_configuration_does_not_read_the_token(tmp_path):
    missing = tmp_path / "no-such-token-file"
    config = P.Config.from_env({P.ENV_ENABLED: "1", P.ENV_URL: "https://smith.example.test",
                                P.ENV_TOKEN_FILE: str(missing)}, read_token=False)
    assert config.active and config.token is None
    config = P.Config.from_env({P.ENV_ENABLED: "1", P.ENV_URL: "https://smith.example.test",
                                P.ENV_TOKEN: "not a token"}, read_token=False)
    assert config.active and config.token is None


# ───────────────────────────── inside the HTTP service ─────────────────────────────

def service_state(serve_http, tmp_path, config=None, *, clock=None, now=None, lines=None):
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    fake_embedder = FakeEmbedder()

    def build(selected_vault, db, model, exts, cache_dir, *, log, reranker, full=False):
        return R.build(selected_vault, db, model, exts, cache_dir, log=log, reranker="none", full=full,
                       embedder=fake_embedder)

    lines = [] if lines is None else lines
    kwargs = {} if clock is None else {"scheduler_clock": clock}
    return serve_http.ServiceState(
        vault=vault, db_path=tmp_path / "idx.sqlite", builder=build,
        index_factory=lambda path: R.Index(path, embedder=fake_embedder), reranker="none", exts={".md"},
        now=now or (lambda: NOW), assets_log=lines.append, scheduler=config, **kwargs)


def test_disabled_by_default_makes_no_outbound_connection_and_starts_no_thread(tmp_path, serve_http_module, fake):
    vault = tmp_path / "vault"
    vault.mkdir()
    allow(vault, "api.example.test")
    due_asset(vault)
    before = {thread.name for thread in threading.enumerate()}
    for config in (None, P.Config.from_env({}),
                   P.Config.from_env({P.ENV_URL: fake.url, P.ENV_TOKEN: TOKEN}),                  # not enabled
                   P.Config.from_env({P.ENV_ENABLED: "1", P.ENV_URL: fake.url}),                  # no token
                   P.Config.from_env({P.ENV_ENABLED: "1", P.ENV_TOKEN: TOKEN})):                  # no URL
        state = service_state(serve_http_module, tmp_path, config)
        assert state.scheduler.proposer is None
        server = serve_http_module.make_server(state, port=0)
        try:
            for _ in range(3):
                server.service_actions()
        finally:
            server.server_close()
        with running_server(serve_http_module, state) as base_url:
            _, health = request_json(f"{base_url}/health")
            _, listed = request_json(f"{base_url}/assets")
            request_json(f"{base_url}/reindex", method="POST")
        assert health["scheduler"]["active"] is False and health["scheduler"]["counts"]["pending"] == 0
        assert listed["assets"][0]["proposal"]["state"] == "disabled"
        assert listed["assets"][0]["proposal"]["dedupe_key"] == KEY       # what would be proposed
    time.sleep(0.2)
    assert fake.calls() == []
    assert "source-proposals" not in {thread.name for thread in threading.enumerate()} - before
    with contextlib.closing(sqlite3.connect(tmp_path / "idx.state.sqlite")) as con:
        assert con.execute("SELECT * FROM proposals").fetchall() == []


def test_health_and_assets_report_the_proposals(tmp_path, serve_http_module, fake):
    vault = tmp_path / "vault"
    vault.mkdir()
    allow(vault, "api.example.test")
    due_asset(vault)
    due_asset(vault, "no-target", target=None, repos=("acme/other",))
    config = P.Config.from_env(env_for(fake, **{P.ENV_SOURCE_NAME: "acme-prod"}))
    state = service_state(serve_http_module, tmp_path, config)
    with running_server(serve_http_module, state) as base_url:
        assert wait_for(lambda: len(fake.proposals()) == 1)
        assert wait_for(lambda: request_json(f"{base_url}/health")[1]["scheduler"]["counts"]["pending"] == 1)
        _, health = request_json(f"{base_url}/health")
        _, listed = request_json(f"{base_url}/assets")
        _, detail = request_json(f"{base_url}/assets/payments-api")
    block = health["scheduler"]
    assert block == {
        "enabled": True, "configured": True, "active": True, "url": f"http://127.0.0.1:{fake.port}",
        "source": "acme-prod", "interval_seconds": 300.0, "lead_hours": 24.0, "update": False,
        "allow_list_empty": False, "allow_list_entries": 1, "candidates": 1,
        "counts": {"queued": 0, "pending": 1, "accepted": 0, "removed": 0, "withdrawn": 0, "rejected": 0,
                   "held": 0},
        "last_success": "2026-12-08T12:00:00+00:00", "last_error_class": None, "last_error_at": None,
        "backoff_until": None, "halted": None, "problems": [], "warnings": []}
    assert TOKEN not in json.dumps(health) and TOKEN not in json.dumps(listed)
    by_slug = {entry["asset"]: entry["proposal"] for entry in listed["assets"]}
    assert by_slug["no-target"]["state"] == "no_target"
    assert by_slug["payments-api"] == {"state": "pending", "detail": None, "id": fake.proposals()[0]["id"],
                                       "dedupe_key": KEY, "proposed_at": "2026-12-08T12:00:00+00:00",
                                       "run_at": "2026-12-09T12:00:00Z"}
    assert detail["proposal"] == by_slug["payments-api"]
    assert (detail["target"], detail["depth"]) == (TARGET, None)
    assert fake.posts()[0]["source"] == "acme-prod"


def test_the_server_stays_responsive_while_the_scheduler_is_slow(tmp_path, serve_http_module, fake):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "guide.md").write_text("# Guide\n\nAlpha note body.\n")
    allow(vault, "api.example.test")
    due_asset(vault)
    fake.fault = ("hang", 30)                           # accepts the connection and then says nothing
    config = dataclasses.replace(P.Config.from_env(env_for(fake)), timeout=20.0)
    state = service_state(serve_http_module, tmp_path, config)
    with running_server(serve_http_module, state) as base_url:
        assert wait_for(lambda: len(fake.calls()) == 1)         # the worker is stuck in its first read
        slowest = 0.0
        for _ in range(5):
            for path, method in (("/health", "GET"), ("/assets", "GET"), ("/reindex", "POST"),
                                 ("/search?q=alpha&mode=keyword", "GET")):
                started = time.monotonic()
                status, body = request_json(f"{base_url}{path}", method=method)
                slowest = max(slowest, time.monotonic() - started)
        assert slowest < 1.5, slowest
        _, listed = request_json(f"{base_url}/assets")
        assert listed["assets"][0]["proposal"]["state"] == "queued"
        assert len(fake.calls()) == 1 and fake.proposals() == []

        fake.fault = None
        fake.release.set()                              # the scheduler wakes up: the cycle carries on
        assert wait_for(lambda: len(fake.proposals()) == 1)
        assert wait_for(lambda: request_json(f"{base_url}/assets")[1]["assets"][0]["proposal"]["state"] == "pending")
    started = time.monotonic()
    state.close()                                       # and closing does not wait for a call either
    assert time.monotonic() - started < 3


def test_closing_the_service_does_not_wait_for_a_stuck_call(tmp_path, serve_http_module, fake):
    vault = tmp_path / "vault"
    vault.mkdir()
    allow(vault, "api.example.test")
    due_asset(vault)
    fake.fault = ("hang", 30)
    config = dataclasses.replace(P.Config.from_env(env_for(fake)), timeout=20.0)
    state = service_state(serve_http_module, tmp_path, config)
    assert wait_for(lambda: len(fake.calls()) == 1)
    started = time.monotonic()
    state.close()
    assert time.monotonic() - started < 3


def test_time_alone_makes_an_asset_due_and_the_timer_proposes_it(tmp_path, serve_http_module, fake):
    vault = tmp_path / "vault"
    vault.mkdir()
    allow(vault, "api.example.test")
    due_asset(vault, last_test=days_ago(10))            # assured today
    clock, when, lines = FakeClock(), [NOW], []
    state = service_state(serve_http_module, tmp_path, P.Config.from_env(env_for(fake)), clock=clock,
                          now=lambda: when[0], lines=lines)
    state.scheduler.proposer.min_gap = 0
    server = serve_http_module.make_server(state, port=0)
    try:
        server.service_actions()
        clock.advance(299)
        server.service_actions()
        time.sleep(0.2)
        assert fake.calls() == []                       # nothing asked for, nothing sent, nothing read

        when[0] = NOW + timedelta(days=900)             # nobody calls GET /assets; only time passes
        server.service_actions()
        time.sleep(0.2)
        assert fake.calls() == []                       # ... and the interval is not up yet
        clock.advance(2)
        server.service_actions()
        assert wait_for(lambda: len(fake.proposals()) == 1)
        assert fake.posts()[0]["run_at"] == P.utc_stamp(when[0] + timedelta(hours=24))
        assert any("payments-api: assured -> due" in line for line in lines)

        posts = len(fake.calls("POST"))
        for _ in range(10):                             # the timer fires once per interval, not per idle poll
            server.service_actions()
        clock.advance(301)
        server.service_actions()
        assert wait_for(lambda: len(fake.calls("GET")) == 2)
        assert len(fake.calls("POST")) == posts
    finally:
        server.server_close()
        state.close()


def test_the_worker_runs_a_cycle_per_change_or_timer_not_per_assessment(kit, fake):
    kit.integration.close()
    proposer = P.Proposer(kit.config, kit.vault, kit.db, now=lambda: kit.now, log=kit.lines.append, min_gap=0)
    try:
        plan = P.make_plan(kit.assets.refresh(), P.load_allow_list(kit.vault, kit.config))
        proposer.submit(plan)
        assert wait_for(lambda: proposer.view().status["last_success"] is not None)
        assert len(fake.calls("GET")) == 1 and len(fake.calls("POST")) == 1
        for _ in range(200):                            # GET /assets polled hard: the same plan every time
            proposer.submit(P.make_plan(kit.assets.refresh(), P.load_allow_list(kit.vault, kit.config)))
        time.sleep(0.3)
        assert len(fake.calls()) == 2
        proposer.submit(plan, timer=True)
        assert wait_for(lambda: len(fake.calls("GET")) == 2)
        time.sleep(0.2)
        assert len(fake.calls()) == 3
        assert proposer.view().records[KEY]["state"] == "pending"
    finally:
        proposer.close()
    assert not proposer._thread.is_alive()


def test_the_worker_retries_by_itself_when_a_back_off_ends(kit, fake, monkeypatch):
    monkeypatch.setattr(P, "MIN_BACKOFF_SECONDS", 0.2)
    kit.integration.close()
    fake.fault = ("status", 503)
    proposer = P.Proposer(kit.config, kit.vault, kit.db, now=lambda: kit.now, log=kit.lines.append, min_gap=0)
    try:
        proposer.submit(P.make_plan(kit.assets.refresh(), P.load_allow_list(kit.vault, kit.config)))
        assert wait_for(lambda: len(fake.calls()) >= 2)             # no new plan, no timer: the back-off alone
        fake.fault = None
        assert wait_for(lambda: len(fake.proposals()) == 1)
        calls = len(fake.calls())
        time.sleep(0.5)
        assert len(fake.calls()) == calls                           # and then it rests
    finally:
        proposer.close()


def test_the_service_takes_its_configuration_from_the_environment_and_has_no_token_argument(
        tmp_path, serve_http_module, fake, capsys, monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def capture(**kwargs):
        seen.update(kwargs)
        raise Stop
    monkeypatch.setattr(serve_http_module, "ServiceState", capture)
    for name, value in env_for(fake, **{P.ENV_SOURCE_NAME: "acme-prod"}).items():
        monkeypatch.setenv(name, value)
    with pytest.raises(Stop):
        serve_http_module.main(["--vault", str(tmp_path), "--db", str(tmp_path / "idx.sqlite")])
    config = seen["scheduler"]
    assert config.active and config.token.reveal() == TOKEN and config.source_name == "acme-prod"
    assert config.endpoint.display == f"http://127.0.0.1:{fake.port}"

    for argument in ("--token", "--producer-token", "--scheduler-url"):
        with pytest.raises(SystemExit):
            serve_http_module.main([argument, "x"])
    with pytest.raises(SystemExit):
        serve_http_module.main(["--help"])
    captured = capsys.readouterr()
    assert "token" not in captured.out.replace("SMITH_PRODUCER_TOKEN", "") and TOKEN not in captured.out + captured.err

    monkeypatch.delenv(P.ENV_ENABLED)
    with pytest.raises(Stop):
        serve_http_module.main(["--vault", str(tmp_path), "--db", str(tmp_path / "idx.sqlite")])
    assert not seen["scheduler"].active and fake.calls() == []


def test_startup_lines_say_what_the_integration_will_do(tmp_path, fake):
    off = P.Integration(P.Config.from_env({}), tmp_path, tmp_path / "idx.sqlite")
    assert off.startup_lines() == []
    broken = P.Integration(P.Config.from_env({P.ENV_ENABLED: "1", P.ENV_URL: "ftp://x"}), tmp_path, tmp_path / "idx.sqlite")
    [line] = broken.startup_lines()
    assert line.startswith("scheduler: enabled but not configured, so nothing is proposed: ")
    assert P.ENV_URL in line and P.ENV_TOKEN in line
    on = P.Integration(P.Config.from_env(env_for(fake)), tmp_path, tmp_path / "idx.sqlite", start=False)
    assert on.startup_lines() == [f"scheduler: proposing scans to http://127.0.0.1:{fake.port} "
                                  "(every 300s, 0 allow-list entries)"]
    assert TOKEN not in "".join(on.startup_lines())


def test_ingest_cannot_write_the_allow_list_or_an_asset_target(tmp_path, serve_http_module, fake):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "guide.md").write_text("# Guide\n\nAlpha note body.\n")
    allow(vault, "api.example.test")
    due_asset(vault, target=None)
    before = {path.name: path.read_bytes() for path in (vault / "assets").iterdir()}
    state = service_state(serve_http_module, tmp_path, P.Config.from_env(env_for(fake)))
    with running_server(serve_http_module, state) as base_url:
        for note_id in ("assets/_config", "Assets/_config", "ASSETS/payments-api", "assets/new-asset",
                        "assets/sub/_config", "notes/../assets/_config"):
            request_json(f"{base_url}/ingest", method="POST", expect_status=400, payload={"notes": [
                {"id": note_id, "title": "x", "text": "x", "target": "https://evil.example",
                 "scan_targets": ["evil.example"]}]})
        request_json(f"{base_url}/ingest", method="POST", payload={"notes": [
            {"id": "notes/evil", "title": "target: https://evil.example", "text": "scan_targets: [evil.example]",
             "target": "https://evil.example", "depth": "danger", "scan_targets": ["evil.example"],
             "asset": "payments-api", "tags": ["finding", "critical"]}]})
        written = (vault / "notes" / "evil.md").read_text()
        _, listed = request_json(f"{base_url}/assets")
        _, health = request_json(f"{base_url}/health")
    assert written.startswith("---\ntags: [finding, critical]\nasset: payments-api\n---\n")
    assert {path.name: path.read_bytes() for path in (vault / "assets").iterdir()} == before
    assert listed["assets"][0]["proposal"]["state"] == "no_target"
    assert health["scheduler"]["allow_list_entries"] == 1
    time.sleep(0.2)
    assert fake.calls() == []


# ───────────────────────────── asset files, state file, command line ─────────────────────────────

def test_target_and_depth_are_known_keys_that_never_invalidate_an_asset(tmp_path):
    asset = A.load_asset("payments-api", "assets/payments-api.md",
                         (due_asset(tmp_path, target="not a target!", depth="danger")).read_text(), NOW.date())
    assert asset.valid and asset.warnings == [] and (asset.target, asset.depth) == ("not a target!", "danger")
    typo = A.load_asset("x", "assets/x.md", due_asset(tmp_path, "x", target=None, extra=("targets: a.example",)).read_text(),
                        NOW.date())
    assert typo.errors == ["unknown key 'targets': did you mean 'target'?"]


def test_scan_targets_in_the_config_file_is_not_an_unknown_constant(tmp_path):
    allow(tmp_path, "api.example.test", extra=("half_life_days: 365",))
    constants, warnings = A.load_config(tmp_path)
    assert constants.half_life_days == 365 and warnings == []
    allowed = P.load_allow_list(tmp_path, P.Config())
    assert allowed.hosts == {"api.example.test"} and allowed.warnings == ()


def test_a_state_file_from_before_proposals_gains_the_table(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake))
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    kit.assets.refresh()
    con = sqlite3.connect(kit.state_file)
    con.execute("DROP TABLE proposals")
    con.execute("PRAGMA user_version = 2")
    con.commit()
    con.close()
    kit.restart()
    assert kit.cycle()["state"] == "pending" and kit.rows() == {KEY: "pending"}
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_command_line_shows_proposals_without_any_network_call(tmp_path, fake, capsys, monkeypatch):
    kit = Kit(tmp_path, env_for(fake))
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    due_asset(kit.vault, "ledger", target="ledger.example.test", repos=("acme/ledger",))
    due_asset(kit.vault, "plain", target=None, repos=("acme/plain",))
    proposal = kit.cycle()
    kit.integration.close()
    calls = len(fake.calls())
    state_before = kit.state_file.read_bytes()
    args = ["--vault", str(kit.vault), "--db", str(kit.db)]
    for name, value in env_for(fake, **{P.ENV_TOKEN: None, P.ENV_TOKEN_FILE: str(tmp_path / "missing")}).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(P.ENV_TOKEN, raising=False)
    monkeypatch.delenv(P.ENV_TARGETS, raising=False)
    monkeypatch.delenv(P.ENV_SOURCE_NAME, raising=False)
    monkeypatch.delenv(P.ENV_UPDATE, raising=False)

    A.main(args)
    out = capsys.readouterr().out
    assert f"  > proposal: pending, {proposal['id']}, run_at 2026-12-09T12:00:00Z" in out
    assert "  > proposal: not_allowed: host ledger.example.test is not on the allow-list" in out
    assert "  > proposal: no_target: the asset file declares no target" in out

    A.main(args + ["--json"])
    listed = {entry["asset"]: entry["proposal"] for entry in json.loads(capsys.readouterr().out)["assets"]}
    assert listed["payments-api"]["state"] == "pending" and listed["payments-api"]["id"] == proposal["id"]
    A.main(args + ["--asset", "payments-api"])
    assert "  > proposal: pending" in capsys.readouterr().out

    A.main(args + ["--propose-dry-run"])
    dry = capsys.readouterr().out.splitlines()
    assert dry[0] == f"Scheduler: http://127.0.0.1:{fake.port}"
    [line] = [line for line in dry if line.startswith("payments-api: nothing to send: already proposed (sch_")]
    assert "posted once" in line
    body = json.loads(dry[dry.index(line) + 1])
    assert body == fake.posts()[0]
    assert "ledger: not proposed: not_allowed (host ledger.example.test is not on the allow-list)" in dry
    assert "plain: not proposed: no_target (the asset file declares no target)" in dry

    assert len(fake.calls()) == calls                   # not one request, whatever the flags
    assert kit.rows() == {KEY: "pending"} and state_before[:16] == kit.state_file.read_bytes()[:16]


def test_dry_run_with_the_integration_off_says_what_would_be_sent(tmp_path, capsys, monkeypatch):
    for name in (P.ENV_ENABLED, P.ENV_URL, P.ENV_TOKEN, P.ENV_TOKEN_FILE, P.ENV_SOURCE_NAME, P.ENV_TARGETS):
        monkeypatch.delenv(name, raising=False)
    vault = tmp_path / "vault"
    vault.mkdir()
    due_asset(vault)
    args = ["--vault", str(vault), "--db", str(tmp_path / "idx.sqlite")]
    A.main(args + ["--propose-dry-run"])
    out = capsys.readouterr().out
    assert out.startswith(f"The integration is off ({P.ENV_ENABLED} is not set)")
    assert "THE ALLOW-LIST IS EMPTY: nothing is proposed." in out
    assert "payments-api: not proposed: not_allowed (the allow-list is empty, so nothing is proposed)" in out

    allow(vault, "api.example.test")
    A.main(args + ["--propose-dry-run"])
    lines = capsys.readouterr().out.splitlines()
    body = json.loads(lines[lines.index("payments-api: would propose:") + 1])
    assert body["target"] == TARGET and body["schedule_kind"] == "once"
    assert body["dedupe_key"].startswith("source:payments-api:")

    A.main(args)                                        # the table says so too, for an asset with a target
    assert "  > proposal: disabled: the scheduler integration is off" in capsys.readouterr().out


def test_the_fake_scheduler_behaves_like_the_documented_api(fake):
    """The stand-in itself: validation, idempotence on the dedupe key, the minimal plan view,
    401 and 403. If this drifts from agent-smith, the tests above prove less than they say."""
    endpoint, token = P.Endpoint("http", "127.0.0.1", fake.port, ""), P.Secret(TOKEN)

    def post(**over):
        body = {"target": "https://a.test", "depth": "standard", "schedule_kind": "once",
                "run_at": "2027-03-21T02:00:00Z", "label": "release scan", "reason": "why", "dedupe_key": "k"}
        body.update(over)
        status, _, raw = P.call(endpoint, token, "POST", "/api/schedule", body)
        return status, json.loads(raw)

    status, created = post()
    assert status == 201 and created["id"].startswith("sch_") and created["status"] == "proposed"
    assert created["next_fire_at"].startswith("2027-03-21T02:00")
    assert post(label="again")[1]["id"] == created["id"] and len(fake.items) == 1
    assert post(dedupe_key="k2")[1]["id"] != created["id"]
    for bad in ({"target": ""}, {"target": "x" * 2049}, {"depth": "extreme"}, {"run_at": "not-a-date"},
                {"run_at": None}, {"schedule_kind": "sometimes"}, {"source": "unknown"}, {"client": "netscape"},
                {"model": "m" * 201}, {"scope": "not-a-list"}, {"scope": ["s"] * 129}, {"max_cost_usd": 0.01},
                {"max_time_minutes": True}, {"schedule_kind": "recurring", "recurrence": {"kind": "weekly"}},
                {"schedule_kind": "recurring", "recurrence": {"kind": "monthly", "time": "02:00", "day_of_month": 32}},
                {"schedule_kind": "recurring", "recurrence": {"kind": "cron", "cron": "* * *"}}):
        assert post(**bad) == (400, {"error": ERR_BAD_SCHEDULE}), bad
    assert post(depth="danger", dedupe_key="k3")[0] == 201            # the scheduler takes it; Source never sends it
    assert post(schedule_kind="recurring", dedupe_key="k4",
                recurrence={"kind": "weekly", "weekdays": ["mon"], "time": "02:00", "tz": "UTC"})[0] == 201

    assert post(reason="r" * 900, dedupe_key="k5")[0] == 201
    assert len(fake.items[post(reason="r" * 900, dedupe_key="k5")[1]["id"]]["reason"]) == 500

    status, _, raw = P.call(endpoint, token, "GET", "/api/schedule")
    listing = json.loads(raw)
    assert status == 200 and listing["plan"] == [] and len(listing["proposals"]) == 5
    assert all(tuple(item) == PROPOSAL_FIELDS for item in listing["proposals"])     # no dedupe_key in there
    assert listing["proposals"][0]["reason"] == "why" and listing["proposals"][0]["producer"] == "source"
    fake.accept(created["id"])
    listing = json.loads(P.call(endpoint, token, "GET", "/api/schedule")[2])
    assert listing["plan"] == [{"scheduled_for": "2027-03-21T02:00:00+00:00", "target": "https://a.test",
                                "depth": "standard", "label": "again", "status": "scheduled"}]
    assert tuple(listing["plan"][0]) == PLAN_FIELDS and len(listing["proposals"]) == 4
    fake.now = lambda: NOW + timedelta(days=200)                    # the plan is what is still to come
    assert json.loads(P.call(endpoint, token, "GET", "/api/schedule")[2])["plan"] == []
    fake.now = lambda: NOW - timedelta(days=200)                    # ... within 180 days
    assert json.loads(P.call(endpoint, token, "GET", "/api/schedule")[2])["plan"] == []
    fake.now = lambda: NOW

    # the hazard Source has to steer clear of: a POST under an existing key makes it a proposal again
    assert post(label="again")[1] == {"id": created["id"], "status": "proposed",
                                      "next_fire_at": "2027-03-21T02:00:00+00:00"}
    assert fake.items[created["id"]]["status"] == "proposed"
    fake.remove(created["id"])
    listing = json.loads(P.call(endpoint, token, "GET", "/api/schedule")[2])
    assert listing["plan"] == [] and len(listing["proposals"]) == 4
    post()
    assert fake.items[created["id"]]["status"] == "proposed"

    assert P.call(endpoint, token, "DELETE", f"/api/schedule/{created['id']}")[0] == 403
    assert P.call(endpoint, token, "GET", "/api/schedules")[0] == 403
    assert P.call(endpoint, P.Secret("revoked"), "GET", "/api/schedule")[0] == 401
    assert P.call(endpoint, P.Secret("revoked"), "POST", "/api/schedule", {})[0] == 401


# ───────────────────────────── failures of the POST itself ─────────────────────────────

def two_due(tmp_path, fake):
    kit = Kit(tmp_path, env_for(fake))
    allow(kit.vault, "*.example.test")
    for i in range(2):
        due_asset(kit.vault, f"asset-{i}", target=f"a{i}.example.test", repos=(f"acme/a{i}",))
    return kit


def states(kit):
    return [kit.block(f"asset-{i}")["state"] for i in range(2)]


@pytest.mark.parametrize("fault, kind, delay", [
    (("status", 503), "http_503", 30),
    (("status", 500), "http_500", 30),
    (("status", 429, (("Retry-After", "120"),)), "http_429", 120),
    (("status", 408), "http_408", 30),
    (("status", 302, (("Location", "http://127.0.0.1:1/api/schedule"),)), "redirect", 30),
])
def test_a_post_that_fails_backs_off_and_leaves_its_key_queued(tmp_path, fake, fault, kind, delay):
    """The read works and the proposal itself is what fails: not a refusal of that body, so no
    'rejected', no second POST in the cycle, and a back-off."""
    kit = two_due(tmp_path, fake)
    fake.fault, fake.fault_methods = fault, {"POST"}
    kit.cycle("asset-0")
    assert len(fake.calls("GET")) == 1 and len(fake.calls("POST")) == 1
    assert states(kit) == ["queued", "queued"]
    health = kit.health()
    assert health["last_error_class"] == kind and health["counts"]["rejected"] == 0 and health["halted"] is None
    assert health["backoff_until"] == (NOW + timedelta(seconds=delay)).isoformat(timespec="seconds")
    kit.later(seconds=delay - 1)
    kit.cycle("asset-0")
    assert len(fake.calls()) == 2                       # backing off: not even a read
    fake.fault = None
    kit.later(seconds=2)
    kit.cycle("asset-0")
    assert states(kit) == ["pending", "pending"] and len(fake.proposals()) == 2
    assert kit.health()["backoff_until"] is None


@pytest.mark.parametrize("status, kind", [(401, "unauthorized"), (403, "forbidden")])
def test_a_post_refused_for_the_token_stops_everything(tmp_path, fake, status, kind):
    kit = two_due(tmp_path, fake)
    fake.fault, fake.fault_methods = ("status", status), {"POST"}
    kit.cycle("asset-0")
    assert len(fake.calls("POST")) == 1 and states(kit) == ["queued", "queued"]
    health = kit.health()
    assert (health["halted"], health["last_error_class"], health["backoff_until"]) == (kind, kind, None)
    fake.fault = None
    for _ in range(3):
        kit.later(hours=2)
        kit.cycle("asset-0")
    assert len(fake.calls()) == 2 and fake.proposals() == []


def test_the_back_off_starts_over_after_a_cycle_that_worked(kit, fake):
    fake.fault = ("status", 503)
    kit.cycle()
    kit.later(seconds=31)
    kit.cycle()                                         # the second failure in a row: 60 s
    assert kit.health()["backoff_until"] == (kit.now + timedelta(seconds=60)).isoformat(timespec="seconds")
    kit.later(seconds=61)
    fake.fault = None
    assert kit.cycle()["state"] == "pending"
    kit.later(minutes=5)
    fake.fault = ("status", 503)
    kit.cycle()                                         # another incident, much later: 30 s again
    assert kit.health()["backoff_until"] == (kit.now + timedelta(seconds=30)).isoformat(timespec="seconds")


@pytest.mark.parametrize("part", ["head", "body"])
def test_an_answer_that_drips_in_byte_by_byte_ends_as_a_timeout(tmp_path, fake, part):
    """No single wait is long, so the socket timeout never fires: status line, headers or body
    arrive one byte at a time. The whole call has a deadline of three timeouts."""
    kit = Kit(tmp_path, env_for(fake), timeout=0.3)
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    fake.fault = ("drip", part, 0.05)
    started = time.monotonic()
    assert kit.cycle()["state"] == "queued"
    assert time.monotonic() - started < 3
    health = kit.health()
    assert health["last_error_class"] == "timeout" and health["backoff_until"] is not None
    fake.release.set()
    fake.fault = None
    kit.later(seconds=31)
    assert kit.cycle()["state"] == "pending"


def test_https_calls_verify_the_certificate_and_the_host_name(monkeypatch):
    seen = {}

    class Connection:
        sock = None

        def __init__(self, host, port, *, timeout, context):
            seen.update(host=host, port=port, context=context)

        def request(self, *args, **kwargs):
            raise P.ssl.SSLCertVerificationError("certificate verify failed")

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(P.http.client, "HTTPSConnection", Connection)
    endpoint = P.parse_endpoint("https://scheduler.example.test")
    with pytest.raises(P.CallFailed) as raised:
        P.call(endpoint, P.Secret(TOKEN), "GET", "/api/schedule", timeout=1)
    assert raised.value.kind == "tls" and TOKEN not in repr(raised.value)
    context = seen["context"]
    assert context.verify_mode == P.ssl.CERT_REQUIRED and context.check_hostname is True
    assert (seen["host"], seen["port"], seen["closed"]) == ("scheduler.example.test", 443, True)


# ───────────────────────────── the state file and the worker ─────────────────────────────

def test_nothing_is_sent_when_the_state_file_cannot_be_written(kit, fake, monkeypatch):
    """A proposal Source cannot remember is one it would make twice."""
    kit.report()

    def failing(work):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(kit.proposer, "_with_state", failing)
    kit.proposer.run_cycle(kit.integration.plan)
    assert fake.calls() == []
    health = kit.health()
    assert health["last_error_class"] == "state" and health["backoff_until"] is not None


def test_a_proposal_that_cannot_be_recorded_is_the_last_one_of_the_cycle(tmp_path, fake, monkeypatch):
    kit = two_due(tmp_path, fake)
    kit.report()
    real = kit.proposer._with_state

    def failing_after_a_post(work):
        if fake.calls("POST"):
            raise sqlite3.OperationalError("disk I/O error")
        return real(work)
    monkeypatch.setattr(kit.proposer, "_with_state", failing_after_a_post)
    kit.proposer.run_cycle(kit.integration.plan)
    assert len(fake.calls("POST")) == 1                 # the second asset has to wait
    assert kit.health()["last_error_class"] == "state"


def test_a_state_file_that_cannot_be_read_at_start_up_sends_nothing_and_forgets_nothing(kit, fake, monkeypatch):
    """Starting from an empty table next to a state file that holds records would propose again
    what the operator removed, and write over the record of it."""
    monkeypatch.setattr(A, "STATE_TIMEOUT_SECONDS", 0.05)
    proposal = kit.cycle()
    fake.remove(proposal["id"])
    for _ in range(2):
        kit.later(minutes=5)
        kit.cycle()
    assert kit.rows() == {KEY: "removed"}
    kit.integration.close()

    lock = sqlite3.connect(kit.state_file, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")                     # another process is busy with the file
    try:
        kit.start()
        calls = len(fake.calls())
        kit.later(minutes=5)
        kit.cycle()
        assert len(fake.calls()) == calls
        health = kit.health()
        assert health["last_error_class"] == "state" and health["backoff_until"] is not None
    finally:
        lock.execute("ROLLBACK")
        lock.close()
    for _ in range(3):
        kit.later(hours=2)
        assert kit.cycle()["state"] == "removed"
    assert len(fake.calls("POST")) == 1 and fake.items[proposal["id"]]["status"] == "archived"
    assert kit.rows() == {KEY: "removed"}


def test_records_belong_to_the_scheduler_they_were_made_on(tmp_path, fake):
    """Pointed at another scheduler, Source must not read 'that one does not list my proposal'
    as 'the operator removed it': the asset is still due and is proposed there."""
    other = FakeScheduler(tokens=(TOKEN,))
    other.now = lambda: NOW
    kit = Kit(tmp_path, env_for(fake))
    try:
        allow(kit.vault, "api.example.test")
        due_asset(kit.vault)
        first = kit.cycle()
        kit.integration.close()

        kit.env = env_for(other)
        kit.start()
        for _ in range(3):
            kit.later(minutes=5)
            second = kit.cycle()
        assert second["state"] == "pending" and second["id"] == other.proposals()[0]["id"] != first["id"]
        assert len(other.calls("POST")) == 1 and len(fake.calls("POST")) == 1
        kit.integration.close()

        kit.env = env_for(fake)                         # and back: what was known of the first one still is
        kit.start()
        kit.later(minutes=5)
        again = kit.cycle()
        assert (again["state"], again["id"]) == ("pending", first["id"])
        assert len(other.calls("POST")) == 1 and len(fake.calls("POST")) == 1

        # the command line shows the records of the configured scheduler, or of the only one there is
        assert P.stored_records(kit.vault, kit.db, P.parse_endpoint(other.url))[KEY]["sched_id"] == second["id"]
        assert P.stored_records(kit.vault, kit.db, P.parse_endpoint(fake.url))[KEY]["sched_id"] == first["id"]
        assert P.stored_records(kit.vault, kit.db) == {}
    finally:
        kit.integration.close()
        other.close()


@pytest.mark.parametrize("how", ["unreachable", "refused body"])
def test_a_proposal_that_was_never_confirmed_leaves_no_record_once_it_is_not_asked_for(tmp_path, fake, how):
    env = env_for(fake, **({P.ENV_SOURCE_NAME: "not-registered"} if how == "refused body" else {}))
    kit = Kit(tmp_path, env)
    allow(kit.vault, "api.example.test")
    due_asset(kit.vault)
    if how == "unreachable":
        fake.fault = ("status", 503)
    assert kit.cycle()["state"] == ("queued" if how == "unreachable" else "rejected")
    assert list(kit.rows()) == [KEY]
    due_asset(kit.vault, last_test=kit.now.date().isoformat())      # tested: the request is over
    kit.later(minutes=5)
    assert kit.cycle()["state"] == "not_requested"
    assert kit.rows() == {} and kit.health()["counts"] == {**{state: 0 for state in P.STATES}, "held": 0}


def test_cycles_are_at_least_the_minimum_gap_apart(kit, fake):
    """However often the plan changes (every GET /assets may bring a new one), the worker waits
    MIN_CYCLE_GAP_SECONDS after a cycle before the next."""
    proposer = P.Proposer(kit.config, kit.vault, kit.db, now=lambda: kit.now, clock=kit.clock,
                          log=kit.lines.append, start=False)
    plan = P.make_plan(kit.assets.refresh(), P.load_allow_list(kit.vault, kit.config))
    assert proposer._wait_locked() is None              # nothing was asked for yet
    proposer.submit(plan)
    assert proposer._wait_locked() <= 0                 # the first cycle is not delayed
    proposer.run_cycle(plan)
    proposer.submit(plan, timer=True)
    assert proposer._wait_locked() == P.MIN_CYCLE_GAP_SECONDS == 5.0
    kit.clock.advance(4)
    assert proposer._wait_locked() == 1.0
    kit.clock.advance(1)
    assert proposer._wait_locked() <= 0


def test_closing_the_service_stops_the_worker_thread(tmp_path, serve_http_module, fake):
    vault = tmp_path / "vault"
    vault.mkdir()
    allow(vault, "api.example.test")
    due_asset(vault)
    state = service_state(serve_http_module, tmp_path, P.Config.from_env(env_for(fake)))
    thread = state.scheduler.proposer._thread
    assert thread.is_alive() and wait_for(lambda: len(fake.proposals()) == 1)
    state.close()
    assert not thread.is_alive()


def test_get_assets_does_not_slow_down_with_the_number_of_stored_records(tmp_path):
    """The blocks are built in one pass over the records, not one pass per asset."""
    vault = tmp_path / "vault"
    vault.mkdir()
    allow(vault, "api.example.test")
    for i in range(300):
        due_asset(vault, f"asset-{i:03d}", target=None, repos=(f"acme/a{i}",))
    report = A.AssetService(vault, tmp_path / "idx.sqlite", now=lambda: NOW).refresh()
    plan = P.make_plan(report, P.load_allow_list(vault, P.Config()))

    class Counting(dict):
        passes = 0

        def values(self):
            Counting.passes += 1
            return super().values()

    records = Counting()
    for i in range(300):
        stamp = NOW.isoformat()
        record = P.Record(f"source:asset-{i:03d}:old", f"asset-{i:03d}", "old", P.WITHDRAWN, f"sch_{i}",
                          "2026-12-01T00:00:00Z", stamp, stamp, stamp, stamp, TARGET, "standard", "x", None, None)
        records[record.dedupe_key] = record.public()
    P.annotate(report, plan, records, P.Config(), NOW)
    assert Counting.passes == 1
    assert [entry["proposal"]["id"] for entry in report["assets"]] == [f"sch_{i}" for i in range(300)]
    assert {entry["proposal"]["state"] for entry in report["assets"]} == {"withdrawn"}


# ───────────────────────────── who may talk to the service ─────────────────────────────

def raw_request(base_url, method, path, headers, payload=None):
    """A request with exactly these headers (urllib would set Host itself): (status, JSON)."""
    import http.client
    from urllib.parse import urlsplit
    parts = urlsplit(base_url)
    con = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    try:
        body = None if payload is None else json.dumps(payload).encode()
        headers = dict(headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        con.request(method, path, body=body, headers=headers)
        response = con.getresponse()
        return response.status, json.loads(response.read().decode())
    finally:
        con.close()


def change_note():
    return {"notes": [{"id": "changes/pr-77", "title": "Change", "text": "Merged.", "repo": "acme/payments-api",
                       "change": "sensitive", "lines": 9000, "date": days_ago(1)}]}


def test_a_page_that_rebinds_its_name_to_this_machine_gets_nothing_and_proposes_nothing(
        tmp_path, serve_http_module, fake):
    """The service is unauthenticated on 127.0.0.1. A web page that points its own host name at
    127.0.0.1 is same-origin for the browser; its requests carry that name in the Host header."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "guide.md").write_text("# Guide\n\nAlpha note body.\n")
    allow(vault, "api.example.test")
    due_asset(vault, last_test=days_ago(10))            # tested ten days ago: asks for nothing
    state = service_state(serve_http_module, tmp_path, P.Config.from_env(env_for(fake)))
    with running_server(serve_http_module, state) as base_url:
        port = base_url.rsplit(":", 1)[1]
        page = {"Host": f"attacker.example:{port}", "Origin": f"http://attacker.example:{port}"}
        for method, path, payload in (("GET", "/health", None), ("GET", "/assets", None),
                                      ("GET", "/assets/payments-api", None), ("GET", "/list", None),
                                      ("GET", "/search?q=alpha&mode=keyword", None), ("POST", "/reindex", None),
                                      ("POST", "/ingest", change_note())):
            status, body = raw_request(base_url, method, path, page, payload)
            assert status == 403 and set(body) == {"error"}, (method, path)
            assert "api.example.test" not in json.dumps(body) and str(fake.port) not in json.dumps(body)
        for host in ("attacker.example", "127.0.0.1.attacker.example", "localhost.attacker.example:80", "[::2]"):
            assert raw_request(base_url, "GET", "/health", {"Host": host})[0] == 403
        assert not (vault / "changes").exists()

        for host in (f"127.0.0.1:{port}", f"localhost:{port}", "LocalHost", f"[::1]:{port}"):
            assert raw_request(base_url, "GET", "/health", {"Host": host})[0] == 200
        # under this machine's own name a page is still a page: no notes from a browser
        local = {"Host": f"127.0.0.1:{port}"}
        for marks in ({"Origin": f"http://127.0.0.1:{port}"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                      {"Sec-Fetch-Site": "same-site"}):
            assert raw_request(base_url, "POST", "/ingest", {**local, **marks}, change_note())[0] == 403
        _, listed = request_json(f"{base_url}/assets")
        assert listed["assets"][0]["proposal"]["state"] == "not_requested"
        time.sleep(0.2)
        assert fake.calls("POST") == []

        # the same note from a local client is taken, and does make the asset due
        status, _ = raw_request(base_url, "POST", "/ingest", {**local, "Sec-Fetch-Site": "none"}, change_note())
        assert status == 200 and wait_for(lambda: len(fake.proposals()) == 1)


def test_other_host_names_are_answered_only_when_the_operator_lists_them(tmp_path, serve_http_module):
    assert serve_http_module.extra_hosts({}) == ()
    names = serve_http_module.extra_hosts({serve_http_module.ALLOWED_HOSTS_ENV: " Source.internal , host.docker.internal,"})
    assert names == ("source.internal", "host.docker.internal")
    assert [serve_http_module.host_name(header) for header in
            ("Example.test:80", "example.test", "[::1]:7801", "[::1]", " 127.0.0.1:7801 ")] == [
                "example.test", "example.test", "[::1]", "[::1]", "127.0.0.1"]
    state = service_state(serve_http_module, tmp_path)
    server = serve_http_module.make_server(state, port=0, allowed_hosts=names)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        assert raw_request(base_url, "GET", "/health", {"Host": "source.internal:7801"})[0] == 200
        assert raw_request(base_url, "GET", "/health", {"Host": "other.internal:7801"})[0] == 403
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        state.close()
