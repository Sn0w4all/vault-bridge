FROM rust:1.93.0-bookworm AS native
ARG TINYASR_REV=c2e03f26442ab2e4b9e14c3919a85eede2f86d84
WORKDIR /src
RUN git init && git remote add origin https://github.com/dkaraush/tinyasr.git \
    && git sparse-checkout set --no-cone /Cargo.toml /LICENSE /src/ \
    && git -c protocol.version=2 fetch --depth=1 --filter=blob:none origin "$TINYASR_REV" \
    && git checkout --detach FETCH_HEAD
COPY tinyasr.rs src/main.rs
RUN cargo build --release --offline -j 1 && install -D target/release/tinyasr /assets/tinyasr \
    && install -D LICENSE /assets/LICENSE-tinyasr

FROM python:3.12-slim AS model-assets
COPY --from=native /assets/ /assets/
COPY fetch_model.py /fetch_model.py
RUN python /fetch_model.py /assets

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN pip install --no-cache-dir av==19.0.2 aiohttp
WORKDIR /app
COPY --from=model-assets /assets/ /opt/tinyasr/
COPY --chmod=644 transcribe.py server.py ./
USER nobody
CMD ["python", "server.py"]
