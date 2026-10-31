"""One-shot transcription: `transcribe.py <audio-or-video file> <max-seconds>`.

Runs as a child process of server.py so the ~600 MB the model needs is returned to the
OS as soon as the text is printed. Exit codes: 0 ok (JSON on stdout), 3 too long,
4 no audio track.
"""
import json
import os
import sys
import time

import av
import numpy as np
import sherpa_onnx

MODELS = os.environ.get("MODELS_DIR", "/models")
RATE = 16000


def decode(path: str) -> np.ndarray | None:
    chunks = []
    with av.open(path) as container:
        if not container.streams.audio:
            return None
        resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def main() -> int:
    path, max_sec = sys.argv[1], float(sys.argv[2])
    audio = decode(path)
    if audio is None:
        return 4
    duration = len(audio) / RATE
    if duration > max_sec:
        return 3
    started = time.perf_counter()
    rec = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
        model=f"{MODELS}/model.int8.onnx", tokens=f"{MODELS}/tokens.txt", num_threads=1
    )
    stream = rec.create_stream()
    stream.accept_waveform(RATE, audio)
    rec.decode_stream(stream)
    print(json.dumps({
        "text": stream.result.text.strip(),
        "duration_s": round(duration, 1),
        "took_s": round(time.perf_counter() - started, 1),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
