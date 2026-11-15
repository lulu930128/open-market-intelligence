# 美股自選股技術研究

美股使用啟用中的自選股，經流動性、技術評分、Price Map 三個步驟，寫入共用 append-only Journal。空名單不擴成全市場。設定與結果市場分開，台股原有流程保持自己的市場政策。

## 工作與資料路徑

`us.watchlist_observation` 是一個完整工作，凍結成員與已完成紐約交易日。每批先補最近 20 個交易日，排除不具流動性的標的；合格者再補日／週技術分析所需歷史。所需根數由啟用指標週期決定。單一工作連續完成所有批次，不建立每 25 檔或每 30 秒的 cursor 子工作。`resume_job_id` 舊協定已移除。

`us_market.history_platform` → 共用 acquisition planner → Alpaca batch adapter → canonical raw receipt/日線 transaction → canonical reread → `us_market.observation_research` → Journal。

- Alpaca SIP 日線使用多 symbol `/v2/stocks/bars`、raw prices、每頁最多 10000 筆（所有 symbol 合計）。沿 `next_page_token` 連續取完。中間失敗保留成功頁，重做時只持久化缺少日期，不改寫既有好資料。
- Alpaca `/v1/corporate-actions` 按多 symbol 連續取完所有頁，再以 raw receipt、日期範圍、查詢基準 process_date、取得時間保存 `MarketDatasetCoverageCheckpoint`。空事件本身不是證明，完成分頁的範圍 checkpoint 才是本次取得範圍的證據。
- 公司事件可能延後發布，coverage 只代表查詢當時供應商回傳的完整頁數，不保證未來不修訂。查詢包含額外一年 process_date 緩衝，保留這項限制。raw 日線不變；日／週分析用獨立調整價，支援拆併股及現金股利；無法確認或未支援事件會阻擋並列明原因。
- 每次補完以新的知識截止時間讀回，確認最新交易日、歷史長度與中間連續性，不用工作建立時間去排除剛取得資料。週線只由完整交易週日線組成。
- 最大名單 500 檔，每批 10 檔，單工作最多 800 次外部請求、7200 秒；每個 acquisition route 最多 20 次請求及 120 秒。暫時性網路／429／5xx 每頁最多三次，所有嘗試都計入預算。超出則回報未完成成員，不無限循環。
- 工作使用既有 background execution lane、OwnerWork checkpoint，批次交易完成後可由 Launcher 暫停／續行。同一工作 inline 執行詳細分析，避免等待自己的 executor；詳細分析仍有獨立 JobRun receipt。

## 分流與設定

`GET/PUT /api/settings/observation-screening?market=US` 是美股獨立設定。第一關以最近 20 日平均成交量、收盤價乘量估算的 USD 成交金額、有成交日數排除流動性過低標的。第二關共用日／週技術因子與權重公式，使用全域技術週期。

技術評分合格保存 `research.observation.v1`／`us.research.observation.v1`，來源 `OMI_SCREEN`，UI 顯示「盤後自動」。不要求進場、停損、目標或 Price Map 才能保存。確定性的 observation ID 防止重跑重複，已刪除候選不復活。

啟用自動詳細分析時，`us.program_nomination` 根據完成日／週線建立 USD Price Map：已確認且後續未失效的五根 pivot，加上均線價位，依 ATR／價格容忍距離分區。條件式回測／反彈進場必須有已確認區域、ATR 停損緩衝與兩個實際反向目標區，第一目標毛報酬風險至少 1.5。沒有完整結構就駁回；缺資料與駁回分開。

合格結構保存來源 `PROGRAM_NOMINATION`，顯示「程式提名」。USD／股數、未知費用與券源保留，不套台股 tick、張數或稅率。仍為研究資料，不自動下單，也不允許升格進入台股 execution。

## 入口與排程

`POST /api/research/trade-proposals/us-watchlist-scan` 建立工作，預設全部啟用自選股，可提供 `symbols` 子集做受控驗收；子集仍須屬於自選股。`GET` 只讀進度。前端只在活躍工作時輪詢，顯示觀察／程式提名／缺資料數，手動重掃使用明確 POST。

`ENABLE_US_WATCHLIST_RESEARCH_SCHEDULER` 控制盤後排程，日線發布後 10 分鐘起每 10 分鐘檢查，至次日紐約 04:00。新交易日啟動一個完整工作，當日成功、失敗或未知工作都不由 timer 無限重播。舊 `us_watchlist_research` 分段工作不再被排程讀取或續跑。

## 保留與人工接手

共用 Journal retention 依各市場已驗證交易日曆判定：詳細分析已證明駁回的盤後觀察於下個交易日開盤到期；程式提名完整保留接續兩個交易日，第三個開盤到期。週五盤後產生、週一二皆交易時，週三開盤移除。美股使用紐約 09:30 並遵守 DST／休市；日曆未驗證則保留並回報阻擋。

兩種候選皆可由使用者移至 AI 提名，移動後不適用自動到期。刪除採 Journal append-only tombstone，維持稽核證據，不破壞資料庫。

## 驗收邊界

本次不新增 schema migration。Source、隔離回歸、Launcher 採用與 live 自選股工作結果分開記錄於 `docs/exec-plans/completed/us-watchlist-observation-20261114/Progress.md`。舊的手動日線 pivot 提名 API 仍保留原契約與較保守的公司事件 gate；盤後自動已改走此處的新 owner，不以舊路徑產生全市場報告。
