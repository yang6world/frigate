"""Exercise the ISAPI parser and multipart client with a local server."""

import unittest
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer

from frigate.camera_events.isapi import parse_alert, stream


def xml(rule="VMD", target="", state="active"):
    return f"""<EventNotificationAlert xmlns="http://www.hikvision.com/ver20/XMLSchema">
        <channelID>1</channelID><eventType>{rule}</eventType>
        <eventState>{state}</eventState>
        <DetectionRegionList><DetectionRegionEntry>
        <detectionTarget>{target}</detectionTarget>
        </DetectionRegionEntry></DetectionRegionList>
        </EventNotificationAlert>""".encode()


class TestIsapi(unittest.IsolatedAsyncioTestCase):
    def test_explicit_person_only(self):
        self.assertEqual(parse_alert(xml(), 1), ("vmd", "motion", True))
        for rule in ("VMD", "linedetection", "fielddetection"):
            self.assertEqual(
                parse_alert(xml(rule, "human"), 1), (rule.lower(), "person", True)
            )
        self.assertEqual(
            parse_alert(xml("linedetection", "vehicle"), 1),
            ("linedetection", "car", True),
        )
        self.assertIsNone(parse_alert(xml("fielddetection"), 1))
        self.assertIsNone(parse_alert(xml("videoloss", "human"), 1))
        self.assertIsNone(parse_alert(xml(), 2))
        self.assertEqual(parse_alert(xml(state="inactive"), 1), ("vmd", "", False))

    def test_json_and_malformed(self):
        body = b'{"channelID":1,"eventType":"VMD","eventState":"active","Target":[{"targetType":"human"}]}'
        self.assertEqual(parse_alert(body, 1), ("vmd", "person", True))
        for data in (b"{", b"", b"<bad>", b'{"eventType":"VMD"}', b"\xff" * 4):
            self.assertIsNone(parse_alert(data, 1))

    async def test_digest_stream_with_attachment(self):
        async def respond(request):
            if not request.headers.get("Authorization", "").startswith("Digest "):
                return web.Response(
                    status=401,
                    headers={
                        "WWW-Authenticate": 'Digest realm="test", nonce="12345", qop="auth"'
                    },
                )
            response = web.StreamResponse(
                headers={"Content-Type": "multipart/mixed; boundary=separator"}
            )
            await response.prepare(request)
            for kind, body in (
                ("application/xml", xml()),
                ("application/xml", xml("humanDetection") + b"\r\n"),
                ("image/jpeg", xml("linedetection", "human")),
                ("application/xml", xml(state="inactive")),
            ):
                await response.write(
                    f"--separator\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                )
                await response.write(body[:30])
                await response.write(
                    body[30:] + (b"" if body.endswith(b"\r\n") else b"\r\n")
                )
            await response.write(b"--separator--\r\n")
            return response

        app = web.Application()
        app.router.add_get("/ISAPI/Event/notification/alertStream", respond)
        async with TestServer(app) as server:
            settings = SimpleNamespace(
                host=server.host,
                port=server.port,
                https=False,
                user="test",
                password="test",
                channel=1,
            )
            self.assertEqual(
                [item async for item in stream(settings)],
                [
                    ("vmd", "motion", True),
                    ("humandetection", "person", True),
                    ("vmd", "", False),
                ],
            )
