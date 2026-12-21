"""
Recompute `norm_title` and `is_variant` after the title rules change.

Both are derived from `Track.title` in `Track.save()`, so rows imported before
a change to `matching.normalize_title` or `matching.is_variant_title` keep the
old answer until something re-saves them. Guesses are judged on `norm_title`,
so a stale one keeps marking right answers wrong.

    python manage.py renormalize_titles --dry-run     # count, write nothing
    python manage.py renormalize_titles               # the whole catalogue
    python manage.py renormalize_titles --after <uuid>   # resume a stopped run

Walks the table in primary-key order, batch by batch, and writes only the rows
whose derived fields change. Neither field fires the search triggers (those
watch `title` and `artist`), so this does not flood the search outbox. Safe to
run while the app is serving: each batch is its own short transaction.
"""

import time
from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand

from game.models import Track
from game.services.matching import is_variant_title, normalize_title

BATCH = 5000


class Command(BaseCommand):
    help = 'Recompute Track.norm_title and Track.is_variant from the title.'

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument('--dry-run', action='store_true', help='Count changes, write nothing.')
        parser.add_argument('--batch-size', type=int, default=BATCH)
        parser.add_argument('--after', help='Resume after this track id (printed as progress).')
        parser.add_argument(
            '--examples', type=int, default=0,
            help='Print this many changed titles, old -> new.',
        )

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run: bool = options['dry_run']
        batch_size: int = options['batch_size']
        after = options['after']
        examples: int = options['examples']
        scanned = changed_title = changed_variant = 0
        started = time.monotonic()

        while True:
            rows = Track.objects.order_by('pk')
            if after:
                rows = rows.filter(pk__gt=after)
            batch = list(rows.values_list('pk', 'title', 'norm_title', 'is_variant')[:batch_size])
            if not batch:
                break
            updates = []
            for pk, title, norm_title, is_variant in batch:
                new_title = normalize_title(title)
                new_variant = is_variant_title(title)
                if new_title == norm_title and new_variant == is_variant:
                    continue
                changed_title += new_title != norm_title
                changed_variant += new_variant != is_variant
                if examples > 0 and new_title != norm_title:
                    examples -= 1
                    self.stdout.write(f'  {title!r}: {norm_title!r} -> {new_title!r}')
                updates.append(Track(pk=pk, norm_title=new_title, is_variant=new_variant))
            if updates and not dry_run:
                Track.objects.bulk_update(updates, ['norm_title', 'is_variant'], batch_size=1000)
            scanned += len(batch)
            after = str(batch[-1][0])
            self.stdout.write(
                f'scanned={scanned} norm_title_changed={changed_title} '
                f'is_variant_changed={changed_variant} last={after} '
                f'elapsed={time.monotonic() - started:.0f}s'
            )

        verb = 'would change' if dry_run else 'changed'
        self.stdout.write(self.style.SUCCESS(
            f'Done: {scanned} tracks scanned, {verb} norm_title on {changed_title} '
            f'and is_variant on {changed_variant}.'
        ))
