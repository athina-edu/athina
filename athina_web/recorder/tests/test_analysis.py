"""Acts out each attack from the original proposal, and honest work beside it."""
from unittest import mock

from django.test import SimpleTestCase

from athina_web.recorder.analysis import analyse, clean_terminal

from .base import Script

ANSWER = """SELECT d.dept_name, COUNT(*) AS n
FROM departments d
JOIN dept_emp e ON e.dept_no = d.dept_no
WHERE e.to_date = '9999-01-01'
GROUP BY d.dept_name
ORDER BY n DESC;
"""


def codes(script, **kwargs):
    sessions = [s.session() for s in (script if isinstance(script, list) else [script])]
    return {f['code']: f['confidence'] for f in analyse(sessions, **kwargs)['flags']}


class AttackTests(SimpleTestCase):
    def begin(self):
        return Script().start().snap()

    def test_paste_from_outside(self):
        self.assertEqual(codes(self.begin().insert(ANSWER, o='paste_out')),
                         {'outside_paste': 'high'})

    def test_paste_claimed_as_internal_is_still_checked(self):
        self.assertEqual(codes(self.begin().insert(ANSWER, o='paste_in')),
                         {'outside_paste': 'high'})

    def test_agent_writes_the_file(self):
        script = self.begin().add('disk', f='q1.sql', x=ANSWER, git=False)
        self.assertEqual(codes(script), {'outside_edit': 'high'})

    def test_agent_edits_in_the_background(self):
        self.assertEqual(codes(self.begin().insert(ANSWER, a=False)),
                         {'background_edit': 'medium'})

    def test_accepted_suggestions(self):
        script = self.begin().add('exts', list=[['github.copilot', '1.0', True]])
        for n in range(3):
            script.insert(ANSWER.replace('dept', 'team%d' % n))
        self.assertEqual(codes(script), {'suggestions': 'medium'})

    def test_file_copied_in_while_closed(self):
        later = Script(t=2_000_000_000_000).start().snap(x=ANSWER, why='offline')
        self.assertEqual(codes([self.begin(), later]), {'offline_change': 'high'})

    def test_code_with_no_history(self):
        self.assertEqual(codes(Script().start().snap(x=ANSWER)), {'no_history': 'high'})

    def test_auto_typer(self):
        script = self.begin().type(ANSWER * 2, waits=(100, 104, 98))
        self.assertEqual(codes(script), {'linear_typing': 'low', 'regular_rhythm': 'low'})

    def test_retyping(self):
        self.assertEqual(codes(self.begin().type(ANSWER * 2)), {'linear_typing': 'low'})

    def test_submitted_version_was_never_recorded(self):
        self.assertEqual(codes(self.begin().type('select 1;'), submitted={'q1.sql': ANSWER}),
                         {'unrecorded_version': 'medium'})


class HonestTests(SimpleTestCase):
    def draft(self):
        script = Script().start().snap()
        for line in ANSWER.splitlines(True):
            script.type(line[:12] + 'xx')
            end = len(script.docs['q1.sql'])
            for n in range(2):
                script.insert('', o='type', at=end - 1 - n, delete=1, wait=300)
            script.type(line[12:])
        return script

    def test_ordinary_work_has_no_flags(self):
        script = self.draft()
        text = script.docs['q1.sql']
        script.add('save', f='q1.sql', sha='0' * 64)
        result = analyse([script.session()], submitted={'q1.sql': text + '\n'})
        self.assertEqual((text, result['flags'], result['coverage']), (ANSWER, [], 'good'))

    def test_moving_own_code(self):
        script = self.draft()
        script.insert('', o='auto', at=0, delete=len(ANSWER)).insert(ANSWER, o='paste_in')
        script.insert(ANSWER, f='q2.sql', o='paste_out')
        self.assertEqual(codes(script), {})

    def test_undo_and_formatting(self):
        script = self.draft()
        script.insert(ANSWER.replace(' ', '\n  '), at=0, delete=len(ANSWER), o='auto')
        script.insert(ANSWER, at=0, delete=len(script.docs['q1.sql']), o='undo')
        self.assertEqual(codes(script), {})

    def test_starter_code_is_not_the_students(self):
        script = Script().start().snap(x=ANSWER)
        self.assertEqual(codes(script, starter=[ANSWER]), {})

    def test_query_developed_in_the_terminal_is_only_low(self):
        script = Script().start().snap().add('cmd', id=1, line='mysql employees')
        script.add('out', id=1, x='mysql> ' + ANSWER.replace('\n', '\r\n    -> '))
        self.assertEqual(codes(script.insert(ANSWER, o='paste_out')), {'terminal_paste': 'low'})

    def test_git_pull_is_named_as_such(self):
        script = Script().start().snap().add('disk', f='q1.sql', x=ANSWER, git=True)
        self.assertEqual(codes(script), {'git_change': 'medium'})

    def test_reverting_to_a_recorded_version(self):
        script = self.draft().add('save', f='q1.sql', sha='0' * 64)
        script.insert('', o='type', at=0, delete=60)
        script.add('disk', f='q1.sql', x=ANSWER, git=False)
        self.assertEqual(codes(script), {})


class DetailTests(SimpleTestCase):
    def test_nothing_recorded_differs_from_no_flags(self):
        self.assertEqual(analyse([])['coverage'], 'none')

    def test_gaps(self):
        script = Script().start(paste=False).snap().add('stop', why='paused')
        result = analyse([script.session(received=script.t + 90_000_000)])
        self.assertEqual(result['coverage'], 'gaps')
        self.assertEqual(len(result['gaps']), 3)

    def test_offsets_after_an_emoji_are_utf16(self):
        script = Script().start().snap(x='\U0001F600ab')
        script.add('edit', f='q1.sql', c=[[2, 1, 'X']], o='type', a=True, w=True)
        self.assertEqual(analyse([script.session()])['files']['q1.sql'], '\U0001F600Xb')

    def test_several_changes_in_one_edit(self):
        script = Script().start().snap(x='a b')
        script.add('edit', f='q1.sql', c=[[0, 1, 'xx'], [2, 1, 'yy']], o='type', a=True, w=True)
        self.assertEqual(analyse([script.session()])['files']['q1.sql'], 'xx yy')

    def test_time_limit_is_reported(self):
        with mock.patch('athina_web.recorder.analysis.MAX_SECONDS', -1):
            result = analyse([Script().start().snap(x=ANSWER).session()])
        self.assertEqual(result['coverage'], 'gaps')
        self.assertIn('too long', result['gaps'][0])

    def test_terminal_cleaning(self):
        self.assertEqual(clean_terminal('\x1b[31mselcet\b\b\b\x1b[0mect\r\n\x1b]0;t\x07'), 'select\n')
