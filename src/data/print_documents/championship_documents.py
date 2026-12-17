"""The documents of the championships an event counts for, printed from the
event."""

from abc import ABC, abstractmethod
from functools import cached_property
from types import UnionType
from typing import TYPE_CHECKING, Any, override

from markupsafe import Markup

from common.exception import OptionError
from common.i18n import _
from data.print_documents.documents import PrintDocument
from data.print_documents.options import PrintOption

if TYPE_CHECKING:
    from data.championship.championship import Championship
    from data.championship.documents import (
        ChampionshipPrintDocument,
        ChampionshipPrintOption,
    )
    from data.championship.shown_standings import ShownChampionship
    from data.tournament import Tournament


def _championships_of(event_uniq_id: str) -> list[ShownChampionship]:
    from data.championship.shown_standings import ShownChampionship

    return ShownChampionship.all_including(event_uniq_id)


class ChampionshipChoicePrintOption(PrintOption[str | None]):
    """The championship whose document is printed, by its unique id."""

    @staticmethod
    def static_id() -> str:
        return 'championship'

    @property
    def type(self) -> type | UnionType:
        return str | None

    @property
    def championships(self) -> list[ShownChampionship]:
        """The championships offered: those that count a tournament of the
        event."""
        return [] if self.event is None else _championships_of(self.event.uniq_id)

    @property
    def championship_options(self) -> dict[str, str]:
        return {
            championship.uniq_id: championship.name
            for championship in self.championships
        }

    @property
    def default_value(self) -> str | None:
        return next(iter(self.championship_options), None)

    @override
    def validate(self) -> None:
        super().validate()
        if self.value not in self.championship_options:
            raise OptionError(_('Please choose the championship.'), self)


class ChampionshipRankingSetsPrintOption(PrintOption[list[str]]):
    """The rankings to print, all of them when none is chosen."""

    @staticmethod
    def static_id() -> str:
        return 'championship-ranking-sets'

    @property
    def type(self) -> type | UnionType:
        return list[str]

    @property
    def default_value(self) -> list[str]:
        return []

    @property
    def choices_per_championship_id(self) -> dict[str, list[dict[str, str]]]:
        """The rankings offered for each championship."""
        from data.championship.documents import ChampionshipRankingsPrintDocument

        if self.event is None:
            return {}
        return {
            championship.uniq_id: [
                {
                    'id': ChampionshipRankingsPrintDocument.OVERALL_SET,
                    'name': _('Overall'),
                },
                *(
                    {'id': str(category_id), 'name': name}
                    for category_id, name in championship.category_names.items()
                ),
            ]
            for championship in _championships_of(self.event.uniq_id)
        }

    @override
    def validate(self) -> None:
        self._validate_list_type(str)


class ChampionshipTournamentNamePrintOption(PrintOption[str | None]):
    """How the tournaments are named, ``None`` for what suits the
    championship."""

    @staticmethod
    def static_id() -> str:
        return 'championship-tournament-name'

    @property
    def type(self) -> type | UnionType:
        return str | None

    @property
    def default_value(self) -> str | None:
        return None


class ChampionshipStageDetailsPrintOption(PrintOption[bool]):
    @staticmethod
    def static_id() -> str:
        return 'championship-stage-details'

    @property
    def template_name(self) -> str:
        return '/admin/championship/print_options/include_popover.html'

    @property
    def type(self) -> type | UnionType:
        return bool

    @property
    def default_value(self) -> bool:
        return False


class EventChampionshipPrintDocument(PrintDocument, ABC):
    """A document of a championship, offered in the events that count for
    it."""

    @classmethod
    @override
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        return bool(
            allowed_tournaments
            and _championships_of(allowed_tournaments[0].event.uniq_id)
        )

    @property
    def published_results_only(self) -> bool:
        """The unpublished results of the other events are kept from the public
        and from those who do not manage the events."""
        return self.get_event().public_view or not self.get_client().can_manage_events

    @cached_property
    def championship(self) -> Championship:
        from data.championship.championship_loader import ChampionshipLoader

        option = self._get_option(ChampionshipChoicePrintOption)
        option.validate()
        assert option.value is not None
        return ChampionshipLoader().load_championship(
            option.value, public_view=self.published_results_only
        )

    @property
    @abstractmethod
    def document_type(self) -> type[ChampionshipPrintDocument]:
        """The document of the championship."""

    @property
    @abstractmethod
    def document_options(self) -> list[ChampionshipPrintOption]:
        """The options of the document of the championship."""

    @cached_property
    def championship_document(self) -> ChampionshipPrintDocument:
        return self.document_type(self.championship, self.document_options)

    @property
    def title(self) -> str:
        return self.championship_document.title

    @property
    @override
    def tab_title(self) -> str:
        return self.championship_document.tab_title

    @property
    @override
    def header_meta(self) -> str | None:
        if self.published_results_only and not self.get_event().public_view:
            return _('Published results only')
        return None

    @property
    @override
    def page_footer_css(self) -> Markup | None:
        return self.championship_document.page_footer_css

    @property
    def template_name(self) -> str:
        return self.championship_document.template_name

    @property
    def template_context(self) -> dict[str, Any]:
        return self.championship_document.template_context


class ChampionshipRankingsEventPrintDocument(EventChampionshipPrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'championship-rankings'

    @staticmethod
    def static_name() -> str:
        return _('Championship rankings')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            ChampionshipChoicePrintOption,
            ChampionshipRankingSetsPrintOption,
            ChampionshipStageDetailsPrintOption,
        ]

    @property
    def document_type(self) -> type[ChampionshipPrintDocument]:
        from data.championship.documents import ChampionshipRankingsPrintDocument

        return ChampionshipRankingsPrintDocument

    @property
    def document_options(self) -> list[ChampionshipPrintOption]:
        from data.championship.documents import (
            IncludePlayerPopoverPrintOption,
            RankingSetsPrintOption,
        )

        return [
            RankingSetsPrintOption(
                self.championship,
                self._get_option(ChampionshipRankingSetsPrintOption).value,
            ),
            IncludePlayerPopoverPrintOption(
                self.championship,
                self._get_option(ChampionshipStageDetailsPrintOption).value,
            ),
        ]


class ChampionshipCompetitorsEventPrintDocument(EventChampionshipPrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'championship-competitors'

    @staticmethod
    def static_name() -> str:
        return _('Championship competitors')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [ChampionshipChoicePrintOption]

    @property
    def document_type(self) -> type[ChampionshipPrintDocument]:
        from data.championship.documents import ChampionshipCompetitorListPrintDocument

        return ChampionshipCompetitorListPrintDocument

    @property
    def document_options(self) -> list[ChampionshipPrintOption]:
        return []


class ChampionshipTournamentsEventPrintDocument(EventChampionshipPrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'championship-tournaments'

    @staticmethod
    def static_name() -> str:
        return _('Championship tournaments')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [ChampionshipChoicePrintOption, ChampionshipTournamentNamePrintOption]

    @property
    def document_type(self) -> type[ChampionshipPrintDocument]:
        from data.championship.documents import ChampionshipTournamentListPrintDocument

        return ChampionshipTournamentListPrintDocument

    @property
    def document_options(self) -> list[ChampionshipPrintOption]:
        from data.championship.documents import TournamentNamePrintOption

        return [
            TournamentNamePrintOption(
                self.championship,
                self._get_option(ChampionshipTournamentNamePrintOption).value,
            )
        ]
