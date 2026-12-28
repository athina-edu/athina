"""End of term: archive a course, copy it for the next one, delete student data.

An archived course keeps its students, assignments and results where they are, so
every id the grading engine and GitLab know stays valid. The next term gets a new
course with copies of the assignments, quizzes and exams, which can be changed
without touching the old results. Once the retention period is over, the daily
purge deletes the old students and everything Athina stores about them.
"""
import fnmatch
import logging
import os
import re
import shutil
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Assignment, Course, Student, StudentGroup

log = logging.getLogger('athina_web')

# What grading leaves in an assignment's folder, next to the instructor's files.
STUDENT_FILES = ('repodata*', '*.log', '*.log.[0-9]*', 'copydetect_report.html')
# Settings in the engine's assignmentdata table that say nothing about students.
NOT_PERSONAL = ('due_date', 'repo_built', 'repo_commit')


def _folder(path):
    return os.path.join(settings.BASE_DIR, path)


def group_slug(name):
    """The part of a course's GitLab group address that comes from its name."""
    return re.sub(r'-+', '-', re.sub(r'[^a-zA-Z0-9_-]', '-', name.lower()).strip('-'))


# --- archiving -------------------------------------------------------------

def open_exams(course):
    """Quizzes and exams that students can still take or are taking."""
    return [exam for exam in course.exams.all()
            if exam.is_open or any(a.student_id and a.running and timezone.now() < a.deadline
                                   for a in exam.attempts.select_related('student'))]


def archive(course):
    with transaction.atomic():
        course.archived_at = course.archived_at or timezone.now()
        course.save()
        # The daemon only grades active assignments.
        course.assignments.update(active=False)


def reopen(course):
    course.archived_at = None
    course.save()


# --- the next term ---------------------------------------------------------

def _free_name(wanted, owner):
    """`wanted`, or with a number: names are unique and also name a folder."""
    name, number = wanted[:190], 1
    while (Assignment.objects.filter(name=name).exists()
           or os.path.exists(_folder(_path(owner, name)))):
        number += 1
        name = '%s %d' % (wanted[:190], number)
    return name


def _path(owner, name):
    return '%s/%s/%s' % (settings.MEDIA_ROOT, owner, name)


def _shift(moment, days):
    """Move a date by whole days, keeping the time on the clock."""
    local = timezone.localtime(moment).replace(tzinfo=None) + timedelta(days=days)
    return timezone.make_aware(local)


def copy_course(course, name, ends_on):
    """A new course with the same work and no students.

    Returns (new course, names of Canvas assignments that still point at the old
    Canvas course). The copies take over the assignment names, because repositories
    are named after them; the old assignments get the old term's month added.
    """
    undo = []
    try:
        with transaction.atomic():
            new = Course.objects.create(name=name, owner=course.owner, ends_on=ends_on)
            canvas = [copy.name for copy, on_canvas in
                      [_copy_assignment(a, new, course.final_grades_on, undo)
                       for a in course.assignments.order_by('pk')] if on_canvas]
            _copy_exams(course, new)
    except Exception:
        for step in reversed(undo):
            step()
        raise
    return new, canvas


def _copy_assignment(old, new_course, term_end, undo):
    from . import views as core
    from athina_web.recorder.models import RecorderSettings
    label = ' ' + term_end.strftime('%Y-%m')
    base = old.name[:-len(label)] if old.name.endswith(label) else old.name
    source = old.absolute_path
    if old.name == base:
        old.name = _free_name(base + label, old.owner)
        target = _path(old.owner, old.name)
        if source and os.path.isdir(_folder(source)):
            shutil.move(_folder(source), _folder(target))
            undo.append(lambda back=_folder(source): shutil.move(_folder(target), back))
            old.absolute_path = source = target
        old.save()

    canvas = core._read_yaml_ids(old) != (old.course_id, old.pk)
    copy = Assignment.objects.get(pk=old.pk)
    copy.pk, copy.course, copy.date_created = None, new_course, timezone.now()
    copy.name = _free_name(base, old.owner)
    copy.absolute_path = _path(old.owner, copy.name)
    # A Canvas assignment names its Canvas course in athina.yaml. Until somebody
    # changes that, grading the copy would grade last term's students.
    copy.active = not canvas
    copy.save()
    if source and os.path.isdir(_folder(source)):
        folder = _folder(copy.absolute_path)
        undo.append(lambda: shutil.rmtree(folder, ignore_errors=True))
        top = _folder(source)

        def skip(where, names):
            if where != top:
                return []
            return [n for n in names if n == '.env'
                    or any(fnmatch.fnmatch(n, pattern) for pattern in STUDENT_FILES)]
        shutil.copytree(top, folder, symlinks=True, ignore=skip)
        os.chmod(folder, 0o700)
        core._write_assignment_env(copy)
    config = RecorderSettings.objects.filter(assignment=old).first()
    if config:
        config.pk, config.assignment = None, copy
        config.public_id = RecorderSettings._meta.get_field('public_id').default()
        config.final_grades_on = new_course.ends_on
        config.save()
    return copy, canvas


def _copy_exams(course, new):
    from athina_web.exams.services import copy_banks, copy_exam
    banks = copy_banks(course, new)
    days = (new.ends_on - (course.ends_on or course.final_grades_on)).days
    for exam in course.exams.order_by('pk'):
        copy_exam(exam, banks, course=new, final_grades_on=new.ends_on,
                  opens_at=_shift(exam.opens_at, days), closes_at=_shift(exam.closes_at, days))


# --- deleting student data -------------------------------------------------

def waiting_students(course):
    """Students whose recordings or exams are on hold, or have a later date."""
    from athina_web.exams.services import deletion_blockers as exam_blockers
    from athina_web.recorder.services import deletion_blockers
    return [s for s in course.students.all()
            if any(deletion_blockers(student=s)) or any(exam_blockers(student=s))]


def purge(today=None):
    """Delete the student data of every archived course that is past its date."""
    today = today or timezone.localdate()
    deleted = 0
    for course in Course.objects.filter(archived_at__isnull=False,
                                        student_data_deleted_on__isnull=True):
        if course.delete_on > today:
            continue
        try:
            deleted += purge_course(course, today)
        except Exception:
            # Nothing is marked as done, so tomorrow's run tries again.
            log.exception('Could not delete the student data of course %s', course.pk)
    return deleted


def purge_course(course, today):
    """Returns how many students were deleted.

    The students go last: they are what says that there is something left to do.
    """
    from . import views as core
    keep = waiting_students(course)
    emails = {s.email.lower() for s in keep}
    assignments = list(course.assignments.all())
    elsewhere = {_ids(a) for a in Assignment.objects.exclude(course=course)}
    for assignment in assignments:
        if _ids(assignment) in elsewhere:
            raise RuntimeError('Assignment %s has the same Canvas ids as one in another course, so '
                               'their results cannot be told apart' % assignment.pk)
    conn = core.connect_to_db()
    try:
        cursor = conn.cursor()
        for assignment in assignments:
            _erase(cursor, assignment, emails)
        if not keep and str(course.pk) not in {pair[0] for pair in elsewhere}:
            # Rows of assignments that were deleted or moved out of the course.
            for table in ('testresults', 'users'):
                cursor.execute('DELETE FROM ' + table + ' WHERE course_id = %s', (course.pk,))
        conn.commit()
    finally:
        conn.close()
    with transaction.atomic():
        gone = Student.objects.filter(course=course).exclude(pk__in=[s.pk for s in keep])
        count = gone.count()
        gone.delete()
        StudentGroup.objects.filter(assignment__course=course, memberships__isnull=True).delete()
        if not keep:
            Course.objects.filter(pk=course.pk).update(student_data_deleted_on=today)
    log.info('Retention purge removed %d students from course %s, %d are waiting',
             count, course.pk, len(keep))
    return count


def _ids(assignment):
    from . import views as core
    return tuple(str(i) for i in core._read_yaml_ids(assignment))


def _erase(cursor, assignment, keep):
    """Delete the results and files of everybody whose email is not in `keep`."""
    from athina_web.assignments.override_views import POSTED
    from athina_web.recorder.gate import HELD
    ids = _ids(assignment)
    where = ' WHERE course_id = %s AND assignment_id = %s'
    cursor.execute('SELECT user_id, secondary_id FROM users' + where, ids)
    rows = cursor.fetchall()
    kept = {int(uid) for uid, email in rows if (email or '').lower() in keep}
    folder = _folder(assignment.absolute_path) if assignment.absolute_path else None
    if not keep:
        if folder and os.path.isdir(folder):
            for name in os.listdir(folder):
                if any(fnmatch.fnmatch(name, pattern) for pattern in STUDENT_FILES):
                    _remove(os.path.join(folder, name))
        for table in ('testresults', 'users'):
            cursor.execute('DELETE FROM ' + table + where, ids)
        cursor.execute('DELETE FROM assignmentdata' + where + ' AND variable NOT IN (%s, %s, %s)',
                       ids + NOT_PERSONAL)
        return
    for uid in {int(row[0]) for row in rows} - kept:
        if folder:
            _remove(os.path.join(folder, 'repodata%s' % ids[1], 'u%d' % uid))
        for table in ('testresults', 'users'):
            cursor.execute('DELETE FROM ' + table + where + ' AND user_id = %s', ids + (uid,))
        cursor.execute('DELETE FROM assignmentdata' + where + ' AND variable IN (%s, %s)',
                       ids + (HELD + str(uid), POSTED + str(uid)))


def _remove(path):
    if os.path.islink(path) or os.path.isfile(path):
        os.remove(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)

