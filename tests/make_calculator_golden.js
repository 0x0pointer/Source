#!/usr/bin/env node
// Writes tests/fixtures/calculator_golden.json: answer sets and what the ORIGINAL JavaScript
// model makes of them. tests/test_asset_model.py then holds asset_model.py (the Python port)
// to every field of every case.
//
//   node tests/make_calculator_golden.js
//
// Needs node only when the fixture has to be regenerated; the tests read the JSON and never
// run node. The model comes from tests/fixtures/calculator_model.js, a verbatim copy of the
// questionnaire's <script id="model"> block. When the questionnaire changes: replace that
// copy, run this script, port the change to asset_model.py, run the tests.
//
// The output is deterministic (seeded generator, no dates), so running it again without a
// model change rewrites the same bytes.
//
// File format, kept small because most sentences repeat:
//   model    MODEL as the JavaScript defines it (the Python MODEL must equal it)
//   fields   field ids, in the order the answers are listed
//   strings  every distinct string of the outputs
//   cases    [{"a": [answer per field ..., days], "r": output of assess()}]
//            "a": days is the last entry and is left out where the answer set has no days.
//            "r": a string "~12" stands for strings[12]; "Infinity", "-Infinity" and "NaN"
//                 stand for those numbers, which JSON cannot hold.
"use strict";
const fs = require("fs");
const path = require("path");
const { MODEL, assess } = require("./fixtures/calculator_model.js");

const OUT = path.join(__dirname, "fixtures", "calculator_golden.json");
const FIELDS = Object.keys(MODEL.fields);
const RANDOM_CASES = 450;
const LOW_CASES = 120;

function mulberry32(seed) {
  return function () {
    seed |= 0; seed = (seed + 0x6D2B79F5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
const rand = mulberry32(20261208);
const pick = (list) => list[Math.floor(rand() * list.length)];
const ids = (f) => MODEL.fields[f].opts.map((o) => o[0]);

function defaults(days) {
  const a = {};
  FIELDS.forEach((f) => { a[f] = MODEL.fields[f].def; });
  if (days !== undefined) a.days = days;
  return a;
}
function withAnswers(base, changes) { return Object.assign({}, base, changes); }

const cases = [];
const add = (a) => cases.push(a);

// 1. the example asset the questionnaire loads
add(defaults("90"));

// 2. every single-field variation around it
FIELDS.forEach((f) => ids(f).forEach((id) => {
  if (id !== MODEL.fields[f].def) add(withAnswers(defaults(90), { [f]: id }));
}));

// 3. what "days" may hold: Number(x)||0, then never below zero
[undefined, null, "", "abc", "90", " 30 ", "12.5", "1e3", "0x10", "Infinity", "-7", true, false,
 0, 1, 29, 30, 31, 44.5, 104, 105, 106, 120, 134, 135, 136, 364, 365, 366, 12.5, -5, 2000, 1e9].forEach((d) => add(defaults(d)));
// ... and where Number() and a naive port part ways: digits that are not 0-9 are no number,
// U+001C and U+0085 are not white space to JavaScript while U+FEFF and U+00A0 are, and an
// array is read as its elements joined by commas
["\u0661\u0662\u0663", "\uff11\uff12", "12\u001c", "\u001f12", "\u008512", "\ufeff12", "\u00a045\u2028",
 [], [5], ["7"], [1, 2], [true], [null]].forEach((d) => add(defaults(d)));

// 4. corners
const first = {}, last = {};
FIELDS.forEach((f) => { first[f] = ids(f)[0]; last[f] = ids(f)[ids(f).length - 1]; });
[0, 90, 2000].forEach((d) => { add(withAnswers(first, { days: d })); add(withAnswers(last, { days: d })); });

// an unchanged, quiet asset ("parked"), and each way out of it
const quiet = withAnswers(first, { cif: "indirect", data: "conf", integrity: "data", breach: "b2", tamper: "b2",
  outage: "b2", customers: "c2", reputation: "r2", regulatory: "g2", reach: "internal", history: "clean2",
  gates: "all", findings: "clean", detect: "valid", days: 400 });
add(quiet);
[["velocity", "monthly"], ["lastchange", "minor"], ["history", "high"], ["history", "repeat"], ["ai", "llm"],
 ["threat", "sector"], ["reach", "inetauth"], ["cif", "direct"], ["cif", "no"], ["tech", "legacy"],
 ["tech", "mixed"], ["gates", "none"], ["integrity", "pay"], ["data", "secret"], ["agent", "approved"],
 ["findings", "high"], ["reach", "isolated"], ["reach", "partner"]].forEach(([f, id]) => {
  [0, 400, 2000].forEach((d) => add(withAnswers(quiet, { [f]: id, days: d })));
});

// tier rules on an otherwise low-scoring asset
[{ cif: "indirect" }, { cif: "direct", reach: "inetauth" }, { cif: "direct", reach: "inetopen" },
 { data: "secret", reach: "inetauth" }, { ai: "agent" }, { reach: "inetopen" },
 { cif: "indirect", ai: "agent", reach: "inetopen", data: "secret" },
 // which rules are LISTED: a later rule with a weaker floor than the tier already reached is
 // still listed (base 3, tier 1, three floors) ...
 { cif: "direct", reach: "inetauth", data: "secret" }, { cif: "direct", reach: "inetauth", ai: "agent" },
 // ... and the open-internet rule is not, on an asset that scores Tier 3 by itself
 { reach: "inetopen", fraud: "b2" }].forEach((changes) => {
  ["pilot", "approved"].forEach((agent) => add(withAnswers(first, Object.assign({ agent: agent, days: 10 }, changes))));
});

// change since the last test against every history, and the active-exploitation trigger
ids("lastchange").forEach((lc) => ids("history").forEach((h) => {
  add(withAnswers(defaults(20), { lastchange: lc, history: h }));
  add(withAnswers(defaults(700), { lastchange: lc, history: h, reach: "internal", aicode: "light" }));
}));
[30, 31].forEach((d) => ids("lastchange").forEach((lc) => add(withAnswers(defaults(d), { threat: "stack", lastchange: lc }))));

// 5. random answer sets over every option id, days 0..2000
for (let i = 0; i < RANDOM_CASES; i++) {
  const a = {};
  FIELDS.forEach((f) => { a[f] = pick(ids(f)); });
  a.days = i % 10 === 9 ? Math.round(rand() * 20000) / 10 : Math.floor(rand() * 2001);
  add(a);
}

// 6. random LOW answer sets (the first two options of every field), which is where Tier 3,
//    Tier 4 and the "baseline" status live; uniform picks almost never get there
for (let i = 0; i < LOW_CASES; i++) {
  const a = {};
  FIELDS.forEach((f) => { a[f] = pick(ids(f).slice(0, 2)); });
  if (i % 4 !== 0) a.cif = "no";      // "indirect" alone already lifts the asset to Tier 2
  if (i % 3 === 0) { const f = pick(FIELDS); a[f] = pick(ids(f)); }
  a.days = Math.floor(rand() * 2001);
  add(a);
}

const strings = [], seen = new Map();
function encode(v) {
  if (typeof v === "string") {
    if (!seen.has(v)) { seen.set(v, strings.length); strings.push(v); }
    return "~" + seen.get(v);
  }
  if (typeof v === "number") return Number.isFinite(v) ? v : String(v);
  if (Array.isArray(v)) return v.map(encode);
  if (v && typeof v === "object") {
    const out = {};
    Object.keys(v).forEach((k) => { out[k] = encode(v[k]); });
    return out;
  }
  return v;
}

const lines = cases.map((a) => {
  const answers = FIELDS.map((f) => a[f]);
  if (a.days !== undefined) answers.push(a.days);
  return JSON.stringify({ a: answers, r: encode(assess(a)) });
});
const head = JSON.stringify({ model: MODEL, fields: FIELDS, strings: strings }).slice(0, -1);
fs.writeFileSync(OUT, head + ',"cases":[\n' + lines.join(",\n") + "\n]}\n");
console.log(cases.length + " cases, " + strings.length + " strings -> " + path.relative(process.cwd(), OUT));
