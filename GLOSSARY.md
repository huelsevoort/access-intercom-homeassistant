# UniFi Access Intercom

A Home Assistant integration for the UniFi Access Intercom G3 door station, built on the official UniFi Access developer API.

## Language

**Intercom**:
A UniFi Access Intercom G3 door station that visitors use to ring a **Call target**.
_Avoid_: Door station, doorbell (as a device name), reader

**Call target**:
An entry in the **Intercom**'s directory that a visitor selects to ring. Whether a call target always corresponds to exactly one Access user is not yet settled.
_Avoid_: Directory person, recipient, receiver, door guard

**Ring**:
One visitor-initiated call from an **Intercom** to a **Call target**.
_Avoid_: Doorbell press, call event
