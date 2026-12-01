"""Reading an engine's UCI output: `info` lines, and how much of it to pass on."""

from dataclasses import dataclass

from machineplay import schemas

# `info` fields worth keeping, mapped to their SearchInfo attribute.
_INFO_INTS = {
    "depth": "depth",
    "seldepth": "seldepth",
    "nodes": "nodes",
    "nps": "nps",
    "time": "time_ms",
}
# Caps on what one search may push to the browser.
PV_LIMIT = 16
LOG_LINES_PER_SEARCH = 150
# A search reports on each new depth or every INFO_INTERVAL, but never faster
# than INFO_MIN_GAP: each event re-renders every watching browser.
INFO_INTERVAL = 0.3
INFO_MIN_GAP = 0.15
# An engine that sees mate re-reports it at every depth within milliseconds.
LOG_INFO_INTERVAL = 0.05
# UCI lines are flushed at this many, or after this long.
LOG_BATCH = 24
LOG_INTERVAL = 0.3


def parse_info(payload: str) -> schemas.SearchInfo | None:
    """None for lines that say nothing about the search ("info string …",
    extra `multipv` lines)."""
    tokens = payload.split()
    if len(tokens) < 2 or tokens[0] != "info":
        return None
    info = schemas.SearchInfo()
    useful = False
    i = 1
    while i < len(tokens):
        token = tokens[i]
        if token == "pv":
            info.pv = tokens[i + 1 : i + 1 + PV_LIMIT]
            useful = useful or bool(info.pv)
            break
        if token == "multipv" and i + 1 < len(tokens) and tokens[i + 1] != "1":
            return None  # only the principal variation is shown
        if token == "score" and i + 2 < len(tokens):
            kind, raw = tokens[i + 1], tokens[i + 2]
            try:
                value = int(raw)
            except ValueError:
                i += 1
                continue
            if kind == "cp":
                info.score_cp = value
                useful = True
            elif kind == "mate":
                info.score_mate = value
                useful = True
            i += 3
            continue
        if (field := _INFO_INTS.get(token)) and i + 1 < len(tokens):
            try:
                setattr(info, field, int(tokens[i + 1]))
            except ValueError:
                pass
            else:
                useful = True
            i += 2
            continue
        i += 1
    return info if useful else None


def merge_info(
    old: schemas.SearchInfo | None, new: schemas.SearchInfo
) -> schemas.SearchInfo:
    """Fold one `info` line into the search so far. Lines are partial, so
    fields carry over until the engine says otherwise, as in a GUI."""
    if old is None:
        return new
    merged = old.model_copy()
    fields = new.model_dump(exclude_none=True)
    if not new.pv:
        fields.pop("pv", None)
    if new.score_cp is not None:
        merged.score_mate = None
    if new.score_mate is not None:
        merged.score_cp = None
    for name, value in fields.items():
        setattr(merged, name, value)
    return merged


@dataclass
class SearchState:
    """One search so far, so a chatty engine is thinned rather than relayed.
    Replaced on each `go`."""

    info: schemas.SearchInfo | None = None
    sent_at: float = 0.0
    sent_depth: int | None = None
    logged_at: float = 0.0
    logged_depth: int | None = None
    logged_lines: int = 0

    def fold(self, payload: str) -> schemas.SearchInfo | None:
        """The search with this `info` line added; None if it says nothing."""
        info = parse_info(payload)
        if info is None:
            return None
        self.info = merge_info(self.info, info)
        return self.info

    def should_log(self, info: schemas.SearchInfo, now: float) -> bool:
        """One transcript line per depth, rate-limited."""
        if info.depth == self.logged_depth or now - self.logged_at < LOG_INFO_INTERVAL:
            return False
        self.logged_depth = info.depth
        self.logged_at = now
        return True

    def should_send(self, info: schemas.SearchInfo, now: float) -> bool:
        due = info.depth != self.sent_depth or now - self.sent_at >= INFO_INTERVAL
        if not due or now - self.sent_at < INFO_MIN_GAP:
            return False
        self.sent_depth = info.depth
        self.sent_at = now
        return True

    def cap_line(self, text: str) -> str | None:
        """The transcript line to keep for `text`, None past the cap."""
        if self.logged_lines > LOG_LINES_PER_SEARCH:
            return None
        self.logged_lines += 1
        if self.logged_lines > LOG_LINES_PER_SEARCH:
            return "… further output dropped"
        return text
