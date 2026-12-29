"""
The catalogue: Deezer as the source of truth, the database as its cache.

The game used to play from a closed list — 206 artists in
`curated_artists.json`, seeded offline. An artist not on that list did not
exist, and neither did any song outside an artist's seeded top ten. This module
inverts that: anything Deezer knows is playable, and every track the game
touches is written through to `tracks` on the way past. The catalogue grows
itself with use, so the hot paths keep serving from Postgres rather than from
a live API call.

## Two kinds of pick, two different rules

The distinction that runs through this file is whether the *player* chose the
artist:

* **Directed** — the player picked an artist. No popularity threshold at all.
  We pull that exact Deezer artist entity's discography, so an act with 200
  fans plays perfectly well and no stray cover can turn up: we are no longer
  searching by name.
* **Undirected** — a category, a duel, anything where the game chooses. Here
  the song has to be recognisable or the round is unplayable, so the quality
  floor from `CatalogSetting` applies.

Getting this backwards in either direction is a visible bug: a floor on
directed picks silently blocks the niche artist a player deliberately asked
for, and no floor on undirected picks fills a Pop round with karaoke.

## What is filtered, and what never is

Filtering applies to what the game *plays at you*. It never applies to what it
*accepts as an answer* — a live cut is a poor snippet but a perfectly correct
guess. Answer acceptance lives in `matching.py` and deliberately knows nothing
about ranks or fan counts.
"""

import logging
import math
import time
from datetime import timedelta
from typing import Any, Callable, Iterable, Optional

from django.db import IntegrityError, transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone

from ..models import (
    Artist,
    CatalogSetting,
    SearchEnrichment,
    SearchMiss,
    Track,
)
from . import background, typos
from .cache_utils import cache_delete, cache_get, cache_set
from .deezer_http import DeezerHttp
from .deezer_service import DeezerService
from .matching import (
    answer_matches,
    is_collab_credit,
    is_junk_artist,
    is_non_song,
    is_variant_title,
    normalize_artist,
    normalize_query,
    normalize_title,
    song_key,
)

logger = logging.getLogger(__name__)

# Fields refreshed on an existing row when a richer payload arrives. The
# player-visible identity (title, artist) is never overwritten: it is what the
# normalised answer keys were built from.
_REFRESHABLE = (
    'cover_url', 'contributors',
    'release_year', 'genre', 'rank', 'deezer_artist_id', 'duration',
)


def settings_row() -> CatalogSetting:
    return CatalogSetting.get_solo()


# ── Artists ──────────────────────────────────────────────────────────────────

def upsert_artist(payload: dict) -> Optional[Artist]:
    """Persist a Deezer artist payload. Returns None for an unusable payload."""
    deezer_id = payload.get('id')
    name = (payload.get('name') or '').strip()
    if not deezer_id or not name:
        return None

    picture = (
        payload.get('picture_xl') or payload.get('picture_big') or
        payload.get('picture_medium') or payload.get('picture_small') or
        payload.get('picture') or None
    )

    artist, created = Artist.objects.get_or_create(
        deezer_id=deezer_id,
        defaults={
            'name': name,
            'picture_url': picture,
            'nb_fan': payload.get('nb_fan') or 0,
        },
    )
    if created:
        return artist

    changed = []
    # `nb_fan` is absent from search payloads and present on /artist/{id}; only
    # let a real number move it, so a lighter payload cannot zero it out.
    if payload.get('nb_fan') and payload['nb_fan'] != artist.nb_fan:
        artist.nb_fan = payload['nb_fan']
        changed.append('nb_fan')
    if picture and picture != artist.picture_url:
        artist.picture_url = picture
        changed.append('picture_url')
    if name != artist.name:
        artist.name = name
        changed.extend(['name', 'norm_name'])
    if changed:
        artist.save()
    return artist


# ── Enrichment: growing the catalogue without making anyone wait ─────────────
#
# Deezer is an ETL dependency, not a request dependency. The search box answers
# from Postgres; the live call that teaches the catalogue a new song happens
# after the response has gone out.
#
# The one exception is a query with *no* local answer at all. That is precisely
# the case the open catalogue was built for — a player looking for an act we
# have never held — and showing them an empty list to save a single API call is
# the wrong trade. So an empty result pays one live call, once, and the
# deduplication below means it stays once.

# Below this many results, the catalogue clearly does not know the query well.
ENRICH_BELOW = 5

# How long a query stays marked as enriched. Long, because the answer barely
# changes: "despacito" gets one live call a week across every player, not four
# hundred a day. This is what turns enrichment from a per-request cost into a
# per-query one.
ENRICH_DEDUP_TTL = 60 * 60 * 24 * 7

# A player is waiting on the synchronous path, so the Deezer budget there is
# tighter than the default. Missing the window costs an empty dropdown, which
# is what they had anyway.
SYNC_MAX_WAIT = 1.0


def _claim(kind: str, query: str) -> bool:
    """
    True if this caller is the one that should enrich `query`.

    Recorded in Postgres rather than the cache, which is the whole point: see
    `SearchEnrichment` for why a claim cannot survive in Redis, and what it
    cost when it did not.
    """
    norm = normalize_query(query)[:255]
    if not norm:
        return False

    now = timezone.now()
    try:
        _, created = SearchEnrichment.objects.get_or_create(
            kind=kind, norm_query=norm, defaults={'enriched_at': now},
        )
    except IntegrityError:
        # Another worker inserted the same claim between the read and the write.
        return False
    if created:
        return True

    # An expired claim is up for grabs, but by one caller only: filtering on
    # the age inside the UPDATE makes this a compare-and-swap, so a second
    # worker arriving at the same moment updates no rows and stands down.
    stale_before = now - timedelta(seconds=ENRICH_DEDUP_TTL)
    return bool(
        SearchEnrichment.objects
        .filter(kind=kind, norm_query=norm, enriched_at__lt=stale_before)
        .update(enriched_at=now)
    )


def purge_expired_claims() -> int:
    """
    Drop enrichment claims old enough to be re-taken. Returns how many went.

    Semantically a no-op — `_claim` already hands an expired row to the next
    caller — so this is only about size. It exists because the cache these
    moved out of expired them for free, and a table does not: without a sweep
    the row count would climb with every distinct query ever typed.
    """
    stale_before = timezone.now() - timedelta(seconds=ENRICH_DEDUP_TTL)
    deleted, _ = (
        SearchEnrichment.objects.filter(enriched_at__lt=stale_before, state__in=['legacy', 'succeeded', 'empty']).delete()
    )
    return deleted


def _release(kind: str, query: str) -> None:
    """
    Drop a claim so the query can be enriched again.

    Used when the enrichment never actually ran. Keeping the claim would mean
    the query goes unenriched for a week on the strength of one busy moment.
    """
    norm = normalize_query(query)[:255]
    if norm:
        SearchEnrichment.objects.filter(kind=kind, norm_query=norm).delete()


def _enrich_later(fn: Callable[..., Any], kind: str, query: str) -> None:
    """Queue enrichment to run after the response. Silent if already claimed."""
    if not _claim(kind, query):
        return
    if not background.submit(fn, query):
        _release(kind, query)


def _enrich_now(fn: Callable[..., Any], kind: str, query: str) -> Optional[list]:
    """
    Enrich inline, for a query with nothing to show.

    Returns what was imported, or None if the query was already claimed or the
    call failed. Returning the rows matters: a local query cannot always
    reproduce Deezer's matching — searching `band` returns "Karaoke Kings",
    which no `icontains` on our side will ever find — so the caller needs the
    option of using these directly rather than re-reading the table.

    A claimed query that is still empty has been looked up before and Deezer
    genuinely has nothing; calling again would spend quota to learn that twice.
    """
    if not _claim(kind, query):
        return None
    try:
        return fn(query, max_wait=SYNC_MAX_WAIT)
    except Exception:
        logger.exception('inline enrichment failed for %r', query)
        _release(kind, query)
        return None


def _record_miss(query: str) -> None:
    """
    Remember a query the catalogue could not answer at all.

    These are the crawler's seeds. A missing artist is invisible from the
    inside — nobody files a bug for a search that returned nothing, they leave
    a one-star review — so this table is the only signal that says which part
    of the catalogue to grow next.
    """
    norm = normalize_query(query)[:255]
    if not norm:
        return
    try:
        _, created = SearchMiss.objects.get_or_create(
            norm_query=norm, defaults={'query': query[:255]},
        )
        if not created:
            SearchMiss.objects.filter(norm_query=norm).update(hits=F('hits') + 1)
    except IntegrityError:
        # Another worker recorded the same miss first.
        pass


def sync_artists_from_tracks(infos: Iterable[dict]) -> None:
    """
    Keep `artists` complete as tracks arrive.

    Artist artwork used to be copied onto every track row; migration 0016 moved
    it to `artists`, which only works if every artist a track mentions actually
    has a row there. Chart and album imports carry the artist's id, name and
    picture in the track payload but never went through `upsert_artist`, so
    without this an artist could own five hundred tracks and still be missing
    from artist search.

    Two queries regardless of batch size: one read, one write. Names are never
    overwritten — a track payload credits whoever is billed on that release,
    which for a feature is not the artist the row is about.
    """
    names: dict[int, str] = {}
    pictures: dict[int, str] = {}
    for info in infos:
        artist_id = info.get('deezer_artist_id')
        if not artist_id:
            continue
        if info.get('artist'):
            names.setdefault(artist_id, info['artist'])
        if info.get('artist_picture_url'):
            pictures.setdefault(artist_id, info['artist_picture_url'])

    if not names:
        return

    existing = {
        a.deezer_id: a for a in Artist.objects.filter(deezer_id__in=list(names))
    }

    created, updated = [], []
    for artist_id, name in names.items():
        artist = existing.get(artist_id)
        picture = pictures.get(artist_id)
        if artist is None:
            new = Artist(deezer_id=artist_id, name=name, picture_url=picture)
            # bulk_create skips save(), which is where these are maintained.
            new.norm_name = normalize_artist(name)
            new.is_junk = is_junk_artist(name)
            created.append(new)
        elif picture and not artist.picture_url:
            artist.picture_url = picture
            updated.append(artist)

    if created:
        Artist.objects.bulk_create(created, ignore_conflicts=True, batch_size=500)
    if updated:
        Artist.objects.bulk_update(updated, ['picture_url'], batch_size=500)


def search_artists(query: str, limit: int = 25) -> list[Artist]:
    """
    Artist autocomplete over the whole of Deezer, ranked by followers.

    Deezer's own ordering cannot be used as-is: `q=weeknd` puts "Weeknd"
    (2 101 fans) above "The Weeknd" (14 659 544) and mixes in "The Retro
    Weeknd", a covers act. Sorting on `nb_fan` is what puts the artist the
    player meant at the top.

    Junk acts are ranked last rather than removed — someone searching for a
    karaoke channel by name should still find it. Only `is_blocked` hides an
    artist outright.
    """
    from django.conf import settings
    if getattr(settings, 'SEARCH_BACKEND', 'legacy') in ('meili', 'postgres'):
        from .search import search
        return search('artists', query, limit=limit)['rows']

    query = (query or '').strip()
    if len(query) < 2:
        return []

    artists = _local_artists(query, limit)

    # Stand-ins built from a track's artist *name* have no Deezer ID, so they
    # cannot be pinned to an entity, carry no artwork and cannot start a
    # directed session. They are a fallback, not coverage — counting them here
    # would suppress the enrichment that turns them into real artists, and the
    # seeded catalogue's three hundred name-only acts would stay name-only
    # forever.
    real = [a for a in artists if a.deezer_id]

    if len(real) < ENRICH_BELOW:
        if real:
            # We have something to show, so the round-trip can happen after the
            # response. The next keystroke, 350 ms later, sees the new rows.
            _enrich_later(_enrich_artists, 'artists', query)
        else:
            # Nothing at all locally. This is the case the open catalogue
            # exists for — a player looking for an act we have never heard of —
            # so it is worth one live call before showing an empty list.
            fetched = _enrich_now(_enrich_artists, 'artists', query)
            if fetched:
                # Keep any name-only stand-ins alongside the real entities:
                # Deezer does not necessarily know an act we hold tracks for.
                known = {a.deezer_id for a in fetched}
                artists = fetched + [
                    a for a in artists if a.deezer_id not in known
                ]

    artists = [a for a in artists if not is_collab_credit(a.name, a.picture_url)]
    norm = normalize_artist(query)
    artists.sort(key=lambda a: (a.is_junk, _match_tier(a, norm), -a.nb_fan))
    return artists[:limit]


#: How well a name answers the query, best first. Sorting on audience *alone*
#: was the previous rule, and it is why a player searching "nes" was shown The
#: Rolling Sto*nes*, Eva*nes*cence and Ge*nes*is while the act actually called
#: NeS — 67 774 fans against their millions — never appeared. Popularity is a
#: tiebreaker *within* a tier, never across them: that keeps the reason the
#: audience sort was introduced (of the several acts named "Weeknd", the one
#: with 14.6M fans is the one meant) while restoring the relevance it dropped.
TIER_EXACT = 0
TIER_PREFIX = 1
TIER_WORD = 2
TIER_ANYWHERE = 3


def _match_tier(artist: Artist, norm: str) -> int:
    name = artist.norm_name or normalize_artist(artist.name)
    if name == norm:
        return TIER_EXACT
    if name.startswith(norm):
        return TIER_PREFIX
    # norm_name is space-separated, so a later word starting with the query is
    # exactly one preceded by a space. Spelled out rather than done with a
    # regex because the test database is SQLite and `\y` is Postgres-only.
    if f' {norm}' in name:
        return TIER_WORD
    return TIER_ANYWHERE


def resolve_artist(name: str) -> Optional[Artist]:
    """
    The Deezer entity for an artist *name*, or None if there is no safe match.

    Goes straight to Deezer rather than through `search_artists`, which is
    tuned for a player typing: it answers from the local table and only calls
    out when the catalogue looks thin. Correct for autocomplete, useless for a
    caller whose entire purpose is to resolve one name.

    Refuses anything whose normalised name is not the one asked for. Deezer's
    artist search is fuzzy — `q=weeknd` returns a 2 101-fan namesake above the
    real one, plus a covers act called "The Retro Weeknd" — so accepting the
    top result would attach the wrong identity to a whole discography, silently
    and permanently.
    """
    wanted = normalize_artist(name)
    if not wanted:
        return None
    candidates = [a for a in _enrich_artists(name) if a.deezer_id and a.norm_name == wanted]
    if not candidates:
        return None
    # Several acts can share a name exactly; the one with the audience is the
    # one a player means.
    return max(candidates, key=lambda a: a.nb_fan)


def _enrich_artists(query: str, max_wait: Optional[float] = None) -> list[Artist]:
    """Pull Deezer's artist results for `query` into the catalogue."""
    artists = []
    for payload in _deezer(max_wait).search_artists(query, limit=25):
        artist = upsert_artist(payload)
        if artist and not artist.is_blocked:
            artists.append(artist)
    return artists


def _local_artists(query: str, limit: int) -> list[Artist]:
    """
    Artists we can name without Deezer.

    Mostly one table, since migration 0016 gave every artist with a Deezer ID a
    row and `sync_artists_from_tracks` keeps it that way.

    The second pass survives for the artists that migration *could not* reach:
    `artists` is keyed on the Deezer ID, so an act whose tracks were all seeded
    before that column existed has nowhere to live. There are still around
    three hundred of them, and dropping this would have made every one of them
    unsearchable while leaving them perfectly playable by name — the exact
    "your app doesn't have my artist" complaint this whole change is meant to
    remove.

    Rows built here are unsaved stand-ins with no Deezer ID; the client falls
    back to playing them by name. They carry no artwork: that moved to
    `artists`, and an artist we have no row for has no artwork to show.
    """
    norm = normalize_artist(query)

    # One tier at a time, each ordered before it is cut. The single query this
    # replaces had no `order_by` at all, so `[:limit]` took whichever thirty
    # rows Postgres happened to reach first — "nes" matches 3 293 artists, and
    # the one actually called NeS was dropped before anything ranked it. The
    # result was not merely badly ordered, it was non-deterministic.
    found: list[Artist] = []
    seen: set[int] = set()
    for condition in (
        Q(norm_name=norm),
        Q(norm_name__startswith=norm),
        Q(norm_name__contains=f' {norm}'),
        # Last resort, and the old behaviour: the query buried somewhere
        # inside. Reached only when the tiers above cannot fill the list.
        Q(name__icontains=query) | Q(norm_name__contains=norm),
    ):
        if len(found) >= limit:
            break
        # Artist rows here, then the legacy name strings below.
        rows: Any = (
            Artist.objects.filter(condition, is_blocked=False)
            .exclude(pk__in=seen)
            .order_by('is_junk', '-nb_fan')[: limit - len(found)]
        )
        for artist in rows:
            seen.add(artist.pk)
            found.append(artist)

    if len(found) >= limit:
        return found

    known = {a.norm_name for a in found}
    rows = (
        Track.objects.filter(artist__icontains=query, deezer_artist_id__isnull=True)
        .values_list('artist', flat=True)
        .order_by('artist')
        .distinct()
    )
    for name in rows:
        if len(found) >= limit:
            break
        if normalize_artist(name) in known:
            continue
        known.add(normalize_artist(name))
        # An unsaved stand-in: the primary key is legitimately None until saved.
        found.append(Artist(deezer_id=None, name=name, nb_fan=0))  # type: ignore[misc]
    return found


# ── Tracks ───────────────────────────────────────────────────────────────────

def _playable_payload(info: dict) -> bool:
    """A payload with no preview is unplayable whatever else is true of it."""
    return bool(info.get('preview_url') and info.get('title') and info.get('artist'))


@transaction.atomic
def upsert_track(info: dict) -> Optional[Track]:
    """
    Write one extracted track payload through to the catalogue.

    Keyed on `deezer_id`, which is unique as of migration 0011 — one row per
    *release*, not per song.

    That distinction matters. Matching on the normalised (title, artist)
    identity instead would fold the remix, the live take and the album cut into
    a single row, and since a newer preview URL always wins, importing
    "Blinding Lights (Live)" would quietly replace the studio audio behind a
    row still titled "Blinding Lights" — a round playing a live recording while
    claiming to be the single. Releases stay separate here; collapsing them is
    the job of `matching`, which decides answers, and of `search_tracks`, which
    decides what the player sees.

    The one identity-based lookup left is for rows seeded before Deezer IDs
    were recorded: those are adopted rather than duplicated, which is how the
    original curated catalogue gains its IDs over time.
    """
    if not (info.get('title') and info.get('artist')):
        return None

    sync_artists_from_tracks([info])
    deezer_id = info.get('deezer_id')
    track = None
    if deezer_id:
        track = Track.objects.filter(deezer_id=deezer_id).first()
        if track is None:
            # No row for this release yet. Adopt a legacy row for the same song
            # only if it has no Deezer ID of its own — otherwise this really is
            # a new release and deserves its own row.
            track = Track.objects.filter(
                norm_title=normalize_title(info['title']),
                norm_artist=normalize_artist(info['artist']),
                deezer_id__isnull=True,
            ).first()
    else:
        track = Track.objects.filter(
            norm_title=normalize_title(info['title']),
            norm_artist=normalize_artist(info['artist']),
        ).first()

    if track is None:
        try:
            return Track.objects.create(
                title=info['title'],
                contributors=info.get('contributors') or [],
                artist=info['artist'],
                has_preview=bool(info.get('preview_url')),
                cover_url=info.get('cover_url'),
                deezer_id=deezer_id,
                deezer_artist_id=info.get('deezer_artist_id'),
                release_year=info.get('release_year'),
                genre=info.get('genre'),
                rank=info.get('rank') or 0,
                duration=info.get('duration') or None,
                is_curated=bool(info.get('is_curated')),
                last_seen_at=timezone.now(),
            )
        except IntegrityError:
            # Another worker imported the same track between the lookup and
            # the insert. Theirs is as good as ours.
            return Track.objects.filter(deezer_id=deezer_id).first()

    changed = ['last_seen_at']
    track.last_seen_at = timezone.now()
    # One-way: a track that has appeared in a chart keeps that standing even if
    # a later open-search import touches the same row.
    if info.get('is_curated') and not track.is_curated:
        track.is_curated = True
        changed.append('is_curated')
    if deezer_id and not track.deezer_id:
        track.deezer_id = deezer_id
        changed.append('deezer_id')
    if not track.has_preview and info.get('preview_url'):
        # Answer-only payloads cannot establish audio availability.
        track.has_preview = True
        changed.append('has_preview')
    for field in _REFRESHABLE:
        value = info.get(field)
        if not value:
            continue
        # Only ever fill a gap, to avoid churning good data on every import.
        if not getattr(track, field) or (field == 'contributors' and track.contributors != value):
            setattr(track, field, value)
            changed.append(field)
    track.save(update_fields=set(changed))
    return track


def upsert_tracks(payloads: Iterable[dict], fallback_genre: Optional[str] = None) -> list[Track]:
    """
    Extract and persist a batch of raw Deezer track payloads.

    Goes through `bulk_upsert_tracks` rather than looping over `upsert_track`:
    a fifty-result search used to cost about a hundred sequential queries, and
    it ran on the request path of every keystroke.
    """
    deezer = DeezerService()
    infos = [
        deezer.extract_track_info(payload, fallback_genre=fallback_genre)
        for payload in payloads
    ]
    return bulk_upsert_tracks(infos)


def bulk_upsert_tracks(infos: Iterable[dict]) -> list[Track]:
    """
    Persist many extracted payloads in a handful of queries.

    Same rules as `upsert_track` — keyed on `deezer_id`, adopting ID-less
    legacy rows for the same song, and only ever filling gaps — but resolved
    set-at-a-time instead of row-at-a-time.

    Two things `bulk_create` does not do for us, both of which are silent
    corruption if forgotten: it bypasses `Model.save()`, so `norm_title` and
    `norm_artist` have to be computed here (they are what makes a guess match),
    and it bypasses `auto_now_add`, so `created_at` has to be set explicitly.
    """
    infos = [i for i in infos if i and i.get('title') and i.get('artist')]
    if not infos:
        return []

    now = timezone.now()

    # Deezer can return the same track twice in one page; last one wins, which
    # matches the row-at-a-time behaviour.
    by_deezer_id: dict[int, dict] = {}
    without_id: list[dict] = []
    for info in infos:
        if info.get('deezer_id'):
            by_deezer_id[info['deezer_id']] = info
        else:
            without_id.append(info)

    existing = {
        t.deezer_id: t
        for t in Track.objects.filter(deezer_id__in=list(by_deezer_id))
    }

    # Rows seeded before Deezer IDs were recorded are adopted rather than
    # duplicated. Only rows with no ID of their own qualify: anything else is
    # genuinely a different release.
    identities = {
        (normalize_title(i['title']), normalize_artist(i['artist']))
        for did, i in by_deezer_id.items() if did not in existing
    }
    identities |= {
        (normalize_title(i['title']), normalize_artist(i['artist']))
        for i in without_id
    }
    legacy: dict[tuple[str, str], Track] = {}
    track: Track | None
    if identities:
        candidates = Track.objects.filter(
            norm_title__in=[t for t, _ in identities],
            norm_artist__in=[a for _, a in identities],
        )
        for track in candidates:
            key = (track.norm_title, track.norm_artist)
            if key not in identities:
                continue
            # An ID-less row can be adopted; one that already has an ID is a
            # different release and must be left alone.
            if track.deezer_id is None or key not in legacy:
                legacy.setdefault(key, track)

    creates: list[Track] = []
    updates: list[Track] = []
    changed_fields: set[str] = set()
    seen: list[Track] = []

    for info in list(by_deezer_id.values()) + without_id:
        deezer_id = info.get('deezer_id')
        identity = (normalize_title(info['title']), normalize_artist(info['artist']))
        track = existing.get(deezer_id) if deezer_id else None
        if track is None:
            candidate = legacy.get(identity)
            if candidate is not None and (candidate.deezer_id is None or not deezer_id):
                track = candidate

        if track is None:
            track = Track(
                title=info['title'],
                contributors=info.get('contributors') or [],
                artist=info['artist'],
                search_title=normalize_query(info['title']),
                search_artist=normalize_query(info['artist']),
                norm_title=identity[0],
                norm_artist=identity[1],
                has_preview=bool(info.get('preview_url')),
                cover_url=info.get('cover_url'),
                deezer_id=deezer_id,
                deezer_artist_id=info.get('deezer_artist_id'),
                release_year=info.get('release_year'),
                genre=info.get('genre'),
                rank=info.get('rank') or 0,
                duration=info.get('duration') or None,
                is_curated=bool(info.get('is_curated')),
                is_variant=is_variant_title(info['title']),
                is_non_song=is_non_song(info['title'], info.get('duration') or None),
                last_seen_at=now,
                created_at=now,
            )
            creates.append(track)
            # Claim the identity so a second release in the same batch does not
            # also try to adopt it.
            legacy.setdefault(identity, track)
            seen.append(track)
            continue

        track.last_seen_at = now
        changed_fields.add('last_seen_at')
        if info.get('is_curated') and not track.is_curated:
            track.is_curated = True
            changed_fields.add('is_curated')
        if deezer_id and not track.deezer_id:
            track.deezer_id = deezer_id
            changed_fields.add('deezer_id')
        if not track.has_preview and info.get('preview_url'):
            track.has_preview = True
            changed_fields.add('has_preview')
        for field in _REFRESHABLE:
            value = info.get(field)
            if not value:
                continue
            if not getattr(track, field) or (field == 'contributors' and track.contributors != value):
                setattr(track, field, value)
                changed_fields.add(field)
        # bulk_update bypasses save(), so the derived flag is kept in step here.
        non_song = is_non_song(track.title, track.duration)
        if non_song != track.is_non_song:
            track.is_non_song = non_song
            changed_fields.add('is_non_song')
        updates.append(track)
        seen.append(track)

    sync_artists_from_tracks(infos)

    if creates:
        # Sorted on the identity Postgres indexes, because ignore_conflicts only
        # settles who wins a collision — not the order the rows are locked in.
        # Two workers importing the same Deezer page in the orders they happened
        # to receive it each held an index tuple the other was waiting on, and
        # Postgres broke the tie by killing one with `deadlock detected`. A total
        # order every worker agrees on means the second one queues instead.
        creates.sort(key=lambda t: (t.deezer_id or 0, t.norm_title, t.norm_artist))
        # ignore_conflicts because another worker may be importing the same
        # search results right now; theirs is as good as ours.
        Track.objects.bulk_create(creates, ignore_conflicts=True, batch_size=200)
    if updates and changed_fields:
        # Same reasoning as the sort above: concurrent updates touching one row
        # set deadlock just as readily as concurrent inserts.
        updates.sort(key=lambda t: str(t.pk))
        Track.objects.bulk_update(updates, sorted(changed_fields), batch_size=200)

    return seen


# ── Quality floor (undirected picks only) ────────────────────────────────────

JUNK_ARTISTS_CACHE_KEY = 'junk_artist_ids_v2'
JUNK_ARTISTS_SHARED_TTL = 300
# Process-local tier in front of the shared cache, for the same reason
# CatalogSetting keeps one: this list is read on every undirected pick, and
# next-song is the second busiest endpoint there is.
JUNK_ARTISTS_LOCAL_TTL = 30
_junk_artists_local: Optional[tuple[float, list[int]]] = None


def junk_artist_ids() -> list[int]:
    """
    Cached soft-quality exclusions for undirected picks.

    Hard blocks are read directly by playable(), including directed sessions.

    Materialised rather than left lazy, which is the whole point. As a queryset
    this went into `playable()` as a *subquery*, so Postgres re-derived it on
    every round — a parallel sequential scan of 428k artists to find the 728
    that are flagged, on the hot path of every game. The list itself is small
    and changes only when the crawler flags a covers act or an admin blocks
    someone, so it caches well; `clear_junk_artist_cache()` drops it when it
    does change.
    """
    global _junk_artists_local

    if _junk_artists_local is not None:
        expires_at, ids = _junk_artists_local
        if time.monotonic() < expires_at:
            return ids

    ids = cache_get(JUNK_ARTISTS_CACHE_KEY)
    if ids is None:
        ids = list(
            Artist.objects
            .filter(is_junk=True)
            .values_list('deezer_id', flat=True)
        )
        cache_set(JUNK_ARTISTS_CACHE_KEY, ids, JUNK_ARTISTS_SHARED_TTL)

    _junk_artists_local = (time.monotonic() + JUNK_ARTISTS_LOCAL_TTL, ids)
    return ids


def clear_junk_artist_cache() -> None:
    """Forget the memoised junk list, both tiers."""
    global _junk_artists_local

    _junk_artists_local = None
    cache_delete(JUNK_ARTISTS_CACHE_KEY)


def playable(qs: QuerySet, directed: bool = False) -> QuerySet:
    """
    Restrict a track queryset to what is worth playing.

    `directed=True` means the player named the artist, so only the hard
    requirements apply: there has to be audio, and it has to be a song rather
    than album filler such as a voice note (see matching.is_non_song). Everything else — the rank
    floor, the follower floor, the variant and junk exclusions — is about not
    handing someone a karaoke cover when *we* did the choosing.
    """
    # Audio is resolved by Deezer track ID at play time, so a row without one
    # can never be played however much metadata it carries. Before previews
    # became ephemeral such a row could still be served from its stored URL;
    # now it would only ever produce a 503.
    qs = qs.filter(has_preview=True, deezer_id__isnull=False, is_non_song=False).exclude(
        deezer_artist_id__in=Artist.objects.filter(is_blocked=True).values('pk'),
    )
    if directed:
        return qs

    config = settings_row()

    return (
        # Variants are answers, not rounds. See Track.is_variant for why this
        # has to be a stored column rather than a title check here.
        qs.exclude(is_variant=True)
        .filter(
            # Curated: it came from a Deezer chart or editorial playlist, which
            # is a stronger popularity signal than any threshold we could set.
            Q(is_curated=True)
            # rank 0 means *unknown*, not unpopular. Every track seeded before
            # the column existed has it, and those came from a hand-picked list
            # of 206 artists — exactly the material the floor is meant to
            # protect. Reading 0 as "below the floor" would empty the pool on
            # the day this deploys.
            | Q(rank=0)
            | Q(rank__gte=config.min_track_rank)
        )
        .exclude(deezer_artist_id__in=junk_artist_ids())
    )


def exclude_songs(qs: QuerySet, tracks: Iterable[Track | tuple[str, str]]) -> QuerySet:
    """
    Drop every release of the songs `tracks` already covers.

    Deezer ships one row per *release*, so a song the player has already heard
    is still in the pool under its other releases: "Superstition" is in the
    catalogue twice, once from `Talking Book` and once from a `Number 1's`
    compilation, with different Deezer IDs, different covers and — because
    Deezer counts popularity per release — ranks 400 000 apart. Excluding what
    has been played by primary key let the same song open two rounds of the
    same run with two different snippets.

    `tracks` may be Track instances or `(norm_title, norm_artist)` pairs.
    """
    pairs = {
        t if isinstance(t, tuple) else (t.norm_title, t.norm_artist)
        for t in tracks
    }
    pairs.discard(('', ''))
    if not pairs:
        return qs
    clause = Q()
    for norm_title, norm_artist in pairs:
        clause |= Q(norm_title=norm_title, norm_artist=norm_artist)
    return qs.exclude(clause)


#: Why a payload was turned away, in the order the floor tests them. Kept as
#: stable slugs rather than prose because `crawl_artists --floor-report` groups
#: on them and a report is read by comparing runs.
REJECT_NO_AUDIO = 'no-audio'
REJECT_JUNK_ARTIST = 'junk-artist'
REJECT_VARIANT = 'variant'
REJECT_RANK = 'rank-below-floor'
REJECT_ARTIST_FANS = 'artist-below-fan-floor'


def payload_rejection(
    info: dict,
    artist: Optional[Artist],
    directed: bool,
    curated: bool = False,
) -> Optional[str]:
    """
    Why the floor would turn this payload away, or None if it passes.

    The reason is the whole point: a bare yes/no cannot tell you whether a run
    is being trimmed of karaoke covers or of genuinely popular tracks whose
    artist simply has few Deezer followers, and those call for opposite
    decisions. `is_playable_payload` is the boolean view of this function —
    one implementation, so a report can never drift from the filter it describes.

    `curated` means the payload came from a Deezer chart or editorial playlist.
    Those skip the popularity floors, because the source already did that job —
    and did it better. Deezer's follower counts track its own European
    listenership, so a global floor quietly guts every category outside that
    market: at 50 000 fans, "Top J-Pop" keeps 7 tracks of 61 (median follower
    count of the rejects: 7 879) and Bollywood keeps 15 of 100. Those are hits,
    not junk.

    What still applies everywhere: there has to be audio, it must not be a
    karaoke or tribute act, and it must not be an alternate release.
    """
    if not _playable_payload(info):
        return REJECT_NO_AUDIO
    if directed:
        return None

    if is_junk_artist(info.get('artist', '')):
        return REJECT_JUNK_ARTIST
    if is_variant_title(info.get('title', '')):
        return REJECT_VARIANT
    if curated:
        return None

    config = settings_row()
    if (info.get('rank') or 0) < config.min_track_rank:
        return REJECT_RANK
    if artist is not None and artist.nb_fan and artist.nb_fan < config.min_artist_fans:
        return REJECT_ARTIST_FANS
    return None


def is_playable_payload(
    info: dict,
    artist: Optional[Artist],
    directed: bool,
    curated: bool = False,
) -> bool:
    """Whether the floor would store this payload. See `payload_rejection`."""
    return payload_rejection(info, artist, directed, curated) is None


# ── Directed play: one artist's catalogue ────────────────────────────────────

def ensure_artist_tracks(deezer_artist_id: int, minimum: int = 30) -> list[Track]:
    """
    Make sure the catalogue holds enough of one artist to play a session.

    Called when a player picks an artist. Pulls the top 50 first — enough for
    almost every session — and only walks the albums when that comes up short,
    because album paging costs one Deezer request per album.

    No popularity floor is applied anywhere in here: the player asked for this
    artist by ID.
    """
    config = settings_row()
    artist = Artist.objects.filter(deezer_id=deezer_artist_id).first()
    deezer = DeezerService()

    if artist is None:
        payload = deezer.get_artist(deezer_artist_id)
        if payload:
            artist = upsert_artist(payload)

    fresh = (
        artist is not None
        and artist.top_refreshed_at is not None
        and timezone.now() - artist.top_refreshed_at
        < timedelta(days=config.artist_top_ttl_days)
    )

    existing = list(playable(
        Track.objects.filter(deezer_artist_id=deezer_artist_id), directed=True,
    ))
    directed_fresh = (
        artist is not None and artist.directed_refreshed_at is not None
        and timezone.now() - artist.directed_refreshed_at
        < timedelta(days=config.artist_top_ttl_days)
    )
    # A small discography is still a completed refresh. Rewalking its albums
    # on every round cannot manufacture the missing thirty tracks.
    # Keep retrying an empty pool: provider methods may return [] on an outage.
    # A background top-only crawl must not suppress the first album walk.
    if existing and (directed_fresh or (fresh and len(existing) >= minimum)):
        return existing

    picture = artist.picture_url if artist else None
    imported = _import_artist_top(deezer, deezer_artist_id, picture)

    if len(imported) < minimum:
        imported = _import_artist_albums(
            deezer, deezer_artist_id, picture, wanted=minimum, already=imported,
        )

    if artist is not None:
        artist.top_refreshed_at = timezone.now()
        artist.directed_refreshed_at = artist.top_refreshed_at
        artist.save(update_fields=['top_refreshed_at', 'directed_refreshed_at'])

    return list(playable(
        Track.objects.filter(deezer_artist_id=deezer_artist_id), directed=True,
    ))


def _import_artist_top(deezer: DeezerService, artist_id: int, picture: Optional[str]) -> list[Track]:
    payloads = deezer.get_artist_top_tracks(artist_id, limit=50)
    return _persist_artist_payloads(deezer, payloads, artist_id, picture)


def _import_artist_albums(
    deezer: DeezerService,
    artist_id: int,
    picture: Optional[str],
    wanted: int,
    already: list[Track],
) -> list[Track]:
    """Walk the discography until `wanted` playable tracks exist, or albums run out."""
    collected_ids = {track.deezer_id for track in already}
    pending = []
    for album in deezer.get_artist_albums(artist_id, limit=25):
        if len(collected_ids) >= wanted:
            break
        album_id = album.get('id')
        if not album_id:
            continue
        payloads = deezer.get_album_tracks(album_id, limit=50)
        # Album track payloads carry no album object, so the cover has to be
        # grafted on from the album we are walking or the round loses its art.
        cover = album.get('cover_xl') or album.get('cover_big') or album.get('cover_medium')
        for payload in payloads:
            payload.setdefault('album', {})
            if cover:
                payload['album'].setdefault('cover_xl', cover)
        pending.extend(payloads)
        collected_ids.update(
            payload['id'] for payload in payloads
            if payload.get('id') and payload.get('preview')
            and payload.get('title') and payload.get('artist', {}).get('name')
        )
    # Keep the necessary provider calls, but persist all album pages together:
    # artist lookups, track lookups and writes must not repeat for every album.
    return list(already) + _persist_artist_payloads(deezer, pending, artist_id, picture)


def _persist_artist_payloads(
    deezer: DeezerService,
    payloads: list[dict],
    artist_id: int,
    picture: Optional[str],
) -> list[Track]:
    infos = []
    for payload in payloads:
        info = deezer.extract_track_info(payload)
        # Album and top endpoints sometimes credit a featured artist as the
        # main one; pin the entity the player actually chose so the session
        # filter still finds these rows.
        info['deezer_artist_id'] = info.get('deezer_artist_id') or artist_id
        # Album track payloads carry an artist object with an id and a name but
        # no picture, so the artwork has to come from the artist we are walking
        # or their row never gets one. Only for rows that are actually about
        # them: a feature credited on one of these tracks is a different entity,
        # and `sync_artists_from_tracks` would create it wearing the walked
        # artist's face. That is how one photo ended up on fifteen artists.
        if (
            picture
            and info['deezer_artist_id'] == artist_id
            and not info.get('artist_picture_url')
        ):
            info['artist_picture_url'] = picture
        infos.append(info)
    return bulk_upsert_tracks(infos)


# ── Guess autocomplete ───────────────────────────────────────────────────────

# How many releases of a title the query names exactly are added to the
# candidates, on top of the most popular substring matches.
TITLE_MATCHES = 50

# Score multiplier for a result whose title is exactly what was typed.
TITLE_MATCH_BOOST = 3.0


# A search box query is a handful of words; past that it is noise, and every
# extra token is another LIKE over the table.
MAX_QUERY_TOKENS = 6

# Shortest token a `%contains%` match may use. A trigram index stores three
# character sequences, so below three it cannot answer at all and Postgres falls
# back to reading every row: measured on prod, `%20%` takes 1282ms across three
# parallel workers where `%202%` takes 48ms on the index. Autocomplete fires per
# keystroke and a third of real queries carry a word this short — `do it`,
# `mi manc`, `U2` — so that fallback was the single biggest source of CPU
# saturation on the box.
TRIGRAM_MIN_CHARS = 3


def _query_filter(query: str, prefix: str = 'startswith') -> Optional[Q]:
    """
    The rows a query matches. `prefix` is the lookup for "starts with": the
    popular pass swaps it for one its own index answers, see `_top_ranked`.
    """
    def starts(field: str, value: str) -> Q:
        return Q(**{f'{field}__{prefix}': value})

    tokens = normalize_query(query).split()[:16]
    if not tokens:
        return None
    if all(len(t) < 3 for t in tokens):
        phrase = ' '.join(tokens)
        matches = starts('search_title', phrase) | starts('search_artist', phrase)
        if len(tokens) > 1 and all(len(t) > 1 for t in tokens):
            crossed = Q()
            for token in tokens:
                crossed &= starts('search_title', token) | starts('search_artist', token)
            matches |= crossed
        return matches
    combined = Q()
    for token in tokens:
        if len(token) < 3:
            combined &= (starts('search_title', token) | Q(search_title__contains=' '+token)
                         | starts('search_artist', token) | Q(search_artist__contains=' '+token))
        else:
            # Full search fields retain every word in the original credits and
            # are maintained on import/save (and by PostgreSQL triggers).
            # Repeating the same match against UPPER(raw fields) doubles the
            # trigram branches and heap rechecks on large catalogues.
            combined &= (Q(search_title__contains=token) | Q(search_artist__contains=token))
    return combined


def search_tracks(query: str, limit: int = 30) -> list[Track]:
    """Return compatible track suggestions; the configured backend owns discovery."""
    from django.conf import settings
    if getattr(settings, 'SEARCH_BACKEND', 'legacy') in ('meili', 'postgres'):
        from .search import search
        return search('tracks', query, limit=limit)['rows']

    query = (query or '').strip()
    if len(query) < 2:
        return []

    matches = _query_filter(query)
    if matches is None:
        return []

    results = _dedupe(_candidates(matches, query), limit, query)

    if len(results) < ENRICH_BELOW:
        if results:
            _enrich_later(_enrich_tracks, 'tracks', query)
        else:
            imported = _enrich_now(_enrich_tracks, 'tracks', query)
            if imported is None:
                # Claimed already: someone searched this within the week. Show
                # what Deezer matched for them, or this player would get an
                # empty list for a query that worked a minute ago.
                results = _dedupe(_remembered_matches(query), limit)
            else:
                # Re-read rather than use the imported rows directly: the
                # dedup and ranking below have to see the whole catalogue's
                # releases of a song, not just the ones this call happened to
                # return.
                results = _dedupe(_candidates(matches, query), limit, query)
                if not results:
                    close = [t for t in imported if typos.resembles(query, t.title, t.artist)]
                    _remember_matches(query, close)
                    results = _dedupe(close, limit)
            if not results:
                _record_miss(query)

    return results


def _remember_matches(query: str, tracks: list[Track]) -> None:
    """
    Keep Deezer's matches for a query with its enrichment claim.

    Stored in Postgres beside the claim, for the reason the claim itself moved
    there: Redis evicts under memory pressure, and a list that vanished early
    would leave the next player an empty dropdown while the claim still held.
    """
    norm = normalize_query(query)[:255]
    if norm and tracks:
        SearchEnrichment.objects.filter(kind='tracks', norm_query=norm).update(
            track_ids=[str(track.id) for track in tracks],
        )


def _remembered_matches(query: str) -> list[Track]:
    norm = normalize_query(query)[:255]
    ids = (
        SearchEnrichment.objects
        .filter(kind='tracks', norm_query=norm)
        .values_list('track_ids', flat=True)
        .first()
    )
    return list(Track.objects.filter(id__in=ids)) if ids else []


def _enrich_tracks(query: str, max_wait: Optional[float] = None) -> list[Track]:
    """Pull Deezer's track results for `query` into the catalogue."""
    payloads = _deezer(max_wait).search_track(query, limit=50).get('data', [])
    return upsert_tracks(payloads) if payloads else []


def _deezer(max_wait: Optional[float] = None) -> DeezerService:
    """A client whose patience matches whether anyone is waiting on it."""
    if max_wait is None:
        return DeezerService()
    return DeezerService(http=DeezerHttp(max_wait=max_wait))


# Ceilings on a candidate lane, in milliseconds. A lane whose
# matches number in the hundreds of thousands — two-letter word prefixes
# (`hu`, `ke`), or several short words (`la do`, `no re`) — has to read every
# match from disk before it can sort by rank: measured on prod, 3.5 to 5.6 s
# alone, and 111 s once a few players typed at the same moment, long enough to
# stall every other request the process was serving. Past this ceiling the
# lane is dropped, and the player gets the other lanes now, with the next
# keystroke narrowing the query anyway. The substring lane carries most
# results, so it gets more room than the word-prefix lane, which only adds
# later-word matches to a two-letter query.
MATCHES_LANE_TIMEOUT_MS = 3000
WORD_PREFIX_LANE_TIMEOUT_MS = 1000
POPULAR_LANE_TIMEOUT_MS = 1000
# When every word has one or two letters (`do it`, `no me`) the full lane reads
# hundreds of thousands of rows and mostly ran out its 3 s for nothing. With
# popular matches already in hand it only gets a short chance to add to them.
SHORT_WORDS_LANE_TIMEOUT_MS = 500
# Same idea for any other words, once the popular matches alone fill the 30 rows
# shown twice over. With fewer the full lane keeps its time: `all to well` has 4
# popular matches, and what the player wants is among the others.
ENOUGH_POPULAR = 60
ENOUGH_POPULAR_LANE_TIMEOUT_MS = 1000
TYPO_LANE_TIMEOUT_MS = 300

LANE_LIMIT = 200

# Shorter than this, one mistake is as likely to be another word.
MIN_TYPO_CHARS = 4
TYPO_LIMIT = 50

# Tracks at or above this rank have their own small partial indexes (see
# `search_backfill`, which builds them from this constant). About 2% of the
# catalogue: 186 000 of 9.9 million rows on prod, where `emp`, `your` and
# `do it` each find over 350 matches among them.
POPULAR_RANK = 400_000


def _top_ranked(
    rows: QuerySet[Track], lane: str, timeout_ms: int,
    popular_rows: Optional[QuerySet[Track]] = None, topup_ms: Optional[int] = None,
) -> list[Track]:
    """
    The best-ranked matches of a lane, reading the popular tracks first.

    A broad word matches tens of thousands of rows, and all of them have to
    come off the disk before the best 200 are known: 3.8 s for `emp` on prod.
    When the popular tracks alone fill the lane, nothing below them could have
    made it in, so the answer is the same and the full read is skipped. When
    they do not, the word is usually rare enough for the full lane to be quick,
    and if that still times out the popular matches are kept.

    `popular_rows` is the same set of rows, phrased for the popular indexes.
    `topup_ms` replaces `timeout_ms` once there are popular matches to show.
    Without it, the full read is still cut short past ENOUGH_POPULAR of them.
    """
    ordered = rows.order_by('-rank', 'id')
    if popular_rows is None:
        popular_rows = rows
    popular = _bounded(popular_rows.order_by('-rank', 'id').filter(rank__gte=POPULAR_RANK)[:LANE_LIMIT],
                       f'{lane}_popular', POPULAR_LANE_TIMEOUT_MS)
    if len(popular) >= LANE_LIMIT:
        return popular
    if popular and topup_ms is not None:
        timeout_ms = topup_ms
    elif len(popular) >= ENOUGH_POPULAR:
        timeout_ms = min(timeout_ms, ENOUGH_POPULAR_LANE_TIMEOUT_MS)
    return _bounded(ordered[:LANE_LIMIT], lane, timeout_ms) or popular


def _bounded(rows: QuerySet[Track], lane: str, timeout_ms: int) -> list[Track]:
    """Evaluate one candidate lane, or return nothing if it runs too long."""
    from django.db import DatabaseError, connection
    if connection.vendor != 'postgresql':
        return list(rows)
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('statement_timeout')")
                previous = cursor.fetchone()[0]
                cursor.execute('SET LOCAL statement_timeout = %s', [timeout_ms])
            result = list(rows)
            # A caller may own the outer transaction: give its later
            # statements back their own deadline.
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('statement_timeout', %s, true)", [previous])
            return result
    except DatabaseError as exc:
        if getattr(exc.__cause__, 'pgcode', None) != '57014':  # query_canceled
            raise
        logger.warning('search_lane_timeout lane=%s', lane)
        return []


def _candidates(matches: Q, query: str) -> list[Track]:
    """Bounded full-text candidates plus exact title and artist lanes."""
    phrase = normalize_query(query)
    blocked = Artist.objects.filter(is_blocked=True).values('deezer_id')
    base = Track.objects.exclude(deezer_artist_id__in=blocked)
    exact = Q(search_title=phrase) | Q(search_artist=phrase) | Q(search_title='the '+phrase)
    tokens = phrase.split()[:16]
    for split in range(1, len(tokens)):
        left, right = ' '.join(tokens[:split]), ' '.join(tokens[split:])
        # Complete title + artist must not compete with popular substrings
        # before ranking, including repeated names such as "Nés NeS".
        exact |= Q(search_title=left, search_artist=right)
        exact |= Q(search_artist=left, search_title=right)
    local = list(base.filter(exact).order_by('-rank', 'id')[:200])
    seen = {t.id for t in local}
    track: Track
    if len(phrase) == 2 and ' ' not in phrase:
        from django.db.models.functions import Left
        # Separate ordered lanes let the prefix/rank indexes stop after 200
        # rows. A trigram bitmap for two letters otherwise rechecks millions
        # of rows under the VPS's 4 MB work_mem setting.
        for field in ('search_title', 'search_artist'):
            rows = base.annotate(short_prefix=Left(field, 2)).filter(
                short_prefix=phrase,
            ).order_by('-rank', 'id')[:200]
            for track in rows:
                if track.id not in seen:
                    local.append(track)
                    seen.add(track.id)
        # Also match the beginning of any later word ("yo" -> "Love You").
        # The simple dictionary keeps words intact, without language stemming.
        from django.db import connection
        words: QuerySet[Track]
        if connection.vendor == 'postgresql':
            from django.db.models import BooleanField
            from django.db.models.expressions import RawSQL
            words = base.alias(word_match=RawSQL(
                "to_tsvector('simple', search_title || ' ' || search_artist) "
                "@@ to_tsquery('simple', %s)", [phrase + ':*'],
                output_field=BooleanField(),
            )).filter(word_match=True)
        else:
            import re
            word_prefix = r'(^| )' + re.escape(phrase)
            words = base.filter(Q(search_title__regex=word_prefix) | Q(search_artist__regex=word_prefix))
        for track in _top_ranked(words, 'word_prefix', WORD_PREFIX_LANE_TIMEOUT_MS):
            if track.id not in seen:
                local.append(track)
                seen.add(track.id)
        return local
    if ' ' in phrase:
        # The whole phrase as a prefix rides the btree prefix indexes and stays
        # cheap. It keeps `la do` answering ("La Donna…") on the day the
        # substring lane below runs out of time on its two-letter words.
        starts = Q(search_title__startswith=phrase) | Q(search_artist__startswith=phrase)
        # Sorting on an expression keeps the planner off the rank index, which
        # it otherwise walks from the top hoping to meet 200 matches: `do it`
        # discarded 711 000 rows that way, in 4 s.
        by_rank = (F('rank') + 0).desc()
        for track in _bounded(base.filter(starts).order_by(by_rank, 'id')[:LANE_LIMIT], 'phrase_prefix',
                              MATCHES_LANE_TIMEOUT_MS):
            if track.id not in seen:
                local.append(track)
                seen.add(track.id)
    popular_matches = _query_filter(query, prefix='trigram_startswith')
    only_short_words = all(len(token) < TRIGRAM_MIN_CHARS for token in tokens)
    ranked = _top_ranked(
        base.filter(matches), 'matches', MATCHES_LANE_TIMEOUT_MS,
        popular_rows=base.filter(popular_matches) if popular_matches else None,
        topup_ms=SHORT_WORDS_LANE_TIMEOUT_MS if only_short_words else None,
    )
    local.extend(t for t in ranked if t.id not in seen)
    return local


def close_matches(query: str) -> list[Track]:
    """
    Popular tracks whose title or artist is `query` with a typo in it.

    Deezer corrects typos too, but only seconds later, and not at all when an
    obscure track carries the misspelling: `bohemian rapsody` never led to
    Queen. The trigram operator finds candidates in the popular index;
    `typos.resembles` then drops the ones that merely share letters.
    """
    from django.db import connection
    phrase = normalize_query(query)
    if connection.vendor != 'postgresql' or len(phrase) < MIN_TYPO_CHARS:
        return []
    from django.db.models import BooleanField, FloatField
    from django.db.models.expressions import RawSQL
    blocked = Artist.objects.filter(is_blocked=True).values('deezer_id')
    base = Track.objects.exclude(deezer_artist_id__in=blocked).filter(rank__gte=POPULAR_RANK)
    found: dict[Any, Track] = {}
    for field in ('search_title', 'search_artist'):
        rows = base.alias(
            is_close=RawSQL(f'"tracks"."{field}" %% %s', [phrase], output_field=BooleanField()),
            closeness=RawSQL(f'similarity("tracks"."{field}", %s)', [phrase], output_field=FloatField()),
        ).filter(is_close=True).order_by('-closeness', '-rank', 'id')[:TYPO_LIMIT]
        for track in _bounded(rows, f'typo_{field}', TYPO_LANE_TIMEOUT_MS):
            if typos.resembles(query, track.title, track.artist):
                found.setdefault(track.pk, track)
    return sorted(found.values(), key=lambda t: (-t.rank, str(t.pk)))


def _dedupe(local: Iterable[Track], limit: int, query: str = '') -> list[Track]:
    """Group only full titles with the same stable artist ID; retain distinct remixes."""
    from .search_ranking import rank_key, group_key
    local = list(local)
    artist_ids = {t.deezer_artist_id for t in local if t.deezer_artist_id}
    artists: dict[int | None, Artist] = {
        a.deezer_id: a for a in Artist.objects.filter(deezer_id__in=artist_ids)
    }
    seen = set()
    unique = []
    for track in sorted(local, key=lambda t: rank_key(t, query, artists)):
        artist = artists.get(track.deezer_artist_id)
        if artist and artist.is_blocked:
            continue
        key = group_key(track)
        if key in seen:
            continue
        seen.add(key)
        unique.append(track)
        if len(unique) >= limit:
            break
    return unique


def _begins_a_word(value: str, prefix: str) -> bool:
    return value.startswith(prefix) or f' {prefix}' in value


def _search_score(track: Track, artists: dict, phrase: str = '') -> float:
    """
    How high a result should sit in the guess list.

    Track rank alone is not enough. Searching "blinding lights" returns The
    Weeknd's original at rank 984 833 — and then covers by unknown singers at
    633 257, 594 628 and 591 569, which is close enough that they crowd the
    list right under the answer. That matters more than it looks: a cover by a
    different artist is judged *wrong*, so a player who identified the song
    correctly can still lose a life by picking the wrong row.

    So a known follower count nudges a result up, on a log scale — enough to
    separate a 14-million-fan act from an unknown one at a similar rank, but
    not enough to bury a genuinely obscure artist the player may be looking
    for. Artists we hold no fan count for keep their raw rank and compete on
    that alone.

    A title that is exactly the query is multiplied up, so *The Motion* sits
    above the more popular soundtracks that merely contain the word. `_dedupe`
    passes no phrase when the query names an artist, so `rihanna` still lists
    Rihanna's songs before the ones other acts called "Rihanna". Replayed on
    prod, `the motion` and `q&a` now list Drake first, artist queries keep
    their order, and 5 of the 300 most frequent queries change their first
    result (`the way` now opens on "The Way" by Ariana Grande).

    Karaoke and tribute acts sort last outright. They are still reachable, for
    the player who really did mean to pick one.
    """
    artist = artists.get(track.deezer_artist_id)
    if artist is not None and (artist.is_junk or artist.is_blocked):
        return -1.0

    score = float(track.rank)
    if artist is not None and artist.nb_fan:
        score *= 1.0 + math.log10(1 + artist.nb_fan) / 10.0
    if phrase and track.norm_title == phrase:
        score *= TITLE_MATCH_BOOST
    return score


# ── Answer checking ──────────────────────────────────────────────────────────

def check_guess(
    answer: Track,
    *,
    guess_track_id: Optional[str] = None,
    guess_deezer_id: Optional[int] = None,
    guess_title: str = '',
    guess_artist: str = '',
) -> bool:
    """
    Decide whether a guess names the song being played.

    Accepts whichever handle the caller has: our own track UUID (what the
    autocomplete returns), a Deezer track ID, or a bare title/artist pair. All
    three collapse to the same normalised comparison, so the answer is judged
    identically from the solo endpoint, the duel socket and the tests.

    No quality rule applies here: a live cut or a remix is a poor snippet but
    a perfectly correct answer. The artist, however, still has to match — see
    `matching.answer_matches`.
    """
    guess = None
    if guess_track_id:
        guess = Track.objects.filter(id=guess_track_id).first()
    if guess is None and guess_deezer_id:
        guess = Track.objects.filter(deezer_id=guess_deezer_id).first()

    if guess is not None:
        return answer_matches(
            answer_deezer_id=answer.deezer_id,
            answer_norm_title=answer.norm_title,
            answer_norm_artist=answer.norm_artist,
            answer_artist_deezer_id=answer.deezer_artist_id,
            guess_deezer_id=guess.deezer_id,
            guess_norm_title=guess.norm_title,
            guess_norm_artist=guess.norm_artist,
            guess_artist_deezer_id=guess.deezer_artist_id,
        )

    # Nothing stored under that handle — fall back to the literal strings the
    # client sent. This keeps a guess valid when the player picked a Deezer
    # result that failed to persist (no preview, say).
    if not guess_title:
        return False
    return answer_matches(
        answer_deezer_id=answer.deezer_id,
        answer_norm_title=answer.norm_title,
        answer_norm_artist=answer.norm_artist,
        answer_artist_deezer_id=answer.deezer_artist_id,
        guess_deezer_id=guess_deezer_id,
        guess_norm_title=normalize_title(guess_title),
        guess_norm_artist=normalize_artist(guess_artist),
        guess_artist_deezer_id=None,
    )


def song_identity(title: str, artist: str) -> tuple[str, str]:
    """Re-exported so callers do not reach into `matching` for the common case."""
    return song_key(title, artist)
