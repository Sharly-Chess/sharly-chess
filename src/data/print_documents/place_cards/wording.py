"""The wording of a place card in the card's language: the Jinja filters for
ordinals ('1st', '1er') and the words whose form follows a number ('1 point',
'2 points'), and the letters of the colours ('W', 'B')."""

import re
from typing import Any

from jinja2 import pass_context
from jinja2.runtime import Context
from markupsafe import Markup

from common.i18n import get_locale, locales, pgettext
from common.i18n.utils import has_ordinals, ordinal_integer, plural_category

_FRACTIONS: dict[str, float] = {'¼': 0.25, '½': 0.5, '¾': 0.75}
_NUMBER_RE = re.compile(r'^(?P<sign>[-+]?)(?P<whole>\d*)(?P<fraction>[¼½¾]?)$')


def card_language(context: Context) -> str:
    """The language the card is worded in, the interface's by default."""
    return context.get('card_language') or get_locale()


def to_number(value: Any) -> float | None:
    """The number a field shows ('3½', '12', '-½'), None when it shows none."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = _NUMBER_RE.match(str(value or '').strip())
    if match is None or not (match['whole'] or match['fraction']):
        return None
    number = float(match['whole'] or 0) + _FRACTIONS.get(match['fraction'], 0.0)
    return -number if match['sign'] == '-' else number


@pass_context
def ordinal(context: Context, value: Any) -> Any:
    """The rank *value* as an ordinal ('1st', '2e'); anything else as given."""
    number = to_number(value)
    if number is None or not number.is_integer():
        return value
    language = card_language(context)
    if not has_ordinals(language):
        return str(int(number))
    return Markup(ordinal_integer(int(number), language))


@pass_context
def plural(context: Context, value: Any, **forms: str) -> str:
    """The one of *forms* (keyed by CLDR plural category: one='point',
    other='points') that agrees with the number *value*. 'other' stands in for
    a category left out, and for a field that shows no number."""
    other = forms.get('other', '')
    number = to_number(value)
    if number is None:
        return other
    return forms.get(plural_category(number, card_language(context))) or other


def colour_letters(language: str) -> tuple[str, str]:
    """The letters of White and Black in *language*, or in the interface's
    when it is not translated."""
    locale = language if language in locales else None
    return (
        pgettext('white color for place cards', 'W', locale),
        pgettext('black color for place cards', 'B', locale),
    )
