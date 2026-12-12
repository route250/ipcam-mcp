"""Pace camera audio on a dedicated sender thread."""

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import logging
from time import monotonic

from . import camera
from .audio_codec import RATE

FRAME_SAMPLES = camera.SPEAKER_FRAME_SAMPLES
BATCH_SAMPLES = 6 * FRAME_SAMPLES  # 240 ms in source (8 kHz) samples
DEFAULT_L_START_MS = 180
DEFAULT_L_RUN_MS = 200
SPEAKER_REUSE_SECONDS = 4.5  # The camera closes after 5 seconds without data.
LOG = logging.getLogger(__name__)


class SpeakerConnection:
    def __init__(self, session_id="-"):
        self.session_id = session_id
        self.stream = None
        self.connection_id = 0

    async def connect(self, host, sample_rate):
        reason = "no_connection"
        if self.stream is not None:
            # Let the worker loop process any EOF that arrived between sends.
            await asyncio.sleep(0)
            idle = monotonic() - self.last_write
            if (host, sample_rate) != self.target:
                reason = "target_changed"
            elif self.reader.at_eof() or self.reader.exception() is not None or self.writer.is_closing():
                reason = "socket_closed"
            elif idle >= SPEAKER_REUSE_SECONDS:
                reason = "idle"
            else:
                LOG.info("Speaker reusing: session=%s connection=%d idle_ms=%.0f last_frame=%d",
                         self.session_id, self.connection_id, idle * 1000, self.sequence)
                return
            await self.close()
        self.connection_id += 1
        LOG.info("Speaker opening: session=%s connection=%d reason=%s output_rate=%d",
                 self.session_id, self.connection_id, reason, sample_rate)
        stream = camera.speaker(host)
        try:
            self.reader, self.writer = await stream.__aenter__()
        except (OSError, EOFError, camera.CameraError) as error:
            raise camera.CameraError(
                f"phase=open connection={self.connection_id}: {type(error).__name__}: {error}"
            ) from error
        self.stream = stream
        self.target = host, sample_rate
        self.sequence = 0
        self.last_write = monotonic()

    async def send(self, frame, sample_rate):
        sequence = self.sequence + 1

        def written():
            self.sequence = sequence
            self.last_write = monotonic()

        try:
            await camera.send_speaker_frame(self.writer, frame, sequence, sample_rate=sample_rate,
                                            on_write=written)
        except (OSError, EOFError, camera.CameraError) as error:
            raise camera.CameraError(
                f"phase=send connection={self.connection_id} frame={sequence} "
                f"last_written_frame={self.sequence}: {type(error).__name__}: {error}"
            ) from error

    async def close(self):
        if self.stream is not None:
            stream, self.stream = self.stream, None
            with suppress(OSError, TimeoutError):
                await stream.__aexit__(None, None, None)


class AudioSender:
    def __init__(self, session_id):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="camera-audio-send")
        self.runner = asyncio.Runner()
        self.connection = SpeakerConnection(session_id)

    async def reset(self):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self.executor, self.runner.run, self.connection.close())

    async def close(self):
        try:
            await self.reset()
        finally:
            await asyncio.get_running_loop().run_in_executor(self.executor, self.runner.close)
            self.executor.shutdown(wait=False)


async def wait_until(deadline):
    delay = deadline - monotonic()
    if delay > 0:
        await asyncio.sleep(delay)


async def send_audio(connection, host, payload, offset, indexes, started, progress, *, sample_rate=RATE,
                     l_start_ms=DEFAULT_L_START_MS, l_run_ms=DEFAULT_L_RUN_MS):
    if offset >= len(payload):
        return

    frame_samples = FRAME_SAMPLES * RATE // sample_rate
    indexes = deque(indexes)
    origin = None
    sent = reported = offset

    def report():
        nonlocal reported
        if origin is None:
            return
        now = monotonic()
        if now < origin:
            return
        played = min(sent, offset + int((now - origin) * RATE))
        while (indexes and indexes[0] <= sent
               and origin + (indexes[0] - offset) / RATE <= now):
            index = indexes.popleft()
            progress(index, True)
            played = max(played, index)
        if played > reported:
            reported = played
            progress(played, False)

    async def advance_until(deadline):
        while origin is not None and indexes and indexes[0] <= sent:
            at = origin + (indexes[0] - offset) / RATE
            if at > deadline:
                break
            await wait_until(at)
            report()
        await wait_until(deadline)
        report()

    sending_batch = False
    try:
        await connection.connect(host, sample_rate)
        for batch in range(offset, len(payload), BATCH_SAMPLES):
            playback_offset = (batch - offset) / RATE
            if origin is not None:
                await advance_until(origin + playback_offset - l_run_ms / 1000)
            first_write = monotonic()
            chunk = payload[batch:batch + BATCH_SAMPLES].ljust(BATCH_SAMPLES, b"\xff")
            sequence_before_batch = connection.sequence
            sending_batch = True
            for start in range(0, BATCH_SAMPLES, frame_samples):
                frame = chunk[start:start + frame_samples]
                if sample_rate == 16000:
                    expanded = bytearray(FRAME_SAMPLES)
                    expanded[::2] = expanded[1::2] = frame
                    frame = expanded
                await connection.send(frame, sample_rate)
            sending_batch = False

            if origin is None:
                origin = max(first_write + l_start_ms / 1000, monotonic())
                started()
            elif monotonic() >= origin + playback_offset:
                # The batch missed its estimated audible start, not just its
                # send deadline. Don't catch up by sending further batches now.
                report()
                origin = monotonic() + l_run_ms / 1000 - playback_offset
            sent = min(batch + BATCH_SAMPLES, len(payload))
        await advance_until(origin + (sent - offset) / RATE)
        if reported < sent:
            progress(sent, False)
    except asyncio.CancelledError:
        report()
        written = sent
        if sending_batch:
            frames_written = connection.sequence - sequence_before_batch
            written = min(batch + frames_written * frame_samples, len(payload))
        if written > reported:
            if origin is None:
                started()
            # Audio already queued for the camera is consumed for resume purposes.
            progress(written, False)
        if sending_batch:
            await connection.close()
        raise
    except Exception:
        await connection.close()
        raise


async def send_in_worker(sender, host, payload, offset, indexes, started, progress, *, sample_rate=RATE,
                         l_start_ms=DEFAULT_L_START_MS, l_run_ms=DEFAULT_L_RUN_MS):
    owner = asyncio.get_running_loop()
    ready = owner.create_future()

    async def send():
        owner.call_soon_threadsafe(ready.set_result, (asyncio.get_running_loop(), asyncio.current_task()))
        await send_audio(sender.connection, host, payload, offset, indexes,
                         lambda: owner.call_soon_threadsafe(started),
                         lambda position, reached: owner.call_soon_threadsafe(progress, position, reached),
                         sample_rate=sample_rate, l_start_ms=l_start_ms, l_run_ms=l_run_ms)

    result = owner.run_in_executor(sender.executor, sender.runner.run, send())
    try:
        await asyncio.shield(result)
    except asyncio.CancelledError:
        await asyncio.wait((ready, result), return_when=asyncio.FIRST_COMPLETED)
        if not result.done():
            worker_loop, task = ready.result()
            # The thread may have finished between checking the result and cancelling.
            if not worker_loop.is_closed():
                try:
                    worker_loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    pass
        await asyncio.gather(result, return_exceptions=True)
        raise
