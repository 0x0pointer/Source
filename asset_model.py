"""Asset risk model: a line-by-line Python port of the draft pentest scope questionnaire.

The original is a static HTML page whose <script id="model"> block defines MODEL and
assess(a). A verbatim copy of that block lives in tests/fixtures/calculator_model.js, and
tests/test_asset_model.py compares this module with it on several hundred answer sets
(tests/fixtures/calculator_golden.json, written by tests/make_calculator_golden.js).

Pure functions, no I/O. The output of assess() keeps the JavaScript field names (nfName,
baseTier, status.daysLeft, ...) and every sentence of the original, so the two can be
compared field by field. Two things differ from the JavaScript on purpose:

  * an answer that is missing or not one of the field's option ids raises ValueError. The
    JavaScript scores it as 0, as NaN or throws, depending on the field.
  * assess() takes an optional `clock` (see Clock). Without it the questionnaire's own
    evidence clock is used: confidence halves every half-life, which follows the declared
    release frequency. With it only the confidence and the days-left figure come from the
    caller; score, tier, flags, status and reasons run through the same code.

The weights and thresholds are expert judgement and have not been calibrated.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Callable, Mapping

MODEL = {
    "version": "0.1-draft",
    "groups": {
        "impact": ["cif", "data", "integrity", "blast"],
        "financial": ["fraud", "breach", "outage", "tamper", "aimisuse", "pivot"],
        "nonfin": ["customers", "reputation", "regulatory"],
        "exposure": ["reach", "hosting", "ai", "tech", "threat"],
        "change": ["velocity", "lastchange", "aicode"],
        "assurance": ["history", "gates", "findings", "detect"],
    },
    # field id -> label, the example answer the questionnaire loads ("def": an example, not a
    # default), and the options as [option id, label, weight]
    "fields": {
        "type": {"label": "Asset type", "def": "api", "opts": [
            ["web", "Web application", 0], ["api", "API or backend service", 0],
            ["mobile", "Mobile app", 0], ["infra", "Infrastructure or platform", 0],
            ["aisys", "AI system", 0], ["saas", "Third-party SaaS", 0]]},
        "agent": {"label": "AI agent testing for this asset", "def": "pilot", "opts": [
            ["pilot", "Pilot only, cannot carry assurance", 0], ["approved", "Approved for assurance", 1]]},
        "cif": {"label": "Supports a critical or important function (per function register)",
                "def": "direct", "opts": [
                    ["no", "No", 0], ["indirect", "Indirectly, as a dependency or shared platform", 3],
                    ["direct", "Yes, directly", 4]]},
        "data": {"label": "Most sensitive data handled", "def": "conf", "opts": [
            ["public", "Public", 0], ["internal", "Internal", 1],
            ["conf", "Confidential, including customer personal data", 3],
            ["secret", "Secret: credentials, keys, payment authentication data", 4]]},
        "integrity": {"label": "What the asset can change", "def": "pay", "opts": [
            ["read", "Nothing, read-only", 0], ["data", "Customer or internal records", 2],
            ["pay", "Payments, limits or entitlements", 4]]},
        "blast": {"label": "What depends on it", "def": "few", "opts": [
            ["none", "Nothing, standalone", 0], ["few", "A few other assets", 2],
            ["shared", "Many: identity, API gateway, CI/CD, secrets", 4]]},
        "fraud": {"label": "Unauthorised payments or fraud", "def": "b4", "opts": [
            ["none", "Not possible on this asset", 0], ["b1", "Below €100k", 1], ["b2", "Below €1M", 2],
            ["b3", "Below €10M", 3], ["b4", "€10M or more", 4]]},
        "breach": {"label": "Customer data breach", "def": "b3", "opts": [
            ["none", "Not possible on this asset", 0], ["b1", "Below €100k", 1], ["b2", "Below €1M", 2],
            ["b3", "Below €10M", 3], ["b4", "€10M or more", 4]]},
        "outage": {"label": "Outage or destruction of the service", "def": "b3", "opts": [
            ["none", "Not possible on this asset", 0], ["b1", "Below €100k", 1], ["b2", "Below €1M", 2],
            ["b3", "Below €10M", 3], ["b4", "€10M or more", 4]]},
        "tamper": {"label": "Manipulated balances, records or reports", "def": "b3", "opts": [
            ["none", "Not possible on this asset", 0], ["b1", "Below €100k", 1], ["b2", "Below €1M", 2],
            ["b3", "Below €10M", 3], ["b4", "€10M or more", 4]]},
        "aimisuse": {"label": "AI gives harmful output or takes unauthorised actions", "def": "b2", "opts": [
            ["none", "Not possible on this asset", 0], ["b1", "Below €100k", 1], ["b2", "Below €1M", 2],
            ["b3", "Below €10M", 3], ["b4", "€10M or more", 4]]},
        "pivot": {"label": "Stepping stone to other systems", "def": "b2", "opts": [
            ["none", "Not possible on this asset", 0], ["b1", "Below €100k", 1], ["b2", "Below €1M", 2],
            ["b3", "Below €10M", 3], ["b4", "€10M or more", 4]]},
        "customers": {"label": "Customers harmed in the worst scenario", "def": "c4", "opts": [
            ["c0", "None", 0], ["c1", "Below 1,000", 1], ["c2", "Below 10,000", 2],
            ["c3", "Below 100,000", 3], ["c4", "100,000 or more", 4]]},
        "reputation": {"label": "Reputational damage in the worst scenario", "def": "r3", "opts": [
            ["r0", "None", 0], ["r1", "Trade press or a few complaints", 1],
            ["r2", "National media for some days", 2],
            ["r3", "Sustained national coverage, customers leaving", 3],
            ["r4", "International coverage, loss of trust in the bank", 4]]},
        "regulatory": {"label": "Regulatory consequence in the worst scenario", "def": "g3", "opts": [
            ["g0", "None", 0], ["g1", "Internal reporting only", 1],
            ["g2", "Notification to supervisor or data protection authority", 2],
            ["g3", "Major incident report and supervisory follow-up", 3],
            ["g4", "Sanction, licence condition or capital add-on", 4]]},
        "reach": {"label": "Reachable from", "def": "inetauth", "opts": [
            ["isolated", "Isolated segment", 0], ["internal", "Internal network", 1],
            ["partner", "Partners or VPN", 2], ["inetauth", "Internet, behind authentication", 3],
            ["inetopen", "Internet, with unauthenticated surface", 4]]},
        "hosting": {"label": "Who runs it", "def": "cloud", "opts": [
            ["own", "In-house, own data centre", 0], ["cloud", "In-house, on public cloud", 1],
            ["managed", "Third party manages it", 2], ["saas", "SaaS, multi-tenant", 3]]},
        "ai": {"label": "AI in the asset", "def": "rag", "opts": [
            ["none", "None", 0], ["llm", "LLM feature, no tools, no internal data", 1],
            ["rag", "LLM with retrieval over internal or customer data", 3],
            ["agent", "Agent that calls tools or takes actions", 4]]},
        "tech": {"label": "Technology state", "def": "modern", "opts": [
            ["modern", "Supported, current stack", 0], ["mixed", "Some outdated components", 2],
            ["legacy", "Legacy or end-of-life components", 4]]},
        "threat": {"label": "Current threat against this asset", "def": "none", "opts": [
            ["none", "No specific threat known", 0],
            ["sector", "Technique or actor active against the sector", 2],
            ["stack", "Active exploitation of this technology or one of its components", 4]]},
        "velocity": {"label": "Release frequency", "def": "weekly", "opts": [
            ["rare", "Fewer than four a year", 0], ["monthly", "Monthly", 1], ["weekly", "Weekly", 3],
            ["daily", "Daily or continuous", 4]]},
        "lastchange": {"label": "Change since the last manual test", "def": "minor", "opts": [
            ["none", "None", 0], ["minor", "Minor functional changes", 1],
            ["sig", "Significant: authentication, authorisation, crypto, data flows, architecture", 4],
            ["new", "New asset, never tested", 4]]},
        "aicode": {"label": "AI-generated code in the asset", "def": "reviewed", "opts": [
            ["low", "Little or none", 0], ["reviewed", "Substantial, with human review", 2],
            ["unknown", "Unknown", 2], ["light", "Substantial, lightly reviewed or agent-written", 4]]},
        "history": {"label": "Findings in earlier pentests", "def": "medium", "opts": [
            ["nohist", "No test history", 0],
            ["clean2", "None or low only, in two or more full-scope tests", 0],
            ["clean1", "None or low only, in one full-scope test", 0], ["medium", "Medium findings", 0],
            ["high", "High or critical findings", 0],
            ["repeat", "High findings of the same kind came back", 0]]},
        "gates": {"label": "Pipeline gates: SAST, DAST, SCA, secrets, IaC", "def": "all", "opts": [
            ["none", "None", 0], ["partial", "Some, or not blocking", 0.4],
            ["all", "All five, mandatory and blocking", 1]]},
        "findings": {"label": "Open findings", "def": "clean", "opts": [
            ["high", "High or critical open past deadline", 0], ["medium", "Medium findings past deadline", 0.5],
            ["clean", "Nothing past deadline", 1]]},
        "detect": {"label": "Detection coverage", "def": "partial", "opts": [
            ["none", "No SOC use cases for this asset", 0], ["partial", "Use cases exist, not validated", 0.5],
            ["valid", "Validated in a purple-team exercise", 1]]},
    },
}

FIELDS = tuple(MODEL["fields"])
OPTIONS = {f: tuple(opt[0] for opt in spec["opts"]) for f, spec in MODEL["fields"].items()}
_WEIGHTS = {f: {opt[0]: opt[2] for opt in spec["opts"]} for f, spec in MODEL["fields"].items()}

TIER_NAMES = {1: "Tier 1 Expert-led", 2: "Tier 2 Hybrid", 3: "Tier 3 Automated-first", 4: "Tier 4 Baseline"}
TIER_THRESHOLDS = {1: 0.5, 2: 0.35, 3: 0.2}        # test-due when confidence is below this
VELOCITY_HALF_LIFE = {"rare": 540, "monthly": 365, "weekly": 180, "daily": 120}   # days
INTERNET_FACTOR = 0.75       # an internet-reachable asset loses test evidence a quarter faster
INTERNET_REACH = 3           # reach weight from which the asset counts as internet-reachable
SIG_CONFIDENCE_CAP = 0.25    # a significant change caps evidence confidence here
WATCH_DAYS = 30              # "Drifting" when test-due within this many days
# history -> [likelihood multiplier, half-life multiplier]
HISTORY_MULTIPLIERS = {"nohist": [1, 1], "clean2": [0.85, 2], "clean1": [0.93, 1.4],
                       "medium": [1, 1], "high": [1.1, 0.7], "repeat": [1.2, 0.5]}
LN2 = math.log(2)

_DECIMAL = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*(?:[eE][+-]?[0-9]+)?|\.[0-9]+(?:[eE][+-]?[0-9]+)?)\Z")
_RADIX = re.compile(r"0(?:[xX][0-9a-fA-F]+|[oO][0-7]+|[bB][01]+)\Z")
# what JavaScript trims before reading a number: its WhiteSpace and LineTerminator sets, which
# are not Python's (str.strip() also drops U+001C to U+001F and U+0085, and keeps U+FEFF)
_JS_SPACE = ("\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
             "\u2028\u2029\u202f\u205f\u3000\ufeff")


@dataclass(frozen=True)
class Clock:
    """An evidence clock supplied by the caller instead of the questionnaire's own.

    confidence   0..1, before the model's own rules for a new asset (0) and a significant
                 change (at most SIG_CONFIDENCE_CAP) are applied
    days_left    threshold -> days until confidence reaches it; asked for tiers 1 to 3 only
    half_life    days, or None when the clock has no single half-life"""
    confidence: float
    days_left: Callable[[float], float]
    half_life: float | None = None


def js_round(x: float):
    """JavaScript Math.round: halves go up (2.5 -> 3, -2.5 -> -2). Python's round() sends
    them to the even neighbour. Infinities and NaN pass through; otherwise an int."""
    if math.isnan(x) or math.isinf(x):
        return x
    low = math.floor(x)
    return low + 1 if x - low >= 0.5 else low


def js_number(value) -> float:
    """JavaScript Number(value) for the kinds of value an answer set can hold: None (null or
    undefined), booleans, numbers, strings and lists (arrays). Anything else is NaN."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, (list, tuple)):
        # an array is read as its elements joined by commas: [] is "", [x] is String(x)
        if len(value) != 1:
            return math.nan if value else 0
        only = value[0]
        return math.nan if isinstance(only, bool) else js_number(only)
    if not isinstance(value, str):
        return math.nan
    text = value.strip(_JS_SPACE)
    if not text:
        return 0
    if _DECIMAL.match(text):
        return float(text)
    if _RADIX.match(text):
        return int(text, 0)
    if text in ("Infinity", "+Infinity"):
        return math.inf
    return -math.inf if text == "-Infinity" else math.nan


def val(field: str, option: str):
    """The weight of one of a field's options."""
    return _WEIGHTS[field][option]


def combine(values) -> float:
    """Group score, 0 to 1: 0.6 x worst answer + 0.4 x average."""
    m, s = max(values), 0
    for v in values:
        s += v
    return (0.6 * m + 0.4 * s / len(values)) / 4


def answer_problems(answers: Mapping) -> list[str]:
    """Why `answers` cannot be scored: one sentence per missing or unknown answer."""
    problems = []
    missing = [f for f in FIELDS if answers.get(f) is None]
    if missing:
        problems.append("missing answers: " + ", ".join(missing))
    for f in FIELDS:
        value = answers.get(f)
        if value is not None and (not isinstance(value, str) or value not in _WEIGHTS[f]):
            problems.append(f"{f}: {value!r} is not one of {', '.join(OPTIONS[f])}")
    return problems


def history_multipliers(lastchange: str, history: str) -> list:
    """[likelihood multiplier, half-life multiplier] for a findings history. A clean history
    counts for nothing once the asset is new or has changed significantly."""
    hist_void = lastchange in ("sig", "new") and history not in ("nohist", "medium")
    return [1, 1] if hist_void and history in ("clean1", "clean2") else HISTORY_MULTIPLIERS[history]


def is_internet(reach: str) -> bool:
    return val("reach", reach) >= INTERNET_REACH


def assess(a: Mapping, clock: Clock | None = None) -> dict:
    """Score one asset. `a` maps every field id to one of its option ids, plus "days": days
    since the last test evidence. Raises ValueError if an answer is missing or unknown."""
    problems = answer_problems(a)
    if problems:
        raise ValueError("; ".join(problems))
    g = MODEL["groups"]
    n = {f: val(f, a[f]) for f in FIELDS}
    Itech = combine([n[f] for f in g["impact"]])
    biz = sorted((n[f] for f in g["financial"] + g["nonfin"]), reverse=True)
    F = (0.6 * biz[0] + 0.4 * (biz[0] + biz[1] + biz[2]) / 3) / 4
    NF = max(n["customers"], n["reputation"], n["regulatory"])
    nfName = "None" if NF == 0 else (
        "Customer harm" if n["customers"] == NF else "Reputational" if n["reputation"] == NF else "Regulatory"
    ) + ", level " + str(NF) + " of 4"
    I = 0.5 * Itech + 0.5 * F  # noqa: E741  (the model's own name for impact)
    worst = max(n["fraud"], n["breach"], n["outage"], n["tamper"], n["aimisuse"], n["pivot"])
    bandName = ["No scenario possible", "Below €100k", "Below €1M", "Below €10M", "€10M or more"][worst]
    mid = [0, 0.03, 0.3, 3, 30][worst]
    E = combine([n[f] for f in g["exposure"]])
    C = combine([n[f] for f in g["change"]])
    histVoid = a["lastchange"] in ("sig", "new") and a["history"] not in ("nohist", "medium")
    hm = history_multipliers(a["lastchange"], a["history"])
    L = min(1, (0.65 * E + 0.35 * C) * hm[0])
    blocked = a["findings"] == "high"
    days = js_number(a.get("days"))
    days = max(0, 0 if math.isnan(days) else days)

    if clock is None:
        hl = VELOCITY_HALF_LIFE[a["velocity"]] * (INTERNET_FACTOR if n["reach"] >= INTERNET_REACH else 1) * hm[1]
        raw_conf = math.pow(0.5, days / hl)
        halfLife = js_round(hl)

        def days_left(threshold):
            return js_round(hl * math.log(1 / threshold) / LN2 - days)
    else:
        raw_conf, halfLife, days_left = clock.confidence, clock.half_life, clock.days_left
        if halfLife is not None:
            halfLife = js_round(halfLife)

    conf = 0 if a["lastchange"] == "new" else raw_conf
    if a["lastchange"] == "sig":
        conf = min(conf, SIG_CONFIDENCE_CAP)
    A = 0 if blocked else (n["gates"] + conf + n["findings"] + n["detect"]) / 4
    credit = 0.30 * A

    def sc(likelihood):
        return js_round(100 * math.sqrt((0.1 + 0.9 * I) * (0.1 + 0.9 * likelihood)))

    inherent, score = sc(L), sc(L * (1 - credit))
    base = 1 if score >= 70 else 2 if score >= 50 else 3 if score >= 30 else 4
    tier, floors, flags = base, [], []
    cif, inet, agentOK = n["cif"] >= 3, n["reach"] >= INTERNET_REACH, a["agent"] == "approved"

    def raise_to(t, why):   # rules can only raise a tier (a lower number), never lower it
        nonlocal tier
        if t < tier:
            tier = t
        if t < base or t == tier:
            floors.append(why)

    if cif and base > 2:
        raise_to(2, "Supports a critical or important function: at least Tier 2.")
    if a["cif"] == "direct" and inet and base > 1:
        raise_to(1, "Direct CIF that is reachable from the internet: Tier 1.")
    if a["data"] == "secret" and inet and base > 2:
        raise_to(2, "Secret data reachable from the internet: at least Tier 2.")
    if a["ai"] == "agent" and base > 2:
        raise_to(2, "Agent that takes actions: at least Tier 2.")
    if a["reach"] == "inetopen" and base > 3:
        raise_to(3, "Unauthenticated internet surface: at least Tier 3.")

    if a["integrity"] == "pay" and a["fraud"] == "none":
        flags.append("The asset can change payments, yet fraud is marked not possible. Record why, or correct it.")
    if a["integrity"] != "pay" and a["fraud"] != "none":
        flags.append("A fraud loss is entered, yet the asset cannot change payments. Record the attack path that makes it possible.")
    if n["data"] >= 3 and a["breach"] == "none":
        flags.append("The asset holds confidential data, yet a data breach is marked not possible. Record why, or correct it.")
    if cif and a["outage"] == "none":
        flags.append("The asset supports a CIF, yet an outage is marked not possible. Record why, or correct it.")
    if a["blast"] == "shared" and a["pivot"] == "none":
        flags.append("Many assets depend on this one, yet it is marked as no stepping stone. Record why, or correct it.")
    if n["ai"] >= 1 and a["aimisuse"] == "none":
        flags.append("The asset contains AI, yet AI misuse is marked not possible. Record why, or correct it.")
    if n["ai"] == 0 and a["aimisuse"] != "none":
        flags.append("An AI misuse loss is entered, yet the asset is marked as having no AI. Correct one of the two.")
    if n["integrity"] >= 2 and a["tamper"] == "none":
        flags.append("The asset can change records, yet manipulation is marked not possible. Record why, or correct it.")
    if n["data"] >= 3 and n["reach"] >= 3 and n["reputation"] <= 1:
        flags.append("Confidential data on an internet-reachable asset with little or no reputational damage. Check that rating.")
    if n["data"] >= 3 and a["breach"] != "none" and n["customers"] == 0:
        flags.append("A customer data breach is possible, yet no customers are marked as harmed. Check that rating.")
    if n["customers"] >= 3 and n["regulatory"] <= 1:
        flags.append("Many customers harmed with little or no regulatory consequence. Check that rating.")
    if histVoid and a["history"] in ("clean1", "clean2"):
        flags.append("The clean history is ignored: the asset is new or changed significantly, so earlier results say little about it.")
    if a["history"] in ("clean1", "clean2") and a["aicode"] == "light":
        flags.append("Clean history, yet much of the code is now AI-written with light review. Earlier results may not describe the current code.")
    if a["history"] == "repeat":
        flags.append("The same kind of high finding came back. Treat it as a root-cause problem in the team or design, and test more often until it stops.")
    if worst == 0:
        flags.append("No loss scenario is marked possible. The loss-weighted priority is zero.")
    if blocked:
        flags.append("High or critical findings are past deadline. Assurance credit is removed and a retest is required when they are fixed.")
    if a["lastchange"] == "new":
        flags.append("New asset: full manual pentest before go-live, whatever the tier. The tier sets what happens after that.")
    if a["lastchange"] == "sig":
        flags.append("Significant change: delta test on the changed components"
                     + (" before release." if tier <= 2 else " within 30 days of release."))
    if n["hosting"] >= 2:
        flags.append("Run by a third party: confirm the contract gives a right to test before scoping.")
    if a["aicode"] == "unknown":
        flags.append("AI-generated code share is unknown. It is scored as substantial; measure it.")
    if tier <= 3 and not agentOK and tier > 1:
        flags.append("Agent testing is pilot-only, so this tier is delivered with human effort for now.")

    thr, reasons, pct = TIER_THRESHOLDS.get(tier, 0), [], js_round(conf * 100)
    if a["lastchange"] == "new":
        reasons.append("New asset with no test evidence.")
    if a["lastchange"] == "sig":
        reasons.append("A significant change has invalidated most of the earlier evidence.")
    if tier <= 3 and a["lastchange"] != "new" and conf < thr:
        reasons.append("Evidence confidence is " + str(pct) + "%, below the " + str(js_round(thr * 100))
                       + "% this tier needs.")
    yp = False   # the questionnaire's "12-month pentest backstop" policy switch, which it leaves off
    if cif and yp and days > 365:
        reasons.append("More than 12 months since the last pentest on an asset supporting a CIF, which the chosen policy does not allow.")
    if a["threat"] == "stack" and a["lastchange"] != "new" and days > 30:
        reasons.append("This technology is being actively exploited and the last test is more than 30 days old.")
    daysLeft = days_left(thr) if tier <= 3 else math.inf
    if cif and yp:
        daysLeft = min(daysLeft, 365 - js_round(days))
    state = "due" if reasons else "baseline" if tier == 4 else "watch" if daysLeft <= WATCH_DAYS else "assured"
    status = {
        "state": state,
        "label": {"due": "Test now", "watch": "Drifting", "assured": "Assured", "baseline": "Baseline"}[state],
        "reasons": reasons, "conf": conf, "halfLife": halfLife, "daysLeft": daysLeft, "threshold": thr,
        "rule": "No test evidence is required. Only a trigger makes this asset test-due." if tier == 4
                else "Test-due when evidence confidence drops below " + str(js_round(thr * 100))
                     + "%, or when a trigger fires."
                     + (" Policy backstop: never more than 12 months without a pentest." if cif and yp else ""),
    }
    plan = {}
    if tier == 1:
        plan["method"] = "Manual pentest by senior testers with source and design access." + (
            " Agent runs first for breadth and regression; testers spend their time on logic, authorisation and chaining."
            if agentOK else " Agent may run alongside as a pilot, its results are not counted as assurance.")
        plan["interval"] = "12 months at most."
        plan["between"] = (("Agent test on every release, findings validated by a tester." if agentOK
                            else "DAST on every release and a delta test on each significant change.")
                           if inet else "Delta test on each significant change.")
    elif tier == 2:
        plan["method"] = ("Agent-led test. A tester validates every finding and tests business logic and authorisation by hand."
                          if agentOK else
                          "Time-boxed manual pentest limited to the modules below. Switches to agent-led once agent testing is approved.")
        plan["interval"] = "12 months at most." if cif else "18 months at most."
        plan["between"] = "Delta test on each significant change." + (
            " Agent test on every release." if inet and agentOK else "")
    elif tier == 3:
        plan["method"] = ("Agent test with human review of every high finding and a sample of the rest."
                          if agentOK else "Authenticated automated scan plus a time-boxed manual check.")
        plan["interval"] = ("Automated test every 12 months. Manual test only on a trigger."
                            if agentOK else "Automated scan every 12 months, manual check every 24 months.")
        plan["between"] = "Pipeline gates. Delta test on a significant change."
    else:
        plan["method"] = "No scheduled pentest. Pipeline gates and vulnerability scanning carry the assurance."
        plan["interval"] = "None. Tested only when a trigger fires."
        plan["between"] = "Pipeline gates and scanning."
    plan["env"] = ("Production-like acceptance environment with production configuration. Exposed surface is also checked in production."
                   if tier <= 2 else "Acceptance environment.")

    badHist, drivers = a["history"] in ("high", "repeat"), []
    if a["cif"] == "direct":
        drivers.append("Critical function: scenario-based pentest by senior testers against the loss scenarios rated highest.")
    if badHist:
        drivers.append("Past vulnerabilities: regression pentest on the weakness classes found before"
                       + (", plus a root-cause review with the team." if a["history"] == "repeat" else "."))
    if n["ai"] >= 1:
        drivers.append("AI in the asset: AI red-team test" + (
            " covering tool abuse and the privileges of the agent." if a["ai"] == "agent"
            else " covering data leakage through retrieval." if a["ai"] == "rag"
            else " covering prompt injection and output handling."))
    if a["lastchange"] == "new":
        drivers.append("New asset: full pentest before go-live.")
    if a["lastchange"] == "sig":
        drivers.append("Significant change: delta pentest on the changed components.")
    if a["velocity"] in ("weekly", "daily"):
        drivers.append("Frequent releases: test of changed components on each release, automated once agent testing is approved.")
    if a["threat"] == "stack":
        drivers.append("Active exploitation of this technology: targeted test for that weakness within days.")
    if a["threat"] == "sector":
        drivers.append("Threat active in the sector: threat-led test that replays the technique in use.")
    if a["tech"] == "legacy":
        drivers.append("End-of-life components: test of the known weaknesses and the controls that compensate for them.")
    if inet:
        drivers.append("Internet exposure: recurring test of the external attack surface, automated.")
    quiet = (a["velocity"] == "rare" and a["lastchange"] == "none" and not badHist and n["ai"] == 0
             and a["threat"] == "none" and not inet and a["cif"] != "direct" and a["tech"] != "legacy")
    parked, light = quiet and (not cif or not yp) and tier <= 3, quiet and cif and yp
    if parked:
        status["state"] = "parked"
        status["label"] = "No pentest"
        status["reasons"] = []
        status["rule"] = "No pentest while the asset stays unchanged. A release, a new threat, a new AI feature or new exposure brings it back."
        plan["method"] = "No pentest. Vulnerability scanning and monitoring of components carry the assurance."
        plan["between"] = "Scanning, and a watch on its components for newly exploited vulnerabilities."
        plan["env"] = "Not applicable."
        flags = [x for x in flags if not x.startswith("Agent testing is pilot-only")]
    elif light:
        plan["method"] = "No manual pentest while the asset stays unchanged. One automated test a year, reviewed by a tester, to meet the yearly duty for assets supporting a CIF."
    if quiet and (a["tech"] != "modern" or a["gates"] == "none"):
        flags.append("Unchanged does not mean safe. Old components collect known vulnerabilities, so skipping the pentest depends on scanning and component monitoring being in place.")
    if cif and not yp and parked and (n["integrity"] >= 4 or n["data"] >= 4):
        flags.append("Scanning alone finds no authorisation or business logic flaws, and this asset handles payments or secrets. Record why no pentest is acceptable.")
    if not drivers:
        drivers.append("No threat driver is active for this asset." if quiet
                       else "No specific driver. Testing follows the score and the evidence clock.")
    oblig = []
    if cif:
        oblig.append("An appropriate test at least once a year (DORA Art. 24(6)). Met by the vulnerability scanning that always runs. Keep the scan evidence for this asset, because it carries the duty.")
        oblig.append("Automated vulnerability scanning at least weekly (Delegated Regulation 2024/1774 Art. 10).")
        oblig.append("Candidate for TLPT scope, which runs on live production (DORA Art. 26).")
        oblig.append("Testers must be independent of the team that builds and runs the asset (DORA Art. 24(4)).")
    else:
        oblig.append("No DORA yearly floor. The risk-based interval applies, and scanning frequency follows the asset classification.")

    objectives = []
    objText = {
        "fraud": "Show whether an attacker can move money or change limits without authorisation.",
        "breach": "Show whether an attacker can extract customer data in bulk.",
        "outage": "Show whether an attacker can stop or destroy the service, without doing it.",
        "pivot": "Show which other systems an attacker reaches from this asset.",
        "tamper": "Show whether an attacker can alter balances, records or reports without being detected.",
        "aimisuse": "Show whether the AI can be driven to take unauthorised actions or give harmful output to customers.",
    }
    if tier <= 3:
        for f in g["financial"]:
            if n[f] >= 3:
                objectives.append(objText[f])
        if not objectives:
            top = sorted(g["financial"], key=lambda f: -n[f])[0]   # stable: the first of the highest
            if n[top] > 0:
                objectives.append(objText[top])
    Lres = L * (1 - credit)
    index = mid * (0.1 + 0.9 * Lres)
    scope = []
    if tier == 4:
        scope.append("No manual scope. Pipeline gates and scanning apply.")
    else:
        scope.append("Authentication, session handling and access control, horizontal and vertical.")
        byType = {
            "web": "Injection, client-side flaws and server-side request handling.",
            "api": "Object-level and function-level authorisation on every endpoint, mass assignment, rate limits.",
            "mobile": "Client storage, certificate pinning, and the API behind the app.",
            "infra": "Configuration, segmentation, privileged access paths, secrets handling.",
            "aisys": "Model and data supply chain, guardrail bypass, logging of prompts and outputs.",
            "saas": "Tenant configuration, SSO and provisioning, integration credentials.",
        }
        scope.append(byType[a["type"]])
        if a["integrity"] == "pay":
            scope.append("Payment and entitlement logic by hand: limit bypass, four-eyes bypass, replay, race conditions.")
        if n["data"] >= 3:
            scope.append("Data extraction paths: bulk export, direct object references, logs, backups.")
        if inet:
            scope.append("External attack surface: exposed hosts, forgotten endpoints, credential stuffing resistance.")
        if a["blast"] == "shared":
            scope.append("Lateral movement: what an attacker reaches from here, trust relationships, shared secrets.")
        if n["ai"] >= 1:
            scope.append("Prompt injection, direct and indirect, and unsafe handling of model output.")
        if n["ai"] >= 3:
            scope.append("Retrieval layer: data leaking across users and entitlements.")
        if a["ai"] == "agent":
            scope.append("Tool and MCP abuse, excessive agency, privileges of the agent identity, bypass of human approval.")
        if n["aicode"] >= 2:
            scope.append("Code review of AI-generated changes in authorisation, crypto and input handling.")
        if n["hosting"] >= 2:
            scope.append("Third party: if there is no right to test, review the provider's independent test evidence and test your own configuration and integration points.")
        if a["tech"] == "legacy":
            scope.append("Known-vulnerable components and the compensating controls around them.")
        if a["lastchange"] == "sig":
            scope.append("Delta scope: the changed components and everything that trusts them.")
        if tier <= 2 and n["detect"] < 1:
            scope.append("Detection check: confirm the SOC sees the test activity.")
    if parked:
        scope = ["No manual scope while the asset stays unchanged."]
        objectives = []
    triggers = [
        "Significant change to authentication, authorisation, crypto, data flows or architecture",
        "Reachability increases, for example internal to internet",
        "New AI capability, especially tool access",
        "Incident, or threat intelligence naming this stack",
        "Critical vulnerability with a public exploit in a component",
        "Operation moves to a third party",
    ]
    return {"drivers": drivers, "nfName": nfName, "status": status, "days": days, "I": I, "Itech": Itech,
            "F": F, "bandName": bandName, "index": index, "objectives": objectives, "E": E, "C": C, "L": L,
            "A": A, "credit": credit, "inherent": inherent, "score": score, "baseTier": base, "tier": tier,
            "tierName": TIER_NAMES[tier], "floors": floors, "flags": flags, "plan": plan, "oblig": oblig,
            "scope": scope, "triggers": triggers, "cif": cif}
