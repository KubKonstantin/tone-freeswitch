"""Adapter protocol tests without weights or native library."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
from websockets.asyncio.server import serve
from websockets.asyncio.client import connect

spec = importlib.util.spec_from_file_location('adapter', Path(__file__).parents[1] / 'tinyasr/server.py')
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


class FakeStream:
    def __init__(self):
        self.pcm = b''
        self.closed = False

    def push(self, pcm, final):
        self.pcm += pcm
        if final:
            return [{'type': 'commit', 'words': [{'text': 'вас', 'start': .4, 'end': .8}]}]
        return [{'type': 'partial', 'open': [{'text': 'здрав'}], 'tail': []},
                {'type': 'commit', 'words': [{'text': 'Здравствуйте,', 'start': 0, 'end': .4}]}]

    def close(self):
        self.closed = True


class FakeEngine:
    def __init__(self):
        self.streams = []

    def create(self):
        s = FakeStream()
        self.streams.append(s)
        return s


async def main():
    engine = FakeEngine()
    with ThreadPoolExecutor(max_workers=1) as pool:
        async def handler(ws):
            await a.handle(ws, engine, pool)

        async with serve(handler, '127.0.0.1', 0) as server:
            uri = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/ws'
            async with connect(uri) as ws:
                assert json.loads(await ws.recv()) == {'event': 'ready'}
                await ws.send(b'\x00\x00' * 160)
                partial = json.loads(await ws.recv())
                assert partial['event'] == 'partial'
                assert partial['text'] == 'здрав'
                commit = json.loads(await ws.recv())
                assert commit['event'] == 'transcript'
                assert commit['phrase']['text'] == 'Здравствуйте,'
                assert commit['phrase']['start_time'] == 0
                assert commit['phrase']['end_time'] == .4
                assert json.loads(await ws.recv()) == {'event': 'ready'}
                await ws.send(b'')
                assert json.loads(await ws.recv())['phrase']['text'] == 'вас'
                assert json.loads(await ws.recv()) == {'event': 'done'}
                await ws.wait_closed()
        assert len(engine.streams) == 1
        assert engine.streams[0].pcm == b'\x00\x00' * 160
        assert engine.streams[0].closed
    assert a.render_words([{'text': 'слово'}, {'text': '!', 'join': True}]) == 'слово!'
    print('PASS: TinyASR ready, partial, append-only commits, timestamps, EOF, cleanup')


if __name__ == '__main__':
    asyncio.run(main())
