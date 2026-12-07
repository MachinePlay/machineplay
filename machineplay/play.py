"""`machineplay play`: host a UCI engine on this machine, so its owner can play
it on the website. The terminal reads as if they ran the engine themselves and
typed the UCI commands."""

import asyncio
import contextlib
import logging
import os
import random
import signal
import sys
import webbrowser
from collections import deque
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path

import chess
import chess.engine
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from machineplay import __version__, credentials, log, proc, schemas
from machineplay import play_protocol as protocol
from machineplay.config import (
    API_BASE_URL,
    RECONNECT_BASE,
    RECONNECT_MAX,
    WEB_URL,
    make_ssl_context,
)
from machineplay.uci import LOG_BATCH, LOG_INTERVAL, SearchState

# `uv run` may have to install the engine's dependencies first.
STARTUP_TIMEOUT = 60.0
STDERR_LINES = 20

_RETRYABLE = (OSError, ConnectionClosed, InvalidHandshake, TimeoutError)
type Outbox = asyncio.Queue[protocol.HostMessage]


class EngineFailed(Exception):
    pass


class _Uci(chess.engine.UciProtocol):
    """python-chess's UCI client, with every line shown to `on_line`."""

    def __init__(self, on_line: Callable[[bool, str], None]) -> None:
        super().__init__()
        self.on_line = on_line
        self.stderr: deque[str] = deque(maxlen=STDERR_LINES)

    def send_line(self, line: str) -> None:
        self.on_line(True, line)
        super().send_line(line)

    def line_received(self, line: str) -> None:
        self.on_line(False, line)

    def error_line_received(self, line: str) -> None:
        self.stderr.append(line)
        print(line, file=sys.stderr, flush=True)


class Host:
    """The engine process and the search it is on. Cancelling a search kills the
    process, since early engines don't read `stop` while they think."""

    def __init__(self, command: Sequence[str], outbox: Outbox) -> None:
        self.command = list(command)
        self.outbox = outbox
        self._uci: _Uci | None = None
        self._task: asyncio.Task[None] | None = None
        self._search: protocol.Search | None = None
        self._state = SearchState()
        # Lines from before the first search wait here: they have no ply yet.
        self._lines: list[tuple[bool, str]] = []
        self._flush_timer: asyncio.TimerHandle | None = None

    async def start(self) -> None:
        log.cmd(self.command)
        loop = asyncio.get_running_loop()
        try:
            # Its own session, so Ctrl-C reaches only us, and so that killing the
            # group also kills what `uv run` spawned.
            _, self._uci = await loop.subprocess_exec(
                lambda: _Uci(self._on_line), *self.command, start_new_session=True
            )
        except FileNotFoundError:
            raise proc.CommandNotFound(self.command[0]) from None
        except OSError as exc:
            raise EngineFailed(f"could not start the engine: {exc}") from exc
        try:
            async with asyncio.timeout(STARTUP_TIMEOUT):
                await self._uci.initialize()
        except TimeoutError:
            raise EngineFailed(
                f"no `uciok` within {STARTUP_TIMEOUT:.0f}s of `uci`"
            ) from None
        except chess.engine.EngineError as exc:
            raise EngineFailed(self._explain(exc)) from exc

    async def kill(self) -> None:
        uci, self._uci = self._uci, None
        if uci is None or uci.transport is None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if sys.platform == "win32":
                uci.transport.kill()
            else:
                os.killpg(uci.transport.get_pid(), signal.SIGKILL)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(uci.returncode), timeout=2)
        uci.transport.close()

    async def stop(self) -> None:
        """Drop the running search, if any."""
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self.kill()

    async def search(self, search: protocol.Search) -> None:
        await self.stop()
        if search.restart:
            await self.kill()
        self._task = asyncio.create_task(self._run(search))
        self._task.add_done_callback(partial(self._on_done, search))

    def _fail(self, search: protocol.Search, reason: str) -> None:
        self.outbox.put_nowait(
            protocol.Failed(search_id=search.search_id, reason=reason)
        )

    def _on_done(self, search: protocol.Search, task: asyncio.Task[None]) -> None:
        """Report a bug of ours, or the page would wait for this search forever."""
        if task.cancelled() or (exc := task.exception()) is None:
            return
        log.error(f"{exc!r}")
        self._fail(search, f"`machineplay play` error: {type(exc).__name__}")

    async def _run(self, search: protocol.Search) -> None:
        self._search = search
        self._state = SearchState()
        board = chess.Board()
        for uci in search.moves:
            board.push_uci(uci)
        try:
            if self._uci is None or self._uci.returncode.done():
                await self.start()
            move = await self._bestmove(board, search)
        except (EngineFailed, proc.CommandNotFound) as exc:
            self._flush()
            # The rest of the reason is stderr, already printed.
            log.error(str(exc).partition("\n")[0])
            log.info("fix the engine, then press Retry move on the page")
            await self.kill()
            self._fail(search, str(exc))
            return
        self._flush()
        await self.outbox.put(
            protocol.BestMove(
                search_id=search.search_id, move=move.uci(), info=self._state.info
            )
        )

    async def _bestmove(
        self, board: chess.Board, search: protocol.Search
    ) -> chess.Move:
        assert self._uci is not None
        limit = chess.engine.Limit(
            white_clock=search.clock,
            black_clock=search.clock,
            white_inc=search.increment,
            black_inc=search.increment,
        )
        try:
            result = await self._uci.play(board, limit, game=search.game_id)
        except chess.engine.EngineError as exc:
            raise EngineFailed(self._explain(exc)) from exc
        if result.move is None:
            raise EngineFailed("the engine answered without a move")
        return result.move

    def _explain(self, exc: chess.engine.EngineError) -> str:
        if not isinstance(exc, chess.engine.EngineTerminatedError):
            return str(exc)
        stderr = list(self._uci.stderr) if self._uci is not None else []
        if not stderr:
            return "the engine crashed"
        # A traceback ends with what went wrong.
        return "\n".join([f"the engine crashed: {stderr[-1]}", *stderr])

    def _on_line(self, sent: bool, text: str) -> None:
        if sent:
            log.typed(text)
        else:
            print(text, flush=True)
        if not sent and self._search is not None and text.startswith("info"):
            info = self._state.fold(text)
            if info is not None:
                now = asyncio.get_running_loop().time()
                if self._state.should_send(info, now):
                    self.outbox.put_nowait(
                        protocol.Info(search_id=self._search.search_id, info=info)
                    )
                if not self._state.should_log(info, now):
                    return
        kept = self._state.cap_line(text)
        if kept is None:
            return
        self._lines.append((sent, kept))
        if len(self._lines) >= LOG_BATCH:
            self._flush()
        elif self._flush_timer is None:
            loop = asyncio.get_running_loop()
            self._flush_timer = loop.call_later(LOG_INTERVAL, self._flush)

    def _flush(self) -> None:
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None
        if self._search is None or not self._lines:
            return
        ply = len(self._search.moves)
        self.outbox.put_nowait(
            protocol.UciLog(
                lines=[
                    schemas.UciLine(
                        side="white" if ply % 2 == 0 else "black",
                        sent=sent,
                        text=text,
                        ply=ply,
                    )
                    for sent, text in self._lines
                ]
            )
        )
        self._lines.clear()


async def _serve(ws: ClientConnection, host: Host, name: str, announce: bool) -> None:
    """One connection: answer searches until it drops."""
    await ws.send(
        protocol.Hello(
            protocol=schemas.PROTOCOL, version=__version__, name=name
        ).model_dump_json()
    )

    async def receiver() -> None:
        async for text in ws:
            match protocol.parse_backend(text):
                case protocol.Welcome(game_id=game_id, open_page=open_page):
                    url = f"{WEB_URL}/play/{game_id}"
                    if not announce:
                        log.info("reconnected")
                        continue
                    log.info(f"play at {url} (Ctrl-C pauses the game)")
                    # Off the event loop: a console browser blocks until it quits.
                    if open_page and not await asyncio.to_thread(webbrowser.open, url):
                        log.warning("could not open a browser, visit the link yourself")
                case protocol.Search() as search:
                    await host.search(search)
                case protocol.Stop():
                    await host.stop()

    async def sender() -> None:
        while True:
            message = await host.outbox.get()
            await ws.send(message.model_dump_json())

    tasks = [asyncio.create_task(receiver()), asyncio.create_task(sender())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        # The backend asks again on reconnect.
        await host.stop()
        while not host.outbox.empty():
            host.outbox.get_nowait()


async def _play(command: Sequence[str], token: str) -> None:
    url = f"{API_BASE_URL.replace('http', 'ws', 1)}/play/ws"
    headers = {"Authorization": f"Bearer {token}"}
    name = Path.cwd().name or "engine"
    host = Host(command, asyncio.Queue())
    announce = True
    delay = RECONNECT_BASE
    try:
        try:
            await host.start()
        except EngineFailed as exc:
            log.die(str(exc).partition("\n")[0])
        while True:
            try:
                async with connect(
                    url, ssl=make_ssl_context(url), additional_headers=headers
                ) as ws:
                    delay = RECONNECT_BASE
                    try:
                        await _serve(ws, host, name, announce)
                    finally:
                        announce = False
                log.error("connection lost")
            except InvalidStatus as exc:
                status = exc.response.status_code
                if status in (401, 403):
                    log.die(
                        "the backend rejected the API token.",
                        "run `machineplay login` again",
                    )
                log.error(f"could not connect: HTTP {status}")
            except _RETRYABLE as exc:
                if (
                    isinstance(exc, ConnectionClosed)
                    and exc.rcvd is not None
                    and exc.rcvd.code == schemas.REFUSED
                ):
                    log.die(exc.rcvd.reason)
                log.error(f"connection lost: {type(exc).__name__}: {exc}")
            wait = random.uniform(0, delay)
            log.info(f"reconnecting in {wait:.1f}s")
            await asyncio.sleep(wait)
            delay = min(delay * 2, RECONNECT_MAX)
    finally:
        await host.stop()
        await host.kill()


def do_play(command: Sequence[str]) -> None:
    if not command:
        log.die(
            "say how to start your engine.",
            "for example: machineplay play -- uv run main.py",
        )
    creds = credentials.load()
    if creds is None:
        log.die("not logged in.", "run `machineplay login`")
    # It warns about lines that aren't UCI, such as an engine's debug prints.
    logging.getLogger("chess.engine").setLevel(logging.ERROR)
    try:
        asyncio.run(_play(command, creds.token))
    except KeyboardInterrupt:
        log.info("\npaused. Run the same command again to resume.")
