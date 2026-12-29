"""Fetch pinned TinyASR INT4 weights and the matching Silero VAD."""
import gzip
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
from urllib.request import urlopen

ASR = "https://huggingface.co/TelegramMessenger/TinyASR/resolve/444b8ff30da9237f4b0e9532bf483d158dde40cb/models"
VAD = "https://raw.githubusercontent.com/dkaraush/tinyasr/c2e03f26442ab2e4b9e14c3919a85eede2f86d84/models"
FILES = (
    (ASR, "en-ru-uk.tzf", "5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53"),
    (VAD, "silero_vad.onnx", "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13"),
)

if __name__ == "__main__":
    destination = Path(sys.argv[1])
    destination.mkdir(parents=True, exist_ok=True)
    for base, name, expected in FILES:
        with tempfile.TemporaryFile() as compressed:
            with urlopen(f"{base}/{name}.gz", timeout=60) as source:
                shutil.copyfileobj(source, compressed)
            compressed.seek(0)
            if hashlib.file_digest(compressed, "sha256").hexdigest() != expected:
                raise SystemExit(f"{name}: SHA-256 mismatch")
            compressed.seek(0)
            with gzip.GzipFile(fileobj=compressed) as source, (destination / name).open("wb") as output:
                shutil.copyfileobj(source, output)
