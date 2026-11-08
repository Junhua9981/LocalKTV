"""Audio router: plug-ins (catalogue, then resolvers) <-> YouTube (mutual fallback).

Plug-in side, in order: the catalogue's own `acquire` (if it has one), then
every registered audio resolver (`registry.register_resolver`) that says it
`supports` the track; the first audio that passes the checks in
fetch_audio.save wins.  Each attempt is logged, so a plug-in author can see
which step failed and why.

Aggregation plan (Phase D):

* track queued from the aggregate search -> try the aggregate resolve chain
  first; when it fails entirely, look the song up on YouTube and download
  that video into the *same* track cache directory (so lyrics/MV/AI paths
  stay untouched);
* track queued from YouTube (i.e. aggregate search was down at queue time)
  -> yt-dlp first — it has a real video id already — then the aggregate
  chain as a fallback when YouTube is unreachable.

YouTube's own retry/timeout policy is preserved; the aggregate side is
bounded by the plug-in's own call budget and per-host pacing.
Cancellation propagates untouched (`except Exception` never sees
CancelledError).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .. import config
from ..models import Track
from ..store import TrackCache
from . import fetch_audio, registry
from .youtube import (
    ProviderError,
    YouTubeAudioProvider,
    YouTubeSearchProvider,
    yt_search_queries,
)

log = logging.getLogger(__name__)


def has_plugin_audio(explicit: bool = False) -> bool:
    """A plug-in can fetch audio: a catalogue with `acquire`, or a resolver.
    `explicit` = the admin picked the entry, which KTV_AGG=0 does not stop."""
    if not config.AGG_AUDIO and not explicit:
        return False
    catalog = registry.catalog()
    return (catalog is not None and callable(getattr(catalog, "acquire", None))) or bool(
        registry.resolvers()
    )


async def acquire_own(cache: TrackCache, track: Track) -> Path:
    """Plug-ins only, this exact entry (曲庫管理「只用這個平台」)."""
    return await AudioRouter(cache).acquire_own(track)


class AudioRouter:
    """`AudioProvider`-compatible front door for both sources."""

    def __init__(self, cache: TrackCache | None = None) -> None:
        self.cache = cache or TrackCache()
        self.youtube = YouTubeAudioProvider(self.cache)

    async def acquire(self, track: Track) -> Path:
        if track.source == "youtube":
            try:
                return self._noted(await self.youtube.acquire(track), track)
            except Exception as yt_error:
                if not self.has_plugin_audio():
                    raise
                return await self._aggregate(track, cause=yt_error)
        try:
            return await self._aggregate(track)
        except Exception as agg_error:
            return await self._youtube(track, cause=agg_error)

    @staticmethod
    def has_plugin_audio() -> bool:
        return has_plugin_audio()

    async def acquire_own(self, track: Track) -> Path:
        """曲庫管理指定版本重抓：只用這個曲目本身（外掛），不退回 YouTube。"""
        return await self._plugins(track, only_own=True)

    async def _aggregate(self, track: Track, cause: Exception | None = None) -> Path:
        try:
            return await self._plugins(track)
        except Exception as exc:
            if cause is None:
                raise
            raise ProviderError(
                f"aggregate failed ({exc}); youtube failed ({cause})"
            ) from exc

    async def _plugins(self, track: Track, only_own: bool = False) -> Path:
        """Catalogue acquire, then the resolver chain; the first audio wins."""
        if not config.AGG_AUDIO and not only_own:
            raise ProviderError("plug-in audio is off (KTV_AGG=0)")
        errors: list[str] = []
        directory = self.cache.dir_for(track.id)
        catalog = registry.catalog()
        acquire = getattr(catalog, "acquire", None) if catalog is not None else None
        if callable(acquire):
            try:
                if only_own:
                    return await asyncio.to_thread(acquire, track, directory, only_own=True)
                return await asyncio.to_thread(acquire, track, directory)
            except Exception as exc:
                log.info("audio %s: catalogue failed: %s", track.id, exc)
                errors.append(f"catalogue: {exc}")
        for name, resolver in registry.resolvers():
            try:
                if not resolver.supports(track):
                    continue
                ref = await asyncio.wait_for(
                    asyncio.to_thread(resolver.resolve, track, directory, config.AUDIO_QUALITY),
                    timeout=config.ACQUIRE_TIMEOUT_S,
                )
                if ref is None:
                    log.info("audio %s: %s found nothing", track.id, name)
                    registry.record(name, "none")
                    errors.append(f"{name}: not found")
                    continue
                path = await asyncio.to_thread(fetch_audio.save, ref, track, self.cache, name)
                log.info("audio %s: via %s (%s)", track.id, name, ref.label or ref.platform or "-")
                registry.record(name, "ok")
                return path
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                message = str(exc) or type(exc).__name__
                log.info("audio %s: %s failed: %s", track.id, name, message)
                registry.record(name, "fail", message)
                errors.append(f"{name}: {message}")
        if not errors:
            raise ProviderError("no plug-in can fetch this song")
        raise ProviderError("; ".join(errors))

    def _noted(self, path: Path, track: Track) -> Path:
        """YouTube audio: no catalogue entry — the lyrics chain must search
        (catalogue wins record themselves in the plug-in's acquire)."""
        self.cache.update_manifest(
            track.id,
            audio_via="youtube",
            audio_source="youtube",
            audio_step="youtube",
            audio_platform="",
            audio_song_id="",
        )
        return path

    async def _youtube(self, track: Track, cause: Exception) -> Path:
        shim = track
        if track.source != "youtube":
            # No video id on this track — look one up (query ladder: an
            # over-specific "title+artist" often returns zero results),
            # keep the original cache directory.
            hit = None
            for query in yt_search_queries(track.title, track.artist):
                try:
                    results = await YouTubeSearchProvider().search(query, 1)
                except Exception as exc:
                    log.warning("YouTube fallback search %r failed: %s", query, exc)
                    continue
                if results:
                    hit = results[0]
                    break
            if hit is None:
                raise ProviderError(f"aggregate failed ({cause}); no youtube match")
            shim = Track(
                id=track.id,
                title=track.title,
                artist=track.artist,
                duration_ms=track.duration_ms or hit.duration_ms,
                source="youtube",
                source_id=hit.source_id,
                lyrics_offset_ms=track.lyrics_offset_ms,
            )
        try:
            return self._noted(await self.youtube.acquire(shim), track)
        except Exception as yt_error:
            raise ProviderError(
                f"aggregate failed ({cause}); youtube failed ({yt_error})"
            ) from yt_error

    def download_mv(self, track: Track) -> Path | None:
        """MV works for both sources (ytsearch for aggregate tracks)."""
        return self.youtube.download_mv(track)
