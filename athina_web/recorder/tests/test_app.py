"""The Athina side bar in VS Code: sign-in, the work list, and feedback."""
import hashlib
import io
import json
import re
import sqlite3
import zipfile
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.utils import timezone

from athina_web.assignments import override_views
from athina_web.assignments import views as core
from athina_web.assignments.models import Assignment, AssignmentRepo, Course, Student
from athina_web.recorder.models import AppCode, AppKey, GitLabApp, Identity
from athina_web.recorder.services import digest

from .base import RecorderCase
from .test_gate import GradingDb
from .test_signin import CHALLENGE, VERIFIER, Reply

REPO = 'https://gitlab.example.edu/c/sql-1-alice.git'
KEYS = {'access_token': 'gl-access', 'refresh_token': 'gl-refresh', 'expires_in': 7200}


class AppCase(RecorderCase):
    def setUp(self):
        GitLabApp.objects.update(git_access=True)
        self.repo = AssignmentRepo.objects.create(assignment=self.assignment, student=self.student,
                                                  repository_url=REPO)

    def account(self, **fields):
        return {'id': 7, 'username': 'alice', 'state': 'active', 'email': 'alice@example.edu',
                'confirmed_at': '2026-01-01', **fields}

    def sign_in(self, account=None, **query):
        reply = self.client.post('/recorder/connect/', {'c': CHALLENGE, 'h': 'gitlab.example.edu', **query})
        self.assertEqual(reply.status_code, 302, reply.content)
        self.sent = parse_qs(urlparse(reply['Location']).query)
        with mock.patch('athina_web.recorder.signin.requests') as http:
            http.RequestException = OSError
            http.post.return_value = Reply(KEYS)
            http.get.return_value = Reply(account or self.account())
            self.http = http
            return self.client.get('/recorder/connect/callback/', {'code': 'abc', 'state': self.sent['state'][0]})

    def code(self, reply):
        self.assertEqual(reply.status_code, 200, reply.content)
        return re.search(r'connect\?code=([\w-]+)', reply.content.decode()).group(1)

    def connect(self, account=None):
        reply = self.call('app/token', {'code': self.code(self.sign_in(account)), 'verifier': VERIFIER})
        self.assertEqual(reply.status_code, 200, reply.content)
        return reply.json()


class SignInTests(AppCase):
    def test_page_without_a_challenge_explains_the_extension(self):
        self.assertContains(self.client.get('/recorder/connect/'), 'Athina for VS Code')
        self.assertContains(self.client.get('/recorder/connect/'), 'to send your work')

    def test_download_knows_this_athina(self):
        self.assertContains(self.client.get('/recorder/connect/'), 'href="/recorder/connect/athina.vsix"')
        self.assertContains(self.client.get(self.config.setup_url), 'href="/recorder/connect/athina.vsix"')
        reply = self.client.get('/recorder/connect/athina.vsix')
        with zipfile.ZipFile(io.BytesIO(reply.content)) as package:
            self.assertIsNone(package.testzip())
            self.assertEqual(json.loads(package.read('extension/athina.json')), {'origin': 'http://testserver'})
            self.assertIn('extension/package.json', package.namelist())

    def test_git_keys_reach_vs_code_and_are_not_kept(self):
        code = self.code(self.sign_in())
        self.assertEqual(self.sent['scope'], ['read_user write_repository'])
        self.assertEqual(self.http.post.call_count, 1)  # not revoked
        row = AppCode.objects.get()
        self.assertNotIn(b'gl-access', bytes(row.sealed))
        reply = self.call('app/token', {'code': code, 'verifier': VERIFIER}).json()
        self.assertEqual(reply['git'], {'access': 'gl-access', 'refresh': 'gl-refresh', 'seconds': 7200})
        self.assertFalse(AppCode.objects.exists())
        self.assertNotIn(reply['token'], str(AppKey.objects.values()))
        self.assertIsNone(Identity.objects.get().notice_accepted_at)  # no consent to recording
        self.assertEqual(self.call('app/token', {'code': code, 'verifier': VERIFIER}).status_code, 403)

    def test_wrong_verifier(self):
        code = self.code(self.sign_in())
        self.assertEqual(self.call('app/token', {'code': code, 'verifier': 'w' * 64}).status_code, 403)
        self.assertEqual(self.call('app/token', {'code': code, 'verifier': VERIFIER}).status_code, 403)

    def test_without_the_repository_scope(self):
        GitLabApp.objects.update(git_access=False)
        self.assertNotContains(self.client.get('/recorder/connect/', {'c': CHALLENGE}), 'read and write')
        self.assertIsNone(self.connect()['git'])
        self.assertEqual(self.sent['scope'], ['read_user'])
        self.assertEqual(self.http.post.call_count, 2)  # revoked, as for the recorder

    def test_strangers_and_unknown_servers(self):
        self.assertEqual(self.sign_in(self.account(id=9, username='mallory', email='m@evil.example')).status_code, 403)
        self.assertFalse(AppCode.objects.exists() or Identity.objects.exists())
        reply = self.client.post('/recorder/connect/', {'c': CHALLENGE, 'h': 'evil.example'})
        self.assertEqual(reply.status_code, 200)  # asks again, goes nowhere

    def test_app_and_upload_keys_are_not_interchangeable(self):
        app = self.connect()['token']
        self.assertEqual(self.call('status', {'assignment': str(self.config.public_id)}, app).status_code, 401)
        self.assertEqual(self.call('app/work', {}, self.key()).status_code, 401)


class WorkTests(AppCase):
    def setUp(self):
        super().setUp()
        grading = GradingDb(detect_types=sqlite3.PARSE_DECLTYPES)
        self.db = db = grading.db
        db.executescript('''
            drop table users;
            create table users(user_id int, course_id int, assignment_id int, repository_url text,
              commit_date timestamp, last_graded timestamp, force_test int default 0, webhook_event int default 0,
              tester_active int default 0, tester_date timestamp, gitlab_issue_iid int default 0,
              secondary_id text, user_fullname text, last_grade int, last_report blob, llm_guidance text);
            create table testresults(user_id int, course_id int, assignment_id int, key text, script text, name text,
              weight real default 1, score real, passed int, detail text, override_score real, note text default '',
              overridden_by text, overridden_at timestamp);''')
        self.yaml = {'output_method': 'gitlab_issues', 'total_points': 80}
        for module, name, value in ((core, 'connect_to_db', lambda: grading),
                                    (override_views, 'connect_to_db', lambda: grading),
                                    (core, '_read_assignment_yaml', lambda a: self.yaml),
                                    (override_views, '_read_assignment_yaml', lambda a: self.yaml)):
            patch = mock.patch.object(module, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        db.execute("insert into users(user_id, course_id, assignment_id, repository_url, commit_date, last_graded) "
                   "values(1, ?, ?, ?, '2026-12-01 10:00:00', '2026-12-01 10:01:00')",
                   (self.course.pk, self.assignment.pk, REPO))
        self.token = self.connect()['token']

    def work(self):
        reply = self.call('app/work', {}, self.token)
        self.assertEqual(reply.status_code, 200, reply.content)
        return reply.json()['courses']

    def one(self):
        return self.work()[0]['work'][0]

    def test_only_my_repositories(self):
        other = Assignment.objects.create(name='SQL 2', course=self.course, owner=self.faculty.pk)
        AssignmentRepo.objects.create(assignment=self.assignment, student=self.bob, repository_url=REPO + 'bob')
        AssignmentRepo.objects.create(assignment=other, student=self.student, repository_url='')
        [course] = self.work()
        [item] = course['work']
        self.assertEqual((course['name'], item['name'], item['clone'], item['status']),
                         ('CSCI 330', 'SQL 1', REPO, 'graded'))
        self.assertEqual(item['recorder'], {'setup': self.config.setup_url, 'required': False, 'done': False})

    def test_credentials_in_a_repository_address_stay_here(self):
        AssignmentRepo.objects.update(repository_url=REPO.replace('://', '://oauth2:secret@'))
        self.assertNotIn('secret', str(self.work()))

    def test_status(self):
        pair = (self.course.pk, self.assignment.pk)
        self.db.execute("insert into assignmentdata values(?, ?, 'recorder_held_1', '{\"commit\": \"x\"}')", pair)
        self.db.execute("insert into assignmentdata values(?, ?, 'due_date', '2027-01-09 07:59:00')", pair)
        self.assertEqual((self.one()['status'], self.one()['due']), ('held', '2027-01-09T07:59:00+00:00'))
        stamp = self.one()['stamp']
        self.db.execute('update users set webhook_event=1')
        self.assertEqual(self.one()['status'], 'queued')
        self.assertNotEqual(self.one()['stamp'], stamp)
        now = timezone.now().replace(tzinfo=None)
        self.db.execute('update users set tester_active=1, tester_date=?', (str(now),))
        self.assertEqual(self.one()['status'], 'testing')
        self.db.execute('update users set webhook_event=0, tester_date=?', (str(now - timedelta(hours=3)),))
        self.assertEqual(self.one()['status'], 'held')

    def test_grading_database_down(self):
        with mock.patch.object(core, 'connect_to_db', side_effect=OSError):
            self.assertEqual(self.one()['status'], 'unknown')

    def test_every_course_on_the_same_server(self):
        second = Course.objects.create(name='CSCI 145', owner=self.faculty.pk)
        elsewhere = User.objects.create_user('elsewhere')
        elsewhere.profile.gitlab_url = 'gitlab.other.edu'
        elsewhere.profile.save()
        third = Course.objects.create(name='Other server', owner=elsewhere.pk)
        for number, course in enumerate((second, third)):
            work = Assignment.objects.create(name='W%d' % number, course=course, owner=course.owner)
            student = Student.objects.create(course=course, email='alice@example.edu')
            AssignmentRepo.objects.create(assignment=work, student=student, repository_url=REPO)
        self.assertEqual(len(self.work()), 1)
        self.token = self.connect()['token']
        self.assertEqual({c['name'] for c in self.work()}, {'CSCI 330', 'CSCI 145'})

    def test_ending_access(self):
        self.assertEqual(self.call('app/signout', {}, self.token).status_code, 200)
        self.assertEqual(self.call('app/work', {}, self.token).status_code, 401)
        self.token = self.connect()['token']
        Identity.objects.all().delete()  # "Disconnect" on the student's page
        self.assertEqual(self.work(), [])

    # --- feedback ---

    def grade(self, uid=1, **fields):
        pair = (self.course.pk, self.assignment.pk)
        for name, value in {'secondary_id': 'Alice@example.edu', 'last_grade': 40, 'last_report': b'q1 ok \xff',
                            'llm_guidance': 'Look at **q2**', **fields}.items():
            self.db.execute('update users set %s=? where user_id=?' % name, (value, uid))
        for key, name, score, passed, detail in (('0:q1', 'q1', 100, 1, ''), ('0:q2', 'q2', 0, 0, 'expected 3'),
                                                 ('1:style', 'style', 50, None, '')):
            self.db.execute('insert into testresults(user_id, course_id, assignment_id, key, script, name, score, '
                            'passed, detail) values(?,?,?,?,?,?,?,?,?)',
                            (uid,) + pair + (key, 'bash test-%s.sh' % key[0], name, score, passed, detail))

    def feedback(self, repo=None):
        return self.call('app/feedback', {'repo': repo or self.repo.pk}, self.token)

    def result(self):
        reply = self.feedback()
        self.assertEqual(reply.status_code, 200, reply.content)
        return reply.json()['result']

    def test_results(self):
        self.assertIsNone(self.result())  # tested once, but nothing was stored
        self.grade()
        with mock.patch('requests.sessions.Session.request', side_effect=AssertionError('no GitLab')):
            result = self.result()
        self.assertEqual((result['grade'], result['at'], result['corrected'], result['guidance'], result['output']),
                         ('40 / 80', '2026-12-01T10:01:00+00:00', False, 'Look at **q2**', 'q1 ok \ufffd'))
        self.assertEqual([(t['name'], t['passed'], t['score'], t['detail']) for t in result['tests']],
                         [('q1', True, 100, ''), ('q2', False, 0, 'expected 3'), ('style', False, 50, '')])

    def test_half_stored_results_are_not_shown(self):
        self.grade()
        now = str(timezone.now().replace(tzinfo=None))
        self.db.execute('update users set tester_active=1, tester_date=?', (now,))
        self.assertEqual(self.feedback().json(), {'running': True})

    def test_corrections_appear_when_posted(self):
        self.grade()
        self.db.execute("update testresults set override_score=100, note='Fair enough' where name='q2'")
        self.assertNotIn('Fair', str(self.result()))
        stamp = self.one()['stamp']
        self.client.force_login(self.faculty)
        with mock.patch.object(override_views, '_post_to_gitlab', return_value=(True, 'ok')):
            self.client.post('/assignments/%d/overrides/1/post/' % self.assignment.pk)
        result = self.result()
        self.assertEqual((result['grade'], result['corrected']), ('67 / 80', True))
        self.assertEqual([(t['name'], t['passed'], t['score'], t['reported'], t['note']) for t in result['tests']][1],
                         ('q2', True, 100, 0, 'Fair enough'))
        self.assertNotEqual(self.one()['stamp'], stamp)  # VS Code looks again
        self.db.execute("update users set last_graded='2026-12-02 10:00:00', last_grade=50")
        self.assertEqual((self.result()['grade'], self.result()['corrected']), ('50 / 80', False))

    def test_group_members_get_their_own_ai_feedback(self):
        self.grade(secondary_id='bob@example.edu', llm_guidance='for Bob')
        self.assertEqual(self.result()['guidance'], 'for Bob')  # not on the roster under this address
        self.db.execute('insert into users(user_id, course_id, assignment_id, repository_url, last_graded) '
                        "values(2, ?, ?, ?, '2026-12-01 10:01:00')", (self.course.pk, self.assignment.pk, REPO))
        self.grade(2, llm_guidance='for Alice')
        self.assertEqual(self.result()['guidance'], 'for Alice')

    def test_unpublished_results_stay_here(self):
        self.grade()
        for config in ({'output_method': 'canvas', 'auth_token': 'x', 'grade_publish': False}, {}):
            self.yaml = config
            self.assertIsNone(self.result())
            self.assertFalse(self.one()['results'])
        self.yaml = {'output_method': 'canvas', 'auth_token': 'x'}
        self.assertEqual((self.result()['grade'], self.one()['results']), ('40 / 100', True))

    def test_feedback_of_others(self):
        theirs = AssignmentRepo.objects.create(assignment=self.assignment, student=self.bob, repository_url=REPO)
        self.assertEqual(self.feedback(theirs.pk).status_code, 404)
        self.assertEqual(self.call('app/feedback', {'repo': 'x'}, self.token).status_code, 422)

    def test_results_unavailable(self):
        with mock.patch.object(core, 'connect_to_db', side_effect=OSError):
            self.assertIn('error', self.feedback().json())

    # --- renewing the git key ---

    def test_renewing(self):
        second = Course.objects.create(name='CSCI 145', owner=self.faculty.pk)
        added = Student.objects.create(course=second, email='alice@example.edu')
        with mock.patch('athina_web.recorder.app_api.requests.post', return_value=Reply(KEYS)) as post, \
                mock.patch('athina_web.recorder.signin.requests.get', return_value=Reply(self.account())):
            reply = self.call('app/git', {'refresh': 'old'}, self.token)
        self.assertEqual(reply.json(), {'access': 'gl-access', 'refresh': 'gl-refresh', 'seconds': 7200})
        self.assertEqual(post.call_args[1]['data']['client_secret'], 'sec')
        self.assertTrue(Identity.objects.filter(student=added).exists())  # a new course appears by itself
        with mock.patch('athina_web.recorder.app_api.requests.post', return_value=Reply({}, 400)):
            self.assertEqual(self.call('app/git', {'refresh': 'old'}, self.token).status_code, 403)
        with mock.patch('athina_web.recorder.app_api.requests.post', return_value=Reply({}, 502)):
            self.assertEqual(self.call('app/git', {'refresh': 'old'}, self.token).status_code, 502)

    def test_expired_keys_are_cleaned_up(self):
        from athina_web.recorder.services import purge
        AppKey.objects.filter(token_hash=digest(self.token)).update(expires_at=timezone.now() - timedelta(days=1))
        self.assertEqual(self.call('app/work', {}, self.token).status_code, 401)
        purge()
        self.assertFalse(AppKey.objects.exists())
