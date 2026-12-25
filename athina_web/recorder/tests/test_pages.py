import io
import json
import os
import tempfile
import time
import zipfile
from datetime import date, timedelta
from unittest import mock

from django.core.management import call_command
from django.db.models import ProtectedError
from django.test import override_settings
from django.utils import timezone

from athina_web.assignments import views as core
from athina_web.assignments.models import Assignment, AssignmentRepo, Course, Student
from athina_web.recorder import services
from athina_web.recorder.analysis import analyse
from athina_web.recorder.models import (GitLabApp, Hold, Identity, PushReceipt,
                                        RecorderSettings, Session, add_months)

from .base import RecorderCase, Script
from .test_analysis import ANSWER

XSS = '<script>alert(1)</script><img src=x onerror=alert(2)>'


class PageCase(RecorderCase):
    def setUp(self):
        self.client.force_login(self.faculty)
        patcher = mock.patch.object(core, 'connect_to_db', side_effect=ConnectionRefusedError)
        patcher.start()
        self.addCleanup(patcher.stop)

    def url(self, tail='', student=None):
        return '/recorder/%d/%d/%s' % (self.assignment.pk, (student or self.student).pk, tail)

    def paste(self, student=None):
        self.upload(Script().start().snap().insert(ANSWER, o='paste_out'), student)


class PanelTests(PageCase):
    def test_lists_every_student(self):
        self.paste()
        page = self.client.get('/recorder/%d/' % self.assignment.pk)
        self.assertContains(page, 'pasted from outside the assignment')
        self.assertContains(page, 'bob@example.edu')
        self.assertContains(page, 'not enough data')

    def test_who_can_see(self):
        self.paste()
        session = Session.objects.get()
        pages = ['/recorder/%d/' % self.assignment.pk, self.url(), self.url('export/'),
                 self.url('events/%s/' % session.uuid)]
        for user, expected in ((self.ta, 200), (self.outsider, 404)):
            self.client.force_login(user)
            for page in pages:
                self.assertEqual(self.client.get(page).status_code, expected, (user, page))
        self.client.logout()
        for page in pages:
            self.assertEqual(self.client.get(page).status_code, 302)

    def test_ta_cannot_manage(self):
        self.client.force_login(self.ta)
        self.assertEqual(self.client.get('/recorder/%d/settings/' % self.assignment.pk).status_code,
                         404)
        for action in ('hold/', 'delete/', 'disconnect/'):
            self.assertEqual(self.client.post(self.url(action), {'confirm': 'yes'}).status_code, 404)

    def test_student_text_cannot_become_markup(self):
        script = Script().start().snap(f=XSS.replace('/', '|') + '.sql', x=XSS * 10)
        script.add('exts', list=[[XSS, XSS[:50], True]]).add('cmd', id=1, line=XSS)
        self.upload(script)
        for page in ('/recorder/%d/' % self.assignment.pk, self.url()):
            reply = self.client.get(page)
            self.assertNotContains(reply, '<img src=x')
            self.assertNotContains(reply, '<script>alert')
            policy = reply['Content-Security-Policy']
            self.assertNotIn('unsafe-inline', policy.split('style-src')[0])
        reply = self.client.get(self.url('events/%s/' % Session.objects.get().uuid))
        self.assertEqual(reply['Content-Type'], 'application/json')
        self.assertEqual(reply['X-Content-Type-Options'], 'nosniff')

    def test_wild_timestamps_do_not_break_pages(self):
        script = Script(t=2 ** 53 - 10_000).start().snap(x=ANSWER)
        self.upload(script)
        self.assertEqual(self.client.get(self.url()).status_code, 200)
        self.assertEqual(self.client.get(self.url('export/')).status_code, 200)

    def test_lone_surrogates_and_nul(self):
        script = Script().start()
        script.add('snap', f='q1.sql', x='\ud800\x00' + ANSWER, why='first')
        self.upload(script)
        self.assertEqual(self.client.get(self.url()).status_code, 200)
        self.assertEqual(self.client.get(self.url('export/')).status_code, 200)

    def test_export(self):
        self.paste()
        reply = self.client.get(self.url('export/'))
        archive = zipfile.ZipFile(io.BytesIO(reply.content))
        self.assertEqual(archive.read('files/001.txt').decode(), ANSWER)
        self.assertEqual(json.loads(archive.read('files.json')), {'files/001.txt': 'q1.sql'})
        self.assertIn('[HIGH]', archive.read('report.txt').decode())

    def test_settings(self):
        other = Assignment.objects.create(name='SQL 2', course=self.course, owner=self.faculty.pk)
        url = '/recorder/%d/settings/' % other.pk
        self.assertContains(self.client.get(url), self.config.final_grades_on.isoformat())
        reply = self.client.post(url, {'enabled': 'on', 'ai_policy': 'no_ai',
                                       'final_grades_on': '2099-03-23', 'retention_months': 6,
                                       'client_id': 'new', 'client_secret': ''})
        self.assertEqual(reply.status_code, 302)
        saved = other.recorder
        self.assertEqual((saved.delete_on, saved.origin), (date(2099, 9, 23), 'http://testserver'))
        self.assertEqual(self.faculty.recorder_gitlab_app.client_secret, 'sec')
        self.assertNotContains(self.client.get(url), 'value="sec"')

    def test_final_grades_date_in_the_past(self):
        url = '/recorder/%d/settings/' % self.assignment.pk
        data = {'enabled': 'on', 'ai_policy': 'no_ai', 'final_grades_on': '2026-03-01',
                'retention_months': 6, 'client_id': 'cid', 'client_secret': ''}
        self.assertContains(self.client.post(url, data), 'This date has passed')
        del data['enabled']  # switching recording off must always be possible
        self.assertEqual(self.client.post(url, data).status_code, 302)

    def test_setup_link_explains_when_recording_is_closed(self):
        url = '/recorder/setup/%s/' % self.config.public_id
        RecorderSettings.objects.update(final_grades_on=date(2026, 3, 1))
        self.assertContains(self.client.get(url), 'ended on 1 March 2026', status_code=404)
        RecorderSettings.objects.update(enabled=False)
        self.assertContains(self.client.get(url), 'turned recording off', status_code=404)

    def test_settings_start_from_the_course_end_date(self):
        other = Assignment.objects.create(name='SQL 2', course=self.course, owner=self.faculty.pk)
        self.course.ends_on = date(2031, 3, 19)
        self.course.save()
        self.assertContains(self.client.get('/recorder/%d/settings/' % other.pk), '2031-03-19')
        # Settings that exist keep the date they were saved with.
        self.assertNotContains(self.client.get('/recorder/%d/settings/' % self.assignment.pk),
                               '2031-03-19')

    def test_gitlab_steps_are_folded_away_once_set_up(self):
        url = '/recorder/%d/settings/' % self.assignment.pk
        self.assertContains(self.client.get(url), 'Change the GitLab application')
        GitLabApp.objects.all().delete()
        self.assertNotContains(self.client.get(url), 'Change the GitLab application')

    def test_setup_page(self):
        self.client.logout()
        page = self.client.get('/recorder/setup/%s/' % self.config.public_id)
        self.assertContains(page, 'VPN')
        self.assertContains(page, 'Install from VSIX')
        RecorderSettings.objects.update(enabled=False)
        self.assertEqual(self.client.get('/recorder/setup/%s/' % self.config.public_id).status_code,
                         404)

    def test_compares_with_submitted_files(self):
        self.upload(Script().start().snap().type('select 1;'))
        with tempfile.TemporaryDirectory() as root, override_settings(BASE_DIR=root):
            folder = os.path.join(root, self.assignment.absolute_path,
                                  'repodata%d' % self.assignment.pk, 'u5')
            os.makedirs(folder)
            with open(os.path.join(folder, 'q1.sql'), 'w') as handle:
                handle.write(ANSWER)
            with mock.patch('athina_web.recorder.views.grading_user_ids',
                            return_value={'alice@example.edu': 5}):
                self.assertContains(self.client.get(self.url()), 'does not match any recorded')


    def test_analysis_is_reused_until_something_changes(self):
        self.paste()
        url = '/recorder/%d/' % self.assignment.pk
        self.client.get(url)
        with mock.patch('athina_web.recorder.services.load_session') as load:
            self.client.get(url)
        load.assert_not_called()
        self.upload(Script().start().snap('q2.sql', ANSWER.replace('dept', 'new')))
        self.assertContains(self.client.get(url), 'already in the file')

    def test_heavy_log_is_analysed_quickly(self):
        script = Script().start().snap('Main.java', 'int x = 1;\n' * 700)
        script.type('int foo = bar(1);\n' * 300, 'Main.java')
        began = time.monotonic()
        analyse([script.session()])
        self.assertLess(time.monotonic() - began, 5)


class RetentionTests(PageCase):
    def expire(self):
        RecorderSettings.objects.update(final_grades_on=add_months(timezone.localdate(), -6))

    def test_months(self):
        self.assertEqual(add_months(date(2026, 8, 31), 6), date(2027, 2, 28))

    def test_purge_waits_for_the_date(self):
        self.paste()
        self.assertEqual(services.purge(self.config.delete_on - timedelta(days=1)), 0)
        self.assertEqual(services.purge(self.config.delete_on), 1)
        self.assertFalse(Session.objects.exists())

    def test_hold_stops_everything(self):
        self.paste()
        self.paste(self.bob)
        self.client.post(self.url('hold/'), {'action': 'hold', 'reason': 'case 12'})
        self.client.post(self.url('delete/'), {'confirm': 'yes'})
        self.expire()
        call_command('recorder_purge', stdout=io.StringIO())
        self.assertEqual(Session.objects.get().student, self.student)
        with self.assertRaises(ProtectedError):
            self.student.delete()
        with self.assertRaises(ProtectedError):
            self.assignment.delete()
        self.client.post(self.url('hold/'), {'action': 'release'})
        self.assertEqual(services.purge(), 1)

    def test_daily_purge_runs_from_the_daemon_poll(self):
        self.paste()
        self.expire()
        with mock.patch('athina_web.assignments.serializers.AssignmentListSerializer.get_directory',
                        return_value='x', create=True):
            self.client.get('/assignments/api/')
        self.assertFalse(Session.objects.exists())
        with mock.patch.object(services, 'purge') as again:
            services.purge_if_due()
        again.assert_not_called()

    def test_delete_needs_confirmation(self):
        self.paste()
        self.client.post(self.url('delete/'))
        self.assertTrue(Session.objects.exists())
        self.client.post(self.url('delete/'), {'confirm': 'yes'})
        self.assertFalse(Session.objects.exists())

    def test_disconnect(self):
        key = self.key()
        Identity.objects.create(student=self.student, gitlab_host='h', gitlab_user_id=1,
                                gitlab_username='alice', notice_accepted_at=timezone.now())
        self.client.post(self.url('disconnect/'))
        self.assertEqual(self.call('status', {'assignment': str(self.config.public_id)},
                                   key).status_code, 401)
        self.assertFalse(Identity.objects.exists())


class ExistingDeleteTests(PageCase):
    """Deleting a course, assignment or student must not lose recordings early."""

    def urls(self):
        return ['/assignments/%d/delete' % self.assignment.pk,
                '/assignments/courses/%d/delete/' % self.course.pk,
                '/assignments/courses/%d/students/%d/delete/' % (self.course.pk, self.student.pk)]

    def test_warns_and_can_be_confirmed(self):
        self.paste()
        for url in self.urls():
            self.assertContains(self.client.get(url), 'retention period')
        self.assertEqual(Session.objects.count(), 1)
        self.assertEqual(self.client.post(self.urls()[2], {'confirm': 'yes'}).status_code, 302)
        self.assertFalse(Student.objects.filter(pk=self.student.pk).exists())

    def test_hold_cannot_be_confirmed_away(self):
        self.paste()
        Hold.objects.create(assignment=self.assignment, student=self.student, reason='case')
        with mock.patch.object(core.shutil, 'rmtree') as rmtree:
            for url in self.urls():
                self.assertContains(self.client.post(url, {'confirm': 'yes'}), 'on hold')
            rmtree.assert_not_called()
        self.assertTrue(Course.objects.filter(pk=self.course.pk).exists())

    def test_unchanged_without_recordings(self):
        # Without recordings it is the ordinary confirmation, and one POST deletes.
        self.assertNotContains(self.client.get(self.urls()[2]), 'retention period')
        self.assertTrue(Student.objects.filter(pk=self.student.pk).exists())
        self.assertEqual(self.client.post(self.urls()[2]).status_code, 302)
        self.assertFalse(Student.objects.filter(pk=self.student.pk).exists())


class IntegrationTests(PageCase):
    def test_push_time_is_kept(self):
        repo = 'https://gitlab.example.edu/g/sql-alice.git'
        AssignmentRepo.objects.create(assignment=self.assignment, student=self.student,
                                      repository_url=repo)
        services.record_push(repo, 'a' * 40)
        services.record_push(repo, '<b>')
        services.record_push('https://elsewhere/x.git', 'a' * 40)
        self.assertEqual([p.commit for p in PushReceipt.objects.all()], ['a' * 40, ''])

    def test_new_repositories_point_at_the_recorder(self):
        with mock.patch.object(core.http_requests, 'post') as post:
            core._seed_repo_readme('gitlab.example.edu', 't', 1, self.assignment)
            actions = post.call_args.kwargs['json']['actions']
            self.assertEqual([a['file_path'] for a in actions],
                             ['README.md', '.athina/recorder.json'])
            self.assertEqual(json.loads(actions[1]['content'])['setup'], self.config.setup_url)
            self.assertIn(self.config.setup_url, actions[0]['content'])
            self.config.enabled = False
            self.config.save()
            self.assignment.refresh_from_db()
            core._seed_repo_readme('gitlab.example.edu', 't', 1, self.assignment)
            self.assertEqual(len(post.call_args.kwargs['json']['actions']), 1)
