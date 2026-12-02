from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('accounts', '0027_user_caregiver_deleted_at')]
    operations = [
        migrations.AddField(model_name='user', name='caregiver_relationship', field=models.CharField(
            blank=True, default='', max_length=20, choices=[('parent', 'Parent'), ('guardian', 'Guardian'),
            ('grandparent', 'Grandparent'), ('sibling', 'Sibling'), ('other', 'Other')])),
        migrations.AddField(model_name='user', name='caregiver_preferred_contact', field=models.CharField(
            blank=True, default='', max_length=10, choices=[('email', 'Email'), ('phone', 'Phone')])),
        migrations.AddField(model_name='user', name='caregiver_preferred_language', field=models.CharField(
            blank=True, default='', max_length=64)),
    ]
