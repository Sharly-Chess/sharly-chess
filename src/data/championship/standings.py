"""The rankings of a championship as display values, for the pages, the
documents and the screens that show them."""

from typing import Any, cast, TYPE_CHECKING

from common.i18n import _
from common.sharly_chess_config import SharlyChessConfig
from data.championship.options import ChampionshipCompetitorType
from data.championship.scoring import (
    ChampionshipRule,
    DirectEncounterRule,
    F1PointsRule,
    ManualRule,
    ScoringContext,
    best_participations,
    rank_competitors,
)
from utils.date_time import format_date

if TYPE_CHECKING:
    from data.championship.championship import Championship, RankingEntry
    from data.championship.reconciliation import ReconciledPlayer, ReconciledTeam


def format_score(value: float | int) -> str:
    value = float(value)
    return str(int(value)) if value.is_integer() else f'{value:g}'


def stage_rules(championship: Championship) -> list[ChampionshipRule]:
    """One rule per distinct per-stage metric, in chain order. These are the
    value columns of the per-stage breakdown popover: rules with no per-stage
    value (direct encounter, manual) are dropped, and rules sharing a metric
    (e.g. ``Pts4`` and ``Pts5``, or sum/average of the same tie-break) are
    collapsed to a single column since best-N does not change a stage value."""
    rules = []
    seen: set[str] = set()
    for rule in championship.rules:
        if type(rule).stage_display is ChampionshipRule.stage_display:
            continue
        if rule.stage_metric in seen:
            continue
        seen.add(rule.stage_metric)
        rules.append(rule)
    return rules


def rule_header(rule: ChampionshipRule) -> dict[str, str]:
    """Results column header for a rule: the short acronym plus a full
    label/description tooltip (acronyms keep the table narrow)."""
    label = rule.label()
    best_n = getattr(rule, 'best_n', None)
    if best_n:
        label = _('{label} (best {num} stages)').format(label=label, num=best_n)
    description = rule.description()
    if isinstance(rule, F1PointsRule):
        description = _(
            'Points awarded per finishing position: {table}. '
            'Positions beyond the table score nothing.'
        ).format(table=' '.join(f'{point:g}' for point in rule.table))
    return {
        'acronym': rule.acronym,
        'title': label,
        'description': description,
    }


def ranking_rows(
    championship: Championship,
    ranking: list[RankingEntry] | None = None,
    draggable: bool = False,
) -> list[dict[str, Any]]:
    """The display values of every line of *ranking*, the general ranking of
    the championship by default. *draggable* adds the groups within which the
    competitors can be ordered by hand."""
    ranking = championship.ranking if ranking is None else ranking
    primary_rule = championship.rules[0] if championship.rules else None
    ranked_competitors = [entry.competitor for entry in ranking]
    # Carries the rule chain so best-stage selection ties are broken the
    # same way the ranking itself breaks them.
    selection_context = ScoringContext(
        ranked_competitors,
        championship.team_score_basis,
        rules=championship.rules,
    )
    shown_stage_rules = stage_rules(championship)
    ranked_competitor_ids = {id(competitor) for competitor in ranked_competitors}
    competitors = [
        competitor
        for competitor in championship.competitors
        if id(competitor) in ranked_competitor_ids
    ]
    # Which pre-manual tie group each competitor belongs to, so the ranking
    # can be dragged within those groups when a manual tie-break is used.
    manual_group_by_key: dict[str, int] = {}
    manual_group_size: dict[str, int] = {}
    manual_positions = championship.manual_positions
    if draggable and championship.has_manual_rule:
        for index, group in enumerate(
            championship.manual_tie_groups(ranked_competitors)
        ):
            for competitor in group:
                manual_group_by_key[competitor.key] = index
                manual_group_size[competitor.key] = len(group)
    rule_cells_by_competitor = _ranking_rule_cells(championship, competitors)
    rows = []
    for entry in ranking:
        competitor = entry.competitor
        category = ''
        gender = ''
        federation = ''
        club = ''
        year_of_birth: int | None = None
        date_of_birth = ''
        if championship.competitor_type == ChampionshipCompetitorType.TEAM:
            team = cast('ReconciledTeam', competitor)
            name = team.name
            # Federation has its own column, so it is not repeated inline.
            secondary = ''
            federation = team.federation
        else:
            player = cast('ReconciledPlayer', competitor)
            name = SharlyChessConfig().name_formatter.format(
                player.first_name, player.last_name
            )
            secondary = str(player.fide_id or '')
            category = championship.player_age_category(player)
            year_of_birth = player.year_of_birth
            if player.date_of_birth:
                date_of_birth = format_date(player.date_of_birth)
            genders: list[str] = []
            federations: list[str] = []
            clubs: list[str] = []
            for player_participation in player.participations:
                source_player = getattr(player_participation, 'tournament_player', None)
                gender_name = getattr(
                    getattr(source_player, 'gender', None), 'short_name', ''
                )
                if gender_name and gender_name not in genders:
                    genders.append(gender_name)
                federation_name = getattr(
                    getattr(source_player, 'federation', None), 'name', ''
                )
                if federation_name and federation_name not in federations:
                    federations.append(federation_name)
                club_name = getattr(getattr(source_player, 'club', None), 'name', '')
                if club_name and club_name not in clubs:
                    clubs.append(club_name)
            gender = ' / '.join(genders)
            federation = ' / '.join(federations)
            club = ' / '.join(clubs)
        counted_participations = (
            best_participations(
                competitor,
                getattr(primary_rule, 'best_n', None),
                championship.team_score_basis,
                selection_context,
            )
            if not isinstance(primary_rule, DirectEncounterRule)
            else competitor.participations
        )
        counted_participation_ids = {
            id(participation) for participation in counted_participations
        }
        # Stages best-first by the configured rule chain, each with its value.
        ordered_participations = best_participations(
            competitor,
            None,
            championship.team_score_basis,
            selection_context,
        )
        stages = []
        for participation in ordered_participations:
            # Reconciliation only keeps participations whose source resolved.
            tournament = participation.source.tournament
            assert tournament is not None
            if championship.competitor_type == ChampionshipCompetitorType.TEAM:
                competitor_count = tournament.team_count
            else:
                competitor_count = tournament.player_count
            competitor_ranking = participation.rank
            stages.append(
                {
                    'name': participation.source.tournament_name,
                    'competitor_count': competitor_count,
                    'competitor_ranking': competitor_ranking,
                    'rule_values': [
                        rule.stage_display(participation, selection_context) or '—'
                        for rule in shown_stage_rules
                    ],
                    'counted': id(participation) in counted_participation_ids,
                }
            )
        used_stages = [stage for stage in stages if stage['counted']]
        rows.append(
            {
                'rank': entry.rank,
                'tied': entry.tied,
                'name': name,
                'secondary': secondary,
                'category': category,
                'gender': gender,
                'federation': federation,
                'club': club,
                'year_of_birth': year_of_birth,
                'date_of_birth': date_of_birth,
                'rule_cells': rule_cells_by_competitor[id(competitor)],
                'stages': stages,
                'used_stage_count': len(used_stages),
                'stage_count': len(stages),
                'used_stage_names': [stage['name'] for stage in used_stages],
                'competitor_key': competitor.key,
                'manual_group': manual_group_by_key.get(competitor.key),
                'manual_draggable': manual_group_size.get(competitor.key, 1) > 1,
                'manual_pinned': competitor.key in manual_positions,
            }
        )
    return rows


def _ranking_rule_cells(
    championship: Championship, competitors: list[Any]
) -> dict[int, list[dict[str, Any]]]:
    """Calculate display values for every configured rule.

    Ranking rules only refine competitors that remain tied. Later scalar
    values are still useful context, so they are included with ``used``
    false once an earlier rule has already separated that competitor.
    """
    cells_by_competitor: dict[int, list[dict[str, Any]]] = {
        id(competitor): [] for competitor in competitors
    }
    if not competitors:
        return cells_by_competitor

    context = ScoringContext(
        competitors,
        championship.team_score_basis,
        rules=championship.rules,
    )
    final_positions = {
        id(competitor): position
        for position, competitor in enumerate(
            (
                competitor
                for group in rank_competitors(
                    competitors,
                    championship.rules,
                    championship.team_score_basis,
                )
                for competitor in group
            ),
            start=1,
        )
    }
    groups: list[list[Any]] = [competitors]
    for rule_index, rule in enumerate(championship.rules):
        rank_progress: dict[int, int] = {}
        if isinstance(rule, DirectEncounterRule):
            rules_without_direct_encounter = [
                other_rule
                for other_index, other_rule in enumerate(championship.rules)
                if other_index != rule_index
            ]
            positions_without_direct_encounter = {
                id(competitor): position
                for position, competitor in enumerate(
                    (
                        competitor
                        for group in rank_competitors(
                            competitors,
                            rules_without_direct_encounter,
                            championship.team_score_basis,
                        )
                        for competitor in group
                    ),
                    start=1,
                )
            }
            rank_progress = {
                competitor_id: position - final_positions[competitor_id]
                for competitor_id, position in (
                    positions_without_direct_encounter.items()
                )
            }
        refined_groups: list[list[Any]] = []
        for group in groups:
            still_tied = len(group) > 1
            ranges = (
                rule.score_ranges(group, context)
                if still_tied and isinstance(rule, DirectEncounterRule)
                else None
            )
            scores = rule.scores(group, context) if ranges is None else None
            for competitor in group:
                score_range = ranges[id(competitor)] if ranges is not None else None
                cells_by_competitor[id(competitor)].append(
                    {
                        'value': (
                            None
                            if isinstance(rule, DirectEncounterRule)
                            else (
                                scores[id(competitor)] if scores is not None else None
                            )
                        ),
                        'rank_progress': (
                            rank_progress[id(competitor)]
                            if score_range is not None
                            else None
                        ),
                        'used': still_tied
                        and (ranges is not None or scores is not None),
                        'manual': isinstance(rule, ManualRule),
                    }
                )
            refined_groups.extend(rule.split(group, context) if still_tied else [group])
        groups = refined_groups
    return cells_by_competitor
