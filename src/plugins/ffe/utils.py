import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from functools import partial
from typing import Self, Any, TYPE_CHECKING

from text_unidecode import unidecode

from common.i18n import _, pgettext
from data.account import Account
from data.event import Event
from data.player import Player
from data.tournament import Tournament
from data.tournament_period import TournamentPeriod
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredPlayer
from database.sqlite.sqlite_database import SQLiteDatabase
from plugins.ffe import PLUGIN_NAME, NATIONAL_SOURCE_ID
from plugins.ffe.ffe_upload_status import (
    FFEUploadStatus,
    NeverUploadedFFEUploadStatus,
    FailureFFEUploadStatus,
    NetworkFailureFFEUploadStatus,
    UnexpectedFailureFFEUploadStatus,
    FinishedFFEUploadStatus,
    ModifiedFFEUploadStatus,
    UpToDateFFEUploadStatus,
    OngoingFFEUploadStatus,
    PendingFFEUploadStatus,
    NotConfiguredFFEUploadStatus,
    IncompatibleFFEUploadStatus,
    NotReachableFFEUploadStatus,
    AuthFailureFFEUploadStatus,
    FinishedFailureFFEUploadStatus,
    PapiConversionFailureFFEUploadStatus,
    GroupNotFoundFFEUploadStatus,
    OverwriteNotConfirmedFFEUploadStatus,
    RejectedFFEUploadStatus,
)
from plugins.utils import PluginUtils, PluginData, AccountPluginData
from utils import Utils
from utils.date_time import format_datetime
from utils.entity import EntityManager

if TYPE_CHECKING:
    from data.pairings.systems import PairingSystem
    from data.rule_sets.rule_sets import RuleSet
from utils.enum import Cadence, FideArbiterTitle, FormAction, PlayerRatingType
from utils.types import PlayerRating, RatingOrigin
from web.controllers.base_controller import WebContext

get_data = partial(PluginUtils.get_plugin_data, PLUGIN_NAME)

FfeNameKey = tuple[str, str, date | int]
"""Last name, first name and date or year of birth of a player."""

FFE_NAME_LENGTH: int = 20
"""The FFE database cuts the last and first names longer than this."""


def ffe_name(name: str) -> str:
    """The name as the FFE database holds it."""
    ascii_name: str = unidecode(name)
    return ascii_name.upper().strip()[:FFE_NAME_LENGTH].rstrip()


def ffe_name_key(last_name: str, first_name: str, birth: date | int) -> FfeNameKey:
    return ffe_name(last_name), ffe_name(first_name), birth


FFE_ABBREVIATION_MIN_LENGTH: int = 3
"""The shortest start of a name abbreviated with a dot that tells it apart
from the other names it starts."""


def ffe_name_abbreviation(held_name: str) -> str | None:
    """The start the FFE database kept of a name it abbreviated with a dot,
    as the old records and the patronymics are."""
    if len(held_name) > FFE_ABBREVIATION_MIN_LENGTH and held_name.endswith('.'):
        return held_name[:-1]
    return None


def ffe_held_name_matches(held_name: str, name: str) -> bool:
    """Whether the FFE database holds the name as *held_name*: whole, cut or
    abbreviated."""
    held_name, name = ffe_name(held_name), ffe_name(name)
    if held_name == name:
        return True
    abbreviation = ffe_name_abbreviation(held_name)
    return abbreviation is not None and name.startswith(abbreviation)


def ffe_name_key_matches(name_key: FfeNameKey, stored_player: StoredPlayer) -> bool:
    """Whether the player of the FFE database has the name key."""
    last_name, first_name, birth = name_key
    date_of_birth = stored_player.date_of_birth
    if not stored_player.first_name or not date_of_birth:
        return False
    if birth != (date_of_birth if isinstance(birth, date) else date_of_birth.year):
        return False
    return ffe_held_name_matches(
        stored_player.last_name, last_name
    ) and ffe_held_name_matches(stored_player.first_name, first_name)


FFE_ABBREVIATED_NAME_MIN_LENGTH: int = 12
"""The length of the shortest names the old records abbreviated with a dot,
which a shorter search cannot run past."""


def ffe_cut_name_matches(
    held_name: str, word: str, min_tail_length: int, at_length: bool, abbreviated: bool
) -> bool:
    """Whether a searched word runs past the end of a name the FFE database
    cut, at its length (only when *at_length*) or with a dot (only when
    *abbreviated*): the name ends with the start of the word after a space or
    a hyphen, or the word starts with the whole name. A tail shorter than
    *min_tail_length* starts too many words to tell them apart, and an
    abbreviation needs `FFE_ABBREVIATION_MIN_LENGTH` letters, the titles (Dr.,
    Jr.) and the initials ending in a dot as well."""
    held_name, word = held_name.upper(), word.upper()
    if at_length and len(held_name) == FFE_NAME_LENGTH:
        start = held_name
    elif abbreviated and held_name.endswith('.'):
        start, min_tail_length = held_name[:-1], FFE_ABBREVIATION_MIN_LENGTH
    else:
        return False
    if len(start) >= min_tail_length and word.startswith(start):
        return True
    for separator in (' ', '-'):
        if separator in start:
            tail = start.rsplit(separator, 1)[1]
            if len(tail) >= min_tail_length and word.startswith(tail):
                return True
    return False


def ffe_database_name_keys(stored_player: StoredPlayer) -> set[FfeNameKey]:
    """The name keys of a player of the FFE database, by date and by year of
    birth."""
    first_name = stored_player.first_name
    date_of_birth = stored_player.date_of_birth
    if not first_name or not date_of_birth:
        return set()
    return {
        ffe_name_key(stored_player.last_name, first_name, date_of_birth),
        ffe_name_key(stored_player.last_name, first_name, date_of_birth.year),
    }


def ffe_list_ratings(
    ratings: dict[Cadence, tuple[int | None, PlayerRatingType]],
    origin: RatingOrigin | None,
) -> dict[int, dict[str, Any]]:
    """The ratings of a player of the FFE list, each typed F, N or E. The
    estimates are those typed E, and those of the published file typed N,
    which only their value tells apart from a national rating (see
    `ffe_estimate_rating`). The FFE's Papi database, which Chess-Event
    reads, types its rapid and blitz estimates N in the same way."""
    return {
        tournament_rating.value: (
            ffe_estimate_rating(value, tournament_rating)
            if value is not None
            and (
                rating_type == PlayerRatingType.ESTIMATED
                or (rating_type == PlayerRatingType.NATIONAL and is_ffe_estimate(value))
            )
            else PlayerRating.from_type(value, rating_type, origin)
        ).stored_value
        for tournament_rating, (value, rating_type) in ratings.items()
    }


#: The FFE estimates by age of the younger categories, by cadence, which a
#: list may still give a player who has since moved up a category.
FFE_OUTGROWN_ESTIMATES: dict[Cadence, frozenset[int]] = {
    Cadence.STANDARD: frozenset({1299}),
    Cadence.RAPID: frozenset({799, 999}),
    Cadence.BLITZ: frozenset({799, 999}),
}


def ffe_estimate_rating(value: int, cadence: Cadence) -> PlayerRating:
    """The rating an FFE estimate stands for. The FFE gives an unrated
    player the estimate of their category, the estimate their club asked
    for and the FFE accepted, or 1399 at a cadence where they lost a FIDE
    rating; once published, that estimate is the official one. It is kept
    as a typed value, but for an estimate of a younger category, which may
    be one the player outgrew: the plugin then prescribes the estimate of
    their category."""
    if value in FFE_OUTGROWN_ESTIMATES[cadence]:
        return PlayerRating()
    return PlayerRating(manual=value)


def is_ffe_estimate(value: int) -> bool:
    """Whether *value* has the shape of an FFE estimate, which goes by
    steps of 50 ending in 49 or 99; an FFE rating ends in 0."""
    return value % 50 == 49


FFE_UPLOAD_DELAY = 3
#: The delays, in minutes, of the new attempts made after a failed upload.
FFE_UPLOAD_RETRY_DELAYS: tuple[int, ...] = (1, 5, 15)
FFE_EPOCH = datetime(2000, 1, 1)

# The FFE league names.
FFE_LEAGUES: dict[str, str] = {
    'ARA': 'Auvergne-Rhône-Alpes',
    'BFC': 'Bourgogne-Franche-Comté',
    'BRE': 'Bretagne',
    'CRS': 'Corse',
    'CVL': 'Centre-Val de Loire',
    'EST': 'Grand-Est',
    'GUA': 'Guadeloupe',
    'GUY': 'Guyane',
    'HDF': 'Hauts-de-France',
    'IDF': 'Île-de-France',
    'MAR': 'Martinique',
    'NAQ': 'Nouvelle-Aquitaine',
    'NCA': 'Nouvelle-Calédonie',
    'NOR': 'Normandie',
    'OCC': 'Occitanie',
    'PAC': "Provence-Alpes-Côte d'azur",
    'PDL': 'Pays de la Loire',
    'POL': 'Saint-Pierre-et-Miquelon',
    'REU': 'Réunion',
}


def regional_league(league: str | None) -> str | None:
    """The regional league code `league` stands for, or None.

    FFE data holds values outside the regional leagues (e.g. "EXP"), which
    Sharly-Chess.com does not know.
    """
    if not league:
        return None
    code = league.strip().upper()
    return code if code in FFE_LEAGUES else None


class FFEUtils:
    @staticmethod
    def system_supports_ffe_transfer(
        event: Event, pairing_system: PairingSystem
    ) -> bool:
        """Whether the Papi upload (and its fields) is offered for a
        tournament of ``event`` paired with this system: it needs a
        game-point score, and every tournament of a team event is sent
        through the site's team module instead. A Scheveningen still
        exports a Papi file by hand — that export has its own rules."""
        if not pairing_system.uses_result_points:
            return False
        return not event.is_team_event

    @staticmethod
    def rule_set_team_competition_id(rule_set: RuleSet | None) -> int | None:
        """The FFE team-module competition of *rule_set*, ``None`` when it
        is not an FFE team competition."""
        from plugins.ffe.ffe_rule_sets import FfeTeamCompetitionRuleSet

        if not isinstance(rule_set, FfeTeamCompetitionRuleSet):
            return None
        return rule_set.ffe_competition_id()

    @classmethod
    def team_competition_id(cls, tournament: Tournament) -> int | None:
        """The FFE team-module competition this tournament is sent to:
        the one its rule set names, else the one chosen in the form."""
        if not cls.supports_team_transfer(tournament):
            return None
        return (
            cls.rule_set_team_competition_id(tournament.rule_set)
            or cls.get_tournament_plugin_data(tournament).team_competition_id
        )

    @staticmethod
    def supports_team_transfer(tournament: Tournament) -> bool:
        """Whether the tournament is sent through the site's team module
        (match reports, one per round and pair of teams) rather than as
        a Papi file: every tournament of a team event is."""
        return tournament.event.is_team_event

    @classmethod
    def supports_auto_upload(cls, tournament: Tournament) -> bool:
        """Whether the tournament may be sent on its own as it changes. A
        team competition is not: its upload rewrites the whole group on
        the site, so it is only sent when the arbiter asks."""
        return not cls.supports_team_transfer(tournament)

    @classmethod
    def team_group_key(cls, tournament: Tournament) -> str | None:
        """The competition, division and group the match reports go to,
        as one value, or None when they are not all named."""
        pd = cls.get_tournament_plugin_data(tournament)
        competition_id = cls.team_competition_id(tournament)
        if not competition_id or not pd.team_division_id or not pd.team_group_id:
            return None
        return f'{competition_id}/{pd.team_division_id}/{pd.team_group_id}'

    @staticmethod
    def supports_ffe_transfer(tournament: Tournament) -> bool:
        """Whether the FFE-site transfer is offered for this tournament —
        see :meth:`system_supports_ffe_transfer` and
        :meth:`supports_team_transfer`."""
        return FFEUtils.system_supports_ffe_transfer(
            tournament.event, tournament.pairing_system
        ) or FFEUtils.supports_team_transfer(tournament)

    @staticmethod
    def event_supports_ffe_transfer(event: Event) -> bool:
        """Whether any tournament of the event offers the FFE-site transfer
        — the test for the event-level transfer entry."""
        if not event.is_team_event:
            return True
        return any(
            FFEUtils.supports_ffe_transfer(tournament)
            for tournament in event.tournaments
        )

    @classmethod
    def team_transfer_configured(cls, tournament: Tournament) -> bool:
        """Whether the tournament names the group its match reports go
        to, and the account that may write them. The competition comes
        from the rule set when it names one, so it need not be stored."""
        pd = cls.get_tournament_plugin_data(tournament)
        return bool(
            pd.team_login
            and pd.team_password
            and pd.team_division_id
            and pd.team_group_id
            and cls.team_competition_id(tournament)
        )

    @classmethod
    def is_configured(cls, tournament: Tournament) -> bool:
        """Whether the tournament holds the credentials its transfer needs."""
        if cls.supports_team_transfer(tournament):
            return cls.team_transfer_configured(tournament)
        pd = cls.get_tournament_plugin_data(tournament)
        return bool(pd.ffe_id and pd.password)

    @staticmethod
    def get_event_plugin_data(event: Event) -> FfeEventPluginData:
        plugin_data = event.plugin_data[PLUGIN_NAME]
        assert isinstance(plugin_data, FfeEventPluginData)
        return plugin_data

    @staticmethod
    def get_tournament_plugin_data(tournament: Tournament) -> FfeTournamentPluginData:
        plugin_data = tournament.plugin_data[PLUGIN_NAME]
        assert isinstance(plugin_data, FfeTournamentPluginData)
        return plugin_data

    @staticmethod
    def get_period_own_plugin_data(
        period: TournamentPeriod,
    ) -> FfeTournamentPluginData:
        """What the period itself holds — its own registration and the
        outcome of its own uploads, with nothing borrowed from the
        tournament."""
        plugin_data = period.plugin_data[PLUGIN_NAME]
        assert isinstance(plugin_data, FfeTournamentPluginData)
        return plugin_data

    @staticmethod
    def get_period_plugin_data(period: TournamentPeriod) -> FfeTournamentPluginData:
        """What a rating period is submitted under.

        Each period has its own homologation number; the first period
        is submitted under the tournament's own, which is also where the
        whole tournament is published for the players. A later period
        with no registration of its own falls back to it too, so that a
        tournament nobody has cut up yet still uploads."""
        if period.first_round > 1:
            plugin_data = FFEUtils.get_period_own_plugin_data(period)
            if plugin_data.ffe_id:
                return plugin_data
        return FFEUtils.get_tournament_plugin_data(period.tournament)

    @staticmethod
    def get_player_plugin_data(player: Player) -> FfePlayerPluginData:
        plugin_data = player.plugin_data[PLUGIN_NAME]
        assert isinstance(plugin_data, FfePlayerPluginData)
        return plugin_data

    @staticmethod
    def get_account_plugin_data(account: Account) -> FfeAccountPluginData:
        plugin_data = account.plugin_data[PLUGIN_NAME]
        assert isinstance(plugin_data, FfeAccountPluginData)
        return plugin_data

    @classmethod
    def arbiter_qualification(cls, account: Account) -> str:
        """The national and international titles of an arbiter, as written on the
        FFE documents."""
        plugin_data = cls.get_account_plugin_data(account)
        items: list[str] = []
        if plugin_data.ffe_arbiter_title != FFEArbiterTitle.NONE:
            items.append(plugin_data.ffe_arbiter_title.short_name)
        if account.fide_arbiter_title in (
            FideArbiterTitle.FIDE,
            FideArbiterTitle.INTERNATIONAL,
        ):
            items.append(account.fide_arbiter_title.short_name)
        return ', '.join(items)

    @classmethod
    def upload_unavailable_message(cls, tournament: Tournament) -> str | None:
        """Why the tournament's data cannot be sent to the FFE website,
        credentials aside — what the transfer it uses cannot carry."""
        if cls.supports_team_transfer(tournament):
            from plugins.ffe.ffe_team_session import FFETeamSession

            return FFETeamSession.upload_unavailable_message(tournament)
        from plugins.ffe.papi_converter import PapiConverter

        return PapiConverter.papi_export_unavailable_message(tournament)

    @classmethod
    def ffe_actions_unavailable_message(cls, tournament: Tournament) -> str | None:
        pd = cls.get_tournament_plugin_data(tournament)
        if cls.supports_team_transfer(tournament):
            if not cls.team_transfer_configured(tournament):
                return _(
                    'FFE group account, competition, division or group not defined.'
                )
        elif not pd.ffe_id and not pd.password:
            return _('FFE certification number and password not defined.')
        elif not pd.ffe_id:
            return _('FFE certification number not defined.')
        elif not pd.password:
            return _('FFE password not defined.')
        return cls.upload_unavailable_message(tournament)

    @staticmethod
    def update_tournament_plugin_data(
        tournament: Tournament,
        plugin_data: FfeTournamentPluginData,
    ) -> None:
        tournament.stored_tournament.plugin_data[PLUGIN_NAME] = (
            plugin_data.to_stored_value()
        )
        tournament.plugin_data[PLUGIN_NAME] = plugin_data
        with EventDatabase(tournament.event.uniq_id, write=True) as database:
            database.execute(
                'UPDATE tournament SET plugin_data = '
                f"json_set(plugin_data,'$.{PLUGIN_NAME}', json(?)) WHERE id = ?",
                (json.dumps(plugin_data.to_stored_value()), tournament.id),
            )

    @staticmethod
    def update_event_plugin_data(
        event: Event,
        plugin_data: FfeEventPluginData,
    ) -> None:
        event.stored_event.plugin_data[PLUGIN_NAME] = plugin_data.to_stored_value()
        event.plugin_data[PLUGIN_NAME] = plugin_data
        with EventDatabase(event.uniq_id, True) as database:
            database.execute(
                'UPDATE info SET plugin_data = '
                f"json_set(plugin_data,'$.{PLUGIN_NAME}', json(?))",
                (json.dumps(plugin_data.to_stored_value()),),
            )

    @classmethod
    def tournament_url(cls, ffe_id: int) -> str:
        return f'https://echecs.asso.fr/FicheTournoi.aspx?Ref={ffe_id}'

    @classmethod
    def player_url(cls, ffe_id: int) -> str:
        return f'https://echecs.asso.fr/FicheJoueur.aspx?Id={ffe_id}'

    @classmethod
    def team_group_url(cls, tournament: Tournament) -> str | None:
        """The group's page in the site's team module (admin side, the
        group account must be logged in)."""
        from plugins.ffe.ffe_session import FFE_ADMIN_URL

        pd = cls.get_tournament_plugin_data(tournament)
        competition_id = cls.team_competition_id(tournament)
        if not competition_id or not pd.team_division_id or not pd.team_group_id:
            return None
        return (
            f'{FFE_ADMIN_URL}/Equipes.aspx?C={competition_id}'
            f'&D={pd.team_division_id}&G={pd.team_group_id}'
        )

    @classmethod
    def licence_number(cls, player: Player) -> str | None:
        """The FFE licence number of a player, carried as their national
        id. Players who register online type theirs in freely: None when
        what they gave is not a well-formed licence number."""
        if player.national_source != NATIONAL_SOURCE_ID:
            return None
        licence_number = (player.national_id or '').strip().upper()
        if not PlayerFFELicence.validate(licence_number):
            return None
        return licence_number

    @classmethod
    def count_licensed_players_without_date_of_birth(
        cls, players: Iterable[Player]
    ) -> int:
        """The players the FFE database gives a date of birth to, while
        they only have a year of birth (as Sharly-Chess.com registrations
        give) or none: the FFE rejects the files with wrong dates of birth.
        The players without a licence number are not in the FFE database."""
        return sum(
            1
            for player in players
            if not player.date_of_birth and cls.licence_number(player)
        )

    @classmethod
    def licence(cls, player: Player) -> PlayerFFELicence:
        """The licence of a player: a licence type without a licence
        number means none."""
        if not cls.licence_number(player):
            return PlayerFFELicence.NONE
        return cls.get_player_plugin_data(player).ffe_licence

    @classmethod
    def resolve_tournament_upload_statuses(
        cls, tournament: Tournament
    ) -> list[FFEUploadStatus]:
        from plugins.ffe.ffe_background_uploader import FfeBackgroundUploader

        plugin_data = cls.get_tournament_plugin_data(tournament)

        if not cls.is_configured(tournament):
            return [NotConfiguredFFEUploadStatus()]

        statuses: list[FFEUploadStatus] = []

        # Last upload failure
        if plugin_data.upload_failure_id:
            status = FFEUploadFailureStatusManager().get_object(
                plugin_data.upload_failure_id
            )
            statuses.append(status)

        if cls.upload_unavailable_message(tournament):
            statuses.append(IncompatibleFFEUploadStatus())

        is_modified = FfeBackgroundUploader.ffe_upload_needed(tournament)
        # Current data status
        if not plugin_data.last_upload_at:
            statuses.append(NeverUploadedFFEUploadStatus())
        elif is_modified:
            statuses.append(ModifiedFFEUploadStatus())
        else:
            statuses.append(UpToDateFFEUploadStatus())

        # Next upload status
        if FfeBackgroundUploader.is_upload_ongoing(tournament):
            statuses.append(OngoingFFEUploadStatus())
        elif FfeBackgroundUploader.is_upload_queued(tournament) or (
            FfeBackgroundUploader.is_upload_scheduled(tournament) and is_modified
        ):
            statuses.append(PendingFFEUploadStatus())
        return statuses

    @classmethod
    def resolve_period_upload_statuses(
        cls, period: TournamentPeriod
    ) -> list[FFEUploadStatus]:
        """How the submission of one period stands.

        A period is submitted under its own registration, so it answers
        for its own upload: whether it has been sent, how it went, and
        whether the results have moved since.

        Only the period being played is asked the last question. Once
        the tournament has moved on, the period is submitted and the
        federation closes its registration, so what the rounds after it
        do cannot be sent there anyway — it reads as finished.

        What moved is read from the tournament's own timestamps, which
        say when a result, a player or a pairing last changed but not in
        which round — so a change anywhere marks the period being
        played. That errs towards sending it again, which costs nothing,
        rather than leaving a stale one looking current."""
        from plugins.ffe.ffe_background_uploader import FfeBackgroundUploader

        # What the period itself holds: borrowing the tournament's would
        # report its upload as this period's.
        plugin_data = cls.get_period_own_plugin_data(period)
        if not plugin_data.ffe_id or not plugin_data.password:
            return [NotConfiguredFFEUploadStatus()]
        statuses: list[FFEUploadStatus] = []
        if plugin_data.upload_failure_id:
            statuses.append(
                FFEUploadFailureStatusManager().get_object(
                    plugin_data.upload_failure_id
                )
            )
        if not plugin_data.last_upload_at:
            # Said of a period already behind as much as of the one being
            # played: a period nobody submitted is the arbiter's problem
            # whether or not its rounds are over.
            statuses.append(NeverUploadedFFEUploadStatus())
        elif period.index < period.tournament.current_period.index:
            statuses.append(FinishedFFEUploadStatus())
        elif Utils.tournament_results_modified_since(
            period.tournament, plugin_data.last_upload_at
        ):
            statuses.append(ModifiedFFEUploadStatus())
        else:
            statuses.append(UpToDateFFEUploadStatus())
        if FfeBackgroundUploader.is_period_upload_ongoing(period):
            statuses.append(OngoingFFEUploadStatus())
        elif FfeBackgroundUploader.is_period_upload_pending(period):
            statuses.append(PendingFFEUploadStatus())
        return statuses


class FFEUploadFailureStatusManager(EntityManager[FailureFFEUploadStatus]):
    def entity_types(self) -> list[type[FailureFFEUploadStatus]]:
        return [
            NetworkFailureFFEUploadStatus,
            UnexpectedFailureFFEUploadStatus,
            NotReachableFFEUploadStatus,
            AuthFailureFFEUploadStatus,
            FinishedFailureFFEUploadStatus,
            PapiConversionFailureFFEUploadStatus,
            GroupNotFoundFFEUploadStatus,
            OverwriteNotConfirmedFFEUploadStatus,
            RejectedFFEUploadStatus,
        ]


class PlayerFFELicence(StrEnum):
    NONE = ''
    N = 'N'
    B = 'B'
    A = 'A'

    @property
    def name(self) -> str:
        match self:
            case PlayerFFELicence.NONE:
                return _('No FFE Licence')
            case PlayerFFELicence.N:
                return _('Expired FFE licence')
            case PlayerFFELicence.B:
                return _('FFE licence B (leisure)')
            case PlayerFFELicence.A:
                return _('FFE licence A (competition)')
            case _:
                raise ValueError(f'Unknown value: {self}')

    @property
    def compact_name(self) -> str:
        match self:
            case PlayerFFELicence.NONE:
                return pgettext('FFE licence', 'None')
            case PlayerFFELicence.N:
                return pgettext('FFE licence', 'N - Expired')
            case PlayerFFELicence.A:
                return pgettext('FFE licence', 'A - Competition')
            case PlayerFFELicence.B:
                return pgettext('FFE licence', 'B - Leisure')
            case _:
                raise ValueError(f'Unknown value: {self}')

    @property
    def short_name(self) -> str:
        if self == PlayerFFELicence.NONE:
            return '-'
        return self.value

    @staticmethod
    def validate(string: str) -> bool:
        """Returns True if the string is a correct licence number."""
        return bool(re.match(r'^[A-Z][A-Z\d]\d{4}$', string))

    @property
    def sort_index(self) -> int:
        return _LICENCE_SORT_INDEX[self]


_LICENCE_SORT_INDEX = {
    PlayerFFELicence.NONE: 0,
    PlayerFFELicence.N: 1,
    PlayerFFELicence.B: 2,
    PlayerFFELicence.A: 3,
}


class FFEArbiterTitle(StrEnum):
    NONE = ''
    AFJ = 'AFJ'
    AFM = 'AFM'
    AFC = 'AFC'
    AFO = 'AFO'

    @property
    def name(self) -> str:
        match self:
            case FFEArbiterTitle.NONE:
                return '-'
            case FFEArbiterTitle.AFJ:
                return _('Young Arbiter')
            case FFEArbiterTitle.AFM:
                return _('Match Arbiter')
            case FFEArbiterTitle.AFC:
                return _('Club Arbiter')
            case FFEArbiterTitle.AFO:
                return _('Open Arbiter')
            case _:
                raise ValueError(f'Unknown value: {self}')

    @property
    def short_name(self) -> str:
        return self.value


@dataclass
class FfeEventPluginData(PluginData):
    leave_fixed_board_holes: bool = True

    @classmethod
    def from_stored_value(cls, stored_value: dict[str, Any]) -> Self:
        return cls(
            leave_fixed_board_holes=stored_value.get('leave_fixed_board_holes', True),
        )

    def to_stored_value(self) -> dict[str, Any]:
        return {
            'leave_fixed_board_holes': self.leave_fixed_board_holes,
        }

    @classmethod
    def from_form_data(
        cls,
        data: dict[str, str],
        previous_object: Self | None = None,
        action: str | None = None,
    ) -> Self:
        if 'ffe_event_fields' in data:
            leave_fixed_board_holes = WebContext.form_data_to_bool(
                data, 'ffe_leave_fixed_board_holes'
            )
        elif previous_object is not None:
            leave_fixed_board_holes = previous_object.leave_fixed_board_holes
        else:
            leave_fixed_board_holes = True
        return cls(leave_fixed_board_holes=leave_fixed_board_holes)

    def to_form_data(self, action: str | None = None) -> dict[str, str]:
        return WebContext.values_dict_to_form_data(
            {
                'ffe_leave_fixed_board_holes': self.leave_fixed_board_holes,
            }
        )


@dataclass
class FfeTournamentPluginData(PluginData):
    ffe_id: int | None = None
    password: str | None = None
    # Team competitions are sent through the site's team module, with a
    # group account rather than a tournament certification number.
    team_login: str | None = None
    team_password: str | None = None
    team_competition_id: int | None = None
    team_competition_name: str | None = None
    team_division_id: int | None = None
    team_division_name: str | None = None
    team_group_id: int | None = None
    team_group_name: str | None = None
    # The group (see FFEUtils.team_group_key) the match reports last went
    # to: a group the tournament has already been sent to is its own.
    team_uploaded_group: str | None = None
    auto_upload: bool = True
    last_upload_at: datetime | None = None
    last_upload_attempt_at: datetime | None = None
    upload_failure_id: str | None = None
    # What the site or the upload said, when the failure has a text.
    upload_failure_message: str | None = None

    @property
    def last_upload_at_str(self) -> str:
        if not self.last_upload_at:
            return '-'
        return format_datetime(self.last_upload_at)

    @classmethod
    def from_stored_value(cls, stored_value: dict[str, Any]) -> Self:
        return cls(
            ffe_id=stored_value.get('ffe_id'),
            password=stored_value.get('password'),
            team_login=stored_value.get('team_login'),
            team_password=stored_value.get('team_password'),
            team_competition_id=stored_value.get('team_competition_id'),
            team_competition_name=stored_value.get('team_competition_name'),
            team_division_id=stored_value.get('team_division_id'),
            team_division_name=stored_value.get('team_division_name'),
            team_group_id=stored_value.get('team_group_id'),
            team_group_name=stored_value.get('team_group_name'),
            team_uploaded_group=stored_value.get('team_uploaded_group'),
            auto_upload=stored_value.get('auto_upload', True),
            last_upload_at=SQLiteDatabase.load_optional_timestamp_from_database_field(
                stored_value.get('last_upload')
            ),
            last_upload_attempt_at=SQLiteDatabase.load_optional_timestamp_from_database_field(
                stored_value.get('last_upload_attempt_at')
            ),
            upload_failure_id=stored_value.get('upload_failure_id'),
            upload_failure_message=stored_value.get('upload_failure_message'),
        )

    def to_stored_value(self) -> dict[str, Any]:
        return {
            'ffe_id': self.ffe_id,
            'password': self.password,
            'team_login': self.team_login,
            'team_password': self.team_password,
            'team_competition_id': self.team_competition_id,
            'team_competition_name': self.team_competition_name,
            'team_division_id': self.team_division_id,
            'team_division_name': self.team_division_name,
            'team_group_id': self.team_group_id,
            'team_group_name': self.team_group_name,
            'team_uploaded_group': self.team_uploaded_group,
            'auto_upload': self.auto_upload,
            'last_upload': SQLiteDatabase.dump_optional_datetime_to_timestamp_field(
                self.last_upload_at
            ),
            'last_upload_attempt_at': SQLiteDatabase.dump_optional_datetime_to_timestamp_field(
                self.last_upload_attempt_at
            ),
            'upload_failure_id': self.upload_failure_id,
            'upload_failure_message': self.upload_failure_message,
        }

    @classmethod
    def from_form_data(
        cls,
        data: dict[str, str],
        previous_object: Self | None = None,
        action: str | None = None,
    ) -> Self:
        plugin_data = cls(
            ffe_id=WebContext.form_data_to_int(data, 'ffe_id'),
            password=WebContext.form_data_to_str(data, 'ffe_password'),
            team_login=WebContext.form_data_to_str(data, 'ffe_team_login'),
            team_password=WebContext.form_data_to_str(data, 'ffe_team_password'),
        )
        # The competition, division and group selects carry ``id|name``:
        # the name is what the arbiter sees afterwards, the id what the
        # upload uses.
        plugin_data.team_competition_id, plugin_data.team_competition_name = (
            cls._split_site_choice(
                WebContext.form_data_to_str(data, 'ffe_team_competition')
            )
        )
        plugin_data.team_division_id, plugin_data.team_division_name = (
            cls._split_site_choice(
                WebContext.form_data_to_str(data, 'ffe_team_division')
            )
        )
        plugin_data.team_group_id, plugin_data.team_group_name = cls._split_site_choice(
            WebContext.form_data_to_str(data, 'ffe_team_group')
        )
        if previous_object:
            if action != 'clone' and (
                (plugin_data.ffe_id and plugin_data.password)
                or plugin_data.team_place_configured
            ):
                plugin_data.last_upload_at = previous_object.last_upload_at
                plugin_data.last_upload_attempt_at = (
                    previous_object.last_upload_attempt_at
                )
                plugin_data.upload_failure_id = previous_object.upload_failure_id
                plugin_data.upload_failure_message = (
                    previous_object.upload_failure_message
                )
                plugin_data.team_uploaded_group = previous_object.team_uploaded_group
            plugin_data.auto_upload = previous_object.auto_upload
        return plugin_data

    def to_form_data(self, action: str | None = None) -> dict[str, str]:
        return WebContext.values_dict_to_form_data(
            {
                'ffe_id': self.ffe_id if action != 'clone' else '',
                'ffe_password': self.password if action != 'clone' else '',
                'ffe_team_login': self.team_login if action != 'clone' else '',
                'ffe_team_password': self.team_password if action != 'clone' else '',
                'ffe_team_competition': self.site_choice(
                    self.team_competition_id, self.team_competition_name
                ),
                'ffe_team_division': self.site_choice(
                    self.team_division_id, self.team_division_name
                ),
                'ffe_team_group': self.site_choice(
                    self.team_group_id, self.team_group_name
                ),
            }
        )

    @staticmethod
    def site_choice(id_: int | None, name: str | None) -> str:
        """The ``id|name`` value of a site select option."""
        return f'{id_}|{name}' if id_ else ''

    @staticmethod
    def _split_site_choice(value: str | None) -> tuple[int | None, str | None]:
        if not value or '|' not in value:
            return None, None
        id_str, name = value.split('|', 1)
        try:
            return int(id_str), name
        except ValueError:
            return None, None

    @property
    def team_place_configured(self) -> bool:
        """Whether the group the match reports go to, and the account
        that may write them, are named. The competition is left out: a
        rule set that names one does not store it."""
        return bool(
            self.team_login
            and self.team_password
            and self.team_division_id
            and self.team_group_id
        )


@dataclass
class FfePlayerPluginData(PluginData):
    """The licence number of the player is their national id; the FFE id
    (the Ref of the FFE database) only keys the profile page."""

    ffe_licence: PlayerFFELicence
    league: str | None
    ffe_id: int | None = None

    @classmethod
    def from_stored_value(cls, stored_value: dict[str, Any]) -> Self:
        return cls(
            ffe_licence=PlayerFFELicence(
                stored_value.get('ffe_licence', PlayerFFELicence.NONE)
            ),
            league=stored_value.get('league'),
            ffe_id=stored_value.get('ffe_id'),
        )

    def to_stored_value(self) -> dict[str, Any]:
        return {
            'ffe_licence': self.ffe_licence.value,
            'league': self.league,
            'ffe_id': self.ffe_id,
        }

    @classmethod
    def from_form_data(
        cls,
        data: dict[str, str],
        previous_object: Self | None = None,
        action: str | None = None,
    ) -> Self:
        return cls(
            ffe_licence=PlayerFFELicence(
                WebContext.form_data_to_str(data, 'ffe_licence')
                or PlayerFFELicence.NONE
            ),
            league=WebContext.form_data_to_str(data, 'ffe_league'),
            ffe_id=WebContext.form_data_to_int(data, 'ffe_id'),
        )

    def to_form_data(self, action: str | None = None) -> dict[str, str]:
        if action == FormAction.REPLACE:
            return {}
        return WebContext.values_dict_to_form_data(
            {
                'ffe_licence': self.ffe_licence.value,
                'ffe_league': self.league,
                'ffe_id': self.ffe_id,
            }
        )


@dataclass
class FfeAccountPluginData(AccountPluginData):
    ffe_licence_number: str | None
    ffe_arbiter_title: FFEArbiterTitle

    @classmethod
    def from_stored_value(cls, stored_value: dict[str, Any]) -> Self:
        return cls(
            ffe_licence_number=stored_value.get('ffe_licence_number'),
            ffe_arbiter_title=FFEArbiterTitle(
                stored_value.get('ffe_arbiter_title', FFEArbiterTitle.NONE)
            ),
        )

    @classmethod
    def from_stored_player(cls, stored_player: StoredPlayer) -> Self:
        return cls(
            ffe_licence_number=stored_player.national_id
            if stored_player.national_source == NATIONAL_SOURCE_ID
            else None,
            ffe_arbiter_title=FFEArbiterTitle(
                stored_player.transient_arbiter_titles.get('ffe')
                or FFEArbiterTitle.NONE
            ),
        )

    def to_stored_value(self) -> dict[str, Any]:
        return {
            'ffe_arbiter_title': self.ffe_arbiter_title.value,
            'ffe_licence_number': self.ffe_licence_number,
        }

    @classmethod
    def from_form_data(
        cls,
        data: dict[str, str],
        previous_object: Self | None = None,
        action: str | None = None,
    ) -> Self:
        return cls(
            ffe_licence_number=WebContext.form_data_to_str(data, 'ffe_licence_number'),
            ffe_arbiter_title=FFEArbiterTitle(
                WebContext.form_data_to_str(data, 'ffe_arbiter_title')
                or FFEArbiterTitle.NONE
            ),
        )

    def to_form_data(self, action: str | None = None) -> dict[str, str]:
        return WebContext.values_dict_to_form_data(
            {
                'ffe_licence_number': self.ffe_licence_number,
                'ffe_arbiter_title': self.ffe_arbiter_title.value,
            }
        )
