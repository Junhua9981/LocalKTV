# ktv_ytmusic：YouTube Music

- **曲庫**：用 YouTube Music 搜尋「歌曲」（多半是唱片公司的錄音室版，長度和平台版本一致，比一般 YouTube 影片乾淨）。
  如果有別的外掛先註冊了曲庫，預設用那個（可在 `/admin`「音源外掛」切換）。
- **解析器**：YouTube Music 曲目直接用 videoId 下載；其他來源的曲目（例如別的外掛拿不到音訊的歌）
  用歌名、歌手、長度在 YouTube Music 找同一首，歌名和歌手都對得上才下載。

## 安裝

一般不用做什麼：`start-karaoke` 會照 `server/requirements.txt` 裝好 `ytmusicapi`（MIT），重開就會載入。
自己管 Python 環境的話：

```bash
pip install -r server/plugins/ktv_ytmusic/requirements.txt
```

沒裝 `ytmusicapi` 時這個外掛會自動略過（log 會寫 `ytmusicapi not installed`）。
下載用 LocalKTV 內建的 yt-dlp，`KTV_YT_COOKIES` 也一樣會帶上（伺服器被 YouTube 擋時需要）。

## 設定（環境變數，都可省略）

| 變數 | 預設 | 意思 |
| --- | --- | --- |
| `KTV_YTM_CATALOG` | `1` | `0` = 不註冊曲庫，只當解析器 |
| `KTV_YTM_FALLBACK` | `1` | `0` = 只處理 YouTube Music 自己的曲目 |
| `KTV_YTM_LANGUAGE` | （不設） | 搜尋結果語言；設 `zh_TW` 會讓歌曲搜尋變空的，別設 |
| `KTV_YTM_LOCATION` | （不設） | 地區 |

和別的解析器外掛一起裝時，順序照資料夾名稱；可用 `KTV_PLUGINS=…` 指定，或在 `/admin` 調整。

## 檢查

```bash
python server/plugins/ktv_ytmusic/tests/ytm_test.py            # 離線測試
python server/plugin_check.py "晴天 周杰倫" --only ytmusic --lyrics
```
