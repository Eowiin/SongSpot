"""
Audit de couverture du catalogue. A lancer sur la prod :

    cd <VPS_APP_DIR> && source .venv/bin/activate
    python songspot_backend/manage.py shell < scripts/catalogue_audit.py

Lecture seule, aucune ecriture.
"""
from collections import Counter
from django.db.models import Count, Q
from game.models import Track, Playlist, PlaylistTrack, GameScore

def line(k, v):
    print(f"{k:<44} {v}")

print("\n=== VOLUME ===")
total = Track.objects.count()
line("tracks", total)
line("artistes distincts", Track.objects.values('artist').distinct().count())
line("jouables (preview non vide)",
     Track.objects.filter(preview_url__isnull=False).exclude(preview_url='').count())
line("sans deezer_id (non rafraichissables)", Track.objects.filter(deezer_id__isnull=True).count())
line("sans release_year", Track.objects.filter(release_year__isnull=True).count())
line("sans genre", Track.objects.filter(Q(genre__isnull=True) | Q(genre='')).count())

print("\n=== DOUBLONS (comptent comme FAUX a cause du match par UUID) ===")
dup_ta = (Track.objects.values('title', 'artist')
          .annotate(n=Count('id')).filter(n__gt=1).count())
dup_dz = (Track.objects.filter(deezer_id__isnull=False).values('deezer_id')
          .annotate(n=Count('id')).filter(n__gt=1).count())
line("paires (titre, artiste) en double", dup_ta)
line("deezer_id en double", dup_dz)

print("\n=== COUVERTURE PAR DECENNIE ===")
dec = Counter()
for y in Track.objects.exclude(release_year__isnull=True).values_list('release_year', flat=True):
    dec[(y // 10) * 10] += 1
for d in sorted(dec):
    print(f"  {d}s : {dec[d]:5}  ({100*dec[d]/max(total,1):4.1f}%)")

print("\n=== COUVERTURE PAR GENRE ===")
for row in (Track.objects.values('genre').annotate(n=Count('id')).order_by('-n')[:20]):
    print(f"  {(row['genre'] or '(vide)'):<28} {row['n']:5}")

print("\n=== PROFONDEUR PAR ARTISTE ===")
per = Counter(Track.objects.values_list('artist', flat=True))
buckets = Counter()
for n in per.values():
    buckets['1 seul titre' if n == 1 else '2-4 titres' if n < 5 else '5-9 titres' if n < 10 else '10+ titres'] += 1
for k in ('1 seul titre', '2-4 titres', '5-9 titres', '10+ titres'):
    print(f"  {k:<16} {buckets[k]:5} artistes")

print("\n=== PLAYLISTS ===")
for p in Playlist.objects.annotate(n=Count('playlist_tracks')).order_by('n'):
    print(f"  {p.name:<28} {p.category or '-':<12} {p.n:5} tracks")
orphans = total - PlaylistTrack.objects.values('track_id').distinct().count()
line("tracks dans AUCUNE playlist", orphans)

print("\n=== DEMANDE REELLE (30 derniers jours) ===")
from django.utils import timezone
from datetime import timedelta
since = timezone.now() - timedelta(days=30)
rows = (GameScore.objects.filter(played_at__gte=since).exclude(artist_filter='')
        .values('artist_filter').annotate(n=Count('id')).order_by('-n')[:25])
known = set(Track.objects.values_list('artist', flat=True))
for r in rows:
    flag = '' if r['artist_filter'] in known else '   <-- ABSENT DU CATALOGUE'
    print(f"  {r['artist_filter']:<32} {r['n']:5}{flag}")
