from collections.abc import Callable
from functools import cache
from operator import attrgetter
import unicodedata
from string import capwords
from babel import Locale
from typing import Any

from jinja2 import TemplateError


def locale_flag_url(locale: str) -> str:
    """Returns the uri of a locale to the image of its flag."""
    return f'/static/images/locales/{locale}.svg'


def locale_localized_name(locale: str) -> str:
    """Returns the locale in its own language."""
    return capwords(str(Locale.parse(locale).get_display_name()))


def unicode_normalize(string: str) -> str:
    """Removes the accents of the string, cf https://www.unicode.org/reports/tr15/#Norm_Forms"""
    return ''.join(
        filter(
            lambda c: not unicodedata.combining(c),
            unicodedata.normalize('NFKD', string),
        )
    )


def normalized_key(s: str | None) -> str:
    """Normalize and casefold a string for consistent comparisons.
    None is treated as empty string.
    """
    if s is None:
        return ''
    return unicodedata.normalize('NFKD', str(s)).casefold()


def by(*attrs: str) -> Callable[[Any], tuple[str, ...]]:
    """Return a normalized sort key function for one or more string attributes."""
    getters = [attrgetter(a) for a in attrs]
    return lambda obj: tuple(normalized_key(g(obj)) for g in getters)


def parse_jinja_string(
    template_string: str,
    context: dict[str, Any] | None = None,
    on_error: str | None = None,
) -> str:
    """Renders a text written by a user."""
    from web.settings import user_text_environment

    try:
        return user_text_environment.from_string(template_string).render(context or {})
    except TemplateError as te:
        return on_error or str(te)


def parse_jinja_template(
    template_name: str,
    context: dict[str, Any] | None = None,
    on_error: str | None = None,
) -> str:
    from web.settings import template_engine

    try:
        return template_engine.get_template(template_name).render(context)
    except TemplateError as te:
        return on_error or str(te)


# ---------------------------------------------------------------------------
# Ordinals
# ---------------------------------------------------------------------------

# Letters an ordinal ends with, per language. The plural is the stage names'
# ('8es de finale'), which name an ordinal rather than count with it, so it
# never comes out of the affix functions below.
_ORDINAL_SUFFIXES: dict[str, tuple[str, ...]] = {
    'en': ('st', 'nd', 'rd', 'th'),
    'fr': ('er', 'e', 'es'),
}


def ordinal_suffixes() -> tuple[str, ...]:
    """Every ending an ordinal may take in the current language, for
    recognising one inside a text. Empty for a language whose endings nobody
    has written down — the text then reads as it was written."""
    from common.i18n import get_locale

    return _ORDINAL_SUFFIXES.get(get_locale(), ())


@cache
def _ordinal_affix_en(value: int) -> tuple[str, str]:
    suffix = 'th'
    if not 11 <= value <= 13:
        suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(value % 10, suffix)
    return '', suffix


@cache
def _ordinal_affix_fr(value: int) -> tuple[str, str]:
    return '', 'er' if value == 1 else 'e'


_ORDINAL_AFFIX_FUNCTIONS: dict[str, Callable[[int], tuple[str, str]]] = {
    'en': _ordinal_affix_en,
    'fr': _ordinal_affix_fr,
}


def has_ordinals(locale: str) -> bool:
    """Whether ordinals can be written in *locale*."""
    return locale in _ORDINAL_AFFIX_FUNCTIONS


def ordinal_integer(value: int, locale: str | None = None) -> str:
    """The ordinal of *value*, its ending raised — '1st', '1er', '8e' — in
    *locale*, the current language by default."""
    from common.i18n import get_locale

    locale = locale or get_locale()
    try:
        affix_fn = _ORDINAL_AFFIX_FUNCTIONS[locale]
    except KeyError:
        raise NotImplementedError(
            f'no ordinal affix function for locale {locale}'
        ) from None
    prefix, suffix = affix_fn(value)
    return f'{prefix}{value}<sup>{suffix}</sup>'


# ---------------------------------------------------------------------------
# Plurals
# ---------------------------------------------------------------------------

# The CLDR plural categories, in the order they are presented.
PLURAL_CATEGORIES: tuple[str, ...] = ('zero', 'one', 'two', 'few', 'many', 'other')

# The numbers a chess document counts: scores in half points, ranks, rounds,
# players. A category no number of this range falls into (the French 'many'
# of the millions) is never offered.
_PLURAL_SAMPLES: tuple[int | float, ...] = tuple(
    half // 2 if half % 2 == 0 else half / 2 for half in range(2 * 1000 + 1)
)


def plural_category(value: float, locale: str) -> str:
    """The CLDR plural category of *value* in *locale* ('one', 'few', 'other'...)."""
    if float(value).is_integer():
        value = int(value)
    return str(Locale.parse(locale).plural_form(value))


@cache
def plural_categories(locale: str) -> tuple[tuple[str, str], ...]:
    """The plural categories a chess document can meet in *locale*, each with
    a few of its numbers for an example — (('one', '0, ½, 1…'), ('other',
    '2, 2½, 3…')) in French."""
    from utils import Utils

    samples: dict[str, list[int | float]] = {}
    for value in _PLURAL_SAMPLES:
        samples.setdefault(plural_category(value, locale), []).append(value)
    categories: list[tuple[str, str]] = []
    for category in PLURAL_CATEGORIES:
        values = samples.get(category)
        if not values:
            continue
        shown = values[:3]
        example = ', '.join(Utils.points_str(value) for value in shown)
        if len(values) > len(shown):
            example += '…'
        categories.append((category, example))
    return tuple(categories)
