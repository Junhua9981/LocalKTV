"""Plug-in point for music catalogues, KTV charts and extra cover sources.

The core only talks to what is registered here, never to a platform module
directly, so the catalogue code can live outside this repository:

* a **catalogue** searches songs and may download their audio (the 「主要音源」
  switch on /host picks among its sources);
* **audio resolvers** are tried in registration order to find the audio of a
  queued song (from its `Track.meta` platform ids, or just its title, artist
  and length); the server downloads, converts and checks what they return
  (providers/fetch_audio.py);
* a **chart provider** serves the 熱門榜 tab (`/api/charts`);
* **cover providers** are tried before iTunes (`covers.PROVIDERS`), and
  their image hosts join the /api/covers/src allow-list.

Nothing registered = YouTube-only: the main search returns downloaded songs
and then asks YouTube (audio downloaded, lyrics and AI separation as usual),
the YouTube tab and the router's YouTube path work as before, /api/charts is
empty and covers come from iTunes / YouTube thumbnails.

A plug-in is a package in the plug-in folder (KTV_PLUGINS_DIR, else
server/plugins-private/ when it exists, else server/plugins/) exposing
`register(registry)`; `load()` imports them once at start-up: `ktv_sources`
first, then the other packages by name — or exactly the ones listed in
KTV_PLUGINS (comma separated, in that order).  The first catalogue is used
(unless the admin picks another);
resolvers from every plug-in are chained in load order.  The repository
ships two in server/plugins/: ktv_charts (熱門榜) and ktv_ytmusic (YouTube
Music catalogue + resolver).  The admin can pick the catalogue and reorder or
switch off resolvers on /admin (data/plugin_settings.json).
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from ..models import Track

log = logging.getLogger(__name__)

PLUGIN = "ktv_sources"
_SERVER = Path(__file__).resolve().parents[2]
# KTV_PLUGINS_DIR, else server/plugins-private/ (a clone of a private plug-in
# repository, one folder per plug-in) when it exists, else server/plugins/.
PLUGINS_DIR = Path(os.environ.get("KTV_PLUGINS_DIR") or next(
    (d for d in (_SERVER / "plugins-private", _SERVER / "plugins") if d.is_dir()), _SERVER / "plugins"))


class SearchSuperseded(RuntimeError):
    """The asking remote sent a newer query; this one's results are moot."""


class Catalog(Protocol):
    def sources(self) -> list[tuple[str, str]]:
        """(value, label) for /host 主要音源, without `auto`."""
        ...

    def search(self, query: str, limit: int = 10, client: str = "", page: int = 1) -> list[Track]:
        """Runs in a worker thread; may raise SearchSuperseded."""
        ...

    def acquire(self, track: Track, directory: Path, only_own: bool = False) -> Path:
        """Runs in a worker thread; writes `directory/source.wav`."""
        ...

    def set_active_source(self, value: str) -> None:
        """`auto` or one of sources(); raise on anything else."""
        ...

    def active_source(self) -> str: ...

    def backing_off(self, host: str) -> bool:
        """True while the catalogue rests this host (covers skip it too)."""
        ...


@dataclass
class AudioRef:
    """Where a resolver found the audio.  Exactly one of `url` / `path`.

    `platform` / `song_id` name the catalogue entry the audio really is
    (wy = NetEase, tx = QQ Music, kg = Kugou …; "" = none): the lyrics
    chain then fetches that song's lyrics by id instead of by search.
    """

    url: str = ""
    path: Path | None = None
    headers: dict[str, str] = field(default_factory=dict)
    platform: str = ""
    song_id: str = ""
    label: str = ""  # what the logs and the song library show, e.g. "lx:kg/320k"


class Resolver(Protocol):
    def supports(self, track: Track) -> bool:
        """Cheap check, no network: can this resolver try the track at all?"""
        ...

    def resolve(self, track: Track, directory: Path, quality: str) -> AudioRef | None:
        """Runs in a worker thread.  None = not found here (try the next one);
        raise = it broke (logged, next one).  `quality` is low | high | lossless.
        A resolver that downloads by itself writes into `directory` and
        returns `AudioRef(path=…)`."""
        ...


class Charts(Protocol):
    def index(self) -> list[dict[str, Any]]: ...

    async def get_chart(self, key: str) -> dict[str, Any]:
        """KeyError = unknown chart."""
        ...


_lock = threading.RLock()  # a plug-in's register() may ask catalog()
_loaded = False
_catalog: Catalog | None = None  # the one in use (admin's pick, else the first)
_catalogs: list[tuple[str, Catalog]] = []  # every plug-in's, (plug-in, catalogue)
_charts: Charts | None = None
_resolvers: list[tuple[str, Resolver]] = []  # registration order
_resolver_owner: dict[str, str] = {}
_loading: str = ""  # the plug-in whose register() is running
_plugins: dict[str, list[str]] = {}  # plug-in -> what it registered
_stats: dict[str, dict[str, Any]] = {}  # resolver -> counts since start-up
# The admin's choices (/admin 音源外掛), kept in data/plugin_settings.json.
_settings: dict[str, Any] = {"catalog": None, "order": [], "off": []}
NO_CATALOG = "-"  # settings value: use no plug-in catalogue (YouTube search)


def _note(kind: str) -> None:
    if _loading:
        kinds = _plugins.setdefault(_loading, [])
        if kind not in kinds:
            kinds.append(kind)


def register_catalog(catalog: Catalog) -> None:
    """Every plug-in's catalogue is kept; the first one is used unless the
    admin picked another on /admin."""
    global _catalog
    _note("catalog")
    owner = _loading or "-"
    _catalogs[:] = [(o, c) for o, c in _catalogs if o != owner] + [(owner, catalog)]
    if _catalog is None or not _loading:
        _catalog = catalog


def register_resolver(name: str, resolver: Resolver) -> None:
    """Appended to the chain; a second one with the same name replaces it."""
    _note(f"resolver:{name}")
    _resolver_owner[name] = _loading
    for i, (existing, _) in enumerate(_resolvers):
        if existing == name:
            _resolvers[i] = (name, resolver)
            return
    _resolvers.append((name, resolver))


def _ordered() -> list[tuple[str, Resolver]]:
    """Registration order, rearranged by the admin's saved order."""
    order = [n for n in _settings.get("order") or [] if isinstance(n, str)]
    rank = {name: i for i, name in enumerate(order)}
    return sorted(_resolvers, key=lambda item: (rank.get(item[0], len(rank)), _resolvers.index(item)))


def resolvers() -> list[tuple[str, Resolver]]:
    """The chain as it is tried: admin order, switched-off ones left out."""
    load()
    return resolvers_unlocked()


def resolvers_unlocked() -> list[tuple[str, Resolver]]:
    off = set(_settings.get("off") or [])
    return [(n, r) for n, r in _ordered() if n not in off]


def record(name: str, outcome: str, error: str = "") -> None:
    """Router bookkeeping for /admin: outcome = ok | none | fail."""
    row = _stats.setdefault(name, {"ok": 0, "none": 0, "fail": 0, "last_error": "", "last_error_at": 0.0,
                                   "last_ok_at": 0.0})
    row[outcome] = row.get(outcome, 0) + 1
    if outcome == "fail":
        row["last_error"], row["last_error_at"] = error[:300], time.time()
    elif outcome == "ok":
        row["last_ok_at"] = time.time()


# -- admin settings ------------------------------------------------------------

def _settings_path() -> Path:
    from .. import config

    return config.DATA_DIR / "plugin_settings.json"


def _load_settings() -> None:
    try:
        saved = json.loads(_settings_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        log.warning("sources: ignoring unreadable %s: %s", _settings_path(), exc)
        return
    if isinstance(saved, dict):
        _settings.update({k: saved[k] for k in ("catalog", "order", "off") if k in saved})
    _apply_catalog()


def _save_settings() -> None:
    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(_settings, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _apply_catalog() -> None:
    global _catalog
    pick = _settings.get("catalog")
    if pick == NO_CATALOG:
        _catalog = None
    elif pick and any(o == pick for o, _ in _catalogs):
        _catalog = dict(_catalogs)[pick]
    elif _catalogs:
        _catalog = _catalogs[0][1]  # the saved pick is no longer loaded


def set_catalog(owner: str) -> bool:
    """Admin: use this plug-in's catalogue ("-" = none, YouTube search)."""
    with _lock:
        if owner != NO_CATALOG and not any(o == owner for o, _ in _catalogs):
            return False
        _settings["catalog"] = owner
        _apply_catalog()
        _save_settings()
    log.info("sources: catalogue -> %s", owner)
    return True


def move_resolver(name: str, step: int) -> bool:
    with _lock:
        names = [n for n, _ in _ordered()]
        if name not in names:
            return False
        i = names.index(name)
        j = max(0, min(len(names) - 1, i + step))
        names.insert(j, names.pop(i))
        _settings["order"] = names
        _save_settings()
    return True


def set_resolver_enabled(name: str, enabled: bool) -> bool:
    with _lock:
        if name not in dict(_resolvers):
            return False
        off = [n for n in _settings.get("off") or [] if n != name]
        if not enabled:
            off.append(name)
        _settings["off"] = off
        _save_settings()
    log.info("sources: resolver %s %s", name, "on" if enabled else "off")
    return True


def overview() -> dict[str, Any]:
    """Everything /admin shows about the plug-ins."""
    load()
    off = set(_settings.get("off") or [])
    owner = next((o for o, c in _catalogs if c is _catalog), None) if _catalog is not None else NO_CATALOG
    return {
        "plugins": [{"name": n, "provides": list(k)} for n, k in _plugins.items()],
        "catalogs": [o for o, _ in _catalogs],
        "catalog": owner,
        "resolvers": [
            {"name": n, "plugin": _resolver_owner.get(n, ""), "enabled": n not in off,
             **_stats.get(n, {"ok": 0, "none": 0, "fail": 0, "last_error": "", "last_error_at": 0.0,
                              "last_ok_at": 0.0})}
            for n, _ in _ordered()
        ],
    }


def register_charts(charts: Charts) -> None:
    global _charts
    _note("charts")
    if _charts is None or not _loading:
        _charts = charts


def register_cover_provider(name: str, search: Callable[[str], list[tuple[str, list[str], str]]]) -> None:
    """Queried before the built-in ones, in registration order."""
    from .. import covers

    _note("covers")
    builtin = sum(1 for n, _ in covers.PROVIDERS if n in covers.BUILTIN_PROVIDERS)
    covers.PROVIDERS.insert(len(covers.PROVIDERS) - builtin, (name, search))


def register_image_hosts(*hosts: str) -> None:
    """Cover CDNs the plug-in's results point at (`.example.com` = any subdomain)."""
    from .. import covers

    covers.IMAGE_HOSTS.extend(h for h in hosts if h not in covers.IMAGE_HOSTS)


def plugin_names() -> list[str]:
    """Packages to load, in order (KTV_PLUGINS overrides the folder scan)."""
    listed = [n.strip() for n in os.environ.get("KTV_PLUGINS", "").split(",") if n.strip()]
    if listed:
        return listed
    found = sorted(
        d.name for d in PLUGINS_DIR.iterdir()
        if d.is_dir() and d.name.isidentifier() and (d / "__init__.py").is_file()
    ) if PLUGINS_DIR.is_dir() else []
    # ktv_sources first; a module already imported (tests) counts as present
    first = [PLUGIN] if PLUGIN in found or PLUGIN in sys.modules else []
    return first + [n for n in found if n != PLUGIN]


def load() -> None:
    """Import the plug-ins once; none at all is not an error."""
    global _loaded, _loading
    with _lock:
        if _loaded:
            return
        _loaded = True
        if PLUGINS_DIR.is_dir() and str(PLUGINS_DIR) not in sys.path:
            sys.path.append(str(PLUGINS_DIR))
        names = plugin_names()
        loaded: list[str] = []
        for name in names:
            try:
                plugin = importlib.import_module(name)
            except ModuleNotFoundError as exc:
                if exc.name != name:
                    raise
                log.warning("sources: plug-in %s not found in %s", name, PLUGINS_DIR)
                continue
            _loading = name
            try:
                plugin.register(sys.modules[__name__])
            finally:
                _loading = ""
            loaded.append(name)
        _load_settings()
        if not loaded:
            log.info("sources: no plug-in in %s — YouTube only", PLUGINS_DIR)
            return
        log.info(
            "sources: plug-ins=%s catalogue=%s charts=%s resolvers=%s",
            ",".join(loaded),
            next((o for o, c in _catalogs if c is _catalog), "-"),
            _charts is not None,
            ",".join(n for n, _ in resolvers_unlocked()) or "-",
        )


def catalog(load_plugin: bool = True) -> Catalog | None:
    if load_plugin:
        load()
    return _catalog


def charts() -> Charts | None:
    load()
    return _charts


def audio_sources() -> list[dict[str, str]]:
    """The /host 主要音源 choices, `auto` first."""
    cat = catalog()
    rows = [("auto", "自動"), *(cat.sources() if cat is not None else [])]
    return [{"value": value, "text": text} for value, text in rows]
