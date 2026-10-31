FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN pip install --no-cache-dir sherpa-onnx numpy av aiohttp

WORKDIR /app
COPY fetch_model.py transcribe.py server.py ./
# Model is pinned by SHA-256 inside fetch_model.py; the build fails on any mismatch.
RUN python fetch_model.py /models

USER nobody
CMD ["python", "server.py"]
