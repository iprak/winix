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

    def __init__(self, wrapper: WinixDeviceWrapper, coordinator: WinixManager) -> None:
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


class WinixManager(DataUpdateCoordinator):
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

        # Always initialize _device_wrappers in case async_prepare_devices_wrappers
        # was not invoked.
        self._device_wrappers: list[WinixDeviceWrapper] = []
        self._auth_response = auth_response
        self._client = client
        self._retry_on_error = False
        self.models: ModelsInfo = ModelsInfo()

        super().__init__(
            hass,
            LOGGER,
            name="WinixManager",
            update_interval=timedelta(seconds=scan_interval),
            config_entry=entry,
        )

    async def _async_update_data(self) -> None:
        """Fetch the latest data from the source. This overrides the method in DataUpdateCoordinator."""

        LOGGER.info("Updating devices")
        update_error: tuple[WinixTransientError, str] | None = None
        rate_limit: tuple[WinixRateLimitError, str] | None = None
        updated_device = False
        for device_wrapper in self._device_wrappers:
            try:
                await device_wrapper.update()
                updated_device = True
            except WinixRateLimitError as err:
                # The device keeps its last state and is read again at the
                # first regular poll after the delay.
                alias = device_wrapper.device_stub.alias
                LOGGER.debug(
                    "%s: skipping this poll (%s); next read in %.0f s or later",
                    alias,
                    err,
                    err.retry_after,
                )
                if rate_limit is None or err.retry_after > rate_limit[0].retry_after:
                    rate_limit = (err, alias)
            except WinixTransientError as err:
                if update_error is None:
                    update_error = (err, device_wrapper.device_stub.alias)

        # Entities are created from the first refresh, so setup waits until
        # every device can be read rather than leave a device without them.
        if rate_limit is not None and self._setting_up():
            err, device_alias = rate_limit
            raise UpdateFailed(
                f"Winix rate limit for `{device_alias}`: {err}",
                retry_after=err.retry_after,
            ) from err

        if update_error is None:
            self._retry_on_error = False
            return

        # The coordinator suppresses listeners on consecutive failures, even if
        # some wrappers refreshed successfully.
        if updated_device and not self.last_update_success:
            self.async_update_listeners()

        err, device_alias = update_error
        if not self._retry_on_error:
            self._retry_on_error = True
            raise UpdateFailed(
                f"Transient error updating `{device_alias}` ({err}), will retry in {RETRY_INTERVAL_SECONDS} seconds",
                retry_after=RETRY_INTERVAL_SECONDS,
            ) from err

        self._retry_on_error = False
        raise UpdateFailed(
            f"Retry failed updating `{device_alias}` ({err}), resuming normal polling"
        ) from err

    def _setting_up(self) -> bool:
        """Return True during the refresh that sets up the config entry."""
        return (
            self.config_entry is not None
            and self.config_entry.state is ConfigEntryState.SETUP_IN_PROGRESS
        )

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

            LOGGER.info("%d devices found", len(self._device_wrappers))
        else:
            LOGGER.info("No devices found")

    def get_device_wrappers(self) -> list[WinixDeviceWrapper]:
        """Return the device wrapper objects."""
        return self._device_wrappers
