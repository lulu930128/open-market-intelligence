# 台股多策略選股研究草案（Multi-Strategy Screening）

- 文件狀態：**三類首版已完成 source 實作，2026-11-14 15:35 已重啟後端採用，設定與分類 API 通過讀回；自然掃描結果與績效分開驗收。下方原研究比較保留為設計背景，不是已實作能力清單。**
- 研究日期：2026-11-14（Asia/Taipei）
- 適用系統：Open Market Intelligence（OMI）
- 市場：台股 TWSE / TPEX；其他市場不自動套用
- 主要交易週期：中波段約 2–12 週；初始可用 20 / 40 交易日比較
- 本文件性質：公開 GitHub 專案研究、OMI 原始碼靜態對照、策略分類與驗收設計
- **執行邊界：source 階段使用隔離測試；後續依使用者明示要求重啟後端，並確認往後休市日自動續跑、沿用批次與補資料上限。研究流程不包含交易委託。**
- 優先級說明：P0 = 第一階段研究 / 實作候選；P1 = 第二階段擴充。不是策略勝率或收益評級。

## 0. 使用者確認後的首版範圍（2026-11-14）

使用者確認：「三類都做，舊 Mid-Swing 預留」。首版為**左側反轉、異常爆量、區間整理出方向**，不是把原六個模組全數上線。原 C1／Mid-Swing 順勢回檔移出新自動策略入口，保留手動與歷史讀取。

- 左側反轉：前 N 日累積跌幅／漲幅、均線 ATR 偏離及已確認支撐／壓力位置；不套用週線順勢門檻。
- 異常爆量：前 N 日均量不含候選日，先保存事件，再分上攻、下跌、上影受阻、下影收復、方向未明；觀察不強制已突破。
- 區間整理出方向：接受反覆上下洗盤的寬幅區間，並非只接受 Squeeze。固定原區間後追蹤突破、回測、失敗與到期。

三類獨立入選、可重疊，全部參數從研究頁調整並凍結版本。詳細交易結構用各類自己的失效位置與日線目標，再由 F03 檢查分段加權毛 R；不足時保留觀察。預設 R 1.5、爆量 2 倍等是可調研究起點，不是最佳化結果或績效證明。

實際 source owner／保存／相容性／參數與監看語意以 [三類篩選契約](../architecture/MultiStrategyScreening.md) 為準；驗證結果保留於本機執行計畫。以下六模組比較、候選指標與後續回測方案仍為歷史研究提案，不推定首版支援。

## 1. 研究目標與核心決策

### 1.1 要解決的問題

既有 OMI 的台股盤後技術觀察主要以日 / 週線綜合技術評分辨識多空，完整交易提案偏重以近期日線區域進場、較高週期結構停損、兩個較高週期目標。

這套流程能辨識某些方向，但無法充分區分：
1. 左側支撐 / 壓力試單；
2. 異常爆量後的方向選擇；
3. 長時間整理後突破；
4. 趨勢中回檔延續；
5. 假突破後反向交易。

**技術方向評分高，不代表目前位置有足夠風險報酬。** 不應為了保存提案而任意縮小停損或將目標推到沒有證據的遠處。

### 1.2 建議架構

將「指標 → 事件 → 策略 → 交易計畫」清楚拆開：

1. **Canonical Evidence**：官方已完成日 K / 週 K、交易日 / session、價格還原、Corporate Action、量價及技術輸出。
2. **Market Regime（市場狀態）**：趨勢、區間、波動壓縮、高波動；可同時具有背景標籤。
3. **Event Detection（事件）**：異常爆量、突破、跌破、回測、假突破、背離等。
4. **Strategy Setup（策略）**：選股模組依自身必要證據判斷成立條件。
5. **Trade Structure（交易結構）**：候選進場、結構失效與停損、可達目標、毛 / 淨 R、成本與合格性。
6. **Journal / Validation（保存 / 回測）**：保存策略名稱、訊號階段、凍結證據、參數版本與結果。

**同一標的可以符合多種策略，但同一事件不得假裝成多個獨立統計樣本；多個策略共用相同量價證據時不能重複加分。**

## 2. 指標不是策略：技術證據分類

| 指標用途 | 代表方法 | 可以回答 | 無法單獨回答 |
|---|---|---|---|
| 價格與結構 | Swing High / Low、Price Map、Donchian、支撐壓力、Fibonacci | 現價與結構的位置、候選失效區 | 是否一定反轉 |
| 趨勢 / 強度 | MA、EMA、ADX / DMI、Supertrend | 趨勢方向、強度、延續背景 | 好的入場價 |
| 極端 / 衰竭 | RSI、CCI、Williams %R、KD、背離 | 是否過度偏離、動能是否減弱 | 超買 / 超賣後何時轉向 |
| 量價 | RVOL、Volume MA、PVO、OBV、CMF、MFI | 量能異常、價格變化是否獲量能支持 | 真實機構買賣量或因果 |
| 波動 / 收斂 | ATR、Bollinger Bandwidth、Keltner、Squeeze | 是否收斂 / 擴張、正常波幅 | 收斂後必然向上或向下 |
| 相對強弱 | Stock / Index RS、產業 RS | 是否比大盤 / 產業強弱 | 獨立交易觸發 |
| 執行 / 風險 | Tick Rule、流動性、成本、融券、事件 | 交易是否具備執行條件 | 訊號獲利保證 |

注意：RSI、KD、Williams %R 相關性高；Donchian 20 日低點與 20 日支撐有時源自同一組 OHLCV。應標示 method family，避免當成獨立確認。

## 3. 策略總覽：三大類、六個模組

| 代碼 | 策略 | 風格 | 狀態 / 事件 | 初始優先 |
|---|---|---|---|---|
| A1 | Structural Reversal：左側結構反轉 | 左側 | 極端偏離、支撐 / 壓力到位 | P0 |
| A2 | Range Edge：區間邊緣交易 | 左側 / 區間 | 震盪、靠近已確認上下緣 | P1 |
| B1 | Volume Expansion Breakout：異常爆量突破 | 右側 | 異常量事件 + 有效突破方向 | P0 |
| B2 | Compression Breakout：收斂整理突破 | 左側觀察、右側觸發 | 壓縮→方向突破 / 回測 | P0 |
| C1 | Trend Pullback：趨勢回檔延續 | 左右側皆可 | 趨勢內回測與再加速 | P1 |
| C2 | Failed Breakout：假突破反轉 | 反向 / 左側 | 突破失敗、重新回到區間 | P1 |

補充：EXHAUSTION（極端 / 衰竭）、RELATIVE_STRENGTH（相對強弱）先當**跨策略標籤**，不單獨做必然買賣的第七、八種策略。

### A1. 左側結構反轉（Structural Reversal）

- **目的**：不必等均線 / MACD 反轉，先在有可信結構的位置研究小部位低接或摸頭。
- **必要證據**：已完成的日 / 週 K、當前價格與已確認 Swing / 支撐壓力的位置、可明確指認的假設失效區。
- **加分而非門檻**：RSI / CCI 極端、確認背離、MFI / CMF、ATR 偏離、Fibonacci confluence。
- **多方情境**：跌至有效支撐附近但反轉尚未確認；空方對稱。
- **進場**：在結構區間預先規劃限價 / 小部位試單，避免以右側指標翻多作強制門檻。
- **停損**：同一交易假設的結構下緣 / 上緣外，依 ATR、tick、正常波動留必要緩衝。
- **目標**：下一個不同證據支持的反壓 / 支撐帶、區間中線、週線級別目標。
- **反證**：結構連續失守 / 站穩、異常擴量逆勢、跳空或事件改變結構。
- **禁忌**：不能只有 RSI 超賣便視為反轉；不能只因風險報酬差就隨意收窄停損。

### A2. 區間邊緣（Range Edge）

- **目的**：研究尚未出現持續單邊趨勢的區間上下緣交易。
- **必要證據**：多次互相獨立且具時間間隔的高 / 低區反應、足夠區間寬度、當前接近邊緣。
- **輔助**：ADX 低趨勢強度、Bollinger、中線回歸、成交量遞減。
- **進場**：區間下緣試多 / 上緣試空；可分左側試單與回收確認兩種模式。
- **停損 / 目標**：區間外結構失效 / 區間中線及對側。
- **反證**：收盤有效突破且後續能站穩 / 跌穩，應切換成 B2 或 C 類研究。
- **禁忌**：不要把正在加速的單邊行情硬分類成震盪。

### B1. 異常爆量突破（Volume Expansion Breakout）

採**兩階段**：先把量能事件找出來，再判斷價格行為，不能把爆量本身視為買訊。

1. **異常量事件**：完成日 K 相對量能 RVOL20（當日成交量 / 截至前一個完成交易日的 20 日均量）高於初始研究門檻；同時記錄 5 日、20 日、歷史分位與絕對成交金額。
2. **價格分類**：突破前高、跌破支撐、長上影遭拒、長下影收復、爆量平收 / 方向未明。
3. **突破成立**：正式收盤相對先前確定的壓力位 / 支撐位成立，考察 breakout strength、當日收盤位置 CLV、PVO / 量價延續。
4. **交易模式**：突破後才追價，或記錄 pivot 等待回測 / 次波突破；不得將已收盤訊號假裝可在當天收盤前成交。
5. **停損 / 目標**：突破失效、突破 K 棒結構低 / 高點、回測 swing；目標由下一個實際結構帶決定。
6. **反證**：跌回壓力下方、爆量上影、次日無法延續、距離停損太遠、附近上方無空間。

**研究參數（未回測）**：RVOL20 2.0 倍作第一組；測 1.5 / 2.0 / 2.5 / 3.0。量均線不可把候選日自身包含在分母造成前視或失真。CLV = (Close - Low)/(High - Low)，僅在 H > L 且 OHLC 合格時算；如 ≥ 0.7 可作多頭收盤強度的測試值，**不能作單獨買入條件**。

### B2. 盤整 / 收斂突破（Compression Breakout）

- **目的**：在 15–40 交易日整理後辨認突破，區分「尚在壓縮」與「已完成突破」。
- **壓縮證據**：Bollinger Bandwidth 在歷史低分位、ATR% 下降、BB/KC Squeeze、上下緣逐步收斂；避免僅用固定 ±X% 區間套所有股票。
- **突破證據**：使用突破前已知區間界線；完成日 K 收盤於界線外，量能擴張與 CLV / PVO 可增加品質。
- **兩個觀察階段**：PRE_BREAKOUT（接近區間邊緣）與 BREAKOUT_CONFIRMED（正式收盤突破）。突破後亦可新增 RETEST_HELD / FAILED。
- **進場**：直接突破或回測原區間上緣 / 下緣，兩者分開評估。
- **停損**：區間重新失守、回測低點 / 高點失效；不能只用任意 ATR 倍數替代結構。
- **目標**：前波段結構、區間量度幅度僅作情境推估；實際採用需 Price Map 證據。
- **方向**：向上 / 向下均有獨立路徑；Squeeze 是波動壓縮，不預測方向。
- **反證**：突破後迅速返回區間、單日跳空過度延伸、流動性不足。

### C1. 趨勢回檔延續（Trend Pullback）

- **目的**：已形成趨勢後，找回測關鍵支撐 / 壓力的中波段延續機會。
- **必要證據**：週線方向、已確認的高低點序列與日線回測位置。
- **輔助**：MA20 / MA60 斜率、ADX / DMI、成交量縮、Anchored VWAP（依數據粒度）。
- **進場**：回檔到位左側試單；或修復結構後右側進場，兩版本分開計算成本與 R。
- **停損 / 目標**：該波回檔失效 / 原趨勢高低點與下一個獨立結構區。
- **反證**：週線趨勢破壞、反彈無力 / 回測量價惡化。

### C2. 假突破反轉（Failed Breakout）

- **目的**：找突破壓力未能維持或跌破支撐遭快速收復的反向機會。
- **必要證據**：先有事前已知的突破界線、發生突破、再有已完成 K 線證明收回區內。
- **加分**：大上影 / 下影、量價耗竭、Swing 拒絕、突破後滯留時間短。
- **進場**：突破失敗確認，或回測界線再受阻 / 支撐後再試。
- **停損 / 目標**：假突破極值外 / 區間中線或另一側，視風險空間。
- **反證**：重新有效站回突破界線並持續延續。
- **禁忌**：將仍在形成的當日高低價當成已完成假突破；避免使用未確認 swing future bars。

## 4. 訊號、策略與候選保存的建議契約（設計稿，非實作）

### 4.1 三軸分類

- `regime`：`trend_up` / `trend_down` / `range` / `compression` / `high_volatility`（可多標籤、有日期）。
- `events`：`volume_anomaly` / `breakout_up` / `breakout_down` / `retest` / `failed_breakout` / `divergence`。
- `strategy_id`：`A1` / `A2` / `B1` / `B2` / `C1` / `C2`。

### 4.2 生命週期

`WATCHING → TRIGGERED → CONFIRMED → RETEST_PENDING → RETEST_HELD`；或在各階段變成 `INVALIDATED`、`EXPIRED`、`DATA_BLOCKED`。

這些是**研究訊號狀態**，不是交易所委託、券商成交、持倉或止損保護狀態。

### 4.3 建議每筆候選應保留的資訊

- 股票 / 市場 / 方向、策略 ID 與版本、事件 ID、研究週期；
- signal trade date、公式計算基準、已完成 session、來源與接收 / 發布時間；
- 使用的資料 revision、公司行動及 price basis、data quality 和 limitations；
- 每個必要條件的 observed / not observed / unknown、各項數值及反證；
- 每種策略各自的 entry zone、trigger、invalidating zone、stop、TP、ATR、R 與費用假設；
- observation / program nomination 分開，`research_qualified` ≠ `execution_ready`；
- 與既有研究候選的關聯：symbol + date + event + strategy；允許同股多策略而不重複造單；
- 不新增獨立 Journal owner；正式設計須由既有 Backend Journal / typed contract / migration 接管。

### 4.4 R / 進場品質

- 先找**可信的進場 / 停損 / 目標結構**，再計算 R；不能為達標反向移動結構。
- 毛 R 與淨 R 分開，若手續費、稅、滑價、券源及費用不明，標示 `net_rr_unknown`，不可冒充淨值。
- 多個目標需依退出股數加權；例如 TP1 50% + TP2 50%，加權 R 不等於 TP2 的 R。
- 允許低 R 股票留在「值得觀察，等待更好價格」，而非刪除方向訊號。
- 不能用「停損很緊」製造漂亮 R；停損以原假設失效為主。
- 建議測試 1.5R / 2.0R 門檻對成交率、勝率、候選覆蓋與淨期望值的影響，**不預設 2R 必然較好**。

## 5. OMI 靜態原始碼對照（非 Runtime 驗收）

本節僅記錄 2026-11-14 讀取的原始碼位置及其可觀察邏輯；不代表正式 runtime 已部署相同 revision。

| 檔案 | 原始碼已見內容 | 本研究可能的接線 |
|---|---|---|
| `backend/app/research/observation_screening.py` | 日 / 週 MA、MACD、RSI、ADX、MFI 的綜合評分與保存觀察 | 保留共用方向背景，但不能是所有策略唯一門檻 |
| `backend/app/research/mid_swing.py` | 週線方向分數、日線最近進場區、週線結構停損 + ATR、兩個週 / 月目標 | A1 的既有基礎；改成多候選結構評估需另立設計 |
| `backend/app/research/stock_nomination.py` | 建立完整研究提案、計算 R；`rr_preference_met` 僅回傳未阻止保存 | 設計一個與方向評分分開的交易品質門檻 |
| `backend/app/jobs/tw_program_nomination.py` | 接到合格觀察後進一步產生 Price Map 和完整提案 | 未來按 `strategy_id` 選擇適用 setup owner |
| `backend/app/market/technical_evidence.py` | `build_breakout_evidence`、Swing、背離、Fibonacci、相對強弱等 | B1 / B2 / C2 共享證據，確認各 read scope 和資料有效性 |
| `backend/app/watchlists/radar_service.py` | `breakout_high`、`volume_up`、`compression_watch`、`pullback` 等 signal bucket | 可參考分類，不等於研究提案的多策略功能已接通 |
| `backend/app/research/technical/series.py` | Squeeze 計算 | B2 波動壓縮的互補證據 |
| `docs/architecture/MidSwingResearch.md` | 原中波段完整規格、20 / 40 交易日、候選觀察→詳細分析 | 優先保持相容，不直接更動已凍結提案 |
| `docs/architecture/TaiwanTechnicalResearch.md` | 技術服務、Price Map 的架構背景 | 指標計算與證據範圍仍由原 owner 管理 |

### 5.1 已觀察到的結構問題

以 2026-11-13 3 筆 PROGRAM_NOMINATION 空單為例：9105、1436、6015 的分批毛 R 分別約 0.29 / 0.14 / 0.33，並非策略回測統計。其共同特徵是**日線近端進場、較遠週線失效停損與較近週線目標，風險與空間不對稱**。這是選價政策問題，不能光增加指標修正。

### 5.2 禁止誤判

- `technical.breakout` 已能計算 **不代表** B1 自動掃描與 Journal 已具備。
- Radar bucket 有 `compression_watch` **不代表** B2 已保存收斂、突破與回測的生命週期。
- `decision_usable=true` 不能推論成本可用、券源可借或可執行。
- Read path 不應自行觸發歷史補值、Provider IO 或寫入；由既有 backend owner 控管。

## 6. 分階段研究與建議初始參數（全部待回測）

| 策略 | 必要條件初稿 | 研究參數區間 | 不應硬性強制的條件 |
|---|---|---|---|
| A1 | 到達可信結構、可定位失效、能計算合理 R | 結構距離、0.5–2 ATR 緩衝對比 | MACD 金叉 / Supertrend 翻向 |
| A2 | 多次區間折返、上下緣明確、足夠空間 | 區間 15 / 20 / 40 日；ADX regime | 每檔固定 ±5% 區間 |
| B1 | RVOL 異常 + 正式價格突破 / 跌破 | RVOL20 = 1.5 / 2 / 2.5 / 3；breakout margin | 只看量就買進 |
| B2 | 歷史壓縮 + 事前區間 + 方向觸發 | 15 / 20 / 40 日；bandwidth 分位；Squeeze | 壓縮一定向上 |
| C1 | 已建立趨勢 + 合理回檔結構 | MA20 / MA60、ADX、Swing | 只因碰到 MA20 就進場 |
| C2 | 已知界線突破後失敗 + 結構反證 | 1 / 2 / 3 完成日線確認窗 | 盤中未完成型態當已確認 |

注意：規則要採**策略專屬必要條件**，而非所有股票通過同一套 MA / MACD / RSI 門檻；可選技術只協助排序。對稱的空方規則需要驗證台股融券與借券資格，不能以模擬能算就視為能做。

## 7. 回測與驗收（未執行）

### 7.1 必須保留的資訊

- 日 K、週 K、Price Map、Corporate Action 與技術值使用相同有效 basis date、正式 session、as-of 與 revision；
- 突破界線、量能均值與壓縮歷史窗只能用訊號發生**當時已知**資料；
- 週 K 僅取該時間已完成的週期，未確認 Swing pivot 不能用未來 K 棒宣稱已確認；
- 若在收盤後才發現訊號，應以**下一可成交交易時段**為最早可執行情境，不以訊號日收盤價當作已成交；
- 高低價同時觸及停損 / 停利的 OHLC 次序不明需標示 ambiguous，不補想像順序；
- 零成交、漲跌停無法成交、借券與跳空滑價等需獨立統計。

### 7.2 各策略比較表（待產生）

| 指標 | 定義 / 用途 |
|---|---|
| Signal Count / Qualified Count | 事件數、策略合格數分開 |
| Fill Rate | 有效進場窗口內可模擬成交比例 |
| Net Expectancy (R) | 扣成本後實際平均 R，先處理樣本和缺數 |
| Win Rate / Payoff Ratio | 勝率與平均獲利 / 虧損幅度 |
| MAE / MFE | 持有期間最大不利 / 有利位移 |
| Max Drawdown | 策略資金路徑最大回撤 |
| 5 / 20 / 40-day forward outcomes | 預先定義事件觀察窗口；非交易報酬替代品 |
| Regime split / robustness | 牛熊震盪各時期、樣本外表現與參數敏感度 |
| Collision / overlap | 同股、同日、同結構多策略的重疊比例 |
| Missing / invalid / cost unknown | 失敗與未確認原因，絕不當成 0 |

採 rolling walk-forward / out-of-sample，避免在相同樣本上調出最佳參數又宣稱有真實績效。保留基準策略與原 OMI frozen 提案做平行比較，不修改舊紀錄。

### 7.3 文件驗收條件

1. 六種策略各自能清楚說明：偵測何種行情、必要與可選證據、何時判定、進場、失效、停利、反證。
2. 單一股票多種訊號可並存，但保存 identity 不碰撞、事件不重複造假勝率。
3. 技術可用、研究合格、交易可執行、Broker 委託狀態保持不同語意。
4. 無法支撐某方案的關鍵價位時，回傳觀察或 no-setup，不自動生成假停損。
5. 策略歷史可重播且沒有 lookahead、除權息 / 日 K 價格基準混用。
6. 符合正式成本、股數、漲跌停、空單資格的交易模型才可比較**淨** R。
7. 未變更既有 OMI read-only consumer、JobService、Journal owner 與正式交易安全邊界。

## 8. 後續微調順序與非目標

**Phase 0：策略契約審查（本文件）**
- 固定 A1 / B1 / B2 為優先三套；保留 A2 / C1 / C2 的大綱。
- 確認各策略方向（多 / 空）與研究情境，而非調參求出單量。

**Phase 1：證據與事件規格**
- 定義 RVOL、突破、壓縮、區間、Swing 的相同時間與來源語意。
- 指標有值 / 可研究 / 可決策分開。

**Phase 2：交易結構與獨立分類**
- 由策略專屬 setup 建議 entry、stop、target，不將現有單一 Mid-Swing 方案複製給所有策略。
- 統一交易費用與結構品質檢查；低 R 可以是等待更佳價格而非必定丟棄。

**Phase 3：回測與分策略驗收**
- 冷熱市場 / 牛熊震盪分組測試；看淨 R、成交率、MAE / MFE、樣本外與重疊。
- 先研究、再決定是否開啟排程保存；不立即連接正式下單。

**暫不做**：新 Provider / 繞過 Resolver、重新寫整套技術分析、直接安裝大型第三方交易框架、直接連券商自動下單、改動現有 frozen Journal / 舊單。

## 9. GitHub 研究來源與借鑑界線

以下已於 2026-11-14 經 GitHub 連接查閱專案 README / 相關文件或程式碼。它們是**實作與研究參考，不是策略具備穩定獲利的證據**。

1. **Awesome Quant** — https://github.com/wilsonfreitas/awesome-quant
   - 開源金融量化工具全景，區分技術指標、回測、風險、資料等層次。
2. **Technical Analysis Library in Python** — https://github.com/bukosabino/ta
   - 以量能、波動、趨勢、動能等整理指標功能，適合作 OMI evidence taxonomy。
3. **Pandas TA Classic** — https://github.com/xgboosted/pandas-ta-classic
   - 指標族、Squeeze、K 線型態、策略組合、多週期與 backtesting 教學。
   - 教學：https://github.com/xgboosted/pandas-ta-classic/blob/main/docs/tutorials.md
4. **TA-Lib** — https://github.com/TA-Lib/ta-lib
   - 工業常見演算法的參考實作，適合計算一致性對照，不代表其指標自行構成獲利策略。
5. **Freqtrade Strategies** — https://github.com/freqtrade/freqtrade-strategies
   - 模組化策略樣例；原專案也明示需回測及 dry-run，勿複製即用。
6. **Freqtrade：Advanced Backtesting** — https://github.com/freqtrade/freqtrade/blob/develop/docs/advanced-backtesting.md
   - `enter_tag` / `exit_tag` 分別統計的設計，可借鑑 OMI 多策略回測分析。
7. **Freqtrade：Lookahead Analysis** — https://github.com/freqtrade/freqtrade/blob/develop/docs/lookahead-analysis.md
   - 特別提醒 future candles、整欄彙總與負 shift 造成前視偏誤。
8. **VectorBT** — https://github.com/polakowo/vectorbt
   - 大量參數與資產比較、回測報酬與回撤研究；僅作方法與驗證工具參考。
9. **Stock Screener** — https://github.com/xang1234/stock-screener
   - 多篩選器（Minervini、CANSLIM、Volume Breakthrough 等）與 5 / 20 / 60 日訊號後續統計，含台股範圍。借鑑「同股多策略 + 獨立 forward-scoreboard」；未扣成本 / 小樣本必明示。
   - 產品導覽：https://github.com/xang1234/stock-screener/blob/main/docs/LIVE_APP_GUIDE.md
10. **Breakout Consolidation Backtester** — https://github.com/naibai101/breakout-backtester
    - 爆量日 pivot → 整理 → 再突破 → 停損 / 目標；demo 含合成資料，不能推定實盤績效。
11. **RWLab Systematic Trading Research** — https://github.com/RWLab/notebooks_trading
    - 趨勢追蹤、breakout、mean-reversion 與學術策略重現；市場與商品差異需重新驗證。

## 10. 最終建議與待決問題

**主架構建議：三大類（A 左側 / 區間、B 突破 / 收斂、C 趨勢 / 失敗突破），六個獨立策略；優先 A1、B1、B2。**

請在真正實作前決定：
- 第一階段 B1 是否要包含「爆量但未突破」的純事件觀察（建議要），並獨立於突破交易；
- B2 是否允許突破前預警（建議允許 WATCHING，但不可稱已確認突破）；
- A1 是否先以現有 Mid-Swing 重構為多進場區、同層級結構失效的比較器；
- 各策略的毛 / 淨 R、成交率與樣本外門檻要如何取捨；
- 同一股票多策略同時通過時，如何避免在正式進一步交易層重複曝險。

**此文件不具備採納 / 已完成標記。下一步是審查策略規格與參數，再另立明確的 implementation 計畫、授權、測試及回滾方案。**
