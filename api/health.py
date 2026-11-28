"""GET /api/health -> which model and host the agent is using."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))  # project root: agent, tools, ...

from webhttp import Base  # noqa: E402

import llm  # noqa: E402


class handler(Base):
    def do_GET(self):
        self._json(200, {**llm.health(), "hosted": True})
