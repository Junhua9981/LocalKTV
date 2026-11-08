"""ktv_ytmusic 離線測試：假的 YouTube Music 搜尋結果與假的 yt-dlp 下載。

Run (from the LocalKTV repo):  python server/plugins/ktv_ytmusic/tests/ytm_test.py
Needs ffmpeg and `pip install ytmusicapi` (only imported, never called).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="ktv-ytm-test-"))
os.environ["KTV_DATA_DIR"] = str(TMP / "data")
sys.path.insert(0, str(HERE.parents[2]))  # server/
sys.path.insert(0, str(HERE.parents[1]))  # server/plugins

from ktv import config  # noqa: E402
from ktv.models import Track  # noqa: E402
from ktv.providers import registry  # noqa: E402
from ktv.providers import router as rt  # noqa: E402
from ktv.store import TrackCache  # noqa: E402

import ktv_ytmusic  # noqa: E402

FAILED: list[str] = []
SEARCHES: list[str] = []
DOWNLOADS: list[str] = []


def ok(cond: bool, label: str) -> None:
    print(f"  [{'OK ' if cond else 'FAIL'}] {label}")
    if not cond:
        FAILED.append(label)


def row(vid: str, title: str, artists: list[str], seconds: int, album: str = "") -> dict:
    return {"videoId": vid, "title": title, "artists": [{"name": a} for a in artists],
            "duration_seconds": seconds, "album": {"name": album, "id": "MPRE1"} if album else None,
            "thumbnails": [{"url": f"https://lh3.googleusercontent.com/{vid}=w60", "width": 60},
                           {"url": f"https://lh3.googleusercontent.com/{vid}=w544", "width": 544}]}


ROWS = [
    row("cover1", "晴天 (Cover)", ["某翻唱者"], 270),
    row("jay1", "晴天", ["周杰倫"], 269, "葉惠美"),
    row("live1", "晴天 (Live)", ["周杰倫"], 330),
]


def fake_search(query: str, limit: int) -> list[dict]:
    SEARCHES.append(query)
    if "沒有這首" in query:
        return []
    return ROWS[:limit]


def fake_download(opts: dict, url: str) -> None:
    DOWNLOADS.append(url)
    target = Path(opts["outtmpl"].replace("%(ext)s", "m4a"))
    shutil.copy(TMP / "song.m4a", target)


async def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    subprocess.run([config.FFMPEG_BIN, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=269",
                    "-ac", "2", "-c:a", "aac", str(TMP / "song.m4a")], check=True)
    ktv_ytmusic.CLIENT.search_songs = fake_search
    ktv_ytmusic._download = fake_download

    registry._loaded = True
    ktv_ytmusic.register(registry)
    resolver = dict(registry.resolvers()).get("ytmusic")
    ok(registry.catalog() is not None and resolver is not None, "catalogue + resolver registered")

    print("1. search")
    hits = registry.catalog().search("晴天", 2)
    ok([t.id for t in hits] == ["ytmusic_cover1", "ytmusic_jay1"], "songs → tracks, stable ids")
    jay = hits[1]
    ok(jay.artist == "周杰倫" and jay.duration_ms == 269_000 and jay.meta["platform"] == "ytm"
       and jay.meta["album"] == "葉惠美" and jay.cover.endswith("=w544"), "fields, meta, biggest cover")
    page2 = registry.catalog().search("晴天", 2, page=2)
    ok([t.id for t in page2] == ["ytmusic_live1"], "page 2 = the next slice")

    print("2. own track: download by videoId")
    cache = TrackCache(TMP / "tracks")
    path = await rt.AudioRouter(cache).acquire(jay)
    manifest = cache.read_manifest(jay.id)
    ok(path.exists() and DOWNLOADS[-1] == "https://music.youtube.com/watch?v=jay1", "downloaded the picked song")
    ok(manifest.get("audio_step") == "ytmusic:jay1" and not list(cache.dir_for(jay.id).glob("ytm.*")),
       "manifest label, raw file tidied")

    print("3. another source's track: match by title / artist / length")
    other = Track.from_source("cat", "x1", title="晴天", artist="周杰倫", duration_ms=268_000)
    ok(resolver.supports(other), "supports a track from elsewhere")
    ref = resolver.resolve(other, TMP / "o1", "high")
    ok(ref is not None and DOWNLOADS[-1].endswith("v=jay1"), "picks the original, not the cover or live")
    stranger = Track.from_source("cat", "x2", title="晴天", artist="別人", duration_ms=0)
    ok(resolver.resolve(stranger, TMP / "o2", "high") is None, "artist does not match → None")
    ok(resolver.resolve(Track.from_source("cat", "x3", title="沒有這首"), TMP / "o3", "high") is None,
       "nothing found → None")
    off = ktv_ytmusic.YTMusicResolver(fallback=False)
    ok(not off.supports(other) and off.supports(jay), "KTV_YTM_FALLBACK=0: own tracks only")

    if FAILED:
        print(f"FAILED: {len(FAILED)}")
        raise SystemExit(1)
    print("PASS")


if __name__ == "__main__":
    asyncio.run(main())
