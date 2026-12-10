"""Test Winix device manager updates."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.winix.driver import WinixTransientError
from custom_components.winix.manager import WinixManager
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
