# How it works

This page explains what happens behind the scenes: which connections exist, how Rings arrive, how the integration repairs itself, and how much load it causes. [Back to the README](../README.md).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/diagram-overview-dark.svg">
    <img src="assets/diagram-overview-light.svg" width="840" alt="Intercom, Intercom Viewer and Door belong to the UniFi console. The console and Home Assistant exchange live state, actions, Rings and, if you want, the camera stream. Home Assistant passes them on to your phone, a chime, a dashboard and Apple Home.">
  </picture>
</p>

The integration covers the **Access chain**: the Intercom, its Intercom Viewers and the Doors it releases. It talks to the console through the official UniFi Access developer API. Some messages in Home Assistant call the console the *controller*. Both mean the same thing.

Its name inside Home Assistant (the domain) is `unifi_access_intercom`. It uses its own client library, [`unifi-access-intercom`](https://github.com/huelsevoort/unifi-access-intercom), so it never gets in the way of the `unifi_access` integration that comes with Home Assistant. The reasons are in [ADR 0001](adr/0001-own-api-client-library.md).

## Data updates

**One open connection.** The integration keeps one WebSocket open to the console. The console pushes changes over it: online or offline, locked or unlocked, open or closed, access events, lock rules, evacuation and lockdown.

**When the device list is read.** At the start, after a reconnect, and when the console announces a new device, a new name, a new place or a new picture of the Door. Each time, the integration also reads the lock rules, the emergency modes and the access methods of the Intercom.

**Once an hour** it reads all of this again, in case a change was not announced or a message got lost. If this fails, nothing happens until the next hour.

**When the connection drops.** For the first 10 seconds nothing changes, because most interruptions are shorter. After that the entities become unavailable, and the log gets one line. The integration tries again with growing delays of up to one minute. Once it is back, the log gets another line, and the integration reads the device list to catch what it missed. If that fails, it tries again every 30 seconds.

**When the token is refused.** The console also refuses valid tokens while it starts or updates. So the integration keeps trying, and Home Assistant asks for a new token only after 5 refusals in a row. Until the token works, the entities are unavailable. Even then the old token is still tried every 10 minutes. If it works again, the question goes away by itself.

## Devices that come and go

New Intercoms, Intercom Viewers and Doors appear with their entities as soon as the console lists them.

If the console stops listing a device, the integration waits. After 10 minutes, the next update from the console removes the device with its entities. You can also delete such a device yourself on its device page. An answer without any Intercom counts as a hiccup of the console and removes nothing.

Call targets follow the directory of the Intercom, see [Doorbell](doorbell.md#call-targets).

## Rings

### The webhook

When it starts, the integration registers a webhook in Home Assistant and tells the console to send three events to it: `access.doorbell.incoming`, `access.doorbell.completed` and `access.door.unlock`. In UniFi Access it is called `Home Assistant (<entry id>)`.

- The console must be able to reach the internal URL of Home Assistant (**Settings > System > Network**).
- Home Assistant accepts these deliveries only from the local network.
- Every delivery must carry a valid `Signature`. Others are refused. The first one is logged, the rest are not. The integration then registers the webhook again to get a fresh key, at most once an hour.
- When you disable, reload or remove the integration, it deletes the webhook from the console. The address in Home Assistant stays the same. After a restart of Home Assistant the integration finds the old webhook on the console and uses or replaces it, so they never pile up.

### The backup

The system log of UniFi Access also lists Rings, a few seconds later. How often the integration reads it depends on the webhook:

| The webhook | The system log is read |
| --- | --- |
| has never delivered to this address, or could not be registered | every 5 seconds. Its Rings fire the same events. |
| has delivered | every 5 minutes, and 3 seconds after a missed Ring, only to notice a webhook that stopped |
| stopped delivering | every 5 seconds again, until the next delivery |

The integration remembers that the webhook has delivered, also after a restart. A new address of Home Assistant has to prove itself again.

If the system log cannot be read, the integration asks less often, down to once a minute.

### When the webhook stops

The integration checks the webhook every hour and after each reconnect. If it was deleted on the console, or if the address of Home Assistant has changed, the integration registers it again. If that fails, it tries again after 30 seconds, then with growing delays of up to 30 minutes.

If the webhook is there but nothing arrives, for example because of a new firewall rule, the integration notices it at the next Ring in the system log. That first Ring comes late: a missed one after about a minute. If the integration finds it only after more than 2 minutes, it does not ring any more, because the visitor is gone. From then on the system log takes over, the integration registers a new webhook, and a notice under **Settings > System > Repairs** explains what to check. It goes away once a delivery arrives.

Why it works this way is explained in [ADR 0003](adr/0003-rings-per-call-target.md).

## What repairs itself

| Problem | What the integration does |
| --- | --- |
| The webhook was deleted, the address changed, or it could not be registered | Registers it again, see [above](#when-the-webhook-stops) |
| The webhook stops delivering | Uses the system log and registers a new webhook |
| The token is refused | Waits for 5 refusals before it asks for a new one, and keeps trying the old one |
| The connection is gone for less than 10 seconds | Keeps the entities available |
| A change was not announced | Reads everything again once an hour |
| The console has a new IP address | Usually follows it, see [Setup](setup.md#how-the-console-is-found) |
| The video stream stops or sends nothing for 15 seconds | Starts it again. A notice appears after 10 minutes and goes away once the stream is back. |
| UniFi Protect does not answer | Goes on without Talkback and the small video channels, and asks again in the background |
| The port of a HomeKit doorbell is in use | Shows a notice and tries again in the background |
| A picture for Apple Home fails or takes too long | Tries the video buffer, UniFi Protect and the stream, then shows the last picture |
| An iPhone disappears during a live view | Ends the live view after 30 seconds of silence |
| HomeKit does not start | Everything else keeps working |

## Performance

The integration is made to run next to everything else on a small computer. Video is copied, not re-encoded, and all HomeKit doorbells share one video buffer.

| What | Before | Now |
| --- | --- | --- |
| Video buffer, share of one processor core in Home Assistant | 0.78 % | 0.23 to 0.28 % |
| Video buffer, how often it wakes Home Assistant in 15 seconds | 1665 times | about 100 times |
| Snapshot from the video buffer, video read | 8288 KiB | 155 KiB |
| Motion detection, processor time of FFmpeg per minute of video | 768 ms | 515 ms |
| Motion detection, processor time in Home Assistant per frame | 0.206 ms | 0.01 ms |
| System log after a restart, once the webhook has delivered | every 5 seconds until somebody rings | every 5 minutes |

**How this was measured.** In a cloud container with a test stream of 6.8 Mbps, not on a Raspberry Pi and not with a real Intercom. "Before" and "now" are the versions before and after [pull request 57](https://github.com/huelsevoort/access-intercom-homeassistant/pull/57). The first two rows count only the work inside Home Assistant. FFmpeg, which copies the video, runs beside it and is not included.

**When the parts run.** The video buffer runs only while recording is on in Apple Home. Motion detection runs only if you turn it on. Without both, video is read only when somebody needs a picture.

**Rings** by webhook arrived in under a second on a real console with Access 4.3.

**The exception is the night picture.** It is off at first. It has to re-encode the video while a live view is open. Measured on a Raspberry Pi 4, where 100 % is one of its four cores:

| Night picture, live view 960x1280 at 15 pictures per second | Processor | Speed |
| --- | --- | --- |
| From the Medium channel (with a UniFi OS API key) | 176 % | 1.30 times real time |
| From the High channel | 214 % | 1.12 times real time |

Because the High channel only just keeps up, the integration uses 768x1024 there. A night preview takes about 1.6 seconds. More in [HomeKit doorbell](homekit.md#night-picture).

## Device page

The page of an Intercom or an Intercom Viewer shows its firmware, its serial number and a link to UniFi Access. The serial number is the MAC address, which is also the id of the device in UniFi Access.

UniFi Access has no direct way to ask for the firmware. At the start, the integration takes it from the system log: the newest `access.device.upgrade` entry of the last year. After that it takes it from every message about the device. A device that had no update in the last year shows no firmware until its first message.

## Status

The part for UniFi Access is complete. Its specification is issue [#23](https://github.com/huelsevoort/access-intercom-homeassistant/issues/23). The [HomeKit doorbell](homekit.md) with recording and Talkback came with issue [#35](https://github.com/huelsevoort/access-intercom-homeassistant/issues/35).
