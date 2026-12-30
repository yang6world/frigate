"""Only use advertised ONVIF illuminator commands. IR-cut is an optical filter."""

from types import SimpleNamespace
from typing import ClassVar

import aiohttp
from yarl import URL

from .metadata import local_name
from .onvif import DEVICE, PullPoint, session

PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
MEDIA = "http://www.onvif.org/ver10/media/wsdl"
COMMANDS = {"tt:IRLamp|On": "infrared", "tt:IRLamp|Off": "off"}


def legacy_settings(camera):
    """Use the existing ONVIF connection when no event provider was selected."""
    cfg = camera.onvif
    if not cfg.host or not cfg.user or not cfg.password:
        return None
    try:
        url = URL(cfg.host if "://" in cfg.host else "http://" + cfg.host)
    except ValueError:
        # Optional lamp discovery must not prevent the NVR from starting.
        return None
    if url.scheme not in ("http", "https") or not url.host or url.user:
        return None
    return SimpleNamespace(
        host=url.host,
        port=url.explicit_port or cfg.port,
        https=url.scheme == "https",
        user=cfg.user,
        password=cfg.password,
        profile=cfg.profile,
        source="onvif",
    )


def advertised(root):
    result = {}
    for node in root.iter():
        values = [
            v for k, v in node.attrib.items() if local_name(k) == "AuxiliaryCommands"
        ]
        if local_name(node.tag) == "AuxiliaryCommands":
            values.append(node.text or "")
        for value in values:
            for token in value.split():
                if token in COMMANDS:
                    result[COMMANDS[token]] = token
    return result


class LampService(PullPoint):
    actions: ClassVar = {
        **PullPoint.actions,
        "GetServiceCapabilities": (DEVICE, DEVICE + "/GetServiceCapabilities"),
        "GetNodes": (PTZ, PTZ + "/GetNodes"),
        "GetProfiles": (MEDIA, MEDIA + "/GetProfiles"),
    }

    async def discover(self):
        device = self.base.with_path("/onvif/device_service")
        try:
            info = await self.call(device, "GetServiceCapabilities")
            if commands := advertised(info):
                return device, None, commands
        except (ValueError, aiohttp.ClientResponseError) as error:
            if getattr(error, "status", None) == 401:
                raise
        info = await self.call(device, "GetCapabilities", Category="All")
        addr = info.findtext(".//{*}PTZ/{*}XAddr")
        if not addr:
            return device, None, {}
        ptz = self.endpoint(addr)
        response = await self.call(ptz, "GetNodes")
        nodes = {
            node.get("token"): advertised(node)
            for node in response.findall(".//{*}PTZNode")
            if node.get("token")
        }
        if any(nodes.values()):
            media = self.endpoint(info.findtext(".//{*}Media/{*}XAddr", ""))
            profiles = await self.call(media, "GetProfiles")
            selected = getattr(self.settings, "profile", None)
            for profile in profiles.findall(".//{*}Profiles"):
                token = profile.get("token")
                if (
                    not token
                    or selected
                    and selected not in (token, profile.findtext("{*}Name"))
                ):
                    continue
                node = profile.findtext("{*}PTZConfiguration/{*}NodeToken")
                if commands := nodes.get(node):
                    return ptz, token, commands
        return device, None, {}


async def onvif_light(settings, mode=None):
    async with session(settings) as client:
        point = LampService(settings, client)
        await point.sync_time()
        target, profile, commands = await point.discover()
        if mode is None:
            return list(commands)
        if mode not in commands:
            raise ValueError("Unadvertised IR lamp command")
        namespace = PTZ if profile else DEVICE
        action = "SendAuxiliaryCommand"
        point.actions = {**point.actions, action: (namespace, namespace + "/" + action)}
        args = (
            {"ProfileToken": profile, "AuxiliaryData": commands[mode]}
            if profile
            else {"AuxiliaryCommand": commands[mode]}
        )
        await point.call(target, action, **args)
        # A SOAP acknowledgment does not report the illuminator's physical state.
        return None
