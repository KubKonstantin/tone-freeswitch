"""Mock upstream integration test. Run with Python 3.11+ and websockets==15.0.1."""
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
    async def upstream(ws):
        await ws.send(json.dumps({'event': 'ready'}))
        data = bytearray()
        async for part in ws:
            if not part:
                seen.append(bytes(data))
                await ws.send(json.dumps({'event':'transcript','phrase':{'text':'test','start_time':0,'end_time':1}}))
                await ws.close()
                return
            data.extend(part)
            await ws.send(json.dumps({'event':'ready'}))
    async with serve(upstream, '127.0.0.1', 0) as a:
        g.ASR = f'ws://127.0.0.1:{a.sockets[0].getsockname()[1]}'
        g.LIMIT = 1
        async with serve(g.handler, '127.0.0.1', 0) as b:
            root = f'ws://127.0.0.1:{b.sockets[0].getsockname()[1]}'
            uuid = '11111111-1111-4111-8111-111111111111'
            for mode, payload, expected in [
                ('mono',struct.pack('<2h', 1, 2), [struct.pack('<2h',1,2)]),
                ('audio',struct.pack('<4h',1,10,2,20), [struct.pack('<2h',1,2),struct.pack('<2h',10,20)])]:
                seen.clear()
                async with connect(f'{root}/{mode}/fs01/{uuid}') as ws:
                    await ws.send(payload)
                    await ws.send(b'')
                    await ws.wait_closed()
                assert sorted(seen) == sorted(expected), (mode, seen)
                assert g.active == 0
    print('MONO + STEREO + EOF OK')

asyncio.run(main())
