import asyncio
import functools
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
from dacite import from_dict
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_point_in_utc_time,
    async_track_time_interval,
)

from .api import login
from .config_flow import CloudConfig
from .const import DOMAIN
from .homewhiz import Command, HomewhizCoordinator

_LOGGER: logging.Logger = logging.getLogger(__package__)

# How the state of a cloud appliance is read
#
# There are two different reads, and they answer different questions:
#
# 1. "$aws/things/<id>/shadow/get" returns the copy stored in the cloud
#    (shadow/get/accepted). The appliance is not involved. The copy is only as
#    new as the last time the appliance wrote it, which can be hours ago.
# 2. {"type": "fread"} on "<id>/command" goes to the appliance itself. It
#    writes its current state to the cloud, which arrives on
#    shadow/update/accepted. Ids starting with "T" use "<id>/tuyacommand" and
#    need the applianceId in the message.
#
# What the HomeWhiz app does (observed in the Android app 2.20.6.3):
# - 0.5 s after subscribing it sends both reads.
# - While it is open it repeats the fread every 20 s.
# - Only a message on shadow/update/accepted makes an appliance "connected".
#   An answer to shadow/get does not count.
# - Without an answer within about 4 s after opening, or to one of the repeated
#   reads, it shows the appliance as disconnected.
# This is why Home Assistant used to catch up as soon as the app was opened.
#
# The "connected" field in the shadow is no substitute. It was seen as true
# while the appliance had been offline for hours.
#
# Measured on a dryer that was switched off: every fread was followed by a
# message from it, usually within 1.3 s and twice only after 18 to 20 s. Its
# state did not change, and it also answers with remote control turned off.
# With the power cut, shadow/get kept returning the last state, including
# "remote control on", and the cloud sent nothing about the loss. Only the
# missing answers showed it. After power returned, the dryer reported by itself.
#
# An appliance that does not answer is therefore shown as unavailable instead
# of with its old values. No value is ever guessed: a hob that was hot does not
# become cold because it stopped answering. Not known: whether every appliance
# answers while it sleeps. One that does not is unavailable until it wakes up.

# The app reads every 20 s but only while it is open, we read all day.
POLL_INTERVAL = timedelta(minutes=1)
# The app gives up after one missed answer. Allow for a lost message.
MAX_UNANSWERED_READS = 3
# Seconds between a command and the read, so the answer has the new state.
READ_AFTER_COMMAND_DELAY = 3


@dataclass
class Reported:
    connected: bool | str | None = None
    brand: str | int | None = None
    applianceType: str | int | None = None
    model: str | None = None
    applianceId: str | None = None
    macAddr: str | None = None
    wfa: list[int] | None = None
    modifiedTime: int | None = None
    wfaSizeModifiedTime: int | None = None
    wfaSize: str | int | None = None
    wfaStartOffset: str | int = 26


@dataclass
class Metadata:
    reported: Reported | None = None


@dataclass
class State:
    reported: Reported | None = None


@dataclass
class MqttPayload:
    state: State | None = None


def shadow_payload_to_data(payload: str) -> bytearray | None:
    """Decode an AWS shadow payload into the raw device byte array.

    Returns None when the payload carries no reported state, or when the
    reported state is metadata-only (e.g. a connected/modifiedTime update)
    and has no wfa array yet.
    """
    message = from_dict(MqttPayload, json.loads(payload))
    if message.state and message.state.reported:
        reported = message.state.reported
        if reported.wfa is None:
            return None
        offset = int(reported.wfaStartOffset or 26)
        wfa = reported.wfa
        padding = [0 for _ in range(offset)]
        return bytearray(padding + wfa)
    return None


class HomewhizCloudUpdateCoordinator(HomewhizCoordinator):
    def __init__(
        self,
        hass: HomeAssistant,
        appliance_id: str,
        cloud_config: CloudConfig,
        entry: ConfigEntry,
    ) -> None:
        from awscrt import mqtt  # noqa: PLC0415

        self._appliance_id = appliance_id
        self._hass = hass
        self._cloud_config = cloud_config
        self.alive = True
        self._mqtt = mqtt
        self._connection: mqtt.Connection | None = None
        self._is_connected = False
        self._entry = entry
        self._is_tuya = self._appliance_id.startswith("T")
        self._update_timer_task: Callable | None = None
        self._command_read_timer: Callable | None = None
        self._unanswered_reads = 0
        # None until the appliance answered or missed enough reads.
        self.appliance_answers: bool | None = None

        super().__init__(hass, _LOGGER, name=DOMAIN)

    async def connect(self) -> bool:
        from awscrt.auth import AwsCredentialsProvider  # noqa: PLC0415
        from awscrt.exceptions import AwsCrtError  # noqa: PLC0415
        from awsiot import (  # noqa: PLC0415
            mqtt_connection_builder,
        )

        _LOGGER.info("Connecting to %s", self._appliance_id)
        try:
            credentials = await login(
                self._cloud_config.username, self._cloud_config.password
            )
        except TimeoutError, aiohttp.ClientError:
            # Transient login failure (e.g. HA boots before DNS is ready after an
            # outage): schedule a retry like the AwsCrtError path, don't die.
            _LOGGER.exception(
                "Login to the cloud failed (transient). Will retry in one minute."
            )
            self._entry.async_on_unload(
                async_track_point_in_time(
                    hass=self.hass,
                    action=self.refresh_connection,  # type: ignore[arg-type]
                    point_in_time=datetime.today() + timedelta(minutes=1),
                )
            )
            return False

        expiration = datetime.fromtimestamp(credentials.expiration / 1000, tz=UTC)
        _LOGGER.debug("Credentials expire at: %s", expiration)

        credentials_provider = AwsCredentialsProvider.new_static(
            access_key_id=credentials.accessKey,
            session_token=credentials.sessionToken,
            secret_access_key=credentials.secretKey,
        )

        loop = asyncio.get_running_loop()
        mqtt_connection_builder_task = loop.run_in_executor(
            None,
            functools.partial(
                mqtt_connection_builder.websockets_with_default_aws_signing,
                client_id=uuid.uuid1().hex,
                endpoint="ajf7v9dcoe69w-ats.iot.eu-west-1.amazonaws.com",
                region="eu-west-1",
                credentials_provider=credentials_provider,
                on_connection_interrupted=self.on_connection_interrupted,
                on_connection_resumed=self.on_connection_resumed,
                clean_session=False,
                keep_alive_secs=1200,
            ),
        )

        connection = await mqtt_connection_builder_task
        self._connection = connection
        try:
            connection_future = connection.connect()
            await loop.run_in_executor(None, connection_future.result)
            _LOGGER.debug("MQTT connection successful")
        except AwsCrtError:
            _LOGGER.exception(
                "Exception during connection to AWS occurred. Will retry in one minute."
            )
            self._entry.async_on_unload(
                async_track_point_in_time(
                    hass=self.hass,
                    action=self.refresh_connection,  # type: ignore[arg-type]
                    point_in_time=datetime.today() + timedelta(minutes=1),
                )
            )
            return False

        self._is_connected = True
        await self._subscribe_to_topics()

        # Brief settle time before the first read. The 0.5s is not backed
        # by a measurement, do not drop it untested.
        await asyncio.sleep(0.5)
        await self.get_shadow()
        await self.force_read()

        # Cancelled when the entry unloads, so a reload does not leave the
        # timer behind. Within one load each refresh adds another canceller.
        self._entry.async_on_unload(
            async_track_point_in_utc_time(
                hass=self.hass,
                action=self.refresh_connection,  # type: ignore[arg-type]
                point_in_time=expiration - timedelta(minutes=1),
            )
        )

        if not self._update_timer_task:
            self._update_timer_task = async_track_time_interval(
                hass=self.hass,
                action=self._poll,
                interval=POLL_INTERVAL,
            )
            _LOGGER.debug("Set hass time interval update")

        return True

    async def _subscribe_to_topics(self) -> None:
        if self._connection is None:
            _LOGGER.warning("Cannot subscribe: connection is None")
            return

        loop = asyncio.get_running_loop()

        [subscribe_update, _] = self._connection.subscribe(
            f"$aws/things/{self._appliance_id}/shadow/update/accepted",
            self._mqtt.QoS.AT_LEAST_ONCE,
            lambda topic, payload, dup, qos, retain, **kwargs: self.handle_notify(
                payload, topic
            ),
        )

        [subscribe_get, _] = self._connection.subscribe(
            f"$aws/things/{self._appliance_id}/shadow/get/accepted",
            self._mqtt.QoS.AT_LEAST_ONCE,
            lambda topic, payload, dup, qos, retain, **kwargs: self.handle_notify(
                payload, topic
            ),
        )

        subscribe_update_result = await loop.run_in_executor(
            None, subscribe_update.result
        )
        subscribe_get_result = await loop.run_in_executor(None, subscribe_get.result)
        _LOGGER.debug("Subscribe to update result: %s", subscribe_update_result)
        _LOGGER.debug("Subscribe to get result: %s", subscribe_get_result)

    @callback
    def on_connection_interrupted(self, error: str, **kwargs: Any) -> None:
        _LOGGER.warning("Connection interrupted: %s", error)
        self._is_connected = False

    @callback
    def on_connection_resumed(
        self, return_code: int, session_present: bool, **kwargs: Any
    ) -> None:
        _LOGGER.info(
            "Connection resumed - return_code: %s, session_present: %s",
            return_code,
            session_present,
        )
        self._is_connected = True

        if not session_present:
            _LOGGER.info("Session not present, resubscribing to topics")
            # FIX: Use self.hass.async_create_task to be thread-safe from MQTT callback
            self.hass.async_create_task(self._resubscribe_after_resume())

    async def _resubscribe_after_resume(self) -> None:
        await self._subscribe_to_topics()
        # Same settle time as in connect().
        await asyncio.sleep(0.5)
        await self.get_shadow()
        await self.force_read()

    @callback
    def refresh_connection(self, *args: Any) -> None:
        """Sync wrapper to trigger async refresh safely."""
        self.hass.async_create_task(self._async_refresh_connection())

    async def _async_refresh_connection(self) -> None:
        """Actual async logic for refreshing connection."""
        _LOGGER.debug("Refreshing connection")
        self._is_connected = (
            False  # avoids a spurious WARNING in the planned reconnect window
        )
        if self._connection is not None:
            try:
                loop = asyncio.get_running_loop()
                disconnect_future = self._connection.disconnect()
                await loop.run_in_executor(None, disconnect_future.result)
            except Exception as e:  # noqa: BLE001 # broad catch: AwsCrtError subclasses not always predictable
                _LOGGER.debug(
                    "Disconnect during refresh failed (already disconnected): %s",
                    e,
                )

        # connect() runs as its own task instead of being awaited. The wrapper
        # keeps it from ending as an unretrieved exception. The original reason
        # for detaching it is not recorded.
        async def _safe_connect() -> None:
            try:
                await self.connect()
            except Exception as e:  # noqa: BLE001
                _LOGGER.error("Reconnect after refresh failed: %s", e)

        self.hass.async_create_task(_safe_connect())

    def _handle_mqtt_disconnect_error(self, e: Exception, action: str) -> None:
        if self._is_connected:
            _LOGGER.warning("%s failed: MQTT connection lost: %s", action, e)
        else:
            _LOGGER.debug("%s attempted while MQTT disconnected: %s", action, e)
        self._is_connected = False

    async def _poll(self, *args: Any) -> None:
        """Read the stored copy and ask the appliance for its current state."""
        await self.get_shadow()

        if (
            self._unanswered_reads >= MAX_UNANSWERED_READS
            and self.appliance_answers is not False
        ):
            _LOGGER.debug("Appliance missed %s reads", self._unanswered_reads)
            self.appliance_answers = False
            self.async_update_listeners()

        await self.force_read()

    @callback
    def _handle_appliance_message(self, data: bytearray) -> None:
        """Handle a state that the appliance has just written itself."""
        self._unanswered_reads = 0
        self.appliance_answers = True
        self.async_set_updated_data(data)

    async def force_read(self, *args: Any) -> None:
        """Ask the appliance itself for its state."""
        from awscrt.exceptions import AwsCrtError  # noqa: PLC0415

        if self._connection is None or not self._is_connected:
            _LOGGER.debug("Cannot force read: MQTT connection not available")
            return

        _LOGGER.debug("Forcing read")
        suffix = "/tuyacommand" if self._is_tuya else "/command"
        force_read_cmd = {
            "type": "fread",
        }

        if self._is_tuya:
            force_read_cmd["applianceId"] = self._appliance_id

        # Counted before sending, the answer resets it.
        self._unanswered_reads += 1
        try:
            [publish, _] = self._connection.publish(
                self._appliance_id + suffix,
                json.dumps(force_read_cmd),
                qos=self._mqtt.QoS.AT_MOST_ONCE,
            )

            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                None, functools.partial(publish.result, timeout=5.0)
            )

            _LOGGER.debug("Force read result: %s", result)
        except (RuntimeError, AwsCrtError) as e:
            if "AWS_ERROR_MQTT_NOT_CONNECTED" in str(e):
                self._handle_mqtt_disconnect_error(e, "Force read")
            else:
                _LOGGER.exception("Force read failed with unexpected error")
                raise
        except Exception as e:  # noqa: BLE001
            _LOGGER.error("Force read failed: %s", e)

    def _schedule_read_after_command(self) -> None:
        """Read once after the last of several quick commands."""
        if self._command_read_timer:
            self._command_read_timer()
        self._command_read_timer = async_call_later(
            self.hass, READ_AFTER_COMMAND_DELAY, self.force_read
        )

    async def get_shadow(self, *args: Any) -> None:
        """Get shadow non-blocking."""
        from awscrt.exceptions import AwsCrtError  # noqa: PLC0415

        if self._connection is None or not self._is_connected:
            _LOGGER.debug("Cannot get shadow: MQTT connection not available")
            return

        try:
            [publish, _] = self._connection.publish(
                f"$aws/things/{self._appliance_id}/shadow/get",
                "{}",
                qos=self._mqtt.QoS.AT_MOST_ONCE,
            )

            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                None, functools.partial(publish.result, timeout=5.0)
            )

            _LOGGER.debug("Get shadow result: %s", result)
        except (RuntimeError, AwsCrtError) as e:
            if "AWS_ERROR_MQTT_NOT_CONNECTED" in str(e):
                self._handle_mqtt_disconnect_error(e, "Get shadow")
            else:
                _LOGGER.exception("Get shadow failed with unexpected error")
                raise
        except Exception as e:  # noqa: BLE001
            _LOGGER.error("Get shadow failed: %s", e)

    async def send_command(self, command: Command) -> None:
        from awscrt.exceptions import AwsCrtError  # noqa: PLC0415

        if self._connection is None or not self._is_connected:
            _LOGGER.debug("Cannot send command: MQTT connection not available")
            return

        suffix = "/tuyacommand" if self._is_tuya else "/command"
        obj = {
            "type": "write",
            "prm": f"[{command.index},{command.value}]",
        }

        if self._is_tuya:
            obj["applianceId"] = self._appliance_id
        message = json.dumps(obj)

        try:
            [publish, _] = self._connection.publish(
                self._appliance_id + suffix,
                message,
                # With AT_LEAST_ONCE the broker can repeat a command for up to an hour,
                # and the appliance carries the old command out again.
                qos=self._mqtt.QoS.AT_MOST_ONCE,
            )

            _LOGGER.debug("Sending command %s:%s", command.index, command.value)
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, functools.partial(publish.result, timeout=5.0)
            )

            _LOGGER.debug("Command sent successfully")
            self._schedule_read_after_command()
            # Keeps a gap between commands that are sent one after the other.
            await asyncio.sleep(0.5)

        except (RuntimeError, AwsCrtError) as e:
            if "AWS_ERROR_MQTT_NOT_CONNECTED" in str(e):
                self._handle_mqtt_disconnect_error(e, "Send command")
            else:
                _LOGGER.exception("Send command failed with unexpected error")
                raise
        except Exception as e:  # noqa: BLE001
            _LOGGER.error("Failed to send command: %s", e)

    @callback
    def handle_notify(self, payload: str, topic: str = "") -> None:
        _LOGGER.debug("Handling notify")
        try:
            data = shadow_payload_to_data(payload)
            if data is not None:
                _LOGGER.debug("Message received: %s", data)
                if topic.endswith("/shadow/update/accepted"):
                    _LOGGER.debug("State written by the appliance")
                    handler = self._handle_appliance_message
                else:
                    handler = self.async_set_updated_data
                self.hass.loop.call_soon_threadsafe(handler, data)
        except Exception as e:  # noqa: BLE001
            _LOGGER.error("Error handling notify: %s", e)

    @property
    def is_connected(self) -> bool:
        """Whether the values can be trusted, False once the appliance is silent."""
        return self._is_connected and self.appliance_answers is not False

    @property
    def is_cloud_connected(self) -> bool:
        """Whether our own connection to the cloud is up."""
        return self._is_connected

    async def kill(self) -> None:
        self._is_connected = False
        self.alive = False
        if self._connection is not None:
            try:
                loop = asyncio.get_running_loop()
                disconnect_future = self._connection.disconnect()
                await loop.run_in_executor(None, disconnect_future.result)
            except Exception as e:  # noqa: BLE001 # broad catch: AwsCrtError subclasses not always predictable
                _LOGGER.debug(
                    "Disconnect during kill failed (already disconnected): %s",
                    e,
                )
        if self._update_timer_task:
            self._update_timer_task()
            self._update_timer_task = None
        if self._command_read_timer:
            self._command_read_timer()
            self._command_read_timer = None
