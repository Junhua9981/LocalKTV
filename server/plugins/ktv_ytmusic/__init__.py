"""YouTube Music 外掛：曲庫搜尋（只列「歌曲」）＋取檔解析器。

- 曲庫：ytmusicapi 搜尋 songs，結果多半是唱片公司上傳的錄音室版（Topic 頻道），
  時長和平台版本一致。只有在沒有別的外掛先註冊曲庫時才會用到。
- 解析器：
    * YouTube Music 曲目（meta.platform == "ytm"）→ 直接用 videoId 下載；
    * 其他曲目（例如別的曲庫搜到、但取檔失敗的歌）→ 用歌名、歌手、長度在
      YouTube Music 找同一首，比對夠像才下載（KTV_YTM_FALLBACK=0 關掉）。
  下載用 yt-dlp（跟內建 YouTube 一樣在低優先權子程序跑、會帶 KTV_YT_COOKIES）。

需要：pip install ytmusicapi（MIT）
設定（環境變數，全部可省略）：
    KTV_YTM_LANGUAGE   搜尋結果語言（ytmusicapi 的 language），預設不設
    KTV_YTM_LOCATION   地區（ytmusicapi 的 location），預設不設
                       注意：language=zh_TW 時 ytmusicapi 的「歌曲」搜尋會回空的（2026-11 實測）
    KTV_YTM_FALLBACK   1 = 也幫別的來源的曲目找音訊（預設），0 = 只處理自己的曲目
    KTV_YTM_CATALOG    1 = 註冊曲庫（預設），0 = 只當解析器
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from ktv import textnorm
from ktv.models import Track
from ktv.providers import lyrics_net
from ktv.providers.registry import AudioRef
from ktv.providers.youtube import _download

log = logging.getLogger(__name__)

PLATFORM = "ytm"
SOURCE = "ytmusic"
MIN_INTERVAL_S = 1.0  # between two searches
COOLDOWN_S = 120  # after 3 failures in a row
# a fallback match must agree on title AND artist (lyrics_net.score_candidate: 2 + 2)
MIN_FALLBACK_SCORE = 3.5


def _flag(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default) not in ("0", "false", "no")


class _Client:
    """One lazily created YTMusic session, paced and rested after failures."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._api = None
        self._plain = None
        self._custom = False
        self._last = 0.0
        self._fails = 0
        self._rest_until = 0.0

    def _get(self, plain: bool = False):
        from ytmusicapi import YTMusic

        if plain:
            if self._plain is None:
                self._plain = YTMusic()
            return self._plain
        if self._api is None:
            kwargs = {k: v for k, v in (("language", os.environ.get("KTV_YTM_LANGUAGE", "")),
                                         ("location", os.environ.get("KTV_YTM_LOCATION", ""))) if v}
            try:
                self._api = YTMusic(**kwargs)
            except Exception:
                log.warning("ytmusic: %s rejected, using defaults", kwargs)
                self._api = YTMusic()
            self._custom = bool(kwargs)
        return self._api

    def resting(self) -> bool:
        return time.monotonic() < self._rest_until

    def search_songs(self, query: str, limit: int) -> list[dict[str, Any]]:
        if self.resting():
            raise RuntimeError("music.youtube.com resting after repeated failures")
        with self._lock:
            wait = self._last + MIN_INTERVAL_S - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                rows = self._get().search(query, filter="songs", limit=limit)
                if not rows and self._custom:
                    # some language settings break ytmusicapi's song parsing: ask plainly
                    rows = self._get(plain=True).search(query, filter="songs", limit=limit)
            except Exception as exc:
                self._fails += 1
                if self._fails >= 3:
                    self._rest_until = time.monotonic() + COOLDOWN_S
                    self._fails = 0
                raise RuntimeError(f"music.youtube.com search failed: {exc}") from exc
            self._fails = 0
        return [r for r in rows or [] if r.get("videoId") and r.get("isAvailable", True)]


CLIENT = _Client()


def _artists(row: dict[str, Any]) -> list[str]:
    return [a.get("name", "") for a in row.get("artists") or [] if a.get("name")]


def _cover(row: dict[str, Any]) -> str:
    thumbs = row.get("thumbnails") or []
    if not thumbs:
        return ""
    best = max(thumbs, key=lambda t: int(t.get("width") or 0))
    return best.get("url", "")


def _track(row: dict[str, Any]) -> Track:
    video_id = row["videoId"]
    album = row.get("album") or {}
    return Track.from_source(
        SOURCE,
        video_id,
        title=textnorm.to_traditional(row.get("title") or video_id),
        artist=textnorm.to_traditional("、".join(_artists(row))),
        duration_ms=int(row.get("duration_seconds") or 0) * 1000,
        cover=_cover(row),
        meta={
            "platform": PLATFORM,
            "song_id": video_id,
            "album": textnorm.to_traditional(album.get("name") or ""),
            "album_id": album.get("id") or "",
        },
    )


class YTMusicCatalog:
    def sources(self) -> list[tuple[str, str]]:
        return []

    def search(self, query: str, limit: int = 10, client: str = "", page: int = 1) -> list[Track]:
        # ytmusicapi has no paging: ask for more and slice
        want = limit * max(page, 1)
        rows = CLIENT.search_songs(query, want)
        return [_track(r) for r in rows[want - limit: want]]

    def set_active_source(self, value: str) -> None:
        if value != "auto":
            raise ValueError(f"unknown audio source: {value}")

    def active_source(self) -> str:
        return "auto"

    def backing_off(self, host: str) -> bool:
        return host.endswith("youtube.com") and CLIENT.resting()


class YTMusicResolver:
    def __init__(self, fallback: bool) -> None:
        self.fallback = fallback

    def supports(self, track: Track) -> bool:
        if track.meta.get("platform") == PLATFORM or track.source == SOURCE:
            return True
        return self.fallback and bool(track.title) and not CLIENT.resting()

    def _match(self, track: Track) -> str | None:
        """videoId of the same song on YouTube Music, or None."""
        best, best_score = None, MIN_FALLBACK_SCORE if track.artist else 2.0
        for query in dict.fromkeys(q for q in (f"{track.title} {track.artist}".strip(), track.title) if q):
            for row in CLIENT.search_songs(query, 10):
                cand_ms = int(row.get("duration_seconds") or 0) * 1000
                if track.duration_ms and cand_ms and abs(track.duration_ms - cand_ms) > lyrics_net.MAX_LENGTH_DELTA_MS:
                    continue
                score = lyrics_net.score_candidate(
                    track.title, track.artist, track.duration_ms, row.get("title") or "", _artists(row), cand_ms
                )
                if score >= best_score and (best is None or score > best_score):
                    best, best_score = row, score
            if best is not None:
                break
        if best is None:
            return None
        log.info("ytmusic: %s - %s → %s - %s (%s)", track.title, track.artist, best.get("title"),
                 "、".join(_artists(best)), best["videoId"])
        return best["videoId"]

    def resolve(self, track: Track, directory: Path, quality: str) -> AudioRef | None:
        own = track.meta.get("platform") == PLATFORM or track.source == SOURCE
        video_id = str(track.meta.get("song_id") or track.source_id) if own else self._match(track)
        if not video_id:
            return None
        directory.mkdir(parents=True, exist_ok=True)
        for stale in directory.glob("ytm.*"):
            stale.unlink(missing_ok=True)
        opts = {
            # m4a (AAC) first: plays everywhere, ffmpeg turns it into source.wav anyway
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "outtmpl": str(directory / "ytm.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 30,
            "retries": 3,
            "overwrites": True,
        }
        _download(opts, f"https://music.youtube.com/watch?v={video_id}")
        files = sorted((p for p in directory.glob("ytm.*") if p.is_file() and not p.name.endswith(".part")),
                       key=lambda p: p.stat().st_size, reverse=True)
        if not files:
            raise RuntimeError(f"yt-dlp produced no audio for {video_id}")
        return AudioRef(path=files[0], label=f"ytmusic:{video_id}")


def register(registry) -> None:
    try:
        import ytmusicapi  # noqa: F401
    except ImportError:
        log.warning("ktv_ytmusic: ytmusicapi not installed (pip install ytmusicapi) — skipped")
        return
    if _flag("KTV_YTM_CATALOG"):
        registry.register_catalog(YTMusicCatalog())
    registry.register_resolver("ytmusic", YTMusicResolver(fallback=_flag("KTV_YTM_FALLBACK")))
    registry.register_image_hosts(".googleusercontent.com", ".ggpht.com", "i.ytimg.com")
