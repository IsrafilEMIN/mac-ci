import re
from pathlib import Path

from ..common import Error, load_json


def fields(obj, allowed, where):
    if not isinstance(obj, dict):
        raise Error(78, f'{where} must be an object')
    for key in obj:
        if key not in allowed:
            raise Error(78, f'unknown field {where}.{key!r}')


def text(value):
    return isinstance(value, str) and value.strip() and value.isprintable()


def repository(item, index):
    label = f'repos[{index}]'
    fields(item, ('name', 'authors', 'default_branch'), label)
    name = item.get('name')
    if not text(name) or not re.fullmatch(r'[\w-]+/[\w.-]+', name, re.ASCII) or name.split('/')[1] in ('.', '..'):
        raise Error(78, f'{label}.name must be owner/repository')
    authors = item.get('authors')
    if not isinstance(authors, list) or not authors or not all(
        text(a) and re.fullmatch(r'[a-zA-Z0-9-]+(?:\[bot\])?', a) for a in authors
    ):
        raise Error(78, f'{label}.authors must list exact GitHub logins')
    branch = item.get('default_branch')
    if (not text(branch) or branch.startswith('-') or branch.endswith('.') or branch == '@'
            or any(c in branch for c in (' ', '~', '^', ':', '?', '*', '[', '\\', '..', '@{'))
            or any(not part or part.startswith('.') or part.endswith('.lock') for part in branch.split('/'))):
        raise Error(78, f'{label}.default_branch must name a branch')
    return item


def settings(path, *, isolate=False):
    if not path:
        raise Error(78, 'missing --config <path>')
    try:
        cfg = load_json(Path(path).read_text(encoding='utf-8'))
    except (OSError, UnicodeError) as exc:
        raise Error(78, 'cannot read --config file') from exc
    fields(cfg, ('repos', 'time_limit', 'interval', 'status_name', 'github_token_cmd',
                 'data_dir', 'alert', 'log_days'), 'config')
    for key, default in [('time_limit', '10m'), ('interval', '60s')]:
        val = cfg.get(key, default)
        if not text(val) or not re.fullmatch('[1-9][0-9]{0,7}[smh]', val):
            raise Error(78, f'{key} needs a positive duration in s, m or h')
        cfg[key] = int(val[:-1]) * {'s': 1, 'm': 60, 'h': 3600}[val[-1]]
    if not text(cfg.setdefault('status_name', 'mac-local')) or len(cfg['status_name']) > 100:
        raise Error(78, 'invalid status_name')
    if type(cfg.setdefault('log_days', 30)) is not int or not 1 <= cfg['log_days'] <= 365000:
        raise Error(78, 'log_days needs a positive number of days up to 365000')
    for key in ('github_token_cmd', 'alert'):
        if key == 'alert' and key not in cfg:
            cfg[key] = []
            continue
        argv = cfg.get(key)
        if not isinstance(argv, list) or not argv or not all(map(text, argv)):
            raise Error(78, f'{key} needs a command argument list')
    folder = cfg.get('data_dir', '~/.local/share/mac-ci')
    if not text(folder) or not folder.startswith(('/', '~/')):
        raise Error(78, 'data_dir must be absolute or start with ~/')
    cfg['data_dir'] = Path(folder).expanduser()
    if not isinstance(cfg.get('repos'), list) or not cfg['repos']:
        raise Error(78, 'repos must be a nonempty list')
    valid, errors = [], []
    names = set()
    for index, item in enumerate(cfg['repos']):
        try:
            repository(item, index)
        except Error as exc:
            if not isolate:
                raise
            errors.append(exc.detail)
            continue
        name = item['name'].lower()
        if name in names:
            raise Error(78, f'duplicate repos[{index}].name')
        names.add(name)
        valid.append(item)
    if not valid:
        raise Error(78, '; '.join(errors))
    cfg['repos'] = valid
    return cfg, errors
