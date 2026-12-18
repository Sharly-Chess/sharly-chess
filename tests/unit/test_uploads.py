import os
import tempfile
import time
from pathlib import Path

import pytest

from web.uploads import (
    STALE_UPLOAD_AGE,
    UPLOAD_DIR_PREFIX,
    discard_upload,
    remove_stale_uploads,
    store_upload,
    uploaded_file,
)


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
    discard_upload(file)


@pytest.mark.unit
@pytest.mark.parametrize('filename', ['', '.', '..', '/'])
def test_an_upload_without_a_name_is_given_one(filename: str):
    file = store_upload(filename, b'')
    assert file.name == 'upload'
    discard_upload(file)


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


@pytest.mark.unit
def test_an_upload_is_discarded_with_its_folder():
    file = store_upload('players.csv', b'content')
    discard_upload(file)
    assert not file.parent.exists()


@pytest.mark.unit
def test_an_upload_already_removed_is_discarded_with_its_folder():
    """An imported event file is moved away before it is discarded."""
    file = store_upload('event.sce', b'content')
    file.unlink()
    discard_upload(file)
    assert not file.parent.exists()


@pytest.mark.unit
def test_discarding_a_file_that_is_not_an_upload_leaves_its_folder(tmp_path: Path):
    file = tmp_path / 'players.csv'
    file.write_bytes(b'content')
    discard_upload(file)
    assert not file.exists()
    assert tmp_path.exists()


@pytest.mark.unit
def test_only_the_uploads_left_alone_for_long_are_removed():
    stale = store_upload('stale.csv', b'content')
    recent = store_upload('recent.csv', b'content')
    old = time.time() - STALE_UPLOAD_AGE - 60
    os.utime(stale.parent, (old, old))
    remove_stale_uploads()
    assert not stale.parent.exists()
    assert recent.exists()
    discard_upload(recent)
