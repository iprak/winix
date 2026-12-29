"""The Winix component."""

from datetime import datetime, timedelta

from winix import WinixAccount, auth

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HassJob, HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util.hass_dict import HassKey

from .const import LOGGER, WINIX_DOMAIN
from .device_wrapper import WinixDeviceWrapper
from .driver import PollLimiter, WinixRateLimitError, WinixTransientError
from .helpers import Helpers
from .model import ModelsInfo

RETRY_INTERVAL_SECONDS = 15
STATE_REFRESH_DELAY = 4

# Kept for the life of Home Assistant, so reloads and setup retries don't
# forget a device's rate-limit pause or the polls it already made.
POLL_LIMITERS: HassKey[dict[str, PollLimiter]] = HassKey(
    f"{WINIX_DOMAIN}_poll_limiters"
)


class WinixEntity(CoordinatorEntity):
    """Represents a Winix entity."""

    _attr_has_entity_name = True
    _attr_attribution = "Data provided by Winix"

    def __init__(
        self, wrapper: WinixDeviceWrapper, coordinator: WinixDeviceCoordinator
    ) -> None:
        """Initialize the Winix entity."""
        super().__init__(coordinator)

        device_stub = wrapper.device_stub

        self._mac = device_stub.mac.lower()
        self.device_wrapper = wrapper

        self._attr_device_info = DeviceInfo(
            identifiers={(WINIX_DOMAIN, self._mac)},
            name=f"Winix {device_stub.alias}",
            manufacturer="Winix",
            model=device_stub.model,
            model_id=device_stub.model_id,
            sw_version=device_stub.sw_version,
        )

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self.device_wrapper.is_connected

    def _async_write_state_and_schedule_refresh(self) -> None:
        """Write optimistic state and schedule a delayed coordinator refresh."""
        self.async_write_ha_state()
        async_call_later(
            self.hass,
            STATE_REFRESH_DELAY,
            HassJob(self._async_refresh, cancel_on_shutdown=True),
        )

    async def _async_refresh(self, _: datetime) -> None:
        """Refresh device state from the coordinator."""
        await self.coordinator.async_request_refresh()

        # Notify related entities such as the brightness selection.
        if self.device_wrapper.features.supports_brightness_level:
            self.coordinator.async_update_listeners()


class WinixDeviceCoordinator(DataUpdateCoordinator[None]):
    """Poll one Winix device on its own schedule.

    Winix rate-limits each device separately, so each device has its own
    coordinator: a refresh requested after a command reads only that device
    and restarts its poll timer, and a failure on one device doesn't affect
    the others.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device_wrapper: WinixDeviceWrapper,
        update_interval: timedelta,
    ) -> None:
        """Initialize the coordinator for one device."""
        self.device_wrapper = device_wrapper
        self._retry_on_error = False

        super().__init__(
            hass,
            LOGGER,
            name=f"Winix {device_wrapper.device_stub.alias}",
            update_interval=update_interval,
            config_entry=entry,
        )

    async def _async_update_data(self) -> None:
        """Fetch the latest state of the device."""
        alias = self.device_wrapper.device_stub.alias
        try:
            await self.device_wrapper.update()
        except WinixRateLimitError as err:
            # Entities are created from the first refresh, so setup waits
            # until the device can be read rather than leave it without them.
            if self._setting_up():
                raise UpdateFailed(
                    f"Winix rate limit for `{alias}`: {err}",
                    retry_after=err.retry_after,
                ) from err
            # The device keeps its last state and is read again at the first
            # regular poll after the delay.
            LOGGER.debug(
                "%s: skipping this poll (%s); next read in %.0f s or later",
                alias,
                err,
                err.retry_after,
            )
        except WinixTransientError as err:
            if not self._retry_on_error:
                self._retry_on_error = True
                raise UpdateFailed(
                    f"Transient error updating `{alias}` ({err}), will retry in {RETRY_INTERVAL_SECONDS} seconds",
                    retry_after=RETRY_INTERVAL_SECONDS,
                ) from err

            self._retry_on_error = False
            raise UpdateFailed(
                f"Retry failed updating `{alias}` ({err}), resuming normal polling"
            ) from err

        self._retry_on_error = False

    def _setting_up(self) -> bool:
        """Return True during the refresh that sets up the config entry."""
        return (
            self.config_entry is not None
            and self.config_entry.state is ConfigEntryState.SETUP_IN_PROGRESS
        )


class WinixManager:
    """Representation of the Winix device manager."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        auth_response: auth.WinixAuthResponse,
        scan_interval: int,
        client,
    ) -> None:
        """Initialize the manager."""

        self.hass = hass
        self._entry = entry
        # Always initialize _device_wrappers in case async_prepare_devices_wrappers
        # was not invoked.
        self._device_wrappers: list[WinixDeviceWrapper] = []
        self._coordinators: dict[str, WinixDeviceCoordinator] = {}
        self._auth_response = auth_response
        self._client = client
        self._update_interval = timedelta(seconds=scan_interval)
        self.models: ModelsInfo = ModelsInfo()

    async def async_config_entry_first_refresh(self) -> None:
        """Read every device once while the config entry is set up.

        Raises ConfigEntryNotReady when a device cannot be read, so setup is
        retried instead of creating entities without that device's state.
        """
        for coordinator in self._coordinators.values():
            await coordinator.async_config_entry_first_refresh()

    async def async_shutdown(self) -> None:
        """Shut down every device coordinator."""
        for coordinator in self._coordinators.values():
            await coordinator.async_shutdown()

    def get_coordinator(self, wrapper: WinixDeviceWrapper) -> WinixDeviceCoordinator:
        """Return the coordinator that polls a device."""
        return self._coordinators[wrapper.device_stub.id]

    def update_features(self) -> None:
        """Update the supported features based on the current state."""
        for wrapper in self._device_wrappers:
            wrapper.update_features()

    async def prepare_devices_wrappers(
        self, access_token: str = "", id_token: str = ""
    ) -> None:
        """Prepare device wrappers.

        Raises WinixException.
        """
        self._device_wrappers = []  # Reset device_stubs
        self._coordinators = {}

        token = access_token or self._auth_response.access_token
        id_tok = id_token or self._auth_response.id_token
        uuid = WinixAccount(token).get_uuid()

        # Don't log the failure exceptions here, they are logged in the caller. Just raise them up.
        device_stubs = await Helpers.get_device_stubs(self._client, token, uuid)

        # boto3 call must run in an executor thread (synchronous I/O).
        identity_id = await self.hass.async_add_executor_job(
            Helpers.get_identity_id_sync, id_tok
        )

        if device_stubs:
            limiters = self.hass.data.setdefault(POLL_LIMITERS, {})
            for device_stub in device_stubs:
                try:
                    wrapper = WinixDeviceWrapper(
                        self._client,
                        device_stub,
                        LOGGER,
                        identity_id,
                        limiters.setdefault(device_stub.id, PollLimiter()),
                    )
                except ValueError as err:
                    LOGGER.warning("Skipping device: %s", err)
                    continue

                try:
                    await wrapper.async_initialize(token, uuid, self.models)
                except Exception as err:
                    LOGGER.warning(
                        "Failed to initialize device %s: %s", device_stub.alias, err
                    )
                    raise

                self._device_wrappers.append(wrapper)
                self._coordinators[device_stub.id] = WinixDeviceCoordinator(
                    self.hass, self._entry, wrapper, self._update_interval
                )

            LOGGER.info("%d devices found", len(self._device_wrappers))
        else:
            LOGGER.info("No devices found")

    def get_device_wrappers(self) -> list[WinixDeviceWrapper]:
        """Return the device wrapper objects."""
        return self._device_wrappers
