"""WebSocket consumers for 1v1 duel mode."""

import asyncio
import json
import logging
import random
import time
import uuid
from typing import TYPE_CHECKING, Any

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import DuelMatch, DuelRound, MatchmakingQueue, Playlist, Track, UserElo
from .services import catalog, pools, previews

if TYPE_CHECKING:
    from authentication.models import User

logger = logging.getLogger(__name__)

ROUND_TIME_LIMIT = 60        # seconds per round
NEXT_ROUND_DELAY = 3         # seconds between round_result and next round_start
TOTAL_ROUNDS = 5

# How long a fresh match waits for the second player's game socket. The client
# connects within a second or two of `match_found`; one that has not after this
# long closed the app in between, or was a ghost left in the queue. Without a
# deadline the player who did show up waited forever ("it loads forever" in the
# bug reports) and the match sat in `waiting` for good: 801 of them on prod.
OPPONENT_JOIN_TIMEOUT = 20   # seconds

# A queue entry is live while its socket's match loop keeps touching it, every
# few seconds. Older ones belong to sockets that died without a disconnect —
# a server restart drops every socket at once — and must not be matched.
QUEUE_ENTRY_STALE_AFTER = 15  # seconds
SNIPPET_POINTS = {1: 100, 2: 80, 3: 60, 4: 40, 5: 20}

# In-process state — works for single-worker ASGI (standard Daphne/Uvicorn setup)
_connected: dict[str, set[int]] = {}         # match_id → {player_num, ...}
_round_timers: dict[str, asyncio.Task[None]] = {}   # match_id → active timer Task
_resolved_rounds: dict[str, set[int]] = {}   # match_id → {round_numbers already resolved}
_audio_ready: dict[str, set[int]] = {}       # match_id → {player_nums who sent audio_ready}
_ready_timeouts: dict[str, asyncio.Task[None]] = {}  # match_id → pending round_begin timeout task
_round_begun: dict[str, bool] = {}      # match_id → True once round_begin has been broadcast
_match_locks: dict[str, asyncio.Lock] = {}  # match_id → lock for round-start / resolve coordination
_round_started_at: dict[str, float] = {}    # match_id → unix time when current round timer started
_forfeit_tasks: dict[str, asyncio.Task[None]] = {}  # "{match_id}_{player_num}" → pending forfeit task
_no_show_tasks: dict[str, asyncio.Task[None]] = {}  # match_id → pending opponent-join deadline


def _parse_qs(scope: dict[str, Any]) -> dict[str, str]:
    """Parse query string from ASGI scope into a dict."""
    raw = scope.get('query_string', b'').decode()
    result: dict[str, str] = {}
    for part in raw.split('&'):
        if '=' in part:
            k, v = part.split('=', 1)
            result[k] = v
    return result


def _pick_tracks(playlist_id: uuid.UUID | str | None, count: int) -> list[Track]:
    """
    Synchronous: pick `count` distinct random tracks for a match.

    A match with no category, which is every match the app starts, is an
    all-genre draw across the categories: the same mix solo play defaults to.
    It used to draw from the whole filtered catalogue, ~600k tracks that most
    players would not recognise, sorted in full by `ORDER BY random()` for
    every match.

    A duel is an undirected pick — neither player chose the songs — so the
    quality floor applies, and it draws only from tracks already in the
    database. Reaching out to Deezer here would put a network round trip inside
    the WebSocket handshake, where a slow response costs both players the match.
    The refresh cron is what keeps this pool stocked.
    """
    if playlist_id:
        qs = catalog.playable(pools.playlist_tracks(playlist_id), directed=False)
        picks = list(qs.order_by('?')[:count])
    else:
        picks = pools.pick_mixed_tracks(count)
    if picks:
        return picks
    # Empty or unrefreshed categories must not end the match before it starts:
    # fall back to the whole filtered catalogue, then to anything playable.
    for qs in (
        catalog.playable(Track.objects.all(), directed=False),
        Track.objects.filter(has_preview=True),
    ):
        picks = list(qs.order_by('?')[:count])
        if picks:
            return picks
    return []


# ─────────────────────────────────────────────────────────────────────────────
# Matchmaking
# ─────────────────────────────────────────────────────────────────────────────

class MatchmakingConsumer(AsyncWebsocketConsumer):
    """
    Handles matchmaking queue.  Connect with:
      ws/duel/queue/?token=<jwt>&playlist=<optional_uuid>
    Events sent to client:
      {type: "queued",      elo: <int>}
      {type: "match_found", match_id, opponent: {username, elo}, playlist: {id, name} | null}
    Events received from client:
      {type: "cancel"}
    """

    matching_task: asyncio.Task[None] | None = None
    # None only until connect() authenticates; disconnect() checks for that, and
    # nothing else runs before it is set.
    user: 'User' = None  # type: ignore[assignment]

    async def connect(self) -> None:
        user = self.scope['user']
        if not user.is_authenticated:
            await self.close(code=4001)
            return

        self.user = user
        self.personal_group = f'queue_user_{user.id}'

        qs = _parse_qs(self.scope)
        self.playlist_id = qs.get('playlist') or None

        await self.accept()
        await self.channel_layer.group_add(self.personal_group, self.channel_name)

        elo_obj = await self._get_or_create_elo()
        self.current_elo = elo_obj.elo

        await self._join_queue()
        await self.send(json.dumps({'type': 'queued', 'elo': self.current_elo}))

        self.matching_task = asyncio.create_task(self._match_loop())

    async def disconnect(self, code: int) -> None:
        if self.user is None:
            return
        if self.matching_task:
            self.matching_task.cancel()
        await self._leave_queue()
        await self.channel_layer.group_discard(self.personal_group, self.channel_name)

    async def receive(self, text_data: str) -> None:
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return
        if data.get('type') == 'cancel':
            await self.close()

    async def match_found(self, event: dict[str, Any]) -> None:
        """Dispatched by channel layer when a match is created."""
        await self.send(json.dumps({
            'type': 'match_found',
            'match_id': event['match_id'],
            'opponent': event['opponent'],
            'playlist': event['playlist'],
        }))

    # ── Matching loop ─────────────────────────────────────────────────────────

    async def _match_loop(self) -> None:
        elo_range = 100
        iterations = 0
        try:
            while True:
                iterations += 1
                if iterations % 6 == 0:  # every ~30s
                    elo_range += 50

                result = await self._try_create_match(elo_range)
                if result is None:
                    await asyncio.sleep(5)
                    continue

                match, opponent_user, playlist = result

                opp_elo = await self._get_elo(opponent_user)
                playlist_data = {'id': str(playlist.id), 'name': playlist.name} if playlist else None

                await self.channel_layer.group_send(self.personal_group, {
                    'type': 'match_found',
                    'match_id': str(match.id),
                    'opponent': {'username': opponent_user.username, 'elo': opp_elo},
                    'playlist': playlist_data,
                })
                await self.channel_layer.group_send(f'queue_user_{opponent_user.id}', {
                    'type': 'match_found',
                    'match_id': str(match.id),
                    'opponent': {'username': self.user.username, 'elo': self.current_elo},
                    'playlist': playlist_data,
                })
                return
        except asyncio.CancelledError:
            pass

    # ── DB helpers ────────────────────────────────────────────────────────────
    #
    # database_sync_to_async, never asgiref's bare sync_to_async: the wrapper is
    # what closes the thread's Postgres connection on the way out. A consumer's
    # worker thread outlives the socket, so with the bare version every player in
    # a duel pinned one connection for the whole match and nothing ever recycled
    # it — prod ran out of connection slots and every endpoint, not just the
    # WebSocket ones, started refusing to connect.

    @database_sync_to_async
    def _try_create_match(
        self, elo_range: int,
    ) -> 'tuple[DuelMatch, User, Playlist | None] | None':
        try:
            with transaction.atomic():
                my_entry = MatchmakingQueue.objects.select_for_update(nowait=True).get(user=self.user)
                now = timezone.now()
                my_entry.last_seen_at = now
                my_entry.save(update_fields=['last_seen_at'])

                opp = (
                    MatchmakingQueue.objects
                    .select_for_update(skip_locked=True)
                    .filter(
                        elo_at_join__gte=self.current_elo - elo_range,
                        elo_at_join__lte=self.current_elo + elo_range,
                        last_seen_at__gte=now - timedelta(seconds=QUEUE_ENTRY_STALE_AFTER),
                    )
                    .exclude(user=self.user)
                    .order_by('joined_at')
                    .select_related('user')
                    .first()
                )
                if not opp:
                    return None

                logger.info('[matchmaking] match found user=%s opp=%s', self.user.id, opp.user.id)
                playlist = my_entry.playlist or opp.playlist
                match = DuelMatch.objects.create(
                    player1=self.user,
                    player2=opp.user,
                    playlist=playlist,
                    status='waiting',
                    total_rounds=TOTAL_ROUNDS,
                )
                tracks = _pick_tracks(playlist.id if playlist else None, TOTAL_ROUNDS)
                for i, track in enumerate(tracks, 1):
                    DuelRound.objects.create(match=match, round_number=i, track=track)

                my_entry.delete()
                opp.delete()
                return match, opp.user, playlist
        except MatchmakingQueue.DoesNotExist:
            return None
        except Exception as e:
            logger.warning('[matchmaking] error user=%s: %s', self.user.id, e)
            return None

    @database_sync_to_async
    def _join_queue(self) -> None:
        MatchmakingQueue.objects.update_or_create(
            user=self.user,
            defaults={'elo_at_join': self.current_elo, 'playlist_id': self.playlist_id},
        )

    @database_sync_to_async
    def _leave_queue(self) -> None:
        MatchmakingQueue.objects.filter(user=self.user).delete()

    @database_sync_to_async
    def _get_or_create_elo(self) -> UserElo:
        obj, _ = UserElo.objects.get_or_create(user=self.user, defaults={'elo': 1000})
        return obj

    @database_sync_to_async
    def _get_elo(self, user: 'User') -> int:
        obj, _ = UserElo.objects.get_or_create(user=user, defaults={'elo': 1000})
        return obj.elo


# ─────────────────────────────────────────────────────────────────────────────
# Duel game
# ─────────────────────────────────────────────────────────────────────────────

class DuelConsumer(AsyncWebsocketConsumer):
    """
    Handles a 1v1 duel match.  Connect with:
      ws/duel/<match_id>/?token=<jwt>

    Round coordination uses per-match asyncio locks (_match_locks) so either
    player's consumer can start/resolve rounds. The round timer survives a single
    player disconnect — only when both players are gone is the match abandoned.
    """

    # None only until connect() sets them; disconnect() checks for that, and no
    # other handler can run before they are set.
    match_id: str = None  # type: ignore[assignment]
    player_num: int = None  # type: ignore[assignment]

    async def connect(self) -> None:
        user = self.scope['user']
        if not user.is_authenticated:
            await self.close(code=4001)
            return

        self.match_id = str(self.scope['url_route']['kwargs']['match_id'])
        self.group_name = f'duel_{self.match_id}'

        match = await self._load_match()
        if match is None or not match.is_player(user):
            await self.close(code=4003)
            return

        self.user = user
        self.match: DuelMatch = match
        self.player_num = 1 if match.player1_id == user.id else 2

        await self.accept()
        await self.channel_layer.group_add(self.group_name, self.channel_name)

        _connected.setdefault(self.match_id, set()).add(self.player_num)

        # Cancel any pending forfeit task for this player (they reconnected in time).
        forfeit_key = f'{self.match_id}_{self.player_num}'
        t = _forfeit_tasks.pop(forfeit_key, None)
        if t:
            t.cancel()

        if match.status in ('completed', 'abandoned'):
            # Match is already over — send the result so the client can show
            # the result screen instead of being stuck on the last round.
            await self._send_match_end_late(match)
        elif match.status == 'in_progress' and match.current_round > 0:
            # Reconnect: push current round state directly to this connection.
            await self._send_reconnect_state(match)
            # Notify the other player.
            await self.channel_layer.group_send(self.group_name, {
                'type': 'opponent_reconnected_event',
                'player_num': self.player_num,
            })
        else:
            if (not {1, 2}.issubset(_connected[self.match_id])
                    and self.match_id not in _no_show_tasks):
                _no_show_tasks[self.match_id] = asyncio.create_task(
                    self._cancel_if_opponent_never_joins(),
                )
            await self.channel_layer.group_send(self.group_name, {
                'type': 'player_ready',
                'player_num': self.player_num,
            })

    async def _cancel_if_opponent_never_joins(self) -> None:
        """Call the match off when the second player has not joined in time."""
        try:
            await asyncio.sleep(OPPONENT_JOIN_TIMEOUT)
        except asyncio.CancelledError:
            return
        _no_show_tasks.pop(self.match_id, None)
        if {1, 2}.issubset(_connected.get(self.match_id, set())):
            return
        if not await self._db_cancel_unstarted():
            return  # Started or ended meanwhile: nothing to call off.
        logger.info('[duel] match=%s cancelled: opponent never joined', self.match_id)
        await self.channel_layer.group_send(self.group_name, {
            'type': 'match_cancelled_event',
        })

    async def match_cancelled_event(self, event: dict[str, Any]) -> None:
        # Current apps go back to the queue on this message. Older ones do not
        # know it; closing the socket makes them reconnect, find the match
        # over, and get a match_end instead of loading forever.
        await self.send(json.dumps({'type': 'match_cancelled', 'reason': 'opponent_no_show'}))
        await self.close(code=4004)

    async def disconnect(self, code: int) -> None:
        if self.match_id is None:
            return
        _connected.get(self.match_id, set()).discard(self.player_num)

        still_connected = _connected.get(self.match_id, set())

        await self.channel_layer.group_send(self.group_name, {
            'type': 'peer_disconnected',
            'player_num': self.player_num,
        })

        if not still_connected:
            # Both players gone — tear everything down.
            timer = _round_timers.pop(self.match_id, None)
            if timer:
                timer.cancel()
            ready_timeout = _ready_timeouts.pop(self.match_id, None)
            if ready_timeout:
                ready_timeout.cancel()
            for pnum in (1, 2):
                t = _forfeit_tasks.pop(f'{self.match_id}_{pnum}', None)
                if t:
                    t.cancel()
            await self._maybe_abandon()
        else:
            # One player still connected — schedule forfeit for the one who left.
            match = await self._load_match_fresh()
            if match and match.status == 'in_progress' and match.current_round > 0:
                self._schedule_forfeit(self.player_num, match.current_round)

        await self.channel_layer.group_discard(self.group_name, self.channel_name)

        # Cleanup in-process state when no one is left
        if not _connected.get(self.match_id):
            _connected.pop(self.match_id, None)
            _resolved_rounds.pop(self.match_id, None)
            _audio_ready.pop(self.match_id, None)
            _round_begun.pop(self.match_id, None)
            _match_locks.pop(self.match_id, None)
            _round_started_at.pop(self.match_id, None)

    async def receive(self, text_data: str) -> None:
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return
        msg_type = data.get('type')
        if msg_type == 'submit_guess':
            await self._handle_submit_guess(data)
        elif msg_type == 'audio_ready':
            await self._handle_audio_ready()

    # ── Channel-layer event handlers ──────────────────────────────────────────

    async def player_ready(self, event: dict[str, Any]) -> None:
        """Both players connected → first consumer to acquire the lock fires round 1."""
        connected = _connected.get(self.match_id, set())
        if {1, 2}.issubset(connected):
            no_show = _no_show_tasks.pop(self.match_id, None)
            if no_show:
                no_show.cancel()
            lock = _match_locks.setdefault(self.match_id, asyncio.Lock())
            async with lock:
                match = await self._load_match_fresh()
                # Only start round 1 on a fresh match — not on reconnect.
                if (match and match.status == 'waiting' and match.current_round == 0
                        and self.match_id not in _round_timers
                        and not _ready_timeouts.get(self.match_id)):
                    await self._start_round(1)

    async def round_start_event(self, event: dict[str, Any]) -> None:
        await self.send(json.dumps({
            'type': 'round_start',
            'round': event['round'],
            'track': event['track'],
            'time_limit': ROUND_TIME_LIMIT,
        }))

    async def round_begin_event(self, event: dict[str, Any]) -> None:
        await self.send(json.dumps({
            'type': 'round_begin',
            'countdown': 3,
            'time_limit': event.get('time_limit', ROUND_TIME_LIMIT),
        }))

    async def opponent_submitted_event(self, event: dict[str, Any]) -> None:
        if event['player_num'] != self.player_num:
            await self.send(json.dumps({'type': 'opponent_submitted'}))

        await self._check_and_resolve()

    async def round_result_event(self, event: dict[str, Any]) -> None:
        is_p1 = self.player_num == 1
        await self.send(json.dumps({
            'type': 'round_result',
            'round': event['round'],
            'track': event['track'],
            'player': event['p1'] if is_p1 else event['p2'],
            'opponent': event['p2'] if is_p1 else event['p1'],
            'scores': {
                'player': event['scores']['p1'] if is_p1 else event['scores']['p2'],
                'opponent': event['scores']['p2'] if is_p1 else event['scores']['p1'],
            },
        }))

    async def match_end_event(self, event: dict[str, Any]) -> None:
        is_p1 = self.player_num == 1
        winner_raw = event['winner']  # 'p1' | 'p2' | 'draw'
        if winner_raw == 'draw':
            my_winner = 'draw'
        elif (winner_raw == 'p1' and is_p1) or (winner_raw == 'p2' and not is_p1):
            my_winner = 'player'
        else:
            my_winner = 'opponent'

        await self.send(json.dumps({
            'type': 'match_end',
            'winner': my_winner,
            'final_scores': {
                'player': event['scores']['p1'] if is_p1 else event['scores']['p2'],
                'opponent': event['scores']['p2'] if is_p1 else event['scores']['p1'],
            },
            'elo_change': {
                'player': event['elo_changes']['p1'] if is_p1 else event['elo_changes']['p2'],
                'opponent': event['elo_changes']['p2'] if is_p1 else event['elo_changes']['p1'],
            },
            'new_elo': {
                'player': event['new_elos']['p1'] if is_p1 else event['new_elos']['p2'],
                'opponent': event['new_elos']['p2'] if is_p1 else event['new_elos']['p1'],
            },
        }))

    async def peer_disconnected(self, event: dict[str, Any]) -> None:
        if event['player_num'] != self.player_num:
            await self.send(json.dumps({'type': 'opponent_disconnected'}))

    async def opponent_reconnected_event(self, event: dict[str, Any]) -> None:
        if event['player_num'] != self.player_num:
            await self.send(json.dumps({'type': 'opponent_reconnected'}))

    # ── Game logic (only player 1 coordinates) ────────────────────────────────

    async def _start_round(self, round_number: int) -> None:
        round_obj = await self._get_round(round_number)
        if round_obj is None:
            return
        await self._db_set_current_round(round_number)

        # Resolve the audio now: a stored preview URL is fifteen minutes from
        # being dead the moment Deezer signs it (see services/previews). Going
        # through the artist pool rather than /track/{id} means two players on
        # the same artist — and every other match on it in the same ten-minute
        # window — share one call instead of paying one per round.
        try:
            preview_url = await database_sync_to_async(previews.resolve)(round_obj.track) or ''
        except Exception:
            logger.warning('[start_round] preview lookup failed for track %s', round_obj.track.id)
            preview_url = ''

        # Reset audio-ready state for this round
        _audio_ready[self.match_id] = set()
        _round_begun[self.match_id] = False

        await self.channel_layer.group_send(self.group_name, {
            'type': 'round_start_event',
            'round': round_number,
            'track': {
                'id': str(round_obj.track.id),
                'preview_url': preview_url,
                'cover_url': round_obj.track.cover_url or '',
            },
        })

        # Wait up to 15s for both players to signal audio loaded, then fire round_begin
        timeout = asyncio.create_task(self._audio_ready_timeout(round_number))
        _ready_timeouts[self.match_id] = timeout

    async def _audio_ready_timeout(self, round_number: int) -> None:
        """Fires round_begin after 15s if both players haven't signalled audio_ready."""
        try:
            await asyncio.sleep(15)
            await self._fire_round_begin(round_number)
        except asyncio.CancelledError:
            pass

    async def _handle_audio_ready(self) -> None:
        match = await self._load_match_fresh()
        if match is None or match.current_round == 0:
            return
        round_number = match.current_round
        _audio_ready.setdefault(self.match_id, set()).add(self.player_num)
        connected = _connected.get(self.match_id, set())
        if connected and connected.issubset(_audio_ready.get(self.match_id, set())):
            timeout = _ready_timeouts.pop(self.match_id, None)
            if timeout:
                timeout.cancel()
            await self._fire_round_begin(round_number)

    async def _fire_round_begin(self, round_number: int) -> None:
        # Guard: check-and-set before any await so concurrent callers are safe
        if _round_begun.get(self.match_id):
            return
        _round_begun[self.match_id] = True

        await self.channel_layer.group_send(self.group_name, {
            'type': 'round_begin_event',
            'round': round_number,
            'time_limit': ROUND_TIME_LIMIT,
            'started_at': time.time(),
        })
        self._begin_round_timer(round_number)

        # If a player is already disconnected when the round begins, start their
        # forfeit immediately with the same grace-period logic.
        connected = _connected.get(self.match_id, set())
        for pnum in (1, 2):
            if pnum not in connected:
                self._schedule_forfeit(pnum, round_number)

    def _begin_round_timer(self, round_number: int) -> None:
        if self.match_id not in _round_timers:
            _round_started_at[self.match_id] = time.time()
            timer = asyncio.create_task(self._round_timer(round_number))
            _round_timers[self.match_id] = timer

    def _schedule_forfeit(self, player_num: int, round_number: int) -> None:
        key = f'{self.match_id}_{player_num}'
        existing = _forfeit_tasks.pop(key, None)
        if existing:
            existing.cancel()
        # Only derive grace from elapsed time when the round timer is actively
        # running. If the round hasn't started yet (player disconnected during
        # audio loading), _round_started_at holds the *previous* round's time
        # and would produce a near-zero — or zero — grace period, causing an
        # immediate forfeit before the new round even begins.
        if self.match_id in _round_timers:
            elapsed = time.time() - _round_started_at.get(self.match_id, time.time())
            remaining = max(0.0, ROUND_TIME_LIMIT - elapsed)
            grace = min(30.0, remaining)
        else:
            grace = 30.0
        logger.info('[forfeit] scheduling p%s match=%s round=%s grace=%.1fs',
                    player_num, self.match_id, round_number, grace)
        task = asyncio.create_task(self._forfeit_after(player_num, round_number, grace))
        _forfeit_tasks[key] = task

    async def _forfeit_after(self, player_num: int, round_number: int, delay: float) -> None:
        try:
            logger.info('[forfeit] scheduled p%s match=%s in %.1fs', player_num, self.match_id, delay)
            await asyncio.sleep(delay)
            logger.info('[forfeit] firing p%s match=%s round=%s', player_num, self.match_id, round_number)
            await self._forfeit_player(player_num, round_number)
        except asyncio.CancelledError:
            logger.info('[forfeit] cancelled p%s match=%s', player_num, self.match_id)
        except Exception:
            logger.exception('[forfeit] ERROR p%s match=%s round=%s', player_num, self.match_id, round_number)

    async def _forfeit_player(self, player_num: int, round_number: int) -> None:
        """Auto-submit 0 pts for a disconnected player, then resolve the round.
        Resolves immediately regardless of whether the other player submitted —
        they get credit for whatever they guessed (0 if they didn't)."""
        await self._db_forfeit_round(round_number, player_num)
        lock = _match_locks.setdefault(self.match_id, asyncio.Lock())
        async with lock:
            timer = _round_timers.pop(self.match_id, None)
            if timer:
                timer.cancel()
            await self._resolve_round(round_number)

    async def _send_match_end_late(self, match: DuelMatch) -> None:
        """Send match_end to a player who reconnects after the match finished."""
        is_p1 = self.player_num == 1
        my_score = match.player1_score if is_p1 else match.player2_score
        opp_score = match.player2_score if is_p1 else match.player1_score
        if match.winner_id is None:
            winner = 'draw'
        elif (is_p1 and match.winner_id == match.player1_id) or \
             (not is_p1 and match.winner_id == match.player2_id):
            winner = 'player'
        else:
            winner = 'opponent'
        new_elo = await self._get_player_elo()
        await self.send(json.dumps({
            'type': 'match_end',
            'winner': winner,
            'final_scores': {'player': my_score, 'opponent': opp_score},
            'elo_change': {'player': 0, 'opponent': 0},
            'new_elo': {'player': new_elo, 'opponent': 0},
        }))

    @database_sync_to_async
    def _get_player_elo(self) -> int:
        user_id = self.match.player1_id if self.player_num == 1 else self.match.player2_id
        obj, _ = UserElo.objects.get_or_create(user_id=user_id, defaults={'elo': 1000})
        return obj.elo

    async def _send_reconnect_state(self, match: DuelMatch) -> None:
        """Push current round state directly to a reconnecting player."""
        round_obj = await self._get_round(match.current_round)
        if round_obj is None:
            return

        elapsed = time.time() - _round_started_at.get(self.match_id, time.time())
        time_remaining = max(0, int(ROUND_TIME_LIMIT - elapsed))
        round_active = self.match_id in _round_timers
        logger.info('[reconnect] p%s match=%s round=%s round_active=%s time_remaining=%s',
                    self.player_num, self.match_id, match.current_round, round_active, time_remaining)

        is_p1 = self.player_num == 1
        await self.send(json.dumps({
            'type': 'reconnect_state',
            'round': match.current_round,
            'total_rounds': match.total_rounds,
            'track': {
                'id': str(round_obj.track.id),
                # Resolved, not read from the row: a player who reconnects is
                # by definition arriving late, which is exactly when the stored
                # URL has expired.
                'preview_url': await database_sync_to_async(previews.resolve)(round_obj.track) or '',
                'cover_url': round_obj.track.cover_url or '',
            },
            'time_remaining': time_remaining if round_active else 0,
            'round_active': round_active,
            'scores': {
                'player': match.player1_score if is_p1 else match.player2_score,
                'opponent': match.player2_score if is_p1 else match.player1_score,
            },
        }))

    async def _round_timer(self, round_number: int) -> None:
        try:
            await asyncio.sleep(ROUND_TIME_LIMIT)
            logger.info('[timer] expired round=%s match=%s', round_number, self.match_id)
            _round_timers.pop(self.match_id, None)
            lock = _match_locks.setdefault(self.match_id, asyncio.Lock())
            async with lock:
                await self._resolve_round(round_number)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception('[timer] ERROR round=%s match=%s', round_number, self.match_id)

    async def _handle_submit_guess(self, data: dict[str, Any]) -> None:
        match = await self._load_match_fresh()
        if match is None or match.status not in ('waiting', 'in_progress'):
            return

        round_number = match.current_round
        if round_number == 0:
            return

        round_obj = await self._get_round(round_number)
        if round_obj is None:
            return

        # Guard: already submitted
        if self.player_num == 1 and round_obj.player1_submitted_at is not None:
            return
        if self.player_num == 2 and round_obj.player2_submitted_at is not None:
            return

        track_id = str(data.get('track_id', ''))
        snippets_used = max(1, min(5, int(data.get('snippets_used', 1))))
        # Not a UUID comparison: one song has many Deezer releases, so naming
        # it off the wrong one has to count. Shared with the solo endpoint so a
        # guess is never right in one mode and wrong in the other.
        is_correct = await self._db_check_guess(round_obj.track_id, track_id)
        points = SNIPPET_POINTS.get(snippets_used, 0) if is_correct else 0

        await self._db_save_guess(round_obj.id, is_correct, points, snippets_used)

        await self.channel_layer.group_send(self.group_name, {
            'type': 'opponent_submitted_event',
            'player_num': self.player_num,
        })

        await self._check_and_resolve()

    async def _check_and_resolve(self) -> None:
        lock = _match_locks.setdefault(self.match_id, asyncio.Lock())
        async with lock:
            match = await self._load_match_fresh()
            if match is None:
                return
            round_obj = await self._get_round(match.current_round)
            if round_obj is None:
                return
            connected = _connected.get(self.match_id, set())
            should_resolve = (
                round_obj.both_submitted
                or (1 not in connected and round_obj.player2_submitted_at is not None)
                or (2 not in connected and round_obj.player1_submitted_at is not None)
            )
            if should_resolve:
                timer = _round_timers.pop(self.match_id, None)
                if timer:
                    timer.cancel()
                await self._resolve_round(match.current_round)

    async def _resolve_round(self, round_number: int) -> None:
        """Called under _match_locks. Belt-and-suspenders guard against double-resolve."""
        resolved = _resolved_rounds.setdefault(self.match_id, set())
        if round_number in resolved:
            return
        resolved.add(round_number)

        # Cancel the audio-ready timeout so it can't fire round_begin after the
        # round has already been resolved (e.g., via immediate forfeit).
        timeout = _ready_timeouts.pop(self.match_id, None)
        if timeout:
            timeout.cancel()

        # Cancel any pending forfeit tasks — but never the currently running task,
        # since _resolve_round is sometimes called from within a forfeit task itself.
        # Cancelling the caller would inject CancelledError at the next await here,
        # aborting the resolve before round_result_event is sent.
        current = asyncio.current_task()
        for pnum in (1, 2):
            t = _forfeit_tasks.pop(f'{self.match_id}_{pnum}', None)
            if t and t is not current:
                t.cancel()

        round_obj = await self._get_round(round_number)
        if round_obj is None:
            return

        match = await self._load_match_fresh()
        if match is None:
            return

        p1_pts = round_obj.player1_points   # 0 if didn't submit (default)
        p2_pts = round_obj.player2_points
        new_p1 = match.player1_score + p1_pts
        new_p2 = match.player2_score + p2_pts
        await self._db_update_scores(new_p1, new_p2)

        await self.channel_layer.group_send(self.group_name, {
            'type': 'round_result_event',
            'round': round_number,
            'track': {
                'title': round_obj.track.title,
                'artist': round_obj.track.artist,
                'cover_url': round_obj.track.cover_url or '',
            },
            'p1': {
                'correct': bool(round_obj.player1_correct),
                'points': p1_pts,
                'snippets_used': round_obj.player1_snippets_used,
            },
            'p2': {
                'correct': bool(round_obj.player2_correct),
                'points': p2_pts,
                'snippets_used': round_obj.player2_snippets_used,
            },
            'scores': {'p1': new_p1, 'p2': new_p2},
        })

        # Detach the sleep+transition so _resolve_round returns immediately.
        # When called from within an event handler (e.g. opponent_submitted_event),
        # Django Channels blocks the consumer's event queue until the handler
        # coroutine fully returns — meaning the round_result_event we just sent
        # to the group would pile up unprocessed behind the sleeping handler,
        # causing player 1 to receive round_result far too late (after round_start
        # for the next round has already arrived, cancelling the reveal overlay).
        async def _transition() -> None:
            try:
                await asyncio.sleep(NEXT_ROUND_DELAY)
                if round_number >= match.total_rounds:
                    await self._end_match(new_p1, new_p2)
                else:
                    await self._start_round(round_number + 1)
            except Exception:
                logger.exception('[transition] ERROR match=%s after round=%s', self.match_id, round_number)

        asyncio.create_task(_transition())

    async def _end_match(self, p1_score: int, p2_score: int) -> None:
        winner_id: uuid.UUID | None
        if p1_score > p2_score:
            p1_result, p2_result, winner_str, winner_id = 'win', 'loss', 'p1', self.match.player1_id
        elif p2_score > p1_score:
            p1_result, p2_result, winner_str, winner_id = 'loss', 'win', 'p2', self.match.player2_id
        else:
            p1_result, p2_result, winner_str, winner_id = 'draw', 'draw', 'draw', None

        p1_elo, p2_elo, p1_change, p2_change = await self._db_update_elos(p1_result, p2_result)
        await self._db_finalize(winner_id)

        await self.channel_layer.group_send(self.group_name, {
            'type': 'match_end_event',
            'winner': winner_str,
            'scores': {'p1': p1_score, 'p2': p2_score},
            'elo_changes': {'p1': p1_change, 'p2': p2_change},
            'new_elos': {'p1': p1_elo, 'p2': p2_elo},
        })

    # ── DB helpers ────────────────────────────────────────────────────────────

    @database_sync_to_async
    def _load_match(self) -> DuelMatch | None:
        try:
            return DuelMatch.objects.select_related('player1', 'player2').get(id=self.match_id)
        except DuelMatch.DoesNotExist:
            return None

    @database_sync_to_async
    def _load_match_fresh(self) -> DuelMatch | None:
        try:
            return DuelMatch.objects.get(id=self.match_id)
        except DuelMatch.DoesNotExist:
            return None

    @database_sync_to_async
    def _get_round(self, round_number: int) -> DuelRound | None:
        try:
            # django-stubs wants a UUID for `match_id`; Django coerces the str.
            return DuelRound.objects.select_related('track').get(  # type: ignore[misc]
                match_id=self.match_id, round_number=round_number,
            )
        except DuelRound.DoesNotExist:
            return None

    @database_sync_to_async
    def _db_set_current_round(self, round_number: int) -> None:
        DuelMatch.objects.filter(id=self.match_id).update(
            current_round=round_number, status='in_progress',
        )

    @database_sync_to_async
    def _db_check_guess(self, answer_track_id: uuid.UUID, guess_track_id: str) -> bool:
        answer = Track.objects.filter(id=answer_track_id).first()
        if answer is None or not guess_track_id:
            return False
        return catalog.check_guess(answer, guess_track_id=guess_track_id)

    @database_sync_to_async
    def _db_save_guess(
        self, round_id: int, is_correct: bool, points: int, snippets_used: int,
    ) -> None:
        from django.utils import timezone as tz
        now = tz.now()
        if self.player_num == 1:
            DuelRound.objects.filter(id=round_id, player1_submitted_at__isnull=True).update(
                player1_correct=is_correct,
                player1_points=points,
                player1_snippets_used=snippets_used,
                player1_submitted_at=now,
            )
        else:
            DuelRound.objects.filter(id=round_id, player2_submitted_at__isnull=True).update(
                player2_correct=is_correct,
                player2_points=points,
                player2_snippets_used=snippets_used,
                player2_submitted_at=now,
            )

    @database_sync_to_async
    def _db_update_scores(self, p1_score: int, p2_score: int) -> None:
        DuelMatch.objects.filter(id=self.match_id).update(
            player1_score=p1_score, player2_score=p2_score,
        )

    @database_sync_to_async
    def _db_update_elos(self, p1_result: str, p2_result: str) -> tuple[int, int, int, int]:
        with transaction.atomic():
            p1_obj, _ = UserElo.objects.select_for_update().get_or_create(
                user_id=self.match.player1_id, defaults={'elo': 1000},
            )
            p2_obj, _ = UserElo.objects.select_for_update().get_or_create(
                user_id=self.match.player2_id, defaults={'elo': 1000},
            )
            old_p1, old_p2 = p1_obj.elo, p2_obj.elo
            p1_obj.update(opponent_elo=old_p2, result=p1_result)
            p2_obj.update(opponent_elo=old_p1, result=p2_result)
            return p1_obj.elo, p2_obj.elo, p1_obj.elo - old_p1, p2_obj.elo - old_p2

    @database_sync_to_async
    def _db_finalize(self, winner_id: uuid.UUID | None) -> None:
        DuelMatch.objects.filter(id=self.match_id).update(
            status='completed', winner_id=winner_id,
        )

    @database_sync_to_async
    def _db_cancel_unstarted(self) -> bool:
        return DuelMatch.objects.filter(
            id=self.match_id, status='waiting', current_round=0,
        ).update(status='abandoned') == 1

    @database_sync_to_async
    def _maybe_abandon(self) -> None:
        DuelMatch.objects.filter(id=self.match_id, status='in_progress').update(
            status='abandoned',
        )

    @database_sync_to_async
    def _db_forfeit_round(self, round_number: int, player_num: int) -> None:
        from django.utils import timezone as tz
        now = tz.now()
        # django-stubs wants a UUID for `match_id`; Django coerces the str.
        if player_num == 1:
            DuelRound.objects.filter(  # type: ignore[misc]
                match_id=self.match_id,
                round_number=round_number,
                player1_submitted_at__isnull=True,
            ).update(
                player1_correct=False,
                player1_points=0,
                player1_snippets_used=0,
                player1_submitted_at=now,
            )
        else:
            DuelRound.objects.filter(  # type: ignore[misc]
                match_id=self.match_id,
                round_number=round_number,
                player2_submitted_at__isnull=True,
            ).update(
                player2_correct=False,
                player2_points=0,
                player2_snippets_used=0,
                player2_submitted_at=now,
            )
