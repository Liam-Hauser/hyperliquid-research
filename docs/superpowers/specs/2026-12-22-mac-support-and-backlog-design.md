# Mac support, CI and the open backlog (design, 2026-12-22)

Status: scope approved by the owner on 2026-12-22 ("yes this all looks good. it does need to run well here on this
mac too").

## Why
- The owner now works on a Mac as well as on Windows 11. On the Mac, `collect` cannot start (its instance lock imports
  `msvcrt`), the dashboard ignores every key press, nothing keeps the machine awake, and 71 tests fail.
- 18 issues are open, and the private repository has no CI: the workflow runs only in the public mirror, without a
  database, so the integration tests run nowhere automatically.

## Requirements
1. **Mac.** Every command of `research.cli` works on macOS as on Windows. The full suite passes with a TimescaleDB
   test database; only the Windows-only server-script tests and the opt-in tests skip.
2. **Tooling.** `ruff` and `mypy` are configured and clean. CI runs on Linux with TimescaleDB and on Windows.
3. **Backlog.** Every item of issues #1, #2, #5-#8, #10-#13 and #15-#20 is fixed, with a test where one is possible,
   or listed with the reason it was not.
4. **Lean.** Test-only parameters and dead code go. A platform difference has one home and no wrapper layers.

## Limits
- No schema change, no write to `hl_general`, no contact with the collection server or its campaign (until
  2026-12-25 23:00 UTC), no connection to the reference database.
- Nothing is merged: one draft pull request per stage, each branch on top of the previous one.
- Out of scope: #3 (a channel registry: its issue says to wait for the next channel) and #4 (needs the server).

## Design of the platform layer
| What | Windows | macOS | Linux | Home |
| --- | --- | --- | --- | --- |
| One collector per machine | `msvcrt.locking` | `flock` | `flock` | `collect_cli.InstanceLock` |
| Lock file | `%PROGRAMDATA%` | `/var/tmp` | `/var/tmp` | `collect_cli.default_lock_path` |
| No idle sleep | `SetThreadExecutionState` | `caffeinate -i -w <pid>` | none | `keepawake.py` |
| Single key presses | `msvcrt` | `termios` cbreak | `termios` cbreak | `terminal.py` |
| Resident memory | `GetProcessMemoryInfo` | `proc_pidinfo` | `/proc/self/statm` | `procstats.py` |
| `pg_dump` lookup | `Program Files` | Homebrew, Postgres.app, EDB | distribution folders | `backup.py` |

The lock file is not in `$TMPDIR`: that folder is per user on macOS, and the websocket limit is per IP address.

## Stages
1. Platform layer, `ruff`, `mypy`, CI (#2, #18).
2. Correctness: #20, #6, #5.
3. Lean code: #1, #7.
4. Server tooling: #8, #10-#13, #16, #17.
5. Setup: #15, #19.

Each stage: tests, mutation testing of what changed, an independent review of the diff, then the commit.
