from typing import Any

from django.test import SimpleTestCase
from sentry_sdk.scrubber import EventScrubber

from songspot.sentry_scrubbing import SENTRY_DENYLIST


class SentryScrubbingTests(SimpleTestCase):
    def test_a_players_address_never_leaves_in_frame_variables(self) -> None:
        # Shaped like the SMTP failure event that carried an address.
        event: dict[str, Any] = {'exception': {'values': [{'stacktrace': {'frames': [{'vars': {
            'email': 'player@example.com',
            'user': '<User: player@example.com>',
            'users': '<QuerySet [<User: player@example.com>]>',
            'lang': 'en',
            'password': 'hunter2',
        }}]}}]}}

        EventScrubber(denylist=SENTRY_DENYLIST, recursive=True).scrub_event(event)

        frame_vars = event['exception']['values'][0]['stacktrace']['frames'][0]['vars']
        self.assertNotIn('player@example.com', str(frame_vars))
        self.assertNotIn('hunter2', str(frame_vars))
        self.assertEqual(frame_vars['lang'], 'en')
