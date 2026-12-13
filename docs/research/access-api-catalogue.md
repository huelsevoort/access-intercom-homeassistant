# Catalogue of the official UniFi Access developer API for the Access chain

Research for issue #3. Researched 2026-12-13. Terms (**Intercom**, **Access chain**, **Intercom Viewer**, **Door**, **Call target**, **Ring**) are used as defined in `GLOSSARY.md`.

## Answer in brief

- The public API (HTTPS port 12445, `Authorization: Bearer <token>`, base `/api/v1/developer/`) has about 110 REST operations. About 15 of them matter for the Access chain: Doors, lock rules, emergency, devices, access-method settings, Trigger Doorbell, system logs and static resources, and webhooks.
- The PDF documents only **3 WebSocket events**: `access.remote_view`, `access.remote_view.change` and `access.data.device.remote_unlock`. It lists **11 webhook events**. Existing clients also handle about 10 **undocumented** WebSocket events, such as `access.data.v2.location.update` and `access.logs.insights.add`.
- **A Ring does not carry its Call target.** The `access.remote_view` WebSocket event has `room_id` and `door_guard_ids`:
  - `room_id` is a new per-call session ID on every Ring (`WR-<intercom MAC>-<random>`).
  - `door_guard_ids` appears to list the *recipients*, not the directory entry.
  - The webhook `access.doorbell.incoming` has neither field.
- The only source for the called Call target found so far is the **system log**. It records an `access.remotecall.request` entry whose `target[]` holds `{type: "directory", id: <uuid>, display_name: <entry name>}`. That entry shows up about 3–10 s after the Ring.
- **A Ring to a Call target that only rings Intercom Viewers sends no `access.remote_view` at all.** It shows up only in the system log.
- **Capture/thumbnail.** There is no capture ID in Ring events. Door payloads carry a `door_thumbnail` path (`/preview/...jpg`), which can be fetched via `GET /api/v1/developer/system/static/<path>`. System-log entries can carry an `activities_resource` target, which resolves to a video and thumbnail.
- **No camera or stream endpoint** exists anywhere in the public Access API. Intercom video (RTSPS) is outside it.
- **No Intercom Viewer endpoint** exists. Viewers can only appear as devices in `GET /devices`, but no source shows that they actually do.

## Sources and trust levels

| Tag | Source | Trust |
|---|---|---|
| **[PDF]** | Ubiquiti "UniFi Access API Documentation", latest change-log entry **v4.0.10** (194 pages). This is the copy mirrored at `https://github.com/YuDefine/unifi-access-api-openapi/raw/main/docs/unifi-access-api-original.pdf` (repo HEAD `426e948`, 2026-03-27). I ran it through `pdftotext` and read it directly. | Primary (vendor), but an **older version** than current controllers ship. |
| **[OAS]** | Community OpenAPI 3.1 conversion of that PDF: `https://unifi-access-api-openapi.pages.dev/` (`openapi.yaml`, `public/openapi.json`, `docs/unifi-access-api.md`). | Secondary. Used only for the endpoint index; every payload claim below was checked against [PDF]. Where it adds "verified against live API" notes, they are marked as such. |
| **[LIB]** | `py-unifi-access` 1.6.2 (PyPI sdist/wheel, `unifi_access_api/`), the library used by both HA core `unifi_access` and `hass-unifi-access`. | Primary for *observed* (undocumented) event shapes, since the models were written from live payloads. |
| **[CORE]** | `home-assistant/core` `homeassistant/components/unifi_access` (dev @ `8c86e45`, 2026-12-13), `py-unifi-access==1.6.2`, quality scale platinum. | Primary (code). |
| **[HUA]** | `imhotep/hass-unifi-access` 3.0.17 (@ `26e7c84`, 2026-11-28), `py-unifi-access>=1.6.1`. | Primary (code). |
| **[I243]** | `imhotep/hass-unifi-access` issue #243 (Nov 25 – Dec 3 2026). This contains a hardware test on a **UA G3 Intercom** (fw 1.12.16) + UA Hub Door Mini + 2 Intercom Viewers, Access 4.3.26 (EA). The issue also cites API doc **v4.2.16**. | Field report (one installation). High value, but not vendor-confirmed. |
| **[ROUTER]** | `alfo152/unifi-access-family-router` README, built on the [I243] findings. | Field report. |

Not reachable: help.ui.com has no Access API page (the API is documented only via the PDF downloaded from the Access app). I could not read a PDF newer than v4.0.10.

**Must be checked against the owner's controller PDF:**
- Everything marked *(unverified)*.
- The change-log entries after v4.0.10. [I243] cites v4.2.16, and the owner's version may be newer.
- §7.9 query parameters.
- §8.4 `room_name` required-ness.
- Any new WebSocket or webhook events.

## 1. Conventions

- Host: `https://<console-ip>:12445`. The certificate is self-signed unless one is uploaded via §12.1 [PDF §2.6, §12].
- Header: `Authorization: Bearer <token>`. Tokens are created in Access → Settings → General → Advanced → API Token, with a name, validity period and permission scopes. The same screen offers the PDF download [PDF §1.1]. A UniFi Protect / console "Integrations" key is rejected; [LIB] `is_protect_api_key()` detects that case.
- Envelope: `{"code": "SUCCESS", "msg": "success", "data": ...}`. Errors use `code` strings such as `CODE_PARAMS_INVALID`, `CODE_DEVICE_DEVICE_OFFLINE`, `CODE_DEVICE_DEVICE_BUSY` ("camera is currently in use") and `CODE_DEVICE_API_NOT_SUPPORTED` [PDF §2.3–2.4]. HTTP 401 means a bad token, 403 a missing scope, 429 rate limiting [PDF §2.2].
- Minimum versions: Access 1.9.1+. The API is **not available after upgrading to Identity Enterprise** [PDF §1.5].
- Permission scopes [PDF]:
  - Relevant to the Access chain: `view:space`, `edit:space`, `view:device`, `edit:device`, `view:system_log`, `view:webhook`, `edit:webhook`, `edit:api_server`.
  - Others: `view|edit:user`, `view|edit:visitor`, `view|edit:policy`, `view|edit:credential`.

## 2. REST endpoints

### 2.1 Relevant to the Access chain

| § | Method & path | Scope | Min. Access | Notes |
|---|---|---|---|---|
| 7.8 | `GET /doors` | view:space | – | List Doors. Fields: `id, name, full_name, floor_id, type, is_bind_hub, door_lock_relay_status` (`lock`/`unlock`), `door_position_status` (`open`/`close`/null = no DPS) [PDF]. Live responses also carry `extras.door_thumbnail`, `extras.door_thumbnail_last_update` [LIB `Door._flatten_extras`]. |
| 7.7 | `GET /doors/:id` | view:space | – | Single Door, same shape. |
| 7.9 | `PUT /doors/:id/unlock` | edit:space | – | Remote unlock. Optional body `actor_id` + `actor_name` (both or neither, otherwise the token name is the actor) and `extra` (an object echoed into webhooks, since v3.3.21) [PDF]. [LIB]/[HUA] also send the query params `control_cmd` (open/close/stop), `reader_id` and `entry_method` (in/out). [HUA] cites "Access API reference 7.9: only UGT hubs accept entry_method/control_cmd". *(Unverified: these params are absent from PDF v4.0.10, so check the owner's PDF.)* |
| 7.10 | `PUT /doors/:id/lock_rule` | edit:space | 1.24.6 | Body `type` ∈ `keep_lock, keep_unlock, custom, reset, lock_early, lock_now`, plus `interval` (minutes, for `custom`) [PDF]. |
| 7.11 | `GET /doors/:id/lock_rule` | view:space | 1.24.6 | `{type, ended_time}`. `type` includes `schedule`, `keep_lock`, `keep_unlock`, `custom`, `lock_early` [PDF]. |
| 7.12 / 7.13 | `PUT` / `GET /doors/settings/emergency` | edit / view:space | 1.24.6 | `{lockdown: bool, evacuation: bool}` applies to **all** doors (site-wide) [PDF]. |
| 7.1 | `GET /door_groups/topology` | view:space | – | Building → floors → doors with `is_bind_hub`. |
| 8.1 | `GET /devices[?refresh=true]` | view:device | – | `data` is an **array of arrays** grouped by door. Each device has `id` (MAC without colons), `name, type, alias, capabilities[], connected_uah_id, is_adopted, is_connected, is_managed, is_online, location_id` (= Door id) [PDF]. Device `type` values seen for Intercoms: `UA-Intercom`, `UA-G3-Intercom` [HUA const]. No source shows the Viewer `type` string *(unverified)*. |
| 8.2 / 8.3 | `GET` / `PUT /devices/:device_id/settings` | view / edit:device | 3.3.10 | Access-method toggles: `nfc, bt_tap, bt_button, bt_shake, mobile_wave, pin_code(+pin_code_shuffle), face(+anti_spoofing_level, detect_distance), wave, qr_code, touch_pass`. Values are `"yes"`/`"no"` in samples (the PDF prose says "true"/"false") [PDF]. [HUA] uses this for a per-Intercom "Face Unlock" switch. |
| 8.4 | `POST /devices/:device_id/doorbell` | edit:device | **4.0.10** | "Trigger the doorbell on an **Intercom** or Reader Pro". Body: `room_name` (the Intercom's **directory name**, i.e. a Call target name) and `cancel` (bool). The PDF marks `room_name` optional; [OAS] adds a "verified against live API" note that it is required and `""` rings the default. *(Check against the owner's PDF.)* This is the only documented place where a Call target is addressable, **by name**. |
| 9.2 | `POST /system/logs?page_num&page_size` | view:system_log | – | Body `topic` ∈ `all, door_openings, critical, updates, device_events, admin_activity, visitor`, plus `since`, `until`, `actor_id`. Hits carry `_source.{actor, event{type, display_message, result, published}, authentication{credential_provider, issuer}, target[]{type, id, display_name, alternate_id, alternate_name}}` [PDF]. **The source of the Call target**: see §5. |
| 9.3 | `POST /system/logs/export` | view:system_log | 1.20.11 | CSV export, max 1 month. |
| 9.4 | `GET /system/logs/resource/:id` | view:system_log | 1.24.6 | `id` comes from a log `target` of type `activities_resource`. Returns `{video_record: "/activities_resource/video/…mp4", video_record_thumbnail: "/activities_resource/thumbnail/…jpg", created_at, updated_at}` [PDF]. |
| 9.5 | `GET /system/static/:path` | view:system_log | 1.24.6 | Fetches static files. The PDF lists the paths `avatar/…`, `/capture`, `activities_resource/…` and `static-preview/…png`. [LIB] `get_thumbnail()` fetches the Door thumbnail as `/system/static` + `door_thumbnail` (e.g. `/preview/reader_<mac>_<door>_<ts>.jpg`). |
| 11.3–11.6 | `GET/POST /webhooks/endpoints`, `PUT/DELETE /webhooks/endpoints/:id` | view / edit:webhook | 2.2.10 | Body `{name, endpoint, events[], headers{}}`. The response includes `secret` [PDF]. |
| 12.1 / 12.2 | `POST/DELETE /api_server/certificates` | edit:api_server | 2.2.10 | Custom TLS certificate for port 12445. Needs an Access restart. |

### 2.2 Not relevant to the Access chain (completeness)

[OAS] index, matching the [PDF] table of contents:

- **User (§3)**: CRUD on `/users` and `/users/search`. Access policies, NFC cards, PIN codes (`PUT/DELETE /users/:id/pin_codes`), touch passes, license plates and avatar. User groups on `/user_groups` (CRUD, members, policies).
- **Visitor (§4)**: CRUD on `/visitors`. NFC, PIN, QR and license plates.
- **Access policy (§5)**: `/access_policies` CRUD, plus `holiday_groups` and `schedules`.
- **Credential (§6)**: PIN generation, NFC enrollment sessions, NFC card tokens, NFC import, touch passes, QR download.
- **Space (§7.2–7.6)**: door-group CRUD.
- **UniFi Identity (§10)**: invitations and resource assignment. `resource_type` ∈ `ev_station, vpn, wifi, camera` refers to Identity resources, **not** a camera stream.

## 3. WebSocket notifications

`GET wss://<host>:12445/api/v1/developer/devices/notifications` with `Authorization: Bearer`, `Upgrade: websocket` and `Connection: Upgrade`. Scope `view:device`, Access 1.20.11+ [PDF §11.1]. The envelope is `{event, receiver_id, event_object_id, save_to_history, data}`. [LIB] also handles keep-alive/text frames; see `websocket.py`.

### 3.1 Documented in the PDF

| Event | Meaning | Payload (key fields) |
|---|---|---|
| `access.remote_view` | **Ring start** ("when a doorbell rings") | `data`: `channel, token, device_id` (Intercom/reader MAC), `device_type` (e.g. `UA-G2-PRO`, `UA-G3-Intercom`), `device_name, door_name, controller_id, floor_name, request_id` (call ID, matched by `.change`), `clear_request_id, in_or_out, create_time, reason_code, door_guard_ids[]` (UUIDs; the PDF does not say of what. [I243] treats them as the call recipients, and the [HUA] README says "tenant/unit"), `connected_uah_id, room_id` (`WR-<device mac>-<random>`), `host_device_mac`. **No Door id**: clients map `device_id` → Door via `/devices`, or fall back to `door_name` [CORE, HUA]. **No thumbnail, capture or camera reference.** |
| `access.remote_view.change` | Ring state change / end | `data.reason_code`: 105 timed out, 106 admin rejected, 107 admin unlocked, 108 visitor cancelled, 400 answered by another admin. `data.remote_call_request_id` = the `request_id` of the Ring. |
| `access.data.device.remote_unlock` | Admin remote unlock | `event_object_id` = hub MAC. `data` = Door location object (`unique_id` = Door id, `name, full_name, up_id, location_type: "door", extras{uah-input_state_dps, uah-wiring_state_dps-neg/-pos}`). |

### 3.2 Undocumented but handled by clients (observed on live controllers)

Field shapes come from [LIB] `models/websocket.py`. Use is shown per client [CORE]/[HUA]. All are *unverified against any vendor document*.

| Event | Used by | Shape / relevance |
|---|---|---|
| `access.data.v2.location.update` | CORE, HUA | Door state push: `data{id (Door), location_type, name, up_id, device_ids[], extras, thumbnail{url, door_thumbnail_last_update}, state{lock: "locked"/"unlocked", dps: open/close/none, dps_connected, emergency{software, hardware}, is_unavailable, remain_lock{type, until, state}, remain_unlock{…}}}`, plus `meta{object_type, target_field[], all_field, id, source}`. **This is the main source for lock, DPS, lock rule and thumbnail.** |
| `access.data.device.location_update_v2` | CORE, HUA | Older variant of the above: `data{id, location_type, state{dps, lock, remain_lock, remain_unlock}, thumbnail{url, door_thumbnail_last_update}}`. |
| `access.data.v2.device.update` | CORE | Device status: `id, name, alias, device_type, ip, mac, online, adopting, connected_hub_id, location_id, firmware, version, guid, start_time, hw_type, revision, cap[], category[], location_states[]` (per-Door lock/DPS state). Useful for Intercom/Viewer online state and firmware. |
| `access.data.device.update` | CORE, HUA | `data{unique_id, device_type, door{unique_id}}` maps device → Door. |
| `access.hw.door_bell` | CORE, HUA | Hardware doorbell (Reader Pro): `data{door_id, door_name, request_id}`. It has no stop event; [HUA] auto-stops after 2 s. |
| `access.logs.insights.add` | CORE, HUA | Access event: `data{id, log_key, event_type (e.g. access.door.unlock), message, published, result (ACCESS/BLOCKED/…), metadata{actor, authentication, device[], door[], building[], camera[], camera_capture[], reader_capture[], policy[], opened_method[], opened_direction[]}}`. **`camera` / `camera_capture` entries are the only capture references in any push event.** [LIB] models them but neither client uses them, so their `id` semantics are unverified. |
| `access.logs.add` | CORE, HUA | Raw system-log entry (`data._source` = same shape as §9.2 hits). Duplicates `insights.add`; [CORE] deduplicates. Since Sept 2025 these events have been described as unreliable [HUA README]. |
| `access.data.setting.update` | CORE, HUA | `data{evacuation, lockdown}`. |
| `access.base.info` | LIB | `data{top_log_count}` (log counter). |
| `access.data.location.update` | LIB | Legacy Door location object. |

## 4. Webhooks

Registered via §11.3–11.6. Delivery is an HTTPS `POST` with header `Signature: t=<unix>,v1=<hex>`. `v1` = HMAC-SHA256(secret, `"<t>." + raw body`). The **receiver must answer within 5 s** [PDF §11.7, Go sample]. Every payload has the shape `{event, event_object_id, data{location{id, location_type, name, up_id, extras{door_thumbnail, door_thumbnail_last_update, uah-*dps*}, device_ids}, device{name, alias, id, ip, mac, online, device_type, connected_hub_id, location_id, firmware, version, guid, start_time, hw_type, revision, cap}, actor, object{…}}}` [PDF samples].

| Event | Since | `object` / notes |
|---|---|---|
| `access.doorbell.incoming` | 2.2.10 | Ring start. `object{request_id}`, `actor: null`. **No `room_id`, no `door_guard_ids`, no Call target** [PDF; I243]. Has `location` (= Door id) and `device`, which the WebSocket event lacks. Also has `location.extras.door_thumbnail`. |
| `access.doorbell.completed` | 2.2.10 | `object{request_id, reason_code (105/106/107/108/400), host_device_mac}`. |
| `access.doorbell.incoming.REN` | 2.2.10 | Request-to-Enter button. `device: null`, `object{request_id, reason_code, host_device_mac}`. |
| `access.door.unlock` | 2.2.10 | Every unlock. `actor{id, name, type}`, `object{authentication_type` (NFC/PIN_CODE/**CALL** for a doorbell-answer unlock), `authentication_value, policy_id, policy_name, reader_id, result}`. The 7.9 `extra` is echoed here. |
| `access.device.dps_status` | 3.1.30 | `object{event_type: "dps_change", status: open/close}`. The changelog names EAH8 and UA-Hub-Gate; other hubs are *(unverified)*. |
| `access.device.emergency_status` | 3.1.30 | `object{glocal, mode: lockdown/evacuation, value}`. |
| `access.unlock_schedule.activate` / `.deactivate` | 3.3.10 | No sample in the PDF. |
| `access.temporary_unlock.start` / `.end` | 3.3.10 | No sample in the PDF. |
| `access.visitor.status.changed` | 3.3.10 | Not relevant. |

Webhooks require Access to reach HA over the network, and HA must answer within 5 s. The WebSocket needs no inbound connection.

## 5. Ring and Call target: what is known

1. **The WebSocket Ring (`access.remote_view`) does not name the Call target.**
   - `room_id` changed on every press, including repeated presses of the same entry. Only the `WR-<intercom MAC>-` prefix stays stable. Three presses on a G3 Intercom showed this [I243, Zoltun, 2026-11-29].
   - The maintainer concluded "`room_id` is a per-call ID, not a directory identifier" [I243].
   - `door_guard_ids` (the PDF sample lists 9 UUIDs of undocumented type) appears to hold the recipients of the call. It cannot tell apart two Call targets that ring the same recipient [I243].
   - Inferred: `door_guard_ids` may still map a Ring to *users*. That would be useful only if each Call target has a distinct recipient set *(unverified)*.
2. **The system log names the Call target.**
   - Request: `POST /api/v1/developer/system/logs` with `topic: "all"` and a short `since`/`until` window.
   - It returns an event `type: "access.remotecall.request"` ("Incoming Call") whose `target[]` contains `{"type": "directory", "display_name": "<Call target name>", "id": "<directory-entry-uuid>"}`.
   - Only `view:system_log` is needed.
   - Latency: about 3 s for most presses, about 10 s on one (poll for about 15 s).
   - Match on `published` ≈ Ring time [I243, ROUTER].
   - This `remotecall.request` topic and `directory` target type are **not documented** in PDF v4.0.10.
3. **Viewer-only Call targets.**
   - A Call target that rings only Intercom Viewers produces **no `access.remote_view`**. It appears only as `access.remotecall.request` in the system log.
   - It is often accompanied by a Door thumbnail update via the location-update events [I243, ROUTER].
   - A Ring therefore cannot be detected from the WebSocket alone in that configuration.
4. **Trigger Doorbell (§8.4)** addresses a Call target by **name** (`room_name`), which suggests the directory name is the stable key exposed to API users.
5. The public API has **no endpoint that lists the Intercom directory** (Call targets) *(not found in PDF v4.0.10. Check whether the owner's newer PDF adds one.)*

## 6. Capture, thumbnail and camera references

| Reference | Where | How to fetch |
|---|---|---|
| `door_thumbnail` (`/preview/reader_<reader mac>_<door id>_<ts>.jpg`) + `door_thumbnail_last_update` | Door `extras` in REST §7.7/7.8 (live, [LIB]), every webhook `location.extras`, and WS `v2.location.update.thumbnail.url` | `GET /api/v1/developer/system/static<path>` [LIB `get_thumbnail`]. Updated on access events and Rings [I243]. Both clients expose it as an HA `image` entity. |
| `activities_resource` target in a system-log entry | §9.2 hits | `GET /system/logs/resource/:id` → `video_record` (mp4) + `video_record_thumbnail` (jpg). Then fetch them via `/system/static/activities_resource/…` [PDF §9.4–9.5]. Whether a `remotecall.request` entry carries one is *(unverified)*. |
| `camera`, `camera_capture`, `reader_capture` metadata | WS `access.logs.insights.add` | [LIB] models these. Only `reader_capture` is used, as reader id/name [HUA]. What `camera_capture.id` resolves to is *(unverified)*. |
| `/capture` static path | PDF §9.5 lists it as a supported static path | No sample. *(Unverified.)* |
| Live video / RTSP | – | **Not in the public Access API.** The G3 Intercom stream is outside it (see the handover notes on RTSPS). |

## 7. Intercom Viewer

The PDF never mentions the Intercom Viewer. No endpoint, event or field is Viewer-specific. A Viewer presumably appears as a device in `GET /devices` and in `access.data.v2.device.update`, with its own `type` *(unverified: needs a live `/devices` dump)*. Viewer-answered Rings end with `access.remote_view.change` reason 107/106/400. Whether the Viewer is identified in that event is *(unverified)*. The PDF's `.change` payload carries only `reason_code` and `remote_call_request_id`.

## 8. Open items to verify on the owner's controller

1. Download the owner's PDF (Access → Settings → General → Advanced → API Token) and diff it against v4.0.10. Look for:
   - change-log entries after v4.0.10 (≥ v4.2.16 exists);
   - §7.9 query params;
   - §8.4 `room_name` required-ness;
   - new WebSocket or webhook events (e.g. `remotecall`, a directory listing).
2. Capture live WebSocket traffic during:
   - a Ring to a Call target with a Viewer;
   - a Ring to one without a Viewer;
   - an answer and an unlock from a Viewer;
   - a door open/close.

   Confirm `device_type` for the G3 Intercom, the Viewer device `type` and the `door_guard_ids` contents.
3. `POST /system/logs` right after a Ring. Record the full `access.remotecall.request` hit, including all `target[]` entries. Check whether it holds an `activities_resource` or capture target, and whether the `directory` `id` is stable across Rings.
4. Check whether `access.doorbell.incoming` (webhook) fires for Viewer-only Call targets.
5. `GET /devices` dump to get the device types and `capabilities` of the Intercom and Viewer.
