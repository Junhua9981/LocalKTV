# 給 AI 代理：幫使用者把 LocalKTV 開起來

使用者說「幫我開啟 LocalKTV 的服務」之類的話時，照這份做。目標：在這台電腦上跑起伺服器，
告訴使用者電視（`/display`）和手機點歌要開哪個網址。不要改程式碼。

## 1. 取得程式

還沒有 repo 就 clone：

```bash
git clone https://github.com/Junhua9981/LocalKTV
cd LocalKTV
```

已經有了就 `git pull`。

## 2. 檢查需要的工具（缺什麼就幫使用者裝，裝之前先問）

| 工具 | 版本 | 用途 | 常見裝法 |
| --- | --- | --- | --- |
| Python | 3.10–3.13 | 伺服器 | Windows：`winget install Python.Python.3.12`；macOS：`brew install python@3.12`；Ubuntu：`sudo apt install python3 python3-venv` |
| Node.js | 22 LTS（至少 20.19） | 第一次建置網頁 UI | Windows：`winget install OpenJS.NodeJS.LTS`；macOS：`brew install node`；Ubuntu：NodeSource 或 `nvm` |
| ffmpeg | 任意 | 轉檔、量長度、MV | Windows：`winget install Gyan.FFmpeg`；macOS：`brew install ffmpeg`；Ubuntu：`sudo apt install ffmpeg` |

Windows 用 winget 裝完要開新的終端機，PATH 才會更新。

## 3. 啟動

- Windows：`powershell -NoProfile -ExecutionPolicy Bypass -File start-karaoke.ps1`
- macOS / Linux：`./start-karaoke.sh`

第一次會自己建 `.venv`、裝 Python 套件（含 YouTube Music 用的 `ytmusicapi`）、`npm install` + `npm run build`，
要幾分鐘。伺服器是**長時間執行**的程式：請放在背景或另一個終端機跑，不要等它結束。
看到下面這段就是好了：

```text
KTV ready
Display: http://localhost:8080/display
Join:    http://192.168.x.x:8080
```

8080 被占用就加 `--port 9000`（腳本會把參數轉給 `server/main.py`）。
沒有螢幕的主機加 `--no-browser`（`start-karaoke.sh` 會自動加）。

## 4. 確認

- `curl http://localhost:8080/api/charts` 回 JSON（四家 KTV 榜單索引）＝熱門榜外掛有載入。
- 終端機有 `sources: plug-ins=ktv_charts,ktv_ytmusic` ＝熱門榜和 YouTube Music 都在。
  有 `ytmusicapi not installed` 就跑 `.venv` 裡的 `pip install -r server/requirements.txt` 再重開。

## 5. 告訴使用者

- 這台電腦的瀏覽器開 **`http://localhost:<port>/display`** 當 KTV 螢幕（一定要用 localhost，升降 Key 才能用），接上電視或喇叭。
- 手機連同一個 Wi-Fi，掃螢幕上的 QR（或開 `Join:` 那行網址）點歌。
- 在家裡用預設不需要登入；要放到網路上給別人用，看 [deploy/README.md](deploy/README.md)。

## 選用：AI 人聲分離

沒有也能唱（即時消人聲）。要更乾淨的伴唱：

```bash
.venv/bin/pip install -r server/requirements-ai.txt onnx     # Windows：.venv\Scripts\pip
.venv/bin/python server/fetch_model.py                        # 下載模型到 models/
```

重開服務即可。

## 常見問題

- `npm` 找不到：裝 Node.js 後刪掉 `web/dist`（如果有）再啟動一次。
- 下載歌曲失敗、log 提到 YouTube 要求登入（Sign in to confirm you're not a bot）：這個 IP 被 YouTube 擋了。
  請使用者從瀏覽器匯出 youtube.com 的 cookies.txt（Netscape 格式），設環境變數 `KTV_YT_COOKIES=<檔案路徑>` 再啟動。
- 想關掉熱門榜或 YouTube Music：`KTV_CHARTS=0`、`KTV_YTM_CATALOG=0`（見 `server/plugins/README.md`）。
- 想接其他音源：照 [server/plugins/AGENTS.md](server/plugins/AGENTS.md) 寫外掛。
