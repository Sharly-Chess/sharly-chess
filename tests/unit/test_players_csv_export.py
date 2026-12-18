"""The players CSV export starts with a BOM, so that spreadsheets read it as
UTF-8, and the players import still reads it back unchanged."""

import codecs
from pathlib import Path
from typing import Any

import pytest

from data.input_output.player_exporters import CsvPlayerExporter
from web.controllers.admin.player_admin_controller import PlayerAdminController

HEADER = ['last_name', 'first_name', 'club']
DATA: list[list[Any]] = [
    ['DOMLOUPÉEN', 'Hélène', 'Échiquier Domloupéen'],
    ['ÇAĞLAR', 'Zoë', None],
]


@pytest.mark.unit
def test_players_csv_export_starts_with_a_bom():
    file_path = CsvPlayerExporter()._get_tabular_file_path(HEADER, DATA)
    try:
        content = file_path.read_bytes()
    finally:
        file_path.unlink()
    assert content.startswith(codecs.BOM_UTF8)
    assert not content.startswith(codecs.BOM_UTF8 * 2)
    assert 'Domloupéen'.encode() in content


@pytest.mark.unit
def test_players_csv_export_is_imported_back_unchanged():
    file_path: Path = CsvPlayerExporter()._get_tabular_file_path(HEADER, DATA)
    try:
        content_by_column = PlayerAdminController._read_csv_file(file_path)
    finally:
        file_path.unlink()
    # The first header is not read as '\ufefflast_name'.
    assert list(content_by_column) == HEADER
    assert content_by_column['last_name'] == ['DOMLOUPÉEN', 'ÇAĞLAR']
    assert content_by_column['first_name'] == ['Hélène', 'Zoë']
    assert content_by_column['club'] == ['Échiquier Domloupéen', '']
