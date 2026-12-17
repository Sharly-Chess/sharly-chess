from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from utils.option import Option


class SharlyChessException(Exception):
    def __init__(self, string: str):
        super().__init__(string)


class DatabaseInaccessibleException(SharlyChessException):
    """Error raised when a database file exists but cannot be opened
    (locked by another program, file sync such as OneDrive, permissions…)."""


class DatabaseCorruptedException(SharlyChessException):
    """Error raised when a database file exists and can be opened but holds
    something that is not a readable database any more.

    Kept apart from the other failures so that such an event can be listed and
    offered its snapshots, rather than quietly disappearing."""


class InvalidFileNameException(SharlyChessException):
    """Error raised when a name would designate a file of another folder than
    the one it is looked for in."""


class DictReaderException(SharlyChessException):
    """Error raised when validating the content of a dict."""

    def __init__(self, path: list[str], message: str):
        log_prefix = '.'.join(path) + ' - ' if path else ''
        super().__init__(log_prefix + message)


class ImporterError(SharlyChessException):
    """Error raised validating a data import."""


class PairingEngineError(SharlyChessException):
    """Error raised when the pairing engine fails to produce pairings.

    *detail* is the engine's own diagnostic (its stderr/stdout), phrased for
    the operator and safe to surface in the UI. The full exception message
    still carries the internal context for the logs."""

    def __init__(self, message: str, detail: str):
        super().__init__(message)
        self.detail = detail


class PairingEngineTimeout(PairingEngineError):
    """Error raised when the pairing engine does not answer in time."""


class PairedDeletionError(SharlyChessException):
    """Error raised when deleting a player or a team that has been paired."""


class OptionError(SharlyChessException):
    """Error raised when validating an option.

    ``field_id`` is the form field the message is shown under, the option's
    own by default. A document-level error can point it at another, always
    visible field when the option's own field may be hidden.
    """

    def __init__(self, message: str, option: Option, field_id: str | None = None):
        super().__init__(message)
        self.option = option
        self.field_id = field_id or option.id


class FormError(SharlyChessException):
    """Error raised when validating a form value."""
