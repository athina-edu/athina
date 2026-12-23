from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('assignments', '0025_assignment_is_group_assignment'),
    ]

    operations = [
        migrations.AddField(
            model_name='course',
            name='ends_on',
            field=models.DateField(blank=True, null=True),
        ),
    ]
