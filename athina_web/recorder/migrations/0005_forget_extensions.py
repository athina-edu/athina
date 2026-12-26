"""Erase the lists of VS Code extensions that earlier versions recorded."""
import zlib

from django.db import migrations

from athina_web.recorder.protocol import without_extensions


def forget(apps, schema_editor):
    chunks = apps.get_model('recorder', 'Chunk').objects
    for pk in list(chunks.values_list('pk', flat=True)):
        chunk = chunks.get(pk=pk)
        text = zlib.decompress(bytes(chunk.events)).decode('utf-8', 'surrogatepass')
        kept = '\n'.join(map(without_extensions, text.split('\n')))
        if kept != text:
            chunk.events = zlib.compress(kept.encode('utf-8', 'surrogatepass'), 6)
            chunk.save(update_fields=['events'])
    # Holds the lists too. It is worked out again when somebody looks.
    apps.get_model('recorder', 'AnalysisCache').objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [('recorder', '0004_vscode_app')]
    operations = [migrations.RunPython(forget, migrations.RunPython.noop)]
