from urllib.parse import quote

from ..common import Error
from ..config import repository
from ..github import APIError

PER_PAGE = 100
MAX_PAGES = 100


def _config(repo):
    try:
        repository(repo, 0)
    except Error:
        return None
    return repo['name'], repo['default_branch']


def _valid_status(status_name):
    return (isinstance(status_name, str) and bool(status_name.strip())
            and status_name.isprintable() and len(status_name) <= 100)


def _list_rulesets(api, repo_path, name):
    items = []
    page = 1
    while True:
        if page > MAX_PAGES:
            raise Error(69, f'GitHub ruleset list for {name} did not end after {MAX_PAGES} pages; refusing to continue',
                        'check GitHub API pagination and retry')
        data = api.request(f'/repos/{repo_path}/rulesets?per_page={PER_PAGE}&page={page}')
        if not isinstance(data, list):
            raise Error(69, f'GitHub returned an unexpected ruleset list for {name}',
                        'check GitHub API access and retry')
        items.extend(data)
        if len(data) < PER_PAGE:
            return items
        page += 1


def _covers(conditions, branch):
    if not isinstance(conditions, dict):
        return False
    ref_name = conditions.get('ref_name')
    if not isinstance(ref_name, dict):
        return False
    include = ref_name.get('include')
    exclude = ref_name.get('exclude', [])
    if exclude is None:
        exclude = []
    if not isinstance(include, list) or not include or not all(isinstance(item, str) for item in include):
        return False
    if not isinstance(exclude, list) or exclude:
        return False
    exact = f'refs/heads/{branch}'
    for pattern in include:
        if pattern in ('~DEFAULT_BRANCH', '~ALL', exact):
            return True
    return False


def _required_status(parameters, status_name):
    if not isinstance(parameters, dict):
        return False
    checks = parameters.get('required_status_checks')
    if isinstance(checks, list):
        for item in checks:
            if isinstance(item, dict) and item.get('context') == status_name:
                return True
            if isinstance(item, str) and item == status_name:
                return True
    contexts = parameters.get('contexts')
    if isinstance(contexts, list):
        for item in contexts:
            if isinstance(item, str) and item == status_name:
                return True
    return False


def _safe_bypass(actors):
    return isinstance(actors, list) and not actors


def _safe_ruleset(detail, branch, status_name):
    if not isinstance(detail, dict):
        return False
    if not _covers(detail.get('conditions'), branch):
        return False
    rules_list = detail.get('rules')
    if not isinstance(rules_list, list):
        return False
    requires_status = False
    has_pull_request = False
    for rule in rules_list:
        if not isinstance(rule, dict):
            return False
        kind = rule.get('type')
        if kind == 'required_status_checks' and _required_status(rule.get('parameters'), status_name):
            requires_status = True
        elif kind == 'pull_request':
            has_pull_request = True
    if not requires_status or not has_pull_request:
        return False
    return _safe_bypass(detail.get('bypass_actors'))


def _safe_classic_protection(protection, status_name):
    if not isinstance(protection, dict):
        return False
    if not isinstance(protection.get('required_pull_request_reviews'), dict):
        return False
    checks = protection.get('required_status_checks')
    if not isinstance(checks, dict):
        return False
    contexts = checks.get('contexts')
    entries = checks.get('checks')
    has_context = False
    if contexts is not None:
        if not isinstance(contexts, list) or not all(isinstance(item, str) for item in contexts):
            return False
        has_context = status_name in contexts
    if entries is not None:
        if not isinstance(entries, list):
            return False
        for item in entries:
            if not isinstance(item, dict) or not isinstance(item.get('context'), str):
                return False
            if item['context'] == status_name:
                has_context = True
    return has_context


def _classic_protection(api, repo_path, branch, status_name):
    path = f'/repos/{repo_path}/branches/{quote(branch, safe="")}/protection'
    try:
        protection = api.request(path)
    except APIError as exc:
        if exc.status == 404:
            return False
        raise
    return _safe_classic_protection(protection, status_name)


def rules(api, repo, status_name):
    config = _config(repo)
    if config is None or not _valid_status(status_name):
        return False
    name, branch = config
    repo_path = quote(name, safe='/')
    meta = api.request(f'/repos/{repo_path}')
    if not isinstance(meta, dict):
        raise Error(69, f'GitHub returned unexpected repository data for {name}',
                    'check GitHub API access and retry')
    actual = meta.get('default_branch')
    if not isinstance(actual, str) or not actual or actual != branch:
        return False
    permissions = meta.get('permissions')
    if not isinstance(permissions, dict):
        return False
    if permissions.get('admin') is not False or permissions.get('push') is not False:
        return False
    if permissions.get('maintain') is True:
        return False
    for summary in _list_rulesets(api, repo_path, name):
        if not isinstance(summary, dict):
            raise Error(69, f'GitHub returned an unexpected ruleset entry for {name}',
                        'check GitHub API access and retry')
        if summary.get('target') != 'branch' or summary.get('enforcement') != 'active':
            continue
        ruleset_id = summary.get('id')
        if isinstance(ruleset_id, bool) or not isinstance(ruleset_id, int) or ruleset_id < 1:
            raise Error(69, f'GitHub returned a ruleset without an id for {name}',
                        'check GitHub API access and retry')
        detail = api.request(f'/repos/{repo_path}/rulesets/{ruleset_id}')
        if not isinstance(detail, dict):
            raise Error(69, f'GitHub returned an unexpected ruleset {ruleset_id} for {name}',
                        'check GitHub API access and retry')
        enforcement = detail.get('enforcement')
        target = detail.get('target')
        if enforcement is not None and enforcement != 'active':
            continue
        if target is not None and target != 'branch':
            continue
        if _safe_ruleset(detail, branch, status_name):
            return True
    return _classic_protection(api, repo_path, branch, status_name)


__all__ = ['rules']
