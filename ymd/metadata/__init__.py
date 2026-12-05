"""
Метаданные — теги, обложки и тексты песен.
"""

from ymd.metadata.covers import CoverData, CoverDownloader
from ymd.metadata.lyrics import LyricsDownloader
from ymd.metadata.tags import TagWriter

__all__ = [
    "TagWriter",
    "CoverDownloader",
    "CoverData",
    "LyricsDownloader",
]
