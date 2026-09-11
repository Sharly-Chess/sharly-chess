"""
All the classes of this module are basic data classes stored in the config database.
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class StoredPlayerCategorySet:
    id: int | None
    name: str
    categories: list[str]


@dataclass
class StoredTieBreakSet:
    id: int | None
    name: str
    pairing_system_id: str
    stored_tie_breaks: list[dict[str, Any]]


@dataclass
class StoredTag:
    """A tag that events can be labelled with. Tags are global to the
    installation; events reference them by id."""

    id: int | None
    name: str
    color: str
    index: int = 0


@dataclass
class StoredConfig:
    force_edit: bool
    console_log_level: int | None
    console_color: bool
    console_show_date: bool
    console_show_level: bool
    experimental: bool
    launch_browser: bool
    check_beta_versions: bool
    last_notified_version: str | None
    date_formatter: str
    name_formatter: str
    capitalise_last_name: bool
    snapshot_enabled: bool
    snapshot_keep_milestones: int
    snapshot_keep_auto: int
    snapshot_max_total_mb: int
    snapshot_max_age_days: int
    #: Where the snapshots are written, None for the default directory.
    snapshot_dir: str | None = None
    #: The theme of the administration: `auto` (the appearance of the
    #: system), `dark` or `light`.
    admin_theme: str = 'auto'
    federation: str | None = None
    locale: str | None = None
    stored_player_category_sets: list[StoredPlayerCategorySet] = field(
        default_factory=list[StoredPlayerCategorySet]
    )
    stored_tie_break_sets: list[StoredTieBreakSet] = field(
        default_factory=list[StoredTieBreakSet]
    )
    stored_tags: list[StoredTag] = field(default_factory=list[StoredTag])
    errors: dict[str, str] = field(default_factory=dict[str, str])
    #: The key pair this computer is recognised by. The private half never
    #: leaves the computer.
    computer_private_key: str | None = None
    computer_public_key: str | None = None
    #: Whether the anonymous usage statistics are sent.
    usage_statistics: bool = True
    #: The random ID the usage statistics are sent under, unrelated to the
    #: computer's key pair.
    installation_id: str | None = None
    #: The day the last usage ping was sent, as `YYYY-MM-DD`.
    last_usage_ping: str | None = None
    #: The name the server is reached at on the local network, without
    #: `.local`, None for the default name.
    local_host_name: str | None = None
    #: What the remote access control plane calls this computer, which it is
    #: told once the key pair above has been registered with it.
    remote_install_id: str | None = None
    #: The account remote access is opened under, signed in to on this computer.
    remote_access_token: str | None = None
    remote_access_refresh_token: str | None = None
    remote_access_token_expires_at: float | None = None
    #: Whether the screens of this server are reachable over the internet, and
    #: the identity the address is issued against.
    remote_access: bool = False
    remote_uniq_id: str | None = None


@dataclass
class StoredPlugin:
    name: str
    is_enabled: bool
    #: Whether new events enable the plugin, None for the default it declares.
    default_event_is_enabled: bool | None = None
    plugin_data: dict[str, dict[str, dict[str, Any]]] = field(
        default_factory=dict[str, dict[str, dict[str, Any]]]
    )


@dataclass
class StoredLocalSourceDatabase:
    name: str
    outdate_delay: str
    outdate_action: str
    updated_at: float | None = None
    #: When the source published the copy, None when it does not tell.
    published_at: float | None = None
    #: Whether the list is read from its online source rather than from
    #: this copy, for a list that has one.
    read_online: bool = True
    #: None until activated or deactivated once, see `LocalSourceDatabase.is_active`.
    is_active: bool | None = None
    errors: dict[str, str] = field(default_factory=dict[str, str])


@dataclass
class StoredOnlineDataSource:
    name: str
    #: None until activated or deactivated once, see `OnlineDataSource.is_active`.
    is_active: bool | None = None
