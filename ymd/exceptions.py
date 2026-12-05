"""
Иерархия исключений для приложения.
"""


class YandexMusicError(Exception):
    """Базовое исключение для всех ошибок приложения."""


# Ошибки API
class APIError(YandexMusicError):
    """Ошибка при работе с API Яндекс.Музыки."""


class AuthenticationError(APIError):
    """Ошибка авторизации."""


class RateLimitError(APIError):
    """Превышение лимита запросов."""


# Ошибки разрешения
class ResolveError(YandexMusicError):
    """Ошибка при разрешении ссылки или ID."""


class TrackNotFoundError(ResolveError):
    """Трек не найден."""


class AlbumNotFoundError(ResolveError):
    """Альбом не найден."""


class PlaylistNotFoundError(ResolveError):
    """Плейлист не найден."""


class ArtistNotFoundError(ResolveError):
    """Исполнитель не найден."""


# Ошибки загрузки
class DownloadError(YandexMusicError):
    """Ошибка при загрузке трека."""


class QualityError(DownloadError):
    """Ошибка при выборе качества."""


class ConversionError(DownloadError):
    """Ошибка при конвертации аудио."""


# Ошибки метаданных
class MetadataError(YandexMusicError):
    """Ошибка при работе с метаданными."""


class CoverError(MetadataError):
    """Ошибка при загрузке обложки."""


class LyricsError(MetadataError):
    """Ошибка при загрузке текста."""


class TagError(MetadataError):
    """Ошибка при записи тегов."""


# Ошибки файловой системы
class FileSystemError(YandexMusicError):
    """Ошибка при работе с файловой системой."""


class PathError(FileSystemError):
    """Ошибка при формировании пути."""
