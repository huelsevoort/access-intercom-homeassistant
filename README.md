# UniFi Access Intercom for Home Assistant

A Home Assistant custom integration (domain `unifi_access_intercom`) for the UniFi Access Intercom G3 and its **Access chain**: the Intercom, its Intercom Viewers and the Doors it releases. It talks to the official UniFi Access developer API through its own client library, [`unifi-access-intercom`](https://github.com/huelsevoort/unifi-access-intercom), and runs side by side with core `unifi_access`, `hass-unifi-access` and `unifiprotect`.

Status: feature complete for the Access side (spec [#23](https://github.com/huelsevoort/access-intercom-homeassistant/issues/23)), plus a native HomeKit video doorbell with HKSV and Talkback ([#35](https://github.com/huelsevoort/access-intercom-homeassistant/issues/35)). The integration follows the Home Assistant quality scale up to Platinum (see [`quality_scale.yaml`](custom_components/unifi_access_intercom/quality_scale.yaml)).

## Supported devices

| Device | In Home Assistant |
| --- | --- |
| UniFi Access Intercom G3 (`UA-G3-Intercom`) | Device with connectivity, doorbell event, camera (with an RTSPS URL), Door thumbnail, PIN entry and QR code sensors, evacuation and lockdown switches |
| Intercom Viewer (`UA-Int-Viewer`) | Device with connectivity |
| Door an Intercom releases | Device with lock, door position, access event, lock rule select, connectivity |
| Call target (directory entry) | Device with doorbell event; optionally a **HomeKit doorbell** |

Doors without an Intercom, readers, hubs and other Access devices are left to core `unifi_access`. Tested with UniFi Access 4.3 on a UDM SE; the developer API needs Access 2.2 or newer.

## Installation (HACS)

Add this repository as a custom repository of type *Integration* in HACS, install **UniFi Access Intercom**, restart Home Assistant, then add the integration under Settings > Devices & services. Requires Home Assistant 2027.1 or newer (HAP-python 6, the version core's HomeKit Bridge ships from 2027.1; ADR 0005).

## Setup

1. In the UniFi Access app, open Settings > Security > Advanced > API Token and create a token with these permissions: Users and groups (view), Visitors (edit), Locations (edit), Device (edit), System log (view), Webhooks (edit), Credentials (view).
2. Home Assistant finds the console by itself: pick the discovered **UniFi Access Intercom** under Settings > Devices & services and enter the token. If you add the integration by hand, the console it finds is already selected; you can also type any address (port `12445`). Leave *Verify SSL certificate* off unless the console has a trusted certificate.

The flow tells you whether the console is unreachable, the token is invalid, or the token lacks a permission (and which one).

3. Optionally paste the Intercom's RTSPS URL to get a camera. In UniFi Protect, open the Intercom's settings, turn on RTSPS for the High channel and copy the URL (`rtsps://<console>:7441/<key>`). The flow opens the stream once to check it. Snapshots are taken from the stream, and TLS is not verified because Protect's certificate only names `unifi.local` (FFmpeg 9 would otherwise refuse the stream). The `?enableSrtp` that Protect appends is dropped (the stream opens either way), `rtspx://` is read as `rtsps://`, and plain `rtsp://` (port 7447) works too. To add, change or remove the URL later, use *Reconfigure* on the integration. Reconfigure also changes host, port and certificate verification (a console that got a new IP address is usually followed automatically); devices, entities and automations stay.

Without a URL you still get an image entity with the latest Door thumbnail. It refreshes as soon as the controller pushes a new picture for the Door over the WebSocket.

4. Optionally enter a UniFi OS API key (UniFi OS > Settings > Control Plane > Integrations). It is only needed for the HomeKit doorbell: Talkback, and the Intercom's medium and low RTSPS channels for small live views and motion detection. The key is checked by listing Protect's cameras.

## HomeKit doorbell

Each Call target can become its own HomeKit video doorbell, served by the integration itself (no HomeKit Bridge, Scrypted or Homebridge). On the integration, choose **Add HomeKit doorbell**, pick the Call target and whether the Door's lock appears next to it. A notification shows the setup code and QR code until a Home is paired; add it in the Home app like any accessory.

What you get in Apple Home:

- **Rings** of that Call target ring the doorbell on iPhone, Watch, HomePod and Apple TV. A Ring while no Home hub is connected is sent again as soon as one connects (hubs connect on demand).
- **Live video** copied from the Intercom (1200x1600, no re-encode) with the microphone boosted (gain in the integration's options). Small views (notifications, Watch) come from the low or medium channel when a UniFi OS API key is set.
- **Previews** (tile and notification pictures) can show just a part of the portrait picture, see [Preview crop](#preview-crop).
- **Night picture** (option, off by default): once civil twilight ends, live view and the preview pictures are denoised over time and brightened, live at 960x1280 (768x1024 without a UniFi OS API key) and 15 fps. Live view costs about two CPU cores of a Raspberry Pi 4 while a view is open (less if its video encoder is usable), so only one view at a time gets it. Recordings stay unchanged. Preview pictures also get the fine edges of the day (roofs, fences, paving): the integration takes a picture now and then by day and at night, keeps them privately in `.storage`, and adds the day's detail only where the yard is still as empty as it learned, not on a person, a car or an animal. It is ready after about an hour of daylight and 20 minutes of night. With and without the Intercom's floodlight the yard looks different, so each is learned by itself; the lit one is seen when the light is still on after someone left, best with motion detection on. These edges are not proof of what was there at night. After moving the Intercom, press **Relearn view**.
- **HomeKit Secure Video** with a 4 s prebuffer that starts at a real keyframe of the Intercom's stream. Recordings are capped at 3 minutes. The hub only keeps clips in which it sees motion itself, so a Ring with nobody in the picture leaves no clip.
- **Motion** for HKSV comes from Rings, Door events (unlock attempts, the Door opening) and, if turned on in the options, the integration's own motion detection on the Intercom's low channel. That also adds a motion sensor to Home Assistant.
- **Talkback** (with a UniFi OS API key): your voice goes to Protect's talkback session as Opus, unchanged. The Intercom mutes its own microphone while it plays, so in practice it is half duplex.
- **Unlock** from the lock tile in the doorbell notification; the Door relocks by itself.

Each doorbell is its own accessory with its own port (from 21100) and pairing; with recording on it counts as one HKSV camera in your iCloud+ plan. Home Assistant must reach the Intercom on UDP 8181 for Talkback. Each doorbell's device in Home Assistant shows when a Home hub last connected.

If you also use the **HomeKit Bridge**, exclude this integration's entities there, or the Door shows up twice. The Bridge path has no Talkback, records only on motion of the camera entity and has no prebuffer.

Changing a doorbell (for example the lock tile) changes the accessory in Apple Home: turn recording off and on again in the Home app afterwards.

## Preview crop

The Intercom's picture is portrait, most previews are landscape. In the integration's options, choose **Preview crop** and follow the link: on the current camera picture you drag a 16:9 frame (the shape Apple Home asks for) around the part that previews should show, or go back to the whole picture. It applies to the still pictures in Apple Home and, unless you turn that off, to the camera entity's still pictures in Home Assistant, including `camera.snapshot`. Live view and HKSV recordings always show the whole picture. Saving restarts the integration, which interrupts a running live view or recording.

## Info cards

Small cards in the HomeKit pictures can show how far the night picture has learned (learning, in use and still improving, fully learned, or what is wrong), time and date, the camera's name, and the video's size, frame rate and bitrate. They are off until you choose them: in the integration's options, open **Info cards in the picture** and follow the link. On the current camera picture you drag each card to its place and change its size, separately for previews and live view.

- **Previews** (tile and notification pictures): cards cost next to nothing.
- **Live view with the night picture**: the video is encoded anyway, so the cards come with it. The picture is then 864x1152 instead of 960x1280 (672x896 without a UniFi OS API key), so a Raspberry Pi 4 keeps up.
- **Live view otherwise**: the video is copied, and cards appear only if you turn on **Show in live view by day too**. Then one view at a time is encoded, at 960x1280 and 15 fps, which costs about 1.3 CPU cores of a Raspberry Pi 4.

HKSV recordings and Home Assistant's own camera entity never have cards. The state of the learning is also a diagnostic sensor, **Night preview**. "Fully learned" means that new pictures only replace older ones: 15 day pictures and two nights.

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

Each Door gets a *Lock rule* select: *Schedule* (back to the Door's schedule), *Keep unlocked*, *Keep locked* and *Lock now* (ends a temporary unlock and a running unlock schedule). For holding the Door unlocked for a number of minutes, use the action `unifi_access_intercom.set_lock_rule` with `rule: custom` and `interval` in minutes; the select then shows *Unlocked for a while*. The Intercom device also gets two configuration switches, *Evacuation* (unlocks every Door of the site) and *Lockdown* (locks them all), which follow changes made elsewhere at once. The lock rule is read again after every change and on reconnect.

## Visitors

The action `unifi_access_intercom.create_visitor` lets a guest through a Door for a time window: pick the Door device, enter first and last name, an end (and optionally a start; default now), and whether the guest gets a PIN (default), a QR code, or both. It returns `visitor_id`, `pin` and `qr_code` (the QR image as base64 PNG) as response data, so a script can send them on; neither is logged. The PIN has the site's PIN length because the controller generates it.

A PIN or QR code only works if that access method is turned on at the Intercom. The Intercom device shows this in two diagnostic sensors, *PIN entry* and *QR code*, and the action refuses with an explanation (creating nothing) when the method you asked for is off. The integration never turns access methods on or off. If a step fails halfway, the half-created visitor is deleted again. `cancel_visitor` revokes access and keeps the visitor in the Access history; `delete_visitor` removes it for good. Users, groups, policies and schedules stay in the Access app (ADR 0002).

## Data updates

The integration keeps one WebSocket open to the controller and does not poll. If it drops, the entities go unavailable, one info line is logged, and it reconnects with growing delays up to one minute. When it is back, one more info line is logged and the device list is read once to catch anything missed (retried every 30 s if that read fails). A new device, a rename, a move or a new Door thumbnail pushed by the controller also triggers one read. If the controller refuses the token, at setup or on the WebSocket, live updates stop, the entities go unavailable, an error is logged and Home Assistant asks for a new token (*Reconfigure needed* on the integration); entering it reloads the integration.

New Intercoms, Intercom Viewers and Doors show up with their entities as soon as the controller lists them. Devices the controller no longer lists for 10 minutes are removed with their entities; you can also delete such a device yourself from its device page. An answer without any Intercom is taken for a controller hiccup and removes nothing.

The device page of an Intercom or Intercom Viewer shows its firmware, its serial number (the MAC, which is also its Access device id) and a link to UniFi Access. No Access endpoint reports firmware, so at setup it comes from the last year of `updates` in the system log (the most recent `access.device.upgrade`), and afterwards from every device update on the WebSocket and every webhook delivery. A device that has not been upgraded in the last year and sent no event yet shows no firmware until its first event.

## Use cases

- Get a notification on your phone with the Door snapshot when someone rings, and open the Door from it.
- Ring a chime or flash lights in the flat whose Call target was rung, not in the whole house.
- Keep the front Door unlocked during a party or opening hours, and lock it at night with one select.
- Send a guest a PIN valid for the weekend, created by a script.
- Log who opened the Door how (Touch Pass, PIN, Viewer, app) without storing names.

## Examples

Notify on a Ring at one Call target, with the Door snapshot and an unlock button:

```yaml
automation:
  - alias: Doorbell flat 2
    triggers:
      - trigger: state
        entity_id: event.flat_2_doorbell
    conditions:
      - condition: template
        value_template: "{{ trigger.to_state.attributes.event_type == 'ring' }}"
    actions:
      - action: notify.mobile_app_phone
        data:
          message: Someone is at the door
          data:
            entity_id: image.front_door_front_door_thumbnail
            actions:
              - action: UNLOCK_FRONT_DOOR
                title: Open
  - alias: Open from the notification
    triggers:
      - trigger: event
        event_type: mobile_app_notification_action
        event_data:
          action: UNLOCK_FRONT_DOOR
    actions:
      - action: lock.unlock
        target:
          entity_id: lock.front_door
```

Hold the Door unlocked for 30 minutes:

```yaml
action: unifi_access_intercom.set_lock_rule
target:
  entity_id: select.front_door_lock_rule
data:
  rule: custom
  interval: 30
```

Create a visitor with a PIN and send it on:

```yaml
sequence:
  - action: unifi_access_intercom.create_visitor
    data:
      door: "{{ device_id('lock.front_door') }}"
      first_name: Alex
      last_name: Guest
      end: "{{ (now() + timedelta(days=2)).isoformat() }}"
    response_variable: visitor
  - action: notify.mobile_app_phone
    data:
      message: "PIN for the front door: {{ visitor.pin }}"
```

Entity ids depend on your device names; look them up under Settings > Devices & services.

## Known limitations

- Talkback only works through the HomeKit doorbell, not from a Home Assistant dashboard.
- The HomeKit doorbell uses Apple's classic camera stack (H.264); the HEVC-only HKSV stack of iOS 27 is out of scope while the Intercom streams H.264 only.
- The Ring webhook's signature scheme (HMAC-SHA256 over timestamp and body) is not yet confirmed against a live controller. If deliveries are refused, a repair issue says so and Rings keep coming from the system log, a few seconds late.
- Touch Pass (iPhone, Apple Watch) and PIN access are confirmed against a live controller; NFC card, QR and face access are recognised by assumed provider strings, and unknown ones show as `other`.
- The PIN entry and QR code sensors only show whether the Intercom accepts them; the integration never turns access methods on or off. The QR code sensor is disabled by default.
- Users, groups, access policies and schedules stay in the Access app.
- One RTSPS URL per config entry: with several Intercoms, only the one with the lowest id gets the camera.
- The console is found when it is Home Assistant's router (in any VLAN) or in a network Home Assistant is part of. A separate console behind a router, or one whose port `12445` a firewall blocks, has to be entered by its address.

## Troubleshooting

- **Cannot connect**: check that the console is reachable from Home Assistant on port 12445 and that *Verify SSL certificate* is off for its self-signed certificate.
- **Missing permission**: the flow names the missing ones; edit the token in the Access app and add them.
- **Repair issue "Rings arrive late"**: the controller cannot reach Home Assistant's internal URL. Set it under Settings > System > Network to an address the console can reach (not `localhost`), then reload.
- **HomeKit doorbell looks offline**: check the *Last Home hub connection* sensor of the doorbell. If it is recent, the hub reaches Home Assistant and the problem is on the Apple side (for example a HomePod update). Make sure the doorbell's port (21100 and up) is reachable from the hubs.
- **HKSV records nothing**: turn recording off and on again in the Home app; the hub has to select a recording configuration once.
- **Camera fails**: copy the RTSPS URL again in Protect (the key changes when RTSPS is toggled) and enter it via *Reconfigure*.
- **Entities unavailable**: the WebSocket is down; the log shows when it drops and comes back. If the token was refused, Home Assistant asks for a new one.
- Download the diagnostics from the integration's menu when you open an issue. They leave out the token, host, stream key, webhook id and every name, and replace device ids (which can be MACs) with pseudonyms that differ on every download.

## Removal

1. Under Settings > Devices & services, open **UniFi Access Intercom**, choose the controller's menu and *Delete*. This also deletes the webhook endpoint on the controller.
2. If you installed through HACS, remove the integration in HACS and restart Home Assistant.
3. Optionally delete the API token in the UniFi Access app.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

CI also runs hassfest and HACS validation on every pull request. Domain vocabulary is in [`GLOSSARY.md`](GLOSSARY.md), decisions in [`docs/adr/`](docs/adr/).
