"""The sliders, as folders of the application."""

import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from data.screens import slider as slider_module
from data.screens.slider import (
    MAX_IMAGE_SIDE,
    Slider,
    SliderBackground,
    SliderError,
    SliderLibrary,
    SliderNotFoundError,
    SliderSettings,
    SliderTransition,
    natural_key,
    prepared_image,
)

pytestmark = pytest.mark.unit
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"></svg>'


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / 'sliders'
    monkeypatch.setattr(slider_module, 'CUSTOM_SLIDERS_DIR', path)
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


def names(slider: Slider) -> list[str]:
    return [image.file for image in slider.images]


def test_a_slider_is_a_folder_with_its_properties(folder: Path) -> None:
    slider = SliderLibrary.create(' Nos sponsors ')
    assert (slider.id, slider.name) == ('Nos-sponsors', 'Nos sponsors')
    assert (folder / 'Nos-sponsors' / 'slider.toml').is_file()
    settings = SliderSettings(
        delay=5,
        random=True,
        rows=4,
        columns=5,
        background=SliderBackground.IMAGES,
        background_color='#102030',
        transition=SliderTransition.SLIDE,
    )
    assert SliderSettings.from_fields(settings.fields) == settings
    SliderLibrary.update(
        slider.id,
        'Club',
        settings,
        description=' "Été" \\x41\r\n# C:\\temp\r\n',
        creator=' Zoé ',
    )
    SliderLibrary.add_image(slider.id, 'a.jpg', image_data())
    assert Slider.load(slider.id) == Slider(
        id='Nos-sponsors',
        name='Club',
        settings=settings,
        images=[slider_module.SliderImage(file='a.png')],
        description='"Été" \\x41\n# C:\\temp',
        creator='Zoé',
    )


@pytest.mark.parametrize('name', ['', '  ', 'SPONSORS'])
def test_a_name_is_required_and_unique(name: str) -> None:
    SliderLibrary.create('Sponsors')
    with pytest.raises(SliderError):
        SliderLibrary.create(name)


@pytest.mark.parametrize('slider_id', ['nope', '..', '../x', '', 'a/b'])
def test_an_unknown_slider(slider_id: str) -> None:
    assert SliderLibrary.find(slider_id) is None
    with pytest.raises(SliderNotFoundError):
        Slider.load(slider_id)


def test_the_values_written_by_hand_are_checked() -> None:
    slider = Slider.from_toml(
        'x',
        'name = 3\ndescription = 4\ncreator = []\ndelay = 0\nrows = true\ncolumns = 11\nrandom = "yes"\nbackground_color = "red"\n'
        'transition = "nope"\nbackground = 3\n'
        '[[images]]\nurl = "https://example.com/a.png"\n'
        '[[images]]\nfile = "a.png"\n[[images]]\nfile = "a.png"\n',
    )
    assert slider == Slider(
        id='x', name='x', images=[slider_module.SliderImage(file='a.png')]
    )
    with pytest.raises(SliderError):
        Slider.from_toml('x', 'name = = 3')


def test_images_and_archives_are_added_by_name(tmp_path: Path) -> None:
    slider = SliderLibrary.create('S')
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
    added = SliderLibrary.add_files(
        slider.id, [file_of(tmp_path / 'img2.png', image_data()), archive]
    )
    assert (added.count, added.ignored) == (4, ['notes.txt'])
    loaded = Slider.load(slider.id)
    assert names(loaded) == [
        'img2.png',
        'img2-2.png',
        'img10.png',
        'logo.svg',
    ]
    assert {path.name for path in loaded.images_folder.iterdir()} == set(names(loaded))


def test_a_broken_archive_is_refused(tmp_path: Path) -> None:
    slider = SliderLibrary.create('S')
    with pytest.raises(SliderError):
        SliderLibrary.add_files(slider.id, [file_of(tmp_path / 'a.zip', b'nope')])


def test_the_images_are_reordered_and_removed(tmp_path: Path) -> None:
    slider = SliderLibrary.create('S')
    SliderLibrary.add_files(
        slider.id,
        [file_of(tmp_path / f'{name}.png', image_data()) for name in 'abc'],
    )
    a, b, c = Slider.load(slider.id).images
    # The one that is not named stays at the end.
    SliderLibrary.reorder_images(slider.id, [c.id, a.id])
    assert names(Slider.load(slider.id)) == ['c.png', 'a.png', 'b.png']
    SliderLibrary.remove_images(slider.id, [a.id])
    loaded = Slider.load(slider.id)
    assert names(loaded) == ['c.png', 'b.png']
    assert not (loaded.images_folder / 'a.png').exists()
    (loaded.images_folder / 'b.png').unlink()
    assert loaded.missing_images == [b]
    assert loaded.shown_images == [c]


#: A drawing without any colour is black: it stands out on a light grey.
SVG_COLOR = '#E6E6E6'


def test_the_colour_of_each_image(tmp_path: Path) -> None:
    slider = SliderLibrary.create('S')
    SliderLibrary.add_files(
        slider.id,
        [
            file_of(tmp_path / 'a.png', image_data()),
            file_of(tmp_path / 'b.svg', SVG),
        ],
    )
    SliderLibrary.add_image(slider.id, 'c.png', image_data())
    loaded = Slider.load(slider.id)
    assert [image.color for image in loaded.images] == ['#FF0000', SVG_COLOR, '#FF0000']
    for background, colors in (
        (SliderBackground.COLOR, ['#FFFFFF'] * 3),
        (SliderBackground.IMAGES, ['#FF0000', SVG_COLOR, '#FF0000']),
    ):
        settings = SliderSettings(background=background)
        assert [
            settings.image_background_color(image) for image in loaded.images
        ] == colors
    # A file listed by hand has no colour until the editor is opened.
    (loaded.images_folder / 'd.png').write_bytes(image_data())
    with loaded.file.open('a', encoding='utf-8') as file:
        file.write('\n[[images]]\nfile = "d.png"\n')
    assert Slider.load(slider.id).images[-1].color is None
    SliderLibrary.read_colors(slider.id)
    assert Slider.load(slider.id).images[-1].color == '#FF0000'


def test_the_images_are_sorted_by_name(tmp_path: Path) -> None:
    slider = SliderLibrary.create('S')
    SliderLibrary.add_files(
        slider.id,
        [
            file_of(tmp_path / f'{name}.png', image_data())
            for name in ('b10', 'B2', 'a')
        ],
    )
    SliderLibrary.sort_images(slider.id)
    assert names(Slider.load(slider.id)) == ['a.png', 'B2.png', 'b10.png']


def test_several_images_are_removed(tmp_path: Path) -> None:
    slider = SliderLibrary.create('S')
    SliderLibrary.add_files(
        slider.id,
        [file_of(tmp_path / f'{name}.png', image_data()) for name in 'abc'],
    )
    a, b, c = Slider.load(slider.id).images
    SliderLibrary.remove_images(slider.id, [c.id, a.id, 'nope'])
    loaded = Slider.load(slider.id)
    assert loaded.images == [b]
    assert [path.name for path in loaded.images_folder.iterdir()] == ['b.png']


def test_a_slider_is_duplicated_exported_imported_and_deleted(tmp_path: Path) -> None:
    slider = SliderLibrary.create('S')
    SliderLibrary.update(
        slider.id, 'S', slider.settings, description='About', creator='Zoé'
    )
    SliderLibrary.add_files(slider.id, [file_of(tmp_path / 'a.png', image_data())])
    SliderLibrary.add_image(slider.id, 'b.svg', SVG)
    copy = SliderLibrary.duplicate(slider.id, 'T')
    filename, content = SliderLibrary.export_zip(slider.id)
    assert filename == 's.zip'
    imported = SliderLibrary.import_zip(file_of(tmp_path / filename, content))
    expected = ['a.png', 'b.svg']
    assert names(copy) == names(imported) == expected
    for other in (copy, imported):
        assert (other.description, other.creator) == ('About', 'Zoé')
    assert not copy.missing_images and not imported.missing_images
    assert len({slider.id, copy.id, imported.id}) == 3
    assert len({item.name for item in SliderLibrary.sliders()}) == 3
    SliderLibrary.delete(slider.id)
    assert not slider.folder.exists()
    assert {item.id for item in SliderLibrary.sliders()} == {copy.id, imported.id}


def test_an_archive_without_a_slider_is_not_imported(
    tmp_path: Path, folder: Path
) -> None:
    with pytest.raises(SliderError):
        SliderLibrary.import_zip(
            archive_of(tmp_path / 'x.zip', {'a.png': image_data()})
        )
    assert SliderLibrary.sliders() == []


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
        ('---', 'slider.zip'),
    ],
)
def test_the_name_of_the_archive(name: str, filename: str) -> None:
    slider = SliderLibrary.create('x')
    SliderLibrary.update(slider.id, name, slider.settings)
    assert SliderLibrary.export_zip(slider.id)[0] == filename
