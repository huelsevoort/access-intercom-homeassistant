# Troubleshooting

This page lists the messages you may see, what they mean and what helps, and the known limitations. [Back to the README](../README.md).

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

The integration finds a console that is Home Assistant's router, or that is in a network Home Assistant is part of. It does not find

- a console in another network that is not the router
- a console whose port `12445` is blocked by a firewall.

Type the address into **Host**. The rest works the same. How the search works is explained in [Setup](setup.md#how-the-console-is-found).

## Rings arrive late

The console cannot deliver Rings to Home Assistant, so they come from the system log, a few seconds late. The notice under **Settings > System > Repairs** says which case it is:

| Notice | What helps |
| --- | --- |
| Webhook not registered | Check that Home Assistant has an internal URL that the console can reach, and that the token has *Webhooks (edit)*. The integration keeps trying. |
| Controller cannot reach Home Assistant | Check that the internal URL of Home Assistant is right and that no firewall blocks the console from reaching it. |
| Webhook signature rejected | The integration has already asked for a fresh key. Check that the clocks of the console and of Home Assistant agree. More than five minutes apart is too much. If the notice comes back with the next Ring, please [open an issue](https://github.com/huelsevoort/access-intercom-homeassistant/issues). |

To set the internal URL, open **Settings > System > Network** and enter an address that the console can reach. `localhost` does not work. The integration notices a new address within an hour. If you do not want to wait, reload the integration.

The notice goes away by itself once a Ring arrives the fast way.

If Rings were fast before and one came late or not at all, the console probably lost its way to Home Assistant, for example after a firewall change. The integration notices this at that Ring and switches to the system log by itself. What happens then is in [How it works](how-it-works.md#when-the-webhook-stops).

## Camera

| Problem | What helps |
| --- | --- |
| The stream refused access | Copy the address again in UniFi Protect and enter it with *Reconfigure*. The key in the address changes when RTSPS is turned off and on. |
| No stream at this address | Check in UniFi Protect that RTSPS is turned on for this channel. |
| The stream does not open | Check that Home Assistant can reach the console on port `7441`. |

## HomeKit doorbell

These notices can appear under **Settings > System > Repairs**. All of them go away by themselves once the problem is solved.

| Notice | What helps |
| --- | --- |
| HomeKit doorbells need the Intercom's camera | The camera address is missing. Copy it in UniFi Protect and enter it with *Reconfigure*. See [Setup](setup.md#camera). |
| The Intercom's video stream does not answer | No video for more than 10 minutes. Recording and motion detection pause until it is back. Check in UniFi Protect that the Intercom is online and that RTSPS is on. If the address there is a new one, enter it with *Reconfigure*. |
| UniFi Protect rejects the UniFi OS API key | Talkback and the small video channels are off. Create a new key and enter it with *Reconfigure*. Rings, the lock and the camera keep working. |
| HomeKit doorbell is not running: port in use | Another program on this computer uses the port that the notice names. Stop that program, or let it use another port. The integration tries again by itself, at the latest after 30 minutes. If you do not want to wait, reload it. |

| Problem | What helps |
| --- | --- |
| The doorbell looks offline in the Home app | Look at the sensor **Last Home hub connection** on the device page of the HomeKit doorbell. If it is recent, the hub reaches Home Assistant, and the cause is on Apple's side, for example an update of the HomePod. If not, check that the hubs can reach the port of the doorbell (`21100` and up). |
| Nothing is recorded | Turn recording off and on again in the Home app. The hub has to choose its settings once. |
| A Ring left no clip | The Home hub keeps only clips in which it sees motion. See [Recording](homekit.md#recording). |
| Talkback is silent | Check that a UniFi OS API key is entered and that Home Assistant can reach the Intercom on UDP port `8181`. |
| The Door shows up twice | Exclude the entities of this integration in the HomeKit Bridge. |
| The setup code is gone | The notification appears only until the doorbell is paired. Remove the doorbell in the Home app and it comes back. |

## Entities are unavailable

The connection to the console has been down for more than 10 seconds. The log of Home Assistant shows when it dropped and when it came back. The integration reconnects by itself.

If the console refuses the token 5 times in a row, Home Assistant asks for a new one. After an update of the console, wait a few minutes first. If the old token works again, the question goes away by itself.

## The guest's PIN or QR code does not work

The Intercom accepts it only if the access method is turned on in the UniFi Access app. The sensors **PIN entry** and **QR code** on the Intercom's device page show the setting. See [Visitors](visitors.md#before-you-start).

## Open an issue

Download the diagnostics from the menu of the integration and attach them to your [issue](https://github.com/huelsevoort/access-intercom-homeassistant/issues). They contain

- a journal of the last 200 events: connections, Rings and how they came, webhook, video streams, live views and recordings. It is empty again after a restart of Home Assistant, so download it before you restart.
- the state and counters of each part.

They leave out the token, the UniFi OS API key, the host, the key of the camera stream, the webhook id, the paths of the pictures, the setup codes and every name. Device ids, which can be MAC addresses, are replaced by made-up ones that differ in every download.

Look through the file before you post it, as with every file you make public. The normal Home Assistant log is not cleaned like this and can contain the address of your console.

## Known limitations

- **Speaking through the Intercom** (Talkback) works only with the [HomeKit doorbell](homekit.md), not from a Home Assistant dashboard.
- **The HomeKit doorbell** is new and not yet tested at a real door. It uses H.264 video. The new recording technology of iOS 27 needs HEVC video, which the Intercom does not send. See [its limits](homekit.md#limits).
- **Night picture**: the edges that night previews take over from the day are no proof of what was there. See [Night picture](homekit.md#night-picture).
- **Several Intercoms on one console**: there is one camera address per entry. Only the Intercom with the lowest id gets the camera, and the switches for evacuation and lockdown. All HomeKit doorbells show this Intercom.
- **Finding the console** works if it is Home Assistant's router or in a network Home Assistant is part of. Otherwise you enter its address by hand.
- **The signature of the webhook** (HMAC-SHA256 over timestamp and body) is not yet confirmed on a real console. If deliveries are refused, a notice says so, and Rings keep coming from the system log, a few seconds late.
- **Access methods**: Touch Pass on iPhone and Apple Watch and PIN are confirmed on a real console. NFC card, QR code and face are recognised by assumed names. Unknown ones show up as `other`.
- **PIN entry and QR code** sensors only show the setting of the Intercom. The integration never changes it. The QR code sensor is disabled at first.
- **Users, groups, access policies and schedules** stay in the UniFi Access app. See [ADR 0002](adr/0002-management-scope.md).
