import logging
import os
import sys
import warnings
from contextlib import suppress
from pathlib import Path

from pathvalidate import validate_filepath, ValidationError

# Nuclear option: Override warnings.warn to block specific messages
# warnings.filterwarnings simply would not work
_original_warn = warnings.warn


def _filtered_warn(*args, **kwargs):
    """Custom warn function that filters out known problematic warnings"""
    if len(args) > 0:
        message_str = str(args[0])

        # List of warning messages to suppress
        suppressed_messages = [
            'server parameter is deprecated, use dsn instead',
        ]

        # Check if this message should be suppressed
        for suppressed in suppressed_messages:
            if suppressed in message_str:
                return  # Suppress this warning

        # Also suppress if it's a DeprecationWarning category
        if len(args) > 1 and args[1] is DeprecationWarning:
            category_str = str(args[1])
            if 'DeprecationWarning' in category_str:
                return

    # If not suppressed, call the original warn function
    _original_warn(*args, **kwargs)


warnings.warn = _filtered_warn


def show_startup_dialog(title: str, message: str, error: bool = True) -> None:
    """Shows a message box before the window of the application exists."""
    if sys.platform == 'win32':
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()
        if error:
            messagebox.showerror(title, message)
        else:
            messagebox.showwarning(title, message)
        root.destroy()

    elif sys.platform == 'darwin':
        import subprocess

        message = message.replace('"', '\\"')
        title = title.replace('"', '\\"')
        kind = 'critical' if error else 'warning'
        script = (
            f'display alert "{title}" message "{message}" as {kind} buttons {{"OK"}}'
        )
        subprocess.run(['osascript', '-e', script], check=True)

    elif sys.platform == 'linux':
        print(f'{title}: {message}')


try:
    if sys.platform == 'darwin':
        # Prevent MacOS from sleeping the windowed app when it's in the background
        from rubicon.objc import ObjCClass

        NSProcessInfo = ObjCClass('NSProcessInfo')
        NSProcessInfo.processInfo.beginActivityWithOptions_reason_(
            0x00FFFFFF,  # NSActivityUserInitiated | NSActivityLatencyCritical
            'Prevent App Nap',
        )

    elif sys.platform == 'linux':
        # Patch gi.require_version to handle "already required" case gracefully
        # This prevents errors when GTK is required multiple times (e.g., by runtime hook and toga_gtk)
        try:
            import gi  # type: ignore[import-not-found]

            _original_require_version = gi.require_version

            def _patched_require_version(namespace, version):
                """Patched version that handles 'already required' or 'already loaded' gracefully."""
                try:
                    return _original_require_version(namespace, version)
                except ValueError as e:
                    error_str = str(e)
                    # If the error is "already requires version" or "already loaded", that's fine - continue
                    # This happens when GTK is required multiple times (e.g., by pre-check and toga_gtk)
                    if (
                        'already requires version' in error_str
                        or 'already loaded' in error_str
                    ):
                        return None
                    # Otherwise, re-raise the error
                    raise

            gi.require_version = _patched_require_version
            # Note: We don't force GTK4 here because Toga's WebView requires GTK3
            # Toga will automatically use the appropriate GTK version based on what's available
            # We only require GObject to ensure it's available
            # gi not available or already required is fine.
            with suppress(ImportError, ValueError):
                gi.require_version('GObject', '2.0')
        except ImportError:
            # gi not available, skip patching
            pass

    import argparse
    import asyncio

    from utils.scripts import init_script, check_windows_defender_exception

    arguments = init_script()
    arguments = check_windows_defender_exception(arguments)

    from common import DEVEL_ENV, TEST_ENV
    from common.logger import (
        get_logger,
        print_interactive_error,
        print_interactive_info,
        set_logging_config,
    )
    from web.server_engine import ServerEngine
    from web.session import SessionAdminTheme

    logger = get_logger()

    parser = argparse.ArgumentParser()

    parser.add_argument(
        '-p',
        '--port',
        type=int,
        help='force the web port tu use',
    )
    parser.add_argument(
        '--profile',
        action='store_true',
        help=(
            'log per-route performance, database, template and '
            'garbage-collection timings'
        ),
    )
    if DEVEL_ENV:
        parser.add_argument(
            '-d',
            '--debug',
            help='on the webserver, if there is an uncaught exception, drop to PDB',
            action='store_true',
        )
    if DEVEL_ENV or TEST_ENV:
        parser.add_argument(
            '--cli',
            action='store_true',
            help='Force console/CLI mode (default is GUI for bundled apps)',
        )
        parser.add_argument(
            '--example-events',
            action=argparse.BooleanOptionalAction,
            help=(
                'install the example events on a new installation, which is '
                'asked for on the console otherwise'
            ),
        )
    parser.add_argument(
        '--locale',
        type=str,
        help=(
            'set the language of the application, which is set in its window '
            'otherwise (required in console mode, where there is no window)'
        ),
    )
    parser.add_argument(
        '--federation',
        type=str,
        help=(
            'set the default federation of the events, which is set in the '
            'window of the application otherwise (required in console mode)'
        ),
    )
    parser.add_argument(
        '--theme',
        type=str,
        choices=SessionAdminTheme.THEMES,
        help=(
            'set the theme of the administration on this computer, which is '
            'set in the window of the application otherwise: auto follows the '
            'appearance of the system'
        ),
    )
    parser.add_argument(
        '-g',
        '--generate-tournament',
        action='store_true',
        help='generate a random tournament',
    )
    parser.add_argument(
        '-s',
        '--random-seed',
        type=int,
        help='the random seed to use (to reproduce tournament generation)',
    )
    parser.add_argument(
        '-c',
        '--check-tournament',
        action='store_true',
        help=(
            'check a tournament: the pairings of every round, and the '
            'standings against the tie-breaks the file names'
        ),
    )
    generator = parser.add_argument_group(
        'random tournament generation',
        'What a generated tournament is made of. Anything left out is drawn '
        'rather than given a fixed value. A rate is the chance each player '
        'has of a bye in a round, or each board of a result of that kind.',
    )
    generator.add_argument(
        '-n', '--count', type=int, default=1, help='how many to generate'
    )
    generator.add_argument('--players', type=int, help='number of players')
    generator.add_argument('--rounds', type=int, help='number of rounds')
    generator.add_argument(
        '--teams',
        type=int,
        help='number of teams, which makes it a team tournament',
    )
    generator.add_argument(
        '--players-per-team',
        type=int,
        help='number of boards each team fills, which makes it a team tournament',
    )
    generator.add_argument(
        '--ratings',
        type=str,
        help='the ratings to give the players, strongest first, comma-separated',
    )
    generator.add_argument('--top-rating', type=int, help='the highest rating')
    generator.add_argument(
        '--rating-step', type=float, help='the rating between one player and the next'
    )
    generator.add_argument(
        '--full-point-byes',
        type=str,
        help='number of full-point byes, or a percentage of the opportunities',
    )
    generator.add_argument(
        '--half-point-byes',
        type=str,
        help='number of half-point byes, or a percentage of the opportunities',
    )
    generator.add_argument(
        '--zero-point-byes',
        type=str,
        help='number of Zero-Point Byes, or a percentage of the opportunities',
    )
    generator.add_argument(
        '--forfeit-wins',
        type=str,
        help='number of forfeit wins, or a percentage of the opportunities',
    )
    generator.add_argument(
        '--forfeit-losses',
        type=str,
        help='number of forfeit losses, or a percentage of the opportunities',
    )
    generator.add_argument(
        '--unusual-results',
        type=str,
        help=(
            'number of results giving a half point to one side only or nothing '
            'to either, or a percentage of the boards'
        ),
    )
    generator.add_argument(
        '--pab-points',
        type=float,
        choices=(1.0, 0.5, 0.0),
        help='what the pairing-allocated bye is worth: 1, 0.5 or 0',
    )
    generator.add_argument(
        '--acceleration',
        action=argparse.BooleanOptionalAction,
        help='use the Baku acceleration method, or not',
    )
    generator.add_argument(
        '--tie-breaks',
        type=str,
        help='the criteria the standings are ranked on, as TRF26 acronyms',
    )
    generator.add_argument(
        '--realistic-names',
        action='store_true',
        help='name the players and teams rather than numbering them',
    )
    generator.add_argument(
        '--no-pairings',
        action='store_true',
        help='enter the field and stop there, pairing no round',
    )
    parser.add_argument(
        'input_file',
        type=str,
        help='the input file',
        nargs='?',
    )
    parser.add_argument(
        '-o',
        '--output-file',
        type=str,
        help='the output file',
    )
    parser.add_argument(
        '-l',
        '--check-list-file',
        type=str,
        help=(
            'write the report of --check-tournament to this file, as JSON: '
            'the boards of every round that differ from the pairing the '
            'rules give, and the positions of the standings that the '
            'tie-breaks named in the file do not give'
        ),
    )

    args = parser.parse_args(arguments)

    if args.generate_tournament or args.check_tournament:
        trf_input_file_path: Path
        if args.generate_tournament:
            if not args.output_file:
                print_interactive_error('Argument --output-file is needed, exiting.')
                sys.exit(1)
            try:
                # A name may carry %d, which each generated tournament
                # replaces with its number; validate what that becomes.
                # Validated for the platform in use, not for every platform
                # at once, which would refuse an absolute path outright.
                validate_filepath(
                    str(args.output_file).replace('%d', '00000'), platform='auto'
                )
            except ValidationError:
                print_interactive_error(
                    f'Invalid output file [{args.output_file}], exiting.'
                )
                sys.exit(1)
            trf_input_file_path = Path(args.output_file)
            if args.check_tournament and args.input_file:
                print_interactive_error(
                    'Input file not needed with argument --generate-tournament, ignored.'
                )
        else:
            if not args.input_file:
                print_interactive_error('Input file is required, exiting.')
                sys.exit(1)
            try:
                validate_filepath(args.input_file, platform='auto')
            except ValidationError:
                print_interactive_error(
                    f'Invalid input file [{args.input_file}], exiting.'
                )
                sys.exit(1)
            trf_input_file_path = Path(args.input_file)

        from data.pairings.checkers import BbpPairingsChecker

        if args.generate_tournament:
            from data.pairings.random_tournaments import (
                Frequency,
                TournamentSettings,
                generate_tournament_file,
            )

            settings = TournamentSettings(
                players=args.players,
                rounds=args.rounds,
                teams=args.teams,
                players_per_team=args.players_per_team,
                ratings=[
                    int(rating) for rating in args.ratings.split(',') if rating.strip()
                ]
                if args.ratings
                else None,
                top_rating=args.top_rating,
                rating_step=args.rating_step,
                full_point_byes=Frequency.parse(args.full_point_byes),
                half_point_byes=Frequency.parse(args.half_point_byes),
                zero_point_byes=Frequency.parse(args.zero_point_byes),
                forfeit_wins=Frequency.parse(args.forfeit_wins),
                forfeit_losses=Frequency.parse(args.forfeit_losses),
                unusual_results=Frequency.parse(args.unusual_results),
                acceleration=args.acceleration,
                pab_points=args.pab_points,
                realistic_names=args.realistic_names,
                pair_rounds=not args.no_pairings,
                tie_breaks=[
                    acronym.strip()
                    for acronym in args.tie_breaks.split(',')
                    if acronym.strip()
                ]
                if args.tie_breaks
                else None,
            )
            # One file per tournament, numbered where the name says so; a
            # seed given is the first one, so a run of them is reproducible.
            output_file = trf_input_file_path
            for index in range(max(1, args.count)):
                output_file = Path(str(args.output_file).replace('%d', f'{index:05d}'))
                if args.count > 1 and '%d' not in str(args.output_file):
                    output_file = output_file.with_name(
                        f'{output_file.stem}{index:05d}{output_file.suffix}'
                    )
                seed = None if args.random_seed is None else args.random_seed + index
                used = generate_tournament_file(settings, output_file, seed)
                print_interactive_info(
                    f'Generated [{output_file.name}] from seed {used}.'
                )
            trf_input_file_path = output_file
        if args.check_tournament:
            if not trf_input_file_path.exists():
                print_interactive_error(
                    f'TRF input file [{trf_input_file_path}] not found, exiting.'
                )
                sys.exit(1)
            tournament_check = BbpPairingsChecker.check_tournament(trf_input_file_path)
            if args.check_list_file:
                try:
                    validate_filepath(args.check_list_file, platform='auto')
                except ValidationError:
                    print_interactive_error(
                        f'Invalid check list file [{args.check_list_file}], exiting.'
                    )
                    sys.exit(1)
                check_list_file = Path(args.check_list_file)
                check_list_file.parent.mkdir(parents=True, exist_ok=True)
                tournament_check.dump_to_file(check_list_file)
                print_interactive_info(f'Wrote the report to [{check_list_file.name}].')

        sys.exit(0)

    from common import DATA_DIR
    from utils.instance_lock import InstanceLock

    # A second server on the same data folder would write the same events: the
    # user is sent to the running one instead.
    if not TEST_ENV:
        instance_lock = InstanceLock(DATA_DIR)
        if not instance_lock.acquire_waiting():
            running_info = instance_lock.read_info()
            logger.warning(
                'Sharly Chess is already running on [%s] (process %s), exiting.',
                DATA_DIR.resolve(),
                running_info.get('pid'),
            )
            import webbrowser

            from common.sharly_chess_config import SharlyChessConfig

            with suppress(Exception):
                SharlyChessConfig().load_and_set_env()
            running_url = running_info.get('url')
            show_startup_dialog(
                *InstanceLock.running_message(bool(running_url)), error=False
            )
            if running_url:
                webbrowser.open(running_url)
            sys.exit(0)
        InstanceLock.held = instance_lock

    port = args.port or None
    debug = args.debug if DEVEL_ENV else False
    if debug:
        # set the log level to DEBUG before loading the logging configuration of the application
        set_logging_config(console_log_level=logging.DEBUG)

    from common.i18n import locales
    from common.sharly_chess_config import SharlyChessConfig
    from database.sqlite.config.config_database import ConfigDatabase

    def apply_settings(
        locale: str | None, federation: str | None, theme: str | None = None
    ) -> None:
        """Sets the language, the federation and the theme of the application.
        They are set in its window, but they can also be given on the command
        line, which skips the settings the window asks for when they have not
        been set."""
        config = SharlyChessConfig()
        if locale and locale not in locales:
            logger.error('Unknown language [%s], expected one of %s.', locale, locales)
            sys.exit(1)
        if federation and federation not in config.federations:
            logger.error('Unknown federation [%s].', federation)
            sys.exit(1)
        if not locale and not federation and not theme:
            return
        stored_config = config.stored_config
        stored_config.locale = locale or stored_config.locale
        stored_config.federation = federation or stored_config.federation
        stored_config.admin_theme = theme or stored_config.admin_theme
        # The window only asks for the settings while they are missing.
        if stored_config.locale and stored_config.federation:
            stored_config.force_edit = False
        with ConfigDatabase(write=True) as config_database:
            config_database.update_stored_config(stored_config)
        config.load_and_set_env()

    from common.data_recovery import DataRecovery

    # Answers the question asked on a new installation, so that starting the
    # application does not need a console to answer it on.
    if (example_events := getattr(args, 'example_events', None)) is not None:
        DataRecovery.install_example_events = example_events

    # The data of the previous version is recovered before anything reads or
    # writes the configuration: the settings given on the command line or in
    # the setup window would otherwise be overwritten by the recovered ones.
    if not TEST_ENV:
        DataRecovery.setup()

    apply_settings(args.locale, args.federation, args.theme)

    # The copyright is shown as soon as the language it is written in is known.
    sharly_chess_config = SharlyChessConfig()
    sharly_chess_config.load_and_set_env()
    logger.info(
        'Sharly Chess %s - %s - %s',
        sharly_chess_config.version,
        sharly_chess_config.copyright,
        sharly_chess_config.web_url,
    )

    # Check if GUI mode should be used
    if not TEST_ENV and not (DEVEL_ENV and args.cli):
        # Pre-check GTK availability on Linux before trying to create the app
        gtk_available = True
        if sys.platform == 'linux':
            logger.info('Performing GTK3 pre-check before GUI initialization...')
            try:
                import os
                import gi  # type: ignore[import-not-found]

                # Require GTK3 (needed for WebView support - GTK4 doesn't support WebView yet)
                try:
                    gi.require_version('Gtk', '3.0')
                    gi.require_version(
                        'Gdk', '3.0'
                    )  # Also require Gdk 3.0 to match Gtk 3.0
                    gtk_version = '3.0'
                    logger.debug('GTK3 available (required for WebView support)')
                except (ImportError, ValueError) as e:
                    logger.exception(
                        'GTK3 is required for WebView support but is not available. '
                        'Please install GTK3 development libraries (e.g., libgtk-3-dev on Ubuntu/Debian).'
                    )
                    raise ImportError('GTK3 is required but not available') from e

                from gi.repository import Gdk  # type: ignore[import-not-found]

                # Log environment variables for debugging
                logger.debug('DISPLAY: %s', os.environ.get('DISPLAY'))
                logger.debug('GDK_BACKEND: %s', os.environ.get('GDK_BACKEND'))
                logger.debug(
                    'LD_LIBRARY_PATH: %s', os.environ.get('LD_LIBRARY_PATH', '')[:200]
                )
                logger.debug('GTK version: %s', gtk_version)

                # Try to open the display explicitly if DISPLAY is set
                display = None
                display_name = os.environ.get('DISPLAY')
                if display_name:
                    try:
                        # Try to open the display explicitly
                        display = Gdk.Display.open(display_name)
                        logger.debug('Successfully opened display: %s', display_name)
                    except Exception as e:
                        logger.debug('Failed to open display explicitly: %s', e)
                        # Fall back to getting default display
                        display = Gdk.Display.get_default()
                else:
                    # No DISPLAY set, try default
                    display = Gdk.Display.get_default()

                if display is None:
                    logger.warning(
                        f'GTK{gtk_version} cannot access display (Gdk.Display.get_default() returned None). '
                        'Falling back to CLI mode.'
                    )
                    gtk_available = False
                else:
                    logger.info(
                        f'GTK{gtk_version} display check passed, proceeding with GUI initialization'
                    )
                    logger.debug(
                        'GTK display name: %s',
                        display.get_name() if display else 'None',
                    )
            except Exception as e:
                logger.warning(
                    'GTK pre-check failed: %s. Falling back to CLI mode.',
                    e,
                    exc_info=True,
                )
                gtk_available = False

        # Create and run the Toga app - this should block until the app exits
        if gtk_available:
            logger.info('Creating Toga application...')
            try:
                from gui.server_gui_toga import SharlyChessServerToga

                app = SharlyChessServerToga(
                    debug=debug, profile=args.profile, port=port
                )
                logger.info(
                    'Toga application created successfully, starting main loop...'
                )
                app.main_loop()
                sys.exit(0)
            except RuntimeError as e:
                # Catch GTK display errors and fall back to CLI mode
                error_str = str(e)
                if (
                    'Cannot identify an active display' in error_str
                    or 'display' in error_str.lower()
                ):
                    logger.warning(
                        'GUI mode failed (display error): %s. Falling back to CLI mode.',
                        error_str,
                    )
                    # Log additional diagnostic information
                    import os

                    logger.debug(
                        'DISPLAY environment variable: %s', os.environ.get('DISPLAY')
                    )
                    logger.debug(
                        'GDK_BACKEND environment variable: %s',
                        os.environ.get('GDK_BACKEND'),
                    )
                    logger.debug(
                        'LD_LIBRARY_PATH: %s',
                        os.environ.get('LD_LIBRARY_PATH', '')[:200],
                    )
                    logger.info(
                        'To use GUI mode, ensure DISPLAY is set and X11 is accessible. '
                        'You can also use --cli to force CLI mode.'
                    )
                    # Fall through to CLI mode below
                else:
                    raise
            except Exception as e:
                # Log any other GUI initialization errors for debugging
                logger.exception(
                    'GUI initialization failed with unexpected error: %s',
                    e,
                )
                raise

    # Original console mode
    # There is no window here to set the settings that have not been set, which
    # the defaults stand in for (the command line has been applied above).
    from common.i18n import DEFAULT_LOCALE

    if SharlyChessConfig().force_edit:
        apply_settings(DEFAULT_LOCALE, SharlyChessConfig.default_federation)

    try:
        se: ServerEngine = ServerEngine(debug=debug, profile=args.profile, port=port)
        asyncio.run(se.serve())
    except KeyboardInterrupt:
        pass

except Exception:
    import traceback

    message = traceback.format_exc()
    try:
        from common.logger import get_logger

        logger = get_logger()
        logger.exception(message)
    except Exception:
        pass

    test_env = os.getenv('TEST_ENV') == 'true'
    if test_env:
        sys.exit(1)

    if sys.platform == 'win32':
        base_dir = Path(sys.argv[0]).resolve().parent
        if not os.access(base_dir, os.W_OK):
            message = (
                f'Write permission is missing from [{base_dir.absolute()}].\n'
                'Check the permissions of the directory then try again.'
            )

    show_startup_dialog('Sharly Chess startup error', message)
