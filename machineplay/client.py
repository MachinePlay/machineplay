import asyncio
import os
import random
import socket
import ssl
from collections.abc import Callable
from functools import partial
from uuid import UUID

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from machineplay import __version__, credentials, hardware, log, proc, schemas
from machineplay.config import (
    BACKEND_URL,
    MAX_GAMES,
    RECONNECT_BASE,
    RECONNECT_MAX,
    RECONNECT_RESET_AFTER,
    RUNNER_ID,
    TELEMETRY_INTERVAL,
    make_ssl_context,
)
from machineplay.game import Game

_RETRYABLE = (OSError, ConnectionClosed, InvalidHandshake, TimeoutError)


def _game_done(
    task: asyncio.Task[None],
    game_id: UUID,
    games: dict[UUID, "Game"],
    free_slots: set[int],
    outbox: asyncio.Queue[schemas.RunnerMessage],
) -> None:
    """Drop a finished game, reporting an abort if it was cancelled or crashed;
    otherwise the backend's game would stay 'playing' forever."""
    if (game := games.pop(game_id, None)) is not None:
        free_slots.add(game.slot)
    if task.cancelled():
        outbox.put_nowait(
            schemas.GameAbort(game_id=game_id, code=schemas.AbortCode.STOPPED)
        )
        return
    if (exc := task.exception()) is None:
        return
    log.error(f"game {log.short(game_id)} crashed: {exc!r}")
    # A missing dependency has a precise message; anything else is a bug.
    detail = (
        str(exc)
        if isinstance(exc, proc.CommandNotFound)
        else f"runner error: {type(exc).__name__}"
    )
    outbox.put_nowait(
        schemas.GameAbort(
            game_id=game_id, code=schemas.AbortCode.RUNNER_ERROR, detail=detail
        )
    )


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
            hardware=hardware.read_hardware(),
        )
        await ws.send(hello.model_dump_json())
        log.info(f"connected as runner '{hello.name}' ({RUNNER_ID})")
        on_connected()

        outbox: asyncio.Queue[schemas.RunnerMessage] = asyncio.Queue()
        games: dict[UUID, Game] = {}
        # Slots double as core assignments (see game.docker_run_args).
        free_slots: set[int] = set(range(MAX_GAMES))

        async def receiver() -> None:
            while True:
                text = await ws.recv()
                message = schemas.parse_backend(text)
                if message is None:
                    log.warning(f"skipped an unknown message: {text[:200]!r}")
                    continue

                match message:
                    case schemas.StartGame(game_id=game_id) as start:
                        if not free_slots:
                            log.warning(
                                f"refusing game {log.short(game_id)}: at capacity "
                                f"({len(games)}/{MAX_GAMES} games)"
                            )
                            await outbox.put(
                                schemas.RefuseGame(
                                    game_id=game_id, reason="runner at capacity"
                                )
                            )
                            continue
                        slot = min(free_slots)
                        free_slots.remove(slot)
                        game = Game(
                            game_id,
                            start.white,
                            start.black,
                            start.base,
                            start.increment,
                            outbox,
                            slot,
                            start.opening,
                        )
                        games[game_id] = game
                        game.task.add_done_callback(
                            partial(
                                _game_done,
                                game_id=game_id,
                                games=games,
                                free_slots=free_slots,
                                outbox=outbox,
                            )
                        )
                    case schemas.StopGame(game_id=game_id):
                        running = games.get(game_id)
                        if running is None:
                            log.warning(
                                f"stop game {log.short(game_id)}: not running here"
                            )
                        else:
                            running.log.info("stopping (asked by the backend)")
                            # The done-callback reports the abort.
                            running.task.cancel()

        async def sender() -> None:
            while True:
                message = await outbox.get()
                await ws.send(message.model_dump_json())

        async def telemetry() -> None:
            hardware.prime_cpu_percent()
            while True:
                await asyncio.sleep(TELEMETRY_INTERVAL)
                await outbox.put(hardware.read_telemetry())

        recv_task = asyncio.create_task(receiver())
        send_task = asyncio.create_task(sender())
        telemetry_task = asyncio.create_task(telemetry())

        try:
            done, _ = await asyncio.wait(
                {recv_task, send_task, telemetry_task},
                return_when=asyncio.FIRST_EXCEPTION,
            )
            for task in done:
                task.result()  # re-raise exceptions
        finally:
            recv_task.cancel()
            send_task.cancel()
            telemetry_task.cancel()
            # The backend aborts these games itself when it sees the disconnect.
            if games:
                log.warning(
                    f"dropping {len(games)} in-flight game(s) with the connection"
                )
            for game in games.values():
                game.task.cancel()


async def run_forever() -> None:
    token = _load_token()
    if not token:
        log.die(
            "no API token found.",
            "run `machineplay login` on this machine",
            "or set MP_TOKEN in the environment",
        )

    ssl_ctx = make_ssl_context(BACKEND_URL)
    loop = asyncio.get_running_loop()
    delay = RECONNECT_BASE

    while True:
        connected_at: float | None = None

        def on_connected() -> None:
            nonlocal connected_at
            connected_at = loop.time()

        try:
            await connect_backend_ws(ssl_ctx, token, on_connected)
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

        # A healthy session resets backoff, so a hot-reload reconnects fast.
        if (
            connected_at is not None
            and loop.time() - connected_at >= RECONNECT_RESET_AFTER
        ):
            delay = RECONNECT_BASE

        wait = random.uniform(0, delay)
        log.info(f"reconnecting in {wait:.1f}s")
        await asyncio.sleep(wait)
        delay = min(delay * 2, RECONNECT_MAX)
