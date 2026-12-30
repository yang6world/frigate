"""Hikvision HTTP PTZ transport, independent of alertStream and ONVIF."""

import aiohttp
from yarl import URL

from frigate.camera_events.metadata import parse_xml

from .hikvision import (
    READS,
    capabilities,
    parse_reply,
    read_path,
    rectangle,
    zoom_target,
)


def xml(tag, fields):
    return f'<{tag} version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">{fields}</{tag}>'


def control(channel, command, speed):
    base = f"/ISAPI/PTZCtrl/channels/{channel}"
    if command.startswith("preset_") and command[7:].isdigit():
        return f"{base}/presets/{int(command[7:])}/goto", None
    if box := rectangle(command):
        fields = "".join(
            f"<{tag}><positionX>{x}</positionX><positionY>{y}</positionY></{tag}>"
            for tag, x, y in (("StartPoint", *box[:2]), ("EndPoint", *box[2:]))
        )
        return f"{base}/position3D", xml("Position3D", fields)
    value = round(speed * 100 / 7)
    if command.startswith("focus_"):
        focus = {"focus_in": -value, "focus_out": value, "focus_stop": 0}[command]
        return f"/ISAPI/System/Video/inputs/channels/{channel}/focus", xml(
            "FocusData", f"<focus>{focus}</focus>"
        )
    pan, tilt, zoom = {
        "move_up": (0, value, 0),
        "move_down": (0, -value, 0),
        "move_right": (value, 0, 0),
        "move_left": (-value, 0, 0),
        "zoom_in": (0, 0, value),
        "zoom_out": (0, 0, -value),
        "stop": (0, 0, 0),
    }[command]
    return f"{base}/continuous", xml(
        "PTZData", f"<pan>{pan}</pan><tilt>{tilt}</tilt><zoom>{zoom}</zoom>"
    )


class Isapi:
    def __init__(self, settings):
        self.settings = settings
        self.origin = URL.build(
            scheme="https" if settings.https else "http",
            host=settings.host,
            port=settings.port or None,
        )
        self.rejected = False

    async def request(self, operation):
        s = self.settings
        if operation == "capabilities":
            channel_list = await self.read("channels")
            if capabilities(b"", channel_list, s.channel) == []:
                return []
            return capabilities(await self.read(operation), channel_list, s.channel)
        if operation in READS:
            body = await self.read(operation)
            return parse_reply(operation, body) if body else None
        if target := zoom_target(operation):
            pose = await self.request("zoom_status")
            if not pose:
                return False
            pan, tilt, _ = pose
            path = f"/ISAPI/PTZCtrl/channels/{s.channel}/absolute"
            data = xml(
                "PTZData",
                f"<AbsoluteHigh><elevation>{tilt}</elevation><azimuth>{pan}</azimuth>"
                f"<absoluteZoom>{target}</absoluteZoom></AbsoluteHigh>",
            )
        else:
            path, data = control(s.channel, operation, s.ptz_speed)
        return await self._exchange("PUT", path, data)

    async def read(self, operation):
        return (
            await self._exchange("GET", read_path(self.settings.channel, operation))
            or b""
        )

    async def _exchange(self, method, path, data=None):
        if self.rejected:
            return None
        s = self.settings
        auth = aiohttp.DigestAuthMiddleware(s.user, s.password)
        async with (
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=1.5), middlewares=(auth,)
            ) as client,
            client.request(
                method,
                self.origin.with_path(path),
                data=data,
                headers={"Content-Type": "application/xml"},
                allow_redirects=False,
            ) as response,
        ):
            if response.status == 401:
                self.rejected = True
            # A 403 can mean either lowPrivilege or an unsupported operation.
            if response.status not in (200, 204) and not (
                method == "PUT" and response.status == 403
            ):
                return None
            body = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                body.extend(chunk)
                if len(body) > 262144:
                    return None
            if method == "GET":
                return bytes(body)
            if not body:
                return response.status != 403
            status = parse_xml(bytes(body))
            if status.findtext(".//{*}subStatusCode", "").strip() == "lowPrivilege":
                raise PermissionError("Camera configuration permission denied")
            return (
                response.status != 403
                and status.findtext(".//{*}statusCode", "1") == "1"
            )
