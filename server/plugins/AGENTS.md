# 給 AI 工具的外掛工作說明

你在幫使用者寫 LocalKTV 的**音源外掛**。先讀 [`README.md`](README.md)（同一個資料夾），
介面定義在 [`server/ktv/providers/registry.py`](../ktv/providers/registry.py)。
用使用者的語言跟他溝通；這份說明本身用繁體中文寫，程式碼註解隨意。

## 規則

1. **只在 `server/plugins/<套件名>/` 底下寫東西。** 不要改 `server/ktv/`、`web/` 或測試；
   外掛做不到的事，跟使用者說明需要核心改什麼，由他決定。
2. 套件名用英文小寫加底線（例如 `my_resolver`），裡面要有 `__init__.py` 和 `register(registry)`。
3. 不要把金鑰、帳號、cookie 寫進程式碼：從環境變數或外掛資料夾裡的設定檔讀，
   並在外掛資料夾放一份 `.gitignore`（這個資料夾本來就不進主 repo 的 git）。
4. 新的 Python 套件依賴，先問使用者；寫在外掛自己的 `requirements.txt`，並告訴使用者怎麼裝。
5. 只接使用者有權使用的內容，遵守對方網站的條款與流量禮貌（README 最後一節）。

## 先決定要做哪一種

| 使用者想要 | 做法 |
| --- | --- |
| 「音訊換一個來源」，搜尋照舊 | 只寫一個**解析器**：`supports()` 判斷、`resolve()` 用歌名、歌手、長度去找音訊 |
| 「接某個平台的曲庫」 | **曲庫**（`search` 回傳帶 `meta` 的 `Track`）＋一個讀 `meta` 取檔的**解析器** |
| 「沿用某個播放器的自訂音源腳本」 | **腳本橋接解析器**：見下面「包一個外部腳本」 |
| 熱門榜、封面 | `register_charts`、`register_cover_provider`（README「介面細節」） |

使用者已經有其他外掛時（例如 `ktv_sources`），新外掛用另一個套件名放在旁邊就好：
解析器會接在後面一起試，曲庫只用第一個註冊的。

## 資料約定（一定要遵守）

- `Track.from_source(source, source_id, …)`：`id` 會是 `"{source}_{source_id}"`，**同一首歌每次都要一樣**。
- 歌名、歌手回傳前用 `ktv.textnorm.to_traditional()` 轉台灣繁體；送出的中文查詢用 `to_simplified()`。
- `Track.meta` 用 README 表格的欄位名（`platform`、`song_id`、`hash`、`media_mid`、`copyright_id`、`album`…），
  只放字串和數字。
- `resolve()` 回傳 `registry.AudioRef`：`url`（＋`headers`）或 `path`（下載在 `directory` 裡），
  找不到回 `None`，出錯就 `raise`，訊息寫清楚是哪一步、哪個主機。
- 知道音訊來自網易雲或 QQ 音樂的哪一首，就填 `AudioRef(platform="wy"|"tx", song_id=…)`，歌詞會更準。
- `resolve()` 在 worker thread 跑，可以用同步的 HTTP；每個請求都要有 timeout（建議 15 秒以內），
  整個 `resolve()` 會被伺服器在 `KTV_ACQUIRE_TIMEOUT`（預設 240 秒）後放棄。

## 包一個外部腳本（例如 LX Music 的自訂音源）

有些播放器讓使用者匯入 JavaScript「自訂音源」腳本，腳本負責把「平台＋歌曲 id＋音質」換成音訊網址。
LocalKTV 可以用一個解析器把這種腳本跑起來。以 [LX Music 桌面版](https://github.com/lyswhut/lx-music-desktop)
為例，腳本的執行環境定義在它的原始碼裡，**請直接讀原始碼，不要憑記憶**：

- `src/main/modules/userApi/renderer/preload.js`：腳本看到的全域 `lx` 物件（`request`、`on`、`send`、
  `utils`、`EVENT_NAMES`、`version`、`env`、`currentScriptInfo`）；
- `src/renderer/core/useApp/useInitUserApi.ts`：播放器怎麼呼叫腳本（`action: 'musicUrl'`、`info` 的形狀）；
- `src/common/utils/tools.ts` 的 `toOldMusicInfo`：腳本實際拿到的 `musicInfo` 欄位；
- `src/main/modules/userApi/utils.ts`：腳本開頭註解（`@name` 等）的格式。

建議的結構：

```text
server/plugins/my_script_bridge/
├── __init__.py      解析器：Track → musicInfo，呼叫 host，回 AudioRef(url=…)
├── host.js          Node 程式：載入腳本、提供 lx 環境、用 JSON 一行一筆跟 Python 溝通
└── scripts/         使用者自己放的腳本（.gitignore 掉）
```

- 用 **Node 子程序**（`node host.js`，長駐、stdin/stdout 一行一個 JSON），在 `vm` 沙盒裡跑腳本；
  Node 內建的 `crypto`、`zlib`、`Buffer` 正好對得上腳本會用的工具函式，不用自己重寫。需要使用者裝 Node 18 以上。
- 常見的坑（都要對照原始碼確認）：
    - `lx.request(url, options, callback)` 是 **callback 風格**，callback 是 `(err, resp, body)`，
      回傳值是取消函式；`resp.body` 能解析成 JSON 就是物件。不是 `fetch`、也不回 Promise。
    - 腳本拿到的 `musicInfo` 是**舊格式**（`songmid`、`hash`、`strMediaMid`、`copyrightId`、`interval` 是 `"mm:ss"` 字串…），
      不是新版的 `meta` 巢狀結構。從 `Track.meta` 轉過去。
    - 腳本用 `lx.send(lx.EVENT_NAMES.inited, {sources})` 宣告支援的平台、動作和音質，只能一次；
      用 `lx.on(lx.EVENT_NAMES.request, handler)` 接請求，`handler` 回傳 Promise。
    - 音質名稱是腳本那邊的（例如 `128k`、`320k`、`flac`）：把 LocalKTV 的 `low|high|lossless` 對應過去，
      挑腳本宣告支援的裡面最接近的。
    - 腳本在原播放器是瀏覽器環境：`setTimeout`、`console`、`atob`、`TextEncoder` 等要提供，`require` 不要提供。
    - 每個請求都要 timeout；腳本沒回應、拋錯、回非 http(s) 網址都當失敗。
- 腳本需要的平台 id 從哪來：使用者的曲庫外掛搜尋結果的 `meta`；沒有的話，解析器可以自己用歌名歌手先搜尋平台
  拿 id（參考 `lyrics_net.py` 的 `_qq_search` 等），再比對歌名、歌手、長度挑最像的一首。

## 完成的定義

1. `python server/plugin_check.py "<使用者常唱的一首歌> <歌手>"` 結果 **PASS**；有寫解析器的話，
   再用 `--only <名稱>` 確認那個解析器本身 PASS。至少試三首不同的歌（含一首英文或日文歌）。
2. 同一首歌搜兩次 id 一樣（plugin_check 會檢查）。
3. 失敗時的錯誤訊息看得出原因（哪個主機、什麼狀態碼），不是空白或只有 `Exception`。
4. 沒有金鑰或個人資料寫死在程式碼裡；外掛資料夾有 `.gitignore`。
5. 寫一份簡短的 `server/plugins/<套件名>/README.md`：怎麼安裝依賴、要設哪些環境變數、怎麼檢查。
6. 跟使用者說：重開 LocalKTV 服務後生效；啟動紀錄的 `sources: plug-ins=…` 那行會列出載入了什麼。

做不到 1 的時候，把 `plugin_check.py` 的完整輸出貼給使用者，說明卡在哪一步、你試過什麼。
