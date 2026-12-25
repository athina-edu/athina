import hashlib
import re
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.utils import timezone

from athina_web.assignments.models import Student
from athina_web.recorder.models import (ConnectCode, GitLabApp, Identity, RecorderSettings,
                                        UploadToken)

from .base import RecorderCase

VERIFIER = 'v' * 64
CHALLENGE = hashlib.sha256(VERIFIER.encode()).hexdigest()


class Reply:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return self.data


class SignInTests(RecorderCase):
    def query(self):
        return {'a': str(self.config.public_id), 'c': CHALLENGE}

    def sign_in(self, account, state=None, token_status=200):
        reply = self.client.post('/recorder/connect/', {**self.query(), 'agree': 'yes'})
        self.assertEqual(reply.status_code, 302)
        target = urlparse(reply['Location'])
        self.assertEqual(target.netloc, 'gitlab.example.edu')
        sent = parse_qs(target.query)
        self.assertEqual(sent['scope'], ['read_user'])
        with mock.patch('athina_web.recorder.signin.requests') as http:
            http.RequestException = OSError
            http.post.return_value = Reply({'access_token': 'gl'}, token_status)
            http.get.return_value = Reply(account)
            done = self.client.get('/recorder/connect/callback/',
                                   {'code': 'abc', 'state': state or sent['state'][0]})
            self.http = http
        return done

    def account(self, **fields):
        return {'id': 7, 'username': 'alice', 'state': 'active', 'email': 'alice@example.edu',
                'confirmed_at': '2026-01-01', **fields}

    def code(self, reply):
        self.assertEqual(reply.status_code, 200, reply.content)
        return re.search(r'connect\?code=([\w-]+)', reply.content.decode()).group(1)

    def exchange(self, code, verifier=VERIFIER):
        return self.call('token', {'code': code, 'verifier': verifier})

    def test_full_sign_in(self):
        reply = self.exchange(self.code(self.sign_in(self.account())))
        key = reply.json()['token']
        status = self.call('status', {'assignment': str(self.config.public_id)}, key)
        self.assertTrue(status.json()['recording'])
        identity = Identity.objects.get()
        self.assertEqual((identity.student, identity.gitlab_user_id, identity.email_matches),
                         (self.student, 7, True))
        self.assertNotIn(key, str(UploadToken.objects.values()))  # only its hash is stored

    def test_stranger_is_refused(self):
        reply = self.sign_in(self.account(id=9, username='mallory', email='m@evil.example'))
        self.assertEqual(reply.status_code, 403)
        self.assertFalse(Identity.objects.exists() or ConnectCode.objects.exists())

    def test_unconfirmed_email_proves_nothing(self):
        reply = self.sign_in(self.account(username='mallory', confirmed_at=None))
        self.assertEqual(reply.status_code, 403)

    def test_matches_confirmed_email_when_username_differs(self):
        self.code(self.sign_in(self.account(username='alice-w')))
        self.assertEqual(Identity.objects.get().student, self.student)

    def test_account_is_pinned_by_id(self):
        self.code(self.sign_in(self.account()))
        # Alice renames herself: still Alice.
        self.code(self.sign_in(self.account(username='renamed', email='new@example.edu')))
        # Someone else takes the freed username: refused.
        reply = self.sign_in(self.account(id=8, email='x@example.edu'))
        self.assertEqual(reply.status_code, 403)
        self.assertEqual(Identity.objects.get().gitlab_user_id, 7)

    def test_student_of_another_course_is_refused(self):
        self.student.delete()
        self.assertEqual(self.sign_in(self.account()).status_code, 403)
        self.assertFalse(Student.objects.filter(email='alice@example.edu').exists())

    def test_blocked_account(self):
        self.assertEqual(self.sign_in(self.account(state='blocked')).status_code, 403)

    def test_state_must_match_and_is_single_use(self):
        self.assertEqual(self.sign_in(self.account(), state='wrong').status_code, 400)
        reply = self.client.get('/recorder/connect/callback/', {'code': 'abc', 'state': ''})
        self.assertEqual(reply.status_code, 400)

    def test_gitlab_refusal(self):
        self.assertEqual(self.sign_in(self.account(), token_status=401).status_code, 403)

    def test_code_is_single_use_bound_and_short_lived(self):
        code = self.code(self.sign_in(self.account()))
        self.assertEqual(self.exchange(code, 'w' * 64).status_code, 403)
        self.assertEqual(self.exchange(code).status_code, 403)  # burnt by the wrong try
        code = self.code(self.sign_in(self.account()))
        self.assertEqual(self.exchange(code).status_code, 200)
        self.assertEqual(self.exchange(code).status_code, 403)
        code = self.code(self.sign_in(self.account()))
        ConnectCode.objects.update(expires_at=timezone.now())
        self.assertEqual(self.exchange(code).status_code, 403)

    def test_notice_must_be_accepted(self):
        page = self.client.get('/recorder/connect/', self.query())
        self.assertContains(page, 'What is recorded')
        self.assertNotIn('script-src', page['Content-Security-Policy'])
        reply = self.client.post('/recorder/connect/', self.query())
        self.assertContains(reply, 'Tick the box')

    def test_bad_or_unavailable(self):
        self.assertEqual(self.client.get('/recorder/connect/', {'a': ''}).status_code, 400)
        self.assertEqual(self.client.get('/recorder/connect/', {'a': '<b>', 'c': 'x'}).status_code,
                         400)
        GitLabApp.objects.all().delete()
        self.assertEqual(self.client.get('/recorder/connect/', self.query()).status_code, 503)
        RecorderSettings.objects.update(enabled=False)
        self.assertEqual(self.client.get('/recorder/connect/', self.query()).status_code, 404)
