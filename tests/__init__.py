"""Test package.

The reasoning replay cache writes to `data/reasoning_cache.json`. Tests must not touch
the real file: a fixture's reasoning would be replayed into a user's conversation. Tests
that exercise the cache patch `replay.CACHE_FILE` and `replay.enabled` themselves.
"""

import os

os.environ.setdefault("REASONING_REPLAY_CACHE", "false")
