# Working on lexinform

Everything a developer needs: setup, the daily commands, how the tests are built, how to try a
change against real data, how to change the schema, and where each kind of change goes.
Product and domain background lives in `README.md`, `docs/roadmap.md` and
`docs/legislative-process.md`; the rules coding agents follow are in `AGENTS.md` (which `CLAUDE.md` imports) and `.claude/rules/`.

## Setup

```bash
git clone https://github.com/sobolevbel/lexinform && cd lexinform
make sync                     # Python 3.14 and locked bot and development dependencies
cp .env.example .env          # keys are only needed for `analyze`, `preview --to` and `run`
```

`.env` is untracked and holds real secrets: never paste its values anywhere. `ANTHROPIC_API_KEY`
and `OPENAI_API_KEY` are read without a prefix; everything else is `LEXINFORM_*`. Both keys are
needed with the defaults. Triage and change review use Claude (`LEXINFORM_LLM_TRIAGE_MODEL`).
Analysis, amendments, filed-document digests and joint comparisons
(`LEXINFORM_LLM_ANALYSIS_MODEL` / `_AMENDMENTS_MODEL` / `_SUPPLEMENT_MODEL` / `_JOINT_MODEL`)
default to GPT-6.1 Sol through its batch API; an input above its 922k-token ceiling is cut to fit,
and `LEXINFORM_LLM_ANALYSIS_OVERFLOW_MODEL` names the same model (scans are estimated at the
model's tokens a page, ~3,110 for Sol, with its long tier above 272k tokens; the guard shortens an
expensive text or refuses an expensive first-analysis scan). Manual `/analyze`, `force` included,
only acknowledges the queue; unknown submission outcomes stay pending until audited recovery. The
legacy `LLM_BATCH_ENABLED`, `_KINDS`, `_PROVIDER`, `_SYNC_WITHIN_DAYS` and `_MAX_WAIT_HOURS`
settings are still read but override nothing.

## The check before every commit

Run `make` from the repository root to list the shortcuts. They use `uv.lock` with
`--frozen`; no additional Python task runner is needed. GNU Make is required (the
system `make` on macOS works).

```bash
make sync                     # install bot + development dependencies
make check                    # tests, mypy, Ruff and formatting check; no source edits
make format                   # apply formatting
make test                     # offline unit + scenario tests
make test-unit                # unit tests only
make test-scenario            # pipeline scenarios only
make test ARGS="tests/scenario/test_tracking.py -k closure -vv"
make coverage                 # tests with coverage
make lint                     # Ruff, including tools/
make typecheck                # strict mypy
make check-static             # Ruff, formatting and mypy without pytest
make test-integration         # live external services; requires network
make test-local-http          # optional CLI tests with a local HTTP server
make docs                     # documentation preview on port 8001
make docs-check               # strict build + link and content checks
```

`make check` runs the static checks first, followed by the offline bot tests. Docs and web
have separate checks. See [`web/README.md`](web/README.md) for `make web-sync`,
`make web-check` and `make web-serve`. `ARGS` passes shell arguments to test and development
server commands; quote expressions inside it, for example `ARGS="-k 'closure or hearing'"`.
Override the uv command with `make check UV="uv --offline"` after dependencies are installed.

After a push to `main`, use `make release-check RELEASE_SHA=<full-sha>` to check CI and
the relay deployment for that commit. See the [release runbook](docs/operations/index.md#проверить-выпуск-и-автоматическое-обновление-relay)
for waiting and saving a receipt.

Use [the Makefile](Makefile) for the frozen commands behind each check.
CI ([workflow](.github/workflows/ci.yml)) runs the same checks on Python 3.14.
The separate `lint` job installs only the frozen `lint` group; `test` waits for it before
type checking, pytest and the offline corpus slice. Documentation and web jobs run independently.
Commit after each finished part; do not push unless asked. Commit messages are English, subject
and body alike.

Changes to text extraction, trimming, normalization, fingerprints or comparisons also require
a replay of the real `lexinform-corpus` before committing. Compare the previous and candidate
decisions, inspect every lost match and new automatic match, and inject changes to dates, amounts,
negations, scope and legal references. A high similarity score does not establish that a change
is immaterial. Record coverage and exclusions; unit fixtures alone are not enough. Keep corpus
inputs and historical results read-only, and write each experiment's output to a separate path.

Comments and docstrings follow the one-line rule in [`AGENTS.md`](AGENTS.md#working-rules).

## Local documentation

```bash
uv sync --frozen --group docs
uv run --frozen --group docs zensical serve
uv run --frozen --group docs zensical build --strict
uv run --frozen --group docs python tools/check_docs.py
```

Open http://127.0.0.1:8001; stop with Ctrl+C. No keys, database or application services are
needed. Only `docs/` is served. Start at [the portal index](docs/index.md); editing instructions
are in [authoring.md](docs/authoring.md). Generated `site/` and `.cache/` are ignored.

## Running the bot locally

```bash
uv run lexinform show 3039                 # what the API and the local DB know (no keys needed)
uv run lexinform scan --since 2026-08-01   # discovery + both prefilters, prints candidates
uv run lexinform analyze 3039 --force      # can queue paid batch work
uv run lexinform preview 3039              # render the card; --to <chat id> sends it
uv run lexinform run --dry-run             # rolls back SQLite, can incur model costs
uv run lexinform run                       # for real, into the DB at LEXINFORM_DB_PATH
```

### Against production data

The [daily workflow](.github/workflows/daily.yml) checkpoints SQLite to the `state` branch.
For current evidence, fetch that branch first. For an offline investigation, omit the fetch
and report the age of the local snapshot. Run from the repository root in a task-specific shell.

```bash
git fetch origin state || exit 1
LEXINFORM_DB_PATH=$(uv run --frozen python -m tools.state_copy) || exit 1
export LEXINFORM_DB_PATH
sqlite3 -readonly "$LEXINFORM_DB_PATH" 'PRAGMA user_version'
```

The [copy tool](tools/state_copy.py) pins the local `origin/state` commit and restores its trusted
SQL dump through the bot's migration and validation code. It prints the SHA and schema to stderr
and only the private database path to stdout. It does not read settings or start the pipeline.
Stop on failure. In a new shell, set `LEXINFORM_DB_PATH` to that exact path again.
Use `sqlite3 -readonly` for evidence. CLI lookups can contact live sources and populate the copy,
so keep a separate copy for those. Remove only your temporary directory when finished.

### Dry run with live sources

Only run the pipeline when the task calls for it. Use a fresh copy from the preceding section.
This preview disables first analyses and synchronous change reviews while keeping live tracking.

```bash
test -f "${LEXINFORM_DB_PATH:?restore a private copy first}" || exit 1
LEXINFORM_RUN_MESSAGE_ID='' LEXINFORM_TELEGRAM_BOT_TOKEN='' LEXINFORM_TELEGRAM_LOG_CHANNEL_ID='' \
  LEXINFORM_CHANGE_REVIEW_MAX_RATIO=0 uv run --frozen lexinform run --dry-run --max-analyze 0
```

Batch requests are prepared without submission. A new candidate will lack its analysis and card.
Disabling change review can queue a re-analysis that a paid review would have avoided.
Only enable paid calls when requested. A positive `--max-analyze` allows triage and limits first
analyses only. Restore the normal review ratio separately for paid change reviews.
Use `--since YYYY-MM-DD` for a specific window and `--full-track` to check every followed bill.

An RCL page takes ~10 s to render. A run reads one page per new project (plus its catalogs for a
candidate, one catalog for a title miss) and only the changed catalogs of followed projects, six
at a time: a normal run spends seconds on RCL, a backlog of a few days about two minutes. Pass
`--no-rcl` to leave RCL out of a run.

### The same recipes as slash commands

Use these Codex skills by name. Claude Code commands retain their existing names.

| Task | Codex | Claude Code |
| --- | --- | --- |
| Inspect one legislative thread | `$inspect-legislative-bill` | `/bill` |
| Reproduce tracking or delivery defects | `$replay-tracking-defects` | `/bug-hunt` |
| Run local checks | `$run-lexinform-checks` | `/check` |
| Compare document decisions on the corpus | `$replay-legislative-corpus` | |
| Preview a pipeline run | `$preview-pipeline-run` | `/dry-run` |
| Audit completed or interrupted production runs | `$audit-production-runs` | `/last-run` |
| Add or verify a SQLite schema migration | `$migrate-bot-sqlite` | `/migration` |
| Review what readers see | `$review-reader-messages` | `/product-review` |
| Verify a release or investigate the relay | `$verify-relay-release` | `/relay` |
| Change a persisted format across releases | `$roll-out-state-format` | |
| Diagnose queues, storage and saved results | `$diagnose-production-state` | `/state` |

Keep shared commands in the Makefile or tools. When editing a skill, try a representative
request, a nearby request that should skip it and an explicit invocation. Compare versions
in fresh sessions on the same baseline with the same model and tools. Use offline evidence
and external-effect fakes. Record test outcomes, unintended actions, time and token usage
before deciding whether the extra guidance helps.

## How the code is organised

```
models/  → ports.py → adapters/ → services/ → container.py → cli.py
```

- `models/`: pydantic models and pure helpers (`next_phase`, `stage_fingerprint`,
  `latest_text_document`, URL builders). No I/O.
- `ports.py`: the Protocols services depend on (`SejmGateway`, `RclGateway`, `ProjectResolver`,
  `EliGateway`, `LlmAnalyzer`, `Publisher`, `BillRepository`, `Clock`, `TextExtractor`,
  `Downloader`, `TextSource`, `AuthorsResolver`, `RunNotifier`, `CommandInbox`,
  `OperatorReplier`; the relay's `UpdatesSource`, `InboxWriter`, `CommandAcknowledger`).
- `adapters/`: one implementation per external system: `sejm_api` (also the ELI API),
  `rcl_html` (the legislacja.rcl.gov.pl scraper, BeautifulSoup), `pdf_text`, `document_text`
  (Word files, format sniffing), `llm_anthropic` + `llm_prompts`, `telegram` +
  `telegram_format`, `sqlite_repo`, `console` (the dry-run publisher and replier),
  `inbox_files` (the command inbox as a directory), `github_inbox` (the relay's writer).
- `services/`: the phases (`commands`, `discovery`, `rcl_discovery` + `rcl_projects`,
  `text_prefilter`, `analysis`, `publishing`, `pipeline`), `terms` (the current kadencja from
  `/sejm/term`), `lookup` (one bill by number or reference, fetched on first sight; the CLI and
  the commands share it), `listener` (the relay), the seams between sources and the generic
  services (`sources`: `SejmTextSource`, `RclTextSource`, `MetadataOnlySource` behind
  `TextSources`; `documents`: `TextLoader` routing downloads by host; `signatories`), and
  `tracking/` (`service` loop, `pre_print`, `rcl`, `linking`, `acts`, `consultations`,
  `hearings`, `agenda`, `rollover`, `stages`). `delivery` and `posting` own the saved delivery
  queue shared by tracking and `drain-deliveries`; `delivery_schedule` is a pure time policy.
  Services import ports, models and the
  pure modules (`keywords`, `sections`, `agenda`, `authors`, `rcl_letters`, `concurrency`),
  never adapters. Ruff checks direct adapter imports and wall-clock access in services.
- `container.py` wires adapters into services from `Settings`; `cli.py` is typer.

Rules that keep this honest:

- **Adapters hold no business rules.** They translate between an external format and the models.
- **Network in parallel, decisions in order.** `concurrency.fan_out` runs one network step for
  many items; outcomes are consumed in the calling thread, where every DB write happens. Every
  service takes `workers` and must give identical results with 1 and 4.
- **Outages are phase-fatal, everything else is per-bill.** Raise a `ServiceUnavailableError`
  subclass when the whole system is down; anything else costs the bill one attempt.
- **Pending before send.** Every Telegram post has a `publications` row first (see `Poster`).
- **Time comes from the `Clock`.** No `datetime.now()` in services; tests use `FixedClock`.
- **Observation checkpoints include delivery work.** The Sejm tracker builds a pure `BillPlan`;
  RCL, RPW, wykaz, linking, agendas and term rollover prepare source-specific changes. Each
  commits its observation and queued/held delivery atomically. Cards, updates and reminders retry
  from saved snapshots. See [process plans](docs/process-plans.md).
- **A source stays behind its seam.** The analysis and the text prefilter ask a `TextSource`
  where a bill's text is; the formatter and `next_phase` read `Bill.consultation` and `Bill.rcl`,
  never `submission.*` for consultation dates. Skip logic uses `Bill.has_process` (false for
  `RPW/` and `RCL/` rows); `is_pre_print` means the RPW entry only, `is_rcl` the RCL project.

## Tests

```bash
uv run pytest                          # unit + scenario, excluding integration and local_http
uv run pytest -n 0                      # serial run, also useful with -k or --pdb
uv run pytest -n 0 -m local_http         # optional CLI tests with a local HTTP server
uv run pytest -n 0 -m integration       # live external systems, network
uv run pytest tests/scenario/test_tracking.py -k closure -vv
uv run pytest --cov --cov-report=term-missing
```

The default uses `pytest-xdist`, caps automatic worker selection at four processes and
redistributes remaining tests with `worksteal`. Every test still runs. Override it with
`-n 0` for short focused runs, `-s`, or debugging, and `-n 2` on a constrained machine.
`make test-local-http` and `make test-integration` run serially.

Tests marked `local_http` are excluded from the default run, coverage and CI. Run
`make test-local-http` only when a change needs CLI coverage through the local HTTP server
(for example, CLI/container wiring or HTTP configuration); ordinary formatting and business
logic changes do not require them. CLI tests that do not start a server remain in the default run.

Layout:

- `tests/unit/` is one module under test at a time; `tests/scenario/` is the whole pipeline over
  the fakes (every file there builds a `World`), and `tests/integration/` is the live API.
  A test that calls `World()` belongs in `tests/scenario/`, whatever it is about.
- `tests/fakes.py`: in-memory fakes for the ports. They record what was asked of them and can
  fail on demand: `gateway.outages.add("get_process")` (API down), `publisher.fail_on={"3039"}`
  (one post rejected), `publisher.outage_on={...}` (Telegram down),
  `FakeTextExtractor(error=...)`, `FakeLlm(script={"3039": RuntimeError()})`.
- `tests/harness.py`: `World`, the production `Container` built over the fakes and an in-memory
  SQLite (a `Settings` names the fake hosts; `llm`, `extractor`, `publisher_override` and
  `notifier_override` are the container's injection points), plus builders
  (`summary`, `detail`, `submission`, `act`, stage tuples). A scenario test arranges the Sejm and
  RCL (`w.add_bill`, `w.add_rcl_project`, `w.set_stages`, `w.touch`, `w.publish_act`,
  `w.command`, `w.gateway.submissions`), acts (`w.run(...)`) and asserts on the `RunReport`, the
  publisher's records and the database (`w.bill`, `w.publication`, `w.card_id`).
- `tests/settings.py` validates scenario constructor inputs and production defaults without
  environment sources. `tests/database.py` copies a genuinely migrated empty SQLite template
  into an independent in-memory connection for each caller; migration and restore tests still
  exercise their actual paths. Autouse fixtures close factory connections after each test and
  the template at session teardown. `tests/checkpoint_state.py` restores actual
  checkpoint dumps for assertions without building another pipeline, and closes the connection.
- `tests/fixtures/sejm/`: recorded API responses. Refresh with `curl` when the API changes
  (commands below) and keep them small.
- Checkpoint contract matrices use independent SQL/manifest snapshots alongside real Git anchors.
  Every selected function keeps a Git case; crash, unknown-outcome and lost-runner matrices keep
  all Git variants. Adapter, CLI and ownership-race tests always use real Git. Run
  `make test ARGS="--checkpoint-transport=git"` to replay every original case through Git.
  The explicit module allowlist lives in `tests/checkpoint_backends.py`; unsupported snapshot
  operations fail rather than silently falling back to another transport.
- Adapter tests use `httpx2.MockTransport` (`test_sejm_api`, `test_telegram_client`) or a stub
  client (`test_llm_anthropic`); no network in the unit suite.

Conventions:

- Arrange, act, assert, separated by blank lines. One behaviour per test; a sequence of runs is
  fine when the sequence is the behaviour ("posted once, not again"). Take intermediate
  snapshots (`posted = list(w.publisher.updates)`) when a later act would hide an earlier state.
- Assert on observable results (report counters, posts, rows), not on private attributes.
  If a test needs a private, expose the thing properly instead.
- Fully typed (`mypy` runs over `tests/`); no `type: ignore`. Imports at the top of the file.
- Fixture bills: `process_3039` (deputies' bill in committee), `process_1962` (Senate
  amendments, adopted), `process_950` (plenary first reading), `print_3039` and its real PDF.

### Optional mutation audits

The `mutation` dependency group pins `mutmut`; it is installed only when requested.
The config covers delivery scheduling, physical delivery and batch lifecycle functions.
Run the original scheduling and continuation-readiness pilot explicitly:

```bash
uv run --frozen --group mutation mutmut run --max-children 2 \
  'lexinform.delivery_schedule.*' \
  'lexinform.services.message_parts.x_continuation_ready*'
uv run --frozen --group mutation mutmut results
```

Pytest runs serially inside each mutant. Generated sources and progress stay in ignored
`mutants/`; `results` also lists generated mutations outside the executed selection.
Review surviving mutations for missing contracts, equivalent behavior and input preconditions;
timeouts and tool failures are separate outcomes. The pilot is optional and has no CI score gate.

For the delivery/batch campaign, generate mutants with one smoke case, then run the fixed
250-mutation sample across six functions with two workers and a 20-minute deadline:

```bash
uv run --frozen --group mutation mutmut run --max-children 2 \
  'lexinform.services.message_parts.x_freeze_parts__mutmut_1'
uv run --frozen --group mutation python tools/run_mutation_campaign.py out/mutation-campaign
uv run --frozen python tools/analyze_mutation_campaign.py out/mutation-campaign \
  --output out/mutation-matrix.json
```

The runner refuses an existing output directory and verifies production-source hashes.
`tools.mutation_probe` records every relevant test outcome; mutation runs disable pytest's
first-failure stop so the matrix can simulate removals with `--exclude-nodeid`.
Zero exclusive detections identify review candidates, not disposable tests: inspect the
contract, run survivors against other existing tests, and check detection after a proposed removal.
The probe also accepts four explicit `LEXINFORM_MUTATION_FAULT` boundary mutations; names and
transformations live in that module, and no source file is rewritten.

Refreshing fixtures:

```bash
cd tests/fixtures/sejm
curl -s 'https://api.sejm.gov.pl/sejm/term10/processes?limit=20&documentType=projekt%20ustawy' -o processes_page.json
curl -s 'https://api.sejm.gov.pl/sejm/term10/processes/3039' -o process_3039.json
curl -s 'https://api.sejm.gov.pl/sejm/term10/prints/3039' -o print_3039.json
curl -s 'https://api.sejm.gov.pl/sejm/term10/committees/ASW/sittings' | python3 -c 'import json,sys; d=json.load(sys.stdin); json.dump([s for s in d if s["num"] in (133,135,136)], open("committee_sittings_ASW.json","w"), ensure_ascii=False, indent=1)'
curl -s 'https://api.sejm.gov.pl/sejm/term10/proceedings/65' -o proceeding_65.json
```

RCL pages (`tests/fixtures/rcl/`) are saved HTML with the `<script>` blocks removed; the list is
trimmed to three rows and the pager. The letters are the extracted text of two real pisma:

```bash
cd tests/fixtures/rcl
curl -s 'https://legislacja.rcl.gov.pl/projekt/12414100' | sed -E 's#<script.*</script>##g' > projekt_12414100.html
curl -s 'https://legislacja.rcl.gov.pl/projekt/12414100/katalog/13223895' > katalog_13223895.html
curl -s 'https://legislacja.rcl.gov.pl/projekt/12414050' > projekt_12414050.html   # stage 14, RM number
```

## Database schema and migrations

Start at [the schema reference](docs/reference/database.md). `docs/database.html` is an outdated
visual snapshot; the source of truth stays the migration ledger in code.

The schema version is SQLite's `PRAGMA user_version`; the source of truth is the `MIGRATIONS`
tuple in `adapters/sqlite_repo.py` (script `i` brings the database to version `i + 1`,
`SCHEMA_VERSION = len(MIGRATIONS)`). `migrate()` runs every later script in its own transaction.
`dump()` appends `PRAGMA user_version = N;`; `restore()` replays a dump, sets the version it
carries (1 for a legacy dump without the line) and migrates. So the daily workflow
(`db init` → `db restore` → `run` → `db checkpoint`) upgrades old state automatically.

To add a migration:

1. Append one SQL string to `MIGRATIONS`. Never edit or reorder earlier entries. Only additive
   SQL: `ALTER TABLE … ADD COLUMN` (nullable or with a default), new tables and indexes, `UPDATE`
   backfills. SQLite cannot alter a column's type: create a new table, `INSERT … SELECT`, drop,
   rename.
2. Extend the model and `_row_to_bill` / `_row_to_publication`. JSON columns (`summary_json`,
   `analysis_json`, `stages_json`, `submission_json`, `act_json`, `agenda_json`) are pydantic
   dumps: new fields need defaults, removed fields are simply ignored on load, a renamed field
   needs a data migration (`json_set` or a one-off Python step).
3. Extend `test_restore_of_a_v1_dump_applies_every_later_migration` in `test_sqlite_repo.py`
   and restore a [fresh copy](#against-production-data). Verify its version and read a known bill.

There is no schema downgrade. Preserve pending and uncertain work and reconcile external
effects before considering an older dump. Follow the [database rules](.claude/rules/database.md).

## Where a change goes

| I want to… | Touch |
|---|---|
| Add or tune a keyword | `keywords.py` (`KEYWORD_PATTERNS`, `WEAK_PATTERNS`), then a title in `POSITIVE`/`NEGATIVE` in `test_keywords.py`. Patterns are Polish stems with `\b`; err on inclusion, the model decides. |
| Change the prompt or the rubric | `adapters/llm_prompts.py`, bump `PROMPT_VERSION`. Calibrate: `analyze 3039 --force` (expect 4–5), `950` (5), `2699` (2–3), `1962` (not relevant). A new version does not re-analyse published bills. |
| Change a message | `adapters/telegram_format.py` for structure, `i18n.py` for words (RU and EN, `test_i18n` checks parity). Keep HTML to `<b> <i> <a> <code> <pre>` and escape everything from outside. |
| Add a language | A `Labels` instance in `i18n.py`, registered in `LABELS`; the language name in `_LANGUAGE_NAMES` of `llm_prompts.py`. |
| Add a kind of reply | `PublicationKind` + a unique index in a new migration; `Publisher` port + Telegram, console and fake publishers; a `Poster` method; a formatter method; a watcher in `services/tracking/` wired in `service.py`; counters in `TrackingResult`, `RunReport`, `pipeline._track` and the run report line. |
| React to a new Sejm stage type | `stage_type_labels` in `i18n.py` for the label; `models/bill.py::next_phase` if it changes what comes next; keep `_stage_key` in `models/sejm.py` unchanged unless every followed bill should post an update. |
| Add a setting | `settings.py` (with the `LEXINFORM_` prefix), `container.py`, the table in `README.md`, `.env.example` if users should see it. |
| Change what happens at the end of a Sejm term | `services/tracking/rollover.py` (what lapses, what moves), `sqlite_repo.py::list_unfinished_published` / `discontinue_unfinished` / `move_government_rows`, the wording in `i18n.py` (`process_discontinued`, `process_carried_over`), `test_term_rollover.py`. The term itself comes from `services/terms.py`. |
| Add an API endpoint | `SejmGateway` port, `adapters/sejm_api.py` (+ parser), `tests/fakes.py`, a fixture and a test in `test_sejm_api.py`. |
| Read something new from an RCL page | `adapters/rcl_html.py` (a parser per page; CSS selectors, no regexes on markup; raise `RclPageError` when a structural element is missing, tolerate missing details), the model in `models/rcl.py`, a saved page in `tests/fixtures/rcl/`, a test in `test_rcl_html.py`. |
| Change what an RCL event posts | `services/tracking/rcl.py` (detection), `models/rcl.py::rcl_fingerprint` (what counts as a change), `telegram_format.py` + `i18n.py` (words), `test_tracking_rcl.py` and `test_telegram_format_rcl.py`. |
| Add an operator command | `models/commands.py` (`CommandName`, `parse_command`, an `OutcomeStatus` if the answer is a new kind), `services/commands.py` (`_execute` and a method), the reply in `telegram_format.py::command_reply` and `COMMAND_HELP`, a scenario in `test_commands.py`, the list in `docs/operator-commands.md`. A command reads the database through `BillLookup.find_ref` and the sources through `load_ref`; posts go through `PublishingService.publish_bill` (pending row first). |
| Add a text format | `adapters/document_text.py` (`DocumentTextExtractor` picks by magic bytes; PDF, .docx/.docm, .odt, zip packages and legacy .doc via `doc_text.py` exist), a test in `test_document_text.py`; `models/rcl.py::READABLE_EXTENSIONS` and `_format_rank` if RCL publishes it. |

## Deploy and operations

- `.github/workflows/daily.yml` runs the bot twice a day on weekdays, once on weekend days, and pushes the dump to `state`.
  Secrets: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `LEXINFORM_TELEGRAM_BOT_TOKEN`,
  `LEXINFORM_TELEGRAM_CHANNEL_ID`,
  optionally `LEXINFORM_TELEGRAM_LOG_CHANNEL_ID` and `LEXINFORM_RCL_PROXY_URL` — without the
  proxy the RCL phase fails on every scheduled run, because RCL drops connections from
  GitHub-hosted runners (`docs/rcl-proxy.md`). Do not protect the `state` branch.
- `.github/workflows/integration.yml` runs the live checks weekly and pings the log channel when
  something changed under us: the Sejm API (`test_sejm_live.py`) and the three hosts this project
  has been wrong about before — orka's WAF, the register CSV on gov.pl and a print's attachments
  (`test_live_hosts.py`). RCL is not among them: a GitHub runner cannot reach it at all.
- Operator commands: `lexinform republish NUMBER` (post a card again), `lexinform reset NUMBER
  --to analysis_pending` (re-analyse), `--to skipped_prefilter` (silence a false positive); the
  same from the technical channel (`/analyze`, `/show`, `/skip`, `/republish`) through the relay
  on the VPS and the `inbox` branch: `docs/operator-commands.md` (setup, the systemd unit in
  `deploy/`, the rules: one `getUpdates` consumer per bot, test with `--dry-run`).
- Deploying: the bot needs none (`daily.yml` checks out `main` on every run). The relay on the
  VPS is updated by `.github/workflows/deploy-relay.yml` after every green CI on `main`
  (`deploy/update.sh` over SSH with a key bound to that script; secret `MIKRUS_SSH_KEY`).
- The run report in the log channel lists counters, token cost, analysed-but-not-published
  bills and captured warnings; a red run means a phase failed, the state is saved regardless.

## Pull requests

Keep one topic per PR, add tests, run [the checks](#the-check-before-every-commit)
and describe the user-visible effect.
