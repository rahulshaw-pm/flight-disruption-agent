"""POST /api/snapshot {"world": token|null} -> {"world", "snapshot"}."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))  # project root: agent, tools, ...

from webhttp import Base  # noqa: E402

import webstate  # noqa: E402


class handler(Base):
    def do_POST(self):
        try:
            data = self._body()
            return self._json(200, webstate.snapshot(data.get("world")))
        except (ValueError, webstate.BadToken):
            return self._json(200, webstate.fresh())
