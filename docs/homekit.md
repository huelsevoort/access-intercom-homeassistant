# HomeKit doorbell

This page explains how to add the Intercom to Apple Home as a video doorbell, and what it can do there. [Back to the README](../README.md).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/diagram-homekit-dark.svg">
    <img src="assets/diagram-homekit-light.svg" width="840" alt="Video and sound come from UniFi Protect, Rings from UniFi Access. Home Assistant has one HomeKit doorbell for each Call target. A Home hub passes them on to iPhone, Apple Watch, HomePod and Apple TV. Your voice goes from the iPhone through Home Assistant to the Intercom.">
  </picture>
</p>

Each Call target can become a video doorbell of its own in Apple Home. The integration does this by itself. You need no HomeKit Bridge, no Scrypted and no Homebridge.

This part is new. Automated tests cover it, but the test at a real door is still pending.

## Set it up

**What you need**

- The camera of the integration. [Here is how to add it](setup.md#camera).
- An iPhone or iPad with the Home app.
- A Home hub (HomePod or Apple TV) for notifications, for recording and for access when you are away.
- For recording, an iCloud+ plan. Each doorbell with recording counts as one camera of that plan.
- For Talkback, a UniFi OS API key. [More below](#talkback).

**Add a doorbell**

1. In Home Assistant, open **Settings > Devices & services > UniFi Access Intercom** and select **Add HomeKit doorbell**.
2. Pick the **Call target**, for example "Flat 2". Leave **Door lock on the doorbell** on if you want to unlock the Door from Apple Home. Select **Submit**.
3. Home Assistant shows a notification with a QR code and a setup code.
4. On the iPhone, open the Home app, select **+**, then **Add Accessory**, and scan the QR code. If the app says that the accessory is not certified, select **Add Anyway**.
5. To record, open the settings of the doorbell in the Home app, then **Recording Options**, and choose **Stream & Allow Recording**.

The notification in Home Assistant goes away once the doorbell is paired. It comes back if you remove the doorbell from Apple Home.

Repeat the steps for the next flat. Every Call target can have one HomeKit doorbell.

## What you get in Apple Home

### Rings

Only the Rings of this Call target ring the doorbell, on iPhone, Apple Watch, HomePod and Apple TV.

Home hubs connect only when they need to. If no hub is connected when somebody rings, the integration sends the Ring again as soon as one connects, for up to 20 seconds.

### Live video

The live picture is the Intercom's own video in full size (1200x1600). It is copied, not re-encoded. The Intercom's microphone is quiet, so the integration makes it louder. You can change the **Microphone gain** in the [options](setup.md#options).

Small views, for example in a notification or on the Apple Watch, use the smaller Medium or Low channel of the Intercom. This needs the [UniFi OS API key](#talkback) and RTSPS turned on for these channels in UniFi Protect. Without them, every view uses the High channel.

### Recording

The doorbell supports HomeKit Secure Video.

- A recording starts up to 4 seconds before the event, always with a complete picture.
- It ends after 3 minutes at the latest.
- The Home hub looks at the video itself and keeps only clips in which it sees motion. A Ring with nobody in the picture leaves no clip.

A recording starts on motion. These things count as motion for 30 seconds:

- a Ring of this Call target
- an attempt to open the Door
- the Door opening

UniFi Protect has no motion detection for the Intercom. If you want recordings when somebody just walks by, turn on **Motion detection** in the [options](setup.md#options). It also adds a motion sensor to Home Assistant.

### Talkback

Talkback is your voice from the iPhone, iPad or Mac on the speaker of the Intercom. It needs a UniFi OS API key, because UniFi Protect has to open the connection. Your voice then goes from Home Assistant straight to the Intercom.

1. In UniFi OS, open **Settings > Control Plane > Integrations** and create an API key. This is not the token of the UniFi Access app.
2. In Home Assistant, open **Settings > Devices & services > UniFi Access Intercom**, then the menu of the entry, then **Reconfigure**.
3. Paste the key into **UniFi OS API key** and select **Submit**. Home Assistant checks it by asking UniFi Protect for its cameras.

The Intercom turns its own microphone off while it plays your voice. So only one side can speak at a time, like on a radio.

### Unlock

The lock of the Door appears next to the doorbell, also in the notification. It unlocks the Door once, and the console locks it again by itself. In the system log of UniFi Access, "HomeKit" appears as who unlocked it.

### Preview crop

The Intercom's picture is portrait, but most previews are landscape. You can choose the part that previews show:

1. On the page of the integration, select the gear (**Configure**), then **Preview crop**.
2. Choose whether still pictures in Home Assistant are cut too. This includes the action `camera.snapshot`.
3. Follow the link. On the current camera picture, choose a format (16:9, 4:3 or 1:1) and drag the frame. **Whole picture** turns the crop off.
4. Select **Save**. The dialog in Home Assistant goes on by itself.

The crop changes the still pictures: the tile and the notification in Apple Home. Live video and recordings always show the whole picture. Saving restarts the integration, which interrupts a running live view or recording.

### Night picture

At night, the Intercom's picture is almost black. The option **Night picture** makes it brighter and calmer, in the live view and in the previews. Recordings stay as they are. It is off at first. You turn it on in the [options](setup.md#options).

It works from the end of civil twilight, when the sun is 6 degrees below the horizon.

**What it costs.** This is the one feature that re-encodes video. While a live view is open, it needs about two processor cores of a Raspberry Pi 4. If the video chip of the Raspberry Pi can be used, it needs less. Only one live view at a time gets the night picture. Others show the normal picture.

**Size.** The live view has 960x1280 pixels with a UniFi OS API key and 768x1024 without one, at 15 pictures per second.

**Previews also get edges from the day.** The camera never moves, so the integration remembers fine edges such as roofs, fences and paving from daylight pictures. It adds them to night previews, but only where the yard looks as empty as it learned. It is made to leave them out where a person, a car or an animal is.

> [!IMPORTANT]
> These edges are remembered, not seen. They are no proof of what was there at night. A person or thing as dark as the ground behind it can be missed.

- It is ready after about an hour of daylight and 20 minutes of night.
- The pictures it learns from stay private in the folder `.storage` of Home Assistant (about 4.5 MB). They are deleted when you turn the option off or remove the integration.
- Previews look best while recording is on in Apple Home, because they can then use the last seconds of video. With recording off, they need the UniFi OS API key. With neither, previews stay as they are.
- If you move the Intercom, press **Relearn view** on its device page. The integration also notices this by itself, but that takes most of a day.

## Ports

If your devices are in different networks or VLANs, allow these connections:

| From | To | Used for |
| --- | --- | --- |
| Home hubs, iPhones | Home Assistant, TCP port `21100` and up | One port per HomeKit doorbell |
| Home Assistant | Home hubs, iPhones, UDP ports that change | Live video and sound |
| Home hubs, iPhones | Home Assistant, UDP ports that change | Your voice, and signs that somebody still watches |
| Home Assistant | Intercom, UDP port `8181` | Talkback |
| Home Assistant | Console, TCP port `443` | UniFi Protect with the UniFi OS API key |

Apple Home finds the doorbell through mDNS (Bonjour). Between networks, your router has to pass mDNS on.

## If you also use the HomeKit Bridge

Exclude the entities of this integration in the HomeKit Bridge of Home Assistant. Otherwise the Door shows up twice.

You can use the Bridge instead of a HomeKit doorbell, but it can do less. It has no Talkback, records only when the camera entity sees motion, and has no video from before the event.

## Change or remove a doorbell

**Change.** Open the menu of the doorbell on the page of the integration and select **Reconfigure**. There you can add or remove the lock. This changes the accessory in Apple Home, so turn recording off and on again in the Home app afterwards.

**Remove.** Delete the doorbell on the page of the integration and remove it in the Home app. This also deletes its pairing.

## Is it connected?

Each HomeKit doorbell has its own device in Home Assistant. The sensor **Last Home hub connection** shows when a Home hub or an iPhone was connected last. If something does not work, see [Troubleshooting](troubleshooting.md#homekit-doorbell).

## Limits

- Talkback works only here, not from a Home Assistant dashboard.
- With several Intercoms on one console, every HomeKit doorbell shows the camera and the Door of one Intercom, the one with the lowest id.
- The doorbell uses Apple's classic camera technology with H.264 video. The new recording technology of iOS 27 works only with HEVC video, which the Intercom does not send.

Why the integration has its own HomeKit server is explained in [ADR 0004](adr/0004-native-homekit-doorbell.md) and [ADR 0005](adr/0005-hap-python-in-process.md).
