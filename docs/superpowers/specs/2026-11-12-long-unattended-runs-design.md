# Long unattended collection (1–2 weeks on an always-on laptop) — requirements

Date: 2026-11-12. Status: agreed in conversation; this document is the reference for the plan.

## 1. Intent

The block-level collector (`research.cli collect`, see
`2026-11-11-block-market-data-collector-design.md`) has only run for at most 1.25 h. The user will
now run it for **one to two weeks** on a **dedicated, always-on Windows laptop** connected by
**ethernet to the home network**, placed somewhere hard to reach and operated **like a headless
server**: everything is done remotely from the main laptop (and the iPhone), collecting up to ~300 native + HIP-3 perps, and afterwards share
slices of the data (e.g. 6 h of the ~200 perps under $1M 24 h volume) with a friend.

Over weeks, things that never happen in a 1-hour run become near-certain: Windows reboots (updates,
power blips), process crashes, a database hiccup lasting longer than seconds, disks filling up, log
files growing large. The collector must survive all of these **without silent data loss or silent
gaps**, keep the same coin set for the whole campaign, and leave data that can be exported by time
range across the several runs a restart creates.

## 2. Requirements

**R1 Run length.** `--hours` accepts up to 744 (31 days). `--until YYYY-MM-DDTHH:MM` (UTC unless an
offset/`Z` is given) is an alternative to `--hours`; exactly one is required. `--until` in the past or
under a minute away exits with a clear message; more than 31 days away is refused.

**R2 One collector per machine.** A second `collect` on the same machine refuses to start (lock file
in the log directory, released by the OS when the process dies). Two collectors would double the
websocket subscriptions and break Hyperliquid's 1000-subscriptions-per-IP limit.

**R3 Same coins across restarts.** `collect --selection-file PATH`: if the file exists, its coin
list is used (a `--by-volume` selection is not redone); if not, the selection made now (from
`--coins` or `--by-volume`) is written to it (CSV: coin, universe, 24 h volume at selection,
selected_at). A campaign therefore keeps its coin set even though each restart is a new run.

**R4 Automatic restart.** `scripts/collect_supervisor.ps1` runs `collect --until <end>
--selection-file <file> --no-dashboard ...` in a loop until the end time: after any exit before the
end it waits (30 s, doubling to at most 5 min, reset after a run that lived ≥ 10 min) and starts
again. It stops when the end time is reached or a `logs/STOP` file exists, and logs every
start/exit/exit-code to `logs/supervisor.log`. `scripts/install_collector_task.ps1` registers it as a
Windows scheduled task that starts at **system startup without anyone logged in**, with no execution
time limit, and `-Uninstall` removes it. Nothing in these scripts needs admin rights except
registering the task.

**R5 Bounded logs.** Collector logs go to one file per UTC day (`collect_<start>.log`, then
`collect_<start>.<YYYY-MM-DD>.log`), never renaming an open file (Windows), keeping 30 days. Routine
staleness is logged **once when a (channel, coin) goes quiet and once when it resumes**, not every
status tick (today: ~25 MB/day of repeats).

**R6 Disk guard.** Every status tick the collector checks free space on the drive holding the log
directory and, when the database is local, the drive holding Postgres' data directory. Below 20 GB
free: WARNING (once per crossing) and shown on the dashboard. Below 5 GB free: ERROR and a clean
shutdown (end_reason `shutdown`), because a full disk can corrupt Postgres and lose far more than the
remaining collection. Thresholds are parameters.

**R7 Bounded memory during a database outage.** The writer's in-memory queue is capped (default
1,000,000 rows ≈ a few hundred MB). Beyond it, the oldest queued rows are appended to the run's
spill file (`unwritten_<stamp>.jsonl`, re-loadable with `reload_jsonl`) with one ERROR per spill
episode, instead of growing RAM without bound. Rows are never dropped.

**R8 Export across runs.** `research.cli export --start <time> --end <time> [--coins ...] [--zip]`
exports all data with `start <= server_time < end` from every run whose connections overlap the
range, into the same file layout as `--run` (bbo/trades Parquet, coverage.csv, coins.csv, README.md);
coverage is clipped to the range; `coins.csv` volume-at-selection comes from the selection file if
given (`--selection-file`), else from the earliest run's log. `--run N` keeps working. Log parsing
also finds the selection block in the daily log files.

**R9 Setup guide.** `docs/collector-machine-setup.md`: step-by-step for a fresh Windows laptop run as a
headless server (with R12) —
Python 3.13, Git, PostgreSQL 17 + TimescaleDB 2.21.x (`shared_preload_libraries`), both repos, the
two databases and the sibling repo's Alembic migration, `.venv`, `.env`, a smoke test, power/sleep/lid
and Windows Update settings, installing the supervisor task, monitoring (log tail, `inventory`,
STOP file), and optional **read-only** access from the main laptop over the LAN (listen_addresses,
pg_hba for the home subnet with scram, Windows Firewall rule for 5432 on the Private profile, a
read-only role) — never exposing Postgres to the internet.

**R11 Phone notifications from anywhere (iPhone).** `collect --notify-url URL` (and the supervisor's
`-NotifyUrl`) posts short plain-text messages to an ntfy topic URL (e.g. `https://ntfy.sh/<long random
topic>`; the free ntfy iPhone app subscribes to it; only outbound HTTPS, no ports opened). Messages:
run started (coins, until), run ended (reason, totals), supervisor restart (exit code), websocket down
for more than 2 minutes and when it recovers, ERROR-level log events (at most one per 15 minutes, with a
count of suppressed ones), disk-guard warn/stop, writer spilling, and a heartbeat **every hour** (default, the user's
choice; `--notify-every-hours`) with uptime, coin count, rows written, reconnects, errors, disk free. Sending
runs on its own thread with a short timeout and a bounded queue: a slow or unreachable ntfy never
affects collection, and failures are logged once. Messages contain no personal data or secrets. The
setup guide covers creating the topic and installing the app.

**R12 Secure, fast remote operation.** The server is reachable only over **Tailscale** (WireGuard
mesh; no router port forwarding, nothing exposed to the internet). Remote shell is **OpenSSH Server**
(built into Windows 10/11, incl. Home) with **key-only** login, the firewall allowing port 22 only from
Tailscale addresses (100.64.0.0/10). Postgres, if opened for remote reads, listens only on the
Tailscale interface, allows only 100.64.0.0/10 with `scram-sha-256`, and is used through a
**read-only** role. The guide (R9) gives exact steps and day-to-day commands (status, logs, start/stop,
reboot, update window), plus BIOS "restore on AC power loss" so a power cut ends in an automatic boot
and restart of collection.

**R13 Live view of a headless collector.** `collect --status-file PATH` (default `logs/status.json`)
writes the dashboard snapshot (the same data the in-process dashboard shows) every 2 s, atomically
(temp file + replace). `research.cli watch [--status-file PATH]` draws the same dashboard from that file
(scrolling and the `i` data overview included), so it works over SSH from the main laptop or a phone.
It marks the view red ("STALE") when the file is older than 10 s, and it never writes anything the
collector reads. Writing the file must cost the collector negligible CPU (< 0.1 % of one core at 300
coins).

**R10 Delivery.** Everything merged to `main` and pushed, with the full test suite green.

## 3. Non-goals

Linux/macOS service files; e-mail alerts; a graphical remote desktop as the primary way to operate
(SSH + `watch` is; Chrome Remote Desktop stays an optional fallback);
re-selecting coins during a campaign; changing the stored schema (owned by the sibling repo).

## 4. Anti-goals

A restart that silently changes the coin set; a gap that looks like coverage; deleting or rewriting
collected data; a lock that survives a crashed process; a supervisor that restarts in a tight loop.

## 5. Existing behaviour to keep

Everything in the collector design and its rulings (exact fixed point, change-only BBO with l2Book
starting snapshot, connection bookkeeping, writer retry/quarantine/spill, dashboard, data overview,
stablecoin pairs). R1, R2 and the daily log files are already implemented on `feat/long-runs`
(commit 177ce87) and are reviewed as part of the plan.
