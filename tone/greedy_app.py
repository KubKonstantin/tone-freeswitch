from pathlib import Path
from tone import DecoderType, StreamingCTCPipeline
from tone.demo.website import app, SingletonPipeline


def init_greedy():
    SingletonPipeline.pipeline = StreamingCTCPipeline.from_local(
        Path('/models'), decoder_type=DecoderType.GREEDY
    )
    print('T-one GREEDY initialized', flush=True)


app.router.on_startup.clear()
app.add_event_handler('startup', init_greedy)
