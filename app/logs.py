import json
import logging
import sys
from datetime import UTC, datetime
from typing import Literal

from app.request_id import NO_REQUEST, RequestIdFilter

LogFormat = Literal["text", "json"]

TEXT_FORMAT = "%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s"


def moment(created: float) -> str:
    """The time of a record in UTC, as ISO 8601 with milliseconds."""
    stamp = datetime.fromtimestamp(created, UTC).isoformat(timespec="milliseconds")
    return stamp.replace("+00:00", "Z")


class JsonFormatter(logging.Formatter):
    """One JSON object per record, on one line. contentgun-assets and its MCP server write the same
    fields."""

    def format(self, record: logging.LogRecord) -> str:
        request_id = getattr(record, "request_id", NO_REQUEST)
        line = {
            "time": moment(record.created),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": None if request_id == NO_REQUEST else request_id,
        }
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line)


def log_handler(log_format: LogFormat) -> logging.Handler:
    """JSON on stdout, or text on stderr: Docker's journald driver files every line on stderr as
    an error."""
    if log_format == "json":
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
    else:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(TEXT_FORMAT))
    handler.addFilter(RequestIdFilter())
    return handler


def configure_logging(log_format: LogFormat) -> None:
    """The root handler of the service, once per process. With json, uvicorn's own lines and
    Python's warnings go through it as well, and uvicorn's access log, which names the path of
    every request, is off whatever its command line says."""
    root = logging.getLogger()
    if getattr(root, "_contentgun_publish_configured", False):
        return
    root.addHandler(log_handler(log_format))
    root.setLevel(logging.INFO)
    if log_format == "json":
        # uvicorn sets up its loggers before it imports the app, so they can be re-routed here.
        server = logging.getLogger("uvicorn")
        server.handlers = []
        server.propagate = True
        # Without a handler anywhere above it, uvicorn does not write the access line at all.
        access = logging.getLogger("uvicorn.access")
        access.handlers = []
        access.propagate = False
        logging.captureWarnings(True)
    root._contentgun_publish_configured = True
