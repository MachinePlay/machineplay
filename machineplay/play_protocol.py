"""Messages between `machineplay play` and the backend's `/play/ws`.

The host gets moves and time limits, never a command to run. Both sides skip
messages they don't know, so either may be the newer one.
"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from machineplay.schemas import SearchInfo, UciLine

PROTOCOL = 1
# The WebSocket close code for "don't reconnect"; the close reason says why.
REFUSED = 4000


class Hello(BaseModel):
    type: Literal["hello"] = "hello"
    protocol: int
    # Names the engine on the page, and picks the game to resume.
    name: str = Field(min_length=1, max_length=100)


class Info(BaseModel):
    type: Literal["info"] = "info"
    search_id: UUID
    info: SearchInfo


class BestMove(BaseModel):
    type: Literal["bestmove"] = "bestmove"
    search_id: UUID
    move: str
    info: SearchInfo | None = None


class Failed(BaseModel):
    type: Literal["failed"] = "failed"
    search_id: UUID
    reason: str


class UciLog(BaseModel):
    type: Literal["uci_log"] = "uci_log"
    lines: list[UciLine]


class Welcome(BaseModel):
    type: Literal["welcome"] = "welcome"
    game_id: UUID
    # False when a browser already has the page open.
    open_page: bool


class Search(BaseModel):
    """The whole game so far, so the host needs no state. Replaces any search
    still running."""

    type: Literal["search"] = "search"
    search_id: UUID
    game_id: UUID
    # UCI, from the standard start position.
    moves: list[str]
    # Seconds, the same for both sides.
    clock: float
    increment: float
    restart: bool = False


class Stop(BaseModel):
    type: Literal["stop"] = "stop"


type HostMessage = Hello | Info | BestMove | Failed | UciLog
type BackendMessage = Welcome | Search | Stop

_host: TypeAdapter[HostMessage] = TypeAdapter(
    Annotated[HostMessage, Field(discriminator="type")]
)
_backend: TypeAdapter[BackendMessage] = TypeAdapter(
    Annotated[BackendMessage, Field(discriminator="type")]
)


def parse_host(text: str | bytes) -> HostMessage | None:
    try:
        return _host.validate_json(text)
    except ValidationError:
        return None


def parse_backend(text: str | bytes) -> BackendMessage | None:
    try:
        return _backend.validate_json(text)
    except ValidationError:
        return None
