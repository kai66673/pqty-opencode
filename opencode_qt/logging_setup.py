"""Package logging: the library only ever *emits* through
``logging.getLogger(__name__)`` - choosing handlers/levels is the host's
job, exactly like every well-behaved library. ``setup_logging`` is the
turnkey configuration our demo hosts call; it is the legitimate successor
of the ad-hoc ``OPENCODE_QT_DEBUG=1`` env knob that used to gate print()s
(D24): with the knob on, the package's diagnostics (press-dbg, rect-dbg,
and friends) stream to stderr with a compact format; without it, only
warnings and errors do.

Library embedders who want the diagnostics without this helper configure
the "opencode_qt" logger themselves - the code paths (geometry audit
timer etc.) key off ``logger.isEnabledFor(logging.DEBUG)``, so ANY proper
logging setup enables them. Setup is expected before widget construction
(the audit timer decides at view creation time).
"""

from __future__ import annotations

import logging
import os
import sys

#: the one logger subtree we own; hosts may configure exactly this name
PACKAGE_LOGGER = "opencode_qt"

_DEFAULT_FORMAT = "%(asctime)s %(name)s %(levelname)s: %(message)s"
#: debug lines carry milliseconds and the emitting thread: the SSE worker
#: and the GUI thread interleave in the log and must stay tellable apart
_DEBUG_FORMAT = "%(asctime)s.%(msecs)03d [%(threadName)s] %(name)s: %(message)s"
_DATE_FORMAT = "%H:%M:%S"


def setup_logging(*, debug: bool | None = None) -> logging.Logger:
    """Configure the ``opencode_qt`` logger for this process (idempotent:
    repeated calls never stack handlers).

    ``debug=None`` falls back to the environment: ``OPENCODE_QT_DEBUG=1``
    turns diagnostics on, matching the knob hosts and docs already use.
    Returns the package logger for callers that want it.
    """
    if debug is None:
        debug = bool(os.environ.get("OPENCODE_QT_DEBUG"))
    logger = logging.getLogger(PACKAGE_LOGGER)
    logger.setLevel(logging.DEBUG if debug else logging.WARNING)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter(
                _DEBUG_FORMAT if debug else _DEFAULT_FORMAT,
                datefmt=_DATE_FORMAT,
            )
        )
        logger.addHandler(handler)
    return logger
