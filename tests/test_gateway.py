"""WebSocket contract tests with synthetic upstreams; no model download."""
import asyncio
import importlib.util
import json
from pathlib import Path
import struct
from websockets.asyncio.server import serve
from websockets.asyncio.client import connect

spec = importlib.util.spec_from_file_location('gateway', Path(__file__).parents[1] / 'gateway/tone_gateway.py')
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)


async def main():
    seen = []
    records = []
    g.record = lambda **fields: records.append(fields)

    def upstream(model, fail=False):
        async def handler(ws):
            await ws.send(json.dumps({'event': 'ready'}))
            data = bytearray()
            async for part in ws:
                if fail:
                    await ws.close(1011)
                    return
                if not part:
                    seen.append((model, bytes(data)))
                    await ws.send(json.dumps({'event':'transcript','phrase':{'text':'test','start_time':0,'end_time':1}}))
                    if model != 'tone':
                        await ws.send(json.dumps({'event':'done'}))
                    await ws.close()
                    return
                data.extend(part)
                await ws.send(json.dumps({'event':'ready'}))
        return handler

    async with (serve(upstream('tone'), '127.0.0.1', 0) as a,
                serve(upstream('gigaam'), '127.0.0.1', 0) as b,
                serve(upstream('tinyasr'), '127.0.0.1', 0) as c,
                serve(upstream('gigaam', True), '127.0.0.1', 0) as bad):
        g.URLS = {'tone': f'ws://127.0.0.1:{a.sockets[0].getsockname()[1]}',
                  'gigaam': f'ws://127.0.0.1:{b.sockets[0].getsockname()[1]}',
                  'tinyasr': f'ws://127.0.0.1:{c.sockets[0].getsockname()[1]}'}
        async with serve(g.handler, '127.0.0.1', 0) as gateway:
            root = f'ws://127.0.0.1:{gateway.sockets[0].getsockname()[1]}'
            for backend in ('tone', 'gigaam', 'tinyasr', 'tiny-asr', 'both', 'all', 'gigaam,tinyasr'):
                g.ASR_BACKEND = backend
                for route, payload, expected in [
                    ('mono',struct.pack('<2h', 1, 2), [struct.pack('<2h',1,2)]),
                    ('audio',struct.pack('<4h',1,10,2,20), [struct.pack('<2h',1,2),struct.pack('<2h',10,20)])]:
                    seen.clear()
                    records.clear()
                    async with connect(f'{root}/{route}/fs01/11111111-1111-4111-8111-111111111111') as ws:
                        await ws.send(payload)
                        await ws.send(b'')
                        await ws.wait_closed()
                    assert sorted(seen) == sorted((model, pcm) for model in g.selected() for pcm in expected), seen
                    assert g.active == 0
                    ends = [r for r in records if r['event']=='stream_end']
                    assert len(ends) == len(expected)*len(g.selected())
                    assert all(r['status']=='ok' and r['first_text_ms'] is not None for r in ends)

            # A broken shadow backend doesn't interrupt T-one.
            g.ASR_BACKEND = 'both'
            g.URLS['gigaam'] = f'ws://127.0.0.1:{bad.sockets[0].getsockname()[1]}'
            records.clear()
            async with connect(f'{root}/mono/fs01/11111111-1111-4111-8111-111111111111') as ws:
                await ws.send(b'\x01\x00')
                await ws.send(b'')
                await ws.wait_closed()
            ends = {r['model']:r['status'] for r in records if r['event']=='stream_end'}
            assert ends == {'tone':'ok', 'gigaam':'error'}, ends

            # Dropped stream is explicitly marked if queue fills.
            g.QUEUE_BYTES = 2
            records.clear()
            async with connect(f'{root}/mono/fs01/11111111-1111-4111-8111-111111111111') as ws:
                await ws.send(b'\x00'*4)
                await ws.send(b'')
                await ws.wait_closed()
            ends = [r['status'] for r in records if r['event']=='stream_end']
            assert ends == ['queue_overflow','queue_overflow'], ends
    print('PASS: mono/stereo, all selection modes, EOF, backend error isolation, queue overflow')


if __name__ == '__main__':
    # Deltas can split a word. Keep original strings exactly, even raw-only text.
    p = g.PhraseBuffer()
    assert p.feed("здра", "здра", 320) == []
    assert p.drain(2200) == []
    out = p.feed("вствуйте как", "вствуйте как", 2400)
    assert out == [("здравствуйте ", "здравствуйте как")], out
    assert p.feed(" дела?", " дела", 2600) == []
    out += p.drain(3400)
    out += p.drain(3500, final=True)
    assert "".join(t for t, _ in out) == "здравствуйте как дела?"
    assert "".join(r for _, r in out) == "здравствуйте как дела"
    p = g.PhraseBuffer()
    assert p.feed("", "сырой", 320) == []
    assert p.drain(320, final=True) == [("", "сырой")]
    print("PASS: GigaAM split words, idle flush and exact raw/e2e reconstruction")
    asyncio.run(main())
