"""Private worker entry independent of the legacy RPC control plane."""
import sys

ROLES = frozenset({'file-worker', 'process-worker', 'external-worker'})


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == 'file-worker':
        from forge.tools.file_worker import main as worker_main
        return worker_main(arguments[1:])
    if arguments and arguments[0] in ('process-worker','external-worker'):
        from forge.release.processes import main as process_main
        return process_main(arguments[1:],gated=arguments[0]=='process-worker')
    raise SystemExit('Expected one private worker role: ' + ', '.join(sorted(ROLES)))


if __name__ == '__main__':
    raise SystemExit(main())
