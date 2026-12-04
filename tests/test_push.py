"""Tests for push messages over MQTT."""

import asyncio
from collections.abc import Callable, Generator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import socket
import threading
from unittest.mock import AsyncMock, MagicMock, call, patch

from paho.mqtt.client import MQTTMessage
from paho.mqtt.enums import MQTTErrorCode
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode
import pytest

from bring_api import (
    BringListChangedMessage,
    BringNotificationType,
    BringParseException,
    BringPushConfigResponse,
    BringPushListener,
    BringPushMessage,
    BringPushState,
    BringRequestException,
    BringUserNotificationMessage,
    parse_push_message,
)
from bring_api.push import (
    NOT_AUTHORIZED_BACKOFF,
    RECONNECT_BACKOFF,
    REGISTER_BACKOFF,
    Backoff,
    MqttSession,
    SessionEnd,
    supports_socket_callbacks,
    token_refresh_delay,
)

CONFIG = BringPushConfigResponse(
    enabled=True,
    brokerEndpoint="prefix-ats.iot.us-east-1.amazonaws.com",
    authorizerName="bring-mqtt-authorizer",
    mqttClientId="bring-client",
    topicFilter="bring/users/user/#",
    token="MQTT_TOKEN",
    expiresAt=datetime.now(UTC) + timedelta(hours=24),
)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            b'{"v":"1","type":"LIST_CHANGED","listUuid":"list"}',
            BringListChangedMessage(listUuid="list"),
        ),
        (
            b'{"v":"1","type":"ITEM_DETAIL_CHANGED","listUuid":"list","itemDetailUuid":"detail"}',
            None,
        ),
        (
            b'{"v":"1","type":"USER_NOTIFICATION","listUuid":"list","notificationType":"URGENT_MESSAGE",'
            b'"senderPublicUuid":"sender","senderName":"Name","listName":"List","arguments":["Milk"]}',
            BringUserNotificationMessage(
                listUuid="list",
                notificationType=BringNotificationType.URGENT_MESSAGE,
                senderPublicUuid="sender",
                senderName="Name",
                listName="List",
                arguments=["Milk"],
            ),
        ),
        (
            b'{"v":"1","type":"USER_NOTIFICATION","listUuid":"list",'
            b'"notificationType":"GOING_SHOPPING","senderPublicUuid":"sender","new":1}',
            BringUserNotificationMessage(
                listUuid="list",
                notificationType=BringNotificationType.GOING_SHOPPING,
                senderPublicUuid="sender",
            ),
        ),
        (b"not json", None),
        (b'["v", "1"]', None),
        (b'{"v":"2","type":"LIST_CHANGED","listUuid":"list"}', None),
        (b'{"type":"LIST_CHANGED","listUuid":"list"}', None),
        (b'{"v":"1","type":"NEW_TYPE","listUuid":"list"}', None),
        (b'{"v":"1","type":"LIST_CHANGED"}', None),
        (
            b'{"v":"1","type":"USER_NOTIFICATION","listUuid":"list",'
            b'"notificationType":"NEW_NOTIFICATION","senderPublicUuid":"sender"}',
            BringUserNotificationMessage(
                listUuid="list",
                notificationType="NEW_NOTIFICATION",
                senderPublicUuid="sender",
            ),
        ),
    ],
)
def test_parse_push_message(payload: bytes, message: BringPushMessage | None) -> None:
    """Test parsing push messages, ignoring unknown and invalid ones."""
    assert parse_push_message(payload) == message


@pytest.mark.parametrize(
    ("attempt", "rand", "delay"),
    [
        (0, 0.0, 1.0),
        (0, 1.0, 61.0),
        (1, 1.0, 121.0),
        (3, 0.5, 241.0),
        (4, 1.0, 901.0),
        (1000, 1.0, 901.0),
    ],
)
def test_reconnect_backoff(attempt: int, rand: float, delay: float) -> None:
    """Test the reconnect backoff grows exponentially up to the cap."""
    with patch("bring_api.push.random.random", return_value=rand):
        assert RECONNECT_BACKOFF.delay(attempt) == delay


def test_backoffs_never_retry_immediately() -> None:
    """Test every backoff waits at least its floor, the token backoff the longest."""
    with patch("bring_api.push.random.random", return_value=0.0):
        assert REGISTER_BACKOFF.delay(0) == 30
        assert NOT_AUTHORIZED_BACKOFF.delay(0) == 300
    with patch("bring_api.push.random.random", return_value=1.0):
        assert NOT_AUTHORIZED_BACKOFF.delay(10) == 300 + 6 * 3600


@pytest.mark.parametrize(
    ("valid_for", "rand", "delay"),
    [
        (timedelta(hours=24), 0.0, 24 * 3600 - 600),
        (timedelta(hours=24), 1.0, 24 * 3600 - 900),
        (timedelta(minutes=5), 0.0, 0.0),
        (-timedelta(minutes=5), 0.0, 0.0),
    ],
)
def test_token_refresh_delay(valid_for: timedelta, rand: float, delay: float) -> None:
    """Test the token is refreshed 10 to 15 minutes before it expires."""
    now = datetime(2026, 11, 27, tzinfo=UTC)
    with patch("bring_api.push.random.random", return_value=rand):
        assert token_refresh_delay(now + valid_for, now) == delay


def test_token_refresh_delay_naive_expiry() -> None:
    """Test a naive expiry is taken as UTC."""
    now = datetime(2026, 11, 27, tzinfo=UTC)
    with patch("bring_api.push.random.random", return_value=0.0):
        assert token_refresh_delay(datetime(2026, 11, 28), now) == 24 * 3600 - 600


def test_supports_socket_callbacks() -> None:
    """Test a loop that cannot watch sockets, like Windows' ProactorEventLoop, is detected."""
    loop = MagicMock()
    assert supports_socket_callbacks(loop)
    loop.remove_reader.assert_called_once()

    loop.add_reader.side_effect = NotImplementedError
    assert not supports_socket_callbacks(loop)


class FakeSession:
    """Scripted MQTT session: each run returns the next (end, subscribed) pair."""

    script: list[tuple[SessionEnd, bool]] = []
    configs: list[BringPushConfigResponse] = []

    def __init__(
        self,
        config: BringPushConfigResponse,
        ssl_context: object,
        on_subscribed: Callable[[], None],
        on_message: Callable[[BringPushMessage], None],
    ) -> None:
        """Record the session."""
        self.config = config
        self.on_subscribed = on_subscribed
        self.subscribed = False
        FakeSession.configs.append(config)

    async def run(self, refresh_in: float) -> SessionEnd:
        """Return the next scripted end, cancel when the script is done."""
        if not FakeSession.script:
            raise asyncio.CancelledError
        end, subscribed = FakeSession.script.pop(0)
        if subscribed:
            self.subscribed = True
            self.on_subscribed()
        return end


@pytest.fixture(name="sleep")
def mock_sleep() -> Generator[AsyncMock]:
    """Mock sleeping and the session, make jitter deterministic."""
    FakeSession.script = []
    FakeSession.configs = []
    with (
        patch("bring_api.push.asyncio.sleep") as sleep,
        patch("bring_api.push.MqttSession", FakeSession),
        patch("bring_api.push.random.random", return_value=0.0),
        patch("bring_api.push.supports_socket_callbacks", return_value=True),
    ):
        yield sleep


def listener(
    register: list[BringPushConfigResponse | Exception],
) -> tuple[BringPushListener, MagicMock, list[BringPushState]]:
    """Create a listener whose registrations return the given results, then cancel."""
    bring = MagicMock()
    bring.register_push_client = AsyncMock(
        side_effect=[*register, asyncio.CancelledError]
    )
    states: list[BringPushState] = []
    return (
        BringPushListener(bring, "client", MagicMock(), states.append),
        bring,
        states,
    )


async def test_listener_disabled(sleep: AsyncMock) -> None:
    """Test push disabled for the user is rechecked after hours."""
    push_listener, bring, states = listener([BringPushConfigResponse(enabled=False)])

    with pytest.raises(asyncio.CancelledError):
        await push_listener.run()

    assert states == [BringPushState.DISABLED]
    bring.register_push_client.assert_awaited_with("client")
    assert sleep.await_args_list == [call(6 * 3600.0)]


async def test_listener_registration_failure(sleep: AsyncMock) -> None:
    """Test failed registrations back off exponentially."""
    push_listener, _, states = listener(
        [BringRequestException(), BringRequestException(), BringRequestException()]
    )

    with pytest.raises(asyncio.CancelledError):
        await push_listener.run()

    assert states == []
    assert push_listener.state is BringPushState.DISCONNECTED
    assert sleep.await_args_list == [call(30.0), call(30.0), call(30.0)]


async def test_listener_incomplete_config(
    sleep: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Test an enabled config without expiry or a parse error backs off and is logged as warning."""
    push_listener, bring, _ = listener(
        [replace(CONFIG, expiresAt=None), BringParseException("incomplete")]
    )

    with pytest.raises(asyncio.CancelledError):
        await push_listener.run()

    assert len(FakeSession.configs) == 0
    assert sleep.await_args_list == [call(30.0), call(30.0)]
    assert [
        r.levelname for r in caplog.records if "registration failed" in r.message
    ] == [
        "WARNING",
        "WARNING",
    ]


async def test_listener_without_socket_support() -> None:
    """Test a loop that cannot watch sockets reports DISABLED and never registers."""
    push_listener, bring, states = listener([])

    with patch("bring_api.push.supports_socket_callbacks", return_value=False):
        task = asyncio.create_task(push_listener.run())
        await asyncio.sleep(0.01)

    assert states == [BringPushState.DISABLED]
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    bring.register_push_client.assert_not_awaited()


async def test_listener_token_refresh(sleep: AsyncMock) -> None:
    """Test the token is refreshed by registering again, without waiting."""
    push_listener, bring, states = listener([CONFIG, CONFIG])
    FakeSession.script = [(SessionEnd.REFRESH_DUE, True)]

    with pytest.raises(asyncio.CancelledError):
        await push_listener.run()

    assert bring.register_push_client.await_count == 2
    assert states == [
        BringPushState.CONNECTED,
        BringPushState.DISCONNECTED,
    ]
    sleep.assert_not_awaited()


async def test_listener_reconnects_with_same_token(sleep: AsyncMock) -> None:
    """Test a lost connection is reconnected with backoff and the same token."""
    push_listener, bring, states = listener([CONFIG])
    FakeSession.script = [
        (SessionEnd.CONNECTION_LOST, True),
        (SessionEnd.CONNECTION_LOST, False),
        (SessionEnd.CONNECTION_LOST, False),
        (SessionEnd.CONNECTION_LOST, True),
    ]

    with (
        patch("bring_api.push.random.random", return_value=1.0),
        pytest.raises(asyncio.CancelledError),
    ):
        await push_listener.run()

    assert bring.register_push_client.await_count == 1
    assert len(FakeSession.configs) == 5
    assert states == [
        BringPushState.CONNECTED,
        BringPushState.DISCONNECTED,
        BringPushState.CONNECTED,
        BringPushState.DISCONNECTED,
    ]
    # the attempt counter resets after each successful connection
    assert sleep.await_args_list == [call(61.0), call(121.0), call(241.0), call(61.0)]


async def test_listener_reconnect_near_expiry_registers(sleep: AsyncMock) -> None:
    """Test a lost connection close to the token refresh registers again."""
    expiring = replace(CONFIG, expiresAt=datetime.now(UTC) + timedelta(minutes=5))
    push_listener, bring, _ = listener([expiring, CONFIG])
    FakeSession.script = [(SessionEnd.CONNECTION_LOST, True)]

    with pytest.raises(asyncio.CancelledError):
        await push_listener.run()

    assert bring.register_push_client.await_count == 2
    sleep.assert_not_awaited()


async def test_listener_rejected_fresh_token(sleep: AsyncMock) -> None:
    """Test a rejected fresh token is not retried and registering backs off long."""
    push_listener, bring, _ = listener([CONFIG, CONFIG, CONFIG])
    FakeSession.script = [
        (SessionEnd.NOT_AUTHORIZED, False),
        (SessionEnd.NOT_AUTHORIZED, False),
        (SessionEnd.REFRESH_DUE, True),
    ]

    with pytest.raises(asyncio.CancelledError):
        await push_listener.run()

    assert bring.register_push_client.await_count == 4
    # one session per token: a rejected token is never used again
    assert len(FakeSession.configs) == 3
    assert sleep.await_args_list == [call(300.0), call(300.0)]


async def test_listener_rejected_accepted_token(sleep: AsyncMock) -> None:
    """Test a token rejected after it was accepted is replaced after a short delay."""
    push_listener, bring, _ = listener([CONFIG, CONFIG])
    FakeSession.script = [
        (SessionEnd.CONNECTION_LOST, True),
        (SessionEnd.NOT_AUTHORIZED, False),
    ]

    with pytest.raises(asyncio.CancelledError):
        await push_listener.run()

    assert bring.register_push_client.await_count == 2
    assert sleep.await_args_list == [call(1.0), call(1.0)]


@pytest.fixture(name="client")
def mock_paho_client() -> Generator[MagicMock]:
    """Mock the paho client."""
    with patch("bring_api.push.mqtt.Client", autospec=True) as client_class:
        client = client_class.return_value
        client.is_connected.return_value = False
        client.loop_misc.return_value = MQTTErrorCode.MQTT_ERR_SUCCESS
        yield client


def session(
    on_subscribed: Callable[[], None] | None = None,
    on_message: Callable[[BringPushMessage], None] | None = None,
) -> MqttSession:
    """Create a session with mocked callbacks."""
    return MqttSession(
        CONFIG,
        MagicMock(),
        on_subscribed=on_subscribed or MagicMock(),
        on_message=on_message or MagicMock(),
    )


def reason(packet_type: int, value: int) -> ReasonCode:
    """Create a paho reason code."""
    return ReasonCode(packet_type, identifier=value)


async def test_session_connects_and_receives(client: MagicMock) -> None:
    """Test a session authenticates, subscribes and passes on messages."""
    on_subscribed = MagicMock()
    messages: list[BringPushMessage] = []
    mqtt_session = session(on_subscribed, messages.append)
    task = asyncio.create_task(mqtt_session.run(3600))
    await asyncio.sleep(0.05)

    client.username_pw_set.assert_called_once_with(
        username="?x-amz-customauthorizer-name=bring-mqtt-authorizer",
        password="MQTT_TOKEN",
    )
    client.connect.assert_called_once_with(
        host="prefix-ats.iot.us-east-1.amazonaws.com",
        port=443,
        keepalive=60,
        clean_start=True,
    )
    client.on_connect(client, None, MagicMock(), reason(PacketTypes.CONNACK, 0), None)
    client.subscribe.assert_called_once_with("bring/users/user/#", qos=0)
    client.on_subscribe(client, None, 1, [reason(PacketTypes.SUBACK, 0)], None)
    on_subscribed.assert_called_once()

    message = MQTTMessage(topic=b"bring/users/user/lists")
    message.payload = b'{"v":"1","type":"LIST_CHANGED","listUuid":"list"}'
    client.on_message(client, None, message)
    message.payload = b'{"v":"1","type":"UNKNOWN","listUuid":"list"}'
    client.on_message(client, None, message)
    assert messages == [BringListChangedMessage(listUuid="list")]

    client.on_disconnect(
        client, None, MagicMock(), reason(PacketTypes.DISCONNECT, 0x80), None
    )
    assert await task is SessionEnd.CONNECTION_LOST
    assert mqtt_session.subscribed


async def test_session_survives_failing_message_handler(client: MagicMock) -> None:
    """Test an exception in the message handler does not end the session."""
    mqtt_session = session(on_message=MagicMock(side_effect=ValueError))
    task = asyncio.create_task(mqtt_session.run(0.1))
    await asyncio.sleep(0.01)
    message = MQTTMessage(topic=b"bring/users/user/lists")
    message.payload = b'{"v":"1","type":"LIST_CHANGED","listUuid":"list"}'
    client.on_message(client, None, message)

    assert await task is SessionEnd.REFRESH_DUE


async def test_session_refresh_due_disconnects(client: MagicMock) -> None:
    """Test the session disconnects when the token has to be refreshed."""
    task = asyncio.create_task(session().run(0.05))
    await asyncio.sleep(0.01)
    client.is_connected.return_value = True

    assert await task is SessionEnd.REFRESH_DUE
    client.disconnect.assert_called_once()
    client.loop_write.assert_called_once()


async def test_session_close_error_keeps_cancellation(client: MagicMock) -> None:
    """Test a failing DISCONNECT flush does not replace the cancellation."""
    client.loop_write.side_effect = OSError("half closed")
    task = asyncio.create_task(session().run(3600))
    await asyncio.sleep(0.01)
    client.is_connected.return_value = True

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    client.loop_write.assert_called_once()


@pytest.mark.parametrize(
    ("value", "end"),
    [
        (135, SessionEnd.NOT_AUTHORIZED),
        (134, SessionEnd.NOT_AUTHORIZED),
        (136, SessionEnd.CONNECTION_LOST),
    ],
)
async def test_session_connack_failure(
    client: MagicMock, value: int, end: SessionEnd
) -> None:
    """Test a refused connection ends the session, telling rejected tokens apart."""
    task = asyncio.create_task(session().run(3600))
    await asyncio.sleep(0.01)
    client.on_connect(
        client, None, MagicMock(), reason(PacketTypes.CONNACK, value), None
    )
    client.on_disconnect(
        client, None, MagicMock(), reason(PacketTypes.DISCONNECT, 0x80), None
    )

    assert await task is end
    client.subscribe.assert_not_called()


async def test_session_disconnect_not_authorized(client: MagicMock) -> None:
    """Test a disconnect for an expired or revoked token."""
    task = asyncio.create_task(session().run(3600))
    await asyncio.sleep(0.01)
    client.on_disconnect(
        client, None, MagicMock(), reason(PacketTypes.DISCONNECT, 135), None
    )

    assert await task is SessionEnd.NOT_AUTHORIZED


async def test_session_subscription_refused(client: MagicMock) -> None:
    """Test a refused subscription is handled like a rejected token."""
    on_subscribed = MagicMock()
    mqtt_session = session(on_subscribed)
    task = asyncio.create_task(mqtt_session.run(3600))
    await asyncio.sleep(0.01)
    client.on_connect(client, None, MagicMock(), reason(PacketTypes.CONNACK, 0), None)
    client.on_subscribe(client, None, 1, [reason(PacketTypes.SUBACK, 135)], None)

    assert await task is SessionEnd.NOT_AUTHORIZED
    on_subscribed.assert_not_called()
    assert not mqtt_session.subscribed


async def test_session_connect_error(client: MagicMock) -> None:
    """Test a failing TCP/TLS connect ends the session."""
    client.connect.side_effect = OSError("unreachable")

    assert await session().run(3600) is SessionEnd.CONNECTION_LOST


async def test_session_no_answer(client: MagicMock) -> None:
    """Test a broker that never answers ends the session."""
    with patch("bring_api.push.PUSH_CONNECT_TIMEOUT", 0.01):
        assert await session().run(3600) is SessionEnd.CONNECTION_LOST


async def test_session_keepalive_failure(client: MagicMock) -> None:
    """Test a dead connection detected by the keepalive ends the session."""
    client.loop_misc.return_value = MQTTErrorCode.MQTT_ERR_CONN_LOST

    with patch("bring_api.push.MISC_LOOP_INTERVAL", 0.01):
        assert await session().run(3600) is SessionEnd.CONNECTION_LOST


async def test_session_socket_callbacks(client: MagicMock) -> None:
    """Test the socket opened in the executor is served by the event loop."""
    if not supports_socket_callbacks(asyncio.get_running_loop()):
        pytest.skip("The event loop cannot watch sockets (Windows ProactorEventLoop)")
    local, remote = socket.socketpair()
    loop_thread = threading.get_ident()
    connect_threads: list[int] = []

    def connect(**kwargs: object) -> None:
        connect_threads.append(threading.get_ident())
        client.on_socket_open(client, None, local)
        client.on_socket_register_write(client, None, local)

    client.connect.side_effect = connect
    task = asyncio.create_task(session().run(3600))
    await asyncio.sleep(0.05)

    assert connect_threads != [loop_thread]
    client.loop_write.assert_called()
    client.on_socket_unregister_write(client, None, local)

    remote.send(b"\x20")
    await asyncio.sleep(0.05)
    client.loop_read.assert_called()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert local.fileno() == -1
    remote.close()


async def test_session_cancelled_while_connecting(client: MagicMock) -> None:
    """Test a socket opened after the session was cancelled is closed."""
    local, remote = socket.socketpair()
    connecting = threading.Event()
    release = threading.Event()

    def connect(**kwargs: object) -> None:
        connecting.set()
        release.wait(5)
        client.on_socket_open(client, None, local)

    client.connect.side_effect = connect
    task = asyncio.create_task(session().run(3600))
    await asyncio.get_running_loop().run_in_executor(None, connecting.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.sleep(0.05)

    assert local.fileno() == -1
    remote.close()


def test_backoff_floor() -> None:
    """Test a backoff without randomness waits exactly its floor."""
    assert Backoff(floor=2.0, base=0.0, cap=0.0).delay(5) == 2.0
