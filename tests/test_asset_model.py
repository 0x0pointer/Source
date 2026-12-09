import json
import math
from collections import Counter
from pathlib import Path

import pytest

import asset_model as M

GOLDEN = Path(__file__).parent / "fixtures" / "calculator_golden.json"
SPECIAL = {"Infinity": math.inf, "-Infinity": -math.inf, "NaN": math.nan}
TOLERANCE = 1e-9


@pytest.fixture(scope="module")
def golden():
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


def decode(value, strings):
    """Undo the fixture's encoding: "~N" is strings[N], other strings are non-finite numbers."""
    if isinstance(value, str):
        return strings[int(value[1:])] if value.startswith("~") else SPECIAL[value]
    if isinstance(value, list):
        return [decode(item, strings) for item in value]
    if isinstance(value, dict):
        return {key: decode(item, strings) for key, item in value.items()}
    return value


def answers_of(case, fields):
    answers = dict(zip(fields, case["a"]))
    if len(case["a"]) > len(fields):
        answers["days"] = case["a"][len(fields)]
    return answers


def differences(expected, actual, where="r"):
    """Every place where the Python output is not the JavaScript output."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict) or list(expected) != list(actual):
            return [f"{where}: keys {list(expected)} != {list(actual) if isinstance(actual, dict) else actual!r}"]
        return [d for key in expected for d in differences(expected[key], actual[key], f"{where}.{key}")]
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            return [f"{where}: {expected!r} != {actual!r}"]
        return [d for i, (e, a) in enumerate(zip(expected, actual)) for d in differences(e, a, f"{where}[{i}]")]
    if isinstance(expected, bool) or isinstance(actual, bool) or isinstance(expected, str):
        return [] if type(expected) is type(actual) and expected == actual else [f"{where}: {expected!r} != {actual!r}"]
    if expected is None:
        return [] if actual is None else [f"{where}: None != {actual!r}"]
    if not isinstance(actual, (int, float)):
        return [f"{where}: {expected!r} != {actual!r}"]
    if math.isnan(expected) or math.isinf(expected) or math.isinf(actual) or math.isnan(actual):
        same = (math.isnan(expected) and math.isnan(actual)) or expected == actual
        return [] if same else [f"{where}: {expected!r} != {actual!r}"]
    return [] if abs(expected - actual) <= TOLERANCE else [f"{where}: {expected!r} != {actual!r}"]


# ───────────────────────────── the port against the original ─────────────────────────────

def test_python_model_tables_equal_the_javascript_ones(golden):
    assert M.MODEL == golden["model"]
    assert list(M.FIELDS) == golden["fields"]
    assert list(M.MODEL["fields"]) == golden["fields"]     # same field order as well
    for name, group in golden["model"]["groups"].items():
        assert M.MODEL["groups"][name] == group


def test_every_golden_case_matches_the_javascript_output_field_by_field(golden):
    strings, fields = golden["strings"], golden["fields"]
    assert len(golden["cases"]) >= 500
    failures = []
    for number, case in enumerate(golden["cases"]):
        answers = answers_of(case, fields)
        diffs = differences(decode(case["r"], strings), M.assess(answers))
        if diffs:
            failures.append(f"case {number} {answers}: " + "; ".join(diffs[:5]))
    assert not failures, f"{len(failures)} cases differ:\n" + "\n".join(failures[:10])


def test_golden_set_covers_every_option_tier_state_and_infinity(golden):
    strings, fields = golden["strings"], golden["fields"]
    seen = {field: set() for field in fields}
    tiers, states, base_differs, infinite = Counter(), Counter(), 0, 0
    for case in golden["cases"]:
        for field, option in zip(fields, case["a"]):
            seen[field].add(option)
        out = decode(case["r"], strings)
        tiers[out["tier"]] += 1
        states[out["status"]["state"]] += 1
        base_differs += out["tier"] != out["baseTier"]
        infinite += out["status"]["daysLeft"] == math.inf
    assert {field: sorted(options) for field, options in seen.items()} == {
        field: sorted(M.OPTIONS[field]) for field in fields}
    assert set(tiers) == {1, 2, 3, 4}
    assert set(states) == {"due", "watch", "assured", "baseline", "parked"}
    assert min(tiers.values()) >= 10 and min(states.values()) >= 10
    assert base_differs > 20 and infinite >= 10     # tier raised by a rule; Tier 4 never runs out


def test_example_asset_numbers(golden):
    answers = {field: spec["def"] for field, spec in M.MODEL["fields"].items()}
    out = M.assess({**answers, "days": 90})
    assert (out["tier"], out["score"], out["inherent"]) == (1, 70, 79)
    assert out["status"]["state"] == "assured" and out["status"]["label"] == "Assured"
    assert out["status"]["halfLife"] == 135 and out["status"]["daysLeft"] == 45
    assert out["status"]["conf"] == pytest.approx(0.5 ** (90 / 135))
    assert out["tierName"] == "Tier 1 Expert-led"


# ───────────────────────────── JavaScript semantics ─────────────────────────────

@pytest.mark.parametrize("value, expected", [
    (0.5, 1), (1.5, 2), (2.5, 3), (-0.5, 0), (-1.5, -1), (-2.5, -2), (2.4999, 2), (-2.5001, -3),
    (0.49999999999999994, 0), (3, 3), (62.5, 63), (1e21, 1e21),
])
def test_js_round_rounds_halves_up_unlike_python_round(value, expected):
    assert M.js_round(value) == expected
    assert isinstance(M.js_round(value), int)


def test_js_round_keeps_infinity_and_nan():
    assert M.js_round(math.inf) == math.inf and M.js_round(-math.inf) == -math.inf
    assert math.isnan(M.js_round(math.nan))
    assert round(2.5) == 2 and M.js_round(2.5) == 3      # the reason js_round exists


@pytest.mark.parametrize("value, expected", [
    (None, 0), ("", 0), ("  ", 0), ("90", 90), (" 30 ", 30), ("12.5", 12.5), ("1e3", 1000), (".5", 0.5),
    ("5.", 5), ("0x10", 16), ("0b11", 3), ("-7", -7), ("+7", 7), (True, 1), (False, 0), (12, 12),
    ("Infinity", math.inf), ("-Infinity", -math.inf),
    # JavaScript's white space, not Python's: a BOM and a no-break space are trimmed
    ("\ufeff12", 12), ("\xa045\u2028", 45), ("\u3000 7\t", 7),
    # an array is its elements joined by commas
    ([], 0), ([5], 5), (["7"], 7), ([None], 0), ([[5]], 5), ([" 12 "], 12),
])
def test_js_number_matches_javascript_number(value, expected):
    assert M.js_number(value) == expected


@pytest.mark.parametrize("value", [
    "abc", "inf", "nan", "1_000", "12 days", "0x", "--1", {},
    "\u0661\u0662\u0663", "\uff11\uff12",      # Arabic-Indic and fullwidth digits: float() would read them
    "12\x1c", "\x1f12", "\x8512",               # white space to str.strip(), not to JavaScript
    [1, 2], [True], ["x"], [{}],
])
def test_js_number_gives_nan_where_javascript_does(value):
    assert math.isnan(M.js_number(value))


def test_days_follow_number_or_zero_and_never_go_below_zero():
    answers = {field: spec["def"] for field, spec in M.MODEL["fields"].items()}
    for raw, days in [("abc", 0), (None, 0), (-5, 0), ("12.5", 12.5), (True, 1), (math.nan, 0),
                      ("\u0661\u0662\u0663", 0), ("12\x1c", 0), ("\ufeff12", 12), ([5], 5), ([], 0)]:
        assert M.assess({**answers, "days": raw})["days"] == days
    assert M.assess(answers)["days"] == 0     # no "days" at all


def test_tier_four_never_runs_out_of_days(golden):
    lowest = {field: options[0] for field, options in M.OPTIONS.items()}
    out = M.assess({**lowest, "days": 2000})
    assert out["tier"] == 4 and out["status"]["state"] == "baseline"
    assert out["status"]["daysLeft"] == math.inf and out["status"]["threshold"] == 0


def test_listed_floors_are_the_rules_that_applied_not_only_the_one_that_set_the_tier():
    """raise(): a rule is listed when its floor is above the score's own tier, even after a
    stronger rule already took the asset further; a rule that needs no raising is not."""
    lowest = {field: options[0] for field, options in M.OPTIONS.items()}
    out = M.assess({**lowest, "cif": "direct", "reach": "inetauth", "data": "secret", "days": 10})
    assert (out["baseTier"], out["tier"]) == (3, 1)
    assert out["floors"] == ["Supports a critical or important function: at least Tier 2.",
                             "Direct CIF that is reachable from the internet: Tier 1.",
                             "Secret data reachable from the internet: at least Tier 2."]
    out = M.assess({**lowest, "reach": "inetopen", "fraud": "b2", "days": 10})
    assert (out["baseTier"], out["tier"], out["floors"]) == (3, 3, [])
    out = M.assess({**lowest, "reach": "inetopen", "days": 10})
    assert (out["baseTier"], out["tier"]) == (4, 3)
    assert out["floors"] == ["Unauthenticated internet surface: at least Tier 3."]


def test_golden_set_pins_which_floors_are_listed(golden):
    """The two cases above are in the fixture too, so the JavaScript vouches for them."""
    strings, fields = golden["strings"], golden["fields"]
    weaker_after_stronger = unlisted_open_internet = 0
    for case in golden["cases"]:
        answers, out = answers_of(case, fields), decode(case["r"], strings)
        if out["tier"] == 1 and "Secret data reachable from the internet: at least Tier 2." in out["floors"]:
            weaker_after_stronger += 1
        if answers["reach"] == "inetopen" and out["baseTier"] == 3 and out["tier"] == 3:
            unlisted_open_internet += 1
            assert out["floors"] == []
    assert weaker_after_stronger >= 2 and unlisted_open_internet >= 2


# ───────────────────────────── where the port is stricter ─────────────────────────────

def test_unknown_or_missing_answers_raise_instead_of_scoring_zero():
    answers = {field: spec["def"] for field, spec in M.MODEL["fields"].items()}
    with pytest.raises(ValueError, match="velocity: 'fast' is not one of rare, monthly, weekly, daily"):
        M.assess({**answers, "velocity": "fast"})
    without = dict(answers)
    del without["reach"], without["ai"]
    with pytest.raises(ValueError, match="missing answers: reach, ai"):
        M.assess(without)
    with pytest.raises(ValueError, match="history"):
        M.assess({**answers, "history": ["high"]})
    assert M.answer_problems(answers) == []


# ───────────────────────────── a caller-supplied clock ─────────────────────────────

def test_a_clock_with_the_questionnaires_own_numbers_changes_nothing(golden):
    """Swapping the clock must leave every other code path alone."""
    strings, fields = golden["strings"], golden["fields"]
    for case in golden["cases"][::7]:
        answers = answers_of(case, fields)
        own = M.assess(answers)
        days = own["days"]
        hl = (M.VELOCITY_HALF_LIFE[answers["velocity"]]
              * (M.INTERNET_FACTOR if M.is_internet(answers["reach"]) else 1)
              * M.history_multipliers(answers["lastchange"], answers["history"])[1])
        clock = M.Clock(confidence=math.pow(0.5, days / hl), half_life=hl,
                        days_left=lambda thr: M.js_round(hl * math.log(1 / thr) / M.LN2 - days))
        assert M.assess(answers, clock) == own


def test_clock_supplies_confidence_and_days_left_but_not_the_new_and_sig_rules():
    answers = {field: spec["def"] for field, spec in M.MODEL["fields"].items()}
    asked = []

    def days_left(threshold):
        asked.append(threshold)
        return 12

    clock = M.Clock(confidence=0.9, days_left=days_left)
    out = M.assess({**answers, "days": 5}, clock)
    assert out["status"]["conf"] == 0.9 and out["status"]["halfLife"] is None
    assert out["status"]["daysLeft"] == 12 and asked == [0.5]
    assert out["status"]["state"] == "watch" and out["status"]["label"] == "Drifting"

    sig = M.assess({**answers, "days": 5, "lastchange": "sig"}, clock)
    assert sig["status"]["conf"] == 0.25 and sig["status"]["state"] == "due"
    new = M.assess({**answers, "days": 5, "lastchange": "new"}, clock)
    assert new["status"]["conf"] == 0 and new["status"]["reasons"] == ["New asset with no test evidence."]

    low = M.assess({**answers, "days": 5}, M.Clock(confidence=0.36, days_left=lambda thr: 0))
    assert low["status"]["reasons"] == ["Evidence confidence is 36%, below the 50% this tier needs."]
    # a lower confidence also means less assurance credit, so a score that is no lower
    assert low["score"] >= out["score"]


def test_clock_is_not_asked_for_days_left_on_tier_four():
    lowest = {field: options[0] for field, options in M.OPTIONS.items()}

    def days_left(threshold):
        raise AssertionError("tier 4 has no threshold to run down to")

    out = M.assess({**lowest, "days": 0}, M.Clock(confidence=0.1, days_left=days_left))
    assert out["tier"] == 4 and out["status"]["daysLeft"] == math.inf


def test_history_multipliers_ignore_a_clean_history_after_a_big_change():
    assert M.history_multipliers("minor", "clean2") == [0.85, 2]
    assert M.history_multipliers("sig", "clean2") == [1, 1]
    assert M.history_multipliers("new", "clean1") == [1, 1]
    assert M.history_multipliers("sig", "repeat") == [1.2, 0.5]     # a bad history is never ignored
    assert M.history_multipliers("none", "high") == [1.1, 0.7]
