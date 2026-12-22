"""One HAP accessory server per HomeKit doorbell: own port, pairing and state."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, override

from pyhap.accessory_driver import AccessoryDriver
from pyhap.loader import Loader

from .accessory import AccessoryInfo, DoorbellHooks, IntercomDoorbell
from .camera_picture import CameraPicture
from .ffmpeg import Sources
from .prebuffer import TsPrebuffer

_LOGGER = logging.getLogger(__name__)


class DoorbellDriver(AccessoryDriver):
    """HAP-python's driver, fit for an event loop that is not its own.

    It tells the host when the pairing changes (show / dismiss the setup
    code), and stopping it cannot block the loop.
    """

    def __init__(
        self,
        *,
        on_pairing_changed: Callable[[bool], None],
        **kwargs: Any,  # noqa: ANN401
    ) -> None:
        """Pass everything else to HAP-python."""
        super().__init__(**kwargs)
        self._on_pairing_changed = on_pairing_changed

    @override
    def async_persist(self) -> None:
        """Save the state in the background.

        HAP-python (6.0.1) takes a write off its list one turn of the event
        loop after it is done. ``async_stop`` waits until the list is empty,
        and waiting for finished writes gives the loop no turn: a stop at that
        moment never ends and freezes all of Home Assistant. Here a write
        leaves the list before it is done.
        """

        async def write() -> None:
            try:
                await self.loop.run_in_executor(None, self.persist)
            finally:
                self._persist_tasks.discard(task)

        task = self.loop.create_task(write())
        self._persist_tasks.add(task)

    @override
    def pair(
        self,
        client_username_bytes: bytes,
        client_public: bytes,
        client_permissions: bytes,
    ) -> bool:
        """Persist the pairing, then report paired."""
        success: bool = super().pair(
            client_username_bytes, client_public, client_permissions
        )
        if success:
            self._on_pairing_changed(True)  # noqa: FBT003
        return success

    @override
    def unpair(self, client_uuid: Any) -> None:
        """Drop a pairing; report unpaired once the last one is gone."""
        super().unpair(client_uuid)
        if not self.state.paired:
            self._on_pairing_changed(False)  # noqa: FBT003


class DoorbellServer:
    """Build, start and stop one HomeKit doorbell.

    ``setup`` reads the state file, so call it in an executor; ``async_start``
    and ``async_stop`` run on the event loop the driver was given.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        name: str,
        sources: Callable[[], Sources],
        address: str,
        port: int,
        persist_file: str,
        hooks: DoorbellHooks,
        lock: bool,
        pictures: CameraPicture,
        info: AccessoryInfo,
        loop: asyncio.AbstractEventLoop,
        on_pairing_changed: Callable[[bool], None],
        async_zeroconf_instance: Any = None,  # noqa: ANN401
        zeroconf_server: str | None = None,
        advertise: bool = True,
        ffmpeg: str = "ffmpeg",
        prebuffer: TsPrebuffer | None = None,
        loader: Loader | None = None,
    ) -> None:
        """Create the driver and the accessory; nothing listens yet.

        Without ``loader``, HAP-python reads its service definitions from disk
        right here.
        """
        self.driver = DoorbellDriver(
            on_pairing_changed=on_pairing_changed,
            loop=loop,
            address=address,
            port=port,
            persist_file=persist_file,
            async_zeroconf_instance=async_zeroconf_instance,
            zeroconf_server=zeroconf_server,
            advertise=advertise,
            loader=loader,
        )
        self.accessory = IntercomDoorbell(
            self.driver,
            name,
            sources=sources,
            address=address,
            hooks=hooks,
            lock=lock,
            pictures=pictures,
            ffmpeg=ffmpeg,
            prebuffer=prebuffer,
        )
        self.accessory.set_info_service(
            manufacturer=info.manufacturer,
            model=info.model,
            serial_number=info.serial_number,
            firmware_revision=info.firmware_revision,
        )

    def setup(self) -> None:
        """Load (or create) the state file; blocking I/O."""
        self.driver.add_accessory(self.accessory)

    @property
    def paired(self) -> bool:
        """Whether a Home is paired."""
        return bool(self.driver.state.paired)

    @property
    def pincode(self) -> str:
        """The setup code, ``123-45-678``."""
        return str(self.driver.state.pincode.decode())

    @property
    def setup_uri(self) -> str:
        """The ``X-HM://`` URI for the setup QR code."""
        return str(self.accessory.xhm_uri())

    async def async_start(self) -> None:
        """Listen and advertise."""
        await self.driver.async_start()

    async def async_stop(self) -> None:
        """Stop serving; the state file stays."""
        await self.driver.async_stop()
