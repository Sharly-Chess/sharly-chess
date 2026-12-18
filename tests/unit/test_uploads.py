import tempfile
from pathlib import Path

import pytest

from web.uploads import UPLOAD_DIR_PREFIX, store_upload, uploaded_file


@pytest.mark.unit
@pytest.mark.parametrize(
    'filename',
    [
        'players.csv',
        '../../players.csv',
        '/somewhere/players.csv',
        'C:/somewhere/players.csv',
        r'C:\somewhere\players.csv',
        r'\\host\share\players.csv',
    ],
)
def test_an_upload_stays_in_its_own_folder(filename: str):
    file = store_upload(filename, b'content')
    assert file.name == 'players.csv'
    assert file.parent.name.startswith(UPLOAD_DIR_PREFIX)
    assert file.parent.parent == Path(tempfile.gettempdir())
    assert file.read_bytes() == b'content'
    assert uploaded_file(str(file)) == file


@pytest.mark.unit
@pytest.mark.parametrize('filename', ['', '.', '..', '/'])
def test_an_upload_without_a_name_is_given_one(filename: str):
    assert store_upload(filename, b'').name == 'upload'


@pytest.mark.unit
@pytest.mark.parametrize(
    'path',
    [
        'players.csv',
        f'{tempfile.gettempdir()}/players.csv',
        f'{tempfile.gettempdir()}/other/players.csv',
        f'{tempfile.gettempdir()}/{UPLOAD_DIR_PREFIX}x/..',
        r'\\host\share\players.csv',
    ],
)
def test_a_path_that_is_not_an_upload_is_refused(path: str):
    assert uploaded_file(path) is None
