"""Cross-platform CLI. Keep Linux-only modules out of the host import path."""
import argparse
import sys

CONTROLS = ('status', 'pause', 'resume', 'drain', 'resources', 'stop-all', 'profiles', 'refresh-profiles')
AGENT_ACTIONS = ('reconcile', 'claim', 'work-once', 'run')
# A supervised agent rejected by the controller needs operator intervention.
REJECTED_EXIT = 78


def profile_arguments(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--allow', nargs='+', choices=('standard', 'sandboxed'), help='replace local permissions')
    group.add_argument('--none', action='store_true', help='disallow all new workloads')


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="MeshCompute worker and local provider controls",
        epilog="On macOS set MESHCOMPUTE_WORKER_PODMAN_MACHINE. On Windows set "
               "MESHCOMPUTE_WORKER_WSL_DISTRO. Run setup from the checkout, then doctor.",
    )
    parser.add_argument("action", nargs="?", choices=(*AGENT_ACTIONS, *CONTROLS, 'setup', 'doctor'),
                        help="Omit for heartbeats. Use run for continuous work, work-once for one job, "
                             "setup to install in an existing Linux guest, or doctor to check the runtime.")
    parser.add_argument('--cpu', type=float, help='contributed logical CPUs (resources only)')
    parser.add_argument('--memory', type=int, help='contributed MiB (resources only)')
    profile_arguments(parser)
    args = parser.parse_args(argv)
    if (args.action == 'profiles') != bool(args.allow or args.none):
        parser.error('profiles requires --allow PROFILE ... or --none. These flags apply only to profiles.')
    if args.action == 'resources' and (args.cpu is None or args.memory is None):
        parser.error('resources requires --cpu and --memory')
    if args.action != 'resources' and (args.cpu is not None or args.memory is not None):
        parser.error('--cpu/--memory require resources')
    return args


def main() -> None:
    args = parse_args(sys.argv[1:])
    if sys.platform in ('darwin', 'win32'):
        from worker.host import launch
        raise SystemExit(launch(sys.platform, args.action, sys.argv[1:]))
    if sys.platform != 'linux':
        raise SystemExit("MeshCompute supports Linux, macOS with Podman Machine and Windows with WSL2")
    if args.action == 'setup':
        raise SystemExit("Linux runs directly. Install MeshCompute in your environment and run mesh-worker doctor.")
    from worker.linux import run
    run(args)


if __name__ == "__main__":
    main()
