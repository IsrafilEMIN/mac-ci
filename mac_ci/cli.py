import argparse
import fcntl
import json
import os
import pwd
import signal
import sys
import uuid
from contextlib import contextmanager

from .checkout import checkout, cleanup, recipe
from .common import EXITS, Error
from .config import settings
from .gate import gate
from .github import GitHub
from .records import Store
from .report import report
from .run import run
from .test import recover, test
from .watch import check_rules, watch


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Error(64, message)


def arguments(argv):
    common = Parser(add_help=False, argument_default=argparse.SUPPRESS, allow_abbrev=False)
    common.add_argument('--config', metavar='FILE')
    common.add_argument('--json', action='store_true')
    parser = Parser(prog='mac-ci', parents=[common], allow_abbrev=False,
                    description='Check trusted pull requests on a Mac.')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('gate', 'checkout', 'test', 'report', 'run'):
        cmd = commands.add_parser(name, parents=[common])
        cmd.add_argument('repo')
        cmd.add_argument('pr', type=int)
        cmd.add_argument('--sha', help='require this exact head')
    commands.add_parser('status', parents=[common])
    commands.add_parser('rules', parents=[common])
    commands.add_parser('watch', parents=[common]).add_argument('--once', action='store_true')
    log = commands.add_parser('log', parents=[common])
    log.add_argument('--run')
    log.add_argument('--last', type=int)
    log.add_argument('--follow', action='store_true')
    commands.add_parser('help', parents=[common]).add_argument('topic', choices=['exits'])
    args = parser.parse_args(argv)
    if getattr(args, 'pr', 1) < 1 or (getattr(args, 'last', None) or 0) < 0:
        raise Error(64, 'use a positive PR number and a nonnegative log count')
    return args


def emit(obj, machine, plain=None):
    if machine:
        print(json.dumps({'format': 1, 'program': 'mac-ci', **obj}), flush=True)
    elif plain is not None:
        print(plain, flush=True)
    else:
        print(' '.join(f'{key}={value}' for key, value in obj.items()), flush=True)


@contextmanager
def exclusive(folder):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / 'lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Error(75, 'data directory is in use') from exc
        yield


def require_agent():
    if os.geteuid() == 0 or pwd.getpwuid(os.geteuid()).pw_name != 'underground':
        raise Error(77, 'execution requires the underground account')


def perform(args, cfg, store, api, run_id):
    if args.command == 'rules':
        checks = check_rules(cfg, store, api)
        return {'rules': checks, 'code': 0 if all(checks.values()) else 1}
    if args.command == 'watch':
        recover(cfg)
        cleanup(cfg)
        watch(cfg, store, api, once=args.once)
        return {'code': 0}
    repo = next((r for r in cfg['repos'] if r['name'] == args.repo), None)
    if not repo:
        raise Error(2, 'repository is not listed')
    pr = args.pr
    if args.command == 'run':
        return run(cfg, store, api, repo, pr, run_id, args.sha)
    sha = gate(api, repo, pr, args.sha)
    if args.command == 'gate':
        return {'may_run': True, 'sha': sha}
    if args.command == 'report':
        saved = store.get(args.repo, 'receipt')
        if not saved or saved['pr'] != pr or saved['sha'] != sha:
            raise Error(2, 'no local test result for this head', 'run mac-ci test first')
        result = saved['result']
        report(api, repo, pr, sha, cfg['status_name'], result)
        return {'sha': sha, 'reported': True}
    with checkout(cfg, api, repo, sha) as folder:
        if args.command == 'checkout':
            return {'sha': sha, 'checked_out': True}
        plan = recipe(api, repo)
        gate(api, repo, pr, sha)
        store.save(args.repo, 'receipt', None)
        result = test(cfg, folder, plan, run_id)
    store.log(run_id, 'test', f'{args.repo} PR #{pr} {sha}: exit {result["code"]}',
              'error' if result['code'] else 'info')
    store.save(args.repo, 'receipt', {'pr': pr, 'sha': sha, 'result': result})
    return {'sha': sha, **result}


def dispatch(args, machine):
    if args.command == 'help':
        emit({'exits': EXITS}, machine, '\n'.join(
            f'{code:>3} {name}: {text}; {action}' for code, (name, text, action) in EXITS.items()))
        return 0
    cfg, invalid = settings(getattr(args, 'config', None), isolate=args.command == 'watch')
    store = Store(cfg)
    if args.command == 'status':
        status = store.status()
        lines = [status['state']]
        lines.extend(f"{f['name']}: {f['text']}" for f in status['facts'])
        lines.extend(f"{m['text']}; {m['do']}" for m in status['messages'])
        emit(status, machine, '\n'.join(lines))
        return int(bool(status['messages']))
    if args.command == 'log':
        for row in store.logs(args.last, args.run, args.follow):
            emit(row, machine, '{time} {level} {run} {block}: {text}'.format(**row))
        return 0
    if args.command not in ('gate', 'rules'):
        require_agent()
    with exclusive(cfg['data_dir']):
        run_id = uuid.uuid4().hex
        if args.command == 'watch':
            store.message('settings', '; '.join(invalid) or None, 'correct the named settings')
        try:
            result = perform(args, cfg, store, GitHub(cfg, store), run_id)
        except Error as exc:
            store.log(run_id, args.command, str(exc), 'info' if exc.code == 2 else 'error')
            raise
        finally:
            if args.command != 'watch':
                store.flush()
        code = result.get('code', 0)
        if code:
            result['error'] = str(Error(code, f'{args.command} run {run_id}'))
            if not machine:
                print(result.pop('error'), file=sys.stderr)
        emit({'run': run_id, **result}, machine)
        return code


def stop(signum, frame):
    raise SystemExit(128 + signum)


def main(argv):
    os.umask(0o077)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    machine = '--json' in argv
    try:
        return dispatch(arguments(argv), machine)
    except Error as exc:
        error = exc
    except Exception as exc:
        error = Error(70, type(exc).__name__)
    if machine:
        emit({'code': error.code, 'error': str(error), **({'state': 'settings', 'facts': [], 'messages': []}
             if error.code == 78 else {})}, True)
    else:
        print(error, file=sys.stderr)
    return error.code
