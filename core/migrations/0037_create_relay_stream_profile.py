from django.db import migrations

RELAY_PROFILE_NAME = "Relay"


def create_relay_stream_profile(apps, schema_editor):
    StreamProfile = apps.get_model("core", "StreamProfile")
    if StreamProfile.objects.filter(name=RELAY_PROFILE_NAME, locked=True).exists():
        return
    proxy = StreamProfile.objects.filter(name="Proxy", locked=True).first()
    StreamProfile.objects.create(
        name=RELAY_PROFILE_NAME,
        command="",
        parameters="",
        locked=True,
        is_active=True,
        user_agent_id=proxy.user_agent_id if proxy else None,
    )


def remove_relay_stream_profile(apps, schema_editor):
    StreamProfile = apps.get_model("core", "StreamProfile")
    StreamProfile.objects.filter(name=RELAY_PROFILE_NAME, locked=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0036_proxy_settings_max_retries"),
    ]

    operations = [
        migrations.RunPython(create_relay_stream_profile, remove_relay_stream_profile),
    ]
