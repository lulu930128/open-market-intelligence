# US intraday verification 與 daily chart overlay

## Owner 與讀寫邊界

盤後 reconciliation 屬於既有 `intraday_materializer`／scheduler owner，acquisition、provider selection、persistence、canonical reread 沿用 `USIntradayMarketPlatform` 與 Shared Gateway。GET 不會啟動 repair、排程或 provider IO。

`reconcile_us_intraday_session` 接受明示股票／ETF symbols、已完成 NY trade date 與 all／regular scope。每一筆義務由既有 `JobRun` 的 symbol、trade date、scope、1m 組合識別。有效名單包含設定值和已啟用的動態需求，排程依最新已完成交易日、原帳本未完成日期與漏跑空檔規劃工作。傳入上限時分批執行，每次實際取得只預約一個合法 route。未明設上限時依工作項目數量規劃。每 15 分鐘觸發，遇同一程序已有執行中的工作則合併等待，啟動後亦會接續。

正式 PostgreSQL 以 scoped unique index、工作域 advisory lock 及短交易保護 enrollment 和 reservation。SQLite 開發環境使用相同業務鍵、檔案鎖與 `BEGIN IMMEDIATE`。原 worker 持有 lease，出網前提交預約並結束交易。只有取得 lease 的 worker 可以回收 orphan。完成時逐一核對 running、attempt count 及 reservation ID。競爭者不得改寫原 worker 結果。缺少必要 index、預約身分或受支援儲存時停止取得。

`requested_at` 和 `read_cutoff` 說明資料可知時間。作業時間在取得寫入權後逐次取 UTC，包含建立、預約、完成和下次可重試時間。純讀回仍有明確終態，標記為 `canonical_check`。最近一次檢查由結果描述，先前取得證據、路由及完成時刻由 `request_json.attempts` 留存。切換到 clock_version 2 前的舊時間保留在 `prior_clock`，禁止用後續重查時間推算當初的取得結果。

Complete 必須 canonical reread 有完整分鐘 identity／順序、無缺口、所有 bars finalized／corrected 且 facts usable。診斷分開呈現 complete／partial／missing／error、corrected count、coverage、reason、unfillable reason、next_retry_at 及 reservation。Acquisition 成功、daily current 或 worker 完成不等於 intraday complete。不補造 no-trade／zero-volume bars。此 obligation 的 JobRun 只有 complete 才標 success；partial／missing／provider error 保持 error。

Canonical bar transaction 在 commit 後、Gateway post-processing 前失效化既有 US intraday read cache；partial/full/corrected 新 evidence 都適用。Materializer 無論 reread 成功或失敗，都在觀察到該 symbol 的失效化後提交原 bounded cache-only publisher。Publisher 延遲、飽和或失敗不還原舊快照。既有 reader 與 publisher 用有界 per-symbol generation token 防止晚到 projection 寫回舊 cache；token eviction 不重用 generation。其他 symbol 的提交不會失效目前 symbol 的 token。TTL、stale/current、raw receipt 與 Tape 語意不變。

既有 GET health 的 `runtime.us_intraday_reconciliation` 顯示有效 process settings、symbols／invalid scope、scheduler registration、limits 與背景 snapshot。`last_decision_in_process_only=true` 明示本程序執行紀錄；scheduler 註冊及每輪完成時讀取 `persisted_jobs_snapshot`，每 symbol 以 index range seek 讀最近六筆，共最多 12 筆 JobRun，恢復 attempts／backoff／coverage 診斷。Snapshot 有來源及 loaded_at，coverage 是最後紀錄而非 GET 當下 audit。Health 不開 DB、不 IO、不 enqueue；無 snapshot 時明示 unavailable，不能把 source defaults 宣稱為正式 effective runtime evidence。

Completed regular read 先把交易日的 regular 邊界交給既有 US platform，再由 Shared Resolver 對整份單一來源做 eligibility／finalization／coverage 選擇。明示 `BarCoverageRequirement.allow_partial_fallback` 的 completed single-source cache read 可選完整來源，或無完整來源時選可用 finalized 分鐘數較多的來源；相同／足夠 coverage 維持既有 freshness 與 provider priority。預設 request 不啟用此行為，不跨來源拼接。沒有 finalized 候選時仍可顯示原有 provisional factual fallback，但不可標 completed。Historical 與 EOD canonical reread 共用此入口。

OHLCV 相同不代表 bar evidence 相同：finalization 變更必須保存 lineage 並失效 read cache；較舊 receipt 不可將相同 OHLCV 的較新 finalization 倒退。Twelve Data 被選取時保留 `PARTIAL_US_MARKET_VOLUME`／`PERSONAL_INTERNAL_USE_ONLY`，完成分鐘 coverage 不代表 consolidated SIP volume，歷史每棒 `volume_based_decision_usable=false`。

## G-B 跨排程候選路由（Source contract）

Completed acquisition 明示 typed `acquisition_window=dated`，CURRENT 使用 `relative`。歷史可達範圍取決於當下合法的 provider descriptor、market、instrument、interval、date、health、entitlement 與工作授權。無法從一條 route 的 lookback 推導其他來源的期限。

同一原 JobRun 先做無 reservation 的 `route_pending` 檢查，再由 Gateway 選出單一合法 route。
Gateway 的 `before_acquire` callback 將 typed planned resource 交回原 JobRun owner；owner 重讀 canonical，
在短交易內重查 migration、attempts、cooldown、run budget 與 provider history，commit 後
才允許 acquire。Callback 僅適用單 fetch route、max_provider_attempts=1、max_external_calls=1、零 subscription；
Gateway 不持有 DB transaction。原 OS lease 橫跨 plan/admit/IO/finish，scheduler 不選 provider 或 coverage。

`request_json.attempts[].planned_resource` 保存 Shared plan 的完整 route identity／bounds／limitations；
finish 保存實際 reported `selected_resources`，不把 canonical selected provider 當成此次呼叫的 provider。
先排除已預約的來源。只有尚未預約、未出網且第一個 plan 無法滿足時，才可針對已知完成一次合法取數並提交、仍有缺口的來源重新規劃。失敗或未知仍保留已耗用的預約。同一回執且無新寫入時，跨交易日可再檢查一次遲到更正，之後等候實際 coverage revision 變動。重試間隔與排程週期相同，不能用總嘗試次數認定完整。無合法路由會保留 `acquisition_plan_unfillable` 及理由。

舊 attempts 缺少可識別 planned_resource 時回報 `legacy_route_history_unknown`，不從排序、結果或
現行 catalog 回填。原 ledger 不退款、不重置；restart/orphan 繼續消耗 prior reservation。
無 eligible route 保存 Planner 的精確 skip reasons；timeout 加上 `INTRADAY_PROVIDER_TIMEOUT`，未取得
可靠 acquisition summary 的中斷標 `PROVIDER_OUTCOME_UNKNOWN`／external_call_count_unknown。
Canonical coverage／quality 仍完全沿用既有 single-source Resolver，不因分鐘完整提升 volume/decision usability。

## Finalized Daily 與 provisional display

`read_us_daily_ohlcv_chart` 的 `points`、`point_count`、continuity、previous close 及 daily usability 一律維持 finalized canonical Daily 語意。AI、research 與 Tape 不會在這些欄位收到暫定日 K。

只有 chart API 明示啟用 `include_intraday_overlay`；一般 Python reader 預設關閉，research／AI 不為暫定圖形額外讀 intraday。Overlay 是獨立的 `USProvisionalDailyOverlayRead`，來自同日 canonical regular 1m bars，不選 provider、不取得外部資料、不寫回 daily storage。

Overlay 保留 trade date、source、event time、full regular-session coverage、freshness、market session、derived authority、daily release status 與 `finalization=provisional`；`decision_usable=false`。缺少任何 volume 不填零；重複、非單調、off-grid 或混合 price basis 不產生 overlay。盤前、不同交易日、weekly/monthly 與明示歷史日期不混入 overlay。同日 finalized Daily 存在時不再讀 overlay，回傳 `intraday_overlay=null`。

USStockDetailPanel 的專用 visible chart series 才合併 `intraday_overlay.point`，並顯示暫定、coverage 與 freshness marker。Canonical `chartData`、technical indicators 與 shared daily consumers 保留 finalized series。Daily／calendar／intraday revisions 失效圖形讀取；response generation guard 拒絕晚回應。

## Frontend request lifecycle

Identity、chart、Today、research、目前 supplemental tab 各自開始讀取，不以其他 request 成功為前置條件。Today 使用 symbol/scope/interval scoped state，取消離開的 scope，拒絕 response identity mismatch。Timeout／HTTP error 有終止 error 與 retry；保留已顯示快照時明示本次未驗證。

Today cadence 消費 backend market phase。非 active phase 每 60 秒 cache-only revalidate，可跨越 15 分鐘 reconciliation 週期；不因成功 partial read 達固定次數而停止。連續 6 次 request failure 才暫停，保留 error 與手動 retry；focus／visibility 恢復亦可再驗證。背景隱藏頁面不發讀取。

Supplemental partial failures 不轉成偽 empty success；成功欄位照常呈現，失敗欄位保留先前值並顯示 request error。Failed load key 不加入成功快取，明示 retry 可重新讀取。
