"""Decode one attachment, then replace the decoder process with TinyASR."""
import os
from pathlib import Path
import sys
import tempfile

import av

MODELS = Path("/opt/tinyasr")
RATE = 16000


def main() -> int:
    path, max_sec = sys.argv[1], float(sys.argv[2])
    with av.open(path) as source, tempfile.TemporaryFile() as pcm:
        if not source.streams.audio:
            return 4
        resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        count = 0
        for frame in source.decode(audio=0):
            for output in resampler.resample(frame):
                count += output.samples
                if count > max_sec * RATE:
                    return 3
                pcm.write(bytes(output.planes[0])[:output.samples * 2])
        for output in resampler.resample(None):
            count += output.samples
            if count > max_sec * RATE:
                return 3
            pcm.write(bytes(output.planes[0])[:output.samples * 2])

        pcm.seek(0)
        os.set_inheritable(pcm.fileno(), True)
        binary = MODELS / "tinyasr"
        os.execv(binary, [str(binary), str(MODELS / "en-ru-uk.tzf"),
                          str(MODELS / "silero_vad.onnx"), f"/proc/self/fd/{pcm.fileno()}"])


if __name__ == "__main__":
    sys.exit(main())
