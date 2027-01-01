from database.sqlite.migration import BaseMigration


class Migration(BaseMigration):
    """An image screen can show the pages of an uploaded PDF document, stored
    like an uploaded image, and has the pages to show. It keeps the name of the
    file uploaded, its name by default. Its background is chosen
    as that of the slideshow screens, and stored in the same column, like the way
    the pages follow one another: only when asked to, by a column."""

    def forward(self) -> None:
        self.database.execute('ALTER TABLE `screen` ADD `background_image_name` TEXT')
        self.database.execute('ALTER TABLE `screen` ADD `pdf_pages` TEXT')
        self.database.execute(
            'UPDATE `screen` SET `slideshow_background` = '
            "CASE WHEN `background_blurred` THEN 'blur' ELSE 'color' END, "
            "`slideshow_delay` = 0, `slideshow_transition` = 'slide', "
            "`slideshow_columns_transition` = 'shift' "
            "WHERE `type` = 'image'"
        )
        self.database.execute('ALTER TABLE `screen` DROP COLUMN `background_blurred`')

    def backward(self) -> None:
        self.database.execute(
            'ALTER TABLE `screen` ADD `background_blurred` INTEGER NOT NULL DEFAULT 0'
        )
        self.database.execute(
            'UPDATE `screen` SET `background_blurred` = '
            "(`slideshow_background` = 'blur') WHERE `type` = 'image'"
        )
        # The screens are kept, without the document they could not show.
        self.database.execute(
            'UPDATE `screen` SET `background_image` = NULL '
            "WHERE `background_image` LIKE 'data:application/pdf%'"
        )
        self.database.execute('ALTER TABLE `screen` DROP COLUMN `pdf_pages`')
        self.database.execute(
            'ALTER TABLE `screen` DROP COLUMN `background_image_name`'
        )
