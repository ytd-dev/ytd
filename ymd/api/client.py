"""
Инициализация клиента Яндекс.Музыки: таймауты, повторы запросов,
отключение проверки сертификатов и Device Flow для получения токена.
"""

import logging
import os
import time
import warnings
from pathlib import Path
from typing import Any

import yandex_music.exceptions
from yandex_music import Client
from yandex_music.utils.request import Request

from ymd.config import AppConfig
from ymd.exceptions import AuthenticationError

logger = logging.getLogger(__name__)

_INSECURE_WARNING_SHOWN = False


class ConfiguredRequest(Request):
    """
    Request с таймаутом, прокси, отключением проверки SSL и повторами запросов.

    Заменяет прежнюю связку «InsecureRequest + подмена request._request_wrapper»:
    объект создаётся один раз и передаётся в `Client(request=...)`, поэтому
    Device Flow, API, обложки и прямые ссылки на файлы идут через одни и те же
    настройки (--proxy, --timeout, --no-check-certificate, --tries).

    Args:
        timeout: таймаут запросов, секунд
        proxy_url: URL прокси
        tries: число попыток при сетевых ошибках (0 = бесконечно)
        retry_delay: пауза между попытками, секунд
        verify: проверять SSL-сертификаты (--no-check-certificate → False)
    """

    def __init__(
        self,
        timeout: int = 20,
        proxy_url: str | None = None,
        tries: int = 20,
        retry_delay: float = 5,
        verify: bool = True,
    ) -> None:
        super().__init__(timeout=timeout, proxy_url=proxy_url)
        self.tries = tries
        self.retry_delay = retry_delay
        self.verify = verify

    def _request_wrapper(self, *args: Any, **kwargs: Any) -> bytes:
        if not self.verify:
            kwargs["verify"] = False

        attempt = 0
        while True:
            attempt += 1
            try:
                return super()._request_wrapper(*args, **kwargs)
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
                if self.tries and attempt >= self.tries:
                    logger.error(f"Запрос не удался после {attempt} попыток: {e}")
                    raise
                logger.warning(
                    f"Сетевая ошибка (попытка {attempt}): {e}. Повтор через {self.retry_delay} с..."
                )
                time.sleep(self.retry_delay)


def _suppress_insecure_warnings() -> None:
    """Отключает предупреждения urllib3 о непроверяемых сертификатах (один печатный вывод)."""
    global _INSECURE_WARNING_SHOWN
    try:
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:  # pragma: no cover - urllib3 всегда есть у requests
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
    0600 (os.open), а не «write_text + chmod» — иначе между записью и chmod он
    доступен на чтение всем в системе. Ошибка записи не прерывает работу: токен всё
    равно будет возвращён.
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
            os.write(fd, data)
        finally:
            os.close(fd)

        # На POSIX-системах выставляем права rw------- (0600)
        try:
            os.chmod(env_file, 0o600)
        except (AttributeError, OSError):
            pass

        print(f"🔒 Токен сохранён в {env_file} (последующие запуски не потребуют авторизации)")
    except OSError as e:
        logger.warning(f"Не удалось сохранить токен в ~/.ymd/.env: {e}")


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

        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        client = _Client(request=request) if request is not None else _Client()
        token = client.device_auth(on_code=on_code)

        # Сам токен (даже префикс) в stdout не печатается: лог терминала и
        # артефакты CI не должны содержать материал для компрометации.
        print("\n✅ Токен получен")
        print(f"   Истекает через: {token.expires_in} секунд")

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
