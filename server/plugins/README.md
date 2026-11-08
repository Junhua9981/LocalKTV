# 外掛資料夾

LocalKTV 本身只內建 YouTube（yt-dlp）。曲庫搜尋、取檔、熱門榜和平台封面都可以由
**音源外掛**提供：伺服器啟動時會載入這個資料夾裡的 Python 套件（也可用環境變數
`KTV_PLUGINS_DIR` 指到別的資料夾），呼叫每個套件的 `register(registry)`。
如果你把外掛放在自己的另一個 repo（一個資料夾一個外掛），可以整個 clone 成 `server/plugins-private/`：
這個資料夾存在時會改從那裡載入（不進 git）。

本 repo 內建兩個外掛，`start-karaoke` 開起來就有：

| 外掛 | 提供 |
| --- | --- |
| [`ktv_charts/`](ktv_charts/README.md) | 「熱門榜」分頁：好樂迪、錢櫃、銀櫃、賓士的點播／新歌排行（只讀公開頁面，不需金鑰） |
| [`ktv_ytmusic/`](ktv_ytmusic/README.md) | YouTube Music 曲庫搜尋（錄音室版）＋取檔解析器（需要 `ytmusicapi`，已列在 `server/requirements.txt`） |

不想要哪個就用 `KTV_CHARTS=0`、`KTV_YTM_CATALOG=0`，或用 `KTV_PLUGINS` 只列你要的。
注意：`server/plugins-private/` 存在時只從那裡載入，內建的這兩個不會載入（要的話複製過去）。

這份說明也告訴你怎麼自己寫一個。這個資料夾除了本說明、[`AGENTS.md`](AGENTS.md) 和上面兩個內建外掛以外都不進 git。

> **用 AI 工具寫外掛？** 把 [`AGENTS.md`](AGENTS.md) 交給它，告訴它你想接什麼。
> 它會照那份說明寫在 `server/plugins/` 底下，並用 `server/plugin_check.py` 自己檢查到全部通過。

## 外掛能提供什麼

| 註冊 | 做什麼 | 沒有時 |
| --- | --- | --- |
| `register_catalog(catalog)` | 遙控器「曲庫」搜尋；可選的 `acquire` 自己下載；`/host`「主要音源」 | 曲庫搜尋改問 YouTube |
| `register_resolver(name, resolver)` | **取檔解析器**：給一首歌，找出音訊網址或檔案。可以註冊很多個，依序嘗試 | 只用曲庫的 `acquire`，再退回 YouTube |
| `register_charts(charts)` | 「熱門榜」分頁 | 沒有熱門榜分頁 |
| `register_cover_provider(name, search)` | 封面（排在 iTunes 前面） | 只問 iTunes |
| `register_image_hosts(*hosts)` | 讓遙控器透過伺服器代抓你的封面圖 | — |

取一首歌的音訊時，伺服器依序試：**曲庫的 `acquire`（若有）→ 每個說 `supports()` 的解析器 → YouTube**，
第一個拿到長度對的音訊就停。

## 多個外掛

```text
server/plugins/
├── ktv_sources/       ← 一律先載（舊名，仍然支援）
│   └── __init__.py
├── ktv_charts/        ← 內建：熱門榜
├── ktv_ytmusic/       ← 內建：YouTube Music
├── my_resolver/       ← 其他套件照名稱排序載入
│   └── __init__.py
└── another/
    └── __init__.py
```

- 資料夾名稱要是合法的 Python 名稱（英文、數字、底線），裡面要有 `__init__.py` 和 `register(registry)`。
- `KTV_PLUGINS=my_resolver,another` 可以指定只載哪些、什麼順序。
- **同時只用一個曲庫**：預設用第一個註冊的；每個外掛的曲庫都會留著，管理員可在 `/admin`「音源外掛」改用別的，或選「不用（YouTube 搜尋）」。
- 解析器、封面、圖片主機則是全部外掛的都收，依載入順序排。解析器的順序和開關也能在 `/admin` 調整，
  設定存在 `data/plugin_settings.json`，重開後還在（刪掉這個檔就回到預設）。
- 熱門榜同樣只用第一個註冊的。

啟動紀錄（`journalctl -u localktv` 或終端機）：

```text
sources: no plug-in in …/server/plugins — YouTube only
sources: plug-ins=ktv_sources,my_resolver catalogue=True charts=False resolvers=mine
```

## 沒有外掛時（例如 `KTV_PLUGINS=none`）

- 曲庫搜尋：先列已下載的歌，再問 YouTube（下載原曲音訊，照常找歌詞、做 AI 分離）
- 沒有熱門榜分頁，封面只問 iTunes
- `/host` 的「主要音源」只有「自動」

## 最小的解析器

只想換掉「音訊從哪裡來」，不想管搜尋時，寫一個解析器就好：

```python
# server/plugins/my_resolver/__init__.py
from __future__ import annotations

from pathlib import Path

from ktv.models import Track
from ktv.providers.registry import AudioRef


class MyResolver:
    def supports(self, track: Track) -> bool:
        # 不連網、很快地判斷能不能試這首：例如只處理帶有某平台 id 的曲目
        return bool(track.title)

    def resolve(self, track: Track, directory: Path, quality: str) -> AudioRef | None:
        # 在 worker thread 執行。quality 是 low | high | lossless（KTV_AUDIO_QUALITY）。
        url = my_find_audio_url(track.title, track.artist, track.duration_ms)  # 你自己的實作
        if not url:
            return None                     # 這裡找不到：換下一個解析器
        return AudioRef(url=url, headers={"Referer": "https://example.com/"}, label="mine/320k")


def register(registry) -> None:
    registry.register_resolver("mine", MyResolver())
```

`resolve` 的規則：

- 回傳 `AudioRef(url=…)`：伺服器用 `headers` 下載（上限 400 MB）。
- 或自己下載到 `directory` 裡（例如 `directory / "raw.m4a"`），回傳 `AudioRef(path=…)`；伺服器轉檔後會刪掉它。
- 找不到回 `None`；出錯直接 `raise`（訊息會寫進紀錄），伺服器接著試下一個。
- 伺服器會用 ffmpeg 轉成 `source.wav`、用 ffprobe 量長度：跟曲目的 `duration_ms` 差超過 15 秒就當成別的版本丟掉
  （曲目不知道長度時不比）。
- `AudioRef.platform`／`song_id`：音訊實際是哪個平台的哪一首（`wy` 網易雲、`tx` QQ 音樂……），會寫進 manifest，
  歌詞就能用 id 抓那一首的逐字歌詞（目前 `wy`、`tx` 支援，見下面「歌詞會跟著 id 走」）。
- `label`：顯示在紀錄和曲庫管理的取檔來源，例如 `"mine:kg/320k"`。

## 最小的曲庫

```python
# server/plugins/ktv_sources/__init__.py
from __future__ import annotations

from ktv import textnorm
from ktv.models import Track


class MyCatalog:
    def sources(self) -> list[tuple[str, str]]:
        # /host「主要音源」的選項（不含「自動」）；只有一個來源就回 [] 也可以
        return [("mine", "我的音源")]

    def search(self, query: str, limit: int = 10, client: str = "", page: int = 1) -> list[Track]:
        # 在 worker thread 執行。中國平台的索引多半是简体，先轉再查；
        # 回傳前把歌名、歌手轉回台灣繁體（畫面與本地庫一律繁體）。
        hits = my_api_search(textnorm.to_simplified(query), limit, page)  # 你自己的搜尋
        return [
            Track.from_source(
                "mine",                      # track.source
                f"netease_{hit['id']}",      # track.source_id（見下方「歌詞會跟著 id 走」）
                title=textnorm.to_traditional(hit["title"]),
                artist=textnorm.to_traditional(hit["artist"]),
                duration_ms=hit.get("duration_ms", 0),
                cover=hit.get("cover", ""),  # 封面網址，可留空
                meta={"platform": "wy", "song_id": str(hit["id"]), "album": hit.get("album", "")},
            )
            for hit in hits
        ]

    def set_active_source(self, value: str) -> None:
        if value != "auto" and value not in dict(self.sources()):
            raise ValueError(f"unknown audio source: {value}")
        self._active = value

    def active_source(self) -> str:
        return getattr(self, "_active", "auto")

    def backing_off(self, host: str) -> bool:
        # 某個主機正在冷卻（例如連錯幾次）就回 True，封面查詢會跟著避開它
        return False


def register(registry) -> None:
    registry.register_catalog(MyCatalog())
```

曲庫可以另外有 `acquire(track, directory, only_own=False) -> Path`，自己把音訊存成
`directory/source.wav`（要自己轉檔、自己寫 manifest，見下方）。沒有 `acquire` 就交給解析器，通常比較省事。

完整的介面定義在 [`server/ktv/providers/registry.py`](../ktv/providers/registry.py)
（`Catalog`、`Resolver`、`AudioRef`、`Charts`），測試用的假外掛
[`server/fake_catalog.py`](../fake_catalog.py) 和 [`server/registry_test.py`](../registry_test.py) 也可以拿來參考。

## 介面細節

### 曲庫 `register_catalog(catalog)`

| 方法 | 什麼時候呼叫 | 注意 |
| --- | --- | --- |
| `search(query, limit, client, page)` | 遙控器在「曲庫」打字搜尋 | 在 thread 裡跑。`client` 是遙控器代號：同一支送出新搜尋時，你可以丟出 `registry.SearchSuperseded` 放棄舊的那次，省下請求。`page` 從 1 開始（往下捲動載入更多）。 |
| `acquire(track, directory, only_own)`（選填） | 點了你的曲目、要下載音訊時，解析器之前 | 寫 `directory/source.wav`。`only_own=True`（管理員在曲庫管理指定某個版本重抓）時只能用這個 track 本身，不要改找別首。 |
| `sources()` / `set_active_source()` / `active_source()` | `/host`「主要音源」 | 釘選只影響下一次取檔；重啟回 `auto`。 |
| `backing_off(host)` | 查封面前 | 讓封面查詢不要去打你正在冷卻的主機。 |

搜尋結果的 `Track`：

- `id` 由 `Track.from_source(source, source_id)` 組成 `"{source}_{source_id}"`，也是快取資料夾名稱
  （`data/tracks/<id>/`），**同一首歌每次搜尋都要回一樣的 id**，才會命中快取。
- `duration_ms` 不知道可以給 0，下載後伺服器會用 ffprobe 量出來。
- `alternates`：同一首歌在別的平台的 `source_id` 清單，取檔失敗時你可以自己拿來試。
- `cover`：封面網址。圖片主機要用 `registry.register_image_hosts("y.gtimg.cn", ".music.126.net")`
  加進允許清單，遙控器才會透過伺服器代抓。
- `meta`：給解析器用的平台資料（下一節）。

伺服器在 `search` 外面已經做好：已下載的歌排最前面、同歌名＋歌手（繁簡、大小寫、標點都不計）去重。
簡繁轉換請自己呼叫 `ktv.textnorm`：`to_simplified()` 用在送出的查詢，`to_traditional()` 用在拿回來的歌名、歌手。

### `Track.meta`：搜尋和解析器之間的約定

`meta` 是一個 dict，只放字串和數字。它跟著佇列、曲庫（SQLite `tracks.meta`）和曲庫管理的「換音檔」保存，
前端只負責原樣傳回。建議的欄位：

| 欄位 | 意思 |
| --- | --- |
| `platform` | 平台代碼：`wy` 網易雲、`tx` QQ 音樂、`kg` 酷狗、`kw` 酷我、`mg` 咪咕；其他平台自己取短代碼 |
| `song_id` | 該平台的歌曲 id（QQ 用 songmid；咪咕用 copyrightId） |
| `hash` | 酷狗的檔案 hash |
| `media_mid` | QQ 音樂的 media mid（有些取檔方式要它） |
| `copyright_id` | 咪咕的 copyrightId |
| `album`、`album_id` | 專輯名、專輯 id |

解析器要的欄位不只這些也沒關係，自己加；但同一個意思請用上面的名字，別的外掛的解析器才讀得懂你的搜尋結果。

公開版的 [`server/ktv/providers/lyrics_net.py`](../ktv/providers/lyrics_net.py) 為了找歌詞，已經會用關鍵字搜尋
QQ 音樂、網易雲、酷狗並拿到歌曲 id（`_qq_search`、`_ne_search`、`_kg_search`），寫搜尋或解析器時可以參考。

### 歌詞會跟著 id 走（QQ 音樂／網易雲音樂）

LocalKTV 內建的網路歌詞（`server/ktv/providers/lyrics_net.py`）會依序問
**網易雲音樂（YRC 逐字）→ QQ 音樂（QRC 逐字）→ 酷狗 → LRCLIB**。
如果你的曲目本來就對應到這兩個平台的歌，把平台的歌曲 id 交給伺服器，
它就會直接用 id 抓那首歌的逐字歌詞，不用靠歌名搜尋猜版本：

- 解析器：`AudioRef(platform="wy", song_id="1234567", …)`，伺服器會寫進 manifest；或
- `source_id` 寫成 `netease_<網易雲歌曲 id>` 或 `tencent_<QQ 音樂 songmid 或數字 id>`；或
- 曲庫自己的 `acquire`：把實際音訊來自哪一首寫進 `directory/manifest.json`（保留裡面原有的欄位）：

  ```python
  import json

  manifest_path = directory / "manifest.json"
  manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
  manifest.update(
      audio_platform="wy",        # wy = 網易雲、tx = QQ 音樂、"" = 不屬於任何平台（歌詞改用搜尋）
      audio_song_id="1234567",
      audio_duration_ms=269000,   # 實際音檔長度，歌詞搜尋會用它排除別的版本
  )
  manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
  ```

  一定要寫在傳進來的 `directory`：管理員重抓版本時它是暫存資料夾，不是 `data/tracks/<id>/`。

所以做外掛最省事的路線，是**以 QQ 音樂或網易雲音樂的曲庫當搜尋來源**：兩家都有公開的搜尋介面，
回傳的歌曲 id 直接就能拿到逐字歌詞與封面（`y.gtimg.cn`、`music.126.net`）。
音訊要從哪裡來（例如你自己帳號有權播放的內容），由你自己決定、自己負責。

### 熱門榜 `register_charts(charts)`

`charts` 要有兩個方法：

- `index() -> list[dict]`：每個來源一筆
  `{"key", "label", "page", "boards": [{"key", "group", "group_label", "lang", "label", "ranked"}]}`
- `async get_chart(key) -> dict`：
  `{"source", "label", "page", "fetched_at", "stale", "error", "boards": [{…上面的欄位, "period", "fetched_at", "stale", "songs": [{"rank", "title", "artist", "no", "tag"}]}]}`；
  不認得的 key 就 `raise KeyError`。

欄位的意思見 [`web/src/types.ts`](../../web/src/types.ts) 的 `ChartSource`／`Chart`。
榜單只顯示名次、歌名、歌手；點下去仍然走一般搜尋，所以榜單和曲庫可以來自不同地方。
請自己做快取（榜單通常一週到一個月才更新），別讓每次打開分頁都去打對方網站。

### 封面 `register_cover_provider(name, search)`

`search(query) -> list[(title, [artists], image_url)]`，`query` 是「歌名 第一位歌手」。
會排在內建的 iTunes 前面，依註冊順序查。記得同時 `register_image_hosts(...)`。

## 測試與檢查

```bash
python server/plugin_check.py "晴天 周杰倫"                  # 載入、搜尋、每個解析器實際取檔
python server/plugin_check.py "晴天 周杰倫" --lyrics --charts
python server/plugin_check.py --title 晴天 --artist 周杰倫 --duration 269 --only mine
```

- 每一步印 PASS／FAIL 和原因，全部在暫存資料夾裡做，不會動到 `data/`。
- 外掛的設定請自己讀環境變數（可以寫在 `/etc/localktv.env`）；`KTV_AGG=0` 會讓伺服器完全不用外掛的曲庫和解析器
  （曲庫管理手動指定版本除外）。`KTV_AUDIO_QUALITY=low|high|lossless` 是傳給解析器的音質，預設 `high`。
- `server/registry_test.py` 示範了有外掛／沒外掛、解析器鏈、多個外掛的行為。
- 部署到 VPS 時，`deploy/README.md` 的打包指令會把 `server/plugins/` 一起帶上。

## 請有禮貌地使用別人的服務

- 同一個主機的請求要隔開（建議至少幾秒）、連續失敗就冷卻一段時間，不要立即重試。
- 搜尋結果和下載的檔案都要快取，同一首歌不要重複下載。
- 你的外掛用到的內容（音訊、歌詞、封面）版權屬於原權利人；請只使用你有權使用的內容，
  並遵守各平台的使用條款。LocalKTV 不提供、也不散布任何音樂。
