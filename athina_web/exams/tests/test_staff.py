import csv
import io
import zipfile
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from athina_web.exams import services, vault
from athina_web.exams.models import (AccessLog, Attempt, Event, Exam, Hold, Media, Override, Pool,
                                     Question, ReferencePhoto)
from athina_web.exams.switches import SWITCHES

from .base import WEBM, ExamCase, jpeg


class StaffCase(ExamCase):
    def as_(self, user):
        self.client.force_login(user)

    def staff(self, path=''):
        return '/exams/%d/%s' % (self.exam.pk, path)

    def finished(self, student=None, **answers):
        paper = self.start(student)
        self.call('submit', {'answers': self.choose(paper, **answers)})
        self.attempt.refresh_from_db()
        return self.attempt


class AccessTests(StaffCase):
    def test_who_sees_what(self):
        self.switch(camera=True, id_snapshots=True)
        self.enter()
        self.agree()
        self.page = self.call('prepare')['page']
        self.upload('id_start', jpeg())
        attempt, media = Attempt.objects.get(), Media.objects.get()
        ReferencePhoto.objects.create(student=self.alice, file=vault.store(jpeg()))
        page = 'attempts/%d/' % attempt.pk
        pictures = [page + 'media/%d/' % media.pk, 'reference-photos/%d/' % self.alice.pk,
                    page + 'export/', 'reference-photos/']
        manage = ['edit/', 'questions/', 'questions/new/', 'delete/', 'sign-in/',
                  'students/%d/' % self.alice.pk]
        for user, view, see, change in ((self.faculty, 200, 200, 200), (self.ta, 200, 200, 404),
                                        (self.admin, 200, 404, 200), (self.other, 404, 404, 404)):
            self.as_(user)
            for path in ('', page, 'grades.csv'):
                self.assertEqual(self.client.get(self.staff(path)).status_code, view, (user, path))
            for path in pictures:
                self.assertEqual(self.client.get(self.staff(path)).status_code, see, (user, path))
            for path in manage:
                self.assertEqual(self.client.get(self.staff(path)).status_code, change, (user, path))
        self.client.logout()
        for path in ['', page] + pictures + manage:
            self.assertEqual(self.client.get(self.staff(path)).status_code, 302, path)

    def test_ta_cannot_change_exam_or_delete(self):
        attempt = self.finished()
        self.as_(self.ta)
        for path in ('attempts/%d/action/' % attempt.pk, 'duplicate/', 'delete/', 'edit/'):
            self.assertEqual(self.client.post(self.staff(path), {'action': 'delete',
                                                                 'confirm': 'yes'}).status_code, 404)
        self.assertEqual(self.client.post(self.staff('reference-photos/'),
                                          {'remove': self.alice.pk}).status_code, 404)

    def test_looking_is_logged_once_an_hour(self):
        attempt = self.finished()
        self.as_(self.ta)
        for _ in range(3):
            self.client.get(self.staff('attempts/%d/' % attempt.pk))
        self.assertEqual(AccessLog.objects.filter(user=self.ta).count(), 1)

    def test_attempt_of_another_exam_is_404(self):
        attempt = self.finished()
        other = Exam.objects.create(course=self.course, name='Other', opens_at=timezone.now(),
                                    closes_at=timezone.now(), final_grades_on=timezone.localdate())
        self.as_(self.faculty)
        self.assertEqual(self.client.get('/exams/%d/attempts/%d/' % (other.pk, attempt.pk)).status_code,
                         404)


class FormHeaderTests(StaffCase):
    def test_forms_survive_the_csrf_check(self):
        # With "no-referrer" browsers send "Origin: null" and every form fails.
        self.as_(self.faculty)
        for address in (self.staff('edit/'), self.url('sign-in/')):
            self.assertEqual(self.client.get(address)['Referrer-Policy'], 'same-origin')


class CourseEndDateTests(StaffCase):
    def test_new_exam_starts_from_it(self):
        self.as_(self.faculty)
        address = '/assignments/courses/%d/edit/' % self.course.pk
        self.client.post(address, {'name': self.course.name, 'ends_on': '2031-03-19'})
        self.assertContains(self.client.get(address), 'value="2031-03-19"')
        page = self.client.get('/exams/new/%d/' % self.course.pk)
        self.assertContains(page, 'value="2031-03-19"')
        self.assertNotContains(self.client.get(self.staff('edit/')), '2031-03-19')

    def test_an_admin_editing_the_course_does_not_take_it_over(self):
        from django.contrib.auth.models import User
        self.as_(User.objects.create_superuser('site-admin', password='pw'))
        self.client.post('/assignments/courses/%d/edit/' % self.course.pk,
                         {'name': self.course.name, 'ends_on': ''})
        self.course.refresh_from_db()
        self.assertEqual(self.course.owner, self.faculty.pk)


class SignInSettingsTests(StaffCase):
    def test_same_application_as_the_profile(self):
        from athina_web.recorder.models import GitLabApp
        GitLabApp.objects.all().delete()
        self.as_(self.faculty)
        page = self.client.get(self.staff('sign-in/'))
        self.assertNotContains(page, 'First set the GitLab address')
        self.assertContains(self.client.get(self.staff()), 'Students cannot sign in yet')
        self.assertContains(self.client.post(self.staff('sign-in/'), {'client_id': 'a'}), 'secret too')
        self.client.post(self.staff('sign-in/'), {'client_id': 'a', 'client_secret': 'b'})
        self.assertContains(self.client.get('/accounts/profile/'), 'value="a"')
        self.assertNotContains(self.client.get(self.staff()), 'Students cannot sign in yet')


class EditingTests(StaffCase):
    def form(self, **fields):
        return {'name': 'Quiz 1', 'kind': 'quiz', 'opens_at': '2027-01-10T09:00',
                'closes_at': '2027-01-10T11:00', 'duration_minutes': 50, 'attempts_allowed': 1,
                'random_checks': 3, 'final_grades_on': '2027-03-20', 'retention_months': 6,
                **fields}

    def test_create_and_dependencies(self):
        self.as_(self.faculty)
        self.client.get('/exams/new/%d/' % self.course.pk)
        self.client.post('/exams/new/%d/' % self.course.pk, self.form(on_id_snapshots='on'))
        exam = Exam.objects.get(name='Quiz 1')
        self.assertTrue(exam.switches['camera'])
        self.assertFalse(exam.switches['fullscreen'])
        self.assertContains(self.client.get('/assignments/courses/%d/' % self.course.pk), 'Quiz 1')

    def test_instructor_alone_decides_about_face_features(self):
        self.as_(self.faculty)
        page = self.client.get(self.staff('edit/'))
        self.assertContains(page, '(check that your university', count=8)
        self.client.post(self.staff('edit/'), self.form(on_face_match='on', on_gaze='on'))
        self.exam.refresh_from_db()
        on = self.exam.switches_for()
        self.assertTrue(on['face_match'] and on['gaze'] and on['id_snapshots'] and on['camera'])
        self.assertFalse(on['liveness'])

    def test_bad_settings(self):
        self.as_(self.faculty)
        for bad in ({'closes_at': '2027-01-10T08:00'}, {'final_grades_on': '2027-01-01'},
                    {'duration_minutes': 0}, {'on_seb': 'on'}, {'seb_config_key': 'zz'}):
            reply = self.client.post(self.staff('edit/'), self.form(**bad))
            self.assertEqual(reply.status_code, 200, bad)

    def test_paste_questions(self):
        self.as_(self.faculty)
        self.client.post(self.staff('questions/'), {'pasted': 'A?\nmore\r\n* x\n- y\n\nB?\n* x\n* y\n- z'
                                                              '\n\nC?\n- True\n* False'})
        added = list(self.exam.questions.all())[3:]
        self.assertEqual([q.kind for q in added], ['single', 'multiple', 'truefalse'])
        self.assertEqual(added[0].text, 'A?\nmore')
        self.assertContains(self.client.post(self.staff('questions/'), {'pasted': 'A?\n- x\n- y'}),
                            'Question 1 needs')

    def test_question_with_picture(self):
        self.as_(self.faculty)
        body = {'kind': 'single', 'text': 'See?', 'points': '2', 'text_1': 'a', 'text_2': 'b',
                'right_2': 'on', 'picture': SimpleUploadedFile('p.jpg', jpeg())}
        self.assertContains(self.client.post(self.staff('questions/new/'), body), 'Describe the picture')
        body.update(picture=SimpleUploadedFile('p.jpg', jpeg()), image_alt='A grey square')
        self.client.post(self.staff('questions/new/'), body)
        question = Question.objects.get(text='See?')
        self.assertEqual(self.client.get(self.staff('questions/%d/picture/' % question.pk)).status_code,
                         200)
        self.client.logout()
        paper = self.start()
        number = next(q['n'] for q in paper if q['image'])
        self.assertEqual(self.client.get(self.url('image/%d/' % number)).status_code, 200)
        self.call('submit', {'answers': {}})
        self.assertEqual(self.client.get(self.url('image/%d/' % number)).status_code, 404)

    def test_structure_is_fixed_after_the_start_but_key_is_not(self):
        attempt = self.finished(**{'One plus one?': ['3']})
        self.assertEqual(services.grade(attempt)['total'], 0)
        self.as_(self.faculty)
        address = self.staff('questions/%d/' % self.q1.pk)
        body = {'text': 'One plus one?', 'points': '1', 'text_1': '2', 'text_2': '3', 'text_3': '4',
                'text_4': '5', 'right_2': 'on'}
        self.assertContains(self.client.post(address, body), 'not added or removed')
        del body['text_4']
        self.client.post(address, body)
        self.assertEqual(services.grade(attempt)['total'], 1)
        self.client.post(address, {**body, 'voided': 'on'})
        self.assertEqual(services.grade(attempt)['possible'], 2)
        self.client.post(self.staff('questions/%d/delete/' % self.q1.pk))
        self.assertTrue(Question.objects.filter(pk=self.q1.pk).exists())

    def test_duplicate(self):
        pool = Pool.objects.create(exam=self.exam, name='P', draw=1)
        self.q1.pool, self.q1.image = pool, vault.store(jpeg())
        self.q1.save()
        self.finished()
        self.as_(self.faculty)
        self.client.post(self.staff('duplicate/'))
        copy = Exam.objects.get(name='Copy of Midterm')
        self.assertFalse(copy.published or copy.attempts.exists())
        self.assertNotEqual(copy.public_id, self.exam.public_id)
        moved = copy.questions.get(text='One plus one?')
        self.assertEqual(moved.pool.exam, copy)
        self.assertNotEqual(moved.image, self.q1.image)
        self.assertEqual(self.exam.questions.count(), 3)

    def test_partial_credit(self):
        self.q2.partial, self.q2.points = True, 3
        for chosen, points in (([1, 3], 3), ([1], 1.5), ([1, 2], 0), ([1, 2, 3], 1.5), ([], 0)):
            self.assertEqual(float(services.auto_points(self.q2, chosen)), points, chosen)


class ReviewTests(StaffCase):
    def test_decisions_never_change_the_grade(self):
        self.switch(log_focus=True)
        paper = self.start()
        self.call('events', {'events': [self.event('focus_lost', duration_ms=50000) for _ in range(3)]})
        self.call('submit', {'answers': self.choose(paper, **{'One plus one?': ['2']})})
        before = services.grade(self.attempt)['total']
        self.as_(self.ta)
        page = self.staff('attempts/%d/' % self.attempt.pk)
        first = Event.objects.filter(kind='focus_lost').first()
        self.client.post(page + 'decide/', {'event': first.pk, 'decision': 'follow_up', 'note': 'ask'})
        self.client.post(page + 'decide/', {'event': 'rest', 'decision': 'ok'})
        self.assertEqual(sorted(Event.objects.filter(kind='focus_lost').values_list('decision',
                                                                                    flat=True)),
                         ['follow_up', 'ok', 'ok'])
        self.assertEqual(services.grade(self.attempt)['total'], before)
        self.assertContains(self.client.get(self.staff()), '1 to follow up')
        self.assertContains(self.client.get(page), 'ask')

    def test_manual_points(self):
        attempt = self.finished()
        self.as_(self.ta)
        address = self.staff('attempts/%d/grade/' % attempt.pk)
        self.client.post(address, {'question': self.q1.pk, 'points': '0.5', 'note': 'close'})
        self.assertEqual(float(services.grade(attempt)['total']), 0.5)
        for bad in ('abc', 'NaN', 'Infinity', '1e99'):
            self.client.post(address, {'question': self.q1.pk, 'points': bad})
        self.assertEqual(float(services.grade(attempt)['total']), 0.5)
        self.client.post(address, {'question': self.q1.pk, 'points': ''})
        self.assertEqual(services.grade(attempt)['total'], 0)

    def test_time_reopen_and_end(self):
        self.start()
        self.as_(self.faculty)
        address = self.staff('attempts/%d/action/' % self.attempt.pk)
        before = self.attempt.deadline
        self.client.post(address, {'action': 'add_time', 'minutes': 15})
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.deadline - before, timedelta(minutes=15))
        self.client.post(address, {'action': 'submit'})
        self.attempt.refresh_from_db()
        self.assertIsNotNone(self.attempt.submitted_at)
        self.later(hours=5)
        self.client.post(address, {'action': 'reopen', 'minutes': 10})
        self.attempt.refresh_from_db()
        left = (self.attempt.deadline - timezone.now()).total_seconds()
        self.assertTrue(600 <= left < 665, left)
        self.assertTrue(self.attempt.running)

    def test_grades_file(self):
        self.finished(**{'One plus one?': ['2']})
        self.alice.username = '=cmd()'
        self.alice.save()
        self.as_(self.faculty)
        rows = list(csv.DictReader(io.StringIO(self.client.get(self.staff('grades.csv')).content.decode())))
        self.assertEqual((rows[0]['Points'], rows[0]['Username']), ('1.00', "'=cmd()"))
        self.assertEqual(rows[1]['Points'], '')

    def test_export_and_ranges(self):
        self.switch(camera=True)
        self.start()
        self.upload('camera_clip', WEBM)
        self.as_(self.faculty)
        page = self.staff('attempts/%d/' % self.attempt.pk)
        with zipfile.ZipFile(io.BytesIO(self.client.get(page + 'export/').content)) as archive:
            self.assertIn('consent.txt', archive.namelist())
            self.assertIn('One plus one?', archive.read('report.txt').decode())
            clip = next(n for n in archive.namelist() if n.endswith('.webm'))
            self.assertEqual(archive.read(clip), WEBM)
        address = page + 'media/%d/' % Media.objects.get().pk
        part = self.client.get(address, headers={'Range': 'bytes=0-3'})
        self.assertEqual((part.status_code, part.content), (206, WEBM[:4]))
        self.assertEqual(self.client.get(address).content, WEBM)

    def test_broken_camera_during_an_attempt(self):
        self.switch(camera=True, gaze=True, log_focus=True)
        self.start()
        self.switch(log_mouse=True)  # a later change of the exam must not reach this attempt
        self.as_(self.faculty)
        page = self.client.post(self.staff('students/%d/' % self.alice.pk),
                                {'extra_minutes': 5, 'extra_attempts': 0, 'set_camera': 'off',
                                 'set_block_paste': 'on'}, follow=True)
        self.assertContains(page, 'ask them to reload')
        self.attempt.refresh_from_db()
        on = {n for n, v in self.attempt.switches.items() if v}
        self.assertEqual(on, {'log_focus'})
        self.assertIn('Camera', Event.objects.get(kind='monitoring_reduced').detail['reason'])
        # The student reloads, is told the new conditions, and goes on in the same attempt.
        self.enter()
        self.assertNotContains(self.client.get(self.url()), 'Your camera is on')
        self.agree()
        reply = self.call('prepare')
        self.assertFalse(reply['switches']['camera'])
        self.page = reply['page']
        self.call('begin')
        self.assertEqual(Attempt.objects.count(), 1)

    def test_override_page(self):
        self.as_(self.faculty)
        address = self.staff('students/%d/' % self.alice.pk)
        self.client.get(address)
        self.switch(log_focus=True)
        self.client.post(address, {'extra_minutes': 25, 'extra_attempts': 0, 'set_log_focus': 'off'})
        self.assertFalse(self.exam.switches_for(self.alice)['log_focus'])
        self.assertTrue(self.exam.switches_for(self.bob)['log_focus'])
        self.client.post(address, {'extra_minutes': 0, 'extra_attempts': 0})
        self.assertFalse(Override.objects.exists())

    def test_reference_photos_match_by_name(self):
        self.as_(self.faculty)
        reply = self.client.post(self.staff('reference-photos/'), {'photos': [
            SimpleUploadedFile('Alice.JPG', jpeg()), SimpleUploadedFile('bob@example.edu.png', jpeg()),
            SimpleUploadedFile('stranger.jpg', jpeg()), SimpleUploadedFile('alice.jpg', b'junk')]},
            follow=True)
        self.assertEqual(ReferencePhoto.objects.count(), 2)
        self.assertContains(reply, 'stranger.jpg')

    def test_preview_is_separate(self):
        self.as_(self.ta)
        self.assertContains(self.client.get(self.url() + '?preview=1'), 'nothing here counts')
        reply = self.client.post(self.url('api/prepare/') + '?preview=1', '{}',
                                 content_type='application/json')
        self.assertEqual(reply.status_code, 200)
        self.assertIsNone(Attempt.objects.get().student)
        self.as_(self.other)
        self.assertEqual(self.client.get(self.url() + '?preview=1').status_code, 302)
        self.as_(self.faculty)
        self.assertEqual(self.client.get(self.staff()).context['rows'][0]['attempts'], [])


class RetentionTests(StaffCase):
    def after(self, days=0):
        return self.exam.delete_on + timedelta(days=days)

    def test_purge_waits_and_respects_holds(self):
        self.finished()
        held = self.finished(self.bob)
        Hold.objects.create(attempt=held, reason='case')
        services.purge(self.after(-1))
        self.assertEqual(Attempt.objects.count(), 2)
        services.purge(self.after())
        self.assertEqual(Attempt.objects.get(), held)
        Hold.objects.all().delete()
        services.purge(self.after())
        self.assertFalse(Attempt.objects.exists())

    def test_media_can_go_first(self):
        self.switch(camera=True)
        self.exam.media_days = 7
        self.exam.save()
        self.start()
        self.upload('camera_clip', WEBM)
        services.purge(self.exam.media_delete_on)
        self.assertFalse(Media.objects.exists())
        self.assertTrue(Attempt.objects.exists())

    def test_deleting_is_guarded(self):
        attempt = self.finished()
        self.as_(self.faculty)
        targets = (self.staff('delete/'), '/assignments/courses/%d/delete/' % self.course.pk,
                   '/assignments/courses/%d/students/%d/delete/' % (self.course.pk, self.alice.pk))
        for address in targets:
            self.assertContains(self.client.get(address), 'exam record')
        Hold.objects.create(attempt=attempt, reason='case')
        for address in targets:
            self.client.post(address, {'confirm': 'yes'})
        self.assertTrue(Attempt.objects.exists())
        self.client.post(self.staff('attempts/%d/action/' % attempt.pk), {'action': 'delete',
                                                                         'confirm': 'yes'})
        self.assertTrue(Attempt.objects.exists())
        Hold.objects.all().delete()
        self.client.post(targets[1], {'confirm': 'yes'})
        self.assertFalse(Exam.objects.exists())

    def test_every_switch_is_explained(self):
        for name, switch in SWITCHES.items():
            self.assertTrue(switch.student_text and switch.help, name)


class DashboardTests(ExamCase):
    def test_students_who_submitted_are_counted_once_and_previews_never(self):
        now = timezone.now()
        for student, number in ((self.alice, 1), (self.alice, 2)):
            Attempt.objects.create(exam=self.exam, student=student, number=number, started_at=now, submitted_at=now)
        Attempt.objects.create(exam=self.exam, student=self.bob, started_at=now)
        Attempt.objects.create(exam=self.exam, preview_by=self.faculty, started_at=now, submitted_at=now)
        self.client.force_login(self.faculty)
        for page in ('/assignments/', '/assignments/courses/%d/' % self.course.pk):
            self.assertContains(self.client.get(page), '1 of 2 submitted')
