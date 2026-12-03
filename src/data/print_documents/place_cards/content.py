"""Conversion between a text item's stored Jinja string and the visual editor's
"content builder" model: an ordered list of parts, each either literal text or a
field.

A field renders its value wrapped in an optional prefix/suffix that only appear
when the value is non-empty, i.e. it serialises to::

    {% if <expr> %}<prefix>{{ <expr> }}<suffix>{% endif %}

Two more parts print a word that agrees with the card's data. A gendered text
agrees with a player's gender::

    {{ <player>.gendered(man='he', woman='she', unknown='they') }}

and a number-dependent text with a number, by CLDR plural category::

    {{ <expr> | plural(one='point', other='points') }}

Anything the parser does not recognise as a field is kept verbatim as a text
part, so hand-authored Jinja (loops, custom conditions...) round-trips untouched
and still renders.

A part is a plain dict:
    {'k': 't', 'v': <literal text>}
    {'k': 'f', 'e': <expr>, 'p': <prefix>, 's': <suffix>}
    {'k': 'g', 'o': <player expr>, 'm': <man>, 'w': <woman>, 'u': <unknown>}
    {'k': 'n', 'e': <number expr>, 'f': {<plural category>: <word>, ...}}
"""

import re
from typing import Any

from jinja2 import Environment, TemplateSyntaxError, nodes

from common.i18n.utils import PLURAL_CATEGORIES

# A field with a conditional prefix/suffix (our own output), or a bare
# interpolation. The conditional alternative is listed first so it wins over the
# bare ``{{ }}`` it contains.
_FIELD_RE = re.compile(
    r'{%-?\s*if\s+(?P<ife>.+?)\s*-?%}'
    r'(?P<pre>.*?){{-?\s*(?P<ife2>.+?)\s*-?}}(?P<suf>.*?)'
    r'{%-?\s*endif\s*-?%}'
    r'|{{-?\s*(?P<expr>.+?)\s*-?}}',
    re.DOTALL,
)


_GENDERED_KEYS: dict[str, str] = {'man': 'm', 'woman': 'w', 'unknown': 'u'}

_ENVIRONMENT = Environment()


def _dotted_name(node: nodes.Node) -> str | None:
    """'pairing.white_player' for the attribute chain it is written as."""
    if isinstance(node, nodes.Name):
        return node.name
    if isinstance(node, nodes.Getattr):
        owner = _dotted_name(node.node)
        return f'{owner}.{node.attr}' if owner else None
    return None


def _string_kwargs(
    node: nodes.Call | nodes.Filter, keys: set[str]
) -> dict[str, str] | None:
    """The keyword arguments of a call written by the content builder: string
    constants only, under the given names. None for anything else."""
    if node.args or node.dyn_args or node.dyn_kwargs:
        return None
    kwargs: dict[str, str] = {}
    for keyword in node.kwargs:
        key, value = keyword.key, keyword.value
        if not isinstance(key, str) or key not in keys:
            return None
        if not isinstance(value, nodes.Const) or not isinstance(value.value, str):
            return None
        kwargs[key] = value.value
    return kwargs


def _wording_part(expr: str) -> dict[str, Any] | None:
    """The gendered or number-dependent text *expr* prints, if it is one."""
    try:
        template = _ENVIRONMENT.parse('{{ ' + expr + ' }}')
    except TemplateSyntaxError:
        return None
    if len(template.body) != 1:
        return None
    output = template.body[0]
    if not isinstance(output, nodes.Output) or len(output.nodes) != 1:
        return None
    node = output.nodes[0]
    if (
        isinstance(node, nodes.Call)
        and isinstance(node.node, nodes.Getattr)
        and node.node.attr == 'gendered'
    ):
        subject = _dotted_name(node.node.node)
        words = _string_kwargs(node, set(_GENDERED_KEYS))
        if subject is None or words is None:
            return None
        part: dict[str, Any] = {'k': 'g', 'o': subject}
        for key, short in _GENDERED_KEYS.items():
            part[short] = words.get(key, '')
        return part
    if isinstance(node, nodes.Filter) and node.name == 'plural' and node.node:
        number = _dotted_name(node.node)
        forms = _string_kwargs(node, set(PLURAL_CATEGORIES))
        if number is None or forms is None:
            return None
        return {'k': 'n', 'e': number, 'f': forms}
    return None


def _string_literal(value: str) -> str:
    """*value* as a Jinja string literal."""
    return "'" + value.replace('\\', '\\\\').replace("'", "\\'") + "'"


def _keyword_arguments(words: dict[str, str]) -> str:
    return ', '.join(f'{key}={_string_literal(word)}' for key, word in words.items())


def parse_content(text: str | None) -> list[dict[str, Any]]:
    """Parse a stored Jinja string into an ordered list of parts."""
    text = text or ''
    parts: list[dict[str, Any]] = []

    def add_text(value: str) -> None:
        if value:
            parts.append({'k': 't', 'v': value})

    pos = 0
    for match in _FIELD_RE.finditer(text):
        add_text(text[pos : match.start()])
        pos = match.end()
        if match.group('expr') is not None:
            expr = match.group('expr').strip()
            parts.append(_wording_part(expr) or {'k': 'f', 'e': expr, 'p': '', 's': ''})
            continue
        expr = match.group('ife2').strip()
        if match.group('ife').strip() == expr:
            parts.append(
                {'k': 'f', 'e': expr, 'p': match.group('pre'), 's': match.group('suf')}
            )
        else:
            # A conditional we did not author (the tested expression differs from
            # the printed one): keep it verbatim so it still renders as intended.
            add_text(match.group(0))
    add_text(text[pos:])
    return parts


_HTML_TAG_RE = re.compile(r'<(/?)([a-zA-Z][\w-]*)')


def is_builder_friendly(text: str | None) -> bool:
    """Whether ``text`` can be edited with the visual content builder. Content
    with Jinja control structures (``{% with %}``, ``{% if/elif %}``, loops...)
    or any raw HTML markup (including ``<br>``) can't be cleanly represented as
    parts, so the editor falls back to a raw Jinja box."""
    text = text or ''
    if _HTML_TAG_RE.search(text):
        return False
    return all(
        '{%' not in part['v'] for part in parse_content(text) if part.get('k') == 't'
    )


def serialize_content(parts: list[dict[str, Any]]) -> str:
    """Serialise a list of parts back into a Jinja string."""
    out: list[str] = []
    for part in parts or []:
        if part.get('k') == 't':
            out.append(part.get('v', ''))
        elif part.get('k') == 'g':
            subject = (part.get('o') or '').strip()
            if not subject:
                continue
            words = {
                key: part.get(short) or ''
                for key, short in _GENDERED_KEYS.items()
                if part.get(short) or key != 'unknown'
            }
            out.append(
                '{{ ' + subject + '.gendered(' + _keyword_arguments(words) + ') }}'
            )
        elif part.get('k') == 'n':
            number = (part.get('e') or '').strip()
            forms = part.get('f') or {}
            if not number or not isinstance(forms, dict):
                continue
            words = {
                category: str(forms[category])
                for category in PLURAL_CATEGORIES
                if forms.get(category)
            }
            if not words:
                continue
            out.append(
                '{{ ' + number + ' | plural(' + _keyword_arguments(words) + ') }}'
            )
        elif part.get('k') == 'f':
            expr = (part.get('e') or '').strip()
            if not expr:
                continue
            prefix = part.get('p', '')
            suffix = part.get('s', '')
            if prefix or suffix:
                # Guard the affixes so they only show when the value is present.
                out.append(
                    '{% if '
                    + expr
                    + ' %}'
                    + prefix
                    + '{{ '
                    + expr
                    + ' }}'
                    + suffix
                    + '{% endif %}'
                )
            else:
                out.append('{{ ' + expr + ' }}')
    return ''.join(out)
