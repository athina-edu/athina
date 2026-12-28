from django.core.files.uploadedfile import SimpleUploadedFile

from athina_web.assignments.archive import _copy_exams
from athina_web.assignments.models import Course
from athina_web.exams import services, vault
from athina_web.exams.models import Attempt, Bank, Exam, Pool, Question

from .base import jpeg
from .test_staff import StaffCase


class BankCase(StaffCase):
    def bank(self, name, size, **fields):
        bank = Bank.objects.create(course=self.course, name=name)
        for i in range(1, size + 1):
            Question.objects.create(bank=bank, text='%s %d' % (name, i), position=i, options=[
                {'id': 1, 'text': 'yes', 'correct': True}, {'id': 2, 'text': 'no', 'correct': False}],
                **fields)
        return bank

    def draw(self, bank, number):
        return Pool.objects.create(exam=self.exam, bank=bank, name=bank.name, draw=number)

    def preview(self):
        address = self.url('api/%s/') + '?preview=1'
        page = self.client.post(address % 'prepare', '{}', content_type='application/json').json()
        return self.client.post(address % 'begin', '{}', content_type='application/json',
                                headers={'X-Exam-Page': page['page']}).json()['questions']


class DrawingTests(BankCase):
    def test_each_student_gets_the_set_number_from_every_bank(self):
        self.draw(self.bank('Joins', 12), 3)
        self.draw(self.bank('Keys', 5), 2)
        papers = [[q['text'] for q in self.start(who)] for who in (self.alice, self.bob)]
        for texts in papers:
            self.assertEqual(len(set(texts)), 3 + 3 + 2)
            self.assertEqual(sum(t.startswith('Joins') for t in texts), 3)
            self.assertEqual(sum(t.startswith('Keys') for t in texts), 2)
            self.assertIn('One plus one?', texts)

    def test_a_quiz_can_consist_of_banks_only(self):
        self.exam.questions.all().delete()
        self.assertIn('There are no questions yet.', services.policy_problems(self.exam))
        self.draw(self.bank('Joins', 4), 2)
        self.assertEqual(services.policy_problems(self.exam), [])
        self.assertEqual(len(self.start()), 2)

    def test_unshuffled_papers_keep_the_order(self):
        self.exam.shuffle_questions = False
        self.exam.save()
        self.draw(self.bank('B', 2), 2)
        self.draw(self.bank('A', 1), 1)
        self.assertEqual([q['text'] for q in self.start()],
                         ['One plus one?', 'Even?', 'Sky is blue', 'B 1', 'B 2', 'A 1'])

    def test_the_first_start_fixes_the_questions(self):
        bank = self.bank('Joins', 2)
        self.draw(bank, 2)
        paper = self.start()
        self.call('submit', {'answers': self.choose(paper, **{'Joins 1': ['yes']})})
        self.attempt.refresh_from_db()
        first = bank.questions.first()
        first.options = [{'id': 1, 'text': 'yes', 'correct': False},
                         {'id': 2, 'text': 'no', 'correct': True}]
        first.save()
        bank.questions.last().delete()
        self.assertEqual(services.grade(self.attempt)['total'], 1)
        self.assertEqual(len(self.start(self.bob)), 5)
        # Correcting the exam's own copy rescores this exam and leaves the bank alone.
        copy = self.exam.questions.get(text='Joins 1')
        self.as_(self.faculty)
        address = self.staff('questions/%d/' % copy.pk)
        self.assertContains(self.client.get(address), '/exams/banks/%d/questions/' % bank.pk)
        self.client.post(address, {'text': 'Joins 1', 'points': '1', 'text_1': 'yes', 'text_2': 'no',
                                   'right_2': 'on'})
        self.assertEqual(services.grade(self.attempt)['total'], 0)

    def test_a_preview_does_not_fix_anything(self):
        bank = self.bank('Joins', 2)
        pool = self.draw(bank, 9)
        self.as_(self.faculty)
        self.assertEqual(len(self.preview()), 5)
        first, second = bank.questions.all()
        first.text = 'Reworded'
        first.save()
        second.delete()
        Question.objects.create(bank=bank, text='Added', options=first.options, position=3)
        self.assertNotContains(self.client.get(self.staff('questions/')), 'Joins 1')
        texts = {q['text'] for q in self.start()}
        self.assertEqual(texts - {'One plus one?', 'Even?', 'Sky is blue'}, {'Reworded', 'Added'})
        self.assertEqual(pool.questions.count(), 2)

    def test_picture_outlives_the_bank(self):
        bank = self.bank('Joins', 1, image=vault.store(jpeg()), image_alt='x')
        self.draw(bank, 1)
        paper = self.start()
        name = bank.questions.get().image
        bank.delete()
        number = next(q['n'] for q in paper if q['image'])
        self.assertEqual(self.client.get(self.url('image/%d/' % number)).status_code, 200)
        self.exam.delete()
        with self.assertRaises(FileNotFoundError):
            vault.load(name)

    def test_warnings(self):
        bank = self.bank('Joins', 3)
        pool = self.draw(bank, 4)
        self.assertIn('fewer than', services.policy_problems(self.exam)[0])
        pool.draw = 2
        pool.save()
        self.assertEqual(services.policy_problems(self.exam), [])
        bank.questions.filter(position=1).update(points=5)
        self.assertIn('not all worth the same', services.policy_problems(self.exam)[0])


class BankPageTests(BankCase):
    def test_access(self):
        bank = self.bank('Joins', 1, image=vault.store(jpeg()))
        base, item = '/exams/banks/%d/' % bank.pk, bank.questions.get().pk
        pages = ['/exams/banks/course/%d/' % self.course.pk, base, base + 'questions/new/',
                 base + 'questions/%d/' % item, base + 'questions/%d/picture/' % item]
        for user, status in ((self.faculty, 200), (self.admin, 200), (self.ta, 404), (self.other, 404)):
            self.as_(user)
            for page in pages:
                self.assertEqual(self.client.get(page).status_code, status, (user, page))
        self.as_(self.ta)
        for page in (base + 'delete/', base + 'questions/%d/delete/' % item,
                     self.staff('banks/'), self.staff('to-bank/')):
            self.assertEqual(self.client.post(page).status_code, 404, page)

    def test_create_fill_attach_and_remove(self):
        self.as_(self.faculty)
        create = '/exams/banks/course/%d/' % self.course.pk
        self.client.post(create, {'name': 'Joins'})
        self.assertContains(self.client.post(create, {'name': 'Joins'}), 'already has a bank')
        bank = Bank.objects.get()
        base = '/exams/banks/%d/' % bank.pk
        self.client.post(base, {'pasted': 'A?\n* x\n- y\n\nB?\n* x\n- y'})
        self.client.post(base + 'questions/new/', {
            'kind': 'single', 'text': 'See?', 'points': '1', 'text_1': 'a', 'text_2': 'b',
            'right_1': 'on', 'picture': SimpleUploadedFile('p.jpg', jpeg()), 'image_alt': 'grey'})
        self.assertEqual([q.text for q in bank.questions.all()], ['A?', 'B?', 'See?'])
        self.client.post(self.staff('banks/'), {'bank': bank.pk, 'draw': 1})
        self.client.post(self.staff('banks/'), {'bank': bank.pk, 'draw': 2})
        self.client.post(self.staff('banks/'), {'bank': bank.pk, 'draw': 0})
        self.assertEqual(self.exam.pools.get().draw, 2)
        self.assertEqual(self.client.get(self.staff('questions/')).context['each'], 5)
        self.client.post(base, {'name': 'SQL joins'})
        self.assertContains(self.client.get(self.staff('questions/')), '2 drawn from SQL joins')
        reply = self.client.post(base + 'delete/', follow=True)
        self.assertContains(reply, 'still draws from this bank')
        self.preview()
        self.client.post(self.staff('pools/%d/delete/' % self.exam.pools.get().pk))
        self.assertEqual((self.exam.questions.count(), bank.questions.count()), (3, 3))
        self.client.post(base + 'delete/')
        self.assertFalse(Bank.objects.exists())

    def test_bank_of_another_course_is_refused(self):
        other = Course.objects.create(name='Other', owner=self.faculty.pk)
        bank = Bank.objects.create(course=other, name='B')
        self.as_(self.faculty)
        self.client.post(self.staff('banks/'), {'bank': bank.pk, 'draw': 1})
        self.assertFalse(self.exam.pools.exists())

    def test_nothing_changes_after_the_start(self):
        bank = self.bank('Joins', 2)
        pool = self.draw(bank, 1)
        self.start()
        self.as_(self.faculty)
        self.client.post(self.staff('banks/'), {'bank': bank.pk, 'draw': 2})
        self.client.post(self.staff('pools/%d/delete/' % pool.pk))
        self.assertEqual(self.exam.pools.get().draw, 1)
        self.client.post('/exams/banks/%d/delete/' % bank.pk)
        self.assertFalse(Bank.objects.exists())
        self.assertContains(self.client.get(self.staff('questions/')), 'Joins 2')
        self.assertEqual(len(self.start(self.bob)), 4)

    def test_turning_fixed_questions_into_a_bank(self):
        self.as_(self.faculty)
        self.client.post(self.staff('to-bank/'), {'name': 'Basics'})
        bank = Bank.objects.get()
        self.assertEqual((bank.questions.count(), self.exam.questions.count()), (3, 0))
        self.assertEqual(self.exam.pools.get().draw, 3)
        self.assertEqual(len(self.start()), 3)

    def test_copying_to_a_bank_after_the_start(self):
        self.start()
        self.as_(self.faculty)
        for _ in range(2):
            self.client.post(self.staff('to-bank/'), {'name': 'Basics'})
        self.assertEqual((Bank.objects.get().questions.count(), self.exam.questions.count()), (6, 3))
        self.assertFalse(self.exam.pools.exists())


class CopyTests(BankCase):
    def test_a_copied_exam_draws_from_the_same_bank(self):
        bank = self.bank('Joins', 4)
        self.draw(bank, 2)
        self.start()
        copy = services.copy_exam(self.exam, name='Again')
        self.assertEqual((copy.pools.get().bank, copy.questions.count()), (bank, 3))

    def test_a_copied_course_gets_its_own_banks(self):
        bank = self.bank('Joins', 4)
        self.bank('Unused', 1)
        self.draw(bank, 2)
        self.course.ends_on = self.exam.final_grades_on
        new = Course.objects.create(name='Next', owner=self.faculty.pk,
                                    ends_on=self.exam.final_grades_on)
        _copy_exams(self.course, new)
        pool = Exam.objects.get(course=new).pools.get()
        self.assertEqual((pool.bank.course, pool.bank.questions.count(), pool.draw), (new, 4, 2))
        self.assertEqual(new.question_banks.count(), 2)
        self.assertFalse(Attempt.objects.filter(exam__course=new).exists())
