"""檢查音源外掛：載入 → 搜尋 → 每個解析器實際取檔 → （可選）歌詞與熱門榜。

給寫外掛的人（和他的 AI 工具）用：每一步印 PASS / FAIL / SKIP 和原因，
全部在暫存資料夾進行，不碰 data/。結束碼 0 = 通過。

    python server/plugin_check.py "晴天 周杰倫"
    python server/plugin_check.py "晴天 周杰倫" --pick 2          # 用第 2 筆搜尋結果
    python server/plugin_check.py --title 晴天 --artist 周杰倫 --duration 269
    python server/plugin_check.py "晴天 周杰倫" --only lx --lyrics --charts
    python server/plugin_check.py "晴天 周杰倫" --keep out/      # 留下下載的 source.wav

通過的條件：外掛載得進來；有曲庫就要搜得到、兩次搜尋的 id 一樣；至少一個
取檔方式（曲庫的 acquire 或某個解析器）拿到長度對的音訊。加 --strict 則
每個表示支援這首歌的解析器都要成功。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="ktv-plugin-check-"))
os.environ.setdefault("KTV_DATA_DIR", str(TMP / "data"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ktv import config  # noqa: E402
from ktv.media import probe_duration  # noqa: E402
from ktv.models import Track  # noqa: E402
from ktv.providers import fetch_audio, registry  # noqa: E402
from ktv.store import TrackCache  # noqa: E402

RESULTS: list[tuple[str, str]] = []


def report(status: str, label: str, detail: str = "") -> None:
    RESULTS.append((status, label))
    print(f"  [{status:4}] {label}" + (f" — {detail}" if detail else ""))


def short(value: object, limit: int = 160) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def check_load() -> bool:
    print(f"1. 載入外掛（{registry.PLUGINS_DIR}）")
    names = registry.plugin_names()
    try:
        registry.load()
    except Exception as exc:
        report("FAIL", "外掛 register() 出錯", f"{type(exc).__name__}: {exc}")
        return False
    if not names:
        report("FAIL", "找不到外掛", "server/plugins/<名稱>/__init__.py 要有 register(registry)")
        return False
    catalog, charts, resolvers = registry.catalog(), registry.charts(), registry.resolvers()
    report("PASS", "載入 " + ", ".join(names),
           f"曲庫={'有' if catalog else '無'} 熱門榜={'有' if charts else '無'} "
           f"解析器={','.join(n for n, _ in resolvers) or '無'}")
    if catalog is None and not resolvers:
        report("FAIL", "外掛沒有註冊曲庫或解析器", "register_catalog(...) 或 register_resolver(...)")
        return False
    if catalog is not None:
        for method in ("sources", "search", "set_active_source", "active_source", "backing_off"):
            if not callable(getattr(catalog, method, None)):
                report("FAIL", f"曲庫缺少 {method}()", "介面見 server/ktv/providers/registry.py 的 Catalog")
                return False
    for name, resolver in resolvers:
        for method in ("supports", "resolve"):
            if not callable(getattr(resolver, method, None)):
                report("FAIL", f"解析器 {name} 缺少 {method}()")
                return False
    return True


def check_search(query: str) -> list[Track]:
    print(f"2. 搜尋「{query}」")
    catalog = registry.catalog()
    if catalog is None:
        report("SKIP", "沒有曲庫，主搜尋會用 YouTube")
        return []
    try:
        started = time.monotonic()
        first = catalog.search(query, 10, "plugin-check", 1)
        took = time.monotonic() - started
        second = catalog.search(query, 10, "plugin-check", 1)
    except Exception as exc:
        report("FAIL", "search() 出錯", f"{type(exc).__name__}: {exc}")
        return []
    if not first:
        report("FAIL", "search() 沒有結果")
        return []
    bad = [t for t in first if not isinstance(t, Track)]
    if bad:
        report("FAIL", "search() 要回傳 Track", f"拿到 {type(bad[0]).__name__}，用 Track.from_source(...)")
        return []
    report("PASS", f"{len(first)} 筆，{took:.1f} 秒")
    problems = []
    for t in first:
        if t.id != f"{t.source}_{t.source_id}":
            problems.append(f"{t.id}: id 要是 source_source_id，請用 Track.from_source")
        if not t.title.strip():
            problems.append(f"{t.id}: 沒有歌名")
        try:
            json.dumps(t.meta)
        except TypeError:
            problems.append(f"{t.id}: meta 只能放 JSON 值（字串、數字）")
    report("FAIL" if problems else "PASS", "曲目欄位", "; ".join(problems[:3]))
    # the service may reorder or swap a few results between two searches;
    # what must not happen is the same songs coming back under new ids
    ids_1, ids_2 = {t.id for t in first}, {t.id for t in second}
    shared = len(ids_1 & ids_2)
    stable = shared * 2 >= min(len(ids_1), len(ids_2))
    report("PASS" if stable else "FAIL", "同一首歌兩次搜尋 id 一樣（快取靠它）",
           f"兩次結果有 {shared}/{len(ids_1)} 個相同 id" if stable and shared < len(ids_1)
           else "" if stable else f"兩次結果只有 {shared}/{len(ids_1)} 個相同 id：id 不能含時間、亂數或排名")
    for i, t in enumerate(first[:8], 1):
        print(f"      {i}. {t.title} - {t.artist}  {t.duration_ms // 1000}s  id={t.id}  meta={short(t.meta, 120)}")
    return first


def check_one(label: str, run, track: Track, keep: Path | None) -> dict | None:
    """Run one acquire path into its own temp cache; PASS needs a real audio file."""
    cache = TrackCache(TMP / "tracks" / label.replace(":", "_"))
    started = time.monotonic()
    try:
        path = run(cache)
    except Exception as exc:
        report("FAIL", label, short(f"{type(exc).__name__}: {exc}", 300))
        return None
    if path is None:
        report("FAIL", label, "找不到這首歌（回傳 None）")
        return None
    path = Path(path)
    seconds = probe_duration(path) if path.is_file() else None
    if not seconds:
        report("FAIL", label, f"{path} 不是可讀的音訊")
        return None
    manifest = cache.read_manifest(track.id)
    detail = (f"{seconds:.0f}s，{time.monotonic() - started:.1f} 秒；"
              f"platform={manifest.get('audio_platform', '?')!r} song_id={manifest.get('audio_song_id', '?')!r}")
    if track.duration_ms and abs(seconds * 1000 - track.duration_ms) > config.AUDIO_DURATION_TOLERANCE_MS:
        report("FAIL", label, f"長度 {seconds:.0f}s 跟搜尋結果 {track.duration_ms // 1000}s 差太多")
        return None
    report("PASS", label, detail)
    if keep is not None:
        keep.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, keep / f"{label.replace(':', '_')}.wav")
    return manifest


def check_audio(track: Track, only: str, keep: Path | None, strict: bool) -> dict | None:
    print(f"3. 取檔：{track.title} - {track.artist}（{track.duration_ms // 1000}s，id={track.id}）")
    winner: dict | None = None
    tried = 0
    catalog = registry.catalog()
    acquire = getattr(catalog, "acquire", None) if catalog is not None else None
    if callable(acquire) and (not only or only == "catalog"):
        tried += 1
        manifest = check_one("catalog", lambda c: acquire(track, c.dir_for(track.id)), track, keep)
        winner = winner or manifest
    for name, resolver in registry.resolvers():
        if only and name != only:
            continue
        try:
            supported = resolver.supports(track)
        except Exception as exc:
            report("FAIL", f"{name}.supports()", f"{type(exc).__name__}: {exc}")
            continue
        if not supported:
            report("SKIP", name, "supports() 說這首不行")
            continue
        tried += 1

        def run(cache: TrackCache, name=name, resolver=resolver):
            directory = cache.dir_for(track.id)
            ref = resolver.resolve(track, directory, config.AUDIO_QUALITY)
            if ref is None:
                return None
            if not isinstance(ref, registry.AudioRef):
                raise TypeError(f"resolve() 要回傳 registry.AudioRef 或 None，拿到 {type(ref).__name__}")
            print(f"      {name} → {short(ref.url or ref.path, 120)} label={ref.label!r}")
            return fetch_audio.save(ref, track, cache, name)

        manifest = check_one(f"resolver:{name}", run, track, keep)
        winner = winner or manifest
    if tried == 0:
        report("FAIL", "沒有任何取檔方式支援這首歌", "曲庫沒有 acquire，解析器的 supports() 都回 False")
    elif strict and any(s == "FAIL" for s, label in RESULTS if label.startswith(("catalog", "resolver:"))):
        report("FAIL", "--strict：有解析器失敗")
    elif winner is None:
        report("FAIL", "沒有一個取檔方式成功")
    return winner


def check_lyrics(track: Track, manifest: dict) -> None:
    print("4. 歌詞（依取檔記下的平台 id，沒有就用搜尋）")
    from ktv.providers import lyrics_net

    try:
        result = lyrics_net._fetch(track, manifest)
    except Exception as exc:
        report("FAIL", "歌詞", f"{type(exc).__name__}: {exc}")
        return
    if result is None:
        report("FAIL", "歌詞", "沒找到（網路或平台問題，不一定是外掛的錯）")
        return
    fmt, content, *rest = result
    meta = rest[0] if rest and isinstance(rest[0], dict) else {}
    report("PASS", "歌詞", f"{meta.get('provider')} via {meta.get('via')}，{meta.get('timing')}，{fmt}，{len(content)} 字")


async def check_charts() -> None:
    print("5. 熱門榜")
    charts = registry.charts()
    if charts is None:
        report("SKIP", "沒有熱門榜")
        return
    try:
        index = charts.index()
        if not index:
            report("FAIL", "index() 是空的")
            return
        key = index[0]["key"]
        chart = await charts.get_chart(key)
        boards = chart.get("boards") or []
        songs = sum(len(b.get("songs") or []) for b in boards)
        report("PASS" if songs else "FAIL", f"{key}", f"{len(boards)} 個榜，{songs} 首")
    except Exception as exc:
        report("FAIL", "熱門榜", f"{type(exc).__name__}: {exc}")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="檢查 server/plugins/ 裡的音源外掛")
    parser.add_argument("query", nargs="?", default="", help="搜尋字，例如「晴天 周杰倫」")
    parser.add_argument("--pick", type=int, default=1, help="取檔用第幾筆搜尋結果（預設 1）")
    parser.add_argument("--title", default="", help="不用搜尋，直接拿這個歌名取檔")
    parser.add_argument("--artist", default="")
    parser.add_argument("--duration", type=int, default=0, help="秒，取檔結果要接近它")
    parser.add_argument("--only", default="", help="只測這個解析器（或 catalog）")
    parser.add_argument("--lyrics", action="store_true", help="也試抓歌詞")
    parser.add_argument("--charts", action="store_true", help="也試熱門榜")
    parser.add_argument("--keep", type=Path, help="把下載的 source.wav 複製到這個資料夾")
    parser.add_argument("--strict", action="store_true", help="每個支援這首的解析器都要成功")
    args = parser.parse_args()
    if not args.query and not args.title:
        parser.error("給一個搜尋字，或 --title")

    print(f"暫存資料夾：{TMP}；音質 {config.AUDIO_QUALITY}（KTV_AUDIO_QUALITY）")
    try:
        if not check_load():
            return 1
        hits = check_search(args.query) if args.query else []
        if args.title:
            track = Track.from_source("check", "manual", title=args.title, artist=args.artist,
                                      duration_ms=args.duration * 1000)
        elif hits:
            track = hits[min(max(args.pick, 1), len(hits)) - 1]
        else:
            title, _, artist = args.query.partition(" ")
            track = Track.from_source("check", "manual", title=title, artist=artist,
                                      duration_ms=args.duration * 1000)
        manifest = check_audio(track, args.only, args.keep, args.strict)
        if args.lyrics and manifest is not None:
            check_lyrics(track, manifest)
        if args.charts:
            asyncio.run(check_charts())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    failed = [label for status, label in RESULTS if status == "FAIL"]
    # one resolver failing is fine when another one got the song
    audio_ok = any(s == "PASS" and label.startswith(("catalog", "resolver:")) for s, label in RESULTS)
    blocking = [f for f in failed if not f.startswith(("catalog", "resolver:", "歌詞"))]
    if blocking or not audio_ok:
        print(f"\n結果：FAIL（{', '.join(failed)}）")
        return 1
    print("\n結果：PASS" + (f"（未過但不影響：{', '.join(failed)}）" if failed else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
