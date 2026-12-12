#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["websockets>=15", "numpy", "onnxruntime>=1.16,<2"]
# ///
"""PCまたはカメラのマイクから、Silero VADで区切った音声をHaas-jaまたはParakeetで文字起こしする。Ctrl+Cで録音を終了する。"""

import argparse
import asyncio
from contextlib import asynccontextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import sys

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


# Direct script execution starts with tests/debug on the import path.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ipcam_mcp.transcription import (
    DEFAULT_ASR_GAIN, DEFAULT_ASR_URL, DEFAULT_VAD_GAIN, DEFAULT_VAD_THRESHOLDS, DEFAULT_VAD_TIMING,
    MIN_SPEECH_MS, MODEL_IDS, RATE, PcmResampler, TranscriptionOptions, transcribe_stream,
)


MIC_SERVER_HOST = "192.168.0.105:9928"
SERVER_MIC_LABELS = {
    "camera": "IPカメラ内蔵マイク",
    "usb": "Pi 4のUSBマイク",
}
BLOCK_BYTES = RATE * 2 // 10  # 100 ms
PCM_PATH = Path("tmp/mic_audio.pcm")
WRITE_BATCH_BYTES = 32 * 1024


@asynccontextmanager
async def pcm_recording():
    """Keep one disk write in flight while the next batch accumulates in memory."""
    PCM_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(PCM_PATH, os.O_CREAT | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb", buffering=8192) as output:
        try:
            fcntl.flock(output, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"{PCM_PATH} は別の録音で使用中です") from error

        first_write = True

        def write_batch(data):
            nonlocal first_write
            if first_write:
                output.truncate(0)
                first_write = False
            output.write(data)
            output.flush()

        buffer = bytearray()
        writing = None

        async def save(pcm):
            nonlocal buffer, writing
            buffer.extend(pcm)
            if len(buffer) >= WRITE_BATCH_BYTES:
                if writing is not None:
                    await asyncio.shield(writing)
                writing = asyncio.create_task(asyncio.to_thread(write_batch, buffer))
                buffer = bytearray()

        try:
            yield save
        finally:
            if writing is not None:
                await writing
            if buffer:
                await asyncio.to_thread(write_batch, buffer)


async def pc_frames(stream, save):
    while True:
        try:
            pcm = await stream.readexactly(BLOCK_BYTES)
        except asyncio.IncompleteReadError as end:
            if end.partial:
                await save(end.partial)
                yield end.partial
            return
        await save(pcm)
        yield pcm


async def server_mic_packets(socket, stopped, message, samples, save):
    while not stopped.is_set():
        if message is None:
            try:
                message = await asyncio.wait_for(socket.recv(), 5)
            except TimeoutError:
                if stopped.is_set():
                    break
                raise RuntimeError("Pi 4からマイク音声を5秒間受信できませんでした") from None
        if not isinstance(message, bytes) or len(message) != 4 + 2 * samples:
            raise ValueError("Pi 4から不正な音声フレームを受信しました")
        await save(memoryview(message)[4:])
        yield int.from_bytes(message[:4], "big"), memoryview(message)[4:]
        message = None


async def server_mic_frames(socket, stopped, save):
    message = await asyncio.wait_for(socket.recv(), 5)
    rate, samples = 8000, 320  # Older servers send 8 kHz audio immediately.
    if isinstance(message, str):
        fmt = json.loads(message)
        if not isinstance(fmt, dict) or fmt.get("type") != "format":
            raise ValueError("Pi 4からマイクの音声形式を取得できませんでした")
        rate, samples = fmt.get("sample_rate"), fmt.get("frame_samples", 320)
        if (type(rate) is not int or rate not in (8000, 16000) or type(samples) is not int
                or samples not in (320, rate * 40 // 1000)):
            raise ValueError(f"未対応のマイク音声形式です (sample_rate={rate}, frame_samples={samples})")
        message = None

    resampler = PcmResampler(rate, samples)
    print(f"PCM保存先 {PCM_PATH} ({rate} Hz, S16_LE, mono)", file=sys.stderr, flush=True)
    async for sequence, pcm in server_mic_packets(socket, stopped, message, samples, save):
        yield resampler.convert(sequence, pcm)


@asynccontextmanager
async def open_microphone(args, save):
    stopped = asyncio.Event()
    if args.mic in SERVER_MIC_LABELS:
        uri = f"ws://{MIC_SERVER_HOST}/mic?source={args.mic}&metadata=1"
        async with connect(uri, origin=f"http://{MIC_SERVER_HOST}", compression=None, proxy=None,
                           max_size=1284, open_timeout=5) as socket:
            yield server_mic_frames(socket, stopped, save), stopped.set
        return

    mic = await asyncio.create_subprocess_exec(
        "arecord", "-q", "-D", args.device, "-t", "raw", "-f", "S16_LE",
        "-c", "1", "-r", str(RATE), stdout=asyncio.subprocess.PIPE, start_new_session=True,
    )

    def stop_recording():
        stopped.set()
        if mic.returncode is None:
            mic.terminate()

    try:
        print(f"PCM保存先 {PCM_PATH} ({RATE} Hz, S16_LE, mono)", file=sys.stderr, flush=True)
        yield pc_frames(mic.stdout, save), stop_recording
        if await mic.wait() and not stopped.is_set():
            raise RuntimeError(f"arecord が終了しました (終了コード {mic.returncode})")
    finally:
        if mic.returncode is None:
            mic.kill()
        await mic.communicate()


@asynccontextmanager
async def open_input(args):
    if args.replay_pcm is None:
        async with pcm_recording() as save, open_microphone(args, save) as source:
            yield source
        return

    stopped = asyncio.Event()

    async def replay():
        loop = asyncio.get_running_loop()
        start = loop.time()
        sent = 0
        with args.replay_pcm.open("rb") as source:
            while not stopped.is_set() and (pcm := source.read(BLOCK_BYTES)):
                if len(pcm) % 2:
                    raise ValueError("PCM の末尾が16ビットのサンプル境界にありません")
                sent += len(pcm)
                await asyncio.sleep(max(0, start + sent / (RATE * 2) - loop.time()))
                yield pcm

    yield replay(), stopped.set


def print_transcription_event(event, **data):
    if event == "transcription_start" and not data["continuation"]:
        print(f"発話開始 遡り={data['lookback_ms']:.0f} ms 開始VAD={data['start_vad']:.2f} "
              f"トリガーVAD={data['trigger_vad']:.2f} RMS={data['rms']:.2f} PCM",
              file=sys.stderr, flush=True)
    elif event == "transcription_result" and data["text"]:
        print(data["text"], flush=True)


@asynccontextmanager
async def transcription_input(args):
    async with open_input(args) as (frames, stop_recording):
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGINT, stop_recording)
        try:
            label = SERVER_MIC_LABELS.get(args.mic)
            source = f"{label} {MIC_SERVER_HOST}" if label else f"PC {args.device}"
            print(f"音声認識中 ({args.replay_pcm or source}, {MODEL_IDS[args.model]})。終了は Ctrl+C",
                  file=sys.stderr, flush=True)
            yield frames
        finally:
            loop.remove_signal_handler(signal.SIGINT)


async def transcribe(args, options):
    await transcribe_stream(DEFAULT_ASR_URL, transcription_input(args), options, print_transcription_event)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, epilog=(
        f"入力PCMは録音ごとに {PCM_PATH} に上書き保存する (S16_LE、モノラル)。"
    ))
    parser.add_argument("--model", choices=MODEL_IDS, default="haas-ja", help="音声認識モデル (既定は haas-ja)")
    parser.add_argument("--min-speech-ms", type=int, metavar="MS", default=MIN_SPEECH_MS,
                        help=f"ローカルVADで区間の送信に必要な累計発話時間 (既定 {MIN_SPEECH_MS} ms)")
    parser.add_argument("--vad-interval-ms", type=int, choices=(32, 64), default=32,
                        help="ローカルVADの判定間隔。32 ms (既定)、64 msは32 msごとのスコア2回分の最大値を使う")
    timing_defaults = DEFAULT_VAD_TIMING
    parser.add_argument("--vad-start-ms", type=int, metavar="MS", default=timing_defaults.start_ms,
                        help=f"発話開始に必要なVAD・RMS条件の連続時間 (既定 {timing_defaults.start_ms} ms)")
    parser.add_argument("--vad-lookback-ms", type=int, metavar="MS", default=timing_defaults.lookback_ms,
                        help=f"開始条件を満たし始める前の音声を保持する上限 (既定 {timing_defaults.lookback_ms} ms)")
    parser.add_argument("--vad-end-wait-ms", type=int, metavar="MS", default=timing_defaults.end_wait_ms,
                        help=f"終了待ちを開始してから区間を確定するまでの時間 (既定 {timing_defaults.end_wait_ms} ms)")
    parser.add_argument("--vad-continuation-ms", type=int, metavar="MS", default=timing_defaults.continuation_ms,
                        help=f"上限で分割した発話を続きとして扱える猶予 (既定 {timing_defaults.continuation_ms} ms)")
    parser.add_argument("--vad-max-segment-ms", type=int, metavar="MS", default=timing_defaults.max_segment_ms,
                        help=f"発話区間の最大時間 (既定 {timing_defaults.max_segment_ms} ms)")
    defaults = DEFAULT_VAD_THRESHOLDS
    parser.add_argument("--vad-start-threshold", type=float, metavar="SCORE", default=defaults.start_score,
                        help=f"発話開始と終了待ちの取り消しに使うVADしきい値 (0〜1、既定 {defaults.start_score:.2f})")
    parser.add_argument("--rms-start-threshold", type=float, metavar="PCM", default=defaults.start_rms,
                        help=f"発話開始に必要な16 bit PCMのRMS (0〜32768、既定 {defaults.start_rms})")
    parser.add_argument("--vad-lookback-threshold", type=float, metavar="SCORE", default=defaults.lookback_score,
                        help=f"発話の先頭位置を遡るときのVADしきい値 (0〜1、既定 {defaults.lookback_score:.2f})")
    parser.add_argument("--vad-end-threshold", type=float, metavar="SCORE", default=defaults.end_score,
                        help=f"終了待ちを始めるVADしきい値 (0〜1、既定 {defaults.end_score:.2f})")
    gain_defaults = DEFAULT_VAD_GAIN
    parser.add_argument("--vad-target-peak", type=float, metavar="PEAK", default=gain_defaults.target_peak,
                        help=f"VAD入力の32 ms窓ごとに目指すピーク (0〜1、既定 {gain_defaults.target_peak:.2f})")
    parser.add_argument("--vad-max-gain", type=float, metavar="FACTOR", default=gain_defaults.max_gain,
                        help=f"VAD入力の最大増幅倍率 (1で増幅オフ、既定 {gain_defaults.max_gain:g} 倍)")
    asr_defaults = DEFAULT_ASR_GAIN
    parser.add_argument("--asr-target-peak", type=float, metavar="PEAK", default=asr_defaults.target_peak,
                        help=f"文字起こしに送る発話区間全体の目標ピーク (0〜1、既定 {asr_defaults.target_peak:.2f})")
    parser.add_argument("--asr-max-gain", type=float, metavar="FACTOR", default=asr_defaults.max_gain,
                        help=f"文字起こしに送る音声の最大増幅倍率 (1で増幅オフ、既定 {asr_defaults.max_gain:g} 倍)")
    parser.add_argument("--mic", choices=(*SERVER_MIC_LABELS, "local"), default="local",
                        help="音声入力。camera はIPカメラ内蔵、usb はPi 4のUSBマイク、local はこのPC (既定)")
    parser.add_argument("--device", default="default",
                        help="--mic local で使う arecord のALSA入力デバイス (既定は default、一覧は arecord -L)")
    parser.add_argument("--replay-pcm", type=Path, metavar="FILE",
                        help="マイクの代わりに24 kHz・S16_LE・モノラルのPCMを実時間で再生して認識する")
    try:
        args = parser.parse_args()
        try:
            options = TranscriptionOptions.parse(vars(args))
        except ValueError as error:
            parser.error(str(error))
        asyncio.run(transcribe(args, options))
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, WebSocketException, RuntimeError) as error:
        print(f"音声認識に失敗しました: {error or type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
