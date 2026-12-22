from logging import Formatter, getLogger, INFO, StreamHandler
from logging.handlers import RotatingFileHandler
from os import fdopen, getenv, O_APPEND, O_CREAT, O_WRONLY, open as open_fd
from pathlib import Path
from time import gmtime

from discord.utils import setup_logging


ROOT = Path(__file__).resolve().parents[1]
logger = getLogger("discord.karn")


class KarnFileHandler(RotatingFileHandler):
    failed = False

    def _open(self):
        fd = open_fd(self.baseFilename, O_WRONLY | O_CREAT | O_APPEND, 0o600)
        return fdopen(fd, "a", encoding="utf-8", errors="backslashreplace")

    def emit(self, record):
        if not self.failed:
            super().emit(record)

    def handleError(self, record):
        # Do not let logging print the failing record (or loop on a full disk).
        self.failed = True
        getLogger("discord").warning("Karn file logging stopped after a write or rotation failure. Check disk space and permissions.")


def configure_logging(*, maintenance=False):
    discord = getLogger("discord")
    if not maintenance and not any(handler.name == "karn.console" for handler in discord.handlers):
        console = StreamHandler()
        console.name = "karn.console"
        setup_logging(handler=console, root=False)

    for handler in logger.handlers[:]:
        if handler.name == "karn.file":
            logger.removeHandler(handler)
            handler.close()
    if getenv("KARN_LOG_ENABLED", "true").lower() in ("false", "no", "off", "0"):
        return

    try:
        path = ROOT / (getenv("KARN_LOG_PATH") or "logs/karn.log")
        if maintenance:
            path = path.with_name(f"{path.stem}.maintenance{path.suffix}")
        size = int(getenv("KARN_LOG_MAX_BYTES") or 10 * 1024 * 1024)
        backups = int(getenv("KARN_LOG_BACKUPS") or 5)
        if size < 1 or not 1 <= backups <= 100:
            raise ValueError
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handler = KarnFileHandler(path, maxBytes=size, backupCount=backups, encoding="utf-8")
    except (OSError, ValueError, OverflowError) as error:
        discord.warning("Cannot enable Karn file logging (%s). Check KARN_LOG_PATH, limits and permissions.",
                        type(error).__name__)
        return

    handler.name = "karn.file"
    handler.setLevel(INFO)
    formatter = Formatter("%(asctime)sZ %(levelname)s %(name)s %(message)s", "%Y-%m-%dT%H:%M:%S")
    formatter.converter = gmtime
    handler.setFormatter(formatter)
    logger.setLevel(INFO)
    logger.addHandler(handler)
