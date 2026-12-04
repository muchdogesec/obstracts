from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("obstracts", "0033_feedprofile_admiralty_information_credibility_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="job",
            name="processing_plan",
            field=models.JSONField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="job",
            name="next_post_index",
            field=models.PositiveIntegerField(default=0, editable=False),
        ),
        migrations.AddField(
            model_name="job",
            name="active_post_task_id",
            field=models.CharField(max_length=255, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="job",
            name="resume_after",
            field=models.DateTimeField(db_index=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="job",
            name="post_recovery_attempts",
            field=models.PositiveSmallIntegerField(default=0, editable=False),
        ),
    ]
