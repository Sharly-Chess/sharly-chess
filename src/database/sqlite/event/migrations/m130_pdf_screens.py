from database.sqlite.migration import BaseMigration

SCREEN_TYPE = 'pdf'
COLUMNS: dict[str, str] = {
    'pdf_data': 'BLOB',
    'pdf_name': 'TEXT',
    'pdf_pages': 'TEXT',
}


class Migration(BaseMigration):
    """A PDF screen shows the pages of a document, stored with it. How the
    pages are shown is stored in the columns of the slider screens."""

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
