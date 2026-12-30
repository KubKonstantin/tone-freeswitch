# Build only the upstream Rust runtime (not the full multilingual model collection).
FROM rust:1-bookworm AS native
ARG TINYASR_CODE_REV=c2e03f26442ab2e4b9e14c3919a85eede2f86d84
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src/tinyasr
RUN git init && git remote add origin https://github.com/dkaraush/tinyasr.git \
    && git sparse-checkout init --cone && git sparse-checkout set src include \
    && git fetch --depth=1 --filter=blob:none origin "${TINYASR_CODE_REV}" \
    && git checkout --detach FETCH_HEAD \
    && sed -i 's/^crate-type = .*/crate-type = ["cdylib"]/' Cargo.toml \
    && cargo build --release --lib --features c-api

FROM python:3.11-slim-bookworm
ARG TINYASR_MODEL_REV=0b8ad96c026b90e3d47e20fa2b3d7b0c87a68239
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=native /src/tinyasr/target/release/libtinyasr.so /usr/local/lib/libtinyasr.so
COPY --from=native /src/tinyasr/LICENSE /usr/share/doc/tinyasr/LICENSE
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Fetch only official Russian/English/Ukrainian INT4 weights and Silero VAD.
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates gzip \
    && mkdir -p /models /usr/share/doc/tinyasr \
    && curl --fail --location --retry 3 "https://huggingface.co/TelegramMessenger/TinyASR/resolve/${TINYASR_MODEL_REV}/models/en-ru-uk.tzf.gz" -o /models/en-ru-uk.tzf.gz \
    && curl --fail --location --retry 3 "https://huggingface.co/TelegramMessenger/TinyASR/resolve/${TINYASR_MODEL_REV}/models/silero_vad.onnx.gz" -o /models/silero_vad.onnx.gz \
    && curl --fail --location --retry 3 "https://huggingface.co/TelegramMessenger/TinyASR/resolve/${TINYASR_MODEL_REV}/LICENSE" -o /usr/share/doc/tinyasr/MODELS-LICENSE \
    && gzip -d /models/en-ru-uk.tzf.gz /models/silero_vad.onnx.gz \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --no-create-home asr
COPY server.py .
USER 10001
EXPOSE 8082
ENTRYPOINT ["python", "/app/server.py"]
