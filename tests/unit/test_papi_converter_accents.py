import shutil
import threading
from pathlib import Path

import pytest

from common.tool_installer import PapiConverterInstaller
from plugins.ffe.papi_converter import PapiConverter

PAPI_FILE = (
    Path(__file__).parent / 'recover' / '2.4.0' / 'papi' / 'bre-jeunes-2024-u08.papi'
)


@pytest.mark.unit
def test_a_papi_file_whose_name_holds_accents_is_read_without_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The converter writes the path of the file in the encoding of the
    system, which the thread reading its output failed to decode on Windows."""
    if not PapiConverterInstaller().executable_path.exists():
        pytest.skip('papi-converter binary not installed')
    errors: list[BaseException | None] = []
    monkeypatch.setattr(
        threading, 'excepthook', lambda args: errors.append(args.exc_value)
    )
    source = tmp_path / 'Bre jeunes été à Rennes.papi'
    shutil.copy(PAPI_FILE, source)
    papi_data = PapiConverter().read_papi_file(source)
    assert papi_data is not None
    assert errors == []
