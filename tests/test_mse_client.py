import asyncio
import json
import logging

import websockets

from src.config import Config, StreamConfig
from src.mse_client import MSEKeeper


def make_config(stream, **overrides):
    values = {
        "streams": (stream,),
        "codecs": "avc1.640029",
        "reconnect_initial": 0.01,
        "reconnect_max": 0.02,
        "stats_interval": 60,
        "handshake_timeout": 1,
        "first_media_timeout": 1,
        "media_stale_timeout": 1,
        "reconnect_stable": 1,
        "log_level": "INFO",
        "log_format": "json",
    }
    values.update(overrides)
    return Config(**values)


class EventCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.events = []

    def emit(self, record):
        self.events.append(getattr(record, "event_fields", {}))


async def test_performs_mse_handshake_and_drains_media(unused_tcp_port):
    request_seen = asyncio.Event()

    async def handler(websocket):
        request = json.loads(await websocket.recv())
        assert request["type"] == "mse"
        assert "avc1" in request["value"]
        request_seen.set()
        await websocket.send(
            json.dumps({"type": "mse", "value": 'video/mp4; codecs="avc1.64001F"'})
        )
        await websocket.send(b"media-fragment")
        await asyncio.sleep(0.1)

    async with websockets.serve(handler, "127.0.0.1", unused_tcp_port):
        stream = StreamConfig("camera_1", f"ws://127.0.0.1:{unused_tcp_port}/api/ws?src=camera_1")
        config = make_config(stream)
        keeper = MSEKeeper(stream, config, logging.getLogger("test"))
        stop = asyncio.Event()
        task = asyncio.create_task(keeper.run(stop))
        await asyncio.wait_for(request_seen.wait(), timeout=1)
        for _ in range(20):
            if keeper.stats.bytes_received:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=1)

    assert keeper.stats.bytes_received == len(b"media-fragment")
    assert keeper.stats.messages_received == 1


async def test_reconnects_when_acknowledged_connection_never_sends_media(
    unused_tcp_port,
):
    connection_count = 0
    second_connection = asyncio.Event()

    async def handler(websocket):
        nonlocal connection_count
        connection_count += 1
        await websocket.recv()
        await websocket.send(json.dumps({"type": "mse", "value": "video/mp4"}))
        if connection_count >= 2:
            second_connection.set()
        await websocket.wait_closed()

    async with websockets.serve(handler, "127.0.0.1", unused_tcp_port):
        stream = StreamConfig(
            "camera_1", f"ws://127.0.0.1:{unused_tcp_port}/api/ws?src=camera_1"
        )
        logger = logging.getLogger("test-first-media-timeout")
        logger.setLevel(logging.INFO)
        capture = EventCapture()
        logger.addHandler(capture)
        keeper = MSEKeeper(
            stream,
            make_config(stream, first_media_timeout=0.03),
            logger,
        )
        stop = asyncio.Event()
        task = asyncio.create_task(keeper.run(stop))
        await asyncio.wait_for(second_connection.wait(), timeout=1)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
        logger.removeHandler(capture)

    assert connection_count >= 2
    assert any(event.get("event") == "first_media_timeout" for event in capture.events)


async def test_recycles_stalled_consumer_and_logs_recovery(unused_tcp_port):
    connection_count = 0
    recovered = asyncio.Event()

    async def handler(websocket):
        nonlocal connection_count
        connection_count += 1
        await websocket.recv()
        await websocket.send(json.dumps({"type": "mse", "value": "video/mp4"}))
        await websocket.send(b"initial-media")
        if connection_count == 1:
            await websocket.wait_closed()
        else:
            recovered.set()
            await websocket.wait_closed()

    async with websockets.serve(handler, "127.0.0.1", unused_tcp_port):
        stream = StreamConfig(
            "camera_1", f"ws://127.0.0.1:{unused_tcp_port}/api/ws?src=camera_1"
        )
        logger = logging.getLogger("test-media-stall")
        logger.setLevel(logging.INFO)
        capture = EventCapture()
        logger.addHandler(capture)
        keeper = MSEKeeper(
            stream,
            make_config(stream, media_stale_timeout=0.03),
            logger,
        )
        stop = asyncio.Event()
        task = asyncio.create_task(keeper.run(stop))
        await asyncio.wait_for(recovered.wait(), timeout=1)
        for _ in range(20):
            if any(
                event.get("event") == "media_recovered" for event in capture.events
            ):
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
        logger.removeHandler(capture)

    event_names = [event.get("event") for event in capture.events]
    assert connection_count >= 2
    assert "media_stalled" in event_names
    assert "media_recovered" in event_names

