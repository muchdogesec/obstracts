from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("obstracts", "0036_file_repair_checkpoint"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="objectvalue",
            index=models.Index(
                fields=["stix_id"],
                name="obstracts_ov_canon_stix_idx",
                condition=models.Q(is_dupe=False),
            ),
        ),
    ]
