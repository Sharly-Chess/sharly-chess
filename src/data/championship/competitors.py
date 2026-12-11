"""The competitors of a championship as display values, for the page and the
documents that list them."""

from datetime import date
from typing import TYPE_CHECKING, Any, cast

from common.sharly_chess_config import SharlyChessConfig
from data.championship.options import ChampionshipCompetitorType

if TYPE_CHECKING:
    from data.championship.championship import Championship


def competitor_rows(championship: Championship) -> list[dict[str, Any]]:
    rows = []
    for competitor in championship.competitors:
        # A player or a team; the fields read below depend on which, and the
        # branches pick the right ones, so treat it dynamically here.
        competitor = cast(Any, competitor)
        if championship.competitor_type == ChampionshipCompetitorType.TEAM:
            name = competitor.name
            secondary = competitor.federation
        else:
            name = SharlyChessConfig().name_formatter.format(
                competitor.first_name, competitor.last_name
            )
            secondary = str(competitor.fide_id or '')
        participations = []
        categories: list[str] = []
        genders: list[str] = []
        override_group_keys: list[str] = []
        # Tournaments in the order they were played (undated ones last).
        ordered_participations = sorted(
            competitor.participations,
            key=lambda participation: (
                getattr(participation.source, 'start_date', None) is None,
                getattr(participation.source, 'start_date', None) or date.max,
            ),
        )
        for participation in ordered_participations:
            source_competitor = getattr(
                participation,
                'tournament_player',
                getattr(participation, 'team', None),
            )
            if championship.competitor_type == ChampionshipCompetitorType.INDIVIDUAL:
                category = getattr(source_competitor, 'category', None)
                category_name = getattr(category, 'name', '')
                if category_name and category_name not in categories:
                    categories.append(category_name)
                gender = getattr(source_competitor, 'gender', None)
                gender_name = getattr(gender, 'short_name', '')
                if gender_name and gender_name not in genders:
                    genders.append(gender_name)
            ref = (
                participation.event_uniq_id,
                participation.tournament_id,
                participation.source_competitor_id,
            )
            overrides = (
                championship.stored_championship.stored_team_overrides
                if championship.competitor_type == ChampionshipCompetitorType.TEAM
                else championship.stored_championship.stored_player_overrides
            )
            override = next(
                (
                    item
                    for item in overrides
                    if (
                        item.event_uniq_id,
                        item.tournament_id,
                        getattr(
                            item,
                            'source_team_id',
                            getattr(item, 'source_player_id', None),
                        ),
                    )
                    == ref
                ),
                None,
            )
            if override and override.group_key not in override_group_keys:
                override_group_keys.append(override.group_key)
            participations.append(
                {
                    'ref': '|'.join(str(value) for value in ref),
                    'event_uniq_id': ref[0],
                    'tournament_id': ref[1],
                    'competitor_id': ref[2],
                    'source_name': participation.source.tournament_name,
                    'name': getattr(source_competitor, 'name', None)
                    or getattr(source_competitor, 'full_name', name),
                    'override': override,
                }
            )
        rows.append(
            {
                'name': name,
                'secondary': secondary,
                'category': ' / '.join(categories),
                'gender': ' / '.join(genders),
                'participations': participations,
                'override_group_keys': override_group_keys,
                'refs': ';'.join(
                    participation['ref'] for participation in participations
                ),
            }
        )
    return sorted(rows, key=lambda row: row['name'].casefold())
