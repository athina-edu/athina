"""Pages that act only after a confirmation, and what people see after logging in."""
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from athina_web.accounts.models import UserProfile
from athina_web.assignments import views
from athina_web.assignments.models import AssignmentRepo, StudentGroup
from athina_web.assignments.tests import PerAssignmentRepoBase


@override_settings(SECURE_SSL_REDIRECT=False)
class ConfirmationTests(PerAssignmentRepoBase):
    """Opening a link never changes anything; pressing the button does."""

    def setUp(self):
        super().setUp()
        self.group = StudentGroup.objects.create(assignment=self.a1, name='Alpha', repo_index=1)
        AssignmentRepo.objects.create(assignment=self.a1, student=self.student,
                                      repository_url='https://gitlab.example.edu/g/a.git')

    def test_deleting(self):
        course = self.course.pk
        for thing, name, args in (
                (self.group, 'assignment_group_delete', [self.a1.pk, self.group.pk]),
                (self.a1, 'assignment_delete', [self.a1.pk]),
                (self.student, 'student_delete', [course, self.student.pk]),
                (self.course, 'course_delete', [course])):
            kind, pk, url = type(thing), thing.pk, reverse('assignments:' + name, args=args)
            with mock.patch.object(views.shutil, 'rmtree'):
                self.assertContains(self.client.get(url), 'method="post"')
                self.assertTrue(kind.objects.filter(pk=pk).exists(), name)
                self.assertEqual(self.client.post(url).status_code, 302, name)
            self.assertFalse(kind.objects.filter(pk=pk).exists(), name)

    def test_emailing_students(self):
        url = reverse('assignments:assignment_notify_students', args=[self.a1.pk])
        with mock.patch.object(views, '_notify_student_repo', return_value=True) as send:
            self.assertContains(self.client.get(url), 'up to 1 email now')
            send.assert_not_called()
            self.client.post(url)
            send.assert_called_once()

    def test_running_tests_again(self):
        url = reverse('assignments:assignment_force', args=[self.a1.pk, 1])
        with mock.patch.object(views, 'connect_to_db') as connect, \
                mock.patch.object(views, '_trigger_daemon') as wake:
            self.client.get(url)
            connect.assert_not_called()
            connect.return_value.cursor.return_value.fetchone.return_value = None
            self.client.post(url)
            wake.assert_called_once()

    def test_signup_email_with_nobody_ticked_sends_nothing(self):
        self.faculty.profile.notification_api_key = 'k'
        self.faculty.profile.save()
        url = reverse('assignments:assignment_gitlab_signup_email', args=[self.a1.pk])
        with mock.patch.object(views, '_get_gitlab_config', return_value=('gitlab.example.edu', 't')), \
                mock.patch.object(views, '_gitlab_lookup_user', return_value=(None, 'missing', '')), \
                mock.patch.object(views, 'send_email_safe', return_value='id') as send:
            page = self.client.post(url, {'students': '', 'subject': 'Edited', 'body': 'Hi'})
            send.assert_not_called()
            self.assertContains(page, 'Tick at least one student')
            self.assertContains(page, 'Edited')
            self.client.post(url, {'students': ['', str(self.student.pk)], 'subject': 'S', 'body': 'B'})
            send.assert_called_once()


@override_settings(SECURE_SSL_REDIRECT=False)
class AccountPageTests(PerAssignmentRepoBase):
    def test_keep_me_logged_in(self):
        for ticked in (True, False):
            self.client.logout()
            self.client.post(reverse('login'), {'username': 'prof', 'password': 'x',
                                                **({'remember_me': 'on'} if ticked else {})})
            self.assertEqual(self.client.session.get_expire_at_browser_close(), not ticked)

    def test_home_is_the_course_list_once_logged_in(self):
        self.assertRedirects(self.client.get('/'), reverse('assignments:assignments'))
        self.client.logout()
        self.assertEqual(self.client.get('/').status_code, 200)

    def test_changing_the_password_keeps_the_settings(self):
        UserProfile.objects.filter(user=self.faculty).update(gitlab_enabled=True, gitlab_token='tok')
        self.client.post(reverse('accounts:profile'), {
            'section': 'password', 'current_password': 'x',
            'new_password': 'longer-one', 'confirm_password': 'longer-one'})
        profile = UserProfile.objects.get(user=self.faculty)
        self.assertEqual((profile.gitlab_enabled, profile.gitlab_token), (True, 'tok'))
        self.assertTrue(User.objects.get(pk=self.faculty.pk).check_password('longer-one'))

    def test_deleting_an_account_is_confirmed(self):
        self.client.force_login(User.objects.create_superuser('root', password='x'))
        url = reverse('accounts:delete_user', args=[self.faculty.pk])
        self.client.get(url)
        self.assertTrue(User.objects.filter(pk=self.faculty.pk).exists())
        self.client.post(url)
        self.assertFalse(User.objects.filter(pk=self.faculty.pk).exists())


class TestDashboardProgress(TestCase):
    def test_grading_status(self):
        from datetime import datetime
        from athina_web.assignments.views import _grading_status as status
        early, late = datetime(2026, 1, 1), datetime(2026, 1, 2)
        self.assertEqual(status(None, None, 0, None, None), 'none')
        self.assertEqual(status('u', None, 1, early, late), 'running')
        self.assertEqual(status('u', 90, 0, early, late), 'graded')
        self.assertEqual(status('u', 90, 0, late, early), 'waiting')
        self.assertEqual(status('u', None, 0, None, None), 'waiting')

    def test_database_failure_leaves_the_page_usable(self):
        from types import SimpleNamespace
        from athina_web.assignments import views
        work = SimpleNamespace(pk=1, course_id=1)
        with mock.patch.object(views, '_read_yaml_ids', return_value=(1, 1)), \
                mock.patch.object(views, 'connect_to_db', side_effect=OSError('down')):
            views._add_progress([work])
        self.assertIsNone(work.progress)
        self.assertIsNone(work.due_date)
