"""Where the files sent with a form are kept until they are used."""

import tempfile
from pathlib import Path, PurePath, PureWindowsPath

from pathvalidate import sanitize_filename

UPLOAD_DIR_PREFIX = 'sharly-chess-upload-'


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
