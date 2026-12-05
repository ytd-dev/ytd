"""
Yandex Music Downloader — загрузчик музыки с Яндекс.Музыки.
"""

from ymd.api import (
    LinkResolver,
    create_client_from_config,
    get_token_via_device_flow,
    init_client,
)
from ymd.config import AppConfig

# Основные компоненты для удобного импорта
from ymd.core import (
    AudioConverter,
    ConversionPlan,
    DownloadQuality,
    TrackDownloader,
)
from ymd.exceptions import (
    AlbumNotFoundError,
    APIError,
    ArtistNotFoundError,
    AuthenticationError,
    ConversionError,
    CoverError,
    DownloadError,
    FileSystemError,
    LyricsError,
    MetadataError,
    PathError,
    PlaylistNotFoundError,
    QualityError,
    RateLimitError,
    ResolveError,
    TagError,
    TrackNotFoundError,
    YandexMusicError,
)
from ymd.filesystem import (
    PLACEHOLDERS,
    FileNamer,
    ensure_directory,
    get_unique_filename,
    sanitize_filename,
    sanitize_path,
)
from ymd.metadata import (
    CoverData,
    CoverDownloader,
    LyricsDownloader,
    TagWriter,
)

__version__ = "0.0.2"
__author__ = "Yandex Music Downloader Team"

__all__ = [
    # Config
    "AppConfig",
    # Core
    "TrackDownloader",
    "AudioConverter",
    "DownloadQuality",
    "ConversionPlan",
    # Metadata
    "TagWriter",
    "CoverDownloader",
    "CoverData",
    "LyricsDownloader",
    # Filesystem
    "FileNamer",
    "PLACEHOLDERS",
    "sanitize_filename",
    "sanitize_path",
    "ensure_directory",
    "get_unique_filename",
    # API
    "init_client",
    "get_token_via_device_flow",
    "create_client_from_config",
    "LinkResolver",
    # Exceptions
    "YandexMusicError",
    "APIError",
    "AuthenticationError",
    "RateLimitError",
    "ResolveError",
    "TrackNotFoundError",
    "AlbumNotFoundError",
    "PlaylistNotFoundError",
    "ArtistNotFoundError",
    "DownloadError",
    "QualityError",
    "ConversionError",
    "MetadataError",
    "CoverError",
    "LyricsError",
    "TagError",
    "FileSystemError",
    "PathError",
]
