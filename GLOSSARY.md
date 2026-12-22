# UniFi Access Intercom

A Home Assistant integration for the UniFi Access Intercom G3 door station, built on the official UniFi Access developer API.

## Language

**Intercom**:
A UniFi Access Intercom G3 door station that visitors use to ring a **Call target**.
_Avoid_: Door station, doorbell (as a device name), reader

**Access chain**:
The **Intercom** together with the devices directly wired to it: its **Intercom Viewer**(s) and the **Door**(s) it releases, including their lock and door position sensor. The integration's scope.
_Avoid_: Setup, system, site

**Intercom Viewer**:
An indoor UniFi Access screen that answers **Rings** from an **Intercom**.
_Avoid_: Indoor station, monitor, viewer panel

**Door**:
A door in UniFi Access that an **Intercom** can release, with its lock and door position sensor.
_Avoid_: Lock (as a synonym for the whole door), gate

**Call target**:
An entry in the directory of one or more **Intercoms** that a visitor selects to ring. It rings its own set of recipients (**Intercom Viewers** and/or Access app users), not necessarily one Access user.
_Avoid_: Directory person, recipient, receiver, door guard

**Ring**:
One visitor-initiated call from an **Intercom** to a **Call target**.
_Avoid_: Doorbell press, call event

**Talkback**:
Voice sent from a person's phone, tablet or Mac to the **Intercom**'s speaker while answering a **Ring**.
_Avoid_: Two-way audio, intercom audio, backchannel

**HomeKit doorbell**:
A video doorbell that the integration itself publishes in Apple Home for one **Call target**, rung by that **Call target**'s **Rings**, with live video, recordings, **Talkback** and the **Door**'s lock.
_Avoid_: HomeKit camera, bridged doorbell, accessory (as a user-facing name)

**Camera picture**:
A still picture of what the **Intercom**'s camera sees.
_Avoid_: Snapshot, still, thumbnail

**Preview**:
The **Camera picture** that Apple Home shows for a **HomeKit doorbell** outside the live view.
_Avoid_: Snapshot, HomeKit picture

**Look**:
How the owner wants the picture in Apple Home: brightness, shadows, contrast, saturation, white balance, sharpness and noise reduction. Day and night each have their own, chosen by hand or automatically; the white balance only by hand. Shown to users as "Picture settings".
_Avoid_: Image processing, filter, profile
