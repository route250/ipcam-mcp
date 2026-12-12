"""Session-based PCM and speech playback with server-timed SSE notifications."""

import asyncio
from collections import deque
from dataclasses import dataclass
import json
import logging
import re
import secrets
from time import monotonic

from fastapi import HTTPException, Request
from starlette.requests import ClientDisconnect
from starlette.responses import Response, StreamingResponse

from . import camera
from .audio_codec import RATE, encode_mulaw
from .audio_sender import AudioSender, DEFAULT_L_RUN_MS, DEFAULT_L_START_MS, send_in_worker
from .face import FaceObserver, Observation
from .transcription import (
    DEFAULT_ASR_URL, MicrophoneInterrupted, TranscriptionOptions, microphone_audio, transcribe_stream,
)
from .tts import split_speech, synthesize
from .visual import EventImages, Vision

MAX_SAMPLES = 60 * RATE
MAX_JOBS = 32
MAX_INDEXES = 128
MAX_TEXT_BYTES = 8192
MAX_TRANSCRIPTION_BACKLOG = 128
MAX_VISUAL_BACKLOG = 8
SSE_PRECISION = dict(start_vad=3, trigger_vad=3, lookback_ms=1, rms=1)
TTS_VAD_PAUSE_SECONDS = 0.100
AUDIO_ERRORS = (OSError, EOFError, TimeoutError, camera.CameraError)
LOG = logging.getLogger(__name__)


@dataclass
class Job:
    id: int
    payload: bytes | None
    indexes: deque[int]
    text: str | None = None
    payload_start: int = 0
    offset: int = 0
    started: bool = False
    completion_index_reached: bool = False
    section: int = 1

    @property
    def length(self):
        return None if self.payload is None else self.payload_start + len(self.payload)


class Session:
    def __init__(self, state, recognition=None, *, l_start_ms=DEFAULT_L_START_MS,
                 l_run_ms=DEFAULT_L_RUN_MS, face_observer=None, motion_observer=None):
        self.state = state
        self.face_observer = face_observer
        self.face_task = None
        self.images = EventImages()
        self.l_start_ms = l_start_ms
        self.l_run_ms = l_run_ms
        self.token = secrets.token_urlsafe(24)
        self.log_id = secrets.token_hex(8)
        self.events = asyncio.Queue()
        self.changed = asyncio.Event()
        self.pending = deque()
        self.active = None
        self.operation = None
        self.segment = None
        self.paused = False
        self.tts_pause_timer = None
        self.tts_playing = False
        self.tts_vad_interrupted = False
        self.transcription_ids = set()
        self.closed = False
        self.generation = 0
        self.tts_generation = 0
        self.next_id = 1
        self.outstanding = 0
        self.uploads = 0
        self.encoding = asyncio.Lock()
        self.sender = AudioSender(self.log_id)
        self.worker = asyncio.create_task(self.run())
        self.transcriber = (asyncio.create_task(self.recognize(*recognition)) if recognition else None)
        self.motion_task = (asyncio.create_task(motion_observer.monitor(self.emit_visual))
                            if motion_observer is not None else None)

    def enqueue(self, payload, indexes, *, text=None):
        job = Job(self.next_id, payload, deque(indexes), text=text)
        self.next_id += 1
        self.outstanding += 1
        self.pending.append(job)
        LOG.info("Audio queued: session=%s id=%d kind=%s samples=%s text_chars=%d queued=%d",
                 self.log_id, job.id, "tts" if text is not None else "pcm", job.length,
                 len(text) if text is not None else 0, len(self.pending))
        self.changed.set()
        return job.id

    def emit(self, event, **data):
        self.events.put_nowait((event, data))

    def emit_visual(self, event, observation, *, before=None, **data):
        limit = MAX_TRANSCRIPTION_BACKLOG if event == "face_result" else MAX_VISUAL_BACKLOG
        if self.closed or self.events.qsize() >= limit:
            return
        if before is not None:
            data["before"] = self.images.remember(before)
        if observation.frame is not None:
            data["frame"] = self.images.remember(observation.frame)
        self.emit(event, **observation.event_data(), **data)

    async def identify_face(self, transcription_id, allow_search=True):
        result = await self.face_observer.observe(allow_search=allow_search)
        self.emit_visual("face_result", result, transcription_id=transcription_id)

    async def recognize(self, url, source, microphone, options):
        def emit(event, **data):
            if self.events.qsize() >= MAX_TRANSCRIPTION_BACKLOG:
                raise RuntimeError("SSE transcription event backlog exceeded")
            if event == "transcription_start":
                self.transcription_ids.add(data["id"])
                self.pause_tts()
            elif event in ("transcription_result", "transcription_discarded"):
                if event == "transcription_result" and data["text"]:
                    self.cancel_tts()
                self.transcription_ids.discard(data["id"])
                self.changed.set()
            self.emit(event, source=source, **data)
            if event == "transcription_start" and self.face_observer is not None:
                if self.face_task is not None and not self.face_task.done():
                    self.emit_visual("face_result", Observation(), transcription_id=data["id"])
                else:
                    tts_active = self.active is not None and self.active.text is not None
                    self.face_task = asyncio.create_task(self.identify_face(data["id"], not tts_active))

        def on_vad(score):
            during_tts = (self.active is not None and self.active.text is not None and not self.paused
                          and (self.tts_playing or self.tts_vad_interrupted))
            if score > options.tts_pause_vad_threshold:
                if self.tts_playing and not self.paused:
                    self.tts_vad_interrupted = True
                if self.tts_pause_timer is not None:
                    self.tts_pause_timer.cancel()
                self.tts_pause_timer = asyncio.get_running_loop().call_later(
                    TTS_VAD_PAUSE_SECONDS, self.release_tts_pause,
                )
                self.pause_tts()
            return options.tts_start_score if during_tts else None

        try:
            await transcribe_stream(url, microphone_audio(microphone), options, emit, on_vad=on_vad)
        except MicrophoneInterrupted as error:
            self.emit("transcription_error", source=source, code="microphone_interrupted", message=str(error))
        except Exception as error:
            LOG.warning("Transcription stopped for source %s: %s (%s)", source, error, type(error).__name__)
            self.emit("transcription_error", source=source, code="transcription_failed",
                      message="Speech recognition stopped")
        finally:
            self.interrupt(self.face_task)
            self.transcription_ids.clear()
            if self.tts_pause_timer is not None:
                self.tts_pause_timer.cancel()
            self.release_tts_pause()

    def pause_tts(self):
        if self.active is not None and self.active.text is not None:
            self.interrupt(self.segment)

    def release_tts_pause(self):
        self.tts_pause_timer = None
        self.tts_vad_interrupted = False
        self.changed.set()

    def playback_paused(self, job):
        return self.paused or (
            job.text is not None and (self.tts_pause_timer is not None or bool(self.transcription_ids))
        )

    def cancel_tts(self):
        self.tts_generation += 1
        if self.active is not None and self.active.text is not None:
            self.finish(self.active, "cancelled")
            self.active = None
            self.interrupt(self.operation)
        remaining = deque()
        for job in self.pending:
            if job.text is None:
                remaining.append(job)
            else:
                self.finish(job, "cancelled")
        self.pending = remaining

    def finish(self, job, reason):
        LOG.info("Audio ended: session=%s id=%d section=%d reason=%s started=%s offset=%d length=%s",
                 self.log_id, job.id, job.section, reason, job.started, job.offset, job.length)
        self.emit("end", id=job.id, length=job.length, reason=reason)

    def discard(self):
        self.generation += 1
        if self.active is not None:
            reason = "completed" if self.active.completion_index_reached else "cancelled"
            self.finish(self.active, reason)
            self.active = None
        while self.pending:
            self.finish(self.pending.popleft(), "cancelled")
        return self.interrupt(self.operation)

    @staticmethod
    def interrupt(task):
        if task is not None and not task.done() and not task.cancelling():
            task.cancel()
        return task

    def pause(self):
        self.paused = True
        return self.interrupt(self.segment)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.discard()
        self.interrupt(self.transcriber)
        self.interrupt(self.face_task)
        self.interrupt(self.motion_task)
        self.changed.set()

    async def wait_closed(self):
        if self.face_task is not None:
            await asyncio.gather(self.face_task, return_exceptions=True)
        if self.motion_task is not None:
            await asyncio.gather(self.motion_task, return_exceptions=True)
        if self.transcriber is None:
            await self.worker
        else:
            await asyncio.gather(self.worker, self.transcriber, return_exceptions=True)

    async def run(self):
        try:
            from_idle = True
            while not self.closed:
                if not self.pending or self.playback_paused(self.pending[0]):
                    from_idle = True
                    self.changed.clear()
                    await self.changed.wait()
                    continue
                job = self.active = self.pending.popleft()
                operation = self.play_speech(job, from_idle) if job.text is not None else self.play_chunk(job)
                self.operation = asyncio.create_task(operation)
                try:
                    reason, = await asyncio.gather(self.operation, return_exceptions=True)
                finally:
                    self.operation = None
                from_idle = self.active is not job or not job.started
                if self.active is not job:
                    continue
                self.active = None
                if isinstance(reason, BaseException):
                    LOG.error("Unexpected audio playback failure: session=%s id=%d section=%d started=%s offset=%d length=%s",
                              self.log_id, job.id, job.section, job.started, job.offset, job.length, exc_info=reason)
                    reason = "failed"
                self.finish(job, reason)
        finally:
            await self.sender.close()

    async def wait_resumed(self, job):
        while self.playback_paused(job):
            self.changed.clear()
            await self.changed.wait()

    async def prepare(self, job, section, text, max_samples):
        clock = asyncio.get_running_loop().time
        began = clock()
        LOG.info("TTS synthesis started: session=%s id=%d section=%d text_chars=%d",
                 self.log_id, job.id, section, len(text))
        pcm = await synthesize(text, max_samples)
        payload = await asyncio.to_thread(encode_mulaw, pcm)
        LOG.info("TTS synthesis ready: session=%s id=%d section=%d samples=%d elapsed_ms=%.0f",
                 self.log_id, job.id, section, len(payload), (clock() - began) * 1000)
        return payload

    async def play_speech(self, job, from_idle):
        sections = split_speech(job.text, from_idle)
        section = next(sections, None)
        synthesis = None
        try:
            if section is None:
                raise ValueError("TTS text contains no speech sections")
            while section is not None:
                await self.wait_resumed(job)
                if synthesis is None:
                    synthesis = asyncio.create_task(self.prepare(job, job.section, section, MAX_SAMPLES - job.offset))
                payload = await asyncio.shield(synthesis)
                synthesis = None
                section = next(sections, None)
                length = job.offset + len(payload)
                job.payload_start = job.offset
                job.payload = payload
                await self.wait_resumed(job)
                if section is not None:
                    synthesis = asyncio.create_task(self.prepare(job, job.section + 1, section, MAX_SAMPLES - length))
                reason = await self.play_chunk(job)
                if reason != "completed":
                    return reason
                if section is not None:
                    job.section += 1
            return "completed"
        except (OSError, ValueError) as error:
            LOG.warning("Speech synthesis failed: session=%s id=%d section=%d started=%s offset=%d length=%s error=%s: %s",
                        self.log_id, job.id, job.section, job.started, job.offset, job.length,
                        type(error).__name__, error)
            return "failed"
        finally:
            if synthesis is not None:
                self.interrupt(synthesis)
                await asyncio.gather(synthesis, return_exceptions=True)

    async def play_chunk(self, job):
        try:
            await self.wait_resumed(job)
            while job.offset < job.length:
                segment = self.segment = asyncio.create_task(self.play(job))
                try:
                    await asyncio.wait((segment,))
                    if not segment.cancelled():
                        return segment.result()
                finally:
                    if not segment.done():
                        self.interrupt(segment)
                        await asyncio.gather(segment, return_exceptions=True)
                    self.segment = None
                await self.wait_resumed(job)
                while job.indexes and job.indexes[0] <= job.offset:
                    self.emit_index(job)
            return "completed"
        except asyncio.CancelledError:
            await self.sender.reset()
            raise

    def emit_index(self, job):
        index = job.indexes.popleft()
        job.completion_index_reached = not job.indexes
        self.emit("index", id=job.id, index=index)

    async def play(self, job):
        host = self.state.host
        sample_rate = self.state.microphone.sample_rate
        if not host or sample_rate not in camera.MIC_SAMPLE_RATES:
            LOG.warning("Audio playback unavailable: session=%s id=%d section=%d offset=%d length=%s "
                        "camera_connected=%s sample_rate=%s",
                        self.log_id, job.id, job.section, job.offset, job.length, bool(host), sample_rate)
            return "failed"

        def started():
            if self.active is job:
                self.tts_playing = job.text is not None and not self.playback_paused(job)
                if not job.started:
                    job.started = True
                    self.emit("start", id=job.id)

        def progress(offset, reached):
            if self.active is job:
                job.offset = job.payload_start + offset
                if reached:
                    self.emit_index(job)

        try:
            indexes = tuple(index - job.payload_start for index in job.indexes if index <= job.length)
            LOG.info("Audio sending: session=%s id=%d section=%d offset=%d length=%d output_rate=%d",
                     self.log_id, job.id, job.section, job.offset, job.length, sample_rate)
            await send_in_worker(self.sender, host, job.payload, job.offset - job.payload_start, indexes,
                                 started, progress, sample_rate=sample_rate,
                                 l_start_ms=self.l_start_ms, l_run_ms=self.l_run_ms)
        except AUDIO_ERRORS as error:
            LOG.warning("Audio playback failed: session=%s id=%d section=%d started=%s offset=%d length=%d output_rate=%d error=%s: %s",
                        self.log_id, job.id, job.section, job.started, job.offset, job.length, sample_rate,
                        type(error).__name__, error)
            return "failed"
        except asyncio.CancelledError:
            LOG.info("Audio sending interrupted: session=%s id=%d section=%d offset=%d active=%s manual_pause=%s",
                     self.log_id, job.id, job.section, job.offset, self.active is job, self.paused)
            raise
        finally:
            self.tts_playing = False
        return "completed"

    async def stream(self):
        yield sse("session", {"session": self.token})
        while True:
            try:
                async with asyncio.timeout(10):
                    event, data = await self.events.get()
            except TimeoutError:
                self.images.evict(monotonic())
                yield ": keepalive\n\n"
                continue
            self.images.evict(monotonic())
            yield sse(event, data)
            if event == "end":
                self.outstanding -= 1


def sse(event, data):
    payload = {key: round(value, SSE_PRECISION[key]) if key in SSE_PRECISION and isinstance(value, float) else value
               for key, value in data.items()}
    if "face_id" in payload:
        payload["face_id"] = payload["face_id"].zfill(6)
    for key in ("face_ids", "added_face_ids", "removed_face_ids"):
        if key in payload:
            payload[key] = [face_id.zfill(6) for face_id in payload[key]]
    for key in ("faces", "persons"):
        if key in payload:
            payload[key] = [dict(region, face_id=region["face_id"].zfill(6)) if "face_id" in region else region
                            for region in payload[key]]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {encoded}\n\n"


class SessionResponse(StreamingResponse):
    def __init__(self, session, release):
        super().__init__(session.stream(), media_type="text/event-stream",
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self.session = session
        self.release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.session.close()
            cleanup = asyncio.create_task(self.session.wait_closed())
            cleanup.add_done_callback(lambda _: self.release())
            await asyncio.shield(cleanup)


def parse_headers(request):
    if request.headers.get("content-type", "").lower() != "application/octet-stream":
        raise HTTPException(415, "Expected application/octet-stream")
    length = request.headers.get("x-audio-length", "")
    if not re.fullmatch(r"[0-9]{1,6}", length) or not 1 <= int(length) <= MAX_SAMPLES:
        raise HTTPException(400, f"X-Audio-Length must be 1 to {MAX_SAMPLES} samples")
    length = int(length)
    return length, parse_indexes(request, length)


def parse_indexes(request, length):
    raw = request.headers.get("x-audio-indexes", "")
    parts = raw.split(",") if raw else []
    if len(parts) > MAX_INDEXES or any(not re.fullmatch(r"[0-9]{1,6}", part) for part in parts):
        raise HTTPException(400, "X-Audio-Indexes must be a comma-separated list of up to 128 samples")
    indexes = [int(part) for part in parts]
    if indexes != sorted(set(indexes)) or (indexes and indexes[-1] > length):
        raise HTTPException(400, "Indexes must increase strictly and be within the audio length")
    return indexes


async def read_upload(request, limit, description, overflow):
    body = bytearray()
    try:
        async with asyncio.timeout(15):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise overflow
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, f"{description} upload timed out") from None
    except ClientDisconnect:
        raise HTTPException(400, f"{description} upload disconnected") from None
    return bytes(body)


async def read_pcm(request, size):
    mismatch = HTTPException(400, "PCM byte length does not match X-Audio-Length")
    pcm = await read_upload(request, size, "PCM", mismatch)
    if len(pcm) != size:
        raise mismatch
    return pcm


async def read_text(request):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "text/plain":
        raise HTTPException(415, "Expected text/plain")
    overflow = HTTPException(413, f"TTS text exceeds {MAX_TEXT_BYTES} bytes")
    body = await read_upload(request, MAX_TEXT_BYTES, "TTS", overflow)
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(400, "TTS text must be valid UTF-8") from None
    if not text.strip() or "\0" in text:
        raise HTTPException(400, "TTS text must be nonempty and contain no NUL bytes")
    return text


class Audio:
    def __init__(self, state, microphones, mic_source, asr_url=None, *,
                 l_start_ms=DEFAULT_L_START_MS, l_run_ms=DEFAULT_L_RUN_MS, controller=None):
        self.state = state
        self.controller = controller
        self.microphones = microphones
        self.mic_source = mic_source
        self.asr_url = asr_url or DEFAULT_ASR_URL
        self.l_start_ms = l_start_ms
        self.l_run_ms = l_run_ms
        self.session = None
        self.vision = None

    def get_vision(self):
        if self.vision is None:
            self.vision = Vision(self.state, self.state.settings.state_path.parent / "face")
        return self.vision

    def require_session(self, request):
        session = self.session
        token = request.headers.get("x-audio-session", "").encode("latin-1")
        if session is None or session.closed or not secrets.compare_digest(token, session.token.encode()):
            raise HTTPException(404, "Audio session is unavailable")
        return session

    def attach(self, app):
        @app.get("/audio")  # Legacy SSE entry point.
        @app.get("/session")
        async def connect(request: Request, transcribe: bool = False, source: str | None = None,
                          face_search: bool = False, motion: bool = False):
            if self.session is not None:
                raise HTTPException(409, "An audio session is already connected")
            if face_search and not transcribe:
                raise HTTPException(400, "Face search requires transcribe=1")
            recognition = None
            if transcribe:
                selected = self.mic_source if source is None else source
                microphone = self.microphones.get(selected)
                if microphone is None:
                    raise HTTPException(400, "Transcription microphone source is not available")
                try:
                    options = TranscriptionOptions.parse(request.query_params)
                except ValueError as error:
                    raise HTTPException(400, str(error)) from None
                recognition = (self.asr_url, selected, microphone, options)
            observer = FaceObserver(self.state, self.get_vision(), self.controller) if face_search else None
            self.session = Session(self.state, recognition, l_start_ms=self.l_start_ms,
                                   l_run_ms=self.l_run_ms, face_observer=observer,
                                   motion_observer=self.get_vision() if motion else None)
            return SessionResponse(self.session, self.release)

        @app.get("/session/frames/{identifier}")
        async def event_frame(identifier: int, request: Request):
            session = self.require_session(request)
            jpeg = session.images.get(identifier)
            if jpeg is None:
                raise HTTPException(404, "Event frame is unavailable")
            return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

        @app.post("/audio", status_code=202)
        async def enqueue(request: Request):
            session = self.require_session(request)
            length, indexes = parse_headers(request)
            if session.outstanding + session.uploads >= MAX_JOBS:
                raise HTTPException(429, "Audio queue is full")
            generation = session.generation
            session.uploads += 1
            try:
                pcm = await read_pcm(request, length * 2)
                async with session.encoding:
                    if session.closed or session.generation != generation:
                        raise HTTPException(409, "Audio upload was cancelled")
                    payload = await asyncio.to_thread(encode_mulaw, pcm)
                    if session.closed or session.generation != generation:
                        raise HTTPException(409, "Audio upload was cancelled")
                    return {"id": session.enqueue(payload, indexes)}
            finally:
                session.uploads -= 1

        @app.post("/tts", status_code=202)
        async def enqueue_tts(request: Request):
            session = self.require_session(request)
            indexes = parse_indexes(request, MAX_SAMPLES)
            if session.outstanding + session.uploads >= MAX_JOBS:
                raise HTTPException(429, "Audio queue is full")
            generation = session.generation, session.tts_generation
            session.uploads += 1
            try:
                text = await read_text(request)
                if session.closed or (session.generation, session.tts_generation) != generation:
                    raise HTTPException(409, "TTS upload was cancelled")
                return {"id": session.enqueue(None, indexes, text=text)}
            finally:
                session.uploads -= 1

        @app.post("/audio/pause", status_code=204)
        async def pause(request: Request):
            session = self.require_session(request)
            segment = session.pause()
            if segment is not None:
                await asyncio.wait((segment,))

        @app.post("/audio/resume", status_code=204)
        async def resume(request: Request):
            session = self.require_session(request)
            session.paused = False
            session.changed.set()

        @app.post("/audio/cancel", status_code=204)
        async def cancel(request: Request):
            session = self.require_session(request)
            segment = session.discard()
            if segment is not None:
                await asyncio.wait((segment,))

    def release(self):
        self.session = None

    async def close(self):
        if self.vision is not None:
            await self.vision.stop_preview()
        if self.session is not None:
            self.session.close()
            await asyncio.shield(self.session.wait_closed())
