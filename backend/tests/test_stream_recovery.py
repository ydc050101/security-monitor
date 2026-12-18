import asyncio
import importlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camera import CameraStream, MjpegSplitter
from config import CameraConfig
from h264 import H264Stream


class MjpegSplitterTests(unittest.TestCase):
    def test_markers_split_between_reads(self):
        splitter = MjpegSplitter()
        chunks = [b"junk\xff", b"\xd8one\xff\xd9\xff\xd8two\xff", b"\xd9"]
        frames = [frame for chunk in chunks for frame in splitter.feed(chunk)]
        self.assertEqual(frames, [b"\xff\xd8one\xff\xd9", b"\xff\xd8two\xff\xd9"])


class RecoveryStatusTests(unittest.TestCase):
    def test_snapshot_fallback_keeps_live_available(self):
        cfg = CameraConfig(
            id="camera",
            name="camera",
            url="demo://testsrc",
            snapshot_url="http://camera.invalid/picture",
            snapshot_primary=False,
            live_passthrough=True,
        )
        camera = CameraStream(cfg)
        camera._snapshot_fallback = True
        self.assertEqual(camera.status()["mode"], "snapshot")
        self.assertTrue(camera.status()["livePassthrough"])
        self.assertTrue(H264Stream(cfg).status()["livePassthrough"])

    def test_primary_snapshot_disables_live(self):
        cfg = CameraConfig(
            id="camera",
            name="camera",
            url="demo://testsrc",
            snapshot_url="http://camera.invalid/picture",
            snapshot_primary=True,
        )
        self.assertFalse(CameraStream(cfg).status()["livePassthrough"])
        self.assertFalse(H264Stream(cfg).status()["livePassthrough"])


class LiveEndpointTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    async def test_shared_camera_recovers_on_same_subscription(self):
        cfg = CameraConfig(
            id="shared", name="60", width=96, url="demo://testsrc=size=96x64:rate=15",
            snapshot_url="http://camera.invalid/picture", live_passthrough=False,
        )
        camera = CameraStream(cfg)
        camera._snapshot_fallback = True
        snapshot = b"\xff\xd8mock snapshot\xff\xd9"
        camera._fetch_snapshot = lambda: snapshot
        with patch("camera.SNAPSHOT_RETRY_INTERVAL", 0.7):
            queue = camera.subscribe()
            try:
                async def get_frame(predicate):
                    while True:
                        data = await queue.get()
                        if isinstance(data, bytes) and predicate(data):
                            return data

                await asyncio.wait_for(get_frame(lambda data: data == snapshot), 2)
                self.assertEqual(camera.status()["mode"], "snapshot")
                await asyncio.wait_for(get_frame(lambda data: data != snapshot), 8)
                self.assertEqual(camera.status()["mode"], "rtsp")
                self.assertEqual(camera.status()["clients"], 1)
            finally:
                await camera.aclose()

    async def test_snapshot_fallback_still_allows_live_probe(self):
        settings = {
            "detection": {"enabled": False, "person_enabled": False, "seats_enabled": False},
            "notify": {"enabled": False},
            "cameras": [{
                "id": "test-60",
                "name": "60",
                "url": "demo://testsrc",
                "snapshot_url": "http://camera.invalid/picture",
                "snapshot_primary": False,
                "live_passthrough": True,
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "cameras.json"
            config_path.write_text(json.dumps(settings), encoding="utf-8")
            with patch.dict(os.environ, {"CAMERAS_FILE": str(config_path)}):
                monitor = importlib.import_module("app")

            camera = monitor.cameras["test-60"]
            camera._snapshot_fallback = True
            video = monitor.videos["test-60"]
            queue = asyncio.Queue()
            queue.put_nowait("stop")
            video.subscribe = lambda: queue
            video.unsubscribe = lambda item: None

            class FakeWebSocket:
                def __init__(self):
                    self.messages = []

                async def accept(self):
                    pass

                async def send_text(self, text):
                    if self.messages:
                        raise RuntimeError("stop after metadata")
                    self.messages.append(json.loads(text))

                async def close(self, code=1000):
                    pass

                async def receive(self):
                    await asyncio.Future()

            ws = FakeWebSocket()
            await monitor.live_stream(ws, "test-60")
            self.assertTrue(ws.messages[0]["lowLatency"])
            self.assertTrue(ws.messages[0]["accessUnits"])
            self.assertTrue(ws.messages[0]["camera"]["livePassthrough"])

            class DisconnectedWebSocket:
                async def receive(self):
                    return {"type": "websocket.disconnect"}

            await asyncio.wait_for(
                monitor._forward_stream(DisconnectedWebSocket(), asyncio.Queue()),
                timeout=0.5,
            )


class NonBlockingRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_rtsp_probe_does_not_stop_snapshots(self):
        camera = CameraStream(CameraConfig(
            id="shared", name="60", url="demo://testsrc",
            snapshot_url="http://camera.invalid/picture", live_passthrough=False,
            snapshot_fps=40,
        ))
        camera._snapshot_fallback = True
        camera._fetch_snapshot = lambda: b"\xff\xd8snapshot\xff\xd9"
        entered = asyncio.Event()

        async def slow_probe(recovering=False):
            entered.set()
            await asyncio.sleep(10)

        camera._run_rtsp = slow_probe
        with patch("camera.SNAPSHOT_RETRY_INTERVAL", 0.02):
            queue = camera.subscribe()
            try:
                await asyncio.wait_for(entered.wait(), 1)
                async def receive_frames():
                    frames = 0
                    while frames < 5:
                        item = await queue.get()
                        if isinstance(item, bytes):
                            frames += 1
                await asyncio.wait_for(receive_frames(), 1)
                self.assertEqual(camera.status()["mode"], "snapshot")
            finally:
                await camera.aclose()

    async def test_inflight_snapshot_is_discarded_after_recovery(self):
        camera = CameraStream(CameraConfig(
            id="shared", name="60", url="demo://testsrc",
            snapshot_url="http://camera.invalid/picture", live_passthrough=False,
        ))
        camera._snapshot_fallback = True
        camera.clients.add(asyncio.Queue(maxsize=4))
        delivered = []
        camera._on_frame = lambda *args, **kwargs: delivered.append(args)

        def fetch():
            camera._snapshot_fallback = False
            return b"\xff\xd8old\xff\xd9"

        camera._fetch_snapshot = fetch
        await camera._run_snapshot()
        self.assertFalse(delivered)
        await camera.aclose()


if __name__ == "__main__":
    unittest.main()
