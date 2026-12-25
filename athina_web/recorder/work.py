"""A student's own repositories, grading status and feedback, for the VS Code side bar.

Feedback is read from GitLab, not from the grading database: what stands in an issue is
exactly what the student has been given. The database may hold a grade that an instructor
has not posted yet. Only the *status* comes from there.
"""
import functools
import json
import logging
import os
import re
import zipfile
from datetime import timedelta

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from athina_web.accounts.models import UserProfile
from athina_web.assignments.models import AssignmentRepo

from .gate import HELD
from .models import Exemption, RecorderSettings, Session

EXTENSION_FILE = 'athinaweb/athina-recorder.vsix'
log = logging.getLogger('athina_web.recorder')
ISSUES, COMMENTS, THREADS, TEXT = 10, 20, 5, 60000
# Several windows, and a whole group, ask about the same repository.
FRESH, FAILED = 6, 20
REPORTER = 20
_GRADE = re.compile(r'^\| \*\*Grade\*\* \| (-?[\d.]+ / [\d.]+) \|', re.M)


@functools.lru_cache
def extension_version():
    """The version students would download now, so VS Code can point out an update."""
    try:
        with zipfile.ZipFile(os.path.join(settings.BASE_DIR, 'athina_web', 'static', EXTENSION_FILE)) as package:
            return json.loads(package.read('extension/package.json'))['version']
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return None


def _repos(key):
    return (AssignmentRepo.objects.filter(student__in=key.students(), assignment__course__isnull=False)
            .exclude(repository_url='').select_related('assignment__course', 'student'))


def repo_for(key, pk):
    return _repos(key).filter(pk=pk).first()


def _clean(url):
    from athina_web.assignments.views import _repo_url_to_web_url
    web = _repo_url_to_web_url(url)
    return web, web + '.git' if web else ''


def courses(key):
    repos = [r for r in _repos(key) if r.assignment.course_id == r.student.course_id]
    states = _states(repos)
    recorders = {c.assignment_id: c for c in RecorderSettings.objects.filter(
        assignment__in=[r.assignment_id for r in repos])}
    mine = [r.student_id for r in repos]
    recorded = set(Session.objects.filter(student__in=mine, edited=True)
                   .values_list('assignment_id', 'student_id'))
    recorded |= set(Exemption.objects.filter(student__in=mine).values_list('assignment_id', 'student_id'))
    found = {}
    for repo in sorted(repos, key=lambda r: (-r.assignment.course_id, -r.assignment_id)):
        assignment, course = repo.assignment, repo.assignment.course
        web, clone = _clean(repo.repository_url)
        if not web:
            continue
        config = recorders.get(assignment.pk)
        on = config is not None and config.accepting and bool(config.origin)
        found.setdefault(course.pk, {'id': course.pk, 'name': course.name, 'work': []})['work'].append({
            'repo': repo.pk, 'name': assignment.name, 'web': web, 'clone': clone,
            'open': assignment.active, **states.get(repo.pk, {'status': 'unknown', 'due': None, 'stamp': ''}),
            'issues': assignment.output_method == 'gitlab_issues',
            'recorder': {'setup': config.setup_url, 'required': config.required,
                         'done': (assignment.pk, repo.student_id) in recorded} if on else None})
    return list(found.values())


def _states(repos):
    """{repo pk: status, due date and a stamp that changes whenever something happened}."""
    from athina_web.assignments import views as core
    ids = {r.pk: tuple(str(i) for i in core._read_yaml_ids(r.assignment)) for r in repos}
    if not ids:
        return {}
    try:
        conn = core.connect_to_db()
        try:
            cur = conn.cursor()
            pairs = sorted(set(ids.values()))
            where = '(' + ' OR '.join(['(course_id = %s AND assignment_id = %s)'] * len(pairs)) + ')'
            flat = [i for pair in pairs for i in pair]
            urls = sorted({r.repository_url for r in repos})
            cur.execute('SELECT course_id, assignment_id, user_id, repository_url, commit_date, last_graded, '
                        'force_test, webhook_event, tester_active, tester_date, gitlab_issue_iid FROM users WHERE '
                        + where + ' AND repository_url IN (' + ', '.join(['%s'] * len(urls)) + ')', flat + urls)
            rows = {}
            for row in cur.fetchall():
                rows.setdefault((str(row[0]), str(row[1]), row[3]), []).append(row)
            cur.execute("SELECT course_id, assignment_id, variable, variable_value FROM assignmentdata WHERE "
                        "(variable = 'due_date' OR SUBSTR(variable, 1, %s) = %s) AND " + where,
                        [len(HELD), HELD] + flat)
            extra = {(str(c), str(a), name): value for c, a, name, value in cur.fetchall()}
        finally:
            conn.close()
    except Exception as error:
        log.warning('No grading status for VS Code: %s', error)
        return {}
    result = {}
    for repo in repos:
        pair = ids[repo.pk]
        mine = rows.get(pair + (repo.repository_url,), [])
        held = False
        for row in mine:
            note = extra.get(pair + (HELD + str(row[2]),))
            held = held or bool(note and not json.loads(note).get('released'))
        due = core._parse_due_date(extra.get(pair + ('due_date',)))
        status = _status(mine, held, core._sentinel_to_none)
        result[repo.pk] = {
            'status': status, 'due': due.isoformat() if due else None,
            'stamp': '%s %s' % (status, max([str(row[5]) for row in mine], default=''))}
    return result


def _status(rows, held, clean):
    """'testing', 'queued', 'held' (needs a recording), 'graded', 'waiting' or 'none'."""
    # The daemon writes local time and runs in UTC. A lock older than an hour is left over.
    recent = timezone.now().replace(tzinfo=None) - timedelta(hours=1)
    if any(row[8] and clean(row[9]) and row[9] > recent for row in rows):
        return 'testing'
    if any(row[6] or row[7] for row in rows):
        return 'queued'
    if held:
        return 'held'
    if any(clean(row[4]) and clean(row[5]) for row in rows):
        return 'graded'
    return 'none'


# --- feedback --------------------------------------------------------------

def feedback(key, repo):
    name = 'vscode-feedback:%s:%s' % (key.gitlab_user_id, repo.pk)
    found = cache.get(name)
    if found is None:
        try:
            found = _read_issues(key, repo)
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            log.warning('Could not read feedback of repository %s: %s', repo.pk, type(error).__name__)
            found = {'error': 'Athina could not read the feedback from GitLab. It will try again.'}
        cache.set(name, found, FAILED if 'error' in found else FRESH)
    return found


def _read_issues(key, repo):
    from athina_web.assignments.override_views import _gitlab_project_path
    from athina_web.assignments.views import _get_gitlab_config
    host, project = _gitlab_project_path(repo.repository_url)
    server, secret = _get_gitlab_config(repo.assignment.course)
    server = re.sub(r'^https?://', '', server or '').strip('/ ')
    # The instructor's key goes to the instructor's own GitLab server or nowhere.
    if not project or not secret or host.lower() != server.lower() or host.lower() != key.gitlab_host.lower():
        return {'issues': []}

    def get(path, **params):
        reply = requests.get('https://%s/api/v4/projects/%s%s' % (host, project, path), params=params,
                             headers={'PRIVATE-TOKEN': secret}, timeout=6, allow_redirects=False)
        if reply.status_code == 404 and path.startswith('/members'):
            return {}
        if reply.status_code != 200:
            raise ValueError('HTTP %s' % reply.status_code)
        return reply.json()

    issues = get('/issues', order_by='updated_at', sort='desc', per_page=ISSUES)
    # We look with the instructor's eyes. GitLab shows confidential issues only from
    # Reporter upwards, so ask what this student may see.
    if any(issue.get('confidential') for issue in issues) and \
            (get('/members/all/%d' % key.gitlab_user_id).get('access_level') or 0) < REPORTER:
        issues = [issue for issue in issues if not issue.get('confidential')]
    # Athina posts from the instructor's account. An instructor who tries this out as a
    # student still wants to hear about those comments.
    staff = UserProfile.objects.filter(user_id=repo.assignment.course.owner,
                                       gitlab_username__iexact=key.gitlab_username).exists()
    me, result, threads = None if staff else key.gitlab_user_id, [], 0
    for issue in issues:
        comments = []
        if issue.get('user_notes_count') and threads < THREADS:
            threads += 1
            comments = [_comment(note, me) for note in get(
                '/issues/%d/notes' % issue['iid'], sort='desc', order_by='created_at', per_page=COMMENTS)
                if not note.get('system') and not note.get('internal') and not note.get('confidential')]
        body = (issue.get('description') or '')[:TEXT]
        grade = _GRADE.search(body)
        result.append({
            'iid': issue['iid'], 'title': issue['title'], 'body': body, 'url': issue['web_url'],
            'open': issue['state'] == 'opened', 'created': issue['created_at'], 'updated': issue['updated_at'],
            'running': body.startswith('## \u23f3'), 'grade': grade.group(1) if grade else None,
            'comments': comments[::-1]})
    return {'issues': result}


def _comment(note, me):
    author = note.get('author') or {}
    return {'id': note['id'], 'author': author.get('name') or author.get('username') or '',
            'mine': me is not None and author.get('id') == me, 'at': note['created_at'],
            'body': (note.get('body') or '')[:TEXT]}
