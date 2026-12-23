# How it works

Connections, the way of a Ring, recovery from errors, and the load on your computer. [Back to the README](../README.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/diagram-overview-dark.svg">
    <img src="assets/diagram-overview-light.svg" width="840" alt="Intercom, Intercom Viewer and Door belong to the UniFi console. The console and Home Assistant exchange live state, actions, Rings and, if you want, the camera stream. Home Assistant passes them on to your phone, a chime, a dashboard and Apple Home.">
  </picture>
</p>

The integration covers the Intercom, its Intercom Viewers and the Doors it releases, together called the **Access chain**. It talks to the console through the official UniFi Access developer API. Some messages in Home Assistant say *controller* and mean the console.

The domain of the integration is `unifi_access_intercom`. It has its own client library, [`unifi-access-intercom`](https://github.com/huelsevoort/unifi-access-intercom), so that it can run next to the `unifi_access` integration of Home Assistant without version conflicts ([ADR 0001](adr/0001-own-api-client-library.md)).

## Data updates

The integration keeps one WebSocket open to the console. Over it, the console pushes what changes: online or offline, locked or unlocked, open or closed, access events, lock rules, evacuation and lockdown.

At the start, after a reconnect and once an hour, the integration reads the device list, the lock rules, the emergency modes and the access methods of the Intercom. It does the same when the console announces a new device, name, place or picture of the Door. If the hourly read fails, the next one follows an hour later.

### When the connection drops

Most interruptions are short, so nothing changes for the first 10 seconds. After that the entities become unavailable and the log gets one line. The integration keeps trying, with growing delays of up to one minute. Once connected, it writes another line to the log and reads the device list to catch up. If that read fails, it repeats it every 30 seconds.

### When the token is refused

The console also refuses valid tokens while it starts or updates. That is why Home Assistant asks for a new token only after 5 refusals in a row. The entities are unavailable while the token does not work. Even after asking, the integration tries the old token every 10 minutes, and the question disappears if it works again.

## Devices that come and go

New Intercoms, Intercom Viewers and Doors appear with their entities as soon as the console lists them.

When a device has been missing from the console's list for 10 minutes, the next update removes it with its entities. You can also delete it yourself on its device page. If the console suddenly lists no Intercom at all, the integration takes that for an error and removes nothing.

Call targets follow the directory of the Intercom, see [Doorbell](doorbell.md#call-targets).

## Rings

### The webhook

At the start, the integration registers a webhook in Home Assistant and tells the console to send three events to it: `access.doorbell.incoming`, `access.doorbell.completed` and `access.door.unlock`. UniFi Access lists it as `Home Assistant (<entry id>)`.

- The console must be able to reach the internal URL of Home Assistant (**Settings > System > Network**).
- Home Assistant accepts these deliveries only from the local network.
- Every delivery needs a valid `Signature`. After a refused one, the integration registers the webhook again to get a fresh key, at most once an hour. The log mentions only the first refusal.
- When you disable, reload or remove the integration, it deletes the webhook from the console. After a restart of Home Assistant, it finds the old webhook there and uses or replaces it.

### The backup

The system log of UniFi Access also lists Rings, a few seconds later. How often the integration reads it depends on the webhook:

| The webhook | The system log is read |
| --- | --- |
| has never delivered to this address, or could not be registered | every 5 seconds, and its Rings fire the same events |
| has delivered | every 5 minutes, and 3 seconds after a missed Ring, to detect a webhook that stopped |
| stopped delivering | every 5 seconds until the next delivery |

The integration remembers across restarts that the webhook has delivered. If the address of Home Assistant changes, the new one starts at the first row. If the system log cannot be read, the integration asks less often, down to once a minute.

### When the webhook stops

The integration checks the webhook every hour and after each reconnect. If somebody deleted it on the console, or if the address of Home Assistant has changed, the integration registers it again. After a failure it retries in 30 seconds, then with growing delays of up to 30 minutes.

A new firewall rule can also block the deliveries while the webhook still exists. The integration then finds out at the next Ring in the system log, so this first Ring is late, a missed one by about a minute. If more than 2 minutes have passed by then, the doorbell stays silent, because the visitor has left. From then on the system log takes over and the integration registers a new webhook. A notice under **Settings > System > Repairs** lists what to check, and disappears with the next delivery.

[ADR 0003](adr/0003-rings-per-call-target.md) explains why Rings work this way.

## What the integration repairs

| Problem | What happens |
| --- | --- |
| The webhook was deleted, the address changed, or it could not be registered | It is registered again, see [above](#when-the-webhook-stops) |
| The webhook stops delivering | The system log takes over until a new webhook works |
| The token is refused | The old one is tried again, and Home Assistant asks for a new one after 5 refusals |
| The connection is gone for less than 10 seconds | The entities stay available |
| A change was not announced | The hourly read picks it up |
| The console has a new IP address | The integration usually follows, see [Setup](setup.md#how-the-console-is-found) |
| The video stream stops or sends nothing for 15 seconds | It is started again. If it is still down after 10 minutes, a notice appears until it is back. |
| UniFi Protect does not answer | Talkback and the small video channels pause until it does |
| The port of a HomeKit doorbell is in use | A notice appears, and the integration tries again in the background |
| A picture for Apple Home fails or takes too long | The video buffer, UniFi Protect and the stream are tried in turn, then the last picture of up to 90 seconds ago is shown. If there is none, a quick one without the night picture is shown, but not before the time is almost up, as it is nearly black. The same goes for a Ring: no picture from before it is shown |
| An iPhone disappears during a live view | The live view ends after 30 seconds of silence |
| HomeKit does not start | Everything else keeps working |

## Performance

Home Assistant often runs on a small computer, so the integration normally copies video without encoding it again, and all HomeKit doorbells share one video buffer. [Pull request 57](https://github.com/huelsevoort/access-intercom-homeassistant/pull/57) lowered the load further:

| What | Before | Now |
| --- | --- | --- |
| Video buffer, share of one processor core in Home Assistant | 0.78 % | 0.23 to 0.28 % |
| Video buffer, how often it wakes Home Assistant in 15 seconds | 1665 times | about 100 times |
| Snapshot from the video buffer, video read | 8288 KiB | 155 KiB |
| Motion detection, processor time of FFmpeg per minute of video | 768 ms | 515 ms |
| Motion detection, processor time in Home Assistant per frame | 0.206 ms | 0.01 ms |
| System log after a restart, once the webhook has delivered | every 5 seconds until somebody rings | every 5 minutes |

We measured this in a cloud container with a test stream of 6.8 Mbps. On a Raspberry Pi with a real Intercom, the numbers will differ. The first two rows count the work inside Home Assistant and leave out FFmpeg, which copies the video in its own process.

The video buffer runs while recording is on in Apple Home, and motion detection runs if you turn it on. In the dark, and only with the night picture on, a second buffer keeps the last seconds of the Medium channel (`night_video_buffer` in the diagnostics). Night previews are made of it, and so is the live view where no video chip can take over. Without them, video is read only when somebody needs a picture.

Rings by webhook arrived in under a second on a real console with Access 4.3.

### Night picture and info cards

The [night picture](homekit.md#night-picture) and [info cards](homekit.md#info-cards) in the live view need the video to be encoded again while someone is watching. We measured this on a Raspberry Pi 4 with an artificial video, where 100 % is one of its four cores. Its video chip did the encoding:

| Night picture with an info card, 960x1280 at 15 pictures per second | Processor |
| --- | --- |
| From the High channel, which the video chip decodes and brightens | 145 % |
| From the Medium channel, which the processor decodes and brightens | 178 % |

Not one of 144 pictures was missing with the High channel. The other apps on that Raspberry Pi kept running, and all in all it was 67 % busy, instead of 73 % with the Medium channel. With three devices at once it was up to 75 %, and 5 of 282 pictures were missing.

The cards are cheap, because only the lines that have cards are laid over the picture. Cards on one or two lines take 8 % of a core, and one layer over the whole picture would take 19 %.

Without the video chip, the processor does everything:

| Live view, 960x1280 at 15 pictures per second | Processor | Speed |
| --- | --- | --- |
| Night picture from the Medium channel (with a UniFi OS API key) | 176 % | 1.30 times real time |
| Night picture from the High channel | 214 % | 1.12 times real time |
| Info cards by day | 129 % | keeps up |

The High channel barely keeps up then, so without the chip and without an API key the integration uses 768x1024.

A night preview takes about 1.6 seconds. While somebody watches the night picture live it takes longer than the Home app waits, and the live view loses pictures. So previews are up to 30 seconds old then, except after a Ring. For the same reason the picture settings on **Auto** look at the picture only once an hour then instead of every 5 minutes, and learning the empty yard after motion waits.

By day, the video chip of the Raspberry Pi takes over: it decodes and encodes the video, and the pictures never leave its memory. A small program of its own (`hap/chip.py`) hands them from one part of the chip to the other and writes only the pixels of the cards:

| Live view by day | Processor |
| --- | --- |
| Copied, no cards, 1200x1600 at 30 pictures per second | 15 % |
| One card, video chip, 1200x1600 at 30 pictures per second | 59 to 64 % |
| One card, video chip, 960x1280 at 30 pictures per second | 34 to 36 % |

We measured each of them twice. In the run with 59 %, FFmpeg took 25 % to read the video and convert the sound, the small program 22 %, and FFmpeg 12 % to send the video. The chip delays the picture by about 50 ms, and by up to half a second in the first two seconds.

In a real live view with cards from the Medium channel, watched on a Mac through a VPN, the Raspberry Pi sent 30 pictures per second. Between two pictures were 33 ms in the middle, up to 43 ms for 95 % of them, and 79 ms at most. The Mac reported 2 lost packets in a minute, asked for a new keyframe 4 times and got 3 of them at once.

At night, the chip and the processor share the work. The chip decodes the High channel, makes it 960x1280 and lifts the shadows while it does. FFmpeg then only removes the grain, on the processor, and hands the picture back to the same program. That writes the cards into it and lets the chip encode it, so the night picture also gets a new keyframe on request, a bitrate that follows the connection, and any number of viewers.

The High channel is worth this in the dark. The Intercom gives it 6 Mbit/s there and the Medium channel 1.2, which is not enough for fine detail. We recorded both at the same time for three minutes of a real night and compared what the filters leave of the finest detail that does not move: 94 % from the High channel, and 15 % from the Medium channel.

If the chip cannot decode the High channel, the night picture is made of the Medium channel, and if it fails while it does, for ten minutes. The processor then decodes the video and does all of the filtering, one picture at a time. FFmpeg's usual way, several at once, would make each picture a quarter of a second later.

A live view through the chip starts with the video buffer that recordings use (`hap/prebuffer.py`). The chip shows the last keyframe at once. Then it decodes everything that came since and shows only about 15 pictures per second of it, which lets it decode about 70 per second, until it has caught up. A video counts as behind once 15 pictures are on their way through the chip. The chip takes in many pictures before it works on them, so the program counts those too. Meanwhile, FFmpeg connects to the Intercom. As both videos have the same pictures, the program changes over at one that is in both, so nothing is missing and nothing comes twice. We measured this on a Raspberry Pi 4 with an artificial video of 1200x1600: the first picture leaves the chip after 0.1 seconds, and it catches up with 5 seconds in 2.1 to 2.4 seconds. By day the buffer has the High channel only. Medium and Low are made of it by the chip's picture processors, which takes 6 ms per picture.

The night picture starts from the same buffer in the same way. In the lab its first picture took 1.7 seconds, and the video was live after 2. If it is made of the Medium channel, it starts from the second buffer. FFmpeg then reads the keyframe and all that came since, decodes that as fast as it can, and filters only the first picture and those less than 0.6 seconds old.

The camera compresses the dark of the Medium channel into coarse blocks of 16x16, which brightening makes visible. The filter removes them by averaging over time, but it has seen nothing yet when a live view starts. So it learns faster in the first second and smooths each picture a little more. We compared this on three minutes of a real night, at three starts: the edges of the blocks now fade in 0.2 seconds as far as they did in 3 seconds before. The High channel has no such blocks, so there it is not needed.

If several devices watch, one program makes the video for all of them (`hap/shared_video.py`). It decodes the High channel once. The Pi 4 has two picture processors with two results each, so the same decoded picture becomes High, Medium and Low, each with its own cards, its own encoder and its own bitrate. A picture processor makes its second result only together with the first, so if somebody watches Low but nobody Medium, it makes both and one is thrown away. A quality is made only while somebody watches it, and it can come and go without interrupting the others. If the chip does not keep up with one of them, only that one leaves out pictures, so the video is never late.

FFmpeg packs and encrypts the video for each device, but sends all packets of a picture at once, more than 100 for a keyframe. Two devices outside of the Intercom's network both get their video through the same Home hub. With two keyframes at the same moment, the second device lost up to 24 % of the packets in a second, asked for a new keyframe, and lost packets of that one as well. So the small program takes the packets from FFmpeg and spreads those of a large picture over 25 milliseconds or a bit more, while a small one goes out at once. We measured this on a Raspberry Pi 4 with an artificial video for two devices: before, up to 63 packets went to each of them within a millisecond and 97 within five, now 18 and 36. The largest keyframe, with 99 packets, takes 50 to 63 milliseconds.

A device can change to another quality on the way. The program makes both for a moment, and the device goes on with the next keyframe of the new one, with the same stream and continuous times. `hap/bandwidth.py` decides when: after a loss, if the bitrate stays below 1.25 times what the next smaller quality needs for three seconds, that one looks better.

There is never a second decoder. The chip has 76 MB of memory of its own on a Raspberry Pi 4, also with Home Assistant OS, and that is not enough for two decoders with pictures of this size: the second one never answers, and only a restart of the whole Raspberry Pi helps. So only one of these programs runs at a time, and it asks the chip's firmware how much memory is left before it starts the decoder or another encoder. We measured what each part takes, on a Raspberry Pi 4 with 55 MB free:

| Part | The chip's memory |
| --- | --- |
| Decoder with the picture processors, High | 18 to 20 MB |
| Encoder for High, 1200x1600 | 21 MB |
| Encoder for 960x1280 | 15 MB |
| Encoder for 720x960 | 9 MB |
| Encoder for Low, 360x480 | 5 MB |

So High fits next to 720x960, but not next to the 960x1280 of the camera's Medium channel. That is why Medium has 720x960 pixels when the chip makes it by day. The processor cannot help with 960x1280: next to High it made only 5 to 6 of 30 pictures per second. But it can make Low (libx264 through PyAV, which Home Assistant has for its streams): 1 ms to read a picture out of the chip's memory and 6.5 ms to encode it, on a thread of its own. Next to all the rest it takes up to twice as long, so the processor makes only 15 pictures per second. If somebody watches Medium and Low and High comes later, the processor takes Low over at a keyframe, and the chip gets it back once there is room.

The program gives the finished video to one FFmpeg for each device, which encrypts and sends it, and the camera's sound to a second one, because every device has its own key and its own sound format. A device that joins starts at a keyframe the chip makes for it. If the FFmpeg of one device gets stuck, only that one is started again, and the others notice nothing.

## Device page

The page of an Intercom or an Intercom Viewer shows its firmware, its serial number and a link to UniFi Access. The serial number is the MAC address, which UniFi Access also uses as the id of the device.

UniFi Access cannot be asked for the firmware directly. The integration takes it from the newest `access.device.upgrade` entry of the last year in the system log, and later from messages about the device. A device without an update in the last year shows no firmware until its first message.

## Specification

The specifications are issue [#23](https://github.com/huelsevoort/access-intercom-homeassistant/issues/23) for UniFi Access and issue [#35](https://github.com/huelsevoort/access-intercom-homeassistant/issues/35) for the HomeKit doorbell.
