"""Build unsigned worker packages. Only allowlisted source files enter the installers."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from worker.host import source_archive

VERSION = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
APP = 'mesh-service.pyz'


def archive(target):
    # The outer launcher only needs the standard library. The inner source
    # distribution is installed with its dependencies in the Linux environment.
    with ZipFile(target, 'w', ZIP_DEFLATED) as bundle:
        bundle.writestr('__main__.py', 'import sys\nif sys.version_info < (3, 12):\n'
                         '    sys.exit("MeshCompute requires Python 3.12 or newer.")\n'
                         'from worker.service.app import main\nmain()\n')
        for path in (ROOT / 'worker/__init__.py', ROOT / 'worker/main.py', ROOT / 'worker/host.py',
                     *sorted((ROOT / 'worker/service').glob('*.py'))):
            bundle.write(path, path.relative_to(ROOT).as_posix())
        bundle.writestr('worker.zip', source_archive(ROOT))


def unix_files(root, package, prefix):
    lib = root / prefix / 'lib/meshcompute'
    lib.mkdir(parents=True)
    shutil.copyfile(package, lib / APP)
    command = root / prefix / 'bin/mesh-service'
    command.parent.mkdir(parents=True)
    command.write_text(f'#!/bin/sh\nexec python3 -I -B "/{prefix}/lib/meshcompute/{APP}" "$@"\n')
    command.chmod(0o755)


def build(kind, out):
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        package = work / APP
        archive(package)
        root = work / 'root'
        if kind == 'portable':
            result = out / APP
            shutil.copyfile(package, result)
        elif kind == 'linux':
            result = out / f'meshcompute-worker_{VERSION}_all.deb'
            unix_files(root, package, 'usr')
            control = root / 'DEBIAN/control'
            control.parent.mkdir()
            control.write_text(f"""Package: meshcompute-worker
Version: {VERSION}
Architecture: all
Maintainer: MeshCompute <noreply@users.noreply.github.com>
Depends: python3 (>= 3.12), python3-venv, systemd
Recommends: libsecret-tools
Description: Manage a per-user MeshCompute worker
 Run mesh-service install --help as your normal user to enroll.
""")
            subprocess.run(['dpkg-deb', '--build', '--root-owner-group', root, result], check=True)
        elif kind == 'macos':
            result = out / f'MeshCompute-{VERSION}.pkg'
            unix_files(root, package, 'usr/local')
            subprocess.run(['pkgbuild', '--root', root, '--identifier', 'org.meshcompute.worker',
                            '--version', VERSION, '--install-location', '/', '--ownership', 'recommended',
                            result], check=True)
        else:
            result = out / f'MeshCompute-{VERSION}.exe'
            shutil.copyfile(ROOT / 'installers/windows.nsi', work / 'windows.nsi')
            (work / 'mesh-service.cmd').write_bytes(b'@echo off\r\npy -3 -I -B "%~dp0mesh-service.pyz" %*\r\n')
            subprocess.run(['makensis', '-V3', 'windows.nsi'], check=True, cwd=work)
            shutil.copyfile(work / 'MeshComputeWorker.exe', result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('platform', choices=['linux', 'macos', 'windows', 'portable'])
    parser.add_argument('--out', type=Path, default=ROOT / 'dist')
    arguments = parser.parse_args()
    print(build(arguments.platform, arguments.out.resolve()))
