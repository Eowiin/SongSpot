"""Query lookups that steer PostgreSQL towards the trigram indexes."""
from typing import Any

from django.db.models import CharField, Lookup, TextField


class TrigramStartsWith(Lookup):
    """
    `startswith` for the normalised search fields, answered by a trigram index.

    `LIKE 'do%'` can also use the full-catalogue prefix index, and PostgreSQL
    picks it for artists even when only popular tracks are wanted: it expects
    one row and reads 69 565. That index cannot serve ILIKE, which leaves the
    small partial one. The fields hold lowercase text, so both match the same
    rows.
    """
    lookup_name = 'trigram_startswith'

    def get_prep_lookup(self) -> str:
        escaped = str(self.rhs).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        return escaped + '%'

    def as_sql(self, compiler: Any, connection: Any) -> tuple[str, list[Any]]:
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        operator = 'ILIKE' if connection.vendor == 'postgresql' else 'LIKE'
        return f"{lhs} {operator} {rhs} ESCAPE '\\'", [*lhs_params, *rhs_params]


def register() -> None:
    CharField.register_lookup(TrigramStartsWith)
    TextField.register_lookup(TrigramStartsWith)
