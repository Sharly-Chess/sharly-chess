# _Sharly Chess_ - Description of the databases

## _Sharly Chess_ configuration database (`events/.scc`)

### `info` table (general application configuration)

> [!NOTE]
> :information_source: Table `info` contains only one line.

| Field                      | Type      | Constraint                        | Description                                                                                                                               |
|----------------------------|-----------|-----------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------|
| `force_edit`               | `INTEGER` | NOT NULL                          | Boolean:<br/>- `1`: Editing the configuration is mandatory;<br/>- `0`: Editing the configuration is possible but optional                 |
| `console_log_level`        | `INTEGER` |                                   | The console logging level                                                                                                                 |
| `console_color`            | `INTEGER` |                                   | Boolean:<br/>- `1`: Use colors on the console (default);<br/>- `0`: Do not use colors on the console                                      |
| `console_show_date`        | `INTEGER` |                                   | Boolean:<br/>- `1`: Show the date and time on the console;<br/>- `0`: Do not show the date and time on the console (default)              |
| `console_show_level`       | `INTEGER` |                                   | Boolean:<br/>- `1`: Show the logging level on the console;<br/>- `0`: Do not show the logging level on the console (default)              |
| `launch_browser`           | `INTEGER` |                                   | Boolean:<br/>- `1`: A browser is automatically opened (default);<br/>- `0`: No browser is opened                                          |
| `federation`               | `TEXT`    |                                   | The default federation code for events                                                                                                    |
| `locale`                   | `TEXT`    |                                   | The default language used for users                                                                                                       |
| `experimental`             | `INTEGER` |                                   | Boolean:<br/>- `1`: Experimental features are enabled;<br/>- `0`: Experimental features are disabled (default)                            |
| `date_formatter`           | `TEXT`    | NOT NULL<br/>DEFAULT 'ISO'        | The format used to display dates (`ISO`, `EU`, `US`)                                                                                      |
| `check_beta_versions`      | `INTEGER` | NOT NULL<br/>DEFAULT 0            | Boolean:<br/>- `1`: Beta releases are considered when looking for updates;<br/>- `0`: Only final releases are (default)                   |
| `last_notified_version`    | `TEXT`    |                                   | The last version the user was notified about, so the notice is shown once                                                                 |
| `name_formatter`           | `TEXT`    | NOT NULL<br/>DEFAULT 'LAST_FIRST' | How the players' names are displayed (`LAST_FIRST`, `LAST_COMMA_FIRST`, `FIRST_LAST`, `FIRST_COMMA_LAST`)                                 |
| `capitalise_last_name`     | `INTEGER` | NOT NULL<br/>DEFAULT 1            | Boolean: whether last names are displayed in capitals                                                                                     |
| `computer_private_key`     | `TEXT`    |                                   | The private key of the computer's own key pair, by which the services it connects to recognise it (`NULL` until the pair is first needed) |
| `computer_public_key`      | `TEXT`    |                                   | The public key of the computer's own key pair                                                                                             |
| `snapshot_enabled`         | `INTEGER` | NOT NULL<br/>DEFAULT 1            | Boolean: whether snapshots of the events are taken                                                                                        |
| `snapshot_dir`             | `TEXT`    |                                   | The folder the snapshots are kept in (`NULL` for the default folder)                                                                      |
| `snapshot_keep_milestones` | `INTEGER` | NOT NULL<br/>DEFAULT 10           | The number of milestone snapshots (taken at a step of the event, such as pairing a round) kept for each event                             |
| `snapshot_keep_auto`       | `INTEGER` | NOT NULL<br/>DEFAULT 10           | The number of automatic snapshots (taken after changes) kept for each event                                                               |
| `snapshot_max_total_mb`    | `INTEGER` | NOT NULL<br/>DEFAULT 500          | The space the snapshots of all events may take, in megabytes                                                                              |
| `snapshot_max_age_days`    | `INTEGER` | NOT NULL<br/>DEFAULT 90           | The age in days after which snapshots are given up                                                                                        |
| `admin_theme`              | `TEXT`    | NOT NULL<br/>DEFAULT 'auto'       | The theme of the administration interface (`auto`, `light`, `dark`)                                                                       |

### `local_source_database` table (local player databases)

| Field            | Type      | Constraint               | Description                                                                                                                                                                                 |
|------------------|-----------|--------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `name`           | `TEXT`    | NOT NULL<br/>PRIMARY KEY | The database name                                                                                                                                                                           |
| `outdate_delay`  | `TEXT`    | NOT NULL                 | The auto-update delay (`disabled`, `daily`, `2days`, `3days`, `weekly`, `month_1st`)                                                                                                        |
| `outdate_action` | `TEXT`    | NOT NULL                 | The action to take when the database needs to be updated (`notif`, `auto_update`)                                                                                                           |
| `updated_at`     | `FLOAT`   |                          | The last update date for the database                                                                                                                                                       |
| `published_at`   | `FLOAT`   |                          | When the source published the installed copy, where it tells (the _FIDE_ list's `Last-Modified`); the version of the ratings read from it                                                   |
| `read_online`    | `INTEGER` | NOT NULL<br/>DEFAULT 1   | Boolean, for a list that also has an online source: whether players added from another list and the ratings checks read that online source rather than this copy                            |
| `is_active`      | `INTEGER` |                          | Whether the database is offered in the application:<br/>- `NULL`: never activated (a federation event or a plugin may still activate it);<br/>- `1`: active;<br/>- `0`: removed by the user |

### `online_data_source` table (online player data sources)

| Field       | Type      | Constraint               | Description                                                              |
|-------------|-----------|--------------------------|--------------------------------------------------------------------------|
| `name`      | `TEXT`    | NOT NULL<br/>PRIMARY KEY | The data source name                                                     |
| `is_active` | `INTEGER` |                          | Whether the data source is offered, as `local_source_database.is_active` |

### `metadata` table (application metadata)

| Field       | Type   | Constraint                               | Description              |
|-------------|--------|------------------------------------------|--------------------------|
| `version`   | `TEXT` | NOT NULL                                 | The application version  |
| `migration` | `TEXT` | NOT NULL<br/>DEFAULT 'm000_no_migration' | The last database update |

### `player_category_set` table (reusable player category sets)

| Field        | Type      | Constraint                                 | Description                                       |
|--------------|-----------|--------------------------------------------|---------------------------------------------------|
| `id`         | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The category set's ID                             |
| `name`       | `TEXT`    | NOT NULL                                   | The name of the category set                      |
| `categories` | `TEXT`    | NOT NULL                                   | The age categories making up the set, JSON format |

### `plugin` table (extensions)

| Field                      | Type      | Constraint                | Description                                                                                      |
|----------------------------|-----------|---------------------------|--------------------------------------------------------------------------------------------------|
| `name`                     | `TEXT`    | NOT NULL<br/>PRIMARY KEY  | The name of the extension                                                                        |
| `is_enabled`               | `INTEGER` | NOT NULL                  | Boolean:<br/>- `1`: The extension is enabled;<br/>- `0`: The extension is not enabled            |
| `plugin_data`              | `TEXT`    | NOT NULL<br/>DEFAULT '{}' | Additional data used by the extension, in JSON format                                            |
| `default_event_is_enabled` | `INTEGER` |                           | Boolean, whether new events enable the extension (`NULL` for the default the extension declares) |

### `tag` table (tags)

| Field   | Type      | Constraint                                 | Description                |
|---------|-----------|--------------------------------------------|----------------------------|
| `id`    | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The tag's ID               |
| `name`  | `TEXT`    | NOT NULL<br/>UNIQUE                        | The name of the tag        |
| `color` | `TEXT`    | NOT NULL                                   | The color used for the tag |
| `index` | `INTEGER` | NOT NULL DEFAULT 0                         | The index of the tags      |

### `tie_break_set` table (reusable tie-break sets)

| Field               | Type      | Constraint                                 | Description                                                 |
|---------------------|-----------|--------------------------------------------|-------------------------------------------------------------|
| `id`                | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The tie-break set's ID                                      |
| `name`              | `TEXT`    | NOT NULL                                   | The name of the tie-break set                               |
| `pairing_system_id` | `TEXT`    | NOT NULL                                   | The pairing system the set applies to                       |
| `stored_tie_breaks` | `TEXT`    | NOT NULL                                   | The tie-breaks of the set and their options, in JSON format |
|                     |           | UNIQUE(`pairing_system_id`, `name`)        |                                                             |

## Event Database (`events/*.sce`)

``sce`` stands for **S**harly **C**hess **E**vent.

### `account` table (accounts)

| Field                | Type      | Constraint                                 | Description                                                                            |
|----------------------|-----------|--------------------------------------------|----------------------------------------------------------------------------------------|
| `id`                 | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The account ID<br/>- `1`: administrator<br/>- `2`: anonymous<br/>- `3+`: user accounts |
| `active`             | `INTEGER` | NOT NULL<br/>DEFAULT 1                     | Boolean:<br/>- `1`: the account can sign in;<br/>- `0`: the account is disabled        |
| `last_name`          | `TEXT`    |                                            | The person's last name (`NULL` for administrator and anonymous accounts)               |
| `first_name`         | `TEXT`    |                                            | The person's first name                                                                |
| `password_hash`      | `TEXT`    |                                            | A hash of the password                                                                 |
| `fide_id`            | `INTEGER` |                                            | The person's _FIDE_ ID                                                                 |
| `mail`               | `TEXT`    |                                            | The person's email address                                                             |
| `phone`              | `TEXT`    |                                            | The person's phone number                                                              |
| `fide_arbiter_title` | `TEXT`    |                                            | The person's _FIDE_ arbiter title (`'IA'`, `'FA'`, `'NA'`, `NULL`)                     |
| `plugin_data`        | `TEXT`    | NOT NULL<br/>DEFAULT '{}'                  | Additional data used by plugins, in JSON format                                        |

### `account_permission` table (account access levels)

> [!NOTE]
> :information_source: A permission is granted either for the whole event (`tournament_id` is `NULL`) or for one tournament.

| Field           | Type      | Constraint                                                | Description                                             |
|-----------------|-----------|-----------------------------------------------------------|---------------------------------------------------------|
| `account_id`    | `INTEGER` | NOT NULL<br/>REFERENCES `account`(`id`) ON DELETE CASCADE | The account the permission is granted to                |
| `access_level`  | `TEXT`    | NOT NULL                                                  | The granted access level                                |
| `tournament_id` | `INTEGER` | REFERENCES `tournament`(`id`) ON DELETE CASCADE           | The tournament it applies to (`NULL` = the whole event) |
|                 |           | UNIQUE(`account_id`, `access_level`, `tournament_id`)     |                                                         |

### `account_role` table (account roles)

> [!NOTE]
> :information_source: A role is held either for the whole event (`tournament_id` is `NULL`) or for one tournament. Unique indexes enforce that a tournament has at most one chief arbiter, and that an account holds at most one of the arbiter roles (`chief_arbiter`, `deputy_arbiter`, `arbiter`) per tournament.

| Field           | Type      | Constraint                                                | Description                                        |
|-----------------|-----------|-----------------------------------------------------------|----------------------------------------------------|
| `account_id`    | `INTEGER` | NOT NULL<br/>REFERENCES `account`(`id`) ON DELETE CASCADE | The account holding the role                       |
| `tournament_id` | `INTEGER` | REFERENCES `tournament`(`id`) ON DELETE CASCADE           | The tournament it is held for (`NULL` = the event) |
| `role`          | `TEXT`    | NOT NULL                                                  | The role held                                      |
|                 |           | UNIQUE(`account_id`, `role`, `tournament_id`)             |                                                    |

### `board` table (chess boards)

| Field                       | Type      | Constraint                                       | Description                                                                                          |
|-----------------------------|-----------|--------------------------------------------------|------------------------------------------------------------------------------------------------------|
| `id`                        | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT       | The board ID                                                                                         |
| `white_player_id`           | `INTEGER` | REFERENCES `player`(`id`) ON DELETE CASCADE      | The white player ID (can be NULL for byes / team-match holes)                                        |
| `black_player_id`           | `INTEGER` | REFERENCES `player`(`id`) ON DELETE CASCADE      | The black player ID (can be NULL for byes)                                                           |
| `index`                     | `INTEGER` | NOT NULL                                         | The board number/index                                                                               |
| `last_result_update`        | `FLOAT`   |                                                  | Timestamp of the last result update for board                                                        |
| `team_board_id`             | `INTEGER` | REFERENCES `team_board`(`id`) ON DELETE SET NULL | Parent team match (team tournaments only)                                                            |
| `fixed_number`              | `INTEGER` |                                                  | The board's fixed number, or `NULL`                                                                  |
| `knockout_winner_player_id` | `INTEGER` |                                                  | In a knock-out, the player the arbiter designated as the winner of a drawn game no tie-break settles |

### `display_controller` table (display controllers, called channels in the interface)

> [!NOTE]
> :information_source: A display controller shows at most one of a screen, a family (all its pages in turn, or the page `family_page`), a rotator or a menu; with none, it shows its waiting page.

| Field         | Type      | Constraint                                    | Description                                                                                                                        |
|---------------|-----------|-----------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------|
| `id`          | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT    | The display controller ID                                                                                                          |
| `name`        | `TEXT`    | NOT NULL<br/>UNIQUE                           | The display controller name                                                                                                        |
| `public`      | `INTEGER` |                                               | Boolean:<br/>- `1`: the controller is public (visible to users on the public interface);<br/>- `0`: the controller is for referees |
| `screen_id`   | `INTEGER` | REFERENCES `screen`(`id`) ON DELETE SET NULL  | The screen ID to display                                                                                                           |
| `rotator_id`  | `INTEGER` | REFERENCES `rotator`(`id`) ON DELETE SET NULL | The rotator ID to display                                                                                                          |
| `last_update` | `TEXT`    |                                               | The date the controller was last updated                                                                                           |
| `family_id`   | `INTEGER` | REFERENCES `family`(`id`) ON DELETE SET NULL  | The family ID to display                                                                                                           |
| `family_page` | `INTEGER` |                                               | The page of the family to hold the controller on, counted from 1 (`NULL`: the pages are shown in turn)                             |
| `menu_id`     | `INTEGER` | REFERENCES `menu`(`id`) ON DELETE SET NULL    | The menu ID to display                                                                                                             |

### `display_controller_item` table (what display controllers are designed for)

> [!NOTE]
> :information_source: Each row links a display controller to one screen, family, rotator or menu designed for it, whose column is the only one of the four set. Unique indexes keep an item from being linked twice to the same controller. The link only ranks the item first when choosing what the controller shows.

| Field                   | Type      | Constraint                                                           | Description                             |
|-------------------------|-----------|----------------------------------------------------------------------|-----------------------------------------|
| `id`                    | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                           | The link ID                             |
| `display_controller_id` | `INTEGER` | NOT NULL<br/>REFERENCES `display_controller`(`id`) ON DELETE CASCADE | The display controller                  |
| `screen_id`             | `INTEGER` | REFERENCES `screen`(`id`) ON DELETE CASCADE                          | The screen designed for the controller  |
| `family_id`             | `INTEGER` | REFERENCES `family`(`id`) ON DELETE CASCADE                          | The family designed for the controller  |
| `rotator_id`            | `INTEGER` | REFERENCES `rotator`(`id`) ON DELETE CASCADE                         | The rotator designed for the controller |
| `menu_id`               | `INTEGER` | REFERENCES `menu`(`id`) ON DELETE CASCADE                            | The menu designed for the controller    |

### `family` table (screen families, called paged screens in the interface)

| Field                     | Type      | Constraint                                 | Description                                                                                                                                                                                                                                              |
|---------------------------|-----------|--------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `id`                      | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The family ID                                                                                                                                                                                                                                            |
| `uniq_id`                 | `TEXT`    | NOT NULL<br/>UNIQUE                        | The unique text ID of the family                                                                                                                                                                                                                         |
| `type`                    | `TEXT`    | NOT NULL                                   | The screen type:<br/>- `check-in`: player check-in<br/>- `boards`: pairings by chessboard<br/>- `players`: pairings in alphabetical order<br/>- `ranking`: ranking or crosstable                                                                         |
| `public`                  | `INTEGER` |                                            | Boolean:<br/>- `1`: the family is public (visible to users on the public interface);<br/>- `0`: the family is reserved for referees                                                                                                                      |
| `name`                    | `TEXT`    |                                            | The name of the family                                                                                                                                                                                                                                   |
| `columns`                 | `INTEGER` |                                            | The number of columns in the family's screens                                                                                                                                                                                                            |
| `menu_text`               | `TEXT`    | NOT NULL                                   | The text of the hyperlink to the family's screens, used on other screens                                                                                                                                                                                 |
| `timer_id`                | `INTEGER` | REFERENCES `timer`(`id`)                   | The ID of the timer used on the family's screens                                                                                                                                                                                                         |
| `tournament_id`           | `INTEGER` | REFERENCES `tournament`(`id`)              | The ID of the tournament in the family                                                                                                                                                                                                                   |
| `input_exit_button`       | `INTEGER` |                                            | Boolean, for a family accepting input:<br/>- `1`: a button to exit the page is displayed;<br/>- `0`: the button is not displayed                                                                                                                         |
| `accepts_input`           | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean: whether input is accepted on the family's screens (results on the `boards` and `players` types, check-ins on the `check-in` type)                                                                                                               |
| `boards_hide_players`     | `INTEGER` |                                            | Boolean, for the `boards` type of a team tournament: whether the matches are shown without the players of each board (never while input is accepted)                                                                                                     |
| `check_in_show_members`   | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean, for the `check-in` type of a team tournament: whether the members of each team are listed under its name                                                                                                                                        |
| `players_show_unpaired`   | `INTEGER` |                                            | Boolean:<br/>- `NULL` if `type` is different from `players`;<br/>- `0`: non-paired players are hidden;<br/>- `1`: non-paired players are shown                                                                                                           |
| `players_player_format`   | `INTEGER` |                                            | The display of the player:<br/>- `NULL` if `type` is different from `players`;<br/>- `1`: `GM CARLSEN Magnus`<br/>- `2`: `GM CARLSEN Magnus 2840`<br/>- `3`: `GM CARLSEN Magnus 2840F`<br/>- `4`: `GM CARLSEN Magnus 2840F \[4\]`                        |
| `players_board_format`    | `INTEGER` |                                            | The display of the board:<br/>- `NULL` if `type` is different from `players`;<br/>- `1`: `27 White`<br/>- `2`: `#27 with White`<br/>- `3`: `Board #27 White`<br/>- `4`: `Board #27 with White`                                                           |
| `players_opponent_format` | `INTEGER` |                                            | The display of the opponent:<br/>- `NULL` if `type` is different from `players`;<br/>- `1`: players' opponent are hidden;<br/>- `2`: `GM HOU Yifan`<br/>- `3`: `GM HOU Yifan 2613`<br/>- `4`: `GM HOU Yifan 2613F`<br/>- `5`: `GM HOU Yifan 2613F \[6\]` |
| `ranking_crosstable`      | `INTEGER` |                                            | Boolean:<br/>- `1`: American grid;<br/>- `0`: simple ranking                                                                                                                                                                                             |
| `ranking_round`           | `INTEGER` |                                            | The number of the round to display (by default the last round played)                                                                                                                                                                                    |
| `ranking_min_points`      | `FLOAT`   |                                            | The minimum number of points of the displayed players                                                                                                                                                                                                    |
| `ranking_max_points`      | `FLOAT`   |                                            | The maximum number of points of the displayed players                                                                                                                                                                                                    |
| `ranking_hidden_columns`  | `TEXT`    |                                            | The toggle IDs of the ranking columns hidden on the family's screens, in JSON format (`NULL`: all columns are shown)                                                                                                                                     |
| `font_size`               | `INTEGER` |                                            | The font size in percentage (default 100%)                                                                                                                                                                                                               |
| `page_delay`              | `INTEGER` |                                            | How long each page is shown when the pages turn, on a display controller or in a rotator, in seconds (`NULL`: the controller's default, or the rotator's delay)                                                                                          |
| `first`                   | `INTEGER` |                                            | The number of the first element (board or player) to consider                                                                                                                                                                                            |
| `last`                    | `INTEGER` |                                            | The number of the last element (board or player) to consider                                                                                                                                                                                             |
| `range`                   | `TEXT`    |                                            | The range of screens to generate, for example `4-6` (by default, all screens in the family are generated)                                                                                                                                                |
| `parts`                   | `INTEGER` |                                            | The number of screens in the family (the number of elements per screen is calculated automatically)                                                                                                                                                      |
| `number`                  | `INTEGER` |                                            | The number of elements (boards or players) per screen (the number of screens is calculated automatically)                                                                                                                                                |
| `message_default`         | `INTEGER` | NOT NULL<br/>DEFAULT 1                     | Boolean:<br/>- `1`: The event alert message (or the rotating screen, if applicable) is used for the screens in the family;<br/>- `0`: The alert message for the screens in the family is used instead of the event alert message                         |
| `message_text`            | `TEXT`    |                                            | The text of the screen's alert message (by default, no alert message is displayed)                                                                                                                                                                       |
| `last_update`             | `TEXT`    | NOT NULL                                   | The last date the screen was modified                                                                                                                                                                                                                    |
| `fixed_board_order`       | `TEXT`    |                                            | The way to order fixed boards: `pairing`, `board` or `specific`                                                                                                                                                                                          |

### `info` table (general information about the event)

> [!NOTE]
> :information_source:
> - The `info` table contains only one row.
> - The event's unique identifier is not stored in the database; it is retrieved from the event database filename.
> - The event has no dates of its own: they are derived from those of its tournaments.
> - The `deprecated_` fields are only present in databases carried forward from earlier versions; a database created now does not have them.

| Field                            | Type      | Constraint                        | Description                                                                                                                                         |
|----------------------------------|-----------|-----------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------|
| `name`                           | `TEXT`    | NOT NULL<br> DEFAULT '?'          | The name of the event                                                                                                                               |
| `location`                       | `TEXT`    |                                   | The location of the event                                                                                                                           |
| `public`                         | `INTEGER` |                                   | Boolean:<br/>- `1`: the event is public (visible to users on the public interface);<br/>- `0`: the event is reserved for referees                   |
| `background_color`               | `TEXT`    |                                   | The background color of the event's screens in hexadecimal format '`#RRGGBB` (default `#E9ECEF`)                                                    |
| `timer_colors`                   | `TEXT`    |                                   | The default colors used for timers in JSON format (dictionary with keys `1'`, `2'`, and `3'`, each color is stored in hexadecimal format `#RRGGBB`) |
| `timer_delays`                   | `TEXT`    |                                   | The default delays used for timers in JSON format (dictionary with keys `1'`, `2'`, and `3'`, each delay is stored as an integer, in seconds)       |
| `message_text`                   | `TEXT`    |                                   | The text of the event's alert messages (by default, no alert messages are displayed)                                                                |
| `message_color`                  | `TEXT`    |                                   | The color of the event's alert messages in hexadecimal format `#RRGGBB` (default `#FF0000`)                                                         |
| `message_background_color`       | `TEXT`    |                                   | The background color of the event's alert messages in hexadecimal format `#RRGGBB` (default `#FFFF00`)                                              |
| `federation`                     | `TEXT`    | NOT NULL<br/>DEFAULT 'NON'        | The event's federation code                                                                                                                         |
| `event_type`                     | `TEXT`    | NOT NULL<br/>DEFAULT 'INDIVIDUAL' | The competition type hosted by the event (`INDIVIDUAL`, `TEAM`; extensible)                                                                         |
| `prize_currency`                 | `TEXT`    |                                   | The currency the event's prizes are expressed in                                                                                                    |
| `rating_preference`              | `INTEGER` |                                   | The rating preference of the tournaments that set none (`RatingPreference`), `NULL` for the plugins' or _FIDE_                                      |
| `unrated_rating`                 | `INTEGER` |                                   | The rating of the players no list rates, in the tournaments that set none, when no plugin prescribes one; `NULL` for 1400                           |
| `allow_multi_tournament_players` | `INTEGER` | NOT NULL<br/>DEFAULT 1            | Boolean:<br/>- `1`: a player may take part in several of the event's tournaments;<br/>- `0`: a player belongs to a single tournament                |
| `check_ratings`                  | `INTEGER` | NOT NULL<br/>DEFAULT 1            | Boolean: whether the players' ratings are checked against the rating lists unasked                                                                  |
| `ratings_check_dismissed`        | `TEXT`    | NOT NULL<br/>DEFAULT ''           | The snapshots of the installed lists, in JSON format, the findings of that check were last dismissed for                                            |
| `deprecated_chessevent_user_id`  | `TEXT`    |                                   | _Deprecated_                                                                                                                                        |
| `deprecated_chessevent_password` | `TEXT`    |                                   | _Deprecated_                                                                                                                                        |
| `deprecated_chessevent_event_id` | `TEXT`    |                                   | _Deprecated_                                                                                                                                        |
| `plugin_data`                    | `TEXT`    |                                   | Additional data used by plugins, in JSON format                                                                                                     |
| `enabled_plugins`                | `TEXT`    | NOT NULL<br/>DEFAULT '[]'         | The list of the plugins enabled for the event, in JSON format                                                                                       |
| `organiser_name`                 | `TEXT`    |                                   | The organiser's name                                                                                                                                |
| `organiser_home_page`            | `TEXT`    |                                   | The organiser's home page                                                                                                                           |
| `organiser_email`                | `TEXT`    |                                   | The organiser's email address                                                                                                                       |
| `organiser_director`             | `TEXT`    |                                   | The name of the organiser's director                                                                                                                |
| `age_category_base_date`         | `TEXT`    |                                   | The base date to calculate the players' category (`YYYY-MM-DD`)                                                                                     |
| `age_categories`                 | `TEXT`    |                                   | The age categories used to split the players                                                                                                        |
| `age_category_change_month`      | `INTEGER` | DEFAULT 1                         | The number of the month on which the category of the players changes                                                                                |
| `tag_ids`                        | `TEXT`    | NOT NULL<br/>DEFAULT '[]'         | The IDs of the event's tags, in JSON format                                                                                                         |
| `origin`                         | `TEXT`    |                                   | Where the event came from (`CREATED`, `IMPORTED_FILE`, `IMPORTED_ONLINE`, `RESTORED`), `NULL` for the events older than the field                   |
| `origin_date`                    | `TEXT`    |                                   | When the event was created, imported or restored                                                                                                    |
| `screens_fake_data`              | `INTEGER` | NOT NULL<br/>DEFAULT 0            | Boolean: whether the screens show a made-up first round for the tournaments without pairings, while they are being set up (never saved)             |

### `journal` table (what was done to the event, by whom and from where)

> [!NOTE]
> :information_source: An entry points at the tournament, board, player, team and staff account it concerns without a foreign key, so that it outlives them, and copies into `data` the names its sentence needs. The sentence is built from `action` and `data` when the journal is shown, in the language of the reader. A staff account is shown by the name it has; the `account_deleted` entry of an account keeps its name and ID in `data` once it is deleted.

| Field           | Type      | Constraint                                 | Description                                                                                                                                                       |
|-----------------|-----------|--------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `id`            | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The entry's identifier, in the order the entries were written                                                                                                     |
| `at`            | `TEXT`    | NOT NULL                                   | When the action was done                                                                                                                                          |
| `action`        | `TEXT`    | NOT NULL                                   | The action, as a stable key (`result_changed`, `round_paired`, `player_added`, `note`...); an action unknown to the version reading it is shown by its `text`     |
| `tournament_id` | `INTEGER` |                                            | The ID of the tournament concerned                                                                                                                                |
| `round`         | `INTEGER` |                                            | The round concerned                                                                                                                                               |
| `board_id`      | `INTEGER` |                                            | The ID of the board concerned                                                                                                                                     |
| `player_id`     | `INTEGER` |                                            | The ID of the player concerned                                                                                                                                    |
| `team_id`       | `INTEGER` |                                            | The ID of the team concerned                                                                                                                                      |
| `author_kind`   | `TEXT`    |                                            | Who acted: `administrator` or `account` (a staff account), `NULL` for nobody (a public screen, a synchronisation or the application acting on its own)            |
| `account_id`    | `INTEGER` |                                            | The ID of the account who acted                                                                                                                                   |
| `source_kind`   | `TEXT`    | NOT NULL<br/>DEFAULT 'application'         | Where the action came from: `computer` (the computer running _Sharly Chess_), `network` (another device), `screen`, `plugin` or `application`                     |
| `source_name`   | `TEXT`    |                                            | The name of the screen or plugin the action came from                                                                                                             |
| `host`          | `TEXT`    |                                            | The network address of the device the action came from                                                                                                            |
| `data`          | `TEXT`    |                                            | The values the sentence of the entry is built from (the names, the results before and after...), in JSON format                                                   |
| `text`          | `TEXT`    |                                            | The free text of the entry: the note of an arbiter, or the description of an action with no sentence of its own                                                  |

### `menu` table (menus)

| Field          | Type      | Constraint                                  | Description                                                                                                |
|----------------|-----------|---------------------------------------------|------------------------------------------------------------------------------------------------------------|
| `id`           | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT  | The menu's identifier                                                                                      |
| `name`         | `TEXT`    |                                             | The menu's name, optional                                                                                  |
| `default_type` | `TEXT`    |                                             | The menu's screen type                                                                                     |
| `submenu_mode` | `TEXT`    | NOT NULL<br/>DEFAULT 'automatic'            | The display mode: `dropdown`, `no_dropdown` or `automatic`                                                 |
| `timer_id`     | `INTEGER` | REFERENCES `timer`(`id`) ON DELETE SET NULL | The ID of the timer shown on the screens of the menu, instead of theirs (`NULL`: the timer of each screen) |

### `menu_item` table (menu items)

| Field         | Type      | Constraint                                 | Description                                    |
|---------------|-----------|--------------------------------------------|------------------------------------------------|
| `id`          | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The menu item's identifier                     |
| `menu_id`     | `INTEGER` | NOT NULL                                   | The ID of the menu                             |
| `screen_id`   | `INTEGER` |                                            | The ID of the screen, `NULL` if a family       |
| `family_id`   | `INTEGER` |                                            | The ID of the family, `NULL` if a basic screen |
| `screen_type` | `TEXT`    |                                            | The menu item's screen type                    |
| `index`       | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | The order of the item in its menu              |

### `metadata` table (event metadata)

| Field       | Type   | Constraint                               | Description                           |
|-------------|--------|------------------------------------------|---------------------------------------|
| `version`   | `TEXT` | NOT NULL                                 | The event database version            |
| `migration` | `TEXT` | NOT NULL<br/>DEFAULT 'm000_no_migration' | The last update of the event database |

### `pairing` table (tournament pairings and results)

| Field              | Type      | Constraint                                                 | Description                                             |
|--------------------|-----------|------------------------------------------------------------|---------------------------------------------------------|
| `tournament_id`    | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`)<br/>PRIMARY KEY | The tournament ID                                       |
| `player_id`        | `INTEGER` | NOT NULL<br/>REFERENCES `player`(`id`)<br/>PRIMARY KEY     | The player ID                                           |
| `round`            | `INTEGER` | NOT NULL<br/>PRIMARY KEY                                   | The round number                                        |
| `result`           | `INTEGER` | NOT NULL                                                   | The game result for the player                          |
| `board_id`         | `INTEGER` | REFERENCES `board`(`id`)                                   | The board ID where the game is played                   |
| `illegal_moves`    | `INTEGER` | NOT NULL<br/>DEFAULT 0                                     | Number of illegal moves made by the player in the round |
| `effective_points` | `REAL`    |                                                            | Override game points used for match-point calc          |

### `pibe` table (logged events of the TRF)

> [!NOTE]
> :information_source: The pairing integrity breaching events (PIBEs), something done to a round after the rounds that followed were paired from it, and the changes to the tournament settings that the regulations fix before it starts. They are written to the TRF as comments.

| Field           | Type      | Constraint                                                   | Description                                                                                                                               |
|-----------------|-----------|--------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------|
| `id`            | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The event ID                                                                                                                              |
| `tournament_id` | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament ID                                                                                                                         |
| `round`         | `INTEGER` | NOT NULL                                                     | The round concerned                                                                                                                       |
| `type`          | `TEXT`    | NOT NULL                                                     | The type of the event (`MPA`, `Import`, `Regeneration`, `Correction`, `Adjournment`, `Exchange`, `Configuration`, `Rounds`, `Tie-breaks`) |
| `description`   | `TEXT`    | NOT NULL                                                     | The description of the event, as written in the TRF                                                                                       |
| `members`       | `TEXT`    |                                                              | The player (or team) each pairing number of the description stood for when the event was logged, in JSON format                           |
| `date`          | `TEXT`    | NOT NULL                                                     | When the event was logged                                                                                                                 |

### `player` table (players)

| Field             | Type      | Constraint                                 | Description                                                                                                                                                |
|-------------------|-----------|--------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `id`              | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The player ID                                                                                                                                              |
| `last_name`       | `TEXT`    | NOT NULL                                   | The player's last name                                                                                                                                     |
| `first_name`      | `TEXT`    |                                            | The player's first name                                                                                                                                    |
| `date_of_birth`   | `TEXT`    |                                            | The player's date of birth in YYYY-MM-DD format                                                                                                            |
| `year_of_birth`   | `INTEGER` |                                            | The player's year of birth, when the full date is not known                                                                                                |
| `gender`          | `TEXT`    |                                            | The player's gender                                                                                                                                        |
| `mail`            | `TEXT`    |                                            | The player's email address                                                                                                                                 |
| `phone`           | `TEXT`    |                                            | The player's phone number                                                                                                                                  |
| `comment`         | `TEXT`    |                                            | Comments about the player                                                                                                                                  |
| `owed`            | `FLOAT`   | NOT NULL                                   | Amount of money owed by the player                                                                                                                         |
| `paid`            | `FLOAT`   | NOT NULL                                   | Amount of money paid by the player                                                                                                                         |
| `title`           | `TEXT`    |                                            | The player's chess title                                                                                                                                   |
| `women_title`     | `TEXT`    | NOT NULL<br/>DEFAULT ''                    | The player's chess women title                                                                                                                             |
| `ratings`         | `TEXT`    | NOT NULL                                   | The player's ratings in JSON format, see [Rating lists](rating-lists.md)                                                                                   |
| `fide_id`         | `INTEGER` |                                            | The player's _FIDE_ ID                                                                                                                                     |
| `national_id`     | `TEXT`    |                                            | The player's identifier in their national federation (the _FFE_ licence number, the KNSB relation number…)                                                 |
| `national_source` | `TEXT`    |                                            | The data source the national identifier comes from (`ffe`, `knsb`, `fsi`…); `NULL` for an identifier typed in, then taken as one of the event's federation |
| `federation`      | `TEXT`    |                                            | The player's federation code                                                                                                                               |
| `club`            | `TEXT`    |                                            | The player's chess club                                                                                                                                    |
| `fixed`           | `INTEGER` |                                            | The player's fixed table (if any)                                                                                                                          |
| `check_in`        | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean: whether the player has checked in                                                                                                                 |
| `byes_allowed`    | `INTEGER` | NOT NULL<br/>DEFAULT 1                     | Boolean: whether the player may take voluntary byes (FIDE C.05:6.7.4)                                                                                      |
| `team_id`         | `INTEGER` | REFERENCES `team`(`id`) ON DELETE SET NULL | The player's team (team tournaments only)                                                                                                                  |
| `team_index`      | `INTEGER` |                                            | The player's board order within the team (team tournaments only)                                                                                           |
| `plugin_data`     | `TEXT`    | NOT NULL                                   | Additional data used by plugins, in JSON format                                                                                                            |

### `player_period` table (a player's ratings in one rating period)

> [!NOTE]
> :information_source: A tournament of more than 30 days is rated one period at a time, and a period is played on the ratings and titles in force while it runs (FIDE B.01 1.1.4). The `player` row holds the first of them; a row here records a period where they differ, in full — a report of that period has to answer for every rating type and for the titles.

| Field         | Type      | Constraint                                                          | Description                                            |
|---------------|-----------|---------------------------------------------------------------------|--------------------------------------------------------|
| `id`          | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                          | The record ID                                          |
| `player_id`   | `INTEGER` | NOT NULL<br/>REFERENCES `player`(`id`) ON DELETE CASCADE            | The player                                             |
| `period_id`   | `INTEGER` | NOT NULL<br/>REFERENCES `tournament_period`(`id`) ON DELETE CASCADE | The rating period                                      |
| `ratings`     | `TEXT`    |                                                                     | The player's ratings in that period, in JSON format    |
| `title`       | `TEXT`    | NOT NULL<br/>DEFAULT ''                                             | The player's chess title in that period                |
| `women_title` | `TEXT`    | NOT NULL<br/>DEFAULT ''                                             | The player's chess women title in that period          |
|               |           | UNIQUE(`player_id`, `period_id`)                                    |                                                        |

### `player_point_adjustment` table (players' point adjustments)

> [!NOTE]
> :information_source: The team counterpart is `team_point_adjustment`, which carries a match-point delta alongside the game-point one.

| Field           | Type      | Constraint                                                   | Description                         |
|-----------------|-----------|--------------------------------------------------------------|-------------------------------------|
| `id`            | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The adjustment ID                   |
| `tournament_id` | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament ID                   |
| `player_id`     | `INTEGER` | NOT NULL<br/>REFERENCES `player`(`id`) ON DELETE CASCADE     | The adjusted player                 |
| `round`         | `INTEGER` | NOT NULL                                                     | The round the adjustment applies to |
| `delta`         | `REAL`    | NOT NULL<br/>DEFAULT 0                                       | The points delta (may be negative)  |
| `reason`        | `TEXT`    |                                                              | Optional explanation                |
|                 |           | UNIQUE(`tournament_id`, `player_id`, `round`)                |                                     |

### `plugin_metadata` table (plugin metadata for the event)

| Field       | Type   | Constraint                               | Description                                        |
|-------------|--------|------------------------------------------|----------------------------------------------------|
| `name`      | `TEXT` | NOT NULL                                 | The name of the plugin                             |
| `version`   | `TEXT` | NOT NULL                                 | The database version of the plugin for the event   |
| `migration` | `TEXT` | NOT NULL<br/>DEFAULT 'm000_no_migration' | The latest extension database update for the event |

### `prize` table (prizes)

| Field                 | Type      | Constraint                                            | Description                                                    |
|-----------------------|-----------|-------------------------------------------------------|----------------------------------------------------------------|
| `id`                  | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT<br/>UNIQUE | The prize ID                                                   |
| `prize_category_id`   | `INTEGER` | NOT NULL<br/>REFERENCES `prize_category`(`id`)        | The prize category ID                                          |
| `value`               | `FLOAT`   | NOT NULL<br/>DEFAULT 0.0                              | The monetary value of the prize                                |
| `type`                | `TEXT`    |                                                       | The type of the prize (`MONETARY`, `NON_MONETARY` or `HYBRID`) |
| `description`         | `TEXT`    |                                                       | The prize description                                          |
| `complementary_value` | `REAL`    |                                                       | For a `HYBRID` prize, the value of its non-monetary part       |

### `prize_category` table (prize categories)

| Field               | Type      | Constraint                                            | Description                                                                                  |
|---------------------|-----------|-------------------------------------------------------|----------------------------------------------------------------------------------------------|
| `id`                | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT<br/>UNIQUE | The prize category ID                                                                        |
| `prize_group_id`    | `INTEGER` | NOT NULL<br/>REFERENCES `prize_group`(`id`)           | The prize group ID                                                                           |
| `name`              | `TEXT`    | NOT NULL                                              | The prize category name                                                                      |
| `prize_sharing`     | `TEXT`    | NOT NULL                                              | How prizes are shared in this category                                                       |
| `sharing_threshold` | `FLOAT`   |                                                       | The threshold for prize sharing                                                              |
| `is_main`           | `INTEGER` | NOT NULL<br/>DEFAULT 0                                | Boolean: whether this is the main prize category                                             |
| `index`             | `INTEGER` | NOT NULL                                              | The ordering index of the category                                                           |
| `ranking_basis`     | `TEXT`    | NOT NULL<br/>DEFAULT 'final_standing'                 | How players are ranked (`final standing`, `average_performance` or `best_round_performance`) |

### `prize_criterion` table (prize criteria)

| Field               | Type      | Constraint                                            | Description                      |
|---------------------|-----------|-------------------------------------------------------|----------------------------------|
| `id`                | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT<br/>UNIQUE | The prize criterion ID           |
| `prize_category_id` | `INTEGER` | NOT NULL<br/>REFERENCES `prize_category`(`id`)        | The prize category ID            |
| `type`              | `TEXT`    | NOT NULL                                              | The criterion type               |
| `options`           | `TEXT`    |                                                       | Criterion options in JSON format |

### `prize_group` table (prize groups)

| Field           | Type      | Constraint                                            | Description          |
|-----------------|-----------|-------------------------------------------------------|----------------------|
| `id`            | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT<br/>UNIQUE | The prize group ID   |
| `tournament_id` | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`)            | The tournament ID    |
| `name`          | `TEXT`    | NOT NULL                                              | The prize group name |

### `prohibited_pairing_group` table (prohibited-pairing groups)

> [!NOTE]
> :information_source: A group is a set of members (players or teams) that must not be paired together. `round` NULL = a reusable manual template carried forward; a non-NULL `round` = an immutable per-round snapshot driving the TRF 260 export. `protect_rank` (snapshot rows) records the soft-relaxation cutoff applied that round.

| Field             | Type      | Constraint                                                   | Description                                                                                                                                                                                                                                                                                         |
|-------------------|-----------|--------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `id`              | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The group ID                                                                                                                                                                                                                                                                                        |
| `tournament_id`   | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament ID                                                                                                                                                                                                                                                                                   |
| `round`           | `INTEGER` |                                                              | `NULL` = reusable template; non-NULL = per-round snapshot                                                                                                                                                                                                                                           |
| `constraint_type` | `TEXT`    | NOT NULL<br/>DEFAULT 'HARD'                                  | How strongly the members are kept apart:<br/>- `HARD`: never paired together;<br/>- `PROTECT_TOP`: as `HARD`, but when the round cannot be paired the members are released from the bottom of the standings up;<br/>- `LOWEST_CRITERION`: avoided as the pairing engine's lowest-priority criterion |
| `protect_rank`    | `INTEGER` |                                                              | Soft-relaxation cutoff for the round (snapshot rows only)                                                                                                                                                                                                                                           |

### `prohibited_pairing_group_member` table (prohibited-pairing group members)

| Field       | Type      | Constraint                                                                                 | Description                    |
|-------------|-----------|--------------------------------------------------------------------------------------------|--------------------------------|
| `group_id`  | `INTEGER` | NOT NULL<br/>REFERENCES `prohibited_pairing_group`(`id`) ON DELETE CASCADE<br/>PRIMARY KEY | The group ID                   |
| `member_id` | `INTEGER` | NOT NULL<br/>PRIMARY KEY                                                                   | The member ID (player or team) |

### `rating_correction` table (games corrected for the rating report)

> [!NOTE]
> :information_source: A game found wrong too late to change the round it was played in is recorded differently in the rating report only.

| Field             | Type      | Constraint                                                   | Description                       |
|-------------------|-----------|--------------------------------------------------------------|-----------------------------------|
| `id`              | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The correction ID                 |
| `tournament_id`   | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament ID                 |
| `round`           | `INTEGER` | NOT NULL                                                     | The round the game was played in  |
| `white_player_id` | `INTEGER` | NOT NULL                                                     | The player who actually had white |
| `black_player_id` | `INTEGER` | NOT NULL                                                     | The player who actually had black |
| `result`          | `INTEGER` | NOT NULL                                                     | The actual result of white        |
| `date`            | `TEXT`    | NOT NULL                                                     | When the correction was recorded  |

### `rotating_screen` table (rotating screens)

| Field        | Type      | Constraint                                 | Description                                                           |
|--------------|-----------|--------------------------------------------|-----------------------------------------------------------------------|
| `id`         | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The rotating screen's identifier                                      |
| `rotator_id` | `INTEGER` | NOT NULL                                   | The ID of the rotator                                                 |
| `screen_id`  | `INTEGER` |                                            | The ID of the screen, `NULL` if a family                              |
| `family_id`  | `INTEGER` |                                            | The ID of the family, `NULL` if a basic screen                        |
| `index`      | `INTEGER` | NOT NULL                                   | The order of the screen/family in the screens/families of the rotator |

### `rotator` table (rotators)

> [!NOTE]
> :information_source: The screens and families a rotator cycles through are held in the `rotating_screen` table, one row per entry.

| Field             | Type      | Constraint                                  | Description                                                                                                                                                                                                  |
|-------------------|-----------|---------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `id`              | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT  | The rotating screen's identifier                                                                                                                                                                             |
| `name`            | `TEXT`    | NOT NULL<br/>UNIQUE                         | The name of the rotating screen                                                                                                                                                                              |
| `public`          | `INTEGER` |                                             | Boolean:<br/>- `1`: The rotating screen is public (visible to users on the public interface);<br/>- `0`: The rotating screen is reserved for referees                                                        |
| `delay`           | `INTEGER` |                                             | The screen rotation delay in seconds, optional (default 15)                                                                                                                                                  |
| `timer_id`        | `INTEGER` | REFERENCES `timer`(`id`) ON DELETE SET NULL | The ID of the timer used on the rotating screen                                                                                                                                                              |
| `message_default` | `INTEGER` | NOT NULL<br/>DEFAULT 1                      | Boolean:<br/>- `1`: The event alert message is used (unless a message is defined for the screens);<br/>- `0`: The alert message for the rotating screen's screens is used instead of the event alert message |
| `message_text`    | `TEXT`    |                                             | The screen's alert message text (by default, no alert message is displayed)                                                                                                                                  |

### `screen` table (screens)

| Field                      | Type      | Constraint                                 | Description                                                                                                                                                                                                                                                                                                                            |
|----------------------------|-----------|--------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `id`                       | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The screen ID                                                                                                                                                                                                                                                                                                                          |
| `uniq_id`                  | `TEXT`    | NOT NULL<br/>UNIQUE                        | The unique text ID of the screen                                                                                                                                                                                                                                                                                                       |
| `type`                     | `TEXT`    | NOT NULL                                   | The screen type:<br/>- `check-in`: player check-in<br/>- `boards`: pairings by chessboard<br/>- `players`: pairings in alphabetical order<br/>- `results`: latest results<br/>- `ranking`: ranking or crosstable<br/>- `round-robin-grid`: grid of a round robin<br/>- `image`: image<br/>- `slider`: slider<br/>- `pdf`: PDF document |
| `public`                   | `INTEGER` |                                            | Boolean:<br/>- `1`: the screen is public (visible to users on the public interface);<br/>- `0`: the screen is reserved for referees                                                                                                                                                                                                    |
| `name`                     | `TEXT`    |                                            | The name of the screen                                                                                                                                                                                                                                                                                                                 |
| `columns`                  | `INTEGER` |                                            | The number of columns on the screen                                                                                                                                                                                                                                                                                                    |
| `menu_text`                | `TEXT`    |                                            | `NULL` if `type` is `image`, otherwise the text of the hyperlink to the screen, used on other screens                                                                                                                                                                                                                                  |
| `timer_id`                 | `INTEGER` | REFERENCES `timer`(`id`)                   | The timer ID                                                                                                                                                                                                                                                                                                                           |
| `input_exit_button`        | `INTEGER` |                                            | Boolean, for a screen accepting input:<br/>- `1`: a button to exit the page is displayed;<br/>- `0`: the button is not displayed                                                                                                                                                                                                       |
| `accepts_input`            | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean: whether input is accepted on the screen (results on the `boards` and `players` types, check-ins on the `check-in` type)                                                                                                                                                                                                       |
| `boards_hide_players`      | `INTEGER` |                                            | Boolean, for the `boards` type of a team tournament: whether the matches are shown without the players of each board (never while input is accepted)                                                                                                                                                                                   |
| `check_in_show_members`    | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean, for the `check-in` type of a team tournament: whether the members of each team are listed under its name                                                                                                                                                                                                                      |
| `players_show_unpaired`    | `INTEGER` |                                            | Boolean:<br/>- `NULL` if `type` is different from `players`;<br/>- `0`: non-paired players are hidden;<br/>- `1`: non-paired players are shown                                                                                                                                                                                         |
| `players_player_format`    | `INTEGER` |                                            | The display of the player:<br/>- `NULL` if `type` is different from `players`;<br/>- `1`: `GM CARLSEN Magnus`<br/>- `2`: `GM CARLSEN Magnus 2840`<br/>- `3`: `GM CARLSEN Magnus 2840F`<br/>- `4`: `GM CARLSEN Magnus 2840F \[4\]`                                                                                                      |
| `players_board_format`     | `INTEGER` |                                            | The display of the board:<br/>- `NULL` if `type` is different from `players`;<br/>- `1`: `27 White`<br/>- `2`: `#27 with White`<br/>- `3`: `Board #27 White`<br/>- `4`: `Board #27 with White`                                                                                                                                         |
| `players_opponent_format`  | `INTEGER` |                                            | The display of the opponent:<br/>- `NULL` if `type` is different from `players`;<br/>- `1`: players' opponent are hidden;<br/>- `2`: `GM HOU Yifan`<br/>- `3`: `GM HOU Yifan 2613`<br/>- `4`: `GM HOU Yifan 2613F`<br/>- `5`: `GM HOU Yifan 2613F \[6\]`                                                                               |
| `results_limit`            | `INTEGER` |                                            | - `NULL` if `type` is different from `results`;<br/>- `0`: all recent results are shown;<br/>- positive integer: the maximum number of results shown on the screen                                                                                                                                                                     |
| `results_max_age`          | `INTEGER` |                                            | - `NULL` if `type` is different from `results`;<br/>- `NULL` or positive integer: the maximum age of results displayed on the screen (in minutes, default 60)                                                                                                                                                                          |
| `results_tournament_ids`   | `TEXT`    |                                            | - `NULL` if `type` is not equal to `results`;<br/>- The list of tournament IDs for which results are displayed on the screen, in JSON format (if the list is empty, the results of all tournaments are displayed)                                                                                                                      |
| `background_image`         | `TEXT`    |                                            | - `NULL` if `type` is not equal to `image`;<br/>- The URL of the image to display                                                                                                                                                                                                                                                      |
| `background_color`         | `TEXT`    |                                            | - `NULL` if `type` is not equal to `image`, `slider` or `pdf`;<br/>- The background color of the image, images or pages, in hexadecimal format `#RRGGBB`                                                                                                                                                                               |
| `background_blurred`       | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean, for the `image` type: whether the image is laid blurred behind itself to fill the screen, the background colour then being unused                                                                                                                                                                                             |
| `slider_id`                | `TEXT`    |                                            | - `NULL` if `type` is not equal to `slider`;<br/>- The name of the folder of the slider to display in `custom/sliders`                                                                                                                                                                                                                 |
| `slider_delay`             | `INTEGER` | NOT NULL<br/>DEFAULT 15                    | For the `slider` and `pdf` types: the seconds each image or page is shown                                                                                                                                                                                                                                                              |
| `slider_random`            | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean, for the `slider` type: whether the images are shown in random order                                                                                                                                                                                                                                                           |
| `slider_rows`              | `INTEGER` | NOT NULL<br/>DEFAULT 1                     | For the `slider` and `pdf` types: the number of rows of images or pages shown at a time                                                                                                                                                                                                                                                |
| `slider_columns`           | `INTEGER` | NOT NULL<br/>DEFAULT 1                     | For the `slider` and `pdf` types: the number of columns of images or pages shown at a time                                                                                                                                                                                                                                             |
| `slider_background`        | `TEXT`    | NOT NULL<br/>DEFAULT 'color'               | For the `slider` type, what the images are laid on:<br/>- `blur`: a blurred copy of themselves;<br/>- `images`: the colour of their own edges;<br/>- `color`: `background_color`                                                                                                                                                       |
| `slider_transition`        | `TEXT`    | NOT NULL<br/>DEFAULT 'fade'                | For the `slider` and `pdf` types, how an image or a page takes the place of the previous one: `none`, `fade`, `slide`, `wipe` or `zoom`                                                                                                                                                                                                |
| `pdf_data`                 | `BLOB`    |                                            | - `NULL` if `type` is not equal to `pdf`;<br/>- The PDF document to display (2 MB at most)                                                                                                                                                                                                                                             |
| `pdf_name`                 | `TEXT`    |                                            | - `NULL` if `type` is not equal to `pdf`;<br/>- The name of the file of the document                                                                                                                                                                                                                                                   |
| `pdf_pages`                | `TEXT`    |                                            | - `NULL` if `type` is not equal to `pdf`;<br/>- The pages to display, for example `1-3, 5` (`NULL` for all of them)                                                                                                                                                                                                                    |
| `ranking_crosstable`       | `INTEGER` |                                            | Boolean:<br/>- `1`: American grid;<br/>- `0`: simple ranking                                                                                                                                                                                                                                                                           |
| `ranking_round`            | `INTEGER` |                                            | The number of the round to display (by default the last round played)                                                                                                                                                                                                                                                                  |
| `ranking_min_points`       | `FLOAT`   |                                            | The minimum number of points of the displayed players                                                                                                                                                                                                                                                                                  |
| `ranking_max_points`       | `FLOAT`   |                                            | The maximum number of points for the displayed players                                                                                                                                                                                                                                                                                 |
| `ranking_hidden_columns`   | `TEXT`    |                                            | For the `ranking` and `round-robin-grid` types, the toggle IDs of the columns hidden on the screen, in JSON format (`NULL`: all columns are shown)                                                                                                                                                                                     |
| `round_robin_grid_by_rank` | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean, for the `round-robin-grid` type:<br/>- `1`: the members are ordered by rank;<br/>- `0`: by pairing number                                                                                                                                                                                                                     |
| `round_robin_grid_players` | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean, for the `round-robin-grid` type of a team tournament: whether the grid has a row per player rather than per team                                                                                                                                                                                                              |
| `font_size`                | `INTEGER` |                                            | The font size in percentage (default 100%)                                                                                                                                                                                                                                                                                             |
| `message_default`          | `INTEGER` | NOT NULL<br/>DEFAULT 1                     | Boolean:<br/>- `1`: The event alert message (or the rotating screen, if applicable) is used;<br/>- `0`: The screen alert message is used instead of the event alert message                                                                                                                                                            |
| `message_text`             | `TEXT`    |                                            | The text of the screen's alert message (by default, no alert message is displayed)                                                                                                                                                                                                                                                     |
| `last_update`              | `TEXT`    | NOT NULL                                   | The date the screen was last modified                                                                                                                                                                                                                                                                                                  |
| `plugin_data`              | `TEXT`    |                                            | Additional data used by plugins, in JSON format                                                                                                                                                                                                                                                                                        |

### `screen_set` table (screen sets)

| Field               | Type      | Constraint                                                   | Description                                                     |
|---------------------|-----------|--------------------------------------------------------------|-----------------------------------------------------------------|
| `id`                | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The set ID                                                      |
| `screen_id`         | `INTEGER` | NOT NULL<br/>REFERENCES `screen`(`id`) ON DELETE CASCADE     | The ID of the screen the set belongs to                         |
| `tournament_id`     | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament ID                                               |
| `name`              | `TEXT`    |                                                              | The name of the set                                             |
| `order`             | `INTEGER` | NOT NULL                                                     | The order of the set relative to other sets on its screen       |
| `first`             | `INTEGER` |                                                              | The number of the first element (board or player) to consider   |
| `last`              | `INTEGER` |                                                              | The number of the last element (board or player) to consider    |
| `fixed_boards_str`  | `TEXT`    |                                                              | Board numbers separated by commas                               |
| `last_update`       | `TEXT`    | NOT NULL                                                     | The date the set was last modified                              |
| `fixed_board_order` | `TEXT`    |                                                              | The way to order fixed boards: `pairing`, `board` or `specific` |

### `team` table (teams in team tournaments)

| Field            | Type      | Constraint                                       | Description                                                 |
|------------------|-----------|--------------------------------------------------|-------------------------------------------------------------|
| `id`             | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT       | The team ID                                                 |
| `tournament_id`  | `INTEGER` | REFERENCES `tournament`(`id`) ON DELETE SET NULL | The assigned tournament (`NULL` = unassigned, event-scoped) |
| `name`           | `TEXT`    | NOT NULL                                         | The team name                                               |
| `pairing_number` | `INTEGER` |                                                  | The team's pairing number in the tournament                 |
| `captain_id`     | `INTEGER` | REFERENCES `player`(`id`) ON DELETE SET NULL     | The team captain, if a registered player                    |
| `captain_name`   | `TEXT`    |                                                  | The captain's name (free text, e.g. non-playing captain)    |
| `group_id`       | `INTEGER` | REFERENCES `team_group`(`id`) ON DELETE SET NULL | The team's group (club / league / etc.), if any             |
| `federation`     | `TEXT`    |                                                  | The team's federation code                                  |
| `check_in`       | `INTEGER` | NOT NULL<br/>DEFAULT 0                           | Boolean: whether the team has checked in                    |

### `team_board` table (team-vs-team matches)

| Field                     | Type      | Constraint                                                   | Description                                                                                         |
|---------------------------|-----------|--------------------------------------------------------------|-----------------------------------------------------------------------------------------------------|
| `id`                      | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The team match ID                                                                                   |
| `tournament_id`           | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament ID                                                                                   |
| `round`                   | `INTEGER` | NOT NULL                                                     | The round number                                                                                    |
| `team_a_id`               | `INTEGER` | NOT NULL<br/>REFERENCES `team`(`id`) ON DELETE CASCADE       | One of the two teams (symmetric; colors via `color_pattern`)                                        |
| `team_b_id`               | `INTEGER` | REFERENCES `team`(`id`) ON DELETE CASCADE                    | The other team (`NULL` = bye)                                                                       |
| `index`                   | `INTEGER` |                                                              | Table slot (0-based). `NULL` for hidden byes (HPB/FPB/ZPB) that don't sit at a table                |
| `last_result_update`      | `TEXT`    |                                                              | Timestamp of the last result update                                                                 |
| `bye_type`                | `TEXT`    |                                                              | Bye type when `team_b_id` is NULL (PAB/HPB/FPB/ZPB); `NULL` for regular pairings                    |
| `knockout_winner_team_id` | `INTEGER` |                                                              | In a knock-out, the team the arbiter designated as the winner of a level match no tie-break settles |

### `team_group` table (reusable team groupings)

> [!NOTE]
> :information_source: Event-level groupings (club, league, etc.). Teams reference a group via `team`.`group_id`; used downstream to keep teams in the same group from being paired together.

| Field  | Type      | Constraint                                 | Description         |
|--------|-----------|--------------------------------------------|---------------------|
| `id`   | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The team group ID   |
| `name` | `TEXT`    | NOT NULL                                   | The team group name |

### `team_pairing_block` table (prohibited team pairings)

| Field           | Type      | Constraint                                                   | Description                                                |
|-----------------|-----------|--------------------------------------------------------------|------------------------------------------------------------|
| `id`            | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The block entry ID                                         |
| `tournament_id` | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament ID                                          |
| `round`         | `INTEGER` |                                                              | The round to block on; `NULL` = block for all rounds       |
| `team_a_id`     | `INTEGER` | NOT NULL<br/>REFERENCES `team`(`id`) ON DELETE CASCADE       | First team in the prohibited pair                          |
| `team_b_id`     | `INTEGER` | NOT NULL<br/>REFERENCES `team`(`id`) ON DELETE CASCADE       | Second team in the prohibited pair                         |
| `reason`        | `TEXT`    |                                                              | Optional explanation (e.g. same club, won previous rounds) |

### `team_point_adjustment` table (manual team point bonuses / penalties)

| Field           | Type      | Constraint                                                   | Description                         |
|-----------------|-----------|--------------------------------------------------------------|-------------------------------------|
| `id`            | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The adjustment ID                   |
| `tournament_id` | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament ID                   |
| `team_id`       | `INTEGER` | NOT NULL<br/>REFERENCES `team`(`id`) ON DELETE CASCADE       | The adjusted team                   |
| `round`         | `INTEGER` | NOT NULL                                                     | The round the adjustment applies to |
| `mp_delta`      | `REAL`    | NOT NULL<br/>DEFAULT 0                                       | Match-point delta (may be negative) |
| `gp_delta`      | `REAL`    | NOT NULL<br/>DEFAULT 0                                       | Game-point delta (may be negative)  |
| `reason`        | `TEXT`    |                                                              | Optional explanation                |
|                 |           | UNIQUE(`tournament_id`, `team_id`, `round`)                  |                                     |

### `team_round_lineup` table (team lineups per round)

| Field       | Type      | Constraint                                                             | Description                                              |
|-------------|-----------|------------------------------------------------------------------------|----------------------------------------------------------|
| `team_id`   | `INTEGER` | NOT NULL<br/>REFERENCES `team`(`id`) ON DELETE CASCADE<br/>PRIMARY KEY | The team ID                                              |
| `round`     | `INTEGER` | NOT NULL<br/>PRIMARY KEY                                               | The round number                                         |
| `player_id` | `INTEGER` | NOT NULL<br/>REFERENCES `player`(`id`) ON DELETE CASCADE               | The player playing on this board for the round           |
| `index`     | `INTEGER` | NOT NULL<br/>PRIMARY KEY                                               | The board index within the team for that round (0-based) |

### `tie_break` table (tournament tie-breaks)

> [!NOTE]
> :information_source: One row per tie-break of a tournament; `index` gives the order they are applied in.

| Field           | Type      | Constraint                                                   | Description                             |
|-----------------|-----------|--------------------------------------------------------------|-----------------------------------------|
| `id`            | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The tie-break ID                        |
| `tournament_id` | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament ID                       |
| `type`          | `TEXT`    | NOT NULL                                                     | The tie-break type                      |
| `options`       | `TEXT`    | NOT NULL                                                     | The tie-break's options, in JSON format |
| `index`         | `INTEGER` | NOT NULL                                                     | The order the tie-break is applied in   |

### `timer` table (timer configurations)

| Field    | Type      | Constraint                                 | Description                                                                                                                        |
|----------|-----------|--------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------|
| `id`     | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The stopwatch identifier                                                                                                           |
| `name`   | `TEXT`    | NOT NULL<br/>UNIQUE                        | The name of the stopwatch                                                                                                          |
| `colors` | `TEXT`    |                                            | The colors used in JSON format (dictionary with keys `1'`, `2'`, and `3'`, each color is stored in hexadecimal format ``#RRGGBB``) |
| `delays` | `TEXT`    |                                            | The delays used in JSON format (dictionary with keys `'1'`, `'2'` and `'3'`, each delay is stored as an integer, in seconds)       |

### `timer_hour` table (timer hours)

| Field          | Type      | Constraint                                 | Description                                                                                                                           |
|----------------|-----------|--------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------|
| `id`           | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The timer ID                                                                                                                          |
| `uniq_id`      | `TEXT`    | NOT NULL                                   | The unique text ID of the timer (if the field is a positive integer, the timer is identified as the start of the corresponding round) |
| `timer_id`     | `INTEGER` | NOT NULL<br>REFERENCES `timer`(`id`)       | The timer ID                                                                                                                          |
| `triggered_at` | `TEXT`    |                                            | The datetime at which the timer hour is triggered (ISO format)                                                                        |
| `text_before`  | `TEXT`    |                                            | The text to display on the timer before the schedule                                                                                  |
| `text_after`   | `TEXT`    |                                            | The text to display on the timer after the schedule                                                                                   |
|                |           | UNIQUE(`uniq_id`, `timer_id`)              |                                                                                                                                       |

### `tournament` table (tournaments)

> [!NOTE]
> :information_source: The `deprecated_` fields are only present in databases carried forward from earlier versions; a database created now does not have them.

| Field                                     | Type      | Constraint                                 | Description                                                                                                                                            |
|-------------------------------------------|-----------|--------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------|
| `id`                                      | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The tournament ID                                                                                                                                      |
| `name`                                    | `TEXT`    | NOT NULL<br/>UNIQUE                        | The tournament name                                                                                                                                    |
| `index`                                   | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | The order of the tournament within its event                                                                                                           |
| `location`                                | `TEXT`    |                                            | The location of the tournament (by default the location of the event)                                                                                  |
| `start_date`                              | `TEXT`    |                                            | The start date of the tournament (`YYYY-MM-DD`)                                                                                                        |
| `stop_date`                               | `TEXT`    |                                            | The end date of the tournament (`YYYY-MM-DD`)                                                                                                          |
| `time_control_trf25`                      | `TEXT`    |                                            | The time control in TRF25 format                                                                                                                       |
| `record_illegal_moves`                    | `INTEGER` |                                            | The maximum number of illegal moves that can be recorded for a player per round                                                                        |
| `check_in_open`                           | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean: whether check-in is open for the tournament                                                                                                   |
| `dirty`                                   | `BOOLEAN` | DEFAULT 0                                  | Boolean: whether the tournament changed since the last time its screens were rendered (set by trigger)                                                 |
| `last_update`                             | `TEXT`    | NOT NULL<br/>DEFAULT ''                    | The last date the tournament was modified                                                                                                              |
| `last_player_update`                      | `TEXT`    | NOT NULL<br/>DEFAULT ''                    | The last date a player associated with this tournament was modified                                                                                    |
| `last_pairing_update`                     | `TEXT`    | NOT NULL<br/>DEFAULT ''                    | The last date a pairing associated with this tournament score was modified                                                                             |
| `first_board_number`                      | `INTEGER` |                                            | The first board number                                                                                                                                 |
| `paired_bye_result`                       | `INTEGER` |                                            | Result awarded to bye players                                                                                                                          |
| `max_byes`                                | `INTEGER` |                                            | The maximum number of byes a player can claim                                                                                                          |
| `last_rounds_no_byes`                     | `INTEGER` |                                            | The number of final rounds for which players cannot take byes                                                                                          |
| `rounds`                                  | `INTEGER` | NOT NULL<br/>DEFAULT 1                     | The tournament's round count (`0` when the pairing system settles it from its entrants or its boards)                                                  |
| `cadence`                                 | `INTEGER` | NOT NULL<br/>DEFAULT 1                     | The time control the tournament is played at, which decides the ratings in play:<br/>- `1`: standard<br/>- `2`: rapid<br/>- `3`: blitz                 |
| `rating_preference`                       | `INTEGER` |                                            | What the rating sequence amounts to (`RatingPreference`), highest or lowest of _FIDE_ and national when it compares them                               |
| `rating_sequence`                         | `TEXT`    | NOT NULL<br/>DEFAULT ''                    | The ratings retrieved, in order, in JSON format (`fide:<cadence>`, `national:f:<cadence>`, `national:n:<cadence>`), empty for the event's default      |
| `unrated_rating`                          | `INTEGER` |                                            | The rating of the players no list rates, when no plugin prescribes one; `NULL` for the event's                                                         |
| `pairing`                                 | `TEXT`    |                                            | The tournament's pairing as a string                                                                                                                   |
| `pairing_settings`                        | `TEXT`    |                                            | The tournament's pairing settings, in JSON format                                                                                                      |
| `published_round`                         | `INTEGER` |                                            | The last round whose pairings are published to the screens and the online services                                                                     |
| `round_datetimes`                         | `TEXT`    |                                            | The round schedule in JSON format ({int: datetime, None})                                                                                              |
| `criteria`                                | `TEXT`    | NOT NULL<br/>DEFAULT '{}'                  | The criteria in JSON format ({str: Any})                                                                                                               |
| `game_points`                             | `TEXT`    |                                            | Game points awarded per result (WIN, DRAW, LOSS, ZERO_POINT_BYE, PAIRING_ALLOCATED_BYE), JSON dict (replaces `three_points_for_a_win` / `pab_value`)   |
| `team_player_count`                       | `INTEGER` |                                            | Number of boards per team match. `NULL` for individual tournaments                                                                                     |
| `roster_max_size`                         | `INTEGER` |                                            | Largest number of players a team may have on its roster (`NULL` = no limit)                                                                            |
| `match_points`                            | `TEXT`    |                                            | Points awarded per team match outcome, JSON dict keyed by `Result.value` (team mode only)                                                              |
| `color_pattern`                           | `TEXT`    |                                            | Per-board color allocation pattern ID (plugin-extendable, team mode only)                                                                              |
| `team_colour_type`                        | `TEXT`    |                                            | Colour-allocation scheme for team matches (team mode only)                                                                                             |
| `primary_score`                           | `TEXT`    |                                            | Primary ranking score ID for the team standings (team mode only)                                                                                       |
| `secondary_score_for_colours`             | `INTEGER` | NOT NULL DEFAULT 1                         | Boolean: whether the secondary score is used for colour allocation                                                                                     |
| `enforce_roster_order`                    | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean: whether round lineups must follow the team roster order                                                                                       |
| `team_sort_mode`                          | `TEXT`    | NOT NULL<br/>DEFAULT 'MANUAL'              | How teams are ordered (e.g. `MANUAL`; extensible)                                                                                                      |
| `rule_set`                                | `TEXT`    |                                            | The applied rule-set ID (e.g. an FFE rule set), if any                                                                                                 |
| `rule_set_config`                         | `TEXT`    |                                            | The configuration of the rule set for the tournament, in JSON format                                                                                   |
| `prohibited_pairing_dimension`            | `TEXT`    |                                            | Grouping-dimension ID used to derive prohibited pairings (`NULL` = off)                                                                                |
| `prohibited_pairing_dimension_constraint` | `TEXT`    | NOT NULL<br/>DEFAULT 'HARD'                | How strongly the groups of the dimension are kept apart, as `prohibited_pairing_group`.`constraint_type`, or `NONE` to turn the automatic grouping off |
| `round_robin_participation_rule`          | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean: whether the round-robin &lt;50% participation rule (FIDE 6.6) applies — leavers dropped from the final standings.                             |
| `multi_period`                            | `INTEGER` | NOT NULL<br/>DEFAULT 0                     | Boolean: whether the tournament is reported to _FIDE_ in periods of at most 30 days (see `tournament_period`)                                          |
| `tie_break_rating`                        | `TEXT`    | NOT NULL<br/>DEFAULT ''                    | Which rating the rating-based tie-breaks read (FIDE C.07:10): `''` for the first, `round` for each game's own period, else a `tournament_period`(`id`) |
| `fide_mode`                               | `INTEGER` | NOT NULL<br/>DEFAULT 1                     | Boolean: whether the tournament is paired in FIDE mode (read only by the pairing systems that support it)                                              |
| `fide_mode_exit_round`                    | `INTEGER` |                                            | The round FIDE mode was left at, reported in the TRF                                                                                                   |
| `manual_pairing_round`                    | `INTEGER` |                                            | The round whose pairings are being edited by hand, until they are checked                                                                              |
| `manual_pairing_boards`                   | `TEXT`    |                                            | The boards of that round as they were before the manual edit, in JSON format, to put them back                                                         |
| `starting_rank_tie_order`                 | `TEXT`    | NOT NULL<br/>DEFAULT 'ALPHABETICAL'        | How the players with the same rating and title are ordered in the starting rank (`ALPHABETICAL`, `LOTS`)                                               |
| `starting_rank_lot_seed`                  | `INTEGER` |                                            | The seed of the drawing of lots, when the ties are drawn                                                                                               |
| `round_robin_schedule`                    | `TEXT`    |                                            | The saved schedule of a round robin (who meets whom, with which colours, in every round), which the pairings are made from, in JSON format             |
| `round_robin_schedule_draft`              | `TEXT`    |                                            | The schedule the arbiter is editing, kept until it is saved or cancelled, in JSON format                                                               |
| `deprecated_chessevent_user_id`           | `TEXT`    |                                            | _Deprecated_                                                                                                                                           |
| `deprecated_chessevent_password`          | `TEXT`    |                                            | _Deprecated_                                                                                                                                           |
| `deprecated_chessevent_event_id`          | `TEXT`    |                                            | _Deprecated_                                                                                                                                           |
| `deprecated_chessevent_tournament_name`   | `TEXT`    |                                            | _Deprecated_                                                                                                                                           |
| `deprecated_last_chessevent_download_md5` | `TEXT`    |                                            | _Deprecated_                                                                                                                                           |
| `plugin_data`                             | `TEXT`    |                                            | Additional data used by plugins, in JSON format                                                                                                        |

### `tournament_period` table (rating periods)

> [!NOTE]
> :information_source: _FIDE_ rates a tournament as one event only when it lasts 30 days or less; a longer one is cut into periods of at most 30 days, each registered and submitted as a tournament of its own. A period runs from `first_round` to the round before the next period starts at. Every tournament has one, covering all its rounds.

| Field           | Type      | Constraint                                                   | Description                                                                                        |
|-----------------|-----------|--------------------------------------------------------------|----------------------------------------------------------------------------------------------------|
| `id`            | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT                   | The period ID                                                                                      |
| `tournament_id` | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`) ON DELETE CASCADE | The tournament the period belongs to                                                               |
| `first_round`   | `INTEGER` | NOT NULL<br/>DEFAULT 1                                       | The round the period starts at; round 1 always starts one                                          |
| `plugin_data`   | `TEXT`    |                                                              | Additional data used by plugins, in JSON format — where a plugin keeps a period's own registration |
|                 |           | UNIQUE(`tournament_id`, `first_round`)                       |                                                                                                    |

### `tournament_player` table (tournament player associations)

| Field             | Type      | Constraint                                                 | Description                                                                       |
|-------------------|-----------|------------------------------------------------------------|-----------------------------------------------------------------------------------|
| `tournament_id`   | `INTEGER` | NOT NULL<br/>REFERENCES `tournament`(`id`)<br/>PRIMARY KEY | The tournament ID                                                                 |
| `player_id`       | `INTEGER` | NOT NULL<br/>REFERENCES `player`(`id`)<br/>PRIMARY KEY     | The player ID                                                                     |
| `pairing_number`  | `INTEGER` |                                                            | The player's pairing number in tournament                                         |
| `manual_tiebreak` | `INTEGER` |                                                            | The rank the arbiter settled by hand, breaking a tie the tie-breaks left standing |

## FIDE Local Database (`data_sources/fide/fide-<version>.scdb`)

Built by the application from the XML list of FIDE, see [national rating lists](national-rating-lists.md).

### `player` table (FIDE players)

| Field                | Type      | Constraint                                 | Description                            |
|----------------------|-----------|--------------------------------------------|----------------------------------------|
| `id`                 | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The player's internal ID               |
| `fide_id`            | `INTEGER` | NOT NULL<br/>UNIQUE                        | The player's _FIDE_ ID                 |
| `last_name`          | `TEXT`    | NOT NULL                                   | The player's last name                 |
| `first_name`         | `TEXT`    |                                            | The player's first name                |
| `federation`         | `TEXT`    | NOT NULL                                   | The player's federation code           |
| `gender`             | `TEXT`    | NOT NULL                                   | The player's gender (`M`, `F`)         |
| `fide_title`         | `TEXT`    |                                            | The player's open _FIDE_ title         |
| `fide_women_title`   | `TEXT`    |                                            | The player's women _FIDE_ title        |
| `standard_rating`    | `INTEGER` | NOT NULL                                   | The player's standard rating (0: none) |
| `rapid_rating`       | `INTEGER` | NOT NULL                                   | The player's rapid rating (0: none)    |
| `blitz_rating`       | `INTEGER` | NOT NULL                                   | The player's blitz rating (0: none)    |
| `year_of_birth`      | `INTEGER` | NOT NULL                                   | The player's year of birth (0: none)   |
| `k_standard`         | `INTEGER` | NOT NULL                                   | The player's standard K factor         |
| `k_rapid`            | `INTEGER` | NOT NULL                                   | The player's rapid K factor            |
| `k_blitz`            | `INTEGER` | NOT NULL                                   | The player's blitz K factor            |
| `fide_arbiter_title` | `TEXT`    | NOT NULL                                   | The player's _FIDE_ arbiter title      |

## _FFE_ Local Database (`tmp/ffe/ffe.db`)

> [!NOTE]
> :information_source: This database is managed by plugin `ffe`.

### `player` table (_FFE_ players)

| Field                | Type      | Constraint                                 | Description                                      |
|----------------------|-----------|--------------------------------------------|--------------------------------------------------|
| `id`                 | `INTEGER` | NOT NULL<br/>PRIMARY KEY<br/>AUTOINCREMENT | The player's internal ID                         |
| `fide_id`            | `INTEGER` | NOT NULL                                   | The player's _FFE_ ID                            |
| `last_name`          | `TEXT`    | NOT NULL                                   | The player's last name                           |
| `first_name`         | `TEXT`    |                                            | The player's first name                          |
| `date_of_birth`      | `TEXT`    |                                            | The player's date of birth in YYYY-MM-DD format  |
| `gender`             | `INTEGER` | NOT NULL                                   | The player's gender (1: Man, 2: Woman, 9: Other) |
| `ffe_licence_number` | `TEXT`    |                                            | The player's licence number (Xnnnnn)             |
| `ffe_licence`        | `INTEGER` | NOT NULL                                   | The player's licence type (1: None, 2: A, 3: B)  |
| `federation`         | `TEXT`    | NOT NULL                                   | The player's federation code                     |
| `league`             | `TEXT`    |                                            | The player's _FFE_ league (3-letter) code        |
| `city`               | `TEXT`    |                                            | The city of the player's club                    |
| `club`               | `TEXT`    |                                            | The player's club name                           |
| `fide_id`            | `INTEGER` |                                            | The player's _FIDE_ ID (if any)                  |
| `fide_title`         | `TEXT`    | NOT NULL                                   | The player's _FIDE_ title                        |
| `standard_rating`    | `INTEGER` | NOT NULL                                   | The player's standard rating                     |
| `rapid_rating`       | `INTEGER` | NOT NULL                                   | The player's rapid rating                        |
| `blitz_rating`       | `INTEGER` | NOT NULL                                   | The player's blitz rating                        |
| `ffe_arbiter_title`  | `TEXT`    | NOT NULL                                   | The player's _FFE_ arbiter title                 |

## National Local Databases (`data_sources/<federation>/<federation>-<version>.scdb`)

The rating lists of the federations converted by the application itself (see [national rating lists](national-rating-lists.md)) share one schema, whatever the list carries: the fields a list lacks are left `NULL`.

### `player` table (national players)

| Field                  | Type      | Constraint               | Description                                                            |
|------------------------|-----------|--------------------------|------------------------------------------------------------------------|
| `national_id`          | `TEXT`    | NOT NULL<br/>PRIMARY KEY | The player's identifier in the federation                              |
| `last_name`            | `TEXT`    | NOT NULL                 | The player's last name                                                 |
| `first_name`           | `TEXT`    | NOT NULL                 | The player's first name                                                |
| `last_name_key`        | `TEXT`    | NOT NULL                 | The last name searched on: Latin letters, no accent, no case           |
| `first_name_key`       | `TEXT`    | NOT NULL                 | The first name searched on, likewise                                   |
| `year_of_birth`        | `INTEGER` |                          | The player's year of birth                                             |
| `date_of_birth`        | `TEXT`    |                          | The player's date of birth in YYYY-MM-DD format                        |
| `gender`               | `TEXT`    | NOT NULL                 | The player's gender (`M`, `F`, or empty when the list has none)        |
| `title`                | `TEXT`    | NOT NULL                 | The player's _FIDE_ title                                              |
| `federation`           | `TEXT`    | NOT NULL                 | The player's federation code                                           |
| `club`                 | `TEXT`    |                          | The player's club (or what the list has closest: a region, a city)     |
| `fide_id`              | `INTEGER` |                          | The player's _FIDE_ ID                                                 |
| `standard_rating`      | `INTEGER` |                          | The player's national standard rating                                  |
| `rapid_rating`         | `INTEGER` |                          | The player's national rapid rating                                     |
| `blitz_rating`         | `INTEGER` |                          | The player's national blitz rating                                     |
| `fide_standard_rating` | `INTEGER` |                          | The player's _FIDE_ standard rating, as the list gives it              |
| `fide_rapid_rating`    | `INTEGER` |                          | The player's _FIDE_ rapid rating, as the list gives it                 |
| `fide_blitz_rating`    | `INTEGER` |                          | The player's _FIDE_ blitz rating, as the list gives it                 |

## FRA Schools Local Database (`tmp/fra_schools/fra_schools.db`)

> [!NOTE]
> :information_source: This database is managed by plugin `fra_schools`.

### `department` table (French departments)

| Field  | Type   | Constraint | Description                                           |
|--------|--------|------------|-------------------------------------------------------|
| `id`   | `TEXT` | NOT NULL   | The department's ID (`01` to `988`)                   |
| `name` | `TEXT` | NOT NULL   | The department's name (`Ain` to `Nouvelle Calédonie`) |

### `school` table (schools)

| Field         | Type      | Constraint | Description                                       |
|---------------|-----------|------------|---------------------------------------------------|
| `id`          | `INTEGER` | NOT NULL   | The school's internal ID                          |
| `code`        | `TEXT`    | NOT NULL   | The school's code (`DEPnnnnL`)                    |
| `name`        | `TEXT`    | NOT NULL   | The school's name                                 |
| `postal_code` | `TEXT`    | NOT NULL   | The school's postal code                          |
| `department`  | `TEXT`    |            | The school's department (if any)                  |
| `city`        | `TEXT`    | NOT NULL   | The school's city                                 |
| `type`        | `TEXT`    | NOT NULL   | The school's type (`Ecole`, `Collège` or `Lycée`) |
| `private`     | `INTEGER` | NOT NULL   | Boolean: `0` if public, `1` if private            |
