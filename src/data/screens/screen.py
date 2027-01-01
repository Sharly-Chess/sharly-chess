import weakref
from collections.abc import Collection
from datetime import datetime
from functools import cached_property
from math import ceil
from typing import TYPE_CHECKING
from _weakref import ReferenceType

from common.background import inline_image_data, inline_image_url
from common.i18n import _
from common.logger import get_logger
from data.screens.live_layout import live_key, live_layout, live_value
from data.screens.pdf import PdfDocument, PdfError, is_uploaded_pdf, shown_pages
from data.screens.screen_set import ScreenSet, format_range
from data.screens.slideshow import (
    Slideshow,
    SlideshowBackground,
    SlideshowLibrary,
    SlideshowSettings,
    SlideshowColumnsTransition,
    SlideshowTransition,
)
from data.screens.timer import Timer
from plugins.utils import PluginData
from utils.css import css_string
from utils.enum import BoardSelectionMode

from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredScreen

if TYPE_CHECKING:
    from data.access_levels.client import Client
    from data.event import Event
    from data.screens.display_controller import DisplayController
    from data.screens.family import Family
    from data.screens.screen_types import ScreenType


logger = get_logger()


class Screen:
    """A data wrapper around a stored screen."""

    # The bounds and the step of the font size (a percentage) that the
    # managers of the screens can set live from the screen itself, and in
    # the edit forms of the screens and the families.
    FONT_SIZE_MIN: int = 50
    FONT_SIZE_MAX: int = 300
    FONT_SIZE_STEP: int = 1
    # The bounds of the number of columns they can set the same way. These
    # bounds also apply to the edit forms of the screens and the families.
    COLUMNS_MIN: int = 1
    COLUMNS_MAX: int = 10

    def __init__(
        self,
        event: Event,
        stored_screen: StoredScreen | None = None,
        family: Family | None = None,
        family_part: int | None = None,
    ):
        if stored_screen is None:
            assert family is not None and family_part is not None, (
                f'screen={stored_screen}, family={family}, family_part={family_part}'
            )
        else:
            assert family is None and family_part is None, (
                f'screen={stored_screen}, family={family}, family_part={family_part}'
            )
        self._event_ref: ReferenceType[Event] = weakref.ref(event)
        self.stored_screen: StoredScreen | None = stored_screen
        self._family_ref: ReferenceType[Family] | None = (
            weakref.ref(family) if family else None
        )
        self.family_part: int | None = family_part
        # The document of an image screen, with the image it was read from.
        self._pdf_document: tuple[str, PdfDocument] | None = None

    @property
    def event(self) -> Event:
        event = self._event_ref()
        if event is None:
            raise RuntimeError('Event reference has been garbage collected')
        return event

    @property
    def family(self) -> Family | None:
        return self._family_ref() if self._family_ref else None

    @cached_property
    def screen_sets_by_id(self) -> dict[int | None, ScreenSet]:
        if not self.screen_type.has_screen_sets:
            return {}
        if self.stored_screen:
            return {
                stored_screen_set.id: ScreenSet(
                    self, stored_screen_set=stored_screen_set
                )
                for stored_screen_set in self.stored_screen.stored_screen_sets
            }
        return {
            self.id: ScreenSet(self, family=self.family, family_part=self.family_part)
        }

    @property
    def screen_sets(self) -> Collection[ScreenSet]:
        return self.screen_sets_by_id.values()

    @property
    def id(self) -> int:
        return (
            self.stored_screen.id
            if self.stored_screen and self.stored_screen.id
            else -1
        )

    @property
    def family_id(self) -> int | None:
        return self.family.id if self.family else None

    @property
    def type(self) -> str:
        """The screen's type id (a built-in id or a plugin-defined one). Use
        ``screen_type`` for behaviour/metadata; this is the raw id stored on
        the screen (or family)."""
        if self.stored_screen:
            return self.stored_screen.type
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return self.family.type

    @property
    def screen_type(self) -> ScreenType:
        """The screen-type entity for this screen, resolved through the
        manager (so a plugin-defined type is honoured)."""
        from data.screens.manager import ScreenTypeManager

        return ScreenTypeManager(self.event).get_object(self.type)

    @property
    def public(self) -> bool:
        if self.stored_screen:
            return self.stored_screen.public
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return self.family.public

    @property
    def uniq_id(self) -> str:
        if self.stored_screen:
            return self.stored_screen.uniq_id
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return f'{self.family.uniq_id}:{self.family_part:03}'

    @property
    def is_paged(self) -> bool:
        return False

    @property
    def paging_obstacle(self) -> str | None:
        """Why this screen, of a type that pages, cannot be turned into a
        paged screen, ``None`` when it can: a paged screen shows a range of a
        single tournament."""
        if len(self.screen_sets) > 1:
            return _(
                'This screen cannot be paged: it shows several sets, a paged screen shows only one.'
            )
        if any(
            screen_set.board_selection_mode == BoardSelectionMode.SPECIFIC
            for screen_set in self.screen_sets
        ):
            return _(
                'This screen cannot be paged: it shows specific board numbers, a paged screen shows a range of boards.'
            )
        return None

    @property
    def can_be_paged(self) -> bool:
        """Whether this screen can be turned into a paged screen: one of a
        type that pages, showing at most one set, whose items are a range
        (not specific board numbers)."""
        return (
            self.stored_screen is not None
            and self.screen_type.families_allowed
            and self.paging_obstacle is None
        )

    @property
    def collection_item_id(self) -> str:
        return str(self.id)

    @property
    def name(self) -> str:
        """The stored name or, when none is set, the automatic one."""
        if self.stored_screen and self.stored_screen.name:
            return self.stored_screen.name
        return self.screen_type.default_screen_name(self)

    @property
    def display_controllers(self) -> list[DisplayController]:
        """The display controllers this screen is set up for."""
        if self.stored_screen is None:
            return []
        return [
            display_controller
            for display_controller in self.event.sorted_display_controllers
            if self.stored_screen.id
            in display_controller.stored_display_controller.item_screen_ids
        ]

    @property
    def page_display_controllers(self) -> list[DisplayController]:
        """The display controllers held on this page of a multi-screen."""
        if self.family is None or self.family_part is None:
            return []
        return [
            display_controller
            for display_controller in self.event.sorted_display_controllers
            if display_controller.shows_family_page(self.family, self.family_part)
        ]

    def _live[T](self, field: str, default: T) -> T:
        """The value of *field* shown while the live update of this screen is
        on, *default* otherwise (see `data.screens.live_layout`)."""
        assert self.stored_screen is not None
        return live_value(
            self.event.uniq_id,
            live_key('screen', self.stored_screen.uniq_id),
            field,
            default,
        )

    @property
    def live_target(self) -> tuple[str, str]:
        """Whose live update this screen follows: its own (``'screen'``), or
        that of its family (``'family'``), with the uniq ID of either."""
        if self.stored_screen:
            return 'screen', self.stored_screen.uniq_id
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return 'family', self.family.uniq_id

    @property
    def live_update_on(self) -> bool:
        """Whether the live update this screen follows is on."""
        return live_layout(self.event.uniq_id, live_key(*self.live_target)) is not None

    @property
    def columns(self) -> int:
        if self.stored_screen:
            return self._live('columns', self.stored_screen.columns) or 1
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return self.family.columns

    @property
    def font_size(self) -> int | None:
        if self.stored_screen:
            return self._live('font_size', self.stored_screen.font_size)
        if self.family:
            return self.family.font_size
        return None

    @property
    def menu_text(self) -> str | None:
        if self.stored_screen:
            return self.stored_screen.menu_text
        if self.family:
            return self.family.menu_text
        return None

    def _resolve_menu_label(self, template: str) -> str:
        """Substitute %t (the subject), %f/%l (this screen's first/last, with
        abbreviated player names) and %r (the first–last range) in a menu
        label template."""
        subject = self.screen_type.screen_subject(self)
        if subject is None:
            return template
        text = template.replace('%t', subject)
        if '%f' in text or '%l' in text or '%r' in text:
            first, last = self.screen_type.page_bounds(self, abbreviated=True)
            text = text.replace('%r', format_range(first, last))
            text = text.replace('%f', first).replace('%l', last)
        return text

    @property
    def menu_entry_label(self) -> str:
        """The label shown for this screen in menus: the custom menu text
        (tokens resolved) if set; for a family-generated screen its own range
        with abbreviated player names (compact submenu items); otherwise the
        screen name (which, when automatic, is the screen's tournament
        name(s))."""
        if self.menu_text:
            return self._resolve_menu_label(self.menu_text)
        if self.family is not None:
            return self._resolve_menu_label(self.family.label_template)
        return self.name

    @property
    def menu_range_label(self) -> str:
        """This screen's range alone (``%f - %l`` with abbreviated player
        names). Used for the items of a family submenu."""
        if self.screen_type.screen_subject(self) is None:
            return ''
        return format_range(*self.screen_type.page_bounds(self, abbreviated=True))

    @property
    def range_label(self) -> str:
        """This screen's range alone, with full names."""
        if self.screen_type.screen_subject(self) is None:
            return ''
        return format_range(*self.screen_type.page_bounds(self, abbreviated=False))

    @property
    def timer(self) -> Timer | None:
        timer_id: int | None
        if self.stored_screen:
            timer_id = self._live('timer_id', self.stored_screen.timer_id)
        elif self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        else:
            timer_id = self.family.timer_id

        return self.event.timers_by_id.get(timer_id) if timer_id else None

    def set_timer(self, timer_id: int | None) -> None:
        assert self.stored_screen is not None
        with EventDatabase(self.event.uniq_id, True) as database:
            database.set_stored_screen_timer_id(self.id, timer_id)
        self.stored_screen.timer_id = timer_id

    @cached_property
    def sorted_screen_sets(self) -> list[ScreenSet]:
        return sorted(
            self.screen_sets,
            key=lambda screen_set: screen_set.order or 0,
        )

    @property
    def accepts_input(self) -> bool:
        """Whether results can be entered, or players checked in, on this
        screen."""
        if not self.screen_type.input_option:
            return False
        if self.stored_screen:
            return self.stored_screen.accepts_input
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return self.family.accepts_input

    def accepts_input_from(self, client: Client) -> bool:
        """Whether *client* may enter results, or check players in, on this
        screen."""
        return self.accepts_input and any(
            self.screen_type.client_can_input(client, screen_set.tournament_id)
            for screen_set in self.screen_sets
        )

    @property
    def allowed_in_rotators(self) -> bool:
        """Whether the screen can go through a rotator: not while someone may
        be using it, nor when it goes through images at its own pace."""
        return not self.accepts_input and self.screen_type.allowed_in_rotators

    @property
    def input_exit_button(self) -> bool:
        if self.stored_screen:
            return bool(self.stored_screen.input_exit_button)
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return self.family.input_exit_button

    @property
    def icon_str(self) -> str:
        return self.screen_type.icon_str

    @property
    def type_str(self) -> str:
        return self.screen_type.type_str(self)

    @property
    def last_update(self) -> datetime:
        if self.stored_screen:
            return self.stored_screen.last_update
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return self.family.last_update

    @cached_property
    def slideshow(self) -> Slideshow | None:
        """The slideshow shown by a slideshow screen, ``None`` when it does not
        exist on this computer."""
        return (
            SlideshowLibrary.find(self.stored_screen.slideshow_id)
            if self.stored_screen
            else None
        )

    @property
    def slideshow_navigation(self) -> bool:
        """Whether a slideshow screen has buttons to change its images, or an
        image screen those of its document."""
        stored = self.stored_screen
        assert stored is not None
        return self._live('slideshow_navigation', stored.slideshow_navigation)

    @property
    def slideshow_settings(self) -> SlideshowSettings:
        """How a slideshow screen shows the images of its slideshow, or an image
        screen its image or the pages of its document."""
        stored = self.stored_screen
        assert stored is not None
        return SlideshowSettings(
            delay=self._live('slideshow_delay', stored.slideshow_delay),
            random=self._live('slideshow_random', stored.slideshow_random),
            rows=self._live('slideshow_rows', stored.slideshow_rows),
            columns=self._live('slideshow_columns', stored.slideshow_columns),
            background=SlideshowBackground(
                self._live('slideshow_background', stored.slideshow_background)
            ),
            background_color=self.background_color,
            transition=SlideshowTransition(
                self._live('slideshow_transition', stored.slideshow_transition)
            ),
            columns_transition=SlideshowColumnsTransition(
                self._live(
                    'slideshow_columns_transition', stored.slideshow_columns_transition
                )
            ),
        )

    @property
    def background_image(self) -> str:
        if self.stored_screen:
            return (
                self._live('background_image', self.stored_screen.background_image)
                or ''
            )
        return ''

    @property
    def pdf_document(self) -> PdfDocument | None:
        """The document whose pages an image screen shows, ``None`` when it
        shows an image."""
        image = self.background_image
        if not is_uploaded_pdf(image):
            return None
        if self._pdf_document is None or self._pdf_document[0] != image:
            self._pdf_document = image, PdfDocument(inline_image_data(image) or b'')
        return self._pdf_document[1]

    @property
    def pdf_pages(self) -> list[int]:
        """The pages of its document that an image screen shows, none when it
        cannot be read."""
        document = self.pdf_document
        if self.stored_screen is None or document is None:
            return []
        try:
            return shown_pages(
                self._live('pdf_pages', self.stored_screen.pdf_pages),
                document.page_count,
            )
        except PdfError, ValueError:
            return []

    @property
    def pdf_duration(self) -> int:
        """The seconds that an image screen takes to show all the pages of its
        document, 0 when they do not follow one another."""
        if not (count := len(self.pdf_pages)):
            return 0
        settings = self.slideshow_settings
        places = settings.rows * settings.columns
        if count <= places:
            return 0
        shifting = (
            settings.columns > 1
            and settings.columns_transition == SlideshowColumnsTransition.SHIFT
        )
        step = settings.rows if shifting else places
        return settings.delay * (ceil((count - places) / step) + 1)

    def pdf_page_color(self, page: int) -> str:
        """The colour that a page of the document of an image screen is laid on
        when it is not blurred."""
        document = self.pdf_document
        if (
            document
            and self.slideshow_settings.background == SlideshowBackground.IMAGES
        ):
            return document.page_color(page)
        return self.background_color

    @cached_property
    def _stored_background_url(self) -> str:
        return inline_image_url(
            self.stored_screen.background_image if self.stored_screen else ''
        )

    @property
    def background_url(self) -> str:
        if self.stored_screen and self.background_image != (
            self.stored_screen.background_image or ''
        ):
            # An image shown by the live update, not worth caching.
            return inline_image_url(self.background_image)
        return self._stored_background_url

    @property
    def background_css_image(self) -> str:
        return f'url({css_string(self.background_url)})'

    @property
    def background_color(self) -> str:
        if self.stored_screen:
            color = self._live('background_color', self.stored_screen.background_color)
            if color:
                return color
            if color := self.screen_type.default_background_color:
                return color
        return self.event.background_color

    @property
    def message_default(self) -> bool:
        if self.stored_screen:
            return bool(
                self._live('message_default', self.stored_screen.message_default)
            )
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return self.family.message_default

    @property
    def message_text(self) -> str | None:
        if self.message_default:
            return self.event.message_text
        if self.stored_screen:
            return self._live('message_text', self.stored_screen.message_text)
        if self.family is None:
            raise RuntimeError('Family reference unexpectedly None')
        return self.family.message_text

    @cached_property
    def plugin_data(self) -> dict[str, PluginData]:
        stored_plugin_data = (
            self.stored_screen.plugin_data if self.stored_screen else {}
        )
        return {
            plugin_id: plugin_data_class.from_stored_value(
                stored_plugin_data.get(plugin_id, {})
            )
            for plugin_id, plugin_data_class in self.screen_type.plugin_data_classes.items()
        }
