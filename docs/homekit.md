# HomeKit doorbell

Every Call target can become a video doorbell in Apple Home. The integration connects to Apple Home directly, so you need no HomeKit Bridge, Scrypted or Homebridge. [Back to the README](../README.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/diagram-homekit-dark.svg">
    <img src="assets/diagram-homekit-light.svg" width="840" alt="Video and sound come from UniFi Protect, Rings from UniFi Access. Home Assistant has one HomeKit doorbell for each Call target. A Home hub passes them on to iPhone, Apple Watch, HomePod and Apple TV. Your voice goes from the iPhone through Home Assistant to the Intercom.">
  </picture>
</p>

This part is new. Ringing, recording and Talkback work, tested so far at one real door.

## Set it up

You need:

- the [camera of the integration](setup.md#camera)
- an iPhone or iPad with the Home app
- a Home hub (HomePod or Apple TV) for notifications, recording and access when you are away
- an iCloud+ plan if you want to record; each doorbell with recording counts as one camera of that plan
- a [UniFi OS API key](#talkback) if you want to speak to visitors

To add a doorbell:

1. In Home Assistant, open **Settings > Devices & services > UniFi Access Intercom** and select **Add HomeKit doorbell**.
2. Pick the **Call target**, for example "Flat 2". Leave **Door lock on the doorbell** on if you want to unlock the Door from Apple Home. Select **Submit**.
3. Home Assistant shows a notification with a QR code and a setup code.
4. On the iPhone, open the Home app, select **+**, then **Add Accessory**, and scan the QR code. If the app says that the accessory is not certified, select **Add Anyway**.
5. To record, open the settings of the doorbell in the Home app, then **Recording Options**, and choose **Stream & Allow Recording**.

The notification disappears once the doorbell is paired and returns if you remove it from Apple Home. For the next flat, repeat the steps. A Call target can have one HomeKit doorbell.

To let a doorbell ring for another Call target, open its menu on the page of the integration and select **Reconfigure**. The pairing and the name in Apple Home stay. If its Call target disappears from the Intercom's directory, the doorbell keeps its video and recordings but no longer rings, and Home Assistant shows a repair notice.

## What you get in Apple Home

### Rings

The doorbell rings on iPhone, Apple Watch, HomePod and Apple TV, and only for its own Call target.

Home hubs connect only when they need to. If none is connected when somebody rings, the integration keeps the Ring for up to 20 seconds and sends it as soon as a hub connects.

The camera's settings in the Home app have a switch for the chime. If you turn it off, this doorbell no longer rings anywhere in Apple Home, but a Ring still starts a recording. Home Assistant, the Intercom Viewers and the UniFi app ring as before. On which HomePods it chimes is a setting of Apple Home itself.

### Status light

With a [UniFi OS API key](#talkback), the camera's settings in the Home app also have a switch for the camera's status light. It is the same setting as the status light in UniFi Protect, so a change in one place shows up in the other.

### Live video

You see the Intercom's own video, in up to full size (1200x1600). Home Assistant passes it on without encoding it again, unless you turn on the [night picture](#night-picture) or [info cards](#info-cards). The Intercom's microphone is quiet, so the integration makes it louder. You can change the **Microphone gain** in the [options](setup.md#options).

Small views, for example in a notification or on the Apple Watch, use the Intercom's smaller Medium or Low channel. This needs the [UniFi OS API key](#talkback), and RTSPS turned on for these channels in UniFi Protect. Otherwise every view uses the High channel.

### Several viewers

Up to three devices can watch a doorbell at the same time. On a fourth one, Apple Home says that the camera is in use.

On a Raspberry Pi 4, all of them show the same [info cards](#info-cards), [picture settings](#picture-settings) and [night picture](#night-picture), in any quality:

- The video chip can make High, Medium and Low at the same time, for example High at home, Medium on the way and Low on a watch. It decodes the Intercom's High channel once and makes every quality of it that somebody is watching.
- It makes each quality once, however many devices watch it. Each further device only costs the sending, about 0.05 of a processor core.
- The chip has little memory of its own. High and Medium fit into it at the same time, as Medium has 720x960 pixels with the chip. If Low is wanted as well, the processor makes that one, with 15 pictures per second instead of 30. If neither can make a quality, the device gets one that is already there.
- Devices with the same quality share the bitrate. If one of them loses packets, the bitrate goes down for all of them, but not for long: a device whose connection carries too little for a few seconds gets the next smaller quality, without an interruption, and the others get their full bitrate back. After 20 seconds without losses it tries the larger quality again, and waits longer each time that turns out to be too much. A single device is treated the same way, because a smaller picture looks better than a large one with too few bits.
- The first device can stop watching without interrupting the others.

Without the video chip, on other machines, only one live view at a time gets cards or the night picture. The other devices then show the camera's own video. The same goes for a second doorbell while the chip works for the first one.

> **Updating from a version with one live view?** The doorbell stays paired, and everything Apple Home knows about it stays where it was. It only gets two more services. If recording is off in the Home app after the update, turn it on again there.

### Live view quality

Apple Home says how large a picture it wants, and the live view follows that. The Home app on a Mac asks for 1280x720 even in a large window, so it gets Medium. Under **Live view quality** in the [options](setup.md#options) you can choose the channel yourself:

| Channel | Size | Video with [info cards](#info-cards) |
| --- | --- | --- |
| Low | 360x480 | Up to about 0.5 Mbit/s |
| Medium | 960x1280, or 720x960 with the video chip | Up to about 2 Mbit/s with the chip, otherwise 4 |
| High | 1200x1600 | Up to about 6 Mbit/s |

- **At home** and **Away** each have their own choice. **Automatic** is what Apple Home asks for.
- Away means a mobile connection. Apple Home does not say so, but it then asks for longer sound packets, as [Scrypted](https://github.com/koush/scrypted) found out. Someone else's Wi-Fi looks the same as yours.
- **Other networks count as away** also covers a VPN: every device whose address is not in Home Assistant's own network then counts as away. Leave it off if your devices at home are in another network than Home Assistant, for example in a VLAN.
- An Apple Watch always gets Low.

The night picture is made of the High channel if the video chip can decode it, but it never gets larger than 960x1280, because the processor filters it. **Download diagnostics** shows under `last_live` what the newest live view was taken for (`connection`, `other_network`, `audio_packet_ms`) and which `channel` it got.

### Fast start

The Intercom sends a complete picture only about every five seconds, and in between only what changed. A new viewer cannot show anything until the next complete one arrives. If the Raspberry Pi's video chip makes the live view, for [info cards](#info-cards) or [picture settings](#picture-settings) by day, it does not have to wait:

- While HomeKit recording is on, Home Assistant keeps the last seconds of the High channel in memory. The live view starts with the last complete picture from there. That picture can be a few seconds old, so the video runs in fast motion until it is live, for about two seconds at most. The sound begins about a second later, once the connection to the Intercom is up.
- The video starts with 2 Mbit/s, or 1 Mbit/s when away, so that the first picture gets through quickly. It then doubles every second until the picture is as sharp as it gets. If the iPhone reports that more than 2 % of the packets got lost, the bitrate goes down by at least a fifth. It soon returns to just below what did not get through and is raised only slowly from there, because every lost packet stops the picture for a moment.

This goes for every quality, because each of them is made of the High channel. A second device gets a complete picture of its own right away, so it starts even faster, also at night. The night picture starts from the buffer as well. Without the video chip, that needs a UniFi OS API key. For the first device, the copied video without cards still waits for the next complete picture. **Download diagnostics** shows under `last_live` whether a live view started this way (`from_buffer`), after how many seconds the first picture was sent and the video was live (`seconds_until`), and the bitrate it has now (`kbps`). `carries_kbps` is what the connection of this device alone would get, and `channels` lists which quality it got after how many seconds. `earlier_live` shows the same for the live views before it, so if several devices watch, each has its own entry.

### Recording

The doorbell supports HomeKit Secure Video. A recording begins about 5 to 10 seconds before the event (you can [change that](setup.md#options)) and ends after 3 minutes at the latest. The Home hub examines the video and keeps only clips in which it sees motion, so a Ring with nobody in the picture leaves no clip.

Recordings start on motion. A Ring of this Call target, an attempt to open the Door and the Door opening each count as motion for 30 seconds.

UniFi Protect has no motion detection for the Intercom. To record people who walk past without ringing, turn on **Motion detection** in the [options](setup.md#options). You also get a motion sensor in Home Assistant. The detection learns what the empty scene looks like and reacts to anything else that is large enough, also in the dark and also to someone who stands still for a while. Something counts once it moves, so a lamp that goes on is ignored. It does not know what it sees; the Home hub tells people, animals and vehicles apart. Motion ends 20 seconds after nothing is there any more (you can change that too), so that a recording does not stop too early. What stays without moving for a minute, such as sunlight on the ground, no longer counts. With [zones](setup.md#motion-zones-and-events) you choose where motion counts, and whether it also rings the doorbell.

### Talkback

Talkback plays your voice from the iPhone, iPad or Mac on the speaker of the Intercom. It needs a UniFi OS API key, because UniFi Protect opens the connection. After that, your voice goes from Home Assistant directly to the Intercom.

1. In UniFi OS, open **Settings > Control Plane > Integrations** and create an API key. The token of the UniFi Access app does not work here.
2. In Home Assistant, open **Settings > Devices & services > UniFi Access Intercom** and select **Reconfigure** in the menu of the entry.
3. Paste the key into **UniFi OS API key** and select **Submit**. Home Assistant checks it by asking UniFi Protect for its cameras.

The Intercom turns its microphone off while it plays your voice, so you and the visitor have to take turns.

### Unlock

The lock of the Door appears next to the doorbell and in its notification. It unlocks the Door once, and the console locks it again. The system log of UniFi Access names "HomeKit" as who unlocked it.

If somebody opens the Door in another way, for example with Touch Pass or at an Intercom Viewer, the console releases it for a few seconds only. Apple Home does not show that, as it would send two notifications each time. If the Door stays unlocked for more than 30 seconds, or a [lock rule](door.md#lock-rules) keeps it unlocked, Apple Home shows the lock as open.

### Keep the Door unlocked

A second lock, **Keep unlocked**, can keep the Door unlocked, for example while guests arrive. Unlock it and the Door stays unlocked. Lock it and the Door returns to its schedule in UniFi Access. It also shows if somebody chose *Keep unlocked* or a timed unlock elsewhere. It is off at first; you turn it on with **Second lock to keep the Door unlocked** when you add or [change](#change-or-remove-a-doorbell) a doorbell.

It is a lock and not a switch, so that a command for all switches does not leave the Door open.

> [!WARNING]
> Everyone who can control your home in Apple Home can keep the Door unlocked with it.

### Door contact

If a door position sensor is wired to UniFi Access, Apple Home can show whether the Door is open and use that in automations. Turn on **Door contact** in the same place. Without such a sensor, the Door may always count as open. You see what UniFi Access reports at the **door position** in Home Assistant.

### Preview sharpness

Apple Home shrinks a preview until it fits in 640x360 pixels and then fills the tile with it. Of a portrait picture only 270 pixels of width would be left. The tile shows just the middle anyway, so the integration sends exactly that part, in 640x360. Notifications still get the whole picture.

### Preview crop

The Intercom's picture is portrait, while most previews are landscape. You can choose which part the previews show:

1. On the page of the integration, select the gear (**Configure**), then **Preview crop**.
2. Choose whether still pictures in Home Assistant are cut too. This includes the action `camera.snapshot`.
3. Follow the link. On the current camera picture, drag the 16:9 frame, the shape Apple Home asks for. **Whole picture** turns the crop off.
4. Select **Save**. The dialog in Home Assistant then continues.

The crop applies to the tile and the notification in Apple Home. Live video and recordings show the whole picture. Saving restarts the integration and interrupts a running live view or recording.

### Night picture

At night, the Intercom's picture is almost black. The option **Night picture** makes the live view and the previews brighter and removes noise. Recordings stay as they are. You turn it on in the [options](setup.md#options). It then works while the sun is more than 6 degrees below the horizon.

With the option on, the camera's settings in the Home app also have a switch for night vision. Apple describes it as a light, but no light at the door changes. The switch turns the night picture off and on without deleting what the integration has learned, for all HomeKit doorbells. A live view that is already open stays as it is.

The video has to be encoded again for this. While a live view is open, that takes about one and a half processor cores of a Raspberry Pi 4 if the Pi's video chip can be used, and about two if not. On a Raspberry Pi 4 it takes hardly more for [several devices](#several-viewers) at once. The live view has 960x1280 pixels at 15 pictures per second. The video chip makes it of the High channel, which has much more detail in the dark than Medium. Without the chip it is made of Medium if you added a UniFi OS API key, and otherwise has 768x1024 pixels.

Night previews also get fine edges from the day, such as roofs, fences and paving. The camera never moves, so the integration can learn them from daylight pictures. It adds them only where the yard looks as empty as it has learned, and is meant to leave them out where a person, a car or an animal is.

> [!IMPORTANT]
> The added edges come from earlier pictures and prove nothing about the night. A person or thing as dark as the ground behind it can be missed.

- Learning takes about an hour of daylight and 20 minutes of night. The yard looks different in the light of the Intercom's floodlight, so the integration learns that view separately, from pictures it takes while the light is still on after someone has left. This works best with **Motion detection** on.
- The pictures stay private in the folder `.storage` of Home Assistant and are deleted when you turn the option off or remove the integration.
- Previews look best while recording is on in Apple Home, because they can then use the last seconds of video. With recording off, they need the UniFi OS API key. If you have neither, previews stay as they are.
- The diagnostic sensor **Night preview** on the Intercom shows the progress. *Active, still improving* means that the edges are in use. After 15 day pictures and two nights it changes to *Fully learned*, and new pictures then replace the oldest.
- After moving the Intercom, press **Relearn view** on its device page. The integration also recognises the new view without the button, but that takes most of a day.

### Picture settings

Brightness, shadows, contrast, saturation, colour temperature, tint, sharpness and noise reduction can be set to your taste, separately for day and night or once for both. The settings are off until you choose them:

1. On the page of the integration, select the gear (**Configure**), then **Picture settings**.
2. Follow the link. Choose **Day** or **Night** and then:
   - **Auto**: every 5 minutes the integration looks at the picture and chooses the values itself. It carefully brightens dark pictures and brings out dark areas, adds contrast in fog, and changes little on a clear day. How bright it gets depends mostly on your [preview crop](#preview-crop), or on the middle of the picture if you have none, so that a bright sky does not decide it. **Colour temperature** and **Tint** stay as you set them: grass or bricks would mislead an automatic white balance.
   - **Manual**: your values always apply. Move the sliders and drag the line in the picture to compare before and after.
   - **Off**: nothing is changed.
3. Select **Save**.

Night begins when the sun is more than 6 degrees below the horizon, as for the night picture. The page shows the last picture of each. After a restart, the night's picture is missing until it gets dark.

| Picture | Do the settings apply? |
| --- | --- |
| Previews | Always |
| Live view at night | With the [night picture](#night-picture) on, without sharpness. The settings only change what its filters do anyway, so they cost nothing extra. |
| Live view by day, and at night without the night picture | On a Raspberry Pi 4, without sharpness and noise reduction. Its video chip corrects every picture. While someone is watching, the live view then takes as much as with [info cards](#info-cards) by day, whether it shows any or not. On other machines the settings apply only if the live view shows info cards by day. |
| Recordings and the camera in Home Assistant | Never |

### Info cards

Small cards in the picture can show the time and date, the name of the camera, how far the night picture has learned, and the size, frame rate and bitrate of the video. The live view has two more things to say, see [what the cards tell about the live view](#what-the-cards-tell-about-the-live-view). The cards are off until you choose them:

1. On the page of the integration, select the gear (**Configure**), then **Info cards in the picture**.
2. Follow the link. On the current camera picture, choose the cards, drag them to their place and pull the dot to change their size. Previews and the live view each have their own arrangement.
3. Select **Save**.

In previews, the cards cost next to nothing. In the live view they need encoded video:

- While the night picture is active, the cards come with it. They add less than a tenth of a processor core to its cost, because only the lines of the picture that have cards are touched.
- By day, the cards appear only if you turn on **Show in live view by day too**.
  - On a Raspberry Pi 4, its video chip decodes and encodes the video, and the processor only writes the cards into it. The video keeps its 30 pictures per second, and High its 1200x1600 pixels. Medium has 720x960 pixels instead of 960x1280, so that it fits into the chip's memory next to High. Apple Home asks for 1280x720 there, so that is still more lines than it wants. Apple Home asks for a small picture first and for a larger one after about ten seconds. So that this does not interrupt the video, the live view starts with the Medium channel and stays there. Some devices ask for more at once, for example 1080x1440, and get the High channel. You can also [choose the channel](#live-view-quality).
  - On other machines, or if the chip does not work, the processor does everything, with 960x1280 pixels at 15 pictures per second. That would take about 1.3 cores of a Raspberry Pi 4.

If encoding fails after it had worked, it starts again by itself. If it fails once more within 10 minutes, or right at the start, live views go on without cards for 10 minutes. **Download diagnostics** shows in `night_picture` whether the video chip is used by day (`video_chip`) and for the night picture (`video_chip_night`), whether it decodes the High channel for that too (`of_high_channel`), and whether it can apply the [picture settings](#picture-settings) (`video_chip_look`). `video_chip_free_mb` is how much of its own memory the chip has left. If the live view jerks, look at `last_live` there: how evenly pictures get into and out of the chip, and how many packets the iPhone reports as lost. After a lost packet the picture stops until the next keyframe. The chip sends one every two seconds, and at once when the iPhone asks for it. The camera's own video, without cards, cannot do that.

Recordings and the camera in Home Assistant never show cards.

#### What the cards tell about the live view

**Video data** shows what you get and what it was made from, for example "Video: High", "1200 × 1600, 30 fps, 6.0 Mbit/s" and "At home: High, asked for 1280 × 720":

- The title is the camera's channel that is sent: Low, Medium or High.
- The first line is the video as it is sent now. By day the bitrate rises during the first seconds, see [Fast start](#fast-start).
- The second line is what you [chose for this connection](#live-view-quality), and the size the iPhone or Mac asked for. If several devices show the same video, it says how many instead, because all of them see the same cards.

**Smoothness** helps to find dropped pictures. It is there only for the live view. Its dial moves on with every picture of the video and goes round once a second. As long as nothing is missing it turns evenly, and where a picture is missing it jumps. The number inside counts from 1 to 30, so in a screen recording you can see picture by picture what is missing. Next to it are two counts since the live view was opened:

- **Pictures missing** are those the camera did not deliver or Home Assistant had to leave out. Counting begins about five seconds after opening, because the fast start skips some on purpose. The number comes every five seconds, and only from the Raspberry Pi's video chip. If the night picture is made of the Medium channel nobody can tell, because its filters fill every gap.
- **Packets lost** are those that did not reach the iPhone, Mac or Home hub, as it reports them. If several devices show the same video, it is the number of the one that lost most.

If the dial jumps but both counts stay at 0, the pictures got lost on the device that shows them. The dial also jumps while the video catches up right after you open it. When the camera or the night picture has 15 pictures per second, it takes two steps at a time.

## Ports

If your devices are in different networks or VLANs, allow these connections:

| From | To | Used for |
| --- | --- | --- |
| Home hubs, iPhones | Home Assistant, TCP port `21100` and up | One port per HomeKit doorbell |
| Home Assistant | Home hubs, iPhones, UDP ports that change | Live video and sound |
| Home hubs, iPhones | Home Assistant, UDP ports that change | Your voice, and signs that somebody is still watching |
| Home Assistant | Intercom, UDP port `8181` | Talkback |
| Home Assistant | Console, TCP port `443` | UniFi Protect with the UniFi OS API key |

Apple Home finds the doorbell through mDNS (Bonjour). Between networks, your router has to pass mDNS on.

## If you also use the HomeKit Bridge

Exclude the entities of this integration in the HomeKit Bridge of Home Assistant. Otherwise the Door shows up twice.

You can use the Bridge instead of a HomeKit doorbell, but then you have no Talkback and no video from before the event, and it records only when the camera entity sees motion.

## Change or remove a doorbell

To add or remove the locks or the door contact, open the menu of the doorbell on the page of the integration and select **Reconfigure**. This changes the accessory in Apple Home, so turn recording off and on again in the Home app afterwards.

To remove a doorbell, delete it on the page of the integration, which also deletes its pairing, and then remove it in the Home app.

## Check the connection

Each HomeKit doorbell has its own device in Home Assistant. Its sensor **Last Home hub connection** shows when a Home hub or an iPhone was last connected. If something does not work, see [Troubleshooting](troubleshooting.md#homekit-doorbell).

## Limits

- Talkback is not available from a Home Assistant dashboard.
- With several Intercoms on one console, every HomeKit doorbell shows the camera and the Door of the Intercom with the lowest id.
- The Intercom sends H.264 video. The new recording technology of iOS 27 works only with HEVC, so the doorbell uses the earlier one.

[ADR 0004](adr/0004-native-homekit-doorbell.md) and [ADR 0005](adr/0005-hap-python-in-process.md) explain why the integration has its own HomeKit server.
