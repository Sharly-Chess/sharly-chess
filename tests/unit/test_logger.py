import logging
from pathlib import Path

import pytest

from common.logger import TolerantRotatingFileHandler


def _logger(handler: logging.Handler) -> logging.Logger:
    logger = logging.getLogger(f'test-rotating-{id(handler)}')
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    return logger


def _held_rotate(source: str, dest: str) -> None:
    """What renaming the log file meets on Windows while another program
    (OneDrive, an antivirus, an editor) holds it open."""
    raise PermissionError(32, 'The file is used by another process', source)


@pytest.mark.unit
def test_lines_are_kept_while_the_log_file_cannot_be_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    log_file = tmp_path / 'sharly-chess.log'
    handler = TolerantRotatingFileHandler(
        log_file, maxBytes=200, backupCount=3, encoding='UTF-8'
    )
    monkeypatch.setattr(
        handler, 'handleError', lambda record: pytest.fail('A line was lost.')
    )
    logger = _logger(handler)
    monkeypatch.setattr(handler, 'rotate', _held_rotate)
    for index in range(20):
        logger.info('line %02d %s', index, 'x' * 40)
    handler.close()
    lines = log_file.read_text(encoding='UTF-8').splitlines()
    assert lines == [f'line {index:02d} {"x" * 40}' for index in range(20)]


@pytest.mark.unit
def test_the_rotation_is_tried_again_after_a_while(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    log_file = tmp_path / 'sharly-chess.log'
    handler = TolerantRotatingFileHandler(
        log_file, maxBytes=200, backupCount=3, encoding='UTF-8'
    )
    logger = _logger(handler)
    attempts: list[str] = []

    def rotate(source: str, dest: str) -> None:
        attempts.append(dest)
        _held_rotate(source, dest)

    monkeypatch.setattr(handler, 'rotate', rotate)
    for index in range(20):
        logger.info('line %02d %s', index, 'x' * 40)
    # One attempt only: the next ones wait for the delay.
    assert len(attempts) == 1

    monkeypatch.undo()
    handler._next_rollover_attempt = 0.0  # the delay has passed
    logger.info('after the delay')
    handler.close()
    assert (tmp_path / 'sharly-chess.log.1').exists()
    assert log_file.read_text(encoding='UTF-8').splitlines() == ['after the delay']
