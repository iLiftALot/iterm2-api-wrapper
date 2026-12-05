from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from functools import partialmethod
from pathlib import Path
from threading import Lock
from time import perf_counter
from typing import TYPE_CHECKING, Generator, Literal, TypedDict

from loguru import _logger as LoguruLoggerModule
from loguru import logger as loguru_logger
from rich.console import Console

from ..utils.env import Env


if TYPE_CHECKING:
    from loguru import BasicHandlerConfig, FileHandlerConfig, Record
    from loguru import Logger as LoguruLogger

LogLevelName = Literal["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "FATAL", "CRITICAL"] | str
LogLevelCode = Literal[5, 10, 20, 30, 40, 50] | int
LogLevel = LogLevelName | LogLevelCode


class LevelMapByName(TypedDict):
    TRACE: Literal[5]
    DEBUG: Literal[10]
    INFO: Literal[20]
    WARNING: Literal[30]
    ERROR: Literal[40]
    FATAL: Literal[50]
    CRITICAL: Literal[50]


LevelMapByValue = TypedDict(
    "LevelMapByValue",
    {
        "5": Literal["TRACE"],
        "10": Literal["DEBUG"],
        "20": Literal["INFO"],
        "30": Literal["WARNING"],
        "40": Literal["ERROR"],
        "50": Literal["CRITICAL"],
    },
)


level_map_by_name: LevelMapByName = {
    "TRACE": 5,
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "ERROR": 40,
    "FATAL": 50,
    "CRITICAL": 50,
}
level_map_by_value: LevelMapByValue = {
    "5": "TRACE",
    "10": "DEBUG",
    "20": "INFO",
    "30": "WARNING",
    "40": "ERROR",
    "50": "CRITICAL",
}


def _level_no(level: LogLevel) -> LogLevelCode:
    level_specifier: LogLevelName

    if isinstance(level, int):
        level_specifier = level_map_by_value[str(level)]
    else:
        level_specifier = level_map_by_name[level]

    return loguru_logger.level(level_specifier).no


def _level_name(level: LogLevel) -> LogLevelName:
    if isinstance(level, int):
        return level_map_by_value[str(level)]
    return level


def _json_argument(value: object) -> object:
    try:
        return json.dumps(value, indent=2)
    except (TypeError, ValueError):
        return value


class JsonLogger:
    def __init__(self, logger: LoguruLogger) -> None:
        self._logger = logger
        self._core = getattr(logger, "_core", LoguruLoggerModule.Core())
        self.add = logger.add
        self.bind = logger.bind
        self.catch = logger.catch
        self.complete = logger.complete
        self.configure = logger.configure
        self.contextualize = logger.contextualize
        self.disable = logger.disable
        self.enable = logger.enable
        self.level = logger.level
        self.remove = logger.remove
        self.opt = logger.opt
        self.parse = logger.parse
        self.patch = logger.patch
        self.reinstall = logger.reinstall
        self.start = logger.start
        self.stop = logger.stop

    def log(self, level: LogLevel, message: str, /, *args: object, depth: int = 1, **kwargs: object) -> None:
        # self._logger.bind(**kwargs).opt(depth=1, capture=False).log(
        self.bind(**kwargs).opt(depth=depth, capture=False).log(
            level,
            message,
            *(_json_argument(value) for value in args),
            **{key: _json_argument(value) for key, value in kwargs.items()},
        )

    trace = partialmethod(log, "TRACE")
    debug = partialmethod(log, "DEBUG")
    info = partialmethod(log, "INFO")
    success = partialmethod(log, "SUCCESS")
    warning = partialmethod(log, "WARNING")
    error = partialmethod(log, "ERROR")
    fatal = partialmethod(log, "FATAL")
    critical = partialmethod(log, "CRITICAL")

    def exception(self, message: str, /, *args: object, **kwargs: object) -> None:
        self.bind(**kwargs).opt(depth=1, capture=False).exception(
            message,
            *(_json_argument(value) for value in args),
            **{key: _json_argument(value) for key, value in kwargs.items()},
        )

    @property
    def min_levelno(self) -> LogLevelCode:
        level_name = _level_name(int(self._core.min_level))
        return self.level(level_name).no

    @contextmanager
    def timer(self, label: str, level: LogLevel) -> Generator[JsonLogger]:
        """Log success/failure elapsed time and re-raise failures unchanged."""
        start = perf_counter()
        try:
            yield self
        except Exception as exception:
            elapsed = perf_counter() - start
            self.error(f"{label} failed after {elapsed:.3f}s: {exception}", stack_offset=1)
            raise
        else:
            elapsed = perf_counter() - start
            self.log(level, f"{label} completed in {elapsed:.3f}s", depth=2)


console = Console()
_logger_lock = Lock()
_logger: JsonLogger | None = None
_PACKAGE_NAME = __name__.partition(".")[0]
_package_console_level = loguru_logger.level("DEBUG").no


def set_package_console_level(level: LogLevel) -> None:
    """Set the package's minimum level on its built-in console sink."""
    global _package_console_level
    _package_console_level = _level_no(level)


def _filter_console(record: Record) -> bool:
    name = record["name"]
    return name is None or name.partition(".")[0] != _PACKAGE_NAME or record["level"].no >= _package_console_level


def get_logger() -> JsonLogger:
    with _logger_lock:
        return _spawn_logger()


def _spawn_logger() -> JsonLogger:
    global _logger

    if _logger is not None:
        return _logger

    def get_pkg_name(file_path: str = "pyproject.toml") -> str:
        from tomllib import load

        pkg_name = "app"
        path = Path(file_path).resolve()
        if not path.exists():
            return pkg_name

        data = load(path.open("rb"))

        if "project" in data and "name" in data["project"]:
            return data["project"]["name"]

        return pkg_name

    def build_file_hyperlink(record: Record, label: str) -> str:
        from urllib.parse import quote

        path = quote(str(Path(record["file"].path).resolve()), safe="/")
        lineno = record["line"]
        link = f"vscode://file{path}:{lineno}:1"
        osc_seq = f"\033]8;;{link}\a{label}\033]8;;\a"
        return osc_seq

    def module_name_patcher(record: Record) -> None:
        if record["name"] == "__main__":
            record["name"] = record["module"]

    def log_format(record: Record, *, hyperlinks: bool = False) -> str:
        time_format = "<green>{time:YYYY-MM-DD@HH:mm:ss.SSS}</green>"
        level_format = "<level>{level: <8}</level>"
        message_format = "<fg #56E045>{message}</fg #56E045>"
        location_format = ":".join([
            f"<light-cyan>{{name}}{'.{function}' if record['function'] != '<module>' else ''}</light-cyan>",
            "<dim>{line}</dim>",
        ])

        if hyperlinks is True:
            location_format = build_file_hyperlink(record, location_format)

        return f"{time_format} | {level_format} | {location_format} - {message_format}\n{{exception}}"

    def ensure_log_path(path: str = "logs/app.log") -> Path:
        log_path = (Path(__file__).parents[3] / path).resolve()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        return log_path

    console_handler_config: BasicHandlerConfig = {
        "sink": sys.stdout,
        "level": "DEBUG",
        "filter": _filter_console,
        "format": lambda record: "\n" + log_format(record, hyperlinks=sys.stdout.isatty()),
        "enqueue": True,
        "diagnose": Env.isDev(),
    }
    file_handler_config: FileHandlerConfig = {
        "sink": ensure_log_path(f"logs/{get_pkg_name()}.log"),
        "level": "WARNING",
        "rotation": "5 MB",
        "format": log_format,
        "colorize": False,
        "enqueue": True,
    }

    loguru_logger.configure(handlers=[file_handler_config, console_handler_config], patcher=module_name_patcher)
    _logger = JsonLogger(loguru_logger)
    return _logger
