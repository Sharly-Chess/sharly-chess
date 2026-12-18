"""Where the files sent with a form are kept until they are used."""

import shutil
import tempfile
import time
from pathlib import Path, PurePath, PureWindowsPath

from pathvalidate import sanitize_filename

UPLOAD_DIR_PREFIX = 'sharly-chess-upload-'

# An uploaded file can be used by a later request (the players of a file are
# imported once their columns are chosen): the folders left behind are only
# removed once they have been left alone for this long.
STALE_UPLOAD_AGE: float = 24 * 60 * 60  # seconds


def store_upload(filename: str, content: bytes) -> Path:
    """Write an uploaded file to a folder of its own and return its path.

    The name comes from the client: only its last component is kept, whichever
    separator it was written with."""
    name = sanitize_filename(PureWindowsPath(filename).name)
    if name in ('', '.', '..'):
        name = 'upload'
    file = Path(tempfile.mkdtemp(prefix=UPLOAD_DIR_PREFIX)) / name
    file.write_bytes(content)
    return file


def uploaded_file(path: str) -> Path | None:
    """The uploaded file a form names, None for any other path.

    A form carries the path of a file uploaded earlier as text, which a client
    can replace with that of any file of the computer. The path is judged from
    its text, the file system not being asked about a path that is refused."""
    pure = PurePath(path)
    if (
        '..' in pure.parts
        or pure.parent.parent != PurePath(tempfile.gettempdir())
        or not pure.parent.name.startswith(UPLOAD_DIR_PREFIX)
    ):
        return None
    return Path(path)


def discard_upload(file: Path) -> None:
    """Remove an uploaded file, and the folder it was stored in."""
    file.unlink(missing_ok=True)
    if uploaded_file(str(file)) is not None:
        shutil.rmtree(file.parent, ignore_errors=True)


def remove_stale_uploads() -> None:
    """Remove the folders of the uploaded files that were left behind: by a
    form not sent to its end, a file used without being removed, a server
    stopped meanwhile."""
    oldest = time.time() - STALE_UPLOAD_AGE
    for folder in Path(tempfile.gettempdir()).glob(f'{UPLOAD_DIR_PREFIX}*'):
        try:
            if folder.is_dir() and folder.stat().st_mtime < oldest:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass
