# OMI Backend Architecture

產品方向、資源原則與驗收標準見 [Operating Model](../product/OperatingModel.md)、[Quality Bar](../product/QualityBar.md)。正式主庫發布與回退見[本機主庫發布與回退](#本機主庫發布與回退)；各段歷史採用狀態以 [Current Implementation State](CurrentImplementationState.md) 及實際證據判定。單次 acquisition、lease 或 Job 切片的限制不得被當成整體研究的完成範圍。

## 台股公司名錄與上櫃日

公司資料沿現有 `tw.refresh_company_profile` 與每日公司快照排程取得。櫃買中心兩份名錄保留公司與產業，掛牌日另取[櫃買中心公開資料](https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O)的 `DateOfListing`。既有安裝透過 SourceRegistry 登記預設來源 `TPEx Listed Company Dates`，停用狀態由設定持有者決定。來源與完整原文各自存證，名錄更新不覆蓋掛牌收據。

`tw_company_profile` 僅採截止時間以前、同市場、代號與簡稱一致、雜湊及日期驗證通過的掛牌資料。清單、單股與 MCP 以 `listing_source` 說明補充欄位來源。日線補缺與週期聚合使用同一掛牌邊界，掛牌前不列為可補的交易日。缺日期或公司身分不符時保留未知，短歷史不足的研究仍標示限制。

## 美股分類與事件的讀取邊界

分類排行由既有美股日線 Resolver 與報價讀取路徑批次處理。成員、報價、原始收據、有效日線與前收共用查詢截止時間。前收採上一個實際交易日。缺報價或無交易資格要逐筆保留原因。全市場資料仍供市場廣度、指數及比較研究使用，一般掃描成員由分類自選股決定。

`us_market.corporate_events` 負責財報日曆的取得、驗證、版本與查詢。成功回應保存原始收據，沿 PostgreSQL 交易序列化同來源的發布。空白或無效日曆不得取代有效資料，排程重啟沿最近一次來源觀測安排下一輪。明示刷新沿原命令。公司行動由 `corporate_action_history` 先找出可能相關的查詢範圍，再依截止時間選對應的完整版本，包含空頁撤回。固定研究依[美股研究契約](USWatchlistResearch.md)保留當時可知的證據。

## 美股 daily 修訂的下游一致性

Watchlist metrics、Portfolio valuation 與 legacy Volume Pace daily totals 經既有
`USDailyOhlcvPlatform`／Gateway／canonical candidate 讀取，不以 SQL 最新列、adjusted close
或跨 provider 最大成交量選價格／日量。Portfolio 使用 raw USD close 與實際 instrument venue；
corporate-action position alignment 仍未驗證，不能把 raw price return 當 total return。

`USDailyPriceTransaction` 在同一 DB transaction 將依賴修訂交易日及下一交易日 reference 的
distribution checkpoint 標 stale／rebuild required，並保存造成失效的 raw receipt IDs。
成功 commit 後沿用既有 intraday read-model cache 的 symbol generation invalidation，
阻止舊 generation publisher 寫回。較舊 receipt 不覆蓋新資料，相同取得時間的不同 payload 拒絕處理。

Distribution GET 仍只讀 checkpoint；舊 validation policy 的 snapshot 必須顯示 unverified／stale。
Snapshot 記錄已選 Yahoo daily 的最早 receipt；跨有效交易日的重驗需求只用這個 metadata
投影 stale，不掃描全市場。AI 保留 freshness、limitations 與 price lineage，內部 validation
policy／revalidation input 留在 materialization owner，避免每個 capability 重複攜帶。
只有原 EOD materialization owner 重建才清除 invalidation，coverage-only reconcile 不會清除。
SQLite publication 固定 read transaction generation；並行修訂會使舊 snapshot 的 write upgrade
失敗，由原 job failure handling 處理，不自動重拉 provider。Daily chart／technical 本來就由
canonical reads 重算；Market Truth 繼續使用 typed component／evidence revisions。

## 美股 SIC 分類補齊與 EOD coverage 讀取

`POST /api/us-market/stocks/sync-sec-sic` 接受 1–16 個明確股票代號，以既有
JobService 回傳 202／JobRun。排序去重的 scope 沿用 active-job dedupe；沒有自動排程。
Task 使用既有 SEC Submissions adapter、Request Policy 與 `USStockMaster.cik`，
驗證 CIK、exact ticker、四位 SIC 與非空描述；不合格股票或來源失敗逐項回報。
每檔至多兩次 HTTP attempts，整批至多 32 次，未開始的 queued task 才沿既有
resumption protocol 恢復；進行中的 IO 沒有新增可重播 checkpoint。

分類資料由既有 Company Profile Writer 一次提交，失敗 rollback；Job progress
由原 JobService 保存，不能把 progress commit 當分類寫入完成。Profile provider
為 `sec_edgar_sic`，保存 source URL、payload hash 與 fetched time；SIC major group
呈現為 `SIC nnxx`，industry 為 `SIC nnnn · description`，不是 GICS mapping。
有效 AlphaVantage profile 優先，其他有效 provider profile 次之，SEC SIC 作 fallback；
保留原始 provider rows，不跨來源拼接 sector／industry。分類有效日期仍 unknown。
Outward 分組保留 provider 與 taxonomy，不合併不同 taxonomy，且不暴露 raw payload hash。

EOD coverage 先以原 canonical eligibility 取得指定日的 usable symbols；這些股票的
latest eligible date 已確定等於指定日，因此歷史 MAX query 只掃剩餘股票。
無 current symbols 時沿用原 universe scope，單一 IN predicate；沒有新 cache、index
或 migration。價格 selection、lineage、交易日與品質 gate 不變。收益取決於 current
coverage。G2 producer 已移除 alphabetical 64-symbol 截斷，以兩個明確交易日批次
載入候選，逐 identity 重用原 CandidateReader／Gateway selection；不逐股查 DB。
全 universe 的價格漲跌與 unknown 分區不以是否已有分類作篩選。Sector／industry
保留 source taxonomy；相對強弱是群組等權均值減去該 snapshot 全部可比較股票的
等權均值，並附 benchmark count。Raw price return 不等同 total return；沒有可驗證
成交額時維持 null，VWAP × volume 不冒充來源回報成交額，更不是資金淨流入。

G2 snapshot 由原 EOD Job 經 `USFullMarketEodLifecycle.publish_distribution` 交給
原 `persist_eod_coverage(detail_extra=...)` writer，存在同一 coverage checkpoint。
一般 reconcile 只在同一 universe hash／expected date、完整 coverage detail 與 member
qualification 均相符時保留快照；任何上述變更使快照失效，由原 EOD owner 重新物化。
`GET /api/us-market/sectors`、AI `market.sectors`／`market.hot_groups`／`market.breadth`
共用此 cache-only snapshot；GET 不掃全市場、不產生 snapshot、不 refresh。
沒有 snapshot 時 universe／分類 counts 是 unknown；舊 snapshot 保留原價格／比較日期，
另標當前 expected session 與 stale。UI 只在 mount／manual read 請求，不跟隨秒級 quote polling。
`data_mode=eod_market_snapshot` 與 `sample_only=false` 表示採樣截斷已移除，不表示資料完整；
價格、可比較價格、分類 coverage 及 `decision_usable=false` 仍分開保留。
`omi.decision.v4` 的 US projection 先依 selection limits 裁切，每個 group list 最多
5 組且至多 5KB、每組最多 1 個 member；保留完整雙日 price lineage。可因 bytes bound
省略 member 或減少 groups，但不裁切全市場 aggregate counts／coverage／quality。
`group_projection` 公開原始 available、returned、truncated；`projection_policy` 說明界限。
這些是 materialized snapshot 的展示界限，不是計算 universe 的採樣，也不重新分組。

`POST /api/us-market/stocks/sync-sec-sic-coverage` 延伸同一 SIC Job／Profile Writer。
每頁最多 128 個待分類股票，以既有最多 16 檔 command 分批提交，受時間預算限制。
Cursor 綁定 StockMaster symbol／CIK hash；成功 profile 可跳過，來源失敗的 batch 不推進
cursor，回傳 retry symbols。Missing CIK／無效 SIC 保留原因與 coverage 缺口；scan complete
不等同 classification complete。既有 SEC company mapping 同步仍是 CIK owner；本路徑不另建 mapping。

## 美股 grouped EOD command

既有 `/api/market-data/eod-coverage/reconcile` 加入明示 `grouped_daily=true`，只允許 US
repair command，沿用 EOD JobService／target dedupe；預設排程不自動啟用新 provider。
每次只有一個 exact trade date、一次 Massive grouped request，無逐股 fallback 或 pagination。
日期、Basic 歷史範圍及 NY 次日午夜 gate 在 IO 前檢查。Shared refresh planner 使用
dataset-scoped descriptor；US daily acquisition 產生 canonical BarObservation／RawFetchReceipt，
原 daily transaction 批次 upsert。單日 universe 上限 20,000 是操作界限，不是市場 inventory。

請求固定 `adjusted=false`，回應必須明示 `adjusted is False`，否則保留失敗 receipt 且不寫 bars。
精確 ET 日期、OHLC、非負 shares、duplicate、missing、count mismatch 與 universe 外股票
分開計數；403、429、auth、configuration、partial 不隱藏。Grouped Job 保留 30 分鐘 cooldown，
同交易日曾有外部 attempt 或 unknown outcome 時要求核對後再處理，不能自動重播。
Commit acknowledgement 不明先用同一 receipt hash／完整 observations 核對，不重新 fetch。

Alembic 0093 在原 `us_daily_price` 增加 exact decimal shares 字串欄位，原整數欄位只保存
可精確表示的整數；fractional shares 不截斷，原有價格／來源／receipt identity 不變。
Grouped HTTP JSON 使用 Decimal 解析小數；normalized raw receipt 以精確十進位字串
保留這些 token，canonical volume 與 persistence 不經 binary float。
正式 DB 必須先受控備份並完成獨立 migration 驗收，再交 Reviewer 走正式 restart。
Launcher-owned startup 只檢查 schema at head，不執行 migration；restart-only 不能採用 0093。
Source fixtures 不證明 entitlement、正式 universe coverage、Runtime 或 Live 已驗收。

## Taiwan 漸進式 workspace reads

`market/tw_workspace.py` 與 `market/tw_market_dashboard.py` 提供 backend-owned、cache-only
的 header、selected watchlist、hot groups、stock chart、stock research。Router 與 typed
schema 是 executable outward truth；`generate-tw-dashboard-mcp-contract-snapshot.py`
從 FastAPI parameters／Pydantic response models 生成 MCP input/output schema、GET mapping
與 read-only annotations，repo adapter 只 relay。它們是資料呈現 contract，不取代
`omi.decision.v4`。既有 dashboard v1、detail v2 與 Web routes 保留。

Header 的 intraday-state freshness 用 SQL window＋aggregate 取得每檔最新 state 的
min/max 與 completed-session evidence，再沿用原 freshness policy。它不載入 StockMaster
或 state ORM universe；resolved index／breadth 仍由原 index summary、Gateway 與
index resolver 擁有。新 header 明示 `allow_universe_fallback=false`，completed breadth
只接受 persisted published summary；summary 缺失時保留 unavailable／limitation，不由
GET 重建 daily universe。此選項是 canonical breadth repository 的讀取預算，既有 routes
保留原 fallback。Freshness aggregate 描述 intraday state，不代表每個 index／breadth 已 current。

Selected watchlist 限 1–100 檔，selection 以 bounded WatchlistItem／StockMaster join
保留 priority、dedupe、truncation、active root 與 descendant semantics。Canonical master
identity 共用 pure projector；quote repository 以 per-source latest／last-actual role window
批次取資料與 receipt lineage，daily repository 以既有 SQL release gate 找各檔 latest
eligible date，再 bounded preload。所有 candidate 仍交給原 CandidateReader／Gateway，
outward selection 共用 `project_taiwan_watchlist_instrument_state`。Session-close 沿用
既有 batch reader；selected breadth companion 只投影指定 symbols。無 persistent read
cache、provider acquisition 或 transaction；missing／unsupported／inactive identity 在列表
保留 missing item，不推定停牌、未成交或零價格。

Chart 只組 canonical OHLC、cached intraday 與 MA；不建立 technical report。Research
獨立呼叫 canonical technical report。舊 detail 由相同 chart helper 組合原 report，保留
today report 完整 session 的 intraday override。Consumer 可先顯示 header／watchlist／chart，
research 與 hot groups 各自完成後更新；不可把不同 request 當同一 atomic snapshot。

性能限制：SQL window／aggregate 仍需處理符合條件的 persisted rows，fixed-index summary
仍解析 canonical bars；hot groups 仍執行原 universe ranking，research 仍有原技術運算成本。
分拆不構成 runtime latency SLO。正式 runtime／MCP Apps adoption 需另行驗收。

## 台股 current-session snapshot revision

Canonical intraday persistence 重用 `TaiwanTechnicalInputRevision` 的獨立
`intraday_generation`。Alembic-installed triggers 與 bar／lineage insert、update、delete
在同一 transaction 中遞增；identity、receipt 與 source correction 也會失效。
Daily `generation` 不受 intraday 寫入影響。Repository 只讀單一 instrument generation，
不在正常 read path materialize bar／lineage rows 後計算 storage hash。

`TaiwanBarService` 以 storage revision 驗證 snapshot，15 秒 TTL 作 safety bound。
同 revision 的 canonical 1m bars 可跨分鐘 reuse；截至現在的 expected coverage
仍由既有 coverage evaluator 重算。無成交分鐘若無 verified evidence，仍是 missing；
不製造 zero-volume bars。Read path 不 fetch、enqueue 或寫入；repair 維持既有
Taiwan intraday demand／JobRun owner，且不等同已可回答 partial evidence 的 request status。

## 台股每日派報的樣本證據

`ai/market_context/taiwan_market.py` 在同一次 canonical daily snapshot 的 ranked 與
industry_summary 上延伸族群 participation、日期明確的個股相對族群百分點差，以及
Technology Pulse。科技範圍由 `market/taiwan_industries.py` 的集中代碼集合定義，
沿用 canonical sector identity；不新增 StockMaster／日線掃描、provider 或 cache。
科技焦點最多六檔，以成交、漲跌異動、子產業代表的 bounded round-robin 解釋入選，
不產生 composite score，也不改動每日派報原本八檔 selection/order。

templates／presentation 複製上述 evidence；市場角色只是既有 selection reason 的固定文字投影。
chart 只顯示上游數值及語意色，不重算 participation、相對族群或技術位置。
相對族群附帶該次日線樣本日期與個股樣本漲跌，和獨立日期的個股行情分開。
Price Map decision gate 維持既有契約。compact 原子建立市場、個股、科技三張 PNG；
任一 ChartUnavailable 略過整組圖片。audit 加上原有 TXT／JSON，維持五附件上限。
缺值保持缺值，樣本 coverage 不得被當成全科技 universe 的覆蓋保證。

## Taiwan Base-1m materialization commands

台股主動 fetch／repair 由 `app.jobs.taiwan_intraday_demand` 的單一股票、交易日 JobRun 擁有。Frontend refresh、viewer warmup、AI／MCP、Tier-A、close-tail 與盤後 audit 都提交此 owner；Fugle／KGI streaming 保留既有 lease／ingestion lifecycle，兩者仍共用 canonical transaction、repository 與 TaiwanBarService。

Demand identity 沿用既有 target 格式。新請求先 canonical reread；terminal success 必須重新驗證 coverage，active goal 合併不擴張原 episode 的期限與外部呼叫預算，terminal write 以 request CAS 防止遺失後到的需求。Provider retry-after 與 evidence satisfaction 分開處理。Completed-session repair 使用實際 requested_at 與目標交易日 window；query span、dated-query ability、historical reach 由 executable descriptor 分別表達。

Tier-A current-session scheduler 的設定 interval 是每檔重訪週期；同一 scheduler 以短週期補入到期目標，admission 上限重用 Job service 的 `market_background` capacity，扣除 active background materialization，不依賴 general worker 數。每檔 deadline 保存在既有每日 checkpoint，最早到期優先，同 deadline 沿用 configured／holding／active lease／watchlist 順序；legacy cursor 不延後首次到期評估。忙碌 lane 保留 overdue 目標，failed／backoff／reused episode 仍受每檔 cadence 限制。健康且 capacity 足夠時按設定週期重訪；provider 延遲、backoff 或持續飽和時不得宣稱 freshness SLO 已達成。Hard cap、canonical demand、provider budget、lease 與 completed-session boundary 不變。

同日收盤修補與跨日歷史修補的來源資格分開：descriptor 的 `supports_current_date_window` 僅允許 request window 起訖均為實際 requested_at 的當地日期，adapter 仍精確過濾日期與時間。這讓仍提供當日資料的 current-only source 可參與盤後 repair；翌日不得沿用此資格，必須有真正 dated query 與足夠 lookback。稀疏 session 的 missing ranges 可在既有 500 bucket 上限內完整表達，不截斷缺口或將空白視為無成交。

歷史處置政策由目標日期 snapshot 或明示有效期間判定；缺少證據時保留 partial。當日官方 cache refresh 保留 bounded dated snapshots，避免翌日直接套用新名單。

Completed-session 正常 ingestion 與 residual recovery 由 `jobs/taiwan_intraday_repair.py` 協調，同用 scheduler-state／coverage-obligation ledger。首次接手交易日會原子凍結 eligible Stock／ETF 的 symbol、venue、type 與 revision；之後 StockMaster 新增不改變 denominator。既有未嘗試 discovery rows 轉 normal lane，已嘗試／active recovery 保留。Migration 0090 只擴充既有 obligation metadata，不新增 bars、provider、cache 或 table truth。資格重用 canonical instrument resolver，包含大小寫與 alias。

正常 lane 以 bounded batch audit canonical Base-1m，complete 直接 skip；missing／partial 每檔至多一次 normal admission，透過原 materialization demand 與 exact-date reread。失敗、partial、admission crash 或既有 backoff 將同一 obligation handoff repair。正常 admission 不扣 repair quota；repair 不再掃 StockMaster 或主動建立全市場 recovery obligations。Single-runtime-owner 下以 process lock 防止 coordinator overlap，JobRun partial unique index 與 dispatch CAS 保持跨 Session dedupe。當日 latest completed session 的 normal admission 優先，最舊未結束日期仍逐輪推進；regular／closing-auction 不進行全市場 normal acquisition。

正常 lane 設定由 `taiwan_completed_materialization_concurrency`、`scheduler_taiwan_completed_materialization_batch_size` 與 `scheduler_taiwan_completed_materialization_interval_seconds` 擁有。Repair 仍使用 `scheduler_taiwan_intraday_repair_max_symbols_per_window`、`scheduler_taiwan_intraday_repair_window_seconds` 與 `scheduler_taiwan_intraday_repair_interval_seconds`；durable CAS reservation 包含 crash 不確定消耗，不因 Job 終止釋放。兩者 quota、cadence、counts 分離。

同一 5 秒 cooperative slice 內，已掃描且待入列的 normal obligation 先取得 admission 機會；以既有 `scanned_at`／`normal_attempted_at` 的 durable 進度輪替下一次 scan，避免慢 scan 或慢 admission 任一方永久餓死另一方。容量已滿、provider backoff、regular／closing-auction 暫停 admission 時仍推進 bounded scan；不新增 quota、任務或另一套 checkpoint owner。

Latest 與 oldest unresolved session 共用 5 秒 slice，但輪替誰先執行。下一輪的 session key 在開始工作前存入 latest 的既有 audit checkpoint，避免第一個 session 提早 yield 時永遠阻塞舊日期；重啟後延續同一游標，不延長 slice，也不新增 scheduler owner。

Checkpoint 保留 frozen universe、eligible／scanned／complete／pending／queued／active／failed-retryable／terminal／remaining counts、normal submitted／succeeded／failed、repair retries 與 duration／throughput。`lifecycle_complete` 需要所有 frozen members 已 audit 且無 pending／queued／active；terminal unfillable 不視為 data complete。Job success 與 scan complete 均不等於 canonical coverage complete；read path 不更新 checkpoint、不 enqueue、不 acquisition。Quota 不代表外部 calls，normal failure 也不等同 provider outage。

Active obligation 的 acquisition episode 結束後，先 canonical reread 並交回 pending；不得在 active 優先 reconciliation 的同一輪直接重送。後續 admission 按 pending attempt count、updated time 與 stock id 排序，保留 next-check／provider backoff，避免持續 partial 的少數標的壟斷名額、阻塞尚未嘗試的 universe。

Canonical reread 期間禁止因 backlog ORM autoflush 持有 SQLite 寫鎖；每個 item 的 scan／lane progress 用短 transaction 保存，不跨下一檔的 coverage read 保留寫入交易。

Frozen universe 的 bounded audit 包含尚未 scanned 的所有 lane／status，包含 migration 留下的 terminal repair rows；否則 scan completion 可永久阻塞最舊日期與後續 backlog。Repair metadata catch-up 必須 exact-date canonical reread，保留既有 episode ownership、future backoff 與 attempt count，不轉成新的 normal admission。稀疏 bars 不推定無成交；provider operational lookback 到期後可 terminalize 為 unfillable，但不宣稱 data complete。

Migration 將舊 audit 日期轉入新 state 並從頭唯讀重掃，修復舊 cursor 遺漏與 uppercase ETF；保留 bars 與 Job 歷史。舊 checkpoint Job 明確重分類，後續 checkpoint 不再進 acquisition inventory。Generic Job retry 拒絕 checkpoint 與 single-demand，必須以指定交易日的 canonical command 重試，避免轉成當日 Tier-A fan-out。

POST history refresh 保留 chart response、interval 與 range，最多處理 bounded reachable sessions，短暫等待後 canonical reread；未完成回 pending／partial、repair scope 與 Job 參照。GET 不提交 demand。Projection cache 綁定 storage revision；session rollover 不刪除已持久化 Base-1m，任何 retention／prune 必須另有明示 owner、policy 與 migration。

Materialization dispatch 由既有 jobs service 管理有界 execution lanes：interactive 一個 worker、最多 8 個 callback；background 兩個 workers、最多 2 個 callback，避免一個慢工作阻塞另一個已取得容量的當日標的；completed lane 預設 3、上限 4 個 workers 且 callback 數不超過 workers，均納入既有 shutdown lifecycle。Global job worker concurrency 不變。Completed／repair 的 Retry-After 以既有 scheduler state 原子保存最大 UTC deadline，coordinator 與 worker 在 IO 前檢查，重啟不清空；這是保守的 lane throttle，provider selection／health 仍由既有 Gateway 與 adapter 擁有。同一股票需求仍共用原 JobRun，排隊耗時不重設 deadline。Quote-only primary reader 保持唯讀，但明示 refresh 的 intraday command 可進入同一 owner，且不擴張至其他 refresh domain；MCP continuation 綁定目標日期與 interval。

盤中與收盤集合競價期間，歷史 repair 保留 obligation 與原 JobRun，但暫停 admission／dispatch。暫停的 queued repair 不計入當日邏輯容量，running repair 仍計入；實際 semaphore 上限不變。原 dispatcher 保留到期終態及收盤後同一未到期工作的恢復，不延長 deadline／重置 quota。未啟動工作的 capacity handoff 先結束 read snapshot，再於原 Session 取得 SQLite writer transaction，避免 read-to-write 升級失敗留下沒有執行中的 running claim。

完成交易日 audit 優先接續已掃描待取得的標的；slot／backoff／盤中 gate 禁止 admission 時仍掃描下一頁，保持同一 cooperative slice、freeze membership 與 checkpoint。到期排序與輪詢週期不構成逐股 freshness SLA；吞吐仍受 provider／DB／既有容量限制。

今日走勢由原 BarService presentation-event owner 加入已驗證 session／official close，事件明示 price_semantics、source 及 indicator_eligible=false；不寫入 continuous 1m，不補造 13:25–13:29 K，不改 canonical coverage 或 cache_latest_time 的分鐘資料語意。

`bootstrap_taiwan_intraday_bars` 是不提供預設 acquisition 的 private fixture／migration seam；production operator 透過 JobRun child fan-out，parent 不宣稱 child coverage 完成。移除此 seam 的 gate 是遷移其唯一 fixture caller；architecture guard 禁止 outward／scheduler 重新使用它。

## 盤後分批與個股優先需求

Daily EOD 沿用既有 full-market coverage／checkpoint 與 market-owned acquisition。
TW 日 OHLC 的 collection universe 為 active TWSE/TPEx 普通股及 ETF（含 master alias
`exchange_traded_fund`），不受 watchlist membership 限制。普通股 breadth/research universe
與原 checkpoint 頂層分母／scope／hash不變；同一 checkpoint detail 另列 `etf_coverage`
的 expected date、universe hash、current/partial/stale/missing及完成條件。
EOD 收集 postcondition 同時要求兩個日線scope及原 published breadth；普通股healthy
不代表ETF已齊。原 enqueue、already-current、venue admission、reread及retry共用此條件；
ETF membership改變會失效舊venue route continuation。Provider acquisition／日線transaction
與cache-only read owner不分叉，qualified current普通股不因ETF缺口每輪重寫。
美股 bounded shard 若 canonical current count 已增加、沒有 provider error 且仍有
未處理候選，可回傳 `continuation_required=true`：該批正常結束，但
`postcondition_met=false` 與 partial coverage 必須保留。無進展、錯誤或來源未提供
當期資料不得藉此報成成功。

`jobs/market_refresh_priority.py` 擁有明示 foreground demand 的持久化 transaction；
Shared EOD 只接受注入的 bounded priority-reader callback，不反向依賴 jobs。
需求依正式 instrument master identity 去重並到期失效，不保存或重算市場 evidence。
美股於每個 symbol boundary 重新讀取 priority，跨 shard 的 attempted counter 每五次
保留一次給原背景候選；台股提升所屬 venue bulk，避免逐股重複 acquisition。
Priority 不繞過 release／provider backoff／bounds，也不強殺執行中的 provider request。

此入口目前僅對接 Daily EOD；完整跨 dataset queue、全市場分鐘線、全域共享配額與
多程序 worker lease 的收斂仍屬 active exec plan，不因本需求表存在而宣稱已完成。

US priority Daily 的既有 JobRun 同時保存 expected trade date、cursor 與本輪剩餘數。成功但尚未走完的 bounded shard 可在 continuation cadence 接續，restart 由 durable receipt 計算下一次 due；完整一輪、無進展、partial evidence 或錯誤回到一般 cadence，不能把 Job success 當成全 universe coverage。每個 shard 仍受原 symbol／external-call／runtime bounds 與 Gateway provider rules 約束。跨 completed session 重新建立該日 pass；critical prefix 若已佔滿 shard，將同一 universe 納入 cursor rotation，避免後續 targets 永遠無法接手。

US full-market EOD acquisition 仍僅允許 rollout=on。Canonical reads 與 bounded priority operation 的既有 scoped rollout 不改變此 gate；runtime health 分別公開 full-market acquisition 是否允許及阻擋原因，canary 不自動擴為 on。

本文件描述 Open Market Intelligence backend 的長期穩定責任邊界。

它是 current architecture truth，不取代 repo `AGENTS.md` 的產品規則，也不取代單次 `docs/agent-runs/*` 任務紀錄。

## 1. 高階依賴方向

OMI backend 的長期依賴方向：

```text
FastAPI / Runtime / Jobs
        |
        v
Public Routers / AI Entry
        |
        v
Market / Research Services
        |
        v
Resolution / Control Plane
        |
        v
Canonical Observation Layer
        |
        v
Provider / Integration Adapters
        |
        v
External Providers / Broker SDK
```

資料 outward：

```text
Provider
  ↓
Canonical Observation
  ↓
Resolver
  ↓
Market / Research
  ↓
AI / API
  ↓
Frontend / MCP / Kuro
```

Account 另外獨立：

```text
Broker Account Provider
        ↓
Account Plane
        ↓
Position / Cost / Cash
        ↓
Portfolio Valuation
        ↑
Market Data Resolver / FX
```

依賴只沿箭頭方向前進。

## 2. 架構不變量

- Provider 不得偽裝成其他 provider。
- Consumer 不得自行選 provider。
- Cross-provider fallback 只由 Resolution / Control Plane 擁有。
- Unknown 不默認成 0。
- No Quote != No Trade。
- No Trade != Suspended。
- Market Session != Instrument Trading Status。
- Freshness 要考慮 instrument eligibility。
- Selected evidence 保留完整 lineage。
- Provider Health / Dataset Health / Resolved Evidence Health 分開。
- Account failure 與 Market Data failure 分開。
- Advertised capability 必須真的有 projection。

## 3. Runtime / FastAPI

2026-10-17 Source 更新：固定 `omi_restart_backend` → Backend API → Launcher Controller 管線改由專用 Token、OS Pipe client identity、Owner UUID 與一次性 durable intent 授權遠端 Restart，取消 Windows 本機 Yes/No。後續仍走既有 Writer Drain／Owned Stop／Exact Exit／Start／Readiness。完整契約見 [Runtime Control](RuntimeControl.md)；新 Launcher／Backend 尚待使用者換版及正式 MCP E2E。下方 source-only 段落保留 2026-10-15 原始歷史基準，不能當作此變更後的 Runtime 已採用證據。

- `backend/app/main.py` 只建立 FastAPI app、middleware、exception handlers 與 route registry。
- `backend/app/runtime.py` 擁有 startup/shutdown lifecycle。
- migration / schema ownership 延續 Alembic-only 原則；正常啟動不以 `Base.metadata.create_all()` 取代 migration。
- background leader lock、scheduler、collector ownership 由 runtime/job boundary 管理。
- follower process 不應重複執行 background collector。
- shutdown 只停止本 process 實際持有的 runtime resource。

RuntimeCoordinator 的 `restart_preflight()` 僅觀察記憶體中的 registered drain result、
in-flight stop task 與 unknown-writer count；不觸發 stop、admission fence 或 DB/provider IO。
Runtime-control router 經 app.state 委派此觀察，不 import 或取得 lifecycle ownership。
Launcher pipe 以 OS client PID＋creation 綁定報告，正式 Restart-Backend 僅保存 blocked preflight
receipt 與缺失 gates；完整 all-writer drain、獨立 approval、graceful/no-respawn、無 adoption
fallback 的 start 及新 process readiness/source adoption 尚未接通。Standalone owned shutdown
transport 現由 `OmiOwnedShutdown.cs`、既有 Runner 的 terminal channel branch 與
`app/owned_uvicorn.py` 實作；可信 disposable launcher／Uvicorn 共用實際 transport，
先持久 no-respawn 再送 cooperative STOP，以 lifespan completion 加 retained child handle
exact exit 判斷成功。Production session issuer 與 startup adoption 尚未啟用，fixture proof
不能通過 production writer／approval gate。細節見 [Runtime Control](RuntimeControl.md)。

US intraday cache-only publisher 的 Thread／Session 由既有
`jobs/us_intraday_materializer_scheduler.py` 持有；symbol 去重及最多四個 retained
owners 共用同一 admission lock。Runtime stop 在第一個 await 前與 job admission
一同關閉 publisher admission；延後進入的已註冊 thread 不再建立 Session。
SessionLocal 的 lazy Session 建構與 Thread.start 在短鎖內，query／rollback／close
在鎖外；此建構邊界不得加入 connection、SQL 或 provider IO。
Runtime 與 scheduler startup 都拒絕 terminal fence 後的同 process rearm。

`RuntimeDrainResult.publisher` 回傳 bounded deadline 的實際 thread exit／join 與
Session close receipt。只有 close 成功且已退出的 thread 才可回收；close 失敗、
未完成或未知 identity/start outcome 保留 Thread／Session reference，禁止強殺或
重設 ownership。歷史讀取／rollback failure 只記 task outcome telemetry；若 close
成功、thread 已退出，不阻擋 quiescence。沒有啟動證據的 start failure 保留可觀測
orphan 阻塞；稍後觀察到退出不能升格已到期的 Runtime receipt。
`REGISTERED_DRAINED` 必須包含 publisher drained；它不證明所有 DB writer／OS
handle 已退出，`all_writers_drained` 仍為 false，正式 runtime adoption 另行驗收。

### 明示 Session scope 的私有 drain seam

`db/session.py` 在既有 Session owner 中提供 `owned_session` 與
`get_draining_db`；預設 `get_db`、`SessionLocal` 與 application lifespan 不啟用。
Disposable API 以 dependency override 接入；同一 fixture 的
`RuntimeCoordinator(drain_owned_sessions=True)` 在第一個 await 前 fence admission，
並與 jobs／publisher 使用同一 monotonic deadline。Startup 只有 interrupted-job 與
dispatch reconciliation 的兩個明確 Session boundary 接入此 opt-in；migration、
bootstrap、其他 direct factory／maintenance、SDK 與外部 process 不因此被涵蓋。

Reservation 在 lazy Session 建構前取得，涵蓋 owner 中的所有 transaction，直到 close
成功才釋放。它是 active transaction 的保守 lifetime 上界，不是全 process transaction
inventory；原 caller 保有 commit／rollback，query helper 與 GET 不增加 persistence。
Constructor、SQL 與 close 不在 admission lock 內執行；stop 前 admitted 的 owner 可以完成
交易，stop 後新 owner 被拒絕。Close 失敗保留實際 Session reference，不自動重試或 rearm。

取消 request／提前關閉 dependency generator 不證明 sync worker 已退出；此時保留 unknown
ownership，避免在仍運作的 worker 上強行 close。即使 fixture 後來證明 worker 已退出，也不
升格既有 timeout／unknown receipt。正常成功與 business exception 維持原 close 語意。
Borrowed Session／Connection 脫離 owner scope、Session.close 後再使用、detached background
work 均未建立 ownership proof；不新增 SQLAlchemy 全域攔截來偽造覆蓋。

`RuntimeDrainResult.sessions` 僅為 opt-in scope receipt；預設為 null，表示未啟用。
`REGISTERED_DRAINED` 在 opt-in 時必須包含 session scope drained，但
`all_writers_drained` 始終 false，API/direct／其他 process／external runtime unknown 保留。
此 seam 的下一個 adoption gate 是 disposable uvicorn request cancellation 與 runner ACK；
正式啟用仍需完整 caller／escape coverage、B1/B3 證據與維護授權。

### Runner graceful transport 的私有演練邊界

`scripts/run-service-logged.ps1` 保持 service process 的唯一 runner owner。
`-GracefulStopFixture` 預設關閉，只接受 `r1e-fixture`、零 launcher PID、
本輪 `PROJECT_TEST_TEMP` 下全新且無 reparse ancestor 的 protected DACL 目錄，以及固定的
stdlib disposable child。Launcher 與 `RuntimeCoordinator` 未接此開關；
`omi-graceful-stop-fixture.ps1` 只是 runner 內部 helper，不是另一個 service manager。

演練先 latch terminal stop intent 並落下 receipt，再透過 private file IPC 發送
cooperative stop request。Runner instance、runner/child exact PID 與 Windows creation
FILETIME、request nonce、UTC deadline 必須一致。成功只表示 fixture worker 真正
join、ACK 有效且持有的 child process handle 證明正常 exit；UTC 與 monotonic
deadline 任一到期、missing/mismatched ACK、crash、forced 或 incomplete 都不得成功，
也不得 force fallback／respawn。既有 IPC 目錄拒絕 recovery/rearm。IPC 信任目前
Windows SID，不防禦同 SID 或管理員入侵；child lease 到期不能當成 graceful ACK。

這個 private seam 只驗證 Windows transport 可行性。移除／替換 gate 是：沿同一
runner/launcher owner 證明 production descendant identity、uvicorn lifespan handoff、
全 writer drain、外部 owner、restart fencing 與 previous loaded release recovery，
並另行取得 runtime adoption 授權。未達 gate 前不得將 fixture receipt 投影成
全 writer quiescence、正式 stop capability、backup permission 或 R1 PASS。
邊界由 `backend/tests/architecture/test_r1e_fixture_boundary.py` 保護；沒有新增
canonical owner、market outward contract 或 accepted architecture debt。

## 4. Router

`backend/app/routers/`：

負責：

- HTTP schema。
- query/body validation。
- status code。
- service dispatch。
- outward response projection。

不得：

- 直接 import provider SDK/requests。
- 自己做 provider fallback。
- 自己重算 freshness/trading status。
- 擁有 market/business transaction logic。
- 直接 commit/rollback/flush。

Public canonical contract 不得隨意破壞；breaking change 必須有明確 consumer impact、版本或 migration window、cutover 與 removal gate。Private、diagnostic、migration-only surface 不因曾有 caller 就自動永久相容。任何暫留 compatibility seam 都必須登錄 owner、reason、consumer、scope、sunset condition、removal gate、negative test 與必要的 architecture debt。

## 5. Provider / Integration Layer

Provider adapter 負責：

- HTTP / SDK / WebSocket / subprocess。
- login / reconnect。
- subscribe / unsubscribe。
- bounded timeout。
- provider raw payload parsing。
- provider-specific error / entitlement normalization。
- 安全 source metadata。
- 轉成 Canonical Observation。

Provider adapter 不負責：

- 跨 provider priority。
- fallback。
- AI readiness。
- market decision。
- DB transaction。
- 偽裝另一 provider schema。

### KGI

KGI 可以有一個 shared isolated runtime，但能力分成：

```text
KGI Quote Port
KGI Data Port
KGI Account Port
```

它們可共用登入/runtime，不共用單一 capability health。

KGI bridge 的行情 transport retry／subscription restore 由已檢查的 SDK 2.1.0／2.1.2 實作負責；adapter callback 只發布 event，manager 不另啟重訂閱競爭流程。恢復超過 180 秒仍沒有結果時投影 `KGI_SDK_RECOVERY_UNVERIFIED`，不推定 SDK 已退出而再登入。EVENT_RECONNECTED 只表示 transport 回報；原期限保留至可接受的行情 callback，重複事件不能延長期限。已回報重連但仍無 callback 的逾期為 `KGI_QUOTE_RECOVERY_UNVERIFIED`；可接受的新 callback 能解除此降級，freshness／actual-trade qualification 仍由既有 contract 判斷。server quota/token、個別 symbol 權限、transport、freshness 分開；舊 process 的事件／EOF 不得修改新 process 狀態。輸出通道 EOF 但程序仍存活時保留 owner 身分並拒絕另開登入。partial facade cleanup 須關閉 quote worker 且確認 trading transport 已斷，constructor unknown／cleanup unverified 在原 bridge lifetime 封鎖重登入。這是 Source contract；正式採用另依 runtime evidence。

KGI resource health 讀取需求指定標的的既有 snapshot，不以 bridge process_running 宣稱 CONNECTED 或 LIVE；runtime_status 的 running 僅表示程序存活。此 read path 不觸發登入、訂閱或 repair。

TW 帳戶庫存由 Native 的既有登入取得。InventorySum(B) 的等待期限與靜默時間不足以證明完整。Native 發布同代帳戶快照，純讀 inventory-snapshot 可離線查詢，只有明示 inventory-refresh 或原自然採集才查 SDK。JobService 消費快照，Portfolio writer 在同一交易保存 receipt、revision、前值和有效投影。有效列可個別更新，明確零只關同一 key，partial 缺列保留最後證據。人工更正以市場、帳戶、股票、類型與方向區分，完整替換限明示範圍。無法證實先後的矛盾保留兩方。研究更正不回寫執行容量、策略或委託。US StockPositionReport 沿用原取得入口，完整回報只更新自身未綁定券商列。

Native 持倉行情與研究行情保留來源、事件及接收時間、session generation、單位和訂閱理由。JobService 只將合格成交沿原 KGI adapter 與 public quote transaction 投影。輪詢可能跳過中間成交，不據此合成完整分鐘。Portfolio API、OMI 和研究名單只讀持久投影，行情時間與持倉時間分列。

能力狀態可以彼此不同，例如：

```text
Capability A = available
Capability B = plan_restricted
Capability C = unavailable
```

這只是抽象語意範例，不代表 current runtime state；實際狀態由 runtime capability schema 與 live evidence 判定。

## 6. Canonical Observation Layer

Shared boundary：`backend/app/market_data/`。此 boundary 保存 provider-neutral typed contracts、pure resolution、Dataset Registry、Gateway ports 與 quality／health primitives；market-specific acquisition、persistence owner 與 consumer projection 留在各自明確 owner。實際 source、runtime、live 與 product adoption 狀態另見 [`CurrentImplementationState.md`](CurrentImplementationState.md)。

核心 contracts：

### InstrumentKey

- market
- symbol
- instrument_type
- venue / listing；listed instrument 必填，避免同 market/symbol collision

### SourceLineage

- provider
- source
- event_time
- received_at / fetched_at
- capability-aware authority class
- cache_hit
- provider latency optional
- raw contract version optional

### QuoteObservation

- instrument
- lineage
- trade_date
- last_trade_price
- last_trade_volume
- cumulative_volume
- open/high/low/previous_close
- currency
- trade observation state：unknown / awaiting_first_trade / indicative_observed / trade_observed
- quote status

### DepthObservation

- depth_capability: none / level1 / level5
- bid levels
- ask levels
- best bid/ask
- spread

### AuctionObservation

- opening / closing
- indicative price
- indicative volume
- provisional semantics

### BarObservation

- interval
- start/end time
- OHLCV
- finalization：provisional / final / corrected / unknown

`BarFinalization` 只描述該 bar／time bucket 的成熟程度，不代表 official daily 已發布。Market Session、item finalization、authority、release、reconciliation 與 freshness 的正交規則見 [`MarketTemporalContract.md`](MarketTemporalContract.md)；不得建立混合這些維度的 universal temporal enum。

### TradingStatusObservation

Instrument tradability 只表示標的是否可交易：

- UNKNOWN
- TRADABLE
- HALTED
- SUSPENDED
- DELISTED
- NOT_APPLICABLE

以下維度不可塞回 tradability：

- Market Session：pre-open、opening auction、continuous、closing auction、post-close、closed。
- Trade Observation State：awaiting first trade、indicative observed、trade observed、unknown。
- Regulatory Flags：attention、disposition、abnormal、restricted。

### ProviderResourceHealth

Provider resource health 保留獨立維度：enablement、connection、entitlement、operational request health、evidence freshness；不得用單一 status 壓平原因。同一 provider 的不同 endpoint／feed／capability 以 additive `resource_id` 分開識別；缺少 `resource_id` 的舊 producer 只作相容 fallback，不得覆蓋更精確的 resource-level evidence。

## 7. Resolution / Control Plane

Resolution / Control Plane 是 market evidence selection 的唯一 owner。

負責：

- provider policy registry。
- candidate collection。
- provider selection。
- fallback。
- realtime policy。
- lease lifecycle。
- cache policy。
- freshness。
- trading-status resolution。
- dataset health。
- repair planning。
- source-health aggregation。
- selected evidence lineage。

Public policy 使用需求語意，不直接暴露 provider：

- cache_only
- prefer_live
- require_live

Internal data requirement 不自動成為 public request enum。Outward request policy 由 [`OmiDecisionContract.md`](OmiDecisionContract.md) 管理，consumer 不得依賴 internal requirement 名稱。

## 8. Lease Lifecycle

### Viewer Lease

用途：Frontend selected symbol。

- persistent。
- heartbeat。
- user-view lifecycle。

### Research Lease

用途：AI / MCP `require_live`。

- request-scoped。
- bounded symbol count。
- bounded callback wait。
- request completion release。
- provider unavailable 時由 Resolver fallback。

### Collector Lease

用途：少量明確 bounded anchors。

禁止無界全市場 subscription。

## 9. Market-specific Services

### Taiwan

`backend/app/market/` 保留台股市場差異：

- TWSE/TPEX calendar。
- preopen/open/close microstructure。
- official close。
- regulation。
- futures/options。
- chips / broker branch。
- TW-specific dataset rules。

### United States

`backend/app/us_market/` 保留：

- US market calendar。
- premarket/regular/after-hours。
- corporate actions。
- SEC / FINRA / FRED integration。
- US-specific symbol / exchange / fundamentals semantics。

FINRA short-volume integration 使用來源專屬代號規則，保留 slash 後的股別／權證識別並映射為 dot notation；不得沿用會移除 slash suffix 的一般查詢代號正規化。數量以 Decimal 解析至六位小數，正式 dated refresh 必須驗證 header、日期、唯一 key 與 footer 筆數，任何無法無損保存或格式錯誤均整批失敗。Alembic 0100 將既有三個股數欄位改為 Numeric(24,6)；正式 migration 採用另由 Launcher 證明。SQLite 無法在六位精度 round-trip 的超大數值明確拒絕，不能靜默截斷。原 refresh transaction owner 原子寫入、更正同一 raw hash 可證明的 legacy slash-truncated identity，並回報 reconciled_symbol_count；失敗 rollback。含 fractional evidence 時禁止有損降回整數 schema。

FINRA 的 CQS 代號區分大小寫，例如 `TpC` 與 `TPC` 是不同證券；provider parser、持久化及 short-volume history 查詢保留此區別，不將小寫 `p`／`r`／`w` suffix 大寫化。這是 FINRA dataset identity，不代表已建立跨 provider 的優先股 alias mapping。限定重載只可更正同一日期／provider／market／raw hash 可證明且完整原檔不存在的舊 case-folded key；原檔內實際存在的大寫代號保留並按其自身原始列更新。依據 [FINRA 使用說明](https://www.finra.org/sites/default/files/2020-12/short-sale-volume-user-guide.pdf) 與 [Cboe CQS symbology](https://www.cboe.com/document/tech-spec/content/technical-specifications/cboe-titanium-u.s.-equitiesoptionsfutures-symbology-reference/us-equities-symbology)。

TW 與 US 都依賴共通 Canonical / Resolver，而不是互相複製 fallback architecture。

#### United States completed-session consumer boundary

美股completed daily的正式read／refresh owner固定為`USDailyOhlcvPlatform`。US market boundary負責instrument identity、calendar／release、provider acquisition與receipt + canonical bar transaction；Shared Gateway負責plan與mandatory reread，Shared Resolver／Quality負責final selection、fallback與decision usability。

- GET、AI、research、valuation、technical、watchlist、overnight／ADR與cross-market consumer只讀resolved bars或US stable projection，不得import `USDailyPrice`來選provider、判current或找previous close。
- Historical／point-in-time read以typed requirement的`requested_at`傳入raw receipt `available_at` cutoff；晚到backfill不會倒灌當時的research context。
- Public chart與daily history的legacy response shape只是canonical selected bars的compatibility projection；deprecated provider參數不控制selection，也不觸發acquisition。
- Explicit refresh固定走`read -> resolve -> plan -> acquire -> persist -> reread -> resolve -> postcondition`；provider fetch成功但persist／reread／expected-session postcondition失敗時不得回success。
- Daily provider inventory由V2 executable descriptors投影：Yahoo Chart是P1；Alpaca SIP historical bars是P2；Alpha Vantage Daily不在production inventory。Quote／Intraday使用獨立capability inventory：Yahoo P1明確標示`can_produce_live=False`，Twelve Data P2保留`PARTIAL_US_MARKET_VOLUME`，兩者只經`USIntradayMarketPlatform`、Shared Gateway與Shared Resolver。Twelve Data不進Daily production plan，source integration也不等於runtime／live acceptance。
- US Quote與Intraday Bars是分離的dataset lifecycle，但共用同一個application boundary。Read path只讀`us_quote_snapshot`或帶完整`market_intraday_bar_lineage`的persisted candidates；legacy無lineage row不得進Resolver。Refresh path才可執行bounded provider I/O，且必須在transaction commit後由Gateway reread再resolve。Previous Close與Volume Pace只能使用resolved Daily evidence，不得直接對`USDailyPrice`另做provider selection或同日`max(volume)`。
- Twelve 1m acquisition 在 tail bound 前只 defer 合法 PROVISIONAL forming minute；full raw receipt 與真實 event/fetched 時鐘保留，end==fetched 可持久化。Recurring CURRENT producer 明示啟用預設關閉的 `FreshnessRequirement.completed_bar`；US owner 提供交易日/session 時窗，shared policy 只判同時窗已完成格的 `0 <= cutoff-end < interval`。Gateway 實際 receipt cutoff 用於 acquisition、candidate、Resolver 與 quality，歷史 bars 不套最新格 freshness；bar dataset health 沿 candidate freshness，partial/rejections 優先。45 秒 producer cadence／due、180 秒 consumer stale、quote、bootstrap latest-available 不改成通用寬鬆 TTL。
- US completed-session intraday 的原 durable JobRun 每日每標的上限仍為 3 reservations、每輪最多 2 外呼。未使用 provider 優先；無 IO 的 plan 不可填滿時，僅允許已知正常返回的 incomplete、精確 resource receipt 且 cooldown 到期的 provider 有界重用。Unknown/interrupted、error、未知 commit 保留 reservation 並禁止該 provider 自動重用；原 DB lease、reserve-before-IO、15 分鐘 cooldown、retention 與總計費不重置。
- US intraday receipt ordering 由 `USIntradayBarTransaction` 同一 transaction 擁有：`us_intraday_observation_state` 保存每個 bar 最新 validated receipt 的時間與 content hash，canonical lineage 仍指向實際 materialization 的 immutable provenance。較新 compatible 同值觀測只寫水位，不觸發 analysis generation；已有 raw 的 exact replay 不寫相關表。比較使用水位與 stored lineage 的較新證據，不推算部署前未保存的觀測。0099 additive migration 安裝 per-bar delete cleanup；Yahoo minute maintenance 保留／還原 state beforeimage，無法證明 transfer 的 semantic rekey 回報 conflict。此為 Source 契約；正式採用需原 schema maintenance／Launcher gate。
- Quote refresh完成canonical reread後必須invalidate相關Intraday read model；Intraday snapshot revision涵蓋points、current observation與comparison reference，因此headline/truth變更不可被舊`since_revision`誤判為unchanged。US Daily／Weekly／Monthly與Intraday技術series由Backend Shared Technical Engine投影，帶algorithm／parameter contract；Frontend只能以backend authority顯示，缺失時維持unavailable。Backend calendar缺失時本機時間估算只供顯示，consumer acquisition／polling policy必須fail closed。
- Persisted reread必須重建evidence-owned session並保留selected provider descriptor limitations；current request session只表示caller需求，不得改寫舊evidence。Intraday raw candidate read與provider acquisition range分離：raw reader在總row bound內查35 calendar days；`recurring_current` acquisition只查1 calendar day／最多600 bars，`bootstrap_latest_available`才可查最多5 calendar days／1000 bars。Acquisition executor在交給Gateway前同時強制`max_bars`與operation `max_rows`，provider多回的資料不能靠Gateway最後才拒絕。Volume Pace的5／20-session historical baseline另由repository對Resolver-selected provider／source執行最多35 calendar days、20 sessions的canonical lineage aggregate query，不載入無界1m rows，也不另做provider selection。
- `us_quote_snapshot`定位為recent canonical quote cache，retention horizon定為30 calendar days；清理責任屬於US market maintenance/job boundary，不得放在GET、repository read或refresh transaction。Feature-off materializer將equity Quote／Intraday與US INDEX Quote／Intraday分成typed lanes；success postcondition由typed `USIntradayPlatformResult`依operation profile判定，Shared `MarketDataResultV1`不承擔US lifecycle語意。Requirement的typed `EvidenceTarget`明確分開`CURRENT`與`LATEST_AVAILABLE`：Recurring只在fresh且required fields完整時停止fallback；explicit `us.bootstrap_current_market_cache` tracked Job可在第一個usable latest-available candidate停止，但freshness仍維持stale／not-live，cache已滿足時零provider call no-op。Default bootstrap budget固定為16個normal-path calls加2個bounded fallback headroom，總額18；normal path涵蓋6個Index與2個Equity各自的Quote／Intraday lane。Operation ledger只計實際acquisition summary，persist／reread失敗則由typed post-acquisition error保留已知calls，不再於provider I/O前永久預扣整個symbol budget。Runtime summary除last result外，依lane + capability累積run／success／partial／failed／skipped、lock contention、duration、provider calls與refreshed symbols。三條scheduler仍共用non-blocking global lock；連續兩個interval因`materializer_run_in_flight`跳過同一lane是Runtime starvation blocker，Source階段不先重構scheduler owner。Retention registration獨立於materializer enable flag。這不授權full-market polling；runtime adoption、live cadence與擴大universe仍是獨立gate。
- US cash index volume的canonical invariant固定為`volume=null`與`volume_status=not_applicable`；Canonical producer、transaction與repository共同鎖住此規則。既有錯誤persisted rows只能經bounded、audited、reversible maintenance job修復，GET與consumer不得改寫或以`0`代替。Market-level六指數視圖由`app.us_market.market_indices`以同一caller-owned clock組合既有US Market Truth，固定順序為`^GSPC`、`^DJI`、`^IXIC`、`^NDX`、`^SOX`、`^VIX`；該aggregate不擁有provider selection、fetch、refresh或persistence，並由cache-only REST與`omi.decision.v4` `market.indices`共用。
- Completed-session executor只判斷expected session是否已有完整final OHLCV；Yahoo提供舊bar但缺expected session時必須標為stale／partial並繼續P2。Priority operation另外執行operation-wide symbol、external-call、provider-attempt與runtime budgets，單一symbol rollback／failure不得中止其他target。Daily persisted reader的`max_rows`是跨provider與unregistered rejection lane共用的總額，不能依provider數量放大。Provider winner、fallback與series coherence仍只由Shared Resolver決定。
- Full-market EOD的`current`／`partial`分類只接受與Daily repository相同的canonical eligibility：registered provider、row／raw receipt／Source Registry identity一致、parser contract相容、content hash一致、final／corrected OHLC、合法price relationships，以及依instrument區分的volume語意。Raw row存在但不合格只能形成partial diagnostic，不得被升級為current。
- Provider diagnostics與舊parser／storage helper可留在US-owned quarantine供遷移／診斷，但production consumer不得import；runtime rollout在source binding可用後仍獨立維持off，直到migration與launcher adoption另行驗證。

`us_consumer_canonical_daily_access` architecture rule封住AI、market與watchlist consumer對raw US daily ORM的回流。Source gate不代表runtime、live或product accepted。

#### Taiwan completed-session consumer boundary

台股 completed daily 的 public／research read owner 固定為
`TaiwanOfficialDailyBarRepository` 與 `daily_ohlcv_platform`。Repository 同時持有
official source identity、raw receipt、15:15 release qualification、active instrument
identity與deterministic duplicate reconciliation；consumer 不得再以
`MAX(market_daily_price.trade_date)`、raw row存在或自己的provider priority決定
completed session truth。

Sector historical benchmark 與個股／TAIEX 共用當次 requested_at receipt cutoff。
Canonical universe 可對最多 61 個指定日期批次讀取，仍逐日使用原 qualification、
candidate priority、membership denominator 與 overflow 拒絕；joined ORM rows 以
有界串流逐日解析，不一次 materialize 整段歷史。Bar identity 的 scalar fast path
僅接受 exact JSON scalar types，canonical JSON bytes 與四種 identity digest 不變。

衍生 consumer 只可從 canonical read port 取值：

- Chart、legacy daily routes、valuation、next-session、ADR、volume pace、technical、chips、derivatives、Radar outcome/automation/backtest、index contribution與stock market-cap使用resolved daily series／universe或market-owned freshness projection。
- Taiwan index headline由market-owned typed resolution統一選擇：active session可選current observation，post-close可選qualified completed-session evidence；REST summary、Dashboard與AI只投影同一resolution identity、selected lineage與change reference，不共用raw latest-row heuristic或自行重選provider。
- Taiwan index headline compatibility seam由`app.market.index_resolution.project_taiwan_index_headline`擁有，只服務尚未帶有效`tw.index.resolution.v4`的legacy cached summary，consumer scope限Dashboard與AI `market.indices`。Fallback必須使用`compatibility.current_data_core.v1`、保留`INDEX_HEADLINE_COMPATIBILITY_FALLBACK` limitation且不得確認official close；當production summary一律提供有效v4、runtime parity證明fallback為零，並由malformed／missing resolution negative tests鎖定fail-visible行為後移除。
- Official breadth從同一canonical daily universe聚合，並額外要求component receipt coherence；不另列TWSE/TPEX provider winner。
- Completed-session stock sector／ranking由同一次canonical snapshot同時取得selected rows、active-stock denominator與TWSE／TPEX coverage counts；AI層不得另查第二份universe或把ETF列入stock aggregate。
- Official index exact/series由`official_index_platform`經`MarketDataGateway`與Resolver讀取；series可以bounded preload，但每一session仍經相同resolution policy。
- Historical／future `trade_date`只可在Data Core boundary clamp；AI、MCP、Frontend不得自行重做release calendar。

`tw_consumer_canonical_storage_access` Architecture Guard v2以AST import-name規則封住
protected normalized models。正式repository／transaction owner仍可讀storage；outward與
research consumer重新引入protected model時必須直接失敗，不以broad allowlist或新增
consumer-side fallback吸收。

## 10. Shared Research

基於 Canonical OHLCV 的技術計算應優先共用：

- MA
- RSI
- MACD
- ATR
- KDJ
- Bollinger
- technical structure

市場差異只在真正會改變演算法語意的 policy。

## 11. Dataset Registry

Dataset Registry 是資料 lifecycle source of truth。

每個 production dataset 應能定義：

- dataset_id。
- market。
- owner service。
- frequency。
- expected-state policy。
- trading eligibility。
- refresh operation。
- refresh scope / budget。
- postcondition。
- health rule。
- stale rule。
- capability mapping。

用途：

- freshness。
- source health。
- repair。
- AI fill plan。
- scheduler ownership。

避免同一 dataset 的規則散在 freshness、scheduler、repair 與 capability registry。

Completed-session 全市場 EOD 使用獨立 durable coverage checkpoint：

- TW universe 是 active TWSE／TPEx ordinary stocks；repair 由兩個 official bulk source 擁有。
- US universe 是 active Nasdaq Trader non-ETF、non-test stocks；沒有 bulk daily provider 時，只允許 bounded、可續跑的 per-symbol shard，且不得宣稱單次全市場完成。
- checkpoint 保存 expected date、universe hash、current／partial／stale／missing、cursor、error budget 與 retry boundary；`JobRun` 只保存單次 execution evidence。
- cache-only GET 不得計算 provider freshness 或啟動 repair；scheduler-only full-market operation 不進 AI fill allowlist。

## 12. Freshness / Health

分三層：

### Provider Health

provider / capability 本身是否正常。

### Dataset Health

Canonical dataset 是否達到預期。

### Resolved Evidence Health

這次 request selected evidence 是否可用。

Persisted health 與 request-local health 可以分開保存，但 outward 必須有明確 effective semantics。

## 13. Trading Status

Trading Status 不屬於 Quote。

Quote unavailable 時，不得直接推斷停牌或 awaiting first trade。

Trading Status Resolver 可組合：

- official exchange / regulator evidence。
- broker provider hint。
- quote observation。
- market session。

官方 evidence 優先。

## 14. Provider HTTP Contract

`backend/app/http_client.py` 保持最低層 transport。

`backend/app/observability/provider_http.py` 負責：

- market/provider/resource/target identity。
- bounded timeout。
- timeout/rate_limited/blocked/failed/error classification。
- Retry-After。
- safe source URL。
- provider event metadata。

Provider HTTP 層不直接寫 DB。
Provider event persistence 由 service/job transaction owner 決定。

## 15. Source Health Persistence

Persisted source-health snapshot 與 request-local observation 不應互相取代。

建議 outward 可區分：

- request_health。
- persisted_health。
- effective_health。

GET read path 不應為了「讓 health 看起來新」隱性重跑全市場 provider refresh。

## 16. Transaction Ownership

- Query/read helper 不 commit。
- Provider adapter / canonical conversion / pure freshness helper 不持有 transaction。
- `upsert_*`、`refresh_*`、job worker、maintenance pipeline 是明確 transaction owner。
- transaction-owning service commit failure 必須 rollback 並 rethrow。
- provider telemetry persistence 不得污染 caller transaction。
- composite refresh 隔離單一 provider/symbol failure。
- 不提供「有時 commit、有時不 commit」的隱性 API；需要時拆 mutate / owning wrapper。

## 17. Account / Portfolio Plane

`backend/app/portfolio/` 不再被視為 Market Data provider branch。

Account Provider 提供：

- AccountStatus
- PositionObservation
- CostBasisObservation
- CashObservation

Sync rules：

- complete success 才 destructive replace provider-owned state。
- partial 保留未確認 state。
- 503/unavailable 保留既有 state。
- confirmed empty 才真正清空 provider-owned holdings。
- unknown cost 不轉 0。

Portfolio Valuation 永遠透過 Market Data Resolver 取得市場價。

## 18. AI / Capability Contract

`backend/app/ai/` 擁有：

- target resolution。
- capability selection。
- bounded query plan。
- evidence projection。
- decision core。
- answer contract。
- continuation/fill plan。

AI 不直接選 provider。

Capability Registry 必須有 contract test：

```text
advertised capability + scope
=> projection exists
```

Refreshable capability 另要求：

```text
=> refresh operation exists
```

`omi.decision.v4` 維持 public business contract；底層 provider/canonical migration 不應迫使 HTTP/SSE/MCP 分叉。

台股 legacy intraday 的 `read_taiwan_intraday_bars`／`project_taiwan_intraday_bars` 保留為 range／response 相容 adapter：讀取只委派 `TaiwanBarService`，不再建立另一份 read requirement、provider selection 或固定分鐘完整度算法。`range=1d` 使用 canonical current-session snapshot；其他 range 使用同一 Bar history owner。Registry／catalog 的公開 read callable 維持 adapter 路徑，語意 owner 為 Bar service；acquisition 仍由原 platform／transaction 擁有。

Current-session coverage 的 `session_completed` 是 session axis，和 snapshot phase、item finalization 分開。AI 的 total／returned／truncated 取自完整 snapshot 與實際投影，不以裁切點數改寫 coverage。close-tail 與明示 TW history refresh 在寫入後略過最近快照 TTL 回讀並更新 current snapshot；工作回傳成功不代替 coverage。Radar outcome 的 OHLC fallback 讀 canonical daily Bar projection，只有 final／corrected 且日期符合才可採用，不能在 consumer 將尾端分鐘當作正式收盤。

US off-session intraday 由交易日曆決定最近已收盤的 regular session，即使 cache 完全為空或只有較舊日期仍保留 expected date／slots。其完成時間使用 regular close（含 early close），和 Daily 發布緩衝分離。`POST /api/us-market/intraday/{symbol}/refresh` 可明示 `trade_date`，共用既有 bounded historical acquisition；cache-only GET 不因此取得副作用。全市場分鐘線調度與跨入口工作協調仍依 active exec plan 進行，這些契約不代表全市場 acquisition 已啟用。

US Today 的 `us.chart.session_summary.v1` 由同一 Market Truth component generation 投影，透過既有 Intraday read response 提供。摘要固定使用 selected session 的 canonical 1m 序列，成交量以股、成交值以 USD 呈現；均價沿用 Shared Technical Engine 的分時段重置。昨收沿用已解析 close roles 並核對 series 的前一交易日，昨量只取同次 resolved Daily 的 exact prior session。相對量沿用既有 bounded historical volume reader，只在 regular scope 提供。缺分鐘量、部分市場量、baseline 不足、stale 及指數量能不適用均保留限制；分鐘成交量不得代替單筆成交或五檔。摘要與比較資料納入 snapshot revision；取得摘要不刷新 provider、不寫入 DB，不另建 polling 或 provider selection。

## 19. Frontend / MCP / Kuro

US completed-daily technical 的 acquisition dependencies 由 capability resolution registry 按 scope 定義；gap scan 與 fill planner 只把 materialized upstream 映射到 US dataset owner，不另存 technical-to-dataset mapping。單股 trusted explicit fill 沿用 `daily_rollout` 的 operation-local CANARY 與既有 Platform/Gateway/transaction/mandatory reread；授權不接受 tool args 指定，不改 global allowlist，full-market scheduler 仍要求 global ON。Priority repair 共用此 operation scope 建構器，call/timeout budget 仍由既有 operation 與 Gateway 執法。

US research 的 explicit `trade_date` 表示 exact completed/released daily session，讀取以該日期截止並沿用同一 technical engine；尚未發布、非交易日、缺指定日 canonical evidence 分別保留 typed reason。Historical weekly/monthly technical 暫回 unsupported，不冒充 daily 或回捲其他日期。這是以本次可見 canonical cache 回看指定 session，並非還原當時收到哪些資料的 point-in-time replay。Corporate-action completeness 與 benchmark quality gates 維持原規則。

### Frontend

只呈現 backend contract 與發出 viewer intent。

台股 surface 的 current request lifecycle 採 demand-driven owner：

- Chart 先讀 canonical Bars 並立即繪製；Technical series 以同一 `session_scope` 非同步補強。History pin response-local `series_revision`；Current Session pin limit-independent `current_session_coverage.snapshot_revision`。Technical 的 calculation window 必須完整，response `limit` 只能裁切回傳 points，不得縮短 MA／VWAP warmup 或重選 session/provider。
- Technical report 與 Chart loading/error state 分離；volume pace 是明示 opt-in 的延後成本，預設 detail technical request 不等待它。
- Ranking 與 Radar 各自擁有 request lifecycle。Watchlist 順序先讀輕量 canonical snapshot；Radar 先讀 persisted snapshot，只有 active surface 才做後續 cache-only enhancement。
- Ranking／Radar 的 current-session price overlay 只讀 `TaiwanBarService` Unified Bar；不得回接 legacy `get_intraday_trend`／`tw_intraday_platform`。Radar persisted snapshot 404 應結束初始 loading 且不顯示錯誤；cache-only current computation 只能由既有 60 秒 enhancement lifecycle 延後執行，避免與個股 Chart critical path 競爭，且不得 refresh、enqueue 或寫入。MA／volume-MA／threshold defaults 由 Backend settings owner 解析，Frontend 不固定覆寫。
- Secondary detail、data panel 與 overnight context 由 viewport／展開需求啟動；未 demanded 的 surface 不建立 request。
- GET/read path 只做 cache-only revalidation。stale、partial、release-ready 或 missing 只能揭露狀態，不得由 `useEffect` 自動轉成 refresh／backfill POST；provider command 必須是明示使用者動作或 Backend scheduler owner。

上述 lifecycle 是 consumer cutover contract，不改變 freshness、session、resolution、repair 與 provider routing 的 Backend ownership。

### MCP

thin adapter，只轉送 public contract。

### Kuro

consumer，只負責 persona/workflow/presentation。

三者都不得：

- 直接讀 OMI DB。
- 自行 call market provider。
- 自行做 freshness/fallback/trading-status inference。

## 20. Migration Strategy

Market Data Foundation 採 Strangler Pattern。

### Phase 1 — Contract

新增 canonical contract，不改 runtime behavior。

### Phase 2 — Provider Shadow

同一份 bounded provider input 同時產生 legacy 與 canonical shadow；shadow 不改 outward selection。

### Phase 3 — Resolver Shadow

比較 legacy selection 與新 Resolver selection，保留差異、lineage 與 fail-closed gate。

### Phase 4 — Controlled Acquisition

需要 live evidence 時只能透過 policy 允許的 bounded lease／acquisition port；read path 不建立無界 subscription。

### Phase 5 — Consumer Cutover

依 bounded consumer slice 切換 backend API、AI、MCP、Frontend 與其他 consumer，並驗證 outward parity。

### Phase 6 — Dataset Registry

把 dataset lifecycle、refresh bounds、health 與 projection 對齊 executable registry；不另建重複 business inventory。

### Phase 7 — Capability Validation

Architecture／contract tests 保護 advertised、refreshable、supported 與 decision-usable capability 的 truthful projection。

### Phase 8 — Legacy Removal

Migration 完成條件同時包含 new path works、production consumer 已切換、old production path unreachable、compatibility seam 有明確處置，以及相關 architecture debt 被移除。最後已記錄的 implementation checkpoint 不放在本文件，統一由 [`CurrentImplementationState.md`](CurrentImplementationState.md) 導航。

## 21. 驗證層級

至少建立以下 contract tests：

- Canonical serialization。
- KGI TW / MIS adapter。
- 適用 market/provider adapter 的 canonical conversion 與 failure contract。
- Resolver primary/fallback。
- require_live / prefer_live / cache_only。
- Viewer / Research Lease lifecycle 與 bounded ownership。
- Trading Status。
- Dataset expected / stale / not-applicable。
- Provider / Dataset / Resolved Health。
- Capability advertised/projection consistency。
- Account partial/503/unknown cost。
- API/MCP contract inventory。

跨 Market Data Foundation 修改後，使用 repo safe validation wrapper 與最接近 regression tests。

## 22. 後續拆分原則

大型檔案只按穩定責任拆，不按行數拆。

優先抽離：

- provider IO。
- canonical conversion。
- resolver。
- dataset lifecycle。
- pure research projection。
- outward schema conversion。

避免同一批同時：

- 重寫 provider。
- 改 public route。
- 改 DB。
- 改 frontend。
- 刪 legacy compatibility。

先建立可驗證 seam，再逐步 cutover。

### Taiwan stock comparison reference

台股比較基準由 `quote_depth.project_taiwan_quote_evidence_bundle` 擁有，使用 additive typed `change_reference`。既有 quote evidence bundle 在同次 cache-only daily read 讀取最多兩筆 canonical daily bars，不新增 provider acquisition、cache 或寫入。Provider `previous_close` 保留原值。官方 close/change 或同 session 的 resolved quote 可建立基準數值；只有核對前一交易日的 canonical close 相符，才能確認 prior-close 日期與類型。缺少該證據時保留 partial 與未知日期；官方有效基準不同於前收時標記 exchange reference，不推論 corporate-action 原因。`lineage` 與 `prior_close_lineage` 分別保留數值來源與日期核對證據。

REST quote-depth、legacy Chart quote-side、Today、Depth/Auction、AI/MCP 共用此 projection。`applies_to_trade_date` 表示適用 session，與基準歷史 `trade_date` 分開；Depth/Auction 用途另核對 selected component 的 event date。Legacy Chart 的 `previous_close` 僅作 resolved reference 的 presentation alias，並附完整 `change_reference`，不回寫 provider evidence。Bar/Technical 契約維持原責任，Frontend 不以 daily close/change 重建缺值。ADR comparison 從同份有界 daily evidence 依 trade_date 選最新有效 row，不依賴兩日序列的排列位置。Reference research eligibility 與 price availability 分離；盤後價格確認使用 session/official close evidence，不以 actual-trade availability 替代。


### 台股 breadth 對帳、門檻與價格前態

`tw_breadth_projection.project_breadth_coverage` 擁有 additive 接收／可分類比例與獨立 partition 投影。Canonical unknown 不含 missing；Dashboard legacy unknown 包含 missing。Dashboard 的舊 coverage_reason_counts 只保留摘要相容投影，細項由 classification_reason_counts 承載；移除舊摘要的 gate 是 Dashboard/MCP consumer 採用新欄位並完成版本遷移，禁止再把細項加回舊摘要加總。

`MarketBreadthObservation.limits` 是 actual-trade 對交易所門檻的觀測計數及各側可判定範圍。只有非空 universe 全部可判定，outward limit_up_count/limit_down_count 才有精確值；缺門檻不轉成 false/0。方向、limit、資料接收與 decision usability 分開。分類子原因核對 mapping_error、reference_price_unavailable 與 actual_trade_unavailable；缺少參考價或實際成交價不等於代號映射失敗，也不由無成交推論停牌。

逐股價格前態存於既有 current breadth snapshot 的 typed companion JSON，與原 observation/receipt 由同一 transaction owner 保存。Public quote repository 的 shared current-stock reader 合併同日、同 venue 的 MIS quote actual observations 與 breadth companion，逐筆核對原 receipt/hash/source；acquisition 與 cache-only quote consumer 共用此讀取結果。Provider 接受明確前態，不持有程序全域價格 cache、不讀寫 DB。缺少本次成交價不清除最後真實成交；carry-forward 保留原價格時間與 receipt，不以本次接收時間更新原價格 freshness。最新 observation lineage 與價格 lineage 分開投影。沒有可信歷史前態時保持缺值直到取得新 actual evidence。

Current summary 的既有 mutex 只包住 transaction port 的完整 persistence callback；proxy 只 lock／計時／delegate，commit／rollback 仍屬 `TaiwanCurrentMarketTransaction`。Executor build、provider acquisition、Gateway 與 summary reread、response 在 mutex 外。`summary_mutex_wait` 累計 callback 等待次數與時間，`canonical_persistence_callback` 記錄整個 callback，不等同 SQLite 持鎖時間。原 owner 在 SQLite 尚無 physical transaction 時取得 `BEGIN IMMEDIATE` admission；外借 physical transaction 不清除、不重播。Canonical 同 key 的 fetched precedence 與 SourceRegistry health clocks 在原交易內重新讀取，比較限原 provider/source/identity，不建立全域時間排序。

Breadth scheduler 的 stock companion 由 selected canonical raw receipt 載回並核對 source/parser/hash，不再從 mutable provider cache 依 market 貼 lineage；每個 selected venue 最多讀一份 payload。Carried trade 另以有界批次 metadata 驗其原 receipt，將 snapshot A 與 actual trade B 一起保留於既有 component sources/IDs；個股 received time 與 price time 不改標 aggregate 時間。單股 B 無法證明時保留值及原時間，以 null raw component、原因、既有 `lineage_complete=false`／partial quality 表達，不拖垮有效 aggregate 與其他股票。Selected A 結構性證據錯誤仍拒絕；DB／commit 錯誤不吞掉。Minute＋stock derived state 仍在原 scheduler 同 transaction 提交／rollback，且在 summary mutex 外；不新增 cache、schema 或 transaction owner。

Minute-state derived v3 依成交額所屬 component 的 event minute 檢查 bucket coherence；舊 breadth 金額不得隨 index refresh 變成新分鐘觀測。分鐘差額要求相鄰 bucket、兩市場資料齊全、來源／scope／semantics 可比較且各自累計不倒退。Read path 對既有 rows 同樣檢查 lineage/coherence，不重寫歷史 DB。

盤中 current index 與 completed official close 分開；official close 缺失保持 null。TAIEX canonical daily source 可由既有 official index repository 讀取，仍驗證 receipt、發布時間與日期。盤前估算使用獨立 indicative lane，TPEX 股數由 dated issued-shares owner 提供。技術報告須有明確 complete-prefix/session coverage 才使用開盤區間與量速；未知 coverage 不等同完整。AI 保留 current-session coverage、materialization policy 與按 capability 區分的 acquisition diagnostics，cache-only 不觸發補洞。前日收盤缺少足夠公司行動確認時，不替代當日比較基準。

Migration 20260908_0082 為 additive nullable companion 欄位。Current repository 的舊 schema read seam 僅為部署遷移窗口：缺 companion columns 時 defer 欄位並返回未知，不能在 read path 自動升級；所有支援 DB 採用此 revision 後移除 seam。Persistence 需要完成 migration。

官方日線 breadth 沿用 official_breadth_platform/repository，`read_taiwan_breadth_lanes` 在 completed-session 需求下提供 shadow 比較；active_ordinary_stock_universe 不替換 current registered universe。Legacy completed breadth entry 改走此 cache-only owner，逐股 ±9.5% heuristic 不再輸出 exact limit count。TWSE MI_INDEX 股票合計沿用既有 RWD official-daily descriptor/acquisition，日線 transaction 同時保存 typed published breadth companion 至獨立 snapshot，與 raw receipt 原子提交。讀取只載入小型 canonical payload 與 receipt metadata，不載入 raw_text、不解析大型原文、不寫入；需同日、發布時間合格、可信官方來源及 requested_at 可見。其 scope 為交易所股票欄所有已公布分類，不與 registered/active-stock 範圍混用。官方 lane 可提供此 aggregate，current_registered 主卡 selection 維持原範圍；aggregate 不可用時保留 daily-derived evidence 與限制。

`PublishedBreadthLimits` 表示交易所公布的合計，與逐股 `BreadthLimitObservation` 分開：不以 aggregate 填造 evaluated_count。精確漲跌停與整體 breadth 的 partial 狀態可並存，完整總數不等於所有研究證據可用，也不由 session close 單獨推導 finality。前端只做 exact/observed/unconfirmed 呈現；有可判定樣本的 observed zero 顯示 0，零可判定樣本維持尚未確認。Coverage、scope、來源與官方比較可展開，影響主卡解讀的狀態維持可見。

0083 正式採用前的 schema compatibility 僅允許略過尚無 published snapshot 的讀寫，回傳 persistence limitation；正式 DB 全數採用後移除此 seam。既有 receipt 不由 GET 自動回填，需受控重新處理或後續 acquisition。TPEX published aggregate 仍未接入，缺精確來源時保持 unknown。

整合驗證補充：TWSE published breadth 的純解析與 typed payload 位於 `app/parsers/twse_published_breadth.py`，read repository 不反向依賴 provider adapter。Completed Dashboard 保留 resolver 允許的 partial facts，並沿用 official breadth projection 的 aggregate scope／精確合計與 usability。新增 price-state reader 的 schema inspection 使用 session-owned connection，避免 Engine inspector 干擾尚未提交的 SQLite transaction。

### 台股單股 intraday consumer demand

明示 viewer／AI command 共用 `jobs/taiwan_intraday_demand.py` 的 consumer episode，materialization 沿用既有 bootstrap JobRun type。AI 委派後不另包 generic refresh job。SQLite 的 active demand partial index 保證新單股 identity 的 concurrent admission。PostgreSQL 隔離驗證使用同條件唯一索引。`_require_index` 在 PostgreSQL 另檢查實體索引是否有效、唯一、可立即執行且符合欄序與條件。無法辨認的索引或 dialect 保持 unavailable。Migration 可接受 baseline 已建立的索引。Retry dispatch 使用 DB compare-and-swap。索引尚未採用時 command fail closed，純讀不修復 schema。舊 multi-stock operator target 不納入此去重或 consumer status allowlist。

Viewer retry 只由有效 heartbeat 觸發，caller deadline／external-call budget 不因背景執行而增加。Provider backoff 保存在 episode；實際 IO／寫入量與保守 budget reservation 分開，未知量為 null。Materialization outcome 必須重讀原 symbol/date 的 canonical Bar snapshot；partial coverage 不推導 live 或 decision readiness。Status GET 只做 redacted projection，continuation 使用原日期與 cache-only reader。

此 slice 仍依賴 single-runtime-owner：既有 startup interrupted-job cleanup 不具跨 worker owner lease，不能以 admission index 宣稱多 worker lifecycle 支援。正式 schema／runtime／provider／consumer 採用另行驗證。

### 台股盤中 factual ranking 與同時間量能 comparison

`tw_intraday_state._ranking_eligibility` 是 screening 與 group day-return 的共同 owner。正常盤 `change_pct` 使用同交易日、實際成交、有效參考價、內部一致漲跌幅及完整 lineage 的觀測；事實可排名與 90 秒 decision freshness 分離。超時資料保留 event/receipt time、age、current/delayed/stale，不能提升為 research/decision/execution usable。Rolling 5m/15m 與其餘既有 metric 仍保留較嚴格 freshness/support gate；日漲跌幅放寬不擴及它們。族群 coverage 用同一 factual eligibility，保留 member freshness counts、oldest/latest event 與既有 minimum coverage/member 門檻。Dashboard 只投影這些結果。

`taiwan_market_state` 擁有 `tw.market.volume_comparison.v1`：venue、universe class、trade-value semantic class、authority class 共同定義 same-minute comparability，獨立檢查 value/lineage/minute coherence。MIS `registered_universe` 與 `full_market_registered_stock_universe` 僅在來源與 breadth contract version 可證明 active StockMaster ordinary-stock universe 時共享 comparison class；`full_market` 與 official daily `active_ordinary_stock_universe` 不自動合併。Raw scope、semantics、authority 與 receipt lineage 不改寫。

Current breadth 與 completed breadth projection 都保留 typed `trade_value_is_estimate`／semantics／canonical lineage。Current volume composer 僅合成同日期、同分鐘、同 scope／semantics／authority 的 TWSE＋TPEX components；authority 缺少、非 bool、混合或 receipt event minute 不一致皆 fail closed。兩個 estimated components 的 current／estimated value 可以完整，但 official value 保持 null；historical baseline readiness 獨立，沿用原 lineage／semantic／authority guards。Minute bucket 標為 13:30 不會抹除原始 component event 為 13:32 的不一致。

量能 diagnostics 分別提供 raw/canonical scope、semantic、authority、value/lineage、日期、分鐘及市場缺口，附逐 session 排除原因。Legacy `scope_mismatch` 保留為 canonical scope/semantic/authority 任一不符的 session 聯集計數，並非 raw scope mismatch；細項可重疊，不能直接相加。唯有真正足夠的 5/20 個可比較樣本才產生 pace ratio；consumer 不補算、不改標 history。

量能代表性由同一 Market Service 的 `trade_value_qualification` 獨立判定；`trade_value_complete` 仍只表示兩個 venue 的數值與既有時間／scope／lineage 合約可對齊，不保證全市場代表性。MIS 估值須有明示完整 acquisition、零 failed／skipped、無 fallback，且收到的 universe 數量與 Canonical reason partition 一致；有效成交價分類加上 verified no-trade 必須覆蓋整個宣告 universe，不能以 directional ratio、receipt 成功或缺值補零代替。未達資格保留金額、estimated authority 與原因，`trade_value_status=best_effort`，5d／20d 比值為 null、decision_usable=false。官方值仍遵守原 authority、scope、lineage 與同期可比性合約。

原 minute-state persistence owner 將該次估值證據附在既有 `component_sources_json` 的 trade-value owner 下；讀取時重新判定 current 與每個歷史樣本，不改正式歷史資料、不拿今日 acquisition 替舊樣本補證據。缺證據的 legacy estimates 排除於 baseline，保留逐 session 原因；`qualified_sample_days` 與 typed qualification 穿過 response round-trip。Fallback composer、persisted direct branch 及 AI 委派共用此資格 gate，consumer 不另建政策。

### US 分類與 EOD 樣本分布

`us_market.classification` 與既有 full-market EOD coverage 共用 catalog 的 active 普通股 Universe filter，排除明示 ETF、test 與 inactive。分類在同一 Universe 中按 fetched_at、provider、id 決定每個 symbol 的單一 profile；保留 provider 原始文字與時間，空值／unknown 不偽裝一般分類，生效日期未知，也不宣稱 GICS／SIC 授權。

美股 EOD 排程透過 `USDailyOhlcvPlatform` 與 Gateway 解析同來源、相鄰交易日的已完成日線，由 `us_market.sector_distribution` 產出市場廣度、分類、成交量與價格變動證據。覆蓋率與分布由同一個 EOD checkpoint 發布。名錄須有對應交易日的證據，當前 catalog 只能當代理樣本。成交價、供應商報零成交、全日停牌與開盤前停止交易分開計算。停止交易須有證券與交易所身分、生效日和可回放的公告原文。價格缺口已交代仍可能缺少分類、可比前收或公司行動證據，不能據此推定完整或可交易。

API、`omi.decision.v4`、MCP 與 Dashboard 經既有市場 dispatcher 讀取相同發布結果。GET 不重掃整個市場。缺少快照回 unavailable，逾期、需要修訂複查或驗證政策不明則保留原日期與 stale 原因。全市場資料用於市場脈絡。美股一般研究沿啟用的分類自選股，固定名單另依當日凍結集合完成研究。排行依同一截止時間批讀證券身分與日線候選，分頁只限單次讀取規模，逐檔仍由原 Gateway 判定資格與來源。

### 主資料庫遷移的隔離邊界

正式主庫由 Launcher 啟動的 Backend 根據本機發布設定採用 PostgreSQL；2026-12-12 的已記錄採用證據見 [Current Implementation State](CurrentImplementationState.md)。未發布的開發環境沿用 SQLite。PostgreSQL 的 Alembic 版本鏈由 `backend/postgres/` 管理，使用私有 `omi` schema 與獨立版本表。載入工具只接收已發布的一致 SQLite 備份，驗證後將原始欄位複製至 `stage`。暫存、應用結構、正式採用是三個分開的狀態，任何暫存收據都不能授權 API 啟動。Execution Journal 獨立維持原有儲存。

PostgreSQL 交易測試以 READ COMMITTED 及有時限的 advisory lock 保護排程、研究與美股行情寫入。業務交易仍由既有 owner 提交或回滾。SQL 表達式與版本化函式保留舊有文字 JSON 的查詢方式，欄位原文與證據雜湊不因讀取重寫。Journal 在目標預設拒絕維護 permit。這些過渡介面由 DB owner 負責，待正式儲存、消費端、歷史還原與回退均驗收後，才可移除 SQLite 相容路徑。

遷移工具可在未發布的應用結構內逐批載入已驗證的歷史資料。批次收據與資料同交易提交，舊快照之後的新增、更新與刪除另與停寫來源對帳。PostgreSQL 發布收據由維護 owner 持有，記錄停寫來源、對帳與回退演練指紋。應用連線以 Launcher 設定的發布識別核對 cluster、database、schema、版本與登入角色。研究 Journal 的保留工作沿既有排程使用專屬登入，交易內的 permit 僅涵蓋指定列與操作。建立 schema 或驗證歷史批次均不開放正式 writer。

PostgreSQL 啟動時會先核對排程維護身分。封裝版的 SQLite 路徑沿用 Launcher 的使用者資料目錄。若設定 PostgreSQL 發布 UUID，Backend 會檢查資料庫 driver 與實際連線身分。原 Launcher 的 PREPARE 可由獨立連線取得 PostgreSQL 的原生交易鎖，逐一確認業務表及序號已鎖定，持有到原程序結束或取消。這項能力已在隔離資料庫驗證，正式採用狀態見遷移執行紀錄。

### 本機主庫發布與回退

`scripts/omi-postgres-release.ps1` 使用遷移 owner 驗明的 Docker Desktop 叢集、loopback 映射與本機 DPAPI。Rehearse 封存應用來源與雜湊，另建驗證庫測試唯讀、兩種登入、重啟鎖、跨程序寫入與讀回。PublishReadOnly 要求來源仍持有寫入鎖、最終對帳及回退收據相符，並從停寫副本與 PostgreSQL 分別呼叫既有業務讀取路徑。發布 UUID 與保護檔由同一 Windows 帳號保管。啟動時按原容器 ID 查詢實際連接埠，無法讀取已發布的設定或驗明角色時拒絕啟動。切換標記存在但缺少發布 UUID 時拒絕回到原 SQLite。EnableWrites 再驗讀後才授予業務及保留排程所需權限。正式連線不具 stage 權限。

報價的歷史時鐘若缺少唯一時區證據，保留原列、關聯及原始文字，captured_at 留空。消費端不得推定新鮮度、以排程時間補擷取時間或用於時間敏感決策。研究 Journal 維護仍受資料庫 trigger 與專屬角色約束。

2026-12-12 的遷移收據與回退版本由原發布 owner 保管。從專案根目錄驗明 `data/.omi-primary-publication` 與 `omi_release.main_publication` 一致，再定位 `data/pg-maintenance-<publication>/migration-20261212/`。同層的 `backup/` 留存還原測試收據。封存清冊 `inventory.json` 記錄原路徑、SHA-256 與搬移去向，歷史快照的輸出路徑只記錄當時作業。`stage.json` 與 `release.dpapi` 只供同帳號維護使用，維持私有 ACL。檢查 Docker 身分可用 `scripts/omi-postgres-stage.ps1 -Action Check -Workspace <封存目錄絕對路徑>`。不得重跑發布或開寫步驟來驗證封存。若另做 RestoreTest，依 owner 要求另給空的私有備份目錄。

應用回退時，從該發布的 `rollback_rehearsal_sha256` 比對封存根下的 `rollback-*.json` 檔案雜湊，依收據的 `bundle` 及 `manifest_sha256` 驗證 `recovery-*/manifest.json` 與其每個相對檔案。先在隔離位置驗證版本、相依套件、現行 schema 與讀取路徑。`evidence/previous-rehearsals/` 僅供查核。演練設定已移除，正式的 `data/.omi-*`、環境設定及獨立 Execution Journal 保持原位。

開寫後若有問題，由 Launcher 停寫並確認退出，保留 PostgreSQL 及受保護的發布設定。逐檔核對回退版本 manifest，僅以可讀取現行 schema 的已驗應用版本換版，不覆蓋工作樹其他修改、不把演練庫設定帶入正式環境。先檢查發布身分，再由 Launcher 啟動並比對業務資料與排程。若版本不相容則保持停寫。原 SQLite 只在遷移驗收期間保留，禁止把新寫入的精確小數降精度回寫。

RestoreTest 將同一個 PostgreSQL snapshot 的業務、版本與發布資料備份到專用私有目錄，還原至另一個資料庫並核對各表筆數、發布指紋與約束。還原庫 OID 不同，不能直接拿舊發布收據冒充原主庫。驗收後若依授權移除所有副本，收據只能證明曾經還原成功。主庫損壞時無法用收據或相容應用重建資料。清理 stage 的歷史列仍保留權限隔離、遷移收據及 omi_release 中的時間證據。獨立 Execution Journal 不屬於主庫清理範圍。
