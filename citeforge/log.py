import json
import logging
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Literal, TextIO

logger = logging.getLogger("citeforge")

type Outcome = Literal["failed", "retried", "skipped", "not_found", "down"]
# A retry or an absent record is part of a normal run; the other outcomes can cost a citation.
_LEVELS = {"retried": logging.INFO, "not_found": logging.INFO}


def note(outcome: Outcome, source: str, query: str, reason: str, **more: object) -> None:
    """Log what became of one question to a source; a field in more that is None or empty is left out."""
    level = _LEVELS.get(outcome, logging.WARNING)
    if not logger.isEnabledFor(level):
        return
    fields = {"source": source, "outcome": outcome, "reason": reason}
    more = {k: str(v) if isinstance(v, Exception) else v for k, v in more.items()}
    fields |= {k: v for k, v in more.items() if v is not None and v != ""} | {"query": query}
    tail = " ".join(f"{k}={_plain(v)}" for k, v in fields.items() if k not in ("source", "outcome"))
    logger.log(level, "%s %s %s", source, outcome, tail, extra={"fields": fields})


def _plain(value: object) -> str:
    text = str(value)
    return text if text.isprintable() and not set(text) & {" ", '"'} and text else json.dumps(text, ensure_ascii=False)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, object] = {
            "t": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
        }
        line |= getattr(record, "fields", None) or {"message": record.getMessage()}
        return json.dumps(line, default=str)


@contextmanager
def to_stream(stream: TextIO, as_json: bool) -> Generator[None]:
    """Write the package's log to stream inside the block, one JSON object a line when as_json."""
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter() if as_json else logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
