# UniFi Access Intercom for Home Assistant

A Home Assistant custom integration (domain `unifi_access_intercom`) for the UniFi Access Intercom G3 and its **Access chain**: the Intercom, its Intercom Viewers and the Doors it releases. It talks to the official UniFi Access developer API through its own client library, [`unifi-access-intercom`](https://github.com/huelsevoort/unifi-access-intercom), and runs side by side with core `unifi_access`, `hass-unifi-access` and `unifiprotect`.

Status: early development. So far the integration connects to the controller and shows the Intercom, each Intercom Viewer and each Door as devices with a connectivity sensor that updates live over the controller's WebSocket, plus the Intercom's camera, the latest Door thumbnail, and the Door's lock and door position. Rings (instant, via a controller webhook) and the rest follow (see the [spec](https://github.com/huelsevoort/access-intercom-homeassistant/issues/23)).

## Installation (HACS)

Add this repository as a custom repository of type *Integration* in HACS, install **UniFi Access Intercom**, restart Home Assistant, then add the integration under Settings > Devices & services. Requires Home Assistant 2026.10 or newer.

## Setup

1. In the UniFi Access app, open Settings > Security > Advanced > API Token and create a token with these permissions: Users and groups (view), Visitors (edit), Locations (edit), Device (edit), System log (view), Webhooks (edit), Credentials (view).
2. In Home Assistant, enter the console's IP address, port `12445` and the token. Leave *Verify SSL certificate* off unless the console has a trusted certificate.

The flow tells you whether the console is unreachable, the token is invalid, or the token lacks a permission (and which one).

3. Optionally paste the Intercom's RTSPS URL to get a camera. In UniFi Protect, open the Intercom's settings, turn on RTSPS for the High channel and copy the URL (`rtsps://<console>:7441/<key>`). The flow opens the stream once to check it. Snapshots are taken from the stream, and TLS is not verified because Protect's certificate only names `unifi.local` (FFmpeg 9 would otherwise refuse the stream). The `?enableSrtp` that Protect appends is dropped (the stream opens either way), `rtspx://` is read as `rtsps://`, and plain `rtsp://` (port 7447) works too. To add, change or remove the URL later, use *Reconfigure* on the integration.

Without a URL you still get an image entity with the latest Door thumbnail. It refreshes as soon as the controller pushes a new picture for the Door over the WebSocket.

## Call targets

Every entry of the Intercom's directory that a visitor can ring (a **Call target**) becomes its own device, linked to the Intercom, even if nobody has rung it yet. The list comes from the Intercom itself over the WebSocket; names come from the last 30 days of the Access system log, without the directory's order number. A Call target that was never rung is named after the Intercom Viewer it rings until its first Ring. When an entry is deleted on the controller, its device goes away. If the Intercom ever stops sending its directory, the integration falls back to the Call targets it finds in the log.

## Rings

On setup the integration registers a webhook in Home Assistant and a webhook endpoint on the controller (named "Home Assistant (<entry id>)") for `access.doorbell.incoming`, `access.doorbell.completed` and `access.door.unlock`. This is the only source that reports every Ring, including those that only ring Intercom Viewers, in under a second. Home Assistant must be reachable from the controller on its internal URL (Settings > System > Network). Unloading or removing the integration deletes the endpoint again; a reload reuses it.

Each Ring fires two doorbell `event` entities: the Intercom's (every Ring) and the rung Call target's. Event types are `ring`, then `answered` or `missed`; the event data holds `request_id`, `call_target_id`, `call_target_name` and `capture_path` (the Door snapshot on the controller). A Ring that ends otherwise fires nothing more. Deliveries must carry a valid `Signature`; others are refused and logged once.

Rings never get lost: until the first valid delivery proves that the controller reaches Home Assistant, and whenever the webhook could not be registered, the integration also reads the controller's system log every 5 seconds and fires the same events from it, 2 to 9 seconds late (`capture_path` is empty then, and a missed Ring shows up after about 60 seconds). A Ring seen by both paths fires once. If the webhook could not be registered, or a Ring arrived only through the log, a repair issue explains why and goes away once a delivery arrives.

## Door

Each Door gets a lock and a door position sensor, both updated live from the controller. *Unlock* opens the Door once and the controller locks it again by itself; the Access system log shows "Home Assistant" as who unlocked it. *Lock* is refused with an explanation, because holding the Door locked is a lock rule.

Each Door also gets an access `event` entity that fires for every access attempt, live from the controller. Its event type is the method: `viewer` (opened from an Intercom Viewer), `app`, `remote` (e.g. the API), `pin`, `nfc`, `touch_pass`, `qr`, `face` or `other`. The event data holds `result` (`granted`, `blocked`, `unknown`), `actor_type` (such as `user`, `visitor`, `intercom`), the raw `credential_provider`, `capture_id` and `log_id`. It never holds names of residents or visitors. Missed Rings, which the controller logs as blocked unlocks, do not fire it.

### Lock rules and emergency modes

Each Door gets a *Lock rule* select: *Schedule* (back to the Door's schedule), *Keep unlocked*, *Keep locked* and *Lock now* (ends a temporary unlock early). For holding the Door unlocked for a number of minutes, use the action `unifi_access_intercom.set_lock_rule` with `rule: custom` and `interval` in minutes; the select then shows *Unlocked for a while*. The Intercom device also gets two configuration switches, *Evacuation* (unlocks every Door of the site) and *Lockdown* (locks them all), which follow changes made elsewhere at once. The lock rule is read again after every change and on reconnect.

## Visitors

The action `unifi_access_intercom.create_visitor` lets a guest through a Door for a time window: pick the Door device, enter first and last name, an end (and optionally a start; default now), and whether the guest gets a PIN (default), a QR code, or both. It returns `visitor_id`, `pin` and `qr_code` (the QR image as base64 PNG) as response data, so a script can send them on; neither is logged. The PIN has the site's PIN length because the controller generates it.

A PIN or QR code only works if that access method is turned on at the Intercom. The Intercom device shows this in two diagnostic sensors, *PIN entry* and *QR code*, and the action refuses with an explanation (creating nothing) when the method you asked for is off. The integration never turns access methods on or off. If a step fails halfway, the half-created visitor is deleted again. `cancel_visitor` revokes access and keeps the visitor in the Access history; `delete_visitor` removes it for good. Users, groups, policies and schedules stay in the Access app (ADR 0002).

## Connection

The integration keeps one WebSocket open to the controller and does not poll. If it drops, the entities go unavailable, one info line is logged, and it reconnects with growing delays up to one minute. When it is back, one more info line is logged and the device list is read once to catch anything missed (retried every 30 s if that read fails). A new device, a rename, a move or a new Door thumbnail pushed by the controller also triggers one read. If the controller refuses the token on the WebSocket, live updates stop, the entities stay unavailable and an error is logged; reload the integration after fixing the token.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

CI also runs hassfest and HACS validation on every pull request. Domain vocabulary is in [`GLOSSARY.md`](GLOSSARY.md), decisions in [`docs/adr/`](docs/adr/).
