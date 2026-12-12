"""Replay 24 kHz mono PCM through talk_sample and compare with adjacent UTF-8 .txt files."""

import argparse
from pathlib import Path
import subprocess
import sys
import unicodedata

from talk_sample import MODEL_IDS


MODES = {
    "local": [],
}


def normalize(text):
    return "".join(char for char in unicodedata.normalize("NFKC", text)
                   if not char.isspace() and not unicodedata.category(char).startswith("P"))


def edit_distance(reference, recognized):
    previous = list(range(len(recognized) + 1))
    for i, correct in enumerate(reference, 1):
        row = [i]
        for j, actual in enumerate(recognized, 1):
            row.append(min(previous[j] + 1, row[-1] + 1, previous[j - 1] + (correct != actual)))
        previous = row
    return previous[-1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=MODEL_IDS, default="haas-ja")
    parser.add_argument("--modes", choices=MODES, nargs="+", default=["local"])
    parser.add_argument("files", type=Path, nargs="*")
    args = parser.parse_args()
    script = Path(__file__).resolve().with_name("talk_sample.py")
    files = args.files or sorted((script.parents[1] / "test-data").glob("mic_audio-*.pcm"))
    if not files:
        parser.error("no PCM fixtures found")
    for mode in args.modes:
        errors = characters = 0
        for path in files:
            reference = normalize(path.with_suffix(".txt").read_text(encoding="utf-8"))
            capture = subprocess.run([sys.executable, str(script), "--model", args.model,
                                      *MODES[mode], "--replay-pcm", str(path)],
                                     check=True, stdout=subprocess.PIPE, encoding="utf-8")
            distance = edit_distance(reference, normalize(capture.stdout))
            errors += distance
            characters += len(reference)
            print(f"{mode} {path.name}  {distance}/{len(reference)}\n{capture.stdout}", flush=True)
        rate = f"{errors / characters:.1%}" if characters else "n/a"
        print(f"{mode} total  {errors}/{characters}  CER {rate}", flush=True)


if __name__ == "__main__":
    main()
