import re
from urllib.parse import quote

from ..common import Error
from ..config import repository

SHA_RE = re.compile(r'^[0-9a-f]{40}$')
PER_PAGE = 100
MAX_PAGES = 100
MAX_FILES = 3000
DOC_SUFFIX = '.md'


def repo_settings(repo):
    try:
        repository(repo, 0)
    except Error as exc:
        raise Error(2, f'{exc.detail}; nothing will run for it', 'correct the repository setting') from exc
    name = repo['name']
    allowed = {author.casefold() for author in repo['authors']}
    return name, allowed, quote(name, safe='/')


def _refuse(detail):
    raise Error(2, detail, 'only an open, non-draft pull request from the same repository by a listed author can run')


def _malformed(detail):
    raise Error(69, f'GitHub returned an unexpected pull request ({detail}); refusing to run',
                'check GitHub API access and retry')


def _pull_eligibility(data, repo_name, allowed, expected_pr=None, require_number=False):
    if not isinstance(data, dict):
        _malformed('not an object')
    number = data.get('number')
    if number is not None:
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            _malformed('number')
        if expected_pr is not None and number != expected_pr:
            _malformed('number does not match the request')
    elif require_number:
        _malformed('number')
    label = number if number is not None else expected_pr
    if label is None:
        label = '?'
    state = data.get('state')
    if not isinstance(state, str) or not state:
        _malformed('state')
    if state != 'open':
        _refuse(f'pull request #{label} is not open (state {state!r})')
    if data.get('merged') is True or data.get('merged_at'):
        _refuse(f'pull request #{label} is already merged')
    draft = data.get('draft')
    if not isinstance(draft, bool):
        _malformed('draft flag')
    if draft:
        _refuse(f'pull request #{label} is a draft')
    head = data.get('head')
    base = data.get('base')
    if not isinstance(head, dict) or not isinstance(base, dict):
        _malformed('head or base')
    if 'repo' not in head or 'repo' not in base:
        _malformed('head or base repository')
    head_repo = head.get('repo')
    base_repo = base.get('repo')
    if head_repo is None or base_repo is None:
        _refuse(f'pull request #{label} comes from a fork or a deleted repository')
    if not isinstance(head_repo, dict) or not isinstance(base_repo, dict):
        _malformed('head or base repository')
    head_name = head_repo.get('full_name')
    base_name = base_repo.get('full_name')
    if not isinstance(head_name, str) or not head_name or not isinstance(base_name, str) or not base_name:
        _malformed('repository full_name')
    wanted = repo_name.casefold()
    if head_name.casefold() != wanted or base_name.casefold() != wanted:
        _refuse(f'pull request #{label} is not from {repo_name} (head {head_name}, base {base_name}); forks do not run')
    sha = head.get('sha')
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        _malformed('head commit')
    user = data.get('user')
    if not isinstance(user, dict):
        _refuse(f'pull request #{label} has no GitHub author login')
    login = user.get('login')
    if not isinstance(login, str) or not login:
        _refuse(f'pull request #{label} has no GitHub author login')
    if login.casefold() not in allowed:
        _refuse(f'pull request #{label} author @{login} is not an allowed author for {repo_name}')
    return number, sha


def _get_pull(api, repo_path, repo_name, pr):
    try:
        data = api.request(f'/repos/{repo_path}/pulls/{pr}')
    except Error as exc:
        if getattr(exc, 'status', None) == 404:
            raise Error(2, f'pull request #{pr} was not found in {repo_name}',
                        'check the repository and pull request number') from exc
        raise
    return data


def gate(api, repo, pr, sha=None):
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 1:
        raise ValueError('pr must be a positive integer')
    name, allowed, repo_path = repo_settings(repo)
    data = _get_pull(api, repo_path, name, pr)
    _, head_sha = _pull_eligibility(data, name, allowed, expected_pr=pr)
    if sha is not None and (not isinstance(sha, str) or sha != head_sha):
        raise Error(2, f'requested commit {sha!r} is not the head of pull request #{pr} ({head_sha}); only the current head commit may run',
                    'ask for the current head commit of the pull request')
    return head_sha


def pulls(api, repo):
    name, allowed, repo_path = repo_settings(repo)
    numbers = []
    seen = set()
    page = 1
    while True:
        if page > MAX_PAGES:
            raise Error(69, f'GitHub pull request list for {name} did not end after {MAX_PAGES} pages; refusing to continue',
                        'check GitHub API pagination and retry')
        data = api.request(f'/repos/{repo_path}/pulls?state=open&per_page={PER_PAGE}&page={page}')
        if not isinstance(data, list):
            raise Error(69, f'GitHub returned an unexpected pull request list for {name}',
                        'check GitHub API access and retry')
        for item in data:
            try:
                number, _ = _pull_eligibility(item, name, allowed, require_number=True)
            except Error as exc:
                if exc.code == 2:
                    continue
                raise
            if number not in seen:
                seen.add(number)
                numbers.append(number)
        if len(data) < PER_PAGE:
            return numbers
        page += 1


def _doc_path(path):
    if not path.casefold().endswith(DOC_SUFFIX):
        return False
    parts = path.replace('\\', '/').split('/')
    if parts and parts[0].casefold() == 'tests':
        return False
    return True


def _doc_entry(item):
    if not isinstance(item, dict):
        return False
    filename = item.get('filename')
    if not isinstance(filename, str) or not filename:
        return False
    status = item.get('status', 'modified')
    if status not in ('added', 'modified', 'removed', 'renamed'):
        return False
    if not _doc_path(filename):
        return False
    if status == 'renamed' or 'previous_filename' in item:
        previous = item.get('previous_filename')
        if not isinstance(previous, str) or not previous or not _doc_path(previous):
            return False
    return True


def docs_only(api, repo, pr):
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 1:
        raise ValueError('pr must be a positive integer')
    name, _allowed, repo_path = repo_settings(repo)
    seen = 0
    page = 1
    while True:
        if page > MAX_PAGES:
            raise Error(69, f'GitHub changed-file list for {name} pull request #{pr} did not end; refusing to skip tests',
                        'check GitHub API pagination and retry')
        data = api.request(f'/repos/{repo_path}/pulls/{pr}/files?per_page={PER_PAGE}&page={page}')
        if not isinstance(data, list):
            raise Error(69, f'GitHub returned an unexpected changed-file list for {name} pull request #{pr}',
                        'check GitHub API access and retry')
        for item in data:
            seen += 1
            if seen >= MAX_FILES:
                return False
            if not _doc_entry(item):
                return False
        if len(data) < PER_PAGE:
            return seen > 0
        page += 1


__all__ = ['docs_only', 'gate', 'pulls']
