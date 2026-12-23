from operator import attrgetter
from typing import TYPE_CHECKING
import weakref
from _weakref import ReferenceType

from common.i18n import _
from data.screens.family import Family
from data.screens.manager import ScreenTypeManager
from data.screens.screen import Screen
from data.screens.timer import Timer
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredMenu, StoredMenuItem
from utils.enum import MenuSubmenuMode

if TYPE_CHECKING:
    from data.event import Event
    from data.screens.display_controller import DisplayController
    from data.screens.screen_types import ScreenType


class MenuNavEntry:
    """A single entry in a screen's navigation bar: either one screen, or a
    family shown as one item opening a submenu of its screens."""

    def __init__(
        self,
        screens: list[Screen],
        family: Family | None = None,
        label: str | None = None,
    ):
        self.screens = screens
        self.family = family
        self._label = label

    @property
    def is_family(self) -> bool:
        return self.family is not None

    @property
    def screen(self) -> Screen:
        return self.screens[0]

    @property
    def label(self) -> str:
        if self._label is not None:
            return self._label
        if self.family is not None:
            return self.family.nav_menu_label()
        return self.screens[0].menu_entry_label


def _inline_family_label(screen: Screen, multiple_families: bool) -> str:
    """Label for a family screen shown as an individual (inline) item:
    - a custom menu label is used as a prefix before this screen's range;
    - automatically, the subject name is used as the prefix only when
      several families coexist in the menu;
    - a single-screen family shows the prefix alone (no range)."""
    family = screen.family
    assert family is not None
    menu_text = family.menu_text or ''
    if '%f' in menu_text or '%l' in menu_text:
        # The user tokenised the label themselves: resolve it per screen.
        return screen.menu_entry_label
    if menu_text:
        prefix = menu_text.replace('%t', family.subject)
    elif multiple_families:
        prefix = family.subject
    else:
        prefix = ''
    if len(family.screens_by_uniq_id) <= 1:
        return prefix or family.subject
    return f'{prefix} {screen.menu_range_label}'.strip()


def _dropdown_family_label(family: Family, range_screen: Screen | None) -> str:
    """Title of a family dropdown: a custom label as prefix, else the
    subject name, followed by a range. The range is that of the currently
    displayed screen (``range_screen``) when it belongs to the family,
    otherwise the family's overall range."""
    menu_text = family.menu_text or ''
    if '%f' in menu_text or '%l' in menu_text:
        # The user tokenised the label themselves.
        if range_screen is not None:
            return range_screen.menu_entry_label
        return family.resolve_label(menu_text, abbreviated=True)
    prefix = menu_text.replace('%t', family.subject) if menu_text else family.subject
    if range_screen is not None:
        range_label = range_screen.menu_range_label
    else:
        range_label = family.resolve_label('%r', abbreviated=True)
    return f'{prefix} {range_label}'.strip()


def group_menu_nav_entries(
    screens: list[Screen],
    menu: Menu | None = None,
    current_screen: Screen | None = None,
) -> list[MenuNavEntry]:
    """Build the navigation entries for a menu's screens. When the menu uses
    submenus, each family's screens (kept in first-appearance order) are
    collapsed into a single dropdown entry; otherwise every screen is a
    top-level entry (families expanded inline)."""
    family_ids = {screen.family.id for screen in screens if screen.family is not None}
    multiple_families = len(family_ids) > 1
    if menu is None or not menu.use_submenus(screens):
        entries: list[MenuNavEntry] = []
        for screen in screens:
            if screen.family is None:
                entries.append(MenuNavEntry([screen]))
            else:
                entries.append(
                    MenuNavEntry(
                        [screen],
                        label=_inline_family_label(screen, multiple_families),
                    )
                )
        return entries
    current_family_id = (
        current_screen.family.id
        if current_screen is not None and current_screen.family is not None
        else None
    )
    entries = []
    family_entry_by_id: dict[int, MenuNavEntry] = {}
    for screen in screens:
        family = screen.family
        if family is None:
            entries.append(MenuNavEntry([screen]))
            continue
        entry = family_entry_by_id.get(family.id)
        if entry is None:
            range_screen = current_screen if family.id == current_family_id else None
            entry = MenuNavEntry(
                [], family, label=_dropdown_family_label(family, range_screen)
            )
            family_entry_by_id[family.id] = entry
            entries.append(entry)
        entry.screens.append(screen)
    return entries


class MenuItem:
    def __init__(
        self,
        event: Event,
        stored_menu_item: StoredMenuItem,
    ):
        self._event_ref: ReferenceType[Event] = weakref.ref(event)
        self.stored_menu_item = stored_menu_item

    @property
    def event(self) -> Event:
        event = self._event_ref()
        if event is None:
            raise RuntimeError('Event reference has been garbage collected')
        return event

    @property
    def id(self) -> int:
        assert self.stored_menu_item.id is not None
        return self.stored_menu_item.id

    @property
    def menu(self) -> Menu:
        return self.event.menus_by_id[self.stored_menu_item.menu_id]

    @property
    def screen(self) -> Screen | None:
        if screen_id := self.stored_menu_item.screen_id:
            return self.event.basic_screens_by_id[screen_id]
        return None

    @property
    def family(self) -> Family | None:
        if family_id := self.stored_menu_item.family_id:
            return self.event.families_by_id[family_id]
        return None

    @property
    def screen_type(self) -> str | None:
        return self.stored_menu_item.screen_type or None

    @property
    def screen_type_object(self) -> ScreenType | None:
        if not self.screen_type:
            return None
        return ScreenTypeManager(self.event).get_object(self.screen_type)

    @property
    def index(self) -> int:
        return self.stored_menu_item.index

    @property
    def screens(self) -> list[Screen]:
        """The screens this item resolves to: a single screen, a family's
        screens, or every event screen of the item's screen type."""
        if screen := self.screen:
            return [screen]
        if family := self.family:
            return list(family.screens_by_uniq_id.values())
        if screen_type := self.screen_type:
            # All screens of this type (basic and family-generated), ordered by
            # uniq_id. Sorting by name is avoided on purpose: Screen.name for a
            # ranking screen needs precomputed player ranks, which the menu
            # resolution must not depend on.
            return sorted(
                (
                    screen
                    for screen in self.event.screens_by_uniq_id.values()
                    if screen.type == screen_type
                ),
                key=lambda screen: screen.uniq_id,
            )
        return []


class Menu:
    """A data wrapper around a stored menu."""

    def __init__(
        self,
        event: Event,
        stored_menu: StoredMenu,
    ):
        self._event_ref: ReferenceType[Event] = weakref.ref(event)
        self.stored_menu = stored_menu
        self.menu_items_by_id = self._get_menu_items_by_id()

    @property
    def event(self) -> Event:
        event = self._event_ref()
        if event is None:
            raise RuntimeError('Event reference has been garbage collected')
        return event

    @property
    def id(self) -> int:
        assert self.stored_menu.id is not None
        return self.stored_menu.id

    @property
    def default_type(self) -> str | None:
        return self.stored_menu.default_type or None

    @property
    def submenu_mode(self) -> MenuSubmenuMode:
        return MenuSubmenuMode(self.stored_menu.submenu_mode)

    @property
    def timer_id(self) -> int | None:
        return self.stored_menu.timer_id

    @property
    def timer(self) -> Timer | None:
        """The timer shown on every screen of the menu, instead of theirs."""
        return self.event.timers_by_id.get(self.timer_id) if self.timer_id else None

    def set_timer(self, timer_id: int | None) -> None:
        with EventDatabase(self.event.uniq_id, True) as database:
            database.set_stored_menu_timer_id(self.id, timer_id)
        self.stored_menu.timer_id = timer_id

    def use_submenus(self, screens: list[Screen]) -> bool:
        """Whether families among *screens* are shown as dropdown submenus
        (rather than expanded inline). In automatic mode, dropdowns are used
        when the menu covers more than one family."""
        match self.submenu_mode:
            case MenuSubmenuMode.DROPDOWN:
                return True
            case MenuSubmenuMode.NO_DROPDOWN:
                return False
            case _:  # AUTOMATIC
                family_ids = {
                    screen.family.id for screen in screens if screen.family is not None
                }
                return len(family_ids) > 1

    @property
    def name(self) -> str:
        """The stored name, or — when none is set — an automatic name: the
        seeded default's screen type label, otherwise the distinct screen
        types the menu covers, joined by ' / '."""
        if self.stored_menu.name:
            return self.stored_menu.name
        manager = ScreenTypeManager(self.event)
        if self.stored_menu.default_type:
            return manager.get_object(self.stored_menu.default_type).name
        type_ids: list[str] = []
        for screen in self.resolved_screens():
            if screen.type not in type_ids:
                type_ids.append(screen.type)
        if type_ids:
            return ' / '.join(manager.get_object(type_id).name for type_id in type_ids)
        return _('Menu')

    @property
    def display_controllers(self) -> list[DisplayController]:
        """The display controllers this menu is set up for."""
        return [
            display_controller
            for display_controller in self.event.sorted_display_controllers
            if self.id in display_controller.stored_display_controller.item_menu_ids
        ]

    @property
    def stored_menu_items(self) -> list[StoredMenuItem]:
        return self.stored_menu.stored_menu_items

    @property
    def sorted_menu_items(self) -> list[MenuItem]:
        return sorted(self.menu_items_by_id.values(), key=attrgetter('index'))

    @property
    def screens(self) -> list[Screen]:
        return [item.screen for item in self.sorted_menu_items if item.screen]

    @property
    def families(self) -> list[Family]:
        return [item.family for item in self.sorted_menu_items if item.family]

    @property
    def screen_types(self) -> list[str]:
        return [item.screen_type for item in self.sorted_menu_items if item.screen_type]

    @property
    def screen_type_objects(self) -> list[ScreenType]:
        manager = ScreenTypeManager(self.event)
        return [manager.get_object(screen_type) for screen_type in self.screen_types]

    @property
    def covered_basic_screens(self) -> list[Screen]:
        """All basic screens the menu claims: those added individually plus
        every basic screen of an included screen type."""
        screens: dict[str, Screen] = {screen.uniq_id: screen for screen in self.screens}
        for screen_type in self.screen_types:
            for screen in self.event.sorted_basic_screens_by_screen_type[screen_type]:
                screens[screen.uniq_id] = screen
        return list(screens.values())

    @property
    def covered_families(self) -> list[Family]:
        """All families the menu claims: those added individually plus every
        family of an included screen type."""
        families: dict[int, Family] = {family.id: family for family in self.families}
        for screen_type in self.screen_types:
            for family in self.event.families_by_screen_type.get(screen_type, []):
                families[family.id] = family
        return list(families.values())

    @property
    def first_screen(self) -> Screen | None:
        """The first screen the menu points to, used to open the menu."""
        screens = self.resolved_screens()
        return screens[0] if screens else None

    def resolved_screens(self) -> list[Screen]:
        """Every screen this menu points to, in item order, de-duplicated:
        individual screens, each family's screens and every screen of any
        included screen type."""
        screens: list[Screen] = []
        seen: set[str] = set()
        for item in self.sorted_menu_items:
            for screen in item.screens:
                if screen.uniq_id not in seen:
                    seen.add(screen.uniq_id)
                    screens.append(screen)
        return screens

    def screens_for(self, include_private: bool) -> list[Screen]:
        """The screens a viewer can reach through this menu."""
        screens = self.resolved_screens()
        if include_private:
            return screens
        return [screen for screen in screens if screen.public]

    def nav_entries(
        self, current_screen: Screen, include_private: bool
    ) -> list[MenuNavEntry]:
        """The navigation bar, when there is somewhere to go."""
        screens = self.screens_for(include_private)
        if len(screens) < 2:
            return []
        return group_menu_nav_entries(screens, self, current_screen)

    def screen_indexes(self, include_private: bool) -> dict[str, int]:
        return {
            screen.uniq_id: index
            for index, screen in enumerate(self.screens_for(include_private))
        }

    def _get_menu_items_by_id(self) -> dict[int, MenuItem]:
        menu_items_by_id = {}
        for stored_menu_item in self.stored_menu.stored_menu_items:
            assert stored_menu_item.id is not None
            menu_items_by_id[stored_menu_item.id] = MenuItem(
                self.event, stored_menu_item
            )
        return menu_items_by_id

    def delete_menu_item(self, menu_item_id: int) -> None:
        if menu_item_id not in self.menu_items_by_id:
            raise ValueError(
                f'Menu item [{menu_item_id}] not part of menu [{self.id}].'
            )
        with EventDatabase(self.event.uniq_id, True) as database:
            database.delete_stored_menu_item(menu_item_id)
            del self.menu_items_by_id[menu_item_id]
            ordered_ids = [item.id for item in self.sorted_menu_items]
            self._set_menu_item_indexes(database, ordered_ids)

    def reorder_menu_items(self, ordered_ids: list[int]) -> None:
        if len(ordered_ids) != len(self.menu_items_by_id):
            raise ValueError(f'{ordered_ids=}')
        for menu_item in self.menu_items_by_id.values():
            if menu_item.id not in ordered_ids:
                raise ValueError(f'Menu item {menu_item.id} missing for menu {self.id}')
        with EventDatabase(self.event.uniq_id, True) as database:
            self._set_menu_item_indexes(database, ordered_ids)

    def _set_menu_item_indexes(
        self, database: EventDatabase, ordered_ids: list[int]
    ) -> None:
        for index, menu_item_id in enumerate(ordered_ids):
            stored_menu_item = self.menu_items_by_id[menu_item_id].stored_menu_item
            stored_menu_item.index = index
            database.update_stored_menu_item(stored_menu_item)

    def add_menu_item(
        self,
        screen_id: int | None = None,
        family_id: int | None = None,
        screen_type: str | None = None,
    ) -> None:
        stored_menu_item = StoredMenuItem(
            id=None,
            menu_id=self.id,
            screen_id=screen_id,
            family_id=family_id,
            screen_type=screen_type or None,
            index=len(self.stored_menu_items),
        )
        with EventDatabase(self.event.uniq_id, True) as database:
            new_id = database.add_stored_menu_item(stored_menu_item)
            stored_menu_item.id = new_id
            self.menu_items_by_id[new_id] = MenuItem(self.event, stored_menu_item)
