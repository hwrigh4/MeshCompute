"""Internal guest entry point. The host owns stdin for the session lifetime."""
import json
import os
import sys

from worker.host import SETTINGS
from worker.main import parse_args


def main():
    if sys.platform != 'linux' or sys.stdin.isatty():
        raise SystemExit('Expected a Linux guest with a private input pipe.')
    try:
        line = sys.stdin.buffer.readline(65536)
        if not line.endswith(b'\n'):
            raise ValueError
        request = json.loads(line)
        values = request['settings']
        argv = request['argv']
        if (not isinstance(values, dict) or not values.keys() <= SETTINGS
                or not all(isinstance(value, str) and '\0' not in value for value in values.values())
                or not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise SystemExit('Invalid MeshCompute guest request.') from None
    args = parse_args(argv)
    if args.action == 'setup':
        raise SystemExit('Setup must run on the desktop host.')
    # A guest login profile must never select another identity, socket or state directory.
    for key in list(os.environ):
        if key.upper() in SETTINGS:
            del os.environ[key]
    os.environ.update(values)
    from worker.linux import run
    run(args, supervised=True)


if __name__ == '__main__':
    main()
