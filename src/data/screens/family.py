import functools
import weakref
from datetime import datetime
from functools import cached_property
from math import ceil
from typing import TYPE_CHECKING
from _weakref import ReferenceType

from common.i18n import _
from data.screens.live_layout import live_key, live_value
from data.screens.screen import Screen
from data.screens.screen_set import format_range

from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredFamily

if TYPE_CHECKING:
    from data.access_levels.client import Client
    from data.event import Event
    from data.screens.display_controller import DisplayController
    from data.tournament import Tournament
    from data.screens.timer import Timer
    from data.screens.screen_types import ScreenType


class Family:
    """A data wrapper around a StoredFamily."""

    def __init__(
        self,
        event: Event,
        stored_family: StoredFamily,
    ):
        self._event_ref: ReferenceType[Event] = weakref.ref(event)
        self.stored_family: StoredFamily = stored_family
        self._calculated_first: int = 0
        self._calculated_last: int = 0
        self._calculated_number: int = 0
        self._calculated_parts: int = 1
        self.error: str | None = None

        # http://rednafi.com/python/lru_cache_on_methods/
        self._calculate_and_cache_screens = functools.lru_cache()(
            self._calculate_screens
        )

    @property
    def event(self) -> Event:
        event = self._event_ref()
        if event is None:
            raise RuntimeError('Event reference has been garbage collected')
        return event

    @property
    def id(self) -> int:
        assert self.stored_family.id is not None, 'Family id is not set.'
        return self.stored_family.id

    @property
    def type(self) -> str:
        """The family's type id (a built-in id or a plugin-defined one), kept
        as a plain string (see ``Screen.type``)."""
        return self.stored_family.type

    @property
    def screen_type(self) -> ScreenType:
        """The screen-type entity for this family, resolved through the
        manager (so a plugin-defined type is honoured)."""
        from data.screens.manager import ScreenTypeManager

        return ScreenTypeManager(self.event).get_object(self.type)

    @property
    def public(self) -> bool:
        return self.stored_family.public

    @property
    def uniq_id(self) -> str:
        return self.stored_family.uniq_id

    def _live[T](self, field: str, default: T) -> T:
        """The value of *field* shown while the live update of this family
        is on, *default* otherwise (see `data.screens.live_layout`)."""
        return live_value(
            self.event.uniq_id, live_key('family', self.uniq_id), field, default
        )

    @property
    def is_paged(self) -> bool:
        return True

    @property
    def collection_item_id(self) -> str:
        return f'family-{self.id}'

    @property
    def name(self) -> str:
        name: str = self.stored_family.name or _('%t (%f to %l)')
        return name.replace('%t', self.subject)

    @property
    def subject(self) -> str:
        """The name of what the pages show: the tournament, for most types."""
        return self.screen_type.family_subject(self)

    @property
    def display_controllers(self) -> list[DisplayController]:
        """The display controllers this multi-screen is set up for."""
        return [
            display_controller
            for display_controller in self.event.sorted_display_controllers
            if self.id in display_controller.stored_display_controller.item_family_ids
        ]

    def resolve_label(
        self, template: str, abbreviated: bool = False, page: int | None = None
    ) -> str:
        """Substitute the tokens %t (tournament), %f/%l (first/last of the
        family's overall range, or of the range of *page*, counted from 1) and
        %r (the first–last range) in a label template. ``abbreviated``
        shortens player names (menu navigation)."""
        text = template.replace('%t', self.subject)
        if '%f' not in text and '%l' not in text and '%r' not in text:
            return text
        screens = list(self.screens_by_uniq_id.values())
        if page is not None:
            screens = screens[page - 1 : page]
        if not screens:
            first = last = '-'
        else:
            first = self.screen_type.page_bounds(screens[0], abbreviated)[0]
            last = self.screen_type.page_bounds(screens[-1], abbreviated)[1]
        text = text.replace('%r', format_range(first, last))
        return text.replace('%f', first).replace('%l', last)

    @property
    def label_template(self) -> str:
        """The family name as a label template: the range ``(%f - %l)`` is
        appended when the name carries neither ``%f`` nor ``%l`` (so a family
        always shows its range), otherwise the name is used as is."""
        name = self.name
        if '%f' in name or '%l' in name:
            return name
        return f'{name} (%r)'

    @property
    def display_name(self) -> str:
        """The family's full name for admin display (cards, menu details)."""
        return self.resolve_label(self.label_template, abbreviated=False)

    def page_display_name(self, page: int) -> str:
        """The full name of one page (counted from 1) of the family: that of
        the family, with the range of the page instead of the overall one."""
        return _('{name}, page {page}').format(
            name=self.resolve_label(self.label_template, page=page), page=page
        )

    @property
    def nav_label(self) -> str:
        """The family's compact name for the navigation menu."""
        return self.resolve_label(self.label_template, abbreviated=True)

    def _menu_label_template(self, with_tournament: bool = False) -> str:
        """The menu-label template: the range ``%f - %l`` is appended to the
        custom menu text (or used alone when there is none), unless the user
        already placed a ``%f``/``%l`` token themselves. When automatic (no
        custom text) and ``with_tournament``, the subject name is prefixed
        to disambiguate families of different subjects. A single-screen
        family has no meaningful range, so the range is not appended (the
        subject name is used when automatic)."""
        text = self.menu_text or ''
        if '%f' in text or '%l' in text:
            return text
        if len(self.screens_by_uniq_id) <= 1:
            return text or '%t'
        if not text and with_tournament:
            text = '%t'
        return f'{text} %r'.strip()

    def menu_label(self, with_tournament: bool = False) -> str:
        """The family's menu label (full), with its tokens resolved."""
        return self.resolve_label(
            self._menu_label_template(with_tournament), abbreviated=False
        )

    def nav_menu_label(self, with_tournament: bool = False) -> str:
        """The family's menu label for the navigation menu (abbreviated)."""
        return self.resolve_label(
            self._menu_label_template(with_tournament), abbreviated=True
        )

    @property
    def in_multi_family_menu(self) -> bool:
        """Whether the menu this family belongs to covers more than one
        family."""
        for menu in self.event.sorted_menus:
            families = menu.covered_families
            if any(family.id == self.id for family in families):
                return len(families) > 1
        return False

    @property
    def tournament_id(self) -> int | None:
        """The tournament the pages show, ``None`` when they show something
        else (see ``ScreenType.family_subject``)."""
        return self.stored_family.tournament_id

    @property
    def tournament(self) -> Tournament:
        assert self.tournament_id is not None, 'The family shows no tournament.'
        return self.event.tournaments_by_id[self.tournament_id]

    @property
    def shows_team_matches(self) -> bool:
        """Whether boards screens of this family show team-match
        blocks: only team-vs-team pairing systems have match envelopes —
        flat fixed-table systems (e.g. Molter) keep the individual board
        list even in a team event."""
        return (
            self.tournament_id is not None
            and self.tournament.is_team_tournament
            and self.tournament.pairing_system.paired_by_team
        )

    @property
    def columns(self) -> int:
        return self._live('columns', self.stored_family.columns) or 1

    @property
    def font_size(self) -> int:
        return self._live('font_size', self.stored_family.font_size) or 100

    @property
    def menu_text(self) -> str:
        return self.stored_family.menu_text

    @property
    def timer_id(self) -> int | None:
        return self._live('timer_id', self.stored_family.timer_id)

    @property
    def timer(self) -> Timer | None:
        return self.event.timers_by_id.get(self.timer_id) if self.timer_id else None

    def set_timer(self, timer_id: int | None) -> None:
        with EventDatabase(self.event.uniq_id, True) as database:
            database.set_stored_family_timer_id(self.id, timer_id)
        self.stored_family.timer_id = timer_id

    @property
    def page_delay(self) -> int | None:
        """How many seconds each page is shown wherever the pages turn, or
        ``None`` to follow the feed's default or the rotator's delay."""
        return self.stored_family.page_delay

    @property
    def accepts_input(self) -> bool:
        """Whether results can be entered, or players checked in, on the
        pages of this multi-screen."""
        return self.screen_type.input_option and self.stored_family.accepts_input

    def accepts_input_from(self, client: Client) -> bool:
        """Whether *client* may enter results, or check players in, on the
        pages of this multi-screen."""
        return (
            self.accepts_input
            and self.tournament_id is not None
            and self.screen_type.client_can_input(client, self.tournament_id)
        )

    @property
    def allowed_in_rotators(self) -> bool:
        """Whether the multi-screen can go through a rotator: not while
        someone may be using it."""
        return not self.accepts_input

    @property
    def input_exit_button(self) -> bool:
        return bool(self.stored_family.input_exit_button)

    @property
    def icon_str(self) -> str:
        return self.screen_type.icon_str

    @property
    def type_str(self) -> str:
        return self.screen_type.family_type_str(self)

    @property
    def first(self) -> int | None:
        return self.stored_family.first

    @property
    def last(self) -> int | None:
        return self.stored_family.last

    @property
    def parts(self) -> int | None:
        return self.stored_family.parts

    @property
    def number(self) -> int | None:
        return self.stored_family.number

    @property
    def fixed_board_order(self) -> str | None:
        return self.stored_family.fixed_board_order

    @property
    def message_default(self) -> bool:
        return bool(self._live('message_default', self.stored_family.message_default))

    @property
    def message_text(self) -> str | None:
        return (
            self.event.message_text
            if self.message_default
            else self._live('message_text', self.stored_family.message_text)
        )

    @property
    def last_update(self) -> datetime:
        return self.stored_family.last_update

    def _calculate_screens(self) -> bool:
        item_range = self.screen_type.family_item_range(self)
        self._calculated_first = item_range.first
        self._calculated_last = item_range.last
        cut_items_number: int = item_range.item_count
        if cut_items_number:
            # OK now we know the number of items and the number of the first item to take
            # Let's go for the number of items by part and the number of parts
            if self.number:
                if item_range.players_instead_of_boards:
                    self._calculated_number = self.number * 2
                elif item_range.number_per_column:
                    # In team mode ``number`` counts matches per COLUMN
                    # (easier to reason about than display rows, since a
                    # match spans several rows) — scale to a per-screen
                    # item count.
                    self._calculated_number = self.number * self.columns
                else:
                    self._calculated_number = self.number
            elif self.parts:
                self._calculated_number = ceil(cut_items_number / self.parts)
            else:
                self._calculated_number = cut_items_number
            divisor: int = (
                self.columns * 2
                if item_range.players_instead_of_boards
                else self.columns
            )
            # ensure that the number of items is divisible by the number of columns
            if self._calculated_number % divisor != 0:
                self._calculated_number = min(
                    (self._calculated_number // divisor + 1) * divisor, cut_items_number
                )
            # recalculate the number of parts
            # (because the number of items by part may increase to fit the number of columns)
            self._calculated_parts = ceil(cut_items_number / self._calculated_number)
        return True

    @cached_property
    def screens_by_uniq_id(self) -> dict[str, Screen]:
        screens_by_uniq_id: dict[str, Screen] = {}
        if self._calculate_and_cache_screens():
            for family_index in range(1, self.calculated_parts + 1):
                screen: Screen = Screen(
                    self.event, family=self, family_part=family_index
                )
                screens_by_uniq_id[screen.uniq_id] = screen
        return screens_by_uniq_id

    @cached_property
    def calculated_first_screen_id(self) -> str:
        return next(iter(self.screens_by_uniq_id.keys()))

    @cached_property
    def calculated_first(self) -> int:
        self._calculate_and_cache_screens()
        return self._calculated_first

    @cached_property
    def calculated_last(self) -> int:
        self._calculate_and_cache_screens()
        return self._calculated_last

    @cached_property
    def calculated_number(self) -> int:
        self._calculate_and_cache_screens()
        return self._calculated_number

    @cached_property
    def calculated_parts(self) -> int:
        self._calculate_and_cache_screens()
        return self._calculated_parts

    @property
    def numbers_str(self) -> str:
        strings, offset = self.screen_type.family_number_strings(self)
        first = self.first + offset if self.first is not None else None
        last = self.last + offset if self.last is not None else None
        match (self.first, self.last, self.number, self.parts):
            case (None, None, None, None):
                return strings['all']
            case (f, None, None, None) if f is not None:
                return strings['from'].format(first=first)
            case (None, l, None, None) if l is not None:
                return strings['to'].format(last=last)
            case (f, l, None, None) if f is not None and l is not None:
                return strings['range'].format(first=first, last=last)
            case (None, None, number, None) if number is not None:
                return strings['number'].format(number=number)
            case (f, None, number, None) if f is not None and number is not None:
                return strings['number_from'].format(first=first, number=number)
            case (None, l, number, None) if l is not None and number is not None:
                return strings['number_to'].format(last=last, number=number)
            case (f, l, number, None) if (
                f is not None and l is not None and number is not None
            ):
                return strings['number_range'].format(
                    first=first, last=last, number=number
                )
            case (None, None, None, parts) if parts is not None:
                return strings['parts'].format(parts=parts)
            case (f, None, None, parts) if f is not None and parts is not None:
                return strings['parts_from'].format(first=first, parts=parts)
            case (None, l, None, parts) if l is not None and parts is not None:
                return strings['parts_to'].format(last=last, parts=parts)
            case (f, l, None, parts) if (
                f is not None and l is not None and parts is not None
            ):
                return strings['parts_range'].format(
                    first=first, last=last, parts=parts
                )
            case _:
                raise ValueError(
                    f'first={self.first}, last={self.last}, parts={self.parts}, number={self.number}'
                )

    def __str__(self) -> str:
        return f'{self.subject} ({self.numbers_str})'
