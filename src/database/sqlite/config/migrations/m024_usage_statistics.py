from database.sqlite.migration import BaseMigration


class Migration(BaseMigration):
    """Adds the anonymous usage statistics, and the setting they are sent
    under.

    The installation ID is drawn the first time a ping is sent, and is not the
    computer's key: the key is known to the accounts the computer signs in to,
    the ID to nothing but the statistics.
    """

    def forward(self) -> None:
        self.database.execute(
            'ALTER TABLE `info` ADD `usage_statistics` INTEGER NOT NULL DEFAULT 1'
        )
        self.database.execute('ALTER TABLE `info` ADD `installation_id` TEXT')
        self.database.execute('ALTER TABLE `info` ADD `last_usage_ping` TEXT')

    def backward(self) -> None:
        self.database.execute('ALTER TABLE `info` DROP COLUMN `last_usage_ping`')
        self.database.execute('ALTER TABLE `info` DROP COLUMN `installation_id`')
        self.database.execute('ALTER TABLE `info` DROP COLUMN `usage_statistics`')
