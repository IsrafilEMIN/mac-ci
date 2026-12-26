import re

from ..common import Error
from ..gate import gate, repo_settings

COMMENT_MARKER = '<!-- mac-local -->'
SHA_RE = re.compile(r'^[0-9a-f]{40}$')
PER_PAGE = 100
MAX_PAGES = 100
MAX_DESCRIPTION = 140


def _valid_status(status_name):
    return (isinstance(status_name, str) and bool(status_name.strip())
            and status_name.isprintable() and len(status_name) <= 100)


def _result_fields(result):
    if not isinstance(result, dict):
        raise Error(70, 'test result is not an object',
                    'fix the test block so it returns code, planned, passed and failed')
    values = {}
    for key in ('code', 'planned', 'passed', 'failed'):
        if key not in result:
            raise Error(70, f'test result has no {key}',
                        'fix the test block so it returns code, planned, passed and failed')
        value = result[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise Error(70, f'test result {key} must be an integer',
                        'fix the test block so it returns integer counts')
        if key != 'code' and value < 0:
            raise Error(70, f'test result {key} must not be negative',
                        'fix the test block so it returns integer counts')
        values[key] = value
    skipped = result.get('skipped', False)
    if not isinstance(skipped, bool):
        raise Error(70, 'test result skipped must be true when set',
                    'fix the test block so skipped is true or absent')
    values['skipped'] = skipped
    return values


def _outcome(values):
    code = values['code']
    planned = values['planned']
    passed = values['passed']
    failed = values['failed']
    if values['skipped']:
        if code == 0 and planned == 0 and passed == 0 and failed == 0:
            return 'success', 'not needed: only documents changed'
        return 'error', 'skipped result is not valid'
    if code == 0:
        if planned > 0 and failed == 0 and passed == planned:
            return 'success', f'{passed} passed of {planned}'
        return 'error', 'test result is incomplete'
    if code == 1:
        if planned > 0:
            return 'failure', f'{failed} failed, {passed} passed of {planned} planned'
        return 'failure', 'tests failed with no result'
    if code == 124:
        return 'error', 'time limit passed'
    return 'error', f'stopped with exit code {code}'


def _comment_body(status_name, sha, values, state, description):
    if values['skipped'] and state == 'success':
        headline = f'**Mac tests: not needed** for commit {sha}.'
        detail = 'Only documents changed, so no tests ran.'
    elif state == 'success':
        headline = f'**Mac tests: passed** for commit {sha}.'
        detail = f"Tests: {values['passed']} passed, {values['failed']} failed, {values['planned']} planned. Exit code: 0."
    elif state == 'failure':
        headline = f'**Mac tests: failed** for commit {sha}.'
        detail = f"Tests: {values['passed']} passed, {values['failed']} failed, {values['planned']} planned. Exit code: {values['code']}."
    else:
        headline = f'**Mac tests: error** for commit {sha}.'
        detail = f"Tests: {values['passed']} passed, {values['failed']} failed, {values['planned']} planned. Exit code: {values['code']}."
    return '\n'.join([
        COMMENT_MARKER,
        headline,
        '',
        detail,
        f'Result: {description}.',
        f'Status: {status_name}.',
        '',
        'This result comes from an automatic Mac test run. The login that posts it could lie, so it protects against mistakes, not against a lie. It counts only for the commit above; a new push needs a new run.',
    ])


def _trusted(user, allowed):
    if not isinstance(user, dict):
        return False
    login = user.get('login')
    if not isinstance(login, str) or not login:
        return False
    if login.casefold() in allowed:
        return True
    return user.get('type') == 'Bot' and login.casefold().endswith('[bot]')


def _find_comment(api, repo_path, pr, allowed):
    page = 1
    while True:
        if page > MAX_PAGES:
            raise Error(69, f'GitHub comment list for pull request #{pr} did not end after {MAX_PAGES} pages; refusing to add another comment',
                        'check GitHub API pagination and retry')
        data = api.request(f'/repos/{repo_path}/issues/{pr}/comments?per_page={PER_PAGE}&page={page}')
        if not isinstance(data, list):
            raise Error(69, f'GitHub returned an unexpected comment list for pull request #{pr}',
                        'check GitHub API access and retry')
        for item in data:
            if not isinstance(item, dict):
                raise Error(69, f'GitHub returned an unexpected comment for pull request #{pr}',
                            'check GitHub API access and retry')
            body = item.get('body')
            if not isinstance(body, str):
                raise Error(69, f'GitHub returned a comment without text for pull request #{pr}',
                            'check GitHub API access and retry')
            if not body.startswith(COMMENT_MARKER):
                continue
            if not _trusted(item.get('user'), allowed):
                continue
            comment_id = item.get('id')
            if isinstance(comment_id, bool) or not isinstance(comment_id, int) or comment_id < 1:
                raise Error(69, f'GitHub returned a marker comment without an id for pull request #{pr}',
                            'check GitHub API access and retry')
            return comment_id
        if len(data) < PER_PAGE:
            return None
        page += 1


def pending(api, repo, sha, status_name):
    if not _valid_status(status_name):
        raise Error(78, 'status_name must be a printable string of at most 100 characters',
                    'correct status_name in the config')
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise Error(2, 'a full 40-character commit sha is needed for a pending status',
                    'pass the exact commit being tested')
    _name, _allowed, repo_path = repo_settings(repo)
    api.request(f'/repos/{repo_path}/statuses/{sha}', method='POST', data={
        'state': 'pending',
        'context': status_name,
        'description': 'the Mac tests are running',
    })
    return None


def report(api, repo, pr, sha, status_name, result):
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 1:
        raise ValueError('pr must be a positive integer')
    if not _valid_status(status_name):
        raise Error(78, 'status_name must be a printable string of at most 100 characters',
                    'correct status_name in the config')
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise Error(2, 'a full 40-character commit sha is needed to report',
                    'pass the exact commit that was tested')
    values = _result_fields(result)
    state, description = _outcome(values)
    description = description[:MAX_DESCRIPTION]
    _name, allowed, repo_path = repo_settings(repo)
    comment_id = _find_comment(api, repo_path, pr, allowed)
    sha = gate(api, repo, pr, sha)
    body = _comment_body(status_name, sha, values, state, description)
    if comment_id is None:
        api.request(f'/repos/{repo_path}/issues/{pr}/comments', method='POST', data={'body': body})
    else:
        api.request(f'/repos/{repo_path}/issues/comments/{comment_id}', method='PATCH', data={'body': body})
    sha = gate(api, repo, pr, sha)
    api.request(f'/repos/{repo_path}/statuses/{sha}', method='POST', data={
        'state': state,
        'context': status_name,
        'description': description,
    })
    return None


__all__ = ['COMMENT_MARKER', 'pending', 'report']
