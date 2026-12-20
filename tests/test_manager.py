"""Test Winix device manager updates."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from multidict import CIMultiDict
import pytest

from custom_components.winix.const import LOGGER
from custom_components.winix.device_wrapper import WinixDeviceWrapper
from custom_components.winix.driver import WinixRateLimitError, WinixTransientError
from custom_components.winix.manager import WinixManager
from custom_components.winix.stub import MyWinixDeviceStub
from homeassistant.helpers.update_coordinator import UpdateFailed


async def test_update_continues_after_device_error() -> None:
    """All devices are updated before a transient error is raised."""
    failed_update = AsyncMock(side_effect=WinixTransientError("device unavailable"))
    subsequent_update = AsyncMock()
    manager = SimpleNamespace(
        _device_wrappers=[
            SimpleNamespace(
                update=failed_update,
                device_stub=SimpleNamespace(alias="Bedroom purifier"),
            ),
            SimpleNamespace(update=subsequent_update),
        ],
        _retry_on_error=False,
        last_update_success=False,
        async_update_listeners=Mock(),
    )

    with pytest.raises(
        UpdateFailed, match="Transient error updating `Bedroom purifier`.*"
    ) as err:
        await WinixManager._async_update_data(manager)  # noqa: SLF001

    failed_update.assert_awaited_once()
    subsequent_update.assert_awaited_once()
    manager.async_update_listeners.assert_called_once_with()
    assert err.value.__cause__ is failed_update.side_effect
    assert err.value.retry_after == 15


async def test_update_reports_first_of_duplicate_device_errors() -> None:
    """The first failing device identifies the update error while all retry."""
    first_update = AsyncMock(side_effect=WinixTransientError("first unavailable"))
    second_update = AsyncMock(side_effect=WinixTransientError("second unavailable"))
    manager = SimpleNamespace(
        _device_wrappers=[
            SimpleNamespace(
                update=first_update,
                device_stub=SimpleNamespace(alias="Bedroom purifier"),
            ),
            SimpleNamespace(
                update=second_update,
                device_stub=SimpleNamespace(alias="Living room purifier"),
            ),
        ],
        _retry_on_error=False,
        last_update_success=True,
        async_update_listeners=Mock(),
    )

    with pytest.raises(
        UpdateFailed,
        match="Transient error updating `Bedroom purifier`.*first unavailable.*",
    ) as err:
        await WinixManager._async_update_data(manager)  # noqa: SLF001

    first_update.assert_awaited_once()
    second_update.assert_awaited_once()
    manager.async_update_listeners.assert_not_called()
    assert err.value.__cause__ is first_update.side_effect


async def test_partial_success_followed_by_second_failure() -> None:
    """A partial success is published once, then a retry reports normal failure."""
    failed_update = AsyncMock(side_effect=WinixTransientError("device unavailable"))
    successful_update = AsyncMock()
    manager = SimpleNamespace(
        _device_wrappers=[
            SimpleNamespace(
                update=failed_update,
                device_stub=SimpleNamespace(alias="Bedroom purifier"),
            ),
            SimpleNamespace(update=successful_update),
        ],
        _retry_on_error=False,
        last_update_success=False,
        async_update_listeners=Mock(),
    )

    with pytest.raises(UpdateFailed, match="will retry"):
        await WinixManager._async_update_data(manager)  # noqa: SLF001

    manager.async_update_listeners.assert_called_once_with()
    assert manager._retry_on_error is True

    manager.last_update_success = True
    with pytest.raises(UpdateFailed, match="Retry failed updating") as retry_err:
        await WinixManager._async_update_data(manager)  # noqa: SLF001

    assert successful_update.await_count == 2
    assert failed_update.await_count == 2
    manager.async_update_listeners.assert_called_once_with()
    assert manager._retry_on_error is False
    assert retry_err.value.retry_after is None


def _rate_limited_manager(delays, setting_up: bool) -> SimpleNamespace:
    """Build a manager whose devices are rate-limited for the given delays."""
    return SimpleNamespace(
        _device_wrappers=[
            SimpleNamespace(
                update=AsyncMock(
                    side_effect=None
                    if delay is None
                    else WinixRateLimitError(
                        "status reads paused after HTTP 429", delay
                    )
                ),
                device_stub=SimpleNamespace(alias=f"Purifier {index}"),
            )
            for index, delay in enumerate(delays, start=1)
        ],
        _retry_on_error=True,
        _setting_up=lambda: setting_up,
        last_update_success=True,
        async_update_listeners=Mock(),
    )


async def test_rate_limited_devices_are_skipped_quietly_after_setup() -> None:
    """After setup, a rate-limited device keeps its state and others still update."""
    manager = _rate_limited_manager([630, None, 280], setting_up=False)

    await WinixManager._async_update_data(manager)  # noqa: SLF001

    for wrapper in manager._device_wrappers:  # noqa: SLF001
        wrapper.update.assert_awaited_once()
    assert not manager._retry_on_error  # noqa: SLF001


async def test_all_devices_rate_limited_after_setup_is_not_an_error() -> None:
    """Skipped polls do not fail the refresh; regular polling resumes them."""
    manager = _rate_limited_manager([630, 280], setting_up=False)

    await WinixManager._async_update_data(manager)  # noqa: SLF001


async def test_setup_waits_for_rate_limited_device() -> None:
    """Setup is retried once every device can be read, naming the blocked one."""
    manager = _rate_limited_manager([280, None, 630], setting_up=True)

    with pytest.raises(UpdateFailed, match="`Purifier 3`") as err:
        await WinixManager._async_update_data(manager)  # noqa: SLF001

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
    """The reviewer's case: every connection check returns 429, state still loads."""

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
    manager = SimpleNamespace(
        _device_wrappers=wrappers,
        _retry_on_error=False,
        _setting_up=lambda: True,
        last_update_success=True,
        async_update_listeners=Mock(),
    )

    await WinixManager._async_update_data(manager)  # noqa: SLF001

    assert all(wrapper.is_connected for wrapper in wrappers)
    for number in (1, 2, 3):
        assert f"Purifier {number}: Winix rate-limited the connection check" in (
            caplog.text
        )


async def test_reload_reuses_poll_limiters() -> None:
    """Rebuilding the device wrappers keeps each device's rate-limit state."""
    manager = SimpleNamespace(
        hass=SimpleNamespace(data={}, async_add_executor_job=AsyncMock()),
        _auth_response=SimpleNamespace(access_token="token", id_token="id"),
        _client=Mock(),
        models=Mock(get_filter_max_life=Mock(return_value=4000)),
    )

    with (
        patch("custom_components.winix.manager.WinixAccount"),
        patch(
            "custom_components.winix.manager.Helpers.get_device_stubs",
            AsyncMock(return_value=[_device_stub(1), _device_stub(2)]),
        ),
    ):
        await WinixManager.prepare_devices_wrappers(manager)
        first = [w._driver._limiter for w in manager._device_wrappers]  # noqa: SLF001
        await WinixManager.prepare_devices_wrappers(manager)
        second = [w._driver._limiter for w in manager._device_wrappers]  # noqa: SLF001

    assert first == second
    assert first[0] is not first[1]
