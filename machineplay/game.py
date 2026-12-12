import asyncio
import io
import os
import re
import tempfile
from collections.abc import Callable
from typing import cast
from uuid import UUID

import chess
import chess.pgn

from machineplay import log, proc, schemas
from machineplay.config import (
    AVAILABLE_CPUS,
    DEFAULT_ENGINE_MEMORY_MB,
    ENGINE_CPUS,
    FASTCHESS_PATH,
    PULL_TIMEOUT,
    RUNNER_ID,
    pull_ref,
)
from machineplay.uci import LOG_BATCH, LOG_INTERVAL, SearchState

# "[Engine] [14:58:25.264] <tid>  White <--- go wtime 3100 …"; "<---" is what
# fastchess sent the engine, "--->" the engine's output.
_LINE_RE = re.compile(r"\s(White|Black)\s(<---|--->)\s(.*?)\s*$")
_GO_RE = re.compile(r"^go\b.*\bwtime\s+(\d+).*\bbtime\s+(\d+)")
_BESTMOVE_RE = re.compile(r"^bestmove\s+([a-h][1-8][a-h][1-8][qrbn]?|0000)\b")
# fastchess skips an option the engine rejects with only a warning.
_OPTION_FAULT_RE = re.compile(
    r"Warning; ((?:White|Black) doesn't have option (?P<missing>.+)"
    r"|Invalid value for option (?P<invalid>.+?); .*"
    r"|Failed to set option (?P<failed>.+?) with value .*)$"
)


# Marks this runner's containers, so the next start can sweep what a killed one
# left playing.
CONTAINER_LABEL = "org.machineplay.runner"


def docker_run_args(ref: str, name: str, cpu: int, memory_mb: int | None) -> str:
    """fastchess `args=` running the engine as a sandboxed container.

    Named so an aborted game can force-remove it, and kept once it exits, until
    `out_of_memory` has asked docker why. Both engines share one core: with
    Ponder off only the side to move computes. Swap counts against the memory
    limit, or an engine could hold twice what the backend budgeted.
    """
    memory = f"{memory_mb or DEFAULT_ENGINE_MEMORY_MB}m"
    return (
        f"run -i --network none --name {name} "
        f"--label {CONTAINER_LABEL}={RUNNER_ID} --cpuset-cpus {cpu} "
        f"--memory {memory} --memory-swap {memory} --cpus {ENGINE_CPUS} "
        f"--cap-drop ALL --security-opt no-new-privileges {ref}"
    )


def _tail(output: bytes | str, lines: int = 10) -> str:
    text = output.decode(errors="replace") if isinstance(output, bytes) else output
    return "\n".join(text.strip().splitlines()[-lines:])


# An allowlist: every run also prints harmless warnings.
_FAULT_RE = re.compile(
    r"^(?:Warning[;:]\s*)?(.*(?:is not responsive|stalled / disconnected"
    r"|disconnects|failed to start|illegal move).*)$",
    re.IGNORECASE,
)


# The UCI transcript and flagged lines; a plain tail would be all bookkeeping.
_TRACE_RE = re.compile(r"--->|<---|\[WARN|\[ERROR")


def _rejected_option(line: str, chosen: set[str]) -> str | None:
    """fastchess's warning about an option the game's creator chose, if `line` is
    one. The runner's own `-each` options aren't the creator's to fix."""
    if (m := _OPTION_FAULT_RE.search(line.rstrip())) is None:
        return None
    name = m["missing"] or m["invalid"] or m["failed"]
    return m.group(1) if name.lower() in chosen else None


def _log_excerpt(path: str, lines: int = 20) -> str:
    with open(path) as f:
        kept = [line for line in f if _TRACE_RE.search(line)]
    return "".join(kept[-lines:]).strip()


def _failure_reason(stdout: bytes) -> str | None:
    """The first engine fault fastchess printed on stdout; later ones are fallout."""
    for line in stdout.decode(errors="replace").splitlines():
        if m := _FAULT_RE.match(line.strip()):
            return m.group(1).strip()
    return None


def termination(game_obj: chess.pgn.Game) -> str | None:
    """How the game ended. The `Termination` header says "normal" for every
    finish; the real reason is the final move comment's last field:

        Ke6 {0.00/245 0.003s, tl=1.954s, Draw by 3-fold repetition} 1/2-1/2
    """
    comments = game_obj.end().comments
    field = comments[-1].rsplit(",", 1)[-1].strip() if comments else ""
    if field[:1].isalpha() and not field.startswith("tl="):
        return field[0].lower() + field[1:]
    header = game_obj.headers.get("Termination")
    return None if header == "normal" else header


def opening_pgn(moves: list[str]) -> str:
    """A book line as a one-game PGN for `-openings`. PGN, not EPD, so fastchess
    sends `position startpos moves …`, which early starter engines handle.

    Raises ValueError on an illegal move.
    """
    board = chess.Board()
    for uci in moves:
        move = chess.Move.from_uci(uci)
        if move not in board.legal_moves:
            raise ValueError(f"illegal opening move {uci!r} at ply {board.ply()}")
        board.push(move)
    return str(chess.pgn.Game.from_board(board))


async def docker_pull(ref: str, logger: log.Log = log.root) -> str | None:
    """None on success, or docker's output on failure."""
    child = await proc.start(
        ["docker", "pull", ref],
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        logger=logger,
    )
    try:
        out, _ = await asyncio.wait_for(child.communicate(), timeout=PULL_TIMEOUT)
    except TimeoutError:
        child.kill()
        await child.wait()
        return f"pull timed out after {PULL_TIMEOUT:.0f}s"
    if child.returncode != 0:
        return _tail(out)
    return None


async def docker_rm(*names: str, logger: log.Log = log.root) -> None:
    child = await proc.start(
        ["docker", "rm", "-f", *names],
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        logger=logger,
    )
    await child.wait()


async def out_of_memory(*names: str, logger: log.Log = log.root) -> set[str]:
    """Those of the exited containers the kernel killed at their memory limit."""
    child = await proc.start(
        ["docker", "inspect", "-f", "{{.Name}} {{.State.OOMKilled}}", *names],
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        logger=logger,
    )
    out, _ = await child.communicate()
    return {
        name.lstrip("/")
        for name, _, killed in (
            line.partition(" ") for line in out.decode().splitlines()
        )
        if killed == "true"
    }


async def remove_leftover_containers() -> None:
    """Remove the engines a killed run of this runner left playing."""
    child = await proc.start(
        ["docker", "ps", "-aq", "--filter", f"label={CONTAINER_LABEL}={RUNNER_ID}"],
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await child.communicate()
    if ids := out.decode().split():
        log.warning(f"removing {len(ids)} container(s) left by an earlier run")
        await docker_rm(*ids)


class Game:
    def __init__(
        self,
        game_id: UUID,
        white: schemas.EngineImage,
        black: schemas.EngineImage,
        base: float,
        increment: float,
        send: Callable[[schemas.RunnerMessage], None],
        slot: int,
        opening: list[str] | None = None,
    ):
        self.game_id = game_id
        self.white = white
        self.black = black
        self.base = base
        self.increment = increment
        self.tc = f"{base:g}+{increment:g}"
        self.slot = slot
        self.opening = opening or []
        self.log = log.Log(f"game {log.short(game_id)}")
        self.send = send
        self.san_moves: list[str] = []
        # Parallel to san_moves: what the mover's search reported, or None.
        self.evals: list[schemas.SearchInfo | None] = []
        self.clocks: dict[chess.Color, float] = {chess.WHITE: 0.0, chess.BLACK: 0.0}
        self.board = chess.Board()
        self.option_fault: str | None = None
        self.task = asyncio.create_task(self.play_game())

    def snapshot(self) -> schemas.Snapshot:
        return schemas.Snapshot(
            game_id=self.game_id,
            fen=self.board.fen(),
            san=list(self.san_moves),
            evals=list(self.evals),
            white_clock=self.clocks[chess.WHITE],
            black_clock=self.clocks[chess.BLACK],
        )

    def abort(self, code: schemas.AbortCode, detail: str | None = None) -> None:
        self.log.info(f"aborted: {code}" + (f" ({detail})" if detail else ""))
        self.send(schemas.GameAbort(game_id=self.game_id, code=code, detail=detail))

    async def _stream_log(
        self, log_path: str, proc: asyncio.subprocess.Process, inc: float
    ) -> None:
        while not os.path.exists(log_path):
            if proc.returncode is not None:
                return
            await asyncio.sleep(0.05)

        go_loop_time: float | None = None
        go_wtime: float | None = None
        go_btime: float | None = None
        loop = asyncio.get_running_loop()
        sides = {chess.WHITE: SearchState(), chess.BLACK: SearchState()}
        pending: list[schemas.UciLine] = []
        flushed_at = loop.time()

        def flush_log(force: bool = False) -> None:
            nonlocal flushed_at
            now = loop.time()
            if not pending:
                flushed_at = now
                return
            if (
                not force
                and len(pending) < LOG_BATCH
                and now - flushed_at < LOG_INTERVAL
            ):
                return
            self.send(schemas.UciLog(game_id=self.game_id, lines=list(pending)))
            pending.clear()
            flushed_at = now

        def record(side: chess.Color, sent: bool, text: str) -> None:
            """Queue a transcript line, capped per search."""
            kept = sides[side].cap_line(text)
            if kept is None:
                return
            pending.append(
                schemas.UciLine(
                    side="white" if side == chess.WHITE else "black",
                    sent=sent,
                    text=kept,
                    ply=self.board.ply(),
                )
            )

        chosen = {o.name.lower() for o in (*self.white.options, *self.black.options)}

        def on_line(line: str) -> None:
            nonlocal go_loop_time, go_wtime, go_btime

            parsed = _LINE_RE.search(line)
            if parsed is None:
                if (fault := _rejected_option(line, chosen)) is not None:
                    self.option_fault = self.option_fault or fault
                    if proc.returncode is None:
                        proc.kill()
                return
            name, arrow, payload = parsed.groups()
            side = chess.WHITE if name == "White" else chess.BLACK
            state = sides[side]

            if arrow == "<---":
                if m := _GO_RE.match(payload):
                    go_loop_time = loop.time()
                    go_wtime = int(m.group(1)) / 1000.0
                    go_btime = int(m.group(2)) / 1000.0
                    sides[side] = SearchState()
                record(side, True, payload)
                return

            if payload.startswith("info"):
                info = state.fold(payload)
                if info is None:
                    record(side, False, payload)
                    return
                now = loop.time()
                if state.should_log(info, now):
                    record(side, False, payload)
                if state.should_send(info, now):
                    self.send(
                        schemas.EngineInfo(
                            game_id=self.game_id,
                            side="white" if side == chess.WHITE else "black",
                            ply=self.board.ply(),
                            info=info,
                        )
                    )
                return

            if not (m := _BESTMOVE_RE.match(payload)):
                record(side, False, payload)
                return

            record(side, False, payload)
            uci = m.group(1)
            if uci == "0000":
                return
            try:
                move = chess.Move.from_uci(uci)
            except ValueError:
                return
            if move not in self.board.legal_moves:
                return

            mover = self.board.turn
            elapsed = (loop.time() - go_loop_time) if go_loop_time is not None else 0.0
            if mover == chess.WHITE:
                self.clocks[chess.WHITE] = max(0.0, (go_wtime or 0.0) - elapsed + inc)
                if go_btime is not None:
                    self.clocks[chess.BLACK] = go_btime
            else:
                self.clocks[chess.BLACK] = max(0.0, (go_btime or 0.0) - elapsed + inc)
                if go_wtime is not None:
                    self.clocks[chess.WHITE] = go_wtime

            ply = self.board.ply()
            san = self.board.san(move)
            self.board.push(move)
            self.san_moves.append(san)
            self.evals.append(state.info)
            go_loop_time = None

            self.send(
                schemas.Move(
                    game_id=self.game_id,
                    ply=ply,
                    uci=uci,
                    san=san,
                    fen=self.board.fen(),
                    white_clock=self.clocks[chess.WHITE],
                    black_clock=self.clocks[chess.BLACK],
                    analysis=state.info,
                )
            )
            flush_log(force=True)

        with open(log_path) as f:
            while True:
                line = f.readline()
                if not line:
                    if proc.returncode is not None:
                        for line in f:
                            on_line(line)
                        flush_log(force=True)
                        break
                    flush_log()
                    await asyncio.sleep(0.005)
                    continue
                on_line(line)
                flush_log()

    async def play_game(self) -> None:
        base, inc = self.base, self.increment
        # fastchess pre-adds the first increment to each engine's starting clock
        self.clocks = {chess.WHITE: base + inc, chess.BLACK: base + inc}

        # fastchess plays the opening without reporting it, so replay it here.
        try:
            book_pgn = opening_pgn(self.opening) if self.opening else None
        except ValueError as exc:
            self.log.error(f"bad opening line: {exc}")
            self.abort(schemas.AbortCode.INVALID_OPENING)
            return
        for uci in self.opening:
            move = chess.Move.from_uci(uci)
            self.san_moves.append(self.board.san(move))
            self.board.push(move)
            self.evals.append(None)

        self.send(self.snapshot())

        white_ref = pull_ref(self.white.repository, self.white.digest)
        black_ref = pull_ref(self.black.repository, self.black.digest)

        # Up front, so a slow pull can't trip fastchess's startup timeout.
        for ref in dict.fromkeys((white_ref, black_ref)):
            if (err := await docker_pull(ref, self.log)) is not None:
                self.log.error(f"pull failed for {ref}: {err}")
                self.abort(schemas.AbortCode.IMAGE_PULL_FAILED)
                return

        pgn_text = ""
        with tempfile.TemporaryDirectory() as tmpdir:
            pgn_path = os.path.join(tmpdir, "game.pgn")
            log_path = os.path.join(tmpdir, "engine.log")

            white_container = f"mp-{self.game_id}-w"
            black_container = f"mp-{self.game_id}-b"
            # A one-line book: `-rounds 1 -games 1` plays exactly that line.
            opening_args: list[str] = []
            if book_pgn is not None:
                book_path = os.path.join(tmpdir, "opening.pgn")
                with open(book_path, "w") as f:
                    f.write(book_pgn)
                opening_args = ["-openings", f"file={book_path}", "format=pgn"]
            cpu = AVAILABLE_CPUS[self.slot % len(AVAILABLE_CPUS)]
            self.log.info(
                f"{self.white.name} (white) vs {self.black.name} (black), "
                f"tc={self.tc}, slot={self.slot} on core {cpu}"
                + (f", opening {' '.join(self.san_moves)}" if self.opening else "")
            )

            cmd = [
                FASTCHESS_PATH,
                "-engine",
                "cmd=docker",
                f"args={docker_run_args(white_ref, white_container, cpu, self.white.memory_mb)}",
                "name=White",
                *(f"option.{o.name}={o.value}" for o in self.white.options),
                "-engine",
                "cmd=docker",
                f"args={docker_run_args(black_ref, black_container, cpu, self.black.memory_mb)}",
                "name=Black",
                *(f"option.{o.name}={o.value}" for o in self.black.options),
                "-each",
                f"tc={self.tc}",
                "option.Ponder=false",
                "-rounds",
                "1",
                "-games",
                "1",
                "-noswap",
                *opening_args,
                "-pgnout",
                f"file={pgn_path}",
                "notation=san",
                "timeleft=true",
                "append=false",
                # fastchess writes its config on every run; keep it in tmpdir.
                "-config",
                f"outname={os.path.join(tmpdir, 'fastchess-config.json')}",
                "-log",
                f"file={log_path}",
                "level=trace",
                "engine=true",
                "realtime=true",
                "append=false",
            ]

            fastchess = await proc.start(
                cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                logger=self.log,
            )

            log_task = asyncio.create_task(self._stream_log(log_path, fastchess, inc))

            async def _kill_fastchess() -> None:
                log_task.cancel()
                if fastchess.returncode is None:
                    fastchess.kill()
                    await fastchess.wait()
                # Killing fastchess orphans its `docker run` containers.
                await docker_rm(white_container, black_container, logger=self.log)

            # Against hung containers: 300 moves a side plus startup slack.
            wallclock = 2 * (base + 300 * inc) + 120
            try:
                output, errors = await asyncio.wait_for(
                    fastchess.communicate(), timeout=wallclock
                )
                await log_task
            except TimeoutError:
                self.log.error(f"exceeded wallclock ({wallclock:.0f}s)")
                await _kill_fastchess()
                self.abort(schemas.AbortCode.WALLCLOCK_TIMEOUT)
                return
            except asyncio.CancelledError:
                await _kill_fastchess()
                raise

            fault: str | None = None
            if self.option_fault is not None:
                self.log.error(f"rejected option: {self.option_fault}")
            elif fastchess.returncode != 0:
                fault = _failure_reason(output) or _tail(errors) or "no output"
                self.log.error(f"fastchess exited {fastchess.returncode}: {fault}")
                # Only the trace log says what the engine got wrong, and tmpdir
                # is about to take it away.
                if os.path.exists(log_path):
                    self.log.error("engine log tail:\n" + _log_excerpt(log_path))
                # What fastchess saw of it is only a silent engine.
                killed = await out_of_memory(
                    white_container, black_container, logger=self.log
                )
                for side, engine, container in (
                    ("White", self.white, white_container),
                    ("Black", self.black, black_container),
                ):
                    if container in killed:
                        limit = engine.memory_mb or DEFAULT_ENGINE_MEMORY_MB
                        fault = f"{side} ran out of memory at its {limit} MB limit"
                        self.log.error(fault)
                        break
            await docker_rm(white_container, black_container, logger=self.log)

            if self.option_fault is not None:
                self.abort(schemas.AbortCode.INVALID_OPTION, self.option_fault)
                return
            if os.path.exists(pgn_path):
                with open(pgn_path) as f:
                    pgn_text = f.read()
        # fastchess writes an empty PGN when it aborts before the first move.
        game_obj = (
            chess.pgn.read_game(io.StringIO(pgn_text)) if pgn_text.strip() else None
        )
        result = game_obj.headers.get("Result") if game_obj is not None else None
        if game_obj is None or result not in ("1-0", "0-1", "1/2-1/2"):
            # An engine fault, not a result: abort, with fastchess's diagnosis.
            self.log.warning("fastchess produced no result")
            self.abort(
                schemas.AbortCode.ENGINE_FAILED,
                fault or "engine did not finish the game",
            )
            return

        reason = termination(game_obj)
        self.log.info(
            f"ended {result} plies={self.board.ply()}"
            + (f" ({reason})" if reason else "")
        )
        self.send(
            schemas.GameEnd(
                game_id=self.game_id,
                result=cast(schemas.Result, result),
                termination=reason,
                pgn=pgn_text,
            )
        )
