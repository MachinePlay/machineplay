import asyncio
import os
import random
import signal
import socket
import ssl
from collections.abc import Callable
from uuid import UUID

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from machineplay import __version__, credentials, hardware, log, proc, schemas
from machineplay.config import (
    BACKEND_URL,
    ENGINE_MEMORY_MB,
    MAX_GAMES,
    RECONNECT_BASE,
    RECONNECT_FAST_FOR,
    RECONNECT_FAST_MAX,
    RECONNECT_MAX,
    RECONNECT_RESET_AFTER,
    RUNNER_ID,
    TELEMETRY_INTERVAL,
    make_ssl_context,
)
from machineplay.game import Game, remove_leftover_containers

_RETRYABLE = (OSError, ConnectionClosed, InvalidHandshake, TimeoutError)
# Seconds in which a second signal is the first one again.
SIGNAL_ECHO = 1.0


class Games:
    """The runner's games. They outlive any one connection: while there is none,
    their events are dropped, and the next one starts from their snapshots."""

    def __init__(self) -> None:
        self.running: dict[UUID, Game] = {}
        # Slots double as core assignments (see game.docker_run_args).
        self.free_slots: set[int] = set(range(MAX_GAMES))
        # Endings the backend hasn't acknowledged, resent on every connect after
        # the game's final snapshot: its moves since the last connection were
        # dropped.
        self.unacked: dict[
            UUID, tuple[schemas.Snapshot, schemas.GameEnd | schemas.GameAbort]
        ] = {}
        self._outbox: asyncio.Queue[schemas.RunnerMessage] | None = None
        self.draining = False
        # Set once draining and nothing is left to play or report.
        self.drained = asyncio.Event()

    def send(self, message: schemas.RunnerMessage) -> None:
        if isinstance(message, schemas.GameEnd | schemas.GameAbort):
            final = self.running[message.game_id].snapshot()
            self.unacked[message.game_id] = (final, message)
        if self._outbox is not None:
            self._outbox.put_nowait(message)

    def listed(self) -> list[UUID]:
        return [*self.running, *self.unacked]

    def attach(self, outbox: asyncio.Queue[schemas.RunnerMessage]) -> None:
        # No await in here, so no event falls between a snapshot and the next.
        self._outbox = outbox
        if self.draining:
            # The hello may predate the drain.
            outbox.put_nowait(schemas.Draining())
        for game in self.running.values():
            outbox.put_nowait(game.snapshot())
        for final, ending in self.unacked.values():
            outbox.put_nowait(final)
            outbox.put_nowait(ending)

    def detach(self) -> None:
        self._outbox = None
        self._check_drained()

    def start(self, start: schemas.StartGame) -> None:
        game_id = start.game_id
        if game_id in self.running or game_id in self.unacked:
            log.info(f"game {log.short(game_id)} is already here")
            return
        if self.draining:
            self.send(schemas.RefuseGame(game_id=game_id, reason="runner is draining"))
            return
        if not self.free_slots:
            log.warning(
                f"refusing game {log.short(game_id)}: at capacity "
                f"({len(self.running)}/{MAX_GAMES} games)"
            )
            self.send(schemas.RefuseGame(game_id=game_id, reason="runner at capacity"))
            return
        slot = min(self.free_slots)
        self.free_slots.remove(slot)
        game = Game(
            game_id,
            start.white,
            start.black,
            start.base,
            start.increment,
            self.send,
            slot,
            start.opening,
        )
        self.running[game_id] = game
        game.task.add_done_callback(lambda task: self._done(task, game_id))

    def stop(self, game_id: UUID) -> None:
        game = self.running.get(game_id)
        if game is None:
            log.info(f"stop game {log.short(game_id)}: not running here")
        elif not game.task.cancelling():
            game.log.info("stopping (asked by the backend)")
            # `_done` reports the abort.
            game.task.cancel()

    def ack(self, game_id: UUID) -> None:
        self.unacked.pop(game_id, None)
        self._check_drained()

    def drain(self) -> None:
        """Take no new games, and set `drained` once every game has ended and
        the backend has its result, or can't be reached to take it."""
        self.draining = True
        self.send(schemas.Draining())
        if self.running:
            log.info(
                f"draining: exiting once {len(self.running)} game(s) end; "
                "interrupt again to stop them now"
            )
        self._check_drained()

    def _check_drained(self) -> None:
        # Offline, waiting for acks could be forever: a system shutdown stops the
        # backend beside us. Reconnecting aborts the unacked games instead.
        offline = self._outbox is None
        if self.draining and not self.running and (not self.unacked or offline):
            self.drained.set()

    def _done(self, task: asyncio.Task[None], game_id: UUID) -> None:
        """Report an abort if the game was cancelled or crashed, otherwise the
        backend's game would stay 'playing' forever, and free its slot."""
        if task.cancelled():
            self.send(
                schemas.GameAbort(game_id=game_id, code=schemas.AbortCode.STOPPED)
            )
        elif (exc := task.exception()) is not None:
            log.error(f"game {log.short(game_id)} crashed: {exc!r}")
            # A missing dependency has a precise message; anything else is a bug.
            detail = (
                str(exc)
                if isinstance(exc, proc.CommandNotFound)
                else f"runner error: {type(exc).__name__}"
            )
            self.send(
                schemas.GameAbort(
                    game_id=game_id, code=schemas.AbortCode.RUNNER_ERROR, detail=detail
                )
            )
        self.free_slots.add(self.running.pop(game_id).slot)
        self._check_drained()

    async def cancel_all(self) -> None:
        """Stop every game and wait for its containers to go."""
        tasks = [game.task for game in self.running.values()]
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _load_token() -> str | None:
    """``MP_TOKEN``, else the CLI's saved credentials."""
    env = os.environ.get("MP_TOKEN")
    if env:
        return env
    creds = credentials.load()
    return creds.token if creds else None


async def connect_backend_ws(
    ssl_ctx: ssl.SSLContext | None,
    token: str,
    games: Games,
    on_connected: Callable[[], None],
) -> None:
    log.info(f"connecting to {BACKEND_URL}")
    headers = {"Authorization": f"Bearer {token}"}
    async with connect(BACKEND_URL, ssl=ssl_ctx, additional_headers=headers) as ws:
        hello = schemas.Hello(
            protocol=schemas.PROTOCOL,
            version=__version__,
            runner_id=RUNNER_ID,
            name=socket.gethostname(),
            max_games=MAX_GAMES,
            engine_memory_mb=ENGINE_MEMORY_MB,
            hardware=hardware.read_hardware(),
            games=games.listed(),
            draining=games.draining,
        )
        await ws.send(hello.model_dump_json())
        log.info(f"connected as runner '{hello.name}' ({RUNNER_ID})")
        if hello.games:
            log.info(f"resuming {len(hello.games)} game(s)")
        on_connected()

        outbox: asyncio.Queue[schemas.RunnerMessage] = asyncio.Queue()
        games.attach(outbox)

        async def receiver() -> None:
            while True:
                text = await ws.recv()
                match schemas.parse_backend(text):
                    case schemas.StartGame() as start:
                        games.start(start)
                    case schemas.StopGame(game_id=game_id):
                        games.stop(game_id)
                    case schemas.GameEndAck(game_id=game_id):
                        games.ack(game_id)
                    case None:
                        log.warning(f"skipped an unknown message: {text[:200]!r}")

        async def sender() -> None:
            while True:
                message = await outbox.get()
                await ws.send(message.model_dump_json())

        async def telemetry() -> None:
            hardware.prime_cpu_percent()
            while True:
                await asyncio.sleep(TELEMETRY_INTERVAL)
                await outbox.put(hardware.read_telemetry())

        tasks = [
            asyncio.create_task(receiver()),
            asyncio.create_task(sender()),
            asyncio.create_task(telemetry()),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                task.result()  # re-raise exceptions
        finally:
            games.detach()
            for task in tasks:
                task.cancel()
            if games.running:
                log.warning(f"{len(games.running)} game(s) play on while offline")


async def run_forever() -> None:
    token = _load_token()
    if not token:
        log.die(
            "no API token found.",
            "run `machineplay login` on this machine",
            "or set MP_TOKEN in the environment",
        )

    try:
        await remove_leftover_containers()
    except proc.CommandNotFound as exc:
        log.warning(f"{exc}: {exc.hint}")

    games = Games()
    # Stop now, games and all: the second signal.
    forced = asyncio.Event()
    loop = asyncio.get_running_loop()
    drained_at = 0.0

    def on_signal() -> None:
        nonlocal drained_at
        if not games.draining:
            drained_at = loop.time()
            games.drain()
        # `uv run` forwards the terminal's Ctrl-C, which reached us too.
        elif loop.time() - drained_at > SIGNAL_ECHO:
            log.warning("stopping now: cancelling games")
            forced.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal)
    tasks = [
        asyncio.create_task(_stay_connected(token, games)),
        asyncio.create_task(games.drained.wait()),
        asyncio.create_task(forced.wait()),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await games.cancel_all()
    log.info("drained: every game has ended" if games.drained.is_set() else "stopped")


async def _stay_connected(token: str, games: Games) -> None:
    """Connect, and reconnect after every drop; returns on a clean close."""
    ssl_ctx = make_ssl_context(BACKEND_URL)
    loop = asyncio.get_running_loop()
    delay = RECONNECT_BASE
    lost_at: float | None = None
    while True:
        connected_at: float | None = None

        def on_connected() -> None:
            nonlocal connected_at
            connected_at = loop.time()

        try:
            await connect_backend_ws(ssl_ctx, token, games, on_connected)
            return  # only on a clean close
        except InvalidStatus as exc:
            # A rejected token won't start working on retry.
            if exc.response.status_code in (401, 403):
                log.die(
                    f"the backend rejected this runner's API token "
                    f"(HTTP {exc.response.status_code}).",
                    "run `machineplay login` again, or fix MP_TOKEN",
                )
            log.error(f"handshake failed: HTTP {exc.response.status_code}")
        except _RETRYABLE as exc:
            if (
                isinstance(exc, ConnectionClosed)
                and exc.rcvd is not None
                and exc.rcvd.code == schemas.REFUSED
            ):
                log.die(f"the backend refused this runner: {exc.rcvd.reason}")
            log.error(f"connection lost: {type(exc).__name__}: {exc}")

        now = loop.time()
        if connected_at is not None:
            lost_at = now
            # A healthy session resets backoff, so a hot-reload reconnects fast.
            if now - connected_at >= RECONNECT_RESET_AFTER:
                delay = RECONNECT_BASE
        fast = lost_at is not None and now - lost_at < RECONNECT_FAST_FOR
        wait = random.uniform(0, min(delay, RECONNECT_FAST_MAX) if fast else delay)
        log.info(f"reconnecting in {wait:.1f}s")
        await asyncio.sleep(wait)
        delay = min(delay * 2, RECONNECT_MAX)
