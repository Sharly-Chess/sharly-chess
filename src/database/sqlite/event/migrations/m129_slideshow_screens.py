from database.sqlite.migration import BaseMigration

SCREEN_TYPE = 'slideshow'
COLUMNS: dict[str, str] = {
    'slideshow_id': 'TEXT',
    'slideshow_delay': 'INTEGER NOT NULL DEFAULT 15',
    'slideshow_random': 'INTEGER NOT NULL DEFAULT 0',
    'slideshow_rows': 'INTEGER NOT NULL DEFAULT 1',
    'slideshow_columns': 'INTEGER NOT NULL DEFAULT 1',
    'slideshow_background': "TEXT NOT NULL DEFAULT 'blur'",
    'slideshow_transition': "TEXT NOT NULL DEFAULT 'fade'",
    'slideshow_columns_transition': "TEXT NOT NULL DEFAULT 'replace'",
    'slideshow_navigation': 'INTEGER NOT NULL DEFAULT 1',
}


class Migration(BaseMigration):
    """A slideshow screen shows one of the slideshows of the application, stored in
    a folder of `custom/slideshows`: the event only knows the name of the folder,
    and how each screen shows the images.
    """

    @staticmethod
    def are_foreign_keys_enabled() -> bool:
        return False

    def forward(self) -> None:
        for column, definition in COLUMNS.items():
            self.database.execute(f'ALTER TABLE `screen` ADD `{column}` {definition}')

    def backward(self) -> None:
        shown = f"(SELECT `id` FROM `screen` WHERE `type` = '{SCREEN_TYPE}')"
        for table in ('rotating_screen', 'menu_item', 'display_controller_item'):
            self.database.execute(f'DELETE FROM `{table}` WHERE `screen_id` IN {shown}')
        self.database.execute(
            'UPDATE `display_controller` SET `screen_id` = NULL '
            f'WHERE `screen_id` IN {shown}'
        )
        self.database.execute(f"DELETE FROM `screen` WHERE `type` = '{SCREEN_TYPE}'")
        self.database.execute(
            f"DELETE FROM `menu_item` WHERE `screen_type` = '{SCREEN_TYPE}'"
        )
        self.database.execute(
            'UPDATE `menu` SET `default_type` = NULL '
            f"WHERE `default_type` = '{SCREEN_TYPE}'"
        )
        for column in COLUMNS:
            self.database.execute(f'ALTER TABLE `screen` DROP COLUMN `{column}`')
