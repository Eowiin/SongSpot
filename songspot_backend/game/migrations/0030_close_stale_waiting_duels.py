"""
Close duels that never started.

Before the opponent-join deadline in `game.consumers`, a match whose second
player never connected stayed in `waiting` for good: 801 on prod. None of them
can start any more, so they are marked abandoned, which is what the deadline
now does within seconds. Anything under an hour old is left alone in case it is
a match being joined right now.
"""
from datetime import timedelta
from typing import Any

from django.db import migrations
from django.utils import timezone


def close_stale_waiting(apps: Any, schema_editor: Any) -> None:
    DuelMatch = apps.get_model('game', 'DuelMatch')
    DuelMatch.objects.filter(
        status='waiting',
        current_round=0,
        created_at__lt=timezone.now() - timedelta(hours=1),
    ).update(status='abandoned')


class Migration(migrations.Migration):

    dependencies = [
        ('game', '0029_matchmaking_last_seen'),
    ]

    operations = [
        migrations.RunPython(close_stale_waiting, migrations.RunPython.noop),
    ]
