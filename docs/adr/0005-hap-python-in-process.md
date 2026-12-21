## HomeKit doorbells served in-process with HAP-python 6

The native **HomeKit doorbells** of ADR 0004 run inside Home Assistant on HAP-python, the HAP library HA's own HomeKit Bridge uses, at `>=6.0.1` with Home Assistant 2027.1 as the minimum version. HAP-python 6 already brings what the Bridge does not use: a Speaker service with a decrypted return-audio callback (`talkback`), HomeKit Secure Video over HDS with a pluggable recording producer and an advertised prebuffer, Doorbell and Lock services, and a HAP controller client (`pyhap.client`) that drives an accessory end to end in tests. It shares HA's event loop and zeroconf instance, so the integration stays a single HACS install.

### Considered Options

- **Companion add-on or container with HAP-NodeJS**: mature camera and HKSV support, but a second runtime, no install path for HA Container / Core users, and IPC for Rings, Door state and Talkback.
- **Reusing HA core's `homekit` accessories**: internal API of a core integration that changes without notice, and without Talkback.
- **Pinning `HAP-python==` like our own client library (ADR 0001)**: core's `homekit` pins it too; two different `==` pins in one HA install reinstall each other on every start. A `>=` floor equal to what core ships avoids that.

### Consequences

- HA 2026.12 ships HAP-python 5.2.0; installing 6.x there would swap the version core's HomeKit Bridge runs on. Hence the 2027.1 floor in `manifest.json` / `hacs.json`.
- HAP-python's ready-made prebuffer (`pyhap.media.RecordingMediaDelegate`) reads H.265 only. The **Intercom** streams H.264 with a keyframe every 5 s, so the integration brings its own recording producer with an H.264 prebuffer.
- Every **HomeKit doorbell** is its own accessory server: own TCP port, own pairing, own state file in `.storage`.
