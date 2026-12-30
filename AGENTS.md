# Working on Lexinform

Lexinform follows Polish legislation affecting foreigners from government plans to entry into
force. Help readers act in time. Keep a single Telegram thread as an initiative changes sources.

## Working rules

- Use Python 3.14 and `uv`. From the root, `make sync` installs locked dependencies.
  Local checks need no production access. Run focused tests with `make test ARGS="-n 0 path -k name"`.
- Before each commit run `make check` (Ruff including format check, strict mypy and offline pytest).
  Use `make format` to fix formatting and review the diff. Include only your changes.
  Run `make test-local-http` for CLI/HTTP wiring, `make docs-check` for the docs portal and
  `make web-check` for the site (local PostgreSQL, see [web setup](web/README.md)).
- Commit each finished part locally. No `Co-Authored-By`. Push only when asked.
  Pushing `main` changes the next bot run and deploys the relay after green CI.
- Never inspect or print secrets in `.env`. Keep `.env.example` current. CLI tests must also
  blank Telegram credentials in their own environment (see [test fixtures](tests/conftest.py)).
- Use a [private state copy](CONTRIBUTING.md#against-production-data) for production evidence.
  Read-only audits exclude pipeline runs, even dry runs. A dry run can spend money on triage
  and change review. Follow the [dry-run procedure](.agents/skills/source-command-dry-run/SKILL.md).
- Write code, comments and commits in English. Reader messages are Russian, with RU and EN
  labels in `i18n.py`. Preserve Polish titles and abbreviations.
- **Comments and docstrings are one line each.** Keep only external facts, non-obvious
  constraints or rationale. Put incident history and discovery details in the commit.
- Fully type tests. No local imports or `type: ignore`. Narrow with an assertion only for a
  guaranteed invariant and name its guarantor in the message. Handle real absence explicitly.
- Prefer unit tests. Use `tests/scenario/` and `World` for cross-service or durable behavior.
  Test public behavior. See [test setup](CONTRIBUTING.md#tests) for fakes and live test scope.

## Choose context by change

Read the matching area rules before editing that area. Keep shared instructions here
(`CLAUDE.md` imports this file) and maintain each domain rule only in its area file.

| Change | Rules | Further detail when needed |
| --- | --- | --- |
| Stages, term, baseline, next step, card refresh, re-analysis | [Road](.claude/rules/road.md) | [Legislative process](docs/legislative-process.md) |
| Wording, replies, sittings, joint prints, filings, delivery | [Messages](.claude/rules/messages.md) | [Observation and delivery](docs/process-plans.md) |
| Scans, file selection, keywords, digests, LLM costs | [Documents](.claude/rules/documents.md) | [Text selection](docs/text-selection.md), [costs](docs/llm-cost.md) |
| RPW, RCL, wykaz, linking, consultation letters | [Sources](.claude/rules/sources.md) | [Scraping](docs/rcl-scraping.md) |
| Runs, batches, operator commands, digest, document reviews | [Operations](.claude/rules/operations.md) | [Runbooks](docs/operations/index.md), [commands](docs/operator-commands.md) |
| Sejm API, orka, ELI, Senate, signatories | [API facts](.claude/rules/sejm-api.md) | [Legislative process](docs/legislative-process.md) |
| SQLite migrations, stored formats, restore | [Database](.claude/rules/database.md) | [Schema](docs/reference/database.md), [format rollout](.agents/skills/source-command-state-format/SKILL.md) |

- [Architecture and placement](CONTRIBUTING.md#how-the-code-is-organised). Services depend on
  ports, models and pure helpers. Wire adapters in `container.py`. Use `Clock` for wall time.
  Generic logic uses `Bill` and `TextSource` to avoid branching on sources. Parallelize network
  work only through `concurrency.fan_out`. Consume results and write on the calling thread in
  input order. One and four workers must agree.
- Before committing extraction, trimming, normalization, fingerprint or comparison changes,
  [replay the real corpus](.agents/skills/source-command-corpus-replay/SKILL.md). Compare prior
  matches, inspect changed decisions, inject dates, amounts, negations, scope and references.
  Record coverage and exclusions. Fixtures and similarity alone cannot prove equivalence.
- For product work see [reader behavior](README.md#what-readers-get) and [roadmap](docs/roadmap.md).
  Before a bug hunt read [recurring failures](docs/development/failure-patterns.md) and check
  [known defects](docs/BUGS.md). For docs use the [index](docs/index.md) and [authoring guide](docs/authoring.md).

## Code Review Rules

- A missing source, stage or decision cannot establish closure, cancellation or rejection.
  Require positive evidence. First sight seeds a baseline without replaying old news.
- Record intent before external effects. Never automatically repeat an uncertain delivery,
  batch submission or claimed operator command. Recover through the audited operator path.
- SQLite migrations are append-only. A new persisted format needs a deployed compatible
  reader before the writer starts emitting it. Preserve pending work across restart and restore.
