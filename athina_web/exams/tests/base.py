import hashlib
import io
import json
import shutil
import tempfile
import uuid
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from athina_web.accounts.models import UserProfile
from athina_web.assignments.models import Course, Student
from athina_web.exams.models import Attempt, Exam, Question
from athina_web.exams.signin import SIGNED_IN
from athina_web.exams.switches import SWITCHES
from athina_web.recorder.models import GitLabApp

WEBM = b'\x1a\x45\xdf\xa3' + b'0' * 500


def jpeg(colour=(120, 130, 140), size=(320, 240)):
    from PIL import Image
    buffer = io.BytesIO()
    Image.new('RGB', size, colour).save(buffer, 'JPEG')
    return buffer.getvalue()


@override_settings(SECURE_SSL_REDIRECT=False)
class ExamCase(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.media_root = tempfile.mkdtemp()
        cls._media = override_settings(EXAM_MEDIA_ROOT=cls.media_root)
        cls._media.enable()
        cls.addClassCleanup(shutil.rmtree, cls.media_root, True)
        cls.addClassCleanup(cls._media.disable)

    @classmethod
    def setUpTestData(cls):
        cls.faculty = User.objects.create_user('prof', password='pw')
        cls.faculty.profile.gitlab_url = 'gitlab.example.edu'
        cls.faculty.profile.save()
        cls.ta = User.objects.create_user('ta', password='pw')
        cls.ta.profile.role = UserProfile.ROLE_TA
        cls.ta.profile.save()
        cls.ta.profile.managed_by.add(cls.faculty)
        cls.other = User.objects.create_user('other', password='pw')
        cls.admin = User.objects.create_superuser('root', password='pw')
        GitLabApp.objects.create(owner=cls.faculty, client_id='cid', client_secret='sec')
        cls.course = Course.objects.create(name='CSCI 330', owner=cls.faculty.pk)
        cls.alice = Student.objects.create(course=cls.course, email='alice@example.edu')
        cls.bob = Student.objects.create(course=cls.course, email='bob@example.edu')
        now = timezone.now()
        cls.exam = Exam.objects.create(
            course=cls.course, name='Midterm', published=True, opens_at=now - timedelta(hours=1),
            closes_at=now + timedelta(hours=3), duration_minutes=60,
            final_grades_on=timezone.localdate() + timedelta(days=30),
            switches=dict.fromkeys(SWITCHES, False))
        cls.q1 = cls.question('One plus one?', ['2', '3', '4'], [1])
        cls.q2 = cls.question('Even?', ['2', '3', '4'], [1, 3], kind='multiple')
        cls.q3 = cls.question('Sky is blue', ['True', 'False'], [1], kind='truefalse')

    @classmethod
    def question(cls, text, options, right, **fields):
        return Question.objects.create(
            exam=cls.exam, text=text, position=Question.objects.count() + 1,
            options=[{'id': i, 'text': o, 'correct': i in right} for i, o in enumerate(options, 1)],
            **fields)

    def switch(self, **on):
        self.exam.switches = {**self.exam.switches, **on}
        self.exam.save()

    def enter(self, student=None):
        """Sign in as a student, the way the GitLab callback leaves the session."""
        student = student or self.alice
        session = self.client.session
        session[SIGNED_IN] = {str(self.course.pk): [student.pk, int(timezone.now().timestamp())]}
        session.save()
        self.page = ''

    def url(self, path=''):
        return '/exams/take/%s/%s' % (self.exam.public_id, path)

    def call(self, name, body=None, status=200, page=None, client=None, **extra):
        reply = (client or self.client).post(
            self.url('api/%s/' % name), json.dumps(body or {}), content_type='application/json',
            headers={'X-Exam-Page': self.page if page is None else page, **extra})
        self.assertEqual(reply.status_code, status, reply.content)
        return reply.json()

    def agree(self):
        version = self.client.get(self.url()).context['config']['version']
        self.call('consent', {'version': version, 'accepted': True})

    def start(self, student=None):
        self.enter(student)
        self.agree()
        self.page = self.call('prepare')['page']
        data = self.call('begin')
        self.attempt = Attempt.objects.latest('pk')
        return data['questions']

    def choose(self, paper, **wanted):
        """{'One plus one?': ['2']} -> what the page would send."""
        by_text = {q['text']: q for q in paper}
        return {str(by_text[t]['n']): [by_text[t]['options'].index(o) for o in options]
                for t, options in wanted.items()}

    def event(self, kind, **fields):
        return {'uid': str(uuid.uuid4()), 'kind': kind, 'age': 0, **fields}

    def upload(self, kind, data, status=200, **fields):
        body = {'uid': str(uuid.uuid4()), 'kind': kind, 'file': io.BytesIO(data), **fields}
        reply = self.client.post(self.url('api/media/'), body, headers={'X-Exam-Page': self.page})
        self.assertEqual(reply.status_code, status, reply.content)
        return reply

    def later(self, **delta):
        """Move the attempt into the past instead of waiting."""
        shift = timedelta(**delta)
        for name in ('created_at', 'started_at', 'last_seen'):
            setattr(self.attempt, name, getattr(self.attempt, name) - shift)
        self.attempt.save()

    @staticmethod
    def seb_hash(url, key):
        return hashlib.sha256((url + key).encode()).hexdigest()
