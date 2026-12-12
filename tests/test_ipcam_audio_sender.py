import asyncio
from contextlib import asynccontextmanager
import struct
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from ipcam_mcp import audio_sender


class SenderTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 10.
        self.frames = []
        self.progress = []
        self.started = []
        self.closed = False
        self.connection = audio_sender.SpeakerConnection()
        self.addAsyncCleanup(self.connection.close)
        self.enterContext(patch.object(audio_sender, "monotonic", lambda: self.now))
        self.enterContext(patch.object(audio_sender, "wait_until", self.wait_until))
        self.enterContext(patch.object(audio_sender.camera, "speaker", self.speaker))

    @asynccontextmanager
    async def speaker(self, host):
        try:
            yield SimpleNamespace(at_eof=lambda: False, exception=lambda: None), SimpleNamespace(
                is_closing=lambda: False, write=self.write, drain=self.drain,
            )
        finally:
            self.closed = True

    async def wait_until(self, when):
        self.now = max(when, self.now)

    def write(self, packet):
        sample_rate, _, sequence = struct.unpack_from(">HHI", packet, 16)
        self.frames.append((self.now, packet[36:], sequence, sample_rate))

    async def drain(self):
        pass

    async def send(self, payload, indexes=(), offset=0, **options):
        await audio_sender.send_audio(
            self.connection, "test", payload, offset, indexes, lambda: self.started.append(self.now),
            lambda pos, index: self.progress.append((self.now, pos, index)), **options,
        )

    async def test_absolute_batch_deadlines_and_indexes(self):
        payload = b"\x80" * (2 * 1920 + 1)
        await self.send(payload, (0, 960, 1920, len(payload)), l_start_ms=150, l_run_ms=120)
        self.assertEqual(len(self.frames), 18)
        self.assertEqual([f[2] for f in self.frames], list(range(1, 19)))
        for n, when in enumerate((10., 10.270, 10.510)):
            self.assertTrue(all(abs(f[0] - when) < 1e-8 for f in self.frames[n * 6:(n + 1) * 6]))
        self.assertEqual(self.frames[12][1], b"\x80" + b"\xff" * 319)
        self.assertEqual(self.frames[-1][1], b"\xff" * 320)
        self.assertEqual(self.started, [10.])
        self.assertEqual([pos for _, pos, index in self.progress if index], [0, 960, 1920, len(payload)])
        self.assertAlmostEqual(next(t for t, pos, i in self.progress if pos == 1920 and i), 10.390)
        self.assertEqual(self.progress[-1][1], len(payload))

    async def test_short_16khz_clip_is_padded_and_offset_is_in_source_samples(self):
        await self.send(b"\x81\x82\x83", (3,), offset=1, sample_rate=16000)
        self.assertEqual(len(self.frames), 12)
        self.assertEqual(self.frames[0][1], b"\x82\x82\x83\x83" + b"\xff" * 316)
        self.assertTrue(all(f[1] == b"\xff" * 320 for f in self.frames[1:]))
        self.assertEqual(self.progress[-1][1], 3)

    async def test_cancellation_in_deadline_wait_resumes_after_last_written_batch(self):
        payload = b"\x81" * 1920 + b"\x82" * 3080
        waiting = asyncio.Event()

        async def wait_interruptibly(when):
            self.now = 10.21  # 30 ms into estimated playback, before the next send deadline.
            waiting.set()
            await asyncio.Future()

        with patch.object(audio_sender, "wait_until", wait_interruptibly):
            task = asyncio.create_task(self.send(payload))
            await asyncio.wait_for(waiting.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(self.frames), 6)
        self.assertFalse(self.closed)
        self.assertEqual(self.progress[-1][1], 1920)

        self.now += 0.100
        await self.send(payload, offset=self.progress[-1][1])
        self.assertEqual(self.frames[6][1:3], (b"\x82" * 320, 7))
        self.assertEqual(b"".join(frame[1] for frame in self.frames)[:len(payload)], payload)

    async def test_cancellation_during_drain_counts_the_already_written_frame(self):
        payload = b"\x81" * 320 + b"\x82" * 320
        draining = asyncio.Event()

        async def drain_interruptibly():
            if len(self.frames) == 2:
                draining.set()
                await asyncio.Future()

        with patch.object(self, "drain", drain_interruptibly):
            task = asyncio.create_task(self.send(payload, sample_rate=16000))
            await asyncio.wait_for(draining.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual([frame[1] for frame in self.frames], [b"\x81" * 320] * 2)
        self.assertEqual(self.started, [10.])
        self.assertTrue(self.closed)
        self.assertEqual(self.progress[-1][1], 320)

        await self.send(payload, offset=self.progress[-1][1], sample_rate=16000)
        self.assertEqual(self.frames[2][1:3], (b"\x82" * 320, 1))
