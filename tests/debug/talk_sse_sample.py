#!/usr/bin/env python3
"""Listen for transcription and optional TTS playback events on one ipcam-mcp SSE session."""

import argparse
from contextlib import closing
from dataclasses import fields
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
from pathlib import Path
import sys
from urllib.parse import urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ipcam_mcp.transcription import TranscriptionOptions
from tools.play_wav import events, require_status


def listen(server, query, tts, once):
    url = urlsplit(server)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
            or url.path not in {"", "/"} or url.query or url.fragment):
        raise ValueError("--server must be a base URL such as http://127.0.0.1:9928")
    connect = HTTPSConnection if url.scheme == "https" else HTTPConnection
    with closing(connect(url.hostname, url.port, timeout=20)) as session:
        session.request("GET", f"/audio?{urlencode(query)}", headers={"Accept": "text/event-stream"})
        with session.getresponse() as response:
            require_status(response, 200, "Opening the audio session")
            if response.headers.get_content_type() != "text/event-stream":
                raise ValueError("Expected an SSE stream from /audio")
            stream = events(response)
            event, data = next(stream)
            token = data.get("session")
            if event != "session" or not isinstance(token, str) or not token:
                raise ValueError("Audio server did not return a session token")
            print("session: connected", flush=True)
            playback_id = None
            if tts is not None:
                with closing(connect(url.hostname, url.port, timeout=20)) as upload:
                    upload.request("POST", "/tts", body=tts.encode("utf-8"), headers={
                        "Content-Type": "text/plain; charset=utf-8", "X-Audio-Session": token,
                    })
                    with upload.getresponse() as accepted:
                        require_status(accepted, 202, "Requesting TTS")
                        playback_id = json.load(accepted)["id"]

            started = set()
            recognized = False
            playback_done = playback_id is None
            for event, data in stream:
                print(f"{event}: {json.dumps(data, ensure_ascii=False)}", flush=True)
                if event == "transcription_start":
                    started.add(data["id"])
                elif event == "transcription_result":
                    recognized |= data["id"] in started and bool(data["text"])
                    started.discard(data["id"])
                elif event == "transcription_discarded":
                    started.discard(data["id"])
                elif event == "transcription_error":
                    raise ValueError(data["message"])
                elif event == "end" and data.get("id") == playback_id:
                    if data.get("reason") not in ("completed", "cancelled"):
                        raise ValueError(f"TTS ended with reason {data.get('reason')!r}")
                    playback_done = True
                if once and recognized and playback_done:
                    return


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--server", default="http://127.0.0.1:9928", help="ipcam-mcp base URL")
    parser.add_argument("--mic", choices=("camera", "usb"), help="microphone (default: server setting)")
    parser.add_argument("--tts", metavar="TEXT", help="send one TTS job using the same SSE session")
    parser.add_argument("--once", action="store_true", help="exit after a matched start and result, and optional TTS end")
    options = fields(TranscriptionOptions)
    for field in options:
        flag = "--" + field.name.replace("_", "-")
        parser.add_argument(flag, type=type(field.default),
                            help=f"{field.name.replace('_', ' ')} (server default: {field.default})")
    args = parser.parse_args()
    query = {field.name: getattr(args, field.name) for field in options if getattr(args, field.name) is not None}
    try:
        TranscriptionOptions.parse(query)
    except ValueError as error:
        parser.error(str(error))
    query["transcribe"] = 1
    if args.mic is not None:
        query["source"] = args.mic
    try:
        listen(args.server, query, args.tts, args.once)
    except KeyboardInterrupt:
        return 130
    except (HTTPException, OSError, ValueError) as error:
        print(f"Audio SSE test failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
