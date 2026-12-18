"""GigaAM-v4 streaming adapter for the gateway's PCM16/8 kHz protocol."""
import asyncio
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("gigaam")
MODEL_ID = "ai-sage/GigaAM-v4"
REVISION = os.getenv("GIGAAM_REVISION", "rnnt")
CONTEXT = int(os.getenv("GIGAAM_CONTEXT_MS", "320"))
THREADS = int(os.getenv("GIGAAM_THREADS", "2"))
PORT = 8081

# Inference is serialized in a worker so the event loop can handle sockets.
# Each connection creates its own streaming decoder state and resampler.
class Engine:
    def __init__(self):
        import torch
        from transformers import AutoModel

        torch.set_num_threads(THREADS)
        torch.set_num_interop_threads(1)
        self.torch = torch
        # Official Hugging Face model API. This loads its custom Python code.
        self.model = AutoModel.from_pretrained(
            MODEL_ID, revision=REVISION, trust_remote_code=True,
            device="cpu", fp16_encoder=False,
        ).eval()

    def create(self):
        return Stream(self.model, self.torch)


class Stream:
    def __init__(self, model, torch):
        import numpy as np
        import soxr

        self.np = np
        self.torch = torch
        self.resampler = soxr.ResampleStream(8000, 16000, 1, dtype="float32", quality="HQ")
        with torch.inference_mode():
            self.stream = model.create_stream(future_context_ms=CONTEXT)

    def push(self, pcm, final=False):
        if len(pcm) % 2:
            raise ValueError("Expected aligned PCM16 LE")
        samples = self.np.frombuffer(pcm, dtype="<i2").astype(self.np.float32) / 32768.0
        audio = self.resampler.resample_chunk(samples, last=final)
        results = []
        with self.torch.inference_mode():
            if audio.size:
                results.append(self.stream.transcribe_partial(self.torch.from_numpy(audio)))
            if final:
                results.append(self.stream.flush())
        return [
            {"text": result["e2e"].text, "raw": result["raw"].text}
            for result in results if result["e2e"].text or result["raw"].text
        ]


async def handle(ws, engine, pool):
    if ws.request.path != "/api/ws":
        await ws.close(1008, "Invalid path")
        return
    loop = asyncio.get_running_loop()
    try:
        stream = await loop.run_in_executor(pool, engine.create)
        await ws.send(json.dumps({"event": "ready"}))
        audio_bytes = 0
        # Coalesce up to one model context per invocation, preserving the
        # resampler and decoder state across the entire call.
        pending = bytearray()
        quantum = 16 * CONTEXT  # 16 bytes/ms at PCM16 8 kHz

        async def process(data, final=False):
            nonlocal audio_bytes
            audio_bytes += len(data)
            results = await loop.run_in_executor(pool, stream.push, data, final)
            for result in results:
                await ws.send(json.dumps({
                    "event": "transcript", "kind": "delta",
                    "phrase": {"text": result["text"], "raw": result["raw"],
                               "start_time": None, "end_time": None},
                    "audio_received_s": audio_bytes / 16000,
                }, ensure_ascii=False))

        async for message in ws:
            if not isinstance(message, bytes) or len(message) % 2:
                await ws.close(1003, "Expected binary PCM16 LE")
                return
            if not message:
                await process(bytes(pending), True)
                await ws.send(json.dumps({"event": "done"}))
                await ws.close()
                return
            pending.extend(message)
            while len(pending) >= quantum:
                chunk = bytes(pending[:quantum])
                del pending[:quantum]
                await process(chunk)
            await ws.send(json.dumps({"event": "ready"}))
    except ConnectionClosed:
        pass
    except Exception:
        log.exception("Stream failed")
        await ws.close(1011, "ASR failed")


def health(connection, request):
    if request.path == "/health":
        return connection.respond(HTTPStatus.OK, "ok\n")


async def main():
    if CONTEXT not in (160, 320, 640) or THREADS < 1:
        raise ValueError("GIGAAM_CONTEXT_MS must be 160/320/640 and GIGAAM_THREADS >= 1")
    log.info("Loading %s revision=%s context=%d CPU threads=%d", MODEL_ID, REVISION, CONTEXT, THREADS)
    engine = Engine()
    with ThreadPoolExecutor(max_workers=1) as pool:
        async def handler(ws):
            await handle(ws, engine, pool)

        async with serve(handler, "0.0.0.0", PORT, process_request=health,
                         compression=None, max_size=65536, max_queue=8):
            log.info("GigaAM ready on :%d", PORT)
            await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
