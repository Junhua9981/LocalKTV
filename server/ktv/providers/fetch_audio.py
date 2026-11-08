"""Turn a resolver's `AudioRef` into the track's `source.wav`.

Plug-in resolvers only have to *find* the audio (a URL, or a file they
downloaded themselves); fetching, converting, checking that it is audio of
the right length and recording where it came from (the lyrics chain reads
`audio_platform` / `audio_song_id` from the manifest) happen here, the same
way for every resolver.  Runs in a worker thread.
"""

from __future__ import annotations

import logging
import shutil
import urllib.request
from pathlib import Path

from .. import config
from ..media import probe_duration
from ..models import Track
from ..store import TrackCache
from .registry import AudioRef
from .youtube import ProviderError, YouTubeAudioProvider

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
MAX_BYTES = 400 * 1024 * 1024  # a 10-minute FLAC is ~100 MB
CHUNK = 256 * 1024


def download(url: str, target: Path, headers: dict[str, str] | None = None, timeout: float = 30) -> Path:
    """GET `url` into `target` (streamed, size-capped)."""
    if not url.startswith(("http://", "https://")):
        raise ProviderError(f"not an http(s) url: {url[:80]}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    part = target.with_name(target.name + ".part")
    size = 0
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp, part.open("wb") as out:
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ProviderError(f"audio larger than {MAX_BYTES // 2**20} MB")
                out.write(chunk)
    except ProviderError:
        part.unlink(missing_ok=True)
        raise
    except Exception as exc:
        part.unlink(missing_ok=True)
        raise ProviderError(f"download failed: {exc}") from exc
    if size == 0:
        part.unlink(missing_ok=True)
        raise ProviderError("download was empty")
    part.replace(target)
    return target


def save(ref: AudioRef, track: Track, cache: TrackCache, resolver: str) -> Path:
    """Fetch/convert `ref` to `<track dir>/source.wav`, check it, note it in the manifest."""
    if shutil.which(config.FFMPEG_BIN) is None:
        raise ProviderError("ffmpeg not found on PATH")
    directory = cache.dir_for(track.id)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{config.SOURCE_STEM}.{config.SOURCE_EXT}"
    temp: Path | None = None
    if ref.path is not None:
        src = Path(ref.path)
        if not src.is_file():
            raise ProviderError(f"resolver returned a missing file: {src}")
        if src.resolve().parent == directory.resolve() and src.name != target.name:
            temp = src  # the resolver's own download: tidy it up afterwards
    elif ref.url:
        temp = src = download(ref.url, directory / "download.tmp", ref.headers)
    else:
        raise ProviderError("resolver returned neither url nor path")
    try:
        if src.resolve() != target.resolve():
            YouTubeAudioProvider._transcode(src, target)
    finally:
        if temp is not None and temp.resolve() != target.resolve():
            temp.unlink(missing_ok=True)

    seconds = probe_duration(target)
    if not seconds:
        target.unlink(missing_ok=True)
        raise ProviderError("downloaded file is not audio")
    measured = int(seconds * 1000)
    if track.duration_ms > 0 and abs(measured - track.duration_ms) > config.AUDIO_DURATION_TOLERANCE_MS:
        target.unlink(missing_ok=True)
        raise ProviderError(
            f"length {measured // 1000}s, expected {track.duration_ms // 1000}s — another version?"
        )
    cache.update_manifest(
        track.id,
        audio_via="resolver",
        audio_source=resolver,
        audio_step=ref.label or resolver,
        audio_platform=ref.platform,
        audio_song_id=str(ref.song_id or ""),
        audio_duration_ms=measured,
    )
    return target
