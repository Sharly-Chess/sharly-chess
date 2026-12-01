import os
import shutil
import sys
from logging import Logger
from pathlib import Path

from common.logger import get_logger
from scripts.export.project_builder import ProjectBuilder
from scripts.export.windows.code_signing import sign_unsigned_binaries

logger: Logger = get_logger()


class WinProjectBuilder(ProjectBuilder):
    """Windows specific class to export the project."""

    def __init__(self):
        super().__init__()
        self.exe = self.project_dir / f'{self.project_name}.exe'

    @property
    def _python_dir(self) -> Path:
        """Returns the base dir for Python."""
        try:
            # devel
            return Path(os.environ['VIRTUAL_ENV'])
        except KeyError:
            # GitHub
            return Path(sys.executable).parent

    @property
    def hook_get_venv_lib_path(
        self,
    ) -> Path:
        return self._python_dir / 'Lib' / 'site-packages'

    def hook_pyinstaller_additional_params(self) -> list[str]:
        return [
            # TODO Used for MacOS and Windows, move this to a normal option if also needed on Linux.
            '--windowed',
            f'--icon=src/web/static/images/{self.project_name}.ico',
            # Toga's WinForms WebView loads its DLLs from the WebView2 package and
            # reads that package's version at import.
            '--collect-data=WebView2',
            '--copy-metadata=dotnet-WebView2.WinForms',
        ]

    def _rename_executable_file(self):
        shutil.move(self.project_dir / f'{self.basename}.exe', self.exe)

    def hook_post_build_project(self) -> bool:
        # Smart App Control blocks unsigned .pyd and .dll files: sign the ones
        # that third-party packages ship unsigned (the executables are signed
        # later by Inno Setup).
        return sign_unsigned_binaries(self.project_dir)
