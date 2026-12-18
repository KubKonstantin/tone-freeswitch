"""Test adapter framing, delta messages and EOF with a fake inference engine."""
import asyncio
import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

spec = importlib.util.spec_from_file_location('adapter', Path(__file__).parents[1] / 'gigaam/server.py')
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


class FakeStream:
    def __init__(self):
        self.calls = []
    def push(self, data, final):
        self.calls.append((len(data), final))
        return [{'text':' tail' if final else 'hello', 'raw':' tail' if final else 'hello'}]


class FakeEngine:
    def __init__(self):
        self.streams = []
    def create(self):
        s = FakeStream()
        self.streams.append(s)
        return s


async def main():
    a.CONTEXT = 320
    engine = FakeEngine()
    with ThreadPoolExecutor(max_workers=1) as pool:
        async def handler(ws):
            await a.handle(ws, engine, pool)
        async with serve(handler, '127.0.0.1', 0) as server:
            url = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/ws'
            async with connect(url) as ws:
                assert json.loads(await ws.recv())['event'] == 'ready'
                await ws.send(b'\x00'*1600)
                assert json.loads(await ws.recv())['event'] == 'ready'
                await ws.send(b'\x00'*4000)
                message = json.loads(await ws.recv())
                assert message['kind'] == 'delta' and message['phrase']['text']=='hello'
                assert message['phrase']['start_time'] is None
                assert json.loads(await ws.recv())['event'] == 'ready'
                await ws.send(b'')
                assert json.loads(await ws.recv())['phrase']['text'] == ' tail'
                assert json.loads(await ws.recv())['event'] == 'done'
            assert engine.streams[0].calls == [(5120, False),(480, True)]
    print('PASS: GigaAM adapter buffering, delta, final flush, protocol')


if __name__ == '__main__':
    asyncio.run(main())
