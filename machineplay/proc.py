"""Every external program runs through here: echoed first, and a missing binary
raises :class:`CommandNotFound` with an install hint."""

import asyncio
import subprocess
import threading
from collections.abc import Sequence

from machineplay import log

_INSTALL_HINTS = {
    "docker": "install Docker Engine: https://docs.docker.com/engine/install/",
    "fastchess": "build it from https://github.com/Disservin/fastchess "
    "and put `fastchess` on PATH (or set FASTCHESS_PATH)",
}


class CommandNotFound(RuntimeError):
    """An external program isn't installed, or isn't on PATH."""

    def __init__(self, program: str) -> None:
        super().__init__(f"`{program}` is not installed or not on PATH")
        self.program = program

    @property
    def hint(self) -> str:
        return _INSTALL_HINTS.get(
            self.program, f"install {self.program} and make sure it is on PATH"
        )


def run(
    argv: Sequence[str],
    *,
    stdin_text: str | None = None,
    capture: bool = False,
    timeout: float | None = None,
    logger: log.Log = log.root,
) -> subprocess.CompletedProcess[str]:
    """Without ``capture`` the child's progress goes straight to the terminal."""
    logger.cmd(argv)
    try:
        return subprocess.run(
            list(argv),
            check=False,
            input=stdin_text,
            capture_output=capture,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        raise CommandNotFound(argv[0]) from None


def converse(
    argv: Sequence[str],
    send: str,
    until: str,
    then: str,
    *,
    timeout: float,
    logger: log.Log = log.root,
) -> str:
    """Send ``send``, wait for a line ``until``, then send ``then`` and return
    the child's output (stdout and stderr). Unlike ``run``'s one-shot stdin, an
    engine can't read ``quit`` before it has answered ``uci``.

    Raises ``subprocess.TimeoutExpired`` if ``until`` doesn't come in time.
    """
    logger.cmd(argv)
    try:
        child = subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except FileNotFoundError:
        raise CommandNotFound(argv[0]) from None
    assert child.stdin is not None and child.stdout is not None
    stdout = child.stdout
    lines: list[str] = []
    answered = threading.Event()

    def read() -> None:
        for line in stdout:
            lines.append(line)
            if line.strip() == until:
                answered.set()
        answered.set()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        child.stdin.write(send + "\n")
        child.stdin.flush()
        if not answered.wait(timeout):
            raise subprocess.TimeoutExpired(list(argv), timeout)
        child.stdin.write(then + "\n")
        child.stdin.close()
        child.wait(timeout=5)
    except (BrokenPipeError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, subprocess.TimeoutExpired) and not answered.is_set():
            raise
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        reader.join(timeout=5)
    return "".join(lines)


async def start(
    argv: Sequence[str],
    *,
    stdout: int | None = None,
    stderr: int | None = None,
    logger: log.Log = log.root,
) -> asyncio.subprocess.Process:
    """In a session of its own, so a Ctrl-C in the terminal reaches only the
    runner, which drains rather than killing its games."""
    logger.cmd(argv)
    try:
        return await asyncio.create_subprocess_exec(
            *argv, stdout=stdout, stderr=stderr, start_new_session=True
        )
    except FileNotFoundError:
        raise CommandNotFound(argv[0]) from None


def version(argv: Sequence[str], *, logger: log.Log = log.root) -> str | None:
    """A tool's version line, or None if it isn't installed or didn't answer."""
    try:
        proc = run(argv, capture=True, timeout=15, logger=logger)
    except (CommandNotFound, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    output = (proc.stdout or proc.stderr or "").strip()
    return output.splitlines()[0] if output else None
