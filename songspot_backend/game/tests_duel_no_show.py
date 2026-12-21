"""
Duels that cannot start must end, not hang.

Two ways a player used to wait forever: being matched with a queue entry whose
socket had died (a server restart drops every socket without a disconnect), and
being matched with someone who closed the app before joining the game socket.
"""

import asyncio
import inspect
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from authentication.models import User
from game import consumers
from game.models import DuelMatch, MatchmakingQueue, UserElo


def _raw(klass: type, name: str) -> Any:
    """The plain function under a `database_sync_to_async` helper."""
    return inspect.getattr_static(klass, name).func


def _user(name: str) -> User:
    user = User.objects.create_user(username=name, email=f'{name}@example.com', password='pass12345A')
    UserElo.objects.create(user=user, elo=1000)
    return user


class StaleQueueEntryTests(TestCase):
    def _consumer(self, user: User) -> consumers.MatchmakingConsumer:
        consumer = consumers.MatchmakingConsumer()
        consumer.user = user
        consumer.current_elo = 1000
        return consumer

    def _try_match(self, user: User) -> Any:
        with patch.object(consumers, '_pick_tracks', return_value=[]):
            return _raw(consumers.MatchmakingConsumer, '_try_create_match')(self._consumer(user), 100)

    def test_an_entry_nobody_touches_any_more_is_not_matched(self) -> None:
        me, ghost = _user('me'), _user('ghost')
        MatchmakingQueue.objects.create(user=me, elo_at_join=1000)
        MatchmakingQueue.objects.create(
            user=ghost, elo_at_join=1000,
            last_seen_at=timezone.now() - timedelta(minutes=5),
        )

        self.assertIsNone(self._try_match(me))
        self.assertFalse(DuelMatch.objects.exists())

    def test_a_live_entry_is_matched(self) -> None:
        me, other = _user('me'), _user('other')
        MatchmakingQueue.objects.create(user=me, elo_at_join=1000)
        MatchmakingQueue.objects.create(user=other, elo_at_join=1000)

        result = self._try_match(me)

        self.assertIsNotNone(result)
        self.assertEqual(result[1], other)
        self.assertFalse(MatchmakingQueue.objects.exists())

    def test_searching_keeps_the_own_entry_fresh(self) -> None:
        me = _user('me')
        old = timezone.now() - timedelta(minutes=5)
        MatchmakingQueue.objects.create(user=me, elo_at_join=1000, last_seen_at=old)

        self._try_match(me)

        self.assertGreater(MatchmakingQueue.objects.get(user=me).last_seen_at, old)


class OpponentNoShowTests(TestCase):
    def setUp(self) -> None:
        self.match = DuelMatch.objects.create(
            player1=_user('p1'), player2=_user('p2'), status='waiting', total_rounds=5,
        )

    def _consumer(self) -> consumers.DuelConsumer:
        consumer = consumers.DuelConsumer()
        consumer.match_id = str(self.match.id)
        consumer.group_name = f'duel_{self.match.id}'
        consumer.channel_layer = MagicMock(group_send=AsyncMock())
        return consumer

    def test_an_unstarted_match_is_called_off(self) -> None:
        cancelled = _raw(consumers.DuelConsumer, '_db_cancel_unstarted')(self._consumer())
        self.assertTrue(cancelled)
        self.match.refresh_from_db()
        self.assertEqual(self.match.status, 'abandoned')

    def test_a_started_match_is_left_alone(self) -> None:
        DuelMatch.objects.filter(pk=self.match.pk).update(status='in_progress', current_round=1)
        cancelled = _raw(consumers.DuelConsumer, '_db_cancel_unstarted')(self._consumer())
        self.assertFalse(cancelled)
        self.match.refresh_from_db()
        self.assertEqual(self.match.status, 'in_progress')

    def test_deadline_tells_the_waiting_player_when_the_opponent_never_came(self) -> None:
        consumer = self._consumer()
        consumers._connected[consumer.match_id] = {1}
        self.addCleanup(consumers._connected.pop, consumer.match_id, None)
        with patch.object(consumers, 'OPPONENT_JOIN_TIMEOUT', 0), \
                patch.object(consumers.DuelConsumer, '_db_cancel_unstarted', AsyncMock(return_value=True)):
            asyncio.run(consumer._cancel_if_opponent_never_joins())

        consumer.channel_layer.group_send.assert_awaited_once_with(
            consumer.group_name, {'type': 'match_cancelled_event'},
        )

    def test_deadline_does_nothing_once_both_players_joined(self) -> None:
        consumer = self._consumer()
        consumers._connected[consumer.match_id] = {1, 2}
        self.addCleanup(consumers._connected.pop, consumer.match_id, None)
        with patch.object(consumers, 'OPPONENT_JOIN_TIMEOUT', 0):
            asyncio.run(consumer._cancel_if_opponent_never_joins())

        consumer.channel_layer.group_send.assert_not_awaited()
        self.match.refresh_from_db()
        self.assertEqual(self.match.status, 'waiting')
