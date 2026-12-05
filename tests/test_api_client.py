"""
Тесты слоя API (ymd/api/client.py): ретраи, таймауты, прокси, сохранение токена.

Сеть исключена: requests заблокирован в conftest, класс Client подменяется.
Тесты фиксируют ФАКТИЧЕСКОЕ поведение (см. REVIEW.md A1/A2).
"""

import os
import stat
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
import yandex_music.exceptions
from factories import FakeRequest
from yandex_music.utils.request import Request

import ymd.api.client as api_client
from ymd.api.client import (
    ConfiguredRequest,
    _format_expires_in,
    _save_token_to_user_env,
    get_token_via_device_flow,
    init_client,
)
from ymd.exceptions import AuthenticationError

# --------------------------------------------------------------------------- #
#  init_client: как конфигурация доходит до Request
# --------------------------------------------------------------------------- #


class SpyClient:
    """Замена yandex_music.Client: фиксирует аргументы и не ходит в сеть."""

    last: "SpyClient | None" = None

    def __init__(self, token: str | None = None, request: Any = None, **kwargs: Any) -> None:
        self.token = token
        self.request = request
        self.kwargs = kwargs
        self.inited = False
        SpyClient.last = self

    def init(self) -> "SpyClient":
        self.inited = True
        return self


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """time.sleep в модуле client пишется в список вместо реальной паузы."""
    slept: list[float] = []

    def record(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(api_client.time, "sleep", record)
    return slept


@pytest.fixture
def spy_client(monkeypatch: pytest.MonkeyPatch) -> type[SpyClient]:
    SpyClient.last = None
    monkeypatch.setattr(api_client, "Client", SpyClient)
    return SpyClient


def test_init_client_passes_timeout_and_proxy(spy_client: type[SpyClient]) -> None:
    client = init_client(token="t", timeout=7, proxy_url="http://127.0.0.1:8080")

    request = client.request
    assert request._timeout == 7
    assert request.proxies == {"http": "http://127.0.0.1:8080", "https": "http://127.0.0.1:8080"}
    assert spy_client.last is not None and spy_client.last.inited


def test_init_client_without_proxy_leaves_proxies_none(spy_client: type[SpyClient]) -> None:
    assert init_client(token="t").request.proxies is None


def test_no_check_certificate_disables_verify(spy_client: type[SpyClient]) -> None:
    client = init_client(token="t", no_check_certificate=True)
    assert isinstance(client.request, ConfiguredRequest)
    assert client.request.verify is False


def test_default_request_verifies_certificates(spy_client: type[SpyClient]) -> None:
    client = init_client(token="t")
    assert type(client.request) is ConfiguredRequest
    assert client.request.verify is True


def test_insecure_request_forces_verify_false(http: dict[str, Any]) -> None:
    """ConfiguredRequest(verify=False) передаёт verify=False в requests, даже если просили verify=True."""
    request = make_request(ConfiguredRequest, verify=False)

    request.get("https://api.example.com/x", timeout=1, verify=True)

    assert http["calls"][0][1]["verify"] is False


def test_secure_request_does_not_disable_verify(http: dict[str, Any]) -> None:
    request = make_request(ConfiguredRequest)

    request.get("https://api.example.com/x", timeout=1)

    assert "verify" not in http["calls"][0][1]


def test_token_is_passed_to_client(spy_client: type[SpyClient]) -> None:
    init_client(token="secret-token")
    assert spy_client.last is not None and spy_client.last.token == "secret-token"


def test_unauthorized_becomes_authentication_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class Boom(SpyClient):
        def init(self) -> "Boom":
            raise yandex_music.exceptions.UnauthorizedError("401")

    monkeypatch.setattr(api_client, "Client", Boom)

    with pytest.raises(AuthenticationError) as exc:
        init_client(token="bad")

    assert "токен недействителен" in str(exc.value)


def test_network_failure_becomes_authentication_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class Boom(SpyClient):
        def init(self) -> "Boom":
            raise yandex_music.exceptions.NetworkError("сервер недоступен")

    monkeypatch.setattr(api_client, "Client", Boom)

    with pytest.raises(AuthenticationError) as exc:
        init_client(token="t")

    assert "Ошибка при инициализации клиента" in str(exc.value)


# --------------------------------------------------------------------------- #
#  Повторы запросов (ConfiguredRequest._request_wrapper)
# --------------------------------------------------------------------------- #


class FlakyRequest(ConfiguredRequest):
    """ConfiguredRequest, у которого «HTTP-уровень» (_http_request) падает по настройкам."""

    def __init__(
        self,
        exception: BaseException | None = None,
        failures: int = 0,
        timeout: int = 1,
        proxy_url: str | None = None,
        tries: int = 3,
        retry_delay: float = 1.0,
    ) -> None:
        super().__init__(timeout=timeout, proxy_url=proxy_url, tries=tries, retry_delay=retry_delay)
        self.exception = exception
        self.failures = failures
        self.calls = 0

    def _http_request(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self.exception is not None and self.calls <= self.failures:
            raise self.exception
        return FakeResponse(200, b"ok")


def flaky_request(
    exception: BaseException,
    failures: int = 1,
    tries: int = 5,
    retry_delay: float = 0,
) -> FlakyRequest:
    return FlakyRequest(exception, failures=failures, tries=tries, retry_delay=retry_delay)


@pytest.mark.parametrize(
    "exception",
    [
        yandex_music.exceptions.NetworkError("network"),
        yandex_music.exceptions.TimedOutError(),
        yandex_music.exceptions.NetworkError("Bad Gateway"),
    ],
)
def test_transient_errors_are_retried(_no_sleep: list[float], exception: BaseException) -> None:
    request = flaky_request(exception, failures=2, tries=5, retry_delay=1)

    assert request._request_wrapper("get", "https://x") == b"ok"
    assert request.calls == 3


def test_retry_sleeps_between_attempts(_no_sleep: list[float]) -> None:
    request = flaky_request(
        yandex_music.exceptions.NetworkError("x"), failures=3, tries=10, retry_delay=2.5
    )

    request._request_wrapper("get", "https://x")

    assert _no_sleep == [2.5, 2.5, 2.5]


def test_retries_stop_at_tries(_no_sleep: list[float]) -> None:
    request = flaky_request(
        yandex_music.exceptions.NetworkError("x"), failures=10, tries=3, retry_delay=0
    )

    with pytest.raises(yandex_music.exceptions.NetworkError):
        request._request_wrapper("get", "https://x")

    assert request.calls == 3


def test_tries_zero_means_unlimited(_no_sleep: list[float]) -> None:
    request = flaky_request(
        yandex_music.exceptions.NetworkError("x"), failures=50, tries=0, retry_delay=0
    )

    assert request._request_wrapper("get", "https://x") == b"ok"
    assert request.calls == 51


@pytest.mark.parametrize(
    "exception",
    [
        yandex_music.exceptions.NotFoundError("404"),
        yandex_music.exceptions.BadRequestError("400"),
        yandex_music.exceptions.UnauthorizedError("401"),
    ],
)
def test_permanent_errors_are_not_retried(_no_sleep: list[float], exception: BaseException) -> None:
    request = flaky_request(exception, failures=1, tries=5, retry_delay=0)

    with pytest.raises(type(exception)):
        request._request_wrapper("get", "https://x")

    assert request.calls == 1


# --------------------------------------------------------------------------- #
#  Как HTTP-статусы и сетевые сбои превращаются в исключения (yandex_music)
#  От этого зависит корректность ретраев в ConfiguredRequest.
# --------------------------------------------------------------------------- #


class FakeResponse:
    def __init__(self, status_code: int, content: bytes = b"{}") -> None:
        self.status_code = status_code
        self.content = content


def make_request(cls: type[Request] = Request, **kwargs: Any) -> Any:
    """Request с привязанным Client — как это делает Client(token, request=...) в проде."""
    from yandex_music import Client

    kwargs.setdefault("timeout", 1)
    request = cls(**kwargs)
    Client(token="test-token", request=request)
    return request


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Подменяет Session.request: пишет вызовы в box['calls'], отдаёт box['result'].

    Session, а не requests.request: ConfiguredRequest держит один объект Session
    ради Keep-Alive (см. REVIEW.md §3.1).
    """
    import requests

    box: dict[str, Any] = {
        "calls": [],
        "sessions": [],
        "result": FakeResponse(200, b'{"result": {}}'),
        "raise": None,
    }

    def fake_request(self: Any, *args: Any, **kwargs: Any) -> Any:
        box["calls"].append((args, kwargs))
        if id(self) not in {id(s) for s in box["sessions"]}:
            box["sessions"].append(self)
        if box["raise"] is not None:
            raise box["raise"]
        outcome = box["result"]
        if isinstance(outcome, list):
            index = len(box["calls"]) - 1
            outcome = outcome[index] if index < len(outcome) else outcome[-1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(requests.Session, "request", fake_request)
    monkeypatch.setattr(requests, "request", fake_request)
    return box


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_retryable_http_statuses_raise_network_error(http: dict[str, Any], status: int) -> None:
    """429/5xx -> NetworkError, то есть попадают в ветку ретраев (инвариант AGENTS.md)."""
    http["result"] = FakeResponse(status, b'{"error": "busy"}')
    request = make_request()

    with pytest.raises(yandex_music.exceptions.NetworkError):
        request._request_wrapper("get", "https://api.example.com/x", timeout=1)


@pytest.mark.parametrize(
    "status,expected",
    [
        (400, yandex_music.exceptions.BadRequestError),
        (401, yandex_music.exceptions.UnauthorizedError),
        (403, yandex_music.exceptions.UnauthorizedError),
        (404, yandex_music.exceptions.NotFoundError),
    ],
)
def test_permanent_http_statuses_raise_specific_errors(
    http: dict[str, Any], status: int, expected: type
) -> None:
    """400/401/403/404 -> отдельные классы; 401/403/404 не являются NetworkError."""
    http["result"] = FakeResponse(status, b'{"error": "nope"}')
    request = make_request()

    with pytest.raises(expected):
        request._request_wrapper("get", "https://api.example.com/x", timeout=1)


def test_connection_error_becomes_network_error_and_is_retried(
    http: dict[str, Any], _no_sleep: list[float]
) -> None:
    """requests.ConnectionError оборачивается в NetworkError -> повтор выполняется."""
    import requests

    http["raise"] = requests.exceptions.ConnectionError("dns")
    request = make_request(ConfiguredRequest, tries=2, retry_delay=0)

    with pytest.raises(yandex_music.exceptions.NetworkError):
        request._request_wrapper("get", "https://api.example.com/x", timeout=1)

    assert len(http["calls"]) == 2


def test_timeout_becomes_timed_out_error_and_is_retried(
    http: dict[str, Any], _no_sleep: list[float]
) -> None:
    import requests

    http["raise"] = requests.exceptions.ReadTimeout("slow")
    request = make_request(ConfiguredRequest, tries=3, retry_delay=0)

    with pytest.raises(yandex_music.exceptions.TimedOutError):
        request._request_wrapper("get", "https://api.example.com/x", timeout=1)

    assert len(http["calls"]) == 3


def test_429_then_success_retries_until_ok(http: dict[str, Any], _no_sleep: list[float]) -> None:
    http["result"] = [
        FakeResponse(429, b"{}"),
        FakeResponse(500, b"{}"),
        FakeResponse(200, b'{"result": {}}'),
    ]
    request = make_request(ConfiguredRequest, tries=5, retry_delay=0)

    assert (
        request._request_wrapper("get", "https://api.example.com/x", timeout=1) == b'{"result": {}}'
    )
    assert len(http["calls"]) == 3


def test_insecure_request_passes_verify_false_through_retries(http: dict[str, Any]) -> None:
    """verify=False от --no-check-certificate доходит до requests даже под ретраями."""
    request = make_request(ConfiguredRequest, verify=False, tries=2, retry_delay=0)

    request._request_wrapper("get", "https://api.example.com/x", timeout=1, verify=True)

    assert http["calls"][0][1]["verify"] is False


def test_proxy_and_timeout_reach_requests(http: dict[str, Any]) -> None:
    request = make_request(timeout=11, proxy_url="socks5://127.0.0.1:1080")

    request.get("https://api.example.com/x")

    kwargs = http["calls"][0][1]
    assert kwargs["timeout"] == 11
    assert kwargs["proxies"] == {
        "http": "socks5://127.0.0.1:1080",
        "https": "socks5://127.0.0.1:1080",
    }


# --------------------------------------------------------------------------- #
#  Keep-Alive: один Session на весь прогон (REVIEW.md §3.1)
# --------------------------------------------------------------------------- #


def test_single_session_reused_across_requests(http: dict[str, Any]) -> None:
    """Все запросы одного ConfiguredRequest идут через один Session → TLS не пересогласуется."""
    request = make_request(ConfiguredRequest, tries=1, retry_delay=0)

    for _ in range(3):
        request.get("https://api.example.com/x")

    assert len(http["calls"]) == 3
    assert len(http["sessions"]) == 1


def test_keep_alive_header_is_set(http: dict[str, Any]) -> None:
    request = make_request(ConfiguredRequest, tries=1, retry_delay=0)

    request.get("https://api.example.com/x")

    assert request.session.headers.get("Connection") == "keep-alive"


def test_retries_stay_on_the_same_session(http: dict[str, Any], _no_sleep: list[float]) -> None:
    http["result"] = [FakeResponse(500, b"{}"), FakeResponse(200, b'{"result": {}}')]
    request = make_request(ConfiguredRequest, tries=3, retry_delay=0)

    request._request_wrapper("get", "https://api.example.com/x", timeout=1)

    assert len(http["calls"]) == 2
    assert len(http["sessions"]) == 1


# --------------------------------------------------------------------------- #
#  Потоковая загрузка аудио (ConfiguredRequest.stream_to)
# --------------------------------------------------------------------------- #


class FakeStreamResponse:
    def __init__(self, status_code: int, chunks: list[bytes]) -> None:
        self.status_code = status_code
        self.content = b""
        self._chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size: int = 1024) -> Any:
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def stream(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Подменяет Session.request для потоковых ответов."""
    import requests

    box: dict[str, Any] = {
        "calls": [],
        "chunks": [b"aaa", b"bbb", b"c"],
        "status": 200,
        "raise": None,
    }

    def fake_request(self: Any, *args: Any, **kwargs: Any) -> Any:
        box["calls"].append((args, kwargs))
        if box["raise"] is not None:
            raise box["raise"]
        return FakeStreamResponse(box["status"], box["chunks"])

    monkeypatch.setattr(requests.Session, "request", fake_request)
    return box


def test_stream_to_writes_all_chunks(tmp_path: Path, stream: dict[str, Any]) -> None:
    request = make_request(ConfiguredRequest, tries=1, retry_delay=0)
    target = tmp_path / "track.mp3"

    with open(target, "wb") as handle:
        written = request.stream_to("https://cdn.example.com/a.mp3", handle)

    assert written == 7
    assert target.read_bytes() == b"aaabbbc"


def test_stream_to_passes_proxy_timeout_and_verify(tmp_path: Path, stream: dict[str, Any]) -> None:
    request = make_request(
        ConfiguredRequest, timeout=13, proxy_url="http://127.0.0.1:8080", verify=False
    )

    with open(tmp_path / "t.mp3", "wb") as handle:
        request.stream_to("https://cdn.example.com/a.mp3", handle)

    kwargs = stream["calls"][0][1]
    assert kwargs["timeout"] == 13
    assert kwargs["verify"] is False
    assert kwargs["proxies"] == {"http": "http://127.0.0.1:8080", "https": "http://127.0.0.1:8080"}
    assert kwargs["stream"] is True


def test_stream_to_retries_transient_failure(
    tmp_path: Path, stream: dict[str, Any], _no_sleep: list[float]
) -> None:
    """Обрыв потока ретраится, а частичные данные в файл не остаются."""
    import requests

    stream["raise"] = requests.exceptions.ConnectionError("interrupted")
    request = make_request(ConfiguredRequest, tries=3, retry_delay=0)
    target = tmp_path / "track.mp3"

    with open(target, "wb") as handle, pytest.raises(yandex_music.exceptions.NetworkError):
        request.stream_to("https://cdn.example.com/a.mp3", handle)

    assert len(stream["calls"]) == 3
    assert target.read_bytes() == b""


def test_stream_to_does_not_retry_404(tmp_path: Path, stream: dict[str, Any]) -> None:
    stream["status"] = 404
    stream["chunks"] = []
    request = make_request(ConfiguredRequest, tries=5, retry_delay=0)

    with (
        open(tmp_path / "t.mp3", "wb") as handle,
        pytest.raises(yandex_music.exceptions.NotFoundError),
    ):
        request.stream_to("https://cdn.example.com/a.mp3", handle)

    assert len(stream["calls"]) == 1


# --------------------------------------------------------------------------- #
#  Сохранение токена в ~/.ymd/.env
# --------------------------------------------------------------------------- #


def test_save_token_creates_file_with_0600(fake_home: Path) -> None:
    _save_token_to_user_env("tok-1")

    env_file = fake_home / ".ymd" / ".env"
    assert env_file.read_text(encoding="utf-8") == "YANDEX_MUSIC_TOKEN=tok-1\n"
    if os.name == "posix":
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_save_token_replaces_existing_line(fake_home: Path) -> None:
    env_file = fake_home / ".ymd" / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("OTHER=1\nYANDEX_MUSIC_TOKEN=old\nLAST=2\n", encoding="utf-8")

    _save_token_to_user_env("new")

    assert env_file.read_text(encoding="utf-8") == "OTHER=1\nYANDEX_MUSIC_TOKEN=new\nLAST=2\n"


def test_save_token_reads_file_with_bom(fake_home: Path) -> None:
    env_file = fake_home / ".ymd" / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("\ufeffYANDEX_MUSIC_TOKEN=old\n", encoding="utf-8")

    _save_token_to_user_env("new")

    text = env_file.read_text(encoding="utf-8")
    assert text == "YANDEX_MUSIC_TOKEN=new\n"
    assert "\ufeff" not in text


def test_save_token_written_without_bom(fake_home: Path) -> None:
    _save_token_to_user_env("tok")

    raw = (fake_home / ".ymd" / ".env").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")


# --------------------------------------------------------------------------- #
#  Device Flow
# --------------------------------------------------------------------------- #


class FakeDeviceToken:
    access_token = "device-token-1234567890"
    expires_in = 31536000


class FakeDeviceClient:
    """Замена yandex_music.Client внутри get_token_via_device_flow."""

    instances: list["FakeDeviceClient"] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        FakeDeviceClient.instances.append(self)

    def device_auth(self, on_code: Any = None, **kwargs: Any) -> FakeDeviceToken:
        on_code(FakeCode())
        return FakeDeviceToken()


class FakeCode:
    verification_url = "https://oauth.yandex.ru/device"
    user_code = "ABCD-1234"


@pytest.fixture
def device_client(monkeypatch: pytest.MonkeyPatch) -> type[FakeDeviceClient]:
    import yandex_music

    FakeDeviceClient.instances = []
    monkeypatch.setattr(yandex_music, "Client", FakeDeviceClient)
    monkeypatch.setattr("webbrowser.open", lambda url: True)
    return FakeDeviceClient


def test_device_flow_returns_token_and_saves_it(
    device_client: type[FakeDeviceClient], fake_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    token = get_token_via_device_flow()

    assert token == "device-token-1234567890"
    assert (
        (fake_home / ".ymd" / ".env").read_text(encoding="utf-8").startswith("YANDEX_MUSIC_TOKEN=")
    )
    out = capsys.readouterr().out
    assert "ABCD-1234" in out
    # полный токен в stdout не печатается, только префикс
    assert "device-token-1234567890" not in out


def test_device_flow_without_request_creates_plain_client(
    device_client: type[FakeDeviceClient], fake_home: Path
) -> None:
    """Без request (вызов напрямую) Client создаётся по-прежнему без аргументов."""
    get_token_via_device_flow()

    created = device_client.instances[0]
    assert "request" not in created.kwargs
    assert created.args == ()


def test_device_flow_failure_becomes_authentication_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import yandex_music

    class Broken:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def device_auth(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("expired_code")

    monkeypatch.setattr(yandex_music, "Client", Broken)
    monkeypatch.setattr("webbrowser.open", lambda url: True)

    with pytest.raises(AuthenticationError) as exc:
        get_token_via_device_flow()

    assert "expired_code" in str(exc.value)


def test_init_client_without_token_falls_back_to_device_flow(
    spy_client: type[SpyClient], monkeypatch: pytest.MonkeyPatch, fake_home: Path
) -> None:
    seen: list[Any] = []

    def fake_flow(request: Any = None) -> str:
        seen.append(request)
        return "flow-token"

    monkeypatch.setattr(api_client, "get_token_via_device_flow", fake_flow)

    client = init_client(token=None, timeout=9, proxy_url="http://proxy:3128")

    assert client.token == "flow-token"
    # Device Flow получает тот же Request: --proxy/--timeout/--tries/
    # --no-check-certificate действуют и на этапе авторизации (баг A1).
    assert isinstance(seen[0], ConfiguredRequest)
    assert seen[0]._timeout == 9
    assert seen[0].proxies == {"http": "http://proxy:3128", "https": "http://proxy:3128"}


def test_device_flow_receives_request(
    device_client: type[FakeDeviceClient], fake_home: Path
) -> None:
    """get_token_via_device_flow(request=...) прокидывает его в Client (баг A1)."""
    request = ConfiguredRequest(timeout=3, proxy_url="socks5://127.0.0.1:1080", tries=4)

    get_token_via_device_flow(request=request)

    created = device_client.instances[0]
    assert created.kwargs["request"] is request


def test_fake_request_records_calls() -> None:
    """Самопроверка тестовой заглушки Request (используется в тестах metadata)."""
    request = FakeRequest(b"bytes")
    request.retrieve("cover")
    assert request.urls == ["cover"]


# --------------------------------------------------------------------------- #
#  Человекочитаемый срок действия токена
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (365 * 86400, "365 дней"),
        (86400, "1 день"),
        (2 * 86400, "2 дня"),
        (5 * 86400, "5 дней"),
        (21 * 86400, "21 день"),
        (30 * 86400, "30 дней"),
        (11 * 86400, "11 дней"),
        (111 * 86400, "111 дней"),
        (3 * 3600, "3 ч."),
        (23 * 3600 + 59 * 60 + 59, "23 ч."),
        (30 * 60, "30 мин."),
        (60, "1 мин."),
        (59, "59 сек."),
    ],
)
def test_format_expires_in_words(seconds: int, expected: str) -> None:
    assert _format_expires_in(seconds).startswith(expected)


def test_format_expires_in_days_shows_expiry_date() -> None:
    """Год жизни токена — «365 дней (до <дата>)», а не «31536000 секунд»."""
    assert _format_expires_in(365 * 86400) == (
        f"365 дней (до {(date.today() + timedelta(days=365)).isoformat()})"
    )


def test_format_expires_in_short_terms_have_no_date() -> None:
    assert "(до" not in _format_expires_in(6 * 3600)
    assert "(до" not in _format_expires_in(45 * 60)


@pytest.mark.parametrize("seconds", [None, 0, -1])
def test_format_expires_in_empty_for_unknown(seconds: int | None) -> None:
    assert _format_expires_in(seconds) == ""


def test_device_flow_prints_readable_expiry(
    device_client: type[FakeDeviceClient], fake_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """expires_in=31536000 → «Истекает через: 365 дней (до …)», сырых секунд нет."""
    get_token_via_device_flow()

    out = capsys.readouterr().out
    assert "Истекает через: 365 дней (до " in out
    assert "31536000" not in out


def test_device_flow_skips_expiry_line_when_unknown(
    device_client: type[FakeDeviceClient],
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(FakeDeviceToken, "expires_in", None)

    assert get_token_via_device_flow() == "device-token-1234567890"

    out = capsys.readouterr().out
    assert "Истекает через" not in out
    assert "Токен получен" in out
