"""Telegram TinyASR v10 C API adapter: PCM16 8 kHz in, committed words out."""
import asyncio
import ctypes as C
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("tinyasr")
LANG = os.getenv("TINYASR_LANG", "ru")
THREADS = int(os.getenv("TINYASR_THREADS", "2"))
BEAM = int(os.getenv("TINYASR_BEAM", "4"))
LOW_CPU = int(os.getenv("TINYASR_LOW_CPU", "0"))
PORT = 8082


def bind_native(lib):
    """Match the pinned upstream include/tinyasr.h, ABI version 10."""
    ptr = C.c_void_p
    size = C.c_size_t
    char = C.c_char_p
    uint = C.c_uint32
    signatures = {
        "tinyasr_version": (uint, []),
        "tinyasr_load_file": (ptr, [char, char, ptr, size]),
        "tinyasr_free": (None, [ptr]),
        "tinyasr_chunk_ms": (uint, [ptr]),
        "tinyasr_set_threads": (None, [ptr, uint]),
        "tinyasr_session_new": (ptr, [ptr, char, ptr, uint, C.c_int, ptr, size]),
        "tinyasr_session_push": (char, [ptr, C.POINTER(C.c_float), size]),
        "tinyasr_session_finish": (char, [ptr]),
        "tinyasr_session_free": (None, [ptr]),
    }
    for name, (restype, argtypes) in signatures.items():
        fn = getattr(lib, name)
        fn.restype = restype
        fn.argtypes = argtypes
    if lib.tinyasr_version() != 10:
        raise RuntimeError("Unexpected TinyASR C API version (expected 10)")
    return lib


def decode_events(result):
    if result is None:
        raise RuntimeError("TinyASR returned a null event buffer")
    events = json.loads(result)
    if not isinstance(events, list):
        raise ValueError("Expected TinyASR event array")
    return events


def render_words(words):
    text = ""
    for word in words:
        if text and not word.get("join", False):
            text += " "
        text += word["text"]
    return text


def messages(events, audio_s):
    """Final commits are append-only; partial hypotheses are replacements."""
    for e in events:
        event = e.get("type")
        if event == "commit":
            words = e.get("words", [])
            if words:
                yield {"event": "transcript", "kind": "phrase",
                       "phrase": {"text": render_words(words),
                                  "start_time": words[0].get("start"),
                                  "end_time": words[-1].get("end"),
                                  "words": words},
                       "audio_received_s": audio_s}
        elif event == "partial":
            words = e.get("open", []) + e.get("tail", [])
            yield {"event": "partial", "text": render_words(words),
                   "audio_received_s": audio_s}
        elif event == "replace":
            # Never load tinypar; replacement would invalidate the append-only log.
            raise RuntimeError("Unexpected TinyASR replace event")


class Engine:
    def __init__(self):
        self.lib = bind_native(C.CDLL("/usr/local/lib/libtinyasr.so"))
        err = C.create_string_buffer(1024)
        self.model = self.lib.tinyasr_load_file(
            b"/models/en-ru-uk.tzf", b"/models/silero_vad.onnx", err, len(err))
        if not self.model:
            raise RuntimeError(err.value.decode("utf-8", "replace"))
        self.lib.tinyasr_set_threads(self.model, THREADS)
        self.chunk_ms = self.lib.tinyasr_chunk_ms(self.model)
        log.info("TinyASR native chunk=%d ms, lang=%s, threads=%d, beam=%d",
                 self.chunk_ms, LANG, THREADS, BEAM)

    def create(self):
        return Stream(self)

    def close(self):
        self.lib.tinyasr_free(self.model)
        self.model = None


class Stream:
    def __init__(self, engine):
        import numpy as np
        import soxr

        self.engine = engine
        self.np = np
        self.resampler = soxr.ResampleStream(8000, 16000, 1, dtype="float32", quality="HQ")
        err = C.create_string_buffer(1024)
        self.session = engine.lib.tinyasr_session_new(
            engine.model, LANG.encode("ascii"), None, BEAM, LOW_CPU, err, len(err))
        if not self.session:
            raise RuntimeError(err.value.decode("utf-8", "replace"))

    def push(self, pcm, final=False):
        if len(pcm) % 2:
            raise ValueError("Expected aligned PCM16 LE")
        samples = self.np.frombuffer(pcm, dtype="<i2").astype(self.np.float32) / 32768.0
        resampled = self.resampler.resample_chunk(samples, last=final)
        audio = self.np.ascontiguousarray(resampled, dtype=self.np.float32)
        events = []
        if audio.size:
            events.extend(decode_events(self.engine.lib.tinyasr_session_push(
                self.session, audio.ctypes.data_as(C.POINTER(C.c_float)), audio.size)))
        if final:
            events.extend(decode_events(self.engine.lib.tinyasr_session_finish(self.session)))
        return events

    def close(self):
        if self.session:
            self.engine.lib.tinyasr_session_free(self.session)
            self.session = None


async def handle(ws, engine, pool):
    if ws.request.path != "/api/ws":
        await ws.close(1008, "Invalid path")
        return
    loop = asyncio.get_running_loop()
    stream = None
    bytes_received = 0
    last_partial = None
    try:
        stream = await loop.run_in_executor(pool, engine.create)
        await ws.send(json.dumps({"event": "ready"}))
        async for message in ws:
            if not isinstance(message, bytes) or len(message) % 2:
                await ws.close(1003, "Expected binary PCM16 LE")
                return
            final = not message
            bytes_received += len(message)
            events = await loop.run_in_executor(pool, stream.push, message, final)
            for msg in messages(events, bytes_received / 16000):
                if msg["event"] == "partial":
                    if final or msg["text"] == last_partial:
                        continue
                    last_partial = msg["text"]
                elif msg["event"] == "transcript":
                    last_partial = None
                await ws.send(json.dumps(msg, ensure_ascii=False))
            if final:
                await ws.send(json.dumps({"event": "done"}))
                await ws.close()
                return
            await ws.send(json.dumps({"event": "ready"}))
    except ConnectionClosed:
        pass
    except Exception:
        log.exception("Stream failed")
        await ws.close(1011, "ASR failed")
    finally:
        if stream is not None:
            await loop.run_in_executor(pool, stream.close)


def health(connection, request):
    if request.path == "/health":
        return connection.respond(HTTPStatus.OK, "ok\n")


async def main():
    if LANG not in ("ru", "en", "uk") or THREADS < 1 or not 1 <= BEAM <= 8 or LOW_CPU not in (0, 1):
        raise ValueError("Invalid TinyASR language, threads, beam or low_cpu")
    engine = Engine()
    try:
        # Keep native calls serialized; independent per-channel state.
        with ThreadPoolExecutor(max_workers=1) as pool:
            async def handler(ws):
                await handle(ws, engine, pool)

            async with serve(handler, "0.0.0.0", PORT, process_request=health,
                             compression=None, max_size=65536, max_queue=8):
                log.info("TinyASR ready on :%d", PORT)
                await asyncio.Future()
    finally:
        engine.close()


if __name__ == "__main__":
    asyncio.run(main())
