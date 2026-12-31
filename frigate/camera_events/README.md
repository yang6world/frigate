# Camera events

In **Settings > Camera configuration > Camera events**, select a mode for
each camera. Save and restart Frigate. Mode selection is local to Frigate.
There is no MQTT command or Home Assistant entity for changing the mode.

| Mode | Alarm decision | Inference |
| --- | --- | --- |
| Model | Native Frigate pipeline | Original motion, tracking and detection settings |
| Camera | Mapped camera alarms | None |
| Hybrid, high accuracy | A mapped camera alarm **or** a model match starts an event | Local motion or a camera alarm requests a scan |
| Hybrid, assisted | Mapped camera alarms only | One scan of the alarm frame if a target box is missing |
| Off | No camera or local video detection events | None |

The live view and Home Assistant detection switch (`detect/set`) controls
automatic detection in Model, Camera and Hybrid modes. Set `detect.enabled`
to true to enable detection at startup. Switching off ends active camera
alarms and keeps subscriptions connected. Off mode locks the switch off.
Manual API events are independent of the detection switch. API person
events publish a retained JPEG on `<prefix>/<camera>/person/snapshot`
when MQTT snapshots are enabled and no zones are required.

Keep the detect stream for preview and snapshots. None of these choices
disables FFmpeg, live view, recording, or separately enabled HCNetSDK controls.
Recordings still depend on the configured recording policies. In Off mode
there are no video detections to retain, so use continuous recording if needed.

Camera and Off mode forward decoded frames directly to the frame consumer.
They skip per-camera motion analysis, tracking workers and detector buffers.
Frigate still starts the shared detector processes for the installation.

## On-demand live viewing

For a camera that should only connect while someone watches, choose **Live
playback > Stream mode > On demand** in the camera settings and restart
Frigate. The default is `continuous`. Use a dedicated go2rtc stream. When
the stream name matches the camera name, this is sufficient:

```yaml
go2rtc:
  streams:
    robot: rtsp://robot.example/stream
cameras:
  robot:
    live:
      mode: on_demand
```

For a different stream name, set `live.streams`, for example
`streams: {HD: robot_main}`. Existing FFmpeg inputs may stay in YAML.
On-demand mode skips capture, recording, detection, camera event providers,
background previews and Birdseye. The dashboard and latest-image API show
a placeholder. Opening the live view uses go2rtc via MSE or WebRTC.

Update the Frigate Home Assistant integration as well so it accepts idle
cameras at zero FPS and skips background speaker probes. Playing audio
through the HA speaker can start video. The integration checks for a native
go2rtc backchannel at playback time and closes its session when playback
ends. HCNetSDK talk requires continuous mode. Leave go2rtc and Home
Assistant stream preloading off. A live dashboard card, another camera
using the same stream, or an external RTSP player counts as a viewer.
go2rtc releases the source once all clients disconnect.

## PTZ using a single provider

Select the camera provider in Camera events, enable PTZ and restart. Keep
`mode` explicit. Model mode uses the connection only for controls. Camera
and hybrid modes also receive alarms. Existing source-only YAML continues
to use camera detection. Keep the camera's existing FFmpeg inputs.

```yaml
camera_events:
  mode: model
  source: hikvision
  host: "{FRIGATE_PTZ_HOST}"
  user: "{FRIGATE_PTZ_USER}"
  password: "{FRIGATE_PTZ_PASSWORD}"
  channel: 1
  ptz: true
  ptz_speed: 4
  autotracking:
    enabled: false
    required_zones: [driveway]
    return_preset: home
    timeout: 10
```

- Use `hikvision` for ISAPI, `hcnetsdk` for Hikvision or EZVIZ devices,
  or `onvif` for ONVIF. ISAPI and HCNetSDK work without an ONVIF login.
  Both SDK login methods share one isolated process, including XML queries.
  For HCNetSDK, set `ptz_speed: 0` to use the device default. Speeds 1–7
  use the speed-specific command. ISAPI accepts 1–7 only.
  ONVIF event connections read the camera UTC time for authentication
  when available. Neither the device clock nor the host clock is changed.
- Live controls and the existing MQTT PTZ topic accept direction, stop,
  zoom, focus, preset names or numbers, and normalized relative moves.
  Supported controls depend on camera capabilities. Use `ptz_zoom` or
  `ptz_focus` to expose missing lens controls on known compatible cameras.
  Continuous native commands have a two-second stop timer.
  A missing or disabled PTZ channel hides its controls. If the device cannot
  report its capabilities, enabling PTZ keeps the manual direction controls.
- In the add-camera wizard, choose ISAPI or HCNetSDK and the video input
  channel to query streams and PTZ support. For EZVIZ local login, enter
  the verification code as the password. Test the RTSP candidates before
  saving. Probing a new SDK device uses a temporary isolated login without
  arming or moving it. Configure runtime controls under `camera_events` as
  shown above. Native devices use channel numbers instead of ONVIF profiles.
- For native autotracking, set model mode, enable detection, configure a
  real zone, select an existing return preset or use an empty string to
  skip returning. Only enable tracking on a camera with 3D positioning and
  motion feedback. Position-only feedback requires valid changing pan/tilt
  measurements. Missing feedback disables tracking. Leave `zooming: disabled`
  for pan and tilt only. Both `absolute` and `relative` require an absolute
  lens range and measured zoom position. Relative zoom uses the 3D selection
  rectangle. Continuous zoom speed limits cannot establish a lens range.
  Camera and hybrid alarms do not supply the continuous tracked objects
  needed by Frigate's tracker.
  Enabling calibration will physically move the camera on startup.

## Supplement light

Admin users can change the supplement light from the live camera toolbar.
Configure a provider and its credentials or Yi topic prefix under
`camera_events`. Discovery also runs in model mode without PTZ. A camera
using only the original ONVIF connection can advertise an IR lamp too.

- ISAPI and HCNetSDK use the selected input's `supplementLight` capabilities.
  Modes are `infrared`, `white`, `smart` and `off` when advertised. The login
  must have remote parameter configuration permission to change the mode.
- ONVIF exposes explicit `tt:IRLamp|On` and `tt:IRLamp|Off` auxiliary commands.
  The current mode remains unknown without feedback. IR-cut filter settings
  control a different function.
- Yi MQTT requires protocol 1 and the `ir` control. Only `infrared` and `off`
  are selectable. The camera reports night vision settings, which may not
  reflect the physical lamp. An existing AUTO setting remains untouched.

The Home Assistant integration creates a select entity on each supported
camera. Publish one advertised mode to `<prefix>/<camera>/light/set`
without retention. The retained JSON topic `<prefix>/<camera>/light/state`
contains `options`, `mode`, `available`, `pending`, `failed` and `error`. State
changes use device feedback. The web role check applies to WebSocket
commands. Restrict MQTT command access with broker permissions.

## Discover and map events

1. In the Web settings, choose **Camera** or **Hybrid** and enter the provider connection settings.
   For a new device, save and restart without mappings. To change devices,
   remove the old mappings first. Discovery uses the running connection.
2. Select **Read capabilities**. The admin endpoint returns only advertised
   and observed signals and the available destination labels. It does not
   accept credentials, endpoints, or arbitrary topics from the browser.
   If a device omits a known capability, trigger it on the device and refresh.
3. Select an event and a Frigate label, then select **Map**. Repeat as needed.
   Map `motion` to both `motion` and `person` to preserve motion and also
   trigger a person alarm without adding a custom entity or a sub-label.
   A broad rule like `linedetection` matches every crossing. Prefer a classified
   key like `linedetection:car` for vehicles only, or `car` across all rules.
4. Save and restart. Web changes require a discovered event on that device.
   Existing mappings survive offline restarts. Capability observations are
   in memory and repopulate after restart. A mapping never generates an alarm
   without a matching report. Old source-only YAML with `motion`, `person`
   and `motion_as_person` is translated in memory. Explicit modes use
   `bindings` instead of those switches.

The YAML editor accepts mappings before the provider starts. It validates
the protocol and fields without checking the running camera's event list.
An unsupported event will never match. Keep your FFmpeg and go2rtc
configuration. Use Frigate secrets for the passwords.

```yaml
cameras:
  jiangjun:
    camera_events:
      mode: hybrid
      hybrid: precision
      inference_interval: 1
      source: hikvision
      host: 192.0.2.10
      user: admin
      password: "{FRIGATE_JIANGJUN_PASSWORD}"
      channel: 1
      timeout: 10
      bindings:
        - {event: person, label: person}
        - {event: car, label: car}
  entrance:
    camera_events:
      mode: hybrid
      hybrid: assist
      source: hcnetsdk
      host: 192.0.2.11
      sdk_local: true
      password: "{FRIGATE_H6C_VERIFICATION_CODE}"
      ptz: true
      ptz_speed: 0
      talk: true
      bindings:
        - {event: motion, label: motion}
        - {event: motion, label: person}
  living_room:
    camera_events:
      mode: camera
      source: yi_mqtt
      topic_prefix: yi12cn/camera
      bindings:
        - {event: motion, label: motion}
  driveway:
    camera_events:
      mode: camera
      source: onvif
      host: 192.0.2.12
      user: admin
      password: "{FRIGATE_DRIVEWAY_PASSWORD}"
      bindings:
        - {event: RuleEngine/CellMotionDetector/Motion, label: motion}
  porch:
    camera_events:
      mode: model
  garage:
    camera_events:
      mode: "off"
```

### Providers

- **Hikvision** uses HTTP Digest for ISAPI trigger and smart capabilities
  and the multipart alert stream. Port 0 selects 80 or 443 with HTTPS.
  Enable rule uploads on the camera and match the video input channel.
  Unclassified area and line alarms do not imply a person or vehicle.
- **HCNetSDK** queries alarm and smart capabilities on the shared SDK login.
  If motion is missing, it checks the channel's V40 and then V30 picture
  configuration for enabled motion detection. This can discover `motion`
  before the first alarm without implying person detection.
  V41 arming requests V40 motion classification. The worker also accepts
  positive people counts and ISAPI alarm payloads. Firmware may provide only
  motion. Check the observed targets before relying on camera classification.
- **Yi MQTT v0.4** uses the existing Frigate broker. Allow reads of
  `availability`, `capabilities/state`, and `motion_alert/state` under
  a unique prefix. Only effective motion on a supported, online device is
  actionable. A retained ON is evaluated on receipt. Offline history is unavailable.
- **ONVIF** uses the device service, GetEventProperties and a renewable
  PullPoint subscription with WS-Security. Service addresses must use the
  configured origin. Set `onvif_source` for a specific video source token.
  Classification and bounding boxes are read when included in notifications.
  Separate RTSP analytics metadata tracks are not consumed.
- **Timeout** expires each rule independently after the configured number of
  seconds. An explicit OFF closes that rule. Yi ON expires on OFF, after
  the disconnect grace period or at `max_on_seconds` (default 300), whichever
  comes first. A retained ON cannot reopen a timed-out alarm until a new live
  ON or OFF arrives. This guard is in memory and resets on restart.
- **Recovery** resubscribes after transport loss and republishes current
  motion and occupancy without recreating active events. ONVIF also requests
  synchronization where supported. Events missed while offline cannot
  always be recovered. Correct rejected credentials before restarting.

### HCNetSDK alarms

Use `source: hcnetsdk` in camera or hybrid mode.
Trigger a rule and refresh the observed events before mapping it. Existing
`person`, `sdk_person` and `motion` bindings keep their meanings. To include
all binary motion classes in the motion sensor, use this mapping:

```yaml
bindings:
  - {event: sdk_motion_any, label: motion}
  - {event: person, label: person}
  - {event: car, label: car}
```

| Report | Example mapping keys |
| --- | --- |
| Binary motion | `sdk_motion`, `sdk_person`, `sdk_car`, `sdk_animal`, `sdk_motion_any` |
| Region occupancy | `sdk_people`, also matched by legacy `sdk_person` and `person` |
| Behavior analysis | `linedetection`, `linedetection-2`, `fielddetection`, `regionentrance`, `regionexiting`, `loitering`, `falldown` |
| Auxiliary and audio | `pir`, `wirelessalarm`, `callhelp`, `audioloss`, `audiosurge`, `audiodrop` |
| Basic and device alarms | `alarminput`, `videoloss`, `tamperdetection`, `scenechangedetection`, `defocus`, `vandalproof`, `facedetection` |

A binary behavior rule uses its reported numeric ID, including zero.
A broad binding matches each ID. Only explicit targets provide class keys.
No identity, face image, plate text or person count is stored. The worker
requests separate SDK picture delivery and ignores attachments. It also
accepts direct XML/JSON. Input filtering uses available channel numbers.
Device-wide alarms and reports without a channel cannot distinguish NVR inputs.

- Active SDK text reports renew their rule. An explicit inactive, stop,
  end, off or cleared report releases it immediately. A class-specific
  clear leaves other classes active. A smart rule clear missing its ID
  can release a numbered rule only when unambiguous.
- An empty eight-region people report releases occupancy immediately.
  Binary motion and region occupancy hold independent references, even if
  both map to person. An unnumbered VMD clear also releases corresponding
  binary motion. The last reference ends the Frigate event.
- Each binary motion report refreshes the camera's existing `timeout`
  (10 seconds by default). Without an explicit end, the timeout runs from
  the last report, regardless of the reporting interval.

### Inspect incoming events

As an administrator, open camera event settings for a running provider,
then start event capture. The most recent 50 records per camera stay in
memory for up to ten minutes. Closing the dialog leaves capture running.
Clear empties the list. Stop discards the records and ends capture.
The view shows redacted XML, JSON, Yi state messages and decoded SDK alarm
codes. Unknown binary commands show only diagnostic metadata such as the
command number and buffer length. Binary buffers, images and audio are excluded. Inspect any
remaining device-specific identifiers before sharing diagnostics.

### Hybrid behavior

High accuracy runs a single full-frame model pass per request, filtered by
`objects.track` plus mapped object labels and the configured object filters.
`inference_interval` limits scans during continuous motion. Local motion
alone requests a scan without announcing a second camera motion alarm.
There is one active event per camera and label, with independent camera and
model deadlines. Occupancy is binary per label. It cannot count individuals.

Valid camera coordinates take priority. When a model box is needed, the
snapshot waits up to one second for the same frame. A missing, late or
unrelated match leaves the full image unannotated. Assisted inference never
changes the label, starts another alarm or cancels the camera alarm. Scans
share Frigate's existing detector pool. No second model is loaded.

## HCNetSDK packages

Docker copies only `docker/hcnetsdk/<TARGETARCH>/` into the image. The
worker selects the matching directory automatically. Both builds use the
same camera settings. 32-bit ARM is unsupported.

Both packages use HCNetSDK 6.1.11.30, build 2026-08-05. Copy the entire
`lib/` tree from the matching distribution when updating it.

| Linux architecture | Distribution |
| --- | --- |
| amd64 (x86-64) | `HCNetSDKV6.1.11.30_build20260805_linux64_20261209134546.zip` |
| arm64 (AArch64) | `HCNetSDKV6.1.11.30_build20260805_ArmLinux64_20261209134505.zip` |

Keep the ARM64 OpenAL runtime dependencies in the image. The worker sets
its own library search path for the bundled OpenSSL and audio libraries.
Frigate and FFmpeg keep their system libraries.

## Shared SDK worker

Frigate starts one worker if any enabled camera uses SDK alarms, PTZ or
talk. The worker configures four asynchronous I/O threads for the whole
SDK and initializes it once. The parent allows 60 seconds for startup.

Each camera has its own login, alarm channel when enabled, control loop,
and speaker session. Callbacks identify the camera by the SDK login ID.
The worker drops alarms with missing, invalid or unknown login IDs.
Commands carry a separate route number that expires with the login.

A camera connection failure retries only that camera, with a delay of
2 to 60 seconds. A rejected login stays disabled until Frigate restarts.
A worker crash interrupts all SDK cameras. Frigate discards the old
control routes and restarts the worker with the remaining cameras.
Microphone sessions must be started again after a disconnect.

## HCNetSDK login and live controls

Set `source: hcnetsdk` for both login methods, including in model mode.
Update older configurations manually before starting Frigate. The former
EZVIZ provider and its dedicated control keys are no longer accepted.

For a CS-H6c using [EZVIZ LAN login](https://blog.vikazhou.com/2026/10/13/ezviz-camera-backup-rtsp-to-hcnetsdk/),
set `sdk_local: true` and provide the original verification code as the
password. The SDK process derives the local credential in memory and uses
V30 login with EZ_LOCAL_USER. For devices using direct SDK credentials,
leave `sdk_local` off and set the SDK username and password. The worker
uses only the configured method.

Enable `ptz` and `talk` separately. Keep the host, port and login
when switching to `mode: model` to use the same controls alongside model
detection. The controls use HCNetSDK, with no ONVIF configuration or bridge.
Remove any old ONVIF bridge entry and the separate go2rtc backchannel URL
when retiring the bridge. Keep the original video and audio stream.

- The live direction buttons and the camera's MQTT PTZ topic support
  MOVE_LEFT, MOVE_RIGHT, MOVE_UP, MOVE_DOWN, and STOP. Each move stops
  after two seconds if a STOP command is lost. Presets and zoom depend on the device.
- Open the Frigate live camera over HTTPS and allow microphone access.
  Live playback supplies the camera sound. An authorized, camera-scoped
  WebSocket carries microphone audio to the same SDK worker. Only one
  speaker session runs per camera. Microphone data never goes to MQTT.
  Frigate's FFmpeg encodes mono AAC (8 or 16 kHz, ADTS) or G.711 (8 kHz)
  according to the SDK audio query. Firmware compatibility must be checked
  before relying on speaker output.
- With `source: hcnetsdk` and `talk: true`, restarting Frigate also adds an
  audio-only go2rtc producer to the camera's primary stream. Use an existing
  go2rtc stream named after the camera or the first entry in `live.streams`.
  Streams shared between cameras are skipped to avoid ambiguous routing.
  The generated source accepts WebRTC PCMA at 8 kHz. FFmpeg converts it to
  16 kHz PCM and sends it over a local Unix socket to the same speaker
  session. The original Frigate microphone continues to work directly.
  No additional port, arbitrary exec permission or SDK login is required.
  Restrict access to go2rtc and the restream ports to trusted clients.
  Home Assistant must be able to reach the advertised WebRTC candidates.

## Recording and Home Assistant

Camera alarms can arrive while video is unavailable. They do not create synthetic
zones, paths or confidence values. An event with no video frame has no image.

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

Camera and hybrid modes use `all` for alert and detection retention at runtime so that
recordings overlapping reviews and their pre/post buffers survive without local
motion boxes. This also affects other reviews on the same camera. Recording
enablement, retention days and continuous recording remain under your control.
Review cutoff times can keep a review open after an individual alarm ends.

With the default MQTT prefix, check the following in Home Assistant.

| Topic | Expected behavior |
| --- | --- |
| `frigate/entrance/motion` | ON and OFF for a motion alarm |
| `frigate/entrance/motion/state` | In camera, hybrid and off modes, ON only during high-accuracy hybrid detection with detection enabled |
| `frigate/entrance/ptz_autotracker/state` | Native tracking reports OFF on failure. Send ON to `ptz_autotracker/set` to retry after recovery |
| `frigate/entrance/person` and `frigate/entrance/person/active` | Binary occupancy, 1 or 0 |
| `frigate/entrance/person/snapshot` | Retained full-frame JPEG at the start of each person alarm, including motion converted to person |
| `frigate/driveway/car` and `frigate/driveway/car/active` | Vehicle occupancy for a camera mapped to car |
| `frigate/driveway/car/snapshot` | Latest vehicle JPEG when mapped to car |
| `frigate/events` | One new/end pair per alarm, with a stable `after.id`, `after.label` and `after.source` |
| `frigate/reviews` | Review new/update/end with associated event IDs, when recording and review are enabled |

On a new camera event, `before` has no media. The `after.snapshot` value
contains the image frame time or is null when no image was saved. The end
message retains the original image time and updates the event end time.

Object snapshots use the same frame as the event image. MQTT can draw
a valid camera or model box when `bounding_box` is enabled. They respect
the camera's MQTT `height` and `quality`. Both global and camera MQTT must be
enabled. Leave `mqtt.required_zones` empty for these snapshots because camera
alarms have no location. Motion alone and repeated reports during an active
alarm do not replace the retained image.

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
   and the validation, credential and route hooks in `api/app.py`, `api/config_util.py` and `api/camera.py`.
2. Check MQTT reconnects in `comms/mqtt.py`, runtime toggles in
   `comms/dispatcher.py` and the per-frame bypass in `video/detect.py`.
3. Check the manual event payload in `track/object_processing.py` and the
   new/update/end review publications in `review/maintainer.py`. Verify the detector queue wiring in `app.py`.
4. Verify the settings page and section registrations, locale keys and
   `use-camera-activity.ts`. Regenerate English config translations with
   `python3 generate_config_translations.py` from the repository root.
5. Check camera-scoped authorization in `comms/ws.py`, PTZ and snapshot
   routes in `api/media.py`, and the live view hooks in `LiveCameraView.tsx`.
6. Check the architecture-specific copy in `docker/main/Dockerfile` and
   the ARM64 OpenAL dependency in `docker/main/install_deps.sh`.
7. Run the following in the Frigate development environment on Linux
   amd64 and arm64. No physical cameras are used by these tests.

```sh
python3 -u -m unittest discover -s frigate/test -p 'test_camera_events*.py'
python3 -u -m unittest frigate.test.test_mqtt_topic_registration frigate.test.test_review_manual_event_severity frigate.test.test_dispatcher_runtime_state
cd web && npm run build
```
