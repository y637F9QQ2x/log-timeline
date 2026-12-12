"""Binary Ninja entry point for Log Timeline.

Binary Ninja imports this folder as a package under a name it chooses, so every
import inside the plugin is relative.  Outside Binary Ninja (no ``binaryninja``
module) importing this file does nothing; any other import error is raised, so a
broken install shows up in the log instead of silently dropping the commands.
"""

from __future__ import annotations

try:
    from .log_timeline.plugin import register as _r

    _r()
except ImportError as _exc:
    if __package__ and (_exc.name or "").partition(".")[0] != "binaryninja":
        raise
