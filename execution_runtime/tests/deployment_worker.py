"""Test-only Launcher supervisor/Native composition, always synthetic state + SDK."""
import argparse
from dataclasses import replace
from execution_runtime import market_processes, native
from execution_runtime.runtime import ExecutionRuntime
from functools import partial
import io
import os
from pathlib import Path
import sys

from execution_runtime import __main__ as entry, control, launch, service
from execution_runtime.launch import LauncherOwner, record_supervisor_failure, supervise
from .fake_sdk import DAY, NOW, FakeBroker, FakeSession


def compose(market, state, lease, **options):
    assert (state / 'SYNTHETIC_ONLY').is_file() and market == 'TW' and lease.held
    class Factory:
        def current_day(self):
            return DAY
        def __call__(self):
            if (state / 'fatal-login').exists():
                from execution.contracts import ExecutionRejected
                raise ExecutionRejected('KGI_LOGIN_INCOMPLETE')
            with (state / 'fake-logins.txt').open('a', encoding='ascii') as output:
                output.write('synthetic\n')
            sdk = FakeSession(FakeBroker(state / 'fake-broker.json'), submit_mode='error_after')
            return replace(sdk.binding(), current_day=self.current_day)
        def close_unclaimed(self):
            pass
    factory = Factory()
    now = NOW.replace(month=11, day=1) if (state / 'weekend').is_file() else NOW
    runtime = ExecutionRuntime(state / 'simulation.sqlite', account_id=None, trade_date=DAY,
        session_factory=factory, native_prices=True, market=market, clock=lambda: now, **options)
    return runtime, factory


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--directory', required=True)
    parser.add_argument('--address', required=True)
    parser.add_argument('--native-python', required=True)
    parser.add_argument('--scenario', choices=('normal', 'backoff', 'orphan'), default='normal')
    parser.add_argument('--native', action='store_true')
    parser.add_argument('--persistent', action='store_true')
    parser.add_argument('--startup-id', required=True)
    parser.add_argument('--owner-pid', type=int)
    parser.add_argument('--owner-created')
    args = parser.parse_args()
    root = Path(args.directory).resolve()
    assert (root / 'SYNTHETIC_ONLY').is_file()
    control.ADDRESS = service.ADDRESS = args.address
    if not args.native:
        owner = LauncherOwner(args.owner_pid, args.owner_created)
        command = [args.native_python, '-B', '-m', __spec__.name,
                   '--directory', str(root), '--address', args.address,
                   '--native-python', args.native_python, '--scenario', args.scenario, '--native']
        if args.scenario == 'orphan':
            read = launch.optional_receipt
            def read_until_fault(path):
                if (root / 'inject-supervisor-failure').exists():
                    raise OSError(13, 'synthetic supervisor failure')
                return read(path)
            launch.optional_receipt = read_until_fault
        try:
            return supervise(command, launch.supervisor_identity(), root, args.startup_id, owner=owner, retry_base=10, retry_cap=10)
        except OSError as error:
            if args.scenario != 'orphan':
                raise
            record_supervisor_failure(root, args.startup_id, owner, error)
            return 2
        finally:
            owner.close()
    entry.STATE = root
    native.deployment_modes = lambda: (True, False)
    market_processes.serve_markets = partial(market_processes.serve_markets, address=args.address, compose=compose)
    if args.scenario == 'backoff':
        original = market_processes.record_startup
        def crash_after_ready(path, identity, value):
            original(path, identity, value)
            if value['status'] == 'READY':
                os._exit(73)
        market_processes.record_startup = crash_after_ready
    entry.native_run(io.StringIO(), persistent=True, startup_id=args.startup_id)
    assert not any(k == 'kgisuperpy' or k.startswith('kgisuperpy.') for k in sys.modules)
    return 0


if __name__ == '__main__':
    try:
        result = main()
    except Exception:
        # Supervisor/Native stdio is deliberately suppressed. Preserve fixture
        # failures in synthetic state only, so process races remain diagnosable.
        import traceback
        directory = Path(sys.argv[sys.argv.index('--directory') + 1])
        if (directory / 'SYNTHETIC_ONLY').is_file():
            (directory / ('fixture-error-' + str(os.getpid()) + '.txt')).write_text(traceback.format_exc(), encoding='utf-8')
        raise
    raise SystemExit(result)
