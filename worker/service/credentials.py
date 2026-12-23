"""OS-backed bearer storage. Secrets never appear in command arguments."""
import base64
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from uuid import UUID

SERVICE = 'org.meshcompute.worker'


def powershell():
    return [str(Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'),
            '-NoLogo', '-NoProfile', '-NonInteractive', '-Command']


def private_command(command, data=None):
    # Never surface a credential helper's stdout, stderr or raw exception.
    try:
        result = subprocess.run(command, input=data or b'', capture_output=True, timeout=30, check=True,
                                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0)
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise SystemExit('OS credential operation failed. Check your login session and credential store.') from None


def backend():
    if sys.platform == 'darwin':
        return 'keychain'
    if sys.platform == 'win32':
        return 'dpapi'
    # systemd 256+ can bind encrypted credentials to the user. Older
    # desktops may have an unlocked Secret Service collection instead.
    if shutil.which('systemd-creds') and b'--user' in private_command(['systemd-creds', '--help']):
        return 'systemd'
    if shutil.which('secret-tool'):
        return 'libsecret'
    raise SystemExit('Install systemd-creds 256+ or secret-tool with an unlocked login collection.')


def validate(token):
    if not re.fullmatch(rb'[A-Za-z0-9_-]{1,256}', token):
        raise SystemExit('Invalid worker token.')
    return token


class Credential:
    def __init__(self, directory, store, worker_id):
        self.path = directory / 'token.encrypted'
        self.store = store
        self.account = str(UUID(worker_id))

    def transform(self, data, *, encrypt):
        if self.store == 'systemd':
            return private_command(['systemd-creds', '--user', '--name=meshcompute-' + self.account,
                                    'encrypt' if encrypt else 'decrypt', '-', '-'], data)
        if self.store != 'dpapi':
            raise SystemExit('Unknown credential store.')
        method = 'Protect' if encrypt else 'Unprotect'
        # Use base64 to transport binary DPAPI blobs through PowerShell stdin.
        code = (
            "$ErrorActionPreference='Stop'; Add-Type -AssemblyName System.Security; "
            "$data=[Convert]::FromBase64String([Console]::ReadLine()); "
            f"$bytes=[Security.Cryptography.ProtectedData]::{method}($data,$null,"
            "[Security.Cryptography.DataProtectionScope]::CurrentUser); "
            "[Console]::Write([Convert]::ToBase64String($bytes))"
        )
        return base64.b64decode(private_command(powershell() + [code], base64.b64encode(data) + b'\n'),
                                validate=True)

    def save(self, token):
        validate(token)
        if self.store == 'keychain':
            # security -i reads its commands from a pipe. Both interpolated
            # fields are restricted to UUID / URL-safe token characters.
            line = f'add-generic-password -a {self.account} -s {SERVICE} -w '.encode()
            private_command(['/usr/bin/security', '-i'], line + token + b'\n')
        elif self.store == 'libsecret':
            private_command(['secret-tool', 'store', '--label=MeshCompute worker', 'service', SERVICE,
                             'account', self.account], token)
        else:
            blob = self.transform(token, encrypt=True)
            target = self.path.open('xb')
            try:
                with target:
                    target.write(blob)
            except OSError:
                self.path.unlink(missing_ok=True)
                raise
        try:
            if self.load() != token:
                raise SystemExit('Credential verification failed. Check the OS credential store.')
        except (OSError, ValueError, SystemExit):
            # No settings have been committed yet. Do not leave a credential
            # blocking a retry when the new entry cannot be read back.
            self.remove()
            raise

    def load(self):
        if self.store == 'keychain':
            token = private_command(['/usr/bin/security', 'find-generic-password', '-w',
                                     '-a', self.account, '-s', SERVICE])
        elif self.store == 'libsecret':
            token = private_command(['secret-tool', 'lookup', 'service', SERVICE, 'account', self.account])
        else:
            token = self.transform(self.path.read_bytes(), encrypt=False)
        return validate(token)

    def remove(self):
        if self.store == 'keychain':
            private_command(['/usr/bin/security', 'delete-generic-password', '-a', self.account, '-s', SERVICE])
        elif self.store == 'libsecret':
            private_command(['secret-tool', 'clear', 'service', SERVICE, 'account', self.account])
        else:
            self.path.unlink(missing_ok=True)
