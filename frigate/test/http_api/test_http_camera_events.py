"""Test camera capability discovery through the camera router."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from frigate.api.camera import router
from frigate.camera_events.debug import Diagnostics
from frigate.config.camera.camera_events import CameraEventsConfig
from frigate.test.test_camera_events import HIK, config_for
from frigate.util.builtin import update_yaml_file_bulk


class TestCameraCapabilities(unittest.TestCase):
    def test_saved_yi_settings_before_and_after_restart(self):
        app = FastAPI()
        app.include_router(router)
        app.frigate_config = config_for(HIK)
        events = SimpleNamespace(
            providers={"living_room": CameraEventsConfig()}, cameras={}
        )
        app.detected_frames_processor = SimpleNamespace(camera_events=events)
        with TemporaryDirectory() as directory, TestClient(app) as client:
            path = Path(directory) / "config.yml"
            path.write_text(
                "cameras:\n  living_room:\n    enabled: true\n  other:\n    camera_events: {source: hikvision, host: cam, password: private123}\n"
            )
            url = "/cameras/events/settings"
            with patch("frigate.api.camera.find_config_file", return_value=str(path)):
                self.assertEqual(
                    client.get(url, headers={"remote-role": "viewer"}).status_code, 403
                )
                client.headers.update({"remote-role": "admin"})
                self.assertEqual(
                    client.get(url).json()["living_room"]["settings"]["mode"], "model"
                )
                fields = {
                    "mode": "camera",
                    "source": "yi_mqtt",
                    "topic_prefix": "yi12cn/camera",
                }
                update_yaml_file_bulk(
                    str(path),
                    {
                        f"cameras.living_room.camera_events.{k}": v
                        for k, v in fields.items()
                    },
                )
                response = client.get(url)
                self.assertNotIn("private123", response.text)
                self.assertEqual(response.headers["cache-control"], "no-store")
                saved = response.json()["living_room"]
                self.assertTrue(saved["pending"])
                self.assertFalse(saved["ready"])
                self.assertEqual(saved["settings"]["mode"], "camera")
                self.assertEqual(saved["settings"]["topic_prefix"], "yi12cn/camera")
                active = CameraEventsConfig(**fields)
                events.providers["living_room"] = events.cameras["living_room"] = active
                restarted = client.get(url).json()["living_room"]
                self.assertFalse(restarted["pending"])
                self.assertTrue(restarted["ready"])
                update_yaml_file_bulk(
                    str(path),
                    {
                        "cameras.living_room.camera_events.bindings": [
                            {"event": "motion", "label": "person"}
                        ]
                    },
                )
                changed = client.get(url).json()["living_room"]
                self.assertTrue(changed["pending"])
                self.assertTrue(changed["ready"])
                path.write_text(
                    "cameras:\n  living_room:\n    camera_events: {}\n    camera_events: {password: private123}\n"
                )
                invalid = client.get(url)
                self.assertEqual(invalid.status_code, 503)
                self.assertNotIn("private123", invalid.text)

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
