# How HomeKit Bridge exposes doorbells and cameras (incl. HKSV)

Research for issue #7. Researched 2026-12-13 against Home Assistant `dev`
(2027.1.0.dev, core commit
[`8c86e45`](https://github.com/home-assistant/core/tree/8c86e457eb9835052fe4a834436c46d946cb8d8e/homeassistant/components/homekit)),
the 2026.12.0 release tag, the
[HomeKit Bridge docs](https://www.home-assistant.io/integrations/homekit/)
(home-assistant.io commit `d06dd32`) and HAP-python 5.2.0 (the version HA pins in
`manifest.json`).

Source links below are shortened as `core:<file>:<line>`, meaning
`https://github.com/home-assistant/core/blob/8c86e457eb9835052fe4a834436c46d946cb8d8e/homeassistant/components/homekit/<file>#L<line>`.

## Answer

- **`event` entities with device class `doorbell` work, but only as a linked
  sensor.** HomeKit Bridge does not expose `event` entities on their own. It
  attaches one to a **camera** (or **lock**) accessory as that accessory's doorbell.
  Since **2024.8**.
- **Linking is automatic when the `event.doorbell` entity is on the same HA device as
  the camera**, or explicit via YAML `entity_config: linked_doorbell_sensor`. The UI
  options flow cannot set it.
- **One HomeKit doorbell per camera accessory.** The auto-link picks one
  `event`/`doorbell` entity per HA device. Several Call targets need several camera
  entities (one per Call target, each with its own doorbell event), and each camera
  is its own accessory-mode HomeKit instance with its own pairing. Several camera
  entities can share the same RTSPS URL.
- **HKSV is supported natively since 2026.12.0** (PR
  [#190676](https://github.com/home-assistant/core/pull/190676), merged 2026-11-13).
  Before that, HA's HomeKit Bridge had no HKSV and the realistic routes were Scrypted
  or Homebridge. Requirements: camera in accessory mode, a linked **motion** sensor,
  "Camera mode: HomeKit Secure Video" in the entry options, a home hub and iCloud+.
  **Recordings are triggered by motion only, not by the doorbell.**
- **Portrait works for HKSV recordings**: when `max_height > max_width`, HA advertises
  portrait recording sizes, including exactly 1200x1600 and 960x1280.
  For live streaming HA advertises only landscape sizes and does not scale, so a
  portrait stream is sent at its native size. Whether the Home app then shows it
  correctly is untested (see Uncertainties).
- **Codecs**: video H.264 (transcode with libx264 or hardware, or `copy` if the source
  is H.264). Live audio is Opus (transcoded by default, off unless
  `support_audio: true`). HKSV audio is AAC-LC (a silent track if audio is off).
  **No two-way audio**: HA does not turn on HAP-python's talkback.

## Findings

### 1. Doorbell events

- `linked_doorbell_sensor` accepts `binary_sensor` or `event` entities, for `camera`
  and `lock` accessories (`core:util.py:226-231`, `core:util.py:291-297`; docs
  "linked_doorbell_sensor").
- `event` is **not** in HomeKit Bridge's supported domains, so an event entity never
  becomes an accessory of its own (`core:config_flow.py:95`; docs "Supported
  integrations" table lists no `event`).
- Auto-linking: for each included entity on an HA device, HA builds a lookup
  `{(domain, device_class): entity_id}` over all entities of that device
  (`core:__init__.py:650-680`). For `camera` and `lock` it sets
  `linked_doorbell_sensor` to the `(event, doorbell)` entry
  (`core:__init__.py:164`, `core:__init__.py:1000-1004`). The lookup is a dict, so
  **only one doorbell event per device** can be auto-linked. Which one wins with two
  is undefined. Auto-linking only uses `event` entities. `binary_sensor`
  occupancy auto-linking was removed in 2024.11
  ([#127668](https://github.com/home-assistant/core/pull/127668)).
- What HomeKit gets (`core:doorbell.py:36-70`): a `Doorbell` service (made the
  primary service), a `StatelessProgrammableSwitch` and a `Speaker` service (mute
  characteristic only). Every press is sent as **single press**.
- When an event entity fires (`core:doorbell.py:100-120`): any state change of the
  event entity rings, whatever the `event_type`, unless the old state is missing or
  `unavailable` or the new state is `unknown`/`unavailable`. So a restart or the
  entity becoming available does not ring.
- The UI options flow has no linked-sensor fields; manual linking needs YAML
  `entity_config` (docs, `entity_config` keys; no `linked` field in `config_flow.py`).

Version history (checked against release tags):

| Capability | PR | First release |
| --- | --- | --- |
| Linked doorbell from `event` entity, auto-link by device | [#120834](https://github.com/home-assistant/core/pull/120834) | 2024.8.0 |
| Linked motion from `event` entity | [#121123](https://github.com/home-assistant/core/pull/121123) | 2024.8.0 |
| YAML `linked_doorbell_sensor` accepts `event.*` | [#123994](https://github.com/home-assistant/core/pull/123994) | 2024.9.0 |
| Occupancy `binary_sensor` no longer auto-linked as doorbell | [#127668](https://github.com/home-assistant/core/pull/127668) | 2024.11.0 |
| Doorbell on `lock` accessories | [#131660](https://github.com/home-assistant/core/pull/131660) | 2025.1.0 |
| Fix: camera motion events never reached HomeKit | [#190440](https://github.com/home-assistant/core/pull/190440) | 2026.12.0 |
| HomeKit Secure Video | [#190676](https://github.com/home-assistant/core/pull/190676) | 2026.12.0 |

### 2. Cameras, accessory mode, several doorbells

- Cameras and locks need accessory mode: one HomeKit instance per entity, paired
  separately (`state_needs_accessory_mode`, `core:util.py:790-793`; docs
  "Accessory mode"). Cameras are never added to a bridge from the UI
  (`NEVER_BRIDGED_DOMAINS`, `core:config_flow.py:91`). Adding a camera to a bridge via
  YAML only logs a warning, but HKSV refuses to start unless the camera is the
  standalone accessory (`core:type_cameras.py:359-368`).
- So **N HomeKit doorbells = N camera (or lock) accessories = N HomeKit instances**,
  each with its own port and pairing code. Each camera can have its own
  `linked_doorbell_sensor`. Auto-linking only works if each camera entity and its
  doorbell event share an HA device of their own.
- **Design consequence for this integration:** to get per-Call-target doorbells
  without YAML, create one HA device per Call target with one `camera` entity
  (same Intercom stream) and one `event` entity with device class `doorbell` (and, for
  HKSV, a motion `event` or `binary_sensor`). The alternative is one camera and YAML
  `entity_config` linking.
- A `lock` accessory can carry a doorbell too (since 2025.1). That gives a doorbell
  notification on a lock tile without video. It is an option for extra Call targets
  if several camera tiles are unwanted.
- Docs recommend accessory mode per camera because snapshots tie up the HomeKit
  connection (docs "HomeKit stalls or devices respond slowly with many cameras").

### 3. HomeKit Secure Video

- Native since **2026.12.0**; release notes: "HomeKit Bridge cameras can now record to
  HomeKit Secure Video. Turn it on per camera in the options, and link a motion sensor
  to it." ([2026.12 release post](https://www.home-assistant.io/blog/2026/12/02/release-202612/)).
- Turn it on in the options flow: **Camera mode = HomeKit Secure Video (H.264
  recording)** (`CONF_CAMERA_MODE = "camera_mode"`, value `secure_video`,
  `core:const.py:47`, `core:const.py:115-118`, `core:config_flow.py:571-613`).
- Requirements (docs "HomeKit Secure Video", code `core:type_cameras.py:358-382`):
  - Home hub and iCloud+.
  - Camera in accessory mode (`aid == STANDALONE_AID`).
  - A linked **motion** sensor (`binary_sensor` or `event`). Without one, HKSV is
    silently off and a warning is logged. Recording is triggered by this motion
    sensor; the doorbell plays no part in it (`core:type_cameras.py:416-420`).
  - Host networking (Docker port mapping cannot forward it): recordings use a random
    TCP port per camera that changes on every start; allow all TCP from the home hubs
    (docs "HomeKit Secure Video", "Firewall").
- Behaviour and limits (docs; `core:type_cameras.py:126-247`):
  - **No prebuffer** (`prebuffer_length_ms == 0`): the first seconds of a motion event
    are missing.
  - Each recording runs its own FFmpeg and **opens its own connection to the camera**.
  - Transcoded: H.264 at the profile and level (3.1/3.2/4.0) the hub selects, scaled
    and **padded** to the exact selected size, keyframes forced at the hub's interval,
    fragmented MP4.
  - `video_codec: copy`: recorded as is; the source must be H.264 with a keyframe
    interval of 4 s or less. Docs recommend native H.264 because transcoding can miss
    the hub's start timeout.
  - Audio: AAC-LC at the hub's sample rate. If `support_audio` is off, a silent
    `anullsrc` track is added because the hub expects audio.
  - Turning the camera off in the Home app also stops live view and snapshots.
- Recording sizes: 1920x1080, 1280x720, 1600x1200, 1440x1080, 1280x960, 1024x768
  at 30, 24 or 15 fps (highest ≤ `max_fps`). **Swapped to portrait when
  `max_height > max_width`** (`core:type_cameras.py:150-159`, `:376-382`). The
  "portrait" test case expects 1080x1920, 720x1280, **1200x1600**, 1080x1440,
  **960x1280**, 768x1024
  ([test_type_cameras.py](https://github.com/home-assistant/core/blob/8c86e457eb9835052fe4a834436c46d946cb8d8e/tests/components/homekit/test_type_cameras.py#L2137-L2148)).
  For the Intercom set `max_width: 1200`, `max_height: 1600`.
- **Before 2026.12** (or if the native support misbehaves), the realistic routes were:
  - **Scrypted** with its HomeKit plugin (HKSV with prebuffer) fed from the RTSPS
    URL. The doorbell can be wired in Scrypted, not in HA's HomeKit Bridge.
  - **Homebridge** with an HKSV-capable camera plugin.
  - Native UniFi Protect HKSV does not apply: the Intercom is an Access device.
  These routes are from general knowledge, not checked against their sources here.

### 4. Live streaming requirements

From `core:type_cameras.py:96-120`, `:250-268`, `:310-350`, `:518-640` and the docs
`entity_config` keys:

- Stream source: the camera entity's `stream_source`, or YAML `stream_source` (any
  FFmpeg input; `-i` is prepended). An `rtsps://<console>:7441/<key>` URL is a valid
  FFmpeg input.
- Video: H.264, SRTP. Default `video_codec: libx264`; `copy` if the source is already
  H.264 (lowest CPU); hardware `h264_v4l2m2m`, `h264_omx`, `h264_qsv`. Profiles
  baseline/main/high, levels 3.1/3.2/4.0.
- Advertised live sizes: a fixed **landscape** list (320x180 … 1920x1080, 1600x1200),
  filtered by `max_width`/`max_height` (default 1920x1080) and `max_fps`
  (default 30). With `max_width: 1200, max_height: 1600` the largest advertised live
  size is 1024x768.
- **Live streams are not scaled**: the FFmpeg output has no scale filter, only frame
  rate and bitrate from the HomeKit request. A 1200x1600 source goes out at 1200x1600
  (or its own size with `copy`), whatever size HomeKit asked for.
- Audio: off by default (`support_audio: false`). When on, Opus at 16 or 24 kHz,
  `audio_codec: libopus` (default, transcodes from e.g. AAC) or `copy` if the source
  is Opus.
- **No two-way audio**: HAP-python 5.2.0 supports talkback with the `talkback` option
  (`pyhap/camera.py:451-485`), but HA's camera never passes it (options at
  `core:type_cameras.py:385-391`). The doorbell's `Speaker` service only has a mute
  characteristic.
- `stream_count` (default 3) concurrent live streams.

## Uncertainties

- **Portrait live view in the Home app is untested.** HA advertises landscape sizes and
  sends the native portrait frame. Whether iOS shows it correctly (likely, as the
  decoder reads the size from the H.264 stream) or stretches it needs a device test.
  If it breaks, add a scale/pad filter to `stream_source` (e.g. `-i rtsps://… -vf …`),
  which costs a transcode.
- **Whether the home hub accepts portrait HKSV configurations** is backed by HA's tests
  only, not by a test with a real hub.
- **The Intercom stream's codec and keyframe interval are unknown here.** If it is H.264
  with keyframes ≤ 4 s, `copy` works for live view and HKSV; otherwise transcoding is
  needed. Needs an `ffprobe` of the RTSPS URL.
- **HKSV needs a motion source.** Whether the Intercom reports motion through the Access
  API is not covered here. Without it, HKSV could only record if the integration
  exposes a motion event, for example one fired on each Ring.
- **Several camera accessories of one Intercom**: with HKSV on each, every camera records
  on its own motion and opens its own connection to the console. iCloud+ camera limits
  per plan apply (from Apple's plan terms, not checked here). Likely: HKSV on one
  camera only; the other Call-target cameras only for live view and doorbell.
- 2026.12 is the first release with HKSV. Expect fixes in later patch releases
  (`dev` already has a later camera audio fix,
  [#195591](https://github.com/home-assistant/core/pull/195591); which release ships
  it was not checked).
