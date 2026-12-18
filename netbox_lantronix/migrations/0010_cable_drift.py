import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("netbox_lantronix", "0009_source_watch_interval"),
    ]

    operations = [
        migrations.CreateModel(
            name="CableDrift",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False)),
                ("kind", models.CharField(max_length=30)),
                ("recorded", models.CharField(blank=True, max_length=200)),
                ("reported", models.CharField(blank=True, max_length=200)),
                ("opened", models.DateTimeField()),
                ("last_seen", models.DateTimeField()),
                ("closed", models.DateTimeField(blank=True, null=True)),
                (
                    "port",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="dcim.consoleserverport",
                    ),
                ),
                (
                    "source",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="drift",
                        to="netbox_lantronix.percepxionsource",
                    ),
                ),
            ],
            options={"ordering": ("-opened",)},
        ),
        migrations.AddConstraint(
            model_name="cabledrift",
            constraint=models.UniqueConstraint(
                condition=models.Q(("closed__isnull", True)),
                fields=("port",),
                name="netbox_lantronix_cabledrift_one_open_per_port",
            ),
        ),
    ]
