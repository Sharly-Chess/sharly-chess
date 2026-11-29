"""Chart the downloads of the Sharly Chess releases published on GitHub.

GitHub only keeps a running total of the downloads of each asset of a
release, with no date attached to them. The downloads of a version are
therefore all deemed to have happened while it was the latest stable
version published: from its publication to the publication of the next
stable version, or to now for the latest one.

The downloads of a maintenance version published after a higher one are
counted for the version it maintains (see MERGED_VERSIONS). Should
another one be published, the latest stable version at a given time is
the highest version already published then: a version published after a
higher one is never the latest; it keeps its totals but has no period.

Pre-releases and drafts are left out, as are the versions whose name
marks them as pre-releases (5.2.0b1, 3.1.0rc2...) even when GitHub does
not flag them, and the versions before FIRST_VERSION.

The repository is the one the git remote whose HEAD is known points to
(the upstream one, not a fork). A token is not needed but lifts the rate
limit: it is read from GITHUB_TOKEN, or asked from the GitHub CLI (gh auth
token).

The charts are drawn with matplotlib (pip install -e .[stats]) to PNG files
in the charts folder next to this script:

    PYTHONPATH=src:. ./venv/bin/python scripts/github_downloads/update_charts.py
"""

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import matplotlib

matplotlib.use('Agg')  # Draw to files, with no display

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter
from packaging.version import InvalidVersion, Version
from requests import HTTPError, Response, get

from common.logger import (
    print_interactive_error,
    print_interactive_info,
    print_interactive_success,
    print_interactive_warning,
)

#: The operating systems the downloads are counted for, in the order they
#: are stacked.
OPERATING_SYSTEMS: tuple[str, ...] = ('Windows', 'macOS', 'Linux')

#: The operating system of an asset, from the first pattern its name
#: matches; None for an asset that is not a download of the application.
ASSET_OPERATING_SYSTEMS: tuple[tuple[re.Pattern, str | None], ...] = (
    (re.compile(r'^appcast\.xml$'), None),  # The update feed
    (re.compile(r'-windows\.zip$'), 'Windows'),
    (re.compile(r'^sharly-chess-(installer|updater)-.+\.exe$'), 'Windows'),
    # Before 2.9, only Windows was packaged and the OS was not named
    (re.compile(r'^sharly-chess-[0-9][^-]*\.zip$'), 'Windows'),
    (re.compile(r'^papi-web-.+\.zip$'), 'Windows'),
    (re.compile(r'\.dmg$'), 'macOS'),
    (re.compile(r'\.flatpak$'), 'Linux'),
    (re.compile(r'-linux-[^-]+\.zip$'), 'Linux'),
)

#: The OS of the assets matching no pattern above.
OTHER = 'Other'

#: The first version counted (the versions before 2.6 have no asset on
#: GitHub, they were distributed elsewhere).
FIRST_VERSION = Version('2.7.0')

#: The versions whose downloads are counted for another version: 4.2.9,
#: published after 5.0.1, is the maintenance version of 4.2.8.
MERGED_VERSIONS: dict[str, str] = {
    '4.2.9': '4.2.8',
}

GITHUB_API_URL = 'https://api.github.com'

#: The colour of each operating system on the charts.
OS_COLORS: dict[str, str] = {
    'Windows': '#0078D4',
    'macOS': '#2CA58D',
    'Linux': '#F28C28',
    OTHER: '#8C8C8C',
}

#: The colours of the charts.
CHART_BACKGROUND = '#222529'
CHART_TEXT = '#FFFFFF'  # Axes, their values and legends
CHART_LABELS = '#E2DCC7'  # The labels above the bars
CHART_GRIDLINES = '#3A3E44'

#: The size of the charts, in inches, and their resolution.
CHART_SIZE = (18, 5.2)
CHART_DPI = 150

#: The names of the PNG files of the charts.
CHART_FILE_NAMES: tuple[str, str, str, str] = (
    'downloads-by-version',
    'downloads-by-month',
    'downloads-by-minor-version',
    'downloads-accumulation',
)


@dataclass
class Release:
    tag: str
    version: Version
    published_at: datetime
    downloads_by_os: dict[str, int] = field(default_factory=dict)
    # The period the version was the latest stable one, None if it never was
    period_end: datetime | None = None
    # The day the version is shown at on the charts, see set_days()
    day: date | None = None

    @property
    def downloads(self) -> int:
        return sum(self.downloads_by_os.values())


@dataclass
class MinorVersion:
    name: str
    # The publication day (in local time) of its first version
    day: date
    downloads_by_os: dict[str, int]

    @property
    def downloads(self) -> int:
        return sum(self.downloads_by_os.values())


def asset_operating_system(name: str) -> str | None:
    for pattern, operating_system in ASSET_OPERATING_SYSTEMS:
        if pattern.search(name):
            return operating_system
    return OTHER


def find_repository() -> str:
    """The owner/name of the upstream GitHub repository, from the git remotes."""

    def git(*args: str) -> str:
        return subprocess.run(
            ['git', *args], capture_output=True, text=True, check=False
        ).stdout.strip()

    github_remotes: dict[str, str] = {}
    for remote in git('remote').splitlines():
        url = git('remote', 'get-url', remote)
        if match := re.search(r'github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$', url):
            github_remotes[remote] = match.group(1)
    if not github_remotes:
        raise ValueError('No GitHub remote found.')
    # The remote whose HEAD is known is the one the repository was cloned from
    for remote, repository in github_remotes.items():
        if git('symbolic-ref', '--quiet', f'refs/remotes/{remote}/HEAD'):
            return repository
    if 'origin' in github_remotes:
        return github_remotes['origin']
    return next(iter(github_remotes.values()))


def find_token() -> str | None:
    if token := os.environ.get('GITHUB_TOKEN'):
        return token
    try:
        return (
            subprocess.run(
                ['gh', 'auth', 'token'], capture_output=True, text=True, check=True
            ).stdout.strip()
            or None
        )
    except OSError, subprocess.CalledProcessError:
        return None


def fetch_releases(repository: str, token: str | None) -> list[dict]:
    headers = {
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    if token:
        headers['Authorization'] = f'Bearer {token}'
    releases: list[dict] = []
    url: str | None = f'{GITHUB_API_URL}/repos/{repository}/releases?per_page=100'
    while url:
        response: Response = get(url, headers=headers, timeout=30)
        response.raise_for_status()
        releases += response.json()
        url = response.links.get('next', {}).get('url')
    return releases


def stable_releases(github_releases: list[dict]) -> list[Release]:
    releases: list[Release] = []
    for github_release in github_releases:
        tag: str = github_release['tag_name']
        if github_release['draft'] or github_release['prerelease']:
            continue
        try:
            version = Version(tag)
        except InvalidVersion:
            print_interactive_warning(f'{tag}: not a version, ignored.')
            continue
        if version.is_prerelease:
            print_interactive_warning(
                f'{tag}: not flagged as a pre-release on GitHub, ignored.'
            )
            continue
        release = Release(
            tag=tag,
            version=version,
            published_at=datetime.fromisoformat(github_release['published_at']),
            downloads_by_os=dict.fromkeys(OPERATING_SYSTEMS, 0),
        )
        for asset in github_release['assets']:
            operating_system = asset_operating_system(asset['name'])
            if operating_system is None:
                continue
            if operating_system == OTHER:
                print_interactive_warning(
                    f'{tag}: no OS for asset {asset["name"]}, counted in {OTHER}.'
                )
            release.downloads_by_os[operating_system] = (
                release.downloads_by_os.get(operating_system, 0)
                + asset['download_count']
            )
        releases.append(release)
    releases_by_tag: dict[str, Release] = {release.tag: release for release in releases}
    for tag, target_tag in MERGED_VERSIONS.items():
        merged = releases_by_tag.get(tag)
        target = releases_by_tag.get(target_tag)
        if merged is None or target is None:
            print_interactive_warning(f'{tag} or {target_tag} not found, not merged.')
            continue
        for operating_system, count in merged.downloads_by_os.items():
            target.downloads_by_os[operating_system] = (
                target.downloads_by_os.get(operating_system, 0) + count
            )
        releases.remove(merged)
    releases = [release for release in releases if release.version >= FIRST_VERSION]
    releases.sort(key=lambda release: release.published_at)
    return releases


def set_periods(releases: list[Release], now: datetime) -> None:
    """Set the end of the period each release was the latest stable one,
    releases being sorted by publication date."""
    latest: Release | None = None
    for release in releases:
        if latest is not None and release.version < latest.version:
            continue  # Never the latest
        if latest is not None:
            latest.period_end = release.published_at
        latest = release
    if latest is not None:
        latest.period_end = now


def set_days(releases: list[Release]) -> None:
    """Set the day each release is shown at, so that no two releases share
    one: the day it was published (in local time), or the day before the
    day of the next release when that one is not later, releases being
    sorted by publication date."""
    next_day: date | None = None
    for release in reversed(releases):
        day = release.published_at.astimezone().date()
        if next_day is not None and day >= next_day:
            day = next_day - timedelta(days=1)
        release.day = next_day = day


def minor_versions(releases: list[Release]) -> list[MinorVersion]:
    """The minor versions (2.7 for 2.7.x), with the downloads of all their
    versions, releases being sorted by publication date."""
    minors: dict[str, MinorVersion] = {}
    for release in releases:
        name = f'{release.version.major}.{release.version.minor}'
        minor = minors.get(name)
        if minor is None:
            minor = minors[name] = MinorVersion(
                name, release.published_at.astimezone().date(), {}
            )
        for operating_system, count in release.downloads_by_os.items():
            minor.downloads_by_os[operating_system] = (
                minor.downloads_by_os.get(operating_system, 0) + count
            )
    return sorted(minors.values(), key=lambda minor: minor.day)


def monthly_downloads(
    releases: list[Release], operating_systems: list[str]
) -> dict[date, dict[str, float]]:
    """The downloads of each month (in local time, by its first day), the
    downloads of each version being spread evenly over its period."""
    months: dict[date, dict[str, float]] = {}
    for release in releases:
        if release.period_end is None:
            continue
        start = release.published_at.astimezone()
        end = release.period_end.astimezone()
        length = (end - start).total_seconds()
        if not length:
            continue
        month_start = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while month_start < end:
            next_month = (month_start + timedelta(days=32)).replace(day=1)
            overlap = (min(end, next_month) - max(start, month_start)).total_seconds()
            month = months.setdefault(
                month_start.date(), dict.fromkeys(operating_systems, 0.0)
            )
            for os_ in operating_systems:
                month[os_] += release.downloads_by_os.get(os_, 0) * overlap / length
            month_start = next_month
    return dict(sorted(months.items()))


def fortnight(day: date) -> date:
    """The first day of the fortnight of a day: the 1st or the 16th."""
    return day.replace(day=1 if day.day <= 15 else 16)


def next_fortnight(day: date) -> date:
    if day.day == 1:
        return day.replace(day=16)
    return (day + timedelta(days=20)).replace(day=1)


def fortnightly_minor_versions(
    minors: list[MinorVersion],
) -> list[tuple[date, list[MinorVersion]]]:
    """Every fortnight from the first minor version to the last one, with
    the minor versions published in it (none for most of them)."""
    minors_by_fortnight: dict[date, list[MinorVersion]] = {}
    for minor in minors:
        minors_by_fortnight.setdefault(fortnight(minor.day), []).append(minor)
    fortnights: list[tuple[date, list[MinorVersion]]] = []
    current = min(minors_by_fortnight)
    while current <= max(minors_by_fortnight):
        fortnights.append((current, minors_by_fortnight.get(current, [])))
        current = next_fortnight(current)
    return fortnights


def thousands(value: float, _position: int | None = None) -> str:
    """A number with its thousands separated by a non-breaking space."""
    return f'{value:,.0f}'.replace(',', ' ')


def new_chart() -> tuple[Figure, Axes]:
    """An empty chart in the colours of all the charts."""
    figure, axes = plt.subplots(figsize=CHART_SIZE, dpi=CHART_DPI)
    figure.patch.set_facecolor(CHART_BACKGROUND)
    axes.set_facecolor(CHART_BACKGROUND)
    for side in ('top', 'right'):
        axes.spines[side].set_visible(False)
    for side in ('left', 'bottom'):
        axes.spines[side].set_color(CHART_TEXT)
    axes.tick_params(colors=CHART_TEXT, labelsize=9)
    axes.yaxis.set_major_formatter(FuncFormatter(thousands))
    axes.grid(axis='y', color=CHART_GRIDLINES, linewidth=0.8)
    axes.set_axisbelow(True)
    return figure, axes


def stacked_bars(
    axes: Axes,
    positions: list,
    downloads_by_os: Sequence[Mapping[str, float]],
    operating_systems: list[str],
    width: float,
) -> list[float]:
    """Draw the downloads stacked by OS, and return the totals."""
    bottoms = [0.0] * len(positions)
    for os_ in operating_systems:
        heights = [downloads.get(os_, 0) for downloads in downloads_by_os]
        axes.bar(
            positions,
            heights,
            width=width,
            bottom=bottoms,
            color=OS_COLORS[os_],
            label=os_,
            linewidth=0,
        )
        bottoms = [
            bottom + height for bottom, height in zip(bottoms, heights, strict=True)
        ]
    return bottoms


def label_bars(
    axes: Axes,
    positions: list,
    totals: list[float],
    labels: list[str | None],
    vertical: bool,
) -> None:
    """Write the labels above the bars."""
    for position, total, label in zip(positions, totals, labels, strict=True):
        if not label:
            continue
        axes.annotate(
            label,
            (position, total),
            xytext=(0, 3),
            textcoords='offset points',
            ha='center',
            va='bottom',
            rotation=90 if vertical else 0,
            fontsize=7 if vertical else 14,
            fontweight='normal' if vertical else 'bold',
            color=CHART_LABELS,
        )
    # Room for the labels above the highest bar
    axes.set_ylim(0, max(totals) * (1.15 if vertical else 1.1))


def finish_chart(figure: Figure, axes: Axes, path: Path) -> None:
    """Add the legend and write the chart to a PNG file."""
    axes.legend(
        loc='lower center',
        bbox_to_anchor=(0.5, 1.0),
        ncol=len(axes.get_legend_handles_labels()[0]),
        frameon=False,
        labelcolor=CHART_TEXT,
        fontsize=10,
    )
    figure.tight_layout()
    figure.savefig(path, facecolor=CHART_BACKGROUND)
    plt.close(figure)


def release_days(releases: list[Release]) -> list[float]:
    """The days the releases are shown at, as matplotlib dates."""
    return [mdates.date2num(release.day) for release in releases if release.day]


def chart_by_version(
    releases: list[Release], operating_systems: list[str], path: Path
) -> None:
    """The downloads of each version at its Date, the version above the bar."""
    figure, axes = new_chart()
    days = release_days(releases)
    totals = stacked_bars(
        axes,
        days,
        [release.downloads_by_os for release in releases],
        operating_systems,
        1,
    )
    label_bars(axes, days, totals, [release.tag for release in releases], True)
    axes.set_xlim(days[0] - 3, days[-1] + 3)
    axes.xaxis.set_major_locator(mdates.MonthLocator(bymonth=(2, 5, 8, 11)))
    axes.xaxis.set_major_formatter(mdates.DateFormatter('%m/%Y'))
    finish_chart(figure, axes, path)


def chart_by_month(
    releases: list[Release], operating_systems: list[str], path: Path
) -> None:
    """The downloads of each month, its total above the bar."""
    months = monthly_downloads(releases, operating_systems)
    figure, axes = new_chart()
    positions = list(range(len(months)))
    totals = stacked_bars(
        axes, positions, list(months.values()), operating_systems, 0.7
    )
    label_bars(axes, positions, totals, [thousands(total) for total in totals], False)
    axes.set_xticks(positions, [month.strftime('%m/%Y') for month in months])
    axes.set_xlim(-0.6, len(positions) - 0.4)
    finish_chart(figure, axes, path)


def chart_by_minor_version(
    releases: list[Release], operating_systems: list[str], path: Path
) -> None:
    """The downloads of each minor version, in the fortnight it was
    published, the minor version above the bar."""
    fortnights = fortnightly_minor_versions(minor_versions(releases))
    downloads_by_os: list[dict[str, float]] = []
    for _, minors in fortnights:
        downloads: dict[str, float] = dict.fromkeys(operating_systems, 0)
        for minor in minors:
            for os_ in operating_systems:
                downloads[os_] += minor.downloads_by_os.get(os_, 0)
        downloads_by_os.append(downloads)
    figure, axes = new_chart()
    positions = list(range(len(fortnights)))
    totals = stacked_bars(axes, positions, downloads_by_os, operating_systems, 0.75)
    label_bars(
        axes,
        positions,
        totals,
        [
            ' / '.join(minor.name for minor in minors) or None
            for _, minors in fortnights
        ],
        False,
    )
    axes.set_xticks(
        positions,
        [start.strftime('%d/%m/%y') for start, _ in fortnights],
        rotation=45,
        ha='right',
        rotation_mode='anchor',
    )
    axes.set_xlim(-0.6, len(positions) - 0.4)
    finish_chart(figure, axes, path)


def chart_accumulation(
    releases: list[Release], operating_systems: list[str], path: Path
) -> None:
    """The downloads accumulated over the versions, at their Date."""
    figure, axes = new_chart()
    cumulated: dict[str, int] = dict.fromkeys(operating_systems, 0)
    series: dict[str, list[int]] = {os_: [] for os_ in operating_systems}
    for release in releases:
        for os_ in operating_systems:
            cumulated[os_] += release.downloads_by_os.get(os_, 0)
            series[os_].append(cumulated[os_])
    days = release_days(releases)
    axes.stackplot(
        days,
        *series.values(),
        labels=operating_systems,
        colors=[OS_COLORS[os_] for os_ in operating_systems],
        linewidth=0,
    )
    axes.set_ylim(0, sum(cumulated.values()) * 1.05)
    axes.set_xlim(days[0], days[-1])
    axes.xaxis.set_major_locator(mdates.MonthLocator(bymonth=(2, 5, 8, 11)))
    axes.xaxis.set_major_formatter(mdates.DateFormatter('%m/%Y'))
    finish_chart(figure, axes, path)


#: The functions drawing the charts, in the order of CHART_FILE_NAMES.
CHART_FUNCTIONS: tuple[Callable[[list[Release], list[str], Path], None], ...] = (
    chart_by_version,
    chart_by_month,
    chart_by_minor_version,
    chart_accumulation,
)


def main() -> int:
    charts_dir: Path = Path(__file__).resolve().parent / 'charts'
    try:
        repository: str = find_repository()
        print_interactive_info(f'Repository: {repository}')
    except ValueError as ve:
        print_interactive_error(str(ve))
        return 1
    print_interactive_info(f'Fetching the releases of {repository}...')
    try:
        github_releases = fetch_releases(repository, find_token())
    except HTTPError as he:
        print_interactive_error(str(he))
        return 1
    releases = stable_releases(github_releases)
    if not releases:
        print_interactive_error('No stable release found.')
        return 1
    set_periods(releases, datetime.now(UTC))
    set_days(releases)
    operating_systems = list(OPERATING_SYSTEMS)
    if any(release.downloads_by_os.get(OTHER) for release in releases):
        operating_systems.append(OTHER)
    total = sum(release.downloads for release in releases)
    print_interactive_info(f'{len(releases)} stable versions, {total} downloads.')
    charts_dir.mkdir(parents=True, exist_ok=True)
    for name, draw in zip(CHART_FILE_NAMES, CHART_FUNCTIONS, strict=True):
        draw(releases, operating_systems, charts_dir / f'{name}.png')
    print_interactive_success(
        f'{len(CHART_FILE_NAMES)} charts written to {charts_dir}.'
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
