# 台股技術研究與 Price Map

## R2 B/C 指標的原 owner 接線

Keltner、SuperTrend、Williams %R 與 Squeeze 的公式放在原 shared technical series；TW 由
TaiwanTechnicalService 使用相同 bars／參數／price basis 計算，US shared engine 使用市場 profile。
Keltner 為 close EMA（SMA seed）加減 Wilder ATR；SuperTrend 用前一方向與當前 final bands 判斷，
初始方向為 -1、上行為 +1。Williams %R 是同窗未平滑 RSV - 100，零區間為 null，不能算獨立確認票。
Squeeze v1 明示 BB population stddev、EMA/Wilder KC、strict inside/outside/neutral、解除與線性回歸動能；
不宣稱與 TTM／LazyBear 完全相同。數值輸出四位小數，遞迴 state 保留原精度。

Keltner／SuperTrend／Squeeze 依賴 full seed，Williams 依賴 rolling window。無效輸入可使數值重新暖機，
但不能因此解除 seed 缺口或價格基準限制。US 仍保留 market profile 的 corporate-action／facts gate。
Snapshot／series／detail 使用同一 catalog；新方法在 evidence caller 為 opt-in，舊 implicit 集合不擴張。
Chart service 的全方法計算可回傳新序列；Frontend 只呈現匹配參數的 Backend 值，缺值不重算、跨缺口不連線。
Squeeze evidence 尚未接專用圖表／scanner；此項 source 能力不能代表正式產品路徑已驗收。

<!-- phase4-current-start -->
## 原JobService的history容量與公平性

Fresh admission與paused continuation共用既有JobService的單一history Future容量；選定的continuation在lock外validate／submit期間亦保留容量。既有paused容器保留等待operation FIFO，持久恢復按paused更新時間／ID穩定排序；較舊Job的新一輪不能超越已等待operation。不新增queue、ledger、executor或worker。
同pass已知history名額滿時不逐筆validate→submit→capacity exception回放，其他種類沿原規則。TW EOD開始前優先、一般queue不必清空；reservation finally保留completion早到、EOD容量拒絕及可恢復pause先abort/resume的喚醒。仍paused／terminal closed不迴圈忙重試，invalid descriptor整批驗證／provenance契約保持。這是Source invariant；正式等待時間與吞吐需另量測。
<!-- phase4-current-end -->

## 責任與參數

按需讀取使用 `TechnicalReadScope` 與原 indicator method catalog。日線 ATR／ADX／DI 共用
`atr_dmi_adx` method，OBV 為 `obv`；明示 `intervals=["1d"]` 不讀週／月，不建 Price Map／
benchmark。未指定週期的舊 indicators caller 仍回日／週／月；advanced-only caller 只讀真正
依賴的日線及 methods。`technical.structure` 的既有 daily-derived shadow 保留必要日線依賴，
report 只建所選週期，不改策略或評分。不同能力的 scope 不互相偷偷擴張。

網站可在台股圖表、技術報告及價格地圖的 GET 明示 `terminal_view=true`。
日、週、月 K 線保留完整計算的識別、熱身、資格、缺口與對齊指標，省略未顯示的逐日證據清單。
技術報告先完成證據檢查，再移除 `input_quality.day_states` 中的重複明細。
明細為空不能推論無交易或資料完整。需要逐日證據的使用者沿用預設完整回傳。
價格地圖使用與完整模式相同的截止時間、快照版本與結構檢查，只讀指定週期，
省去另外兩個週期及其比較研究。AI、研究 Journal 和預設 API 保留三尺度比較。
兩種模式皆不觸發資料更新或快照發布。

台股看盤的 `quote-depth`、歷史日週月圖表及僅含指數的摘要，美股個股 `truth`
與主要指數，可用 `terminal_view=true`
同步借用已完成過讀取的 PostgreSQL 研究程序。只接受 Launcher 核准的相同發行版本、
相同資料庫發布身分和未進入交易的原始 Session。圖表限未指定起訖的 500 根以內，
帶入本次解析的指標參數，回傳時核對標的、週期、資料版本和參數版本。
台股完整市場摘要保留原讀取。美股指數沿用主服務的共用快取與鎖，只有未命中時
才借空位讀取同一截止時間的六個指數。回傳後核對市場、標的順序與截止時間，
聚合仍由原服務完成。已完成交易日的研究查詢不使用這條路徑。
同時最多借兩個空位，保留池內最後兩個名額給研究任務。沒有可用程序、讀取失敗或
驗證不符時仍由原服務在本次請求內計算。此處不建立工作、不保存行情、不更改資料來源。
手動重讀、交易核對和原有完整報價 API 維持原路徑。

群組完整排行在網站要求 `terminal_view=true` 時，漲跌幅、成交量與訊號分數
升降序由同一批日線結果產生。回傳的 `display_orders` 只包含順序，沿用排名服務
的同分順序與無資料尾列。全市場外資與融資參考排名仍獨立計算。盤中覆蓋與自選順序
不使用這個投影。訊號保留完整日線計算與資格檢查，僅輸出所需的最後兩個指標點。

6 至 120 檔、每檔 20 至 500 根的網站日線排行，可同步借用至多兩個既有空位。
單次只允許一組排行借用。原請求持有唯讀 PostgreSQL 一致快照，分段讀取以同一快照、
截止時間與參數計算，每段最多三檔。只接收資料庫本身產生的快照識別。標的不符、
程序忙碌或不可用時，由原請求在相同快照補算。外部日曆或公司事件版本改變時，
捨棄分段結果交回原服務計算。沒有跨請求保留資料庫快照或研究分數。

`TaiwanTechnicalService.calculate` 在原 `taiwan_bar_read_scope` 內重用完全匹配的 detached 結果；
revision、參數、methods、basis、eligibility 都參與 identity，response limit 在重用後切片。
固定計算範圍仍使用原 seed，暖機不當成遞迴起點。Snapshot／series／detail 共用原數值 owner，
series 頁面及 detail 葉節點序列可由 MCP `technical.indicators` 讀取；每頁保留全範圍 revision。
跨 request 沒有免重算保證；原 owner 重新驗證選定資料，版本變更明確 conflict。

Workspace 可明示 `projection=technical` 取得 `omi.tw_stock_research.technical.v2`，跳過完整 report
計算；原 full／workspace v1 route 保留。Widget 的日／週／月先讀此數值投影，完整研究由明確
按鈕讀取；today 沿原觀測／daily background 路徑。Backend 的零值、負 OBV、null、partial 與
公司行動限制原樣保留，Frontend 不重新計算或提升資格。HTTP／MCP 的 typed scopes 與 snapshot
由 Backend 生成；來源測試及 benchmark 不是 loaded Runtime／Host acceptance。

技術序列由 TaiwanTechnicalService 計算。設定以 TechnicalAnalysisParameters 的內容雜湊 revision 識別；一次 Price Map 計算把同一參數物件傳給 Report 與 Evidence。Frontend 設定儲存事件只使畫面重新讀取；參數與計算語意仍由 Backend 擁有。舊設定的指標、報告或 Price Map 不會在新設定下繼續顯示。

TW 指標選單取 Backend capability、interval applicability 與實際 renderer mapping 的交集。Template 只控制顯示。VWAP / OBV 使用 Backend 值；缺值保持缺值，VWAP 不適用於日、週、月線，OBV 的負值與零都是有效值。

技術證據的 current daily 讀取由既有 presentation session 判斷：completed daily 已涵蓋該 session 時不重讀 forming series；缺當日證據時仍讀取，不能把無資料當完成。有限長度序列以最新 bar 時點識別新增觀測，不以總筆數增加判斷。盤中指標只能使用 TaiwanTechnicalService 的 typed current_partial，保留 observation revision、volume applicability 與 decision_usable=false，不能拿前一根 completed 指標冒充盤中值。

## Price Map v4

2026-11-10 分析價格基準 source 擴充已完成定點驗證（runtime adoption／live另行驗收）：原 `TaiwanBarService.read_bars`
以明示 `price_view="analysis"` 建立 current completed reference 尺度，日K先調整後才聚合週／月；raw/default/chart
介面仍回原觀測。分析bar為derived／non-persisted，保留原receipt／observation identity與raw input hashes；latest reference
不折算。Volume為原shares、turnover為原traded value，不乘現金股利價格因子。
`tw_corporate_events` 消費原官方cache與receipt資格，用明確純除息cash／前一交易日raw close或可核對的完整官方條款建立因子。
同id不代表條款相同，positive event與空archive coverage均須通過cutoff；無法解析／衝突／減資保留unresolved，raw回退不得標已adjusted。
這是「固定basis＋現在可見證據」分析，不新增歷史PIT版本庫。成功event audit與unresolved suppression分開；
report、next-session geometry、evidence、F01／ATR及bounded momentum沿同owner尺度，proposal凍結分析lineage但保留當前raw執行尺度。
Snapshot methodology3.1.0及分析algorithm dependency使既有partial／ready快照自然失效；不增加cache、不隱性enqueue或全市場refresh。

Daily continuity 使用 `market.tw_daily_day_state` 的 instrument × trade_date canonical
day-state 與 expected sessions。Calendar、historical instrument status、official daily
price、trade activity、corporate-action price basis 分別輸入純 resolver；缺失或未知
不能推成停牌或無成交。七種 day-state 與 blocker 由 executable contract 擁有。

Historical suspension/resume/capital-reduction/price-basis-changing evidence 由
`tw_corporate_events` 既有 official acquisition → normalized event → atomic cache → revision
lifecycle 擁有，透過 `TradingStatusObservation` 提供 historical eligibility。沒有獨立
historical JSON truth 或人工日期／price-basis import。官方公告 parser 只接受明示有效區間；
列表只提供 positive evidence，不能作為完整 negative coverage。來源不可達或回應未涵蓋目標
時 refresh 保留精確 blocker。Price basis resolver 回傳 unchanged/changed/unknown 與 coverage；
所有 price-changing event families 的 coverage 完整才可推導 unchanged。

歷史公司行動 archive 的最新取得狀態與已保留的 coverage evidence 分開判定。
最新 attempt 失敗仍顯示 degraded 與 warning；既有 archive 只有在 coverage receipt
可見、未過期、年度範圍有完整查核證據且沒有 failed year／partial success 時，才可
繼續提供其原始區間內的 coverage。新 attempt 不延長 coverage freshness；已知事件、
未調整價格及不足分析區間的限制仍保留。Semantic revision 依有效 evidence 資格
變化失效，不因單純錯誤訊息使已查核的全市場結構失效。
單股 Price Map 的研究結構可保留；若分析視窗內仍存在已知未調整／unresolved事件，整體、marker
與條件觸發的 `decision_usable` 仍必須為 false，和全市場 Scanner 的資格一致。
已由原 owner 真實數值調整的事件保留 affected_events／factor receipts，但不再列為未解 suppression_dates；
identity／factor1 使用 not_required，不偽稱數值曾被更動。Coverage 與 factor usability 仍是不同 axes。
完成日線指標的公司行動 coverage 只檢查其 completed window；當日 `current_partial`
另保留包含當日的 coverage 與警告，不延長完成日線的檢查範圍或改寫其資格。

`TaiwanOfficialDailyBarRepository.complete_no_trade_bars` 在 canonical resolution 後
消費 day-state，只對 verified no-trade 產生 read-only derived bar。必須是明確零量、零金額、
零筆數、連續的 prior resolved raw close，以及完整官方 event coverage 的 unchanged
price-basis；企業行動不明、
不安全、來源不可信、非零金額／筆數或缺 prior close 都保留缺口。衍生 bar 的 authority
為 derived、非官方成交價、不持久化價格，保留 raw/prior/basis lineage 及 limitation。
原始 MarketDailyPrice 不變；缺少 price-basis acquisition 時不製造 safety evidence。

Receipt visibility 與行情截止日分開：`to_date` 限制 market events；`requested_at`
限制可見 receipts。派報 `current_cache_bounded_report_date` 使用目前可見 cache，
所以今日補入的歷史官方證據可以供 replay 使用；明示歷史 requested_at 則仍排除晚收 evidence。
Bar revision 納入 day-state；Price Map snapshot dependency digest 使用 corporate-event semantic revision，避免沿用舊判定。
Semantic revision 只影響衍生結構的 invalidation：instrument event/window 先沿原 Raw hash、官方網域、
authority、區間與 receipt cutoff 驗證，再投影事件內容、有效 coverage 與資格；無引用的空 receipt、
健康／attempt 更新、同義重複證據不使全市場重算。完整 cache revision、原 receipt/lineage 與 PIT reader
不被改寫；歷史 Corporate Action 既有 current-only coverage gate 的有效狀態變化仍使版本失效。
Calendar dependency 同樣由原 owner 投影 TW verified years、holidays 與來源識別，排除 fetched/attempt/error
metadata；內建假日、臨時休市、方法／算法與 input-quality 版本依賴保持有效。切換 projection 後既有
Snapshot 需由原 bounded Producer 重建一次，後續相同證據刷新不反覆使全市場 stale。

歷史台股 Calendar 由原 `exchange_calendar_refresh.initialize_taiwan_calendar_history` 明示初始化，
逐完成年度取得官方年度表及完整年度新聞清單，再交原 `write_exchange_calendar_refresh` 保存。
2019／2020 的官方圖檔／舊 Word 附件由原 TWSE adapter 依已核對原始檔 hash 解碼；RWD 年度表
核對 request year、response year、title、schema、列數、交易日與交割不交易日。錯年、空表、
未辨識的全市場休市公告不取得完整資格。逐年 receipt 與內容 revision 證明初始化完成，成功年
重跑不重抓；取得鎖避免多股併發初始化重抓同一共用日曆。臨時休市保存在同一 cache 的獨立
`emergency_holidays`，年度刷新不刪除，並重投影至既有 `holidays` 供已載入的 schema-v1
reader 透過 mtime 熱讀；其語意變化使舊 Price Map snapshot 失效。
目前這個初始化入口僅支援 2019 起已完成年度；2012–2018 尚需週六補班交易的 special-open
證據及原 Calendar owner 相容性，不因加上假日年度就宣稱週／月完整。這是 Source 能力，
正式資料初始化、runtime 採用與各 scope 的進階研究資格仍須分別驗證。

`jobs.tw_technical_input_readiness` 是共用 write-side owner，按 canonical blocker 分派
既有 bounded daily backfill、instrument/corporate-event refresh 或 alternate official price
resolution，最後 canonical/technical reread。尚無 qualified alternate official price acquisition
時保留 unavailable；不能重新抓相同 null row 卻宣稱已解析。Technical 不解析 raw/provider/event
頁面，只消費 canonical bars、bar-state、expected sessions 與 day-state。

Mid-Swing研究tick可從原JobRun有界due頁優先續作，不依賴再次成為cheap最終eligible；仍共用原IO／deadline、單股單月step與attempt ledger。
Snapshot缺失／過期只影響研究資格，不能反向阻止原write-side producer準備；daily／weekly先行，monthly只用必要研究之後的剩餘時間，且不觸發optional歷史修補。
本輪1213兩個有活動無價日期的原官方Raw為OHLC `--`，pure reparse與Canonical一致；沒有合格替代價時保持ALTERNATE_OFFICIAL_PRICE_REQUIRED，
admission明列blocked counts／REVIEW_CANONICAL_BLOCKERS，待來源改變再重查，不重抓同一null row冒稱修復，也不合成價格。
Worker success只表示該步正常結束；domain partial、可續作／冷卻／blocked、operation error、歷史unresolved與repaired由原repair owner分開投影。

原 Price Map Producer 在同一趟 header 走訪與 partial publish commit 後，以每輪最多兩次、
三秒 admission 預算接納單股歷史修補；不另設全市場缺值掃描。Older blocker 日期未出現在
近期 day-state projection 時，共用 readiness 以明確日期範圍向原 Bar owner 重讀 eligibility；
blocker 本身不能證明 market open 或 tradable。歷史 UNKNOWN 在來源具備能力時先詢問原 instrument-event owner，
再允許真實官方成交資料交由 Canonical 判定，不能以空回應推導無停牌或製造價格。

全市場排程每分鐘使用最多 50 次本機 snapshot build、45 秒時間預算；單一 scheduler instance、
durable claim 與舊工作優先的順序不變。此上限只提高 revision／日期切換後的本機重建吞吐，
不增加每輪歷史修補 admission 或 provider quota，也不承諾全市場在固定時間內完成。
既有待續接的歷史 JobRun 在輕量 header 走訪時就接回原 owner，不必等該股票 stale snapshot
排到重建；新修補仍只從目前 partial evidence 接納，避免重建耗盡三秒預算而餓死既有修補。
JobService 最多容許一個 queued／running 歷史修補 Future，其他仍保存於原 paused JobRun；
不再要求所有一般工作清空才接納。EOD 待執行時，原 pre-start defer 仍先讓 EOD 執行，
不增加 worker、每次官方請求數或重試額度。

公司主檔沿既有 fundamental scheduler／JobRun 在交易日 08:05 更新，啟動後補查當日。
操作最多取得既有三個官方公司來源，沿原 parser 更新 StockMaster／StockProfile；當日已解析
並具有 Raw lineage 的來源不重抓。取得日期僅用於排程去重，不改寫公司資料的 report date，
也不從缺列推定下市、停牌或刪除既有持股／研究資料。

單股 JobRun 固定缺口身份與 basis，Producer／Mid-Swing 一次預留完整有限月份批次，HTTP timeout 仍至多八秒，細節見 MidSwingResearch。Worker 在同一 JobRun 內完成所需月份；有剩餘工作才等原 Producer 續接，完成 callback 不另建工作。
`TW_TECHNICAL_SEED_GAP` 屬可修補缺口，已觀測計算 seed 中的缺日不裁成最近九十個 sessions；只使用 canonical day-state 明示日期，上限 5000 日並保留上市邊界。已 ready header 只續接既有待辦，不建立新修補。
月份／操作 attempt 在外部 IO 前提交，無資料變化保留 partial，每操作最多三次、失敗冷卻六小時；
Owner PermissionError 停止後續操作。JobRun 只存精簡品質、缺日、revision、官方 receipt ID
與進度，完整 Raw／Canonical 留在原 owner。有效 revision 變動後由原 Snapshot claim/publish
自然重建，同版 ready／empty／partial 不重算；GET／HTTP／MCP 不入列或補資料。

Instrument-event acquisition 由原 corporate-event owner 在有界鎖等待內共用已保存的官方公告 receipt，30 分鐘重用期限僅控制重新取得頻率，不代表完整歷史 coverage。
重解析驗證 hash、來源 URL 與取得時間，保留原 lineage／knowledge cutoff；空頁維持 unresolved，不新增負面 coverage，不延長 freshness 或清除後來的 provider failure。來源明確不支援的操作不占排程步驟，canonical unknown 與其他 blocker 不變。
Readiness 在一次本機計算內固定 cutoff 並使用既有 Bar／calendar scope；只有完整所需交易日 day states 已包含於已讀 Canonical 時才省略額外歷史讀取。已有 active Daily／Mid-Swing Job 時回傳 pending 收據，完成後仍須重讀當前 canonical 資格。

派報 preparation 只固定本次八檔 selection → common readiness → receipt，同時 reread chart coverage 與 technical
`input_quality.decision_usable`。Coverage complete 且 technical partial 仍列 unresolved，
不能替換候選；`--prepare-only` 只執行 preparation、不發送 Discord。

Technical input quality 分開輸出 `decision_window` 與 `history_coverage`。近期所需完成 Bars 由可用指標的最大 warmup 決定；週／月由 Bar owner 附上每期缺少的交易日 component 數，未知 coverage、近期缺口、不合法順序與不足 warmup 都阻擋 decision。更早的缺口及 requested history 未達目標保留 warning，不單獨封鎖已足夠的近期視窗。計算仍保留既有歷史輸入與遞迴指標演算法；不適格歷史輸入仍保守阻擋，不以截斷或補值改寫來源。

F01 詳查另要求完整的 bounded daily history；Mid-Swing 歷史修補保留相同的 Canonical 輸入，並依現有方法 catalog 的
daily／完整 weekly 暖機需求讀取必要 leading history 與區間缺口。First-known row 不是上市日；中線 planner／executor
共用需求下界，Daily 原 366 天範圍不變。沿既有單股 JobRun 與官方 owner，不補造價格、不改週線暖機門檻；
未知日曆、真無資料、停牌／無交易與 corporate-action 限制保持可追蹤，預算與續作規則見 [中線研究](MidSwingResearch.md)。

尚未完成的週／月不計入 decision warmup、structures、signals 或 completed technical revision；觀測點可另列。Report 對四個 timeframe 提供 backend-owned structured state；Today 只投影 session 觀測，日線背景分開。Frontend 不重新計算狀態、指標或市場完成性。

Report 的未知技術分數在 Price Map 摘要中仍為 null，不投影成中性零分。標準與專業圖表都使用所選週期的 Backend 指標序列；指標成功載入與均線真正畫出是不同的驗收條件。

`tw.stock.price_map.v4` 區分 requested_timeframe、structure_timeframe、完成日線 reference 與 current observation。日、週、月結構沿用 Canonical Bar / Technical；Today 採完成日線結構，另帶目前成交觀察。週/月完成性使用最後一個日線 component 的日期與交易日曆判定，不能由聚合 Bar 的 start_at 或 component finalization 單獨推定。

週/月目前提供完成期的 Donchian、Bollinger 與 Support / Resistance 結構。Volume Profile 與 Anchored VWAP 保留 daily OHLCV 方法，週/月回傳明確 method_applicability，不把日線估計改名為週/月方法。Warmup、缺交易日與 Corporate Action coverage 分別保留；長週期歷史不足不補值。

Zone 寬度上限在合併、padding 及 tick rounding 後仍成立；裁切只移除 padding，保留 exact evidence 與 decision threshold。無法形成合法正寬度時 geometry_status 為 unavailable。混有 hypothetical target-close evidence、unknown evidence 或 pivot 的 zone 不可供 Scanner 當成成交觸及區間。研究顯示軸與法定漲跌停不同。

HTTP、Frontend、AI capability 與 MCP snapshot 以 v4 同步切換。v3 前端不接受 v4，v4 前端也不接受 v3；部署必須讓 Backend / Frontend / MCP contract 同批採用，混版時明確停止顯示。正式 runtime 完成同批更新後不保留 v3 private fallback。

## Snapshot 與 Scanner

背景 job 是唯一建置與寫入入口。Migration 20260914_0087 建立每個 symbol/timeframe 的 snapshot header，以及 monotonic technical input generation。DB triggers 在同一 transaction 中追蹤日線、lineage、reconciliation、receipt、source 與 instrument identity 的變更，包括 bulk update / delete。Migration 保留既有行情資料；沒有 migration 時 read 回報 migration_required，不自動建表。

Snapshot header 的 corporate_revision 欄位保存依賴 digest，內容包括 Corporate Action、TW calendar、技術演算法與聚合演算法版本。另比對參數、methodology、輸入 generation 與 completed-session basis date。Successful empty、partial、failed、building 與 not computed 分開。Payload 的 stock、timeframe、參數及方法版本必須符合 claim；reference date 缺少或落後時只發布 partial，未來 reference date 一律拒絕。

Migration 20261101_0097 定點修正來源 UPDATE 的 technical generation trigger：只比較
official daily reader 使用的 source identity、priority、reliability 與 parser 欄位；健康時間／
錯誤訊息更新及相同值 UPDATE 不使全市場結構過期。Daily rows、receipts、lineage 與 reconciliation
的修訂 trigger 仍有效。此 migration 接續 0096；Source fixture 通過不表示正式 DB 已升級。

Migration 20261101_0098 接續修正 daily／lineage／stock-master UPDATE triggers。相同日 K
語意與相同 source/parser、成功且 release-qualified 的 acquired receipt 更替，保留新 Raw、
quality receipt、最新 lineage 與 PIT row，但不增加 technical generation；整份市場 payload
hash 改變也不單獨代表該股 OHLCV 更正。真正行情、authority/finality、品質／release 資格、
來源候選與 materialized lineage 變動仍失效；Raw 原位更新／刪除、其他 insert/delete 與
reconciliation guards 保留。Stock master 的 last_seen/updated/created 時間 metadata 不失效，
身份、market、instrument type、is_active 等實質變更仍失效。PIT reader 優先保留的真實
revision，只有沒有可見保留版本的 legacy row 才能推定相同 receipt 的歷史可見性；不能讓
後收 finality／quality 蓋過舊 cutoff。0098 downgrade 僅恢復原 UPDATE triggers，不刪資料。

Producer 使用 durable header 作 checkpoint：每輪有 symbol/timeframe 數量及時間預算，跳過已發布與未到 retry 時間的工作。Claim、publish、retry 時間一律 UTC。Lease 到期可接手，舊 token 不可覆蓋新 token；發布為單列原子更新，資料在計算中改動即拒絕發布。外部 metadata 與設定在發布前再讀一次，查詢時再比對。

Producer／專用 scheduler 預設只輪轉 daily；週／月仍可明示配置。盤後 Mid-Swing 提名另以原 producer
準備單股 daily／weekly／monthly，詳見 [Mid-Swing 排程與配置](MidSwingResearch.md#盤後自動排程與配置)；
獨立 producer 排程開關與行情更新不因提名切換而改名或停用。先批次讀取不含 payload 的
durable headers，跳過有效／lease／retry-not-due 項目後，再對 due 項目執行原子 claim。
每輪 report/log 保留 coverage_before 的 status counts、跳過原因、published 品質與 failed／superseded；
一次 completed_batch 只代表有界批次。已 claim 項目計算失敗沿原 failure/retry owner 保存，不阻斷鄰股。

Due items 依原 durable header 的 claimed_at 由舊到新處理；尚無 header 的項目先前進。
持續 stale 的前段不再每輪占滿預算，舊 due 工作也會依最後 attempt 輪轉；不新增 cursor/store。
原 claim 仍於寫入時重驗版本、retry 與 lease。先完成原 header skip walk 與有界 repair admission，
再使用建置預算，避免前段 stale 也阻斷 current partial 的單股修補續接。

`screening.price_map` 和 `GET /api/market/screening/price-map` 只讀已發布 snapshot 及 backend-resolved current state，不計算指標、不建 snapshot、不排 refresh、不呼叫 provider。完整 requested universe 的 coverage 在 eligibility、排序與分頁前計算。沒有符合項目只有在 coverage complete 時才可稱 valid empty；部分覆蓋不得推成全市場沒有機會。Raw unadjusted 視窗含已知 Corporate Action 時，Scanner 保守排除並保留原因。

## 狀態、事件與盤前

near_zone、touching、above_zone、below_zone 是目前位置關係。zone_side 指完成日線 reference 的 upside/downside 結構側，不會隨即時價格自行翻轉。

Reaction / retest 使用明確帶有 actual price_as_of、received_at 與 lineage 的 canonical sampled trades。輪詢分鐘、重複收取同一筆成交、舊格式 samples 與 session OHLC 不可提供事件順序證明。僅使用 snapshot 發布後的同日樣本；樣本須嚴格依序、間隔不超過 90 秒，觸及後離開同側需至少 60 秒確認，touch 必須在最近 5 分鐘內。這是 sampled-trade research evidence，不能保證每筆中間成交路徑。

盤前使用獨立 indicative lane，明確非 actual trade，decision_usable 為 false，不能確認 reaction / retest。Actual lane 另外檢查真實成交時間與 receipt freshness，不以新收到的舊成交當成即時成交。

Scanner 的 `completed_daily` lane 獨立讀取既有 `TaiwanOfficialDailyBarRepository` 的 exact completed
session official close，保留 receipt cutoff、exchange authority、final/corrected、raw basis 與 selected lineage。
沒有該完成日的合格 close 就回 missing，不從 intraday state 或更舊的日期補值。週末／假日以交易日曆
的最後完成日為 basis。此 lane 支援 near_zone、within_zone、above_zone、below_zone；within_zone
只表示收盤位於區間，拒絕 touching 與 reaction/retest。Actual／indicative 語意與 freshness 守則不變。
HTTP 與 `screening.price_map`／generated MCP schema 共用同一 backend builder；不建立另一個 capability。

## Swing 研究與監控

Price Map Producer／Scanner 與 Swing 共用 `tw_universe.list_taiwan_stock_universe` 的 active
TWSE／TPEx 普通股母體與 regular-stock code 判定。Considered／eligible／limited 是 cheap
prefilter 覆蓋；Top-N selected／detail considered／research-qualified candidates 是不同分母。
Deferred institutional flow 保留 unknown 與來源策略，不當作 cheap 資格缺陷；真日 K 缺口、
cutoff／source／corporate／snapshot 品質限制維持。Prefilter quality 與全研究 quality 分開，
全市場 cheap scan 不等於全市場詳細研究。原 scheduler 優先把有限 detail 名額給 eligible
輸入，缺口仍走原 repair／checkpoint／late-data recheck；版本 token 包含原 prefilter policy。

Journal nomination 保留 F01 candidate 的 aggressive／confirmed 模式與原 Entry／Stop／TP1／TP2，
原 1:2 R/R 僅排序／偏好標示。Monitor 是同 Journal revision 的 cache-only GET：到價、原策略
確認與研究品質成立可為 REVIEWABLE；事件 coverage partial、regulation／borrow／funding／broker
unknown 原樣公開，不因此變成 coverage complete 或 execution ready。已驗證停牌、處置、
holding-window 限制、錯誤價位／quote 與真正研究缺口仍阻擋。Confirmed 沿用 completed-daily F01，
aggressive 沿原價位條件；兩者不因無關 1m／5m 缺值被阻斷，也不代替原本所需證據。
前端可選每 15 秒純讀；不自動保存觀測或寫入 Broker Pending。原 Candidate promotion 仍是明示
操作；無法表達 completed-daily confirmed 時保留具體限制，不降級模式或新增執行能力。

## 已完成日盤中修補

原 `tw.bootstrap_intraday_base_1m`／demand／completed repair owner 對完成日使用 exact-date
Canonical Bar read，包括最新 presentation day 已收盤的情形。覆蓋由原 owner 的 observed trade／
verified no-trade 與 market semantics 判定；missing minute 不能推定無成交或補造價格。
結果保存原 bars count 與 covered／expected buckets，未完成回報 completed-session coverage
incomplete。成功取得但完成日 canonical revision／coverage 無進展時不重排相同短間隔取得，
保留原 obligation、延後 audit、provider backoff、attempt／call budget 與公平輪轉；真正新進展或
provider failure 仍由原 retry owner 處理。這不證明正式股票缺口已修復或 live session 已驗收。

單日分線修補在本機重讀後仍無資料，且有連續、獨立、相同版本的空回應時，
外部重試依序等待 15、30、60 分鐘。超過七個台北日曆日的舊缺口，只有在近 24 小時內
連續五次符合以上條件、每次間隔至多六小時，才延至最後一次結束後四小時。
不改當日、近期、跨日合批、部分覆蓋、來源失敗或已有新資料的處理方式。
本機覆蓋重讀仍依原排程，等待不會推進已完成狀態或重設重試期限。

## 採用與驗收

Price Map producer 與 Scanner 的 `expected_basis_date` 共用 Taiwan daily research 日期規則。
13:30 收盤不直接切換日線研究日期；14:30 研究發布門檻前保留上一交易日快照，門檻後要求
當日合格 receipt。14:30 的 regular research 與 15:15 的正式日線發布資格仍由原 Daily owner
獨立判定，缺少當日資料時保持 partial，不以先前收盤價冒充當日資料。

單獨選取 `technical.price_map` 時，AI technical reader 直接委派既有 Price Map owner，沿用其 Bars、Technical 與 Corporate Action 依賴；不額外計算未要求的全週期報告、advanced evidence 或產業比較。混合能力請求維持完整 reader 與各自 projection。

一次同步 Bar／Technical 計算以同一份交易日曆 snapshot 完成查詢，避免每個交易日重複檔案 I/O。範圍結束立即釋放，下一次計算重新檢查日曆更新；不加入跨請求 TTL，也不更動休市日、臨時停市與 fallback 規則。

週／月 component continuity 只使用已知年度日曆。若某年既無 verified cache 也無內建年度表，component missing count 保留 null；近期視窗以 coverage unknown 阻擋，不把平日 fallback 當成已確認的歷史交易日缺口。

`tw.technical.input_quality.v6` 將確定缺價與日曆未知分開，並保留官方上市前的 component 邊界。Day-state 的相容欄位
`expected_session` 保留；Bar 的 `expected_sessions` 只收 `market_open is True` 且預期交易的日期。
History 的 `confirmed_missing_session_count` 與 `calendar_unknown_day_count` 分別回報，未知不會因為
confirmed missing 為 0 而變成完整。既有日線 repair 不因 calendar-only partial 派發價格 backfill。

Technical 增加 `tw.technical.availability.v1`，明示 numeric status、requested／effective basis、
display／calculation／decision／corporate-action 範圍及個別方法資格。Method input scope 指的是
`latest_completed` 結果；展示中較早的點仍使用完整原種子計算。有限窗口與遞迴／累積依賴由原 method
catalog 宣告，後者保留全種子缺口／日曆限制。相同 OHLCV、排序與參數的數值不變，不縮短 1,800-bar 預設。
Availability 不授予交易資格；Price Map／Scanner／Mid-Swing 原本的策略門檻繼續成立。

只有量的方法不要求價格調整因子；它的明示選取可有可用研究數值，同時保留 corporate-action partial。
價格相關方法仍在 analysis basis unresolved 時受限，不混合部分調整的價格。原 raw API 語意與
analysis 預設不變。HTTP、MCP、report 與 Web 從同一份 availability／input_quality 呈現數值及限制。
Quality version 已進入 Technical／Price Map 依賴 revision，舊分頁 pin 必須 conflict，既有持久快照
沿原 bounded producer 自然失效；不在 read path 修補或重新入列。

上述是 source 契約；正式歷史日曆、公司行動取得及 runtime／產品驗收另記於
`docs/exec-plans/active/technical-evidence-quality-20261111/`，不代表歷史覆蓋已補齊。

2025/1/23–1/24 依 [TWSE 春節公告](https://eshop.twse.com.tw/zh/news/detail/8a82e9e69471d3e8019495d573f70017) 屬只交割、不交易日，已列入內建日曆。Snapshot 依賴 digest 同時納入內建年度日曆、臨時休市與 verified cache，避免日曆修正後沿用舊品質判定。

`ENABLE_TAIWAN_PRICE_MAP_SNAPSHOT_SCHEDULER` 預設 false。正式採用順序為備份與 migration、同批更新 Backend / Frontend / MCP、啟用 bounded producer，再驗收實際 coverage 與延遲。每輪成功不等於全市場完成；吞吐、盤前及盤中行為必須在正式資料與交易時段確認。切換前可保留原本日線 read path，但不宣稱 Scanner 已有正式 snapshot。

Source / fixture tests、Runtime adoption、Live/provider 與 Product acceptance 是分開的 gate。當次證據與尚未通過項目記錄於 active exec plan，不由本文件宣告正式市場可用。

CMF／CCI source 方法接入同一 numerical series primitives、TW method catalog／read scope，
以及既有 US daily profile。TW aggregate algorithm 為 `tw.technical.indicators.v5`，shared engine
為 `omi.research.technical.shared.v2`；逐方法 revision 由 executable catalog 擁有。
兩者使用完整 N 根 rolling window，預設 20，不改其他方法的遞迴 seed。CMF 使用同基準 HLC
與原成交股數加權，不代表可觀測的資金淨流入；缺量、非法 HLC 或總量為零回 null，H=L
的合法 bar 乘數為零。CCI 使用 typical price、SMA 與平均絕對偏差，常價完整窗口為零。
Centered／scaled 算法避免常價浮點誤差造成假訊號，不以 epsilon 吞掉小變動。
調整基準由原 Bar owner 提供；未解公司行動保持原限制，partial volume 不產生可用 CMF。
US index 的 volume 不適用時 CMF 為 not_applicable，CCI 獨立判定；US `method_quality`
保留到 public summary。TW 的 schema、可用性選單及兩條圖表投影依 Backend 的參數和值，
不在正式研究頁以 frontend formula 補缺值。新增設定欄位由原 settings owner 管理，舊 client
省略它們時保留既有設定；本批不修改策略門檻或排程。

歷史週六補行交易由同一 Calendar owner 的官方 `special_opens` 與年度來源收據表達；一般行政補班不能成為交易證據。舊 writer 保留的年度收據仍保存有效事實及來源，metadata age 不撤銷年度 coverage。支援新日期語意的 reader 尚未載入前，不把較早年度直接加入正式 verified cache。

週／月首期的 component expectation 只可依具有完整官方 lineage、且 fetched_at 不晚於 receipt cutoff 的 company-profile 上市日排除上市前日期；來源不完整、未來 receipt 或上市後缺價繼續阻擋。原 profile parse owner 與 StockMaster 更新在同一交易內，沿既有 StockMaster technical-revision trigger 失效；品質版本亦進入原 Price Map external revision。不改指標公式、full seed 或暖機，不新增上市前行情、休市或 no-trade 日期。

Canonical structure_v2 使用其自身完成日線 lineage 與輸入資格投影 freshness。Legacy technical_reports 的讀節點失敗繼續保留在 diagnostics，不能單獨覆蓋成功的 v2 observation；真正 technical_evidence 失敗仍阻擋。相同正規化 scope 的 indicators／structure 共用一次原 evidence owner 計算；不同 scope、revision 或錯誤維持各自結果，既有節點 deadline 不延長。

明示 missing-only range API 沿既有 Raw／Canonical writer 與月份 checkpoint，單次取得上限為 64 個月；已完成月份不重抓，完整官方空價仍保留 blocker。原 HTTP Job 的每月 cooperative yield／restart continuation 保留，不需要人工重送每個月份。
