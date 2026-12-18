import django.db.models.deletion
import taggit.managers
import utilities.json
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("extras", "0138_customfieldchoiceset_choice_colors"),
        ("netbox_lantronix", "0010_cable_drift"),
    ]

    operations = [
        migrations.CreateModel(
            name="SlcCheck",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False)),
                ("created", models.DateTimeField(auto_now_add=True, null=True)),
                ("last_updated", models.DateTimeField(auto_now=True, null=True)),
                (
                    "custom_field_data",
                    models.JSONField(
                        blank=True, default=dict, encoder=utilities.json.CustomFieldJSONEncoder
                    ),
                ),
                ("enabled", models.BooleanField(default=True)),
                ("cert_sha256", models.CharField(blank=True, max_length=64)),
                ("pinned_address", models.CharField(blank=True, editable=False, max_length=64)),
                ("status", models.CharField(blank=True, max_length=30)),
                ("message", models.CharField(blank=True, max_length=300)),
                ("offered_sha256", models.CharField(blank=True, max_length=64)),
                ("offered_address", models.CharField(blank=True, max_length=64)),
                ("checked", models.DateTimeField(blank=True, null=True)),
                ("last_success", models.DateTimeField(blank=True, null=True)),
                ("warnings", models.JSONField(blank=True, default=list)),
                ("pending", models.JSONField(blank=True, default=dict)),
                (
                    "link",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="slc_check",
                        to="netbox_lantronix.devicelink",
                    ),
                ),
                (
                    "tags",
                    taggit.managers.TaggableManager(through="extras.TaggedItem", to="extras.Tag"),
                ),
            ],
            options={
                "ordering": ("link__device__name",),
                "verbose_name": "SLC check",
                "permissions": (("pin_slccheck", "Can pin an SLC check's certificate"),),
            },
        ),
        migrations.CreateModel(
            name="PercepxionDrift",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False)),
                ("port_number", models.PositiveSmallIntegerField()),
                ("kind", models.CharField(max_length=20)),
                ("percepxion", models.CharField(blank=True, max_length=100)),
                ("slc", models.CharField(blank=True, max_length=100)),
                ("opened", models.DateTimeField()),
                ("last_seen", models.DateTimeField()),
                ("closed", models.DateTimeField(blank=True, null=True)),
                (
                    "link",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="percepxion_drift",
                        to="netbox_lantronix.devicelink",
                    ),
                ),
            ],
            options={"ordering": ("-opened",)},
        ),
        migrations.AddConstraint(
            model_name="percepxiondrift",
            constraint=models.UniqueConstraint(
                condition=models.Q(("closed__isnull", True)),
                fields=("link", "port_number"),
                name="netbox_lantronix_percepxiondrift_one_open_per_port",
            ),
        ),
    ]
