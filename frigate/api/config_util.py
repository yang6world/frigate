"""Shared helpers for applying a freshly parsed config to the running app."""

from fastapi import FastAPI

from frigate.config import FrigateConfig
from frigate.config.camera import CameraConfig
from frigate.config.camera.updater import (
    CameraConfigUpdateEnum,
    CameraConfigUpdateTopic,
)


def publish_camera_section_updates(
    app: FastAPI, config: FrigateConfig, update_type: CameraConfigUpdateEnum
) -> None:
    """Broadcast every camera's re-resolved value for a global section.

    Global sections are folded into each camera at parse time and the camera
    copies are what workers read, so send them rather than leave a worker to
    guess which cameras were inheriting.
    """
    for camera_name, camera_config in config.cameras.items():
        settings = getattr(camera_config, update_type.name, None)

        if settings is None:
            continue

        app.config_publisher.publish_update(
            CameraConfigUpdateTopic(update_type, camera_name), settings
        )


def swap_runtime_config(app: FastAPI, config: FrigateConfig) -> None:
    """Point every long-lived collaborator at a newly parsed config object.

    Both /api/config/set and camera deletion re-parse yaml into a fresh
    FrigateConfig and must rebind the same set of references, or the API and
    the dispatcher drift onto different objects (the API reports one camera
    state while the dispatcher acts on another). Runtime toggle overrides are
    re-layered last: the swap rebuilt every camera from yaml, so without this a
    camera the user turned off would silently come back on.
    """
    # A mode change creates or removes capture workers at restart. Subsequent
    # hot updates must still describe the workers actually running.
    for name, camera in config.cameras.items():
        running = app.frigate_config.cameras.get(name)
        if isinstance(running, CameraConfig) and running.live.mode != camera.live.mode:
            config.cameras[name] = running

    app.frigate_config = config

    if app.replay_manager is not None:
        app.replay_manager.update_config(config)

    if app.config_holder is not None:
        app.config_holder.set(config)

    app.genai_manager.update_config(config)

    if app.profile_manager is not None:
        app.profile_manager.update_config(config)

    if app.stats_emitter is not None:
        app.stats_emitter.config = config
        app.stats_emitter.hardware_stats.set_config(config)

    if app.dispatcher is not None:
        app.dispatcher.config = config

        for comm in app.dispatcher.comms:
            comm.config = config

        # workers still hold the live toggle values, so correct only the
        # config object here rather than re-broadcasting every override
        app.dispatcher.reapply_runtime_state_to_config()


def _camera_event_identity(settings) -> tuple:
    return (
        settings.source,
        settings.host,
        settings.port,
        settings.https,
        settings.channel,
        settings.topic_prefix,
        settings.onvif_source,
    )


def camera_event_settings(document, events) -> dict:
    """Keep saved form values separate from the active provider and live config."""
    from frigate.config.camera.camera_events import CameraEventsConfig
    from frigate.util.config import redact_credential

    result = {}
    for name, camera in document.get("cameras", {}).items():
        saved = CameraEventsConfig.model_validate(camera.get("camera_events", {}))
        running = events.providers.get(name)
        active = events.cameras.get(name)
        ready = bool(
            active
            and saved.receives
            and _camera_event_identity(active) == _camera_event_identity(saved)
            and active.user == saved.user
            and active.password == saved.password
            and active.sdk_local == saved.sdk_local
        )
        exclude = {"autotracking": {"enabled_in_config"}}
        values = saved.model_dump(mode="json", exclude=exclude)
        current = running.model_dump(mode="json", exclude=exclude) if running else None
        if current and running.autotracking.enabled_in_config is not None:
            current["autotracking"]["enabled"] = running.autotracking.enabled_in_config
        pending = current != values
        redact_credential(values, "password")
        result[name] = {"settings": values, "pending": pending, "ready": ready}
    return result


def preserve_bindings(updates: dict, old_yaml: str) -> None:
    """Materialize legacy switches on the first Web mode change, including Off."""
    from ruamel.yaml import YAML

    from frigate.config.camera.camera_events import CameraEventsConfig
    from frigate.util.builtin import split_config_key_path

    previous = None
    for path in list(updates):
        if not path.endswith(".camera_events.mode"):
            continue
        parts = split_config_key_path(path)
        if len(parts) != 4 or parts[0] != "cameras":
            continue
        prefix = path.removesuffix("mode")
        if prefix + "bindings" in updates or prefix + "source" in updates:
            continue
        if previous is None:
            previous = YAML(typ="safe").load(old_yaml) or {}
        old = previous.get("cameras", {}).get(parts[1], {}).get("camera_events") or {}
        if (
            "mode" in old
            or "bindings" in old
            or old.get("source", "frigate") == "frigate"
        ):
            continue
        settings = CameraEventsConfig.model_validate(old)
        updates[prefix + "bindings"] = [item.model_dump() for item in settings.bindings]


def undiscovered(processor, config, old_yaml: str) -> str | None:
    """Validate new Web mappings against the running device, preserving saved YAML."""
    from ruamel.yaml import YAML, YAMLError

    from frigate.config.camera.camera_events import CameraEventsConfig

    saved = None
    for name, camera in config.cameras.items():
        settings = camera.camera_events
        if not settings.bindings:
            continue
        # A YAML save can precede a restart. Compare with the file under the
        # config lock, not the previous generation of the running provider.
        new = {(b.event, b.label) for b in settings.bindings}
        try:
            if saved is None:
                saved = (YAML(typ="safe").load(old_yaml) or {}).get("cameras", {})
            previous = CameraEventsConfig.model_validate(
                saved.get(name, {}).get("camera_events", {})
            )
        except (YAMLError, ValueError, AttributeError):
            previous = None
        identity = _camera_event_identity(settings)
        if previous and _camera_event_identity(previous) == identity:
            new.difference_update((b.event, b.label) for b in previous.bindings)
        if not new:
            continue
        active = processor.camera_events.cameras.get(name) if processor else None
        if active and _camera_event_identity(active) == identity:
            known = processor.camera_events.catalog.read(name)
            allowed = set(known["observed"]) | set(known["declared"])
            if all(event in allowed for event, _ in new):
                continue
        return f"Read the active camera's capabilities before mapping events for {name}"
    return None
