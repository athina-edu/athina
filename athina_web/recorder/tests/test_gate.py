"""Requiring a recording for a grade: what the daemon is told, and when."""
import json
import re
import sqlite3
from datetime import timedelta
from unittest import mock

from django.utils import timezone

from athina_web.assignments import views as core
from athina_web.assignments.models import Assignment, AssignmentRepo
from athina_web.recorder import gate
from athina_web.recorder.models import Exemption, GitLabApp, RecorderSettings

from .base import RecorderCase, Script

REPO = 'https://gitlab.example.edu/g/alice.git'


class GradingDb:
    """The two grading tables this needs, in SQLite."""

    def __init__(self, **options):
        self.db = sqlite3.connect(':memory:', **options)
        self.db.executescript(
            'create table assignmentdata(course_id int, assignment_id int, variable text, variable_value text,'
            ' primary key(variable, course_id, assignment_id));'
            'create table users(user_id int, course_id int, assignment_id int, secondary_id text,'
            ' repository_url text, webhook_event int default 0, force_test int default 0);')

    def cursor(self):
        cursor = self.db.cursor()
        run = cursor.execute
        outer = mock.Mock(fetchone=cursor.fetchone, fetchall=cursor.fetchall)

        def execute(sql, args=()):
            run(re.sub(r'ON DUPLICATE.*', '', sql).replace('INSERT', 'INSERT OR REPLACE').replace('%s', '?'), args)
            outer.description = cursor.description
        outer.execute = execute
        return outer

    def commit(self):
        self.db.commit()

    def close(self):
        pass


class GateTests(RecorderCase):
    def setUp(self):
        self.db = GradingDb()
        self.ids = (self.course.pk, self.assignment.pk)
        for name, value in (('connect_to_db', lambda: self.db), ('_read_yaml_ids', lambda a: self.ids)):
            patch = mock.patch.object(core, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(core, '_trigger_daemon')
        self.wake = patch.start()
        self.addCleanup(patch.stop)
        self.config.required = True
        self.config.save()
        self.user(1, 'Alice@example.edu', REPO)
        self.client.force_login(self.faculty)

    def user(self, uid, email, url):
        self.db.db.execute('insert into users(user_id, course_id, assignment_id, secondary_id, repository_url)'
                           ' values(?,?,?,?,?)', (uid,) + self.ids + (email, url))

    def value(self, name=gate.REQUIRED):
        row = self.db.db.execute('select variable_value from assignmentdata where variable=?', (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def hold(self, uid=1, forced=False):
        self.db.db.execute('insert or replace into assignmentdata values(?,?,?,?)', self.ids + (
            gate.HELD + str(uid), json.dumps({'commit': 'c', 'issue': 3, 'forced': forced})))

    def flags(self, uid=1):
        return self.db.db.execute('select webhook_event, force_test from users where user_id=?', (uid,)).fetchone()

    def test_first_edit_releases_the_grade(self):
        gate.sync(self.config)
        self.assertFalse(self.value()['students']['alice@example.edu']['ok'])
        self.hold()
        key = self.key()
        self.upload(Script().start(), key=key)  # VS Code opened, nothing written
        gate.sync(self.config)
        self.wake.assert_not_called()
        self.upload(Script().start().snap().type('select 1;'), key=key)
        self.assertTrue(self.value()['students']['alice@example.edu']['ok'])
        self.assertFalse(self.value()['students']['bob@example.edu']['ok'])
        self.wake.assert_called_once()
        self.assertEqual(self.wake.call_args[0][:3], self.ids + ([1],))
        self.assertEqual(self.flags(), (1, 0))
        gate.sync(self.config)
        self.wake.assert_called_once()

    def test_exempting_a_student(self):
        self.hold(forced=True)
        url = '/recorder/%d/%d/' % (self.assignment.pk, self.student.pk)
        self.assertContains(self.client.get(url), 'Grade without a recording')
        self.client.post(url + 'exempt/', {'action': 'start'})
        self.assertEqual(self.flags(), (1, 1))
        self.wake.assert_called_once()
        self.assertContains(self.client.get(url), 'Require a recording again')
        self.assertContains(self.client.get('/recorder/%d/' % self.assignment.pk), 'Exempt')
        self.client.post(url + 'exempt/', {'action': 'end'})
        self.assertFalse(Exemption.objects.exists())
        self.assertFalse(self.value()['students']['alice@example.edu']['ok'])
        self.client.force_login(self.ta)
        self.assertEqual(self.client.post(url + 'exempt/').status_code, 404)

    def test_group_is_released_together(self):
        self.user(2, 'bob@example.edu', REPO)
        self.hold(1), self.hold(2)
        Exemption.objects.create(assignment=self.assignment, student=self.bob)
        gate.sync(self.config)
        self.assertEqual((self.flags(1), self.flags(2)), ((1, 0), (1, 0)))
        self.assertEqual(self.wake.call_count, 1)

    def test_dropping_the_rule_releases_everyone(self):
        for change in ({'required': False}, {'enabled': False},
                       {'final_grades_on': timezone.localdate() - timedelta(days=3)}):
            with self.subTest(change):
                RecorderSettings.objects.update(
                    required=True, enabled=True, final_grades_on=timezone.localdate() + timedelta(days=9))
                self.config.refresh_from_db()
                gate.sync(self.config)
                self.hold()
                self.wake.reset_mock()
                RecorderSettings.objects.update(**change)
                gate.sync_all()
                self.assertIsNone(self.value())
                self.wake.assert_called_once()

    def test_grading_database_down(self):
        with mock.patch.object(core, 'connect_to_db', side_effect=OSError):
            self.assertFalse(gate.sync(self.config))
            self.upload(Script().start().snap().type('x'))
            self.assertEqual(self.client.get('/assignments/api/').status_code, 200)

    def test_settings(self):
        other = Assignment.objects.create(name='SQL 2', course=self.course, owner=self.faculty.pk)
        AssignmentRepo.objects.create(assignment=other, student=self.student, repository_url=REPO)
        url = '/recorder/%d/settings/' % other.pk
        data = {'required': 'on', 'ai_policy': 'no_ai', 'final_grades_on': '2099-03-23',
                'retention_months': 6, 'client_id': 'cid', 'client_secret': ''}
        self.assertContains(self.client.post(url, data), 'Tick the box above too')
        data['enabled'] = 'on'
        self.assertContains(self.client.post(url, data, follow=True), 'have not been told')
        self.assertTrue(self.value())
        self.assertNotContains(self.client.post(url, data, follow=True), 'have not been told')
        GitLabApp.objects.all().delete()
        self.assertContains(self.client.post(url, {**data, 'client_id': ''}), 'nobody could record')

    def test_students_are_told(self):
        notice = 'This assignment requires it'
        self.assertContains(self.client.get('/recorder/setup/%s/' % self.config.public_id), notice)
        self.assertIn('It is required', core._build_readme(self.assignment))
        self.faculty.profile.notify_students = True
        self.faculty.profile.notification_api_key = 'key'
        self.faculty.profile.save()

        GitLabApp.objects.update(origin='https://athina.example.edu')

        def email():
            assignment = Assignment.objects.get(pk=self.assignment.pk)
            with mock.patch('athina_web.accounts.resend_email.send_email_safe', return_value='id') as send:
                self.assertIs(core._notify_student_repo(self.course, self.student, assignment=assignment,
                                                        repo_url=REPO, force=True), True)
            return send.call_args[1]

        sent = email()
        for part in ('text', 'html'):
            self.assertIn('you will not receive a grade', sent[part])
            self.assertIn(self.config.setup_url, sent[part])
            self.assertIn('https://athina.example.edu/recorder/connect/', sent[part])
        RecorderSettings.objects.update(required=False)
        self.assertNotIn('coding recorder', email()['text'])
        self.assertNotContains(self.client.get('/recorder/setup/%s/' % self.config.public_id), notice)
