"""ONVIF event discovery and PullPoint notifications, independent of PTZ."""

import asyncio
import base64
import hashlib
import os
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta

import aiohttp
from yarl import URL

from .metadata import local_name, normalize, parse_xml, target, valid_key

SOAP = "http://www.w3.org/2003/05/soap-envelope"
ADDR = "http://www.w3.org/2005/08/addressing"
EVENT = "http://www.onvif.org/ver10/events/wsdl"
DEVICE = "http://www.onvif.org/ver10/device/wsdl"
NOTIFY = "http://docs.oasis-open.org/wsn/b-2"
WSSE = (
    "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
)
WSU = (
    "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
)
PROFILE = (
    "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0"
)
ACTIONS = {
    "GetSystemDateAndTime": (DEVICE, DEVICE + "/GetSystemDateAndTime"),
    "GetCapabilities": (DEVICE, DEVICE + "/GetCapabilities"),
    "GetEventProperties": (EVENT, EVENT + "/EventPortType/GetEventPropertiesRequest"),
    "CreatePullPointSubscription": (
        EVENT,
        EVENT + "/EventPortType/CreatePullPointSubscriptionRequest",
    ),
    "SetSynchronizationPoint": (
        EVENT,
        EVENT + "/PullPointSubscription/SetSynchronizationPointRequest",
    ),
    "PullMessages": (EVENT, EVENT + "/PullPointSubscription/PullMessagesRequest"),
    "Renew": (
        NOTIFY,
        "http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/RenewRequest",
    ),
    "Unsubscribe": (
        NOTIFY,
        "http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/UnsubscribeRequest",
    ),
}


def topics(root: ET.Element) -> set[str]:
    found = set()

    def visit(node, prefix):
        for child in node:
            name = local_name(child.tag)
            if name == "MessageDescription":
                continue
            path = prefix + name
            if not valid_key(path):
                continue
            if (
                any(
                    local_name(k) == "topic" and v in ("true", "1")
                    for k, v in child.attrib.items()
                )
                or child.find("{*}MessageDescription") is not None
            ):
                found.add(path)
            visit(child, path + "/")

    for node in root.findall(".//{*}TopicSet"):
        visit(node, "")
    return found


def object_box(node, transformation):
    """ONVIF scene coordinates use positive Y up, spanning [-1, 1]."""
    rect = node.find(".//{*}BoundingBox")
    if rect is None:
        return None
    try:
        x1, y1, x2, y2 = (
            float(rect.attrib[k]) for k in ("left", "top", "right", "bottom")
        )
        if transformation is not None:
            scale = transformation.find("{*}Scale")
            origin = transformation.find("{*}Translate")
            sx, sy = (
                float(scale.get(k, "1")) if scale is not None else 1 for k in ("x", "y")
            )
            tx, ty = (
                float(origin.get(k, "0")) if origin is not None else 0
                for k in ("x", "y")
            )
            x1, x2 = x1 * sx + tx, x2 * sx + tx
            y1, y2 = y1 * sy + ty, y2 * sy + ty
        return normalize(
            (min(x1, x2) + 1, 1 - max(y1, y2), max(x1, x2) + 1, 1 - min(y1, y2)), 2
        )
    except (ValueError, KeyError, OverflowError):
        return None


def notifications(root: ET.Element, source: str = ""):
    for notification in root.findall(".//{*}NotificationMessage"):
        topic = notification.findtext("{*}Topic", "").strip()
        rule = "/".join(local_name(part) for part in topic.split("/"))
        if not valid_key(rule):
            continue
        for message in notification.findall(".//{*}Message"):
            data = message.find("{*}Data")
            if data is None:
                continue
            sources = {
                e.get("Name", "").lower(): e.get("Value", "")
                for e in message.findall("{*}Source/{*}SimpleItem")
            }
            if source and not any(
                sources.get(k) == source
                for k in (
                    "videosourceconfigurationtoken",
                    "videosourcetoken",
                    "source",
                    "videosource",
                )
            ):
                continue
            fields = {
                e.get("Name", "").lower(): e.get("Value", "").lower()
                for e in data.findall("{*}SimpleItem")
            }
            state = next(
                (
                    fields[k]
                    for k in (
                        "ismotion",
                        "state",
                        "isactive",
                        "logicalstate",
                        "active",
                        "isinside",
                        "isdetected",
                        "value",
                        "status",
                    )
                    if k in fields
                ),
                None,
            )
            if state is None and len(fields) == 1:
                state = next(iter(fields.values()))
            if (
                state in ("false", "inactive", "0", "off", "idle")
                or message.get("PropertyOperation") == "Deleted"
            ):
                yield rule, "", False
                continue
            if state is None and message.get("PropertyOperation") == "Initialized":
                continue
            transform = data.find(".//{*}Transformation")
            emitted = False
            for obj in data.findall(".//{*}Object"):
                kind = obj.findtext(".//{*}Class/{*}Type", "") or obj.findtext(
                    ".//{*}ClassCandidate/{*}Type", ""
                )
                label = target(kind)
                if label:
                    yield rule, label, True, object_box(obj, transform)
                    emitted = True
            if emitted:
                continue
            label = next(
                (
                    target(fields[k])
                    for k in (
                        "objecttype",
                        "class",
                        "targettype",
                        "objectclass",
                        "type",
                    )
                    if k in fields
                ),
                "",
            )
            leaf = rule.split("/")[-1].lower()
            if not label:
                label = {
                    "motion": "motion",
                    "motionalarm": "motion",
                    "motiondetected": "motion",
                    "humandetection": "person",
                    "persondetected": "person",
                    "vehicledetection": "car",
                    "vehicledetected": "car",
                }.get(leaf, "")
            yield rule, label, True, object_box(data, transform)


def element(parent, namespace, name, value=None):
    child = ET.SubElement(parent, f"{{{namespace}}}{name}")
    child.text = value
    return child


class PullPoint:
    actions = ACTIONS

    def __init__(self, settings, session):
        self.settings = settings
        self.session = session
        self.base = URL.build(
            scheme="https" if settings.https else "http",
            host=settings.host,
            port=settings.port or None,
        )
        self.refs = []
        self.offset = timedelta()

    def endpoint(self, address: str) -> URL:
        # Never send credentials to a host selected by the camera.
        url = URL(address)
        if (
            (url.scheme and url.scheme not in ("http", "https"))
            or url.user is not None
            or url.fragment
            or (url.is_absolute() and url.origin() != self.base.origin())
        ):
            raise ValueError("Unexpected ONVIF service endpoint")
        if not url.path.startswith("/"):
            raise ValueError("Missing ONVIF endpoint")
        resolved = self.base.join(url)
        if resolved.origin() != self.base.origin():
            raise ValueError("Unexpected ONVIF service endpoint")
        return resolved

    async def call(self, url, operation, **args):
        namespace, action = self.actions[operation]
        envelope = ET.Element(f"{{{SOAP}}}Envelope")
        header = element(envelope, SOAP, "Header")
        element(header, ADDR, "Action", action)
        element(header, ADDR, "To", str(url))
        element(header, ADDR, "MessageID", "urn:uuid:" + str(uuid.uuid4()))
        element(element(header, ADDR, "ReplyTo"), ADDR, "Address", ADDR + "/anonymous")
        for ref in self.refs:
            ref.set(f"{{{ADDR}}}IsReferenceParameter", "true")
            header.append(ref)
        if operation != "GetSystemDateAndTime":
            self.authorize(header)
        return await self.send(url, envelope, namespace, operation, action, args)

    def authorize(self, header):
        security = element(header, WSSE, "Security")
        token = element(security, WSSE, "UsernameToken")
        nonce = os.urandom(16)
        created = (datetime.now(UTC) + self.offset).strftime("%Y-%m-%dT%H:%M:%SZ")
        digest = hashlib.sha1(
            nonce + created.encode() + self.settings.password.encode()
        ).digest()
        element(token, WSSE, "Username", self.settings.user)
        element(token, WSSE, "Password", base64.b64encode(digest).decode()).set(
            "Type", PROFILE + "#PasswordDigest"
        )
        element(token, WSSE, "Nonce", base64.b64encode(nonce).decode()).set(
            "EncodingType",
            "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary",
        )
        element(token, WSU, "Created", created)

    async def send(self, url, envelope, namespace, operation, action, args):
        body = element(element(envelope, SOAP, "Body"), namespace, operation)
        for key, value in args.items():
            element(body, namespace, key, value)
        headers = {
            "Content-Type": f'application/soap+xml; charset=utf-8; action="{action}"'
        }
        async with self.session.post(
            url,
            data=ET.tostring(envelope, encoding="utf-8"),
            headers=headers,
            allow_redirects=False,
            raise_for_status=True,
        ) as reply:
            data = bytearray()
            async for chunk in reply.content.iter_chunked(16384):
                data.extend(chunk)
                if len(data) > 1024 * 1024:
                    raise ValueError("Oversized ONVIF response")
            root = parse_xml(bytes(data))
            if root.find(".//{*}Fault") is not None:
                raise ValueError("ONVIF SOAP fault")
            return root

    async def sync_time(self):
        # Sign WS-Security messages using device time without changing either clock.
        try:
            reply = await asyncio.wait_for(
                self.call(
                    self.base.with_path("/onvif/device_service"), "GetSystemDateAndTime"
                ),
                3,
            )
            utc = reply.find(".//{*}UTCDateTime")
            if utc is not None:
                stamp = datetime(
                    *(
                        int(utc.findtext(".//{*}" + key, ""))
                        for key in ("Year", "Month", "Day", "Hour", "Minute", "Second")
                    ),
                    tzinfo=UTC,
                )
                self.offset = stamp - datetime.now(UTC)
        except (ValueError, OSError, aiohttp.ClientError, OverflowError):
            pass

    async def service(self):
        await self.sync_time()
        root = await self.call(
            self.base.with_path("/onvif/device_service"),
            "GetCapabilities",
            Category="Events",
        )
        return self.endpoint(root.findtext(".//{*}Events/{*}XAddr", ""))


def session(settings):
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20),
        middlewares=(aiohttp.DigestAuthMiddleware(settings.user, settings.password),),
    )


async def discover(settings):
    async with session(settings) as client:
        point = PullPoint(settings, client)
        return topics(await point.call(await point.service(), "GetEventProperties"))


async def stream(settings, *, ready=None, capture=None):
    async with session(settings) as client:
        point = PullPoint(settings, client)
        response = await point.call(
            await point.service(),
            "CreatePullPointSubscription",
            InitialTerminationTime="PT60S",
        )
        endpoint = point.endpoint(
            response.findtext(".//{*}SubscriptionReference/{*}Address", "")
        )
        point.refs = response.findall(
            ".//{*}SubscriptionReference/{*}ReferenceParameters/*"
        )
        renew = time.monotonic() + 35
        try:
            # Request the current property state on every new subscription.
            try:
                await point.call(endpoint, "SetSynchronizationPoint")
            except aiohttp.ClientResponseError as error:
                if error.status in (401, 403):
                    raise
            except ValueError:
                # Some cameras return ActionNotSupported for this optional call.
                pass
            if ready:
                ready()
            while True:
                if time.monotonic() >= renew:
                    await point.call(endpoint, "Renew", TerminationTime="PT60S")
                    renew = time.monotonic() + 35
                result = await point.call(
                    endpoint, "PullMessages", Timeout="PT10S", MessageLimit="32"
                )
                if capture:
                    for notification in result.findall(".//{*}NotificationMessage"):
                        capture("ONVIF", ET.tostring(notification, encoding="utf-8"))
                for item in notifications(result, settings.onvif_source):
                    yield item
                await asyncio.sleep(0.1)
        finally:
            try:
                await asyncio.wait_for(point.call(endpoint, "Unsubscribe"), 2)
            except (ValueError, OSError, aiohttp.ClientError):
                pass
