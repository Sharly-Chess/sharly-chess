"""Texts written to the files a spreadsheet opens."""

import re
from typing import Any

# A phone number or a signed number starts like a formula and is none.
_FORMULA = re.compile(r'[=@\t\r]|[+-](?![\d\s().,/-]*$)')


def text_cell(value: Any) -> Any:
    """The value of a CSV cell, marked as text if a spreadsheet would run it
    as a formula."""
    if isinstance(value, str) and _FORMULA.match(value):
        return f"'{value}"
    return value


def read_text_cell(value: str) -> str:
    """The value `text_cell` was given."""
    if value.startswith("'") and _FORMULA.match(value[1:]):
        return value[1:]
    return value
