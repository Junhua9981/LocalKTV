"""Chart scraper tests — offline parsers + per-board cache/TTL/back-off logic.

Run:  .venv/Scripts/python server/plugins/ktv_charts/tests/charts_test.py
Live: KTV_LIVE_CHARTS=1 adds one gentle crawl of every board of every site
      (about 50 requests in total, run it by hand — not on every test run).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve()
sys.path[:0] = [str(HERE.parents[3]), str(HERE.parents[2])]  # server/ (ktv) + server/plugins/ (ktv_charts)

from ktv import config
from ktv_charts import charts

CACHE_DIR = config.ROOT / "temp" / "charts_test"


def ok(condition: bool, label: str) -> None:
    print(f"  [{'OK ' if condition else 'FAIL'}] {label}")
    if not condition:
        raise SystemExit(1)


def get(key: str) -> dict[str, Any]:
    """每次單獨跑一個 event loop，結束後清掉 loop 綁定的 lock。"""
    try:
        return asyncio.run(charts.get_chart(key))
    finally:
        charts._locks.clear()


# ---------------------------------------------------------------------------
# 解析器（離線、決定性）
# ---------------------------------------------------------------------------


def holiday_samples() -> None:
    print("1. 好樂迪：URI-encoded 欄位 + Page 的 MaxPage + 統計期間")
    payload = [
        {
            "DataList": [
                {
                    "thisweek": "1",
                    "lastweek": "%E2%80%93",
                    "weeks": "%E6%96%B0",
                    "id": "02657",
                    "songname": urllib.parse.quote("甲乙丙丁"),
                    "singer": urllib.parse.quote("李佳薇"),
                },
                {
                    "thisweek": "2",
                    "id": "21644",
                    "songname": urllib.parse.quote("不愛就不愛"),
                    "singer": urllib.parse.quote("艾薇"),
                },
            ],
            "Page": "[{'MaxPage': 2, 'ThisPage': 1, 'PreviousPage': 1, 'NextPage': 2}]",
            "Ok": "1",
            "sdate": "2026%2F10%2F06",
            "edate": "2026%2F10%2F12",
        }
    ]
    songs, max_page, period = charts.parse_holiday_page(json.dumps(payload, ensure_ascii=False))
    ok(max_page == 2, f"MaxPage 從 Python-repr 字串取出 = {max_page}")
    ok(len(songs) == 2, f"2 筆 = {len(songs)}")
    ok(
        songs[0]["title"] == "甲乙丙丁" and songs[0]["artist"] == "李佳薇",
        f"已 unquote = {songs[0]['title']} / {songs[0]['artist']}",
    )
    ok(songs[0]["rank"] == 1 and songs[0]["no"] == "02657", f"名次/曲號 = {songs[0]}")
    ok(songs[1]["rank"] == 2, f"第二筆名次 = {songs[1]['rank']}")
    ok(period == "2026/10/06 – 2026/10/12", f"統計期間 = {period!r}")

    # 新進歌曲沒有 thisweek → 退回列表位置，不能出現 #0；也沒有期間
    broken = [{"DataList": [{"lanype": "1", "songname": "x", "singer": "y"}], "Ok": "1"}]
    songs, _, period = charts.parse_holiday_page(json.dumps(broken, ensure_ascii=False))
    ok(songs[0]["rank"] == 1, f"沒有名次退回 fallback = {songs[0]['rank']}")
    ok(period == "", "沒有期間就是空字串")


def cashbox_samples() -> None:
    print("2. 錢櫃：語別名稱、錯誤回包略過、統計期間、新歌快報期別")
    rows = [
        {"Result": "1", "Msg": "資料不齊全！"},  # 錯誤回包（沒有 SongName）
        {
            "Result": "0",
            "LangCode": "01",
            "LangName": "國語",
            "SongNo": "02574",
            "SongName": "甲乙丙丁",
            "Singer": "李佳薇",
            "ThisWeekend": "1",
            "StartDate": "2026/10/06",
            "EndDate": "2026/10/12",
        },
        {"Result": "0", "LangCode": "02", "SongNo": "1", "SongName": "堅持", "Singer": "王識賢", "ThisWeekend": "1"},
        # 沒有 LangName 時退回代碼表：03 是粵語、05 是英語（不是英語/日語的舊對照）
        {"Result": "0", "LangCode": "03", "SongNo": "2", "SongName": "海闊天空", "Singer": "BEYOND", "ThisWeekend": "1"},
        {"Result": "0", "LangCode": "05", "SongNo": "3", "SongName": "APT.", "Singer": "ROSÉ", "ThisWeekend": "1"},
    ]
    text = json.dumps(rows, ensure_ascii=False)
    songs = charts.parse_cashbox(text)
    ok(len(songs) == 4, f"錯誤列被過濾，剩 4 筆 = {len(songs)}")
    ok(
        [s["tag"] for s in songs] == ["國語", "台語", "粵語", "英語"],
        f"語別 = {[s['tag'] for s in songs]}",
    )
    ok(all(s["rank"] == 1 for s in songs), "每個語別各自由 1 起算")
    ok([s["title"] for s in charts._only("yue", songs)] == ["海闊天空"], "依語別挑出粵語")
    ok(charts.cashbox_period(text) == "2026/10/06 – 2026/10/12", "統計期間取第一筆有歌名的列")

    dates = charts.parse_cashbox_dates(
        json.dumps([{"Result": "0", "InDate": "2026/10/14"}, {"InDate": "2026/10/07"}, {"InDate": ""}])
    )
    ok(dates == ["2026/10/14", "2026/10/07"], f"新歌快報期別 = {dates}")
    empty = charts.parse_cashbox(json.dumps([{"Result": "0", "Msg": "", "SongNo": ""}]))
    ok(empty == [], "空回包（只有 SongNo:''）= 0 筆")


def silverbox_samples() -> None:
    print("3. 銀櫃：註解裡的曲號不可採用、重複歌手去重、語別代碼")
    html = """
    <ul class="songList">
      <li class="songItem">
        <div class="rank"><span>1</span></div>
        <div class="songBox">
          <div class="songTitle">為你重蹈覆轍</div>
          <div class="singer">黃X</div>
          <!--<div class="songNumber">000000</div>-->
          <div class="songNumber">41240</div>
        </div>
        <div class="singer">黃X</div>
        <div class="language"><span>C0</span></div>
        <div class="songNumber">41240</div>
      </li>
      <li class="songItem">
        <div class="rank"><span>2</span></div>
        <div class="songBox">
          <div class="songTitle">縫</div>
        </div>
        <div class="singer">A</div>
        <div class="singer">B</div>
        <div class="language"><span>T4</span></div>
        <div class="songNumber">001429</div>
      </li>
      <li class="songItem">
        <div class="rank"><span>3</span></div>
        <div class="songTitle">Gee</div>
        <div class="language"><span>韓語</span></div>
      </li>
    </ul>
    """
    songs = charts.parse_silverbox(html)
    ok(len(songs) == 3, f"3 筆 = {len(songs)}")
    ok(songs[0]["no"] == "41240", f"取到正式節點的曲號（不是註解的 000000）= {songs[0]['no']}")
    ok(songs[0]["artist"] == "黃X", f"巢狀/外層重複歌手已去重 = {songs[0]['artist']!r}")
    ok(songs[1]["artist"] == "A、B", f"多位歌手保留 = {songs[1]['artist']!r}")
    ok(
        [s["tag"] for s in songs] == ["國語", "台語", "韓語"],
        f"C*=國語、T*=台語、文字照用 = {[s['tag'] for s in songs]}",
    )

    # 站台在清單尾端塞了空白模板列（songTitle/singer 全空）→ 要略過
    padded = html.replace(
        "</ul>",
        '<li class="songItem"><div class="songBox"><div class="songTitle"></div>'
        "</div></li></ul>",
    )
    ok(len(charts.parse_silverbox(padded)) == 3, "空白模板列被略過")

    bare = charts.parse_silverbox(
        '<ul class="songList"><li class="songItem"><div class="songTitle">x</div></li></ul>'
    )
    ok(bare[0]["rank"] == 1, f"缺名次退回 fallback = {bare[0]['rank']}")


def benz_samples() -> None:
    print("4. 賓士：data-tit 欄位、分頁、發行日期")
    rank_html = """
    <table><thead><tr><th>名次</th><th>歌曲編號</th><th>歌曲名稱</th><th>歌手</th></tr></thead>
    <tbody><tr><td class="text-center col-rank" data-tit="名次">1</td>
    <td class="text-center col-number" data-tit="歌曲編號"> <span class="js-copy">154024</span></td>
    <td class="col-singer" data-tit="歌曲名稱">幸福在歌唱</td><td data-tit="歌手">A-Lin</td></tr>
    <tr><td data-tit="名次">2</td><td data-tit="歌曲名稱"></td><td data-tit="歌手">空列</td></tr>
    </tbody></table>
    """
    songs, pages, date = charts.parse_benz(rank_html)
    ok(len(songs) == 1, f"沒有歌名的列被略過 = {len(songs)}")
    ok(
        songs[0] == {"rank": 1, "title": "幸福在歌唱", "artist": "A-Lin", "no": "154024", "tag": ""},
        f"欄位 = {songs[0]}",
    )
    ok(pages == 1 and date == "", "排行頁沒有分頁與日期")

    query_html = """
    <select name="rls_date"><option value="1791388800" selected="selected">2026-10-08</option>
    <option value="1790870400">2026-10-02</option></select>
    <table><tbody><tr><td data-tit="歌曲編號"><span>154132</span></td>
    <td data-tit="歌曲名稱">像煙火愛過</td><td data-tit="歌手">單依純</td><td data-tit="語言">國語</td></tr>
    <tr><td data-tit="歌曲編號">232229</td><td data-tit="歌曲名稱">莎浪嘿</td>
    <td data-tit="歌手">蕭玉芬</td><td data-tit="語言">台語</td></tr></tbody></table>
    <a href="song.php?act=query&amp;page=2&amp;rls_date=1791388800&amp;type=new">2</a>
    <a href="song.php?act=query&amp;page=3&amp;rls_date=1791388800&amp;type=new">3</a>
    """
    songs, pages, date = charts.parse_benz(query_html)
    ok([s["tag"] for s in songs] == ["國語", "台語"], "新歌快報的語言欄 → tag")
    ok(songs[1]["rank"] == 2, "沒有名次欄 → 列表位置")
    ok(pages == 3, f"最大頁數 = {pages}")
    ok(date == "2026-10-08", f"目前這一期 = {date!r}")

    # 分頁抓取：第 2 頁要帶同一期的 rls_date，拆語別後重新編號
    seen: list[str] = []

    class FakeHttp(charts.Http):
        def get(self, url: str, referer: str | None = None) -> str:
            seen.append(url)
            if "page=" in url:
                return query_html.replace("像煙火愛過", f"第{len(seen)}頁的歌")
            return query_html

    songs, period = charts._benz_new("zh")(FakeHttp())
    ok(len(seen) == 3, f"一期 3 頁都抓 = {len(seen)} 次")
    ok("rls_date=1791388800" in seen[1], "翻頁帶同一期的 rls_date")
    ok([s["rank"] for s in songs] == [1, 2, 3] and period == "2026-10-08", "國語 3 首、重新編號")


# ---------------------------------------------------------------------------
# 快取 / TTL / 退避（每份 board 各自計時）
# ---------------------------------------------------------------------------


def _songs(n: int = charts.MIN_SONGS, prefix: str = "歌") -> list[dict[str, Any]]:
    return [charts._song(i, f"{prefix}{i}", "人", str(i)) for i in range(1, n + 1)]


def _fake_source(key: str, fetchers: dict[str, Callable[[charts.Http], charts.BoardResult]]):
    return charts.Source(
        key, "測試站", "", tuple(charts.Board(k, f) for k, f in fetchers.items())
    )


def _age(key: str, board: str, **fields: float) -> None:
    """把快取檔裡某份 board 的時間戳改掉（模擬過期 / 冷卻結束）。"""
    path = CACHE_DIR / f"{key}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["boards"][board].update(fields)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def cache_tests() -> None:
    print("5. 快取：新鮮不重抓、過期才重抓、單份失敗不拖累其他、一小時退避")
    saved_dir = config.CHARTS_DIR
    saved = dict(charts.SOURCES)
    config.CHARTS_DIR = CACHE_DIR
    try:
        shutil.rmtree(CACHE_DIR, ignore_errors=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        charts._locks.clear()

        calls = {"hot-zh": 0, "new-zh": 0}
        alive = {"hot-zh": True, "new-zh": True}

        def make(board: str) -> Callable[[charts.Http], charts.BoardResult]:
            def fetch(http: charts.Http) -> charts.BoardResult:
                calls[board] += 1
                if not alive[board]:
                    raise OSError("site down")
                return _songs(prefix=board), "2026/10/06 – 2026/10/12"

            return fetch

        charts.SOURCES["t"] = _fake_source("t", {"hot-zh": make("hot-zh"), "new-zh": make("new-zh")})

        first = get("t")
        ok(calls == {"hot-zh": 1, "new-zh": 1}, f"第一次每份 board 各抓一次 = {calls}")
        ok(first["error"] is None and first["stale"] is False, "乾淨、不 stale")
        ok([b["key"] for b in first["boards"]] == ["hot-zh", "new-zh"], "board 順序 = 定義順序")
        hot = first["boards"][0]
        ok(
            hot["group_label"] == "點播排行" and hot["label"] == "國語" and hot["ranked"] is True,
            f"board 標示 = {hot['group_label']} {hot['label']}",
        )
        ok(hot["period"] == "2026/10/06 – 2026/10/12", "統計期間帶出來")

        get("t")
        ok(calls == {"hot-zh": 1, "new-zh": 1}, f"新鮮快取不重抓 = {calls}")

        # 只有 hot-zh 過期 → 只重抓那一份
        _age("t", "hot-zh", fetched_at=time.time() - charts.CHART_TTL_S - 60)
        get("t")
        ok(calls == {"hot-zh": 2, "new-zh": 1}, f"只重抓過期的那份 = {calls}")

        # hot-zh 過期且站台掛掉 → 回舊資料 + error，一小時內不再打；new-zh 不受影響
        alive["hot-zh"] = False
        _age("t", "hot-zh", fetched_at=time.time() - charts.CHART_TTL_S - 60)
        stale = get("t")
        ok(calls["hot-zh"] == 3, f"過期後嘗試重抓（這次失敗）= {calls['hot-zh']} 次")
        boards = {b["key"]: b for b in stale["boards"]}
        ok(len(boards["hot-zh"]["songs"]) == charts.MIN_SONGS, "站台掛掉還是回舊榜單，不會空白")
        ok(boards["hot-zh"]["stale"] is True and stale["stale"] is True, "那份標 stale")
        ok(boards["new-zh"]["stale"] is False, "其他 board 不受影響")
        ok("點播排行國語" in (stale["error"] or ""), f"error 指出哪一份 = {stale['error']!r}")

        get("t")
        ok(calls["hot-zh"] == 3, f"退避一小時內不再打站台 = {calls['hot-zh']} 次")

        # 冷卻結束 → 再試一次
        _age("t", "hot-zh", failed_at=time.time() - charts.CHART_RETRY_S - 60)
        alive["hot-zh"] = True
        back = get("t")
        ok(calls["hot-zh"] == 4 and back["error"] is None and not back["stale"], "冷卻後重試成功")

        # 筆數太少（站台改版）= 失敗；從沒成功過的 board 不列出、也不吵
        charts.SOURCES["t2"] = _fake_source(
            "t2",
            {
                "hot-zh": lambda http: (_songs(), ""),
                "hot-ja": lambda http: (_songs(2), ""),
            },
        )
        partial = get("t2")
        ok([b["key"] for b in partial["boards"]] == ["hot-zh"], "不到 MIN_SONGS 的 board 不列出")
        ok(partial["error"] is None, "從沒抓到過的分類不算錯誤（只記 log）")

        # 新進歌曲一期可能只有幾首 → 只要有 1 首就算數；0 首才算失敗
        charts.SOURCES["t5"] = charts.Source(
            "t5",
            "測試站",
            "",
            (
                charts.Board("new-tw", lambda http: (_songs(3), ""), ranked=False),
                charts.Board("new-ja", lambda http: ([], ""), ranked=False),
            ),
        )
        few = get("t5")
        ok([b["key"] for b in few["boards"]] == ["new-tw"], "新進歌曲 3 首照樣列出、0 首不列")

        # 上一版快取格式 {"charts": {"zh": [...], "tw": [...]}} → 沿用成 hot-zh / hot-tw
        (CACHE_DIR / "t3.json").write_text(
            json.dumps(
                {"fetched_at": time.time(), "failed_at": 0, "charts": {"zh": _songs(), "tw": _songs()}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        n3 = {"n": 0}

        def count(http: charts.Http) -> charts.BoardResult:
            n3["n"] += 1
            return _songs(), ""

        charts.SOURCES["t3"] = _fake_source("t3", {"hot-zh": count, "hot-tw": count, "new-zh": count})
        migrated = get("t3")
        ok(n3["n"] == 1, f"舊快取的國/台語點播沿用，只抓新增的分類 = {n3['n']} 次")
        ok([b["key"] for b in migrated["boards"]] == ["hot-zh", "hot-tw", "new-zh"], "三份都在")

        # 更舊的格式（單一 songs 清單）→ 不認得，全部重抓
        (CACHE_DIR / "t3.json").write_text(
            json.dumps({"fetched_at": time.time(), "songs": [{"rank": 1}]}), encoding="utf-8"
        )
        get("t3")
        ok(n3["n"] == 4, f"更舊格式不認得、全部重抓 = {n3['n'] - 1} 次")

        # 完全沒有快取 + 全部失敗 → 報錯，不寫空快取
        def dead(http: charts.Http) -> charts.BoardResult:
            raise OSError("site down")

        charts.SOURCES["t4"] = _fake_source("t4", {"hot-zh": dead, "hot-tw": dead})
        try:
            get("t4")
            ok(False, "無快取且抓取失敗必須報錯")
        except RuntimeError as exc:
            ok("site down" in str(exc), f"無快取失敗會報錯 — {exc}")
        ok(not (CACHE_DIR / "t4.json").exists(), "失敗時不寫空快取")
    finally:
        config.CHARTS_DIR = saved_dir
        charts.SOURCES.clear()
        charts.SOURCES.update(saved)
        charts._locks.clear()


def single_flight_tests() -> None:
    print("6. single-flight（同時兩支手機只打一次）+ 同一次更新的相同請求只打一次 + 未知來源")
    saved_dir = config.CHARTS_DIR
    saved = dict(charts.SOURCES)
    config.CHARTS_DIR = CACHE_DIR
    try:
        shutil.rmtree(CACHE_DIR, ignore_errors=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        charts._locks.clear()

        hits: list[str] = []

        def fake_http(url: str, *, body: bytes | None = None, referer: str | None = None) -> str:
            hits.append(url)
            time.sleep(0.1)
            return "payload"

        def shared(http: charts.Http) -> charts.BoardResult:
            assert http.get("https://example.invalid/all") == "payload"
            return _songs(), ""

        saved_http = charts._http
        charts._http = fake_http
        charts.SOURCES["t"] = _fake_source("t", {"hot-zh": shared, "hot-tw": shared})

        async def both() -> tuple[dict[str, Any], dict[str, Any]]:
            return await asyncio.gather(charts.get_chart("t"), charts.get_chart("t"))

        try:
            a, b = asyncio.run(both())
        finally:
            charts._locks.clear()
            charts._http = saved_http

        ok(len(hits) == 1, f"兩支手機、兩份 board 共用一個請求 → 只打一次 = {len(hits)} 次")
        ok(all(len(p["boards"]) == 2 for p in (a, b)), "兩邊都拿到兩份 board")

        try:
            get("nope")
            ok(False, "未知來源必須 KeyError")
        except KeyError:
            ok(True, "未知來源 KeyError")
    finally:
        config.CHARTS_DIR = saved_dir
        charts.SOURCES.clear()
        charts.SOURCES.update(saved)
        charts._locks.clear()


def index_tests() -> None:
    print("7. 來源清單")
    index = charts.index()
    keys = [s["key"] for s in index]
    ok(keys == ["holiday", "cashbox", "silverbox", "benz"], f"四個來源 = {keys}")
    ok(all(s["label"] and s["page"].startswith("http") for s in index), "label/page 齊全")
    for s in index:
        board_keys = [b["key"] for b in s["boards"]]
        ok(len(board_keys) == len(set(board_keys)), f"{s['label']}: board key 不重複（{len(board_keys)} 份）")
        ok(
            all(b["group"] in charts.GROUP_LABELS and b["lang"] in charts.LANG_LABELS for b in s["boards"]),
            f"{s['label']}: 分類/語別都有中文名稱",
        )
    ok(index[0]["boards"][0]["key"] == "hot-zh", "預設第一份是好樂迪點播排行國語")


def live_tests() -> None:
    print("8. LIVE — 真的爬四家所有分類（KTV_LIVE_CHARTS=1）")
    saved_dir = config.CHARTS_DIR
    config.CHARTS_DIR = CACHE_DIR
    try:
        shutil.rmtree(CACHE_DIR, ignore_errors=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        missing: list[str] = []
        for source in charts.SOURCES.values():
            chart = get(source.key)
            got = {b["key"]: b for b in chart["boards"]}
            for board in source.boards:
                entry = got.get(board.key)
                if not entry:
                    missing.append(f"{source.label}/{board.key}")
                    print(f"  [MISS] {source.label} {board.key}：沒抓到（看 log）")
                    continue
                sample = entry["songs"][0]
                print(
                    f"  [OK ] {source.label} {entry['group_label']}·{entry['label']}: "
                    f"{len(entry['songs'])} 筆 {entry['period']} — "
                    f"{sample['rank']}. {sample['title']} / {sample['artist']}"
                )
        ok(not missing, f"所有分類都抓到（缺：{missing}）")
        # 第二次必須是快取（不打站台）—— 用檔案時間驗證
        stamp = (CACHE_DIR / "holiday.json").stat().st_mtime_ns
        get("holiday")
        ok(
            (CACHE_DIR / "holiday.json").stat().st_mtime_ns == stamp,
            "live 抓過之後再取是快取（快取檔沒被改寫）",
        )
    finally:
        config.CHARTS_DIR = saved_dir
        charts._locks.clear()


def main() -> None:
    holiday_samples()
    cashbox_samples()
    silverbox_samples()
    benz_samples()
    cache_tests()
    single_flight_tests()
    index_tests()
    if os.environ.get("KTV_LIVE_CHARTS") == "1":
        live_tests()
    print("charts_test: ALL PASS")


if __name__ == "__main__":
    main()
