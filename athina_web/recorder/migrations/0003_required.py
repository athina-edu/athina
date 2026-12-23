import json
import zlib

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


def mark_edited(apps, schema_editor):
    """Sessions recorded before this column existed."""
    for session in apps.get_model('recorder', 'Session').objects.all():
        for chunk in session.chunks.all():
            text = zlib.decompress(bytes(chunk.events)).decode('utf-8', 'surrogatepass')
            if any(json.loads(line)['k'] == 'edit' for line in text.split('\n')):
                session.edited = True
                session.save(update_fields=['edited'])
                break


class Migration(migrations.Migration):

    dependencies = [
        ('assignments', '0026_course_ends_on'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('recorder', '0002_identity_notice_optional'),
    ]

    operations = [
        migrations.AddField('recordersettings', 'required', models.BooleanField(default=False)),
        migrations.AddField('session', 'edited', models.BooleanField(default=False)),
        migrations.CreateModel(
            name='Exemption',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('assignment', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='assignments.assignment')),
                ('created_by', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
                ('student', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='assignments.student')),
            ],
            options={'unique_together': {('assignment', 'student')}},
        ),
        migrations.RunPython(mark_edited, migrations.RunPython.noop),
    ]
