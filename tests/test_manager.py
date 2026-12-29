"""Test Winix device manager and per-device coordinators."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from freezegun.api import FrozenDateTimeFactory
from multidict import CIMultiDict
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.winix.const import LOGGER, WINIX_DOMAIN
from custom_components.winix.device_wrapper import WinixDeviceWrapper
from custom_components.winix.driver import WinixRateLimitError, WinixTransientError
from custom_components.winix.manager import WinixDeviceCoordinator, WinixManager
from custom_components.winix.stub import MyWinixDeviceStub
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed


def _coordinator(update: AsyncMock, setting_up: bool = False) -> SimpleNamespace:
    """Build a stand-in for a device coordinator around a wrapper update."""
    return SimpleNamespace(
        device_wrapper=SimpleNamespace(
            update=update, device_stub=SimpleNamespace(alias="Bedroom purifier")
        ),
        _retry_on_error=False,
        _setting_up=lambda: setting_up,
    )


async def test_transient_error_retries_once_then_resumes_polling() -> None:
    """A transient error retries after 15 s, then waits for the regular poll."""
    error = WinixTransientError("device unavailable")
    coordinator = _coordinator(AsyncMock(side_effect=error))

    with pytest.raises(
        UpdateFailed, match="Transient error updating `Bedroom purifier`"
    ) as first:
        await WinixDeviceCoordinator._async_update_data(coordinator)  # noqa: SLF001
    assert first.value.retry_after == 15
    assert first.value.__cause__ is error

    with pytest.raises(
        UpdateFailed, match="Retry failed updating `Bedroom purifier`"
    ) as second:
        await WinixDeviceCoordinator._async_update_data(coordinator)  # noqa: SLF001
    assert second.value.retry_after is None
    assert coordinator._retry_on_error is False  # noqa: SLF001


async def test_success_clears_the_retry() -> None:
    """A successful read after a transient error restores the 15 s retry."""
    coordinator = _coordinator(AsyncMock())
    coordinator._retry_on_error = True  # noqa: SLF001

    await WinixDeviceCoordinator._async_update_data(coordinator)  # noqa: SLF001

    coordinator.device_wrapper.update.assert_awaited_once()
    assert coordinator._retry_on_error is False  # noqa: SLF001


async def test_rate_limited_device_is_skipped_quietly_after_setup() -> None:
    """After setup, a rate-limited device keeps its state without an error."""
    coordinator = _coordinator(
        AsyncMock(side_effect=WinixRateLimitError("status read paused", 630))
    )
    coordinator._retry_on_error = True  # noqa: SLF001

    await WinixDeviceCoordinator._async_update_data(coordinator)  # noqa: SLF001

    assert coordinator._retry_on_error is False  # noqa: SLF001


async def test_setup_waits_for_rate_limited_device() -> None:
    """Setup is retried once the device can be read, naming the device."""
    coordinator = _coordinator(
        AsyncMock(side_effect=WinixRateLimitError("status read paused", 630)),
        setting_up=True,
    )

    with pytest.raises(UpdateFailed, match="`Bedroom purifier`") as err:
        await WinixDeviceCoordinator._async_update_data(coordinator)  # noqa: SLF001

    assert err.value.retry_after == 630


def _device_stub(number: int) -> MyWinixDeviceStub:
    return MyWinixDeviceStub(
        id=f"device_{number}",
        mac=f"mac_{number}",
        alias=f"Purifier {number}",
        location_code="",
        filter_replace_date="",
        model="",
        model_id="C545",
        sw_version="",
        product_group="Air01",
    )


async def test_three_devices_with_blocked_connection_checks_still_update(
    caplog,
) -> None:
    """Every connection check returns 429, and each device still loads its state."""

    async def get(url, headers=None):
        if "/connsttus/" in url:
            response = Mock()
            response.raise_for_status.side_effect = aiohttp.ClientResponseError(
                request_info=Mock(),
                history=(),
                status=429,
                headers=CIMultiDict({"Retry-After": "600"}),
            )
            return response
        return Mock(
            json=AsyncMock(
                return_value={"body": {"data": [{"attributes": {"A02": "1"}}]}}
            )
        )

    client = SimpleNamespace(get=AsyncMock(side_effect=get))
    wrappers = [
        WinixDeviceWrapper(client, _device_stub(number), LOGGER, "id")
        for number in (1, 2, 3)
    ]

    for wrapper in wrappers:
        coordinator = SimpleNamespace(
            device_wrapper=wrapper, _retry_on_error=False, _setting_up=lambda: True
        )
        await WinixDeviceCoordinator._async_update_data(coordinator)  # noqa: SLF001

    assert all(wrapper.is_connected for wrapper in wrappers)
    for number in (1, 2, 3):
        assert f"Purifier {number}: Winix rate-limited the connection check" in (
            caplog.text
        )


async def test_reload_reuses_poll_limiters_and_builds_coordinators() -> None:
    """Rebuilding the devices keeps their rate-limit state; each gets a coordinator."""
    manager = SimpleNamespace(
        hass=SimpleNamespace(data={}, async_add_executor_job=AsyncMock()),
        _entry=Mock(),
        _auth_response=SimpleNamespace(access_token="token", id_token="id"),
        _client=Mock(),
        _update_interval=timedelta(seconds=125),
        models=Mock(get_filter_max_life=Mock(return_value=4000)),
    )

    with (
        patch("custom_components.winix.manager.WinixAccount"),
        patch(
            "custom_components.winix.manager.Helpers.get_device_stubs",
            AsyncMock(return_value=[_device_stub(1), _device_stub(2)]),
        ),
        patch("custom_components.winix.manager.WinixDeviceCoordinator") as built,
    ):
        await WinixManager.prepare_devices_wrappers(manager)
        first = [w._driver._limiter for w in manager._device_wrappers]  # noqa: SLF001
        await WinixManager.prepare_devices_wrappers(manager)
        second = [w._driver._limiter for w in manager._device_wrappers]  # noqa: SLF001

    assert first == second
    assert first[0] is not first[1]
    assert set(manager._coordinators) == {"device_1", "device_2"}  # noqa: SLF001
    assert built.call_count == 4


async def test_shutdown_shuts_down_each_coordinator() -> None:
    """The manager shuts down all of its per-device coordinators."""
    coordinators = {
        "device_1": SimpleNamespace(async_shutdown=AsyncMock()),
        "device_2": SimpleNamespace(async_shutdown=AsyncMock()),
    }
    manager = SimpleNamespace(_coordinators=coordinators)

    await WinixManager.async_shutdown(manager)

    for coordinator in coordinators.values():
        coordinator.async_shutdown.assert_awaited_once()


async def test_refresh_after_command_restarts_only_that_devices_timer(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A refresh requested for one device replaces its next poll; others keep theirs."""
    entry = MockConfigEntry(domain=WINIX_DOMAIN)
    entry.add_to_hass(hass)
    updates = {name: AsyncMock() for name in ("commanded", "other")}
    coordinators = {
        name: WinixDeviceCoordinator(
            hass,
            entry,
            SimpleNamespace(update=update, device_stub=SimpleNamespace(alias=name)),
            timedelta(seconds=125),
        )
        for name, update in updates.items()
    }
    for coordinator in coordinators.values():
        coordinator.async_add_listener(lambda: None)

    async def advance(seconds: int) -> None:
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    await advance(60)
    await coordinators["commanded"].async_request_refresh()
    assert updates["commanded"].await_count == 1
    assert updates["other"].await_count == 0

    # 130 s: only the other device was due; the commanded one was read at 60 s.
    await advance(70)
    assert updates["other"].await_count == 1
    assert updates["commanded"].await_count == 1

    # 190 s: 125 s after its refresh, the commanded device polls again.
    await advance(60)
    assert updates["commanded"].await_count == 2

    for coordinator in coordinators.values():
        await coordinator.async_shutdown()
