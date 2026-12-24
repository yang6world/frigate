# Camera events

Open **Settings > Camera configuration > Camera events**, select a camera,
then select a source. Save and restart Frigate. Source changes apply to the
whole camera. Select **Frigate detection** to use the original `detect`,
`motion`, and `objects` settings again. Existing cameras default to Frigate.

## Configuration

Merge the relevant section into each existing camera. Keep its FFmpeg inputs
and go2rtc settings. Replace the example hosts and supply the password variables
through Frigate's environment or secrets. These snippets only show the additions.

```yaml
cameras:
  jiangjun:
    camera_events:
      source: hikvision
      host: 192.0.2.10
      user: admin
      password: "{FRIGATE_JIANGJUN_PASSWORD}"
      channel: 1
      motion: true
      person: true
      timeout: 10
  entrance:
    camera_events:
      source: ezviz
      host: 192.0.2.11
      ezviz_local: true
      password: "{FRIGATE_H6C_VERIFICATION_CODE}"
      ezviz_ptz: true
      ezviz_talk: true
      motion: true
      person: false
      motion_as_person: true
      port: 8000
      timeout: 10
  living_room:
    camera_events:
      source: yi_mqtt
      topic_prefix: yi12cn/camera
      motion_as_person: true
  driveway:
    camera_events:
      source: frigate
```

- **Hikvision** uses Digest authentication on
  `/ISAPI/Event/notification/alertStream`. Port 0 selects 80 or 443 with
  `https: true`. HTTPS requires a trusted certificate. Enable the appropriate
  rules and alarm uploads on the device. Match the video input channel.
  Ordinary VMD reports produce motion. Explicit human events and supported
  smart events with a human target produce person. A line crossing or
  intrusion without a human target cannot establish occupancy. Motion defaults
  to on and person to off. For person only, set motion to false and person to
  true. Check the actual firmware payloads on DS-2CD3346SWDP1-LT,
  DS-2DC2C40MY-DE(F0) and DS-2CD5865F-IZS during commissioning.
- **EZVIZ CS-H6c** uses private SDK login and V41 arming. Alarm type 3
  indicates motion. The SDK supplied in `sdk/` is copied from
  `ezviz-ptz/HCNetSDKCom/lib` for Linux x86-64. The existing Docker build
  copies this package into the Frigate image. Each camera has a private
  child process to isolate native callbacks. No listener port or external
  bridge is needed. Keep the complete directory layout when updating it.
- **Yi MQTT v0.4** uses the existing Frigate broker. Use a separate prefix
  for every device. Permit read access to `availability`, `capabilities/state`
  and `motion_alert/state` below that prefix. The effective alarm alone
  opens and closes motion events. Retained online, supported capabilities
  and ON together establish an alarm at receipt time. A retained snapshot
  cannot prove freshness. Offline history is unavailable.
- **Motion as person** is opt-in for EZVIZ and Yi. Keep `motion: true`,
  set `person: false` and enable `motion_as_person`. Each motion interval
  produces a normal motion event and a normal person event with separate IDs.
  The person label has no conversion tag or sub-label. The original motion
  ON/OFF and binary person occupancy topics remain unchanged. Any motion,
  including lighting changes, can set person occupancy. No additional Home
  Assistant entities are required. Overlapping events can share a review.
- **EZVIZ person alarms** depend on the device and firmware. To use them,
  disable conversion and enable `person`. The worker requests V40 alarms
  and accepts human targets, positive people counts, and explicit human
  messages from the SDK's ISAPI callback. Set `motion: false` for human
  alarms only. If the camera only reports motion, turn person off and use
  motion or motion conversion. There is no automatic fallback.
- **Timeout** is measured in seconds from the last ISAPI or SDK report.
  An explicit inactive report closes the corresponding rule immediately.
  Yi ON stays active until OFF or until the disconnect grace period expires.
  Network interruptions trigger reconnection without local inference.
  After login rejection, correct the credentials and restart.

## EZVIZ login and live controls

For a CS-H6c using [EZVIZ LAN login](https://blog.vikazhou.com/2026/10/13/ezviz-camera-backup-rtsp-to-hcnetsdk/),
set `ezviz_local: true` and provide the original verification code as the
password. The SDK process derives the local credential in memory and uses
V30 login with EZ_LOCAL_USER. For devices using direct SDK credentials,
leave `ezviz_local` off and set the SDK username and password. The worker
uses only the configured method.

Enable `ezviz_ptz` and `ezviz_talk` separately. Keep the host, port and login
when switching to `source: frigate` to use the same controls alongside model
detection. The controls use HCNetSDK, with no ONVIF configuration or bridge.
Remove any old ONVIF bridge entry and the separate go2rtc backchannel URL
when retiring the bridge. Keep the original video and audio stream.

- The live direction buttons and the camera's MQTT PTZ topic support
  MOVE_LEFT, MOVE_RIGHT, MOVE_UP, MOVE_DOWN, and STOP. Each move stops
  after two seconds if a STOP command is lost. No presets or zoom are advertised.
- Open the Frigate live camera over HTTPS and allow microphone access.
  Live playback supplies the camera sound. An authorized, camera-scoped
  WebSocket carries microphone audio to the same SDK worker. Only one
  speaker session runs per camera. Microphone data never goes to MQTT.
  Frigate's FFmpeg encodes mono AAC (8 or 16 kHz, ADTS) or G.711 (8 kHz)
  according to the SDK audio query. Firmware compatibility must be checked
  before relying on speaker output. This path is specific to Frigate's web UI.

## Recording and Home Assistant

Keep the detect stream for frames and snapshots. Camera reporting skips local
pixel motion analysis and model inference. There are no generated boxes,
zone assignments, tracking paths or numerical model scores. A camera alarm
can still arrive while video is unavailable.

Enable recording and a record input for review and playback. Review uses
Frigate's manual-event label rules. For example, to put person in Alerts and
motion in Detections, configure the following on that camera. Add any other
labels you still need to the lists.

```yaml
record:
  enabled: true
review:
  alerts:
    labels: [person]
  detections:
    labels: [motion]
```

Camera mode uses `all` for alert and detection retention at runtime so that
recordings overlapping reviews and their pre/post buffers survive without local
motion boxes. This also affects other reviews on the same camera. Recording
enablement, retention days and continuous recording remain under your control.
Review cutoff times can keep a review open after an individual alarm ends.

With the default MQTT prefix, check the following in Home Assistant.

| Topic | Expected behavior |
| --- | --- |
| `frigate/entrance/motion` | ON and OFF for a motion alarm |
| `frigate/entrance/person` and `frigate/entrance/person/active` | Binary occupancy, 1 or 0 |
| `frigate/events` | One new/end pair per alarm, with a stable `after.id`, `after.label` and `after.source` |
| `frigate/reviews` | Review new/update/end with associated event IDs, when recording and review are enabled |

For a given automation choose one trigger topic to avoid duplicate notifications.
The separate `motion/state` and `detect/state` switches refer to local analysis.
No HA integration changes are required. Substitute your configured MQTT
topic prefix for `frigate`. The Events API and Explore use the alarm's full
frame and thumbnail. No image is fabricated if the detect stream has not
provided a frame yet.

## Upstream sync checklist

Keep protocol code here, the configuration model in
`config/camera/camera_events.py` and the form under
`web/src/components/config-form/section-configs/camera_events/`.

1. Check the configuration hooks in `config/camera/camera.py`, `config/config.py`
   and password redaction in `api/app.py`.
2. Check MQTT reconnects in `comms/mqtt.py`, runtime toggles in
   `comms/dispatcher.py` and the per-frame bypass in `video/detect.py`.
3. Check the manual event payload in `track/object_processing.py` and the
   new/update/end review publications in `review/maintainer.py`.
4. Verify the settings page and section registrations, locale keys and
   `use-camera-activity.ts`. Regenerate English config translations with
   `python3 generate_config_translations.py` from the repository root.
5. Check camera-scoped authorization in `comms/ws.py`, PTZ and snapshot
   routes in `api/media.py`, and the live view hooks in `LiveCameraView.tsx`.
6. Run the following in the Frigate development environment. The SDK load
   test requires Linux x86-64. No physical cameras are used by these tests.

```sh
python3 -u -m unittest discover -s frigate/test -p 'test_camera_events*.py'
python3 -u -m unittest frigate.test.test_mqtt_topic_registration frigate.test.test_review_manual_event_severity frigate.test.test_dispatcher_runtime_state
cd web && npm run build
```
