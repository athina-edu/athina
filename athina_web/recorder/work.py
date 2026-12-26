"""A student's own repositories, grading status and feedback, for the VS Code side bar.

All of it comes from the grading database, so reading feedback needs neither GitLab nor
Canvas. Students see what the engine reported. Scores an instructor corrects appear once
they are posted (see POSTED in assignments/override_views.py), not while being edited.
"""
import functools
import json
import logging
import os
import zipfile
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from athina_web.assignments.models import AssignmentRepo
from athina_web.assignments.override_views import POSTED, _total_points

from .gate import HELD
from .models import Exemption, RecorderSettings, Session

EXTENSION_FILE = 'athinaweb/athina-recorder.vsix'
log = logging.getLogger('athina_web.recorder')
CHECKS, DETAIL, TEXT = 300, 2000, 60000
_COLUMNS = ('course_id, assignment_id, user_id, repository_url, commit_date, last_graded, '
            'force_test, webhook_event, tester_active, tester_date')


def extension_path():
    return os.path.join(settings.BASE_DIR, 'athina_web', 'static', EXTENSION_FILE)


@functools.lru_cache
def extension_version():
    """The version students would download now, so VS Code can point out an update."""
    try:
        with zipfile.ZipFile(extension_path()) as package:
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
            'results': shares_results(assignment),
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
            cur.execute('SELECT ' + _COLUMNS + ' FROM users WHERE ' + where + ' AND repository_url IN (' + ', '.join(['%s'] * len(urls)) + ')', flat + urls)
            rows = {}
            for row in cur.fetchall():
                rows.setdefault((str(row[0]), str(row[1]), row[3]), []).append(row)
            cur.execute("SELECT course_id, assignment_id, variable, variable_value FROM assignmentdata WHERE "
                        "(variable = 'due_date' OR SUBSTR(variable, 1, %s) = %s OR SUBSTR(variable, 1, %s) = %s) "
                        "AND " + where, [len(HELD), HELD, len(POSTED), POSTED] + flat)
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
            'stamp': ' '.join([status, max([str(row[5]) for row in mine], default='')] + [
                str(json.loads(extra[name])['at']) for name in
                (pair + (POSTED + str(row[2]),) for row in mine) if name in extra])}
    return result


def shares_results(assignment):
    """May students see results? The rule the engine follows when it posts them. Without a
    readable athina.yaml we cannot know, so the answer is no."""
    from athina_web.assignments import views as core
    config = core._read_assignment_yaml(assignment)
    return bool(config) and (core._resolve_output_method(assignment) == 'gitlab_issues'
                             or bool(config.get('grade_publish', True)))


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

def feedback(repo):
    """{'result': the latest tested version, or None}, or {'running': True} while testing."""
    if not shares_results(repo.assignment):
        return {'result': None}
    try:
        return _read_result(repo)
    except Exception as error:
        log.warning('Could not read the results of repository %s: %s', repo.pk, error)
        return {'error': 'Athina could not read your results just now. It will try again.'}


def _read_result(repo):
    from athina_web.assignments import views as core
    pair = tuple(str(i) for i in core._read_yaml_ids(repo.assignment))
    conn = core.connect_to_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT ' + _COLUMNS + ', secondary_id, last_grade, last_report, llm_guidance FROM users '
                    'WHERE course_id = %s AND assignment_id = %s AND repository_url = %s',
                    pair + (repo.repository_url,))
        rows = cur.fetchall()
        # The engine stores a result in several steps, so half of a new one may be there.
        if _status(rows, False, core._sentinel_to_none) == 'testing':
            return {'running': True}
        rows = [row for row in rows if core._sentinel_to_none(row[5]) and row[11] is not None]
        # Everyone in a group gets the same tests, but the AI feedback is personal.
        email = repo.student.email.lower()
        row = next((r for r in rows if (r[10] or '').lower() == email), rows[0] if rows else None)
        if row is None:
            return {'result': None}
        graded, grade, report, guidance = row[5], row[11], row[12], row[13]
        cur.execute('SELECT `key`, script, name, score, passed, detail FROM testresults WHERE course_id = %s '
                    'AND assignment_id = %s AND user_id = %s ORDER BY script, `key`', pair + (row[2],))
        checks = cur.fetchall()
        cur.execute('SELECT variable_value FROM assignmentdata WHERE course_id = %s AND assignment_id = %s '
                    'AND variable = %s', pair + (POSTED + str(row[2]),))
        posted = json.loads((cur.fetchone() or ['null'])[0])
    finally:
        conn.close()
    # A later run replaces whatever was posted about an earlier one.
    if not posted or posted['graded'] != str(graded):
        posted = None
    changes = posted['scores'] if posted else {}
    tests = []
    for key, script, name, score, passed, detail in checks[:CHECKS]:
        now, note = changes.get(key, (score, ''))
        tests.append({
            'name': name or key, 'script': script, 'score': round(now, 1), 'reported': round(score, 1),
            'passed': bool(passed) if passed is not None and now == score else now >= 100,
            'detail': (detail or '')[:DETAIL], 'note': note})
    if isinstance(report, bytes):
        report = report.decode('utf-8', 'replace')
    return {'result': {
        'grade': '%s / %s' % (posted['grade'] if posted else grade, _total_points(repo.assignment)),
        'at': posted['at'] if posted else graded.isoformat() + '+00:00', 'corrected': bool(posted),
        'tests': tests, 'guidance': (guidance or '')[:TEXT], 'output': (report or '')[:TEXT]}}
