# OMI 台股「今日／今日收盤」日期語意與合格證據選擇缺陷

> 狀態：**待整合／待實作**（2026-11-18 建立，僅文件）
>
> 分類：**Confirmed Defect / P2 — Consumer 查詢規劃與回答資格**
>
> 範圍：台股 `omi.decision.v4` / `omi.ask` 自然語言查詢「今日行情、今日收盤」；共享市場資料 Owner 的資料資格不得被降低。
>
> 原始使用者目標：**查詢「今天」時，必須回答今天實際已取得且符合該回答用途的資料；資料未正式定稿時如實標示，不能因某一種 Quote Capability 缺失，就遺漏已存在的同日合格資料，或把昨收冒充今日。**

## 1. 問題與正式 Runtime 證據

### 1.1 11/18 同一檔股票、不同問法出現不同結果

測試股票：台股 TWSE 大聯大 `3702`；查詢日期固定為 `2026-11-18`；以下 OMI 查詢均為 `cache_only`、`refresh_if_missing=false`，未派發更新／下單／資料庫寫入。

| 查核時間（Asia/Taipei） | API / 問法 | 讀回 | 驗證意義 |
|---|---|---|---|
| 約 14:58 | `omi_read_tw_stock_chart(3702, daily)` | 11/18 一般交易研究版：開 82.2／高 83.4／低 79.0／收 81.5／量 12,719,000 股；`release_status=regular_research`、`official_final=false`、收據 `raw_fetch_result:1231592` | **當日資料確實存在**；可作研究事實，不能當官方最終量 |
| 約 14:58 | `omi.ask`「今天收盤價多少？」 | Planner `required=[target.identity, quote.session_close, data.freshness]`；`quote.session_close=unavailable`、事實就緒 `facts_ready=false` | **自然語言只要求狹義 Session Close，沒有選擇既有同日 Daily** |
| 約 17:39 | `omi_read_tw_stock_chart(3702, daily)` | 11/18 **官方最終日 K 已入庫**：開 82.2／高 83.4／低 79.0／收 81.5／量 **12,802,730 股**；`official_final=true`、`release_status=released`、`latest_finalized_data_date=2026-11-18`、收據 `raw_fetch_result:1231764` | 即使正式資料完成，查詢依然可能取不到 |
| 約 17:39 | `omi.ask`「大聯大3702今天收盤價多少？11/18盤後收盤和成交量？」 | 仍只選 `quote.session_close`；`status=unavailable`、`facts_ready=false`；未選 `daily.ohlcv` | **正式可重現缺陷**：不是僅因交易所尚未發布 |
 
注意：`quote.session_close` 本身回傳 unavailable 是它自己的真實狀態；**本缺陷不要求把 Daily 偽裝成 Session Close，更不要求修改來源的驗證標準**。

### 1.2 具體使用者影響

1. 使用者問「今天」會收到不可用、待確認，或介面／人工回答轉而引用 11/17 的 `81.2`；但同日研究版、甚至官方最終 Daily 已存在。
2. 昨日已完成的 `quote.official_close`／昨收參考（`prior_regular_close`）與當日收盤被混成同一個回答候選，增加錯把昨收當今日行情的風險。
3. `technical.structure` 可仍使用 11/17 已定稿資料，`daily.ohlcv` 卻已有 11/18 研究版；若不標註各能力的實際日期，容易誤把不同日期的技術指標當成「今日」。
4. 目前可取得 11/18 資料、但因所選 Capability 缺失而令整體 `facts_ready=false`，是**查詢滿足度與單一能力健康度混淆**，不是可以靠增加重試或等晚一點就保證消失的問題。

### 1.3 已證實與待查分開

**已證實**
- NLP「今天收盤價」落在 `quote.session_close`，且正常自然語言請求只把它選為狹義必需能力。
- 同一時點的 `daily.ohlcv` 可讀取 11/18，14:58 是 `regular_research`，17:39 已是 `official_final=true`。
- 即使正式日 K 成功，`quote.session_close` 仍可能 `unavailable`；單一能力不可用不能等價為「今天沒有任何收盤事實」。
- Source 已有研究版與官方最終版的明確區分，無須新增平行資料來源。

**尚未驗證／不屬本缺陷的直接根因**
- `quote.session_close` 為何在該次收盤時沒有合格資料：須獨立檢查 quote receipt、MIS Session/Storage、Resolver 與 13:30 資格判定。
- 當日 1 分 K、全市場 EOD 及 TPEx Provider 的獨立缺口，留待其他 issue 合併；**不以這個修法替代 EOD 補值根因修復**。
- 17:39 的 API 是 Runtime 真實讀回；本文件**沒有**任何修復後測試成功或 source/release 同步成功證據。

## 2. 正式資料鏈／Source Owner

`使用者自然語言 + 查詢日期`
→ `backend/app/ai/query_plan.py`：Intent／Capability Selection（目前「今天收盤」只選 Session Close）
→ `backend/app/ai/market_context/taiwan_stock.py`：編譯既有台股 Reader Graph、按選定能力讀取
→ 兩個彼此獨立的 canonical 能力：
- `quote.session_close` → `backend/app/market/public_quote_platform.py`（Quote Repository／Gateway／Session qualification）
- `daily.ohlcv` → `backend/app/market/daily_ohlcv_platform.py`／`daily_price_repository.py`（TWSE／TPEx Daily Resolver、正式與研究資格）
→ `backend/app/ai/market_context/taiwan_projection.py`：Quote／Daily 等 outward 投影
→ `backend/app/ai/data_quality_contract.py`：各能力事實／研究／決策可用資格
→ `backend/app/ai/answer_composer.py` 與 Answer/Envelope：中文回答及來源／限制
→ `omi.decision.v4`（MCP／API／前端共用）

市場時間與資料發布資格的 Owner 仍是 `backend/app/market/taiwan_rules.py` 等既有 Market Layer；不得由 AI Consumer 自己重定義 14:30／15:15 的官方資格。

## 3. 程式碼定位與預期修改邊界

| 位置 | 實際 Source／責任 | 修復方向 |
|---|---|---|
| `backend/app/ai/query_plan.py`，約 **292–307** | `CAPABILITY_HINTS` 將「今日收盤／今天收盤」映射到 `quote.session_close` | 將自然語言日期意圖與要求的證據角色分離；一般「今天收盤」可納入 **同日合格 Daily** 作為替代回答證據，明確要求「只查 Session Close Capability」則保持嚴格 |
| `backend/app/ai/query_plan.py`，約 **1190–1280** | 將 NLP inferred Capabilities 編成 `required`／`optional`，`capability_graph` 對 Required 缺失判 blocked | 評估**相同問題可由多種證據滿足**的選擇規則；不能只是把多個來源都設 Required 變成 AND，也不能把所有能力改 Optional 造成假成功 |
| `backend/app/ai/market_context/taiwan_stock.py`，約 **2240–2290** | `read_stock_context` 使用 `requested_capabilities` 建讀取 DAG，已有 `latest_daily` 讀取與 request `trade_date` | 確認同一請求按需取得 Session Close 與 Daily；保持相同 requested trading date，避免多個 Reader 自行退到不同日期 |
| `backend/app/market/public_quote_platform.py`，約 **159–205、547–588** | `build_taiwan_session_close_requirement`、`read_taiwan_session_close` 使用既有 Quote Store／Gateway | 原 Session Close qualifier 不動；回傳 `unavailable` 時保持真實缺失，不能強行用 Daily 造出 `quote.session_close.available=true` |
| `backend/app/market/daily_ohlcv_platform.py`、`daily_price_repository.py`、`backend/app/market/taiwan_rules.py` | 早期 `regular_research`、正式 15:15 receipt、Daily 可用性與来源時間 | **原 Owner 不變**；消費者只讀其現成 `trade_date`／`release_status`／`official_final`／`raw_receipt_id`，不改 Provider／Writer／EOD 工作 |
| `backend/app/ai/market_context/taiwan_projection.py`，約 **780–855、1580–1660** | `official_close`／`session_close`／昨收基準與 `freshness` 的 outward projection | 資料對齊同一交易日；區分「今天的合格日線」、「當日 Session Close 未取得」與「昨收僅比較基準」，拒絕跨日升級 |
| `backend/app/ai/data_quality_contract.py`，約 **1350–1410** | 單一 Capability `facts_usable`／`decision_usable` 與狀態分級 | 維持單項 Health；讓**自然語言問題回答是否被滿足**依可用的同日證據判定，不因 Session Close 缺失全局報 blocked；明確要求該 Capability 的請求仍要 blocked |
| `backend/app/ai/answer_composer.py`，約 **1830–1890**，及既有 Answer／Evidence Projection | 技術資料日期、形成中 K、警示與回答描述 | 中文回答明列今日收盤／成交量所使用的來源和資格；技術指標日期獨立，不對 11/17 技術指標說「11/18 已更新」 |
| `backend/tests/test_ai_capability_contract.py`，約 **1090–1113** | `test_tw_explicit_close_question_requires_session_close` 已固定今天收盤必選 Session Close | 更新測試至新意圖語意；保留 **explicit capability-only**、正式與研究不同資格的 negative tests |
| `backend/tests/test_tw_quote_components.py`／`test_ai_decision_envelope.py`／`test_tw_public_quote_platform.py` | Quote／品質／對外欄位既有測試 | 加上雙能力情境，不放寬原 Session Close 的 Reader qualification |

> 上述行號是 2026-11-18 Workspace 查核時的定位，整合開發前須依當次 Diff 重新核對。檔案屬初步修改邊界，**不是要求所有位置都一定需要修改**。

## 4. 建議的最小有效修法

### 4.1 先確立日期，不以「最新可用」偷偷取代「今天」

- `requested_trade_date`：自然語言「今天」以 **目標市場交易時區**解析；2026-11-18 台股問題就是 2026-11-18。
- `latest_available_trade_date`：已有某種觀測的最新日期。
- `latest_finalized_trade_date`：符合最終官方資格的最新日期。
- 三者獨立；「今天沒有達正式資格」不可改寫成「今天＝昨天」。
- 週末／假日要標示非交易日及最近完成交易日；若使用者明確指定歷史日，必須精確匹配歷史日而不是自動改成最新日。

### 4.2 依問題角色選**符合資格的同日證據**，不是放鬆來源

**一般「今天行情／今天收盤價」的可用事實：**
1. 當日 `quote.session_close` 符合既有資格時，可以回答「交易時段收盤」並說明數量是否齊全。
2. 若上項缺失，但**同日 `daily.ohlcv.official_final=true`**：回答「當日官方正式日 K 收盤」；不得把 Daily 假造為 Session Close。
3. 若尚無正式日 K，但**同日 `daily.ohlcv.release_status=regular_research` 且 `research_usable=true`**：回答「一般交易時段研究用收盤參考」，保留 `OFFICIAL_FINAL_PENDING`、成交量 scope、來源和非 decision-usable。
4. 若以上都沒有，僅能報告「今日收盤資料未取得／尚待確認」；如有 11/17 已完成資料，單獨標作「前交易日參考」，**不得作為 11/18 的答覆值**。
5. 10:10 的過期 Quote Snapshot 即使 `trade_date=2026-11-18`，也**不能**當 13:30 的收盤價或收盤量。

**明確「正式／官方最終定稿」：**
- 必須以真正符合指定用途的正式 evidence 回答。
- 只有 `regular_research` 時，主要答覆應是「官方最終尚未確認」，可以在分離欄位補充「現有一般交易研究數據」，不可升格或覆寫正式欄位。

**明確指定 `selection.required=[quote.session_close]` 的 API 客戶端：**
- 保持原能力契約；讀不到仍須回 `quote.session_close=unavailable`，不因 NLP 一般問法的改善而變成假 Session Close。

### 4.3 改「回答滿足度」，不改 Source Quality Gate

- `facts_usable`、`research_usable`、`decision_usable` 仍由各 canonical capability／quality owner 決定。
- 自然語言「當日收盤」有數種**已存在、不能互相偽裝的證據型態**；消費端根據使用者要回答的問題挑合格值，保留每個 Capability 原始 Health。
- 開發時先檢查既有 `selection.required/optional`、Evidence Projection、Answer Readiness 是否已有足以支援「同日替代證據滿足」的能力；**能組合就不增設新的 Service／Resolver／Fallback Manager**。
- 禁止為解此問題把所有 Quote／Daily 改成 `facts_usable=true`，或把任何 `OFFICIAL_FINAL_PENDING` 改 `official_final=true`。
- 即使能回答今天的收盤事實，若今日技術指標仍以 11/17 為基準，技術／進出場 `decision_usable` 不能順便提升。

## 5. 預期最終成果（Acceptance Criteria，不是已完成狀態）

**AC-1：同日官方 Daily 已完成，Session Close 仍缺**
- 固定測試輸入：「3702 今天收盤價多少？11/18 盤後收盤和成交量？」
- Fixture／正式讀回：`daily.ohlcv` 有 2026-11-18、`official_final=true`，`quote.session_close=unavailable`。
- **預期**：自然語言答覆正確給 11/18 **81.5 元、12,802,730 股**，來源 `TWSE RWD Daily Trading`，清楚標註這是 **官方最終日 K**；Session Close 仍獨立標示 unavailable，`facts_ready` 不再因狹義 Session Close 缺失而阻擋整題。
- 回歸：直接指定 required `quote.session_close` 的能力測試，仍得到 `unavailable` 而非假資料。

**AC-2：只有 14:30 研究用 Daily**
- Fixture：11/18 `regular_research`、`official_final=false`、`research_usable=true`，Session Close missing，前一日 11/17 final。
- **預期**：一般「今天盤後行情」顯示 11/18 81.5 元／**12,719,000 股（一般交易範圍）**，附 `OFFICIAL_FINAL_PENDING`／排除零股與盤後之限制；不得宣稱正式最終 12,802,730 股。
- 問「11/18 官方正式最終量」時不得拿研究用成交量冒充。

**AC-3：今天可用的 Session Close／一般盤中行情**
- 若 Session Close 確認，優先提供同日已確認的收盤；其成交量可能缺失，不能由其他 scope 的量補齊而未標示。
- 盤中查「今天現價」可用合格即時 Quote；盤中問「今天**收盤**」不得把最後成交價誤稱為已確認收盤。
- 同日但過期 Quote 可揭露歷史盤中觀測與時間，不可當現在價格或收盤。

**AC-4：今天完全無資料／非交易日**
- 今日所有可用同日收盤證據都缺：明確回今日缺資料，11/17 只可作獨立前日比較，**不得在「今日收盤」欄位填 81.2**。
- 假日／隔日與明確日期查詢不得跨日自動替換；台股以 `Asia/Taipei` 的交易所日期為準。

**AC-5：品質／分析不被誤提升**
- 同一筆回答應呈現來源、trade date、observation/receipt、`release_status`、`official_final`、量能單位與 scope。
- 14:58 11/18 研究用量 12,719,000 股與 11/17 官方最終量 21,992,188 股範圍不同，不可當成完全同口徑的「正式縮量」。
- 當 `technical.structure.as_of=2026-11-17` 而 Daily 已有 11/18 時，技術基準仍須標示 11/17，不能偷偷改為 11/18。

**AC-6：正式 Consumer 路徑**
- 相同 `omi.ask` 問法經 Backend API 與 MCP 兩條 Consumer 讀回語意一致；前端不得自行再寫「昨收代今日」的計算。
- 相同請求重跑結果穩定；Cache-only 沒有隱藏 Provider Fetch、補值、訂單或 DB Write。
- Provider／EOD 不達 postcondition 時保留獨立告警，不因今日事實回答成功而將全市場工作宣稱完成。

## 6. 驗證方案／實作順序

1. **確認現有 Contract／Reader 可重用範圍**：讀 `query_plan.py`、`capability_contract.py`、`taiwan_stock.py`、Daily／Quote 既有 Reader，分清自然語言 inferred selection 與 API explicit selection。
2. **最小修法**：固定台股「今天」的日期與資料角色；在既有能力中讓同日多種**符合原問題資格**的 evidence 可以滿足自然語言答覆，且不改寫個別 Capability 的狀態。
3. **Answer／Projection**：輸出當日官方定稿／研究用／Session Close 的名稱與日期；昨天資料分欄。保留技術指標自己的日期及交易可用資格。
4. **Targeted unit/integration tests**：依第 5 節 AC-1～AC-5 補回歸；必要時在 `test_ai_capability_contract.py` 修改舊測試，並加入 `test_ai_decision_envelope.py` 的品質負向案例。
5. **正式路徑驗收**：用同一個問法從 `/api/ai/ask` 與 MCP 查同一個 Mock／實際已定稿日期；以 Date／Source／Scope／Health 對照，而非僅看 HTTP 200 或 Job Success。需要時在部署後用正式 Runtime 重驗，不能用單元測試取代。
6. **只在整合後變更**：本 issue 可合併其他 11/18 缺陷工程計畫；不要求本次立刻重啟、Build、跑交易或修 Provider。

### 不在本 Issue 範圍

- 修復 11/18 `quote.session_close` 的 MIS／SDK／Quote Writer 缺失本身（獨立 Root Cause）。
- 11/18 全市場 EOD 取得／TPEx 解析／正式 Finalization 未完成（獨立 EOD issue）。
- 新增市場資料 Provider、平行 Quote Service、交易自動化、放寬 Existing Source of Truth。
- 改動 `backend/app/market/taiwan_rules.py` 的官方資料發布時間：沒有交易所或 Runtime 新證據不得為本案變更。

## 7. 文件與變更紀錄

- **2026-11-18**：Read-only 檢查 Source；以 14:58 研究用與 17:39 官方定稿 API 真實讀回記錄原始症狀；只新增本 MD。
- **未實作**：無 Python／Frontend 功能 Diff，無 Build／Tests，無修復後 Runtime 或 E2E 驗收。
- **後續整合時**：請依同一原始使用者目標確認當時 source/loaded release、最近的 test baseline 與 dirty worktree，再開始實作與獨立 Reviewer 驗收。
