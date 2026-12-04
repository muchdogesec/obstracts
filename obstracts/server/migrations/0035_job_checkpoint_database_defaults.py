from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("obstracts", "0034_job_processing_plan")]

    operations = [
        migrations.AlterField(
            model_name="job",
            name="next_post_index",
            field=models.PositiveIntegerField(db_default=0, default=0, editable=False),
        ),
        migrations.AlterField(
            model_name="job",
            name="post_recovery_attempts",
            field=models.PositiveSmallIntegerField(db_default=0, default=0, editable=False),
        ),
    ]
