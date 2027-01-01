from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("netbox_lantronix", "0009_source_watch_interval"),
    ]

    operations = [
        migrations.AddField(
            model_name="percepxionsource",
            name="cable_no_signal_after",
            field=models.CharField(
                default="0",
                help_text="How long a console cable stays in NetBox after its SLC port loses signal, "
                "in days, hours and minutes: 2d, 4h, 15m or 1d 6h. 0 removes it at the next sync; never "
                "keeps it. A device that is powered off looks the same as a cable that was pulled.",
                max_length=32,
                verbose_name="Remove cable after no signal for",
            ),
        ),
        migrations.AddField(
            model_name="devicelink",
            name="no_signal",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
    ]
