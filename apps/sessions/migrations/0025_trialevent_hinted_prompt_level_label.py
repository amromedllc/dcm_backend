from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dcm_sessions', '0024_sessionsupervisionnote_note_type')]
    operations = [migrations.AddField(
        model_name='trialevent', name='hinted_prompt_level_label',
        field=models.CharField(max_length=100, null=True, blank=True),
    )]
