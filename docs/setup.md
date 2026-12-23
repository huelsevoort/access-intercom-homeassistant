# Setup

Every step, field and option, from the API token to later changes. [Back to the README](../README.md)

## What you need

- A UniFi Access Intercom G3 that is set up in the UniFi Access app.
- UniFi Access 2.2 or newer, for its developer API. The integration is tested with Access 4.3 on a UDM SE.
- Home Assistant 2027.1 or newer, which is due in January 2027. Beta versions work too. The HomeKit doorbell needs HAP-python 6, which Home Assistant includes from this version on ([ADR 0005](adr/0005-hap-python-in-process.md)).
- A free GitHub account. The Marketplace asks for one before you can add an integration that is not in its own list.

Home Assistant and the UniFi console have to reach each other. If they are in different networks or VLANs, allow these connections in your firewall:

| From | To | Used for |
| --- | --- | --- |
| Home Assistant | Console, port `12445` | Live state, actions, pictures of the Door |
| Home Assistant | Console, port `443` | Name of the console, and UniFi Protect if you enter a UniFi OS API key |
| Home Assistant | Console, port `7441` | Camera, if you add it (`7447` for plain `rtsp://`) |
| Console | Home Assistant's internal URL | Rings |

The HomeKit doorbell needs [a few more](homekit.md#ports).

## Create the API token

1. In the UniFi Access app, open **Settings > Security > Advanced > API Token**.
2. Create a token with these permissions:

   | Permission | Level | What the integration does with it |
   | --- | --- | --- |
   | Device | Edit | Finds the Intercom and its Intercom Viewers, reads whether PIN and QR code are turned on |
   | Locations | Edit | Reads and unlocks the Door, sets lock rules, evacuation and lockdown |
   | Webhooks | Edit | Registers the address that receives Rings |
   | Visitors | Edit | Creates, cancels and deletes visitors |
   | Credentials | View | Gets a free PIN and downloads the QR code for a visitor |
   | System log | View | Reads names of Call targets, firmware versions, and Rings as a backup |
   | Users and groups | View | Checked when you set up or change the connection |

3. Copy the token.

UniFi has a second kind of key, the UniFi OS API key. It does not work here and is needed only for [Talkback](homekit.md#talkback).

## Install the integration

[Open the integration in your Home Assistant](https://my.home-assistant.io/redirect/marketplace_repository/?owner=huelsevoort&repository=access-intercom-homeassistant&category=integration), or go there by hand:

1. Open **Settings > Marketplace**. On the first visit, Home Assistant shows a general warning about community content that you have to accept.
2. Select **Add from link** in the top right corner.
3. Paste `https://github.com/huelsevoort/access-intercom-homeassistant` into **GitHub link** and select **Add**. If your GitHub account is not connected yet, Home Assistant guides you through it.
4. Open **UniFi Access Intercom** in the list, select **Install** and confirm with **Install**.
5. The setup opens as soon as the integration is loaded. If a restart is needed first, you find a notice under **Settings > System > Repairs**.

If your Home Assistant is too old, the Marketplace tells you which version you need. Older guides call the Marketplace HACS.

## Connect

[Start the setup in your Home Assistant](https://my.home-assistant.io/redirect/config_flow_start/?domain=unifi_access_intercom), or open **Settings > Devices & services** and pick **UniFi Access Intercom** under **Discovered**. Usually the console is filled in and only the API token is missing.

| Field | What to enter |
| --- | --- |
| API token | The token from above |
| Verify SSL certificate | Leave it off, because the console signs its own certificate. Turn it on if you installed a trusted one. |
| Host | The console, if it was found. Otherwise the IP address or host name of the console that runs UniFi Access, for example `192.168.1.1`. |
| Port | `12445`, the port of the developer API |

Host and port are missing from the form if you picked the console under **Discovered**.

When you submit the form, the integration connects and reads each area once. It tells you if it cannot reach the console, if the token is not valid, or which permission is missing. Two things it cannot check without changing something: the level *Edit* and the permission *Credentials*. If one of them is missing, *Unlock* or a visitor action fails later with a message, or Home Assistant reports "Rings arrive late".

### How the console is found

The integration first asks Home Assistant's router. A Dream Machine usually is that router, so this takes a moment and works from every VLAN. If the router does not run UniFi Access, the integration searches the networks that Home Assistant is part of, which takes about 10 seconds. It offers only consoles that answer on port `12445`.

Home Assistant also notices UniFi devices in your network. The console then shows up under **Discovered** without a search.

The search fails if the console is in another network and is not the router, or if a firewall blocks port `12445`. In that case, enter its address as **Host**.

If the console gets a new IP address, the integration follows once UniFi Access has not answered at the old one for about 20 minutes, and updates the address of the camera too. It does not touch your entry if you entered a host name or a port other than `12445`. It waits that long because your token opens the Door: while the console restarts, another device in your network could pretend to be it. If you do not want to wait, change the address under **Reconfigure**.

## Camera

The camera is optional, and its video comes from UniFi Protect.

1. In UniFi Protect, open the settings of the Intercom and turn on **RTSPS** for the **High** channel.
2. Copy the address. It looks like `rtsps://<console>:7441/<key>`.
3. Paste it into **RTSPS URL** on the second page of the setup, or later with *Reconfigure*. Home Assistant opens the stream once to check it.

The field **UniFi OS API key** on the same page is for the [HomeKit doorbell](homekit.md#talkback). You can leave it empty.

Snapshots come from the video buffer of the HomeKit doorbell or from UniFi Protect, if you have set up one of them, otherwise from the stream. They always show the normal picture, without the night picture and without info cards. [Preview crop](homekit.md#preview-crop) sets which part of the picture they show. If you do not add the camera, you still get the latest picture that UniFi Access took at the Door.

Some details about the address:

- UniFi Protect adds `?enableSrtp`. The integration removes it, because the stream opens either way.
- `rtspx://` is read as `rtsps://`. Plain `rtsp://` on port `7447` works too.
- The certificate of the stream is not checked. It names only `unifi.local`, and FFmpeg 9, the video library of Home Assistant, would refuse it.

## Options

On the page of the integration, select the gear (**Configure**). If you have added the camera, you first choose between **Microphone, motion and night picture**, **Live view quality**, **Picture settings**, **Motion zones and events**, **Preview crop** and **Info cards in the picture**.

| Option | Default | What it does |
| --- | --- | --- |
| Microphone gain | 12 dB | Makes the Intercom louder in Apple Home, live and in recordings (0 to 24 dB) |
| Motion detection | Off | Looks for motion in the camera picture. Adds a motion sensor to Home Assistant and lets HomeKit doorbells record without a Ring. Takes some processor time, least with a UniFi OS API key, because it can then use the small Low channel. |
| Motion sensitivity | 50 | From 1 to 100. A higher number reacts to smaller things in the picture. At 50, a person at the other end of a yard is large enough. |
| Motion zones and events | Whole picture, no events | Where motion counts and what it sets off, see [Motion zones and events](#motion-zones-and-events). Saving there turns motion detection on. |
| Motion stays on for | 20 s | How long motion stays on after the last movement (5 to 120 s). A longer time makes recordings in Apple Home longer. |
| Recordings begin before the event by | 5 s | How far recordings go back, at least (0 to 10 s). Video can only begin at certain points, so it is up to 5 seconds more. The Home hub accepts 10 s, but Apple Home shortens recordings itself, at the beginning or the end, so 5 s is usually best. |
| Night picture | Off | Makes the picture in Apple Home brighter in the dark. Takes a lot of processor time, see [Night picture](homekit.md#night-picture). |
| Live view quality | Automatic | How large the live view is, separately for at home and away, see [Live view quality](homekit.md#live-view-quality) |
| Picture settings | Off | Brightness, contrast, colours and more for day and night, by hand or automatic, see [Picture settings](homekit.md#picture-settings) |
| Preview crop | Whole picture | The part of the picture that previews and snapshots show, see [Preview crop](homekit.md#preview-crop) |
| Info cards | None | Time, camera name, video data and the progress of the night picture in the pictures of Apple Home, see [Info cards](homekit.md#info-cards) |

Motion detection and the preview crop also work without Apple Home. Saving an option restarts the integration.

### Motion zones and events

Motion always switches the motion sensor and starts recordings in Apple Home. On a page with the current camera picture you draw up to 12 zones and choose what else happens:

| Zone | What it does |
| --- | --- |
| Include | As soon as there is one, only motion in include and trespass zones counts |
| Exclude | Motion in it is ignored, also where another zone lies on top. Good for a street or a tree. |
| Trespass | Reports when somebody steps in. The feet count, so draw it on the ground. |

For each include and trespass zone, and for all motion that counts, you can turn on two actions:

- **Fire an event in Home Assistant** adds a **Motion** event to the Intercom. Its type is `motion`, `zone_motion` or `trespass`, and the attribute `zone` names the zone. An [example](automations.md#somebody-steps-into-a-zone) shows how to use it.
- **Ring the HomeKit doorbells** lets all of them ring, at most once a minute. The doorbell entities in Home Assistant and the Call targets stay silent, because nobody pressed the button.

An action happens when motion begins. It can happen again once nothing has moved there for the time of **Motion stays on for** (20 seconds by default).

## HomeKit doorbell

Every Call target can become a video doorbell in Apple Home. [HomeKit doorbell](homekit.md#set-it-up) has the steps.

## Change something later

Open **Settings > Devices & services > UniFi Access Intercom** and select **Reconfigure** in the menu of the entry. You can change the host, the port, the certificate check, the address of the camera and the UniFi OS API key. To remove the camera, clear its field. Your devices, entities and automations stay as they are.

When a token is no longer valid, Home Assistant asks for a new one. Create it with the same permissions.

## Remove it

The steps are in the [README](../README.md#removal).
