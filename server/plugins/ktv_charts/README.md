# ktv_charts：KTV 熱門榜

遙控器「熱門榜」分頁的資料來源：好樂迪、錢櫃、銀櫃、賓士四家 KTV 的點播排行、新歌排行、新進歌曲，
各分國語、台語、粵語、日語、英語等語別（各家有的分類不同）。

- 只讀各家公開的排行榜頁面，不登入、不需要金鑰、不執行網站的 JS。
- 每份榜單抓到後快取 7 天（`data/charts/<站台>.json`），只在有人打開熱門榜時才去更新；
  抓失敗就繼續顯示舊的，一小時內不再試。
- 榜單只有歌名和歌手。點歌時用目前的曲庫搜尋（裝了 `ktv_ytmusic` 就是 YouTube Music，
  沒有曲庫就是 YouTube）找第一首。
- 網站改版時解析可能失效：該份榜單會停在舊資料，log 會寫原因。

## 設定

| 變數 | 預設 | 意思 |
| --- | --- | --- |
| `KTV_CHARTS` | `1` | `0` = 不提供熱門榜 |

## 測試

```bash
python server/plugins/ktv_charts/tests/charts_test.py                       # 離線測試
KTV_LIVE_CHARTS=1 python server/plugins/ktv_charts/tests/charts_test.py     # 真的去抓一次（約 50 個請求，手動跑就好）
```
