"""Texts that look like formulas, in the files a spreadsheet opens."""

import csv
import zipfile

import pytest

from data.input_output.player_exporters import CsvPlayerExporter, XlsxPlayerExporter
from utils.spreadsheet import read_text_cell, text_cell

FORMULAS = ['=1+1', '@SUM(A1)', '+1+A1', '-1+A1', '\t=1+1', '+A1']
TEXTS = [
    'DUPONT',
    '',
    "O'Neill",
    '+33 6 12 34 56 78',
    '+33(0)6.12.34',
    '-5',
    '-',
    '1-0',
]


@pytest.mark.unit
@pytest.mark.parametrize('text', FORMULAS)
def test_a_formula_is_marked_as_text_and_read_back(text: str):
    assert text_cell(text) == f"'{text}"
    assert read_text_cell(text_cell(text)) == text


@pytest.mark.unit
@pytest.mark.parametrize('value', [*TEXTS, None, 12, 4.5])
def test_the_other_values_are_written_as_they_are(value):
    assert text_cell(value) == value
    if isinstance(value, str):
        assert read_text_cell(value) == value


@pytest.mark.unit
def test_the_csv_export_of_the_players_holds_no_formula():
    path = CsvPlayerExporter()._get_tabular_file_path(
        ['name'], [[text] for text in FORMULAS]
    )
    try:
        with path.open(encoding='utf-8-sig', newline='') as file:
            rows = list(csv.reader(file))
    finally:
        path.unlink()
    assert rows == [['name'], *([f"'{text}"] for text in FORMULAS)]


@pytest.mark.unit
def test_the_xlsx_export_of_the_players_holds_no_formula():
    path = XlsxPlayerExporter()._get_tabular_file_path(
        ['name'], [[text] for text in FORMULAS]
    )
    try:
        with zipfile.ZipFile(path) as archive:
            sheet = archive.read('xl/worksheets/sheet1.xml').decode()
            strings = archive.read('xl/sharedStrings.xml').decode()
    finally:
        path.unlink()
    assert '<f>' not in sheet
    assert '=1+1' in strings
