from django.contrib.auth import get_user_model
from rest_framework import serializers
from .models import Artist, Track, GameScore, UserBest, UserElo, DuelMatch, DuelRound

User = get_user_model()


def _resolved_preview(track: Track) -> str | None:
    """
    The URL the view resolved for this round.

    `preview_url` is no longer a column — Deezer's are valid for fifteen
    minutes, so storing one means storing dead audio. The view sets it as a
    plain attribute after resolving it; a track that never went through that
    path simply has no audio to offer.
    """
    return getattr(track, 'preview_url', None)


class TrackSerializer(serializers.ModelSerializer):
    """
    Full track payload, including the answer.

    Only served to v1 clients, which judge guesses locally and cannot work
    without it. See TrackRoundSerializer for what v2 gets.
    """
    preview_url = serializers.SerializerMethodField()

    def get_preview_url(self, track: Track) -> str | None:
        return _resolved_preview(track)

    class Meta:
        model = Track
        fields = ('id', 'title', 'artist', 'preview_url', 'cover_url', 'release_year', 'genre')
        read_only_fields = fields


class TrackRoundSerializer(serializers.ModelSerializer):
    """
    What a v2 client needs to *play* a round — deliberately not the answer.

    Title, artist and cover art are withheld until the guess comes back from
    /guess/. The old payload shipped all three alongside the audio, so the
    answer was readable in the network trace before the player had heard a
    note.
    """
    preview_url = serializers.SerializerMethodField()

    def get_preview_url(self, track: Track) -> str | None:
        return _resolved_preview(track)

    class Meta:
        model = Track
        fields = ('id', 'preview_url')
        read_only_fields = fields


class TrackAnswerSerializer(serializers.ModelSerializer):
    """The reveal, returned by /guess/ once the round is decided."""
    class Meta:
        model = Track
        fields = ('id', 'title', 'artist', 'cover_url', 'release_year', 'genre')
        read_only_fields = fields


class TrackSearchSerializer(serializers.ModelSerializer):
    """Lightweight serializer for autocomplete search — no preview URL."""
    class Meta:
        model = Track
        fields = ('id', 'title', 'artist', 'cover_url')
        read_only_fields = fields


class ArtistSerializer(serializers.ModelSerializer):
    """
    An artist the player can pick.

    `name` and `picture_url` keep the shape the app already consumes;
    `deezer_id` is what new clients send back, so a pick is pinned to one
    Deezer entity instead of an ambiguous name.
    """
    picture_url = serializers.CharField(allow_null=True)
    known_for = serializers.SerializerMethodField()

    class Meta:
        model = Artist
        fields = ('deezer_id', 'name', 'picture_url', 'nb_fan', 'known_for')
        read_only_fields = fields

    def get_known_for(self, artist: Artist) -> str | None:
        # Filled by the view, and only for a name the list shows more than
        # once: see `known_for_homonyms`.
        return self.context.get('known_for', {}).get(artist.deezer_id)


def known_for_homonyms(artists: list[Artist]) -> dict[int, str]:
    """
    The best-known song of each artist whose name another row shares.

    Deezer holds six different acts called "Mavi", all with a photo, and the
    picker showed nothing else to tell them apart: a player who wanted the
    rapper took the first row and got a Turkish singer. One title under the
    name is enough to tell them apart. Names seen once get nothing, which
    keeps this to a handful of lookups on the rare page that needs any.
    """
    from collections import Counter
    from .services.matching import normalize_query
    counts = Counter(normalize_query(a.name) for a in artists)
    known_for: dict[int, str] = {}
    for artist in artists:
        if artist.deezer_id is None or counts[normalize_query(artist.name)] < 2:
            continue
        title = (
            Track.objects.filter(deezer_artist_id=artist.deezer_id)
            .order_by('-rank', 'id')
            .values_list('title', flat=True)
            .first()
        )
        if title:
            known_for[artist.deezer_id] = title
    return known_for


class GuessSerializer(serializers.Serializer):
    """
    A guess against an open round.

    `round_token` names the song being played. The guess itself can arrive as
    our own track UUID (what the autocomplete returns), a Deezer track ID, or
    a bare title/artist pair; all of them are accepted so the client is never
    stuck holding a handle the server will not take. Omitting the guess
    entirely means "I give up" and returns the answer.
    """
    round_token = serializers.CharField()
    guess_track_id = serializers.UUIDField(required=False, allow_null=True)
    guess_deezer_id = serializers.IntegerField(required=False, allow_null=True)
    guess_title = serializers.CharField(required=False, allow_blank=True, default='')
    guess_artist = serializers.CharField(required=False, allow_blank=True, default='')


class NextSongRequestSerializer(serializers.Serializer):
    """
    The body of POST /api/game/next-song/. See NextSongView.

    The lists are capped by the view (most recent kept); the bound here only
    stops a request from making the server parse an absurd amount of JSON.
    """
    playlist = serializers.UUIDField(required=False, allow_null=True)
    artist = serializers.CharField(required=False, allow_blank=True, default='')
    artist_id = serializers.IntegerField(required=False, allow_null=True)
    mix = serializers.BooleanField(required=False, default=False)
    exclude = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list, max_length=1000,
    )
    recent = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list, max_length=1000,
    )


class GameScoreSubmitSerializer(serializers.Serializer):
    genre = serializers.CharField(required=False, allow_blank=True, default='')
    artist_filter = serializers.CharField(required=False, allow_blank=True, default='')
    difficulty = serializers.ChoiceField(choices=['easy', 'medium', 'hard'], default='medium')
    songs_played = serializers.IntegerField(min_value=0)
    songs_correct = serializers.IntegerField(min_value=0)
    best_streak = serializers.IntegerField(min_value=0)
    total_score = serializers.IntegerField(min_value=0)
    session_uuid = serializers.UUIDField(required=False, allow_null=True)
    is_partial = serializers.BooleanField(required=False, default=False)


class GameScoreSerializer(serializers.ModelSerializer):
    class Meta:
        model = GameScore
        fields = (
            'id', 'genre', 'artist_filter', 'difficulty',
            'songs_played', 'songs_correct', 'best_streak', 'total_score', 'played_at',
        )
        read_only_fields = fields


class UserBestSerializer(serializers.ModelSerializer):
    per_genre = serializers.JSONField()

    class Meta:
        model = UserBest
        fields = (
            'best_score_overall', 'best_streak_overall',
            'total_songs_played', 'total_songs_correct', 'per_genre',
        )
        read_only_fields = fields


class MigrateGuestStatsSerializer(serializers.Serializer):
    best_score = serializers.IntegerField(min_value=0)
    best_streak = serializers.IntegerField(min_value=0)
    songs_played = serializers.IntegerField(min_value=0)
    songs_correct = serializers.IntegerField(min_value=0)


class LeaderboardUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ('id', 'username')
        read_only_fields = fields


class LeaderboardEntrySerializer(serializers.ModelSerializer):
    user = LeaderboardUserSerializer(read_only=True)

    class Meta:
        model = GameScore
        fields = (
            'id', 'user', 'genre', 'artist_filter',
            'total_score', 'best_streak', 'songs_played', 'songs_correct', 'played_at',
        )
        read_only_fields = fields


# ── Duel serializers ──────────────────────────────────────────────────────────

class UserEloSerializer(serializers.ModelSerializer):
    rank = serializers.SerializerMethodField()

    class Meta:
        model = UserElo
        fields = ('elo', 'wins', 'losses', 'draws', 'rank')
        read_only_fields = fields

    def get_rank(self, obj: UserElo) -> int:
        return UserElo.objects.filter(elo__gt=obj.elo).count() + 1


class DuelRoundSerializer(serializers.ModelSerializer):
    track_title = serializers.CharField(source='track.title', read_only=True)
    track_artist = serializers.CharField(source='track.artist', read_only=True)
    track_cover = serializers.URLField(source='track.cover_url', read_only=True)

    class Meta:
        model = DuelRound
        fields = (
            'round_number',
            'track_title', 'track_artist', 'track_cover',
            'player1_correct', 'player1_points', 'player1_snippets_used',
            'player2_correct', 'player2_points', 'player2_snippets_used',
        )
        read_only_fields = fields


class DuelMatchSerializer(serializers.ModelSerializer):
    player1_username = serializers.CharField(source='player1.username', read_only=True)
    player2_username = serializers.CharField(source='player2.username', read_only=True)
    playlist_name = serializers.CharField(source='playlist.name', read_only=True, default=None)
    rounds = DuelRoundSerializer(many=True, read_only=True)

    class Meta:
        model = DuelMatch
        fields = (
            'id', 'status',
            'player1_username', 'player2_username',
            'playlist_name',
            'total_rounds', 'current_round',
            'player1_score', 'player2_score',
            'rounds',
            'created_at', 'updated_at',
        )
        read_only_fields = fields


class DuelLeaderboardEntrySerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    rank = serializers.SerializerMethodField()

    class Meta:
        model = UserElo
        fields = ('username', 'elo', 'wins', 'losses', 'draws', 'rank')
        read_only_fields = fields

    def get_rank(self, obj: UserElo) -> int:
        return self.context.get('ranks', {}).get(obj.user_id, 0)
