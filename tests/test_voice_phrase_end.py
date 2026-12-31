import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "files" / "ai-platform" / "voice-agent"))

from phrase_end import close_phrases


async def microphone(*steps):
    """Frames, and the pauses (seconds) between them."""
    for step in steps:
        if isinstance(step, float):
            await asyncio.sleep(step)
        else:
            yield step


def heard(*steps):
    async def run():
        return [f async for f in close_phrases(microphone(*steps), lambda f: f"silence after {f}", gap=0.05)]
    return asyncio.run(run())


class PhraseEndTests(unittest.TestCase):
    def test_a_released_microphone_closes_the_phrase_once(self):
        self.assertEqual(heard("a", "b", 0.2, "c", 0.2), ["a", "b", "silence after b", "c", "silence after c"])

    def test_steady_frames_and_the_wait_before_the_first_phrase_add_nothing(self):
        self.assertEqual(heard(0.2, "a", 0.01, "b", 0.01, "c"), ["a", "b", "c"])

    def test_a_waiting_read_can_be_cancelled(self):
        async def run():
            frames = close_phrases(microphone("a", 5.0), str, gap=1)
            await frames.__anext__()
            waiting = asyncio.ensure_future(frames.__anext__())
            await asyncio.sleep(0.02)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
