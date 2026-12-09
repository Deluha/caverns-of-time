"""Caverns of Time: a recorded timeline for PostgreSQL.

The components (Nozdormu, Chromie, Epochs, Infinite, Murozond, Timewalking) arrive
phase by phase; see ROADMAP.md. Present so far: Nozdormu (`caverns_of_time.nozdormu`, the
migration ledger), Chromie, Infinite (`caverns_of_time.infinite`, the schema fingerprint), Epochs
(`caverns_of_time.epochs`, the snapshots of tracked tables), Murozond (`caverns_of_time.murozond`, the
destructive-change classifier), Timewalking (`caverns_of_time.timewalking`, the rebuild of a past schema in a
scratch database) and the shared exceptions (`caverns_of_time.errors`).
"""

import logging
from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("caverns-of-time")
except PackageNotFoundError:  # a bare checkout that was never installed
    __version__ = "0+unknown"

# A library attaches no output of its own: silent until the application configures logging.
logging.getLogger(__name__).addHandler(logging.NullHandler())
