import logging
import time
from logging import Logger, LogRecord, getLogger
from logging.config import dictConfig
from logging.handlers import RotatingFileHandler
import sys
from pathlib import Path
from typing import Any, cast

from colorama import Fore, Style

from common import APP_NAME, LOG_FILE, DEVEL_ENV
from gui.gui_logger import GUILogHandler


class ConsoleOrNullHandler(logging.Handler):
    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        if DEVEL_ENV:
            return logging.StreamHandler(sys.stdout)
        return logging.NullHandler()


class TolerantRotatingFileHandler(RotatingFileHandler):
    """A rotating log file that goes on being written when it cannot be
    renamed. On Windows, a file another program holds open (OneDrive syncing
    it, an antivirus, an editor) cannot be renamed: the standard handler then
    drops every line, retrying the rotation on each one, until that program
    lets go of the file. This one keeps writing to the current file and tries
    the rotation again after a while."""

    RETRY_DELAY: float = 60.0  # seconds

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._next_rollover_attempt: float = 0.0

    def shouldRollover(self, record: LogRecord) -> bool:
        if time.monotonic() < self._next_rollover_attempt:
            return False
        return bool(super().shouldRollover(record))

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except PermissionError:
            self._next_rollover_attempt = time.monotonic() + self.RETRY_DELAY
            if self.stream is None:
                self.stream = self._open()


class LoggingConfigValues:
    """This class is used to store the parameters used to build the logging config."""

    console_log_level: int = logging.INFO
    console_color: bool = True
    console_show_date: bool = False
    console_show_level: bool = False


def default_logging_config_values() -> LoggingConfigValues:
    """The default values of the logging config, used in forms."""
    return LoggingConfigValues()


# The module logging parameters, used to build the logging config.
_LOGGING_CONFIG_VALUES: LoggingConfigValues = default_logging_config_values()
_LOGGER: Logger


def logging_config_values() -> LoggingConfigValues:
    """The default values of the logging config, used in forms."""
    return _LOGGING_CONFIG_VALUES


def set_logging_config(
    console_log_level: int | None = None,
    console_color: bool | None = None,
    console_show_date: bool | None = None,
    console_show_level: bool | None = None,
) -> dict[str, Any]:
    """Set logging parameters, returns the logging config as a dict that can be used by logging libraries."""
    global _LOGGER
    if console_log_level is not None:
        _LOGGING_CONFIG_VALUES.console_log_level = console_log_level
    if console_color is not None:
        _LOGGING_CONFIG_VALUES.console_color = console_color
    if console_show_date is not None:
        _LOGGING_CONFIG_VALUES.console_show_date = console_show_date
    if console_show_level is not None:
        _LOGGING_CONFIG_VALUES.console_show_level = console_show_level
    dictConfig(logging_config := get_logging_config())
    _LOGGER = getLogger(APP_NAME)
    return logging_config


def get_logging_config() -> dict[str, Any]:
    """Returns the logging config as a dict that can be used by logging libraries."""
    console_format: str = f'{
        "%(log_color)s" if _LOGGING_CONFIG_VALUES.console_color else ""
    }{"[%(asctime)s] " if _LOGGING_CONFIG_VALUES.console_show_date else ""}{
        "%(levelname)-10s" if _LOGGING_CONFIG_VALUES.console_show_level else ""
    }%(message)s{"%(reset)s" if _LOGGING_CONFIG_VALUES.console_color else ""}'

    logging_config: dict[str, Any] = {
        'version': 1,
        'disable_existing_loggers': False,
        'formatters': {
            'console_formatter': {
                '()': 'colorlog.ColoredFormatter',
                'fmt': console_format,
                'datefmt': '%H:%M:%S',
                'reset': True,
                'log_colors': {
                    'DEBUG': 'white',
                    'INFO': 'light_white',
                    'WARNING': 'yellow',
                    'ERROR': 'red',
                    'CRITICAL': 'red,bg_light_white',
                },
                'secondary_log_colors': {},
                'style': '%',
            },
            'file_formatter': {
                'format': '%(asctime)s %(levelname)-10s%(message)s',
                'datefmt': '%Y-%m-%d %H:%M:%S',
                'style': '%',
            },
        },
        'handlers': {
            'console': {
                'class': ConsoleOrNullHandler,
                'level': _LOGGING_CONFIG_VALUES.console_log_level,
                'formatter': 'console_formatter',
                'stream': 'ext://sys.stdout',
            },
            'gui': {
                '()': 'gui.gui_logger.build_gui_handler',
                'formatter': 'console_formatter',
                'level': _LOGGING_CONFIG_VALUES.console_log_level,
            },
        },
        'loggers': {
            APP_NAME: {
                'handlers': ['console', 'gui'],
                'level': logging.DEBUG,
                'propagate': False,
            },
            'litestar': {
                'handlers': ['console', 'gui'],
                'level': logging.INFO,
            },
            'uvicorn': {
                'handlers': ['console', 'gui'],
                'level': logging.INFO,
                'propagate': False,
            },
            'uvicorn.error': {
                'handlers': ['console', 'gui'],
                'level': logging.INFO,
                'propagate': False,
            },
            'uvicorn.access': {
                'handlers': ['console', 'gui'],
                'level': logging.INFO,
                'propagate': False,
            },
            'pytds': {
                'handlers': ['console', 'gui'],
                'level': logging.WARNING,
                'propagate': False,
            },
        },
    }
    log_file_path: Path = Path(LOG_FILE)
    log_file_path.parent.mkdir(parents=True, exist_ok=True)
    logging_config['handlers']['file'] = {
        # The class itself, not its dotted name: the configuration is applied
        # while this module is being imported, when its name cannot be
        # resolved yet.
        'class': TolerantRotatingFileHandler,
        'level': logging.DEBUG,
        'formatter': 'file_formatter',
        'filename': str(log_file_path),
        'maxBytes': 500 * 1024,
        'backupCount': 5,
        'encoding': 'UTF-8',
    }
    for logger_name in logging_config['loggers']:
        logging_config['loggers'][logger_name]['handlers'].append('file')
    return logging_config


set_logging_config()


def get_logger() -> Logger:
    """Returns the global logger."""
    return _LOGGER


def __flush_logger() -> None:
    for handler in _LOGGER.handlers:
        handler.flush()


def print_interactive_info(string: str, end: str = '\n') -> None:
    """Prints the message to stdout with color."""
    __flush_logger()
    print(Fore.LIGHTWHITE_EX + Style.BRIGHT + string + Style.RESET_ALL, end=end)


def print_interactive_success(string: str, end: str = '\n') -> None:
    """Prints the message to stdout with color."""
    __flush_logger()
    print(Fore.GREEN + Style.BRIGHT + string + Style.RESET_ALL, end=end)


def print_interactive_warning(string: str, end: str = '\n') -> None:
    """Prints the message to stdout with color."""
    __flush_logger()
    print(Fore.YELLOW + Style.BRIGHT + string + Style.RESET_ALL, end=end)


def print_interactive_error(string: str, end: str = '\n') -> None:
    """Prints the message to stdout with color."""
    __flush_logger()
    print(Fore.RED + Style.BRIGHT + string + Style.RESET_ALL, end=end)


def print_interactive_input(string: str, end: str = '\n') -> None:
    """Prints the message to stdout with color."""
    __flush_logger()
    print(Fore.CYAN + Style.BRIGHT + string + Style.RESET_ALL, end=end)


def input_interactive(string: str) -> str:
    """Prints the message to stdout with color, and returns the user input.
    If the message could not be Unicode decoded, raises KeyboardInterrupt."""
    __flush_logger()

    if GUILogHandler.instance:
        return cast(str, GUILogHandler.instance.gui.handle_interactive_input(string))

    print(Fore.CYAN + Style.BRIGHT + string + Style.RESET_ALL, end='')
    try:
        result = input().strip().upper()
    except UnicodeDecodeError as exc:
        raise KeyboardInterrupt() from exc
    return result


def input_interactive_yn(
    title: str, question: str, yes_is_default: bool = False
) -> bool:
    """Prints the message to stdout with color postfixed with [Y/n] etc, and returns the user input.
    If the message could not be Unicode decoded, raises KeyboardInterrupt."""
    from common.i18n import _, pgettext

    __flush_logger()

    if GUILogHandler.instance:
        return cast(
            bool,
            GUILogHandler.instance.gui.handle_interactive_yn(
                title, question, yes_is_default
            ),
        )

    yes_answer = pgettext('the letter to answer yes', 'Y')
    no_answer = pgettext('the letter to answer no', 'N')
    question = question + _(' [{yes_answer}/{no_answer}]?').format(
        yes_answer=yes_answer.upper() if yes_is_default else yes_answer.lower(),
        no_answer=no_answer.upper() if not yes_is_default else no_answer.lower(),
    )

    while True:
        print(Fore.CYAN + Style.BRIGHT + question + Style.RESET_ALL, end='')

        try:
            result = input().strip().upper()
        except UnicodeDecodeError as exc:
            raise KeyboardInterrupt() from exc

        if result == yes_answer or (result == '' and yes_is_default):
            return True
        if result == no_answer or (result == '' and not yes_is_default):
            return False


def quit_app() -> None:
    if GUILogHandler.instance:
        GUILogHandler.instance.gui.quit_app()
        return

    sys.exit(0)
