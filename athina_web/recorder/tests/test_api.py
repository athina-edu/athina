import json
import uuid
import zlib
from datetime import timedelta
from importlib import import_module

from django.apps import apps
from django.utils import timezone

from athina_web.assignments.models import Assignment, Course, Student
from athina_web.recorder import protocol
from athina_web.recorder.models import AIStatement, Chunk, RecorderSettings, Session
from athina_web.recorder.services import load_session

from .base import RecorderCase, Script


class UploadTests(RecorderCase):
    def events(self):
        return Script().start().snap().type('select 1;').events

    def test_stores_and_continues_a_chain(self):
        key, events = self.key(), self.events()
        first = self.batch(events[:4])
        self.assertEqual(self.call('events', first, key).status_code, 200)
        rest = self.batch(events[4:], first['session'], 4, first['last'])
        reply = self.call('events', rest, key)
        self.assertEqual(reply.json(), {'next': len(events), 'hash': rest['last']})
        self.assertEqual(Session.objects.get().student, self.student)

    def test_extension_lists_are_not_kept(self):
        mine = [['github.copilot', '1.0', True]]
        script = Script().start().add('exts', list=mine).snap()
        body = self.batch(script.events)
        reply = self.call('events', body, self.key())
        self.assertEqual(reply.json(), {'next': 3, 'hash': body['last']})  # old versions keep working
        events, _ = load_session(Session.objects.get())
        self.assertEqual([(e['q'], e['k']) for e in events], [(0, 'start'), (1, 'exts'), (2, 'snap')])
        self.assertNotIn('copilot', str(events))
        # What was stored before this was changed.
        chunk = Chunk.objects.get()
        chunk.events = zlib.compress('\n'.join(map(json.dumps, script.events)).encode())
        chunk.save()
        import_module('athina_web.recorder.migrations.0005_forget_extensions').forget(apps, None)
        self.assertEqual(load_session(Session.objects.get())[0], events)

    def test_needs_a_valid_key(self):
        body = self.batch(self.events())
        expired = self.key(expires_at=timezone.now() - timedelta(seconds=1))
        for key in (None, 'athrec_guess', 'x', expired, self.key(revoked=True)):
            self.assertEqual(self.call('events', body, key).status_code, 401)
        self.assertFalse(Session.objects.exists())

    def test_cannot_touch_another_students_session(self):
        events = self.events()
        first = self.batch(events[:4])
        self.call('events', first, self.key())
        rest = self.batch(events[4:], first['session'], 4, first['last'])
        self.assertEqual(self.call('events', rest, self.key(self.bob)).status_code, 403)
        self.assertEqual(Session.objects.get().next_seq, 4)

    def test_cannot_write_to_another_course(self):
        course = Course.objects.create(name='Other', owner=self.faculty.pk)
        other = Assignment.objects.create(name='Other A', course=course, owner=self.faculty.pk)
        config = RecorderSettings.objects.create(assignment=other, enabled=True,
                                                 final_grades_on=self.config.final_grades_on)
        reply = self.call('events', self.batch(self.events(), config=config), self.key())
        self.assertEqual(reply.status_code, 403)

    def test_off_or_after_final_grades(self):
        key, body = self.key(), self.batch(self.events())
        RecorderSettings.objects.update(enabled=False)
        self.assertEqual(self.call('events', body, key).status_code, 403)
        RecorderSettings.objects.update(
            enabled=True, final_grades_on=timezone.localdate() - timedelta(days=2))
        self.assertEqual(self.call('events', body, key).status_code, 403)

    def test_history_cannot_be_rewritten(self):
        key, events = self.key(), self.events()
        first = self.batch(events)
        self.call('events', first, key)
        self.assertEqual(self.call('events', first, key).status_code, 409)       # replay
        more = dict(events[-1], q=len(events))
        broken = self.batch([more], first['session'], len(events), 'f' * 64)
        self.assertEqual(self.call('events', broken, key).status_code, 409)      # wrong chain
        self.assertEqual(Chunk.objects.count(), 1)

    def test_rejects_malformed_events(self):
        good = {'q': 1, 't': 5, 'k': 'focus', 'on': True}
        edit = {'q': 1, 't': 5, 'k': 'edit', 'f': 'a.sql', 'c': [[0, 0, 'x']], 'o': 'type',
                'a': True, 'w': True}
        bad = [
            dict(good, k='exec'), dict(good, k=['focus']), dict(good, extra=1), dict(good, on=1),
            dict(good, t=-1), dict(good, t=1.5), dict(good, t=True), dict(good, q=7),
            {'q': 1, 't': 5, 'k': 'focus'}, [], 'text"', None,
            dict(edit, f='../../etc/passwd'), dict(edit, f='/etc/passwd'), dict(edit, f='a\x00b'),
            dict(edit, f='a\\b'), dict(edit, c=[[0, 0]]), dict(edit, c=[[-1, 0, 'x']]),
            dict(edit, c=[]), dict(edit, o='<script>'),
            dict(edit, c=[[0, 0, 'x' * (protocol.MAX_TEXT + 1)]]),
            '{"q":1,"t":NaN,"k":"hb"}', '{"q":1,"q":1,"t":5,"k":"hb"}', '[' * 5000,
            '{"q":1,"t":5,\n"k":"hb"}',
        ]
        key, start = self.key(), Script().start().events[0]
        for event in bad:
            line = event if isinstance(event, str) else json.dumps(event)
            reply = self.call('events', self.batch([start, line]), key)
            self.assertEqual(reply.status_code, 422, line[:80])
        self.assertFalse(Session.objects.exists())
        self.assertEqual(self.call('events', self.batch([start, good]), key).status_code, 200)

    def test_rejects_malformed_bodies(self):
        key, good = self.key(), self.batch(self.events())
        for body in ('', 'nonsense', '[]', b'\xff\xfe', dict(good, extra=1),
                     dict(good, session='x'), dict(good, session=['a']), dict(good, first='0'),
                     dict(good, first=-1), dict(good, events={}), dict(good, events=[]),
                     dict(good, assignment="' OR 1=1 --")):
            self.assertIn(self.call('events', body, key).status_code, (413, 422), str(body)[:60])
        self.assertEqual(self.client.get('/recorder/api/events/').status_code, 405)

    def test_size_limits(self):
        key = self.key()
        self.assertEqual(self.call('events', ' ' * (protocol.MAX_BODY + 1), key).status_code, 413)
        self.assertEqual(self.call('events', '{}', key, **{'Content-Encoding': 'gzip'}).status_code,
                         415)
        self.upload(Script().start(), key=key)
        Session.objects.update(bytes_stored=protocol.MAX_STUDENT_BYTES)
        self.assertEqual(self.call('events', self.batch(self.events()), key).status_code, 507)

    def test_rate_limit(self):
        key, body = self.key(), {'assignment': str(self.config.public_id)}
        codes = [self.call('status', body, key).status_code for _ in range(121)]
        self.assertEqual((codes[119], codes[120]), (200, 429))

    def test_sql_text_is_only_data(self):
        nasty = "'); DROP TABLE recorder_session; -- \\ \" %s {} \u2028 😀 \x00"
        self.upload(Script().start().snap(x=nasty))
        self.assertEqual(Session.objects.count(), 1)

    def test_ai_statement(self):
        key, body = self.key(), {'assignment': str(self.config.public_id)}
        self.assertEqual(self.call('ai-statement', dict(body, choice='x'), key).status_code, 422)
        self.assertEqual(self.call('ai-statement', dict(body, choice='asked'), key).status_code, 200)
        self.assertEqual(AIStatement.objects.get().choice, 'asked')
        self.assertEqual(self.call('status', body, key).json()['ai_statement'], 'asked')

    def test_removed_student_loses_access(self):
        student = Student.objects.create(course=self.course, email='gone@example.edu')
        key = self.key(student)
        student.delete()
        self.assertEqual(self.call('events', self.batch(self.events()), key).status_code, 401)

    def test_session_must_begin_with_start(self):
        reply = self.call('events', self.batch([{'q': 0, 't': 1, 'k': 'hb'}],
                                               str(uuid.uuid4())), self.key())
        self.assertEqual(reply.status_code, 422)
