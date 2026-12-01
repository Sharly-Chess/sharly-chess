from database.sqlite.migration import BaseMigration


class Migration(BaseMigration):
    """Adds the name the server is reached at on the local network, chosen by
    the user (None for the default name)."""

    def forward(self) -> None:
        self.database.execute('ALTER TABLE `info` ADD `local_host_name` TEXT')

    def backward(self) -> None:
        self.database.execute('ALTER TABLE `info` DROP COLUMN `local_host_name`')
