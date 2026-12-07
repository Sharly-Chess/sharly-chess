from database.sqlite.migration import BaseMigration


class Migration(BaseMigration):
    """Holds the Sharly-Chess.com account this computer is signed in to.

    The account belongs to the computer rather than to an event: an arbiter
    signs in once on the laptop they work from, and every feature that acts on
    their behalf on the site uses the same sign-in. The columns hold nothing
    until someone signs in.
    """

    def forward(self) -> None:
        self.database.execute('ALTER TABLE `info` ADD `account_access_token` TEXT')
        self.database.execute('ALTER TABLE `info` ADD `account_refresh_token` TEXT')
        self.database.execute('ALTER TABLE `info` ADD `account_token_expires_at` REAL')

    def backward(self) -> None:
        self.database.execute(
            'ALTER TABLE `info` DROP COLUMN `account_token_expires_at`'
        )
        self.database.execute('ALTER TABLE `info` DROP COLUMN `account_refresh_token`')
        self.database.execute('ALTER TABLE `info` DROP COLUMN `account_access_token`')
