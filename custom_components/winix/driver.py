"""The WinixDriver component."""

import asyncio
from collections import deque
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum, unique
from time import monotonic

import aiohttp

from homeassistant.exceptions import HomeAssistantError

from .const import (
    AC_MODE_AUTO,
    AC_MODE_COOL,
    AC_MODE_DEHUMIDIFICATION,
    AC_MODE_FAN_ONLY,
    AC_POWER_DRYING,
    AIRFLOW_HIGH,
    AIRFLOW_LOW,
    AIRFLOW_MEDIUM,
    AIRFLOW_SLEEP,
    AIRFLOW_SUPER,
    AIRFLOW_TURBO,
    ATTR_AC_CURRENT_TEMPERATURE,
    ATTR_AC_FAN_SPEED,
    ATTR_AC_MODE,
    ATTR_AC_POWER,
    ATTR_AC_SWING,
    ATTR_AC_TARGET_TEMPERATURE,
    ATTR_AC_TURBO,
    ATTR_AIR_AQI,
    ATTR_AIRFLOW,
    ATTR_BRIGHTNESS_LEVEL,
    ATTR_CHILD_LOCK,
    ATTR_CURRENT_HUMIDITY,
    ATTR_FILTER_HOUR,
    ATTR_MODE,
    ATTR_PLASMA,
    ATTR_POWER,
    ATTR_POWER_CONSUMPTION,
    ATTR_TARGET_HUMIDITY,
    ATTR_TIMER,
    ATTR_UV_SANITIZE,
    ATTR_WATER_TANK,
    AUTO_DRY_VALUE,
    LOGGER,
    MODE_AUTO,
    MODE_CLOTHES,
    MODE_CONTINUOUS,
    MODE_MANUAL,
    MODE_QUIET,
    MODE_SHOES,
    OFF_VALUE,
    ON_VALUE,
)

# Modified from https://github.com/hfern/winix to support async operations

RETRY_DELAY = 1  # seconds
POLL_WINDOW_SECONDS = 600
MAX_POLLS_PER_WINDOW = 8
RATE_LIMIT_GRACE_SECONDS = 30

HEADERS = {
    "User-Agent": "Dart/3.11 (dart:io)",
}


class WinixTransientError(HomeAssistantError):
    """Raised for transient network errors that may resolve on retry."""


class WinixRateLimitError(WinixTransientError):
    """Raised when a device's state cannot be read until a delay passes."""

    def __init__(self, message: str, retry_after: float) -> None:
        """Carry the delay to the coordinator."""
        super().__init__(message)
        self.retry_after = retry_after


class PollLimiter:
    """Keep one device's status reads under the Winix rate limit.

    Winix counts each status URL of a device separately, and requests sent
    while a URL is blocked extend the block, so a paused URL gets no requests
    until its pause ends. The limiter is kept outside the driver so a reload or
    a setup retry, which rebuild the drivers, does not forget it.
    """

    CONNECTION = "connection check"
    STATE = "status read"

    def __init__(self) -> None:
        """Start with no polls counted and no URL paused."""
        self._polls: deque[float] = deque()
        self._resume_at: dict[str, float] = {}

    def remaining_pause(self, url: str) -> float:
        """Return the seconds left in the pause for a URL, or 0."""
        return max(0.0, self._resume_at.get(url, 0.0) - monotonic())

    def pause(self, url: str, retry_after: float) -> float:
        """Pause a URL for Retry-After plus a grace period; return the pause."""
        delay = retry_after + RATE_LIMIT_GRACE_SECONDS
        self._resume_at[url] = monotonic() + delay
        return delay

    def start_poll(self) -> None:
        """Count a poll, or raise if the device's state cannot be read yet.

        Every poll counts, including the ones requested after a command.
        """
        if wait := self.remaining_pause(self.STATE):
            raise WinixRateLimitError("status reads paused after HTTP 429", wait)
        now = monotonic()
        while self._polls and self._polls[0] <= now - POLL_WINDOW_SECONDS:
            self._polls.popleft()
        if len(self._polls) >= MAX_POLLS_PER_WINDOW:
            raise WinixRateLimitError(
                f"{MAX_POLLS_PER_WINDOW} polls in the last "
                f"{POLL_WINDOW_SECONDS // 60} minutes",
                self._polls[0] + POLL_WINDOW_SECONDS - now,
            )
        self._polls.append(now)


def _retry_after(error: aiohttp.ClientResponseError) -> float | None:
    """Read a Retry-After delay in seconds or as an HTTP date."""
    value = error.headers.get("Retry-After", "").strip() if error.headers else ""
    if value.isascii() and value.isdecimal():
        return max(1, int(value))
    if value:
        try:
            retry_at = parsedate_to_datetime(value)
        except ValueError, OverflowError:
            return None
        if retry_at.tzinfo is not None:
            return max(1, (retry_at - datetime.now(UTC)).total_seconds())
    return None


@unique
class BrightnessLevel(Enum):
    """Brightness levels."""

    Level0 = 0
    Level1 = 30
    Level2 = 70
    Level3 = 100


class WinixDriver:
    """Base Winix driver."""

    # pylint: disable=line-too-long
    CTRL_URL = "https://us.api.winix-iot.com/common/control/devices/{deviceid}/{identityid}/{attribute}:{value}"
    STATE_URL = "https://us.api.winix-iot.com/common/event/sttus/devices/{deviceid}"
    CONNECTION_STATE_URL = (
        "https://us.api.winix-iot.com/common/event/connsttus/devices/{deviceid}"
    )
    CONNECTION_STATE_KEY = "connYn"
    CONNECTION_SUCCESS_VALUE = "y"

    category_keys: dict[str, str] | None = None
    state_keys: dict[str, dict[str, str]] | None = None

    def __init__(
        self,
        device_id: str,
        client: aiohttp.ClientSession,
        identity_id: str,
        name: str | None = None,
        limiter: PollLimiter | None = None,
    ) -> None:
        """Create an instance of WinixDriver."""
        self.device_id = device_id
        self._client = client
        self._identity_id = identity_id
        self._name = name or device_id
        self._limiter = limiter or PollLimiter()

    async def _rpc_attr(self, attr: str, value: str) -> None:
        """Make a raw API call with the given attribute code and value.

        Attempt a retry after a delay if the first attempt fails with a 500 or 503 error.
        """

        LOGGER.debug("_rpc_attr attribute=%s, value=%s", attr, value)

        for attempt in range(2):
            try:
                response = await self._client.get(
                    self.CTRL_URL.format(
                        deviceid=self.device_id,
                        identityid=self._identity_id,
                        attribute=attr,
                        value=value,
                    ),
                    headers=HEADERS,
                )
                response.raise_for_status()
                raw_resp = await response.text()
                LOGGER.debug("_rpc_attr response=%s", raw_resp)
            except aiohttp.ClientResponseError as err:
                # These responses are transient and may resolve on retry
                if attempt == 0 and err.status in [500, 503]:
                    await asyncio.sleep(RETRY_DELAY)
                    continue

                raise HomeAssistantError(
                    f"Failed to download data: HTTP {err.status}"
                ) from err

            except aiohttp.ClientError as err:
                raise HomeAssistantError(
                    f"Error communicating with Winix: {err}"
                ) from err
            except TimeoutError as err:
                raise HomeAssistantError("Timeout communicating with Winix") from err
            else:
                break

    async def control(self, category: str, state_key: str) -> None:
        """Control the device using semantic category/state names."""
        await self._rpc_attr(
            self.category_keys[category],
            self.state_keys[category][state_key],
        )

    def _rate_limited(self, url: str, retry_after: float) -> float:
        """Pause a rate-limited URL for this device and return the pause."""
        delay = self._limiter.pause(url, retry_after)
        LOGGER.warning(
            "%s: Winix rate-limited the %s (HTTP 429); pausing it for %.0f s",
            self._name,
            url,
            delay,
        )
        return delay

    async def _check_connection(self) -> bool:
        """Check the device connection before fetching its state."""
        # pylint: disable=pointless-string-statement
        """
        {
            'statusCode': 200,
            'headers': {'resultCode': 'S100', 'resultMessage': 'device connected'},
            'body': {'deviceId': '847207688172_38hfydh49n', 'connYn': 'Y', 'updateTime': 1795417595898, 'sessionId': 'd9143ecd-ece0-40fe-b657-0db41d1d88d7', 'utcDatetime': '2026-11-23 07:06:35.035', 'utcTimestamp': 1795417595, 'deviceGroup': 'Air01', 'modelId': 'C610_US'}
        }
        """

        # A rate-limited connection check is inconclusive, so read the state,
        # which Winix limits separately.
        if wait := self._limiter.remaining_pause(PollLimiter.CONNECTION):
            LOGGER.debug(
                "%s: connection check paused for %.0f s; reading state",
                self._name,
                wait,
            )
            return True
        try:
            response = await self._client.get(
                self.CONNECTION_STATE_URL.format(deviceid=self.device_id),
                headers=HEADERS,
            )
            response.raise_for_status()
            json = await response.json()
        except aiohttp.ClientResponseError as err:
            if err.status == 429:
                if (retry_after := _retry_after(err)) is not None:
                    self._rate_limited(PollLimiter.CONNECTION, retry_after)
                else:
                    LOGGER.debug(
                        "%s: connection check returned HTTP 429 without "
                        "Retry-After; reading state",
                        self._name,
                    )
                return True
            raise WinixTransientError(
                f"Failed to download connection status data: HTTP {err.status}"
            ) from err
        except aiohttp.ClientError as err:
            raise WinixTransientError(f"Error communicating with Winix: {err}") from err
        except TimeoutError as err:
            raise WinixTransientError("Timeout communicating with Winix") from err

        try:
            LOGGER.debug(json)
            connected_payload = json["body"].get(self.CONNECTION_STATE_KEY)
        except Exception as err:  # pylint: disable=broad-except # noqa: BLE001
            LOGGER.error("Error parsing response json, received %s", json, exc_info=err)
            return False
        return (
            isinstance(connected_payload, str)
            and connected_payload.lower() == self.CONNECTION_SUCCESS_VALUE
        )

    async def get_states(self) -> tuple[dict[str, str | int], dict[str, str], bool]:
        """Get the computed state, raw state, and connection state."""
        self._limiter.start_poll()
        if not await self._check_connection():
            return {}, {}, False

        try:
            response = await self._client.get(
                self.STATE_URL.format(deviceid=self.device_id), headers=HEADERS
            )
            response.raise_for_status()
            json = await response.json()
        except aiohttp.ClientResponseError as err:
            if err.status == 429:
                delay = self._rate_limited(
                    PollLimiter.STATE, _retry_after(err) or POLL_WINDOW_SECONDS
                )
                raise WinixRateLimitError(
                    "status read returned HTTP 429", delay
                ) from err
            raise WinixTransientError(
                f"Failed to download data: HTTP {err.status}"
            ) from err
        except aiohttp.ClientError as err:
            raise WinixTransientError(f"Error communicating with Winix: {err}") from err
        except TimeoutError as err:
            raise WinixTransientError("Timeout communicating with Winix") from err

        # pylint: disable=pointless-string-statement
        """
        {
            'statusCode': 200,
            'headers': {'resultCode': 'S100', 'resultMessage': ''},
            'body': {
                'deviceId': '847207352CE0_364yr8i989', 'totalCnt': 1,
                'data': [
                    {
                        'apiNo': 'A210', 'apiGroup': '001', 'deviceGroup': 'Air01', 'modelId': 'C545',
                        'attributes': {'A02': '0', 'A03': '01', 'A04': '01', 'A05': '01', 'A07': '0', 'A21': '1257', 'S07': '01', 'S08': '74', 'S14': '121'},
                        'rssi': '-55', 'creationTime': 1673449200634, 'utcDatetime': '2023-01-11 15:00:00', 'utcTimestamp': 1673449200
                    }
                ]
            }
        }

        Another sample from https://github.com/iprak/winix/issues/98
        {'statusCode': 200, 'headers': {'resultCode': 'S100', 'resultMessage': 'no data'}, 'body': {}}
        """

        headers = json.get("headers", {})
        if headers.get("resultMessage") == "no data":
            LOGGER.info("No data received")
            return {}, {}, True

        output = {}

        try:
            LOGGER.debug(json)
            payload = json["body"]["data"][0]["attributes"]
        except Exception as err:  # pylint: disable=broad-except # noqa: BLE001
            LOGGER.error("Error parsing response json, received %s", json, exc_info=err)

            # Return empty object so that callers don't crash (#37)
            return {}, {}, True

        for payload_key, attribute in payload.items():
            for category, local_key in self.category_keys.items():
                if payload_key == local_key:
                    # pylint: disable=consider-iterating-dictionary
                    if category in self.state_keys:
                        for value_key, value in self.state_keys[category].items():
                            if attribute == value:
                                output[category] = value_key
                    elif attribute:
                        try:
                            output[category] = int(attribute)
                        except ValueError:
                            continue

        return output, payload, True


class AirConditionerDriver(WinixDriver):
    """Winix Air Conditioner driver (deviceGroup "Acn01", modelId "AC100")."""

    category_keys = {
        ATTR_POWER_CONSUMPTION: "S06",
        ATTR_AC_CURRENT_TEMPERATURE: "S01",
        ATTR_AC_POWER: "C02",
        ATTR_AC_MODE: "C03",
        ATTR_AC_FAN_SPEED: "C04",
        ATTR_AC_TURBO: "C05",
        ATTR_AC_TARGET_TEMPERATURE: "C07",
        ATTR_AC_SWING: "C10",
    }

    state_keys: dict[str, dict[str, str]] = {
        ATTR_AC_POWER: {OFF_VALUE: "0", ON_VALUE: "1", AC_POWER_DRYING: "2"},
        ATTR_AC_MODE: {
            AC_MODE_AUTO: "01",
            AC_MODE_COOL: "02",
            AC_MODE_FAN_ONLY: "03",
            AC_MODE_DEHUMIDIFICATION: "04",
        },
        ATTR_AC_SWING: {OFF_VALUE: "0", ON_VALUE: "1"},
        ATTR_AC_TURBO: {OFF_VALUE: "0", ON_VALUE: "1"},
    }

    async def turn_on(self) -> None:
        """Turn the device on."""
        await self.control(ATTR_AC_POWER, ON_VALUE)

    async def turn_off(self) -> None:
        """Turn the device off."""
        await self.control(ATTR_AC_POWER, OFF_VALUE)

    async def set_mode(self, mode: str) -> None:
        """Set the operating mode."""
        await self.control(ATTR_AC_MODE, mode)

    async def set_swing(self, on: bool) -> None:
        """Turn left-right swing on or off."""
        await self.control(ATTR_AC_SWING, ON_VALUE if on else OFF_VALUE)

    async def set_target_temperature(self, temperature: int) -> None:
        """Set the target temperature in Celsius."""
        await self._rpc_attr(
            self.category_keys[ATTR_AC_TARGET_TEMPERATURE], str(int(temperature))
        )

    async def set_fan_speed(self, speed: int) -> None:
        """Set fan speed 1-5."""
        await self._rpc_attr(self.category_keys[ATTR_AC_FAN_SPEED], f"{int(speed):02d}")

    async def set_turbo(self, on: bool) -> None:
        """Turn turbo on or off.

        C05 is the only attribute that needs to be written; the device itself
        cascades fan speed (C04) and target temperature (C07) accordingly.
        """
        await self.control(ATTR_AC_TURBO, ON_VALUE if on else OFF_VALUE)


class AirPurifierDriver(WinixDriver):
    """Winix Air Purifier driver."""

    # pylint: disable=line-too-long
    PARAM_URL = "https://us.api.winix-iot.com/common/event/param/devices/{deviceid}"

    category_keys = {
        ATTR_POWER: "A02",
        ATTR_MODE: "A03",
        ATTR_AIRFLOW: "A04",
        ATTR_AIR_AQI: "A05",
        ATTR_PLASMA: "A07",
        ATTR_CHILD_LOCK: "A08",
        ATTR_BRIGHTNESS_LEVEL: "A16",
        ATTR_FILTER_HOUR: "A21",
    }

    state_keys = {
        ATTR_POWER: {OFF_VALUE: "0", ON_VALUE: "1"},
        ATTR_MODE: {MODE_AUTO: "01", MODE_MANUAL: "02"},
        ATTR_AIRFLOW: {
            AIRFLOW_LOW: "01",
            AIRFLOW_MEDIUM: "02",
            AIRFLOW_HIGH: "03",
            AIRFLOW_TURBO: "05",
            AIRFLOW_SLEEP: "06",
            AIRFLOW_SUPER: "08",
        },
        ATTR_CHILD_LOCK: {OFF_VALUE: "0", ON_VALUE: "1"},
        ATTR_PLASMA: {OFF_VALUE: "0", ON_VALUE: "1"},
    }

    async def turn_off(self) -> None:
        """Turn the device off."""
        await self.control(ATTR_POWER, OFF_VALUE)

    async def turn_on(self) -> None:
        """Turn the device on."""
        await self.control(ATTR_POWER, ON_VALUE)

    async def auto(self) -> None:
        """Set device in auto mode."""
        await self.control(ATTR_MODE, MODE_AUTO)

    async def manual(self) -> None:
        """Set device in manual mode."""
        await self.control(ATTR_MODE, MODE_MANUAL)

    async def child_lock_off(self) -> None:
        """Turn child lock off."""
        await self.control(ATTR_CHILD_LOCK, OFF_VALUE)

    async def child_lock_on(self) -> None:
        """Turn child lock on."""
        await self.control(ATTR_CHILD_LOCK, ON_VALUE)

    async def set_brightness_level(self, value: int) -> bool:
        """Set brightness level."""
        if not any(e.value == value for e in BrightnessLevel):
            return False

        await self._rpc_attr(self.category_keys[ATTR_BRIGHTNESS_LEVEL], str(value))
        return True

    async def plasmawave_off(self) -> None:
        """Turn plasmawave off."""
        await self.control(ATTR_PLASMA, OFF_VALUE)

    async def plasmawave_on(self) -> None:
        """Turn plasmawave on."""
        await self.control(ATTR_PLASMA, ON_VALUE)

    async def low(self) -> None:
        """Set speed low."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_LOW)

    async def medium(self) -> None:
        """Set speed medium."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_MEDIUM)

    async def high(self) -> None:
        """Set speed high."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_HIGH)

    async def turbo(self) -> None:
        """Set speed turbo."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_TURBO)

    async def super(self) -> None:
        """Set speed to Super Clean."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_SUPER)

    async def sleep(self) -> None:
        """Set device in sleep mode."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_SLEEP)

    async def get_filter_life(self) -> int | None:
        """Get the total filter life.

        Not called from get_state() — all devices seem to have a max
        9-month filter life, so polling this API is unnecessary.

        This raises HomeAssistantError on communication errors
        """
        try:
            response = await self._client.get(
                self.PARAM_URL.format(deviceid=self.device_id), headers=HEADERS
            )
            response.raise_for_status()
            json = await response.json()
        except aiohttp.ClientResponseError as err:
            raise HomeAssistantError(
                f"Failed to download data: HTTP {err.status}"
            ) from err
        except aiohttp.ClientError as err:
            raise HomeAssistantError(f"Error communicating with Winix: {err}") from err
        except TimeoutError as err:
            raise HomeAssistantError("Timeout communicating with Winix") from err

        # pylint: disable=pointless-string-statement
        """
        {
            'statusCode': 200, 'headers': {'resultCode': 'S100', 'resultMessage': ''},
            'body': {
                'deviceId': '847207352CE0_364yr8i989', 'totalCnt': 1,
                'data': [
                    {
                        'apiNo': 'A240', 'apiGroup': '004', 'modelId': 'C545', 'attributes': {'P01': '6480'}
                    }
                ]
            }
        }
        """

        headers = json.get("headers", {})
        if headers.get("resultMessage") == "no data":
            LOGGER.info("No filter life data received")
            return None

        try:
            attributes = json["body"]["data"][0]["attributes"]
            if attributes:
                return int(attributes["P01"])
        except Exception:  # pylint: disable=broad-except # noqa: BLE001
            return None


class DehumidifierDriver(WinixDriver):
    """Winix Dehumidifier driver."""

    category_keys = {
        ATTR_POWER: "D02",
        ATTR_MODE: "D03",
        ATTR_AIRFLOW: "D04",
        ATTR_TARGET_HUMIDITY: "D05",
        ATTR_CHILD_LOCK: "D08",
        ATTR_CURRENT_HUMIDITY: "D10",
        ATTR_WATER_TANK: "D11",
        ATTR_UV_SANITIZE: "D13",
        ATTR_TIMER: "D15",
    }

    state_keys = {
        ATTR_POWER: {
            OFF_VALUE: "0",
            ON_VALUE: "1",
            AUTO_DRY_VALUE: "2",
        },
        ATTR_MODE: {
            MODE_AUTO: "01",
            MODE_MANUAL: "02",
            MODE_CLOTHES: "03",
            MODE_SHOES: "04",
            MODE_QUIET: "05",
            MODE_CONTINUOUS: "06",
        },
        ATTR_AIRFLOW: {
            AIRFLOW_HIGH: "01",
            AIRFLOW_LOW: "02",
            AIRFLOW_TURBO: "03",
        },
        ATTR_CHILD_LOCK: {
            OFF_VALUE: "0",
            ON_VALUE: "1",
        },
        ATTR_WATER_TANK: {
            OFF_VALUE: "0",  # not full and tank attached
            ON_VALUE: "1",  # full or tank detached
        },
        ATTR_UV_SANITIZE: {
            OFF_VALUE: "0",
            ON_VALUE: "1",
        },
    }

    async def turn_on(self) -> None:
        """Turn the device on."""
        await self.control(ATTR_POWER, ON_VALUE)

    async def turn_off(self) -> None:
        """Turn the device off."""
        await self.control(ATTR_POWER, OFF_VALUE)

    async def set_mode(self, mode: str) -> None:
        """Set operating mode."""
        await self.control(ATTR_MODE, mode)

    async def set_fan_speed(self, speed: str) -> None:
        """Set fan speed."""
        await self.control(ATTR_AIRFLOW, speed)

    async def set_humidity(self, humidity: int) -> None:
        """Set target humidity."""
        await self._rpc_attr(self.category_keys[ATTR_TARGET_HUMIDITY], str(humidity))

    async def child_lock_off(self) -> None:
        """Turn child lock off."""
        await self.control(ATTR_CHILD_LOCK, OFF_VALUE)

    async def child_lock_on(self) -> None:
        """Turn child lock on."""
        await self.control(ATTR_CHILD_LOCK, ON_VALUE)

    async def uv_sanitize_off(self) -> None:
        """Turn UV sanitize off."""
        await self.control(ATTR_UV_SANITIZE, OFF_VALUE)

    async def uv_sanitize_on(self) -> None:
        """Turn UV sanitize on."""
        await self.control(ATTR_UV_SANITIZE, ON_VALUE)

    async def set_timer(self, hours: int) -> None:
        """Set timer in hours (0 to disable)."""
        await self._rpc_attr(self.category_keys[ATTR_TIMER], str(hours))
