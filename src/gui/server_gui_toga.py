"""
Toga GUI interface for Sharly Chess server.

This module provides a Toga-based GUI that can display server logs and control
the server without duplicating server logic.
"""

import asyncio
import ctypes
import io
import json
import locale
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import webbrowser
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from PIL import Image as PILImage

import toga
from packaging.version import Version
from toga import TextInput
from toga.sources import ListSource
from toga.style import Pack
from travertino.constants import COLUMN, ROW
import qrcode

import web
from common import (
    SHARLY_CHESS_VERSION,
    BASE_DIR,
    LOG_DIR,
    FLATPAK_ID,
    DATA_DIR,
    DATA_DIR_MIGRATION,
    DEVEL_ENV,
    MANUAL_PATH_USED,
    SNAPSHOTS_DIR,
)
from common.i18n import _, locales, ngettext
from common.i18n.utils import locale_localized_name
from common.exception import SharlyChessException
from common.local_host_name import (
    DEFAULT_HOST_NAME,
    LocalHostName,
    normalize_host_name,
)
from common.logger import get_logger
from common.updaters.sparkle_updater import SparkleUpdater
from common.updaters.version_updater import VersionUpdater
from common.updaters.windows_updater import WindowsUpdater
from data.print_documents.pdf_rendering import PdfRenderers
from data.snapshot import move_snapshots_root
from data.snapshot_worker import SnapshotScheduler
from database.sqlite.config.config_database import ConfigDatabase
from gui.gui_logger import GUILogHandler
from gui.pdf_renderer import TogaPdfRenderer
from gui.selection_popup import allow_truncated_value, limit_popup_height
from gui.web_view_background import show_window_through
from utils import Utils
from utils.data_dir_migration import (
    DataDirMigration,
    DataDirMoveState,
    sync_service,
)
from utils.file import overlap
from utils.program_variables import ProgramVar
from utils.relaunch import relaunch
from web.channels import publish_ws_event
from web.remote_access_account import is_signed_in, on_account_change, sign_out
from web.remote_access_api import EventHeldElsewhereError
from web.remote_access_manager import (
    current_session as remote_access_session,
    on_remote_access_change,
    start_serving as start_remote_access,
    stop_serving as stop_remote_access,
    stopped_because as remote_access_stopped_because,
    url as remote_access_url,
    use_new_url as use_new_remote_access_url,
)
from web.server_engine import ServerEngine
from common.network import network_label
from common.sharly_chess_config import SharlyChessConfig

logger = get_logger()

# ---------- Minimal ANSI → HTML conversion for WebView ----------
ANSI_SPLIT = r'\x1b\[([0-9;]*)[mK]'


def ansi_to_html(s: str) -> str:
    """
    Convert ANSI string to HTML spans with classes.
    Keeps it simple; anything unknown just resets.
    """

    parts = re.split(f'({ANSI_SPLIT})', s)
    current_classes: list[str] = []
    out: list[str] = []

    def clear_colors(tags: list[str]) -> list[str]:
        return [
            t
            for t in tags
            if t
            not in {
                'red',
                'green',
                'yellow',
                'blue',
                'magenta',
                'cyan',
                'white',
                'bright_red',
                'bright_green',
                'bright_yellow',
                'bright_blue',
                'bright_magenta',
                'bright_cyan',
                'bright_white',
                'dim',
            }
        ]

    def escape_html(string: str) -> str:
        return string.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

    i = 0
    while i < len(parts):
        chunk = parts[i]
        if not chunk:
            i += 1
            continue

        if re.fullmatch(ANSI_SPLIT, chunk):
            # This part is the SGR code; next chunk (i+1) is the code string
            code_str = parts[i + 1] or '0'
            codes = [c for c in code_str.split(';') if c != '']
            if not codes:
                codes = ['0']

            for c in codes:
                try:
                    code = int(c)
                except ValueError:
                    code = 0

                if code == 0:
                    current_classes = []
                elif code == 1:
                    if 'bold' not in current_classes:
                        current_classes.append('bold')
                elif code == 2:
                    current_classes = clear_colors(current_classes)
                    if 'dim' not in current_classes:
                        current_classes.append('dim')
                elif code == 22:
                    current_classes = [
                        t for t in current_classes if t not in ('bold', 'dim')
                    ]
                elif code in (30, 31, 32, 33, 34, 35, 36, 37, 39):
                    current_classes = clear_colors(current_classes)
                    color_map = {
                        30: 'dim',
                        31: 'red',
                        32: 'green',
                        33: 'yellow',
                        34: 'blue',
                        35: 'magenta',
                        36: 'cyan',
                        37: 'white',
                        39: None,
                    }
                    tag = color_map[code]
                    if tag:
                        current_classes.append(tag)
                elif code in (90, 91, 92, 93, 94, 95, 96, 97):
                    current_classes = clear_colors(current_classes)
                    bmap = {
                        90: 'dim',
                        91: 'bright_red',
                        92: 'bright_green',
                        93: 'bright_yellow',
                        94: 'bright_blue',
                        95: 'bright_magenta',
                        96: 'bright_cyan',
                        97: 'bright_white',
                    }
                    current_classes.append(bmap[code])
                else:
                    # Unknown → reset
                    current_classes = []
            i += 2  # Skip the code string too
            continue

        # Regular text
        text = escape_html(chunk)
        if current_classes:
            out.append(f'<span class="{" ".join(current_classes)}">{text}</span>')
        else:
            out.append(text)
        i += 1

    return ''.join(out)


# ---------- HTML template for the log WebView ----------

APPEND_LOG_JS = """
    function(ts, html, level) {{
        var cont = document.getElementById('log');
        if (!cont) return;
        var div = document.createElement('div');
        div.className = 'line ' + (level || 'info');
        div.innerHTML = html;
        cont.appendChild(div);
        window.scrollTo(0, document.body.scrollHeight);
    }};
"""

CLEAR_LOG_JS = """
    function clearLog() {{
        const cont = document.getElementById('log');
        cont.innerHTML = '';
    }}
"""


LOG_HTML = f"""<!doctype html>
<html>
    <head>
        <meta charset="utf-8">
        <title>Sharly Chess Logs</title>
        <style>
            html, body {{ background: #000; color: #d0d0d0; font-family: Menlo, Monaco, monospace; margin: 0; padding: 0; }}
            .wrap {{ padding: 8px 10px; }}
            .line {{ white-space: pre-wrap; word-break: break-word; }}
            .ts {{ color: #888; }}

            /* Level tags */
            .info {{ color: #d0d0d0; }}
            .warning {{ color: #ffd166; }}
            .error {{ color: #ff6666; }}
            .debug {{ color: #a0a0a0; }}
            .success {{ color: #66ff99; }}

            /* ANSI-ish classes */
            .bold {{ font-weight: bold; }}
            .dim {{ color: #888; }}
            .red {{ color: #ff6666; }}
            .green {{ color: #66ff66; }}
            .yellow {{ color: #ffff66; }}
            .blue {{ color: #66aaff; }}
            .magenta {{ color: #ff66ff; }}
            .cyan {{ color: #66ffff; }}
            .white {{ color: #d0d0d0; }}
            .bright_red {{ color: #ff7777; }}
            .bright_green {{ color: #77ff77; }}
            .bright_yellow {{ color: #ffff77; }}
            .bright_blue {{ color: #7777ff; }}
            .bright_magenta {{ color: #ff77ff; }}
            .bright_cyan {{ color: #77ffff; }}
            .bright_white {{ color: #ffffff; }}
            .muted {{ color: #999; }}
        </style>
    </head>
    <body>
        <div class="wrap" id="log"></div>
        <script>
            {APPEND_LOG_JS}
            {CLEAR_LOG_JS}
        </script>
    </body>
</html>
"""

# Fix a Windows Toga issue in v0.52 - _on_gain_focus is called by doesn't exist
if not hasattr(toga.Window, '_on_gain_focus'):

    def _noop_gain(
        self: Any, *_: Any, **__: Any
    ) -> None:  # bound method signature (self will be bound)
        pass

    toga.Window._on_gain_focus = _noop_gain

if not hasattr(toga.Window, '_on_lose_focus'):

    def _noop_lose(self: Any, *_: Any, **__: Any) -> None:
        pass

    toga.Window._on_lose_focus = _noop_lose


def make_qr_pil(data: str) -> PILImage.Image:
    qr = qrcode.QRCode(
        box_size=10,
        border=2,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
    )
    qr.add_data(data)
    qr.make()
    return cast(PILImage.Image, qr.make_image(fill_color='black', back_color='white'))


def pil_to_toga_image(pil_img: PILImage.Image) -> toga.Image:
    buf = io.BytesIO()
    pil_img.save(buf, format='PNG')
    return toga.Image(src=buf.getvalue())


class SharlyChessServerToga(toga.App):
    """Main Toga GUI app for Sharly Chess server."""

    instance: SharlyChessServerToga | None = None

    def __init__(
        self, *, debug: bool = False, profile: bool = False, port: int | None = None
    ):
        SharlyChessServerToga.instance = self
        icon_file_name: str | None = None
        web_dir = BASE_DIR / 'src' / 'web'
        if sys.platform == 'win32':
            # Run on the .NET Framework 4.x built into Windows rather than
            # the .NET 10 Toga prefers when installed, so that every machine
            # uses the same runtime.
            os.environ.setdefault('TOGA_WINFORMS_USE_NETFX', '1')
            if DEVEL_ENV:
                icon_file_name = 'sharly-chess-dev.ico'
                # Launched with python.exe (from PyCharm for example),
                # Windows groups the window under Python in the taskbar
                # and shows its icon. An explicit AppUserModelID makes the
                # taskbar show the icon of the application window instead.
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                    'com.sharlychess.app'
                )
            else:
                icon_file_name = 'sharly-chess.ico'
        elif sys.platform == 'darwin':
            icon_file_name = 'sharly-chess.icns'
        elif sys.platform == 'linux':
            icon_file_name = 'sharly-chess.png'
            web_dir = Path(web.__file__).parent
        else:
            raise NotImplementedError(f'{sys.platform=}')

        # Resolve icon path dynamically to support both dev and installed environments
        self.images_dir = web_dir / 'static' / 'images'
        icon_path = self.images_dir / icon_file_name

        # Use FLATPAK_ID if available to match the sandbox ID
        app_id = FLATPAK_ID or 'com.sharlychess.app'

        super().__init__(
            formal_name='Sharly Chess',
            app_id=app_id,
            icon=icon_path,
            home_page='https://thp.sharly-chess.com',
            version=str(SHARLY_CHESS_VERSION),
        )
        self.debug = debug
        self.profile = profile
        self.port = port

        self.gui_loop = self.loop
        self.server_loop = asyncio.SelectorEventLoop()
        LocalHostName.add_listener(self._schedule_local_host_name_change)

        # reset the locale after having called toga.App.__init__(), needed by Togo 0.5.3+
        locale.setlocale(locale.LC_ALL, (None, None))

        self._logview_ready = False
        self._pending_js: list[str] = []
        self._background_tasks: set[asyncio.Task] = set()

        # State
        self.server_thread: threading.Thread | None = None
        self.serve_task: asyncio.Task | None = None
        self.server_running = False

        # Thread-safe communication
        self.message_queue: queue.Queue[tuple[str, str, str | None]] = queue.Queue()
        self.compact_size = (500, 100)
        self.expanded_size = (1200, 700)

        # Styles
        self.menu_button_style = Pack(
            font_size=10,
        )
        self.active_menu_button_style = Pack(
            font_weight='bold',
            font_size=10,
        )
        self.button_style = Pack()
        self.active_button_style = Pack(
            font_weight='bold',
        )

        # GUI elements (initialized in startup)
        self.main_box: toga.Box | None = None
        #: The width of the views that follow the width of the window.
        self.compact_view_width = self.base_compact_view_width

        # Menu buttons
        self.menu_home_btn: toga.Button | None = None
        self.menu_networks_btn: toga.Button | None = None
        self.menu_plugins_btn: toga.Button | None = None
        self.menu_logs_btn: toga.Button | None = None
        self.menu_settings_btn: toga.Button | None = None
        self.menu_about_btn: toga.Button | None = None
        self.active_view_name: str | None = None
        self.requested_window_size: tuple[int, int] | None = None
        #: Whether the window is being resized to the view being displayed,
        #: which Toga must not grow on its own meanwhile (see
        #: _on_window_content_refreshed()).
        self.is_window_resizing = False
        #: The buttons displayed as selected, and whether the window is the
        #: active one, which the colour of their text depends on.

        # Home view
        self.home_view: toga.Box | None = None
        self.server_state_container: toga.Box | None = None
        self.update_available_box: toga.Box | None = None
        self.home_main_label: toga.Label | None = None
        self.home_progress_bar: toga.ProgressBar | None = None

        # Networks view
        self.networks_view: toga.Box | None = None
        self.lan_ifaces: list[dict[str, str]] | None = None
        self.lan_host_name: str | None = None
        self.host_name_row: toga.Box | None = None
        self.host_name_input: toga.TextInput | None = None
        self.host_name_save_button: toga.Button | None = None
        self.host_name_cancel_button: toga.Button | None = None

        # Plugins view
        self.plugins_view: toga.Box | None = None
        self.plugins_web_view: toga.WebView | None = None

        # Logs view
        self.logs_view: toga.Box | None = None
        self.html_view: toga.WebView | None = None
        self.log_settings_btn: toga.Button | None = None
        self.log_settings_container: toga.Box | None = None
        self.log_settings: toga.Box | None = None
        self.log_level_select: toga.Selection | None = None
        self.log_color_switch: toga.Switch | None = None
        self.show_log_level_switch: toga.Switch | None = None
        self.show_log_time_switch: toga.Switch | None = None

        # Settings view
        self.settings_view: toga.Box | None = None
        self.launch_browser_switch: toga.Switch | None = None
        self.data_path_input: TextInput | None = None
        self.data_path_move_button: toga.Button | None = None
        self.snapshot_switch: toga.Switch | None = None
        self.snapshot_custom_dir_switch: toga.Switch | None = None
        self.snapshot_path_input: TextInput | None = None
        self.snapshot_path_change_button: toga.Button | None = None
        self.snapshot_switches_box: toga.Box | None = None
        self.snapshot_path_box: toga.Box | None = None
        self.snapshot_path_container: toga.Box | None = None
        #: Guards the custom folder switch against its own handler while it is
        #: being put back after a cancelled choice.
        self._updating_snapshot_switch = False
        self.locale_select: toga.Selection | None = None
        self.date_formatter_select: toga.Selection | None = None
        self.name_formatter_select: toga.Selection | None = None
        self.capitalise_last_name_switch: toga.Switch | None = None
        self.admin_theme_select: toga.Selection | None = None
        self.experimental_switch: toga.Switch | None = None
        self.remote_access_button: toga.Button | None = None
        # Raising or dropping a tunnel talks to two machines over the internet
        # and takes a moment, which has to be visible while it happens.
        self.remote_access_busy: str | None = None
        # What went wrong last time it was asked for. Shown rather than only
        # logged: the button going back to how it was is indistinguishable from
        # the press having done nothing.
        self.remote_access_error: str | None = None
        # Set when the refusal was another machine of this account holding the
        # lease, which is the one refusal the arbiter can do something about.
        self.remote_access_held_elsewhere: bool = False
        # What has already been said out loud, so that a redraw does not say it
        # again.
        self.remote_access_reported: str | None = None

        # About view
        self.about_view: toga.Box | None = None
        self.check_beta_switch: toga.Switch | None = None
        self.latest_version_label: toga.Label | None = None
        self.latest_version_btn: toga.Button | None = None

        # Setup content, displayed while the settings have not been set
        self.federation_field: toga.Widget | None = None
        self.setup_federation_label: toga.Label | None = None
        self.setup_message_label: toga.Label | None = None
        self.setup_start_button: toga.Button | None = None
        self.settings_labels: list[toga.Label] = []
        self.settings_fields: list[toga.Widget] = []
        self.version_search_ongoing = False

    @property
    def menu_buttons(self) -> list:
        return [
            self.menu_home_btn,
            self.menu_networks_btn,
            self.menu_plugins_btn,
            self.menu_logs_btn,
            self.menu_settings_btn,
            self.menu_about_btn,
        ]

    @property
    def menu_views(self) -> list:
        return [
            self.home_view,
            self.networks_view,
            self.plugins_view,
            self.logs_view,
            self.settings_view,
            self.about_view,
        ]

    #: Margin around the content of a view.
    view_margin = 10
    #: Space between two networks of the networks view.
    network_gap = 10
    #: Space between two buttons of the menu.
    menu_gap = 7
    #: Space between the label and the field of a row of the settings.
    settings_row_gap = 8
    #: Width of the QR code of a network.
    network_qrcode_width = 120
    #: Size of the logo displayed while the settings have not been set.
    setup_logo_width = 96
    #: The number of federations the list of the selection displays.
    federation_visible_items = 12
    #: The colour of the label of a field that must be set before starting.
    required_field_color = '#e53935'

    @property
    def base_compact_view_width(self) -> int:
        return self.compact_size[0] - self.view_margin * 2

    @property
    def settings_row_width(self) -> int:
        return self.compact_view_width - self.view_margin * 2

    @property
    def compact_view_style(self) -> Pack:
        return Pack(
            direction=COLUMN,
            margin=self.view_margin,
            align_items='center',
            width=self.compact_view_width,
        )

    # --- Toga lifecycle ---
    def startup(self) -> None:
        SharlyChessConfig().load_and_set_env()
        PdfRenderers.register(TogaPdfRenderer(self.loop))

        # The web views are built once and reused by every content: rebuilding
        # the one of the logs would lose the logs it holds.
        self.html_view = toga.WebView(
            style=Pack(flex=1), on_webview_load=self._on_logview_load
        )
        self.plugins_web_view = toga.WebView(style=Pack(flex=1, margin_top=10))
        show_window_through(self.plugins_web_view)

        # Window class used instead of MainWindow to avoid having a toolbar
        # See https://github.com/beeware/toga/issues/1870#issuecomment-2272534628
        self.main_window = toga.Window(  # type: ignore[assignment]
            title='Sharly Chess',
            size=self.compact_size,
        )
        assert isinstance(self.main_window, toga.Window)
        if sys.platform == 'darwin':
            self.main_window._impl.container.on_refresh = (
                self._on_window_content_refreshed
            )
        self._build_content()
        self.main_window.show()

    def _build_content(self) -> None:
        """Builds the content of the window. The texts of the widgets are
        translated when they are built, so the whole content is built again
        when the language changes (see _rebuild_content())."""
        self.settings_labels = []
        self.settings_fields = []
        self.compact_view_width = self.base_compact_view_width
        if SharlyChessConfig().force_edit:
            # Nothing is usable before the language and the federation are set,
            # not even the web server (see on_running()).
            self._build_setup_content()
            return
        # Menu buttons
        self.menu_home_btn = toga.Button(
            _('Home'),
            style=self.active_menu_button_style,
            on_press=self._show_home_view,
        )
        self.menu_networks_btn = toga.Button(
            _('Networks'),
            style=self.menu_button_style,
            enabled=False,
            on_press=self._show_networks_view,
        )
        self.menu_plugins_btn = toga.Button(
            _('Plugins'),
            style=self.menu_button_style,
            on_press=self._show_plugins_view,
            enabled=False,
        )
        self.menu_logs_btn = toga.Button(
            _('Logs'),
            style=self.menu_button_style,
            on_press=self._show_logs_view,
            enabled=False,
        )
        self.menu_settings_btn = toga.Button(
            _('Settings'),
            style=self.menu_button_style,
            on_press=self._show_settings_view,
            enabled=False,
        )
        self.menu_about_btn = toga.Button(
            _('About'),
            style=self.menu_button_style,
            on_press=self._show_about_view,
            enabled=False,
        )

        # Home View
        self.home_view = toga.Box(style=self.compact_view_style, gap=7)

        self.update_available_box = toga.Box(
            children=[
                toga.Label(_('Updates are available!'), font_weight='bold'),
                toga.Button(
                    _('Install'),
                    on_press=self._show_update_dialog,
                    font_weight='bold',
                ),
                toga.Button(
                    _('Changelog'),
                    on_press=self._open_changelog,
                    font_weight='bold',
                ),
            ],
            align_items='center',
            gap=2,
        )
        self.home_main_label = toga.Label(
            _('Application startup...'), text_align='center'
        )
        self.server_state_container = toga.Box(
            style=Pack(direction=COLUMN, align_items='center')
        )
        self.home_progress_bar = toga.ProgressBar()
        self.home_progress_bar.max = None
        self.server_state_container.add(self.home_progress_bar)
        help_label = toga.Label(_('Need help?'))
        doc_btn = toga.Button(_('Documentation'), on_press=self._open_documentation)
        discord_btn = toga.Button('Discord', on_press=self._open_discord)
        mail_btn = toga.Button(_('Mail'), on_press=self._open_mail)
        donate_btn = toga.Button(
            f'❤️ {_("Support the Sharly Chess project")}',
            on_press=self._open_donate,
        )
        self.home_view.add(
            self.home_main_label,
            self.server_state_container,
            toga.Divider(style=Pack(margin=(5, 0))),
            toga.Box(
                children=[help_label, doc_btn, discord_btn, mail_btn],
                gap=5,
                align_items='center',
            ),
            toga.Divider(style=Pack(margin=(5, 0))),
            toga.Box(
                children=[donate_btn],
                gap=5,
                align_items='center',
            ),
        )

        # Networks view
        # No fixed width: the row of networks is as wide as the networks need,
        # and the window follows (see _apply_requested_window_size()).
        self.networks_view = toga.Box(
            style=Pack(direction=COLUMN, margin=self.view_margin, align_items='center')
        )
        # The new view is empty: forget the networks shown in the previous one,
        # so that the next display fills it even if they have not changed.
        self.lan_ifaces = None
        self.lan_host_name = None

        # Plugins view: the plugins section of the web interface, which the
        # local machine reaches with the administration access level.
        assert self.plugins_web_view is not None
        self.plugins_view = toga.Box(
            style=Pack(direction=COLUMN, flex=1),
            children=[self.plugins_web_view],
        )

        # Log view: the WebView holds the logs and is kept across rebuilds.
        self.logs_view = toga.Box(style=Pack(direction=COLUMN, flex=1))
        log_buttons = toga.Box(style=Pack(direction=ROW, margin=(10, 0), gap=5))
        self.log_settings_btn = toga.Button(
            text=_('Log settings'),
            style=self.button_style,
            on_press=self._toggle_log_settings,
        )
        clear_logs_btn = toga.Button(text=_('Clear logs'), on_press=self._clear_log)
        log_files_btn = toga.Button(_('Access log files'), on_press=self._open_logs_dir)
        log_buttons.add(self.log_settings_btn, clear_logs_btn, log_files_btn)
        self.logs_view.add(log_buttons)
        config = SharlyChessConfig()
        log_level_options = [
            {'level': console_log_level, 'text': console_log_level_str}
            for console_log_level, console_log_level_str in config.console_log_levels.items()
        ]
        self.log_level_select = toga.Selection(
            items=log_level_options,
            accessor='text',
            on_change=self._on_level_change,
        )
        log_level = toga.Box(
            children=[
                toga.Label(_('Minimum level:')),
                self.log_level_select,
            ],
            margin_right=5,
            gap=2,
            align_items='center',
        )
        assert isinstance(self.log_level_select.items, ListSource)
        self.log_level_select.value = self.log_level_select.items.find(
            data={'level': config.console_log_level}
        )
        self.log_color_switch = toga.Switch(
            text=_('Level specific colours'),
            value=config.console_color,
            on_change=self._on_log_color_switch_change,
        )
        self.show_log_level_switch = toga.Switch(
            text=_('Show level'),
            value=config.console_show_level,
            on_change=self._on_show_log_level_switch_change,
        )
        self.show_log_time_switch = toga.Switch(
            text=_('Date and time'),
            value=config.console_show_date,
            on_change=self._on_show_date_switch_change,
        )
        self.log_settings = toga.Box(
            direction=ROW,
            margin_bottom=10,
            visibility='hidden',
            align_items='center',
            gap=20,
        )
        self.log_settings.add(
            log_level,
            self.log_color_switch,
            self.show_log_level_switch,
            self.show_log_time_switch,
        )
        self.log_settings_container = toga.Box()
        self.logs_view.add(self.log_settings_container)
        assert self.html_view is not None
        self.logs_view.add(self.html_view)

        # Settings view
        self.settings_view = toga.Box(style=self.compact_view_style, gap=7)
        self.launch_browser_switch = toga.Switch(
            text='',
            value=config.launch_browser,
            on_change=self._on_launch_browser_switch_change,
        )

        self.data_path_input = self._path_input(DATA_DIR.absolute())
        data_path_buttons = [
            toga.Button(_('Open'), on_press=self._open_data_path_explorer)
        ]
        if MANUAL_PATH_USED:
            self.data_path_input.enabled = False
        else:
            self.data_path_move_button = toga.Button(
                _('Move'), on_press=self._handle_data_path_selection
            )
            data_path_buttons.append(self.data_path_move_button)
            if DATA_DIR_MIGRATION and DATA_DIR_MIGRATION.can_be_requested():
                data_path_buttons.append(
                    toga.Button(
                        _('Move to the recommended folder'),
                        on_press=self._request_data_dir_move,
                    )
                )
        self.snapshot_switch = toga.Switch(
            text=_('Activate automatic backups'),
            value=config.snapshot_enabled,
            on_change=self._on_snapshot_switch_change,
        )
        self.snapshot_custom_dir_switch = toga.Switch(
            text=_('Use my own folder'),
            value=not config.snapshot_dir_is_default,
            on_change=self._on_snapshot_custom_dir_switch_change,
        )
        self.snapshot_path_input = self._path_input(config.snapshot_dir.absolute())
        self.snapshot_switches_box = toga.Box(
            direction=COLUMN,
            align_items='start',
            gap=7,
            children=[self.snapshot_switch, self.snapshot_custom_dir_switch],
        )
        self.snapshot_path_change_button = toga.Button(
            _('Change'), on_press=self._handle_snapshot_path_selection
        )
        self.snapshot_path_box = toga.Box(
            direction=COLUMN,
            align_items='center',
            gap=7,
            children=[
                self.snapshot_path_input,
                toga.Box(
                    direction=ROW,
                    gap=10,
                    children=[
                        toga.Button(
                            _('Open'), on_press=self._open_snapshot_path_explorer
                        ),
                        self.snapshot_path_change_button,
                    ],
                ),
            ],
        )
        self.snapshot_path_container = toga.Box(direction=COLUMN)
        title_style = Pack(font_weight='bold', font_size=10, text_align='center')
        general_children: list[toga.Widget] = [
            self._settings_row(_('Language:'), self._build_locale_select()),
            self._settings_row(
                _('{string}:').format(string=_('Federation')),
                self._build_federation_select(),
            ),
            self._settings_row(_('Date format:'), self._build_date_formatter_select()),
            self._settings_row(_('Name format:'), self._build_name_formatter_select()),
            self._capitalise_last_name_row(),
            self._settings_row(
                _('Administration theme:'), self._build_admin_theme_select()
            ),
            self._settings_row(
                _('{string}:').format(string=_('Browser on startup')),
                self.launch_browser_switch,
            ),
        ]
        if config.experimental_features:
            self.experimental_switch = toga.Switch(
                text='',
                value=config.experimental,
                on_change=self._on_experimental_switch_change,
            )
            general_children.append(
                self._settings_row(
                    _('{string}:').format(string=_('Experimental features')),
                    self.experimental_switch,
                )
            )
        self.settings_view.add(
            toga.Label(_('General'), style=title_style),
            *general_children,
            toga.Divider(margin=(5, 0)),
            toga.Label(_('Data folder'), style=title_style),
            self.data_path_input,
            toga.Box(
                direction=ROW,
                children=data_path_buttons,
                gap=10,
            ),
            toga.Divider(margin=(5, 0)),
            toga.Label(_('Backups'), style=title_style),
            self.snapshot_switches_box,
            self.snapshot_path_container,
        )

        # About view
        self.about_view = toga.Box(style=self.compact_view_style, gap=7)
        current_version_message = _('Sharly Chess {version}').format(
            version=SHARLY_CHESS_VERSION
        )
        self.check_beta_switch = toga.Switch(
            text=_('Include beta versions in updates'),
            value=config.check_beta_versions,
            on_change=self._on_check_beta_switch_change,
        )
        self.latest_version_label = toga.Label(
            '', text_align='center'
        )  # initialized later
        self.latest_version_btn = toga.Button(
            _('Search for updates'), on_press=self._search_for_updates
        )
        changelog_button = toga.Button(_('Changelog'), on_press=self._open_changelog)
        self.about_view.add(
            toga.Label(_('Current version'), style=title_style),
            toga.Label(current_version_message, text_align='center'),
            toga.Divider(margin=(5, 0)),
            toga.Label(_('Updates'), style=title_style),
            self.latest_version_label,
            toga.Box(
                children=[self.latest_version_btn, changelog_button],
                gap=10,
            ),
            toga.Box(children=[self.check_beta_switch]),
        )

        # Layout container
        self.main_box = toga.Box(style=Pack(direction=COLUMN, margin=(5, 10, 10, 10)))
        btn_row = toga.Box(style=Pack(direction=ROW, gap=self.menu_gap))
        for button in self.menu_buttons:
            btn_row.add(button)
        self.main_box.add(btn_row)
        self.main_box.add(self.home_view)
        self._fit_view_to_window(self.home_view)

        assert isinstance(self.main_window, toga.Window)
        self.main_window.content = self.main_box

    def _path_input(self, path: Path) -> toga.TextInput:
        path_input = toga.TextInput(
            value=str(path),
            readonly=True,
            width=self.compact_view_width,
        )
        if sys.platform == 'darwin':
            # toga maps TextInput to an NSTextField that wraps a long value
            # onto a second line instead of clipping it, and readonly leaves
            # it unselectable so there's no cursor to scroll with. Force the
            # cell into single-line + scrollable mode and make the field
            # selectable (but not editable), so a long path stays on one line
            # and can be clicked into and scrolled, matching the Windows field.
            native = path_input._impl.native
            cell = native.cell
            cell.usesSingleLineMode = True
            cell.scrollable = True
            cell.wraps = False
            native.selectable = True
        return path_input

    def _settings_row(self, label: str, widget: toga.Widget) -> toga.Box:
        """A row of the settings: the fields fill the width left by the labels,
        which are all as wide as the widest of them (see
        _align_settings_labels()), so that the fields are aligned with each
        other instead of every row being centred on its own width. A switch
        keeps its own width: all of its width reacts to a click."""
        if not isinstance(widget, toga.Switch):
            widget.style.flex = 1
            self.settings_fields.append(widget)
        elif sys.platform == 'linux':
            # GTK keeps the gap between a switch and its text when it has none,
            # which would shift the switch away from the fields.
            widget._impl.native_label.set_no_show_all(True)
        label_widget = toga.Label(label, text_align='right')
        self.settings_labels.append(label_widget)
        return toga.Box(
            direction=ROW,
            align_items='center',
            gap=self.settings_row_gap,
            width=self.settings_row_width,
            children=[label_widget, widget],
        )

    def _capitalise_last_name_row(self) -> toga.Box:
        return self._settings_row(
            _('{string}:').format(string=_('Capitalise last names')),
            self._build_capitalise_last_name_switch(),
        )

    @contextmanager
    def _single_layout(self) -> Iterator[None]:
        """Lays the window out once, when the block is done. Toga lays the whole
        window out again on every change of a style, and moves all of its
        widgets every time, so that the view being built is seen being laid out
        step by step."""
        assert isinstance(self.main_window, toga.Window)
        content = self.main_window.content
        if content is None or 'refresh' in vars(content):
            yield
            return
        # The widgets of the window hand their layouts to its content.
        content.refresh = lambda: None  # type: ignore[method-assign]
        try:
            yield
        finally:
            del content.refresh
            content.refresh()

    def _center_snapshot_switches(self) -> None:
        """Centres the backup switches as one block.

        A switch asks for at least the width of its text and then takes all the
        width it is given, so it fills its box and no alignment can centre it.
        The block is given the width of the widest of the two instead."""
        assert isinstance(self.main_window, toga.Window)
        if self.snapshot_switches_box is None or self.main_window.content is None:
            return
        widths = []
        for switch in (self.snapshot_switch, self.snapshot_custom_dir_switch):
            assert switch is not None
            switch._impl.rehint()
            intrinsic = switch.intrinsic.width
            widths.append(getattr(intrinsic, 'value', intrinsic) or 0)
        if width := max(widths):
            self.snapshot_switches_box.style.width = width

    def _align_settings_labels(self) -> None:
        """Gives every label of the settings the width of the widest one. The
        width of a text depends on the language it is written in and on the
        font of the platform, so it is measured instead of being set. What is
        measured is the width the label asks for: the width it is displayed
        with is the width of the row on the platforms that give a label the
        space its row has left."""
        assert isinstance(self.main_window, toga.Window)
        if not self.settings_labels or self.main_window.content is None:
            return
        widths = []
        for label in self.settings_labels:
            label._impl.rehint()
            asked_width = label.intrinsic.width
            widths.append(getattr(asked_width, 'value', asked_width) or 0)
        width = max(widths)
        if not width:
            return
        with self._single_layout():
            for label in self.settings_labels:
                label.style.width = width
            # A selection asks for the width of its longest item, which would
            # make it wider than the others and than the row.
            field_width = self.settings_row_width - width - self.settings_row_gap
            for field in self.settings_fields:
                field.style.width = field_width
            for label in self.settings_labels:
                label.parent.style.width = self.settings_row_width
            for path_input in (self.data_path_input, self.snapshot_path_input):
                if path_input is not None:
                    path_input.style.width = self.compact_view_width

    @staticmethod
    def _select(
        items: list[dict[str, str]],
        selected: str | None,
        accessor_key: str,
        on_change: Callable,
    ) -> toga.Selection:
        """A selection whose handler is only set once its value is: setting the
        value of a selection triggers its handler, which would write the value
        that is being displayed back to the configuration."""
        select = toga.Selection(items=items, accessor='text')
        allow_truncated_value(select)
        if selected is not None:
            assert isinstance(select.items, ListSource)
            if item := select.items.find(data={accessor_key: selected}):
                select.value = item
        select.on_change = on_change
        return select

    def _build_locale_select(self) -> toga.Selection:
        self.locale_select = self._select(
            [
                {'locale': locale, 'text': locale_localized_name(locale)}
                for locale in locales
            ],
            SharlyChessConfig().locale,
            'locale',
            self._on_locale_change,
        )
        return self.locale_select

    def _build_federation_select(self, none_text: str | None = None) -> toga.Selection:
        config = SharlyChessConfig()
        items = [
            {'federation': federation, 'text': f'{federation} - {name}'}
            for federation, name in config.federations.items()
        ]
        if none_text:
            items.insert(0, {'federation': '', 'text': none_text})
        select = self._select(
            items,
            config.stored_config.federation or ('' if none_text else None),
            'federation',
            self._on_federation_change,
        )
        # There are more than two hundred federations: the list of the
        # selection would be as tall as the screen.
        limit_popup_height(select, self.federation_visible_items)
        self.federation_field = select
        return select

    def _build_date_formatter_select(self) -> toga.Selection:
        from utils.date_time import DateFormatterManager

        self.date_formatter_select = self._select(
            [
                {'date_formatter': formatter_id, 'text': name}
                for formatter_id, name in DateFormatterManager().options().items()
            ],
            SharlyChessConfig().date_formatter.id,
            'date_formatter',
            self._on_date_formatter_change,
        )
        return self.date_formatter_select

    def _build_name_formatter_select(self) -> toga.Selection:
        from utils.name_formatter import NameFormatterManager

        self.name_formatter_select = self._select(
            [
                {'name_formatter': formatter_id, 'text': name}
                for formatter_id, name in NameFormatterManager().options().items()
            ],
            SharlyChessConfig().name_formatter.id,
            'name_formatter',
            self._on_name_formatter_change,
        )
        return self.name_formatter_select

    def _build_admin_theme_select(self) -> toga.Selection:
        self.admin_theme_select = self._select(
            [
                {'admin_theme': 'auto', 'text': _('Automatic')},
                {'admin_theme': 'dark', 'text': _('Dark')},
                {'admin_theme': 'light', 'text': _('Light')},
            ],
            SharlyChessConfig().stored_config.admin_theme,
            'admin_theme',
            self._on_admin_theme_change,
        )
        return self.admin_theme_select

    def _build_capitalise_last_name_switch(self) -> toga.Switch:
        self.capitalise_last_name_switch = toga.Switch(
            text='',
            value=SharlyChessConfig().stored_config.capitalise_last_name,
            on_change=self._on_capitalise_last_name_switch_change,
        )
        return self.capitalise_last_name_switch

    def _build_setup_content(self) -> None:
        """The content displayed while the settings of the application have not
        been set: the application can not be used before they are."""
        self.main_box = toga.Box(
            style=Pack(direction=COLUMN, margin=(15, 10, 10, 10), align_items='center'),
            gap=10,
        )
        self.setup_start_button = toga.Button(
            _('Start Sharly Chess'),
            on_press=self._on_setup_done,
            font_weight='bold',
        )
        self.setup_message_label = toga.Label('', text_align='center')
        federation_row = self._settings_row(
            _('{string}:').format(string=_('Federation')),
            self._build_federation_select(none_text=_('Please choose a federation')),
        )
        self.setup_federation_label = federation_row.children[0]
        self._update_setup_federation_state()
        self.main_box.add(
            toga.ImageView(
                image=toga.Image(self.images_dir / 'sharly-chess.png'),
                style=Pack(width=self.setup_logo_width, height=self.setup_logo_width),
            ),
            toga.Label(
                _('Welcome to Sharly Chess!'), font_weight='bold', text_align='center'
            ),
            self.setup_message_label,
            self._settings_row(_('Language:'), self._build_locale_select()),
            federation_row,
            self._settings_row(_('Date format:'), self._build_date_formatter_select()),
            self._settings_row(_('Name format:'), self._build_name_formatter_select()),
            self._capitalise_last_name_row(),
            self.setup_start_button,
        )
        assert isinstance(self.main_window, toga.Window)
        self.main_window.content = self.main_box
        self._align_settings_labels()
        self._request_window_size(self.compact_size)

    def _update_setup_federation_state(self) -> None:
        """Shows on the setup screen whether the federation, without which the
        application can not start, is still to be chosen."""
        if self.setup_start_button is None:
            return
        assert self.setup_federation_label is not None
        assert self.setup_message_label is not None
        is_federation_set = bool(SharlyChessConfig().stored_config.federation)
        self.setup_start_button.enabled = is_federation_set
        if is_federation_set:
            del self.setup_federation_label.style.color
        else:
            self.setup_federation_label.style.color = self.required_field_color
        self.setup_message_label.text = (
            _('Confirm your settings to start.')
            if is_federation_set
            else _('Choose your federation to start.')
        )

    def _rebuild_content(self) -> None:
        """Builds the content again, so that it is displayed in the language
        that has just been chosen."""
        active_view_name = self.active_view_name
        self.active_view_name = None
        self._build_content()
        if SharlyChessConfig().force_edit:
            return
        if self.server_running:
            self.on_server_ready()
        self._update_latest_version_components()
        self.active_view_name = 'home'
        if active_view_name and active_view_name != 'home':
            # Displaying the view sizes the window to it.
            getattr(self, f'_show_{active_view_name}_view')(None)
        else:
            self._request_window_size(self.compact_size)

    def _on_locale_change(self, widget: toga.Selection, **kwargs: Any) -> None:
        # A row of a Toga ListSource, whose columns are named at runtime.
        locale = getattr(widget.value, 'locale')  # noqa: B009
        if locale == SharlyChessConfig().locale:
            return
        self._update_config('locale', locale)
        # The content is built again once the handler is over: it replaces the
        # selection this handler was called from.
        self.gui_loop.call_soon_threadsafe(self._rebuild_content)

    def _on_federation_change(self, widget: toga.Selection, **kwargs: Any) -> None:
        federation = getattr(widget.value, 'federation') or None  # noqa: B009
        self._update_config('federation', federation)
        self._update_setup_federation_state()

    def _on_date_formatter_change(self, widget: toga.Selection, **kwargs: Any) -> None:
        self._update_config('date_formatter', getattr(widget.value, 'date_formatter'))  # noqa: B009

    def _on_name_formatter_change(self, widget: toga.Selection, **kwargs: Any) -> None:
        self._update_config('name_formatter', getattr(widget.value, 'name_formatter'))  # noqa: B009

    def _on_admin_theme_change(self, widget: toga.Selection, **kwargs: Any) -> None:
        theme = getattr(widget.value, 'admin_theme')  # noqa: B009
        self._update_config('admin_theme', theme)
        if self.server_running:
            self.server_loop.call_soon_threadsafe(
                publish_ws_event, 'admin-theme-updated', {'theme': theme}
            )

    def _on_capitalise_last_name_switch_change(
        self, widget: toga.Switch, **kwargs: Any
    ) -> None:
        self._update_config('capitalise_last_name', widget.value)

    def _on_experimental_switch_change(
        self, widget: toga.Switch, **kwargs: Any
    ) -> None:
        self._update_config('experimental', widget.value)

    def _on_remote_access_account_change(self) -> None:
        """Redraw the networks, from whichever thread noticed the change.

        An account can change before there is a window to show it in, during
        setup or while starting, and there is nothing to say then.
        """
        self._report_remote_access_stopped()
        if self.networks_view is None:
            return
        self.gui_loop.call_soon_threadsafe(
            lambda: self._refresh_networks_view(None, hard_refresh=True)
        )

    def _report_remote_access_stopped(self) -> None:
        """Say, out loud, that the server stopped being reachable unasked.

        A tab the arbiter is not looking at is no way to tell them: the whole
        point of this is to be usable while they work in the browser, and the
        first they would otherwise hear of it is somebody telephoning to say
        the address is dead. Shown once per reason, and never for a stop they
        asked for — the button changing under their hand says that already.
        """
        reason = remote_access_stopped_because()
        if reason is None:
            self.remote_access_reported = None
            return
        if reason == self.remote_access_reported:
            return
        self.remote_access_reported = reason
        self.gui_loop.call_soon_threadsafe(
            lambda: self.gui_loop.create_task(self._show_remote_access_stopped(reason))
        )

    async def _show_remote_access_stopped(self, reason: str) -> None:
        assert isinstance(self.main_window, toga.Window)
        await self.main_window.dialog(
            toga.ErrorDialog(
                self._dialog_title(_('Access over the internet has stopped')),
                _(
                    '{reason}\n\nThe screens are still served on the local network.'
                ).format(reason=reason),
            )
        )

    def _on_remote_access_press(self, widget: toga.Button, **kwargs: Any) -> None:
        """Signing in happens in the browser, because the account lives on the
        site and the answer comes back to this server's own address."""
        if not is_signed_in():
            webbrowser.open(f'{SharlyChessConfig().local_url}/remote-access/sign-in')
            return

        # Signing out gives the tunnel up first, which talks to the relay and
        # to the site, so it waits where it can be seen waiting.
        def work() -> None:
            stop_remote_access()
            sign_out()

        self._work_at_remote_access(_('Signing out…'), work)

    def _on_setup_done(self, widget: Any) -> None:
        """The settings have been set: the application is usable and the web
        server is started."""
        if not SharlyChessConfig().stored_config.federation:
            return
        self._update_config('force_edit', False)
        self.setup_start_button = None
        self.setup_federation_label = None
        self.setup_message_label = None
        self.active_view_name = None
        self._build_content()
        self.active_view_name = 'home'
        # The content that replaces the setup one is not as tall.
        self._request_window_size(self.compact_size)
        self._start()

    def _set_button_active(
        self, button: toga.Button, style: Pack, active: bool
    ) -> None:
        """Displays *button* as the one that is selected, or not."""
        button.style = style

    def _show_view(self, name: str, is_compact_window: bool = True) -> None:
        if self.active_view_name == name:
            return
        with self._single_layout():
            self._display_view(name, is_compact_window)

    def _display_view(self, name: str, is_compact_window: bool) -> None:
        assert self.main_box is not None
        self.is_window_resizing = True
        for menu_view in self.menu_views:
            if menu_view in self.main_box.children:
                self.main_box.remove(menu_view)
        view: toga.Box = getattr(self, f'{name}_view')
        self.main_box.add(view)
        for btn in self.menu_buttons:
            self._set_button_active(btn, self.menu_button_style, active=False)
        view_btn: toga.Button = getattr(self, f'menu_{name}_btn')
        self._set_button_active(view_btn, self.active_menu_button_style, active=True)
        self.active_view_name = name
        if is_compact_window and view is not self.networks_view:
            self._fit_view_to_window(view)
        self._request_window_size(
            self.compact_size if is_compact_window else self.expanded_size
        )

    def _fit_view_to_window(self, view: toga.Box) -> None:
        """Gives *view* the width of the window, which the menu makes wider than
        the compact size on the platforms whose buttons are large. The buttons
        are measured here, as they are not laid out before the window is."""
        menu_width = self.menu_gap * (len(self.menu_buttons) - 1)
        for button in self.menu_buttons:
            button._impl.rehint()
            asked_width = button.intrinsic.width
            menu_width += getattr(asked_width, 'value', asked_width) or 0
        self.compact_view_width = max(
            self.base_compact_view_width, menu_width - self.view_margin * 2
        )
        view.style.width = self.compact_view_width

    def _show_home_view(self, widget: Any) -> None:
        self._show_view('home')

    def _show_logs_view(self, widget: Any) -> None:
        self._show_view('logs', is_compact_window=False)
        assert self.html_view is not None
        self.html_view.refresh()

    def _show_plugins_view(self, widget: Any) -> None:
        self._show_view('plugins', is_compact_window=False)
        # Loading a page while the window is being resized leaves the interface
        # unresponsive: the load is queued behind the resize, which does not
        # return before its animation is over.
        self.gui_loop.call_soon_threadsafe(self._load_plugins_page)

    def _load_plugins_page(self) -> None:
        assert self.plugins_web_view is not None
        # Reloaded on every display so that the page shows the plugins as they
        # are, whatever happened since the last time it was displayed.
        self.plugins_web_view.url = (
            f'{SharlyChessConfig().local_url}/plugins?embedded=1'
        )

    def _request_window_size(self, size: tuple[int, int]) -> None:
        """Requests a resize of the window, applied once the view being displayed
        has been built. Resizes are animated, and changing the content of a view
        interrupts the animation and leaves the window half resized: the size is
        applied on the next iteration of the event loop, when the handler that
        displays the view is done, and only the last requested size is used."""
        schedule = self.requested_window_size is None
        self.requested_window_size = size
        self.is_window_resizing = True
        if schedule:
            self.gui_loop.call_soon_threadsafe(self._apply_requested_window_size)

    def _apply_requested_window_size(self) -> None:
        assert isinstance(self.main_window, toga.Window)
        assert self.main_box is not None
        assert self.requested_window_size is not None
        size = self.requested_window_size
        self.requested_window_size = None
        if self.main_window.content is not None:
            # The minimum size of the view is only known once its content has
            # been laid out.
            self.main_window.content.refresh()
        # A window asked to be smaller than its content is resized back by Toga,
        # which interrupts the resize and leaves it at an intermediate size, so
        # never ask for less than what the view needs. This is also what widens
        # the window on the networks view when the networks do not fit in the
        # compact width.
        layout = self.main_box.layout
        width = max(size[0], layout.min_width)
        height = max(size[1], layout.min_height)
        if not self._set_window_size_keeping_top(width, height):
            self.is_window_resizing = False
            position = self.main_window.position
            self.main_window.size = (width, height)
            self.main_window.position = position

    def _set_window_size_keeping_top(self, width: int, height: int) -> bool:
        """Resizes the window to a content of *width* × *height*, keeping its
        top left corner in place, and returns whether it could be done. Windows
        are anchored on their bottom left corner on macOS, which makes the
        window jump every time a view of a different height is displayed.

        The resize is not animated: the window is laid out again on every step
        of the animation, and the steps of a window as tall as the settings are
        too far apart for the animation to be smooth."""
        if sys.platform != 'darwin':
            return False
        assert isinstance(self.main_window, toga.Window)
        try:
            from rubicon.objc import CGPoint, CGRect, CGSize

            impl = self.main_window._impl
            native = impl.native
            # The frame of the window includes its title bar.
            size = native.frameRectForContentRect(
                CGRect(CGPoint(0, 0), CGSize(width, height))
            ).size
            frame = native.frame
            top = frame.origin.y + frame.size.height
            native.setFrame(
                CGRect(CGPoint(frame.origin.x, top - size.height), size),
                display=True,
                animate=False,
            )
        except Exception:
            logger.debug('Could not resize the window.', exc_info=True)
            return False
        self.is_window_resizing = False
        impl.content_refreshed(impl.container)
        return True

    def _on_window_content_refreshed(self, container: Any) -> None:
        """Called by Toga every time the content of the window is laid out.
        Toga grows the window to the minimum size of its content with an
        animation that every new layout restarts, so that the window would
        stutter to the size of the view being displayed, and then bounce
        between that size and the one given by _set_window_size_keeping_top().
        While a view is being displayed, the window is only allowed to shrink,
        and _set_window_size_keeping_top() resizes it once to the size of the
        view."""
        assert isinstance(self.main_window, toga.Window)
        impl = self.main_window._impl
        if not self.is_window_resizing or self.main_window.content is None:
            impl.content_refreshed(container)
            return
        # Changing a constraint of the window lays it out again, which would
        # slow down every step of the animation: they are only ever lowered.
        layout = self.main_window.content.layout
        if layout.min_width < container.min_width:
            container.min_width = layout.min_width
        if layout.min_height < container.min_height:
            container.min_height = layout.min_height

    def _show_networks_view(self, widget: Any) -> None:
        self._show_view('networks')
        # Drawn afresh on every visit: a sign-in lapses on its own, and a tab
        # still reporting what was true when it was last looked at would be
        # wrong exactly when someone came to check.
        self._refresh_networks_view(hard_refresh=True)

    def _show_host_name(self, url: str) -> None:
        assert self.host_name_row is not None
        self.host_name_row.clear()
        link_button = self.make_link_button(url)
        link_button.style.update(font_weight='bold')
        self.host_name_row.add(
            toga.Box(
                style=Pack(direction=ROW, align_items='center', gap=5),
                children=[
                    link_button,
                    toga.Button(
                        _('Change'),
                        on_press=self._edit_host_name,
                        style=Pack(margin_top=5),
                    ),
                ],
            )
        )

    def _edit_host_name(self, widget: Any = None, **kwargs: Any) -> None:
        assert self.host_name_row is not None
        self.host_name_row.clear()
        self.host_name_input = toga.TextInput(
            value=LocalHostName.base_name,
            on_confirm=self._confirm_host_name,
            style=Pack(width=self.network_qrcode_width),
        )
        self.host_name_save_button = toga.Button(
            _('Save'), on_press=self._save_host_name, style=Pack(font_weight='bold')
        )
        self.host_name_cancel_button = toga.Button(
            _('Cancel'), on_press=self._refresh_networks_view
        )
        self.host_name_row.add(
            toga.Box(
                style=Pack(direction=ROW, align_items='center', gap=5, margin_top=5),
                children=[self.host_name_input, toga.Label('.local')],
            )
        )
        self.host_name_row.add(
            toga.Box(
                style=Pack(direction=ROW, align_items='center', gap=5),
                children=[self.host_name_save_button, self.host_name_cancel_button],
            )
        )
        self.host_name_input.focus()

    def _set_host_name_checking(self, checking: bool) -> None:
        assert self.host_name_input is not None
        assert self.host_name_save_button is not None
        assert self.host_name_cancel_button is not None
        self.host_name_input.enabled = not checking
        self.host_name_save_button.enabled = not checking
        self.host_name_cancel_button.enabled = not checking
        self.host_name_save_button.text = _('Checking…') if checking else _('Save')

    def _confirm_host_name(self, widget: toga.TextInput, **kwargs: Any) -> None:
        self._spawn_task(self._save_host_name(widget))

    async def _save_host_name(self, widget: Any = None, **kwargs: Any) -> None:
        assert self.host_name_input is not None
        base_name = normalize_host_name(self.host_name_input.value)
        if base_name is None:
            assert isinstance(self.main_window, toga.Window)
            await self.main_window.dialog(
                toga.ErrorDialog(
                    self._dialog_title(_('Invalid name')),
                    _(
                        'The name can only contain letters, digits and hyphens, '
                        'and can not start or end with a hyphen.'
                    ),
                )
            )
            self.host_name_input.focus()
            return
        self._set_host_name_checking(True)
        is_free = await asyncio.to_thread(LocalHostName.is_free, base_name)
        self._set_host_name_checking(False)
        if not is_free:
            assert isinstance(self.main_window, toga.Window)
            await self.main_window.dialog(
                toga.ErrorDialog(
                    self._dialog_title(_('Name already used')),
                    _(
                        '{name} is already used by another device on the network, '
                        'choose another name.'
                    ).format(name=f'{base_name}.local'),
                )
            )
            self.host_name_input.focus()
            return
        stored_name = None if base_name == DEFAULT_HOST_NAME else base_name
        self._update_config('local_host_name', stored_name)
        LocalHostName.rename(stored_name)
        self._refresh_networks_view()

    def _schedule_local_host_name_change(self) -> None:
        self.gui_loop.call_soon_threadsafe(self._on_local_host_name_change)

    def _on_local_host_name_change(self) -> None:
        if self.active_view_name == 'networks':
            self._refresh_networks_view(hard_refresh=False)

    def _show_settings_view(self, widget: Any) -> None:
        with self._single_layout():
            self._show_view('settings')
            # The labels can only be measured once the view they are in is in
            # the window.
            self._align_settings_labels()
            self._center_snapshot_switches()
            self._update_snapshot_path_widgets()

    def _show_about_view(self, widget: Any) -> None:
        self._show_view('about')
        self._update_latest_version_components()

    def _toggle_log_settings(self, widget: Any) -> None:
        assert self.log_settings_container is not None
        assert self.log_settings is not None
        assert self.log_settings_btn is not None
        if self.log_settings in self.log_settings_container.children:
            self.log_settings_container.remove(self.log_settings)
            self._set_button_active(
                self.log_settings_btn, self.button_style, active=False
            )
        else:
            self.log_settings_container.add(self.log_settings)
            self._set_button_active(
                self.log_settings_btn, self.active_button_style, active=True
            )

    def _open_data_path_explorer(self, widget: Any) -> None:
        self._open_dir_in_explorer(DATA_DIR)

    async def _handle_data_path_selection(self, widget: Any) -> None:
        folder_dialog = toga.SelectFolderDialog('', initial_directory=DATA_DIR)
        assert isinstance(self.main_window, toga.Window)
        new_data_dir: Path | None = await self.main_window.dialog(folder_dialog)
        if new_data_dir is None or new_data_dir == DATA_DIR:
            return

        error: str | None = None
        # The Toga event loop, not the web server's: a directory listing here
        # blocks the interface for as long as it takes, and nothing else.
        if any(new_data_dir.iterdir()):  # noqa: ASYNC240
            # Directory is not empty
            error = _('This folder is not empty.')
        if not os.access(new_data_dir, os.W_OK):
            # directory is not writable
            error = _('You do not have write permission on this folder.')
        if DATA_DIR in new_data_dir.parents:
            error = _("The new folder can't be a sub folder of the current folder.")
        if overlap(new_data_dir, SharlyChessConfig().snapshot_dir):
            error = _(
                'The data folder and the backups folder can not be one inside '
                'the other.'
            )
        if error:
            error_dialog = toga.ErrorDialog(_('Invalid folder'), error)
            await self.main_window.dialog(error_dialog)
            return
        message = _('Confirm the new data folder [{folder}]?').format(
            folder=new_data_dir
        )
        if service := sync_service(new_data_dir):
            message += '\n\n' + _(
                'This folder is synchronised by {service}, which can block the '
                'events while Sharly Chess writes to them.'
            ).format(service=service)
        message += '\n' + _('Sharly Chess will restart to complete the move.')
        confirm_dialog = toga.ConfirmDialog(_('Data folder'), message)
        if not await self.main_window.dialog(confirm_dialog):
            return
        ProgramVar.write_variables(
            {
                ProgramVar.DATA_DIR: str(new_data_dir),
                ProgramVar.PREVIOUS_DATA_DIR: str(DATA_DIR),
            }
        )
        if sys.platform == 'win32':
            await self._ask_windows_defender_exception(
                new_data_dir, SharlyChessConfig().snapshot_dir
            )
        await self._restart_to_complete_move()

    async def _restart_to_complete_move(self) -> None:
        """Leaves the user the one thing left to do. The move itself belongs to
        the next start, the one running holding the data open, and working on
        data that is about to leave its folder has nothing to offer: the
        application restarts rather than hand the window back."""
        assert isinstance(self.main_window, toga.Window)
        await self.main_window.dialog(
            toga.InfoDialog(
                self._dialog_title(_('Data folder')),
                _('Sharly Chess will restart to complete the move.'),
            )
        )
        self._restart_now()

    def _restart_now(self) -> None:
        """Starts Sharly Chess again, the new instance completing the move."""
        loop = self.server_loop
        if loop is None or loop.is_closed():
            # The server never started, so there is nothing to stop first.
            relaunch()
            return
        self.quit_app(post_exit_task=relaunch)

    async def _request_data_dir_move(self, widget: Any) -> None:
        assert isinstance(self.main_window, toga.Window)
        assert DATA_DIR_MIGRATION is not None
        confirm_dialog = toga.ConfirmDialog(
            _('Data folder'),
            _('Move the data to [{folder}]?').format(
                folder=DATA_DIR_MIGRATION.target_dir
            )
            + '\n'
            + _('The current folder will be deleted once the copy has been checked.')
            + '\n'
            + _('Sharly Chess will restart to complete the move.'),
        )
        if not await self.main_window.dialog(confirm_dialog):
            return
        DataDirMigration.request()
        await self._restart_to_complete_move()

    async def _show_data_dir_move_dialogs(self) -> None:
        """Tells the user their data has moved, or asks them whether to move
        a folder they chose that a cloud service synchronises."""
        migration = DATA_DIR_MIGRATION
        if migration is None:
            return
        assert isinstance(self.main_window, toga.Window)
        title = self._dialog_title(_('Data folder'))
        if migration.state() == DataDirMoveState.MOVED:
            message = _(
                'Your data has been moved to [{folder}], a folder that cloud '
                'services such as OneDrive do not synchronise.'
            ).format(folder=DATA_DIR)
            await self.main_window.dialog(toga.InfoDialog(title, message))
            DataDirMigration.notice_shown()
        elif migration.should_ask():
            service = sync_service(DATA_DIR)
            message = _(
                'Your data folder [{folder}] is synchronised by {service}, which '
                'can block the events while Sharly Chess writes to them.'
            ).format(folder=DATA_DIR, service=service)
            message += '\n\n' + _(
                'Do you want to move the data to [{folder}]? The current folder is '
                'deleted once the copy has been checked, and {service} removes the '
                'copy it keeps in turn.'
            ).format(folder=migration.target_dir, service=service)
            if await self.main_window.dialog(toga.QuestionDialog(title, message)):
                DataDirMigration.request()
                await self._restart_to_complete_move()
            else:
                DataDirMigration.decline()

    @staticmethod
    def _folders_to_exclude(*directories: Path) -> list[Path]:
        """The folders worth naming to Defender, without those another already
        covers: an exclusion follows the content of its folder, so a sub folder
        of one already excluded adds nothing."""
        unique: list[Path] = []
        for directory in directories:
            if directory not in unique:
                unique.append(directory)
        return [
            directory
            for directory in unique
            if not any(other in directory.parents for other in unique)
        ]

    async def _ask_windows_defender_exception(self, *directories: Path) -> None:
        """Offers to keep Defender out of the folders Sharly Chess writes to.

        The data folder and the backups folder are each the user's to place, so
        neither is inside the other and both are named: scanning a backup as it
        is written costs the same as scanning an event.
        """
        folders = self._folders_to_exclude(*directories)
        if not folders:
            return
        assert isinstance(self.main_window, toga.Window)
        await asyncio.sleep(0.1)
        process = Utils.run_process(
            [
                'powershell',
                '-Command',
                'Get-MpComputerStatus | Select-Object -ExpandProperty AMServiceEnabled',
            ],
            capture_output=True,
            text=True,
        )
        if 'True' not in process.stdout:
            return
        message = ngettext(
            'Do you want to add this folder to the Microsoft Defender exception list?',
            'Do you want to add these folders to the Microsoft Defender '
            'exception list?',
            len(folders),
        )
        message += '\n' + '\n'.join(str(folder) for folder in folders)
        message += '\n' + _(
            'This will improve performances. You must have administrator rights.'
        )
        question_dialog = toga.QuestionDialog(
            self._dialog_title('Microsoft Defender'), message
        )
        if not await self.main_window.dialog(question_dialog):
            return

        # Go through sharly-chess.exe instead of directly cmd.exe
        # For the name requesting the elevation to be "Sharly Chess"
        # instead of "Command Line Interface"
        params: list[str] = []
        for folder in folders:
            params += ['--win-defender-exception-path', f'"{folder}"']
        if DEVEL_ENV:
            params.insert(0, f'"{sys.argv[0]}"')
        if sys.platform != 'win32':
            return
        result = ctypes.windll.shell32.ShellExecuteW(
            None, 'runas', sys.executable, ' '.join(params), None, 0
        )
        if result > 32:
            info_dialog = toga.InfoDialog(
                self._dialog_title('Microsoft Defender'),
                ngettext(
                    'The folder has been successfully added '
                    'to the Microsoft Defender exception list.',
                    'The folders have been successfully added '
                    'to the Microsoft Defender exception list.',
                    len(folders),
                ),
            )
            await self.main_window.dialog(info_dialog)
        else:
            error_dialog = toga.ErrorDialog(
                self._dialog_title(_('Error')),
                ngettext(
                    'The folder could not be added to '
                    'the Microsoft Defender exception list.',
                    'The folders could not be added to '
                    'the Microsoft Defender exception list.',
                    len(folders),
                ),
            )
            await self.main_window.dialog(error_dialog)

    @staticmethod
    def _last_search_message(last_search_at: datetime) -> str:
        search_delta = datetime.now() - last_search_at
        minutes = search_delta.seconds // 60
        hours = minutes // 60
        if hours:
            return ngettext(
                'last search an hour ago',
                'last search {count} hours ago',
                hours,
            ).format(count=hours)
        if not minutes:
            return _('last search just now')
        return ngettext(
            'last search a minute ago',
            'last search {count} minutes ago',
            minutes,
        ).format(count=minutes)

    def _update_latest_version_components(self) -> None:
        assert self.latest_version_btn is not None
        assert self.latest_version_label is not None
        assert self.update_available_box is not None
        assert self.home_view is not None

        skip_about = self.active_view_name != 'about'
        latest = VersionUpdater.LATEST_VERSION
        search_ongoing = self.version_search_ongoing
        searched_at = VersionUpdater.LATEST_VERSION_SEARCHED_AT
        if search_ongoing:
            message = _('Searching for updates...')
        elif not searched_at:
            message = _('Update search failed (no internet)')
        elif latest and latest > SHARLY_CHESS_VERSION:
            message = _('Updates are available!')
            if self.update_available_box not in self.home_view.children:
                self.home_view.insert(0, self.update_available_box)
            if not skip_about:
                self.latest_version_label.style.font_weight = 'bold'
                self.latest_version_btn.text = _('Install')
                self.latest_version_btn.on_press = self._show_update_dialog
        else:
            message = _('No available update')
            message += f' ({self._last_search_message(searched_at)})'

        if not skip_about:
            self.latest_version_label.text = message
            self.latest_version_label.enabled = not search_ongoing
            self.latest_version_btn.enabled = not search_ongoing

    async def _search_for_updates(
        self,
        widget: toga.Widget | None = None,
        is_startup: bool = False,
    ) -> None:
        if self.version_search_ongoing:
            return

        self.version_search_ongoing = True
        self._update_latest_version_components()

        async def run_search() -> None:
            config = SharlyChessConfig()
            try:
                check_beta = config.check_beta_versions
                await asyncio.to_thread(
                    VersionUpdater.search_for_latest_version, check_beta
                )
            finally:
                self.version_search_ongoing = False
                self._update_latest_version_components()
            if not is_startup or DEVEL_ENV:
                return
            latest = VersionUpdater.LATEST_VERSION
            last_notif = config.last_notified_version
            if (
                latest
                and latest > SHARLY_CHESS_VERSION
                and (not last_notif or last_notif < latest)
            ):
                self._update_config('last_notified_version', str(latest))
                await self._show_update_dialog(None)

        asyncio.run_coroutine_threadsafe(run_search(), self.gui_loop)

    @staticmethod
    def _dialog_title(subtitle: str) -> str:
        return f'Sharly Chess - {subtitle}'

    async def _show_update_dialog(self, widget: Any) -> None:
        assert isinstance(self.main_window, toga.Window)
        latest = VersionUpdater.LATEST_VERSION
        assert latest is not None
        if sys.platform == 'darwin':
            if DEVEL_ENV:
                error_dialog = toga.ErrorDialog(
                    title=self._dialog_title(_('Error')),
                    message=(
                        'Sharly Chess is currently running in '
                        'development and does not support updating.'
                    ),
                )
                await self.main_window.dialog(error_dialog)
                return
            # Sparkle has its own dialog asking the user
            # if they want to install the new version or not
            await self._run_sparkle_updater(latest)
            return

        title = self._dialog_title(_('Updates'))
        message = _('Sharly Chess {latest} is available, you have {current}.').format(
            latest=latest, current=SHARLY_CHESS_VERSION
        )
        if sys.platform == 'win32':
            message += '\n' + _('Do you want to install the update now?')
            question_dialog = toga.QuestionDialog(title, message)
            if not await self.main_window.dialog(question_dialog):
                return
            if WindowsUpdater.download():
                self.quit_app(post_exit_task=WindowsUpdater.run)
                return
            title = self._dialog_title(_('Error'))
            message = _(
                'The update could not be downloaded. Consult the logs for more details.'
            )
            await self.main_window.dialog(toga.ErrorDialog(title, message))
        else:
            message += '\n' + _('Use Flatpak to handle updates.')
            await self.main_window.dialog(toga.InfoDialog(title, message))

    async def _run_sparkle_updater(self, version: Version) -> None:
        """Runs the Sparkle updater, ask a retry if it fails."""
        assert isinstance(self.main_window, toga.Window)
        while True:
            if SparkleUpdater.check_for_update(version):
                return
            title = self._dialog_title(_('Error'))
            message = _(
                'An update of Sharly Chess is available, '
                'but the updater tool (Sparkle) failed.'
            )
            message += ' ' + _(
                'Please consider contacting support, '
                'or installing the new version manually.'
            )
            if not SparkleUpdater.is_retryable():
                await self.main_window.dialog(toga.ErrorDialog(title, message))
                return
            message += '\n\n' + _('Do you want to try again?')
            if not (await self.main_window.dialog(toga.QuestionDialog(title, message))):
                return

    def _spawn_task(self, coro: Coroutine[Any, Any, None]) -> None:
        """Run *coro* in the background. The loop only holds a weak reference to
        the task, so it is kept here until it is done or it can be collected
        before it has run."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    # Toga accepts an async on_exit, which its typing does not declare.
    async def on_exit(self) -> bool:  # type: ignore[override]
        if not self.server_running:
            return True
        assert isinstance(self.main_window, toga.Window)
        return await self.main_window.dialog(
            toga.ConfirmDialog(
                self._dialog_title(_('Quit')),
                _('Quit Sharly Chess?')
                + '\n'
                + _(
                    'The server will stop: the application will no longer be '
                    'reachable from the browsers, the screens and the other computers.'
                ),
            )
        )

    def on_running(self) -> None:
        # Signing in finishes in a browser, and the server puts itself back on
        # the internet as it starts. Both happen without the window asking, so
        # the window is told: whoever is looking at the networks should not
        # have to leave the tab and come back to learn what happened.
        on_account_change(self._on_remote_access_account_change)
        on_remote_access_change(self._on_remote_access_account_change)

        # Logging handler
        assert self.html_view is not None
        self.html_view.set_content('about:blank', LOG_HTML)
        self.gui_handler = GUILogHandler(self)
        self.gui_handler.setLevel(logging.DEBUG)

        # Start message processing
        self._spawn_task(self._process_message_queue())
        if SharlyChessConfig().force_edit:
            # The application only starts once its settings have been set, so
            # that it is never reachable half configured (see _on_setup_done()).
            if SharlyChessConfig().stored_config.federation:
                logger.info(
                    'Waiting for the settings to be confirmed in the Sharly Chess window before starting the server…'
                )
            else:
                logger.info(
                    'Waiting for the federation to be chosen in the Sharly Chess window before starting the server…'
                )
            return
        self._start()

    def _start(self) -> None:
        """Looks for updates and starts the web server."""
        assert self.home_progress_bar is not None
        self.home_progress_bar.value = 1
        self.home_progress_bar.start()
        # Look for updates. Run asynchronously to speed up server startup
        asyncio.run_coroutine_threadsafe(
            self._search_for_updates(is_startup=True), self.server_loop
        )
        if not self.server_running:
            self._on_start_server(None)
        self._spawn_task(self._show_data_dir_move_dialogs())

    def make_link_button(self, url: str) -> toga.Label:
        button = toga.Button(url, style=Pack(align_items='center', margin_top=5))
        button.on_press = lambda widget, **kwargs: webbrowser.open(url)
        return button

    def make_network_button(self, iface: dict[str, str], url: str) -> toga.Button:
        """A button opening *url*, with the name of the network of *iface* on a
        first line and *url* on a second one."""
        button = self.make_link_button(url)
        # toga.Button keeps only the first line of its text, which the native
        # widgets can show on several lines.
        button._impl.set_text(f'{network_label(iface)}\n{url}')
        button.refresh()
        return button

    def on_server_ready(self) -> None:
        assert self.home_main_label is not None
        assert self.home_progress_bar is not None
        assert self.server_state_container is not None
        self.home_progress_bar.stop()
        assert self.home_view is not None
        self.home_view.remove(self.home_main_label)
        self.server_state_container.clear()
        self.server_state_container.add(
            toga.Box(
                style=Pack(direction=ROW, align_items='center', margin=(15, 0)),
                children=[
                    toga.Button(
                        _('Open application (browser)'),
                        on_press=self._open_browser,
                        font_weight='bold',
                    ),
                ],
            )
        )

        for button in self.menu_buttons:
            button.enabled = True

    def _network_item(self, url: str, children: list[toga.Widget]) -> toga.Box:
        """Returns the item of the networks view for *url*: its QR code, followed
        by *children*."""
        qr_widget = toga.ImageView(
            image=pil_to_toga_image(make_qr_pil(url)),
            style=Pack(
                width=self.network_qrcode_width,
                height=self.network_qrcode_width,
            ),
        )
        return toga.Box(
            style=Pack(direction=COLUMN, gap=5, align_items='center'),
            children=[qr_widget, *children],
        )

    def _add_host_name_section(
        self, lan_host_name: str, lan_ifaces: list[dict[str, str]]
    ) -> None:
        """The name of the server, the same on all the local networks, with
        the addresses of the networks folded below it for the devices that
        can not resolve it."""
        assert self.networks_view is not None
        config = SharlyChessConfig()
        self.networks_view.add(
            toga.Label(
                text=_('Other devices on the network can connect to this server at:'),
                align_items='center',
                text_align='center',
            )
        )
        url = config.app_url(lan_host_name)
        self.host_name_row = toga.Box(
            style=Pack(direction=COLUMN, gap=5, align_items='center')
        )
        self._show_host_name(url)
        self.networks_view.add(
            toga.Box(
                style=Pack(direction=ROW, margin_top=10),
                children=[self._network_item(url, children=[self.host_name_row])],
            )
        )

        self.networks_view.add(
            toga.Label(
                text=_(
                    'If this address does not open on a device, use the address of its network instead.'
                ),
                style=Pack(margin_top=15, text_align='center'),
            )
        )
        addresses = toga.Box(style=Pack(direction=COLUMN, align_items='center'))
        for iface in lan_ifaces:
            addresses.add(self.make_network_button(iface, config.app_url(iface['ip'])))
        self.networks_view.add(addresses)

    def _refresh_networks_view(
        self, widget: Any = None, hard_refresh: bool = True, **kwargs: Any
    ) -> None:
        assert self.networks_view is not None
        config = SharlyChessConfig()
        lan_ifaces = SharlyChessConfig().lan_ifaces
        lan_host_name = LocalHostName.host_name
        if (
            not hard_refresh
            and self.lan_ifaces is not None
            and lan_ifaces == self.lan_ifaces
            and lan_host_name == self.lan_host_name
        ):  # don't do anything if networks did not change
            return
        self.lan_ifaces = lan_ifaces
        self.lan_host_name = lan_host_name
        self.networks_view.clear()

        if lan_ifaces and lan_host_name:
            self._add_host_name_section(lan_host_name, lan_ifaces)
        elif lan_ifaces:
            self.networks_view.add(
                toga.Label(
                    text=_(
                        'You may also connect to this server from other devices using'
                    ),
                    align_items='center',
                    text_align='center',
                )
            )
            self.networks_view.add(
                toga.Label(
                    text=_(
                        'the server address on the networks to which it is connected:'
                    ),
                    align_items='center',
                    text_align='center',
                )
            )
            network_section = toga.Box(
                style=Pack(direction=ROW, margin_top=15, gap=self.network_gap)
            )
            self.networks_view.add(network_section)
            for item in lan_ifaces:
                url = config.app_url(item['ip'])
                network_section.add(
                    self._network_item(
                        url,
                        children=[
                            self.make_link_button(url),
                            toga.Label(text=network_label(item), align_items='center'),
                        ],
                    )
                )
        else:
            self.networks_view.add(
                toga.Label(
                    text=_(
                        'No network detected, use the Refresh button when connected.'
                    ),
                    margin_top=10,
                    align_items='center',
                    text_align='center',
                )
            )
        self._add_remote_access_section()
        self.networks_view.add(toga.Divider(margin=(10, 0)))
        refresh_box = toga.Box(style=Pack(direction=ROW, align_items='center'))
        refresh_box.add(
            toga.Button(
                text=_('Refresh networks'),
                on_press=self._refresh_networks_view,
                style=Pack(margin_top=10, font_weight='bold'),
            )
        )
        self.networks_view.add(refresh_box)
        self._request_window_size(self.compact_size)

    def _add_remote_access_section(self) -> None:
        """Where the server can be reached from outside the venue.

        It sits with the addresses on the local network because it is the same
        kind of thing — somewhere to point a telephone at — and differs only in
        not requiring the telephone to be in the room.
        """
        assert self.networks_view is not None
        if not SharlyChessConfig().experimental:
            return

        self.networks_view.add(toga.Divider(margin=(10, 0)))
        self.networks_view.add(
            toga.Label(
                text=_('Access over the internet'),
                style=Pack(font_weight='bold', font_size=10, text_align='center'),
            )
        )

        if self.remote_access_busy is not None:
            waiting = toga.Box(
                style=Pack(direction=ROW, align_items='center', gap=10, margin_top=10)
            )
            indicator = toga.ActivityIndicator(style=Pack(width=16, height=16))
            indicator.start()
            waiting.add(indicator)
            waiting.add(toga.Label(text=self.remote_access_busy))
            self.networks_view.add(waiting)
            return

        signed_in = is_signed_in()
        url = remote_access_url() if signed_in else None

        if url:
            # The address is announced only when there is one: a heading over
            # nothing tells the arbiter they have missed something.
            item = toga.Box(
                style=Pack(direction=COLUMN, gap=5, align_items='center', margin_top=10)
            )
            item.add(
                toga.ImageView(
                    image=pil_to_toga_image(make_qr_pil(url)),
                    style=Pack(
                        width=self.network_qrcode_width,
                        height=self.network_qrcode_width,
                    ),
                )
            )
            address = toga.Box(style=Pack(direction=ROW, align_items='center', gap=10))
            address.add(self.make_link_button(url))
            address.add(
                toga.Button(
                    text=_('Re-generate'),
                    on_press=self._on_remote_access_new_url,
                )
            )
            item.add(address)
            item.add(
                toga.Label(
                    text=_('Anyone with this address can reach the public screens.'),
                    align_items='center',
                    text_align='center',
                )
            )
            self.networks_view.add(item)
        # What the last press ran into, or failing that what ended a session
        # nobody asked to end — a refusal arrives while the arbiter is doing
        # something else, and is only ever read here.
        trouble = self.remote_access_error or remote_access_stopped_because()
        if trouble is not None:
            self.networks_view.add(
                toga.Label(
                    text=trouble,
                    align_items='center',
                    text_align='center',
                    margin_top=5,
                )
            )
        elif not signed_in:
            self.networks_view.add(
                toga.Label(
                    text=_(
                        'Sign in to make this server reachable from outside the venue.'
                    ),
                    align_items='center',
                    text_align='center',
                    margin_top=5,
                )
            )

        buttons = toga.Box(
            style=Pack(direction=ROW, align_items='center', gap=10, margin_top=10)
        )
        if signed_in:
            buttons.add(
                toga.Button(
                    text=_('Turn off internet access')
                    if url
                    else _('Turn on internet access'),
                    on_press=self._on_remote_access_toggle,
                )
            )
            if self.remote_access_held_elsewhere:
                buttons.add(
                    toga.Button(
                        text=_('Serve it from here'),
                        on_press=self._on_remote_access_take_over,
                    )
                )
        # Whether anyone is signed in is said by which of these is offered,
        # rather than said again in words above them.
        buttons.add(
            toga.Button(
                text=_('Sign out') if signed_in else _('Sign in'),
                on_press=self._on_remote_access_press,
            )
        )
        self.networks_view.add(buttons)

    def _on_remote_access_toggle(self, widget: toga.Button, **kwargs: Any) -> None:
        """Raising the tunnel talks to two machines over the internet, so it is
        not done on the thread drawing the window, and takes long enough that
        the waiting has to be shown rather than left to be guessed at.

        What is on is whether there is a session, not whether one was asked for:
        a server that could not be put back after a restart is still off, and
        offering to turn it off again would cost the arbiter a press to find
        that out."""
        if remote_access_session() is not None:
            self._work_at_remote_access(
                _('Taking this server off the internet…'), stop_remote_access
            )
            return
        self._start_remote_access()

    def _start_remote_access(self, take_over: bool = False) -> None:
        self._work_at_remote_access(
            _('Making this server reachable…'),
            lambda: start_remote_access(take_over=take_over),
        )

    async def _on_remote_access_new_url(
        self, widget: toga.Button, **kwargs: Any
    ) -> None:
        """Give this address up and take a fresh one.

        Beside the address rather than among the buttons below, because it is
        the address it acts on and not the server. Asked about first, because
        every code already printed against the current address stops working,
        and there is no getting it back: the site keeps it reserved for ever
        rather than handing it to anybody else.
        """
        assert isinstance(self.main_window, toga.Window)
        confirmed = await self.main_window.dialog(
            toga.ConfirmDialog(
                self._dialog_title(_('Use a new address')),
                _(
                    'This server will be given a different address on the '
                    'internet.\n\nEvery QR code and link already printed for the '
                    'current address will stop working, and it cannot be given '
                    'back.'
                ),
            )
        )
        if not confirmed:
            return
        self._work_at_remote_access(
            _('Taking a new address…'), use_new_remote_access_url
        )

    def _on_remote_access_take_over(self, widget: toga.Button, **kwargs: Any) -> None:
        """Serve from this machine instead of the one still holding the lease.

        Offered only where the control plane said as much, and it says that
        only of another machine of the same account."""
        self._start_remote_access(take_over=True)

    def _work_at_remote_access(self, waiting: str, work: Callable[[], object]) -> None:
        """Do the slow part off the drawing thread, and say how it went."""
        self.remote_access_busy = waiting
        self.remote_access_error = None
        self.remote_access_held_elsewhere = False
        self._refresh_networks_view(None, hard_refresh=True)

        def run() -> None:
            try:
                work()
            except EventHeldElsewhereError as e:
                logger.warning('Remote access is held elsewhere: %s', e)
                self.remote_access_error = _(
                    'Another machine signed in to this account is already '
                    'serving this address.'
                )
                self.remote_access_held_elsewhere = True
            except SharlyChessException as e:
                logger.error('Remote access could not be changed: %s', e)
                self.remote_access_error = str(e)
            except Exception as e:
                # The window must still come back, whatever went wrong.
                logger.exception('Remote access could not be changed.')
                self.remote_access_error = str(e)
            finally:
                self.remote_access_busy = None
                self.gui_loop.call_soon_threadsafe(
                    lambda: self._refresh_networks_view(None, hard_refresh=True)
                )

        threading.Thread(target=run, daemon=True).start()

    def _noop(self, widget: toga.Widget) -> None:
        pass

    # ------- Public API used by handler / background code -------
    def add_log_message(self, message: str, tag: str | None = None) -> None:
        self.message_queue.put(('log', message, tag))

    # ------- Internals -------
    async def _process_message_queue(self) -> None:
        """Background task to process pending messages from other threads."""
        while True:
            try:
                while True:
                    msg_type, content, extra = self.message_queue.get_nowait()
                    if msg_type == 'log':
                        self._append_log_message(content, extra)
            except queue.Empty:
                pass

            await asyncio.sleep(0.1)

    def _append_log_message(self, message: str, level: str | None) -> None:
        ts = datetime.now().strftime('%H:%M:%S')

        if '\x1b[' in message:
            html = ansi_to_html(message)
        else:
            html = (
                message.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            )

        # Use json.dumps to make safe JS string literals
        ts_js = json.dumps(ts)
        html_js = json.dumps(html)
        level_js = json.dumps(level or '')

        js = f"""
        (function() {{
            if (typeof appendLog !== 'function') {{
                window.appendLog = {APPEND_LOG_JS}
            }}
            appendLog({ts_js}, {html_js}, {level_js});
        }})();"""

        self._eval_or_buffer_js(js)

    def _on_start_server(self, widget: Any | None = None, **kwargs: Any) -> None:
        """Start the server in a background thread."""
        if self.server_running:
            self.add_log_message(_('Server is already running!'), 'warning')
            return

        self.server_running = True

        # Start server in background thread
        self.server_thread = threading.Thread(target=self._run_server, daemon=True)
        self.server_thread.start()

    def _run_server(self) -> None:
        # IMPORTANT: bypass Toga's event-loop policy in this *background* thread
        loop = self.server_loop
        if sys.platform != 'linux':
            # Deprecated in 3.14, and there is no replacement for displacing
            # Toga's policy in a thread it did not start.
            asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())  # type: ignore[deprecated]
            asyncio.set_event_loop(loop)

        def schedule_ready() -> None:
            self.gui_loop.call_soon_threadsafe(self.on_server_ready)

        engine = ServerEngine(
            debug=self.debug,
            profile=self.profile,
            port=self.port,
            loop=loop,
            handle_signals=False,
            on_ready=schedule_ready,
        )
        self.serve_task = loop.create_task(engine.serve())

        try:
            loop.run_forever()
        finally:
            # Graceful shutdown
            tasks = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in tasks:
                t.cancel()
            try:
                loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()
                assert self.app is not None
                self.gui_loop.call_soon_threadsafe(self.app.exit)

    def _open_browser(self, widget: Any = None, **kwargs: Any) -> None:
        try:
            url = SharlyChessConfig().local_url
            webbrowser.open(url)
            self.add_log_message(f'Opening browser: {url}', 'success')
        except Exception as e:
            self.add_log_message(f'Failed to open browser: {e}', 'error')

    @staticmethod
    def _open_documentation(widget: Any = None, **kwargs: Any) -> None:
        webbrowser.open(_('https://thp.sharly-chess.com/getting-started/'))

    @staticmethod
    def _open_changelog(widget: Any = None, **kwargs: Any) -> None:
        webbrowser.open(_('https://thp.sharly-chess.com/changelog/'))

    @staticmethod
    def _open_discord(widget: Any) -> None:
        webbrowser.open(SharlyChessConfig().discord_url)

    @staticmethod
    def _open_mail(widget: Any) -> None:
        webbrowser.open('mailto:support@sharly-chess.com')

    @staticmethod
    def _open_donate(widget: Any = None, **kwargs: Any) -> None:
        webbrowser.open(SharlyChessConfig().donate_url)

    def _clear_log(self, widget: Any = None, **kwargs: Any) -> None:
        try:
            while True:
                self.message_queue.get_nowait()
        except queue.Empty:
            pass

        js = f"""
            (function() {{
                if (typeof clearLog !== 'function') {{
                    window.clearLog = {CLEAR_LOG_JS}
                }}
                clearLog();
            }})();"""

        self._eval_or_buffer_js(js)

    @staticmethod
    def _open_dir_in_explorer(dir_path: Path) -> None:
        match sys.platform:
            case 'win32':
                subprocess.Popen(f'explorer "{dir_path}"')
            case 'darwin':
                subprocess.Popen(['open', str(dir_path)])
            case 'linux':
                subprocess.Popen(['xdg-open', str(dir_path)])

    @classmethod
    def _open_logs_dir(cls, widget: Any) -> None:
        cls._open_dir_in_explorer(LOG_DIR)

    @staticmethod
    def _update_config(field: str, value: Any) -> None:
        stored_config = SharlyChessConfig().stored_config
        setattr(stored_config, field, value)
        with ConfigDatabase(write=True) as config_database:
            config_database.update_stored_config(stored_config)
        SharlyChessConfig().load_and_set_env()

    def _on_level_change(self, widget: toga.Selection, **kwargs: Any) -> None:
        self._update_config('console_log_level', getattr(widget.value, 'level'))  # noqa: B009

    def _on_log_color_switch_change(self, widget: toga.Switch, **kwargs: Any) -> None:
        self._update_config('console_color', widget.value)

    def _on_show_log_level_switch_change(
        self, widget: toga.Switch, **kwargs: Any
    ) -> None:
        self._update_config('console_show_level', widget.value)

    def _on_show_date_switch_change(self, widget: toga.Switch, **kwargs: Any) -> None:
        self._update_config('console_show_date', widget.value)

    def _on_launch_browser_switch_change(
        self, widget: toga.Switch, **kwargs: Any
    ) -> None:
        self._update_config('launch_browser', widget.value)

    def _on_check_beta_switch_change(self, widget: toga.Switch, **kwargs: Any) -> None:
        self._update_config('check_beta_versions', widget.value)

    def _on_snapshot_switch_change(self, widget: toga.Switch, **kwargs: Any) -> None:
        self._update_config('snapshot_enabled', widget.value)
        if not widget.value:
            SnapshotScheduler.forget_statuses()

    def _update_snapshot_path_widgets(self) -> None:
        """The folder is only shown once the user has asked to choose one: the
        default one is the application's business, not theirs."""
        assert self.snapshot_custom_dir_switch is not None
        assert self.snapshot_path_input is not None
        assert self.snapshot_path_box is not None
        assert self.snapshot_path_container is not None
        self.snapshot_path_input.value = str(
            SharlyChessConfig().snapshot_dir.absolute()
        )
        is_shown = self.snapshot_path_box in self.snapshot_path_container.children
        if self.snapshot_custom_dir_switch.value and not is_shown:
            self.snapshot_path_container.add(self.snapshot_path_box)
        elif not self.snapshot_custom_dir_switch.value and is_shown:
            self.snapshot_path_container.remove(self.snapshot_path_box)

    async def _on_snapshot_custom_dir_switch_change(
        self, widget: toga.Switch, **kwargs: Any
    ) -> None:
        """Turns the custom folder on or off.

        Turning it on asks for the folder straight away: the setting holds the
        folder itself, so there is no state where a custom folder is wanted but
        none is known. Cancelling the choice puts the switch back.
        """
        if self._updating_snapshot_switch:
            return
        if widget.value:
            if not await self._choose_snapshot_dir():
                self._set_snapshot_custom_dir_switch(False)
            return
        await self._clear_snapshot_dir()

    def _set_snapshot_custom_dir_switch(self, value: bool) -> None:
        """Sets the switch without its handler acting on the change."""
        assert self.snapshot_custom_dir_switch is not None
        self._updating_snapshot_switch = True
        try:
            self.snapshot_custom_dir_switch.value = value
        finally:
            self._updating_snapshot_switch = False
        self._update_snapshot_path_widgets()

    async def _clear_snapshot_dir(self) -> None:
        """Goes back to the default folder, taking the snapshots along."""
        assert isinstance(self.main_window, toga.Window)
        config = SharlyChessConfig()
        current_dir = config.snapshot_dir
        if config.snapshot_dir_is_default:
            self._update_snapshot_path_widgets()
            return
        confirm_dialog = toga.ConfirmDialog(
            _('Backups folder'),
            _('Go back to the default backups folder?')
            + '\n'
            + _('The backups already taken will be moved there.'),
        )
        if not await self.main_window.dialog(confirm_dialog):
            self._set_snapshot_custom_dir_switch(True)
            return
        moved = move_snapshots_root(current_dir, SNAPSHOTS_DIR.absolute())
        self._update_config('snapshot_dir', None)
        self._update_snapshot_path_widgets()
        if not moved:
            await self._warn_snapshots_not_moved()

    async def _warn_snapshots_not_moved(self) -> None:
        assert isinstance(self.main_window, toga.Window)
        await self.main_window.dialog(
            toga.InfoDialog(
                _('Backups folder'),
                _(
                    'The new folder is in use, but the backups already '
                    'taken could not be moved to it. They are still in the '
                    'previous folder.'
                ),
            )
        )

    def _open_snapshot_path_explorer(self, widget: Any) -> None:
        snapshot_dir = SharlyChessConfig().snapshot_dir
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        self._open_dir_in_explorer(snapshot_dir)

    async def _handle_snapshot_path_selection(self, widget: Any) -> None:
        await self._choose_snapshot_dir()

    async def _choose_snapshot_dir(self) -> bool:
        """Chooses the folder the snapshots are written to, and moves the ones
        already taken over to it. Returns whether a folder was chosen.

        Unlike the data folder, this needs no restart: the worker reads the
        setting as it goes.
        """
        config = SharlyChessConfig()
        current_dir = config.snapshot_dir
        folder_dialog = toga.SelectFolderDialog(
            '', initial_directory=current_dir if current_dir.is_dir() else None
        )
        assert isinstance(self.main_window, toga.Window)
        chosen_dir: Path | None = await self.main_window.dialog(folder_dialog)
        if chosen_dir is None:
            return False
        new_dir = chosen_dir.absolute()  # noqa: ASYNC240
        if new_dir == current_dir:
            return not config.snapshot_dir_is_default

        error: str | None = None
        if not os.access(new_dir, os.W_OK):
            error = _('You do not have write permission on this folder.')
        elif current_dir in new_dir.parents:
            error = _("The new folder can't be a sub folder of the current folder.")
        elif overlap(new_dir, DATA_DIR.absolute()):
            error = _(
                'The data folder and the backups folder can not be one inside '
                'the other.'
            )
        if error:
            await self.main_window.dialog(toga.ErrorDialog(_('Invalid folder'), error))
            return False

        message = _('Confirm the new backups folder [{folder}]?').format(folder=new_dir)
        if service := sync_service(new_dir):
            message += '\n\n' + _(
                'This folder is synchronised by {service}, which keeps a copy '
                'of the backups off this computer.'
            ).format(service=service)
            message += ' ' + _(
                'It also empties the files it thinks are cold, which is what '
                'old backups look like: such a backup has to be downloaded '
                'again before it can be restored, so it will not be there at a '
                'venue with no network.'
            )
        message += '\n' + _('The backups already taken will be moved there.')
        confirm_dialog = toga.ConfirmDialog(_('Backups folder'), message)
        if not await self.main_window.dialog(confirm_dialog):
            return False

        moved = move_snapshots_root(current_dir, new_dir)
        self._update_config('snapshot_dir', str(new_dir))
        self._update_snapshot_path_widgets()
        if not moved:
            await self._warn_snapshots_not_moved()
        if sys.platform == 'win32':
            await self._ask_windows_defender_exception(new_dir)
        return True

    # --- Interactive prompts ---
    def handle_interactive_yn(
        self, title: str, question: str, yes_is_default: bool
    ) -> bool:
        """Blocking Yes/No prompt callable from background threads."""
        text = question + '?'

        async def _ask_on_ui() -> bool:
            # Show the dialog on the main window; returns True/False
            assert isinstance(self.main_window, toga.Window)
            dialog = toga.QuestionDialog(title=self._dialog_title(title), message=text)
            return await self.main_window.dialog(dialog)

        # Schedule the coroutine on the UI loop and wait for the result
        fut = asyncio.run_coroutine_threadsafe(_ask_on_ui(), self.loop)
        try:
            return bool(fut.result())
        except Exception:
            return yes_is_default

    def quit_app(self, post_exit_task: Callable | None = None) -> None:
        loop = self.server_loop
        if loop is None or loop.is_closed():
            return

        def _stop() -> None:
            # Cancel the main server task
            if ServerEngine.server:
                asyncio.run_coroutine_threadsafe(ServerEngine.server.shutdown(), loop)
            task = self.serve_task
            if task is not None and not task.done():
                task.cancel()
            loop.stop()
            self.exit()
            if post_exit_task:
                post_exit_task()

        loop.call_soon_threadsafe(_stop)

    def _on_logview_load(self, widget: Any, **kwargs: Any) -> None:
        # Wait one loop turn so the inline <script> in LOG_HTML actually runs
        async def _mark_ready_and_flush() -> None:
            await asyncio.sleep(0)  # next iteration guarantees <script> executed
            self._logview_ready = True
            if self._pending_js:
                # Flush safely; ignore individual eval errors
                for js in self._pending_js:
                    try:
                        assert self.html_view is not None
                        # Fire and forget: the log view is written to, never read.
                        __ = self.html_view.evaluate_javascript(js)
                    except Exception:
                        pass
                self._pending_js.clear()

        self._spawn_task(_mark_ready_and_flush())

    def _eval_or_buffer_js(self, js: str) -> None:
        if self._logview_ready:
            try:
                assert self.html_view is not None
                __ = self.html_view.evaluate_javascript(js)
            except Exception as e:
                print(e)
        else:
            self._pending_js.append(js)
