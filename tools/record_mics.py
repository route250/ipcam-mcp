#!/usr/bin/env python3
"""Record the PC, Pi 4 USB and IP camera microphones in parallel as raw PCM."""

import argparse
from array import array
import asyncio
from collections import deque
from contextlib import ExitStack, aclosing, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from struct import iter_unpack
import sys
from typing import BinaryIO

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from record_mic import (MAX_MESSAGE_BYTES, SAMPLE_BYTES, SOURCE_FRAME_SAMPLES,
                        decode_microphone_frame, microphone_endpoint, microphone_format)

PC_SAMPLE_RATE = 16000
RMS_WINDOW_MS = 40
INPUT_TIMEOUT = 5


class RecordingError(Exception):
    pass


@dataclass
class Track:
    name: str
    output: BinaryIO
    sample_rate: int | None = None
    samples: int = 0
    first_frame_received_ms: float | None = None
    sequence_discontinuities: int = 0
    previous_sequence: int | None = None
    levels: deque = field(default_factory=deque)
    pending: bytes = b""

    def write(self, pcm, sequence, sequence_step, received, started):
        if self.first_frame_received_ms is None:
            self.first_frame_received_ms = round((received - started) * 1000, 3)
        if sequence is not None and self.previous_sequence is not None:
            expected = (self.previous_sequence + sequence_step) & 0xFFFFFFFF
            if sequence != expected:
                self.sequence_discontinuities += 1
                self.pending = b""
        self.previous_sequence = sequence
        self.output.write(pcm)
        self.samples += len(pcm) // SAMPLE_BYTES

        window_bytes = self.sample_rate * RMS_WINDOW_MS // 1000 * SAMPLE_BYTES
        data = self.pending + pcm
        end = len(data) // window_bytes * window_bytes
        for offset in range(0, end, window_bytes):
            window = data[offset:offset + window_bytes]
            squared_sum = sum(sample * sample for (sample,) in iter_unpack("<h", window))
            self.levels.append((received, squared_sum / (window_bytes // SAMPLE_BYTES)))
        self.pending = data[end:]

    def peak(self, now):
        while self.levels and self.levels[0][0] <= now - 1:
            self.levels.popleft()
        if not self.levels:
            return "--"
        power = max(power for _, power in self.levels)
        return f"{10 * math.log10(power / 32768**2):.1f}" if power else "-inf"


@dataclass
class Recording:
    tracks: list[Track]
    seconds: float | None
    started: float | None = None
    started_at_utc: str | None = None

    def accept(self, track, sample_rate, pcm, sequence, sequence_step, received):
        track.sample_rate = sample_rate
        if self.started is None:
            if all(item.sample_rate is not None for item in self.tracks):
                self.started = received
                self.started_at_utc = datetime.now(timezone.utc).isoformat()
            return False

        if self.seconds is None:
            track.write(pcm, sequence, sequence_step, received, self.started)
            return False
        target = round(self.seconds * sample_rate)
        remaining = (target - track.samples) * SAMPLE_BYTES
        track.write(pcm[:remaining], sequence, sequence_step, received, self.started)
        return track.samples == target

    def metadata(self, status):
        return {
            "status": status,
            "started_at_utc": self.started_at_utc,
            "encoding": "s16le",
            "channels": 1,
            "tracks": {
                track.name: {
                    "file": f"{track.name}.pcm",
                    "sample_rate": track.sample_rate,
                    "samples": track.samples,
                    "first_frame_received_ms": track.first_frame_received_ms,
                    "sequence_discontinuities": track.sequence_discontinuities if track.name != "pc" else None,
                }
                for track in self.tracks
            },
        }


async def pc_frames(source):
    command = ["pw-record", "--raw", "--format=s16", f"--rate={PC_SAMPLE_RATE}",
               "--channels=1", "--latency=20ms"]
    if source:
        command.append(f"--target={source}")
    process = await asyncio.create_subprocess_exec(
        *command, "-", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
    )
    try:
        frame_bytes = PC_SAMPLE_RATE * RMS_WINDOW_MS // 1000 * SAMPLE_BYTES
        while True:
            async with asyncio.timeout(INPUT_TIMEOUT):
                pcm = await process.stdout.readexactly(frame_bytes)
            if sys.byteorder == "big":
                samples = array("h", pcm)
                samples.byteswap()
                pcm = samples.tobytes()
            yield PC_SAMPLE_RATE, pcm, None, 0
    finally:
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()


async def server_frames(server, source):
    uri, origin = microphone_endpoint(server, source=source)
    async with connect(uri, origin=origin, compression=None, proxy=None, max_size=MAX_MESSAGE_BYTES,
                       open_timeout=INPUT_TIMEOUT, close_timeout=1) as socket:
        async with asyncio.timeout(INPUT_TIMEOUT):
            sample_rate, frame_samples = microphone_format(await socket.recv())
        sequence_step = frame_samples // SOURCE_FRAME_SAMPLES
        while True:
            async with asyncio.timeout(INPUT_TIMEOUT):
                message = await socket.recv()
            sequence, pcm = decode_microphone_frame(message, frame_samples)
            yield sample_rate, pcm, sequence, sequence_step


async def record_track(recording, track, frames):
    clock = asyncio.get_running_loop().time
    try:
        async with aclosing(frames):
            async for rate, pcm, sequence, step in frames:
                if recording.accept(track, rate, pcm, sequence, step, clock()):
                    return
    except TimeoutError as error:
        raise RecordingError(f"{track.name}: no response or audio for {INPUT_TIMEOUT} seconds") from error
    except (OSError, EOFError, WebSocketException, ValueError) as error:
        raise RecordingError(f"{track.name}: {error}") from error


async def display_levels(recording):
    clock = asyncio.get_running_loop().time
    terminal = sys.stderr.isatty()
    shown = False
    try:
        while True:
            now = clock()
            if recording.started is not None:
                levels = " | ".join(f"{track.name}: {track.peak(now):>6}" for track in recording.tracks)
                print(f"{now - recording.started:7.1f}s | {levels} dBFS",
                      end="\r" if terminal else "\n", file=sys.stderr, flush=True)
                shown = True
            await asyncio.sleep(0.1)
    finally:
        if terminal and shown:
            print(file=sys.stderr)


async def capture(recording, server, pc_source):
    sources = (pc_frames(pc_source), server_frames(server, "usb"), server_frames(server, "camera"))
    workers = [asyncio.create_task(record_track(recording, track, frames))
               for track, frames in zip(recording.tracks, sources, strict=True)]
    tasks = [*workers, asyncio.create_task(display_levels(recording))]
    try:
        await asyncio.gather(*workers)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="new directory for three .pcm files and recording.json")
    parser.add_argument("--server", default="http://pi4.local:9928", help="Pi 4 ipcam-mcp base URL")
    parser.add_argument("--pc-source", help="PipeWire input node name or serial (default: system input)")
    parser.add_argument("--seconds", type=float, help="recording duration (default: until Ctrl+C)")
    args = parser.parse_args()
    if args.seconds is not None and (not math.isfinite(args.seconds * PC_SAMPLE_RATE) or args.seconds < 1 / 8000):
        parser.error("--seconds must describe at least one sample at 8000 Hz")

    try:
        args.directory.mkdir(mode=0o700)
        with ExitStack() as stack:
            tracks = [Track(name, stack.enter_context((args.directory / f"{name}.pcm").open("xb")))
                      for name in ("pc", "pi4", "ipcam")]
            recording = Recording(tracks, args.seconds)
            status = "failed"
            print("Waiting for PC, Pi 4 and IP camera audio…", file=sys.stderr, flush=True)
            try:
                asyncio.run(capture(recording, args.server, args.pc_source))
                status = "complete"
            except KeyboardInterrupt:
                status = "interrupted"
            finally:
                (args.directory / "recording.json").write_text(
                    json.dumps(recording.metadata(status), indent=2) + "\n", encoding="utf-8",
                )
    except (OSError, RecordingError) as error:
        print(f"Recording failed: {error}", file=sys.stderr)
        return 1

    for track in tracks:
        duration = f"{track.samples / track.sample_rate:.3f}s at {track.sample_rate} Hz" if track.samples else "empty"
        print(f"{args.directory / f'{track.name}.pcm'}  {duration}")
        if track.sequence_discontinuities:
            print(f"{track.name}: {track.sequence_discontinuities} sequence discontinuities", file=sys.stderr)
    return 130 if status == "interrupted" else 0


if __name__ == "__main__":
    raise SystemExit(main())
