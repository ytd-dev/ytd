"""
Инициализация клиента Яндекс.Музыки: таймауты, повторы запросов,
отключение проверки сертификатов и Device Flow для получения токена.
"""

import contextlib
import logging
import math
import os
import time
import warnings
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any, BinaryIO

import requests
import yandex_music.exceptions
from yandex_music import Client
from yandex_music.utils.request import Request
from yandex_music.utils.schema_mismatch import set_current_endpoint

from ymd.config import AppConfig
from ymd.exceptions import AuthenticationError

logger = logging.getLogger(__name__)

_INSECURE_WARNING_SHOWN = False

# Размер порции при потоковой загрузке аудио: 256 KiB достаточно, чтобы
# не гонять лишний раз системные вызовы и не держать в памяти весь трек.
CHUNK_SIZE = 256 * 1024

# Потолок паузы на 429 Too Many Requests, секунд: Retry-After сервера может
# обещать часы, но держать процесс ради этого мы не можем — после потолок
# пауза ограничена, а попытки продолжаются в рамках --tries.
MAX_BACKOFF_DELAY = 60.0


class RateLimitError(yandex_music.exceptions.NetworkError):
    """
    HTTP 429 Too Many Requests.

    В библиотеке yandex-music 429 превращается в обычный NetworkError и
    заголовок Retry-After теряется (см. _handle_error_response в
    yandex_music/utils/request_base.py); здесь поднимаем свой класс, чтобы
    _retry_sleep уважал серверную паузу.

    Args:
        message: текст ошибки (сообщение из тела ответа, если распознано)
        retry_after: пауза из заголовка Retry-After в секундах либо None
    """

    def __init__(self, message: str = "", retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _parse_retry_after(value: str | None) -> float | None:
    """
    Заголовок Retry-After → секунды паузы либо None (нет/не распознан).

    Формат по RFC 9110: целые секунды ('30') либо HTTP-дата
    ('Wed, 21 Oct 2015 07:28:00 GMT'). Отрицательные и невалидные значения
    → None или 0.
    """
    if not value:
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        # 'inf'/'nan' — формально валидные float: inf заморозил бы time.sleep,
        # nan вернул бы из time.sleep ValueError. Считаем их нераспознанными.
        if not math.isfinite(seconds):
            return None
        return max(seconds, 0.0)
    with contextlib.suppress(TypeError, ValueError, OverflowError):
        moment = parsedate_to_datetime(text)
        if moment.tzinfo is None:
            return None
        delta = (moment - datetime.now(timezone.utc)).total_seconds()
        return max(delta, 0.0)
    return None


def _content_length(response: requests.Response) -> int | None:
    """Content-Length ответа как положительное int либо None (нет/мусор/0)."""
    headers = getattr(response, "headers", None) or {}
    raw = headers.get("Content-Length")
    try:
        size = int(str(raw))
    except (TypeError, ValueError):
        return None
    return size if size > 0 else None


class ConfiguredRequest(Request):
    """
    Request с таймаутом, прокси, отключением проверки SSL и повторами запросов.

    Заменяет прежнюю связку «InsecureRequest + подмена request._request_wrapper»:
    объект создаётся один раз и передаётся в `Client(request=...)`, поэтому
    Device Flow, API, обложки и прямые ссылки на файлы идут через одни и те же
    настройки (--proxy, --timeout, --no-check-certificate, --tries).

    Все запросы идут через один `requests.Session`: TCP+TLS устанавливаются
    один раз и переиспользуются (Keep-Alive). Для прогона на сотни треков это
    снимает ~1 рукопожатие на запрос — самый заметный выигрыш в однопоточном
    режиме, где параллелить сети нельзя.

    Args:
        timeout: таймаут запросов, секунд
        proxy_url: URL прокси
        tries: число попыток при сетевых ошибках (0 = бесконечно)
        retry_delay: пауза между попытками, секунд
        verify: проверять SSL-сертификаты (--no-check-certificate → False)
        session: готовый `requests.Session` (для тестов); по умолчанию создаётся свой
    """

    def __init__(
        self,
        timeout: int = 20,
        proxy_url: str | None = None,
        tries: int = 20,
        retry_delay: float = 5,
        verify: bool = True,
        session: requests.Session | None = None,
    ) -> None:
        super().__init__(timeout=timeout, proxy_url=proxy_url)
        self.tries = tries
        self.retry_delay = retry_delay
        self.verify = verify
        self.session = session if session is not None else requests.Session()

    # ------------------------------------------------------------------ #
    #  HTTP-ядро
    # ------------------------------------------------------------------ #

    def _http_request(self, *args: Any, **kwargs: Any) -> requests.Response:
        """
        Один запрос через общий Session с сопоставлением ошибок как в библиотеке.

        Повторы здесь не при чём — этим занимается вызывающий код.
        """
        try:
            response = self.session.request(*args, **kwargs)
        except requests.Timeout as e:
            raise yandex_music.exceptions.TimedOutError() from e
        except requests.RequestException as e:
            raise yandex_music.exceptions.NetworkError(str(e)) from e

        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            # 429 обрабатываем сами: библиотека теряет Retry-After
            # (см. RateLimitError), а паузу должен диктовать сервер.
            headers = getattr(response, "headers", None) or {}
            raise RateLimitError(
                self._rate_limit_message(response),
                retry_after=_parse_retry_after(headers.get("Retry-After")),
            )
        if not HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
            # 401/403 → UnauthorizedError, 400 → BadRequestError,
            # 404 → NotFoundError, остальное (5xx) → NetworkError.
            self._handle_error_response(response.status_code, response.content)
        return response

    def _rate_limit_message(self, response: requests.Response) -> str:
        """Текст ошибки 429: сообщение из JSON-тела ответа, если распознаётся."""
        try:
            parsed = self._parse(response.content)
            if parsed is not None:
                message = parsed.get_error()
                if message:
                    return f"429 Too Many Requests: {message}"
        except (
            yandex_music.exceptions.YandexMusicError,
            AttributeError,
            ValueError,
        ):  # noqa: PERF203 — тело/клиент могут быть неполными (тесты, нестандартный Request)
            pass
        return "429 Too Many Requests"

    def _retry_sleep(self, attempt: int, error: Exception) -> None:
        """
        Пауза перед повтором; при исчерпании попыток пробрасывает ошибку.

        429 (RateLimitError): если сервер прислал Retry-After — спим ровно
        столько (но не дольше MAX_BACKOFF_DELAY); иначе — экспоненциальный
        backoff от --retry-delay с тем же потолком. При --retry-delay 0 не
        спим вовсе (нулевая задержка для тестов/пакетных прогонов).
        Обычные сетевые сбои/5xx: как раньше — фиксированный --retry-delay.
        """
        if self.tries and attempt >= self.tries:
            logger.error(f"Запрос не удался после {attempt} попыток: {error}")
            raise error

        try:
            delay = float(self.retry_delay)
        except (
            TypeError,
            ValueError,
        ):  # --retry-delay валидируется парсером; защита на всякий случай
            delay = 0.0
        reason = f"Сетевая ошибка: {error}"
        if isinstance(error, RateLimitError):
            if error.retry_after is not None:
                delay = min(error.retry_after, MAX_BACKOFF_DELAY)
                reason = f"429 Too Many Requests: сервер попросил паузу {error.retry_after:g} с"
            else:
                # экспоненциальный backoff; 2**min(...) — чтобы не считать
                # гигантские степени при tries=0 (бесконечные попытки)
                delay = min(self.retry_delay * (2 ** min(attempt - 1, 20)), MAX_BACKOFF_DELAY)
                reason = "429 Too Many Requests: экспоненциальная пауза (нет Retry-After)"

        logger.warning(f"{reason} (попытка {attempt}). Повтор через {delay:g} с...")
        if delay > 0:
            time.sleep(delay)

    def _request_wrapper(self, *args: Any, **kwargs: Any) -> bytes:
        if not self.verify:
            kwargs["verify"] = False

        # set_current_endpoint и _prepare_kwargs — часть контракта библиотеки
        # (диагностика несовпадений схемы, сериализация json, подстановка
        # User-Agent и таймаута по умолчанию).
        set_current_endpoint(*args[:2])
        kwargs.setdefault("timeout", self._timeout)
        kwargs = self._prepare_kwargs(kwargs)

        attempt = 0
        while True:
            attempt += 1
            try:
                return self._http_request(*args, **kwargs).content
            except (
                yandex_music.exceptions.NotFoundError,
                yandex_music.exceptions.BadRequestError,
                yandex_music.exceptions.UnauthorizedError,
            ):
                # 404/400/401 — не сетевые сбои: повторять такие запросы
                # бессмысленно (NotFoundError/BadRequestError наследуются от
                # NetworkError и иначе попали бы в ретраи ниже). Пробрасываем.
                raise
            except (
                yandex_music.exceptions.NetworkError,
                yandex_music.exceptions.TimedOutError,
            ) as e:
                self._retry_sleep(attempt, e)

    def stream_to(
        self,
        url: str,
        destination: BinaryIO,
        *,
        timeout: int | None = None,
        chunk_size: int = CHUNK_SIZE,
        on_progress: Callable[[int, int | None], None] | None = None,
    ) -> int:
        """
        Качает url потоком в открытый бинарный файл, не держа тело в памяти.

        Те же настройки, что и у остальных запросов: прокси, таймаут, проверка
        SSL и повторы. Порванная посередине соединение — частый случай, поэтому
        при повторе файл обрезается и качается заново с начала: на выходе не
        может склеиться хвост одного ответа с головой другого.

        Args:
            url: прямая ссылка на файл
            destination: открытый на запись бинарный файл (обычно '.part')
            timeout: таймаут ожидания одной порции, секунд (по умолчанию — из настроек)
            chunk_size: размер порции, байт
            on_progress: callback (скачано_байт, всего_байт или None),
                вызывается после каждой порции и один раз в конце; при
                повторе отсчёт идёт заново с нуля. Всего — из заголовка
                Content-Length (положительное число), иначе None.

        Returns:
            Число записанных байтов.

        Raises:
            yandex_music.exceptions.YandexMusicError: сетевые и HTTP-сбои.
            OSError: ошибки записи на диск.
        """
        request_kwargs: dict[str, Any] = {
            "proxies": self.proxies,
            "timeout": self._timeout if timeout is None else timeout,
            "verify": self.verify,
            "stream": True,
        }
        kwargs = self._prepare_kwargs(request_kwargs)

        attempt = 0
        while True:
            attempt += 1
            response: requests.Response | None = None
            try:
                response = self._http_request("GET", url, **kwargs)
                total = _content_length(response)
                written = 0
                for chunk in response.iter_content(chunk_size=chunk_size):
                    if chunk:
                        destination.write(chunk)
                        written += len(chunk)
                        if on_progress is not None:
                            on_progress(written, total)
                if on_progress is not None:
                    on_progress(written, total)  # финальное обновление (100%)
                destination.flush()
                return written
            except (
                yandex_music.exceptions.NotFoundError,
                yandex_music.exceptions.BadRequestError,
                yandex_music.exceptions.UnauthorizedError,
            ):
                raise
            except (yandex_music.exceptions.YandexMusicError, requests.RequestException) as e:
                # недокачанные байты недопустимы: обрезаем и пробуем заново
                try:
                    destination.seek(0)
                    destination.truncate(0)
                except OSError:
                    pass
                self._retry_sleep(attempt, e)
            finally:
                if response is not None:
                    response.close()


def _suppress_insecure_warnings() -> None:
    """Отключает предупреждения urllib3 о непроверяемых сертификатах (один печатный вывод)."""
    global _INSECURE_WARNING_SHOWN  # noqa: PLW0603 — один печатный вывод на процесс
    try:
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:  # noqa: BLE001, S110 — предупреждения urllib3 не критичны для загрузки
        pass
    warnings.filterwarnings("ignore", message="Unverified HTTPS request")
    if not _INSECURE_WARNING_SHOWN:
        print("⚠️  Проверка SSL-сертификатов отключена (--no-check-certificate)")
        _INSECURE_WARNING_SHOWN = True


def _build_request(
    timeout: int,
    proxy_url: str | None,
    tries: int,
    retry_delay: float,
    no_check_certificate: bool,
) -> ConfiguredRequest:
    """Создаёт настроенный Request (единый для Device Flow и основного клиента)."""
    if no_check_certificate:
        _suppress_insecure_warnings()
    return ConfiguredRequest(
        timeout=timeout,
        proxy_url=proxy_url,
        tries=tries,
        retry_delay=retry_delay,
        verify=not no_check_certificate,
    )


def init_client(
    token: str | None = None,
    timeout: int = 20,
    proxy_url: str | None = None,
    tries: int = 20,
    retry_delay: float = 5,
    no_check_certificate: bool = False,
) -> Client:
    """
    Инициализирует клиент Яндекс.Музыки.

    Args:
        token: OAuth токен (если не указан, будет получен через Device Flow)
        timeout: таймаут запросов, секунд
        proxy_url: URL прокси (опционально)
        tries: число попыток запроса при сетевых ошибках (0 = бесконечно)
        retry_delay: пауза между попытками, секунд
        no_check_certificate: отключить проверку SSL-сертификатов

    Returns:
        Инициализированный Client

    Raises:
        AuthenticationError: если не удалось авторизоваться
    """
    try:
        # Request строится ДО авторизации: device_auth ходит через self._request.post
        # (yandex_music/_client/device_auth.py), поэтому без этого --proxy/--timeout/
        # --no-check-certificate на этапе авторизации игнорировались.
        request = _build_request(timeout, proxy_url, tries, retry_delay, no_check_certificate)

        if not token:
            logger.info("Токен не указан, пробуем получить через Device Flow...")
            token = get_token_via_device_flow(request=request)

        client = Client(token, request=request)
        client.init()

        logger.info("Клиент Яндекс.Музыки инициализирован")
        return client

    except AuthenticationError:
        raise
    except yandex_music.exceptions.UnauthorizedError as e:
        raise AuthenticationError(
            f"Не удалось авторизоваться: токен недействителен или истёк ({e})"
        ) from e
    except Exception as e:
        raise AuthenticationError(f"Ошибка при инициализации клиента: {e}") from e


def _save_token_to_user_env(token_str: str) -> None:
    """
    Сохраняет токен в ~/.ymd/.env (строка YANDEX_MUSIC_TOKEN=...).

    Существующие остальные строки файла сохраняются; строка токена заменяется, а
    её дубликаты удаляются (несколько YANDEX_MUSIC_TOKEN= с разными значениями
    читаются разными загрузчиками .env по-разному). Файл создаётся сразу с правами
    0600 (os.open), а для уже существующего права выставляются fchmod'ом ДО
    записи — иначе «write_text + chmod» оставлял бы токен на мгновение доступным
    на чтение всем в системе (например, со старыми 0644 от прежней версии
    ymd). Ошибка записи не прерывает работу: токен всё равно будет возвращён.
    """
    try:
        config_dir = Path.home() / ".ymd"
        config_dir.mkdir(parents=True, exist_ok=True)
        env_file = config_dir / ".env"

        lines = []
        token_written = False
        if env_file.is_file():
            # utf-8-sig: файл, созданный Блокнотом или PowerShell, может быть
            # с BOM — без его снятия существующая строка токена не найдётся
            for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                if line.strip().startswith("YANDEX_MUSIC_TOKEN="):
                    if not token_written:
                        lines.append(f"YANDEX_MUSIC_TOKEN={token_str}")
                        token_written = True
                    continue  # все остальные дубли токена выбрасываем
                lines.append(line)
        if not token_written:
            lines.append(f"YANDEX_MUSIC_TOKEN={token_str}")

        data = ("\n".join(lines) + "\n").encode("utf-8")

        # Права 0600 задаются прямо при создании файла (umask не влияет на режим
        # из os.open для уже существующего файла, поэтому ниже ещё os.chmod).
        fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            # Для УЖЕ существующего файла mode у os.open не применяется: права
            # 0600 выставляем fchmod'ом ДО записи, чтобы токен не лёг на мгновение
            # в файл со старыми (например 0644) правами.
            fchmod = getattr(os, "fchmod", None)
            if fchmod is not None:
                with contextlib.suppress(OSError):
                    fchmod(fd, 0o600)
            os.write(fd, data)
        finally:
            os.close(fd)

        # На POSIX-системах выставляем права rw------- (0600)
        with contextlib.suppress(AttributeError, OSError):
            os.chmod(env_file, 0o600)

        print(f"🔒 Токен сохранён в {env_file} (последующие запуски не потребуют авторизации)")
    except OSError as e:
        logger.warning(f"Не удалось сохранить токен в ~/.ymd/.env: {e}")


def _plural_ru(value: int, one: str, few: str, many: str) -> str:
    """Русское склонение существительного с числом: 1 день, 2 дня, 5 дней, 21 день."""
    last_two = abs(value) % 100
    if 11 <= last_two <= 14:
        form = many
    else:
        last = last_two % 10
        form = one if last == 1 else few if 2 <= last <= 4 else many
    return f"{value} {form}"


def _format_expires_in(seconds: int | None) -> str:
    """
    Человекочитаемый срок действия токена вместо «31536000 секунд».

    Дни (с датой истечения) показываются от суток и больше — OAuth-токены Яндекса
    живут год, и «31536000 секунд» читается хуже, чем «365 дней (до 2027-12-05)».
    Пустая строка, если срок неизвестен (None) или нулевой/отрицательный: такую
    строку печатать не нужно.
    """
    if seconds is None or seconds <= 0:
        return ""
    if seconds >= 86400:
        days = seconds // 86400
        until = date.today() + timedelta(days=days)
        return f"{_plural_ru(days, 'день', 'дня', 'дней')} (до {until.isoformat()})"
    if seconds >= 3600:
        return f"{seconds // 3600} ч."
    if seconds >= 60:
        return f"{seconds // 60} мин."
    return f"{seconds} сек."


def get_token_via_device_flow(request: Request | None = None) -> str:
    """
    Получает OAuth токен через Device Flow (Яндекс просит подтвердить вход
    в браузере по коду).

    Args:
        request: настроенный Request (proxy/timeout/verify/ретраи). Device Flow
            ходит через `client._request`, поэтому без него --proxy/--timeout/
            --no-check-certificate на этапе авторизации игнорируются.

    Returns:
        Access token (автоматически сохраняется в ~/.ymd/.env)

    Raises:
        AuthenticationError: если не удалось получить токен
    """
    import webbrowser

    from yandex_music import Client as _Client

    def on_code(code):
        url = code.verification_url
        user_code = code.user_code
        print("\n" + "=" * 60)
        print(f"1. Откройте в браузере: {url} (или https://oauth.yandex.ru/device)")
        print(f"2. Введите код: {user_code}")
        print("3. Подтвердите вход на странице Яндекса")
        print("=" * 60 + "\n")

        # не удалось открыть браузер — код авторизации и так показан в консоли
        with contextlib.suppress(Exception):
            webbrowser.open(url)

    try:
        client = _Client(request=request) if request is not None else _Client()
        token = client.device_auth(on_code=on_code)

        # Сам токен (даже префикс) в stdout не печатается: лог терминала и
        # артефакты CI не должны содержать материал для компрометации.
        print("\n✅ Токен получен")
        expires_in = _format_expires_in(token.expires_in)
        if expires_in:
            print(f"   Истекает через: {expires_in}")

        _save_token_to_user_env(token.access_token)
        return token.access_token

    except Exception as e:
        raise AuthenticationError(f"Не удалось получить токен через Device Flow: {e}") from e


def create_client_from_config(config: AppConfig) -> Client:
    """
    Создает клиент из конфигурации AppConfig.

    Args:
        config: конфигурация приложения

    Returns:
        Инициализированный Client
    """
    return init_client(
        token=config.token,
        timeout=config.timeout,
        proxy_url=config.proxy_url,
        tries=config.tries,
        retry_delay=config.retry_delay,
        no_check_certificate=config.no_check_certificate,
    )
