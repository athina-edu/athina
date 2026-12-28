"""Quizzes and exams, separate from Assignment because that model stands for a
git repository graded by the daemon."""
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models.signals import post_delete
from django.utils import timezone

from athina_web.assignments.models import Course, Student
from athina_web.recorder.models import add_months

from . import vault
from .switches import KINDS, SWITCHES, resolve

GRACE = timedelta(seconds=20)  # network delay allowed for the last save


class Exam(models.Model):
    KINDS = [('quiz', 'Quiz'), ('exam', 'Exam')]

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='exams')
    # Unguessable public name, so student links do not expose database ids.
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=10, choices=KINDS, default='quiz')
    instructions = models.TextField(blank=True, default='')
    published = models.BooleanField('Open to students', default=False)
    opens_at = models.DateTimeField()
    closes_at = models.DateTimeField()
    duration_minutes = models.PositiveIntegerField('Time limit (minutes)', default=50)
    attempts_allowed = models.PositiveSmallIntegerField(default=1)
    shuffle_questions = models.BooleanField(default=True)
    shuffle_options = models.BooleanField('Shuffle answers', default=True)
    results_released = models.BooleanField('Students can see their score', default=False)
    show_answers = models.BooleanField('Also show the correct answers', default=False)

    switches = models.JSONField(default=dict, blank=True)
    random_checks = models.PositiveSmallIntegerField(
        'Random snapshots / liveness prompts per attempt', default=3)
    seb_config_key = models.CharField('Safe Exam Browser Config Key', max_length=64, blank=True,
                                      default='')

    final_grades_on = models.DateField('Final grades recorded on')
    retention_months = models.PositiveSmallIntegerField(
        'Delete all exam records this many months after final grades', default=6)
    media_days = models.PositiveSmallIntegerField(
        'Delete photos and clips earlier: days after the exam closes', null=True, blank=True,
        help_text='Leave empty to keep them as long as the other records.')
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['-opens_at', 'name']

    def __str__(self):
        return self.name

    @property
    def delete_on(self):
        return add_months(self.final_grades_on, self.retention_months)

    @property
    def media_delete_on(self):
        if self.media_days is None:
            return self.delete_on
        early = timezone.localdate(self.closes_at) + timedelta(days=self.media_days)
        return min(early, self.delete_on)

    @property
    def is_open(self):
        return self.published and self.opens_at <= timezone.now() < self.closes_at

    def override_for(self, student):
        return self.overrides.filter(student=student).first() if student else None

    def switches_for(self, student=None):
        """The switches in force, after the student's overrides."""
        wanted = {name: self.switches.get(name, s.default) for name, s in SWITCHES.items()}
        override = self.override_for(student)
        if override:
            wanted.update(override.switches)
        return resolve(wanted)

    @property
    def has_started(self):
        """A student has begun, so what can be asked is fixed. Previews do not count."""
        return self.attempts.filter(student__isnull=False, started_at__isnull=False).exists()

    @property
    def own_questions(self):
        """Written for this exam, so without the copies taken from question banks."""
        return self.questions.filter(pool__bank__isnull=True)


class Bank(models.Model):
    """Questions of a course that any of its quizzes and exams can draw from."""
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='question_banks')
    name = models.CharField(max_length=100)

    class Meta:
        ordering = ['name']
        unique_together = ('course', 'name')

    def __str__(self):
        return self.name


class Pool(models.Model):
    """How many random questions each student gets from a bank. Exams made before
    there were banks can have pools without one, filled with their own questions."""
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name='pools')
    bank = models.ForeignKey(Bank, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='pools')
    name = models.CharField(max_length=100)  # the bank's name, kept if the bank is deleted
    draw = models.PositiveSmallIntegerField('Questions each student gets', default=1)

    class Meta:
        ordering = ['pk']
        unique_together = ('exam', 'bank')

    def __str__(self):
        return self.name

    @property
    def members(self):
        """What is drawn from: the bank itself until the first student starts."""
        return self.bank.questions if self.bank and not self.exam.has_started else self.questions


class Question(models.Model):
    KINDS = [('single', 'Multiple choice, one answer'), ('multiple', 'Multiple choice, several answers'),
             ('truefalse', 'True / false')]

    # Either an exam or a bank. An exam's questions include its copies of bank questions.
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, null=True, blank=True,
                             related_name='questions')
    bank = models.ForeignKey(Bank, on_delete=models.CASCADE, null=True, blank=True,
                             related_name='questions')
    source = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='copies', editable=False)
    pool = models.ForeignKey(Pool, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='questions')
    position = models.PositiveIntegerField(default=0)
    kind = models.CharField(max_length=10, choices=KINDS, default='single')
    text = models.TextField()
    # [{"id": 1, "text": "...", "correct": true}]. Ids never change once used.
    options = models.JSONField(default=list)
    points = models.DecimalField(max_digits=6, decimal_places=2, default=1)
    partial = models.BooleanField('Partial credit', default=False,
                                  help_text='Several answers only: each wrong tick cancels a right one.')
    voided = models.BooleanField('Leave out of the score', default=False)
    image = models.CharField(max_length=64, blank=True, default='', editable=False)
    image_alt = models.CharField('Image description', max_length=300, blank=True, default='')

    class Meta:
        ordering = ['position', 'pk']

    @property
    def correct_ids(self):
        return {o['id'] for o in self.options if o['correct']}


class Override(models.Model):
    """Individual arrangements. Deliberately has no field for the reason."""
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name='overrides')
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name='exam_overrides')
    extra_minutes = models.PositiveIntegerField(default=0)
    extra_attempts = models.PositiveSmallIntegerField(default=0)
    opens_at = models.DateTimeField(null=True, blank=True)
    closes_at = models.DateTimeField(null=True, blank=True)
    switches = models.JSONField(default=dict, blank=True)  # only the changed ones

    class Meta:
        unique_together = ('exam', 'student')


class Consent(models.Model):
    """What a student was told and agreed to by continuing, before any capture."""
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name='consents')
    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    version = models.CharField(max_length=64)
    text = models.TextField()
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-at', '-pk']


class ReferencePhoto(models.Model):
    student = models.OneToOneField(Student, on_delete=models.CASCADE, related_name='exam_reference')
    file = models.CharField(max_length=64)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    uploaded_at = models.DateTimeField(default=timezone.now)


class Attempt(models.Model):
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name='attempts')
    # NULL for an instructor's preview.
    student = models.ForeignKey(Student, on_delete=models.CASCADE, null=True, blank=True,
                                related_name='exam_attempts')
    preview_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.CASCADE)
    number = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    bonus_minutes = models.PositiveIntegerField(default=0)  # added while it runs
    last_seen = models.DateTimeField(null=True, blank=True)
    # Only the newest page may save, so two open windows cannot overwrite each other.
    page_token = models.CharField(max_length=64, blank=True, default='')
    layout = models.JSONField(default=list)    # [{"q": question id, "o": [option ids]}]
    switches = models.JSONField(default=dict)  # as they were at the start
    seb_ok = models.BooleanField(default=False)
    media_bytes = models.PositiveBigIntegerField(default=0)

    class Meta:
        ordering = ['student__email', 'number']
        unique_together = ('exam', 'student', 'number')

    @property
    def who(self):
        return self.student.email if self.student else 'Preview by %s' % self.preview_by

    @property
    def deadline(self):
        """Worked out each time, so added minutes count at once."""
        if self.started_at is None:
            return None
        override = self.exam.override_for(self.student)
        extra = timedelta(minutes=(override.extra_minutes if override else 0))
        end = self.started_at + timedelta(minutes=self.exam.duration_minutes) + extra
        if self.student_id:
            closes = (override.closes_at if override and override.closes_at else self.exam.closes_at)
            end = min(end, closes + extra)
        return end + timedelta(minutes=self.bonus_minutes)

    @property
    def running(self):
        return self.started_at is not None and self.submitted_at is None

    @property
    def status(self):
        if self.submitted_at:
            return 'submitted'
        if self.started_at is None:
            return 'preparing'
        return 'in progress' if timezone.now() < self.deadline + GRACE else 'time is up'


class Answer(models.Model):
    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name='answers')
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    chosen = models.JSONField(default=list)  # option ids
    saved_at = models.DateTimeField(null=True, blank=True)
    # Set by a person; replaces the automatic points.
    manual_points = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')
    graded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    class Meta:
        unique_together = ('attempt', 'question')


class Event(models.Model):
    DECISIONS = [('', 'Not reviewed'), ('ok', 'No concern'), ('follow_up', 'Follow up')]

    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name='events')
    uid = models.UUIDField(default=uuid.uuid4)
    kind = models.CharField(max_length=30)
    severity = models.CharField(max_length=6)
    at = models.DateTimeField(default=timezone.now)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    decision = models.CharField(max_length=10, choices=DECISIONS, blank=True, default='')
    decision_note = models.CharField(max_length=500, blank=True, default='')
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['at', 'pk']
        unique_together = ('attempt', 'uid')

    @property
    def label(self):
        return KINDS[self.kind].label if self.kind in KINDS else self.kind


class Media(models.Model):
    KINDS = [('id_start', 'Snapshot at the start'), ('id_random', 'Random snapshot'),
             ('camera_clip', 'Camera clip'), ('screen_clip', 'Screen clip'),
             ('screen_snap', 'Screen picture')]

    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name='media')
    uid = models.UUIDField()
    kind = models.CharField(max_length=12, choices=KINDS)
    event_uid = models.UUIDField(null=True, blank=True)
    file = models.CharField(max_length=64)
    mime = models.CharField(max_length=20)
    size = models.PositiveIntegerField()
    at = models.DateTimeField(default=timezone.now)
    analysis = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['at', 'pk']
        unique_together = ('attempt', 'uid')


class Trace(models.Model):
    """A stretch of pointer positions: [[seconds, x%, y%, clicked], ...]."""
    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name='traces')
    points = models.JSONField()

    class Meta:
        ordering = ['pk']


class Hold(models.Model):
    """Stops deletion while a case, appeal or records request is open."""
    attempt = models.OneToOneField(Attempt, on_delete=models.PROTECT, related_name='hold')
    reason = models.CharField(max_length=300)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                   related_name='+')
    created_at = models.DateTimeField(default=timezone.now)


class AccessLog(models.Model):
    """Who looked at, changed or deleted a student's exam records."""
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE)
    student = models.ForeignKey(Student, on_delete=models.CASCADE, null=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=200)
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-at', '-pk']


def release_picture(name):
    """Copies of a question share one file, which goes with the last of them."""
    if name and not Question.objects.filter(image=name).exists():
        vault.remove(name)


def _remove_file(sender, instance, **kwargs):
    if sender is Question:
        release_picture(instance.image)
    elif instance.file:
        vault.remove(instance.file)


for _model in (Media, ReferencePhoto, Question):
    post_delete.connect(_remove_file, sender=_model, dispatch_uid='exam_file_%s' % _model.__name__)
