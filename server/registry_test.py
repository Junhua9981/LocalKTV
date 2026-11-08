"""音源外掛註冊（providers/registry.py）— offline, in a temporary data folder.

Checks the `ktv_sources` plug-in is preferred when present, that resolvers
are chained and their audio checked, several plug-ins load in order, and that with
nothing registered the main search asks YouTube instead, downloads go to
YouTube, there are no charts and offers only 「自動」 on /host.

Run:  .venv/Scripts/python server/registry_test.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="ktv-registry-"))
os.environ["KTV_DATA_DIR"] = str(TMP)
os.environ.setdefault("KTV_MV", "0")
os.environ.setdefault("KTV_AUTH", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from library_test import call  # noqa: E402
from ktv import config, covers  # noqa: E402
from ktv.app import create_app  # noqa: E402
from ktv.models import Track  # noqa: E402
from ktv.pipeline import Pipeline  # noqa: E402
from ktv.providers import registry  # noqa: E402
from ktv.providers import router as rt  # noqa: E402
from ktv.rooms import Rooms  # noqa: E402
from ktv.state import KTVState  # noqa: E402
from ktv.store import Store, TrackCache  # noqa: E402

FAILED: list[str] = []
# never load the plug-ins installed on this machine
registry.PLUGINS_DIR = TMP / "no-plugins"


def ok(cond: bool, label: str) -> None:
    print(f"  [{'OK ' if cond else 'FAIL'}] {label}")
    if not cond:
        FAILED.append(label)


class FakeCatalog:
    def __init__(self) -> None:
        self.active = "auto"
        self.acquired: list[str] = []

    def sources(self) -> list[tuple[str, str]]:
        return [("fake", "假音源")]

    def search(self, query: str, limit: int = 10, client: str = "", page: int = 1) -> list[Track]:
        if client == "stale":
            raise registry.SearchSuperseded()
        return [Track.from_source("fake", f"tx_{query}", title=query, artist="某人", duration_ms=1000)]

    def acquire(self, track: Track, directory: Path, only_own: bool = False) -> Path:
        self.acquired.append(track.id)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "source.wav").write_bytes(b"RIFF" * 100)
        return directory / "source.wav"

    def set_active_source(self, value: str) -> None:
        if value not in ("auto", "fake"):
            raise ValueError(value)
        self.active = value

    def active_source(self) -> str:
        return self.active

    def backing_off(self, host: str) -> bool:
        return host == "resting.test"


class FakeCharts:
    def index(self) -> list[dict]:
        return [{"key": "demo", "name": "示範榜"}]

    async def get_chart(self, key: str) -> dict:
        if key != "demo":
            raise KeyError(key)
        return {"key": key, "songs": []}


class FakeAudio:
    async def acquire(self, track: Track) -> Path:
        raise RuntimeError("offline")


def fake_cover(query: str) -> list[tuple[str, list[str], str]]:
    return []


def reset_registry() -> None:
    registry._loaded = False
    registry._catalog = None
    registry._catalogs.clear()
    registry._charts = None
    registry._resolvers.clear()
    registry._resolver_owner.clear()
    registry._plugins.clear()
    registry._stats.clear()
    registry._settings.update(catalog=None, order=[], off=[])
    registry._settings_path().unlink(missing_ok=True)
    covers.PROVIDERS[:] = [p for p in covers.PROVIDERS if p[0] in covers.BUILTIN_PROVIDERS]


async def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    config.AGG_AUDIO = True
    fake = FakeCatalog()
    plugin = types.ModuleType(registry.PLUGIN)

    def register(reg) -> None:
        reg.register_catalog(fake)
        reg.register_charts(FakeCharts())
        reg.register_cover_provider("fake", fake_cover)

    plugin.register = register  # type: ignore[attr-defined]

    print("1. a ktv_sources package wins over the built-in catalogue")
    reset_registry()
    sys.modules[registry.PLUGIN] = plugin
    registry.load()
    registry.load()  # once only
    ok(registry.catalog() is fake, "plug-in catalogue registered")
    ok(registry.audio_sources() == [{"value": "auto", "text": "自動"}, {"value": "fake", "text": "假音源"}],
       "/host choices: auto + the plug-in's")
    ok([n for n, _ in covers.PROVIDERS] == ["fake", "itunes"], "plug-in covers before iTunes, registered once")
    ok(not covers._available("https://resting.test/a"), "covers skip a host the catalogue rests")
    ok(covers._available("https://fine.test/a"), "… and use the others")

    store = Store()
    cache = TrackCache()
    state = KTVState(store, cache)
    pipeline = Pipeline(state, store, cache, audio=FakeAudio())
    app = create_app(state, pipeline, cache, Rooms.single(state))

    status, rows = await call(app, "GET", "/api/search?q=晴天")
    ok(status == 200 and [r["title"] for r in rows] == ["晴天"], "main search asks the catalogue")
    status, rows = await call(app, "GET", "/api/search?q=晴天&cid=stale")
    ok(status == 200 and rows == [], "a superseded search returns nothing")
    status, body = await call(app, "GET", "/api/charts")
    ok(body == [{"key": "demo", "name": "示範榜"}], "charts index from the plug-in")
    status, _ = await call(app, "GET", "/api/charts/nope")
    ok(status == 404, "unknown chart 404")
    ok(await state.set_audio_source("fake"), "host pins the plug-in source")
    ok(fake.active == "fake" and state.snapshot().audio_source == "fake", "pin applied + in snapshot")
    ok(len(state.snapshot().audio_sources) == 2, "snapshot carries the choices")
    ok(not await state.set_audio_source("nope"), "unknown source rejected")
    await state.set_audio_source("auto")

    with tempfile.TemporaryDirectory(prefix="ktv-router-") as tmp:
        track = Track.from_source("fake", "tx_1", title="T", artist="A")
        path = await rt.AudioRouter(TrackCache(Path(tmp))).acquire(track)
        ok(path.name == "source.wav" and fake.acquired == [track.id], "router downloads through the plug-in")

    print("2. nothing registered: YouTube-only")
    reset_registry()
    sys.modules.pop(registry.PLUGIN, None)
    registry._loaded = True  # pretend load() found no plug-in at all

    ok(registry.catalog() is None and registry.charts() is None, "no catalogue, no charts")
    ok(registry.audio_sources() == [{"value": "auto", "text": "自動"}], "/host offers only 自動")
    ok([n for n, _ in covers.PROVIDERS] == ["itunes"], "covers: iTunes only")
    import ktv.providers as providers

    class FakeSearch:
        async def search(self, query: str, limit: int) -> list[Track]:
            return [Track.from_source("youtube", "vid1", title=query, artist="", duration_ms=1000)]

    saved_search = providers.YouTubeSearchProvider
    providers.YouTubeSearchProvider = FakeSearch
    status, rows = await call(app, "GET", "/api/search?q=稻香")
    ok(status == 200 and [r["source"] for r in rows] == ["youtube"] and not rows[0].get("video_only"),
       "main search: YouTube stands in (original audio, not a KTV video)")
    status, rows = await call(app, "GET", "/api/search?q=稻香&page=2")
    ok(status == 200 and rows == [], "… page 1 only")
    providers.YouTubeSearchProvider = saved_search
    status, body = await call(app, "GET", "/api/charts")
    ok(status == 200 and body == [], "charts index empty")
    status, _ = await call(app, "GET", "/api/charts/demo")
    ok(status == 404, "any chart 404")
    ok(not await state.set_audio_source("fake"), "a source name is rejected")
    ok(await state.set_audio_source("auto"), "auto still accepted")
    ok(state.snapshot().audio_sources == [{"value": "auto", "text": "自動"}], "snapshot: 自動 only")

    calls: list[str] = []

    class FakeYT:
        async def acquire(self, track: Track) -> Path:
            calls.append(track.source_id)
            return Path("/fake/youtube.wav")

    saved = rt.YouTubeSearchProvider
    rt.YouTubeSearchProvider = FakeSearch
    try:
        with tempfile.TemporaryDirectory(prefix="ktv-router-") as tmp:
            router = rt.AudioRouter(TrackCache(Path(tmp)))
            router.youtube = FakeYT()
            path = await router.acquire(Track.from_source("fake", "tx_2", title="T", artist="A"))
            ok(path.name == "youtube.wav" and calls == ["vid1"], "catalogue track falls back to YouTube")
    finally:
        rt.YouTubeSearchProvider = saved

    await resolver_chain()
    plugin_folder()
    admin_settings()

    if FAILED:
        print(f"FAILED: {len(FAILED)}")
        raise SystemExit(1)
    print("PASS")


def make_wav(path: Path, seconds: float) -> Path:
    import subprocess

    subprocess.run(
        [config.FFMPEG_BIN, "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-ac", "2", str(path)],
        check=True,
    )
    return path


class Resolver:
    def __init__(self, name: str, answer, only: str = "") -> None:
        self.name, self.answer, self.only = name, answer, only
        self.asked: list[tuple[str, str]] = []

    def supports(self, track: Track) -> bool:
        return not self.only or track.meta.get("platform") == self.only

    def resolve(self, track: Track, directory: Path, quality: str):
        self.asked.append((track.id, quality))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer(track, directory) if callable(self.answer) else self.answer


async def resolver_chain() -> None:
    import http.server
    import shutil
    import threading

    print("3. audio resolvers: chained, checked, recorded")
    if shutil.which(config.FFMPEG_BIN) is None:
        print("  (skipped: no ffmpeg)")
        return
    reset_registry()
    sys.modules.pop(registry.PLUGIN, None)
    registry._loaded = True
    with tempfile.TemporaryDirectory(prefix="ktv-resolve-") as tmp:
        root = Path(tmp)
        served = make_wav(root / "song.wav", 30)
        make_wav(root / "short.wav", 5)

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=str(root), **kw)

            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/need-header" and self.headers.get("Referer") != "https://ok.test/":
                    self.send_error(403)
                    return
                if self.path == "/need-header":
                    self.path = "/song.wav"
                super().do_GET()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            broken = Resolver("broken", RuntimeError("api down"))
            nothing = Resolver("nothing", None)
            other = Resolver("kg-only", registry.AudioRef(url=f"{base}/song.wav"), only="kg")
            wrong = Resolver("wrong-length", registry.AudioRef(url=f"{base}/short.wav"))
            good = Resolver("good", registry.AudioRef(url=f"{base}/need-header", headers={"Referer": "https://ok.test/"},
                                                      platform="wy", song_id="123", label="good:wy/320k"))
            for r in (broken, nothing, other, wrong, good):
                registry.register_resolver(r.name, r)
            ok(registry.resolvers()[-1][0] == "good", "resolvers kept in registration order")
            cache = TrackCache(root / "tracks")
            track = Track.from_source("search", "x1", title="T", artist="A", duration_ms=30_000, meta={"platform": "wy"})
            path = await rt.AudioRouter(cache).acquire(track)
            manifest = cache.read_manifest(track.id)
            ok(path.name == "source.wav" and path.stat().st_size > 1000, "audio from the first resolver that works")
            ok(broken.asked and nothing.asked and not other.asked, "broken/empty ones skipped, unsupported one not asked")
            ok(wrong.asked and not (cache.dir_for(track.id) / "download.tmp").exists(), "wrong length rejected, temp removed")
            ok(good.asked[0][1] == config.AUDIO_QUALITY, "quality passed through")
            ok(manifest.get("audio_platform") == "wy" and manifest.get("audio_song_id") == "123"
               and manifest.get("audio_source") == "good" and manifest.get("audio_step") == "good:wy/320k"
               and abs(manifest.get("audio_duration_ms", 0) - 30_000) < 500, "manifest names the entry (lyrics by id)")

            def own_file(track, directory):
                directory.mkdir(parents=True, exist_ok=True)
                return registry.AudioRef(path=shutil.copy(served, directory / "raw.m4a"))

            reset_registry()
            registry._loaded = True
            registry.register_resolver("own", Resolver("own", own_file))
            track2 = Track.from_source("search", "x2", title="T", artist="A")
            path = await rt.AudioRouter(cache).acquire(track2)
            ok(path.exists() and not (cache.dir_for(track2.id) / "raw.m4a").exists(),
               "a resolver's own download is converted and tidied")

            reset_registry()
            registry._loaded = True
            registry.register_resolver("broken", broken)
            calls: list[str] = []

            class FakeYT:
                async def acquire(self, track: Track) -> Path:
                    calls.append(track.source_id)
                    return Path("/fake/youtube.wav")

            saved = rt.YouTubeSearchProvider

            class FakeSearch:
                async def search(self, query: str, limit: int) -> list[Track]:
                    return [Track.from_source("youtube", "vid9", title=query, duration_ms=1000)]

            rt.YouTubeSearchProvider = FakeSearch
            try:
                router = rt.AudioRouter(TrackCache(root / "t3"))
                router.youtube = FakeYT()
                path = await router.acquire(Track.from_source("search", "x3", title="T", artist="A"))
                ok(calls == ["vid9"], "every resolver failed -> YouTube")
                try:
                    await rt.acquire_own(TrackCache(root / "t4"), Track.from_source("search", "x4", title="T"))
                    ok(False, "strict pick must not fall back")
                except Exception as exc:
                    ok("api down" in str(exc) and calls == ["vid9"], "strict pick: resolver error reported, no YouTube")
            finally:
                rt.YouTubeSearchProvider = saved
        finally:
            server.shutdown()


def plugin_folder() -> None:
    print("4. several plug-ins in the folder")
    with tempfile.TemporaryDirectory(prefix="ktv-plugins-") as tmp:
        root = Path(tmp)
        for name, body in {
            "ktv_sources": "def register(r):\n    r.register_catalog('first')\n    r.register_resolver('a', 'ra')\n",
            "b_extra": "def register(r):\n    r.register_catalog('second')\n    r.register_resolver('b', 'rb')\n",
            "not-a-package": "",
        }.items():
            (root / name).mkdir()
            if body:
                (root / name / "__init__.py").write_text(body, encoding="utf-8")
        saved_dir, saved_path = registry.PLUGINS_DIR, list(sys.path)
        registry.PLUGINS_DIR = root
        try:
            reset_registry()
            for name in ("ktv_sources", "b_extra"):
                sys.modules.pop(name, None)
            os.environ.pop("KTV_PLUGINS", None)
            ok(registry.plugin_names() == ["ktv_sources", "b_extra"], "ktv_sources first, then by name")
            registry.load()
            ok(registry.catalog() == "first", "first catalogue is used")
            ok(registry.overview()["catalogs"] == ["ktv_sources", "b_extra"], "… the others are kept")
            ok([n for n, _ in registry.resolvers()] == ["a", "b"], "resolvers from every plug-in, in load order")
            os.environ["KTV_PLUGINS"] = "b_extra"
            ok(registry.plugin_names() == ["b_extra"], "KTV_PLUGINS picks and orders them")
        finally:
            os.environ.pop("KTV_PLUGINS", None)
            registry.PLUGINS_DIR = saved_dir
            sys.path[:] = saved_path
            for name in ("ktv_sources", "b_extra"):
                sys.modules.pop(name, None)
            reset_registry()


def admin_settings() -> None:
    print("5. /admin: pick the catalogue, reorder and switch off resolvers, saved")
    reset_registry()
    registry._loaded = True
    for owner, items in (("p1", ("cat1", ["a", "b"])), ("p2", ("cat2", ["c"]))):
        registry._loading = owner
        registry.register_catalog(items[0])
        for name in items[1]:
            registry.register_resolver(name, Resolver(name, None))
    registry._loading = ""
    ok(registry.catalog() == "cat1", "first plug-in's catalogue in use")
    ok(registry.set_catalog("p2") and registry.catalog() == "cat2", "admin picks p2's catalogue")
    ok(not registry.set_catalog("nope") and registry.catalog() == "cat2", "unknown plug-in rejected")
    ok(registry.move_resolver("c", -2) and [n for n, _ in registry.resolvers()] == ["c", "a", "b"], "c moved to the top")
    ok(registry.move_resolver("c", 5) and [n for n, _ in registry.resolvers()] == ["a", "b", "c"], "… and to the bottom")
    ok(registry.set_resolver_enabled("b", False) and [n for n, _ in registry.resolvers()] == ["a", "c"], "b switched off")
    registry.record("a", "ok")
    registry.record("a", "fail", "HTTP 403 from example.test")
    view = registry.overview()
    row_a = view["resolvers"][0]
    ok(view["catalog"] == "p2" and [r["name"] for r in view["resolvers"]] == ["a", "b", "c"]
       and not view["resolvers"][1]["enabled"], "overview: pick, full order, switched-off shown")
    ok(row_a["ok"] == 1 and row_a["fail"] == 1 and "403" in row_a["last_error"] and row_a["plugin"] == "p1",
       "overview: counts, last error, owner")
    ok(view["plugins"] == [{"name": "p1", "provides": ["catalog", "resolver:a", "resolver:b"]},
                           {"name": "p2", "provides": ["catalog", "resolver:c"]}], "overview: what each plug-in gave")
    saved = json.loads(registry._settings_path().read_text(encoding="utf-8"))
    ok(saved == {"catalog": "p2", "order": ["a", "b", "c"], "off": ["b"]}, "settings saved")
    # restart: same plug-ins load again, the saved choices come back
    registry._settings.update(catalog=None, order=[], off=[])
    registry._catalog = registry._catalogs[0][1]
    registry._load_settings()
    ok(registry.catalog() == "cat2" and [n for n, _ in registry.resolvers()] == ["a", "c"], "restored after restart")
    ok(registry.set_catalog(registry.NO_CATALOG) and registry.catalog() is None, "no catalogue = YouTube search")
    ok(registry.set_resolver_enabled("b", True) and [n for n, _ in registry.resolvers()] == ["a", "b", "c"], "b back on")
    reset_registry()


if __name__ == "__main__":
    asyncio.run(main())
