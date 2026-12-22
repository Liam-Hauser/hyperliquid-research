"""Key presses and input modes; the Unix tests drive a real pseudo-terminal."""
import io
import os
import subprocess
import sys
import threading

import pytest

from research.marketdata import terminal, viewer_cli
from research.marketdata.dashboard import TerminalDashboard

unix_only = pytest.mark.skipif(os.name == "nt", reason="termios is Unix-only")


def test_windows_function_keys_are_never_read_as_letters(keyboard):
    keyboard(["\x00", "D", "\xe0", "d", "d"])            # F10, Ctrl+F7-ish, then a real 'd'
    assert [terminal.read_key() for _ in range(4)] == [None, None, "d", None]


def test_windows_arrow_and_page_keys_map_to_names(keyboard):
    keyboard(["\xe0", "H", "\xe0", "P", "\x00", "I", "\xe0", "Q", "\xe0", "G", "\xe0", "O", "\x00", "D"])
    assert [terminal.read_key() for _ in range(7)] == ["up", "down", "pgup", "pgdn", "home", "end", None]


@pytest.mark.parametrize("text, key, rest", [
    ("dq", "d", "q"),
    ("\x1b", "\x1b", ""),                    # Esc on its own quits the viewers
    ("\x1b\x1b", "\x1b", "\x1b"),
    ("\x1b[Aj", "up", "j"),
    ("\x1bOB", "down", ""),                  # application cursor mode
    ("\x1b[6~\x1b[5~", "pgdn", "\x1b[5~"),
    ("\x1b[H", "home", ""),
    ("\x1b[4~", "end", ""),
    ("\x1b[3~q", None, "q"),                 # Delete has no name here: swallowed whole, not Esc + "[3~"
    ("\x1b[1;5Cq", None, "q"),               # Ctrl+Right
    ("\x1b[", None, ""),                     # cut off mid-sequence
])
def test_unix_escape_sequences_are_one_key(text, key, rest):
    assert terminal._split_key(text) == (key, rest)


@pytest.fixture
def pty_stdin(monkeypatch):
    """sys.stdin on a pseudo-terminal, treated as the foreground one; yields (master fd, slave fd)."""
    import pty
    master, slave = pty.openpty()
    monkeypatch.setattr(terminal, "_pending", "")
    monkeypatch.setattr(terminal, "_is_foreground_terminal", os.isatty)
    with os.fdopen(slave, "r") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        yield master, slave
    os.close(master)


def _local_flag(fd: int, name: str) -> bool:
    import termios
    return bool(termios.tcgetattr(fd)[3] & getattr(termios, name))


def _line_mode(fd: int) -> bool:
    return _local_flag(fd, "ICANON")


@unix_only
def test_unix_keys_arrive_one_by_one_without_enter(pty_stdin):
    master, slave = pty_stdin
    with terminal.key_input(sys.stdout):
        assert not _line_mode(slave)
        assert _local_flag(slave, "ISIG")                # Ctrl+C still interrupts
        assert terminal.read_key() is None               # nothing pressed: returns at once
        os.write(master, b"d\x1b[Bq")
        assert [terminal.read_key() for _ in range(4)] == ["d", "down", "q", None]
    assert _line_mode(slave)                             # the shell gets its terminal back


@unix_only
def test_an_arrow_key_that_arrives_in_two_parts_is_not_esc(pty_stdin, monkeypatch):
    master, _ = pty_stdin
    monkeypatch.setattr(terminal, "_ESCAPE_WAIT_S", 10)
    with terminal.key_input(sys.stdout):
        for first, rest, key in ((b"\x1b", b"[B", "down"), (b"\x1b[5", b"~", "pgup")):
            os.write(master, first)
            later = threading.Timer(0.1, os.write, (master, rest))
            later.start()
            assert terminal.read_key() == key
            later.join()


@unix_only
def test_esc_alone_is_a_key(pty_stdin):
    master, _ = pty_stdin
    with terminal.key_input(sys.stdout):
        os.write(master, b"\x1b")
        assert terminal.read_key() == "\x1b"


_VIEWER = """
import fcntl, sys, termios, time
from research.marketdata import terminal
fcntl.ioctl(0, termios.TIOCSCTTY, 0)      # its own session: this terminal is its controlling one
with terminal.key_input(sys.stdout):
    print("ready", flush=True)
    while (key := terminal.read_key()) is None:
        time.sleep(0.01)
print("key", key, flush=True)
"""


@unix_only
def test_a_foreground_process_gets_the_keys_of_its_terminal():
    """The other tests stand in for the foreground check; here a process really owns the terminal."""
    import pty
    master, slave = pty.openpty()
    child = subprocess.Popen([sys.executable, "-c", _VIEWER], stdin=slave, stdout=slave, stderr=slave,
                             start_new_session=True)
    os.close(slave)                                # so that reading the terminal ends when the child does
    killer = threading.Timer(20, child.kill)       # a viewer that gets no key never ends
    killer.start()

    def read_until(text: bytes) -> bytes:
        output = b""
        while text not in output:
            try:
                part = os.read(master, 1024)
            except OSError:                        # Linux; macOS reads nothing instead
                part = b""
            assert part, f"the viewer ended without {text!r}: {output!r}"
            output += part
        return output

    try:
        read_until(b"ready")
        os.write(master, b"q")
        read_until(b"key q")
    finally:
        killer.cancel()
        child.kill()
        os.close(master)                           # before the wait: an exiting process waits for its output to be read
        child.wait()


@unix_only
def test_the_terminal_is_restored_when_the_viewer_raises(pty_stdin):
    _, slave = pty_stdin
    with pytest.raises(KeyboardInterrupt):
        with terminal.key_input(sys.stdout):
            raise KeyboardInterrupt
    assert _line_mode(slave)


@unix_only
def test_a_background_job_leaves_the_terminal_alone(pty_stdin, monkeypatch):
    master, slave = pty_stdin
    monkeypatch.setattr(terminal, "_is_foreground_terminal", lambda fd: False)
    with terminal.key_input(sys.stdout):
        assert _line_mode(slave)
        os.write(master, b"d\n")
        assert terminal.read_key() is None


@unix_only
def test_a_stream_that_is_not_the_terminal_changes_nothing(pty_stdin):
    _, slave = pty_stdin
    with terminal.key_input(io.StringIO()):
        assert _line_mode(slave)


@unix_only
def test_the_dashboard_reads_single_keys_until_it_is_closed(pty_stdin, monkeypatch):
    _, slave = pty_stdin
    dash = TerminalDashboard(size=lambda: (110, 40))      # on the real sys.stdout
    assert _line_mode(slave)                              # nothing changes before the first tick
    dash.tick(lambda: "waiting")
    assert not _line_mode(slave)
    dash.close()
    assert _line_mode(slave)


@unix_only
def test_inventory_reads_single_keys_while_it_runs(pty_stdin, monkeypatch, db_url):
    _, slave = pty_stdin
    seen = []
    monkeypatch.setattr(viewer_cli, "dashboard_supported", lambda stream: True)
    monkeypatch.setattr(viewer_cli, "run_viewer", lambda view, **kw: seen.append(_line_mode(slave)))
    viewer_cli.run_inventory(None)
    assert seen == [False] and _line_mode(slave)


def test_no_usable_stdin_means_no_keys(monkeypatch):
    monkeypatch.setitem(sys.modules, "msvcrt", None)     # ImportError on every platform: the Unix path
    monkeypatch.setattr(terminal, "_pending", "")
    for stdin in (None, io.StringIO("d")):
        monkeypatch.setattr(sys, "stdin", stdin)
        assert terminal.read_key() is None
