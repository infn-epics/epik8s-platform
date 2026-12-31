"""Closes a spoken phrase when the microphone goes away.

The dashboard's talk button unpublishes the microphone the moment it is
released. The voice detector only ends a phrase after 0.55 s of silence (plus
the time its smoothed score needs to fall), while livekit-agents 1.6.7 adds
just 0.5 s after the last frame. A phrase spoken up to the release therefore
never ended: nothing was sent to the speech-to-text service, and the detector
stayed in "speaking" for the next phrase too.

Audio frames arrive every 50 ms while a microphone is published, so a gap means
that it is gone: one extra piece of silence then ends the phrase for both the
speech-to-text adapter and the session's own turn detection.
"""
from __future__ import annotations

import asyncio
from typing import AsyncIterator, Callable, TypeVar

T = TypeVar("T")

GAP_S = 0.4
SILENCE_S = 1.0


async def close_phrases(frames: AsyncIterator[T], silence: Callable[[T], T], gap: float = GAP_S) -> AsyncIterator[T]:
    """The same frames, with `silence(last_frame)` once after each gap in them."""
    last: T | None = None
    pending: asyncio.Future[T] | None = None
    try:
        while True:
            pending = pending or asyncio.ensure_future(frames.__anext__())
            # Nothing to close before the first frame, or twice in one gap.
            done, _ = await asyncio.wait({pending}, timeout=None if last is None else gap)
            if not done:
                closing, last = silence(last), None
                yield closing
                continue
            try:
                last = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield last
    finally:
        if pending is not None:
            pending.cancel()
