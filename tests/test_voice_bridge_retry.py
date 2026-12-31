import asyncio
import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

MODULE_DIR = Path(__file__).parents[1] / "files" / "ai-platform" / "voice-agent"
sys.path.insert(0, str(MODULE_DIR))

# The bridge is loaded without the voice packages: only its connection logic is tried here.
STUBS = {name: mock.MagicMock() for name in (
    "mcp", "mcp.client", "mcp.client.sse", "livekit", "livekit.agents", "livekit.agents.llm", "argus_content")}
with mock.patch.dict(sys.modules, STUBS):
    from argus_mcp_bridge import ArgusMcpBridge, ArgusMcpServerConfig


def connect(lost):
    """Tries made when the first `lost` ones never get an answer."""
    tries = []

    class Bridge(ArgusMcpBridge):
        async def _open(self):
            tries.append(1)
            if len(tries) <= lost:
                await asyncio.sleep(60)

    asyncio.run(Bridge(None, ArgusMcpServerConfig("test", "http://test/sse")).connect(attempts=3, timeout=0.02))
    return len(tries)


class BridgeRetryTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_an_unanswered_connection_is_tried_again(self):
        self.assertEqual(connect(lost=0), 1)
        self.assertEqual(connect(lost=2), 3)

    def test_it_gives_up_instead_of_waiting_for_ever(self):
        with self.assertRaises(TimeoutError):
            connect(lost=3)


if __name__ == "__main__":
    unittest.main()
