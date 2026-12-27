"""Archiving a course, copying it for the next term, and deleting student data."""
import os
import shutil
import sqlite3
import tempfile
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from athina_web.accounts.models import UserProfile
from athina_web.assignments import archive, views
from athina_web.assignments.models import (Assignment, AssignmentRepo, Course, GroupMembership,
                                           Student, StudentGroup)
from athina_web.exams.models import Attempt, Exam, Pool, Question
from athina_web.recorder.models import Hold, RecorderSettings, Session

DB_MODE = 'input_method: db\n'


class GradingDb:
    """The grading engine's tables in SQLite, behind the calls the web app makes."""

    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.executescript(
            'CREATE TABLE users (user_id, course_id, assignment_id, secondary_id);'
            'CREATE TABLE testresults (user_id, course_id, assignment_id, key);'
            'CREATE TABLE assignmentdata (course_id, assignment_id, variable, variable_value);')

    def cursor(self):
        cursor = self.db.cursor()
        wrapper = mock.Mock(fetchall=cursor.fetchall, fetchone=cursor.fetchone)
        wrapper.execute = lambda sql, args=(): cursor.execute(
            sql.replace('%s', '?'),
            [int(a) if str(a).isdigit() else a for a in args])
        return wrapper

    def commit(self):
        self.db.commit()

    def rollback(self):
        self.db.rollback()

    def close(self):
        self.db.rollback()

    def all(self, sql):
        return sorted(self.db.execute(sql).fetchall())


@override_settings(SECURE_SSL_REDIRECT=False)
class ArchiveCase(TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        settings = override_settings(BASE_DIR=self.base)
        settings.enable()
        self.addCleanup(settings.disable)
        self.faculty = User.objects.create_user('prof', password='x')
        self.faculty.profile.role = UserProfile.ROLE_FACULTY
        self.faculty.profile.save()
        self.client.force_login(self.faculty)
        self.course = Course.objects.create(name='CSCI 330 Fall 2026', owner=self.faculty.pk,
                                            ends_on=date(2026, 12, 11))
        self.sql1 = self.assignment('SQL 1')
        self.alice = Student.objects.create(course=self.course, email='Alice@uni.edu')
        self.bob = Student.objects.create(course=self.course, email='bob@uni.edu')
        self.grading = GradingDb()
        patch = mock.patch.object(views, 'connect_to_db', lambda: self.grading)
        patch.start()
        self.addCleanup(patch.stop)

    def assignment(self, name, course=None, yaml=DB_MODE):
        found = Assignment.objects.create(
            name=name, course=course or self.course, owner=self.faculty.pk,
            absolute_path='athina_files/%d/%s' % (self.faculty.pk, name),
            git_source='https://gitlab.example.edu/tests.git')
        self.write(found, 'athina.yaml', yaml)
        self.write(found, 'tests/test.sh', 'echo 100')
        return found

    def path(self, assignment, name=''):
        return os.path.join(self.base, assignment.absolute_path, name)

    def write(self, assignment, name, text='x'):
        path = self.path(assignment, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as handle:
            handle.write(text)

    def grade(self, assignment, student, uid):
        """What the engine leaves behind after testing one student."""
        ids = tuple(int(i) for i in archive._ids(assignment))
        self.grading.db.execute('INSERT INTO users VALUES (?,?,?,?)',
                                (uid,) + ids + (student.email.lower(),))
        self.grading.db.execute('INSERT INTO testresults VALUES (?,?,?,?)', (uid,) + ids + ('q1',))
        for name in ('result_posted_%d' % uid, 'recorder_held_%d' % uid):
            self.grading.db.execute('INSERT INTO assignmentdata VALUES (?,?,?,?)', ids + (name, '{}'))
        self.grading.db.commit()
        self.write(assignment, 'repodata%d/u%d/q1.sql' % (ids[1], uid))

    def close_term(self, months=6, final=date(2026, 12, 15)):
        self.course.final_grades_on, self.course.retention_months = final, months
        archive.archive(self.course)

    def url(self, name, course=None):
        return reverse('assignments:' + name, args=[(course or self.course).pk])


class ArchivingTests(ArchiveCase):
    def test_archive_and_reopen(self):
        final = timezone.localdate() + timedelta(days=3)
        reply = self.client.post(self.url('course_archive'),
                                 {'final_grades_on': final, 'retention_months': 6}, follow=True)
        self.assertContains(reply, 'Its student data will be deleted on')
        self.course.refresh_from_db()
        self.sql1.refresh_from_db()
        self.assertTrue(self.course.archived_at)
        self.assertFalse(self.sql1.active)
        self.assertEqual(self.course.students.count(), 2)
        self.assertContains(self.client.get(reverse('assignments:assignments')), 'Archived courses')
        for page in ('course_archive', 'course_copy', 'course_reopen', 'course_edit', 'student_list'):
            self.assertEqual(self.client.get(self.url(page)).status_code, 200, page)
        self.client.post(self.url('course_reopen'))
        self.course.refresh_from_db()
        self.assertIsNone(self.course.archived_at)

    def test_a_date_in_the_past_needs_a_tick(self):
        data = {'final_grades_on': '2024-12-15', 'retention_months': 6}
        self.assertContains(self.client.post(self.url('course_archive'), data), 'June 15, 2025')
        self.course.refresh_from_db()
        self.assertIsNone(self.course.archived_at)
        self.client.post(self.url('course_archive'), {**data, 'delete_soon': 'on'})
        self.course.refresh_from_db()
        self.assertTrue(self.course.archived_at)

    def test_not_while_an_exam_is_open(self):
        now = timezone.now()
        Exam.objects.create(course=self.course, name='Final', published=True,
                            opens_at=now - timedelta(hours=1), closes_at=now + timedelta(hours=1),
                            final_grades_on=now.date())
        reply = self.client.post(self.url('course_archive'),
                                 {'final_grades_on': now.date(), 'retention_months': 6})
        self.assertContains(reply, 'Students can still work on “Final”')
        self.course.refresh_from_db()
        self.assertIsNone(self.course.archived_at)

    def test_archived_course_is_read_only(self):
        self.close_term()
        for name in ('student_add', 'student_bulk_import', 'provision_students'):
            self.assertEqual(self.client.get(self.url(name)).status_code, 404, name)
        self.assertEqual(self.client.get(reverse('exams:create', args=[self.course.pk])).status_code, 404)
        for name, args in (('assignment_edit', [self.sql1.pk]), ('assignment_delete', [self.sql1.pk]),
                           ('assignment_force', [self.sql1.pk, 1]), ('course_delete', [self.course.pk])):
            self.client.post(reverse('assignments:' + name, args=args))
        self.assertTrue(Assignment.objects.filter(pk=self.sql1.pk, active=False).exists())
        self.assertTrue(Course.objects.filter(pk=self.course.pk).exists())

    def test_only_the_instructor(self):
        ta = User.objects.create_user('ta', password='x')
        ta.profile.role = UserProfile.ROLE_TA
        ta.profile.save()
        ta.profile.managed_by.add(self.faculty)
        other = User.objects.create_user('other', password='x')
        other.profile.role = UserProfile.ROLE_FACULTY
        other.profile.save()
        self.close_term()
        for user in (ta, other):
            self.client.force_login(user)
            for name in ('course_archive', 'course_reopen', 'course_copy'):
                self.assertEqual(self.client.post(self.url(name)).status_code, 404, name)

    def test_a_late_push_starts_no_tests(self):
        self.close_term()
        connection = mock.MagicMock()
        connection.cursor.return_value.fetchall.return_value = [(1, self.course.pk, self.sql1.pk)]
        with mock.patch.object(views, 'connect_to_db', return_value=connection), \
                mock.patch.object(views, '_trigger_daemon') as wake:
            self.client.post('/assignments/webhook/', '{"project": {"git_http_url": "u"}}',
                             content_type='application/json', headers={'X-Gitlab-Event': 'Push Hook'})
        connection.cursor.return_value.fetchall.assert_called()
        wake.assert_not_called()


class NextTermTests(ArchiveCase):
    def setUp(self):
        super().setUp()
        self.grade(self.sql1, self.alice, 7)
        for name in ('athina.yaml.log', 'athina.yaml.log.1', 'copydetect_report.html', '.env'):
            self.write(self.sql1, name, 'secret')
        self.exam = Exam.objects.create(
            course=self.course, name='Final', published=True, results_released=True,
            opens_at=timezone.make_aware(timezone.datetime(2026, 12, 8, 10)),
            closes_at=timezone.make_aware(timezone.datetime(2026, 12, 8, 12)),
            final_grades_on=date(2026, 12, 15))
        pool = Pool.objects.create(exam=self.exam, name='Joins')
        Question.objects.create(exam=self.exam, pool=pool, text='Q', options=[])
        self.recorder = RecorderSettings.objects.create(
            assignment=self.sql1, enabled=True, required=True, final_grades_on=date(2026, 12, 15))
        self.close_term()

    def copy(self, name='CSCI 330 Winter 2027'):
        return self.client.post(self.url('course_copy'), {
            'name': name, 'ends_on': timezone.localdate() + timedelta(days=80)})

    def test_copy(self):
        self.assertEqual(self.copy().status_code, 302)
        new = Course.objects.get(name='CSCI 330 Winter 2027')
        copy, old = new.assignments.get(), self.course.assignments.get()
        self.assertEqual((copy.name, old.name), ('SQL 1', 'SQL 1 2026-12'))
        self.assertEqual((copy.active, old.active), (True, False))
        self.assertEqual(old.pk, self.sql1.pk)
        self.assertEqual(new.students.count(), 0)
        self.assertEqual(self.course.students.count(), 2)
        # The old folder moved with the results; the copy has only the instructor's files.
        self.assertTrue(os.path.exists(self.path(old, 'repodata%d/u7/q1.sql' % old.pk)))
        self.assertEqual(sorted(n for n in os.listdir(self.path(copy)) if n != '.env'),
                         ['athina.yaml', 'tests'])
        if os.path.exists(self.path(copy, '.env')):
            with open(self.path(copy, '.env')) as handle:
                self.assertNotIn('secret', handle.read())
        config = copy.recorder
        self.assertTrue(config.enabled and config.required)
        self.assertNotEqual(config.public_id, self.recorder.public_id)
        self.assertEqual(config.final_grades_on, new.ends_on)

        exam = new.exams.get()
        self.assertFalse(exam.published or exam.results_released)
        self.assertNotEqual(exam.public_id, self.exam.public_id)
        question = exam.questions.get()
        self.assertEqual(question.pool.exam, exam)
        self.assertEqual(self.exam.questions.count(), 1)
        self.assertEqual(new.ends_on - timezone.localdate(exam.opens_at), timedelta(days=3))
        self.assertEqual(timezone.localtime(exam.opens_at).hour, 10)
        self.assertEqual(self.client.get(self.url('course_detail', new)).status_code, 200)

    def test_copying_twice(self):
        self.copy()
        self.copy('CSCI 330 Spring 2027')
        self.assertEqual(Course.objects.get(name='CSCI 330 Spring 2027').assignments.get().name, 'SQL 1 2')
        self.assertEqual(self.course.assignments.get().name, 'SQL 1 2026-12')

    def test_a_name_with_the_same_gitlab_group_is_refused(self):
        self.assertContains(self.copy('csci-330 fall.2026'), 'already uses this name')
        self.assertEqual(Course.objects.count(), 1)

    def test_a_failure_changes_nothing(self):
        with mock.patch('athina_web.exams.services.copy_exam', side_effect=OSError):
            self.assertContains(self.copy(), 'nothing was changed')
        self.sql1.refresh_from_db()
        self.assertEqual(self.sql1.name, 'SQL 1')
        self.assertEqual(Course.objects.count(), 1)
        self.assertEqual(os.listdir(os.path.join(self.base, 'athina_files', str(self.faculty.pk))), ['SQL 1'])
        self.assertTrue(os.path.exists(self.path(self.sql1, 'repodata%d/u7/q1.sql' % self.sql1.pk)))

    def test_a_canvas_copy_waits_for_new_ids(self):
        self.write(self.sql1, 'athina.yaml', 'input_method: canvas\ncourse_id: 1853271\nassignment_id: 99\n')
        self.copy()
        copy = Course.objects.get(name='CSCI 330 Winter 2027').assignments.get()
        self.assertFalse(copy.active)
        # Same ids as the new course: whose results they are cannot be told.
        self.grade(copy, self.bob, 50)
        with self.assertLogs('athina_web', 'ERROR'):
            archive.purge(date(2027, 7, 1))
        self.assertIn((50,), self.grading.all('SELECT user_id FROM users'))
        self.assertEqual(self.course.students.count(), 2)


class DeletionTests(ArchiveCase):
    due = date(2027, 6, 15)

    def setUp(self):
        super().setUp()
        self.grade(self.sql1, self.alice, 7)
        self.grade(self.sql1, self.bob, 8)
        self.write(self.sql1, 'athina.yaml.log')
        self.write(self.sql1, 'copydetect_report.html')
        ids = (self.course.pk, self.sql1.pk)
        self.grading.db.execute('INSERT INTO assignmentdata VALUES (?,?,?,?)', ids + ('due_date', 'd'))
        self.grading.db.execute('INSERT INTO assignmentdata VALUES (?,?,?,?)', ids + ('recorder_required', '{}'))
        self.grading.db.execute('INSERT INTO users VALUES (?,?,?,?)', (9, ids[0], 9999, 'gone@uni.edu'))
        AssignmentRepo.objects.create(assignment=self.sql1, student=self.alice, repository_url='u')
        group = StudentGroup.objects.create(assignment=self.sql1, name='Team', repo_index=1)
        GroupMembership.objects.create(group=group, student=self.alice)
        # Another course that must not notice any of this.
        self.other = Course.objects.create(name='Other', owner=self.faculty.pk)
        self.other_work = self.assignment('Java', course=self.other)
        self.carol = Student.objects.create(course=self.other, email='alice@uni.edu')
        self.grade(self.other_work, self.carol, 7)
        self.close_term()

    def test_not_before_the_date(self):
        archive.purge(self.due - timedelta(days=1))
        self.assertEqual(self.course.students.count(), 2)
        self.assertEqual(len(self.grading.all('SELECT user_id FROM users')), 4)

    def test_not_for_a_course_in_use(self):
        archive.reopen(self.course)
        archive.purge(self.due)
        self.assertEqual(self.course.students.count(), 2)

    def test_everything_goes_on_the_date(self):
        archive.purge(self.due)
        self.course.refresh_from_db()
        self.assertEqual(self.course.student_data_deleted_on, self.due)
        self.assertEqual(self.course.students.count(), 0)
        self.assertFalse(self.sql1.repos.exists() or self.sql1.groups.exists())
        other = (7, self.other.pk, self.other_work.pk)
        for table in ('users', 'testresults'):
            self.assertEqual(self.grading.all('SELECT user_id, course_id, assignment_id FROM ' + table), [other])
        self.assertEqual(self.grading.all('SELECT variable FROM assignmentdata WHERE course_id = %d'
                                          % self.course.pk), [('due_date',)])
        self.assertEqual(sorted(os.listdir(self.path(self.sql1))), ['athina.yaml', 'tests'])
        self.assertTrue(os.path.exists(self.path(self.other_work, 'repodata%d/u7' % self.other_work.pk)))
        self.assertTrue(Student.objects.filter(pk=self.carol.pk).exists())
        self.assertContains(self.client.get(self.url('course_detail')), 'student data was deleted on')

    def test_students_on_hold_are_kept(self):
        hold = Hold.objects.create(assignment=self.sql1, student=self.alice, reason='Appeal')
        archive.purge(self.due)
        self.course.refresh_from_db()
        self.assertIsNone(self.course.student_data_deleted_on)
        self.assertEqual(list(self.course.students.all()), [self.alice])
        self.assertEqual(self.grading.all('SELECT user_id FROM users WHERE course_id = %d AND assignment_id = %d'
                                          % (self.course.pk, self.sql1.pk)), [(7,)])
        self.assertEqual(os.listdir(self.path(self.sql1, 'repodata%d' % self.sql1.pk)), ['u7'])
        hold.delete()
        archive.purge(self.due + timedelta(days=30))
        self.assertEqual(self.course.students.count(), 0)

    def test_later_recording_and_exam_dates_are_respected(self):
        far = timezone.localdate() + timedelta(days=400)
        RecorderSettings.objects.create(assignment=self.sql1, final_grades_on=far)
        Session.objects.create(uuid='12345678123456781234567812345678', assignment=self.sql1,
                               student=self.alice, last_hash='')
        exam = Exam.objects.create(course=self.course, name='Final', opens_at=timezone.now(),
                                   closes_at=timezone.now(), final_grades_on=far)
        Attempt.objects.create(exam=exam, student=self.bob)
        archive.purge(self.due)
        self.assertEqual(self.course.students.count(), 2)

    def test_an_unreachable_grading_database_is_tried_again(self):
        with mock.patch.object(views, 'connect_to_db', side_effect=ConnectionRefusedError), \
                self.assertLogs('athina_web', 'ERROR'):
            archive.purge(self.due)
        self.assertEqual(self.course.students.count(), 2)
        archive.purge(self.due + timedelta(days=1))
        self.assertEqual(self.course.students.count(), 0)

    def test_the_daily_run_includes_it(self):
        from athina_web.recorder.services import purge_if_due
        with mock.patch.object(archive, 'purge') as run:
            purge_if_due()
            run.assert_called_once()
