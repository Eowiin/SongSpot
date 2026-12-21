from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase

from .models import Track


class UpdateTrackMetadataCommandTests(TestCase):
    @patch('game.management.commands.update_track_metadata.DeezerService.enrich_track_info')
    @patch('game.management.commands.update_track_metadata.DeezerService.get_track')
    def test_backfills_missing_metadata_from_existing_deezer_id(
        self,
        mock_get_track: MagicMock,
        mock_enrich_track_info: MagicMock,
    ) -> None:
        track = Track.objects.create(
            title='Existing Song',
            artist='Existing Artist',
            has_preview=True,
            deezer_id=123,
        )
        raw_track = {'id': 123}
        mock_get_track.return_value = raw_track
        mock_enrich_track_info.return_value = {
            'deezer_id': 123,
            'cover_url': 'https://example.com/cover.jpg',
            'release_year': 1999,
            'genre': 'Rock',
        }

        call_command('update_track_metadata', stdout=StringIO())

        track.refresh_from_db()
        self.assertEqual(track.cover_url, 'https://example.com/cover.jpg')
        self.assertEqual(track.release_year, 1999)
        self.assertEqual(track.genre, 'Rock')

    @patch('game.management.commands.update_track_metadata.DeezerService.enrich_track_info')
    @patch('game.management.commands.update_track_metadata.DeezerService.search_track')
    def test_search_missing_can_attach_deezer_id_for_existing_track(
        self,
        mock_search_track: MagicMock,
        mock_enrich_track_info: MagicMock,
    ) -> None:
        track = Track.objects.create(
            title='Search Song',
            artist='Search Artist',
            has_preview=True,
        )
        candidate = {
            'id': 456,
            'title': 'Search Song',
            'artist': {'name': 'Search Artist'},
        }
        mock_search_track.return_value = {'data': [candidate]}
        mock_enrich_track_info.return_value = {
            'deezer_id': 456,
            'cover_url': 'https://example.com/search-cover.jpg',
            'release_year': 2004,
            'genre': 'Pop',
        }

        call_command('update_track_metadata', '--search-missing', stdout=StringIO())

        track.refresh_from_db()
        self.assertEqual(track.deezer_id, 456)
        self.assertEqual(track.cover_url, 'https://example.com/search-cover.jpg')
        self.assertEqual(track.release_year, 2004)
        self.assertEqual(track.genre, 'Pop')


class RenormalizeTitlesTests(TestCase):
    """Rows imported under older title rules are brought up to date."""

    def test_stale_derived_fields_are_recomputed(self) -> None:
        from io import StringIO
        from django.core.management import call_command
        from game.models import Track
        stale = Track.objects.create(title='With Or Without You (Remastered 2007)', artist='U2')
        fresh = Track.objects.create(title='Blinding Lights', artist='The Weeknd')
        # What the old rules stored for it: the whole title, read as a guest.
        Track.objects.filter(pk=stale.pk).update(norm_title='with or without you remastered 2007', is_variant=False)

        call_command('renormalize_titles', '--dry-run', stdout=StringIO())
        stale.refresh_from_db()
        self.assertEqual(stale.norm_title, 'with or without you remastered 2007')

        out = StringIO()
        call_command('renormalize_titles', '--batch-size', '1', stdout=out)
        stale.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(stale.norm_title, 'with or without you')
        self.assertTrue(stale.is_variant)
        self.assertEqual(fresh.norm_title, 'blinding lights')
        self.assertIn('norm_title on 1 ', out.getvalue())
