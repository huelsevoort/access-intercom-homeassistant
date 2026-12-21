# Setup

This page explains every step, field and option, from the API token to later changes. [Back to the README](../README.md).

## What you need

- A UniFi Access Intercom G3 that already works in the UniFi Access app.
- UniFi Access 2.2 or newer, because the integration needs its developer API. It is tested with Access 4.3 on a UDM SE.
- Home Assistant 2027.1 or newer, the release of January 2027. Its beta versions are accepted too. The HomeKit doorbell uses HAP-python 6, a part that comes with Home Assistant from this version on ([ADR 0005](adr/0005-hap-python-in-process.md)).
- A free GitHub account. The Marketplace needs it to add an integration that is not in its own list.

Home Assistant and the UniFi console talk to each other in both directions:

| From | To | Used for |
| --- | --- | --- |
| Home Assistant | Console, port `12445` | Live state, actions, pictures of the Door |
| Home Assistant | Console, port `443` | Name of the console, and UniFi Protect if you enter a UniFi OS API key |
| Home Assistant | Console, port `7441` | Camera, only if you add it (plain `rtsp://` uses port `7447`) |
| Console | Home Assistant's internal URL | Rings |

If the two are in different networks or VLANs, your firewall has to allow these connections. The HomeKit doorbell needs [a few more](homekit.md#ports).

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
   | Users and groups | View | Only checked when you set up or change the connection |

3. Copy the token.

This is the token of the UniFi Access app. A UniFi OS API key does not work here. That one is only for the [HomeKit doorbell](homekit.md#talkback).

## Install the integration

[Open the integration in your Home Assistant](https://my.home-assistant.io/redirect/marketplace_repository/?owner=huelsevoort&repository=access-intercom-homeassistant&category=integration), or go there yourself.

The Marketplace is part of Home Assistant. It used to be a separate download called HACS.

1. Open **Settings > Marketplace**. The first time, Home Assistant shows a general warning about community content that you have to accept.
2. Select **Add from link** in the top right corner.
3. Paste `https://github.com/huelsevoort/access-intercom-homeassistant` into **GitHub link** and select **Add**. If your GitHub account is not connected yet, Home Assistant guides you through it.
4. Open **UniFi Access Intercom** in the list, select **Install** and confirm with **Install**.
5. If Home Assistant can load the integration at once, the setup opens by itself. Otherwise a notice under **Settings > System > Repairs** asks for a restart.

If your Home Assistant is too old, the Marketplace says which version you need.

## Connect

[Start the setup in your Home Assistant](https://my.home-assistant.io/redirect/config_flow_start/?domain=unifi_access_intercom), or open **Settings > Devices & services** and pick **UniFi Access Intercom** under **Discovered**.

Usually you only paste the API token. The console is already filled in.

| Field | What to enter |
| --- | --- |
| API token | The token from above |
| Verify SSL certificate | Off. The console uses a certificate it signed itself. Turn it on only if you installed a trusted one. |
| Host | The console, already selected if it was found. Otherwise type the IP address or host name of the console that runs UniFi Access, for example `192.168.1.1`. |
| Port | `12445`, the port of the developer API |

If you pick the console under **Discovered**, the form does not ask for host and port at all.

When you submit the form, the integration connects and reads each area once. It tells you if the console cannot be reached, if the token is not valid, or which permission is missing.

It cannot test the level *Edit* or the permission *Credentials* without changing something. If one of these is missing, you notice later: *Unlock* or a visitor action fails with a message, or a notice says "Rings arrive late".

### How the console is found

1. The integration asks Home Assistant's router first. A Dream Machine is usually that router, so this is quick and works from every VLAN.
2. If the router does not run UniFi Access, the integration searches the networks that Home Assistant is part of. This takes about 10 seconds.
3. It offers only consoles that really answer on port `12445`.

Home Assistant also notices UniFi devices in your network. Then the console shows up under **Discovered** without any search.

**When it is not found.** This happens if the console is not Home Assistant's router and is in another network, or if a firewall blocks port `12445`. Type its address into **Host**.

**When the console gets a new IP address.** The integration usually follows by itself, also with the address of the camera, once UniFi Access no longer answers at the old address. It leaves your entry alone if you entered a host name or a port other than `12445`.

## Camera

The camera is optional. Its video comes from UniFi Protect, not from UniFi Access.

1. In UniFi Protect, open the settings of the Intercom and turn on **RTSPS** for the **High** channel.
2. Copy the address. It looks like `rtsps://<console>:7441/<key>`.
3. Paste it into **RTSPS URL** on the second page of the setup, or later with *Reconfigure*.

The field **UniFi OS API key** on the same page is only for the [HomeKit doorbell](homekit.md#talkback). Leave it empty if you do not need it.

Home Assistant opens the stream once to check it.

Good to know:

- Snapshots are taken from the stream. You can choose which part of the picture they show, see [Preview crop](homekit.md#preview-crop).
- The certificate of the stream is not checked. It only names `unifi.local`, and the video library of Home Assistant (FFmpeg 9) would refuse it otherwise.
- UniFi Protect adds `?enableSrtp` to the address. The integration removes it, because the stream opens either way.
- An address that starts with `rtspx://` is read as `rtsps://`. Plain `rtsp://` on port `7447` works too.

**Without the camera** you still get an image: the latest picture UniFi Access took at the Door. A new one shows up as soon as the console announces it.

## Options

On the page of the integration, select the gear (**Configure**). With a camera you first choose between **Microphone, motion and night picture** and **Preview crop**.

| Option | At first | What it does |
| --- | --- | --- |
| Microphone gain | 12 dB | Makes the Intercom louder in Apple Home, live and in recordings (0 to 24 dB) |
| Motion detection | Off | Looks for motion in the camera picture. Adds a motion sensor to Home Assistant and lets HomeKit doorbells record without a Ring. Costs some processor time, the least with a UniFi OS API key, because it then uses the small Low channel. |
| Motion sensitivity | 50 | From 1 to 100. A higher number reacts to smaller changes. |
| Night picture | Off | Makes the picture in Apple Home brighter in the dark. Needs a lot of processor time, see [Night picture](homekit.md#night-picture). |
| Preview crop | Whole picture | Chooses the part of the picture that previews and snapshots show, see [Preview crop](homekit.md#preview-crop) |

Motion detection and the preview crop need the camera, but no Apple Home. Saving an option restarts the integration.

## HomeKit doorbell

Each Call target can become a video doorbell in Apple Home. The steps are in [HomeKit doorbell](homekit.md#set-it-up).

## Change something later

Open **Settings > Devices & services > UniFi Access Intercom**, then the menu of the entry, then **Reconfigure**. There you can change:

- host, port and certificate check
- the address of the camera. Clear the field to remove the camera.
- the UniFi OS API key

Your devices, entities and automations stay as they are.

If the console keeps refusing the token, Home Assistant asks for a new one by itself. Create it with the same permissions as before.

## Remove it

The steps are in the [README](../README.md#removal).
