"""Log output with the registered secrets hidden."""

import contextlib
import logging
import sys
import threading
import time
from types import TracebackType
from typing import TextIO

from mindo.redact import Redactor

_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class RedactingFormatter(logging.Formatter):
    """Formats a log line, its traceback included, then hides the secrets in it."""

    def __init__(
        self, redactor: Redactor, fmt: str | None = None, datefmt: str | None = None
    ) -> None:
        super().__init__(fmt, datefmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        try:
            line = super().format(record)
        except Exception:
            # A log call whose arguments do not fit its message. Left to the logging
            # module, the message and the arguments would be printed as they are.
            line = (
                f"{record.levelname} {record.name} a log call that does not fit together: "
                f"{record.msg!r} {record.args!r}"
            )
        return self._redactor.text(line)


class _Handler(logging.StreamHandler[TextIO]):
    def handleError(self, record: logging.LogRecord) -> None:
        # The stock handler prints the record's message and arguments as they are.
        with contextlib.suppress(Exception):
            sys.stderr.write("mindo: a log line could not be written\n")


def _uncaught(kind: type[BaseException], error: BaseException, trace: TracebackType | None) -> None:
    logging.getLogger("mindo").critical("uncaught error", exc_info=(kind, error, trace))


def _uncaught_in_thread(args: threading.ExceptHookArgs) -> None:
    if args.exc_value is None or isinstance(args.exc_value, SystemExit):
        return
    name = args.thread.name if args.thread is not None else "a thread"
    logging.getLogger("mindo").critical(
        "uncaught error in %s",
        name,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


def _unraisable(args: sys.UnraisableHookArgs) -> None:
    said = args.err_msg or "error ignored in"
    if args.exc_value is None:
        logging.getLogger("mindo").error("%s %r", said, args.object)
        return
    logging.getLogger("mindo").error(
        "%s %r",
        said,
        args.object,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


def setup_logging(
    redactor: Redactor, *, level: int = logging.INFO, stream: TextIO | None = None
) -> None:
    """Send every log line, warning and uncaught error through the redactor to one stream.

    The stream is the standard error stream unless another is given. Handlers already on
    the root logger are taken off, so that nothing is written past the redactor.
    """
    formatter = RedactingFormatter(redactor, _FORMAT, _TIME_FORMAT)
    formatter.converter = time.gmtime
    handler = _Handler(stream)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    for other in root.handlers[:]:
        root.removeHandler(other)
    root.addHandler(handler)
    root.setLevel(level)
    logging.captureWarnings(True)
    sys.excepthook = _uncaught
    threading.excepthook = _uncaught_in_thread
    sys.unraisablehook = _unraisable
