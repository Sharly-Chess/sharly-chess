from database.sqlite.migration import BaseMigration


class Migration(BaseMigration):
    """A menu can show a timer of its own on all its screens, as a rotator
    does.
    """

    @staticmethod
    def are_foreign_keys_enabled() -> bool:
        return False

    def forward(self) -> None:
        self.database.execute(
            'ALTER TABLE `menu` ADD `timer_id` INTEGER '
            'REFERENCES `timer`(`id`) ON DELETE SET NULL'
        )

    def backward(self) -> None:
        # SQLite cannot drop a column holding a foreign key.
        self.database.execute(
            'CREATE TABLE `menu_copy` ('
            '   `id` INTEGER NOT NULL,'
            '   `name` TEXT,'
            '   `default_type` TEXT,'
            "   `submenu_mode` TEXT NOT NULL DEFAULT 'automatic',"
            '   PRIMARY KEY(`id` AUTOINCREMENT)'
            ')'
        )
        fields = '`id`, `name`, `default_type`, `submenu_mode`'
        self.database.execute(
            f'INSERT INTO `menu_copy` ({fields}) SELECT {fields} FROM `menu`'
        )
        self.database.execute('DROP TABLE `menu`')
        self.database.execute('ALTER TABLE `menu_copy` RENAME TO `menu`')
