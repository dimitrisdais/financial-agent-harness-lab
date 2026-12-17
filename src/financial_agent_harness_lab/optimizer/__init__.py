"""Train-only optimizer: code-invoked error analysis and the campaign controller.

This subpackage is deliberately separate from the runner modules whose hashes are frozen
into solver snapshots. It reads canonical run packages and never writes to them.
"""
from . import campaign  # loaded with the package: campaign registry switching for the runner

__all__ = ["campaign"]
