import json
import uuid
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from athina_web.accounts.models import UserProfile
from athina_web.assignments.models import Assignment, Course, Student
from athina_web.recorder import protocol
from athina_web.recorder.models import GitLabApp, RecorderSettings, UploadToken
from athina_web.recorder.services import digest

T0 = 1_800_000_000_000


class Script:
    """Builds a valid event stream the way the extension would."""

    def __init__(self, t=T0):
        self.events, self.t, self.docs = [], t, {}

    def add(self, k, wait=1000, **fields):
        self.t += wait
        self.events.append({'q': len(self.events), 't': self.t, 'k': k, **fields})
        return self

    def start(self, paste=True):
        return self.add('start', v='0.1.0', vs='1.145.0', os='linux x64', paste=paste)

    def snap(self, f='q1.sql', x='', why='first'):
        self.docs[f] = x
        return self.add('snap', f=f, x=x, why=why)

    def insert(self, text, f='q1.sql', o='auto', at=None, a=True, w=True, wait=1000, delete=0):
        doc = self.docs.get(f, '')
        at = len(doc) if at is None else at
        self.docs[f] = doc[:at] + text + doc[at + delete:]
        return self.add('edit', wait, f=f, c=[[at, delete, text]], o=o, a=a, w=w)

    def type(self, text, f='q1.sql', waits=(90, 210, 130, 400, 70, 160, 250)):
        for i, char in enumerate(text):
            self.insert(char, f, 'type', wait=waits[i % len(waits)])
        return self

    def session(self, received=None):
        return {'uuid': str(uuid.uuid4()), 'events': self.events,
                'chunks': [(0, received or self.t + 1000)]}


class RecorderCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.faculty = User.objects.create_user('prof', password='pw')
        cls.faculty.profile.gitlab_url = 'gitlab.example.edu'
        cls.faculty.profile.save()
        cls.ta = User.objects.create_user('ta', password='pw')
        cls.ta.profile.role = UserProfile.ROLE_TA
        cls.ta.profile.save()
        cls.ta.profile.managed_by.add(cls.faculty)
        cls.outsider = User.objects.create_user('other', password='pw')
        GitLabApp.objects.create(owner=cls.faculty, client_id='cid', client_secret='sec')
        cls.course = Course.objects.create(name='CSCI 330', owner=cls.faculty.pk)
        cls.assignment = Assignment.objects.create(name='SQL 1', course=cls.course,
                                                   owner=cls.faculty.pk,
                                                   absolute_path='athina_files/none/SQL 1')
        cls.config = RecorderSettings.objects.create(
            assignment=cls.assignment, enabled=True, origin='https://athina.example.edu',
            final_grades_on=timezone.localdate() + timedelta(days=60))
        cls.student = Student.objects.create(course=cls.course, email='alice@example.edu')
        cls.bob = Student.objects.create(course=cls.course, email='bob@example.edu')

    def key(self, student=None, **fields):
        secret = UploadToken.new_secret()
        UploadToken.objects.create(student=student or self.student, token_hash=digest(secret),
                                   **{'expires_at': timezone.now() + timedelta(days=1), **fields})
        return secret

    def call(self, name, body, key=None, **extra):
        headers = {'Authorization': 'Bearer ' + key} if key else {}
        return self.client.post('/recorder/api/%s/' % name,
                                body if isinstance(body, (str, bytes)) else json.dumps(body),
                                content_type='application/json', headers={**headers, **extra})

    def batch(self, events, session=None, first=0, prev=None, config=None):
        session = session or str(uuid.uuid4())
        lines = [e if isinstance(e, str) else json.dumps(e) for e in events]
        value = prev or protocol.genesis(session)
        for line in lines:
            value = protocol.advance(value, line)
        return {'assignment': str((config or self.config).public_id), 'session': session,
                'first': first, 'last': value, 'events': lines}

    def upload(self, script, student=None, key=None):
        reply = self.call('events', self.batch(script.events), key or self.key(student))
        self.assertEqual(reply.status_code, 200, reply.content)
        return reply
