"""Storage for the optional coding-process recorder (beta).

Everything a student uploads ends up in ``Chunk.events`` as an opaque, already
validated block of text. It is never executed, never used as a path and never
sent to the LLM; views only ever render it as text.
"""
import calendar
import secrets
import uuid
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from athina_web.assignments.models import Assignment, Student

RETENTION_MONTHS = 6


def add_months(day, months):
    index = day.month - 1 + months
    year, month = day.year + index // 12, index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


class GitLabApp(models.Model):
    """The GitLab OAuth application a faculty member registered for sign-in."""
    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                 related_name='recorder_gitlab_app')
    client_id = models.CharField(max_length=255)
    client_secret = models.CharField(max_length=255)
    # The application has GitLab's write_repository scope ticked, so VS Code can
    # clone and push for the student. Only the instructor can know this.
    git_access = models.BooleanField(default=False)
    # Where students reach Athina, for emails. As RecorderSettings.origin.
    origin = models.CharField(max_length=255, blank=True, default='', editable=False)


class RecorderSettings(models.Model):
    AI_POLICIES = [('no_ai', 'No AI'), ('ai_allowed', 'AI allowed')]

    assignment = models.OneToOneField(Assignment, on_delete=models.CASCADE,
                                      related_name='recorder')
    # Unguessable public name for the assignment, so student-facing URLs do not
    # expose (or allow walking) database ids. It is an identifier, not a secret.
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    # Address students reach Athina at, taken from the page the settings were
    # saved on. Provisioning needs it and runs outside any request.
    origin = models.CharField(max_length=255, blank=True, default='', editable=False)
    enabled = models.BooleanField(default=False)
    # Only students with a recording (or an Exemption) get a grade. See gate.py.
    required = models.BooleanField(default=False)
    ai_policy = models.CharField(max_length=20, choices=AI_POLICIES, default='no_ai')
    final_grades_on = models.DateField(
        help_text="Date final grades for the course are recorded. Upload keys stop working "
                  "after it, and logs are deleted once the retention period has passed.")
    retention_months = models.PositiveSmallIntegerField(default=RETENTION_MONTHS)

    @property
    def setup_url(self):
        return '%s/recorder/setup/%s/' % (self.origin, self.public_id)

    @property
    def delete_on(self):
        return add_months(self.final_grades_on, self.retention_months)

    @property
    def uploads_end(self):
        return timezone.make_aware(
            datetime.combine(self.final_grades_on + timedelta(days=1), time.min))

    @property
    def in_force(self):
        return self.enabled and self.required

    @property
    def accepting(self):
        return self.enabled and timezone.now() < self.uploads_end


class Identity(models.Model):
    """The GitLab account a roster student signed in with.

    Pinned by GitLab's numeric id on first sign-in: usernames can be changed and
    then taken by someone else, ids cannot.
    """
    student = models.OneToOneField(Student, on_delete=models.CASCADE,
                                   related_name='recorder_identity')
    gitlab_host = models.CharField(max_length=255)
    gitlab_user_id = models.BigIntegerField()
    gitlab_username = models.CharField(max_length=255)
    email_matches = models.BooleanField(default=False)
    # NULL when the student has only signed in for an exam so far.
    notice_accepted_at = models.DateTimeField(null=True, blank=True)
    connected_at = models.DateTimeField(default=timezone.now)


class ConnectCode(models.Model):
    """Single-use code that carries a finished browser sign-in back to VS Code."""
    code_hash = models.CharField(max_length=64, unique=True)
    challenge = models.CharField(max_length=64)
    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE)
    expires_at = models.DateTimeField()


class Key(models.Model):
    """A secret that VS Code keeps. Only its hash is stored here."""
    PREFIX = ''
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    revoked = models.BooleanField(default=False)
    # Fixed-window rate limit. In the database because gunicorn runs several
    # workers and the default cache is per process.
    window_start = models.DateTimeField(default=timezone.now)
    window_count = models.PositiveIntegerField(default=0)

    class Meta:
        abstract = True

    @classmethod
    def new_secret(cls):
        return cls.PREFIX + secrets.token_urlsafe(32)


class UploadToken(Key):
    """Upload-only key for one student (hence one course)."""
    PREFIX = 'athrec_'
    student = models.ForeignKey(Student, on_delete=models.CASCADE,
                                related_name='recorder_tokens')


class AppAccount(models.Model):
    """Which GitLab account, on which server, somebody proved to own."""
    gitlab_host = models.CharField(max_length=255)
    gitlab_user_id = models.BigIntegerField()
    gitlab_username = models.CharField(max_length=255)
    app = models.ForeignKey(GitLabApp, on_delete=models.CASCADE)

    class Meta:
        abstract = True

    def students(self):
        """This person's roster entries. They go through Identity, so disconnecting
        a student in Athina also ends what this key can see."""
        return Student.objects.filter(recorder_identity__gitlab_host=self.gitlab_host,
                                      recorder_identity__gitlab_user_id=self.gitlab_user_id)


class AppCode(AppAccount):
    """Like ConnectCode, for signing in to the whole extension."""
    code_hash = models.CharField(max_length=64, unique=True)
    challenge = models.CharField(max_length=64)
    # GitLab's keys for cloning and pushing, on their way to VS Code. Encrypted with
    # the code, which is not stored, so this row alone is of no use to anyone.
    sealed = models.BinaryField(null=True)
    expires_at = models.DateTimeField()


class AppKey(Key, AppAccount):
    """Lets VS Code list one person's own repositories and read the feedback in them."""
    PREFIX = 'athapp_'


class Session(models.Model):
    """One run of the recorder, i.e. one hash chain."""
    uuid = models.UUIDField(unique=True)
    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE,
                                   related_name='recorder_sessions')
    student = models.ForeignKey(Student, on_delete=models.CASCADE,
                                related_name='recorder_sessions')
    created_at = models.DateTimeField(default=timezone.now)
    next_seq = models.PositiveIntegerField(default=0)
    last_hash = models.CharField(max_length=64)
    bytes_stored = models.PositiveBigIntegerField(default=0)
    # Whether a file was edited in it, not just VS Code opened.
    edited = models.BooleanField(default=False)

    class Meta:
        ordering = ['created_at', 'pk']


class Chunk(models.Model):
    """An accepted upload. Rows are only ever added, or purged by retention."""
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name='chunks')
    first_seq = models.PositiveIntegerField()
    count = models.PositiveIntegerField()
    received_at = models.DateTimeField(default=timezone.now)
    events = models.BinaryField()  # zlib, newline-separated JSON

    class Meta:
        ordering = ['first_seq']
        unique_together = ('session', 'first_seq')


class AIStatement(models.Model):
    CHOICES = [('none', 'Not at all'), ('asked', 'Asked questions'),
               ('pasted', 'Pasted code'), ('agent', 'An agent wrote it')]

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE)
    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    choice = models.CharField(max_length=10, choices=CHOICES)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('assignment', 'student')


class PushReceipt(models.Model):
    """When a student's push reached Athina, by the server's clock."""
    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE)
    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    received_at = models.DateTimeField(default=timezone.now)
    commit = models.CharField(max_length=64, blank=True, default='')

    class Meta:
        ordering = ['received_at']


class Hold(models.Model):
    """Stops deletion while a case, appeal or records request is open.

    PROTECT is the backstop: even a delete issued from the Django admin or a
    shell cannot cascade through a student or assignment that is on hold.
    """
    assignment = models.ForeignKey(Assignment, on_delete=models.PROTECT,
                                   related_name='recorder_holds')
    student = models.ForeignKey(Student, on_delete=models.PROTECT,
                                related_name='recorder_holds')
    reason = models.CharField(max_length=300)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True,
                                   on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = ('assignment', 'student')


class Exemption(models.Model):
    """Lets one student be graded without a recording. Deliberately has no field for
    the reason, which may be medical."""
    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE)
    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True,
                                   on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = ('assignment', 'student')


class AnalysisCache(models.Model):
    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE)
    student = models.ForeignKey(Student, on_delete=models.CASCADE)
    key = models.CharField(max_length=120)
    data = models.JSONField()

    class Meta:
        unique_together = ('assignment', 'student')


class PurgeRun(models.Model):
    """Single row (pk=1) that makes the opportunistic purge run once a day."""
    last_run = models.DateField()
