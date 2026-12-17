"""Push messages over MQTT.

The Bring! server hands out MQTT settings and a short-lived token per client
(see `Bring.register_push_client`). `BringPushListener` keeps the MQTT
connection to AWS IoT Core alive, refreshes the token before it expires, backs off
on failures and passes parsed messages to a callback.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
import logging
import random
import socket
import ssl
import threading
from typing import Any, Final

from mashumaro.exceptions import MissingField
import orjson
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion, MQTTErrorCode
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from .bring import Bring
from .exceptions import BringException, BringParseException
from .types import (
    BringListChangedMessage,
    BringPushConfigResponse,
    BringPushMessage,
    BringPushMessageType,
    BringPushState,
    BringUserNotificationMessage,
)

_LOGGER = logging.getLogger(__name__)

PUSH_CONTRACT_VERSION: Final = "1"
PUSH_PORT: Final = 443
PUSH_ALPN_PROTOCOL: Final = "mqtt"
PUSH_KEEPALIVE: Final = 60
PUSH_CONNECT_TIMEOUT: Final = 30.0
# IoT Core drops a client after 1.5 x keepalive without a packet, so check the keepalive
# often enough that the ping goes out well before that (worst case 75 of 90 seconds).
MISC_LOOP_INTERVAL: Final = PUSH_KEEPALIVE / 4

# Refresh the token 10 to 15 minutes before it expires, spread so that
# clients registered at the same time do not refresh in lockstep.
TOKEN_REFRESH_MARGIN: Final = 600.0
TOKEN_REFRESH_SPREAD: Final = 300.0

DISABLED_RECHECK: Final = 6 * 3600.0
DISABLED_RECHECK_SPREAD: Final = 3600.0

# CONNACK/DISCONNECT reason codes for a rejected token. Every connect attempt with
# a token invokes the server's custom authorizer, so a rejected token is never retried.
# 134 = Bad user name or password, 135 = Not authorized.
NOT_AUTHORIZED_REASON_CODES: Final = frozenset({134, 135})

_MESSAGE_TYPES: Final[dict[str, type[BringPushMessage]]] = {
    BringPushMessageType.LIST_CHANGED: BringListChangedMessage,
    BringPushMessageType.USER_NOTIFICATION: BringUserNotificationMessage,
}


def parse_push_message(payload: bytes | bytearray | str) -> BringPushMessage | None:
    """Parse an MQTT payload into a push message.

    Parameters
    ----------
    payload : bytes, bytearray or str
        The JSON payload of the MQTT message.

    Returns
    -------
    BringPushMessage or None
        The typed message, or None for messages of another contract version,
        of an unknown type or with missing or invalid fields.

    """
    try:
        data = orjson.loads(payload)
    except orjson.JSONDecodeError:
        _LOGGER.debug("Ignoring push message that is not JSON: %r", payload)
        return None

    if not isinstance(data, dict) or data.get("v") != PUSH_CONTRACT_VERSION:
        _LOGGER.debug("Ignoring push message of unknown contract: %r", payload)
        return None
    if (message_type := _MESSAGE_TYPES.get(data.get("type", ""))) is None:
        _LOGGER.debug("Ignoring push message of unknown type: %r", payload)
        return None
    try:
        return message_type.from_dict(data)
    except (MissingField, ValueError):
        _LOGGER.debug("Ignoring invalid push message: %r", payload, exc_info=True)
        return None


@dataclass(frozen=True)
class Backoff:
    """Exponential backoff with full jitter on top of a fixed floor.

    The jitter spreads the reconnects of many clients after a common
    outage instead of letting them reconnect in lockstep.
    """

    floor: float
    base: float
    cap: float

    def delay(self, attempt: int) -> float:
        """Seconds to wait before retry number `attempt` (counting from 0)."""
        return self.floor + random.random() * min(
            self.cap, self.base * 2.0 ** min(attempt, 32)
        )


RECONNECT_BACKOFF: Final = Backoff(floor=1.0, base=60.0, cap=900.0)
REGISTER_BACKOFF: Final = Backoff(floor=30.0, base=60.0, cap=3600.0)
NOT_AUTHORIZED_BACKOFF: Final = Backoff(floor=300.0, base=900.0, cap=6 * 3600.0)


def token_refresh_delay(expires_at: datetime, now: datetime) -> float:
    """Seconds until the token should be refreshed, never negative.

    A naive `expires_at` is taken as UTC.
    """
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    margin = TOKEN_REFRESH_MARGIN + random.random() * TOKEN_REFRESH_SPREAD
    return max(0.0, (expires_at - now).total_seconds() - margin)


def supports_socket_callbacks(loop: asyncio.AbstractEventLoop) -> bool:
    """Whether the event loop can watch sockets, which Windows' ProactorEventLoop cannot."""
    sock, peer = socket.socketpair()
    try:
        loop.add_reader(sock, lambda: None)
    except NotImplementedError:
        return False
    else:
        loop.remove_reader(sock)
        return True
    finally:
        sock.close()
        peer.close()


def disabled_recheck_delay() -> float:
    """Seconds until asking the server again while push is disabled."""
    return DISABLED_RECHECK + random.random() * DISABLED_RECHECK_SPREAD


def create_ssl_context() -> ssl.SSLContext:
    """Create the TLS context for MQTT over port 443 (blocking, loads certificates)."""
    context = ssl.create_default_context()
    context.set_alpn_protocols([PUSH_ALPN_PROTOCOL])
    return context


class SessionEnd(StrEnum):
    """Why an MQTT session ended."""

    REFRESH_DUE = "REFRESH_DUE"
    NOT_AUTHORIZED = "NOT_AUTHORIZED"
    CONNECTION_LOST = "CONNECTION_LOST"


class MqttSession:
    """A single MQTT connection with one token, driven by the asyncio event loop.

    paho's socket callbacks register the socket with the event loop, so all MQTT
    callbacks run in the event loop thread. Only the blocking connect (DNS, TCP and
    TLS handshake) runs in the default executor.
    """

    def __init__(
        self,
        config: BringPushConfigResponse,
        ssl_context: ssl.SSLContext,
        on_subscribed: Callable[[], None],
        on_message: Callable[[BringPushMessage], None],
    ) -> None:
        """Initialize the session.

        Parameters
        ----------
        config : BringPushConfigResponse
            The connection settings of an enabled client.
        ssl_context : ssl.SSLContext
            A TLS context offering the ALPN protocol `mqtt`.
        on_subscribed : Callable[[], None]
            Called once the subscription to the user's topics is active.
        on_message : Callable[[BringPushMessage], None]
            Called with every valid push message.

        """
        self._config = config
        self._ssl_context = ssl_context
        self._on_subscribed = on_subscribed
        self._on_push_message = on_message
        self._loop = asyncio.get_running_loop()
        self._loop_thread = threading.get_ident()
        self._end: asyncio.Future[SessionEnd] = self._loop.create_future()
        self._sock: Any = None
        self._timers: list[asyncio.TimerHandle] = []
        self._closed = False
        self.subscribed = False
        self._client = self._create_client()

    def _create_client(self) -> mqtt.Client:
        """Create the paho client for this session."""
        client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=self._config.mqttClientId,
            protocol=mqtt.MQTTv5,
            reconnect_on_failure=False,
        )
        client.connect_timeout = PUSH_CONNECT_TIMEOUT
        # IoT Core ignores everything before the "?" of the username.
        client.username_pw_set(
            username=f"?x-amz-customauthorizer-name={self._config.authorizerName}",
            password=self._config.token,
        )
        client.tls_set_context(self._ssl_context)
        client.on_connect = self._on_connect
        client.on_subscribe = self._on_subscribe
        client.on_message = self._on_message
        client.on_disconnect = self._on_disconnect
        client.on_socket_open = self._on_socket_open
        client.on_socket_close = self._on_socket_close
        client.on_socket_register_write = self._on_socket_register_write
        client.on_socket_unregister_write = self._on_socket_unregister_write
        return client

    async def run(self, refresh_in: float) -> SessionEnd:
        """Connect and stay connected until the token is due for refresh or the connection ends.

        Parameters
        ----------
        refresh_in : float
            Seconds until the token has to be refreshed.

        Returns
        -------
        SessionEnd
            Why the session ended.

        """
        try:
            try:
                await self._loop.run_in_executor(
                    None,
                    partial(
                        self._client.connect,
                        host=str(self._config.brokerEndpoint),
                        port=PUSH_PORT,
                        keepalive=PUSH_KEEPALIVE,
                        clean_start=True,
                    ),
                )
            except (OSError, ValueError) as e:
                _LOGGER.debug("Cannot connect to push broker: %s", e)
                return SessionEnd.CONNECTION_LOST

            self._timers.append(
                self._loop.call_later(PUSH_CONNECT_TIMEOUT, self._subscribe_timeout)
            )
            self._timers.append(
                self._loop.call_later(MISC_LOOP_INTERVAL, self._misc_loop)
            )
            try:
                async with asyncio.timeout(refresh_in):
                    return await self._end
            except TimeoutError:
                return SessionEnd.REFRESH_DUE
        finally:
            self._close()

    def _finish(self, end: SessionEnd) -> None:
        """End the session, the first reason wins."""
        if not self._end.done():
            self._end.set_result(end)

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: mqtt.ConnectFlags,
        reason_code: ReasonCode,
        properties: Properties | None,
    ) -> None:
        """Subscribe after a successful CONNACK."""
        if reason_code.is_failure:
            _LOGGER.debug("Push broker refused connection: %s", reason_code)
            self._finish(
                SessionEnd.NOT_AUTHORIZED
                if reason_code.value in NOT_AUTHORIZED_REASON_CODES
                else SessionEnd.CONNECTION_LOST
            )
            return
        client.subscribe(str(self._config.topicFilter), qos=0)

    def _on_subscribe(
        self,
        client: mqtt.Client,
        userdata: Any,
        mid: int,
        reason_code_list: list[ReasonCode],
        properties: Properties | None,
    ) -> None:
        """Report the session as subscribed, or end it if the topic was refused."""
        if any(reason_code.is_failure for reason_code in reason_code_list):
            _LOGGER.debug("Push broker refused subscription: %s", reason_code_list)
            self._finish(SessionEnd.NOT_AUTHORIZED)
            return
        self.subscribed = True
        self._on_subscribed()

    def _on_message(
        self, client: mqtt.Client, userdata: Any, message: mqtt.MQTTMessage
    ) -> None:
        """Parse a message and pass it on."""
        if (push_message := parse_push_message(message.payload)) is None:
            return
        try:
            self._on_push_message(push_message)
        except Exception:
            _LOGGER.exception("Error handling push message %s", push_message)

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: mqtt.DisconnectFlags,
        reason_code: ReasonCode,
        properties: Properties | None,
    ) -> None:
        """End the session when the connection ends."""
        _LOGGER.debug("Disconnected from push broker: %s", reason_code)
        self._finish(
            SessionEnd.NOT_AUTHORIZED
            if reason_code.value in NOT_AUTHORIZED_REASON_CODES
            else SessionEnd.CONNECTION_LOST
        )

    def _subscribe_timeout(self) -> None:
        """End the session if the broker does not answer in time."""
        if not self.subscribed:
            _LOGGER.debug("Push broker did not answer in time")
            self._finish(SessionEnd.CONNECTION_LOST)

    def _misc_loop(self) -> None:
        """Let paho send keepalive pings and detect a dead connection."""
        if self._closed:
            return
        if self._client.loop_misc() is not MQTTErrorCode.MQTT_ERR_SUCCESS:
            self._finish(SessionEnd.CONNECTION_LOST)
        self._timers.append(self._loop.call_later(MISC_LOOP_INTERVAL, self._misc_loop))

    def _call_in_loop(self, func: Callable[..., None], *args: Any) -> None:
        """Run a socket callback in the event loop thread.

        paho opens the socket and queues the CONNECT packet from the executor thread.
        """
        if threading.get_ident() == self._loop_thread:
            func(*args)
        else:
            self._loop.call_soon_threadsafe(func, *args)

    def _on_socket_open(self, client: mqtt.Client, userdata: Any, sock: Any) -> None:
        self._call_in_loop(self._add_reader, sock)

    def _on_socket_close(self, client: mqtt.Client, userdata: Any, sock: Any) -> None:
        self._call_in_loop(self._remove_socket, sock)

    def _on_socket_register_write(
        self, client: mqtt.Client, userdata: Any, sock: Any
    ) -> None:
        self._call_in_loop(self._add_writer, sock)

    def _on_socket_unregister_write(
        self, client: mqtt.Client, userdata: Any, sock: Any
    ) -> None:
        self._call_in_loop(self._remove_writer, sock)

    def _add_reader(self, sock: Any) -> None:
        if self._closed:
            # The session was cancelled while connecting in the executor.
            sock.close()
            return
        self._sock = sock
        self._loop.add_reader(sock, self._read)

    def _add_writer(self, sock: Any) -> None:
        if sock is self._sock and sock.fileno() != -1:
            self._loop.add_writer(sock, self._write)

    def _remove_writer(self, sock: Any) -> None:
        if sock.fileno() != -1:
            self._loop.remove_writer(sock)

    def _remove_socket(self, sock: Any) -> None:
        if sock is not self._sock:
            return
        self._sock = None
        if sock.fileno() != -1:
            self._loop.remove_reader(sock)
            self._loop.remove_writer(sock)

    def _read(self) -> None:
        """Read all packets, including those already decrypted and buffered by TLS."""
        result = self._client.loop_read()
        while (
            result is MQTTErrorCode.MQTT_ERR_SUCCESS
            and isinstance(sock := self._client.socket(), ssl.SSLSocket)
            and sock.pending()
        ):
            result = self._client.loop_read()

    def _write(self) -> None:
        self._client.loop_write()

    def _close(self) -> None:
        """Disconnect and release the socket and timers."""
        self._closed = True
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()
        if self._client.is_connected():
            # Runs in a finally, so an error here must not replace a CancelledError.
            try:
                self._client.disconnect()
                # Flush the DISCONNECT packet, paho closes the socket after sending it.
                self._client.loop_write()
            except Exception:
                _LOGGER.debug("Cannot send DISCONNECT to push broker", exc_info=True)
        if (sock := self._sock) is not None:
            self._remove_socket(sock)
            sock.close()


class BringPushListener:
    """Keep a client connected to Bring! push messages.

    Registers the client, connects to the MQTT broker, refreshes the token
    before it expires and reconnects with jittered exponential backoff. While
    push is not connected, the state tells the caller to poll instead.
    """

    def __init__(
        self,
        bring: Bring,
        client_id: str,
        on_message: Callable[[BringPushMessage], None],
        on_state_change: Callable[[BringPushState], None] | None = None,
    ) -> None:
        """Initialize the listener.

        Parameters
        ----------
        bring : Bring
            A logged in Bring instance.
        client_id : str
            A random uuid4 identifying this client, generated once and persisted.
        on_message : Callable[[BringPushMessage], None]
            Called in the event loop with every valid push message.
        on_state_change : Callable[[BringPushState], None], optional
            Called in the event loop whenever the state changes.

        """
        self._bring = bring
        self._client_id = client_id
        self._on_message = on_message
        self._on_state_change = on_state_change
        self._state = BringPushState.DISCONNECTED

    @property
    def state(self) -> BringPushState:
        """The current state of the push connection."""
        return self._state

    def _set_state(self, state: BringPushState) -> None:
        if state is self._state:
            return
        _LOGGER.debug("Push state changed to %s", state)
        self._state = state
        if self._on_state_change:
            self._on_state_change(state)

    async def run(self) -> None:
        """Keep push connected until cancelled.

        Raises
        ------
        asyncio.CancelledError
            When the task running the listener is cancelled.

        """
        loop = asyncio.get_running_loop()
        if not supports_socket_callbacks(loop):
            _LOGGER.warning(
                "Bring! push is not available on %s, keep polling",
                type(loop).__name__,
            )
            self._set_state(BringPushState.DISABLED)
            await loop.create_future()
        ssl_context = await loop.run_in_executor(None, create_ssl_context)
        register_failures = 0
        not_authorized = 0
        while True:
            try:
                config = await self._bring.register_push_client(self._client_id)
                if config.enabled and config.expiresAt is None:
                    raise BringParseException(
                        "Push is enabled but the token has no expiry."
                    )
            except BringException as e:
                delay = REGISTER_BACKOFF.delay(register_failures)
                register_failures += 1
                # A parse error means the server sent something unexpected, not a network blip.
                log = (
                    _LOGGER.warning
                    if isinstance(e, BringParseException)
                    else _LOGGER.debug
                )
                log("Push registration failed, retry in %.0fs: %s", delay, e)
                self._set_state(BringPushState.DISCONNECTED)
                await asyncio.sleep(delay)
                continue
            register_failures = 0

            # expiresAt is always set when enabled (checked above), the test narrows its type.
            if not config.enabled or config.expiresAt is None:
                self._set_state(BringPushState.DISABLED)
                await asyncio.sleep(disabled_recheck_delay())
                continue

            if await self._stay_connected(config, config.expiresAt, ssl_context):
                not_authorized = 0
                continue

            # The fresh token was rejected before it was ever accepted.
            delay = NOT_AUTHORIZED_BACKOFF.delay(not_authorized)
            not_authorized += 1
            _LOGGER.warning(
                "Bring! push broker rejected a fresh token, retry in %.0fs", delay
            )
            await asyncio.sleep(delay)

    async def _stay_connected(
        self,
        config: BringPushConfigResponse,
        expires_at: datetime,
        ssl_context: ssl.SSLContext,
    ) -> bool:
        """Connect and reconnect with one token until it has to be replaced.

        Returns
        -------
        bool
            False if the token was rejected without ever being accepted, which
            requires a long backoff before registering again.

        """
        token_accepted = False
        reconnects = 0
        refresh_in = token_refresh_delay(expires_at, datetime.now(UTC))
        refresh_at = asyncio.get_running_loop().time() + refresh_in
        while True:
            session = MqttSession(
                config,
                ssl_context,
                on_subscribed=partial(self._set_state, BringPushState.CONNECTED),
                on_message=self._on_message,
            )
            end = await session.run(refresh_at - asyncio.get_running_loop().time())
            self._set_state(BringPushState.DISCONNECTED)
            if session.subscribed:
                token_accepted = True
                reconnects = 0

            if end is SessionEnd.REFRESH_DUE:
                return True
            if end is SessionEnd.NOT_AUTHORIZED:
                if token_accepted:
                    # Expired or revoked; spread re-registering after a broker-wide event.
                    await asyncio.sleep(RECONNECT_BACKOFF.delay(0))
                return token_accepted

            delay = RECONNECT_BACKOFF.delay(reconnects)
            reconnects += 1
            if asyncio.get_running_loop().time() + delay >= refresh_at:
                return True
            _LOGGER.debug("Push connection lost, reconnect in %.0fs", delay)
            await asyncio.sleep(delay)
