# Troubleshooting

Messages, their causes and what helps, followed by the known limitations. [Back to the README](../README.md)

## Setup

| Message | What helps |
| --- | --- |
| Failed to connect | Home Assistant cannot reach the console. Check the IP address and that port `12445` is reachable from Home Assistant. Turn *Verify SSL certificate* off if the console uses its own certificate. |
| Invalid authentication | The console does not accept the token. Create a new one in the UniFi Access app and paste it. A UniFi OS API key does not work in this field. |
| The API token lacks permissions | The form names what is missing: `devices`, `locations`, `users`, `visitors`, `system_log` or `webhooks`. Edit the token in the UniFi Access app, add the permission and try again. The full list is in [Setup](setup.md#create-the-api-token). |
| Device is already configured | This console is already set up. Use *Reconfigure* to change the connection. |
| UniFi Protect rejected the API key | The UniFi OS API key is wrong. Create a new one in UniFi OS under **Settings > Control Plane > Integrations**. The token of the UniFi Access app does not work in this field. |
| Could not reach UniFi Protect | The console did not answer, or it does not run UniFi Protect. Check that Home Assistant can reach the console on port `443`. |

### The console is not found

The integration finds a console that is Home Assistant's router or that is in one of Home Assistant's networks. It misses a console in any other network, and one whose port `12445` is blocked by a firewall. Enter the address as **Host** and continue as usual. [Setup](setup.md#how-the-console-is-found) describes the search.

## Rings arrive late

The console cannot deliver Rings to Home Assistant, so they come from the system log a few seconds later. The notice under **Settings > System > Repairs** names the cause:

| Notice | What helps |
| --- | --- |
| Webhook not registered | Check that Home Assistant has an internal URL that the console can reach, and that the token has *Webhooks (edit)*. The integration keeps trying. |
| Controller cannot reach Home Assistant | Check that the internal URL of Home Assistant is right and that no firewall blocks the console from reaching it. |
| Webhook signature rejected | The integration has already asked for a fresh key. Check that the clocks of the console and of Home Assistant are less than five minutes apart. If the notice comes back with the next Ring, please [open an issue](https://github.com/huelsevoort/access-intercom-homeassistant/issues). |

To set the internal URL, open **Settings > System > Network** and enter an address that the console can reach (`localhost` does not work). The integration picks up a new address within an hour, or right away if you reload it. The notice disappears with the first Ring that arrives through the webhook.

If Rings used to be fast and one came late or not at all, something between the console and Home Assistant has probably changed, for example a firewall rule. The integration detects this at that Ring and switches to the system log. [How it works](how-it-works.md#when-the-webhook-stops) describes what happens then.

## Camera

| Problem | What helps |
| --- | --- |
| The stream refused access | Copy the address again in UniFi Protect and enter it with *Reconfigure*. The key in the address changes when RTSPS is turned off and on. |
| No stream at this address | Check in UniFi Protect that RTSPS is turned on for this channel. |
| The stream does not open | Check that Home Assistant can reach the console on port `7441`. |

## HomeKit doorbell

These notices can appear under **Settings > System > Repairs**. They disappear once the problem is solved.

| Notice | What helps |
| --- | --- |
| HomeKit doorbells need the Intercom's camera | The camera address is missing. Copy it in UniFi Protect and enter it with *Reconfigure*. See [Setup](setup.md#camera). |
| The Intercom's video stream does not answer | No video for more than 10 minutes. Recording and motion detection pause until it is back. Check in UniFi Protect that the Intercom is online and that RTSPS is on. If the address there is a new one, enter it with *Reconfigure*. |
| UniFi Protect rejects the UniFi OS API key | Talkback and the small video channels are off. Create a new key and enter it with *Reconfigure*. Rings, the lock and the camera keep working. |
| HomeKit doorbell is not running: port in use | Another program on this computer uses the port that the notice names. Stop that program or let it use another port. The integration tries again within 30 minutes, or right away if you reload it. |

| Problem | What helps |
| --- | --- |
| The doorbell looks offline in the Home app | Look at the sensor **Last Home hub connection** on the device page of the HomeKit doorbell. If it is recent, the hub reaches Home Assistant and the cause is on Apple's side, for example an update of the HomePod. If not, check that the hubs can reach the port of the doorbell (`21100` and up). |
| Nothing is recorded | Turn recording off and on again in the Home app, so that the hub chooses its settings again. |
| A Ring left no clip | The Home hub keeps only clips in which it sees motion. See [Recording](homekit.md#recording). |
| Talkback is silent | Check that a UniFi OS API key is entered and that Home Assistant can reach the Intercom on UDP port `8181`. |
| The Door shows up twice | Exclude the entities of this integration in the HomeKit Bridge. |
| The setup code is gone | The notification is there only until the doorbell is paired. Remove the doorbell in the Home app and it returns. |

## Entities are unavailable

The connection to the console has been down for more than 10 seconds, and the integration is trying to reconnect. The log of Home Assistant shows when the connection dropped and when it came back.

If the console refuses the token 5 times in a row, Home Assistant asks for a new one. This can also happen after an update of the console, so wait a few minutes first. If the old token works again, the question disappears.

## The guest's PIN or QR code does not work

Check the sensors **PIN entry** and **QR code** on the Intercom's device page. They show whether the Intercom accepts the method. You turn it on in the UniFi Access app, see [Visitors](visitors.md#before-you-start).

## Open an issue

Download the diagnostics from the menu of the integration and attach them to your [issue](https://github.com/huelsevoort/access-intercom-homeassistant/issues). They contain the state and counters of each part, how often each kind of message came from the controller, and a journal of the last 200 events with connections, Rings, webhook, video streams, live views and recordings. For each of the last 20 Rings of a HomeKit doorbell, `ring_timelines` shows to a tenth of a second what happened from two minutes before to one minute after it: motion, who got the Ring, pictures and each part of the recording. Home hubs and iPhones are only numbered there. A restart of Home Assistant empties the journal and the timelines, so download them first.

The token, the UniFi OS API key, the host, the key of the camera stream, the webhook id, the paths of the pictures, the setup codes and all names are left out. Device ids, which can be MAC addresses, are replaced by made-up ones that differ in every download. Please still look through the file before you post it. The normal Home Assistant log is not cleaned like this and can contain the address of your console.

## Known limitations

- **Talkback** works with the [HomeKit doorbell](homekit.md), but not from a Home Assistant dashboard.
- **The HomeKit doorbell** is new. Ringing, recording and Talkback work, tested so far at one real door. See [its limits](homekit.md#limits).
- **Night picture**: the edges that night previews take over from the day do not prove what was there. See [Night picture](homekit.md#night-picture).
- **Several Intercoms on one console** share one camera address. The Intercom with the lowest id gets the camera and the switches for evacuation and lockdown, and all HomeKit doorbells show this Intercom.
- **Finding the console** works if it is Home Assistant's router or in one of Home Assistant's networks. Otherwise you enter its address by hand.
- **The signature of the webhook** (HMAC-SHA256 over timestamp and body) is not yet confirmed on a real console. If deliveries are refused, a notice says so, and Rings keep coming from the system log, a few seconds late.
- **Access methods**: Touch Pass and PIN are confirmed on a real console. NFC card, QR code and face are recognised by the names we expect. Unknown ones show up as `other`.
- **PIN entry and QR code** sensors show the setting of the Intercom. The integration does not change it. The QR code sensor is disabled at first.
- **Users, groups, access policies and schedules** are managed in the UniFi Access app. See [ADR 0002](adr/0002-management-scope.md).
