from django.db import migrations

VPN_REDIRECT_PROFILE_NAME = "VPN Redirect"


def create_vpn_redirect_profile(apps, schema_editor):
    StreamProfile = apps.get_model("core", "StreamProfile")
    if StreamProfile.objects.filter(
        name=VPN_REDIRECT_PROFILE_NAME, locked=True
    ).exists():
        return
    proxy = StreamProfile.objects.filter(name="Proxy", locked=True).first()
    StreamProfile.objects.create(
        name=VPN_REDIRECT_PROFILE_NAME,
        command="",
        parameters="",
        locked=True,
        is_active=True,
        user_agent_id=proxy.user_agent_id if proxy else None,
    )


def remove_vpn_redirect_profile(apps, schema_editor):
    StreamProfile = apps.get_model("core", "StreamProfile")
    StreamProfile.objects.filter(name=VPN_REDIRECT_PROFILE_NAME, locked=True).delete()


class Migration(migrations.Migration):
    dependencies = [  # noqa: RUF012
        ("core", "0037_create_relay_stream_profile"),
    ]

    operations = [  # noqa: RUF012
        migrations.RunPython(create_vpn_redirect_profile, remove_vpn_redirect_profile),
    ]
