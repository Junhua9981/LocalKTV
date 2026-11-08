"""KTV 榜單爬蟲：好樂迪 / 錢櫃 / 銀櫃 / 賓士，每家多個分類榜單。

每家站台有自己的分類（點播排行、新歌排行、新進歌曲、總排行…），每個分類再分語別；
這裡把一個「分類 × 語別」叫做一份 **board**（例如好樂迪 點播排行 · 粵語）。

站台的點播/新歌排行每週更新一次（統計期間一週），所以抓下來就存在 ``data/charts/<站台>.json``，
每份 board 各自記時間：7 天內一律回快取、**絕不重複打站台**；過期才重抓，
抓失敗回舊資料（榜單永不空白），失敗的那份一小時內不再嘗試。某一份 board 壞掉
（站台改版）不影響同一家的其他 board。同一家同時只會有一支請求（single-flight），
同一次更新裡相同的請求只打一次（錢櫃一包回好幾個語別）。

資料來源（只讀公開頁面，不登入、不繞過任何驗證、不執行任何遠端 JS）::

    好樂迪  https://www.holiday.com.tw/SongInfo/SongList.aspx?st=top&lt=tc
            → POST /Ashx/SongInfo.ashx  m=top（點播 tc/tt/ct/et/jt/kt/vt、新歌排行 nc/nt）
                                       m=new（新進歌曲 c/t/g/w/j/k/v）
    錢櫃    https://www.cashboxparty.com/Music/KTVMusic.aspx
            → POST /ashx/ah_Song.ashx  m=bl t=1（新歌排行 國/台）、t=2（點播 國/台/粵/日/英）
                                       m=sn5 → 新歌快報的日期清單、m=sn → 那一期的新歌
    銀櫃    https://www.silverbox.com.tw/rank/1（新進歌曲）/2（總排行）/3（國語）/4（台語）
    賓士    https://www.benz-ktv.com.tw/song.php?act=ranking[&type=new]&lang=1|2
            （點歌總排行 / 新歌排行）、?act=query&type=new（新歌快報，分頁）

解析與網路分離：``parse_*`` 是純函式（吃字串），離線測試不需要網路。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ktv import config

log = logging.getLogger(__name__)

# 站台每週更新一次 —— 這個尺度決定快取壽命，不要改成「每次開機重抓」。
CHART_TTL_S = 7 * 24 * 3600
# 抓失敗後的冷卻：一小時內不再打站台（失敗也不該變成壓力）。
CHART_RETRY_S = 3600
HTTP_TIMEOUT_S = 15.0
# 排行榜少於這個筆數就當作那份 board 抓取失敗（站台改版、回錯誤頁之類）。
# 新進歌曲（ranked=False）一期本來就可能只有幾首（錢櫃台語新歌一期 3 首），只要求至少 1 首。
MIN_SONGS = 5
# 分頁上限：防止站台改版後一直翻頁（好樂迪新進歌曲最多 5 頁、賓士新歌快報 3 頁）。
PAGE_CAP = 5

# 語別 key → 顯示名稱（board key 的後半段）。
LANG_LABELS: dict[str, str] = {
    "zh": "國語",
    "tw": "台語",
    "yue": "粵語",
    "en": "英語",
    "ja": "日語",
    "ko": "韓語",
    "vi": "越語",
    "all": "全部",
}

# 分類（board key 的前半段）→ 顯示名稱。
GROUP_LABELS: dict[str, str] = {
    "hot": "點播排行",
    "newrank": "新歌排行",
    "new": "新進歌曲",
    "all": "總排行",
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

HOLIDAY_PAGE = "https://www.holiday.com.tw/SongInfo/SongList.aspx"
HOLIDAY_ASHX = "https://www.holiday.com.tw/Ashx/SongInfo.ashx"
HOLIDAY_REFERER = f"{HOLIDAY_PAGE}?st=top&lt=tc"

CASHBOX_ASHX = "https://www.cashboxparty.com/ashx/ah_Song.ashx"
CASHBOX_REFERER = "https://www.cashboxparty.com/Music/KTVMusic.aspx"
# 錢櫃 LangCode → 語別名稱（回包本身也有 LangName，這張表只是退路）。
CASHBOX_LANG_NAMES: dict[str, str] = {
    "01": "國語",
    "02": "台語",
    "03": "粵語",
    "04": "日語",
    "05": "英語",
}

SILVERBOX_RANK = "https://www.silverbox.com.tw/rank/{}"

BENZ_SONG = "https://www.benz-ktv.com.tw/song.php"


# ---------------------------------------------------------------------------
# HTTP（一律經 asyncio.to_thread 呼叫，別在 event loop 上阻塞）
# ---------------------------------------------------------------------------


def _http(url: str, *, body: bytes | None = None, referer: str | None = None) -> str:
    headers = {
        "user-agent": USER_AGENT,
        "accept-language": "zh-TW,zh;q=0.9",
    }
    method = "GET"
    if body is not None:
        method = "POST"
        headers.update(
            {
                # 好樂迪/錢櫃都吃 jQuery 送出的原始 JSON body（contentType 是表單編碼）
                "content-type": "application/x-www-form-urlencoded; charset=utf-8",
                "accept": "application/json, text/javascript, */*; q=0.01",
                "x-requested-with": "XMLHttpRequest",
            }
        )
    if referer:
        headers["referer"] = referer
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
        raw = resp.read()
    return raw.decode("utf-8", "replace")


class Http:
    """一次更新用的 HTTP：相同的請求只打一次（錢櫃一包回好幾個語別、銀櫃新進歌曲分兩語別）。"""

    def __init__(self) -> None:
        self._memo: dict[tuple[str, bytes | None], str] = {}

    def get(self, url: str, referer: str | None = None) -> str:
        return self._fetch(url, None, referer)

    def post_json(self, url: str, payload: Any, referer: str | None = None) -> str:
        return self._fetch(url, json.dumps(payload).encode("utf-8"), referer)

    def _fetch(self, url: str, body: bytes | None, referer: str | None) -> str:
        key = (url, body)
        if key not in self._memo:
            self._memo[key] = _http(url, body=body, referer=referer)
        return self._memo[key]


# ---------------------------------------------------------------------------
# 解析（純函式）
# ---------------------------------------------------------------------------


def _song(
    rank: Any,
    title: str,
    artist: str,
    no: str = "",
    tag: str = "",
    fallback: int = 0,
) -> dict[str, Any]:
    try:
        rank_i = int(str(rank).strip())
    except (TypeError, ValueError):
        rank_i = 0
    if rank_i <= 0:
        rank_i = fallback  # 站台沒給名次就用列表位置，不要出現「#0」
    return {
        "rank": rank_i,
        "title": title.strip(),
        "artist": artist.strip(),
        "no": no.strip(),
        "tag": tag.strip(),
    }


def _tag_of(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text)).strip()


def _first(text: str, pattern: str) -> str:
    found = re.search(pattern, text, re.S)
    return found.group(1) if found else ""


def _span(start: str, end: str) -> str:
    start, end = start.strip(), end.strip()
    if start and end and start != end:
        return f"{start} – {end}"
    return start or end


def parse_holiday_page(text: str) -> tuple[list[dict[str, Any]], int, str]:
    """好樂迪一頁的 JSON → (songs, max_page, period)。欄位是 URI-encoded。

    點播/新歌排行有 thisweek 名次與 sdate/edate 統計期間；新進歌曲兩者都沒有。
    """
    payload = json.loads(text)
    block = payload[0] if isinstance(payload, list) and payload else {}
    if not isinstance(block, dict):
        return [], 1, ""

    songs: list[dict[str, Any]] = []
    for i, row in enumerate(block.get("DataList") or [], 1):
        if not isinstance(row, dict):
            continue
        title = urllib.parse.unquote(str(row.get("songname") or ""))
        if not title:
            continue
        artist = urllib.parse.unquote(str(row.get("singer") or ""))
        songs.append(
            _song(row.get("thisweek"), title, artist, str(row.get("id") or ""), fallback=i)
        )

    # Page 可能是 Python repr 字串 "[{'MaxPage': 2, ...}]"，也可能已經是清單
    max_page = 1
    found = re.search(r"MaxPage['\"]?\s*:\s*(\d+)", str(block.get("Page") or ""))
    if found:
        max_page = max(1, int(found.group(1)))
    period = _span(
        urllib.parse.unquote(str(block.get("sdate") or "")),
        urllib.parse.unquote(str(block.get("edate") or "")),
    )
    return songs, max_page, period


def parse_cashbox(text: str) -> list[dict[str, Any]]:
    """錢櫃 ah_Song.ashx 回包（排行 m=bl 或新歌快報 m=sn）→ songs，tag = 語別名稱。"""
    rows = json.loads(text)
    songs: list[dict[str, Any]] = []
    for i, row in enumerate(rows if isinstance(rows, list) else [], 1):
        if not isinstance(row, dict):
            continue
        title = str(row.get("SongName") or "").strip()
        if not title:
            continue  # 錢櫃的錯誤/空回包長這樣：{"Result":"1","Msg":"資料不齊全！"}
        code = str(row.get("LangCode") or "")
        tag = str(row.get("LangName") or "").strip() or CASHBOX_LANG_NAMES.get(code, "")
        songs.append(
            _song(
                row.get("ThisWeekend"),
                title,
                str(row.get("Singer") or ""),
                str(row.get("SongNo") or ""),
                tag,
                fallback=i,
            )
        )
    return songs


def cashbox_period(text: str) -> str:
    """錢櫃排行的統計期間（每列都帶 StartDate/EndDate，取第一列）。"""
    try:
        rows = json.loads(text)
    except ValueError:
        return ""
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("SongName"):
            return _span(str(row.get("StartDate") or ""), str(row.get("EndDate") or ""))
    return ""


def parse_cashbox_dates(text: str) -> list[str]:
    """錢櫃新歌快報的期別清單（m=sn5）→ ["2026/10/14", ...]，新的在前。"""
    rows = json.loads(text)
    return [
        str(row.get("InDate")).strip()
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and str(row.get("InDate") or "").strip()
    ]


# 銀櫃的語別欄：排行頁寫「國語/台語/…」，新進歌曲頁寫分類代碼 C0–C9（國語）、T0–T9（台語）。
_SILVERBOX_CODE = {"C": "國語", "T": "台語"}


def _silverbox_lang(text: str) -> str:
    text = _tag_of(text)
    if re.fullmatch(r"[A-Z]\d*", text):
        return _SILVERBOX_CODE.get(text[0], "")
    return text


def parse_silverbox(html: str) -> list[dict[str, Any]]:
    """銀櫃榜單頁 → 單一 `<ul class="songList">` 內所有 `<li class="songItem">`。"""
    # 曲號同時存在於註解與正式節點，先移除註解才不會抓到過期值。
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    box = re.search(r'<ul class="songList">(.*?)</ul>', html, re.S)
    if not box:
        return []

    songs: list[dict[str, Any]] = []
    for index, item in enumerate(
        re.findall(r'<li class="songItem">(.*?)</li>', box.group(1), re.S), 1
    ):
        title = _tag_of(_first(item, r'<div class="songTitle">(.*?)</div>'))
        if not title:
            continue
        # 同一位歌手在巢狀與外層 div 各出現一次 → 去重但保留順序
        singers = [_tag_of(s) for s in re.findall(r'<div class="singer">(.*?)</div>', item, re.S)]
        artist = "、".join(dict.fromkeys(s for s in singers if s))
        rank = _tag_of(_first(item, r'<div class="rank"><span>(.*?)</span>')) or str(index)
        songs.append(
            _song(
                rank,
                title,
                artist,
                _tag_of(_first(item, r'<div class="songNumber">(.*?)</div>')),
                _silverbox_lang(_first(item, r'<div class="language"><span>(.*?)</span>')),
                fallback=index,
            )
        )
    return songs


def parse_benz(html: str) -> tuple[list[dict[str, Any]], int, str]:
    """賓士榜單/新歌快報頁 → (songs, max_page, 發行日期)。

    表格每格都有 data-tit（名次/歌曲編號/歌曲名稱/歌手/語言），照欄名取值不怕欄位順序變。
    """
    table = _first(html, r"<tbody>(.*?)</tbody>")
    songs: list[dict[str, Any]] = []
    for index, row in enumerate(re.findall(r"<tr>(.*?)</tr>", table, re.S), 1):
        cells = {
            name: _tag_of(value)
            for name, value in re.findall(r'<td[^>]*data-tit="([^"]+)"[^>]*>(.*?)</td>', row, re.S)
        }
        title = cells.get("歌曲名稱", "")
        if not title:
            continue
        songs.append(
            _song(
                cells.get("名次"),
                title,
                cells.get("歌手", ""),
                cells.get("歌曲編號", ""),
                cells.get("語言", ""),
                fallback=index,
            )
        )
    pages = [int(n) for n in re.findall(r"[?&](?:amp;)?page=(\d+)", html)]
    date = _tag_of(_first(html, r'<option[^>]*selected[^>]*>([^<]*)'))
    return songs, max(pages or [1]), date


# ---------------------------------------------------------------------------
# Board 定義與抓取
# ---------------------------------------------------------------------------

# 一份 board 的抓取結果：(songs, 期間/日期說明)
BoardResult = tuple[list[dict[str, Any]], str]


@dataclass(frozen=True)
class Board:
    key: str  # "<分類>-<語別>"，例如 hot-zh、new-yue
    fetch: Callable[[Http], BoardResult]
    ranked: bool = True  # 新進歌曲只是清單順序，畫面不顯示名次

    @property
    def group(self) -> str:
        return self.key.split("-", 1)[0]

    @property
    def lang(self) -> str:
        return self.key.split("-", 1)[1]


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    page: str  # 使用者參考的來源頁（只做標示，實際端點見上方 docstring）
    boards: tuple[Board, ...]


def _only(lang: str, songs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只留某個語別（依 tag）。名次仍用站台給的；沒有名次的清單由呼叫端 _renumber。"""
    label = LANG_LABELS[lang]
    return [s for s in songs if s.get("tag") == label]


def _renumber(songs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(s, rank=i) for i, s in enumerate(songs, 1)]


# -- 好樂迪 ------------------------------------------------------------------


def _holiday(mode: str, ltype: str) -> Callable[[Http], BoardResult]:
    def fetch(http: Http) -> BoardResult:
        referer = f"{HOLIDAY_PAGE}?st={mode}&lt={ltype}"
        songs, max_page, period = parse_holiday_page(
            http.post_json(HOLIDAY_ASHX, [{"m": mode, "ltype": ltype, "page": 1}], referer)
        )
        for page in range(2, min(max_page, PAGE_CAP) + 1):
            more, _, _ = parse_holiday_page(
                http.post_json(HOLIDAY_ASHX, [{"m": mode, "ltype": ltype, "page": page}], referer)
            )
            if not more:
                break
            songs.extend(more)
        if mode == "new":
            songs = _renumber(songs)  # 跨頁的列表位置要接續
        return songs, period

    return fetch


_HOLIDAY_HOT = {"zh": "tc", "tw": "tt", "yue": "ct", "en": "et", "ja": "jt", "ko": "kt", "vi": "vt"}
_HOLIDAY_NEWRANK = {"zh": "nc", "tw": "nt"}
_HOLIDAY_NEW = {"zh": "c", "tw": "t", "yue": "g", "en": "w", "ja": "j", "ko": "k", "vi": "v"}

HOLIDAY_BOARDS = (
    *(Board(f"hot-{lang}", _holiday("top", lt)) for lang, lt in _HOLIDAY_HOT.items()),
    *(Board(f"newrank-{lang}", _holiday("top", lt)) for lang, lt in _HOLIDAY_NEWRANK.items()),
    *(Board(f"new-{lang}", _holiday("new", lt), ranked=False) for lang, lt in _HOLIDAY_NEW.items()),
)


# -- 錢櫃 --------------------------------------------------------------------


def _cashbox_bill(t: str, langs: str, lang: str) -> Callable[[Http], BoardResult]:
    # t=1 新歌排行、t=2 點播總排行；langs 一包回好幾個語別，同一次更新只打一次
    def fetch(http: Http) -> BoardResult:
        text = http.post_json(
            CASHBOX_ASHX, [{"m": "bl", "t": t, "lang": langs}], CASHBOX_REFERER
        )
        return _only(lang, parse_cashbox(text)), cashbox_period(text)

    return fetch


def _cashbox_new(lang: str) -> Callable[[Http], BoardResult]:
    # 新歌快報：先拿期別清單（最新在前），再拿最新那一期的國台語新歌
    def fetch(http: Http) -> BoardResult:
        dates = parse_cashbox_dates(
            http.post_json(CASHBOX_ASHX, [{"m": "sn5"}], CASHBOX_REFERER)
        )
        if not dates:
            return [], ""
        text = http.post_json(
            CASHBOX_ASHX, [{"m": "sn", "lang": "01,02", "date": dates[0]}], CASHBOX_REFERER
        )
        return _renumber(_only(lang, parse_cashbox(text))), dates[0]

    return fetch


CASHBOX_BOARDS = (
    *(Board(f"hot-{lang}", _cashbox_bill("2", "01,02", lang)) for lang in ("zh", "tw")),
    *(Board(f"hot-{lang}", _cashbox_bill("2", "03,04,05", lang)) for lang in ("yue", "ja", "en")),
    *(Board(f"newrank-{lang}", _cashbox_bill("1", "01,02", lang)) for lang in ("zh", "tw")),
    *(Board(f"new-{lang}", _cashbox_new(lang), ranked=False) for lang in ("zh", "tw")),
)


# -- 銀櫃 --------------------------------------------------------------------


def _silverbox(rank: int, lang: str | None = None) -> Callable[[Http], BoardResult]:
    # 只取第一頁（國語 500 / 台語 244 筆）—— 站台每頁名次都從 1 重算，第一頁也遠遠夠用。
    def fetch(http: Http) -> BoardResult:
        songs = parse_silverbox(http.get(SILVERBOX_RANK.format(rank)))
        if lang:
            songs = _renumber(_only(lang, songs))
        return songs, ""

    return fetch


SILVERBOX_BOARDS = (
    Board("hot-zh", _silverbox(3)),
    Board("hot-tw", _silverbox(4)),
    Board("all-all", _silverbox(2)),
    # 新進歌曲（本月新歌）一頁混國台語，依語別拆兩份
    Board("new-zh", _silverbox(1, "zh"), ranked=False),
    Board("new-tw", _silverbox(1, "tw"), ranked=False),
)


# -- 賓士 --------------------------------------------------------------------


def _benz_rank(query: str) -> Callable[[Http], BoardResult]:
    def fetch(http: Http) -> BoardResult:
        songs, _, _ = parse_benz(http.get(f"{BENZ_SONG}?{query}"))
        return songs, ""

    return fetch


def _benz_new(lang: str) -> Callable[[Http], BoardResult]:
    # 新歌快報：最新一期，跟著分頁抓完（每頁 20 首，一期約 3 頁），再依語言欄拆開
    def fetch(http: Http) -> BoardResult:
        first = http.get(f"{BENZ_SONG}?act=query&type=new")
        songs, max_page, date = parse_benz(first)
        stamp = _first(first, r'<option value="(\d+)"[^>]*selected')
        for page in range(2, min(max_page, PAGE_CAP) + 1):
            query = f"act=query&type=new&page={page}"
            if stamp:
                query += f"&rls_date={stamp}"
            more, _, _ = parse_benz(http.get(f"{BENZ_SONG}?{query}"))
            if not more:
                break
            songs.extend(more)
        return _renumber(_only(lang, songs)), date

    return fetch


BENZ_BOARDS = (
    Board("hot-zh", _benz_rank("act=ranking&lang=1")),
    Board("hot-tw", _benz_rank("act=ranking&lang=2")),
    Board("newrank-zh", _benz_rank("act=ranking&lang=1&type=new")),
    Board("newrank-tw", _benz_rank("act=ranking&lang=2&type=new")),
    Board("new-zh", _benz_new("zh"), ranked=False),
    Board("new-tw", _benz_new("tw"), ranked=False),
)


SOURCES: dict[str, Source] = {
    s.key: s
    for s in (
        Source("holiday", "好樂迪", HOLIDAY_REFERER, HOLIDAY_BOARDS),
        Source("cashbox", "錢櫃", CASHBOX_REFERER, CASHBOX_BOARDS),
        Source("silverbox", "銀櫃", "https://www.silverbox.com.tw/rank/2", SILVERBOX_BOARDS),
        Source("benz", "賓士", f"{BENZ_SONG}?act=ranking", BENZ_BOARDS),
    )
}


def _board_meta(board: Board) -> dict[str, Any]:
    return {
        "key": board.key,
        "group": board.group,
        "group_label": GROUP_LABELS.get(board.group, board.group),
        "lang": board.lang,
        "label": LANG_LABELS.get(board.lang, board.lang),
        "ranked": board.ranked,
    }


def index() -> list[dict[str, Any]]:
    return [
        {
            "key": s.key,
            "label": s.label,
            "page": s.page,
            "boards": [_board_meta(b) for b in s.boards],
        }
        for s in SOURCES.values()
    ]


# ---------------------------------------------------------------------------
# 快取（週級，每份 board 各自計時）
# ---------------------------------------------------------------------------


def _path(key: str) -> Path:
    return config.CHARTS_DIR / f"{key}.json"


def _load(key: str) -> dict[str, dict[str, Any]]:
    """{board_key: {songs, period, fetched_at, failed_at, error}}；沒有快取回 {}。"""
    try:
        data = json.loads(_path(key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    boards = data.get("boards")
    if isinstance(boards, dict):
        return {k: v for k, v in boards.items() if isinstance(v, dict)}
    # 上一版格式：{"fetched_at", "charts": {"zh": [...], "tw": [...]}} = 點播排行國/台語
    old = data.get("charts")
    if isinstance(old, dict):
        fetched_at = float(data.get("fetched_at") or 0)
        return {
            f"hot-{lang}": {"songs": songs, "fetched_at": fetched_at, "failed_at": 0}
            for lang, songs in old.items()
            if lang in ("zh", "tw") and isinstance(songs, list)
        }
    return {}  # 更舊的格式（單一 songs 清單）→ 當作沒有快取


def _save(key: str, boards: dict[str, dict[str, Any]]) -> None:
    try:
        config.CHARTS_DIR.mkdir(parents=True, exist_ok=True)
        _path(key).write_text(
            json.dumps({"version": 2, "boards": boards}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass  # 快取寫不下只代表下次要重抓，不是錯誤


def _due(entry: dict[str, Any] | None, now: float) -> bool:
    """這份 board 該去打站台了嗎？（過期，且不在失敗冷卻中）"""
    if not entry:
        entry = {}
    if now - float(entry.get("fetched_at") or 0) < CHART_TTL_S:
        return False
    return now - float(entry.get("failed_at") or 0) >= CHART_RETRY_S


def _refresh(source: Source, boards: list[Board]) -> dict[str, BoardResult | Exception]:
    """在 worker thread 裡依序抓這些 board；單一 board 失敗不影響其他。"""
    http = Http()
    out: dict[str, BoardResult | Exception] = {}
    for board in boards:
        try:
            songs, period = board.fetch(http)
            need = MIN_SONGS if board.ranked else 1
            if len(songs) < need:
                raise RuntimeError(f"只有 {len(songs)} 筆（<{need}），站台可能改版了")
            out[board.key] = (songs, period)
        except Exception as exc:  # noqa: BLE001 — fail-soft：站台掛掉不能影響開唱
            out[board.key] = exc
    return out


def _payload(
    source: Source, cache: dict[str, dict[str, Any]], error: str | None = None
) -> dict[str, Any]:
    now = time.time()
    boards = []
    for board in source.boards:
        entry = cache.get(board.key) or {}
        songs = entry.get("songs") or []
        if not songs:
            continue  # 從來沒抓成功過的 board 不列出來（例如站台根本沒這個語別的資料）
        fetched_at = float(entry.get("fetched_at") or 0)
        boards.append(
            {
                **_board_meta(board),
                "period": entry.get("period") or "",
                "fetched_at": fetched_at,
                "stale": now - fetched_at >= CHART_TTL_S,
                "songs": songs,
            }
        )
    return {
        "source": source.key,
        "label": source.label,
        "page": source.page,
        "fetched_at": max((b["fetched_at"] for b in boards), default=0),
        # 有任何一份 board 是過期資料（站台抓不到）就標示
        "stale": any(b["stale"] for b in boards),
        # 預設行為就是回快取；只有真的去打站台失敗時才會帶 error
        "error": error,
        "boards": boards,
    }


_locks: dict[str, asyncio.Lock] = {}


async def get_chart(key: str) -> dict[str, Any]:
    """回一家站台的所有 board；過期的才重抓，抓失敗回舊資料。"""
    source = SOURCES.get(key)
    if source is None:
        raise KeyError(key)

    cache = await asyncio.to_thread(_load, key)
    if not any(_due(cache.get(b.key), time.time()) for b in source.boards):
        return _payload(source, cache)

    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        # 等鎖期間可能剛被另一支手機抓過 → 重查一次快取
        cache = await asyncio.to_thread(_load, key)
        now = time.time()
        due = [b for b in source.boards if _due(cache.get(b.key), now)]
        if not due:
            return _payload(source, cache)

        results = await asyncio.to_thread(_refresh, source, due)
        now = time.time()
        failed: list[str] = []  # 這次失敗、且之前有資料的（畫面要提示「顯示上次的榜單」）
        broken: list[str] = []  # 這次失敗的全部（全軍覆沒時的錯誤訊息）
        for board in due:
            result = results[board.key]
            entry = dict(cache.get(board.key) or {})
            if isinstance(result, Exception):
                entry["failed_at"] = now
                entry["error"] = str(result)
                meta = _board_meta(board)
                line = f"{meta['group_label']}{meta['label']}：{result}"
                broken.append(line)
                if entry.get("songs"):
                    failed.append(line)
            else:
                songs, period = result
                entry.update(
                    songs=songs, period=period, fetched_at=now, failed_at=0, error=None
                )
            cache[board.key] = entry

        if not any((cache.get(b.key) or {}).get("songs") for b in source.boards):
            # 一份能看的都沒有 → 不寫空快取（下次直接重試），清楚報錯
            raise RuntimeError(f"{source.label} 榜單抓取失敗：" + "；".join(broken))
        await asyncio.to_thread(_save, key, cache)
        if broken:
            log.warning("chart %s: %s", key, "；".join(broken))
        # 只有「上次就有、這次沒更新到」的才提示；從沒抓到過的分類只是不列出
        error = f"{source.label} 榜單更新失敗：" + "；".join(failed) if failed else None
        return _payload(source, cache, error=error)
