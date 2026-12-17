from jinja2 import Environment

from common.i18n.utils import plural_categories
from data.print_documents.place_cards.data import PlaceCardPlayer
from data.print_documents.place_cards.wording import (
    colour_letters,
    ordinal,
    plural,
    to_number,
)
from utils.enum import PlayerGender


def _render(text: str, language: str, **context: object) -> str:
    environment = Environment(autoescape=True)
    environment.filters['ordinal'] = ordinal
    environment.filters['plural'] = plural
    return environment.from_string(text).render(card_language=language, **context)


def test_to_number():
    assert to_number('3½') == 3.5
    assert to_number('½') == 0.5
    assert to_number('-½') == -0.5
    assert to_number('12') == 12
    assert to_number(4) == 4
    assert to_number('') is None
    assert to_number('W') is None


def test_ordinal():
    assert _render('{{ r | ordinal }}', 'en', r='1') == '1<sup>st</sup>'
    assert _render('{{ r | ordinal }}', 'en', r='12') == '12<sup>th</sup>'
    assert _render('{{ r | ordinal }}', 'en', r='22') == '22<sup>nd</sup>'
    assert _render('{{ r | ordinal }}', 'fr', r='1') == '1<sup>er</sup>'
    assert _render('{{ r | ordinal }}', 'fr', r='3') == '3<sup>e</sup>'
    assert _render('{{ r | ordinal }}', 'en', r='') == ''
    assert _render('{{ r | ordinal }}', 'de', r='3') == '3'


def test_plural_follows_the_card_language():
    text = "{{ p | plural(one='point', other='points') }}"
    assert [_render(text, 'en', p=p) for p in ('0', '½', '1', '1½', '2')] == [
        'points',
        'points',
        'point',
        'points',
        'points',
    ]
    assert [_render(text, 'fr', p=p) for p in ('0', '½', '1', '1½', '2')] == [
        'point',
        'point',
        'point',
        'point',
        'points',
    ]


def test_plural_falls_back_to_other():
    text = "{{ p | plural(other='punkty') }}"
    assert _render(text, 'pl', p='1') == 'punkty'
    assert _render(text, 'en', p='') == 'punkty'


def test_plural_categories_offered():
    assert [key for key, _example in plural_categories('en')] == ['one', 'other']
    assert [key for key, _example in plural_categories('fr')] == ['one', 'other']
    assert dict(plural_categories('fr'))['one'] == '0, ½, 1…'
    assert [key for key, _example in plural_categories('pl')] == [
        'one',
        'few',
        'many',
        'other',
    ]


def test_gendered():
    player = PlaceCardPlayer()
    assert player.gendered(man='he', woman='she') == 'he/she'
    assert player.gendered(man='he', woman='she', unknown='they') == 'they'
    player.set_gender(PlayerGender.WOMAN)
    assert player.gendered(man='he', woman='she', unknown='they') == 'she'
    player.set_gender(PlayerGender.MAN)
    assert player.gendered(man='he', woman='she', unknown='they') == 'he'


def test_colour_letters():
    assert colour_letters('en') == ('W', 'B')
    assert colour_letters('fr') == ('B', 'N')
    assert colour_letters('de') == ('W', 'B')
