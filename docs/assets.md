# Asset assessment

Source can keep a risk assessment per asset and tell you which assets are due for a security test.
You describe each asset once, in a Markdown file. Source then re-assesses it whenever the vault is
indexed and whenever somebody asks, using two things that arrive as ordinary notes:

- **change events**: one note per change to a repository the asset is built from
- **findings**: notes tagged `finding` that name the asset or one of its repositories

The result is served at `GET /assets`. Each asset carries one boolean, `scan_requested`. When the
integration with agent-smith's Scan Scheduler is switched on, the HTTP service proposes a scan for
every asset that has it set and declares a target; a person accepts or removes each proposal
([section 8](#8-proposing-scans-to-agent-smith)).

```
assets/<slug>.md ──────────────┐  answers you declare
notes with repo: + change: ────┤  change since the last test          GET /assets
notes tagged finding ──────────┼─▶ assess ─▶ tier, confidence, status ─▶ scan_requested
today − last_test ─────────────┘  days since the last test
```

The scoring is a Python port of a draft questionnaire (`asset_model.py`). Its weights and the
constants of the clock below are **uncalibrated placeholders**: expert judgement that has not been
checked against real findings. Treat the output as a way to rank and to prompt a decision, not as a
measurement.

Contents: [asset files](#1-asset-files) · [repositories, change events and findings](#2-repositories-change-events-and-findings) ·
[the change log](#3-the-change-log) · [scoring](#4-scoring) · [endpoints](#5-endpoints) ·
[command line](#6-command-line) · [limits](#7-limits) ·
[proposing scans to agent-smith](#8-proposing-scans-to-agent-smith) ·
[maintaining the port](#9-maintaining-the-port)

## 1. Asset files

One file per asset: `<vault>/assets/<slug>.md`. The slug is the file name without `.md`: lowercase
letters, digits, `.`, `_` and `-`, starting with a letter or digit, at most 80 characters. Files
whose name starts with `_` are not assets (`_config.md` holds the [constants](#constants)); any
other file name that is not a slug is skipped and listed under `warnings`.

The answers go in the frontmatter. The text below it is free Markdown and is indexed like any note.

```markdown
---
name: Payments API
repos: [acme/payments-api, acme/payments-web]
last_test: 2026-11-08
tags: [asset]

type: api
agent: pilot
cif: direct
data: conf
integrity: pay
blast: few
fraud: b4
breach: b3
outage: b3
tamper: b3
aimisuse: b2
pivot: b2
customers: c4
reputation: r3
regulatory: g3
reach: inetauth
hosting: cloud
ai: rag
tech: modern
threat: none
velocity: weekly
lastchange: minor
aicode: reviewed
history: medium
gates: all
findings: clean
detect: partial
---
# Payments API

Owner, architecture notes, links: anything you want to find by search.
```

| Key | Meaning |
|---|---|
| `name` | Display name. Default: the slug. |
| `repos` | The repositories this asset is built from, as a list. Leave it out for an asset without code you track; it then keeps the questionnaire's own clock (see [scoring](#4-scoring)). |
| `last_test` | `YYYY-MM-DD`: the day of the last test that counts as evidence. Leave it out if the asset was never tested. |
| `tags` | Optional. Ordinary note tags, usable as a search filter. |
| `target` | Optional. What a scan of this asset is aimed at: `https://host[:port][/path]` or `host[:port]`. Only used for [proposing scans](#8-proposing-scans-to-agent-smith); without it the asset is never proposed. |
| `depth` | Optional. `recon`, `standard` (the default) or `thorough`: the depth of a proposed scan. |
| the 27 answers | One key per question, with one of that question's option ids as the value. All 27 are required. |

| Key | Question | Options |
|---|---|---|
| **About the asset** | | |
| `type` | Asset type | `web` Web application; `api` API or backend service; `mobile` Mobile app; `infra` Infrastructure or platform; `aisys` AI system; `saas` Third-party SaaS |
| `agent` | AI agent testing for this asset | `pilot` Pilot only, cannot carry assurance; `approved` Approved for assurance |
| **Technical impact** | | |
| `cif` | Supports a critical or important function (per function register) | `no` No; `indirect` Indirectly, as a dependency or shared platform; `direct` Yes, directly |
| `data` | Most sensitive data handled | `public` Public; `internal` Internal; `conf` Confidential, including customer personal data; `secret` Secret: credentials, keys, payment authentication data |
| `integrity` | What the asset can change | `read` Nothing, read-only; `data` Customer or internal records; `pay` Payments, limits or entitlements |
| `blast` | What depends on it | `none` Nothing, standalone; `few` A few other assets; `shared` Many: identity, API gateway, CI/CD, secrets |
| **Financial impact per attack scenario** | | |
| `fraud` | Unauthorised payments or fraud | `none` Not possible on this asset; `b1` Below €100k; `b2` Below €1M; `b3` Below €10M; `b4` €10M or more |
| `breach` | Customer data breach | `none` Not possible on this asset; `b1` Below €100k; `b2` Below €1M; `b3` Below €10M; `b4` €10M or more |
| `outage` | Outage or destruction of the service | `none` Not possible on this asset; `b1` Below €100k; `b2` Below €1M; `b3` Below €10M; `b4` €10M or more |
| `tamper` | Manipulated balances, records or reports | `none` Not possible on this asset; `b1` Below €100k; `b2` Below €1M; `b3` Below €10M; `b4` €10M or more |
| `aimisuse` | AI gives harmful output or takes unauthorised actions | `none` Not possible on this asset; `b1` Below €100k; `b2` Below €1M; `b3` Below €10M; `b4` €10M or more |
| `pivot` | Stepping stone to other systems | `none` Not possible on this asset; `b1` Below €100k; `b2` Below €1M; `b3` Below €10M; `b4` €10M or more |
| **Non-financial impact** | | |
| `customers` | Customers harmed in the worst scenario | `c0` None; `c1` Below 1,000; `c2` Below 10,000; `c3` Below 100,000; `c4` 100,000 or more |
| `reputation` | Reputational damage in the worst scenario | `r0` None; `r1` Trade press or a few complaints; `r2` National media for some days; `r3` Sustained national coverage, customers leaving; `r4` International coverage, loss of trust in the bank |
| `regulatory` | Regulatory consequence in the worst scenario | `g0` None; `g1` Internal reporting only; `g2` Notification to supervisor or data protection authority; `g3` Major incident report and supervisory follow-up; `g4` Sanction, licence condition or capital add-on |
| **Exposure** | | |
| `reach` | Reachable from | `isolated` Isolated segment; `internal` Internal network; `partner` Partners or VPN; `inetauth` Internet, behind authentication; `inetopen` Internet, with unauthenticated surface |
| `hosting` | Who runs it | `own` In-house, own data centre; `cloud` In-house, on public cloud; `managed` Third party manages it; `saas` SaaS, multi-tenant |
| `ai` | AI in the asset | `none` None; `llm` LLM feature, no tools, no internal data; `rag` LLM with retrieval over internal or customer data; `agent` Agent that calls tools or takes actions |
| `tech` | Technology state | `modern` Supported, current stack; `mixed` Some outdated components; `legacy` Legacy or end-of-life components |
| `threat` | Current threat against this asset | `none` No specific threat known; `sector` Technique or actor active against the sector; `stack` Active exploitation of this technology or one of its components |
| **Change** | | |
| `velocity` | Release frequency | `rare` Fewer than four a year; `monthly` Monthly; `weekly` Weekly; `daily` Daily or continuous |
| `lastchange` | Change since the last manual test | `none` None; `minor` Minor functional changes; `sig` Significant: authentication, authorisation, crypto, data flows, architecture; `new` New asset, never tested |
| `aicode` | AI-generated code in the asset | `low` Little or none; `reviewed` Substantial, with human review; `unknown` Unknown; `light` Substantial, lightly reviewed or agent-written |
| **Assurance already in place** | | |
| `history` | Findings in earlier pentests | `nohist` No test history; `clean2` None or low only, in two or more full-scope tests; `clean1` None or low only, in one full-scope test; `medium` Medium findings; `high` High or critical findings; `repeat` High findings of the same kind came back |
| `gates` | Pipeline gates: SAST, DAST, SCA, secrets, IaC | `none` None; `partial` Some, or not blocking; `all` All five, mandatory and blocking |
| `findings` | Open findings | `high` High or critical open past deadline; `medium` Medium findings past deadline; `clean` Nothing past deadline |
| `detect` | Detection coverage | `none` No SOC use cases for this asset; `partial` Use cases exist, not validated; `valid` Validated in a purple-team exercise |

`target` and `depth` play no part in the scoring, and a value that cannot be used does not make the
asset invalid: it only means that no scan is proposed ([targets](#targets)).

`lastchange` and `history` are the two answers Source can raise from what it sees; see
[live inputs](#live-inputs). The questionnaire's "days since the last test evidence" is not a key:
it is counted from `last_test`.

### Frontmatter syntax

Flat keys only. A value is a scalar (`key: value`) or a list, written `key: [a, b]` or as a block:

```yaml
repos:
  - acme/payments-api
  - "acme/payments-web"   # quotes are optional; a comment starts at space-hash
```

Blank lines and `#` comment lines are fine, and so are CRLF line endings. Nested mappings and block
scalars (`|`, `>`) are not read. A line Source cannot read is skipped and reported as a warning on
the asset. So is a frontmatter line of more than 4000 characters.

### Validation

An asset file is never fatal. Each asset is checked on its own and reported with `"valid": true` or
`false`:

| Problem | Result |
|---|---|
| An answer is missing | error. There are no defaults: the example answers the questionnaire loads are examples. |
| A value is not one of the question's option ids | error, naming the allowed ids |
| A key that looks like a misspelt known key (`velocty`, `repo`, `last_tested`) | error, with the key it resembles |
| A key given twice | error |
| `last_test` is not a real `YYYY-MM-DD` date, or lies in the future | error |
| No frontmatter | error |
| Any other unknown key (`owner: ...`) | ignored, listed under `warnings`; the asset stays valid |

An invalid asset is listed with its `errors` and with `null` in every scoring field, and its
`scan_requested` is `false`. Nothing asks for a scan on its behalf, so watch the `invalid` count in
`/health`.

### What search sees of an asset file

The indexer strips the frontmatter block from every Markdown note before it splits the note into
chunks. Only `tags` are kept, as a filter. So the answers, `repos` and `last_test` of an asset are
**not** in the index and do not come back from `/search`; the body and the file name do.

There is one exception. The indexer only recognises frontmatter when the file starts with exactly
`---` and a line break, and the closing `---` is followed by a line break. A file that starts with a
byte order mark, has spaces after a `---`, or ends right after the closing `---` is indexed whole,
frontmatter included. The asset assessment still reads such a file, so the asset is scored, and its
answers are searchable. Source puts a warning on the asset when that happens. The same holds for
the `repo`, `change` and `asset` values of any other note saved that way, without a warning.

## 2. Repositories, change events and findings

### Repository names

Any note may carry `repo: <name>` in its frontmatter. Names are compared after normalisation:
lowercased, surrounding whitespace removed, a leading scheme and host removed
(`https://git.example/`, also the `git@git.example:` form), and a trailing `.git` or `/` removed.
`https://git.example/Acme/Payments-API.git` and `acme/payments-api` are the same repository.
`payments-api` alone is a different name: write the asset's `repos` the way the system that reports
changes names them. Change events for a repository that no asset lists are pointed out under
`warnings`.

### Change events

A change event is a note whose frontmatter has both `repo` and `change`. One note is one change;
the intended unit is one merged pull request.

```markdown
---
repo: acme/payments-api
change: sensitive
lines: 180
date: 2026-12-07T16:20:00+01:00
---
# PR 412: rework of the login flow

Whatever is worth finding by search later.
```

| Key | Value |
|---|---|
| `repo` | required |
| `change` | required, one of: `sensitive` (weight 3: authentication, authorisation, crypto, session, permissions), `config` (weight 2: dependency manifests, API routes, infrastructure or CI configuration), `code` (weight 1), `docs` (weight 0.2: docs and tests) |
| `lines` | optional, lines changed, a whole number of 0 or more. Default 0, which still counts (see the size factor). |
| `date` | optional, when the change happened: an ISO date or datetime. Default: the moment Source first saw the note. |

A note with an unknown `change`, an invalid `lines` or a `change` without `repo` is not counted and
is listed under `warnings`. An unreadable `date`, or one that lies more than a day in the future at
the moment Source reads the note, is replaced by the first-seen time, also with a warning.

A date in the past is always believed, also when it is later than the day Source first saw the
note. A note posted without a date when a pull request is opened, and posted again with its date
when the pull request is merged, counts from the merge date.

Source works out the day of an event once, when it reads the note's content, and keeps it. The day
does not move when the machine's UTC offset changes (summer and winter time), and a date that was
refused stays refused until the note is written again.

Writers do not have to produce frontmatter by hand. In the free-form shape of `POST /ingest`, each
note may carry the same fields, and they are written into the note's frontmatter:

```http
POST /ingest
{"notes":[{"id":"changes/payments-api/pr-412","title":"PR 412: rework of the login flow",
           "text":"Whatever is worth finding by search later.",
           "repo":"acme/payments-api","change":"sensitive","lines":180,
           "date":"2026-12-07T16:20:00+01:00"}]}
```

`/ingest` is strict about these fields: `repo` must be a repository name or URL made of letters,
digits and `._~:/@+-` (at most 200 characters), `change` one of the four words, `lines` an integer
from 0 to 999999999, `date` an ISO date or datetime that is a real moment
(`0001-01-01T00:00:00+14:00` is not), and `asset` (below) a slug. `change` needs a `repo`; `lines`
and `date` need a `change`. Anything else is a `400` and nothing is written. A note without these
fields is written byte for byte as before. `/ingest` does not refuse a date in the future; the
assessment does, as described above.

`/ingest` refuses note ids under `assets/`. Asset files hold answers a person gave, so they are
edited in the vault, not posted.

### Findings

A finding counts against an asset when the note's tags include `finding` and its frontmatter has
`asset: <slug>` or a `repo` the asset lists. Its severity is the most severe of `critical`, `high`,
`medium`, `low`, `info` among its tags.

In a SARIF log posted to `/ingest`, Source sets the links for you:

- `repo` from `result.properties.repo` if that is a string, else from
  `run.versionControlProvenance[0].repositoryUri`. `properties.repo` is checked like a note's `repo`
  (a bad value is a `400`); a repository URI that could not be written as a frontmatter value is left
  out.
- `asset` from `result.properties.asset` if it is a valid slug.

```http
POST /ingest
{"version":"2.1.0",
 "runs":[{"tool":{"driver":{"name":"agent-smith"}},
          "versionControlProvenance":[{"repositoryUri":"https://git.example/acme/payments-api.git"}],
          "results":[{"ruleId":"sqli","level":"error","message":{"text":"SQL injection in search."},
                      "properties":{"noteId":"findings/payments-sqli","tags":["finding","high"],
                                    "asset":"payments-api"}}]}]}
```

writes `findings/payments-sqli.md` starting with

```markdown
---
tags: [finding, high, sarif]
repo: https://git.example/acme/payments-api.git
asset: payments-api
---
```

The severity comes from the tags, so a SARIF result needs `properties.tags` with `finding` and a
severity to count. `level` and `properties.severity` are not used for this.

## 3. The change log

The index db is rewritten from scratch on every build, so the change events live in a second SQLite
file next to it: `<db stem>.state.sqlite` (for `index/source.sqlite`, that is
`index/source.state.sqlite`; `index/` is git-ignored). It is created the first time there is a
change event or an asset to remember.

It holds three tables:

- `change_events`, keyed by note path: repository, change type, lines, event time, first-seen time
  and the note's content hash. A new change-event note inserts a row. An edited note updates its row,
  so re-posting a note never counts twice. Rows are never deleted: a note that was **deleted**, or
  rewritten into something that is no longer a valid change event, keeps the event it reported. That
  is the point of the log: tidying the vault does not make change disappear.
- `asset_status`: the last status of each asset and when it last changed. That is where
  `status_since` comes from, and what makes a status change show up once.
- `proposals`: one row per scan proposal made to agent-smith's scheduler, with its id, state and
  timestamps ([lifecycle](#lifecycle)). Only the HTTP service writes it, and only when the
  integration is on. It never holds the token.

It also remembers which vault it belongs to (see [one state file, one vault](#one-state-file-one-vault)).

**Moving and renaming notes.** A change-event note that turns up at a new path with exactly the
bytes of a logged note that is gone from its old path is the same event: its row follows it, with
its date and first-seen time. So renaming a note, or moving a whole folder of them, counts nothing
twice and leaves a tested change tested. Source can only tell by the content:

- a note that is moved **and** edited in one step is a new event, and the old one stays in the log
- a copy next to the original is a second event
- a note that is deleted, followed by a new note elsewhere with byte-for-byte the same content, is
  taken for a move and counts once. Give change notes a title or text of their own (a pull request
  number will do).

The log is synced from the vault, and every asset is re-assessed:

- after every successful rebuild in the HTTP service: `/ingest`, `/reindex`, a `--watch` rebuild
  and the startup build
- when the service starts
- on every `GET /assets` and `GET /assets/<slug>`, so the time that has passed since the last
  rebuild always counts and a file dropped into the vault is seen even before it is indexed
- when `assets.py` is run

`build_index.py` does not sync. If you only ever use the MCP or terminal setup, run `assets.py` to
bring the log and the statuses up to date; a running HTTP service keeps them current by itself.

A status change is written to stderr once:

```
assets: payments-api: assured -> due: Evidence confidence is 36%, below the 50% this tier needs.
```

To correct a change event, edit its note (`change: docs` and `lines: 0` is the smallest it can
get). To forget everything, stop the service and delete the state file: events are then re-read from
the notes still in the vault.

Nothing in this layer can fail the rest of Source. A broken asset file gives an invalid asset. A
change note Source cannot make sense of is skipped with a warning, and the others are still logged.
An error during assessment is logged in one line (`assets: assessment failed: ...`) and `/ingest`,
`/reindex`, `/search` and the watcher carry on. A corrupt state file is renamed to
`<name>.corrupt-<time>` and a new one is started, which loses the events of notes that are gone. If
the state file cannot be used at all (it is locked for more than 2 seconds, or cannot be written),
assets are assessed from the notes currently in the vault, `status_since` is `null`, and `warnings`
says so.

### Undated events when the log has no memory

An undated change event counts from the moment Source first saw its note, and the log is what
remembers that moment. When the log has no memory of the vault, "now" would be the wrong answer for
every note that is already there: all of them would look like changes made this minute, and every
asset would spike. That is the case when the state file

- is created for the first time in a vault that already holds change notes,
- was deleted (it lives in `index/`, which people delete to force a rebuild),
- was moved aside as corrupt, or
- cannot be used for this run.

In those cases an undated event counts from its note file's **modification time** (never later than
now). `/ingest` writes the file when the note arrives, so for ingested notes that is the first-seen
time again. It is a guess for files that were copied, restored or checked out, whose modification
time says little; give such notes a `date`. Once the log exists, a new note counts from when Source
first sees it, whatever its file's modification time says.

### One state file, one vault

The state file records the folder of the vault it was created for. If it is opened for a different
vault while that folder still exists (`assets.py --vault OTHER` without the matching `--db` is how
that happens), Source does not write to it: the other vault's events would be merged into a log
that never forgets. The assets are still assessed, from the notes in the vault only, with
`status_since` `null` and a warning that names the vault the file belongs to. Pass the `--db` that
goes with the vault.

If the recorded folder no longer exists, the vault was moved or renamed: the state file follows it,
and one line on stderr says so.

Two processes may use one state file at the same time, such as `assets.py` next to a running
service. Each run reads and writes under a single write lock, so they take turns.

## 4. Scoring

### The model

`asset_model.py` is a line-by-line port of the questionnaire's JavaScript: the same questions,
option ids and weights, group scores of `0.6 × worst answer + 0.4 × average`, business impact,
likelihood, history multipliers, assurance credit, the score `100 × √(impact × likelihood)` with a
0.1 floor on both terms, the tiers, the rules that can only raise a tier, and every sentence of the
flags, drivers, plan, obligations, objectives, scope and triggers. The port is held to the original
by a differential test over 839 answer sets (see [maintaining the port](#9-maintaining-the-port)).

| Tier | Score | Test-due when evidence confidence is below |
|---|---|---|
| 1 Expert-led | 70 to 100 | 50% |
| 2 Hybrid | 50 to 69 | 35% |
| 3 Automated-first | 30 to 49 | 20% |
| 4 Baseline | 0 to 29 | never; triggers only |

The status of an asset is one of:

| `state` | `label` | Meaning |
|---|---|---|
| `due` | Test now | at least one reason is listed in `reasons` |
| `watch` | Drifting | not due, but will be within 30 days if things go on as they are |
| `assured` | Assured | neither |
| `baseline` | Baseline | tier 4: no test evidence is required |
| `parked` | No pentest | a rarely released, unchanged, internal asset with no driver; the model plans no pentest |

### Live inputs

Three answers are worked out when the asset is assessed. Everything else is used as declared.
`live_inputs` in the response says for each which it was, with the evidence.

| Input | How |
|---|---|
| days since the last test | whole days from `last_test` to today. Always derived. |
| `lastchange` | **raise-only.** `new` if declared `new` or there is no `last_test`; else `sig` if declared `sig` or at least one `sensitive` change event is dated after the last test; else as declared. |
| `history` | **raise-only.** `high` if a linked finding of severity `high` or `critical` is in the vault and the declared history is not already `high` or `repeat`; else as declared. |

Raise-only means a note can make an asset look worse than you declared, never better. The history
stays raised for as long as the finding note is in the vault with those tags: retag or remove the
note when the finding is closed and retested.

Days are calendar days in the time zone of the machine Source runs on. A change event dated on the
day of `last_test` counts as tested.

### Change load

Every change event is worth `weight × size factor` change units:

```
size factor = log2(1 + lines / 50), at least 0.25 and at most 4
```

50 lines give 1, 150 lines give 2, 750 lines or more give 4. The floor is there so that a change of
unknown size (`lines` missing or 0) still counts. So one `code` change of 100 lines is 1.58 units,
and one `sensitive` change of 150 lines is 6.

For one asset, over the change events of its repositories that are dated **after** `last_test`
(all of them if it was never tested):

- `C`, the untested change load: the sum of their units (`change_load.untested`)
- `C7`: the same sum over the last 7 days (`change_load.last_7_days`)
- `C30`: the same sum over the last 30 days (`change_load.last_30_days`)

### The evidence clock

Test evidence starts at 100% confidence and decays. For an asset that lists at least one repository,
Source replaces the questionnaire's clock (a half-life picked from the declared release frequency)
by one driven by time and by the change it has seen (`"clock": "live"`):

```
m          = (0.75 if the asset is internet-reachable, else 1) × history multiplier
exponent   = (days / H + C / C0) / m
confidence = 2 ^ −exponent
```

- `H` = 540 days: with no change at all, confidence halves every `m × 540` days.
- `C0` = 20 change units: untested change worth `m × 20` units also halves it.
- Internet-reachable means `reach` is `inetauth` or `inetopen`.
- The history multiplier is the questionnaire's, taken from the history after the raise above:
  `clean2` 2, `clean1` 1.4, `high` 0.7, `repeat` 0.5, otherwise 1. A clean history is ignored
  (multiplier 1) when `lastchange` is `sig` or `new`, exactly as in the questionnaire.

Then, as in the questionnaire: `lastchange: new` sets confidence to 0, and `lastchange: sig` caps it
at 25%.

Everything else is the questionnaire's own code with this confidence put in: the assurance credit,
the score, the tier, the flags, the status and its reasons. A lower confidence means less assurance
credit, so the score can rise a point or two as evidence ages.

`status.days_left` (tiers 1 to 3) is the number of days until confidence reaches the tier's
threshold if change keeps arriving at the rate of the last 30 days, `C30 / 30` units a day. It is 0
when confidence is already below the threshold or the asset is `new` or `sig`, and `null` for
tier 4. Because `C30` only counts untested change, the forecast right after a test assumes no
further change until new events arrive.

An asset with no `repos` keeps the questionnaire's clock unchanged (`"clock": "declared"`): the
half-life follows the declared `velocity` and is reported as `status.half_life_days`. Days,
`lastchange` and `history` are still derived for it.

Worked examples, for the asset file above (`reach: inetauth`, `history: medium`, so `m` = 0.75):

| Since the last test | `C` | Confidence | Status |
|---|---|---|---|
| 90 days, 13 `code` changes of 21 lines | 13 × 0.506 = 6.58 | 2^−((90/540 + 6.58/20) / 0.75) = 63.3% | Assured, 137 days left |
| 30 days, 12 `code` changes of 100 lines and 2 `config` changes of 20 lines | 12 × 1.585 + 2 × 2 × 0.485 = 20.96 | 2^−((30/540 + 20.96/20) / 0.75) = 36.1% | Test now: below 50% |
| 10 days, one `sensitive` change of 180 lines | 3 × 2.20 = 6.60 | 72.4% by the clock, capped at 25% because the change is significant | Test now |

### Deterioration, spike, scan request

- `deterioration` = `round(100 × (1 − confidence))`. It says how stale the **test evidence** is, 0
  to 100. It does not say how vulnerable the asset is: an untested asset is at 100 whether it is
  full of holes or flawless.
- `spike` is true when `C7 ≥ spike_fraction × C0` (10 units with the defaults), the tier is 1 to 3
  and the asset is not `new`. It catches a burst of change on an asset that is otherwise far from
  due.
- `scan_requested` = the status is `due`, **or** there is a spike, **or** a parked asset has
  changed (below). `request_reasons` holds the status reasons plus a sentence about the spike or
  about the change. This boolean is the contract; the rest of the entry explains it.

**Parked assets.** The model plans no pentest for an asset that is rarely released, declared
unchanged (`lastchange: none`), internal and without a driver. Its status is `parked` and never
`due`, however low its confidence: that is the model's decision, and Source does not overrule the
declared `lastchange` (it only raises it for a `sensitive` change). But the declaration can be out
of date. So Source requests a scan for a parked asset, without touching its status, when

- change events dated after the last test carry weight (`change_load.untested` above 0), **and**
- evidence confidence is below the tier's threshold.

`status.state` stays `parked`, `scan_requested` is `true`, and `request_reasons` says:

```
Declared unchanged, yet 50 change event(s) since the last test have taken evidence confidence to 0%, below the 35% this tier needs.
```

Time alone never does this: a parked asset with no recorded change stays parked, as in the model.
As soon as change events are dated after the last test of an asset declared unchanged, its
`warnings` say so. A spike also requests a scan for a parked asset, like for any other.

### Constants

All of them are in one place, `Constants` in `assets.py`, and they are placeholders nobody has
calibrated. Override any of them in the frontmatter of `<vault>/assets/_config.md`:

```markdown
---
half_life_days: 365     # H
change_capacity: 30     # C0
spike_fraction: 0.4
---
Why these values, and what they were calibrated on.
```

| Key | Default | Meaning |
|---|---|---|
| `half_life_days` | 540 | `H` |
| `change_capacity` | 20 | `C0` |
| `weight_sensitive` | 3 | weight of a `sensitive` change |
| `weight_config` | 2 | weight of a `config` change |
| `weight_code` | 1 | weight of a `code` change |
| `weight_docs` | 0.2 | weight of a `docs` change |
| `size_scale_lines` | 50 | the 50 in `log2(1 + lines / 50)` |
| `size_cap` | 4 | largest size factor |
| `size_floor` | 0.25 | smallest size factor |
| `spike_fraction` | 0.5 | a spike is this fraction of `C0` within 7 days |

A value is a plain number (`20`, `0.5`, `2e1`). One that is not, is negative, is 0 where 0 makes no
sense (only the weights and `size_floor` may be 0), or lies outside 0.000001 to 1000000, is ignored
with a warning and the default stays. A `_config.md` without a frontmatter block (no `---` lines) is
ignored as a whole, also with a warning. The same frontmatter may hold `scan_targets`, which is not
a constant: it is [the allow-list](#the-allow-list) for scan proposals. The weights apply to events already in the log, so changing
one re-weighs the past. The values in use are returned as `constants` in every `GET /assets`.

The questionnaire's own numbers (tier thresholds, the 0.75 for internet reach, the history
multipliers, the 25% cap, the 30-day "Drifting" window) are part of the model and are not
configurable here.

## 5. Endpoints

All three work whether or not the index is ready: they need the vault and the state file, not the
index.

### `GET /assets`

```http
GET /assets
=> {"instance":"acme-prod",
    "generated_at":"2026-12-08T12:00:00+01:00",
    "constants":{"half_life_days":540.0,"change_capacity":20.0,"weight_sensitive":3.0,
                 "weight_config":2.0,"weight_code":1.0,"weight_docs":0.2,"size_scale_lines":50.0,
                 "size_cap":4.0,"size_floor":0.25,"spike_fraction":0.5,
                 "spike_days":7,"rate_days":30,"uncalibrated":true},
    "assets":[
      {"asset":"payments-api","name":"Payments API",
       "repos":["acme/payments-api","acme/payments-web"],
       "valid":true,"errors":[],"warnings":[],
       "tier":1,"tier_name":"Tier 1 Expert-led","score":71,"inherent":79,
       "clock":"live","confidence":0.36060936559443746,"deterioration":64,
       "status":{"state":"due","label":"Test now",
                 "reasons":["Evidence confidence is 36%, below the 50% this tier needs."],
                 "threshold":0.5,"days_left":0,"half_life_days":null,
                 "status_since":"2026-12-08T12:00:00+01:00"},
       "change_load":{"untested":20.96125731733484,"last_7_days":0.9708536543404833,
                      "last_30_days":20.96125731733484,"events":14},
       "spike":false,
       "scan_requested":true,
       "request_reasons":["Evidence confidence is 36%, below the 50% this tier needs."],
       "live_inputs":{
         "days":{"value":30,"source":"derived","evidence":{"last_test":"2026-11-08"}},
         "lastchange":{"value":"minor","declared":"minor","source":"declared",
                       "evidence":{"never_tested":false,"sensitive_events":0,"notes":[]}},
         "history":{"value":"medium","declared":"medium","source":"declared",
                    "evidence":{"linked_findings":0,"high_or_critical":0,"notes":[]}}},
       "flags":[],
       "drivers":["Critical function: scenario-based pentest by senior testers against the loss scenarios rated highest.",
                  "..."],
       "proposal":{"state":"no_target","detail":"the asset file declares no target","id":null,
                   "dedupe_key":null,"proposed_at":null,"run_at":null}},
      {"asset":"ledger","name":"ledger","repos":[],"valid":false,
       "errors":["velocity: 'hourly' is not one of rare, monthly, weekly, daily"],"warnings":[],
       "tier":null,"tier_name":null,"score":null,"inherent":null,"clock":null,"confidence":null,
       "deterioration":null,"status":null,"change_load":null,"spike":false,"scan_requested":false,
       "request_reasons":[],"live_inputs":null,"flags":null,"drivers":null,
       "proposal":{"state":"invalid_asset","detail":"the asset file has errors, so the asset is not assessed",
                   "id":null,"dedupe_key":null,"proposed_at":null,"run_at":null}}],
    "warnings":[]}
```

| Field | Meaning |
|---|---|
| `assets` | sorted: `scan_requested` first, then lowest `confidence`; assets that could not be scored last. Without an `assets/` folder: an empty list, still `200`. |
| `tier`, `tier_name`, `score`, `inherent` | from the model; `inherent` is the score before assurance credit |
| `clock` | `live` (the asset lists repositories) or `declared` |
| `confidence` | evidence confidence, 0 to 1 |
| `status.threshold` | the confidence below which this tier is test-due; 0 for tier 4 |
| `status.days_left` | see above; `null` for tier 4 |
| `status.half_life_days` | the questionnaire's half-life for a `declared` clock; `null` for a `live` one |
| `status.status_since` | when the status last changed. It also moves when a spike, or the scan request for a changed parked asset, starts or ends on an asset that is not `due`, so that every scan request has its own value. `null` if the state file cannot be used. |
| `change_load.events` | how many change events are counted in `untested` |
| `live_inputs` | per derived input: `value`, what was `declared`, `source` (`declared` or `derived`), and the `evidence`: counts, and up to 10 note paths |
| `flags`, `drivers` | the model's warnings and its reasons for testing this asset |
| `proposal` | the state of the scan proposal for this asset, or why there is none; see [what you see](#what-you-see) |
| `warnings` (top level) | things that are not about one asset: skipped change events, bad constants, file names that are not slugs, repositories no asset lists. At most 100. |

### `GET /assets/<slug>`

The same entry, plus the rest of the model's output:

```http
GET /assets/payments-api
=> {"instance":"acme-prod","generated_at":"2026-12-08T12:00:00+01:00",
    "asset":"payments-api", ...every field of the list entry...,
    "status":{..., "rule":"Test-due when evidence confidence drops below 50%, or when a trigger fires."},
    "path":"assets/payments-api.md","last_test":"2026-11-08","tags":["asset"],
    "target":"https://api.acme.example","depth":null,
    "base_tier":1,"floors":[],
    "plan":{"method":"Manual pentest by senior testers with source and design access. ...",
            "interval":"12 months at most.",
            "between":"DAST on every release and a delta test on each significant change.",
            "env":"Production-like acceptance environment with production configuration. ..."},
    "obligations":["..."],"objectives":["..."],"scope":["..."],"triggers":["..."],
    "answers":{"type":"api", ..., "lastchange":"minor", "history":"medium", ..., "days":30},
    "components":{"technical_impact":0.925,"business_impact":0.9666666666666667,
                  "impact":0.9458333333333333,"exposure":0.59,"change":0.65,"likelihood":0.611,
                  "assurance":0.7151523413986094,"assurance_credit":0.21454570241958282,
                  "loss_band":"€10M or more","loss_weighted_index":15.957639547184142,
                  "worst_non_financial":"Customer harm, level 4 of 4","supports_cif":true},
    "change_events":[{"path":"changes/deps-1.md","repo":"acme/payments-api","change":"config",
                      "lines":20,"date":"2026-12-02","units":0.9708536543404833}, ...]}
```

`answers` are the effective answers: what the model was given, after the raises. `floors` lists the
rules that raised the tier above `base_tier`. `change_events` are the 20 most recent untested ones.

`404` for a slug no asset has. `400` for anything that is not a slug (`/assets/../x`,
`/assets/a%2Fb`, uppercase): the slug is compared with the assets that were loaded and is never
turned into a path. `500` with `{"error":"assessment failed"}` if the assessment itself failed. Both
endpoints answer strict JSON: a result that would hold `Infinity` or `NaN` is a `500` too.

### `GET /health`

gains a small summary:

```http
GET /health
=> {"ready":true, ..., "assets":{"count":12,"scan_requested":2,"invalid":1},
    "scheduler":{"enabled":false, ...}}
```

The `scheduler` block is described under [what you see](#what-you-see).

It is cheap enough to poll: the asset files are read and scored at the current time against the
change events and findings of the last full assessment (the last rebuild or `GET /assets`); the
vault is not walked and nothing is recorded. The answer is kept until the day, a file in `assets/`
or the last full assessment changes.

`error` appears when something is wrong, and a poller must check it before it trusts the counts:

- `{"count":1,"scan_requested":0,"invalid":0,"error":"..."}`: the last full assessment **failed**.
  The counts are from the last one that worked and may be out of date; `GET /assets` answers `500`
  in the meantime. The key goes away with the next assessment that works.
- `{"count":null,"scan_requested":null,"error":"..."}`: the summary itself could not be computed.

`/health` answers `200` either way.

## 6. Command line

The same assessment without a server:

```bash
.venv/bin/python assets.py --vault ~/engagements/acme/source --db ~/engagements/acme/index/source.sqlite
```

```
ASSET         TIER  SCORE  CONF  STATUS    DAYS LEFT  UNTESTED  7 DAYS  SCAN
payments-api  1     71     36%   Test now  0          20.96     0.97    yes
  - Evidence confidence is 36%, below the 50% this tier needs.
ledger        -     -      -     invalid   -          -         -       -
  ! velocity: 'hourly' is not one of rare, monthly, weekly, daily
```

`--db` is only used to find the state file next to it; always give the one that goes with
`--vault` (see [one state file, one vault](#one-state-file-one-vault)). `--asset SLUG` shows one
asset with its plan and scope, `--json` prints what the endpoints return. After `pip install -e .` the command is
also available as `source-assets`. Like `GET /assets`, a run syncs the change log and records
status changes; it is safe next to a running service.

For an asset that declares a `target`, a line `> proposal: ...` shows the state of its scan
proposal, read from the state file. `--propose-dry-run` prints what the HTTP service would propose
to agent-smith's scheduler with the current environment. Neither makes a network call, reads the
producer token or writes to the `proposals` table: only the HTTP service proposes
([section 8](#8-proposing-scans-to-agent-smith)).

## 7. Limits

- **Source sees notes about changes, not the repositories.** If nothing writes a note for a change,
  that change did not happen as far as the clock is concerned. An asset with a quiet log is not
  necessarily a quiet asset.
- **One note is one change.** Ten commits reported as one note count once, with that note's `lines`;
  a note posted again under a new id counts twice. The size factor is capped, so one huge note
  counts for at most 4 times its weight.
- **A note is recognised by its path, and after a move by its exact content.** See
  [moving and renaming notes](#3-the-change-log) for what that does and does not catch.
- **No authentication.** The HTTP service binds to localhost and trusts every program on the
  machine. A web page in a browser on the machine is not such a program: a request whose `Host`
  header names anything other than `127.0.0.1`, `localhost` or `[::1]` is answered `403` on every
  route (a page that points its own host name at this machine carries that name), and `/ingest`
  and `/reindex` refuse a request that a browser marks as coming from a page (an `Origin` header,
  or a `Sec-Fetch-Site` other than `none` or `same-origin`). A client that reaches the service
  under another name, through a port forward or from a container, needs that name in
  `SOURCE_ALLOWED_HOSTS` (comma separated).
  Anything that can post notes can move an asset's status: a `sensitive` change event makes it due
  at once, and a note posted over an existing change or finding note (same id) replaces what that
  note said. The derived inputs are raise-only and `/ingest` cannot write asset files, but the vault
  folder itself is as protected as the file system makes it. With scan proposals switched on, an
  asset that is made due is also proposed to agent-smith, for the target its file declares; a
  person still has to accept the proposal.
- **A test only resets the clock when someone updates `last_test`.** A scan that ran, or findings
  that arrived, change nothing by themselves. Until `last_test` moves, the asset stays due.
- **Deterioration is about evidence, not vulnerability.** See above.
- **The numbers are placeholders.** `H`, `C0`, the weights, the size factor and the spike level were
  chosen, not measured. The same goes for the model's own weights and thresholds. Calibrate them on
  how quickly past test results stopped predicting what the next test found before relying on a
  status.
- **Undated change events count from when Source first saw them**, and when the log has no memory,
  from their file's modification time (see
  [undated events when the log has no memory](#undated-events-when-the-log-has-no-memory)). A `date`
  on the note is always better.
- **The state file is local.** It is not in git and not part of the index. Losing it loses the
  events of notes that have been deleted, every `status_since`, and the first-seen time of undated
  notes whose files were modified since.
- **A parked asset is only woken by recorded change or a spike.** If nothing writes change notes for
  it, it stays parked however old its last test is; that is the model's rule.
- **Size.** Every `GET /assets` checks every note file for changes and scores every asset, on the
  worker thread that also serves `/search` and `/ingest`. With tens of assets and a few thousand
  change notes that takes milliseconds; at 500 assets and 20,000 change notes it was measured at roughly
  half a second per call.
- **Time zone.** Days are counted in the local time of the machine Source runs on.

## 8. Proposing scans to agent-smith

agent-smith has a Scan Scheduler. Source can tell it which assets are due: for every asset that
asks for a scan, the HTTP service **proposes** a one-off scan. The proposal lands in the operator's
Proposals tab in agent-smith. The operator edits it, accepts it or removes it. Only an accepted
proposal goes on the planner and runs. Source runs no scheduler of its own and cannot start, change
or delete a scan.

```
asset file: target, depth ─┐
assessment: scan_requested ┼─▶ decide ─▶ POST /api/schedule ─▶ Proposals tab ─▶ operator accepts ─▶ planner
allow-list (operator) ─────┘              GET  /api/schedule ◀─ what became of it
```

This replaces the earlier idea that agent-smith would poll `GET /assets`. The integration is a
push from Source. `GET /assets` stays what it was, a read endpoint
([reading `/assets`](#reading-assets)).

It is off by default. Off means no thread and no outbound connection.

### Setting it up

1. **Mint a producer token** on agent-smith, as its operator:

   ```http
   POST /api/producer-tokens
   Authorization: Bearer <operator token>
   {"producer": "source"}
   => 201 {"producer": "source", "token": "..."}
   ```

   The token is shown once. It can propose scans and read the plan; it cannot start, edit or delete
   anything. Give each Source instance its own producer name (`source-acme`, `source-lab`): the
   scheduler keeps proposals apart by producer and dedupe key, and revoking one name
   (`DELETE /api/producer-tokens/<producer>`) then stops one instance.

2. **Set the variables** in the environment of `serve_http.py`:

   ```bash
   export SMITH_SCHEDULER_ENABLED=1
   export SMITH_SCHEDULER_URL=http://127.0.0.1:7777
   export SMITH_PRODUCER_TOKEN_FILE=/run/secrets/smith-producer-token    # or SMITH_PRODUCER_TOKEN=...
   export SMITH_SOURCE_NAME=acme-prod                                    # optional, see below
   ```

3. **Declare a target** in each asset file that may be scanned ([targets](#targets)):

   ```yaml
   target: https://api.acme.example
   depth: standard
   ```

4. **Allow the hosts** in `<vault>/assets/_config.md` ([the allow-list](#the-allow-list)):

   ```yaml
   scan_targets: [api.acme.example, "*.staging.acme.example"]
   ```

5. **Start the service and look at `/health`**: the `scheduler` block says whether it is active and,
   under `problems`, why not. `assets.py --propose-dry-run` prints what would be sent without
   sending anything.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `SMITH_SCHEDULER_ENABLED` | off | `1`, `true`, `yes` or `on` turns the integration on. Anything else is off. |
| `SMITH_SCHEDULER_URL` | none | Where agent-smith's dashboard API is. A path prefix is kept (`https://host/smith`). |
| `SMITH_PRODUCER_TOKEN` | none | The producer token. |
| `SMITH_PRODUCER_TOKEN_FILE` | none | A file holding the token on one line. Read again for every cycle, so a rotated token is picked up without a restart. `SMITH_PRODUCER_TOKEN` wins if both are set. |
| `SMITH_SCHEDULER_ALLOW_HTTP` | off | Allows plain `http://` to another machine. See below. |
| `SMITH_SOURCE_NAME` | none | The name under which agent-smith's `sources.yaml` knows this Source. If set it is sent as `source`, which binds the scan to this Source so that its findings are written back here. agent-smith refuses a name it does not know with `400`. |
| `SMITH_SCHEDULER_INTERVAL` | `300` | Seconds between cycles, 30 to 86400. |
| `SMITH_SCHEDULER_LEAD_HOURS` | `24` | `run_at` is the moment of the decision plus this, 1 to 2160 hours. |
| `SMITH_SCHEDULER_UPDATE` | off | `1` posts a pending proposal again when what Source would send has changed (a new reason, a renamed asset, another target). **This overwrites what the operator set on the proposal**; see [posted once](#posted-once). |
| `SMITH_SCHEDULER_REEMIT` | `0` | Seconds after which an unchanged pending proposal is posted again; `0` is never. It overwrites in the same way. See [assumptions](#assumptions-and-what-is-untested). |
| `SOURCE_SCAN_TARGETS` | none | More allow-list entries, separated by commas. |

The integration is active only when it is enabled **and** the URL and a token are there and usable.
Enabled with something missing or wrong, it stays inactive, the service runs as before, and
`/health` and stderr say what is wrong.

The token comes from the environment and nowhere else: not from a command-line argument (it would
show in the process list), not from the vault. It is sent in the `Authorization` header of requests
to the configured host only. It is not written to the state file, to a log line, to `/health`, to
`/assets` or into an error message, and `assets.py` does not read it at all.

The URL is refused when it is not `http://` or `https://`, when it carries a user name or a
password, when it carries a query or a fragment, and when it is plain `http://` to a host other
than `localhost` or a loopback address: that would send the token in the clear.
`SMITH_SCHEDULER_ALLOW_HTTP=1` lifts the last rule, for a network you trust. A message about a
refused URL never quotes it. Certificates of an `https://` URL are verified against the system's
trust store. Redirects are not followed, so the token never goes to a second host: a `3xx` answer
is an error (`redirect`). Proxy variables in the environment are not used.

### Targets

The target of a proposal comes from the asset file and from nowhere else.

| Key | Meaning |
|---|---|
| `target` | What a scan of this asset is aimed at. Leave it out and the asset is never proposed; its proposal state is `no_target`, which is not an error. |
| `depth` | `recon`, `standard` or `thorough`. Default `standard`. agent-smith also has `danger`; Source never proposes it and treats it as invalid. |

Accepted forms of `target`:

| Form | Example |
|---|---|
| `https://host[:port][/path]`, or `http://` | `https://api.acme.example`, `http://10.20.0.5:8080/app` |
| `host[:port]` | `api.acme.example`, `10.20.0.5:8443` |

`host` is a DNS name of letters, digits and hyphens, or an IPv4 address. The path may hold letters,
digits and `._~+/-`. Anything else is refused: a user name or password, a query or a fragment
(both carry credentials often enough), percent-escapes, white space, control characters, characters
outside ASCII, IPv6 literals, address ranges, more than 300 characters, a list of several targets.
The target is sent exactly as it is written.

Neither key can make an asset invalid. A target or depth that cannot be used only means that
nothing is proposed, and the proposal state says why (`invalid_target`, `invalid_depth`).

### The allow-list

A target is only proposed when its host is on a list the operator keeps:

- `scan_targets` in the frontmatter of `<vault>/assets/_config.md`, next to the
  [constants](#constants), and
- `SOURCE_SCAN_TARGETS` in the environment.

Both count. An entry is one of:

| Entry | Allows |
|---|---|
| `api.acme.example` | that host |
| `*.acme.example` | every name below `acme.example`, at any depth; not `acme.example` itself |
| `10.20.0.5` | that address |
| `10.20.0.0/16` | every IPv4 address in the range |

Only the host of the target is matched; the port and the path are free. A name is matched as it is
written: Source does not resolve it, so allowing `10.20.0.0/16` does not allow a name that resolves
into it. An entry that is none of these, a lone `*` included, is ignored and listed under
`warnings` of the `scheduler` block. At most 500 entries.

**An empty allow-list proposes nothing.** That is the state after enabling the integration without
listing a host. `/health` then has `"allow_list_empty": true` and a line under `problems`, every
asset with a target shows `not_allowed`, and the service writes one line in capitals to stderr.

Why both the asset file and the list: `/ingest` refuses every note id under `assets/`, so neither
an asset's `target` nor `_config.md` can be written by posting a note. A person with access to the
vault folder writes both; the list is the second look.

### What is proposed, and when

One proposal per asset that, at the moment of an assessment,

- is valid,
- has `scan_requested` true,
- has a `status.status_since` (it has none when the state file cannot be used),
- has a usable `target` and `depth`, and
- whose target host is on the allow-list.

```http
POST /api/schedule
Authorization: Bearer <producer token>
Content-Type: application/json

{"target": "https://api.acme.example",
 "depth": "standard",
 "schedule_kind": "once",
 "run_at": "2026-12-09T11:00:00Z",
 "label": "Payments API (payments-api) #3f9a1c07be",
 "reason": "Source asset payments-api, Tier 1 Expert-led: Evidence confidence is 36%, below the 50% this tier needs.",
 "dedupe_key": "source:payments-api:2026-12-08T12:00:00+01:00",
 "source": "acme-prod"}
=> 201 {"id": "sch_...", "status": "proposed", "next_fire_at": "2026-12-09T11:00:00+00:00"}
```

| Field | Where it comes from |
|---|---|
| `target`, `depth` | the asset file, checked as above |
| `schedule_kind` | always `once` |
| `run_at` | the moment Source decided, plus the lead (24 hours), in UTC. Fixed for the key once the scheduler has confirmed the proposal. |
| `label` | the asset's name and slug, at most 80 characters of the name, and a mark of ten hex characters that Source uses to find the proposal again |
| `reason` | `Source asset <slug>, <tier>:` and the assessment's `request_reasons`, as one printable line of at most 500 characters |
| `dedupe_key` | `source:<slug>:<status_since>` |
| `source` | `SMITH_SOURCE_NAME`, only if it is set |

No other field is sent: no `scope`, `out_of_scope`, `skills`, `client`, `model`, budgets or
`grace_seconds`. The operator sets those when accepting, or agent-smith's defaults apply.

**Nothing a note says reaches a field other than `reason`.** Notes move the assessment, and the
assessment's sentences ("Evidence confidence is 36% ...", "Change spike: 12.7 change units ...")
are the reason. Those sentences are Source's own, with numbers in them; a note's title, text and
frontmatter are not copied into any of them.

**The dedupe key.** `status_since` moves when the asset's status changes, and also when a spike or
the request for a changed parked asset starts or ends ([endpoints](#5-endpoints)). So one request
for a scan has one key for as long as it lasts, across restarts of either side, and the next
request has another. The scheduler keeps one item per producer and key: posting a key again
updates that item and returns the same id.

#### Posted once

**A proposal is posted once.** On agent-smith a `POST` under an existing key rewrites the whole
item: everything the operator set on the proposal is replaced by what Source sent, and Source
sends no `scope`, `out_of_scope`, `skills`, budgets, `client` or `model`. The read that Source gets
back shows the target, depth, label, time, client and model of a proposal, and not its scope,
exclusions, skills or budgets, so Source cannot see whether the operator set those. An operator
who adds `out_of_scope: [/admin]` and a budget and accepts a day later must find them still there.
So once the scheduler has confirmed a proposal, Source sends nothing more for that key:

- not when the reason changes (it changes by itself as confidence decays, and with every change
  note),
- not when the asset is renamed,
- not when the request is withdrawn and comes back under the same key.

If the asset file changes the **target or depth** while the proposal waits, the proposal on the
scheduler is out of date. Source does not correct it; the asset's proposal block says so
(`pending`, with a `detail` that starts "the asset file now asks for something else"), and the
operator corrects or removes the proposal on the scheduler.

`SMITH_SCHEDULER_UPDATE=1` changes this: a pending proposal is then posted again whenever what
Source would send differs from what it last sent. Use it only when nobody edits proposals before
accepting them, because a `POST` wipes edits Source cannot see. With it on, Source still holds back
when it can see an edit: the first read after a `POST` is the base line, and when a later read
shows the proposal differently in any field of the list (target, depth, label, time, client,
model, recurrence), Source posts nothing more for it. `SMITH_SCHEDULER_REEMIT` posts on a timer and
overwrites in the same way.

**When it runs.** Only inside the HTTP service; `build_index.py`, the MCP server and `assets.py`
never call the scheduler. A cycle follows

- every assessment whose outcome differs from the previous one (after `/ingest`, `/reindex`, a
  `--watch` rebuild, the startup, a `GET /assets`), and
- a timer, every `SMITH_SCHEDULER_INTERVAL` seconds: the service re-assesses the assets by itself,
  so an asset that becomes due only because time passed is proposed without anyone calling
  `GET /assets`.

A cycle is one `GET /api/schedule` and then at most 20 `POST`s; with more to propose, the rest
follows in the next cycle. A cycle with nothing open and nothing to propose makes no call.

**Held back.** Every change of status is a new key, anything on the machine can post the notes
that change a status, and Source cannot delete a proposal. So a new key is not proposed, and its
state is `queued` with a `detail` that starts `held back`, while one of these holds:

| Limit | Value |
|---|---|
| new keys proposed for the asset in the last 24 hours | 4 |
| proposals of the asset still in the Proposals tab (pending or withdrawn) | 3 |
| a proposal for the asset was removed on the scheduler | less than 24 hours ago |
| proposals of all assets still in the Proposals tab | 1000 |

The key is proposed in the first cycle after the limit no longer holds: the operator accepted or
removed old proposals, or the day is over. `/health` counts these under `counts.held`. A removal
therefore keeps an asset out of the Proposals tab for a day, whatever notes arrive; after that a
new status is a new request and is proposed.

The calls are made by one worker thread, not by the thread that serves requests. The service
handles one request at a time, and a scheduler that accepts a connection and then stays silent
would otherwise stall `/search` and `/ingest` for up to ten seconds per call, 21 calls per cycle.
The serving thread hands the worker an immutable plan (what the latest assessment asks for) and
reads an immutable snapshot back for `/health` and `/assets`. The worker alone writes the
`proposals` table, in short transactions that are never held across a network call. Each call has
a 10 second socket timeout and a 30 second limit for the whole call, enforced by a timer that shuts
the connection, so an answer that arrives one byte at a time (status line and headers included)
ends as a `timeout` as well. An answer of more than 1 MB is not used. Stopping the service does not wait for a call that is under way.

### Lifecycle

Source keeps one row per scheduler and dedupe key in the `proposals` table of the state file, so
the lifecycle survives a restart. In every cycle that has something open, it reads
`GET /api/schedule`:

| State | Meaning | What Source does |
|---|---|---|
| `queued` | Decided, not yet confirmed by the scheduler. | Posts it in the next cycle. |
| `pending` | In the Proposals tab. | Nothing; it reads. With `SMITH_SCHEDULER_UPDATE` it posts again when what it would send has changed, and only when the proposal was in this cycle's read as the first read after the last `POST` showed it. |
| `accepted` | No longer a proposal, and found on the plan. | Nothing more for this key. |
| `removed` | Neither a proposal nor on the plan in two reads in a row. | **Never proposes this key again.** |
| `withdrawn` | Source no longer asks: `scan_requested` turned false, the asset file is gone or invalid, the target was taken out or off the allow-list, or the status changed (which is a new key). | Stops emitting the key. Source cannot delete, so the proposal stays in the Proposals tab until the operator removes it. Source keeps reading: it becomes `removed` or `accepted` when the operator acts. |
| `rejected` | The scheduler refused the body (`400`). | Keeps the scheduler's error. Tries again when the asset file changes what would be sent, or after 6 hours. |

- A new `status_since` is a new key and is proposed, also when the previous key was removed
  (a day after the removal at the earliest, see [held back](#what-is-proposed-and-when)).
- A withdrawn key that is asked for again while its proposal is still there (a target that was
  taken out and put back) is `pending` again. Nothing is posted for that: the proposal never left
  the Proposals tab.
- **A proposal is never posted over what the operator did to it**, see
  [posted once](#posted-once). With `SMITH_SCHEDULER_UPDATE` on, that holds for the edits Source
  can see, and not for scope, exclusions, skills and budgets.
- **`run_at` that passes.** When `run_at` passes while the proposal is still pending, Source leaves
  it as it is and sends nothing more for that key, with or without `SMITH_SCHEDULER_UPDATE`; it is
  the operator's to give a new time when accepting. Before the scheduler has confirmed a proposal (it was
  unreachable), `run_at` is renewed when less than half the lead is left.
- A `POST` whose answer never arrived may have landed. The next read finds such a proposal by the
  mark in its label and adopts it instead of posting a second time.
- **The records belong to one scheduler.** Each row carries the scheduler URL it was made on
  (scheme, host, port and path prefix). When `SMITH_SCHEDULER_URL` changes, the rows of the old
  scheduler are kept and not used: what is due is proposed to the new one, and going back finds
  the old records again. Source cannot tell two schedulers apart that answer on the same URL; see
  [limits](#limits-of-the-integration) for a scheduler that was reset and a producer that was
  renamed.
- **The state file must be readable first.** If the stored records cannot be read when the service
  starts (the file is busy or unreadable), nothing is sent; every cycle tries again, and `/health`
  shows `state` as the error class until it works. Starting from nothing would propose again what
  the operator removed.
- Records of accepted and removed proposals are dropped 180 days after they were settled, once
  nothing asks for their key any more. A removed key that is still asked for is remembered for as
  long as it is.

**How "accepted" is recognised.** agent-smith's plan view shows `scheduled_for`, `target`, `depth`,
`label` and `status` per item, and neither an id nor a dedupe key. A proposal that is gone from the
proposals counts as accepted when a plan item, in this order,

1. carries the proposal's `id`, or
2. carries its `dedupe_key` (neither is shown today; both are honoured if a later version shows
   them), or
3. has a `label` that still holds Source's mark, or
4. has the proposed `target` and a `scheduled_for` equal to the proposed `run_at`.

Rule 3 survives an operator who changes the time or the target, rule 4 one who rewrites the label.
Rule 4 names no proposal, only a target and a time, so it is not used for a proposal the scheduler
never confirmed, nor for one that shares its target and `run_at` with another of Source's records
(two assets that declare the same target and were decided in the same cycle).
What is not recognised reads as `removed`:

- a proposal whose label **and** time the operator changed,
- a proposal whose label the operator changed, when another asset with the same target was
  proposed for the same time,
- a proposal accepted for a time that has already passed, or that ran between two reads: the plan
  lists what is still to come,
- a proposal moved more than 180 days ahead, or pushed off a plan of more than 500 items.

For Source `accepted` and `removed` have the same consequence, nothing more is sent for the key,
so the only thing that is wrong in those cases is the word shown.

### When the scheduler says no

| Answer | Source |
|---|---|
| `400`, and any other `4xx` to a `POST` not listed here | marks that key `rejected` with the scheduler's error text (one printable line, at most 200 characters) and goes on with the other keys |
| `401`, `403` | stops: no further call until the token changes (`SMITH_PRODUCER_TOKEN_FILE` is read again every cycle) or the service is restarted. `halted` in `/health` says which. |
| `408`, `429`, `5xx` (`503`: agent-smith's control plane is not running) | backs off: 30 seconds, doubling up to one hour. A `Retry-After` header is honoured when it asks for longer, up to that hour. |
| no connection, a timeout, a TLS error | backs off the same way (`refused`, `timeout`, `tls`, `network`) |
| a redirect | not followed; backs off (`redirect`) |
| `200` to the read without `plan` and `proposals` lists | not the proposals API: nothing is posted to it (`bad_response`). The scheduler before proposals put a posted scan straight on the plan; it has no `GET /api/schedule`, and this check is what keeps Source from posting to it. |
| `201` to a `POST` with a `status` other than `proposed` | stops, and says so loudly (`not_proposed`): that item may run without approval |

The back-off is not kept across a restart. A failure is logged once per kind, not once per try.

### What you see

`GET /health` gains a `scheduler` block:

```http
GET /health
=> {..., "scheduler": {"enabled": true, "configured": true, "active": true,
                       "url": "http://127.0.0.1:7777", "source": "acme-prod",
                       "interval_seconds": 300.0, "lead_hours": 24.0, "update": false,
                       "allow_list_empty": false, "allow_list_entries": 2, "candidates": 3,
                       "counts": {"queued": 0, "pending": 2, "accepted": 1, "removed": 0,
                                  "withdrawn": 0, "rejected": 0, "held": 0},
                       "last_success": "2026-12-08T12:00:00+01:00",
                       "last_error_class": null, "last_error_at": null,
                       "backoff_until": null, "halted": null,
                       "problems": [], "warnings": []}}
```

| Field | Meaning |
|---|---|
| `enabled`, `configured`, `active` | switched on; URL and token present and usable; both |
| `url` | scheme, host, port and path prefix. `null` when the URL was refused. |
| `allow_list_empty`, `allow_list_entries` | see [the allow-list](#the-allow-list) |
| `candidates` | assets the last assessment wants proposed |
| `update` | whether `SMITH_SCHEDULER_UPDATE` is on |
| `counts` | records for this scheduler per state, earlier keys included; `held` is the number of keys that are asked for and [held back](#what-is-proposed-and-when) |
| `last_success` | the last cycle that read the schedule and got through |
| `last_error_class`, `last_error_at` | `timeout`, `refused`, `network`, `tls`, `redirect`, `http_<status>`, `bad_response`, `unauthorized`, `forbidden`, `not_proposed`, `token`, `rejected`, `state` (the state file could not be read or written, so nothing was sent) or `internal`. `null` after a cycle that worked. |
| `backoff_until` | no call before this moment |
| `halted` | `unauthorized`, `forbidden`, `not_proposed` or `token` while nothing is sent |
| `problems` | why it is enabled and not working: a setting, or the empty allow-list |
| `warnings` | allow-list entries and settings that were ignored |

Every entry of `GET /assets` and `GET /assets/<slug>` gains a `proposal` block:

```json
"proposal": {"state": "pending", "detail": null, "id": "sch_...",
             "dedupe_key": "source:payments-api:2026-12-08T12:00:00+01:00",
             "proposed_at": "2026-12-08T12:00:02+01:00", "run_at": "2026-12-09T11:00:00Z"}
```

`state` is one of the lifecycle states above, or the reason nothing is proposed:

| `state` | Meaning |
|---|---|
| `disabled` | the asset would be proposed, and the integration is off or not configured |
| `invalid_asset` | the asset file has errors |
| `no_target` | the asset file declares no target |
| `invalid_target`, `invalid_depth` | see [targets](#targets); `detail` says what is wrong |
| `not_allowed` | the target's host is not on the allow-list, or the list is empty |
| `not_requested` | the asset does not ask for a scan |
| `no_status_since` | the state file cannot be used, so there is no key. Nothing is proposed and nothing is withdrawn until it is back. |

Problems with the asset file are reported before `not_requested`, so a wrong target shows up
before the asset is due. `GET /assets/<slug>` also returns `target` and `depth` as declared.

On stderr, one line per event:

```
scheduler: payments-api: proposed (sch_1f0c..., run_at 2026-12-09T11:00:00Z)
scheduler: payments-api: accepted by the operator (sch_1f0c...)
scheduler: reading the schedule: the scheduler answered 503; next try in 30s
```

`assets.py` shows the same state under each asset that declares a target, from the state file. It
makes no call and does not read the token:

```
payments-api  1     71     36%   Test now  0          20.96     0.97    yes
  - Evidence confidence is 36%, below the 50% this tier needs.
  > proposal: pending, sch_1f0c..., run_at 2026-12-09T11:00:00Z
```

`assets.py --propose-dry-run` prints, for each asset, the body the service would send with the
current environment, or why it would send none.

### Reading `/assets`

`GET /assets` and `GET /assets/<slug>` remain a read endpoint for anything that wants the
assessment: a dashboard, a report, a reviewer of a proposal (the detail view has the plan, the
scope and the objectives). Nothing has to poll them for scans to be proposed. For a reader:

- `scan_requested` is true for a `due` status, for a spike, and for a `parked` asset that has
  changed past its threshold. Read that boolean, not `status.state`.
- `status_since` is `null` when Source cannot use its state file.
- A `500` means the assessment failed; `/health` then has an `error` under `assets`.
- Skip entries with `"valid": false`, and show their `errors` to whoever owns the asset file.
- An empty `assets` list does not always mean that every file was removed. When the vault folder is
  missing (unmounted, say) or `assets/` cannot be listed, `GET /assets` still answers `200` with an
  empty list, with at most a warning.

### After the scan

- **A finished scan does not reset the clock.** `scan_requested` stays true, under the same key,
  until somebody decides that the scan counts as test evidence and updates `last_test` in the asset
  file. Until then nothing new is proposed for the asset (its key is accepted), and it stays listed
  as due.
- **Findings come back as notes.** A scan that is bound to this Source (`SMITH_SOURCE_NAME`) posts
  its findings to `/ingest`. A finding counts against an asset when its note names the asset or one
  of its repositories ([findings](#findings)).
- **agent-smith can name the asset only through the documented hook**: `properties.asset` on a
  SARIF result, or `asset` on a note in the notes shape, holding the asset's slug. A `high` or
  `critical` finding linked that way raises the asset's history. agent-smith's main branch does not
  set either today, and a proposal does not carry the slug in a field of its own (it is in the
  label, the reason and the dedupe key). Until agent-smith passes it on, findings of a proposed
  scan are linked to an asset by a repository, or not at all.
- A linked `high` or `critical` finding can itself move `status_since`: the raised history shortens
  the clock, so an asset that asked only because of a spike, or was parked, can become `due`. That
  is a new key and a new proposal.

### Assumptions and what is untested

**Untested against the real proposals API.** Every test runs against a stand-in on the loopback
interface (`tests/fake_scheduler.py`). The stand-in was written after reading agent-smith's
scheduler code (its routes, the scan request validation, the schedule upsert, as merged into its
main branch on 2026-12-09); nothing has been run against a live agent-smith. What Source relies on:

- `POST /api/schedule` with a producer token creates a proposal and answers `201` with `id`
  (`sch_...`), `status: "proposed"` and `next_fire_at`. Source also accepts `200`.
- A `POST` under an existing producer and dedupe key rewrites that item in place **and makes it a
  proposal again**, also when the operator had accepted or removed it, and it overwrites what the
  operator edited, including fields the read does not show (scope, `out_of_scope`, skills,
  budgets). This is why Source never posts a key that is accepted or removed, never posts a
  proposal its last read did not show, and by default posts a confirmed proposal only once
  ([posted once](#posted-once)). With `SMITH_SCHEDULER_UPDATE` or `SMITH_SCHEDULER_REEMIT` on, two
  gaps are left: edits to fields the read does not show are overwritten, and an operator who
  accepts or edits in the instant between Source's read and its post has that undone, with the
  proposal back in the Proposals tab.
- `GET /api/schedule` answers `plan` (active items still to come within 180 days, at most 500, five
  fields each) and `proposals` (this producer's pending ones, with `id`, `label`, `target`,
  `depth`, `client`, `model`, `run_at`, `recurrence`, `reason`, and without the dedupe key, the
  scope, the exclusions, the skills and the budgets).
- A listed proposal reads the same from one read to the next unless somebody changed it, apart
  from `next_fire_at` and `status`. Source's base line for "edited" is the whole listed item
  without those two; a scheduler that changes another field by itself would make Source take
  every proposal for edited, which only matters with `SMITH_SCHEDULER_UPDATE` on.
- A proposal is not withdrawn by the scheduler when its key is no longer emitted. The issue says
  that to withdraw, a producer stops re-emitting the key; agent-smith's code does not expire a
  proposal, so "withdrawn" on Source's side means that the proposal waits for the operator. If a
  later agent-smith does expire proposals that are not re-emitted, set `SMITH_SCHEDULER_REEMIT`
  (say `3600`) so that a pending proposal is posted again in time; without it Source would take the
  expiry for a removal and never propose that key again. The heartbeat is a `POST`, so it
  overwrites what the operator set on the proposal, like `SMITH_SCHEDULER_UPDATE`.
- `reason` is kept to 500 characters and `label` to 200; Source stays within both.
- `run_at` in the past is accepted by the scheduler; what it does with an accepted item whose time
  has passed (run at once within its grace window, or skip) is agent-smith's.
- `source` must be a name in agent-smith's `sources.yaml`; an unknown one is a `400` for every
  proposal, which shows as `rejected` on all of them.
- `401` for a missing, wrong or revoked token; `403` for something a producer may not do; `503`
  when the control plane is not running.

Where the issue and the code differ, Source follows the issue and is built to be safe under the
code: the issue lists `dedupe_key` among "full fields" of a proposal in the read, the code does not
return it, and Source works with either.

### Limits of the integration

- **A person approves every scan.** Source proposes; it cannot accept. Anything on the machine that
  can post notes can make an asset ask for a scan, and so cause a proposal, for the target the
  asset file declares and no other.
- **Source cannot delete.** Withdrawn proposals stay in the Proposals tab until the operator
  removes them. A status change leaves the old proposal there next to the new one, up to three per
  asset; a fourth request waits until the operator has dealt with the old ones.
- **Source does not correct a proposal.** A changed target, depth or reason is not sent for a
  proposal that is already in the tab, unless `SMITH_SCHEDULER_UPDATE` is on, and then at the cost
  described under [posted once](#posted-once). The reason the operator reads is the one from the
  moment of the proposal; `GET /assets/<slug>` has the current one.
- **A scheduler that forgot, or a renamed producer, looks like a removal.** Source binds its
  records to the scheduler URL and to nothing else. If agent-smith's database is recreated behind
  the same URL, or the token is replaced by one minted under another producer name (the read lists
  only that producer's proposals), every open proposal is missing from two reads in a row and
  becomes `removed`, and those keys are not proposed again. To make Source start over for that
  scheduler, stop the service and delete its rows:
  `sqlite3 <db stem>.state.sqlite "DELETE FROM proposals"`. Everything that is due is then
  proposed again, including what the operator had removed. Keeping the producer name when
  rotating a token avoids this.
- **One-off scans only.** Recurring schedules are not proposed (see the checklist).
- **The state file is the memory.** If it is deleted or moved aside as corrupt, every
  `status_since` is new, so every asset that asks for a scan is proposed again under a new key,
  including ones the operator removed. Proposals made before stay in the tab.
- **An older Source must not open the state file.** The `proposals` table came with version 3 of
  the state file. A Source from before takes a newer file for a foreign one and moves it aside.
- **An unreadable vault withdraws.** While the vault folder is missing, the assets are gone as far
  as Source can tell, and pending proposals become `withdrawn`. They are `pending` again, under
  the same key and without a new `POST`, when the vault is back and they are still in the
  Proposals tab.
- **No address check.** A target is a name the operator wrote and allowed. Source does not resolve
  it and cannot tell where it points.
- **The token's reach is agent-smith's to limit.** Source keeps it out of files and logs; what a
  stolen producer token can do is propose and read the plan.
- **Keep the scheduler URL on a network you trust.** Plain `http://` is only accepted to this
  machine unless you override it.
- **Notes still drive proposals.** Any program on the machine can post a note that makes an asset
  due. What bounds the effect: the target comes from the asset file and the allow-list, the limits
  under [held back](#what-is-proposed-and-when), the `Host` and `Origin` checks that keep web pages
  out ([limits](#7-limits)), and the person who accepts.

### Checklist for the issue

This follows the requirements of the issue "Scheduler integration: enqueue automated pentests onto
Agent-Smith's scheduler" as they were given for this work.

Done, in Source:

- [x] Configuration: scheduler URL, producer token kept as a secret from the environment, an
      explicit switch that is off by default
- [x] Propose a one-off scan with `POST /api/schedule`: `target`, `depth`, `schedule_kind: once`,
      `run_at`, `label`, `reason`, `dedupe_key`, optional `source` binding
- [x] Idempotent on the dedupe key. A confirmed proposal is posted once; updating it in place is
      opt-in (`SMITH_SCHEDULER_UPDATE`), because an update overwrites the operator's edits
- [x] Read `GET /api/schedule` and follow each proposal: pending, accepted, removed
- [x] Withdraw by no longer emitting the key; no delete is attempted
- [x] Errors: `400` per key, `401` and `403` stop, `429`, `5xx` and network errors back off with a
      cap and honour `Retry-After`
- [x] Security: least-privilege token as a secret; URL rules for a trusted network; targets from
      the asset file only, checked and allow-listed; no note content in any field but the reason;
      the token never logged or stored; a person approves every proposal
- [x] Visibility: `/health`, `GET /assets`, `assets.py`, a dry run
- [x] Limits against a status that is made to flap: per asset per day, per asset open, after a
      removal, and overall
- [x] The HTTP service refuses requests from web pages (`Host`, `Origin`), since a posted note can
      now lead to a proposal
- [x] Tests against a loopback stand-in, including that the service stays responsive while the
      scheduler is slow and that nothing is sent while the integration is off

Not done:

- [ ] Run against a live agent-smith. See [assumptions](#assumptions-and-what-is-untested).
- [ ] Recurring proposals (`schedule_kind: recurring` with a `recurrence`). The scheduler accepts
      them; Source has no policy that would produce one. An asset-level setting such as "propose a
      weekly recon" is future work.
- [ ] `scope`, `out_of_scope`, `skills`, `client`, `model`, budgets and `grace_seconds`. They are
      left to the operator; proposing them from the asset file's plan and scope is future work.
- [ ] Anything in agent-smith: passing the asset's slug on to the write-back, a per-producer target
      allow-list on its side, showing an id or dedupe key in the plan view.
- [ ] In agent-smith, a way for a producer to update a proposal without undoing the operator:
      either an `updated_at` or "edited by the operator" mark in the producer's read, or a refusal
      to overwrite a proposal the operator has edited or accepted. Until then updates stay opt-in.
- [ ] Telling a scheduler that was reset, or a producer that was renamed, from an operator who
      removed everything ([limits](#limits-of-the-integration)).
- [ ] Resetting the clock after a scan. `last_test` is still edited by a person.

## 9. Maintaining the port

`asset_model.py` must stay equal to the questionnaire's JavaScript.

- `tests/fixtures/calculator_model.js` is a verbatim copy of the questionnaire's
  `<script id="model">` block.
- `node tests/make_calculator_golden.js` runs that JavaScript on 839 answer sets (the example asset,
  every single-answer variation of it, edge cases for the days field including the ones where
  JavaScript's `Number()` and Python's `float()` disagree, the tier rules and which of them are
  listed, parked assets, and 570 random sets) and writes `tests/fixtures/calculator_golden.json`
  with the full output of each.
- `tests/test_asset_model.py` compares every field of every case with the Python output, numbers
  within 1e-9. The tests need the JSON only, not node.

When the questionnaire changes: replace the copy of the model block, run the generator, port the
change to `asset_model.py`, run the tests.

Two things differ from the JavaScript on purpose. The port raises an error for a missing or unknown
answer, where the JavaScript would quietly score it as 0 (Source validates asset files first, so
this never reaches a user). And `assess()` accepts a clock, which is how the live confidence gets
in while every other line of the model stays in use.
