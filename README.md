# Caverns of Time

A recorded timeline for PostgreSQL. Caverns of Time is a generic Python library and CLI that will give a
database a past you can query: which schema changes were applied and when, what opted-in tables looked
like at an earlier run, and whether anything changed outside the timeline.

**Status: in development, nothing released.** Phase 0 (the development process), Phase 1 (Nozdormu),
Phase 2 (Chromie and Infinite), Phase 3 (Epochs), Phase 4 (Hardening) and Phase 5 (Murozond) are built; the CLI is installed with the
`cli` extra (`pip install 'caverns-of-time[cli]'`). `ROADMAP.md` holds the plan and its status.

## Components

Named after the keepers of time in Warcraft lore. Each arrives in its roadmap phase.

| Component | Role | Phase |
|---|---|---|
| **Nozdormu** | Migration ledger: ordered, checksummed, append-only record of every applied step | 1 |
| **Chromie** | CLI and query API | 2 |
| **Infinite** | Drift detector: live schema versus what the ledger says | 2 |
| **Epochs** | Run-level snapshots of opted-in tables | 3 |
| **Murozond** | Destructive-change guard on a changeset before apply | 5 |
| **Timewalking** | Rebuild the schema at a past ledger version in a scratch database | 6 |

The name and the component codenames are a homage to World of Warcraft. This project is not affiliated with,
endorsed by or sponsored by Blizzard Entertainment.

## Install

For development (Python 3.11 or newer, Docker for the test database):

```bash
git clone https://github.com/Deluha/caverns-of-time.git
cd caverns-of-time
pip install -e ".[dev]"
pre-commit install
python dev_tools/database.py start
python dev_tools/verify.py
```

A Codespace or Dev Container sets all of this up itself (`.devcontainer/devcontainer.json`).

Adopting the tool in a project with an existing database: `ADOPTING.md`.

## Repository layout

| Path | Holds |
|---|---|
| `caverns_of_time/` | The package (`caverns_of_time/README.md`) |
| `dev_tools/` | The verify command, the checkers, the test-database command (`dev_tools/README.md`) |
| `tests/` | The test suite; database tests run against PostgreSQL 18 (`tests/README.md`) |
| `.claude/` | The Claude Code development process: guide, agents, hooks, skills |
| `.github/` | CI workflows |

## Development process

`CLAUDE.md` holds the operating principles, the nine hard rules and the ask-first list; the development
skill under `.claude/skills/` routes each task to its one authoritative file. `CONTRIBUTING.md` covers
setup, the QA gates and the PR flow. The process is ported from an existing project and adapted to this
library.

## Stability

The public surface is what `caverns_of_time/README.md` documents: each component's exports, the CLI's commands,
flags, exit codes, text layout and JSON output, the ledger schema and checksum, and the epoch table layout.
Known gaps: its "Known limitations".

| Promise | Rule |
|---|---|
| 0.x patch release | Never breaks the public surface |
| Breaking change | Only in a minor release, with an Upgrade section in `RELEASE_NOTES.md` |
| Deprecation | Warns (`DeprecationWarning`, or a CLI warning on stderr) for at least one minor release first |
| Ledger or checksum change | Ships as a new step of Caverns' own ledger; recorded history is never invalidated |
| JSON documents | Carry `schema_version`; an added key is not a breaking change |

## Supported versions

| Component | Version |
|---|---|
| Python | 3.11 to 3.15, tested in CI |
| PostgreSQL | 18 is the tested version; other versions are untested |

## Release & versioning

The version is stated once, in `pyproject.toml`. `RELEASE_NOTES.md` records what shipped; `ROADMAP.md`
records what is planned and leaves a release's section when that release is tagged.

## Licence

MIT (`LICENSE`).
