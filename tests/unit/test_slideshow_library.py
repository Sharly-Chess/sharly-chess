"""The slideshows, as folders of the application."""

import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from data.screens import slideshow as slideshow_module
from data.screens.slideshow import (
    MAX_IMAGE_SIDE,
    Slideshow,
    SlideshowBackground,
    SlideshowError,
    SlideshowLibrary,
    SlideshowNotFoundError,
    SlideshowSettings,
    SlideshowColumnsTransition,
    SlideshowTransition,
    natural_key,
    prepared_image,
)

pytestmark = pytest.mark.unit
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"></svg>'


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / 'slideshows'
    monkeypatch.setattr(slideshow_module, 'CUSTOM_SLIDESHOWS_DIR', path)
    return path


def image_data(
    size: tuple[int, int] = (8, 6), format_: str = 'PNG', **options
) -> bytes:
    buffer = BytesIO()
    Image.new('RGB', size, 'red').save(buffer, format_, **options)
    return buffer.getvalue()


def file_of(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def archive_of(path: Path, contents: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in contents.items():
            archive.writestr(name, data)
    return path


def names(slideshow: Slideshow) -> list[str]:
    return [image.file for image in slideshow.images]


def test_a_slideshow_is_a_folder_with_its_properties(folder: Path) -> None:
    slideshow = SlideshowLibrary.create(' Nos sponsors ')
    assert (slideshow.id, slideshow.name) == ('Nos-sponsors', 'Nos sponsors')
    assert (folder / 'Nos-sponsors' / 'slideshow.toml').is_file()
    settings = SlideshowSettings(
        delay=5,
        random=True,
        rows=4,
        columns=5,
        background=SlideshowBackground.IMAGES,
        background_color='#102030',
        transition=SlideshowTransition.SLIDE,
        columns_transition=SlideshowColumnsTransition.SHIFT,
    )
    assert SlideshowSettings.from_fields(settings.fields) == settings
    SlideshowLibrary.update(
        slideshow.id,
        'Club',
        settings,
        description=' "Été" \\x41\r\n# C:\\temp\r\n',
        creator=' Zoé ',
    )
    SlideshowLibrary.add_image(slideshow.id, 'a.jpg', image_data())
    assert Slideshow.load(slideshow.id) == Slideshow(
        id='Nos-sponsors',
        name='Club',
        settings=settings,
        images=[slideshow_module.SlideshowImage(file='a.png')],
        description='"Été" \\x41\n# C:\\temp',
        creator='Zoé',
    )


@pytest.mark.parametrize('name', ['', '  ', 'SPONSORS'])
def test_a_name_is_required_and_unique(name: str) -> None:
    SlideshowLibrary.create('Sponsors')
    with pytest.raises(SlideshowError):
        SlideshowLibrary.create(name)


@pytest.mark.parametrize('slideshow_id', ['nope', '..', '../x', '', 'a/b'])
def test_an_unknown_slideshow(slideshow_id: str) -> None:
    assert SlideshowLibrary.find(slideshow_id) is None
    with pytest.raises(SlideshowNotFoundError):
        Slideshow.load(slideshow_id)


def test_the_values_written_by_hand_are_checked() -> None:
    slideshow = Slideshow.from_toml(
        'x',
        'name = 3\ndescription = 4\ncreator = []\ndelay = -1\nrows = true\ncolumns = 11\nrandom = "yes"\nbackground_color = "red"\n'
        'transition = "nope"\nbackground = 3\n'
        '[[images]]\nurl = "https://example.com/a.png"\n'
        '[[images]]\nfile = "a.png"\n[[images]]\nfile = "a.png"\n',
    )
    assert slideshow == Slideshow(
        id='x', name='x', images=[slideshow_module.SlideshowImage(file='a.png')]
    )
    with pytest.raises(SlideshowError):
        Slideshow.from_toml('x', 'name = = 3')


def test_images_and_archives_are_added_by_name(tmp_path: Path) -> None:
    slideshow = SlideshowLibrary.create('S')
    archive = archive_of(
        tmp_path / 'photos.zip',
        {
            'day/img10.png': image_data(),
            'day/img2.png': image_data(),
            '../../evil.png': image_data(),
            'notes.txt': b'hello',
            '__MACOSX/img2.png': b'x',
            'logo.svg': SVG,
        },
    )
    added = SlideshowLibrary.add_files(
        slideshow.id, [file_of(tmp_path / 'img2.png', image_data()), archive]
    )
    assert (added.count, added.ignored) == (4, ['notes.txt'])
    loaded = Slideshow.load(slideshow.id)
    assert names(loaded) == [
        'img2.png',
        'img2-2.png',
        'img10.png',
        'logo.svg',
    ]
    assert {path.name for path in loaded.images_folder.iterdir()} == set(names(loaded))


def test_a_broken_archive_is_refused(tmp_path: Path) -> None:
    slideshow = SlideshowLibrary.create('S')
    with pytest.raises(SlideshowError):
        SlideshowLibrary.add_files(slideshow.id, [file_of(tmp_path / 'a.zip', b'nope')])


def test_the_images_are_reordered_and_removed(tmp_path: Path) -> None:
    slideshow = SlideshowLibrary.create('S')
    SlideshowLibrary.add_files(
        slideshow.id,
        [file_of(tmp_path / f'{name}.png', image_data()) for name in 'abc'],
    )
    a, b, c = Slideshow.load(slideshow.id).images
    # The one that is not named stays at the end.
    SlideshowLibrary.reorder_images(slideshow.id, [c.id, a.id])
    assert names(Slideshow.load(slideshow.id)) == ['c.png', 'a.png', 'b.png']
    SlideshowLibrary.remove_images(slideshow.id, [a.id])
    loaded = Slideshow.load(slideshow.id)
    assert names(loaded) == ['c.png', 'b.png']
    assert not (loaded.images_folder / 'a.png').exists()
    (loaded.images_folder / 'b.png').unlink()
    assert loaded.missing_images == [b]
    assert loaded.shown_images == [c]


#: A drawing without any colour is black: it stands out on a light grey.
SVG_COLOR = '#E6E6E6'


def test_the_colour_of_each_image(tmp_path: Path) -> None:
    slideshow = SlideshowLibrary.create('S')
    SlideshowLibrary.add_files(
        slideshow.id,
        [
            file_of(tmp_path / 'a.png', image_data()),
            file_of(tmp_path / 'b.svg', SVG),
        ],
    )
    SlideshowLibrary.add_image(slideshow.id, 'c.png', image_data())
    loaded = Slideshow.load(slideshow.id)
    assert [image.color for image in loaded.images] == ['#FF0000', SVG_COLOR, '#FF0000']
    for background, colors in (
        (SlideshowBackground.COLOR, ['#FFFFFF'] * 3),
        (SlideshowBackground.IMAGES, ['#FF0000', SVG_COLOR, '#FF0000']),
    ):
        settings = SlideshowSettings(background=background)
        assert [
            settings.image_background_color(image) for image in loaded.images
        ] == colors
    # A file listed by hand has no colour until the editor is opened.
    (loaded.images_folder / 'd.png').write_bytes(image_data())
    with loaded.file.open('a', encoding='utf-8') as file:
        file.write('\n[[images]]\nfile = "d.png"\n')
    assert Slideshow.load(slideshow.id).images[-1].color is None
    SlideshowLibrary.read_colors(slideshow.id)
    assert Slideshow.load(slideshow.id).images[-1].color == '#FF0000'


def test_the_images_are_sorted_by_name(tmp_path: Path) -> None:
    slideshow = SlideshowLibrary.create('S')
    SlideshowLibrary.add_files(
        slideshow.id,
        [
            file_of(tmp_path / f'{name}.png', image_data())
            for name in ('b10', 'B2', 'a')
        ],
    )
    SlideshowLibrary.sort_images(slideshow.id)
    assert names(Slideshow.load(slideshow.id)) == ['a.png', 'B2.png', 'b10.png']


def test_several_images_are_removed(tmp_path: Path) -> None:
    slideshow = SlideshowLibrary.create('S')
    SlideshowLibrary.add_files(
        slideshow.id,
        [file_of(tmp_path / f'{name}.png', image_data()) for name in 'abc'],
    )
    a, b, c = Slideshow.load(slideshow.id).images
    SlideshowLibrary.remove_images(slideshow.id, [c.id, a.id, 'nope'])
    loaded = Slideshow.load(slideshow.id)
    assert loaded.images == [b]
    assert [path.name for path in loaded.images_folder.iterdir()] == ['b.png']


def test_a_slideshow_is_duplicated_exported_imported_and_deleted(
    tmp_path: Path,
) -> None:
    slideshow = SlideshowLibrary.create('S')
    SlideshowLibrary.update(
        slideshow.id, 'S', slideshow.settings, description='About', creator='Zoé'
    )
    SlideshowLibrary.add_files(
        slideshow.id, [file_of(tmp_path / 'a.png', image_data())]
    )
    SlideshowLibrary.add_image(slideshow.id, 'b.svg', SVG)
    copy = SlideshowLibrary.duplicate(slideshow.id, 'T')
    filename, content = SlideshowLibrary.export_zip(slideshow.id)
    assert filename == 's.zip'
    imported = SlideshowLibrary.import_zip(file_of(tmp_path / filename, content))
    expected = ['a.png', 'b.svg']
    assert names(copy) == names(imported) == expected
    for other in (copy, imported):
        assert (other.description, other.creator) == ('About', 'Zoé')
    assert not copy.missing_images and not imported.missing_images
    assert len({slideshow.id, copy.id, imported.id}) == 3
    assert len({item.name for item in SlideshowLibrary.slideshows()}) == 3
    SlideshowLibrary.delete(slideshow.id)
    assert not slideshow.folder.exists()
    assert {item.id for item in SlideshowLibrary.slideshows()} == {copy.id, imported.id}


def test_an_archive_without_a_slideshow_is_not_imported(
    tmp_path: Path, folder: Path
) -> None:
    with pytest.raises(SlideshowError):
        SlideshowLibrary.import_zip(
            archive_of(tmp_path / 'x.zip', {'a.png': image_data()})
        )
    assert SlideshowLibrary.slideshows() == []


def test_the_images_are_prepared_for_the_screens() -> None:
    small = image_data()
    assert prepared_image('a.png', small) == ('.png', small)
    assert prepared_image('a.svg', SVG) == ('.svg', SVG)
    assert prepared_image('a.svg', b'text') is None
    assert prepared_image('a.png', b'text') is None
    prepared = prepared_image('a.jpg', image_data((5000, 1000), 'JPEG'))
    assert prepared is not None and prepared[0] == '.jpg'
    assert Image.open(BytesIO(prepared[1])).size == (MAX_IMAGE_SIDE, 512)
    exif = Image.Exif()
    exif[0x0112] = 6
    turned = prepared_image('a.jpg', image_data((40, 20), 'JPEG', exif=exif))
    assert turned is not None
    assert Image.open(BytesIO(turned[1])).size == (20, 40)
    converted = prepared_image('a.bmp', image_data(format_='BMP'))
    assert converted is not None and converted[0] == '.jpg'


def test_the_numbers_are_sorted_as_numbers() -> None:
    assert sorted(['b', 'a10', 'A2', '3'], key=natural_key) == ['3', 'A2', 'a10', 'b']


@pytest.mark.parametrize(
    ('name', 'filename'),
    [
        ('Nos sponsors', 'nos_sponsors.zip'),
        ("Été 2026 - l'open (2)", 'ete_2026_l_open_2.zip'),
        ('---', 'slideshow.zip'),
    ],
)
def test_the_name_of_the_archive(name: str, filename: str) -> None:
    slideshow = SlideshowLibrary.create('x')
    SlideshowLibrary.update(slideshow.id, name, slideshow.settings)
    assert SlideshowLibrary.export_zip(slideshow.id)[0] == filename
