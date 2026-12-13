# Gaps in `unifi_access` (core) and `hass-unifi-access` (HACS) for the Access chain

Research for issue #4. Researched on 2026-12-13. Terms follow `GLOSSARY.md`: **Intercom**, **Access chain**, **Intercom Viewer**, **Door**, **Call target**, **Ring**.

**Verified** means read in the source code or the official docs page at the commit or date given. **Reported** means stated in a GitHub issue thread. Those threads were read through a summarising web fetch, so treat quoted wording as close but not exact. **Inferred** means my own conclusion, not stated by any source.

## Sources

| Source | Version read |
|---|---|
| `home-assistant/core` `homeassistant/components/unifi_access` | `dev` @ `8c86e45` (2026-12-13) |
| `imhotep/hass-unifi-access` `custom_components/unifi_access` + README | `main` @ `26e7c84` (2026-11-28), integration version 3.0.17 |
| `imhotep/py-unifi-access` (`unifi_access_api`) | `main` @ `b61e95b` (2026-10-11), PyPI 1.6.2 |
| home-assistant.io/integrations/unifi_access | fetched 2026-12-13 |
| GitHub issues in both repos plus `home-assistant/core` label `integration: unifi_access` | listed via the GitHub search API on 2026-12-13 |
| `alfo152/unifi-access-family-router` (third-party Intercom Ring router) | `main` @ `86567a8` (2026-12-07) |

## Answer in short

Both integrations model **Doors only**. The Intercom appears only as the source of a doorbell `ring` on the Door it is bound to. Neither one creates an HA device for the Intercom or the Intercom Viewer. Neither has a camera or stream entity, any notion of which **Call target** was selected, any way to answer, decline or end a Ring, or any visibility of Rings that go only to Intercom Viewers. The two share one client library (`py-unifi-access`), one maintainer (`@imhotep`, also a core codeowner) and the **same domain `unifi_access`**. A HACS install therefore *replaces* the core integration; the two never run side by side. Our integration needs its own domain. It must not set `connections` with the Intercom's MAC unless it intends to merge into the UniFi Protect device.

## 1. Core `unifi_access`

### Entities and actions (verified, source)

| Platform | Entity | Scope | Unique ID |
|---|---|---|---|
| `button` | Unlock | per Door | `{door_id}-unlock` |
| `binary_sensor` | Door (device class `door`, from DPS) | per Door | `{door_id}-access_door_dps` |
| `event` | Doorbell (device class `doorbell`, type `ring` only) | per Door, **created for every Door** | `{door_id}-doorbell` |
| `event` | Access (`access_granted` / `access_denied`, attrs `actor`, `authentication`, `result`, `direction`) | per Door | `{door_id}-access` |
| `image` | Door thumbnail | per Door that has a thumbnail | `{door_id}-thumbnail` |
| `select` | Door lock rule (`keep_lock`, `keep_unlock`, `custom`, `reset`, +`schedule`/`lock_early` when active) | per Door that supports lock rules | `{door_id}-lock_rule_select` |
| `sensor` | Lock rule (enum), Rule end time (timestamp), both diagnostic | same | `{door_id}-lock_rule`, `{door_id}-lock_rule_ended_time` |
| `switch` | Evacuation, Lockdown | controller-wide hub device | `{entry_id}-evacuation`, `{entry_id}-lockdown` |

Action: `unifi_access.set_lock_rule` (`device_id`, `rule`, optional `interval` of 1–480 min).

Docs page limitations (verified): "The UniFi Access API only supports unlocking individual door entities." "Each configuration entry connects to one UniFi Access controller." The page does not mention the Intercom, the Intercom Viewer or video. The doorbell entity is created for every Door, but "not every hardware combination supports ring events".

### API endpoints and WebSocket events consumed (verified)

- REST on `https://<host>:12445`: `GET /api/v1/developer/doors` (also used as the auth check), `GET|PUT …/doors/settings/emergency`, `GET|PUT …/doors/{id}/lock_rule`, `PUT …/doors/{id}/unlock`, `GET …/devices` (inside the library, for the device→door map), `GET …/system/static{path}` (thumbnail). The config flow probes `/proxy/protect/integration/v1/meta/info` on 443 to detect a Protect key entered by mistake.
- WebSocket `wss://<host>:12445/api/v1/developer/devices/notifications` with handlers for `access.data.device.location_update_v2`, `access.data.v2.location.update`, `access.data.v2.device.update`, `access.data.device.update`, `access.hw.door_bell`, `access.remote_view`, `access.logs.insights.add`, `access.logs.add`, `access.data.setting.update`. There is no polling (`update_interval=None`). A full refresh runs on reconnect.
- **Ring handling:** `access.remote_view` (the Intercom's call) is mapped to a Door through `device_id` (the Intercom MAC) via the device→door map, falling back to NFC-normalised door-name matching. It then fires `ring`. **The core integration ignores** `door_guard_ids`, `room_id`, `request_id`, `channel`, `token` and `device_type` and has no handler for `access.remote_view.change`, so it **never sees when a Ring ends**.

### Gaps for the Access chain

- No Intercom device and no Intercom Viewer device. The only devices are one per Door and one "UniFi Access" hub device. `DeviceInfo` carries no model, MAC or firmware (verified).
- No camera or stream entity. The only image is the Door thumbnail (verified).
- Ring is per Door, not per Call target. It has no end-of-Ring, no answer, decline or cancel, no Rings to Viewer-only entries, and no Intercom online or offline state (verified by absence).
- No lock entity; unlock is a `button` only. HomeKit users miss the lock (reported, hass-unifi-access #209).
- No reconfigure of options and no polling fallback (verified).

### Open core issues touching the Access chain (search, 2026-12-13)

Only one core issue is open, #193249 (UA Hub Gate DPS), and it is not about the Intercom. Relevant closed ones:

- #167698: an `access.data.v2.device.update` from a **UA-Int-Viewer** with `category: null` broke parsing. Its payload shows the Viewer *does* appear on the notifications socket, with `name`, `alias`, `id`, `device_type: "UA-Int-Viewer"`, `location_id`, `firmware`, `cap: null`. The issue was closed as stale after a fix was believed to ship in 2026.5 (reported).
- #184928 and #190357: duplicate and dropped access events. The current code de-duplicates `insights.add` and `logs.add` within 10 s (verified).
- #174923: doors unlocked on a gateway reboot because an Access-event blueprint triggered on the `unavailable`→timestamp state change. The blueprint was fixed, and a later comment reports a stale-event repeat (reported). This is a lesson for our event entities and the blueprints that use them.

## 2. HACS `hass-unifi-access` (domain `unifi_access`)

### Entities and actions (verified, source + README)

| Platform | Entity | Unique ID |
|---|---|---|
| `lock` | Door lock (unlock only; locking logs a warning) | `{door_id}` |
| `binary_sensor` | Door position | `{door_id}` |
| `binary_sensor` | Doorbell status (occupancy class; WebSocket mode only; set from start until stop) | `doorbell_{door_id}` |
| `event` | Doorbell press: `ring`, `unifi_access_doorbell_start`, `unifi_access_doorbell_stop`; attrs `door_name`, `door_id`, `type`, plus for `UA-Intercom`/`UA-G3-Intercom` also `guard_ids` and `room_id` | `{door_id}_doorbell_press` |
| `event` | Door event: `unifi_access_entry`/`_exit`/`_access`; attrs incl. `actor`, `authentication`, `method`, `result`, `reader_id`, `reader_name` | `{door_id}_access` |
| `image` | Thumbnail (WebSocket mode) | `{door_id}` |
| `select`/`number`/`sensor` | Lock rule (+`lock_now`), custom interval, rule and end time | `door_lock_rule_{door_id}`, `door_lock_rule_interval_{door_id}`, `door_lock_rule_sensor_{door_id}`, `door_lock_rule_sensor_ended_time_{door_id}` |
| `switch` | **Face Unlock**, per Door whose hub has `support_face`/`identity_face_unlock` (e.g. UA-Intercom), via device settings | `{door_id}_face_unlock` |
| `switch` | Evacuation, Lockdown (on device `(unifi_access, "unifi_access_all_doors")`) | `unifi_access_all_doors_evacuation` / `_lockdown` |
| `cover`/`button`/`number`/`select`/`switch` | UGT gate and garage extras (not Access chain) | `{door_id}_cover`, … |

Actions: `unifi_access.enable_user`, `unifi_access.disable_user`, `unifi_access.update_user_pin`. Options: polling mode (3 s, for controllers below Access 1.90) and UGT double-driveway doors.

README inaccuracy (verified): the README shows `platform: event` triggers on `unifi_access_doorbell_start` and `unifi_access_entry`, but the code never fires on the HA event bus. It only triggers entity events.

### API endpoints and WebSocket events consumed (verified)

The REST calls are the same as core's, plus `GET /api/v1/developer/devices` (hub type and face capability), `GET|PUT …/devices/{id}/settings` (access methods), `PUT …/users/{id}` and `…/users/{id}/pin_codes`. The WebSocket handlers are core's set plus `access.data.location.update` (legacy), `access.base.info`, `access.remote_view.change` (Ring end, matched by `remote_call_request_id`) and `access.data.device.remote_unlock`. `access.remote_view` is matched to a Door **by name only**; the Door is not resolved through `device_id`. `access.hw.door_bell` gets a synthetic stop after 2 s.

### Gaps for the Access chain

- Like core, there is no Intercom or Intercom Viewer device. The Door device's `model` is set to the hub type, e.g. `UA-G3-Intercom` (verified).
- No camera or stream. The README says: "Camera Feeds are currently not offered by the API and therefore NOT supported" (verified). The maintainer's answer to 2-way audio/video requests is that the API gives only thumbnails and users should use UniFi Protect (reported, #95, #14, #24, #45).
- **Call target is not resolved.** `guard_ids` (from `door_guard_ids`) identifies the *recipients* (users), not the directory entry. A G3 owner tested `room_id` in #243 and found it **changes on every call**, i.e. it is a per-Ring session id. The pressed directory entry is only available in the **system log** (`POST /api/v1/developer/system/logs`, permission `view:system_log`, event `access.remotecall.request`, target `type: "directory"`, `display_name`), and it appeared there 3–10 s after the press. The maintainer declined to add it ("not planned") because it needs an extra permission and delayed follow-up events (reported, #243). Earlier requests for directory support (#134) and Ring-per-user (#115) got "not possible currently" (reported).
- **Rings that go only to Intercom Viewers send no `access.remote_view`.** A G3 owner confirmed this in #243, and the family-router README repeats it. Neither integration sees these Rings (reported). The system log does record them, with the Intercom, the hub and the `UA-Int-Viewer` among its targets.
- No cancel, decline or answer. The maintainer said "Cancelling doorbell is not possible via official UA API" (reported, #127, #38, #37).
- No Intercom Viewer controls (ring, locate, play sound): "This not supported by the UA API" (reported, #125). No Intercom UI or settings beyond face unlock: device-specific features are "generally not exposed" (reported, #182).
- Door events rely on what the README calls an "undocumented API" and are "not 100% reliable". The README recommends Alarm Manager webhooks instead (verified, README).

### Open issues touching the Access chain

As of 2026-12-13 the open issues are #240 (UGT DPS) and #242 ("G6 Entry Doorbell fires on device update", a false Ring from a Protect doorbell bound to a Door). None is open for the Intercom itself. The relevant history is the closed issues above, plus #151: UA-G3-Intercom Rings were not detected on a Door named with an umlaut, a name-matching bug fixed in v1.3.3 (reported).

## 3. Client library (shared): `py-unifi-access`

Verified from PyPI JSON and the repo:

- **PyPI:** `py-unifi-access`, import name `unifi_access_api`, MIT, author `imhotep`, Python ≥ 3.12, "Development Status :: 4 - Beta".
- **Async:** yes, `aiohttp`. The WebSocket client uses auto-reconnect with exponential backoff from 1 s to 60 s and a 30 s heartbeat.
- **Typed:** yes. It ships `py.typed`, has the "Typing :: Typed" classifier and uses Pydantic v2 models for 13 WebSocket event types.
- **Maintained:** active. Releases run from 0.1.0 (2025-11-22) to 1.6.2 (2026-10-12), and the last commit was 2026-10-11. Core pins `==1.6.2`; HACS requires `>=1.6.1,<2.0.0`. One issue is open: #21, where `V2LocationUpdateData.device_ids` rejects `None` and drops location updates. That matters because core maps Intercom→Door from those `device_ids`.
- **Not covered by the library:** system log (`/system/logs`), webhooks, Intercom directory or Call targets, Intercom Viewer, streams. The library keeps one WebSocket per client instance and returns the existing socket if one is already running.

## 4. Device identifiers and coexistence

Verified:

- **Core devices:** `identifiers={("unifi_access", door_id)}` per Door and `{("unifi_access", config_entry_id)}` for the hub. There are **no `connections`**. The config entry `unique_id` is the console MAC (upper case, no colons) when created via `unifi_discovery`. A manually added entry has no unique_id; duplicates are prevented by matching on host.
- **HACS devices:** `identifiers={("unifi_access", door_id)}` per Door and `{("unifi_access", "unifi_access_all_doors")}` for the emergency switches. There are no `connections`. The config entry `unique_id` is the host string.
- **Same domain:** a HACS install shadows core; the maintainer said "delete the HACS integration and the core integration takes over" (reported, #204). **Inferred:** users run either one or the other, never both, so "coexist with both" in practice means coexisting with whichever one is installed.
- **UniFi Protect** (core `unifiprotect`) sets `connections={(CONNECTION_NETWORK_MAC, mac)}` on its devices (verified, `unifiprotect/entity.py`). **Inferred:** if our Intercom device sets the same MAC connection, HA's device registry will merge it into the Protect device for the G3 Intercom, if Protect lists it. The family-router README says "the G3 Intercom to appear as a camera in the official UniFi Protect integration" is "still to be confirmed on real hardware". Identifiers under our own domain, keyed by Access device id or MAC and without `connections`, keep our devices separate. Adding `connections` would be a deliberate decision to merge.
- **Discovery:** `unifi_discovery` hard-maps the Access service to the domain `unifi_access` (verified, `unifi_discovery/const.py`). A new domain gets no discovery from it.

## 5. Multiple WebSocket clients per token or controller

- **Not verified anywhere.** No issue, doc or code comment in the three repos says whether the controller accepts more than one `devices/notifications` socket, per token or per controller.
- **Indirect evidence (reported):** the family-router design has every family run "its own copy, with its own API token", each holding its own notifications WebSocket against the same console. It was "tested on a real G3 Intercom" in #243. The README does not say how many routers were connected at once during that test. Core and HACS each open one socket per config entry.
- **Inferred:** several sockets per controller with *different* tokens are likely to work. Several with the *same* token are untested. A LAN capture is the way to settle this (see the map's controller tasks).

## Open uncertainties

1. Concurrent WebSocket clients, with the same token and with different tokens (unverified).
2. Whether the G3 Intercom shows up as a camera in UniFi Protect, and so whether it gets a Protect device that a MAC `connection` would merge into (unverified).
3. Whether `door_guard_ids` always equals the Access users of the selected Call target, and how it behaves for group or apartment entries (partly reported in #243: it does not distinguish entries that ring the same recipient).
4. The latency and reliability of the system log as the source for the Call target and for Viewer-only Rings: reported as 3–10 s on one installation, with no official guarantee.
5. Whether the official API (v4.2.16 reference, cited in #243 as section 8.4 "Trigger Doorbell", plus the `access.doorbell.incoming` webhook) offers anything for Rings beyond what is listed here. The API PDF was not read for this ticket.
6. Whether #167698 (null `category` from the UA-Int-Viewer) is actually fixed in the current library: the issue was closed as stale, not confirmed.
