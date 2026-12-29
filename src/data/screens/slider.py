"""The sliders: series of images shown one after the other on the slider
screens.

A slider is a folder of ``custom/sliders``: a ``slider.toml`` file holding its
name, its description, its creator, how its images are shown
(``SliderSettings``) and their list, and an ``images`` folder holding them. The sliders are those of the application,
available for all the events, whose slider screens store the name of the folder
and settings of their own, which are those of the slider when the screen is
created."""

import hashlib
import io
import json
import logging
import re
import shutil
import threading
import tomllib
import zipfile
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from functools import cached_property
from pathlib import Path
from typing import Any, ClassVar

import toml
from PIL import Image, ImageOps

from common import CUSTOM_SLIDERS_DIR
from common.background import image_background_color
from common.exception import InvalidFileNameException, SharlyChessException
from common.i18n import _
from common.i18n.utils import normalized_key, unicode_normalize
from common.logger import get_logger
from utils import Utils
from utils.file import child_path, shutil_delete_onexc

logger: logging.Logger = get_logger()

SLIDER_FILE_NAME: str = 'slider.toml'
IMAGES_SUBDIR: str = 'images'

SVG_EXTENSION: str = '.svg'
#: The formats every browser shows, by the name the imaging library gives
#: them; the other ones it opens are converted.
IMAGE_FORMAT_EXTENSIONS: dict[str, str] = {
    'JPEG': '.jpg',
    'PNG': '.png',
    'GIF': '.gif',
    'WEBP': '.webp',
}
#: The largest side of the images, in pixels: a photo shows no better on a
#: screen beyond this size, and takes longer to load.
MAX_IMAGE_SIDE: int = 2560
JPEG_QUALITY: int = 88
#: What an archive may hold once extracted.
MAX_ARCHIVE_CONTENT_BYTES: int = 2 * 1024 * 1024 * 1024
MAX_FILE_STEM_LENGTH: int = 60

_COLOR_RE: re.Pattern[str] = re.compile(r'#[0-9a-fA-F]{6}')


class SliderError(SharlyChessException):
    """Raised when a slider cannot be read or written, with a message for the
    user."""


class SliderNotFoundError(SliderError):
    def __init__(self, slider_id: str):
        super().__init__(_('Slider [{id}] not found.').format(id=slider_id))


class SliderBackground(StrEnum):
    """What the images are laid on."""

    BLUR = 'blur'
    IMAGES = 'images'
    COLOR = 'color'


class SliderTransition(StrEnum):
    """How the images take the place of the previous ones on the screens."""

    NONE = 'none'
    FADE = 'fade'
    SLIDE = 'slide'
    WIPE = 'wipe'
    ZOOM = 'zoom'

    @classmethod
    def options(cls) -> dict[str, str]:
        return {transition.value: transition.label for transition in cls}

    @property
    def label(self) -> str:
        match self:
            case SliderTransition.NONE:
                return _('No transition')
            case SliderTransition.FADE:
                return _('Fade')
            case SliderTransition.SLIDE:
                return _('Slide from the right')
            case SliderTransition.WIPE:
                return _('Wipe from the right')
            case SliderTransition.ZOOM:
                return _('Fade and zoom')


@dataclass(frozen=True)
class SliderImage:
    """An image of a slider: a file of its folder."""

    file: str
    #: The colour the image is laid on, read when it is added: empty when none
    #: can be read (a drawing, a transparent image), ``None`` when unread.
    color: str | None = field(default=None, compare=False)

    @cached_property
    def id(self) -> str:
        """Identifies the image in its slider, in the addresses and forms."""
        return hashlib.sha256(self.file.encode()).hexdigest()[:16]

    @property
    def stored_value(self) -> dict[str, str]:
        value = {'file': self.file}
        return value if self.color is None else value | {'color': self.color}

    @classmethod
    def from_stored_value(cls, value: Any) -> SliderImage | None:
        """The image written in the file of a slider, ``None`` when it is not
        one: the file may have been edited by hand."""
        if not isinstance(value, dict):
            return None
        color = value.get('color')
        if color != '' and not (isinstance(color, str) and _COLOR_RE.fullmatch(color)):
            color = None
        if (file := value.get('file')) and isinstance(file, str):
            return cls(file=file, color=color)
        return None


def natural_key(name: str) -> list[tuple[int, int, str]]:
    """Sorts the names by the numbers they hold: ``image2`` before
    ``image10``."""
    return [
        (0, int(part), '') if part.isdecimal() else (1, 0, part)
        for part in re.split(r'(\d+)', normalized_key(name))
        if part
    ]


@dataclass(frozen=True)
class SliderSettings:
    """How the images of a slider are shown."""

    DEFAULT_DELAY: ClassVar[int] = 15
    MIN_DELAY: ClassVar[int] = 1
    MAX_DELAY: ClassVar[int] = 3600
    #: The most rows, and columns, of images shown at a time.
    MAX_CELLS: ClassVar[int] = 10
    DEFAULT_BACKGROUND: ClassVar[SliderBackground] = SliderBackground.COLOR
    DEFAULT_BACKGROUND_COLOR: ClassVar[str] = '#000000'
    DEFAULT_TRANSITION: ClassVar[SliderTransition] = SliderTransition.FADE

    delay: int = DEFAULT_DELAY
    random: bool = False
    #: The images shown at a time are laid on this number of rows and columns.
    rows: int = 1
    columns: int = 1
    background: SliderBackground = DEFAULT_BACKGROUND
    background_color: str = DEFAULT_BACKGROUND_COLOR
    transition: SliderTransition = DEFAULT_TRANSITION

    @property
    def fields(self) -> dict[str, Any]:
        """The settings by the names of the fields of the stored screens and
        of the forms."""
        return {
            'slider_delay': self.delay,
            'slider_random': self.random,
            'slider_rows': self.rows,
            'slider_columns': self.columns,
            'slider_background': self.background.value,
            'background_color': self.background_color,
            'slider_transition': self.transition.value,
        }

    @classmethod
    def from_fields(cls, fields: dict[str, Any]) -> SliderSettings:
        return cls(
            delay=fields['slider_delay'],
            random=fields['slider_random'],
            rows=fields['slider_rows'],
            columns=fields['slider_columns'],
            background=SliderBackground(fields['slider_background']),
            background_color=fields['background_color'],
            transition=SliderTransition(fields['slider_transition']),
        )

    @classmethod
    def from_toml_data(cls, data: dict[str, Any]) -> SliderSettings:
        """The settings written in the file of a slider. One written by hand
        with a value that is not accepted takes its default."""

        def number(key: str, minimum: int, maximum: int, default: int) -> int:
            value = data.get(key)
            if isinstance(value, bool) or not isinstance(value, int):
                return default
            return value if minimum <= value <= maximum else default

        color = data.get('background_color')
        background = data.get('background')
        transition = data.get('transition')
        return cls(
            delay=number('delay', cls.MIN_DELAY, cls.MAX_DELAY, cls.DEFAULT_DELAY),
            random=data.get('random') is True,
            rows=number('rows', 1, cls.MAX_CELLS, 1),
            columns=number('columns', 1, cls.MAX_CELLS, 1),
            background=SliderBackground(background)
            if isinstance(background, str) and background in SliderBackground
            else cls.DEFAULT_BACKGROUND,
            background_color=color
            if isinstance(color, str) and _COLOR_RE.fullmatch(color)
            else cls.DEFAULT_BACKGROUND_COLOR,
            transition=SliderTransition(transition)
            if isinstance(transition, str) and transition in SliderTransition
            else cls.DEFAULT_TRANSITION,
        )

    @property
    def toml_data(self) -> dict[str, Any]:
        return {
            'delay': self.delay,
            'random': self.random,
            'rows': self.rows,
            'columns': self.columns,
            'background': self.background.value,
            'background_color': self.background_color,
            'transition': self.transition.value,
        }

    def image_background_color(self, image: SliderImage) -> str:
        """The colour an image is laid on when it is not blurred."""
        if self.background == SliderBackground.IMAGES and image.color:
            return image.color
        return self.background_color


class _SliderTomlEncoder(toml.TomlEncoder):
    """Writes the texts as JSON, whose strings are also those of TOML: the
    library writes some of those holding a backslash in a way that cannot be
    read back."""

    def __init__(self) -> None:
        super().__init__()
        self.dump_funcs[str] = self._dump_text

    @staticmethod
    def _dump_text(value: str) -> str:
        return json.dumps(value, ensure_ascii=False).replace('\x7f', '\\u007f')


@dataclass
class AddedImages:
    """What became of the files given to a slider."""

    count: int = 0
    ignored: list[str] = field(default_factory=list)


@dataclass
class Slider:
    """A slider, as its folder describes it."""

    id: str
    name: str
    settings: SliderSettings = SliderSettings()
    images: list[SliderImage] = field(default_factory=list)
    description: str = ''
    creator: str = ''

    @property
    def folder(self) -> Path:
        return child_path(CUSTOM_SLIDERS_DIR, self.id)

    @property
    def file(self) -> Path:
        return self.folder / SLIDER_FILE_NAME

    @property
    def images_folder(self) -> Path:
        return self.folder / IMAGES_SUBDIR

    def image_path(self, image: SliderImage) -> Path | None:
        """The file of an image, ``None`` when it was removed from the
        folder."""
        try:
            path = child_path(self.images_folder, image.file)
        except InvalidFileNameException:
            return None
        return path if path.is_file() else None

    def image_version(self, image: SliderImage) -> int | None:
        """Changes with the contents of the file of an image, for the browsers
        to keep a copy of it until then."""
        path = self.image_path(image)
        try:
            return path.stat().st_mtime_ns if path else None
        except OSError:
            return None

    def is_missing(self, image: SliderImage) -> bool:
        return self.image_path(image) is None

    @property
    def missing_images(self) -> list[SliderImage]:
        return [image for image in self.images if self.is_missing(image)]

    @property
    def shown_images(self) -> list[SliderImage]:
        """The images the screens show: a missing file is skipped."""
        return [image for image in self.images if not self.is_missing(image)]

    def image(self, image_id: str) -> SliderImage | None:
        return next((image for image in self.images if image.id == image_id), None)

    @classmethod
    def load(cls, slider_id: str) -> Slider:
        """The slider stored in the folder *slider_id*. Raises a
        ``SliderError`` when there is none or when it cannot be read."""
        try:
            file = child_path(CUSTOM_SLIDERS_DIR, slider_id) / SLIDER_FILE_NAME
            content = file.read_text(encoding='utf-8-sig')
        except InvalidFileNameException, FileNotFoundError, NotADirectoryError:
            raise SliderNotFoundError(slider_id) from None
        except (OSError, UnicodeDecodeError) as error:
            raise cls._unreadable_error(slider_id, error) from error
        return cls.from_toml(slider_id, content)

    @staticmethod
    def _unreadable_error(slider_id: str, error: Exception) -> SliderError:
        return SliderError(
            _('The file of slider [{id}] cannot be read: {error}').format(
                id=slider_id, error=error
            )
        )

    @classmethod
    def from_toml(cls, slider_id: str, content: str) -> Slider:
        """The slider described by *content*, which may have been written by
        hand."""
        try:
            data = tomllib.loads(content)
        except tomllib.TOMLDecodeError as error:
            raise cls._unreadable_error(slider_id, error) from error

        def text(key: str) -> str:
            value = data.get(key)
            return value.strip() if isinstance(value, str) else ''

        images = data.get('images')
        return cls(
            id=slider_id,
            name=text('name') or slider_id,
            description=text('description'),
            creator=text('creator'),
            settings=SliderSettings.from_toml_data(data),
            # An image listed twice is only kept once.
            images=list(
                dict.fromkeys(
                    image
                    for value in (images if isinstance(images, list) else [])
                    if (image := SliderImage.from_stored_value(value))
                )
            ),
        )

    def to_toml(self) -> str:
        return toml.dumps(
            {
                'name': self.name,
                'description': self.description,
                'creator': self.creator,
                **self.settings.toml_data,
                'images': [image.stored_value for image in self.images],
            },
            encoder=_SliderTomlEncoder(),
        )


def _background_color(data: bytes) -> str:
    return image_background_color(data) or ''


def _modified_at(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return None


class SliderLibrary:
    """Reads and writes the sliders of the application."""

    #: The sliders are read, changed and written back by the requests of
    #: several users.
    _lock: ClassVar[threading.RLock] = threading.RLock()

    # ----------------------------------------------------------------- reading

    @staticmethod
    def sliders() -> list[Slider]:
        """The sliders that can be read, by name."""
        sliders: list[Slider] = []
        if CUSTOM_SLIDERS_DIR.is_dir():
            for file in CUSTOM_SLIDERS_DIR.glob(f'*/{SLIDER_FILE_NAME}'):
                try:
                    sliders.append(Slider.load(file.parent.name))
                except SliderError as error:
                    logger.warning('Slider ignored: %s', error)
        return sorted(sliders, key=lambda slider: natural_key(slider.name))

    @staticmethod
    def find(slider_id: str | None) -> Slider | None:
        """The slider of an ID, ``None`` when it does not exist (deleted, or
        that of an event coming from another computer) or cannot be read."""
        if not slider_id:
            return None
        try:
            return Slider.load(slider_id)
        except SliderNotFoundError:
            return None
        except SliderError as error:
            logger.warning('%s', error)
            return None

    @staticmethod
    def last_update(slider_id: str | None) -> datetime | None:
        """When the slider last changed, or the list of the sliders when there
        is no such slider: it may have been deleted since."""
        slider = SliderLibrary.find(slider_id)
        if slider is None:
            return _modified_at(CUSTOM_SLIDERS_DIR)
        # The date of a folder is that of the last file added or removed.
        dates = [_modified_at(path) for path in (slider.file, slider.images_folder)]
        return max((date for date in dates if date), default=None)

    # ----------------------------------------------------------------- writing

    @staticmethod
    def _slug(value: str, default: str) -> str:
        slug = re.sub(r'[^a-zA-Z0-9_-]+', '-', unicode_normalize(value)).strip('-')
        return slug[:MAX_FILE_STEM_LENGTH].strip('-') or default

    @classmethod
    def _unused_folder(cls, name: str) -> str:
        base = cls._slug(name, 'slider')
        candidate = base
        index = 2
        while (CUSTOM_SLIDERS_DIR / candidate).exists():
            candidate = f'{base}-{index}'
            index += 1
        return candidate

    @classmethod
    def unused_name(cls, name: str) -> str:
        return Utils.get_unused_item_name(
            name, [slider.name for slider in cls.sliders()]
        )

    @classmethod
    def _valid_name(cls, name: str, slider_id: str | None = None) -> str:
        """*name* once checked: the sliders are chosen by their name, which
        two of them cannot share."""
        name = name.strip()
        if not name:
            raise SliderError(_('This field is required.'))
        if any(
            slider.id != slider_id
            and normalized_key(slider.name) == normalized_key(name)
            for slider in cls.sliders()
        ):
            raise SliderError(_('This name is already used.'))
        return name

    @staticmethod
    def _write(slider: Slider) -> None:
        """Writes the file of a slider at once: a screen never reads a half of
        it."""
        slider.images_folder.mkdir(parents=True, exist_ok=True)
        temporary = slider.file.with_suffix('.tmp')
        temporary.write_text(slider.to_toml(), encoding='utf-8')
        temporary.replace(slider.file)

    @classmethod
    def create(cls, name: str) -> Slider:
        with cls._lock:
            name = cls._valid_name(name)
            slider = Slider(id=cls._unused_folder(name), name=name)
            cls._write(slider)
        logger.info('Created slider [%s].', slider.id)
        return slider

    @classmethod
    def duplicate(cls, slider_id: str, name: str) -> Slider:
        with cls._lock:
            slider = Slider.load(slider_id)
            name = cls._valid_name(name)
            source_images = slider.images_folder
            slider.id = cls._unused_folder(name)
            slider.name = name
            if source_images.is_dir():
                shutil.copytree(source_images, slider.images_folder)
            cls._write(slider)
        logger.info('Duplicated slider [%s] to [%s].', slider_id, slider.id)
        return slider

    @classmethod
    def delete(cls, slider_id: str) -> None:
        with cls._lock:
            slider = Slider.load(slider_id)
            # Without its file, the folder is no slider any more, even if a
            # file being read keeps it from being removed.
            slider.file.unlink(missing_ok=True)
            try:
                shutil.rmtree(slider.folder, onexc=shutil_delete_onexc)
            except OSError as error:
                logger.warning('Folder [%s] not removed: %s', slider.folder, error)
        logger.info('Deleted slider [%s].', slider_id)

    @classmethod
    def update(
        cls,
        slider_id: str,
        name: str,
        settings: SliderSettings,
        *,
        description: str = '',
        creator: str = '',
    ) -> Slider:
        """Changes the properties of a slider, whose folder is kept."""
        with cls._lock:
            slider = Slider.load(slider_id)
            slider.name = cls._valid_name(name, slider_id)
            # The forms send the ends of the lines the way of Windows.
            slider.description = '\n'.join(description.strip().splitlines())
            slider.creator = creator.strip()
            slider.settings = settings
            cls._write(slider)
        return slider

    # ------------------------------------------------------------------ images

    @classmethod
    def reorder_images(cls, slider_id: str, image_ids: list[str]) -> Slider:
        """Puts the images in the order of *image_ids*. Those it does not name
        (added meanwhile) stay at the end."""
        with cls._lock:
            slider = Slider.load(slider_id)
            positions = {image_id: index for index, image_id in enumerate(image_ids)}
            slider.images.sort(
                key=lambda image: positions.get(image.id, len(positions))
            )
            cls._write(slider)
        return slider

    @classmethod
    def read_colors(cls, slider_id: str) -> Slider:
        """The slider, once read the colours of the files listed by hand."""
        with cls._lock:
            slider = Slider.load(slider_id)
            unread = {
                image: path
                for image in slider.images
                if image.color is None and (path := slider.image_path(image))
            }
            if unread:
                slider.images = [
                    replace(image, color=_background_color(unread[image].read_bytes()))
                    if image in unread
                    else image
                    for image in slider.images
                ]
                cls._write(slider)
        return slider

    @classmethod
    def sort_images(cls, slider_id: str) -> Slider:
        """Puts the images in the alphabetical order of their names."""
        with cls._lock:
            slider = Slider.load(slider_id)
            slider.images.sort(key=lambda image: natural_key(image.file))
            cls._write(slider)
        return slider

    @classmethod
    def remove_images(cls, slider_id: str, image_ids: Collection[str]) -> Slider:
        """Takes images out of a slider, and their files out of the folder."""
        with cls._lock:
            slider = Slider.load(slider_id)
            removed = [image for image in slider.images if image.id in image_ids]
            paths = [path for image in removed if (path := slider.image_path(image))]
            slider.images = [image for image in slider.images if image not in removed]
            cls._write(slider)
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError as error:
                    logger.warning('Image [%s] not removed: %s', path, error)
        return slider

    @classmethod
    def add_image(cls, slider_id: str, name: str, data: bytes) -> AddedImages:
        """Adds the image whose contents are *data*, named after *name*."""
        added = AddedImages()
        with cls._lock:
            slider = Slider.load(slider_id)
            slider.images_folder.mkdir(parents=True, exist_ok=True)
            cls._add_image(slider, name, data, added)
            if added.count:
                cls._write(slider)
        return added

    @classmethod
    def add_files(cls, slider_id: str, files: Iterable[Path]) -> AddedImages:
        """Adds images to a slider, and those of the archives (.zip), by name.
        The files that are not images are left out and named in the answer."""
        added = AddedImages()
        with cls._lock:
            slider = Slider.load(slider_id)
            slider.images_folder.mkdir(parents=True, exist_ok=True)
            try:
                for file in files:
                    if file.suffix.lower() == '.zip':
                        cls._add_archive(slider, file, added)
                    else:
                        cls._add_image(slider, file.name, file.read_bytes(), added)
            finally:
                # The images added before an error are kept.
                if added.count:
                    cls._write(slider)
        return added

    @classmethod
    def _add_image(
        cls, slider: Slider, name: str, data: bytes, added: AddedImages
    ) -> SliderImage | None:
        prepared = prepared_image(name, data)
        if prepared is None:
            added.ignored.append(name)
            return None
        extension, data = prepared
        stem = cls._slug(Path(name).stem, 'image')
        file_name = f'{stem}{extension}'
        index = 2
        while (slider.images_folder / file_name).exists() or any(
            image.file == file_name for image in slider.images
        ):
            file_name = f'{stem}-{index}{extension}'
            index += 1
        (slider.images_folder / file_name).write_bytes(data)
        image = SliderImage(file=file_name, color=_background_color(data))
        slider.images.append(image)
        added.count += 1
        return image

    @staticmethod
    def _archive_members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
        members = [member for member in archive.infolist() if not member.is_dir()]
        if sum(member.file_size for member in members) > MAX_ARCHIVE_CONTENT_BYTES:
            raise SliderError(_('The contents of the archive are too large.'))
        return members

    @staticmethod
    def _read_member(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> bytes | None:
        try:
            return archive.read(member)
        except (OSError, RuntimeError, NotImplementedError, ValueError) as error:
            # A file encrypted or compressed in a way that is not read.
            logger.warning('[%s] not read: %s', member.filename, error)
            return None

    @classmethod
    def _add_archive(cls, slider: Slider, file: Path, added: AddedImages) -> None:
        try:
            with zipfile.ZipFile(file) as archive:
                members = [
                    member
                    for member in cls._archive_members(archive)
                    # What the systems leave in the archives they make.
                    if not any(
                        part.startswith(('.', '__MACOSX'))
                        for part in member.filename.split('/')
                    )
                ]
                for member in sorted(
                    members, key=lambda member: natural_key(member.filename)
                ):
                    data = cls._read_member(archive, member)
                    if data is None:
                        added.ignored.append(member.filename)
                        continue
                    cls._add_image(slider, member.filename, data, added)
        except zipfile.BadZipFile:
            raise SliderError(
                _('File [{file}] is not a valid zip archive.').format(file=file.name)
            ) from None

    # ----------------------------------------------------------------- sharing

    @staticmethod
    def _export_stem(name: str) -> str:
        """The name of the archive of a slider: only small letters, digits
        and underscores."""
        stem = re.sub(r'[-_]+', '_', Utils.name_to_uniq_id(name)).strip('_')
        return stem or 'slider'

    @classmethod
    def export_zip(cls, slider_id: str) -> tuple[str, bytes]:
        """An archive of a slider, as a file name and its contents."""
        slider = Slider.load(slider_id)
        buffer = io.BytesIO()
        with zipfile.ZipFile(
            buffer, 'w', zipfile.ZIP_DEFLATED, strict_timestamps=False
        ) as archive:
            archive.writestr(SLIDER_FILE_NAME, slider.to_toml())
            for image in slider.images:
                if path := slider.image_path(image):
                    archive.write(path, arcname=f'{IMAGES_SUBDIR}/{path.name}')
        return f'{cls._export_stem(slider.name)}.zip', buffer.getvalue()

    @classmethod
    def import_zip(cls, file: Path) -> Slider:
        """Creates a slider from an archive made by ``export_zip()``."""
        try:
            with zipfile.ZipFile(file) as archive:
                members = {
                    member.filename: member for member in cls._archive_members(archive)
                }
                description = members.get(SLIDER_FILE_NAME)
                content = (
                    cls._read_member(archive, description) if description else None
                )
                if content is None:
                    raise SliderError(
                        _(
                            'The archive does not contain a slider. '
                            'Export a slider to see the expected format.'
                        )
                    )
                imported = Slider.from_toml(
                    file.stem, content.decode('utf-8-sig', errors='replace')
                )
                with cls._lock:
                    images = imported.images
                    imported.name = cls.unused_name(imported.name)
                    imported.id = cls._unused_folder(imported.name)
                    imported.images = []
                    imported.images_folder.mkdir(parents=True)
                    try:
                        for image in images:
                            member = members.get(f'{IMAGES_SUBDIR}/{image.file}')
                            data = cls._read_member(archive, member) if member else None
                            if data is not None:
                                cls._add_image(
                                    imported, image.file, data, AddedImages()
                                )
                        cls._write(imported)
                    except Exception:
                        shutil.rmtree(imported.folder, ignore_errors=True)
                        raise
        except zipfile.BadZipFile:
            raise SliderError(
                _('File [{file}] is not a valid zip archive.').format(file=file.name)
            ) from None
        logger.info('Imported slider [%s].', imported.id)
        return imported


def prepared_image(name: str, data: bytes) -> tuple[str, bytes] | None:
    """The extension and the contents an image is stored with, ``None`` when
    *data* is not an image: a photo is turned the way it was taken and brought
    down to the size of a screen, drawings and animations are kept as they
    are."""
    if Path(name).suffix.lower() == SVG_EXTENSION:
        return (SVG_EXTENSION, data) if b'<svg' in data else None
    try:
        with Image.open(io.BytesIO(data)) as image:
            image_format = image.format or ''
            extension = IMAGE_FORMAT_EXTENSIONS.get(image_format)
            if extension and getattr(image, 'is_animated', False):
                return extension, data
            # The orientation given by the camera, 1 being the usual one.
            turned = image.getexif().get(0x0112, 1) != 1
            if extension and not turned and max(image.size) <= MAX_IMAGE_SIDE:
                # Reads the image to its end: a file cut short is refused.
                image.load()
                return extension, data
            prepared: Image.Image = ImageOps.exif_transpose(image)
            transparent = prepared.has_transparency_data
            prepared = prepared.convert('RGBA' if transparent else 'RGB')
            prepared.thumbnail(
                (MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS
            )
            buffer = io.BytesIO()
            options: dict[str, Any] = {}
            if image.mode in ('RGB', 'RGBA', 'P') and (
                icc_profile := image.info.get('icc_profile')
            ):
                options['icc_profile'] = icc_profile
            if transparent:
                prepared.save(buffer, 'PNG', **options)
                return IMAGE_FORMAT_EXTENSIONS['PNG'], buffer.getvalue()
            prepared.save(buffer, 'JPEG', quality=JPEG_QUALITY, **options)
            return IMAGE_FORMAT_EXTENSIONS['JPEG'], buffer.getvalue()
    except Exception as error:
        # Whatever the imaging library makes of the bytes it is handed, a file
        # it cannot read is no image.
        logger.debug('[%s] is no image: %s', name, error)
        return None
