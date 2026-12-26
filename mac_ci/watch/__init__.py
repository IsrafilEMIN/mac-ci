import time
import uuid

from ..common import Error
from ..gate import gate, pulls
from ..rules import rules
from ..run import failed, recovered, run


def _check(cfg, store, api, repo):
    name = repo['name']
    try:
        ok = rules(api, repo, cfg['status_name'])
    except Error as exc:
        failed(cfg, store, name, 'rules', 'rules', exc, 'rules_retry')
        raise
    recovered(store, name, 'rules_retry')
    store.save(name, 'rules', {'ok': ok, 'time': time.time()})
    text = f'{name}: branch rules are {"safe" if ok else "unsafe"}'
    store.log('rules', 'rules', text, 'info' if ok else 'error')
    store.message(f'rules:{name}', None if ok else text,
                  f'require {cfg["status_name"]} on {repo["default_branch"]} and limit who can push')
    return ok


def check_rules(cfg, store, api):
    checks = {}
    error = None
    for repo in cfg['repos']:
        try:
            checks[repo['name']] = _check(cfg, store, api, repo)
        except Error as exc:
            error = exc
    if error:
        raise error
    return checks


def _poll(cfg, store, api, repo):
    name = repo['name']
    tested = set(store.get(name, 'tested', []))
    waiting = {}
    for pr in sorted(pulls(api, repo)):
        try:
            sha = gate(api, repo, pr)
        except Error as exc:
            if exc.code != 2:
                raise
            store.log('watch', 'gate', f'{name} PR #{pr}: {exc.detail}')
            continue
        if sha in tested:
            store.log('watch', 'watch', f'{name} PR #{pr}: commit {sha} was already tested')
        else:
            waiting[pr] = sha
    if list(waiting) != store.get(name, 'waiting', []):
        store.save(name, 'waiting', list(waiting))
    if not waiting:
        recovered(store, name)
        return
    last = store.get(name, 'last_pr', 0)
    pr = next((p for p in waiting if p > last), next(iter(waiting)))
    store.save(name, 'last_pr', pr)
    try:
        run(cfg, store, api, repo, pr, uuid.uuid4().hex, waiting[pr])
    except Error:
        return


def watch(cfg, store, api, once=False):
    while True:
        for repo in cfg['repos']:
            name = repo['name']
            now = time.time()
            check = store.get(name, 'rules')
            if (not check or now - check['time'] >= 86400) and now >= (
                    store.get(name, 'rules_retry') or {}).get('until', 0):
                try:
                    _check(cfg, store, api, repo)
                except Error:
                    pass
                except Exception as exc:
                    failed(cfg, store, name, 'rules', 'rules',
                           Error(70, type(exc).__name__), 'rules_retry')
            if time.time() < (store.get(name, 'retry') or {}).get('until', 0):
                continue
            try:
                _poll(cfg, store, api, repo)
            except Error as exc:
                failed(cfg, store, name, 'watch', 'watch', exc)
            except Exception as exc:
                failed(cfg, store, name, 'watch', 'watch', Error(70, type(exc).__name__))
        store.flush()
        if once:
            return
        time.sleep(cfg['interval'])
