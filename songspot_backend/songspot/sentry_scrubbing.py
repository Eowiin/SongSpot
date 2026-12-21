"""
What Sentry must never receive from a stack frame.

`send_default_pii=False` keeps request headers and the logged-in user out of
events, but not a frame's local variables, and those carry the error's context.
A failed password reset sent the player's address to Sentry as `email`, and
again as `user` and `users`, whose repr is the address. Sentry's scrubber
already blanks the default set (passwords, tokens, cookies); these names are
added for the variables this code base uses to hold an address or a message
written by a player.
"""
from sentry_sdk.scrubber import DEFAULT_DENYLIST

SENTRY_DENYLIST = [
    *DEFAULT_DENYLIST,
    'email',
    'user',
    'users',
    'username',
    'recipient_list',
    'reply_to',
    'to',
    'body',
    'report',
]
