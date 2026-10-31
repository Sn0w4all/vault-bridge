"""Build-time download of GigaAM v2 CTC (int8, sherpa-onnx export), pinned by SHA-256."""
import hashlib
import sys
import urllib.request
from pathlib import Path

BASE = "https://huggingface.co/csukuangfj/sherpa-onnx-nemo-ctc-giga-am-russian-2024-10-24/resolve/main"
FILES = {
    "model.int8.onnx": "a5fa9d5e00845f1c57ca9033edfa50af7c7792559393c2ac9d03a7eaa6c97611",
    "tokens.txt": "17cc514451bcceac9c280068c71502f8448f99e9fb1456b8d0761651fd0392f2",
}
DEST = Path(sys.argv[1] if len(sys.argv) > 1 else "/models")

DEST.mkdir(parents=True, exist_ok=True)
for name, want in FILES.items():
    path = DEST / name
    urllib.request.urlretrieve(f"{BASE}/{name}", path)
    digest = hashlib.sha256()
    with path.open("rb") as fh:  # streamed: the build host has little spare RAM
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    got = digest.hexdigest()
    if got != want:
        path.unlink()
        raise SystemExit(f"{name}: sha256 mismatch (got {got})")
    print(f"{name}: ok", flush=True)
