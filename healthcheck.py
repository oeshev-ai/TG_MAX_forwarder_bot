"""Exit 0 when both pollers have finished a fetch recently."""

from __future__ import annotations

import json
import sys
import time

import heartbeat


def main() -> int:
    try:
        data = json.loads(heartbeat.PATH.read_text(encoding="utf-8"))
        now = time.time()
        fresh = all(
            now - float(data[name]) < heartbeat.STALE_SEC for name in ("tg", "max")
        )
    except (OSError, ValueError, KeyError, TypeError):
        return 1
    return 0 if fresh else 1


if __name__ == "__main__":
    sys.exit(main())
