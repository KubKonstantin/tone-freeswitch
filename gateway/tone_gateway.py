#!/usr/bin/env python3
"""Pilot FreeSWITCH -> T-one bridge; Python 3.11+, websockets==15.0.1."""
import asyncio
import json
import logging
import os
import re
import sys
import wave
from array import array
from contextlib import AsyncExitStack
from datetime import datetime, timezone

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

ASR = os.getenv('TONE_WS', 'ws://127.0.0.1:8080/api/ws')
HOST = os.getenv('BIND_HOST', '127.0.0.1')
PORT = int(os.getenv('BIND_PORT', '9000'))
LIMIT = int(os.getenv('MAX_CALLS', '5'))
TIMEOUT = 10
active = 0
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
log = logging.getLogger('asr')


def emit(call, channel, msg):
    if msg.get('event') == 'transcript':
        phrase = msg['phrase']
        print(json.dumps({
            'call_id': call, 'channel': channel,
            'received_at': datetime.now(timezone.utc).isoformat(),
            'text': phrase['text'], 'start': phrase['start_time'],
            'end': phrase['end_time'],
        }, ensure_ascii=False), flush=True)


async def ready(ws, call, channel):
    # The demo sends ready before each incoming binary message.
    async with asyncio.timeout(TIMEOUT):
        while True:
            msg = json.loads(await ws.recv())
            if msg.get('event') == 'ready':
                return
            emit(call, channel, msg)


async def feed(ws, call, channel, data):
    async with asyncio.timeout(TIMEOUT):
        await ws.send(data)
        await ready(ws, call, channel)


async def finish(ws, call, channel):
    # Empty binary message signals EOF; collect final phrases.
    try:
        async with asyncio.timeout(TIMEOUT):
            await ws.send(b'')
            while True:
                msg = json.loads(await ws.recv())
                emit(call, channel, msg)
    except ConnectionClosed:
        pass
    except TimeoutError:
        # The demo may not explicitly close after its final response.
        log.info('EOF drain timeout: %s %s', call, channel)
    except Exception:
        log.exception('EOF error: %s %s', call, channel)


def split_stereo(data):
    # FreeSWITCH on x86_64: interleaved signed PCM16 LE.
    samples = array('h')
    samples.frombytes(data)
    return samples[0::2].tobytes(), samples[1::2].tobytes()


async def handler(client):
    global active
    path = client.request.path
    match = re.fullmatch(r'/(audio|mono)/([A-Za-z0-9_-]+/[A-Fa-f0-9-]{36})', path)
    if not match:
        await client.close(1008, 'Invalid path')
        return
    if active >= LIMIT:
        await client.close(1013, 'Pilot capacity reached')
        return
    stereo = match.group(1) == 'audio'
    call = match.group(2)
    channels = ['ch0', 'ch1'] if stereo else ['mono']
    active += 1
    total = 0
    log.info('START %s active=%d', call, active)
    try:
        async with AsyncExitStack() as stack:
            sockets = [await stack.enter_async_context(connect(ASR, open_timeout=10))
                       for _ in channels]
            await asyncio.gather(*(ready(ws, call, ch)
                                   for ws, ch in zip(sockets, channels)))
            try:
                async for data in client:
                    if isinstance(data, str):
                        continue  # optional metadata, not audio
                    if not data:
                        break
                    if len(data) % (4 if stereo else 2):
                        raise ValueError('Misaligned PCM16 audio')
                    total += len(data)
                    parts = split_stereo(data) if stereo else (data,)
                    await asyncio.gather(*(feed(ws, call, ch, part)
                                           for ws, ch, part in zip(sockets, channels, parts)))
            except ConnectionClosed:
                pass
            finally:
                await asyncio.gather(*(finish(ws, call, ch)
                                       for ws, ch in zip(sockets, channels)))
    except Exception:
        log.exception('ASR failed: %s', call)
        await client.close(1011, 'ASR failed')
    finally:
        active -= 1
        log.info('END %s bytes=%d audio_s=%.2f active=%d',
                 call, total, total / (32000 if stereo else 16000), active)


async def probe(filename):
    # Test T-one directly, without FreeSWITCH, using a mono WAV file.
    async with connect(ASR, open_timeout=10) as ws:
        await ready(ws, 'probe', 'mono')
        with wave.open(filename, 'rb') as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 8000):
                raise ValueError('Expected WAV: mono PCM16 8000 Hz')
            while data := wav.readframes(2400):
                await feed(ws, 'probe', 'mono', data)
        await finish(ws, 'probe', 'mono')


async def main():
    if sys.byteorder != 'little':
        raise RuntimeError('Little-endian host required')
    if len(sys.argv) == 3 and sys.argv[1] == '--probe':
        await probe(sys.argv[2])
        return
    async with serve(handler, HOST, PORT, compression=None,
                     max_size=65536, max_queue=8):
        log.info('Listening %s:%d, ASR=%s, max_calls=%d',
                 HOST, PORT, ASR, LIMIT)
        await asyncio.Future()


if __name__ == '__main__':
    asyncio.run(main())
