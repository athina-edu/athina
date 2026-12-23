import uuid
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.test import Client
from django.utils import timezone

from athina_web.exams import services, vault
from athina_web.exams.models import (Attempt, Consent, Event, Media, Override, Pool, ReferencePhoto)
from athina_web.recorder.models import Identity

from .base import WEBM, ExamCase, jpeg


class SignInTests(ExamCase):
    account = {'id': 7, 'username': 'alice', 'state': 'active', 'email': 'alice@example.edu',
               'confirmed_at': 'x'}

    def sign_in(self, account):
        self.assertContains(self.client.get(self.url('sign-in/')), 'only to\nsign in, so')
        reply = self.client.post(self.url('sign-in/'))
        self.assertEqual(reply.status_code, 302)
        state = parse_qs(urlsplit(reply['Location']).query)['state'][0]
        with mock.patch('athina_web.recorder.signin.fetch_account', return_value=account):
            return self.client.get('/recorder/connect/callback/', {'code': 'c', 'state': state})

    def test_roster_student_gets_in(self):
        self.assertRedirects(self.client.get(self.url()), self.url('sign-in/'))
        self.assertRedirects(self.sign_in(self.account), self.url())
        self.assertContains(self.client.get(self.url()), 'alice@example.edu')

    def test_exam_sign_in_is_not_recorder_consent(self):
        self.sign_in(self.account)
        self.assertIsNone(Identity.objects.get(student=self.alice).notice_accepted_at)

    def test_outsider_is_refused(self):
        reply = self.sign_in({**self.account, 'username': 'mallory', 'email': 'm@x.org'})
        self.assertEqual(reply.status_code, 403)
        self.assertRedirects(self.client.get(self.url()), self.url('sign-in/'))

    def test_wrong_state_is_refused(self):
        self.client.post(self.url('sign-in/'))
        reply = self.client.get('/recorder/connect/callback/', {'code': 'c', 'state': 'wrong'})
        self.assertEqual(reply.status_code, 400)

    def test_calls_need_sign_in(self):
        for name in ('consent', 'prepare', 'begin', 'save', 'events', 'submit'):
            self.assertTrue(self.call(name, status=401, page='x')['signin'])

    def test_student_removed_from_roster_loses_access(self):
        self.enter()
        self.bob.delete(), self.alice.delete()
        self.assertEqual(self.client.get(self.url()).status_code, 302)

    def test_csrf_is_enforced(self):
        strict = Client(enforce_csrf_checks=True)
        reply = strict.post(self.url('api/prepare/'), '{}', content_type='application/json')
        self.assertEqual(reply.status_code, 403)

    def test_unpublished_exam_is_hidden(self):
        self.exam.published = False
        self.exam.save()
        self.assertEqual(self.client.get(self.url()).status_code, 404)
        self.assertEqual(self.client.get(self.url('sign-in/')).status_code, 404)


class ConsentTests(ExamCase):
    def test_nothing_starts_without_consent(self):
        self.enter()
        self.call('prepare', status=403)
        self.assertFalse(Attempt.objects.exists())

    def test_continuing_is_agreeing(self):
        self.enter()
        page = self.client.get(self.url())
        self.assertContains(page, 'By continuing, you agree to follow all of the above.')
        for gone in ('type="checkbox"', 'I do not agree'):
            self.assertNotContains(page, gone)
        self.agree()
        self.call('prepare')
        self.assertEqual(Consent.objects.count(), 1)

    def test_scripts_are_versioned(self):
        # An old cached script on a new page leaves Continue doing nothing.
        self.enter()
        page = self.client.get(self.url()).content.decode()
        for name in ('exam.js', 'exam.css'):
            self.assertRegex(page, r'athinaweb/exams/%s\?v=[0-9a-f]{12}"' % name)

    def test_changed_conditions_ask_again(self):
        self.enter()
        self.agree()
        old = Consent.objects.get().version
        self.switch(camera=True)
        self.call('prepare', status=403)
        self.call('consent', {'version': old}, status=409)
        self.agree()
        self.call('prepare')
        self.assertIn('camera is on', Consent.objects.first().text)

    def test_notice_lists_only_what_is_on(self):
        _, text = services.notice(self.exam, self.exam.switches_for())
        self.assertNotIn('camera', text.lower())
        self.switch(log_focus=True)
        _, text = services.notice(self.exam, self.exam.switches_for())
        self.assertIn('Switching to another tab', text)


class TakingTests(ExamCase):
    def test_full_run_is_scored(self):
        paper = self.start()
        sent = self.choose(paper, **{'One plus one?': ['2'], 'Even?': ['4', '2'],
                                     'Sky is blue': ['False']})
        self.call('save', {'answers': sent})
        self.call('submit', {'answers': sent})
        self.attempt.refresh_from_db()
        graded = services.grade(self.attempt)
        self.assertEqual((graded['total'], graded['possible']), (2, 3))

    def test_page_never_learns_the_answers(self):
        self.enter()
        self.agree()
        self.page = self.call('prepare')['page']
        reply = self.client.post(self.url('api/begin/'), '{}', content_type='application/json',
                                 headers={'X-Exam-Page': self.page})
        self.assertNotIn(b'correct', reply.content)
        for question in reply.json()['questions']:
            self.assertEqual(set(question), {'n', 'kind', 'text', 'points', 'image', 'alt',
                                             'options', 'chosen'})

    def test_order_differs_but_survives_reload(self):
        orders = set()
        for _ in range(12):
            layout = services.build_layout(self.exam)
            orders.add(str(layout))
        self.assertGreater(len(orders), 1)
        first = self.start()
        self.page = self.call('prepare')['page']
        self.assertEqual(self.call('begin')['questions'], first)

    def test_true_false_is_not_shuffled(self):
        for _ in range(10):
            entry = next(e for e in services.build_layout(self.exam) if e['q'] == self.q3.pk)
            self.assertEqual(entry['o'], [1, 2])

    def test_pool_draws(self):
        pool = Pool.objects.create(exam=self.exam, name='P', draw=2)
        extra = {self.question('P%d' % i, ['a', 'b'], [1], pool=pool).pk for i in range(6)}
        seen = set()
        for _ in range(30):
            drawn = {e['q'] for e in services.build_layout(self.exam)} & extra
            self.assertEqual(len(drawn), 2)
            seen |= drawn
        self.assertEqual(seen, extra)

    def test_second_window_takes_over(self):
        paper = self.start()
        old = self.page
        self.page = self.call('prepare')['page']
        self.call('save', {'answers': {}}, status=409, page=old)
        self.call('save', {'answers': {'0': [0]}})
        self.assertTrue(self.attempt.events.filter(kind='other_page').exists())
        self.assertEqual(Attempt.objects.count(), 1)
        self.assertEqual(len(paper), 3)

    def test_other_students_page_token_is_useless(self):
        self.start()
        stolen = self.page
        self.enter(self.bob)
        self.call('save', {'answers': {'0': [0]}}, status=409, page=stolen)

    def test_bad_answers_are_refused(self):
        paper = self.start()
        single = next(q['n'] for q in paper if q['kind'] == 'single')
        for bad in ({'99': [0]}, {'x': [0]}, {'0': [77]}, {'0': [-1]}, {'0': ['0']}, {'0': 3},
                    {'0': [True]}, {str(single): [0, 1]}, {'-1': [0]}):
            self.call('save', {'answers': bad}, status=400)
        self.assertFalse(self.attempt.answers.exists())
        self.client.post(self.url('api/save/'), 'not json', content_type='application/json')

    def test_time_is_enforced(self):
        self.start()
        self.call('save', {'answers': {'0': [0]}})
        self.later(minutes=61)
        self.call('save', {'answers': {'0': [1]}}, status=410)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.submitted_at, self.attempt.deadline)
        self.assertEqual(self.attempt.answers.get().chosen, [self.attempt.layout[0]['o'][0]])
        late = self.attempt.events.get(kind='late_answers')
        self.assertEqual(late.detail, {'answers': {'1': 'B'}})

    def test_last_save_has_a_little_grace(self):
        self.start()
        self.later(minutes=60, seconds=5)
        self.call('submit', {'answers': {'0': [0]}})
        self.assertTrue(self.attempt.events.filter(kind='auto_submitted').exists())

    def test_extra_time_counts_at_once(self):
        self.start()
        self.later(minutes=70)
        Override.objects.create(exam=self.exam, student=self.alice, extra_minutes=30)
        state = self.call('save', {'answers': {'0': [0]}})
        self.assertAlmostEqual(state['remaining_ms'] / 60000, 20, delta=0.1)

    def test_extra_time_extends_closing_time(self):
        self.exam.closes_at = timezone.now() + timedelta(minutes=10)
        self.exam.save()
        Override.objects.create(exam=self.exam, student=self.alice, extra_minutes=30)
        self.start()
        left = (self.attempt.deadline - timezone.now()).total_seconds() / 60
        self.assertAlmostEqual(left, 40, delta=0.1)

    def test_closing_time_cuts_a_late_start(self):
        self.exam.closes_at = timezone.now() + timedelta(minutes=10)
        self.exam.save()
        self.start()
        self.assertEqual(self.attempt.deadline, self.exam.closes_at)

    def test_window_and_attempt_limits(self):
        paper = self.start()
        self.assertEqual(len(paper), 3)
        self.call('submit', {'answers': {}})
        self.call('prepare', status=403)
        self.assertContains(self.client.get(self.url()), 'no attempts left')
        Override.objects.create(exam=self.exam, student=self.alice, extra_attempts=1)
        self.call('prepare')
        self.assertEqual(Attempt.objects.latest('pk').number, 2)
        self.exam.closes_at = timezone.now() - timedelta(minutes=1)
        self.exam.save()
        self.enter(self.bob)
        self.agree()
        self.call('prepare', status=403)
        Override.objects.create(exam=self.exam, student=self.bob,
                                closes_at=timezone.now() + timedelta(hours=1))
        self.call('prepare')

    def test_cannot_begin_after_closing(self):
        self.enter()
        self.agree()
        self.page = self.call('prepare')['page']
        self.exam.closes_at = timezone.now() - timedelta(seconds=1)
        self.exam.save()
        self.call('begin', status=403)

    def test_double_submit_is_harmless(self):
        self.start()
        self.call('submit', {'answers': {}})
        self.call('submit', {'answers': {'0': [0]}}, status=410)
        self.assertEqual(self.attempt.events.filter(kind='submitted').count(), 1)

    def test_results_only_when_released(self):
        self.start()
        self.call('submit', {'answers': {}})
        self.assertEqual(self.client.get(self.url('results/')).status_code, 404)
        self.exam.results_released = True
        self.exam.save()
        page = self.client.get(self.url('results/'))
        self.assertContains(page, '0 of 3')
        self.assertNotContains(page, 'One plus one?')
        self.exam.show_answers = True
        self.exam.save()
        self.assertContains(self.client.get(self.url('results/')), '(correct)')

    def test_exam_page_loads_nothing_external(self):
        self.enter()
        reply = self.client.get(self.url())
        self.assertIn("default-src 'none'", reply['Content-Security-Policy'])
        self.assertIn('microphone=()', reply['Permissions-Policy'])
        self.assertNotRegex(reply.content.decode(), r'(src|href)="https?://')


class SafeExamBrowserTests(ExamCase):
    key = 'ab' * 32

    def setUp(self):
        self.exam.seb_config_key = self.key
        self.switch(seb=True)
        self.enter()

    def test_other_browsers_are_refused(self):
        self.agree()
        self.call('prepare', status=403)
        self.call('seb', {'url': 'http://testserver' + self.url(), 'hash': 'ff' * 32}, status=403)

    def test_header(self):
        self.agree()
        address = 'http://testserver' + self.url('api/prepare/')
        self.call('prepare', **{'X-SafeExamBrowser-ConfigKeyHash': self.seb_hash(address, self.key)})

    def test_script_interface(self):
        self.agree()
        address = 'http://testserver' + self.url()
        self.call('seb', {'url': address, 'hash': self.seb_hash(address, self.key)})
        self.call('prepare')
        self.exam.seb_config_key = 'cd' * 32  # changing the key invalidates it
        self.exam.save()
        self.call('prepare', status=403)

    def test_hash_for_another_page_is_refused(self):
        address = 'http://testserver/exams/take/%s/' % uuid.uuid4()
        self.call('seb', {'url': address, 'hash': self.seb_hash(address, self.key)}, status=403)


class EventTests(ExamCase):
    def setUp(self):
        self.switch(log_focus=True, log_mouse=True)
        self.start()

    def send(self, *events, **fields):
        return self.call('events', {'events': list(events), **fields})

    def test_duration_updates_one_event(self):
        event = self.event('focus_lost', age=2000, duration_ms=2000)
        self.send(event)
        self.send({**event, 'duration_ms': 40000})
        stored = Event.objects.get(kind='focus_lost')
        self.assertEqual((stored.duration_ms, stored.severity), (40000, 'high'))

    def test_kinds_that_are_switched_off_are_dropped(self):
        self.send(self.event('looking_away'), self.event('paste_blocked'))
        self.assertFalse(Event.objects.filter(kind__in=['looking_away', 'paste_blocked']).exists())

    def test_server_kinds_and_junk_are_refused(self):
        for bad in ({'kind': 'submitted'}, {'kind': 'nope'}, 'x', self.event('focus_lost', uid='x')):
            self.call('events', {'events': [bad]}, status=400)

    def test_details_are_filtered(self):
        self.send(self.event('focus_lost', detail={'reason': 'a\x00b' * 90, 'direction': 'sideways',
                                                   'evil': '<b>', 'count': 'x'}))
        detail = Event.objects.get(kind='focus_lost').detail
        self.assertEqual(list(detail), ['reason'])
        self.assertEqual(len(detail['reason']), 80)

    def test_times_cannot_precede_the_attempt(self):
        self.send(self.event('focus_lost', age=10 ** 12))
        self.assertGreaterEqual(Event.objects.get(kind='focus_lost').at, self.attempt.created_at)
        self.send(self.event('focus_lost', age='NaN', duration_ms=-5))

    def test_answer_after_absence(self):
        self.later(minutes=1)
        self.send(self.event('focus_lost', age=10000, duration_ms=9000))
        self.call('save', {'answers': {'0': [0]}})
        self.call('save', {'answers': {'1': [0]}})
        flag = Event.objects.get(kind='answer_after_absence')
        self.assertEqual(flag.detail, {'question': 1, 'away_seconds': 9})

    def test_no_flag_for_an_answer_much_later(self):
        self.send(self.event('focus_lost', age=60000, duration_ms=9000))
        self.call('save', {'answers': {'0': [0]}})
        self.assertFalse(Event.objects.filter(kind='answer_after_absence').exists())

    def test_silence_is_logged(self):
        self.later(minutes=5)
        self.send()
        self.assertAlmostEqual(Event.objects.get(kind='connection_gap').duration_ms, 300000,
                               delta=5000)

    def test_pointer_trace(self):
        self.send(trace=[[1.5, 20, 30.5, 0], [2, 21, 31, 1], ['x', 1, 1, 1], [1]])
        self.assertEqual(self.attempt.traces.get().points, [[1, 20, 30, 0], [2, 21, 31, 1]])

    def test_event_flood_is_capped(self):
        with mock.patch('athina_web.exams.student_views.MAX_EVENTS', 5):
            self.send(*[self.event('focus_lost') for _ in range(50)])
        self.assertLessEqual(self.attempt.events.count(), 5)


class MediaTests(ExamCase):
    def setUp(self):
        self.switch(camera=True, id_snapshots=True)
        self.enter()
        self.agree()
        self.page = self.call('prepare')['page']

    def begin(self):
        self.upload('id_start', jpeg())
        self.call('begin')
        self.attempt = Attempt.objects.latest('pk')

    def test_photo_is_required_first(self):
        self.call('begin', status=403)
        self.begin()

    def test_files_are_encrypted_and_deleted_with_the_attempt(self):
        self.begin()
        self.upload('camera_clip', WEBM)
        clip = Media.objects.get(kind='camera_clip')
        path = vault._path(clip.file)
        with open(path, 'rb') as handle:
            self.assertNotIn(WEBM[:4], handle.read())
        self.assertEqual(vault.load(clip.file), WEBM)
        self.assertTrue(services.delete_attempt(self.attempt))
        with self.assertRaises(FileNotFoundError):
            vault.load(clip.file)

    def test_moved_file_does_not_decrypt(self):
        import shutil

        from cryptography.exceptions import InvalidTag
        one, two = vault.store(b'one'), vault.store(b'two')
        shutil.copy(vault._path(one), vault._path(two))
        with self.assertRaises(InvalidTag):
            vault.load(two)
        with self.assertRaises(ValueError):
            vault.load('../../etc/passwd')

    def test_unwanted_and_fake_files_are_refused(self):
        self.begin()
        self.upload('screen_clip', WEBM, status=400)     # screen share is off
        self.upload('camera_clip', b'<html>' * 9, status=400)
        self.upload('id_random', b'\xff\xd8 not a picture', status=400)
        self.upload('nonsense', jpeg(), status=400)

    def test_retry_is_stored_once(self):
        self.begin()
        uid = str(uuid.uuid4())
        self.upload('camera_clip', WEBM, uid=uid)
        self.upload('camera_clip', WEBM, uid=uid)
        self.assertEqual(Media.objects.filter(kind='camera_clip').count(), 1)

    def test_storage_limit(self):
        self.begin()
        with mock.patch('athina_web.exams.services.MAX_ATTEMPT_BYTES', 100):
            self.upload('camera_clip', WEBM, status=413)

    def test_last_clips_arrive_after_submitting_but_not_forever(self):
        self.begin()
        self.call('submit', {'answers': {}})
        self.upload('camera_clip', WEBM)
        self.attempt.refresh_from_db()
        self.attempt.submitted_at -= timedelta(minutes=5)
        self.attempt.save()
        self.upload('camera_clip', WEBM, status=410)

    def test_face_checks_run_when_ticked(self):
        self.switch(check_snapshots=True, face_match=True)
        self.agree()
        ReferencePhoto.objects.create(student=self.alice, file=vault.store(jpeg()))
        self.page = self.call('prepare')['page']
        with mock.patch('athina_web.exams.faces.available', return_value=True), \
                mock.patch('athina_web.exams.faces.inspect',
                           return_value={'faces': 2, 'problem': '2 faces found'}), \
                mock.patch('athina_web.exams.faces.compare', return_value=0.1):
            self.upload('id_start', jpeg())
        self.assertEqual(set(Event.objects.values_list('kind', flat=True)),
                         {'snapshot_problem', 'face_mismatch'})

    def test_broken_face_check_does_not_stop_the_exam(self):
        self.switch(check_snapshots=True)
        self.agree()
        self.page = self.call('prepare')['page']
        with mock.patch('athina_web.exams.faces.available', side_effect=RuntimeError), \
                self.assertLogs('athina_web.exams', 'ERROR'):
            self.upload('id_start', jpeg())
        self.call('begin')
