from database.sqlite.migration import BaseMigration

SCREEN_TYPE = 'championship-ranking'
CHAMPIONSHIP_COLUMNS = {
    'championship_uniq_id': 'TEXT',
    'championship_category_id': 'INTEGER',
}
FAMILY_COLUMNS = {
    'id': 'INTEGER NOT NULL',
    'uniq_id': 'TEXT NOT NULL',
    'type': 'TEXT NOT NULL',
    'public': 'INTEGER',
    'name': 'TEXT',
    'players_show_unpaired': 'INTEGER',
    'columns': 'INTEGER',
    'menu_text': 'TEXT NOT NULL',
    'timer_id': 'INTEGER',
    'tournament_id': 'INTEGER',
    'range': 'TEXT',
    'first': 'INTEGER',
    'last': 'INTEGER',
    'parts': 'INTEGER',
    'number': 'INTEGER',
    'input_exit_button': 'INTEGER',
    'message_default': 'INTEGER NOT NULL DEFAULT 1',
    'message_text': 'TEXT',
    'ranking_crosstable': 'INTEGER',
    'ranking_round': 'INTEGER',
    'ranking_min_points': 'FLOAT',
    'ranking_max_points': 'FLOAT',
    'font_size': 'INTEGER',
    'players_player_format': 'INT',
    'players_board_format': 'INT',
    'players_opponent_format': 'INT',
    'last_update': "TEXT NOT NULL DEFAULT ''",
    'fixed_board_order': 'TEXT',
    'boards_hide_players': 'INTEGER',
    'accepts_input': 'INTEGER NOT NULL DEFAULT 0',
    'page_delay': 'INTEGER',
    'ranking_hidden_columns': 'TEXT',
    'check_in_show_members': 'INTEGER NOT NULL DEFAULT 0',
}


class Migration(BaseMigration):
    """A screen or a paged screen can show the ranking of a championship.

    The championship is named by its unique id, as it lives in a file of its
    own, and the ranking shown is the general one, or the one of a category of
    the championship. A paged screen shows either a tournament or a
    championship, so its tournament becomes optional.
    """

    @staticmethod
    def are_foreign_keys_enabled() -> bool:
        return False

    def _rebuild_family(self, columns: dict[str, str]) -> None:
        definitions = ', '.join(
            f'`{name}` {definition}' for name, definition in columns.items()
        )
        self.database.execute(
            f'CREATE TABLE `family_copy` ({definitions}, '
            'PRIMARY KEY(`id` AUTOINCREMENT), '
            'UNIQUE(`uniq_id`), '
            'FOREIGN KEY (`timer_id`) REFERENCES `timer`(`id`) ON DELETE SET NULL, '
            'FOREIGN KEY (`tournament_id`) REFERENCES `tournament`(`id`) '
            'ON DELETE CASCADE)'
        )
        names = ', '.join(f'`{name}`' for name in FAMILY_COLUMNS)
        self.database.execute(
            f'INSERT INTO `family_copy` ({names}) SELECT {names} FROM `family`'
        )
        self.database.execute('DROP TABLE `family`')
        self.database.execute('ALTER TABLE `family_copy` RENAME TO `family`')

    def forward(self) -> None:
        self._rebuild_family(FAMILY_COLUMNS | CHAMPIONSHIP_COLUMNS)
        for name, definition in CHAMPIONSHIP_COLUMNS.items():
            self.database.execute(f'ALTER TABLE `screen` ADD `{name}` {definition}')

    def backward(self) -> None:
        for table in ('screen', 'family'):
            shown = f"(SELECT `id` FROM `{table}` WHERE `type` = '{SCREEN_TYPE}')"
            for item_table in (
                'rotating_screen',
                'menu_item',
                'display_controller_item',
            ):
                self.database.execute(
                    f'DELETE FROM `{item_table}` WHERE `{table}_id` IN {shown}'
                )
            self.database.execute(
                f'UPDATE `display_controller` SET `{table}_id` = NULL '
                f'WHERE `{table}_id` IN {shown}'
            )
            self.database.execute(
                f"DELETE FROM `{table}` WHERE `type` = '{SCREEN_TYPE}'"
            )
        self.database.execute(
            f"DELETE FROM `menu_item` WHERE `screen_type` = '{SCREEN_TYPE}'"
        )
        self.database.execute(
            'UPDATE `menu` SET `default_type` = NULL '
            f"WHERE `default_type` = '{SCREEN_TYPE}'"
        )
        for name in CHAMPIONSHIP_COLUMNS:
            self.database.execute(f'ALTER TABLE `screen` DROP COLUMN `{name}`')
        self._rebuild_family(FAMILY_COLUMNS | {'tournament_id': 'INTEGER NOT NULL'})
