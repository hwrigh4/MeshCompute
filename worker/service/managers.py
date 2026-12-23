"""One foreground process, supervised by the provider's login session."""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

from worker.service.credentials import powershell

UNIT = 'meshcompute-worker.service'
LABEL = 'org.meshcompute.worker'
MARKER = 'MeshCompute worker (managed by mesh-service)'


def systemd_unit(python, program):
    def quote(value):
        return json.dumps(str(value), ensure_ascii=False).replace('%', '%%').replace('$', '$$')

    return f"""[Unit]
Description={MARKER}

[Service]
ExecStart={quote(python)} -I -B {quote(program)} _run
Restart=on-failure
RestartSec=20
KillMode=mixed
TimeoutStopSec=75
UMask=0077

[Install]
WantedBy=default.target
""".encode()


def launch_agent(python, program):
    return plistlib.dumps({
        'Label': LABEL, 'Comment': MARKER,
        'ProgramArguments': [str(python), '-I', '-B', str(program), '_run'],
        'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False},
        'ThrottleInterval': 20, 'ExitTimeOut': 75, 'ProcessType': 'Background',
        'StandardOutPath': str(program.parent / 'worker.log'),
        'StandardErrorPath': str(program.parent / 'worker.log'),
    })


# WSL distributions belong to the interactive Windows user. A task running
# under SYSTEM would select a different profile. Never request a logon password.
TASK = r"""
$ErrorActionPreference = 'Stop'
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'MeshCompute-Worker-' + $user.User.Value
$task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($task -and $task.Description -ne 'MeshCompute worker (managed by mesh-service)') {
    throw 'Another application owns this task name.'
}
switch ($env:MESH_TASK_ACTION) {
    'start' {
        $arguments = '-I -B "' + $env:MESH_TASK_PROGRAM + '" _run'
        $act = New-ScheduledTaskAction -Execute $env:MESH_TASK_PYTHON -Argument $arguments
        $login = New-ScheduledTaskTrigger -AtLogOn -User $user.Name
        $principal = New-ScheduledTaskPrincipal -UserId $user.Name -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1)
        Register-ScheduledTask -TaskName $name -Description 'MeshCompute worker (managed by mesh-service)' -Action $act -Trigger $login -Principal $principal -Settings $settings -Force | Out-Null
        Start-ScheduledTask -TaskName $name
    }
    'stop' {
        if ($task) {
            Disable-ScheduledTask -TaskName $name | Out-Null
            $end = (Get-Date).AddSeconds(75)
            while ((Get-ScheduledTask -TaskName $name).State -eq 'Running') {
                if ((Get-Date) -gt $end) { throw 'Worker is still stopping.' }
                Start-Sleep -Milliseconds 500
            }
        }
    }
    'status' { if ($task) { $task.State.ToString() } else { 'Absent' } }
    'uninstall' { if ($task) { Unregister-ScheduledTask -TaskName $name -Confirm:$false } }
}
"""


def windows(action, program):
    python = Path(sys.executable).with_name('pythonw.exe')
    if action == 'start' and not python.is_file():
        raise SystemExit('Install Windows Python with pythonw.exe support.')
    env = dict(os.environ, MESH_TASK_ACTION=action, MESH_TASK_PROGRAM=str(program),
               MESH_TASK_PYTHON=str(python))
    result = subprocess.run(powershell() + [TASK], env=env, capture_output=True, timeout=95, check=True)
    return result.stdout.decode(errors='replace').strip().lower()


def manage(action, directory):
    program = directory / 'mesh-service.pyz'
    if sys.platform == 'win32':
        return windows(action, program)

    linux = sys.platform == 'linux'
    if linux:
        config = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config'))
        path = config / 'systemd/user' / UNIT
        definition = systemd_unit(sys.executable, program)
        manager = ['systemctl', '--user']
    else:
        path = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
        definition = launch_agent(sys.executable, program)
        domain = f'gui/{os.getuid()}'
        target = f'{domain}/{LABEL}'
        manager = ['launchctl']

    def call(*args, check=True):
        return subprocess.run([*manager, *args], capture_output=True, check=check, timeout=95)

    if path.is_symlink() or (path.exists() and MARKER.encode() not in path.read_bytes()):
        raise SystemExit(f'Refusing to replace an unrelated service definition at {path}.')
    if action == 'status':
        if linux:
            return call('is-active', UNIT, check=False).stdout.decode().strip()
        state = call('print', target, check=False)
        return 'active' if b'state = running' in state.stdout else 'inactive'
    if action == 'start':
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_bytes() != definition:
            path.write_bytes(definition)
        if linux:
            call('daemon-reload')
            call('enable', '--now', UNIT)
        elif call('print', target, check=False).returncode != 0:
            call('bootstrap', domain, str(path))
    elif action == 'stop' and path.exists():
        if linux:
            call('disable', '--now', UNIT)
        else:
            if call('print', target, check=False).returncode == 0:
                call('bootout', target)
            path.unlink()
    elif action == 'uninstall' and path.exists():
        path.unlink()
        if linux:
            call('daemon-reload')
