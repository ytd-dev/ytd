"""
Тонкий слой над yandex-music-api.
"""

from ymd.api.client import (
    RateLimitError,
    create_client_from_config,
    get_token_via_device_flow,
    init_client,
)
from ymd.api.resolver import LinkResolver

__all__ = [
    "init_client",
    "get_token_via_device_flow",
    "create_client_from_config",
    "RateLimitError",
    "LinkResolver",
]
