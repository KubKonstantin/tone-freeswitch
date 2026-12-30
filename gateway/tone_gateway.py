#!/usr/bin/env python3
"""FreeSWITCH PCM16/8 kHz gateway, independent bounded ASR streams."""
import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
import uuid
import wave
from array import array
from datetime import datetime, timezone

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

ASR_BACKEND = os.getenv("ASR_BACKEND", "tone")
URLS = {
    "tone": os.getenv("TONE_WS", "ws://127.0.0.1:8080/api/ws"),
    "gigaam": os.getenv("GIGAAM_WS", "ws://127.0.0.1:8081/api/ws"),
    "tinyasr": os.getenv("TINYASR_WS", "ws://127.0.0.1:8082/api/ws"),
}
HOST = os.getenv("BIND_HOST", "127.0.0.1")
PORT = int(os.getenv("BIND_PORT", "9000"))
LIMIT = int(os.getenv("MAX_CALLS", "1"))
TIMEOUT = float(os.getenv("ASR_TIMEOUT", "30"))
QUEUE_BYTES = int(float(os.getenv("QUEUE_SECONDS", "5")) * 16000)
PHRASE_MAX_MS = int(os.getenv("GIGAAM_PHRASE_MAX_MS", "1500"))
PHRASE_IDLE_MS = int(os.getenv("GIGAAM_PHRASE_IDLE_MS", "700"))
PHRASE_MAX_CHARS = int(os.getenv("GIGAAM_PHRASE_MAX_CHARS", "160"))
active = 0
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("asr")


def selected():
    if ASR_BACKEND == "both":
        return ["tone", "gigaam"]
    if ASR_BACKEND == "all":
        return list(URLS)
    models = list(dict.fromkeys(x.strip().replace("tiny-asr", "tinyasr")
                               for x in ASR_BACKEND.split(",")))
    if not models or any(x not in URLS for x in models):
        raise ValueError("ASR_BACKEND must be tone, gigaam, tinyasr, both, all or a comma-separated model list")
    return models


def record(**fields):
    print(json.dumps({"received_at": datetime.now(timezone.utc).isoformat(), **fields},
                     ensure_ascii=False), flush=True)


class PhraseBuffer:
    """Group GigaAM deltas without inventing spaces or cutting unconfirmed words.

    E2E and raw are independent decoder heads. Preserve both exactly, including
    leading whitespace. Raw deltas are emitted once, alongside the next output.
    Audio-based timers are preferences, not hard deadlines: a trailing fragment
    without a confirmed boundary waits for the next separator or EOF.
    """
    sentence = re.compile(r"[.!?…]+[»”\"')\]]*\s+")

    def __init__(self):
        self.text = ""
        self.raw = ""
        self.started_ms = None
        self.last_text_ms = None

    def feed(self, text, raw, audio_ms):
        self.raw += text if raw is None else raw
        if text:
            if self.started_ms is None:
                self.started_ms = audio_ms
            self.text += text
            self.last_text_ms = audio_ms
        return self.drain(audio_ms)

    def drain(self, audio_ms, final=False):
        result = []
        while self.text:
            match = self.sentence.search(self.text)
            age = audio_ms - self.started_ms if self.started_ms is not None else 0
            idle = audio_ms - self.last_text_ms if self.last_text_ms is not None else 0
            cut = 0
            if final:
                cut = len(self.text)
            elif match:
                cut = match.end()
            elif (age >= PHRASE_MAX_MS or idle >= PHRASE_IDLE_MS
                  or len(self.text) >= PHRASE_MAX_CHARS):
                # The last whitespace confirms all preceding words. A sentence
                # ending in punctuation can be emitted after the idle timeout.
                if idle >= PHRASE_IDLE_MS and re.search(r"[.!?…][»”\"')\]]*$", self.text):
                    cut = len(self.text)
                else:
                    spaces = list(re.finditer(r"\s+", self.text))
                    if spaces:
                        cut = spaces[-1].end()
                    # Never emit a leading whitespace-only fragment.
                    if not self.text[:cut].strip():
                        cut = 0
            if not cut:
                break
            result.append((self.text[:cut], self.raw))
            self.text = self.text[cut:]
            self.raw = ""
            self.started_ms = audio_ms if self.text else None
        if final and self.raw:
            result.append(("", self.raw))
            self.raw = ""
        return result


class BackendStream:
    def __init__(self, model, call, channel, run_id, started):
        self.model, self.call, self.channel = model, call, channel
        self.run_id, self.started = run_id, started
        self.queue = asyncio.Queue()
        self.queued = 0
        self.sent = 0
        self.first_ms = None
        self.first_final_ms = None
        self.phrase_buffer = PhraseBuffer() if model == "gigaam" else None
        self.status = "ok"
        self.task = asyncio.create_task(self.run())

    def log(self, event, **fields):
        record(event=event, call_id=self.call, channel=self.channel,
               model=self.model, run_id=self.run_id, **fields)

    def submit(self, data):
        if self.task.done() or self.status != "ok":
            return
        if self.queued + len(data) > QUEUE_BYTES:
            self.abort("queue_overflow")
            return
        self.queued += len(data)
        self.queue.put_nowait(data)

    def abort(self, status):
        if self.status == "ok":
            self.status = status
            self.task.cancel()

    def eof(self):
        if not self.task.done() and self.status == "ok":
            self.queue.put_nowait(None)

    def _timing(self):
        return round((time.monotonic() - self.started) * 1000, 1)

    def _transcript(self, kind, text, raw, start=None, end=None, model_audio_s=None, words=None):
        elapsed = self._timing()
        if self.first_final_ms is None and text.strip():
            self.first_final_ms = elapsed
        fields = dict(kind=kind, text=text, raw=raw, start=start, end=end,
                      audio_sent_s=self.sent / 16000, model_audio_s=model_audio_s,
                      elapsed_ms=elapsed)
        if words is not None:
            fields["words"] = words
        self.log("transcript", **fields)

    def _assembled(self, output):
        for text, raw in output:
            self._transcript("assembled", text, raw)

    def emit(self, msg):
        event = msg.get("event")
        if event == "partial":
            # TinyASR previews replace the preceding partial; WER ignores them.
            text = msg.get("text", "")
            if text.strip() and self.first_ms is None:
                self.first_ms = self._timing()
            self.log("partial", kind="preview", text=text,
                     audio_sent_s=self.sent / 16000,
                     model_audio_s=msg.get("audio_received_s"), elapsed_ms=self._timing())
            return
        if event != "transcript":
            return
        phrase = msg["phrase"]
        text, raw = phrase.get("text", ""), phrase.get("raw")
        if not text and not raw:
            return
        if self.first_ms is None:
            self.first_ms = self._timing()
        if self.phrase_buffer is not None and msg.get("kind") == "delta":
            self._assembled(self.phrase_buffer.feed(text, raw, self.sent / 16))
        else:
            self._transcript(msg.get("kind", "phrase"), text, raw,
                             phrase.get("start_time"), phrase.get("end_time"),
                             msg.get("audio_received_s"), phrase.get("words"))

    async def ready(self, ws):
        async with asyncio.timeout(TIMEOUT):
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("event") == "ready":
                    if self.phrase_buffer is not None:
                        self._assembled(self.phrase_buffer.drain(self.sent / 16))
                    return
                self.emit(msg)

    async def finish(self, ws):
        await ws.send(b"")
        try:
            # T-one's demo may not explicitly close after the last result.
            # GigaAM sends 'done' only after its stream and resampler flush.
            async with asyncio.timeout(10):
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("event") == "done":
                        return
                    self.emit(msg)
        except ConnectionClosedOK:
            if self.model != "tone":
                self.status = "missing_done"
        except TimeoutError:
            self.status = "eof_timeout"

    async def run(self):
        try:
            async with connect(URLS[self.model], open_timeout=10, close_timeout=2, compression=None, proxy=None) as ws:
                await self.ready(ws)
                while True:
                    data = await self.queue.get()
                    if data is None:
                        await self.finish(ws)
                        break
                    self.queued -= len(data)
                    async with asyncio.timeout(TIMEOUT):
                        await ws.send(data)
                        self.sent += len(data)
                        await self.ready(ws)
        except asyncio.CancelledError:
            if self.status == "ok":
                self.status = "cancelled"
            raise
        except Exception:
            self.status = "error"
            log.exception("Backend failed: %s %s %s", self.model, self.call, self.channel)

    def summary(self):
        # EOF (or failed capture): preserve all received text, never lose suffix.
        if self.phrase_buffer is not None:
            self._assembled(self.phrase_buffer.drain(self.sent / 16, final=True))
        self.log("stream_end", status=self.status, audio_sent_s=self.sent / 16000,
                 first_text_ms=self.first_ms, first_final_text_ms=self.first_final_ms,
                 wall_ms=round((time.monotonic() - self.started) * 1000, 1))


def split_stereo(data):
    samples = array("h")
    samples.frombytes(data)
    return samples[0::2].tobytes(), samples[1::2].tobytes()


async def handler(client):
    global active
    match = re.fullmatch(r"/(audio|mono)/([A-Za-z0-9_-]+/[A-Fa-f0-9-]{36})", client.request.path)
    if not match:
        await client.close(1008, "Invalid path")
        return
    if active >= LIMIT:
        await client.close(1013, "Pilot capacity reached")
        return
    stereo = match.group(1) == "audio"
    call = match.group(2)
    channels = ["ch0", "ch1"] if stereo else ["mono"]
    run_id = str(uuid.uuid4())
    started = time.monotonic()
    active += 1
    total = 0
    capture_status = "ok"
    streams = []
    log.info("START %s run=%s models=%s active=%d", call, run_id, selected(), active)
    try:
        streams = [[BackendStream(model, call, ch, run_id, started)
                    for model in selected()] for ch in channels]
        async for data in client:
            if isinstance(data, str):
                continue
            if not data:
                break
            if len(data) % (4 if stereo else 2):
                raise ValueError("Misaligned PCM16 audio")
            total += len(data)
            parts = split_stereo(data) if stereo else (data,)
            for group, part in zip(streams, parts):
                for stream in group:
                    stream.submit(part)
    except ConnectionClosedOK:
        pass
    except ConnectionClosed:
        capture_status = "abnormal_close"
        log.warning("Capture disconnected without normal close: %s", call)
    except Exception:
        capture_status = "error"
        log.exception("Capture failed: %s", call)
        for group in streams:
            for stream in group:
                stream.abort("capture_error")
        await client.close(1011, "Capture failed")
    finally:
        all_streams = [stream for group in streams for stream in group]
        for stream in all_streams:
            stream.eof()
        await asyncio.gather(*(stream.task for stream in all_streams), return_exceptions=True)
        for stream in all_streams:
            stream.summary()
        active -= 1
        record(event="call_end", call_id=call, run_id=run_id, status=capture_status,
               audio_s=total / (32000 if stereo else 16000))
        log.info("END %s bytes=%d active=%d", call, total, active)


async def replay(filename, call_id, url, realtime=True):
    """Feed a WAV through the same gateway endpoint, paced like telephony."""
    with wave.open(filename, "rb") as wav:
        channels = wav.getnchannels()
        if channels not in (1, 2) or (wav.getsampwidth(), wav.getframerate()) != (2, 8000):
            raise ValueError("Expected WAV: mono/stereo PCM16 8000 Hz")
        route = "mono" if channels == 1 else "audio"
        async with connect(f"{url}/{route}/replay/{call_id}", close_timeout=2, proxy=None) as ws:
            start = time.monotonic()
            frames = 0
            while data := wav.readframes(800):
                frames += len(data) // (2 * channels)
                if realtime:
                    await asyncio.sleep(max(0, start + frames / 8000 - time.monotonic()))
                await ws.send(data)
            await ws.send(b"")
            await ws.wait_closed()
            if ws.close_code != 1000:
                raise RuntimeError(f"Gateway closed: {ws.close_code} {ws.close_reason}")
        print(f"Replay complete: replay/{call_id}", file=sys.stderr)


async def main():
    if sys.byteorder != "little":
        raise RuntimeError("Little-endian host required")
    parser = argparse.ArgumentParser()
    parser.add_argument("--replay", metavar="WAV")
    parser.add_argument("--id", default=None, help="Reuse the same UUID across model runs")
    parser.add_argument("--url", default="ws://127.0.0.1:9000")
    parser.add_argument("--fast", action="store_true", help="Unpaced; may overflow real-time queues")
    args = parser.parse_args()
    if args.replay:
        call_id = str(uuid.UUID(args.id)) if args.id else str(uuid.uuid4())
        await replay(args.replay, call_id, args.url, not args.fast)
        return
    selected()
    if LIMIT < 1 or QUEUE_BYTES < 1 or TIMEOUT <= 0 or min(PHRASE_MAX_MS, PHRASE_IDLE_MS, PHRASE_MAX_CHARS) < 1:
        raise ValueError("Invalid gateway limits")
    async with serve(handler, HOST, PORT, compression=None,
                     max_size=65536, max_queue=8):
        log.info("Listening %s:%d, models=%s, max_calls=%d", HOST, PORT, selected(), LIMIT)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
