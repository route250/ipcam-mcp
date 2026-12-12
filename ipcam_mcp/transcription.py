"""Silero VAD segmentation and speech.cpp Realtime transcription."""

import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, fields, replace
import json
from pathlib import Path
from urllib.parse import urlencode

from websockets.asyncio.client import connect

MODEL_IDS = {
    "haas-ja": "Haas-ja-v1.0",
    "parakeet": "parakeet-tdt_ctc-0.6b-ja",
}
DEFAULT_ASR_URL = "ws://localhost:9931/v1/realtime"
RATE = 24000  # Realtime API input is mono PCM16 at 24 kHz.
MIN_SPEECH_MS = 0
VAD_MODEL_INTERVAL_MS = 32
VAD_FRAME_BYTES = RATE * VAD_MODEL_INTERVAL_MS // 1000 * 2
# One speech.cpp WebSocket message allows 16 MiB. Reserve space for the JSON envelope.
MAX_SEGMENT_MS = (((16 << 20) - 128) // 4 * 3) * 1000 // (RATE * 2)
MIN_COMMIT_BYTES = RATE * 20 // 1000 * 2


@dataclass(frozen=True)
class VadThresholds:
    start_score: float = 0.80
    start_rms: float = 1900
    lookback_score: float = 0.10
    end_score: float = 0.05


DEFAULT_VAD_THRESHOLDS = VadThresholds()


@dataclass(frozen=True)
class VadTiming:
    start_ms: int = 64
    lookback_ms: int = 640
    end_wait_ms: int = 640
    continuation_ms: int = 640
    max_segment_ms: int = 60000


DEFAULT_VAD_TIMING = VadTiming()


@dataclass(frozen=True)
class AudioGain:
    target_peak: float = 0.70
    max_gain: float = 64.0

    def multiplier(self, peak):
        if not peak:
            return 1.0
        return max(1.0, min(self.max_gain, self.target_peak / peak))


DEFAULT_VAD_GAIN = AudioGain()
DEFAULT_ASR_GAIN = AudioGain(target_peak=0.70, max_gain=64.0)


@dataclass(frozen=True)
class TranscriptionOptions:
    model: str = "haas-ja"
    min_speech_ms: int = MIN_SPEECH_MS
    vad_interval_ms: int = VAD_MODEL_INTERVAL_MS
    vad_start_ms: int = DEFAULT_VAD_TIMING.start_ms
    vad_lookback_ms: int = DEFAULT_VAD_TIMING.lookback_ms
    vad_end_wait_ms: int = DEFAULT_VAD_TIMING.end_wait_ms
    vad_continuation_ms: int = DEFAULT_VAD_TIMING.continuation_ms
    vad_max_segment_ms: int = DEFAULT_VAD_TIMING.max_segment_ms
    vad_start_threshold: float = DEFAULT_VAD_THRESHOLDS.start_score
    tts_vad_start_threshold: float | None = None
    rms_start_threshold: float = DEFAULT_VAD_THRESHOLDS.start_rms
    vad_lookback_threshold: float = DEFAULT_VAD_THRESHOLDS.lookback_score
    vad_end_threshold: float = DEFAULT_VAD_THRESHOLDS.end_score
    tts_pause_vad_threshold: float = 0.60
    vad_target_peak: float = DEFAULT_VAD_GAIN.target_peak
    vad_max_gain: float = DEFAULT_VAD_GAIN.max_gain
    asr_target_peak: float = DEFAULT_ASR_GAIN.target_peak
    asr_max_gain: float = DEFAULT_ASR_GAIN.max_gain

    @property
    def tts_start_score(self):
        if self.tts_vad_start_threshold is not None:
            return self.tts_vad_start_threshold
        return min(1.0, self.vad_start_threshold + 0.15)

    @classmethod
    def parse(cls, values):
        parsed = {}
        for field in fields(cls):
            if field.name in values:
                try:
                    convert = float if field.default is None else type(field.default)
                    parsed[field.name] = convert(values[field.name])
                except (ValueError, TypeError):
                    raise ValueError(f"{field.name} has an invalid value") from None
        options = cls(**parsed)
        if options.model not in MODEL_IDS:
            raise ValueError("model must be haas-ja or parakeet")
        interval = options.vad_interval_ms
        if interval not in (32, 64):
            raise ValueError("vad_interval_ms must be 32 or 64")
        effective_limit = options.vad_max_segment_ms // interval * interval
        for name, minimum, maximum in (
            ("vad_max_segment_ms", interval, MAX_SEGMENT_MS),
            ("vad_start_ms", 1, effective_limit),
            ("min_speech_ms", 0, effective_limit),
            ("vad_lookback_ms", 0, float("inf")),
            ("vad_end_wait_ms", 0, float("inf")),
            ("vad_continuation_ms", 0, float("inf")),
            ("vad_start_threshold", 0, 1),
            ("rms_start_threshold", 0, 32768),
            ("vad_lookback_threshold", 0, 1),
            ("vad_end_threshold", 0, 1),
            ("tts_pause_vad_threshold", 0, 1),
            ("vad_target_peak", 0, 1),
            ("asr_target_peak", 0, 1),
        ):
            if not minimum <= getattr(options, name) <= maximum:
                limit = f"{minimum} to {maximum}" if maximum != float("inf") else f"at least {minimum}"
                raise ValueError(f"{name} must be {limit}")
        if not 0 <= options.tts_start_score <= 1:
            raise ValueError("tts_vad_start_threshold must be 0 to 1")
        for name in ("vad_max_gain", "asr_max_gain"):
            if not 1 <= getattr(options, name) < float("inf"):
                raise ValueError(f"{name} must be finite and at least 1")
        return options


async def receive(ws):
    event = json.loads(await ws.recv())
    if event["type"] in {"error", "conversation.item.input_audio_transcription.failed"}:
        raise RuntimeError(event["error"]["message"])
    return event


async def expect(ws, kind):
    event = await asyncio.wait_for(receive(ws), 15)
    if event["type"] != kind:
        raise RuntimeError(f"{kind} の待機中に {event['type']} を受信しました")


async def append_audio(ws, pcm):
    await ws.send(json.dumps({
        "type": "input_audio_buffer.append",
        "audio": base64.b64encode(pcm).decode("ascii"),
    }))


class PcmResampler:
    """Interpolate native signed PCM to 24 kHz across consecutive frames."""

    def __init__(self, rate, samples):
        import numpy as np

        self.source_positions = np.arange(samples + 1)
        self.output_positions = np.arange(1, samples * RATE // rate + 1) * rate / RATE
        self.history = np.empty(samples + 1, dtype="<i2")
        self.expected_sequence = None
        self.sequence_step = samples // 320

    def convert(self, sequence, pcm):
        import numpy as np

        values = np.frombuffer(pcm, dtype="<i2")
        self.history[0] = self.history[-1] if sequence == self.expected_sequence else values[0]
        self.history[1:] = values
        self.expected_sequence = (sequence + self.sequence_step) & 0xFFFFFFFF
        return np.interp(self.output_positions, self.source_positions, self.history).round().astype("<i2").tobytes()


class MicrophoneInterrupted(RuntimeError):
    pass


@asynccontextmanager
async def microphone_audio(microphone):
    with microphone.pcm_queue() as queue:
        async def frames():
            rate = None
            resampler = None
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), 5)
                except TimeoutError:
                    raise MicrophoneInterrupted("No microphone audio for 5 seconds") from None
                if isinstance(item, int):
                    raise MicrophoneInterrupted("Microphone stream reset")
                sample_rate, frame = item
                if rate is None:
                    rate = sample_rate
                    resampler = PcmResampler(rate, (len(frame) - 4) // 2)
                elif sample_rate != rate:
                    raise MicrophoneInterrupted("Microphone sample rate changed")
                sequence = int.from_bytes(frame[:4], "big")
                if resampler.expected_sequence is not None and sequence != resampler.expected_sequence:
                    raise MicrophoneInterrupted("Microphone frames were lost")
                yield resampler.convert(sequence, memoryview(frame)[4:])

        yield frames()


class SileroV63:
    """Run Silero VAD v6.3 on 32 ms blocks of 16 kHz audio."""

    BLOCK_SAMPLES = 512

    def __init__(self):
        import numpy as np
        import onnxruntime as ort

        # snakers4/silero-vad v6.3, src/silero_vad/data/silero_vad_16k_op15.onnx
        model = Path(__file__).with_name("silero-v6.3") / "silero_vad_16k_op15.onnx"
        options = ort.SessionOptions()
        options.inter_op_num_threads = options.intra_op_num_threads = 1
        self.session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros(64, dtype=np.float32)
        self.rate = np.array(16000, dtype=np.int64)

    def process(self, samples):
        import numpy as np

        audio = np.concatenate((self.context, samples))
        inputs = {"input": audio[None, :], "sr": self.rate, "state": self.state}
        probability, self.state = self.session.run(None, inputs)
        self.context = audio[-len(self.context):]
        return probability.item()


class SpeechProbability:
    """Keep the detector's resampling and gain separate from the audio sent to ASR."""

    def __init__(self, interval_ms=32, *, gain=DEFAULT_VAD_GAIN):
        if interval_ms not in (32, 64):
            raise ValueError("VAD の判定間隔は 32 ms または 64 ms を指定してください")
        try:
            self.detector = SileroV63()
        except ModuleNotFoundError as error:
            raise RuntimeError(f"Silero VAD requires {error.name}") from error
        self.gain = gain

    def __call__(self, pcm):
        import numpy as np

        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        a, b, c = samples.reshape(-1, 3).T
        # Area-average three 24 kHz samples into two 16 kHz samples.
        detector_input = np.column_stack((2 * a + b, b + 2 * c)).ravel() / (3 * 32768)
        score = 0.
        block_samples = self.detector.BLOCK_SAMPLES
        for start in range(0, len(detector_input), block_samples):
            block = detector_input[start:start + block_samples]
            block *= self.gain.multiplier(float(abs(block).max()))
            score = max(score, self.detector.process(block))
        return score


async def vad_frames(frames, frame_bytes=VAD_FRAME_BYTES):
    buffer = bytearray()
    async for pcm in frames:
        buffer.extend(pcm)
        while len(buffer) >= frame_bytes:
            yield bytes(buffer[:frame_bytes])
            del buffer[:frame_bytes]
    if buffer:
        yield bytes(buffer)


async def vad_decisions(frames, probability, interval_ms):
    """Return the VAD score and RMS of the original PCM for each window."""
    import numpy as np

    frame_bytes = RATE * 2 * interval_ms // 1000
    async for pcm in vad_frames(frames, frame_bytes):
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
        rms = np.sqrt(np.mean(samples ** 2))
        score = probability(pcm.ljust(frame_bytes, b"\0"))
        yield pcm, score, rms


def update_end_wait(wait_ms, score, interval_ms, thresholds):
    if score > thresholds.start_score:
        return 0
    if wait_ms or score <= thresholds.end_score:
        return wait_ms + interval_ms
    return 0


async def speech_audio(frames, probability, min_speech_ms=MIN_SPEECH_MS, interval_ms=32,
                       *, thresholds=DEFAULT_VAD_THRESHOLDS, timing=DEFAULT_VAD_TIMING, emit=None, on_vad=None):
    """Yield complete speech segments. on_vad may return a start-score override."""
    limit_frames = timing.max_segment_ms // interval_ms
    confirm_frames = (timing.start_ms + interval_ms - 1) // interval_ms
    pre_roll = deque(maxlen=min(limit_frames, confirm_frames + timing.lookback_ms // interval_ms))
    min_voiced_bytes = RATE * 2 * min_speech_ms // 1000
    segment = bytearray()
    consecutive_ms = end_wait_ms = utterance_frames = voiced_bytes = continuation_gap_ms = 0
    active = False
    continuing = False
    is_continuation = False
    segment_id = 0
    async for pcm, score, rms in vad_decisions(frames, probability, interval_ms):
        override = on_vad(score) if on_vad is not None else None
        if not active:
            pre_roll.append((pcm, score))
            # A partial final window contributes only the model steps it contains.
            windows = (len(pcm) + VAD_FRAME_BYTES - 1) // VAD_FRAME_BYTES
            start_score = thresholds.start_score if override is None else override
            meets_start = score > start_score and rms > thresholds.start_rms
            consecutive_ms = consecutive_ms + windows * VAD_MODEL_INTERVAL_MS if meets_start else 0
            if continuing:
                continuation_gap_ms += interval_ms
                continuing = continuation_gap_ms <= timing.continuation_ms
            if consecutive_ms < timing.start_ms and not (continuing and score > thresholds.end_score):
                continue
            active = True
            segment_thresholds = replace(thresholds, start_score=start_score)
            start_frames = list(pre_roll)
            if not continuing:
                first = len(start_frames)
                for _, earlier_score in reversed(start_frames):
                    if earlier_score < thresholds.lookback_score:
                        break
                    first -= 1
                # A lookback threshold above the trigger score still keeps the trigger window.
                start_frames = start_frames[min(first, len(start_frames) - 1):]
            # A hard cut within accepted speech must preserve even a short final syllable.
            is_continuation = continuing
            continuing = False
            utterance_frames = len(start_frames)
            voiced_bytes = sum(len(chunk) for chunk, score in start_frames
                               if score >= segment_thresholds.start_score)
            pcm = b"".join(chunk for chunk, _ in start_frames)
            segment_id += 1
            if emit is not None:
                emit("transcription_start", id=segment_id, lookback_ms=len(pcm) * 1000 / (RATE * 2),
                     start_vad=float(start_frames[0][1]), trigger_vad=float(score), rms=float(rms),
                     continuation=is_continuation)
            pre_roll.clear()
        else:
            if score >= segment_thresholds.start_score:
                voiced_bytes += len(pcm)
            utterance_frames += 1
            end_wait_ms = update_end_wait(end_wait_ms, score, interval_ms, segment_thresholds)

        segment.extend(pcm)
        ended = end_wait_ms > 0 and end_wait_ms >= timing.end_wait_ms
        if ended or utterance_frames >= limit_frames:
            accepted = is_continuation or voiced_bytes >= min_voiced_bytes
            if accepted:
                yield segment
            elif emit is not None:
                emit("transcription_discarded", id=segment_id, reason="too_short")
            continuing = accepted and not ended
            segment = bytearray()
            active = False
            consecutive_ms = end_wait_ms = utterance_frames = continuation_gap_ms = 0
    if segment:
        if is_continuation or voiced_bytes >= min_voiced_bytes:
            yield segment
        elif emit is not None:
            emit("transcription_discarded", id=segment_id, reason="too_short")


def amplify_segment(pcm, gain):
    if gain.max_gain == 1 or gain.target_peak == 0:
        return pcm

    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    multiplier = gain.multiplier(float(abs(samples).max()) / 32768)
    if multiplier == 1:
        return pcm
    return (samples * multiplier).round().clip(-32768, 32767).astype("<i2").tobytes()


async def send_microphone(ws, frames, *, probability, min_speech_ms=MIN_SPEECH_MS, interval_ms=32,
                          thresholds=DEFAULT_VAD_THRESHOLDS, timing=DEFAULT_VAD_TIMING,
                          asr_gain=DEFAULT_ASR_GAIN, emit=None, submitted=None, on_vad=None):
    segment_id = None

    def segment_event(event, **data):
        nonlocal segment_id
        if event == "transcription_start":
            segment_id = data["id"]
        if emit is not None:
            emit(event, **data)

    async for pcm in speech_audio(
        frames, probability, min_speech_ms, interval_ms, thresholds=thresholds, timing=timing,
        emit=segment_event, on_vad=on_vad,
    ):
        # Haas-ja requires at least 20 ms, even for a short tail at EOF.
        if len(pcm) < MIN_COMMIT_BYTES:
            pcm.extend(bytes(MIN_COMMIT_BYTES - len(pcm)))
        await append_audio(ws, amplify_segment(pcm, asr_gain))
        if submitted is not None:
            submitted.append(segment_id)
        await ws.send('{"type":"input_audio_buffer.commit"}')
    # speech.cpp acknowledges this after processing all preceding audio/commits.
    await ws.send('{"type":"session.update","session":{"type":"transcription"}}')


async def receive_transcripts(ws, emit, submitted=None):
    pending = {}
    input_finished = False
    while not input_finished or pending:
        event = await receive(ws)
        kind = event["type"]
        if kind == "input_audio_buffer.committed":
            pending[event["item_id"]] = submitted.popleft() if submitted is not None else None
        elif kind == "conversation.item.input_audio_transcription.completed":
            segment_id = pending.pop(event["item_id"], None)
            emit("transcription_result", id=segment_id, text=event["transcript"].strip())
        elif kind == "session.updated":
            input_finished = True


async def transcribe_stream(url, input_stream, options, emit, *, on_vad=None):
    vad_gain = AudioGain(options.vad_target_peak, options.vad_max_gain)
    probability = await asyncio.to_thread(SpeechProbability, options.vad_interval_ms, gain=vad_gain)
    thresholds = VadThresholds(options.vad_start_threshold, options.rms_start_threshold,
                               options.vad_lookback_threshold, options.vad_end_threshold)
    timing = VadTiming(options.vad_start_ms, options.vad_lookback_ms, options.vad_end_wait_ms,
                       options.vad_continuation_ms, options.vad_max_segment_ms)
    model_id = MODEL_IDS[options.model]
    audio_input = {
        "format": {"type": "audio/pcm", "rate": RATE},
        "transcription": {"model": model_id, "language": "ja"},
        "turn_detection": None,
        "diarization": None,
    }
    async with connect(f"{url}?{urlencode({'model': model_id})}", proxy=None, open_timeout=10) as ws:
        await expect(ws, "session.created")
        await ws.send(json.dumps({"type": "session.update", "session": {
            "type": "transcription", "audio": {"input": audio_input},
        }}))
        await expect(ws, "session.updated")
        async with input_stream as frames:
            submitted = deque()
            sender = asyncio.create_task(send_microphone(
                ws, frames, probability=probability, min_speech_ms=options.min_speech_ms,
                interval_ms=options.vad_interval_ms, thresholds=thresholds, timing=timing,
                asr_gain=AudioGain(options.asr_target_peak, options.asr_max_gain),
                emit=emit, submitted=submitted, on_vad=on_vad,
            ))
            receiver = asyncio.create_task(receive_transcripts(ws, emit, submitted))
            try:
                done, _ = await asyncio.wait((sender, receiver), return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                await asyncio.wait_for(asyncio.gather(sender, receiver), 60)
            finally:
                sender.cancel()
                receiver.cancel()
                await asyncio.gather(sender, receiver, return_exceptions=True)


