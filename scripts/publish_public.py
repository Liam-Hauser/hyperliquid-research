"""Build the public mirror of this repo from its committed `main`, check it, and (with --push) publish it.

    python -m scripts.publish_public                 # export + checks into a temp folder; prints a summary
    python -m scripts.publish_public --push          # ... then push to the public repo (fast-forward only)

The public history is a pure function of the private one. git-filter-repo (pinned in requirements-dev.txt)
starts the history at PUBLIC_ROOT_COMMIT (the repo before it was a live-trading bot), drops DROPPED_GLOBS from
every commit, redacts home-server details and strips the session links. Re-running on a longer `main` therefore
reproduces every earlier public commit and the push is a fast-forward. The script never force-pushes: git refuses
a non-fast-forward push, which means the filter changed or private history was rewritten.
Only committed `main` is read (a fresh clone), so the working tree, .env and untracked data cannot leak.
The rewritten clone is left in the work folder for inspection.
"""
import argparse
import fnmatch
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PUBLIC_REMOTE_URL = "https://github.com/Liam-Hauser/hyperliquid-research.git"
BRANCH = "main"

# The commit that removed the live-trading bot; it becomes the public root, so nothing before it is published.
PUBLIC_ROOT_COMMIT = "c4eafa35ec6c117f59ad56051bfedc03576ed950"
PUBLIC_ROOT_MESSAGE = (
    "Start the research-only repository: design spec of the research platform\n\n"
    "The repository started as a live funding-arbitrage bot; that history is not part of this public mirror."
)

# Matched with fnmatch.fnmatch against full paths, exactly as git-filter-repo's --path-glob does ('*' spans '/').
DROPPED_GLOBS = (
    # agent working documents (the design specs stay)
    "CLAUDE.md",
    "docs/REQUIREMENTS.md",
    "docs/superpowers/plans/*",
    "docs/superpowers/notes/*",
    # operating the home collector server
    "docs/collector-server-runbook.md",
    "docs/collector-optional.md",
    "scripts/*.ps1", "tests/mutants_server.json",
    "tests/scripts/_powershell.py", "tests/scripts/test_alert.py", "tests/scripts/test_common.py", "tests/scripts/test_doctor.py",
    "tests/scripts/test_install_collector_task.py", "tests/scripts/test_runbook.py",
    "tests/scripts/test_setup_server.py", "tests/scripts/test_supervisor.py",
    "tests/scripts/test_task_scheduler.py",
    # the live-trading bot: gone because history starts at PUBLIC_ROOT_COMMIT; listed so the check proves it
    "alembic.ini", "alembic/*", "db/*", "config.py", "dashboard.py", "funding_bot.py", "hl_client.py",
    "hl_exchange.py", "main.py", "models.py", "risk.py", "state_store.py", "strategy.py",
    "tests/test_hl_exchange.py", "tests/test_models.py", "tests/test_risk.py", "tests/test_state_store.py",
    "tests/test_strategy.py", "tests/test_trading_engine.py",
)

# Built from pieces so that this file, which is published too, never contains the text it removes.
_HOME_USER = "liam" + "h"
_WEB_HOST = "Cloud" + "flare"
# git-filter-repo --replace-text rules for file contents in every commit (kept specs mention the home server).
REDACTION_RULES = (
    f"C:\\Users\\{_HOME_USER}\\==>C:\\Users\\<user>\\",
    f"regex:{_WEB_HOST},?\\s+(?=unrelated|website)==>",
)
# Must not occur in any object of the public repo (file contents and commit messages), whatever the rules do.
FORBIDDEN_PATTERNS = (rb"Users[\\/]" + _HOME_USER.encode(), b"(?i)" + _WEB_HOST.encode())


def _commit_callback() -> str:
    """Body of git-filter-repo's commit callback: the root's new message, then no Claude-Session lines."""
    return f"""
import re
if commit.original_id == {PUBLIC_ROOT_COMMIT.encode()!r}:
    commit.message = {PUBLIC_ROOT_MESSAGE.encode()!r}
message = re.sub(rb"^Claude-Session:[^\\n]*\\n?", b"", commit.message, flags=re.MULTILINE)
commit.message = message.rstrip(b"\\n") + b"\\n"
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout


def export_public_history(source_repo: Path, work_dir: Path) -> Path:
    """Clone committed `main` of source_repo into work_dir/public and rewrite it; returns the rewritten repo."""
    public_repo = work_dir / "public"
    subprocess.run(["git", "clone", "--quiet", "--no-local", "--single-branch", "--branch", BRANCH, "--no-tags",
                    str(source_repo), str(public_repo)], check=True)
    _git(public_repo, "replace", "--graft", PUBLIC_ROOT_COMMIT)  # no parents: made permanent by the rewrite
    rules_file = work_dir / "redaction_rules.txt"
    rules_file.write_text("\n".join(REDACTION_RULES) + "\n", encoding="utf-8")
    path_args = [arg for glob in DROPPED_GLOBS for arg in ("--path-glob", glob)]
    subprocess.run([sys.executable, "-m", "git_filter_repo", "--quiet", "--force",
                    "--invert-paths", *path_args, "--replace-text", str(rules_file),
                    "--commit-callback", _commit_callback()], cwd=public_repo, check=True)
    return public_repo


def dropped_paths_in_history(repo: Path) -> list[str]:
    """Every path in any commit of repo that DROPPED_GLOBS should have removed (empty when the export is clean)."""
    listing = _git(repo, "rev-list", "--all", "--objects").splitlines()
    paths = {line.split(" ", 1)[1] for line in listing if " " in line}
    return sorted(p for p in paths if any(fnmatch.fnmatch(p, glob) for glob in DROPPED_GLOBS))


def session_links_in_history(repo: Path) -> int:
    return sum(line.startswith("Claude-Session:") for line in _git(repo, "log", "--all", "--format=%B").splitlines())


def forbidden_text_in_history(repo: Path) -> list[bytes]:
    """FORBIDDEN_PATTERNS that occur in any object of repo (empty when the export is clean)."""
    objects = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch-all-objects", "--batch"],
                             check=True, capture_output=True).stdout
    return [pattern for pattern in FORBIDDEN_PATTERNS if re.search(pattern, objects)]


def scan_for_secrets(repo: Path) -> None:
    """gitleaks over every commit; raises with its redacted report when it finds anything (or fails to run)."""
    gitleaks = shutil.which("gitleaks")
    if gitleaks is None:
        raise SystemExit("gitleaks not found on PATH: winget install --id Gitleaks.Gitleaks -e, then open a new shell")
    result = subprocess.run([gitleaks, "git", str(repo), "--redact", "--no-banner", "--log-opts=--all"],
                            capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise SystemExit(f"gitleaks failed or found possible secrets; nothing was pushed:\n{result.stdout}{result.stderr}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--push", action="store_true", help=f"push to {PUBLIC_REMOTE_URL} after the checks pass")
    parser.add_argument("--work-dir", type=Path, help="empty folder for the rewritten clone (default: a temp folder)")
    args = parser.parse_args()

    work_dir = args.work_dir or Path(tempfile.mkdtemp(prefix="publish_public_"))
    public_repo = export_public_history(REPO_ROOT, work_dir)
    if leftovers := dropped_paths_in_history(public_repo):
        raise SystemExit(f"dropped paths survived the rewrite: {leftovers}")
    if links := session_links_in_history(public_repo):
        raise SystemExit(f"{links} Claude-Session lines survived the rewrite")
    if forbidden := forbidden_text_in_history(public_repo):
        raise SystemExit(f"forbidden text survived the rewrite: {forbidden}")
    scan_for_secrets(public_repo)

    commits = _git(public_repo, "rev-list", "--count", "HEAD").strip()
    files = len(_git(public_repo, "ls-files").splitlines())
    print(f"public history ready in {public_repo}: {commits} commits, {files} files at "
          f"{_git(public_repo, 'rev-parse', '--short', 'HEAD').strip()}; no dropped paths, no secrets found")
    if args.push:
        subprocess.run(["git", "-C", str(public_repo), "push", PUBLIC_REMOTE_URL, f"HEAD:{BRANCH}"], check=True)
        print(f"pushed to {PUBLIC_REMOTE_URL}")


if __name__ == "__main__":
    main()
