import asyncio
import base64
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from importlib.util import find_spec

from debug.talk_sample import open_microphone, print_transcription_event
from ipcam_mcp.transcription import (
    DEFAULT_VAD_THRESHOLDS, DEFAULT_VAD_TIMING, VAD_FRAME_BYTES, AudioGain, VadThresholds, VadTiming,
    receive_transcripts, send_microphone, speech_audio, SpeechProbability, vad_decisions,
)


class MicrophoneInputTest(unittest.IsolatedAsyncioTestCase):
    async def test_remote_microphone_choices_pass_the_requested_server_source(self):
        metadata = json.dumps({"type": "format", "sample_rate": 8000, "frame_samples": 320})
        pcm = b"\x01\x00" * 320
        for mic in ("camera", "usb"):
            with self.subTest(mic=mic), patch("debug.talk_sample.connect") as connect:
                socket = connect.return_value.__aenter__.return_value
                socket.recv = AsyncMock(side_effect=[metadata, bytes(4) + pcm])
                save = AsyncMock()
                with redirect_stderr(io.StringIO()):
                    async with open_microphone(SimpleNamespace(mic=mic), save) as (frames, stop):
                        self.assertEqual(await anext(frames), b"\x01\x00" * 960)
                        stop()
                        await frames.aclose()
                self.assertTrue(connect.call_args.args[0].endswith(f"/mic?source={mic}&metadata=1"))
                self.assertEqual(bytes(save.await_args.args[0]), pcm)

    async def test_local_microphone_passes_alsa_device_to_arecord(self):
        stream = asyncio.StreamReader()
        stream.feed_data(b"\x01\x02")
        stream.feed_eof()
        process = SimpleNamespace(stdout=stream, returncode=0, wait=AsyncMock(return_value=0),
                                  communicate=AsyncMock())
        args = SimpleNamespace(mic="local", device="plughw:CARD=USB,DEV=0")
        save = AsyncMock()
        with patch("debug.talk_sample.asyncio.create_subprocess_exec", return_value=process) as start:
            with redirect_stderr(io.StringIO()):
                async with open_microphone(args, save) as (frames, _):
                    self.assertEqual([pcm async for pcm in frames], [b"\x01\x02"])
            self.assertEqual(start.await_args.args[:4], ("arecord", "-q", "-D", args.device))
        save.assert_awaited_once_with(b"\x01\x02")


class LocalVadTest(unittest.IsolatedAsyncioTestCase):
    async def segment(self, scores, tail_bytes=None, min_speech_ms=0,
                      interval_ms=32, levels=None, thresholds=DEFAULT_VAD_THRESHOLDS,
                      timing=DEFAULT_VAD_TIMING, on_vad=None):
        frame_bytes = VAD_FRAME_BYTES * interval_ms // 32
        if levels is None:
            levels = range(2000, 2000 + len(scores))
        frames = [level.to_bytes(2, "little") * (frame_bytes // 2) for level in levels]
        frames[-1] = frames[-1][:tail_bytes]
        raw = b"".join(frames)

        async def chunks():
            # Camera packets and PC reads need not align with a 32 ms detector window.
            for offset in range(0, len(raw), 960):
                yield raw[offset:offset + 960]

        values = iter(scores)
        segments = [pcm async for pcm in speech_audio(
            chunks(), lambda _: next(values), min_speech_ms, interval_ms,
            thresholds=thresholds, timing=timing, emit=print_transcription_event, on_vad=on_vad,
        )]
        return segments, frames

    async def test_disabled_minimum_keeps_short_segments_without_overlap(self):
        scores = [0.] * 30 + [1.] * 3 + [0.] * 20 + [0.] * 2 + [1.] * 2
        segments, frames = await self.segment(scores, tail_bytes=24, min_speech_ms=0)
        self.assertEqual(segments, [b"".join(frames[30:53]), b"".join(frames[55:])])

    async def test_single_spike_does_not_open_utterance(self):
        segments, _ = await self.segment([0., .80, .80, 1., 0.], min_speech_ms=0)
        self.assertEqual(segments, [])

    async def test_tts_start_override_applies_to_the_detected_utterance(self):
        override = iter([None, None, None, .65, .65, None, None])
        segments, frames = await self.segment(
            [.7, .7, 0., .7, .7, .7, .7], min_speech_ms=128,
            on_vad=lambda _: next(override),
        )
        self.assertEqual(segments, [b"".join(frames[3:])])

    async def test_reports_lookback_start_score_and_trigger_only_when_speech_starts(self):
        output = io.StringIO()
        with redirect_stderr(output):
            segments, frames = await self.segment(
                [.95, .09, .10, .40, .85, .8765, .9], min_speech_ms=0,
                levels=[1899, 2000, 1800, 1900, 1901, 1902, 1900],
            )

        self.assertEqual(segments, [b"".join(frames[2:])])
        self.assertEqual(
            output.getvalue(),
            "発話開始 遡り=128 ms 開始VAD=0.10 トリガーVAD=0.88 RMS=1902.00 PCM\n",
        )

    async def test_start_uses_buffer_head_when_all_retained_scores_meet_threshold(self):
        segments, frames = await self.segment(
            [.40] * 25 + [.90, .90], min_speech_ms=0, levels=[1800] * 25 + [2000, 2001],
        )
        self.assertEqual(segments, [b"".join(frames[5:])])

    async def test_custom_thresholds_control_start_lookback_and_end(self):
        thresholds = VadThresholds(start_score=.60, start_rms=1200, lookback_score=.20, end_score=.15)
        scores = [.15, .25] + [.65] * 4 + [.15] + [.40] * 20
        levels = [2000, 2000, 1199, 1200] + [1201] * (len(scores) - 4)
        output = io.StringIO()
        with redirect_stderr(output):
            segments, frames = await self.segment(scores, levels=levels, thresholds=thresholds)

        self.assertEqual(segments, [b"".join(frames[1:26])])
        self.assertEqual(
            output.getvalue(),
            "発話開始 遡り=160 ms 開始VAD=0.25 トリガーVAD=0.65 RMS=1201.00 PCM\n",
        )

    async def test_64ms_keeps_preroll_and_stops_after_640ms(self):
        scores = [0.] * 12 + [.81] * 4 + [0.] * 10 + [.08]
        segments, frames = await self.segment(scores, interval_ms=64)
        self.assertEqual(segments, [b"".join(frames[12:26])])

    async def test_custom_start_lookback_and_end_times_limit_segment_contents(self):
        scores = [.40, .40, .40, .90, .90, .90, .05, .40, .40]
        for end_wait_ms, stop in ((0, 7), (64, 8)):
            with self.subTest(end_wait_ms=end_wait_ms):
                timing = VadTiming(start_ms=96, lookback_ms=32, end_wait_ms=end_wait_ms)
                segments, frames = await self.segment(scores, timing=timing)
                self.assertEqual(segments, [b"".join(frames[2:stop])])

    async def test_custom_segment_limit_and_continuation_grace_control_hard_cut(self):
        for continuation_ms in (0, 32):
            with self.subTest(continuation_ms=continuation_ms):
                timing = VadTiming(max_segment_ms=128, continuation_ms=continuation_ms)
                segments, frames = await self.segment([.90] * 5, timing=timing)
                expected = [b"".join(frames[:4])]
                if continuation_ms:
                    expected.append(frames[4])
                self.assertEqual(segments, expected)

    async def test_vad_gain_uses_each_block_peak_without_changing_pcm_or_rms(self):
        import numpy as np

        levels = [8192, 2048, 1024, 1, 0]
        raw_frames = [np.full(VAD_FRAME_BYTES // 2, level, dtype="<i2").tobytes()
                      for level in levels]

        async def chunks():
            for pcm in raw_frames:
                yield pcm

        settings = (
            (AudioGain(target_peak=.5, max_gain=10), [.5, .5, .3125, 10 / 32768, 0]),
            (AudioGain(target_peak=.5, max_gain=65536), [.5, .5, .5, .5, 0]),
            (AudioGain(max_gain=1), [level / 32768 for level in levels]),
        )
        for gain, expected_peaks in settings:
            with self.subTest(gain=gain), patch("ipcam_mcp.transcription.SileroV63") as silero:
                detector = silero.return_value
                detector.BLOCK_SAMPLES = 512
                detector.process.return_value = .5
                decisions = [item async for item in vad_decisions(chunks(), SpeechProbability(gain=gain), 32)]
                self.assertEqual([pcm for pcm, _, _ in decisions], raw_frames)
                self.assertEqual([rms for _, _, rms in decisions], levels)
                for call, peak in zip(detector.process.call_args_list, expected_peaks, strict=True):
                    np.testing.assert_allclose(call.args[0], peak)

    @unittest.skipUnless(find_spec("onnxruntime"), "requires the sample's ONNX Runtime dependency")
    async def test_v63_receives_32ms_blocks_with_context_at_both_intervals(self):
        import numpy as np

        # 96 ms split mid-window. In 64 ms mode the final 32 ms is padded only for Silero.
        raw = np.repeat([100, -200, 300], VAD_FRAME_BYTES // 2).astype("<i2").tobytes()

        async def chunks():
            for start in range(0, len(raw), 960):
                yield raw[start:start + 960]

        scores_32 = []
        for ms, levels in [(32, [100, -200, 300]), (64, [100, -200, 300, 0])]:
            with self.subTest(ms=ms):
                probability = SpeechProbability(ms)
                detector = probability.detector
                with patch.object(detector, "session", wraps=detector.session) as session:
                    results = [item async for item in vad_decisions(chunks(), probability, ms)]
                self.assertEqual(b"".join(pcm for pcm, _, _ in results), raw)
                self.assertAlmostEqual(results[-1][2], 300)
                previous = 0
                padded_score = None
                for call, level in zip(session.run.call_args_list, levels, strict=True):
                    inputs = call.args[1]
                    tensor = inputs["input"]
                    self.assertEqual(tensor.shape, (1, 576))
                    self.assertEqual(inputs["state"].shape, (2, 1, 128))
                    np.testing.assert_allclose(tensor[0, :64], previous * 64 / 32768)
                    np.testing.assert_allclose(tensor[0, 64:], level * 64 / 32768)
                    previous = level
                    if level == 0:
                        padded_score = detector.session.run(None, inputs)[0].item()
                scores = [score for _, score, _ in results]
                self.assertTrue(all(0 <= score <= 1 for score in scores))
                if ms == 32:
                    scores_32 = scores
                else:
                    np.testing.assert_allclose(
                        scores, [max(scores_32[:2]), max(scores_32[2], padded_score)],
                    )

    async def test_64ms_single_trailing_half_window_cannot_open_an_utterance(self):
        segments, _ = await self.segment([1.], tail_bytes=VAD_FRAME_BYTES, min_speech_ms=0, interval_ms=64)
        self.assertEqual(segments, [])

    async def test_rejected_audio_is_discarded_then_preroll_and_pauses_are_preserved(self):
        scores = [1.] * 6 + [0.] * 20 + [0.] * 30 + [1.] * 4 + [0.] * 3 + [1.] * 4 + [0.] * 20
        segments, frames = await self.segment(scores, min_speech_ms=250)
        self.assertEqual(segments, [b"".join(frames[56:])])

    async def test_minimum_counts_only_actual_voiced_samples_at_eof(self):
        # Seven frames give 224 ms. The final detector window is zero-padded.
        last = 26 * 24 * 2
        segments, _ = await self.segment([1.] * 8, tail_bytes=last - 2, min_speech_ms=250)
        self.assertEqual(segments, [])
        segments, frames = await self.segment([1.] * 8, tail_bytes=last, min_speech_ms=250)
        self.assertEqual(segments, [b"".join(frames)])

    async def test_sends_one_append_with_segment_gain_after_vad_ends_segment(self):
        def frame(level):
            return level.to_bytes(2, "little", signed=True) * (VAD_FRAME_BYTES // 2)

        speech = frame(2000), frame(-4000)
        silence = bytes(VAD_FRAME_BYTES)
        settings = (
            ({}, (11469, -22938)),
            ({"asr_gain": AudioGain(target_peak=.25)}, (4096, -8192)),
            ({"asr_gain": AudioGain(target_peak=.50, max_gain=3)}, (6000, -12000)),
            ({"asr_gain": AudioGain(max_gain=1)}, (2000, -4000)),
        )
        for options, (first, second) in settings:
            with self.subTest(options=options):
                scores = iter([.9, .9] + [0.] * 20)
                ws = AsyncMock()

                async def chunks():
                    for pcm in speech:
                        yield pcm
                    for _ in range(20):
                        ws.send.assert_not_awaited()
                        yield silence
                    self.assertEqual(ws.send.await_count, 2)

                await send_microphone(ws, chunks(), probability=lambda _: next(scores), **options)
                events = [json.loads(call.args[0]) for call in ws.send.await_args_list]
                self.assertEqual([event["type"] for event in events], [
                    "input_audio_buffer.append", "input_audio_buffer.commit", "session.update",
                ])
                self.assertEqual(base64.b64decode(events[0]["audio"]), frame(first) + frame(second) + silence * 20)

    async def test_long_speech_keeps_every_sample_and_flushes_partial_eof(self):
        segments, frames = await self.segment([1.] * 1876, tail_bytes=100)
        self.assertEqual(segments, [b"".join(frames[:1875]), frames[1875]])

    async def test_silence_after_hard_limit_creates_no_extra_commit(self):
        segments, frames = await self.segment([1.] * 1875 + [0.] * 30)
        self.assertEqual(segments, [b"".join(frames[:1875])])

    async def test_end_wait_survives_middle_scores_and_resets_above_trigger(self):
        scores = [1.] * 510 + [.05] + [.4] * 4 + [.81] + [.4] * 20
        scores += [.05] + [.80] * 19 + [1.] * 8
        levels = list(range(2000, 2000 + len(scores)))
        levels[515] = 1500
        segments, frames = await self.segment(scores, levels=levels)
        self.assertEqual(segments, [b"".join(frames[:556]), b"".join(frames[556:])])


class TranscriptOutputTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_final_transcripts_are_printed(self):
        delta = "conversation.item.input_audio_transcription.delta"
        completed = "conversation.item.input_audio_transcription.completed"
        committed = "input_audio_buffer.committed"
        events = [
            {"type": delta, "item_id": "one", "delta": "はじ"},
            {"type": delta, "item_id": "one", "delta": "め"},
            {"type": committed, "item_id": "one"},
            {"type": delta, "item_id": "two", "delta": "次"},
            {"type": delta, "item_id": "one", "delta": "古い差分"},
            {"type": completed, "item_id": "one", "transcript": "始め。"},
            {"type": delta, "item_id": "two", "delta": "の文"},
            {"type": committed, "item_id": "two"},
            {"type": "session.updated"},
            {"type": completed, "item_id": "two", "transcript": "次の文。"},
        ]
        ws = AsyncMock()
        ws.recv.side_effect = [json.dumps(event) for event in events]
        final = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(final), redirect_stderr(stderr):
            await receive_transcripts(ws, print_transcription_event)
        self.assertEqual(final.getvalue(), "始め。\n次の文。\n")
        self.assertEqual(stderr.getvalue(), "")
