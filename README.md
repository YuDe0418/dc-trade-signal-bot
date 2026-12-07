# BTCUSDT 永續 Discord Bot · v1.0.0

監控 Binance USDⓈ-M BTCUSDT 永續，產生「觀察中」與「回踩確認」兩種通知。策略使用已收盤 K 線，依序判斷 1H 方向、15m 流動性掃蕩、5m MSS 與 FVG 回踩。

## Windows 快速開始

需要 Python 3.10 以上。在解壓後含有 `bot.py` 的資料夾開啟 PowerShell。程式使用 Python 標準函式庫。

```powershell
py -3 -m unittest -v
py -3 bot.py monitor --once
```

第一行執行測試，第二行同步一次 Binance 行情並在終端機顯示。要持續預覽可執行 `py -3 bot.py monitor`。

要啟用推播，在 Discord 頻道設定的「整合」建立 Webhook，再在 PowerShell 7.2 以上執行下列命令。網址只設定在目前的 PowerShell 工作階段。

```powershell
$env:DISCORD_WEBHOOK_URL = Read-Host -Prompt "Discord Webhook URL" -MaskInput
py -3 bot.py monitor --send
```

如果使用 Windows PowerShell 5.1，用下列方式設定同一個環境變數，再執行 `py -3 bot.py monitor --send`。

```powershell
$discordWebhook = Read-Host -Prompt "Discord Webhook URL" -AsSecureString
$env:DISCORD_WEBHOOK_URL = [pscredential]::new("discord", $discordWebhook).GetNetworkCredential().Password
```

首次啟動會用前七天 K 線建立策略狀態，之後每 15 秒檢查一次。以 `Ctrl+C` 結束。SQLite 保存 K 線和通知狀態。預設補發上限為 30 分鐘。若 Discord 傳送結果不明，終端機顯示 `uncertain`，可用事件 ID 在頻道核對。程式會暫停重送該則訊息，以免產生重複通知。

## 重播歷史訊號

資料夾 `data` 有 Binance 公開 K 線與兩份可重現的逐筆 CSV。命令列日期使用 UTC，結束日不含。6 月 24–30 日是暖機期。兩個版本各以相同條件重播 7–9 月和 10–11 月。

```powershell
py -3 bot.py replay --input data/btcusdt_5m_2026-06-24_to_11-30.csv.gz --start 2026-07-01 --split 2026-10-01 --end 2026-12-01 --output my_replay.csv
py -3 bot.py replay --input data/btcusdt_5m_2026-06-24_to_11-30.csv.gz --start 2026-07-01 --split 2026-10-01 --end 2026-12-01 --min-fvg-atr 0.2 --output my_replay_fvg.csv
```

下載其他日期可用 `py -3 bot.py download --start YYYY-MM-DD --end YYYY-MM-DD --output btcusdt_5m.csv`。下載器檢查時間順序與缺漏。

## 訊號規則

| 階段 | 多方條件，空方反向 |
| --- | --- |
| 波段高低 | 高點高於左右各兩根的最高價，低點低於左右各兩根的最低價。右側第二根收盤後才可用。 |
| 1H 方向 | 1H 收盤向上穿越已確認的 1H 波段高點。 |
| 15m 掃蕩 | 首次刺穿最新已確認的波段低點，同一根收回低點上方。凍結當時最新的已確認 5m 波段高點。 |
| 5m MSS | 掃蕩後 6 根內，5m 收盤向上穿越凍結的高點。 |
| FVG | MSS 後 3 根內，第三根最低價高於第一根最高價。收盤後發出「觀察中」。 |
| 回踩確認 | FVG 成立後 12 根內，K 線碰到 FVG 且收盤回到上緣之上，發出「回踩確認」。 |
| 失效 | 掃蕩極值被再次碰到、1H 方向反轉、逾期，或有更新的同向有效掃蕩。同一根碰到失效價和 FVG 時，以失效優先。 |

通知和 CSV 同時記錄 MSS 的方向性實體大小與 FVG 寬度，兩者都以事件當下的 5m ATR(14) 表示。ATR 用截至當根收盤的最近 14 筆 True Range 算術平均，MSS 的值若為負，表示突破 K 線實體方向與訊號方向相反。公開參考來源是 [OpenMobius 的 FVG 與 Displacement 實作](https://github.com/MobiusQuant/OpenMobius-skill/blob/6b060a5658c024e5b79d529c1d05bc9bf97f072e/scripts/kb_klines.py#L575-L736)。

## 第一版驗證結果

| 版本與日期（2026） | 觀察中 | 確認 | 先觸及 1R | 先觸及失效價 | 60 分鐘皆未觸及 | 60 分鐘收盤中位數 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 基準 · 7–9 月 | 38 | 20 | 5 | 3 | 12 | −0.11R |
| FVG ≥ 0.2 ATR · 7–9 月 | 34 | 17 | 4 | 1 | 12 | −0.13R |
| 基準 · 10–11 月 | 25 | 9 | 3 | 3 | 3 | +0.16R |
| FVG ≥ 0.2 ATR · 10–11 月 | 23 | 10 | 3 | 4 | 3 | −0.12R |

價格追蹤以訊號後下一根 5m K 線開盤價為基準，1R 是該開盤價與失效價的距離。CSV 記錄後續 12 根 K 線內的最大有利幅度、最大不利幅度、最後收盤變動及首次觸及狀態。同根碰到兩價、且開盤尚未觸及其中之一時，標為 `same_bar`。若資料跨出所屬區間，標為 `outside_period`。這項比較採價格路徑，沒有模擬交易費用、成交或實現損益。

基準的 10–11 月確認樣本有 9 筆，FVG 版本有 10 筆。兩者各有 3 筆先觸及 1R。這段資料尚不足以確立加入門檻有優勢，所以 `0.2 ATR` 是重播選項。前一輪也試過要求 MSS 同方向實體達 `2 ATR`，五個月內剩 10 筆觀察、0 筆確認，正式監控將 MSS 實體強度當作通知欄位。

## 從程式繼續開發

| 檔案 | 用途 |
| --- | --- |
| `strategy.py` | 逐根處理 K 線、聚合時間週期、偵測 SMC／ICT 訊號。 |
| `market.py` | Binance 行情下載、CSV 解析與時間轉換。 |
| `evaluation.py` | 訊號確認後的 60 分鐘價格路徑分析。 |
| `bot.py` | 指令入口、Discord Webhook、SQLite 狀態保存。 |
| `test_bot.py` | 策略、價格追蹤和通知去重測試。 |

後續可加入策略 B 的手畫區間、圖表標記，以及含手續費和滑價的交易回測。第一版的即時通知已用本機預覽與模擬傳送測試，實際 Discord 頻道需配置自己的 Webhook。
