"""Test camera capability discovery through the camera router."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from frigate.api.camera import router
from frigate.camera_events.debug import Diagnostics
from frigate.test.test_camera_events import HIK, config_for


class TestCameraCapabilities(unittest.TestCase):
    def test_diagnostics_are_admin_only_and_not_cached(self):
        app = FastAPI()
        app.include_router(router)
        app.frigate_config = config_for(HIK)
        debug = Diagnostics()
        app.detected_frames_processor = SimpleNamespace(
            camera_events=SimpleNamespace(
                cameras={"door": app.frigate_config.cameras["door"].camera_events},
                debug=debug,
                network=SimpleNamespace(controls={}),
            )
        )
        path = "/cameras/door/events/debug/"
        with TestClient(app) as client:
            for action in ("read", "start", "clear", "stop"):
                self.assertEqual(
                    client.post(
                        path + action, headers={"remote-role": "viewer"}
                    ).status_code,
                    403,
                )
            admin = {"remote-role": "admin"}
            self.assertTrue(
                client.post(path + "start", headers=admin).json()["remaining"]
            )
            debug.record("door", "ISAPI", b'{"eventType":"VMD","password":"dummy"}')
            reply = client.post(path + "read", headers=admin)
            self.assertEqual(reply.headers["cache-control"], "no-store")
            self.assertNotIn("dummy", reply.text)
            self.assertIn("VMD", reply.text)
            self.assertFalse(
                client.post(path + "stop", headers=admin).json()["records"]
            )

    def test_admin_and_active_camera_required(self):
        app = FastAPI()
        app.include_router(router)
        app.frigate_config = config_for(HIK)
        discover = AsyncMock(return_value={"observed": ["car"]})
        app.detected_frames_processor = SimpleNamespace(
            camera_events=SimpleNamespace(cameras={"door": True}, capabilities=discover)
        )
        with TestClient(app) as client:
            for name, role, status in (
                ("door", "viewer", 403),
                ("missing", "admin", 404),
                ("native", "admin", 409),
                ("door", "admin", 200),
            ):
                response = client.post(
                    f"/cameras/{name}/events/capabilities",
                    headers={"remote-role": role},
                )
                self.assertEqual(response.status_code, status)
            self.assertEqual(response.json(), {"observed": ["car"]})
        discover.assert_awaited_once_with("door")
