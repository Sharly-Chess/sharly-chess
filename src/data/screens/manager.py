from typing import override

from data.screens.screen_types import (
    RoundRobinGridScreenType,
    BoardsScreenType,
    ChampionshipRankingScreenType,
    CheckInScreenType,
    ImageScreenType,
    PdfScreenType,
    PlayersScreenType,
    RankingScreenType,
    ResultsScreenType,
    ScreenType,
    SliderScreenType,
)
from plugins.manager import plugin_manager
from utils.entity import EventBoundEntityManager


class ScreenTypeManager(EventBoundEntityManager[ScreenType]):
    @override
    def entity_types(self) -> list[type[ScreenType]]:
        screen_types: list[type[ScreenType]] = [
            CheckInScreenType,
            BoardsScreenType,
            PlayersScreenType,
            RoundRobinGridScreenType,
            ResultsScreenType,
            RankingScreenType,
            ChampionshipRankingScreenType,
            ImageScreenType,
            SliderScreenType,
            PdfScreenType,
        ]
        plugin_manager.hook_for_event(self.event, 'insert_screen_types')(
            screen_types=screen_types
        )
        return screen_types
