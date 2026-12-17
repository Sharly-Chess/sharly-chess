"""The state of the tournaments of an event on Chess-Results.com, checked when
the Chess-Results.com window opens and before acting on them.

A tournament found deleted, or whose number Chess-Results.com gave to someone
else's tournament, is forgotten at once, so that its links no longer lead
there and an upload by hand creates a new tournament. The other states are kept
in memory for a while, for the window to show.
"""

import time
from threading import Lock, Thread
from typing import ClassVar

from common.i18n import set_locale
from common.logger import get_logger
from common.sharly_chess_config import SharlyChessConfig
from data.event import Event
from data.loader import EventLoader
from data.tournament import Tournament
from plugins.chess_results.chess_results_check import CRTournamentState, check
from plugins.chess_results.utils import CRUtils

logger = get_logger()

CHECKED_WS_EVENT = 'chess-results-checked'


class CRChecks:
    #: How long a state is trusted, in seconds.
    MAX_AGE = 600

    _states: ClassVar[dict[str, tuple[str, CRTournamentState, float]]] = {}
    _running: ClassVar[set[str]] = set()
    _lock: ClassVar[Lock] = Lock()

    @staticmethod
    def _key(tournament: Tournament) -> str:
        return f'{tournament.event.uniq_id}:{tournament.id}'

    @staticmethod
    def checkable(tournament: Tournament) -> bool:
        """Whether Chess-Results.com is asked about the tournament: once it
        was uploaded under the creator ID kept, so that a number not yet
        uploaded, or attached by hand under a creator ID not confirmed yet, is
        never taken for a deleted tournament."""
        plugin_data = CRUtils.get_tournament_plugin_data(tournament)
        return bool(
            plugin_data.tnr
            and plugin_data.creator_id
            and plugin_data.last_upload_at
            and not plugin_data.attached_unconfirmed
        )

    @classmethod
    def state(cls, tournament: Tournament) -> CRTournamentState | None:
        """The state last found for the tournament, while still fresh."""
        tnr = CRUtils.get_tournament_plugin_data(tournament).tnr
        with cls._lock:
            found = cls._states.get(cls._key(tournament))
        if not found or found[0] != tnr or time.monotonic() - found[2] > cls.MAX_AGE:
            return None
        return found[1]

    @classmethod
    def check(cls, tournament: Tournament) -> CRTournamentState:
        """Asks Chess-Results.com about the tournament now, and forgets it if
        it is gone."""
        plugin_data = CRUtils.get_tournament_plugin_data(tournament)
        if not plugin_data.tnr or not plugin_data.creator_id:
            return CRTournamentState.UNKNOWN
        tnr = plugin_data.tnr
        state = check(tnr, plugin_data.creator_id)
        if state.gone and cls.checkable(tournament):
            logger.info(
                'Tournament %s (%s) is %s on Chess-Results.com: forgotten.',
                tnr,
                tournament.name,
                state,
            )
            CRUtils.forget_tournament(tournament, deleted=True)
        with cls._lock:
            cls._states[cls._key(tournament)] = (tnr, state, time.monotonic())
        return state

    @classmethod
    def check_event_in_background(cls, event: Event) -> None:
        """Checks the tournaments of the event not checked lately, then has
        the Chess-Results.com window drawn again."""
        from plugins.chess_results.chess_results_background_uploader import (
            CRBackgroundUploader,
        )

        due = [
            tournament.id
            for tournament in event.tournaments
            if cls.checkable(tournament)
            and cls.state(tournament) is None
            and not CRBackgroundUploader.is_upload_ongoing(tournament)
        ]
        with cls._lock:
            if not due or event.uniq_id in cls._running:
                return
            cls._running.add(event.uniq_id)
        event_uniq_id = event.uniq_id

        def _run() -> None:
            set_locale(SharlyChessConfig().locale)
            try:
                loaded = EventLoader().load_event(event_uniq_id, public_view=True)
                for tournament_id in due:
                    tournament = loaded.tournaments_by_id.get(tournament_id)
                    if tournament and cls.checkable(tournament):
                        cls.check(tournament)
            except Exception as e:
                logger.exception(
                    'The tournaments of [%s] could not be checked: %s',
                    event_uniq_id,
                    e,
                )
            finally:
                with cls._lock:
                    cls._running.discard(event_uniq_id)
                cls._publish()

        Thread(target=_run, daemon=True).start()

    @staticmethod
    def _publish() -> None:
        from web.channels import channels_plugin

        if channels_plugin and channels_plugin._pub_queue is not None:
            channels_plugin.publish({'event': CHECKED_WS_EVENT, 'data': ''}, ['ws'])
