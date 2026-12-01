"""Authenticode signing of the binaries bundled by PyInstaller (Windows only).

Smart App Control refuses to load a DLL or a Python extension module (.pyd)
that has no valid signature from a trusted authority, so a build that ships an
unsigned third-party module (for example the mypyc modules of chardet) crashes
on startup. This module finds the .pyd and .dll files of the build that are not
already signed and signs them with Azure Trusted Signing.

Signing is only done when the tooling and the credentials are available (this
is the case on the GitHub export workflow), otherwise it is skipped with a
warning so that local builds keep working. The configuration is read from the
same environment variables as azuresign.cmd (the Inno Setup wrapper):

- SIGNTOOL: path to signtool.exe;
- TS_DLIB: path to Azure.CodeSigning.Dlib.dll;
- TS_METADATA: path to the JSON metadata file (endpoint, account, profile);
- AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET: the service principal.
"""

import json
import os
import subprocess
from logging import Logger
from pathlib import Path

from common.logger import get_logger

logger: Logger = get_logger()

SIGNED_EXTENSIONS: tuple[str, ...] = ('.pyd', '.dll')
TIMESTAMP_URL: str = 'http://timestamp.acs.microsoft.com/'
TOOLING_ENV_VARS: tuple[str, ...] = ('SIGNTOOL', 'TS_DLIB', 'TS_METADATA')
CREDENTIALS_ENV_VARS: tuple[str, ...] = (
    'AZURE_TENANT_ID',
    'AZURE_CLIENT_ID',
    'AZURE_CLIENT_SECRET',
)
# signtool is given several files per call, keep the command line well under
# the Windows limit (32767 characters).
MAX_FILES_PER_CALL: int = 50
MAX_COMMAND_LENGTH: int = 24000

# Lists the files passed (one per line in a UTF-8 file) that have no valid
# embedded Authenticode signature. A catalog signature is not taken into
# account since the catalog does not follow the file once it is copied.
_FIND_UNSIGNED_PS_SCRIPT: str = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$files = Get-Content -LiteralPath $env:SC_SIGN_FILE_LIST -Encoding UTF8
$unsigned = @(
    foreach ($file in $files) {
        $signature = Get-AuthenticodeSignature -LiteralPath $file
        if ($signature.Status -ne 'Valid' -or $signature.SignatureType -ne 'Authenticode') {
            # Cast to a plain string: Windows PowerShell 5.1 serializes the strings
            # read by Get-Content as objects (with PSPath, ReadCount...) otherwise.
            [string]$file
        }
    }
)
ConvertTo-Json -InputObject $unsigned -Compress
"""


def _missing_env_vars(names: tuple[str, ...]) -> list[str]:
    return [name for name in names if not os.environ.get(name)]


def _find_binaries(root_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in root_dir.rglob('*')
        if path.is_file() and path.suffix.lower() in SIGNED_EXTENSIONS
    )


def find_unsigned_binaries(root_dir: Path) -> list[Path]:
    """Return the .pyd and .dll files of root_dir that have no valid Authenticode signature."""
    binaries: list[Path] = _find_binaries(root_dir)
    if not binaries:
        return []
    file_list: Path = root_dir.parent / f'{root_dir.name}-binaries.txt'
    file_list.write_text('\n'.join(str(path) for path in binaries), encoding='utf-8')
    try:
        result = subprocess.run(
            [
                'powershell.exe',
                '-NoProfile',
                '-NonInteractive',
                '-ExecutionPolicy',
                'Bypass',
                '-Command',
                _FIND_UNSIGNED_PS_SCRIPT,
            ],
            env=os.environ | {'SC_SIGN_FILE_LIST': str(file_list)},
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=True,
        )
    finally:
        file_list.unlink(missing_ok=True)
    output: str = result.stdout.strip()
    return [Path(path) for path in json.loads(output)] if output else []


def _batches(files: list[Path]) -> list[list[Path]]:
    batches: list[list[Path]] = []
    batch: list[Path] = []
    length: int = 0
    for file in files:
        file_length: int = len(str(file)) + 3  # quotes and space
        if batch and (
            len(batch) >= MAX_FILES_PER_CALL
            or length + file_length > MAX_COMMAND_LENGTH
        ):
            batches.append(batch)
            batch, length = [], 0
        batch.append(file)
        length += file_length
    if batch:
        batches.append(batch)
    return batches


def _sign(files: list[Path]) -> bool:
    for batch in _batches(files):
        command: list[str] = [
            os.environ['SIGNTOOL'],
            'sign',
            '/fd',
            'SHA256',
            '/tr',
            TIMESTAMP_URL,
            '/td',
            'SHA256',
            '/dlib',
            os.environ['TS_DLIB'],
            '/dmdf',
            os.environ['TS_METADATA'],
            *map(str, batch),
        ]
        if subprocess.run(command, check=False).returncode != 0:
            logger.error('signtool failed to sign %d file(s).', len(batch))
            return False
    return True


def sign_unsigned_binaries(root_dir: Path) -> bool:
    """Sign the .pyd and .dll files of root_dir that are not signed yet.

    Return True on success or when signing is not configured (local builds),
    False when signing was configured but failed or left files unsigned."""
    missing: list[str] = _missing_env_vars(TOOLING_ENV_VARS + CREDENTIALS_ENV_VARS)
    if missing:
        logger.warning(
            'Code signing is not configured (missing: %s), the .pyd and .dll files '
            'will not be signed and the application may be blocked by Smart App Control.',
            ', '.join(missing),
        )
        return True
    logger.info('Looking for unsigned binaries in [%s]...', root_dir)
    unsigned: list[Path] = find_unsigned_binaries(root_dir)
    if not unsigned:
        logger.info('All the .pyd and .dll files are already signed.')
        return True
    logger.info('Signing %d unsigned binaries:', len(unsigned))
    for file in unsigned:
        logger.info('  %s', file.relative_to(root_dir))
    if not _sign(unsigned):
        return False
    still_unsigned: list[Path] = find_unsigned_binaries(root_dir)
    if still_unsigned:
        logger.error('%d file(s) are still not signed:', len(still_unsigned))
        for file in still_unsigned:
            logger.error('  %s', file.relative_to(root_dir))
        return False
    logger.info('%d binaries signed.', len(unsigned))
    return True
