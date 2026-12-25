"""Exercise the ONVIF event endpoint and target metadata without a camera."""

import unittest
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from frigate.camera_events import onvif
from frigate.camera_events.metadata import local_name, parse_xml


class TestOnvif(unittest.IsolatedAsyncioTestCase):
    def test_targets(self):
        response = parse_xml(b"""<PullMessagesResponse><NotificationMessage>
            <Topic>tns1:RuleEngine/LineDetector/Crossed</Topic>
            <Message><Message><Source><SimpleItem Name="VideoSourceToken" Value="door"/></Source>
            <Data><ElementItem><Object><Appearance>
              <Shape><BoundingBox left="-0.5" top="1" right="1" bottom="0"/></Shape>
              <Class><Type>Vehicle</Type></Class></Appearance></Object>
              <Object><Class><Type>Human</Type></Class></Object>
            </ElementItem></Data></Message></Message>
        </NotificationMessage></PullMessagesResponse>""")
        rule = "RuleEngine/LineDetector/Crossed"
        self.assertEqual(list(onvif.notifications(response, "yard")), [])
        self.assertEqual(
            list(onvif.notifications(response, "door")),
            [(rule, "car", True, (0.25, 0, 1, 0.5)), (rule, "person", True, None)],
        )
        root = parse_xml(
            b'<root><Transformation><Translate x="-1" y="1"/><Scale x="0.01" y="-0.01"/></Transformation><BoundingBox left="50" top="20" right="200" bottom="100"/></root>'
        )
        self.assertAlmostEqual(onvif.object_box(root, root[0])[1], 0.1)
        self.assertEqual(onvif.object_box(root, None), None)

    def test_untrusted_service(self):
        point = onvif.PullPoint(
            SimpleNamespace(host="camera", port=80, https=False), None
        )
        for url in (
            "http://other/remote",
            "https://camera/events",
            "http://user@camera/events",
            "file:///etc",
            "",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                point.endpoint(url)

    async def test_pullpoint(self):
        calls = []

        async def soap(request):
            envelope = parse_xml(await request.read())
            op = local_name(envelope.find("{*}Body")[0].tag)
            calls.append(op)
            if op == "GetSystemDateAndTime":
                self.assertIsNone(envelope.find(".//{*}UsernameToken"))
                return web.Response(
                    text="<Envelope><UTCDateTime><Date><Year>2024</Year><Month>4</Month><Day>23</Day></Date><Time><Hour>10</Hour><Minute>22</Minute><Second>15</Second></Time></UTCDateTime></Envelope>"
                )
            self.assertTrue(
                envelope.findtext(".//{*}Created").startswith("2024-04-23T10:22:")
            )
            self.assertIsNotNone(envelope.find(".//{*}UsernameToken"))
            self.assertNotEqual(envelope.findtext(".//{*}Password"), "example")
            if op in ("PullMessages", "Renew", "Unsubscribe"):
                self.assertEqual(envelope.findtext(".//{*}Token"), "one")
                self.assertEqual(request.path, "/subscription")
            payload = {
                "GetCapabilities": "<Capabilities><Events><XAddr>/events</XAddr></Events></Capabilities>",
                "GetEventProperties": '<TopicSet><RuleEngine><Motion topic="true"><MessageDescription/></Motion></RuleEngine></TopicSet>',
                "CreatePullPointSubscription": "<SubscriptionReference><Address>/subscription</Address><ReferenceParameters><Token>one</Token></ReferenceParameters></SubscriptionReference>",
                "PullMessages": '<NotificationMessage><Topic>tns1:RuleEngine/Motion</Topic><Message><Message><Data><SimpleItem Name="IsMotion" Value="true"/></Data></Message></Message></NotificationMessage><NotificationMessage><Topic>tns1:RuleEngine/Motion</Topic><Message><Message><Data><SimpleItem Name="IsMotion" Value="false"/></Data></Message></Message></NotificationMessage>',
                "SetSynchronizationPoint": "",
                "Unsubscribe": "",
                "Renew": "",
            }[op]
            return web.Response(
                text=f"<Envelope><Body><{op}Response>{payload}</{op}Response></Body></Envelope>",
                content_type="application/soap+xml",
            )

        app = web.Application()
        app.router.add_post("/{path:.*}", soap)
        async with TestServer(app) as server:
            settings = SimpleNamespace(
                host=server.host,
                port=server.port,
                user="admin",
                password="example",
                https=False,
                onvif_source="",
            )
            self.assertEqual(await onvif.discover(settings), {"RuleEngine/Motion"})
            with patch.object(
                onvif, "time", SimpleNamespace(monotonic=iter([1, 45, 46]).__next__)
            ):
                async with aclosing(onvif.stream(settings)) as messages:
                    self.assertEqual(
                        await anext(messages),
                        ("RuleEngine/Motion", "motion", True, None),
                    )
                    self.assertEqual(
                        await anext(messages), ("RuleEngine/Motion", "", False)
                    )
            self.assertEqual(
                calls,
                [
                    "GetSystemDateAndTime",
                    "GetCapabilities",
                    "GetEventProperties",
                    "GetSystemDateAndTime",
                    "GetCapabilities",
                    "CreatePullPointSubscription",
                    "SetSynchronizationPoint",
                    "Renew",
                    "PullMessages",
                    "Unsubscribe",
                ],
            )
