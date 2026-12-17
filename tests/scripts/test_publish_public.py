"""The public export on a toy repo whose expected result is written out by hand."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import publish_public as pp

HOME, HOST = "liam" + "h", "Cloud" + "flare"  # in pieces: this file is published too
SPEC_TEXT = f"Also hosts a site ({HOST},\nunrelated). Old code in `C:\\Users\\{HOME}\\Desktop\\x`.\n"
SPEC_TEXT_REDACTED = "Also hosts a site (unrelated). Old code in `C:\\Users\\<user>\\Desktop\\x`.\n"
SESSION = "Claude-Session: https://claude.ai/code/session_1\n"
GITHUB_TOKEN = 'T = "ghp_' + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8" + '"\n'


def _commit(repo: Path, files: dict[str, str], message: str, day: int, delete: tuple[str, ...] = ()) -> str:
    for name in delete:
        (repo / name).unlink()
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    date = f"2026-01-{day:02d}T00:00:00Z"
    env = {**os.environ, "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@example.com", "GIT_AUTHOR_DATE": date,
           "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@example.com", "GIT_COMMITTER_DATE": date}
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", message], check=True, env=env)
    return pp._git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def private_repo(tmp_path: Path, monkeypatch) -> Path:
    """c0 is the bot (before the public root), c1 the root, c2 touches only a dropped file (pruned), c3 adds a spec
    and a plan and deletes the .ps1 (a dropped path that is not at the tip), c4 has only a session trailer.
    The checked-out branch is wip, not main."""
    repo = tmp_path / "private"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _commit(repo, {"bot.py": "trade()\n", "README.md": "bot\n"}, "bot: trade live", 1)
    root = _commit(repo, {"README.md": "a\n", "CLAUDE.md": "x\n", "scripts/run.ps1": "y\n"}, "remove the bot", 2,
                   delete=("bot.py",))
    monkeypatch.setattr(pp, "PUBLIC_ROOT_COMMIT", root)
    _commit(repo, {"CLAUDE.md": "x2\n"}, "docs: agent notes", 3)
    _commit(repo, {"research/a.py": "A = 1\n", "docs/superpowers/plans/p.md": "p\n",
                   "docs/superpowers/specs/s.md": SPEC_TEXT},
            "feat: a\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n" + SESSION, 4, delete=("scripts/run.ps1",))
    _commit(repo, {"research/c.py": "C = 3\n"}, "fix: c\n\n" + SESSION, 5)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "wip"], check=True)
    _commit(repo, {"research/wip.py": "W = 0\n"}, "wip: unfinished", 6)
    return repo


def _export(private_repo: Path, tmp_path: Path, name: str) -> Path:
    (tmp_path / name).mkdir()
    return pp.export_public_history(private_repo, tmp_path / name)


def test_export_starts_at_the_root_and_drops_paths_empty_commits_and_session_links(private_repo, tmp_path):
    public = _export(private_repo, tmp_path, "w")
    root_subject = pp.PUBLIC_ROOT_MESSAGE.split("\n")[0]
    assert pp._git(public, "log", "--format=%s").split("\n")[:-1] == ["fix: c", "feat: a", root_subject]
    assert pp._git(public, "log", "-1", "--format=%B", "HEAD~2") == pp.PUBLIC_ROOT_MESSAGE + "\n\n"
    assert pp._git(public, "log", "-1", "--format=%B", "HEAD~1") == "feat: a\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n\n"
    assert pp._git(public, "log", "-1", "--format=%B", "HEAD") == "fix: c\n\n"
    assert sorted(pp._git(public, "ls-files").split()) == [
        "README.md", "docs/superpowers/specs/s.md", "research/a.py", "research/c.py"]
    assert "bot.py" not in pp._git(public, "log", "--all", "--name-only", "--format=")
    assert pp._git(public, "for-each-ref", "--format=%(refname)") == "refs/heads/main\n"
    assert (public / "docs/superpowers/specs/s.md").read_text(encoding="utf-8") == SPEC_TEXT_REDACTED
    assert pp.dropped_paths_in_history(public) == []
    assert pp.session_links_in_history(public) == 0
    assert pp.forbidden_text_in_history(public) == []


def test_checks_see_what_the_export_must_remove(private_repo):
    assert pp.dropped_paths_in_history(private_repo) == ["CLAUDE.md", "docs/superpowers/plans/p.md", "scripts/run.ps1"]
    assert pp.session_links_in_history(private_repo) == 2
    assert pp.forbidden_text_in_history(private_repo) == list(pp.FORBIDDEN_PATTERNS)


def test_this_script_and_its_test_pass_the_forbidden_text_check():
    for path in (Path(pp.__file__), Path(__file__)):
        assert not any(re.search(p, path.read_bytes()) for p in pp.FORBIDDEN_PATTERNS), path


def test_export_is_reproducible_and_grows_by_fast_forward(private_repo, tmp_path):
    first = pp._git(_export(private_repo, tmp_path, "w1"), "rev-parse", "HEAD")
    assert pp._git(_export(private_repo, tmp_path, "w2"), "rev-parse", "HEAD") == first

    subprocess.run(["git", "-C", str(private_repo), "checkout", "-q", "main"], check=True)
    _commit(private_repo, {"research/b.py": "B = 2\n"}, "feat: b", 7)
    grown = _export(private_repo, tmp_path, "w3")
    assert pp._git(grown, "rev-parse", "HEAD~1") == first


def test_export_reads_committed_main_only(private_repo, tmp_path):
    subprocess.run(["git", "-C", str(private_repo), "checkout", "-q", "main"], check=True)
    (private_repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (private_repo / "research/a.py").write_text("A = 'uncommitted'\n", encoding="utf-8")
    public = _export(private_repo, tmp_path, "w")
    assert not (public / ".env").exists()
    assert (public / "research/a.py").read_text(encoding="utf-8") == "A = 1\n"


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks not installed")
def test_secret_scan_blocks_a_leaked_key_even_after_it_was_deleted(private_repo):
    pp.scan_for_secrets(private_repo)
    _commit(private_repo, {"research/key.py": GITHUB_TOKEN}, "oops", 8)
    _commit(private_repo, {}, "remove the key", 9, delete=("research/key.py",))
    with pytest.raises(SystemExit, match="gitleaks failed or found possible secrets"):
        pp.scan_for_secrets(private_repo)


@pytest.fixture
def run_main(tmp_path, monkeypatch):
    """Runs main() as if export_public_history had produced `exported`; pushes go to a local bare repo."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    monkeypatch.setattr(pp, "PUBLIC_REMOTE_URL", str(bare))

    def run(exported: Path, *flags: str) -> Path:
        monkeypatch.setattr(pp, "export_public_history", lambda source_repo, work_dir: exported)
        monkeypatch.setattr(sys, "argv", ["publish_public", "--work-dir", str(tmp_path), *flags])
        pp.main()
        return bare
    return run


def _one_commit_repo(tmp_path: Path, files: dict[str, str], message: str = "feat: x") -> Path:
    repo = tmp_path / "exported"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _commit(repo, files, message, 1)
    return repo


@pytest.mark.parametrize("files, message, refusal", [
    ({"CLAUDE.md": "x\n"}, "feat: x", "dropped paths survived"),
    ({"a.py": "A = 1\n"}, "feat: x\n\n" + SESSION, "Claude-Session lines survived"),
    ({"a.md": f"the {HOST} site\n"}, "feat: x", "forbidden text survived"),
    pytest.param({"a.py": GITHUB_TOKEN}, "feat: x", "gitleaks failed or found possible secrets",
                 marks=pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks not installed")),
])
def test_main_refuses_an_unclean_export_and_pushes_nothing(run_main, tmp_path, files, message, refusal):
    with pytest.raises(SystemExit, match=refusal):
        run_main(_one_commit_repo(tmp_path, files, message), "--push")
    assert pp._git(tmp_path / "remote.git", "for-each-ref") == ""


def test_main_pushes_a_clean_export_only_with_push(run_main, tmp_path, monkeypatch):
    monkeypatch.setattr(pp, "scan_for_secrets", lambda repo: None)  # gitleaks itself: the tests above
    exported = _one_commit_repo(tmp_path, {"a.py": "A = 1\n"})
    bare = run_main(exported)
    assert pp._git(bare, "for-each-ref") == ""
    run_main(exported, "--push")
    assert pp._git(bare, "rev-parse", "main") == pp._git(exported, "rev-parse", "HEAD")
