"""Messages between a runner and the backend's `/ws`: JSON text frames,
discriminated on `type`. Both sides skip messages they don't know.

`PROTOCOL` versions this socket and `/play/ws` together: a new message, command
or optional field bumps the minor, anything else the major
(`backend/docs/STREAMING.md`, P6–P9).

A `ply` is the number of plies played before the move, search or log line it
belongs to: a game's first move has ply 0.
"""

from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

PROTOCOL = "1.4"
# The WebSocket close code for "don't reconnect"; the close reason says why.
REFUSED = 4000


def protocol_tuple(version: str) -> tuple[int, int]:
    major, minor = version.split(".")
    return int(major), int(minor)


class ClientHello(BaseModel):
    """What the first message on either socket carries."""

    protocol: str = Field(pattern=r"^\d+\.\d+$")
    # The machineplay package's, for display only.
    version: str = Field(max_length=50)


class SearchInfo(BaseModel):
    """One engine's search, distilled from `info` lines.

    Scores are from the searching side's point of view, `score_cp` or
    `score_mate` but never both. `pv` is capped.
    """

    # The backend's API returns it: see its `ResponseModel`.
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    depth: int | None = None
    seldepth: int | None = None
    score_cp: int | None = None
    score_mate: int | None = None
    nodes: int | None = None
    nps: int | None = None
    time_ms: int | None = None
    pv: list[str] = Field(default_factory=list)


class UciLine(BaseModel):
    """One line of the UCI conversation. `sent` is True for what fastchess sent
    the engine."""

    side: Literal["white", "black"]
    sent: bool
    text: str
    ply: int


class HardwareInfo(BaseModel):
    cpu_model: str
    cpu_physical_cores: int
    cpu_logical_cores: int
    ram_total_bytes: int


class UciOption(BaseModel):
    """Sent as `setoption name <name> value <value>` before the game."""

    name: str
    value: str


class EngineImage(BaseModel):
    # For the runner's logs only.
    name: str
    # The runner pulls `<registry>/<repository>@<digest>`.
    repository: str
    digest: str
    # 1.3: the container's memory limit in MiB, swap included. Absent: 512.
    memory_mb: int | None = None
    # 1.4: set before the game; an option the engine rejects aborts it.
    options: list[UciOption] = Field(default_factory=list)


class StartGame(BaseModel):
    type: Literal["start_game"] = "start_game"
    game_id: UUID
    white: EngineImage
    black: EngineImage
    # Seconds.
    base: float
    increment: float
    # UCI, from the standard start position.
    opening: list[str] = Field(default_factory=list)


class StopGame(BaseModel):
    """The runner answers with a `game_abort`, code `stopped`, once its
    containers are gone."""

    type: Literal["stop_game"] = "stop_game"
    game_id: UUID


class GameEndAck(BaseModel):
    """The backend has stored a `game_end` or `game_abort`: the runner stops
    resending it. Sent for unknown and already finished games too."""

    type: Literal["game_end_ack"] = "game_end_ack"
    game_id: UUID


class Hello(ClientHello):
    type: Literal["hello"] = "hello"
    runner_id: UUID
    name: str
    max_games: int
    hardware: HardwareInfo
    # Every game it is playing or holds an unacknowledged ending for. A runner
    # before 1.1 sends none.
    games: list[UUID] = Field(default_factory=list)
    # 1.2: it is draining, as a `draining` message would say.
    draining: bool = False
    # 1.3: MiB its engines may hold together. The backend starts a game only if
    # both engines' limits fit in what its other games leave.
    engine_memory_mb: int | None = None


class Draining(BaseModel):
    """The runner takes no new games, refusing any `start_game`, and exits once
    the ones it plays have ended. Resent on every connect while it lasts (1.2)."""

    type: Literal["draining"] = "draining"


class Telemetry(BaseModel):
    type: Literal["telemetry"] = "telemetry"
    cpu_percent: float
    ram_used_bytes: int
    ram_percent: float


class RefuseGame(BaseModel):
    """A `start_game` the runner won't play: the game never started."""

    type: Literal["refuse_game"] = "refuse_game"
    game_id: UUID
    reason: str


class Snapshot(BaseModel):
    """The whole game so far."""

    type: Literal["snapshot"] = "snapshot"
    game_id: UUID
    fen: str
    san: list[str]
    # Parallel to `san`: the mover's last search, if it reported one.
    evals: list[SearchInfo | None]
    white_clock: float
    black_clock: float


class Move(BaseModel):
    type: Literal["move"] = "move"
    game_id: UUID
    ply: int
    uci: str
    san: str
    # After the move.
    fen: str
    white_clock: float
    black_clock: float
    # The mover's last search before `bestmove`.
    analysis: SearchInfo | None = None


class EngineInfo(BaseModel):
    """A search in progress; the `move` that ends it carries the last one."""

    type: Literal["engine_info"] = "engine_info"
    game_id: UUID
    side: Literal["white", "black"]
    ply: int
    info: SearchInfo


class UciLog(BaseModel):
    type: Literal["uci_log"] = "uci_log"
    game_id: UUID
    lines: list[UciLine]


type Result = Literal["1-0", "0-1", "1/2-1/2"]


class GameEnd(BaseModel):
    """The game was played out."""

    type: Literal["game_end"] = "game_end"
    game_id: UUID
    result: Result
    # "time forfeit", "draw by 3-fold repetition", …
    termination: str | None = None
    pgn: str


class AbortCode(StrEnum):
    STOPPED = "stopped"
    INVALID_OPENING = "invalid_opening"
    IMAGE_PULL_FAILED = "image_pull_failed"
    WALLCLOCK_TIMEOUT = "wallclock_timeout"
    ENGINE_FAILED = "engine_failed"
    INVALID_OPTION = "invalid_option"
    RUNNER_ERROR = "runner_error"


class GameAbort(BaseModel):
    """The game started but has no result."""

    type: Literal["game_abort"] = "game_abort"
    game_id: UUID
    # An `AbortCode`; a string, so a newer runner's code still parses.
    code: str
    detail: str | None = None


type BackendMessage = StartGame | StopGame | GameEndAck
type GameMessage = (
    RefuseGame | Snapshot | Move | EngineInfo | UciLog | GameEnd | GameAbort
)
type RunnerMessage = Hello | Telemetry | Draining | GameMessage

_backend: TypeAdapter[BackendMessage] = TypeAdapter(
    Annotated[BackendMessage, Field(discriminator="type")]
)
_runner: TypeAdapter[RunnerMessage] = TypeAdapter(
    Annotated[
        Hello
        | Telemetry
        | Draining
        | RefuseGame
        | Snapshot
        | Move
        | EngineInfo
        | UciLog
        | GameEnd
        | GameAbort,
        Field(discriminator="type"),
    ]
)


def parse_backend(text: str | bytes) -> BackendMessage | None:
    try:
        return _backend.validate_json(text)
    except ValidationError:
        return None


def parse_runner(text: str | bytes) -> RunnerMessage | None:
    try:
        return _runner.validate_json(text)
    except ValidationError:
        return None
