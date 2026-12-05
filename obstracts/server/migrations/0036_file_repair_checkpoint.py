from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("obstracts", "0035_job_checkpoint_database_defaults")]

    operations = [
        migrations.AddField(
            model_name="file",
            name="repair_checkpoint",
            field=models.JSONField(default=None, editable=False, null=True),
        ),
    ]
