import asyncio
import json
from pathlib import Path
import shlex
import struct
import sys
from tempfile import TemporaryDirectory
from threading import get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from ipcam_mcp.app import create_app
from ipcam_mcp import audio_sender, camera
from ipcam_mcp.audio import Session, sse
from ipcam_mcp.audio_codec import encode_mulaw
from ipcam_mcp.mic import Microphone
from ipcam_mcp.transcription import TranscriptionOptions
from tools.hank_camera import PACKET1


class SSEFormattingTest(unittest.TestCase):
    def test_sse_keeps_unicode_and_rounds_measurements(self):
        data = dict(text="認識結果\n続き", start_vad=.654321, trigger_vad=.987654,
                    lookback_ms=128.246, rms=2400.1234, id=7, continuation=False)
        event = sse("sample", data)
        self.assertEqual(event, 'event: sample\ndata: {"text":"認識結果\\n続き",'
                                '"start_vad":0.654,"trigger_vad":0.988,"lookback_ms":128.2,'
                                '"rms":2400.1,"id":7,"continuation":false}\n\n')
        self.assertEqual(data["start_vad"], .654321)


class AudioTest(unittest.IsolatedAsyncioTestCase):
    def request(self, method, path, body=b"", **headers):
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        incoming.put_nowait({"type": "http.request", "body": body})
        path, _, query = path.partition("?")
        scope = {"type": "http", "asgi": {"spec_version": "2.3"}, "http_version": "1.1",
                 "method": method, "scheme": "http", "path": path, "query_string": query.encode("ascii"),
                 "headers": [(b"host", b"127.0.0.1:8000"), *(
                     (key.replace("_", "-").encode(), value.encode()) for key, value in headers.items())]}
        task = asyncio.create_task(self.app(scope, incoming.get, outgoing.put))
        return task, incoming, outgoing

    async def receive(self, outgoing):
        return await asyncio.wait_for(outgoing.get(), 2)

    async def event(self, outgoing, kind):
        body = (await self.receive(outgoing))["body"].decode().splitlines()
        self.assertEqual(body[0], f"event: {kind}")
        return json.loads(body[1].removeprefix("data: "))

    async def post(self, path, status, body=b"", **headers):
        task, _, outgoing = self.request("POST", path, body, x_audio_session=self.token, **headers)
        await asyncio.wait_for(task, 2)
        self.assertEqual((await self.receive(outgoing))["status"], status)
        return (await self.receive(outgoing))["body"]

    async def upload(self, samples, indexes=""):
        body = await self.post("/audio", 202, bytes(2 * samples),
                               content_type="application/octet-stream",
                               x_audio_length=str(samples), x_audio_indexes=indexes)
        return json.loads(body)["id"]

    async def speak(self, text, indexes=""):
        body = await self.post("/tts", 202, text.encode("utf-8"),
                               content_type="text/plain; charset=utf-8", x_audio_indexes=indexes)
        return json.loads(body)["id"]

    def tts_command(self, script):
        directory = Path(self.enterContext(TemporaryDirectory()))
        command = directory / "tts.sh"
        command.write_text("#!/bin/sh\nset -eu\n" + script)
        command.chmod(0o700)
        self.enterContext(patch.dict("os.environ", {"IPCAM_TTS_COMMAND": str(command)}))
        return directory

    async def fake_camera(self, reader, writer):
        def packet(command, body):
            return b"INF" + bytes([command]) + b"\0\x01\0\x01" + struct.pack(">I", len(body)) + body

        try:
            self.assertEqual(await reader.readexactly(len(PACKET1)), PACKET1)
            writer.write(packet(2, struct.pack(">IHH", 1, 0, 0)))
            self.assertEqual(await reader.readexactly(len(camera.SPEAKER_START)), camera.SPEAKER_START)
            writer.write(packet(8, self.speaker_reply))
            self.speaker_connections.append(writer)
            while not reader.at_eof():
                try:
                    self.frames.put_nowait(await camera.read_frame(reader, timeout=None))
                except asyncio.IncompleteReadError:
                    break
        finally:
            writer.close()

    async def connect_audio(self, sample_rate=8000, mic_source="camera", path="/audio"):
        self.frames = asyncio.Queue()
        self.speaker_connections = []
        self.speaker_reply = b"\0\x02\x01" + bytes(21)
        server = await asyncio.start_server(self.fake_camera, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        self.enterContext(patch.object(camera, "PORT", server.sockets[0].getsockname()[1]))
        microphone = SimpleNamespace(sample_rate=sample_rate)
        state = SimpleNamespace(host="127.0.0.1", microphone=microphone)
        self.enterContext(patch("ipcam_mcp.app.CameraState", return_value=state))
        self.app = create_app(SimpleNamespace(mic_source=mic_source, usb_mic_device="test-usb"))
        stream, incoming, outgoing = self.request("GET", path)

        async def disconnect():
            incoming.put_nowait({"type": "http.disconnect"})
            await asyncio.wait_for(stream, 2)

        self.addAsyncCleanup(disconnect)
        self.assertEqual((await self.receive(outgoing))["status"], 200)
        self.token = (await self.event(outgoing, "session"))["session"]
        return outgoing

    async def test_session_and_legacy_audio_share_one_session_and_upload_route(self):
        outgoing = await self.connect_audio(path="/session")
        legacy, _, response = self.request("GET", "/audio")
        await asyncio.wait_for(legacy, 2)
        self.assertEqual((await self.receive(response))["status"], 409)
        job = await self.upload(320)
        self.assertEqual(await self.event(outgoing, "start"), {"id": job})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": job, "length": 320, "reason": "completed"})

    async def test_transcription_start_result_and_tts_cancel_share_one_sse(self):
        camera_mic = Microphone()
        camera_mic.sample_rate = 8000
        usb_mic = Microphone()
        state = SimpleNamespace(host="127.0.0.1", microphone=camera_mic)
        socket = AsyncMock()
        backend = asyncio.Queue()

        def backend_event(kind, **data):
            backend.put_nowait(json.dumps({"type": kind, **data}))

        async def handle_backend_send(message):
            event = json.loads(message)
            if event["type"] == "session.update":
                backend_event("session.updated")
            elif event["type"] == "input_audio_buffer.commit":
                backend_event("input_audio_buffer.committed", item_id="speech-1")
                backend_event("conversation.item.input_audio_transcription.completed",
                              item_id="speech-1", transcript="認識結果")

        backend_event("session.created")
        socket.recv.side_effect = backend.get
        socket.send.side_effect = handle_backend_send
        connection = self.enterContext(patch("ipcam_mcp.transcription.connect"))
        connection.return_value.__aenter__.return_value = socket
        self.enterContext(patch("ipcam_mcp.transcription.SpeechProbability",
                                return_value=lambda pcm: .7 if any(pcm) else 0))
        self.enterContext(patch("ipcam_mcp.app.CameraState", return_value=state))
        self.enterContext(patch("ipcam_mcp.app.Microphone", return_value=usb_mic))
        self.enterContext(patch.object(Session, "prepare", return_value=b"\xff" * 8000))

        async def send_audio(executor, host, payload, offset, indexes, started, progress, **kwargs):
            started()
            if len(payload) > 160:
                await asyncio.Future()
            progress(len(payload), False)

        self.enterContext(patch("ipcam_mcp.audio.send_in_worker", side_effect=send_audio))
        self.app = create_app(SimpleNamespace(mic_source="camera", usb_mic_device="test-usb",
                                              asr_url="ws://localhost:9000/v1/realtime"))

        for name in ("tts_pause_vad_threshold", "tts_vad_start_threshold"):
            invalid, _, response = self.request("GET", f"/audio?transcribe=1&{name}=1.2")
            await invalid
            self.assertEqual((await self.receive(response))["status"], 400)
        stream, incoming, outgoing = self.request(
            "GET", "/audio?transcribe=1&source=usb&model=parakeet&tts_vad_start_threshold=0.65",
        )
        try:
            self.assertEqual((await self.receive(outgoing))["status"], 200)
            self.token = (await self.event(outgoing, "session"))["session"]
            async with asyncio.timeout(2):
                while not usb_mic.subscribers:
                    await asyncio.sleep(0.005)
            self.assertFalse(camera_mic.subscribers)
            self.assertIn("?model=parakeet-tdt_ctc-0.6b-ja", connection.call_args.args[0])
            active = await self.speak("再生中の発話")
            self.assertEqual(await self.event(outgoing, "start"), {"id": active})
            queued = await self.speak("待機中の発話")
            pcm = await self.upload(160)
            for sequence in range(2):
                usb_mic.publish_pcm(sequence.to_bytes(4, "big"), struct.pack("<h", 3000) * 320, 8000)
            start = await self.event(outgoing, "transcription_start")
            self.assertEqual((start["id"], start["source"], start["trigger_vad"]), (1, "usb", .7))
            self.assertEqual(socket.send.await_count, 1)

            for sequence in range(2, 22):
                usb_mic.publish_pcm(sequence.to_bytes(4, "big"), bytes(640), 8000)
            self.assertEqual(await self.event(outgoing, "end"),
                             {"id": active, "length": 8000, "reason": "cancelled"})
            self.assertEqual(await self.event(outgoing, "end"),
                             {"id": queued, "length": None, "reason": "cancelled"})
            self.assertEqual(await self.event(outgoing, "transcription_result"),
                             {"source": "usb", "id": start["id"], "text": "認識結果"})
            self.assertEqual(await self.event(outgoing, "start"), {"id": pcm})
            self.assertEqual(await self.event(outgoing, "end"),
                             {"id": pcm, "length": 160, "reason": "completed"})
            usb_mic.reset()
            error = await self.event(outgoing, "transcription_error")
            self.assertEqual((error["source"], error["code"]), ("usb", "microphone_interrupted"))
        finally:
            incoming.put_nowait({"type": "http.disconnect"})
            await asyncio.wait_for(stream, 2)
        self.assertFalse(usb_mic.subscribers)

    async def test_tts_vad_pause_extends_and_empty_result_releases_speech_hold(self):
        callbacks = asyncio.get_running_loop().create_future()

        async def transcribe(url, frames, options, emit, *, on_vad):
            callbacks.set_result((on_vad, emit))
            await asyncio.Future()

        self.enterContext(patch("ipcam_mcp.audio.transcribe_stream", side_effect=transcribe))
        options = TranscriptionOptions()
        session = Session(None, ("ws://localhost", "usb", Microphone(), options))
        self.addAsyncCleanup(session.wait_closed)
        self.addCleanup(session.close)
        on_vad, emit = await callbacks
        session.enqueue(None, (), text="待機中の発話")
        job = session.pending[0]
        on_vad(0.6)
        self.assertFalse(session.playback_paused(job))
        on_vad(0.7)
        first_timer = session.tts_pause_timer
        self.assertTrue(session.playback_paused(job))
        await asyncio.sleep(0)
        on_vad(0.7)
        self.assertTrue(first_timer.cancelled())
        self.assertGreater(session.tts_pause_timer.when(), first_timer.when())

        emit("transcription_start", id=1)
        async with asyncio.timeout(1):
            while session.tts_pause_timer is not None:
                session.changed.clear()
                await session.changed.wait()
        self.assertTrue(session.playback_paused(job))
        emit("transcription_result", id=1, text="")
        self.assertFalse(session.playback_paused(job))
        session.pause()
        emit("transcription_start", id=2)
        emit("transcription_discarded", id=2, reason="too_short")
        self.assertTrue(session.playback_paused(job))
        self.assertEqual(list(session.pending), [job])

    async def test_empty_transcription_resumes_active_tts_at_its_saved_offset(self):
        callbacks = asyncio.get_running_loop().create_future()
        starts = asyncio.Queue()
        stopped = asyncio.Event()

        async def transcribe(url, frames, options, emit, *, on_vad):
            callbacks.set_result((emit, on_vad))
            await asyncio.Future()

        async def send_audio(executor, host, payload, offset, indexes, started, progress, **kwargs):
            started()
            starts.put_nowait(offset)
            if offset == 0:
                progress(320, False)
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()
            progress(len(payload), False)

        self.enterContext(patch("ipcam_mcp.audio.transcribe_stream", side_effect=transcribe))
        self.enterContext(patch("ipcam_mcp.audio.send_in_worker", side_effect=send_audio))
        self.enterContext(patch.object(Session, "prepare", return_value=b"\xff" * 8000))
        state = SimpleNamespace(host="127.0.0.1", microphone=SimpleNamespace(sample_rate=8000))
        session = Session(state, ("ws://localhost", "usb", Microphone(), TranscriptionOptions()))
        self.addAsyncCleanup(session.wait_closed)
        self.addCleanup(session.close)

        emit, on_vad = await callbacks
        self.assertIsNone(on_vad(0.4))
        job_id = session.enqueue(None, (160, 320), text="途中から再開する発話")
        self.assertEqual(await asyncio.wait_for(starts.get(), 2), 0)
        self.assertEqual(await self.receive(session.events), ("start", {"id": job_id}))
        self.assertAlmostEqual(on_vad(0.7), 0.95)
        emit("transcription_start", id=1)
        await asyncio.wait_for(stopped.wait(), 2)
        self.assertAlmostEqual(on_vad(0.7), 0.95)
        self.assertTrue(starts.empty())
        emit("transcription_result", id=1, text="")
        self.assertEqual(await asyncio.wait_for(starts.get(), 2), 320)
        self.assertEqual(await self.receive(session.events), ("transcription_start", {"source": "usb", "id": 1}))
        self.assertEqual(await self.receive(session.events),
                         ("transcription_result", {"source": "usb", "id": 1, "text": ""}))
        for index in (160, 320):
            self.assertEqual(await self.receive(session.events), ("index", {"id": job_id, "index": index}))
        self.assertEqual(await self.receive(session.events),
                         ("end", {"id": job_id, "length": 8000, "reason": "completed"}))
        self.assertIsNone(on_vad(0.4))

    def test_tts_vad_start_threshold_default_and_override(self):
        self.assertAlmostEqual(TranscriptionOptions().tts_start_score, 0.95)
        self.assertAlmostEqual(TranscriptionOptions.parse({"vad_start_threshold": "0.75"}).tts_start_score, 0.90)
        self.assertEqual(TranscriptionOptions.parse({"vad_start_threshold": "0.90"}).tts_start_score, 1)
        self.assertEqual(TranscriptionOptions.parse({"tts_vad_start_threshold": "0.42"}).tts_start_score, 0.42)

    async def test_16khz_speaker_frames_preserve_8khz_playback_duration(self):
        outgoing = await self.connect_audio(sample_rate=16000, mic_source="usb")
        pcm = struct.pack("<320h", *(i * 50 for i in range(320)))
        job = json.loads(await self.post(
            "/audio", 202, pcm, content_type="application/octet-stream",
            x_audio_length="320", x_audio_indexes="160",
        ))["id"]
        self.assertEqual(await self.event(outgoing, "start"), {"id": job})
        for sequence in (1, 2):
            command, frame = await self.receive(self.frames)
            self.assertEqual(command, 4)
            self.assertEqual(frame[:24], bytes.fromhex("d30201003e800010") +
                             struct.pack(">IIII", sequence, 320, (sequence - 1) * 20, 0))
            samples = encode_mulaw(pcm)[(sequence - 1) * 160:sequence * 160]
            self.assertEqual(frame[24::2], samples)
            self.assertEqual(frame[25::2], samples)
        self.assertEqual(await self.event(outgoing, "index"), {"id": job, "index": 160})
        self.assertEqual(await self.event(outgoing, "end"), {"id": job, "length": 320, "reason": "completed"})

    async def test_sse_pause_resume_cancel_and_normal_completion(self):
        encode_threads, send_threads = set(), set()
        send_frame = camera.send_speaker_frame

        def track_encode(pcm):
            encode_threads.add(get_ident())
            return encode_mulaw(pcm)

        async def track_send(*args, **kwargs):
            send_threads.add(get_ident())
            await send_frame(*args, **kwargs)

        self.enterContext(patch("ipcam_mcp.audio.encode_mulaw", track_encode))
        self.enterContext(patch.object(camera, "send_speaker_frame", track_send))
        outgoing = await self.connect_audio()
        await self.post("/audio", 400, b"\0", content_type="application/octet-stream", x_audio_length="1")

        first = await self.upload(8000, "0,1600")
        self.assertEqual(await self.event(outgoing, "start"), {"id": first})
        self.assertEqual(await self.event(outgoing, "index"), {"id": first, "index": 0})
        command, frame = await self.receive(self.frames)
        self.assertEqual(command, 4)
        self.assertEqual(frame, bytes.fromhex("d30201001f400010") +
                         struct.pack(">IIII", 1, 320, 0, 0) + b"\xff" * 320)
        await self.post("/audio/pause", 204)
        second = await self.upload(320, "0")
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(outgoing.get(), 0.24)
        await self.post("/audio/resume", 204)
        self.assertEqual(await self.event(outgoing, "index"), {"id": first, "index": 1600})
        self.assertEqual(len(self.speaker_connections), 1)
        await self.post("/audio/cancel", 204)
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": first, "length": 8000, "reason": "completed"})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": second, "length": 320, "reason": "cancelled"})

        await self.post("/audio/pause", 204)
        last = await self.upload(321, "321")
        next_id = await self.upload(320)
        await self.post("/audio/resume", 204)
        self.assertEqual(last, 3)
        self.assertEqual(await self.event(outgoing, "start"), {"id": last})
        self.assertEqual(await self.event(outgoing, "index"), {"id": last, "index": 321})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": last, "length": 321, "reason": "completed"})
        self.assertEqual(await self.event(outgoing, "start"), {"id": next_id})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": next_id, "length": 320, "reason": "completed"})
        self.assertTrue(encode_threads)
        self.assertEqual(len(send_threads), 1)
        self.assertTrue(encode_threads.isdisjoint(send_threads))
        self.assertNotIn(get_ident(), encode_threads | send_threads)

    async def test_pause_after_last_batch_completes_on_resume_without_sending_again(self):
        async def wait_for_pause(deadline):
            await asyncio.Future()

        self.enterContext(patch.object(audio_sender, "wait_until", wait_for_pause))
        outgoing = await self.connect_audio()
        job = await self.upload(320, "320")
        self.assertEqual(await self.event(outgoing, "start"), {"id": job})
        await self.post("/audio/pause", 204)
        self.assertTrue(outgoing.empty())

        await self.post("/audio/resume", 204)
        self.assertEqual(await self.event(outgoing, "index"), {"id": job, "index": 320})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": job, "length": 320, "reason": "completed"})
        for _ in range(6):
            await self.receive(self.frames)
        self.assertTrue(self.frames.empty())

    async def test_pcm_reopens_expired_or_peer_closed_speaker_connection(self):
        outgoing = await self.connect_audio()

        async def play_clip(expected_connections):
            job = await self.upload(320)
            self.assertEqual(await self.event(outgoing, "start"), {"id": job})
            sequences = [
                struct.unpack_from(">I", (await self.receive(self.frames))[1], 8)[0]
                for _ in range(6)
            ]
            self.assertEqual(sequences, list(range(1, 7)))
            self.assertEqual(await self.event(outgoing, "end"),
                             {"id": job, "length": 320, "reason": "completed"})
            self.assertEqual(len(self.speaker_connections), expected_connections)

        await play_clip(1)
        with patch.object(audio_sender, "SPEAKER_REUSE_SECONDS", 0):
            await play_clip(2)
        writer = self.speaker_connections[-1]
        writer.close()
        await writer.wait_closed()
        await play_clip(3)

    async def test_tts_shares_pcm_queue_and_sample_indexes(self):
        directory = self.tts_command(f"""
cd "$(dirname "$0")"
printf '%s' "$1" > text
exec {shlex.quote(sys.executable)} - "$2" <<'PY'
import sys
import wave

with wave.open(sys.argv[1], "wb") as output:
    output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
    output.writeframes(bytes(640))
PY
""")
        outgoing = await self.connect_audio()
        await self.post("/audio/pause", 204)
        text = 'カメラです"$(false)"。'
        speech = await self.speak(text, "0,320")
        pcm = await self.upload(320)
        short = await self.speak("短い区間", "8000")
        self.assertEqual((speech, pcm, short), (1, 2, 3))
        self.assertFalse((directory / "text").exists())

        await self.post("/audio/resume", 204)
        self.assertEqual(await self.event(outgoing, "start"), {"id": speech})
        self.assertEqual((directory / "text").read_text(), text)
        for index in (0, 320):
            self.assertEqual(await self.event(outgoing, "index"), {"id": speech, "index": index})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": speech, "length": 320, "reason": "completed"})
        self.assertEqual(await self.event(outgoing, "start"), {"id": pcm})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": pcm, "length": 320, "reason": "completed"})
        self.assertEqual(await self.event(outgoing, "start"), {"id": short})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": short, "length": 320, "reason": "completed"})

    async def test_tts_plays_first_section_before_next_is_ready_and_resumes_after_pause(self):
        calls = asyncio.Queue()
        release_second = asyncio.Event()
        second_ready = asyncio.Event()

        async def synthesize(text, max_samples):
            calls.put_nowait(text)
            if text == "こんにちは。":
                await release_second.wait()
                second_ready.set()
            return bytes(6400 if text == "やあ" else 640)

        self.enterContext(patch("ipcam_mcp.audio.synthesize", synthesize))
        outgoing = await self.connect_audio()
        speech = await self.speak("やあ、こんにちは。元気だったかな？　私は元気だよ！", "3200,3360")
        queued = await self.speak(
            "続けて、読みます。\n次です！？　How are you?! I’m fine, thanks.\nVersion 3.14 works!\t区切り"
        )
        self.assertEqual(await self.receive(calls), "やあ")
        self.assertEqual(await self.receive(calls), "こんにちは。")
        self.assertEqual(await self.event(outgoing, "start"), {"id": speech})
        await self.post("/audio/pause", 204)
        release_second.set()
        await asyncio.wait_for(second_ready.wait(), 2)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(outgoing.get(), 0.1)
        self.assertTrue(calls.empty())

        await self.post("/audio/resume", 204)
        for index in (3200, 3360):
            self.assertEqual(await self.event(outgoing, "index"), {"id": speech, "index": index})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": speech, "length": 4160, "reason": "completed"})
        self.assertEqual(await self.event(outgoing, "start"), {"id": queued})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": queued, "length": 1920, "reason": "completed"})
        self.assertEqual([calls.get_nowait() for _ in range(8)], [
            "元気だったかな？", "私は元気だよ！", "続けて、読みます。", "次です！？",
            "How are you?!", "I’m fine, thanks.", "Version 3.14 works!", "区切り",
        ])
        self.assertTrue(calls.empty())

        after_idle = await self.speak("もう一度、試します。")
        self.assertEqual(await self.event(outgoing, "start"), {"id": after_idle})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": after_idle, "length": 640, "reason": "completed"})
        self.assertEqual(len(self.speaker_connections), 1)
        sequences = []
        while not self.frames.empty():
            _, frame = self.frames.get_nowait()
            sequences.append(struct.unpack_from(">I", frame, 8)[0])
        self.assertEqual(sequences, list(range(1, len(sequences) + 1)))
        self.assertEqual([calls.get_nowait() for _ in range(2)], ["もう一度", "試します。"])
        self.assertTrue(calls.empty())

    async def test_failed_later_tts_section_ends_before_next_job_starts(self):
        fail_second = asyncio.Event()

        async def synthesize(text, max_samples):
            if text == "次の文。":
                await fail_second.wait()
                raise OSError("mock synthesis failure")
            return bytes(640)

        self.enterContext(patch("ipcam_mcp.audio.synthesize", synthesize))
        outgoing = await self.connect_audio()
        speech = await self.speak("最初の文。次の文。")
        self.assertEqual(await self.event(outgoing, "start"), {"id": speech})
        queued = await self.speak("次の再生。")

        with self.assertLogs("ipcam_mcp.audio", level="WARNING") as logs:
            fail_second.set()
            self.assertEqual(await self.event(outgoing, "end"),
                             {"id": speech, "length": 320, "reason": "failed"})
        self.assertIn(f"id={speech} section=2 started=True offset=320 length=320", logs.output[0])
        self.assertIn("OSError: mock synthesis failure", logs.output[0])
        self.assertEqual(await self.event(outgoing, "start"), {"id": queued})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": queued, "length": 320, "reason": "completed"})

    async def test_speaker_start_rejection_logs_protocol_fields_and_playback_id(self):
        outgoing = await self.connect_audio()
        self.speaker_reply = self.speaker_reply[:20] + b"\x00\x01" + self.speaker_reply[22:]
        with self.assertLogs("ipcam_mcp", level="INFO") as logs:
            job = await self.upload(320)
            self.assertEqual(await self.event(outgoing, "end"),
                             {"id": job, "length": 320, "reason": "failed"})
        failure, = [line for line in logs.output if "Audio playback failed" in line]
        self.assertIn(f"id={job} section=1 started=False offset=0 length=320", failure)
        self.assertIn("phase=open connection=1", failure)
        self.assertIn("command=8 body_bytes=24 media_bytes=0201 status_bytes=0001", failure)

    async def test_cancel_while_playing_stops_next_tts_section(self):
        calls = asyncio.Queue()
        cancelled = asyncio.Event()

        async def synthesize(text, max_samples):
            calls.put_nowait(text)
            if text == "合成中。":
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return bytes(16000)

        self.enterContext(patch("ipcam_mcp.audio.synthesize", synthesize))
        outgoing = await self.connect_audio()
        speech = await self.speak("再生中、合成中。最後。", "0,8000")
        self.assertEqual(await self.receive(calls), "再生中")
        self.assertEqual(await self.receive(calls), "合成中。")
        self.assertEqual(await self.event(outgoing, "start"), {"id": speech})
        self.assertEqual(await self.event(outgoing, "index"), {"id": speech, "index": 0})
        await self.post("/audio/cancel", 204)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(calls.empty())
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": speech, "length": 8000, "reason": "cancelled"})

        pcm = await self.upload(320)
        self.assertEqual(await self.event(outgoing, "start"), {"id": pcm})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": pcm, "length": 320, "reason": "completed"})

    async def test_tts_cancel_after_final_index_reports_completion_only_for_active_job(self):
        async def synthesize(text, max_samples):
            return bytes(2 * 40_000)

        self.enterContext(patch("ipcam_mcp.audio.synthesize", synthesize))
        outgoing = await self.connect_audio()
        speech = await self.speak("再生中。", "0,8000")
        queued = await self.speak("待機中。", "0")
        self.assertEqual(await self.event(outgoing, "start"), {"id": speech})
        for index in (0, 8000):
            self.assertEqual(await self.event(outgoing, "index"), {"id": speech, "index": index})
        await self.post("/audio/cancel", 204)
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": speech, "length": 40_000, "reason": "completed"})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": queued, "length": None, "reason": "cancelled"})

    async def test_cancel_during_synthesis_stops_child_and_clears_queue(self):
        directory = self.tts_command("""
cd "$(dirname "$0")"
sleep 30 &
child=$!
printf '%s\n%s\n' "$child" "$2" > starting
mv starting started
wait "$child"
""")
        outgoing = await self.connect_audio()
        speech = await self.speak("合成中にキャンセル")
        queued = await self.speak("合成の順番待ち")
        started = directory / "started"
        async with asyncio.timeout(2):
            while not started.exists():
                await asyncio.sleep(0.01)
        child, output = started.read_text().splitlines()
        await self.post("/audio/pause", 204)
        self.assertTrue(Path(output).parent.exists())
        await self.post("/audio/cancel", 204)
        self.assertFalse(Path(output).parent.exists())
        async with asyncio.timeout(2):
            while True:
                try:
                    process_state = Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[0]
                except FileNotFoundError:
                    break
                if process_state == "Z":
                    break
                await asyncio.sleep(0.01)
        for job in (speech, queued):
            self.assertEqual(await self.event(outgoing, "end"),
                             {"id": job, "length": None, "reason": "cancelled"})
        pcm = await self.upload(320)
        await self.post("/audio/resume", 204)
        self.assertEqual(await self.event(outgoing, "start"), {"id": pcm})
        self.assertEqual(await self.event(outgoing, "end"),
                         {"id": pcm, "length": 320, "reason": "completed"})
