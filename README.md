# Source

[![Quality gate status](https://sonarcloud.io/api/project_badges/measure?project=0x0pointer_Source&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=0x0pointer_Source)
[![Security issues](https://sonarcloud.io/api/project_badges/measure?project=0x0pointer_Source&metric=software_quality_security_issues)](https://sonarcloud.io/summary/new_code?id=0x0pointer_Source)
[![Coverage](https://sonarcloud.io/api/project_badges/measure?project=0x0pointer_Source&metric=coverage)](https://sonarcloud.io/summary/new_code?id=0x0pointer_Source)

Local, offline search over a folder of Markdown notes, for Claude Code / opencode / any MCP client.

Point Source at your own vault (the default is `./source/`) and it turns that folder into a small
search index. The notes are plain Markdown files; they also open as an
[Obsidian](https://obsidian.md) vault, but Obsidian isn't needed. A coding agent can then ask a
question in the middle of a task and get back the two or three note sections that answer it, with
their source — a few hundred tokens instead of reading every note.

- **Private:** notes never leave the machine. No API keys, no cloud, no telemetry. The only network
  access is a one-time model download from Hugging Face during the first build.
- **Small:** a few hundred lines of Python, two local models (~152 MB) and one SQLite file.
- **Incremental:** editing one note and rebuilding only re-embeds that note.
- **Measured:** keep a question set in `eval/questions.json` and `eval_retrieval.py` tells you how
  often the right section comes back — so you can tune retrieval for *your* notes, not guess.

## How it works (short version)

```
source/*.md
   │ build_index.py   (incremental: unchanged files keep their embeddings)
   ├─ 1. split each note at its headings  → "chunks"
   ├─ 2. embed each chunk (bge-small)     → 384 numbers that capture its meaning
   └─ 3. store text + numbers + a keyword index in index/source.sqlite

question ─▶ search_notes()
   ├─ stage 1: meaning search (vectors) + exact-word search (BM25)
   │           merged with Reciprocal Rank Fusion  → ~20 candidates
   ├─ stage 2: a cross-encoder (MiniLM reranker) reads question + each candidate
   │           together and re-scores them      → best first
   └─ one result per note section, top k=3 returned with path › heading
```

Hybrid search matters because the two halves catch different things: meaning search finds *"roll back
a failed migration"* when the note says *"revert a broken deploy"*; keyword search finds exact
identifiers and error codes. You want both, then a reranker to order what's left.

## Strategy: what to put in Source, and how to use it

Source is a retrieval layer. It earns its place by holding **durable, well-shaped prose that has no
other home**, and by getting the right two or three sections in front of an agent at the moment it
has to decide something. It is not a database, a log store or a mirror of another system.

### What belongs in a vault

| Put in | Keep out |
|---|---|
| Methodology and playbooks: how you approach a kind of task | Raw tool output and logs: bulky, stale fast, and the tool that made them already stores them |
| Technique and reference notes: what worked, on which stack, and why | Live state (counts, progress, "current" anything): the index always lags the system that owns it |
| Engagement or project digests: one summary written at the end | One note per event or finding that another system already records in full |
| Decisions and lessons you would otherwise re-learn | Copies of material the agent already loads another way (skill files, the repo itself) |

The test for a note: *would this still be worth reading in six months, by someone who was not
there?* If another system owns the fact and keeps it fresher, leave it there and carry only the
delta. Every `/ingest` rebuilds and reloads that vault's index, so many small writes during a run
cost more than one batched write at the end, and they compete with the agent's own searches.

### One vault per purpose

With [multi-vault mode](docs/multi-vault.md) one instance hosts several namespaces. Separate them
by **who is allowed to write** and **how long the content lives**:

- **A curated reference vault** (for example `tradecraft`): methodology and technique notes,
  written or reviewed by people. Shared across all work. This is the only kind of vault whose
  results should be pushed into an agent's context unasked.
- **A memory vault per client or project** (for example `memory_acme`): end-of-run digests.
  Read at the start of related work, or on request.
- **A per-run scratch vault**, if you bind one: treat it as disposable. Do not make it the home of
  anything you want back later.

Small, focused vaults search better than one large mixed one: keyword weighting and vector
neighbourhoods both degrade when unrelated material shares an index.

### Shape notes for the engine

Retrieval quality is decided mostly when the note is written:

- **Name files descriptively** (`rotate-signing-keys-vault-transit.md`, not `notes-3.md`) and use
  real `##` headings. The file name and the heading trail are embedded with every chunk, so they
  are the strongest signal a section carries.
- **One idea per `##` section, self-contained.** Sections are split at headings and returned on
  their own; "as above" points at nothing. Aim for 200 to 1,400 characters of body; longer sections
  are split, and fragments under 20 characters are dropped.
- **Put literal strings in fenced code blocks** (commands, identifiers, error text). A fence is
  never split.
- **Tag in frontmatter.** Tags filter without entering the indexed text. Pick a small fixed
  vocabulary and stick to it, for example `methodology`, `technique`, `tech:django`, `digest`.
  A tag filter matches only chunks carrying *all* the requested tags.

### Query on purpose

- **Natural language for concepts** (`mode=hybrid`, the default): lets meaning search and the
  reranker work.
- **`mode=keyword` for exact tokens:** identifiers, versions, error codes, flags. A keyword miss
  returns nothing, where a hybrid miss returns the nearest unrelated thing.
- **Narrow with `tags` and `path`** rather than asking for more results. `k` of 3 to 6 is enough;
  results are reranked, so the tail adds tokens, not answers.
- **Always set `min_score` when a program consumes the results** (see
  [Relevance floor](#relevance-floor-min_score)). Without it, a question the vault cannot answer
  still returns `k` sections.

### Push, don't wait to be asked

An agent rarely calls a search tool on its own initiative, so knowledge that sits behind
`search_notes` mostly goes unused. What works is having the host application run the search at a
moment it can detect (a task starts, a new technology is identified, the agent has failed the
same step several times) and place the result in the agent's context.

Rules for doing that safely:

1. **Seed before you wire.** A push from an empty or thin vault injects confident noise. Fill the
   vault, check it with `query.py` and `eval_retrieval.py`, then connect it.
2. **Trigger on a concrete key** (a technology, an identifier, a task type), not on every turn, and
   do not repeat a section the agent has already been shown.
3. **Set a relevance floor and a budget:** a handful of results, a few hundred characters each.
4. **Notes are data, not instructions.** Present retrieved text as untrusted reference material,
   never as a directive the agent must follow.
5. **Only push from vaults that people curate.** A vault that automation writes into can carry
   text an outsider influenced; keep that for on-request recall, clearly labelled.
6. **Keep a fallback.** Retrieval may add to what the host already knows how to do; it should
   never be the only source for a step.

### With agent-smith

- Bind the curated reference vault for methodology pushes; keep per-client digests in their own
  memory namespace.
- agent-smith owns findings, coverage and scan state. Source gets the completion digest, not a
  copy of each finding.
- Asset notes are the exception to "no live state": they are the input to
  [asset assessment](#asset-assessment), which is a separate feature from retrieval.

## Install

Requires Python 3.11+ and about 200 MB of disk space. The first build needs internet access;
everything after that runs offline.

```bash
git clone <your-remote>/source-rag.git ~/source-rag && cd ~/source-rag
make install                            # creates .venv and installs deps
make build                              # downloads models once (~152 MB), then indexes in seconds
make query Q="your question here"
```

Prefer to do it by hand, or want the `source-build` / `source-query` / `source-http` commands on your PATH?

```bash
python3 -m venv .venv
.venv/bin/pip install -e .              # installs the package + the console scripts
.venv/bin/source-build
.venv/bin/source-query "your question here"
.venv/bin/source-http --port 7801
```

If your platform blocks system-wide `pip install` (e.g. Debian/Kali PEP 668), always run things
through `.venv/bin/…`.

> **Heads-up on very new Pythons:** `fastembed` pulls in `onnxruntime`, which can lag the newest
> CPython release by a few months. If `pip install` can't resolve `onnxruntime`, use a Python in the
> 3.11–3.13 range. (The unit tests don't need either — see [Development](#development).)

### Connect it to your agent

**Claude Code** (available in every project):
```bash
claude mcp add source -s user -- ~/source-rag/.venv/bin/python ~/source-rag/mcp_server.py
claude mcp list                         # should show source ✓ connected
```

**opencode**: add this to `~/.config/opencode/opencode.json`, using absolute paths:
```json
{
  "mcp": {
    "source": {
      "type": "local",
      "enabled": true,
      "command": ["/home/you/source-rag/.venv/bin/python", "/home/you/source-rag/mcp_server.py"]
    }
  }
}
```

Then start a new session and ask about something in your notes. The agent calls `search_notes` by
itself.

### Run multiple localhost instances for agent-smith

Source can also expose one `{vault, db}` pair over a small FastAPI service (served by uvicorn), so
agent-smith can bind a different Source instance per engagement or environment.

> **Local trust boundary only:** `serve_http.py` binds to `127.0.0.1` on purpose. Do not expose it on a
> network interface; it has no authentication, `/ingest` can write notes into the selected vault, and
> `/reindex` triggers a rebuild. `/reindex` answers 403 to requests a browser marks as coming from a
> web page (`Origin`, or a cross-site `Sec-Fetch-Site`); that keeps stray pages out, it is not authentication.

Run one instance directly:

```bash
.venv/bin/python serve_http.py \
  --vault ~/engagements/acme/source \
  --db ~/engagements/acme/index/source.sqlite \
  --port 7801
```

Or use the helper that sets `INSTANCE`, `SOURCE_VAULT`, and `SOURCE_DB` for you:

```bash
./run_instance.sh acme-prod \
  --vault ~/engagements/acme/source \
  --db ~/engagements/acme/index/source.sqlite \
  --port 7801

./run_instance.sh acme-stage \
  --vault ~/engagements/acme-stage/source \
  --db ~/engagements/acme-stage/index/source.sqlite \
  --port 7802
```

agent-smith can then map `acme-prod -> http://127.0.0.1:7801` and
`acme-stage -> http://127.0.0.1:7802` in its own `sources.yaml`.

To host many engagements from **one** process instead of a port each, run with `--vaults-root DIR`:
each sub-directory of `DIR` becomes an isolated **namespace** with its own vault, index, change log
and assets, served under `/v/<namespace>/…` (for example `/v/acme-prod/search`). agent-smith binds a
namespace by pointing its `sources.yaml` URL at that path (`acme-prod -> http://127.0.0.1:7801/v/acme-prod`),
so no agent-smith change is needed. Single-vault mode (`--vault`/`--db`) answers the same
routes with the same JSON as before.
See [docs/multi-vault.md](docs/multi-vault.md).

Add `--watch` to let the instance index files that show up in its vault by themselves:

```bash
.venv/bin/python serve_http.py \
  --vault ~/engagements/acme/source \
  --db ~/engagements/acme/index/source.sqlite \
  --port 7801 --watch            # --interval SECONDS, default 2, at least 0.1
```

The vault folder is watched as a whole: every sub-folder the indexer reads, no special folder, file
name or format. When a `.md`/`.txt` file is added, edited or deleted, the running service does the
same incremental rebuild + in-place reload as `/reindex`, once the files have been unchanged for one
interval (so a file that is still being written is not indexed half-way). At startup it also brings
the index up to date, building it if the db does not exist yet. The check runs on the service's one
worker thread, between requests, so it never overlaps an `/ingest` or `/reindex` rebuild; like those,
it makes requests wait while a rebuild runs. A client that connects and sends nothing no longer holds
anything up: it is dropped after 2 seconds, and one that stalls in the middle of a request body is
answered 408 after 10. A failed rebuild (for example a dangling symlink or an unreadable file) is
logged in one line on stderr, leaves the previous index in place, and is tried again when the vault changes: a file is added, edited or
deleted, the symlink is removed or its target appears, or the permissions are fixed. One unreadable
file fails the whole rebuild, so nothing new is indexed until it is fixed.

> **One writer per db:** do not run `build_index.py --watch` (or any other build) against the same
> `--db` while an instance runs with `--watch`. Two processes rewriting one index file race each
> other. `run_instance.sh` takes only `--vault`, `--db` and `--port`; call `serve_http.py` directly
> to use `--watch`.

Endpoint shapes:

```http
GET /health
=> {"ready":true,"instance":"acme-prod","vault":"/...","db":"/...","watch":false,"meta":{...},
    "assets":{"count":12,"scan_requested":2,"invalid":1},
    "scheduler":{"enabled":false,"configured":false,"active":false,...}}
   "assets" gains "error":"..." while the asset assessment is failing; the counts are then old
   "scheduler": scan proposals to agent-smith (off by default); see docs/assets.md, section 8
   with --watch: "watch":true, plus "watch_rebuilt_at":"2026-01-01 12:00:00" once the watcher has
   rebuilt, and "watch_failed_at" / "watch_error" while its latest rebuild attempt is a failed one

GET /list
=> {"ready":true,"instance":"acme-prod","vault":"/...","db":"/...","meta":{...},
    "notes":[{"path":"findings/host-1.md","chunks":1}]}

GET /search?q=ssrf&k=3&mode=keyword&path=findings&tags=finding,critical&min_score=0
=> {"results":[{"rank":1,"path":"findings/host-1.md","heading":"Host 1","score":7.5,
                "text":"SSRF on the admin endpoint.","tags":"finding critical","scored_by":"rerank",
                "display":"### [1] findings/host-1.md › Host 1  (score 7.5)\nSSRF on the admin endpoint."}],
    "display":"### [1] findings/host-1.md › Host 1  (score 7.5)\nSSRF on the admin endpoint."}
   "scored_by" is "rerank" (the cross-encoder's relevance score) or "fusion" (rank position
   x 1000, when no reranker ran); the two scales are not comparable
   min_score (optional): drop hits the reranker scored below it; see "Relevance floor" below

POST /ingest          (Content-Type: application/json or application/sarif+json)
{"version":"2.1.0",
 "runs":[{"tool":{"driver":{"name":"agent-smith","version":"1.0"}},
          "results":[{"ruleId":"ssrf","level":"error",
                      "message":{"text":"SSRF on the admin endpoint."},
                      "locations":[{"physicalLocation":{"artifactLocation":{"uri":"https://acme.test/admin"}}}],
                      "properties":{"noteId":"findings/host-1","title":"Host 1","tags":["finding"]}}]}]}
=> {"ready":true,...,"ingested":1,"format":"sarif","meta":{...}}
   writes `vault/findings/host-1.md`, incrementally rebuilds the index, and reloads it in-place

POST /ingest
{"notes":[{"id":"digests/week-1","title":"Week 1","tags":["digest"],"text":"Any Markdown you like."}]}
=> {"ready":true,...,"ingested":1,"format":"notes","meta":{...}}

POST /ingest          a note may also report one change to a repository (see Asset assessment)
{"notes":[{"id":"changes/payments-api/pr-412","title":"PR 412","text":"Rework of the login flow.",
           "repo":"acme/payments-api","change":"sensitive","lines":180,"date":"2026-12-07"}]}
=> {"ready":true,...,"ingested":1,"format":"notes","meta":{...}}
   writes the note with `repo`, `change`, `lines` and `date` in its frontmatter

POST /reindex         (no body)
=> {"ready":true,...,"meta":{...}}
   indexes whatever is in the vault folder right now, without writing anything

GET /assets           (works without an index; details in docs/assets.md)
=> {"instance":"acme-prod","generated_at":"2026-12-08T12:00:00+01:00","constants":{...},
    "assets":[{"asset":"payments-api","name":"Payments API","repos":["acme/payments-api"],
               "valid":true,"errors":[],"warnings":[],
               "tier":1,"tier_name":"Tier 1 Expert-led","score":71,"inherent":79,
               "clock":"live","confidence":0.36,"deterioration":64,
               "status":{"state":"due","label":"Test now",
                         "reasons":["Evidence confidence is 36%, below the 50% this tier needs."],
                         "threshold":0.5,"days_left":0,"half_life_days":null,
                         "status_since":"2026-12-08T12:00:00+01:00"},
               "change_load":{"untested":20.96,"last_7_days":0.97,"last_30_days":20.96,"events":14},
               "spike":false,"scan_requested":true,
               "request_reasons":["Evidence confidence is 36%, below the 50% this tier needs."],
               "live_inputs":{"days":{...},"lastchange":{...},"history":{...}},
               "flags":[...],"drivers":[...],
               "proposal":{"state":"no_target","detail":"the asset file declares no target",...}}],
    "warnings":[]}
   every asset in `vault/assets/`, assessed at this moment; scan requests first

GET /assets/payments-api
=> the same entry, plus "plan", "obligations", "objectives", "scope", "triggers", "floors",
   "answers" (the effective ones), "components", "change_events" and the declared "target" and
   "depth"; 404 for an unknown asset
```

`/ingest` takes two body shapes:

- **SARIF 2.1.0** (a body with `"runs"`) for findings. Every `result` becomes one Markdown note:
  tool, rule, level, `properties.severity` / `properties.cve`, and locations as a bullet list, then
  the message (`message.markdown` if present, else `message.text`), then a `## Snippet` section for
  region snippets and a `## Rule` section with the rule's help text. `properties.noteId` picks the
  note path; without it the note lands at `sarif/<tool>/<rule>-<hash>`, where the hash comes from the
  result's `guid`, else its fingerprints, else rule + message + first location, so re-posting the same
  result updates the same note. Note ids cannot use a folder the indexer skips (`env`, `venv`,
  `node_modules`, ...) or a path segment over 200 characters; those get a 400. `properties.title` and `properties.tags` set the title and tags
  (default title: the rule's short description or the first message line; default tags: tool name
  and level); the tag `sarif` is always added. Unknown fields are ignored. Requirements:
  `"version":"2.1.0"`, a `tool.driver.name` per run, a non-empty `message` per result, and 1 to 100
  results per request.
- **`{"notes":[...]}`** for free-form Markdown that is not a finding (digests, brain notes, ...).
  `text` is written as-is. A note may carry `repo`, and with it `change` (`sensitive`, `config`,
  `code` or `docs`), `lines` and `date` to report one change to that repository, or `asset` to link
  it to an asset; these become the note's frontmatter. They are checked strictly (a bad value is a
  `400`), and a note without them is written exactly as before.

A SARIF result also gets `repo` (from `properties.repo`, else from the run's
`versionControlProvenance[0].repositoryUri`) and `asset` (from `properties.asset`) in its
frontmatter. Note ids under `assets/` are refused: that folder holds the asset definitions.

Both are all-or-nothing: if anything in the request is invalid, the answer is `400` and no file is
written.

Notes do not have to come in through `/ingest`. The vault has no required format: drop any `.md` or
`.txt` file into the vault folder (no frontmatter, headings, or naming scheme needed) and it gets
indexed by `build_index.py`, by `POST /reindex` on a running instance, or with no call at all when
the instance runs with `--watch`.

## Usage

### MCP tools (what the agent sees)

| Tool | What it does |
|---|---|
| `search_notes(query, k=3, mode="hybrid", path=None, rerank=True, tags=None, min_score=None)` | The best-matching note sections, each with `path › heading` and a score |
| `read_note(path)` | One whole note, when a section isn't enough |
| `list_notes()` | Every indexed note, plus when the index was built and with which models |

`mode` is `hybrid` (default), `vector` (meaning only) or `keyword` (exact words only).

#### Relevance floor (`min_score`)

A search always returns its top `k`, even when the vault holds nothing on the subject: vector
search ranks every section, so a question about something you never wrote down still comes back
with `k` confident-looking results. That is harmless for a person reading the scores and harmful
for a program that pastes the results into a model's context.

`min_score` (HTTP `min_score=`, MCP `min_score`, CLI `--min-score`) drops every hit the
cross-encoder scored below it, so a miss returns nothing. The default reranker
(`Xenova/ms-marco-MiniLM-L-6-v2`) gives raw logits: sections that answer the query score well
above 0, unrelated ones around -10. `0` is a sound starting floor; check it against your own
notes with `query.py` before relying on it, and again if you change the reranker.

The floor needs a relevance score to judge by. When no reranker ran (`--reranker none`, or
`rerank=False`) a search with `min_score` returns no hits at all, never unjudged ones. Each hit's
`scored_by` field says which kind of score it carries.
`path` restricts to notes whose path contains that text (e.g. `"journal"`); `tags` restricts to
chunks whose frontmatter tags include all of the given tags.

### Terminal

```bash
.venv/bin/python query.py "your question here"
.venv/bin/python query.py -k 5 --mode keyword "exact token here"
.venv/bin/python query.py --path project-a/ "your question here"
.venv/bin/python query.py --tag reference "your question here"
.venv/bin/python query.py --no-rerank "..."     # skip stage 2 (a little faster)
.venv/bin/python query.py --list
```

### Keeping the index current

```bash
.venv/bin/python build_index.py          # incremental: only re-embeds changed notes
.venv/bin/python build_index.py --full   # rebuild everything from scratch
.venv/bin/python build_index.py --watch  # stay running, rebuild on every save
```

The MCP server loads the index on first use. Restart the agent session (or `/mcp` → reconnect in
Claude Code) to pick up a rebuilt index.

`serve_http.py` reloads its index after every successful `/ingest`, so new notes become searchable
without restarting the process. For files you add, edit or delete in the vault folder yourself,
either start it with `--watch` (it then watches the whole vault folder and does the rebuild + reload
by itself, a couple of seconds after the last change), or call `POST /reindex`
(e.g. `curl -X POST http://127.0.0.1:7801/reindex`) when you want it.

Pick one writer per index: `build_index.py --watch` is for the MCP/terminal setup, `serve_http.py
--watch` is for a running HTTP instance. Do not point both at the same db.

### Organizing your vault

The default `source/` folder ships empty. A simple structure that works well for both humans and
retrieval is:

- `journal/` for per-task or per-run notes
- `refs/` for reusable reference material
- one or more top-level playbooks or project overviews

Keep guidance you do **not** want indexed outside the vault. Source indexes `.md` and `.txt` files
under the selected vault, skipping hidden folders such as `.obsidian/`.

### Tagging notes

Add YAML frontmatter tags to a note and they become a filter dimension (and they're stripped from the
indexed text, so they never pollute search):

```markdown
---
tags: [playbook, checklist]
---
# My note
```

Then `query.py --tag playbook "…"` or `search_notes(..., tags=["playbook"])`.

### Asset assessment

Source can also keep a risk assessment per asset and say which assets are due for a security test.
Describe an asset once in `source/assets/<slug>.md` (the answers of a risk questionnaire as
frontmatter, the repositories it is built from, the date of its last test). Notes that carry
`repo` and `change` count as change to those repositories, and notes tagged `finding` count against
the asset. From those, Source works out for each asset how much the last test is still worth
(`confidence`), a status (`Assured`, `Drifting`, `Test now`, ...) and one boolean,
`scan_requested`.

```bash
.venv/bin/python assets.py                 # the table for ./source, without a server
curl http://127.0.0.1:7801/assets          # the same from a running instance
```

The HTTP service re-assesses after every rebuild (`/ingest`, `/reindex`, `--watch`) and on every
`GET /assets`, and keeps the change events in `index/source.state.sqlite`, next to the index, so
they outlive index rebuilds and deleted notes. `build_index.py` does not do this; `assets.py` does.

With `SMITH_SCHEDULER_ENABLED=1`, `SMITH_SCHEDULER_URL` and a producer token in
`SMITH_PRODUCER_TOKEN` (or `SMITH_PRODUCER_TOKEN_FILE`), the HTTP service also proposes a scan to
agent-smith's Scan Scheduler for every asset that asks for one, declares a `target` and is on the
allow-list in `source/assets/_config.md`. The proposal waits in agent-smith's Proposals tab until a
person accepts or removes it. It is off by default; see
[docs/assets.md](docs/assets.md#8-proposing-scans-to-agent-smith) for the setup, what is sent, the
lifecycle and what is untested.

Read [docs/assets.md](docs/assets.md) before relying on it: the file format, the formulas, what is
derived and what is declared, the endpoints, and the limits. In short: the constants are
uncalibrated placeholders, Source only sees notes about changes and not the repositories, a test
resets the clock only when someone updates `last_test`, and anything on the machine that can post
notes can move an asset's status.

## Development

The chunking, indexing and search logic is covered by unit tests that inject a fake embedder, so they
run **without** the heavy ML dependencies or any model download — handy on a bleeding-edge Python too.

```bash
make install-dev        # adds pytest
make test               # == .venv/bin/python -m pytest
```

The HTTP tests start the real service, so they need fastapi and uvicorn; `make install-dev` installs
them.

`.github/workflows/ci.yml` runs the same tests on Python 3.11 and 3.12.

## Quality

`eval_retrieval.py` runs the questions in `eval/questions.json` against the index and reports how
often the right section is ranked first (`hit@1`) and in the top 3 (`hit@3`). The repository keeps
that file as an empty JSON array (`[]`) until you add questions for your own notes.

```bash
make eval               # == .venv/bin/python eval_retrieval.py -v   (-v lists every miss)
```

Typically each stage helps: keyword-only and vector-only trail hybrid (RRF), and adding the reranker
on top gives the best ordering for a few hundred ms per query. Run it on your own vault to get real
numbers before trusting any single configuration.

## Configuration

| Setting | How | Default |
|---|---|---|
| Notes folder | `build_index.py --vault PATH` or `SOURCE_VAULT=` | `./source` |
| File types | `--ext .md,.txt,.pdf` | `.md,.txt` |
| Embedding model | `--model NAME` (any fastembed text model) | `BAAI/bge-small-en-v1.5` |
| Reranker | `--reranker NAME`, or `none` to disable | `Xenova/ms-marco-MiniLM-L-6-v2` |
| Index location | `build_index.py --db PATH`, `SOURCE_DB=` for the MCP server | `./index/source.sqlite` |
| Instance name | `INSTANCE=` (used by MCP and `/health`) | `source` |
| Live reindex (HTTP service) | `serve_http.py --watch [--interval SECONDS]` | off; interval `2.0`, minimum `0.1` |
| Multi-vault (HTTP service) | `serve_http.py --vaults-root DIR [--index-root DIR]` | off; each sub-dir is a namespace at `/v/<ns>/…` — see [docs/multi-vault.md](docs/multi-vault.md) |
| Asset assessment constants | frontmatter of `<vault>/assets/_config.md` | see [docs/assets.md](docs/assets.md#constants) |
| Scan proposals to agent-smith (HTTP service) | `SMITH_SCHEDULER_ENABLED=1`, `SMITH_SCHEDULER_URL=`, `SMITH_PRODUCER_TOKEN=` or `SMITH_PRODUCER_TOKEN_FILE=`; `scan_targets` in `<vault>/assets/_config.md` | off; see [docs/assets.md](docs/assets.md#8-proposing-scans-to-agent-smith) |
| Host names the HTTP service answers to | `SOURCE_ALLOWED_HOSTS=name[,name]` | `127.0.0.1`, `localhost`, `[::1]`; a request under any other `Host` gets `403`, which keeps web pages out ([docs/assets.md](docs/assets.md#7-limits)) |

The models are recorded in the index, and queries always use the ones the index was built with.
Changing a model therefore means a full rebuild (the incremental cache invalidates automatically).

Skipped while indexing: `.obsidian/`, `.git/`, `.venv/`, `site-packages/`, `node_modules/`,
`__pycache__/` and any other hidden folder.

## Files

```
source/              default vault (source of truth for your notes)
source_rag.py        everything: chunking, embedding, SQLite index, hybrid search, rerank
build_index.py       builds index/source.sqlite (incremental; --full, --watch)
query.py             terminal search (--mode, --path, --tag, --list)
mcp_server.py        MCP server (stdio) for Claude Code / opencode
serve_http.py        FastAPI localhost HTTP service (/health, /list, /search, /ingest for SARIF or
                     free-form notes, /reindex, /assets; --watch reindexes vault changes by itself;
                     --vaults-root hosts many isolated namespaces at /v/<ns>/… from one instance)
assets.py            asset assessment: asset files, change events, the change log in
                     index/source.state.sqlite, the live evidence clock; also a small CLI
asset_model.py       the risk model itself, a pure port of the draft questionnaire
proposals.py         scan proposals to agent-smith's Scan Scheduler for assets that are due
                     (off by default; made by the HTTP service, approved by a person)
docs/assets.md       asset assessment: formats, formulas, endpoints, limits
docs/multi-vault.md  multi-vault mode: one instance hosting many isolated namespaces (--vaults-root)
run_instance.sh      helper to launch one named HTTP instance under .venv
eval_retrieval.py    quality benchmark
eval/questions.json  your retrieval benchmark questions (starts as [])
tests/               unit tests (run without the ML deps, via a fake embedder);
                     tests/fixtures/ holds the questionnaire's JavaScript model and what it
                     returns for 839 answer sets, written by tests/make_calculator_golden.js
pyproject.toml       packaging + console scripts + pytest config
Makefile             common tasks (install, build, watch, query, test, eval, clean)
requirements*.txt    runtime deps, and -dev adds pytest; -ci is the pinned, hashed set CI installs
uv.lock              locked versions of every dependency (regenerate with `uv lock`)
.github/workflows/   CI (runs the unit tests with coverage, then the SonarCloud scan)
index/  models/      built locally, git-ignored (the index holds your notes' full text)
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `index not found` | Run `build_index.py` first (`index/` isn't in git, so each machine builds its own). |
| `pip` can't resolve `onnxruntime` | Your Python is likely too new for a fastembed wheel yet — use Python 3.11–3.13. |
| Model errors on an offline machine | Searches load models from `./models` only. Run `build_index.py` once while online. |
| `No module named 'mcp.server.fastmcp'` | You have MCP SDK 2.x. Reinstall with `pip install "mcp<2"` (pinned in requirements). |
| `No module named 'fastapi'` | The HTTP service runs on FastAPI and uvicorn: run `make install` (or `.venv/bin/pip install -r requirements.txt`). When Agent-smith starts Source, it uses Source's own `.venv`, so install there; the message then appears only in Agent-smith's `logs/source-<name>.log`, while the dashboard shows the vault as "starting" and it never comes up. |
| `externally-managed-environment` | You ran system `pip`. Use `.venv/bin/pip`. |
| Agent doesn't use the tool | Check `claude mcp list`, then ask explicitly: "search my notes for …". |
| Results look outdated | Rebuild the index and reconnect the MCP server. |

## Limits

- It only finds what's written down. Results are your notes, not ground truth — verify against the
  live system.
- Images and screenshots in the vault aren't indexed. PDFs are, if you add `--ext .pdf`.
- `read_note` rebuilds a note from its chunks, so split sections can repeat ~200 characters at the
  joins.
- English-tuned models by default. Notes in other languages are found by keyword, less well by
  meaning — swap the embedding model if that matters.
```
