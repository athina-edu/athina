"""Tells the grading daemon who may be graded on assignments that require the recorder.

The daemon cannot see this app's database, so what it needs is published into its own
``assignmentdata`` table; athina/recorder_gate.py reads it and describes the format.
``sync`` recomputes everything each time and only writes what changed. It runs after
anything that matters and again on the daemon's regular poll, so nothing stays stale.
"""
import json
import logging
from datetime import timezone as dt_timezone

from athina_web.assignments.models import Student

from .models import Exemption, RecorderSettings, Session

log = logging.getLogger('athina_web.recorder')
REQUIRED, HELD = 'recorder_required', 'recorder_held_'


def requires_recorder(assignment):
    config = getattr(assignment, 'recorder', None) if assignment is not None else None
    return bool(config and config.in_force and config.origin)


def _rule(config):
    """The JSON to publish, or None when grades are not tied to a recording."""
    if not requires_recorder(config.assignment) or not config.accepting:
        return None
    done = set(Session.objects.filter(assignment=config.assignment, edited=True)
               .values_list('student_id', flat=True))
    done |= set(Exemption.objects.filter(assignment=config.assignment)
                .values_list('student_id', flat=True))
    return json.dumps({
        'setup': config.setup_url,
        'until': config.uploads_end.astimezone(dt_timezone.utc).replace(tzinfo=None).isoformat(),
        'students': {s.email.lower(): {'gitlab': s.gitlab_username, 'ok': s.pk in done}
                     for s in Student.objects.filter(course=config.assignment.course)}},
        sort_keys=True)


def _held(cursor, course_id, assignment_id):
    """{grading user id: what the daemon noted} for everyone waiting for a recording."""
    cursor.execute("SELECT variable, variable_value FROM assignmentdata "
                   "WHERE course_id=%s AND assignment_id=%s AND SUBSTR(variable, 1, %s) = %s",
                   (course_id, assignment_id, len(HELD), HELD))
    return {int(name[len(HELD):]): json.loads(value) for name, value in cursor.fetchall()}


def held_user_ids(cursor, course_id, assignment_id):
    """Who to show as waiting for a recording. Never breaks the page that asks."""
    try:
        return {uid for uid, note in _held(cursor, course_id, assignment_id).items()
                if not note.get('released')}
    except Exception:
        log.exception('Could not read who is waiting for a recording')
        return set()


def sync(config):
    """Publish the rule for one assignment and wake the daemon for whoever it frees.
    Returns False when the grading database could not be reached."""
    from athina_web.assignments import views as core
    try:
        course_id, assignment_id = core._read_yaml_ids(config.assignment)
        ids = (course_id, assignment_id)
        rule = _rule(config)
        conn = core.connect_to_db()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT variable_value FROM assignmentdata "
                           "WHERE variable=%s AND course_id=%s AND assignment_id=%s", (REQUIRED,) + ids)
            row = cursor.fetchone()
            if rule is None and row:
                cursor.execute("DELETE FROM assignmentdata "
                               "WHERE variable=%s AND course_id=%s AND assignment_id=%s", (REQUIRED,) + ids)
            elif rule is not None and (not row or row[0] != rule):
                cursor.execute("INSERT INTO assignmentdata (course_id, assignment_id, variable, variable_value) "
                               "VALUES (%s, %s, %s, %s) "
                               "ON DUPLICATE KEY UPDATE variable_value = VALUES(variable_value)",
                               ids + (REQUIRED, rule))
            freed = _free(cursor, ids, rule)
            conn.commit()
        finally:
            conn.close()
        for user_id in freed:
            core._trigger_daemon(course_id, assignment_id, [user_id], config.assignment)
        return True
    except Exception:
        log.exception('Could not publish the recorder requirement of assignment %s', config.assignment_id)
        return False


def _free(cursor, ids, rule):
    """Mark held students who may be graded now. One user id per repository."""
    waiting = {uid: note for uid, note in _held(cursor, *ids).items() if not note.get('released')}
    if not waiting:
        return []
    students = json.loads(rule)['students'] if rule else None
    cursor.execute("SELECT user_id, secondary_id, repository_url FROM users "
                   "WHERE course_id=%s AND assignment_id=%s", ids)
    rows = cursor.fetchall()
    # As in the daemon: one recording is enough for everyone sharing a repository.
    recorded = {url or uid for uid, email, url in rows
                if students is None or students.get((email or '').lower(), {}).get('ok')}
    freed = {}
    for uid, _email, url in rows:
        note = waiting.get(uid)
        if note is None or (url or uid) not in recorded:
            continue
        note['released'] = True
        cursor.execute("UPDATE assignmentdata SET variable_value=%s "
                       "WHERE variable=%s AND course_id=%s AND assignment_id=%s",
                       (json.dumps(note), HELD + str(uid)) + ids)
        # webhook_event makes the daemon pull. A run an instructor asked for is asked for again.
        cursor.execute("UPDATE users SET webhook_event=1, force_test=%s "
                       "WHERE user_id=%s AND course_id=%s AND assignment_id=%s",
                       (1 if note.get('forced') else 0, uid) + ids)
        freed.setdefault(url or uid, uid)
    return list(freed.values())


def sync_all():
    for config in RecorderSettings.objects.select_related('assignment__course').filter(
            assignment__active=True, assignment__course__isnull=False):
        sync(config)
