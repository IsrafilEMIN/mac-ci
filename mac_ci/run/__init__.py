import time

from ..checkout import checkout, recipe
from ..common import Error, stamp
from ..gate import docs_only, gate
from ..report import pending, report
from ..test import test

TESTED_LIMIT = 64


def failed(cfg, store, name, run_id, block, error, key='retry'):
    previous = store.get(name, key) or {}
    count = min(previous.get('count', 0) + 1, 16)
    now = time.time()
    delay = min(cfg['interval'] * 2 ** (count - 1), 3600)
    until = error.retry_at if error.retry_at > now else now + delay
    store.save(name, key, {'until': until, 'count': count})
    text = f'{name}: {block}: {error.detail}'
    store.log(run_id, block, f'{text}; retry in {until - now:.0f}s', 'error')
    store.message(f'{key}:{name}', text, error.action)


def recovered(store, name, key='retry'):
    if store.get(name, key):
        store.save(name, key, None)
        store.message(f'{key}:{name}')


def run(cfg, store, api, repo, pr, run_id, sha=None):
    name = repo['name']
    label = f'{name} PR #{pr}'
    block = 'gate'
    try:
        sha = gate(api, repo, pr, sha)
        tested = store.get(name, 'tested', [])
        if docs_only(api, repo, pr):
            result = {'code': 0, 'planned': 0, 'passed': 0, 'failed': 0, 'skipped': True}
            store.log(run_id, block, f'{label}: only documents changed; tests not needed')
        else:
            block = 'recipe'
            plan = recipe(api, repo)
            block = 'checkout'
            started = False
            try:
                with checkout(cfg, api, repo, sha) as folder:
                    block = 'gate'
                    gate(api, repo, pr, sha)
                    if sha in tested:
                        tested.remove(sha)
                        store.save(name, 'tested', tested)
                    block = 'report'
                    pending(api, repo, sha, cfg['status_name'])
                    started = True
                    block = 'test'
                    result = test(cfg, folder, plan, run_id)
            except Error as exc:
                if started and exc.code != 2:
                    report(api, repo, pr, sha, cfg['status_name'],
                           {'code': exc.code, 'planned': 0, 'passed': 0, 'failed': 0})
                raise
            store.log(run_id, block, f'{label} {sha}: exit {result["code"]}',
                      'error' if result['code'] else 'info')
        block = 'report'
        report(api, repo, pr, sha, cfg['status_name'], result)
    except Error as exc:
        if exc.code == 2:
            store.log(run_id, block, f'{label}: {exc.detail}; status not posted')
        else:
            failed(cfg, store, name, run_id, block, exc)
        raise

    code = result['code']
    store.log(run_id, block, f'{label}: posted {cfg["status_name"]} for {sha}')
    store.save(name, 'last', {'pr': pr, 'sha': sha, 'code': code, 'time': stamp()})
    if sha not in tested:
        tested = (tested + [sha])[-TESTED_LIMIT:]
        store.save(name, 'tested', tested)
    waiting = store.get(name, 'waiting', [])
    if pr in waiting:
        waiting.remove(pr)
        store.save(name, 'waiting', waiting)
    recovered(store, name)
    store.message(f'tests:{name}', f'{label}: tests exited with code {code}' if code else None,
                  f'read the log for run {run_id}')
    return {**result, 'sha': sha}
