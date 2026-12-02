from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('accounts', '0026_remove_user_caregiver_has_client_link_and_more')]
    operations = [migrations.AddField(
        model_name='user', name='caregiver_deleted_at',
        field=models.DateTimeField(blank=True, null=True),
    )]
