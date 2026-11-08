"""LocalKTV 內建外掛：KTV 熱門榜（好樂迪／錢櫃／銀櫃／賓士）。

只讀各家公開的排行榜頁面，不需要任何金鑰。榜單上的歌只有歌名和歌手，
遙控器點下去時會用目前的曲庫搜尋（例如 ktv_ytmusic，沒有曲庫就是 YouTube）
找到第一首再點播。

設定：KTV_CHARTS=0 關掉（不註冊熱門榜）。快取在 data/charts/，每份榜單 7 天。
"""

from __future__ import annotations

import os


def register(registry) -> None:
    if os.environ.get("KTV_CHARTS", "1") in ("0", "false", "no"):
        return
    from . import charts

    registry.register_charts(charts)
