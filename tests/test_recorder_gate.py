"""Holding grades back until there is a coding recording."""
import json
from datetime import datetime, timedelta, timezone
from unittest import mock

from athina import recorder_gate as gate
from athina.gitlab_issues import GitLabIssues
from athina.users import (AssignmentData, Users, load_key_from_assignment_data,
                          update_key_in_assignment_data)
from tests.test_tester_integration import TestProcessStudentAssignment as Base

COMMIT = datetime(2020, 1, 1)


class TestRecorderGate(Base):
    __test__ = True

    def setUp(self):
        super().setUp()
        AssignmentData.delete().execute()
        self.configuration.grade_publish = True
        self.configuration.no_repo = False
        self.e_learning.submit_hold.return_value = 7
        for name, options in (('time', {}), ('_last_subject', {'return_value': 'my work'})):
            patch = mock.patch.object(gate, name, **options)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)
        self.sleep = self.time.sleep

    def tearDown(self):
        super().tearDown()
        AssignmentData.delete().execute()

    def rule(self, days=1, **recorded):
        until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=days)
        update_key_in_assignment_data(1, 1, gate.REQUIRED, json.dumps({
            'setup': 'https://a/setup', 'until': until.isoformat(),
            'students': {n + '@x.edu': {'gitlab': n, 'ok': ok} for n, ok in recorded.items()}}))

    def alice(self, **fields):
        return self._student(**{'secondary_id': 'Alice@x.edu', 'changed_state': True,
                                'force_test': False, 'commit_date': datetime(2019, 1, 1), **fields})

    def grade(self, user_id=900):
        self._tester().process_student_assignment(user_id)
        return Users.get(Users.user_id == user_id)

    def held(self, user_id=900):
        return json.loads(load_key_from_assignment_data(1, 1, gate.HELD + str(user_id)) or 'null')

    def test_no_recording_no_grade_but_an_alert(self):
        self.rule(alice=False)
        self.alice()
        row = self.grade()
        self.assertIsNone(row.last_grade)
        self.e_learning.submit_grade.assert_not_called()
        text = self.e_learning.submit_hold.call_args[0][1]
        self.assertIn('@alice', text)
        self.assertIn('https://a/setup', text)
        # Kept, so the same commit is found again later; the lock must be free.
        self.assertEqual(row.commit_date, datetime(2019, 1, 1))
        self.assertFalse(row.changed_state or row.tester_active)
        self.assertEqual(self.held(), {'commit': str(COMMIT), 'issue': 7, 'forced': False})

    def test_one_alert_per_commit_then_a_comment_on_the_same_issue(self):
        self.rule(alice=False)
        self.alice()
        self.grade()
        self.sleep.reset_mock()
        for _ in range(2):
            Users.update(changed_state=True).execute()
            self.grade()
        self.assertEqual(self.e_learning.submit_hold.call_count, 1)
        self.sleep.assert_not_called()
        self.repository.retrieve_last_commit_date.return_value = datetime(2020, 1, 2)
        Users.update(changed_state=True).execute()
        self.grade()
        self.assertEqual(self.e_learning.submit_hold.call_args[0][2], 7)

    def test_graded_once_the_recording_is_there(self):
        self.rule(alice=False)
        self.alice()
        self.grade()
        self.rule(alice=True)
        Users.update(changed_state=True).execute()
        row = self.grade()
        self.assertEqual((row.last_grade, row.commit_date), (90, COMMIT))
        self.assertIsNone(self.held())
        self.e_learning.close_hold.assert_called_once()

    def test_a_recording_that_arrives_just_after_the_push_counts(self):
        self.rule(alice=False)
        self.alice()
        self.sleep.side_effect = lambda _: self.rule(alice=True)
        self.assertEqual(self.grade().last_grade, 90)
        self.e_learning.submit_hold.assert_not_called()

    def test_the_repository_athina_created_alerts_nobody(self):
        self.rule(alice=False)
        self.alice()
        self._last_subject.return_value = gate.SEED_COMMIT
        self.assertIsNone(self.grade().last_grade)
        self.e_learning.submit_hold.assert_not_called()

    def test_forced_run_is_held_and_remembered(self):
        self.rule(alice=False)
        self.alice(force_test=True)
        self.assertFalse(self.grade().force_test)
        self.assertTrue(self.held()['forced'])

    def test_failed_alert_is_tried_again(self):
        self.rule(alice=False)
        self.alice()
        self.e_learning.submit_hold.return_value = None
        self.grade()
        Users.update(changed_state=True).execute()
        self.grade()
        self.assertEqual(self.e_learning.submit_hold.call_count, 2)

    def test_not_held(self):
        cases = ({'days': -1, 'alice': False}, {'someone': False}, {'alice': True})
        for case in cases:
            with self.subTest(case):
                Users.delete().execute()
                self.rule(**case)
                self.alice()
                self.assertEqual(self.grade().last_grade, 90)
        Users.delete().execute()
        update_key_in_assignment_data(1, 1, gate.REQUIRED, 'not json')
        self.alice()
        self.assertEqual(self.grade().last_grade, 90)

    def test_one_recording_is_enough_for_a_group(self):
        self.rule(alice=False, bob=False)
        self.alice()
        self._student(user_id=901, secondary_id='bob@x.edu', force_test=False)
        self.grade()
        self.assertTrue(self.held(900) and self.held(901))
        self.assertIn('@alice @bob', self.e_learning.submit_hold.call_args[0][1])
        self.rule(alice=False, bob=True)
        Users.update(changed_state=True).execute()
        self.assertEqual(self.grade().last_grade, 90)
        self.assertFalse(self.held(900) or self.held(901))
        self.e_learning.close_hold.assert_called_once()


for _name in dir(Base):  # reuse its helpers without running its tests twice
    if _name.startswith('test_') and _name not in TestRecorderGate.__dict__:
        setattr(TestRecorderGate, _name, None)
del Base


def test_gitlab_alert_opens_an_issue_then_comments():
    out = GitLabIssues(mock.Mock(git_url='gl.edu', git_password='t', gitlab_issues_confidential=False), mock.Mock())
    student = mock.Mock(repository_url='https://gl.edu/g/r.git', user_fullname='Alice')
    with mock.patch('athina.gitlab_issues.request_url') as call:
        call.return_value = {'iid': 4, 'id': 9}
        assert out.submit_hold(student, 'text') == 4
        assert call.call_args[0][0].endswith('/projects/g%2Fr/issues')
        assert out.submit_hold(student, 'text', 4) == 4
        assert call.call_args[0][0].endswith('/issues/4/notes')
        out.close_hold(student, 4)
        assert call.call_args[1]['payload'] == {'state_event': 'close'}
        call.return_value = {}
        assert out.submit_hold(student, 'text', 4) is None
