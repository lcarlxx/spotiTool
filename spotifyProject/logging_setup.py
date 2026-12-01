"""Central logging configuration.

Logs go to user_data/spotitool.log so problems are still diagnosable from a
packaged windowed executable, where there is no console to print to.
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import sys

from .config import USER_DATA_DIR, get_log_file

LOG_FILE = USER_DATA_DIR / "spotitool.log"
_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
_MAX_LOG_BYTES = 2_000_000  # ~2 MB per file
_BACKUP_COUNT = 3


def setup_logging(level: int = logging.INFO, log_file=None) -> logging.Logger:
    """Configure root logging once. Safe to call repeatedly."""
    root = logging.getLogger()
    if getattr(root, "_spotitool_configured", False):
        return root

    target_log = get_log_file() if log_file is None else log_file
    root.setLevel(level)
    formatter = logging.Formatter(_FORMAT)

    try:
        target_log.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            target_log,
            maxBytes=_MAX_LOG_BYTES,
            backupCount=_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError:
        # Read-only location: keep running with console logging only.
        pass

    # A windowed PyInstaller build has no stdout/stderr to attach to.
    if sys.stderr is not None:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        root.addHandler(console)

    root._spotitool_configured = True
    return root
