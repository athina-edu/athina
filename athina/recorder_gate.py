"""Holds the grade back when an assignment requires the coding recorder.

The web app knows who has recorded their work. It publishes that into
``assignmentdata`` under ``REQUIRED`` (see athina_web/recorder/gate.py):

    {"setup": link, "until": naive UTC time, "students": {email: {"gitlab": name, "ok": bool}}}

A student who is held gets a ``HELD + user_id`` row. Their ``commit_date`` is left
alone, so the same commit is found again, and graded with its own date, once a
recording has arrived.
"""
import json
import re
import subprocess
import time
from datetime import datetime, timezone

from athina.users import (AssignmentData, Users, load_key_from_assignment_data,
                          update_key_in_assignment_data)

REQUIRED = 'recorder_required'
HELD = 'recorder_held_'
# VS Code uploads every 20 seconds, so a push can get here before the recording does.
UPLOAD_WAIT = 45
UPLOAD_POLL = 5
# The commit Athina itself makes when it creates a repository (athina_web
# assignments/views.py, _seed_repo_readme). Nobody is alerted about that one.
SEED_COMMIT = 'Add README with feedback and privacy instructions'


def _load(course_id, assignment_id, variable):
    try:
        value = json.loads(load_key_from_assignment_data(course_id, assignment_id, variable) or 'null')
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def requirement(configuration):
    """What the web app published, or None when no recording is needed (any more)."""
    rule = _load(configuration.course_id, configuration.assignment_id, REQUIRED)
    if not rule or not isinstance(rule.get('students'), dict):
        return None
    try:
        until = datetime.fromisoformat(rule['until'])
    except (KeyError, TypeError, ValueError):
        return None
    return rule if datetime.now(timezone.utc).replace(tzinfo=None) < until else None


def _entries(rule, members):
    found = [rule['students'].get((m.secondary_id or '').lower()) for m in members]
    return [entry for entry in found if isinstance(entry, dict)]


def _missing(rule, members):
    """True when nobody who shares the repository has recorded anything. Someone who is
    not on the roster cannot connect the recorder, so they are never held."""
    entries = _entries(rule, members)
    return bool(entries) and not any(entry.get('ok') for entry in entries)


def _last_subject(configuration, user_id):
    folder = "%s/repodata%s/u%s" % (configuration.config_dir, configuration.assignment_id, user_id)
    try:
        return subprocess.run(["git", "log", "-1", "--format=%s"], cwd=folder, timeout=30,
                              capture_output=True).stdout.decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def message(rule, mentions=''):
    return (
        "%sYour work has arrived, but **it has not been graded**. This assignment requires the "
        "coding recorder, and Athina has no recording of you working on it.\n\n"
        "To get a grade:\n\n"
        "1. Set up the recorder in VS Code: %s\n"
        "2. Work on the assignment in VS Code while the status bar shows **Athina: recording**.\n\n"
        "The latest version you pushed is graded automatically once your recording arrives. "
        "If you cannot use the recorder, contact your instructor."
        % (mentions, rule.get('setup', '')))


def hold(configuration, logger, e_learning, user_object, members, commit_date):
    """True when this submission must not be graded yet. Alerts the student once per commit."""
    course_id, assignment_id = configuration.course_id, configuration.assignment_id
    key = HELD + str(user_object.user_id)
    rule = requirement(configuration)
    before = _load(course_id, assignment_id, key)
    if rule is None or not _missing(rule, members):
        _release(configuration, e_learning, members)
        return False

    commit = str(commit_date)
    alert = before is None or before.get('commit') != commit
    if alert and _last_subject(configuration, user_object.user_id) == SEED_COMMIT:
        _stand_down(configuration, members)
        return True
    if alert:
        for _ in range(UPLOAD_WAIT // UPLOAD_POLL):
            time.sleep(UPLOAD_POLL)
            rule = requirement(configuration)
            if rule is None or not _missing(rule, members):
                _release(configuration, e_learning, members)
                return False

    logger.logger.info(">> Not graded: no coding recording for %s" % user_object.user_id)
    issue = (before or {}).get('issue', 0)
    if alert:
        names = [e.get('gitlab') or '' for e in _entries(rule, members)]
        mentions = ' '.join('@' + n for n in names if re.fullmatch(r'[A-Za-z0-9_.-]+', n))
        if configuration.output_method == 'gitlab_issues' or configuration.grade_publish:
            issue = e_learning.submit_hold(
                user_object, message(rule, mentions + '\n\n' if mentions else ''), issue)
        if issue is None:
            logger.logger.error("Could not alert %s about the recorder" % user_object.user_id)
            commit = ''  # not told yet: try again on the next pass
    forced = bool(user_object.force_test or (before or {}).get('forced'))
    for member in members:
        update_key_in_assignment_data(course_id, assignment_id, HELD + str(member.user_id), json.dumps(
            {'commit': commit, 'issue': issue or 0, 'forced': forced}))
    _stand_down(configuration, members)
    return True


def _stand_down(configuration, members):
    # Only these columns: a push may have set webhook_event in the meantime.
    Users.update(changed_state=False, new_url=False, force_test=False).where(
        Users.course_id == configuration.course_id, Users.assignment_id == configuration.assignment_id,
        Users.user_id.in_([m.user_id for m in members])).execute()


def _release(configuration, e_learning, members):
    """Forget earlier holds of these students and close the alert."""
    closed = set()
    for member in members:
        key = HELD + str(member.user_id)
        row = _load(configuration.course_id, configuration.assignment_id, key)
        if row is None:
            continue
        issue = row.get('issue')
        if issue and issue not in closed:
            closed.add(issue)
            e_learning.close_hold(member, issue)
        AssignmentData.delete().where(
            AssignmentData.variable == key, AssignmentData.course_id == configuration.course_id,
            AssignmentData.assignment_id == configuration.assignment_id).execute()
