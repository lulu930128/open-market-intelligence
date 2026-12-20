# Current Implementation State

本頁保存各 surface 最後已記錄的驗證與歷史 checkpoint，不是即時健康狀態。先查相應日期、Source／Runtime／Live／Product 證據；舊段落的「最新」、「本輪」與部署身分只在該次驗證語境有效。產品目標見 [Product Vision](../product/ProductVision.md)，不得由目標推定已完成。

## 2026-12-20 專案分工與驗證產物

[專案分工與驗證產物](ProjectOrganization.md)列出業務責任、測試入口與保留位置。台股報價診斷改由 Runtime 內的唯讀觀測程式輸出限定欄位。原本兩項直接匯入已移除，未新增豁免。後端與 Execution Runtime 架構檢查各為零違規、零登記債務。離線回歸包含閘道身分不符、中途切換、逾時與完整取樣後的分析。

本機及 CI 驗證使用每輪獨立的 `temp/run-…/`。五套 Playwright 設定共用輸出規則，預覽建置與日常網站隔離。報價重播基準由 `data/verification/quote-quality/` 保留，歷史封存程式另管理 `data/market-history-staging/`。這一輪驗證涵蓋原始碼、離線重播及模擬瀏覽器情境，沒有換版或正式行情取樣。仍使用舊版的後端保留空的 `tmp/` 相容目錄，待正常換版核對封存作業後再退場。

## 2026-12-20 網站群組與分線回補

台北時間 01:50，Launcher 完成後端 `f94e17fb0068` 的受控切換，PostgreSQL 發布仍為 `pg_0118`。正式程序與資料庫綁定一致，`/api/system/readyz` 的 runtime、database 均正常。Launcher 的 readiness 欄位保留 `UNATTESTED`。未更動 Native 或交易授權。

同一批 27 檔自選以同一資料庫快照驗證[台股完整排行](TaiwanTechnicalResearch.md)，原計算 13.883 秒，網站分段 4.926 秒，原欄位逐筆相符。正式 Gateway 簽章實測 10.938 秒，含六組排序。[美股雷達](USWatchlistResearch.md) 以 29 個成員計算 25 筆，簽章實測 4.151 秒。台美股群組的分段運算只借用已空閒的研究程序。網站單次操作時間受同時進行的工作影響。使用獨立簽章裝置的瀏覽器測試涵蓋排序、跨市場、價格地圖、庫存及手動重讀，未使用真實交易帳戶下單。

12 月 18 日台股分線清單有 2,366 筆完成、12 筆不適用、5 筆待補。僅針對超過一週且重複收到無資料證據的舊單日缺口，調整外部重試間隔，保留本機檢查及待補狀態。01:45 美股優先日線檢查 376 檔中的 374 檔符合要求，SPCX 和 SKHY 的來源可用歷史不足 400 根。分線清單、日線核對、程式提名及固定研究分開統計。

## 2026-12-19 盤後研究與交易計畫

回查 12 月 14 至 18 日仍保存的首版程式提名，依證據交易日、同市場同股去重。台股依序有 19、15、9、3、3 檔，美股有 86、68、63、72、71 檔。409 筆首版均與凍結原文相符。依市場當地時間，有 407 筆於證據日寫入，台股 12 月 16 日有 2 筆隔日上午才寫入。五天共 150 筆固定研究與逐日名單一致。這段紀錄只能確認留存的產出，無法保證每日提名數量。

以 12 月 18 日為證據交易日，台股初篩處理 1,993 檔。1,108 檔通過流動性篩選，其中 1,055 檔完成有效評估，39 檔技術資料受阻，14 檔歷史長度不足。美股自選 376 檔全部處理，34 檔仍受資料限制。兩市掃描品質均為 `partial`。獨立固定研究的台股 18 檔與美股 12 檔皆與各自凍結名單相符。台股七檔舊價位圖已重新採用正式收盤，排程也將五筆待補分析從 `data_blocked` 推進到 `watching`。

研究摘要改按證據交易日排序，保留原有可見時間與撤回規則。依[掃描及證據核對流程](ResearchProposalLifecycle.md#從掃描核對到-ai-證據)，OMI_search 的當日程式提名為台股 3 檔、美股 71 檔。對照各清單讀取時間的唯讀 Journal，74 筆版本、證據雜湊及方向均相符。九檔個別研究與 `omi.decision.v4` 查詢能讀到技術資料，仍有週期或報價限制。

台灣官方日報解析區分代號不存在與有該列但價格不合格。唯讀重播 90 份櫃買日報、103 次代號比對，有 87 次缺四價及 16 次缺代號。解析修正保留缺口與原始活動證據，不以均價或前收替代，也未改寫過去的工作回執。

Launcher 已在同一 PostgreSQL `pg_0118` 發布身分下正常換版。盤外兩市券商連線都在等待時段，庫存未知。扣除只供歷史查閱的計畫，四筆已授權計畫各有保護設定，當時均未達停損監看就緒條件。未操作正式交易計畫、券商委託或成交。尚待交易時段核對庫存對帳、合格訊號與實際出場回報。

## 2026-12-14 資料恢復與台美股監控

Launcher 已採用本次 Backend、Frontend 及分市 Execution 變更。正式 PostgreSQL 主庫維持 `pg_0118`。已驗證自然排程接續原研究工作、台股分鐘資料分日補齊，以及 API、OMI_search 與網頁讀回。台股原市場掃描、美股分類自選股掃描及兩市獨立固定研究各依原範圍執行。截至 12 月 11 日，逐一核對採用起的凍結名單與正式報告，包含未達方向條件的成員。美股歷史企業事件未取得完整的當時證據。部分研究與分鐘缺口仍由原排程處理。部分 Host 的固定研究工具尚未顯示市場參數。

兩市 Execution 的來源身分、獨立 Journal 重播與原授權已在盤外核對。手動買入監控、即時成交資格、已授權出場、斷線和跨日恢復仍需在交易時段對照券商回報。最初整組程序退出原因仍未知，後續停止流程已有獨立收據。運行中的狀態須向 Launcher 及各自的 owner 讀回。

## 2026-12-12 PostgreSQL 正式主庫

Launcher 已採用 `pg_0118`，正式連線與發布身分核對成功。停寫時的 171 表完成對帳，切換後已驗證自然排程寫入、API、OMI_search MCP 與研究頁讀取。仍有台股分鐘資料涵蓋不足及來源取得失敗。週末驗收未涵蓋盤中自然工作或獨立 Kuro 使用端。應用回退與資料還原的邊界見 [後端架構](BackendArchitecture.md#本機主庫發布與回退)。

## 2026-12-11 台美股 Native 分程序

常駐入口、分市生命週期、既有身分路由與停機復原已更新。此項限 Source 與隔離測試，正式載入及券商行為待驗。見 [執行架構](LiveExecutionRuntime.md)。驗證與版本保存在本機計畫 `native-market-processes-20261211`。

## 2026-12-04 台股交易生命週期

Native、行情寫排程、Portfolio 與工作台的實作及正式讀回保存在本機計畫 `broker-owned-trade-lifecycle-20261204` 的分層驗收紀錄。真實下單 L01 未驗。

<!-- phase4-post-adoption -->
## 最新狀態：WP6–WP9 Runtime adopted／Product PARTIAL（20:18:50唯讀收斂）

- Root原UUID91a0bac3-5f38-4462-a76e-b8ad5f7a65d1已succeeded；PID79832／APPLICATION_SOURCE_SNAPSHOT／release416d02710bd05c465b1f801e90ab43e25cc4886b9e8a3df17b987fd2fe5e338c採用，owned_start／readyz已交叉核對。下方source交付時的operation in progress是歷史，不再代表目前已驗證狀態。
- 20:10／20:15兩個新runtime完成自然tick已觀察，皆due_recheck、cursor1997、summary相符；distinct attempted10→11、valid／NO_SETUP6→7，新增1802於20:15:20.758972完成1股／2方向NO_SETUP，created0。1802 daily／weekly currentbasis11/10、input_revision12828／canonical generation12828、3.1.0 usable；weekly20:15:11先發布，daily既有成功reuse。
- 4154／4155已pending restored但仍attempt0，尚未證實進入prepare，legacy reason／next_action保留不擴修。兩tickhandoff皆空；1213／250769、1341／250770仍paused／domain198及192缺日；1413／250785與1569／251303自然續送後仍capacity paused。4441／251179於20:16:59真正開始，完成一個instrument refresh後domain partial/unresolved、canonical未增長。task_failures／unresolved_enqueues皆0。
- Product維持PARTIAL：ready研究局部接線已驗，尚無同cold股repair補完→handoff→snapshot→valid完整E4，亦無全天吞吐因果證明。舊V2已完成primary／原6股有效量不算新版收益。app／tests／observer保持凍結，沒有手動正式工作、restart或設定變更。
- 正式讀取20:18:50已停止（4.364分鐘，兩次projection間隔147.357秒，另一次必要1802 exact record與20:15同hash），未等20:20／20:22。完整新證據見Review-phase4/post-adoption-report.md及post-adoption-receipt.json；原Source accepted packet與20:07 pre-baseline保留。

<!-- phase4-current-start -->
## 2026-11-10 WP6–WP9 source交付時checkpoint（換版前歷史）

Source accepted（Root核對完整app diff與最後service出口／finalpins）；定點E2依依賴通過：原完整組177pass／1fixture fail／1既有baseline排除，fixture定點修正1pass，最後受影響service54pass；組別有重疊不相加。三支app在最後54組前固定，之後未改。
Runtime `in_progress`：Root20:08:38唯一Launcher request91a0bac3-5f38-4462-a76e-b8ad5f7a65d1 accepted，target416d02710bd05c465b1f801e90ab43e25cc4886b9e8a3df17b987fd2fe5e338c；本turn未查succeeded／新loaded identity，不宣稱採用。
最後實際採用前唯讀20:07仍PID68724／05ba851…readyz200；20:05自然due_recheck、primary已完、cursor1997、attempted/evaluated10、distinct valid6、created0，4154／4155仍舊admission錯誤。這些是舊版結果，不能歸因新source。原20:02樣本及V1／V2歷史保持。
Product `partial`；同冷股自然完整E4與全天量 `pending`。新source修lifecycle恢復、原history容量reservation／FIFO／有界resume、cross-scope Job identity與repaired本機handoff；T03真paused→restore、多步Raw／canonical／snapshot至detail dispatch已離線驗證，geometry／research sink仍fixture，不當作數值研究E2E。
完整命令、source pins、red/green、baseline-relative diff與採用前唯讀證據見docs/exec-plans/active/tw-mid-swing-fill-and-throughput-20261110/Review-phase4/。本agent沒有restart／正式writer；Root續接唯一UUID驗收。
<!-- phase4-current-end -->

本頁是最後已記錄且可追溯的 checkpoint index，不是即時 runtime、provider 或正式市場 session 的替代品。沒有本輪 evidence 時必須使用 `not_reverified`，不得沿用歷史 PASS。

## Fixed status vocabulary

- `accepted`：該 surface 的指定 gate 有本輪或明確引用的有效 evidence。
- `partial`：有可用能力，但仍有已知 gate 或 truth limitation。
- `pending`：尚未開始或尚無足夠 evidence。
- `blocked`：有明確 blocker，無法安全推進。
- `in_progress`：source work 正在進行，不可視為完成。
- `not_applicable`：該 truth layer 不適用。
- `not_reverified`：可能有歷史 evidence，但本 checkpoint 未重新驗證。
- `retired`：surface 已完成正式 removal，且 legacy gate 有證據。

不得使用 `planned`、`ready`、`green` 或單一 PASS 取代以上狀態。

## Truth layer definitions

- Source：source code、typed registry、contracts、migration files 與 deterministic tests。
- Runtime：launcher-selected process、project root、interpreter、port、migration 與 loaded source identity。
- Live：實際 entitlement、provider response、lease、release window 與正式交易 session。
- Product：API、AI、MCP、Frontend、Kuro 的最終可見語意。

## State matrix

### WP5：V2正式採用與自然樣本（本輪最新）

- Source／Runtime adoption accepted；Product **PARTIAL**。Root唯一request3221f69a-b409-476b-9cae-15e674a0e930於18:08:32.587+08 succeeded，PID105012→68724、created18:08:19.219、APPLICATION_SOURCE_SNAPSHOT／release05ba851bf4f091d1094d27b0d2f06cdd03945d5c85f3c2efa382b6cf8feddb1b；ExactExit、非Forced、successor VERIFIED。本agent僅GET原receipt／runtime／readyz200交叉核對。
- 獨立V2取樣截至2026-11-10T18:16:34.969718+08:00，從18:08:33 adoption read起8.031分鐘；自然ticks為18:10、18:15。18:17硬截止，沒有延長或覆寫V1 observer／收據。最後last_batch=partial、summary_matches_last_result=true，讀前後metadata一致。
- V2自然18:10：1423／Job250786的observed_at18:10:00.372866，job_status paused、domain observed、receipt_source paused.previous_result、pause_reason default_capacity、remaining205／blocked4、after_revision12522；5340／251257於18:10:34.834942為domain unknown、remaining／blocked／after／attempt資訊null，未偽裝0。前者原JobRun previous receipt及後者空domain均以唯讀DB核對；該DB讀取不是loaded adapter入口。新runtime自然checkpoint才是本次摘要E3行為證據，GET Jobs本身不外送resume descriptor。
- 最後累計unique_detail_attempted=4、valid_completed=2檔／valid_no_setup=2檔、created=0／dedup=0。V2新evaluated為5469；4958在18:00:28已完成，早於V2。5469於18:10:30.625934為1股／2方向皆valid NO_SETUP、unknown／blocked0，不能把2方向當2股。
- 最後considered=1249／1997、cursor=1240、detail_cursor=1222；repair_pending=135、repair_failed=0、repair_observation_missing=69。repaired等aggregate含歷史receipts，不當作短窗新增補值或inserted rows。最近20筆repair中19筆default capacity等待；未改lane或排程。5筆JOB_ADMISSION_CLOSED仍屬17:35 drain baseline。
- 1213／1341尚未再自然觀測，checkpoint各帶17:40／17:55的舊V1 summary，不能判V2修復失敗；獨立readonly durable JobRun仍211／205日期、revision12496／11621。1309／2330維持待輪轉、attempt0，不以GET ready冒認自然完成。同冷股repair→新canonical→必要snapshot→valid的完整E4及全天吞吐仍PENDING；有自然ready股有效研究，不代表補值worker已解除容量等待。
- 證據：Review-phase3/Paused-summary-fix/WP5-V2/live-receipt-v2.json、observation-tick1810.json及至多tick1815.json、fresh-paused-job-readbacks.json。4 app source pins保持；20-pass與V1 117-pass按依賴繼承、重疊不相加，既有baseline fail保留。無新增測試／source修改／手動producer／repair／discovery／restart。

以下為V1及V2換版前的歷史checkpoint，後續採用以上方V2最新紀錄為準。

2026-11-10 第三階段WP5：V1 Runtime adopted `accepted`（PID105012、release74ceebd9…、原Launcher receipt與readyz），研究／吞吐 `partial`。
17:40／45／50自然tick considered969→1009→1049，新runtime新增detail／valid／NO_SETUP／提案皆0；累計兩次detail是16:45／16:50舊runtime，不能混算。
1213同Job250769取得續送後default capacity paused，durable previous domain211日期／revision12496不變；1341／250770仍205日期／revision11621未前進。
最近20個repair樣本18→19 capacity-paused，非owner補值失敗率；控制1309／2330待自然輪轉、weekly持久basis仍11/09，沒有同股完整自然E4。10.413分鐘樣本結束，不以service／source短測推全天量。
Live發現V1 paused摘要錯把outer envelope缺domain當remaining0；V2 Source READY_FOR_ACCEPTANCE、Runtime pending：JobService純讀已持有JobRun的validated previous_result，
保留paused／pause_reason／receipt來源，缺／非法domain改null／unknown；既有progress計數也納入有timestamp但domain unknown。只動此接點，無restore／submit／容量／排程變更。
V2 focused20 passed（與V1 117有重疊、不相加），architecture PASS／15既有debt；root已讀完整mini app patch及四支source pins，V2 Source accepted，Runtime pending。新收據與V1 live分開保存，root唯一刷新，E4與全日量仍pending。

以下為V1 source交付時checkpoint（換版前）：第三階段Mid-Swing準備順序／repair續作Source E1/E2 `accepted`（root已讀完整app-source.patch及117-pass pins）；當時Runtime／自然tick Live `pending`。
原scheduler分開write-side準備與cheap最終eligible，stale無gap可到原producer；必要daily／weekly及新cutoff重讀先於detail，optional monthly只用其後剩餘budget、沿原checkpoint defer，不新增queue／worker／額度。
原JobRun有界50筆due頁輪轉，整頁cooldown仍前進；原tick先給一筆due既有工作機會，ready／新股保留其餘預算。Raw error、operation error、unresolved、歷史與repaired分開，摘要附觀測時間。
117 passed／1既有baseline case隔離、architecture PASS（15既有debt）；source在該組前固定。Baseline case於修改前owner同樣assert repair_submitted 0!=1，clock對齊亦不解，未改其他owner求全綠。
同股Source replay經同Job兩步、原parser／Canonical writer、weekly64／60 ready、必要snapshot與原discovery接回valid NO_SETUP；transport與最終數值／研究輸入有fixture注入，不能替代自然cron E4。
1213 7/16／17 Raw992894原OHLC `--`且reparse一致，維持真實blocked；沒有聲稱取得替代價。正式只做必要唯讀diagnostics，沒有第三階段writer／restart／loaded adoption。
詳見同一Plan／Progress第三階段及`docs/exec-plans/active/tw-mid-swing-fill-and-throughput-20261110/Review-phase3/`新review packet；前兩階段下列紀錄保持其原證據層級。

2026-11-10 TW 分析價格基準第二階段：Source／Runtime adopted／兩股必要研究路徑 `accepted`，整體 `partial`；optional monthly及完整cron／全天有效量pending。
Bar owner 明示 analysis view，官方cache／receipt terms→日K backward ratio→週／月聚合；raw store／default chart不變，
report、evidence、next-session geometry、F01／ATR及bounded momentum共用reference尺度，proposal執行尺度仍raw。
Snapshot methodology3.1.0＋原external algorithm dependency使舊raw／partial快照失效，正式bounded producer已在1309／2330各發布daily／weekly／monthly三筆新版快照。
177 passed／14 subtests、owner regression 197 passed（兩個release映射fail已修），修正後受影響組44 passed；這些組有重疊，不能相加。
Architecture checker PASS、15既有debt；未新增JobService/provider/cache/permission owner。
新source＋正式DB只讀預檢（不是PID64464 loaded evidence）：1309 preclose14.8、cash0.15、reference14.65，analysis factor
0.9898648648648648648648648649，weekly61／60；當前Price Map reference仍11.5／11/09、decision_usable=true／missing=[]。
2330同一basis有5個相關現金事件compound，週線64／60、Price Map亦usable。兩股raw、Job、snapshot header不變，
130 SELECT、0外部IO／writer／enqueue，正式DB target metadata與serving Backend一致；以上為換版前source-only預檢歷史證據。
Source接受後主線唯一Launcher restart `2a72d32a-2733-4edb-9f5f-1c414e3468c9`成功，PID34696／8400、loaded/target release
`6d1feedb4f2c608c9f318e35a9996abb203cce2da178fffeb5f5efd7c5b4de34`；正式HTTP前後核對runtime／readyz與DB target一致。
原producer單股／三timeframes／60秒／repair=false，1309耗19.0243秒、2330耗32.7314秒，各3 published／0 fail；六個舊3.0.1 headers判stale並持久化3.1.0。
Loaded typed daily／weekly均ready、decision usable／applied／anchor11/09、reference11.5／2235；各一次POST皆HTTP201 ready，cheap eligible1／detail_considered1、
2個direction scenarios皆valid_no_setup、distinct valid_completed1、unknown／blocked／created／dedup0；耗時1.5373／2.9669秒。
Legacy candidate DATA_BLOCKED標籤不覆蓋research_outcome有效NO_SETUP及coverage blocked0；未產生提案，不宣稱proposal落庫／frozen basis的live驗證。
1309 monthly因完整月線MA60／INSUFFICIENT_BARS partial；2330 monthly因COMPONENT_COVERAGE_UNKNOWN及CORPORATE_ACTION_COVERAGE_INCOMPLETE維持unresolved raw視圖，不能通稱根數不足。
唯一1309 reuse0.27855秒，current_published3／attempted0／published0／repair0／writes0／external IO0；兩股raw hashes、input revisions、Job249951、Raw1113309、checkpoint與15個source pins前後相同。
完整scheduler／全日吞吐待真實盤後時窗，兩股service／HTTP短測不外推全日量；本輪無第三股／backfill／fake now／source或tests變更。
詳見同一[Plan](../exec-plans/active/tw-mid-swing-fill-and-throughput-20261110/Plan.md)／[Progress](../exec-plans/active/tw-mid-swing-fill-and-throughput-20261110/Progress.md)
及 `.tmp/tw-analysis-price-basis-20261110/` 本輪baseline／incremental patch／source-only預檢與`loaded-live-20261110/live-receipt.json`正式bounded證據。下列為上一階段checkpoint，保留其歷史驗收。

2026-11-10 台股 Mid-Swing leading-history／detail throughput 修補：Source `accepted`（隔離／定點驗證）；
本次 Runtime `accepted`、Live `partial`、Product `partial`。原單股 JobRun 依現有方法 catalog 的 daily／完整 weekly
需求補 leading／internal gaps；逐日期 attempts 沿原 ledger 保存，成功資料 reuse，跨日新缺日不繼承舊日 exhausted 狀態。
原 scheduler 分開 cheap／detail 進度，以 tick deadline 持續分析，pending yield，跨日待分析輪轉以新 basis 重建。
方向 scenario 與股票完成量分開；真正 NO_SETUP 才算有效完成。Source／隔離驗證的最終結果與 reviewer handoff 見
[本次 canonical Plan](../exec-plans/active/tw-mid-swing-fill-and-throughput-20261110/Plan.md) 與
[Progress](../exec-plans/active/tw-mid-swing-fill-and-throughput-20261110/Progress.md)。
Source／tests／diff 已由 Reviewer 審查；後續正式 Launcher／真實 repair／discovery 證據如下，完整盤後吞吐仍需獨立驗收。
沒有 scheduler HTTP 入口可於盤中假借昨日時間完成整輪；不改日期防護或全域時鐘。
相關 regression／architecture 共 269 passed，新增範圍／跨日 contract 3 passed；checker、8 個修改 Python 檔的 compile 與 scoped diff check PASS。
同月 exhausted 舊日封鎖新日的測試，在隔離重現 Reviewer 指出的交集繼承版本時如預期 FAIL；修正版通過。

2026-11-10 11:30 台北 live 續接：主線已透過原 Launcher RestartBackend request
`37c6d4ab-012e-4d7a-935d-44bcf41b3c71` 換至 PID64464／8400，release
`3eeec13bcbd88e67e17acb846a2a1f320d6fd51f9a5a4cbe5495500bbe514a63`；本 agent 未再次 restart。
獨立程序沿原 prepare／admit／JobService 執行 1309：新 leading-gap Job249951，18／24 個月度 operation、約360.5秒，
canonical daily110→287、最早2026-05-12→2025-09-01，loaded weekly24→61／required60、technical decision_usable=true。
原 Job247096／June Raw1113309 保留；9 個成功月份各取得一次，完整 weekly 足夠即停止，更早15個 August 日期未續抓且保留限制。
單股 snapshot 與 loaded HTTP discovery 已接回：1309 cheap eligible 並進 detail，但週線 raw-unadjusted 視窗內
2026-07-23 除息使 Price Map payload decision_usable=false，兩方向 DATA_BLOCKED、零提案；header ready 不代表策略可用。
唯一控制股2330同受真實公司行動限制，detail scenarios=0，不當成有效NO_SETUP。沒有來源接線新修正、換版或 broker effects。
四個 source pin 與272 tests前版本一致；11/09全市場 checkpoint hash未變。正式 cron／完整盤後有效量仍 `pending`，
此次獨立 service integration 不代表 PID64464 內自動 scheduler 驗收。完整 Job／Raw IDs、revision 與 HTTP receipts 見上述 Progress。
最後一次真實 ready admission：ready／submitted=false／pending=false，Job249951與原 records不變、21SELECT、0socket／DNS，
無新 executor／外部IO／enqueue，證明成功 reuse。Runtime adopted／repair Live `accepted`；完整研究仍 `partial`。
主線獨立 source review 確認 raw-unadjusted corporate-action gate 為既有邊界；TW調整價 read 能力屬另案，本輪不放寬或重構。

2026-11-09 台股 Mid-Swing 歷史修補接線 checkpoint：Source `accepted`、Runtime `accepted`；
Live `partial`、Product `pending`。中線沿既有 JobRun 修補 F01 的 300 根日線窗口內已知缺口，
保留 UNKNOWN、366 天範圍、單股／單月操作預算、冷卻與原研究次數；一般 producer 不繞過中線預算續作同一缺口。
相關 regression 255 PASS，architecture tests 60 PASS、checker／compileall PASS；另有既存美股
`run_scan` replay-policy inventory 測試 FAIL，已在修改前 source 副本重現。
正式 RestartBackend request `9c0f8a0f-8bba-4c25-bfe4-1b6a4d3d34fb` 19:05:48 成功，
正常 exact exit、無 force、無 migration；新 PID 47496／port 8400，loaded release
`7fc3da76806896b9d8785031564221591c48c93a690e33c37f3eeb314bd5cb76`，readyz HTTP200。
1309／1310 唯讀週線均為 completed 22／required 60，補齊 26 個缺日不等於週線可用，禁止降級 Daily。
19:10 原 cron 已採用新 readiness policy，主 cursor 298→345，1309／1310 以 JobRun
247096／247097 接納 26 個已知缺日；研究次數均維持 1。19:15 下一輪保留相同 Job ID、submitted=false，主 cursor 前進到 390；兩筆仍為 `paused / default_capacity`，
既有 Job owner 的歷史修補容量已被較早工作占用；尚無這兩筆的 provider／補值完成證據，不宣稱資料已修復。
詳見 [本輪紀錄](../exec-plans/completed/tw-mid-swing-history-repair/Progress.md)。

2026-11-09 台股盤後 Mid-Swing only 自動研究 checkpoint：Source `accepted`；Runtime
`not_reverified`、Live／Product `pending`（皆 UNVERIFIED）。正式 source 註冊只保留中線自動提名，
Daily 手動函數／API 保留；20／40 日 typed research config、單股日／週／月 snapshot 準備、
profile／basis／設定隔離 checkpoint 與 source recheck 已有隔離測試。
沒有重新啟動正式 Backend、刷新市場、修改私人 DB／`.env` 或執行交易。
Architecture guard、architecture tests 與 compileall PASS；擴充 regression 有一項既有
0098 migration-head 測試在目前 0101 graph 失敗，已於修改前 source 暫存副本重現。
完整範圍、命令、PASS／FAIL 與回滾見 [完成紀錄](../exec-plans/completed/tw-mid-swing-only-scheduler/Progress.md)
與 [中線研究契約](MidSwingResearch.md)。

2026-10-28 台股免費盤中量值 checkpoint：Source `accepted`；Runtime `not_reverified`；Live `partial`（2330／0050／6488 的低量串行 Fugle HTTP 與 source public-ask continuation 已驗證，使用隔離 DB）；Product `pending`（正式 backend 尚未採用）。保留 quote／amount 獨立時間、估值與 official 邊界、既有 Job owner。完整差異、測試與受限實測見 [本輪證據](../exec-plans/active/tw-free-intraday-20261028/Progress.md)。不據此宣稱正式盤中穩定或全市場成交值已驗收。

2026-10-15 owned Backend shutdown checkpoint：Source `partial`（固定 inherited pipe、
identity／nonce／TTL binding、Runner durable no-respawn、Uvicorn cooperative lifespan／
exact-exit transport 已實作；disposable 正常與負向矩陣 accepted）。Production execution `blocked`：
全 writer authority、獨立 approval issuer、正式 startup/config adoption 尚缺。
Runtime `not_reverified`、Live `not_applicable`、Product `pending`；本輪未動正式程序。
見 [控制邊界](RuntimeControl.md) 與 [證據](../exec-plans/completed/owned-backend-shutdown/Progress.md)。

2026-10-14 runtime-control source checkpoint：Source `partial`（status／專用授權／launcher
admission／durable receipt 的 source fixtures accepted；production STOP/START binding blocked）；
Runtime `not_reverified`，Live `not_applicable`，Product `pending`。完整 all-writer drain、
獨立本機 approval 與 graceful/no-respawn 尚未接入，RestartBackend 只保存 blocked，
不委派 legacy force/port cleanup。見 [固定 contract](RuntimeControl.md) 與
[驗證紀錄](../exec-plans/completed/runtime-control-source/Progress.md)。

2026-10-07 Taiwan progressive workspace checkpoint：Source `accepted`；Runtime
`not_reverified`；Live `not_applicable`（本次 cache-only source slice）；Product `pending`。
Header／selected watchlist／hot groups／stock chart／stock research 的 typed routes 與 generated
MCP relay 已有 source evidence。Safe backend profile 的 targeted regression 147 passed、
architecture tests 35 passed、checker 與 compileall 通過；最後 batch-bound／多來源補測的
workspace suite 25 passed。隔離 SQLite 的 1／20／100 檔 watchlist 均為 16 次 SQL，
query_only 與外部 IO negative checks 通過；不是 production latency 數據。Header 不讀
StockMaster universe，published breadth summary 缺失保持 unavailable；hot groups 仍有
universe scan。詳見 [完成紀錄](../exec-plans/completed/tw-progressive-workspace/Progress.md)。
本次未 restart、refresh provider、改 production DB、commit 或 push；standalone MCP Apps／
Web runtime adoption 與 first-paint 實測仍需另外驗收。

2026-09-14 台股 close-truth source checkpoint：Source `accepted`；Runtime `not_reverified`；Live `pending`；Product `partial`。Quote candidate qualification／原 receipt confirmation、index-specific close evaluation、bar phase、volume／breadth qualification、canonical auction history 與注入式 Daily coverage 已有 source regression。主驗證 486 tests／20 subtests、32 architecture tests、compileall 通過，另有 historical companion／authority 補測與 frontend typecheck。依唯讀現存 DB 回查可讀 2330／3711／3042 正確價格與 2330 試撮，EOD 保留 1931／1973；不可等同 runtime 採用或兩個正式 sessions 已驗收。Temporal 邊界見 [MarketTemporalContract](MarketTemporalContract.md)。

| Surface | Source | Runtime | Live | Product | Last verified at | Evidence | Limitations |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Instruction／truth navigation | accepted | not_applicable | not_applicable | accepted | 2026-08-27 | `AGENTS.md`; `docs/architecture/index.md`; nested `AGENTS.md` | Source-only governance；不代表 mechanical enforcement |
| Mechanical architecture guard | accepted | not_applicable | not_applicable | not_applicable | 2026-08-29 | `architecture/constraints.toml`; `architecture/debt.toml`; `scripts/check-architecture.py`; `backend/tests/architecture/`; US/TW consumer convergence validation | Guard v2封住TW與US outward/research protected storage models；仍有22個既有exact debt，accepted不代表debt已清零 |
| Shared Market Data Foundation | partial | not_reverified | not_reverified | partial | 2026-08-27 | `backend/app/market_data/contracts.py`; `backend/app/market_data/registry.py`; architecture debt | Canonical／Resolver seams 存在；仍有精確 legacy debt |
| Taiwan market | accepted | partial | partial | partial | 2026-08-31 | `docs/exec-plans/active/tw-closing-session-convergence-20260831/`; `docs/exec-plans/active/tw-outward-semantic-closeout-20260831/`; `docs/exec-plans/active/tw-backend-outward-contract-convergence-20260828/`; `docs/exec-plans/active/tw-us-shared-core-4-4-0-consolidation-20260829/`; `docs/exec-plans/active/tw-fugle-realtime-resilience-20260830/`; current source／targeted tests | Current index、quote-component、closing headline、session-close、capture semantic health與intraday provider boundary的source semantic closeout已收斂；本checkpoint未restart、未provider IO、未production DB mutation，正式09:00／13:30 session與REST／AI／MCP／Frontend parity待隔日驗收 |
| United States market | accepted | partial | partial | partial | 2026-09-01 | `docs/exec-plans/active/us-market-truth-convergence-20260901/`; `docs/exec-plans/active/us-market-realtime-daily-root-repair-20260901/`; `docs/exec-plans/active/us-backend-shared-core-convergence-20260829/`; `docs/exec-plans/active/us-index-missing-data-repair-gate-20260830/`; executable registry／manifest；targeted source validation；architecture guard | 1m canonical identity、producer與repair根修仍有效；Market Truth Core Source已完成typed partial health、policy-owned close authority、interval quality gate、四種comparison purpose、WAL snapshot consistency與diagnostic shadow diff。Compatibility facade、AI／MCP／Frontend consumer cutover、production DB cleanup、running Backend adoption、正式Live與browser Product仍待分開驗收 |
| Secondary markets | partial | not_reverified | not_reverified | partial | 2026-08-27 | current market modules／outward contracts | JP／KR／Crypto／Resource 不得推定與 TW／US 同等 acceptance |
| JP shared-market convergence | in_progress | daily_adopted | completed_daily_provider_verified | daily_mcp_verified | 2026-09-12 | `backend/tests/test_jp_canonical_daily.py`; `backend/tests/test_jp_session_reference.py`; `docs/exec-plans/active/jp-shared-market-convergence-20260912/Acceptance.md` | 正式 migration 至 0086，JP daily reader 已 on；Yahoo daily receipt／history 與 REST／proxy／獨立 HTTP MCP 已驗證，4384.T 保留 missing。盤中 bar-close reference／MCP selection／競價 gap 持續收束；J-Quants entitlement、canonical intraday、非價格 Research、完整 retirement 與 live session gates 未完成 |
| KR shared-core convergence | in_progress | partial | not_reverified | partial | 2026-09-12 | `backend/tests/test_kr_read_purity.py`; `backend/tests/test_kr_canonical_daily.py`; `docs/exec-plans/active/kr-shared-core-convergence-20260912/` | Daily consumer gated binding 與 offline AI／MCP lineage parity 通過；external MCP cache-only read 可回 truthful stale／missing。正式 schema 唯讀觀察為 0086、KR canonical 0 rows；rollout 未切換。Index／Intraday full canonical、非價格 dataset、venue coverage、KIS、正式 consumer adoption 與 legacy removal 未完成 |
| `omi.decision.v4` | accepted | partial | not_applicable | partial | 2026-08-29 | `docs/architecture/OmiDecisionContract.md`; source capability／projection registries；4.4.0 selection-bound regression；既有running direct/proxy/MCP AAPL evidence | 4.4.0 source已把`daily.ohlcv` effective limit傳入US canonical／chart reader；runtime與MCP host尚未adopt本輪source，不能用先前AAPL readback宣稱新selection path已Product accepted |
| Market temporal axes | accepted | not_reverified | not_reverified | partial | 2026-08-27 | `backend/app/market_data/contracts.py`; `docs/architecture/MarketTemporalContract.md` | Shared axes 已分離；projection-local release／reconciliation vocabulary 仍需逐 contract 收斂 |
| Taiwan Stock Detail Radar V2 / Price Map V3 | accepted | accepted | partial | accepted | 2026-09-06 | `docs/exec-plans/completed/tw-stock-price-map-layered-zones-v3-20260906/`; `tw.stock.price_map.v3`; 31 backend tests；14 frontend contract／live browser tests加1次final-restart live rerun；architecture guard；launcher 8458／3000 readback；2330／3711／5488 official／direct／proxy／Browser evidence | Price Map evidence仍只有completed daily；三檔因corporate-action coverage或history深度維持truthful partial／missing、`decision_usable=false`；本輪不宣稱全市場或current-session Live accepted |

## 2026-09-07 Taiwan backend／MCP 離線修復 checkpoint

- Source：accepted。共用 MIS actual-trade 判讀、分離 midpoint alias、修復 planner／session-close quality 與 default projection、exact-date bar window、completed-session breadth／screening、bounded source health 及 reader attempt telemetry；MCP public snapshot 已重建。
- Evidence：`docs/exec-plans/completed/tw-backend-mcp-convergence-20260907/Progress.md`；16 檔 targeted regression 439 passed，architecture tests 31 passed。最後 health-only 局部修正另有 162 passed／15 subtests，limit 防護最終 49 passed；architecture checker 與 compileall 通過。
- Runtime／Live／Product：not_reverified。本輪不重啟、不接真實 provider、不修改 production DB；使用者預定隔日實測。15 秒 freshness 門檻未調整，既有 provisional observation 不由讀取時鐘升級。

## 2026-09-08 Taiwan preopen／intraday evidence checkpoint

- Source：accepted（本輪 bounded scope）。stale projection monotonicity、snapshot／resolved current price identity、typed canonical auction breadth、partial attempt diagnostics、screening usability axes 與 health scope 已完成；保留原有 1m fallback resolver policy。
- Evidence：`docs/exec-plans/active/tw-preopen-evidence-20260908/Progress.md`；safe validation targeted regression 377 passed、architecture tests 31 passed，後續局部 regression 分別 100 passed 與 141 passed。各批次有重疊，不加總。
- Runtime／Live／Product：pending。新增 migration `20260908_0081` 僅於隔離 DB 驗證；正式 DB、runtime 與 provider 未操作。2454／6488 viewer／Tier-A coverage 待 2026-09-09 正式 session 驗收。
- Limitations：本輪 canonical auction breadth 不等於已新增 auction group／screening 排名；legacy removal 仍以正式 canonical／consumer parity 驗收為 gate。

## Architecture Guard v1 known limitations

- GET purity 目前檢查 router 內 direct call 與 side-effect keyword；若 `GET -> read_service() -> provider fetch` 經間接呼叫發生，可能無法偵測。
- Frontend provider selection 目前是 scoped lexical scan；provider 若經 helper、`URLSearchParams` 或 wrapper 間接傳遞，可能無法偵測。
- AI provider boundary 目前主要禁止 direct provider import；AI 若依賴會間接啟動 acquisition 的 market service，可能無法完整阻擋。
- 以上是 Guard v2 candidates，不代表目前已有對應 enforcement。只有出現實際漏網案例時才擴充 rule；不為理論完整建立全 repo call graph 或第二套 compiler system。

Registry／debt manifest 是 executable truth；parity test 只驗證 invariant，不保存 capability、dataset 或 debt 的固定數量，也不建立 YAML／Markdown inventory。

## 2026-09-06 Taiwan Stock Price Map layered zones V3 checkpoint

- Source：`tw.stock.price_map.v3`將exact evidence、raw evidence span、bounded research zone與exact decision trigger分層建模。Backend先依completed reference判斷upside／downside／current，再用台股有效tick與百分比padding形成research band；只有同側且raw gap符合政策的zone可合併。每區提供tier、primary evidence、evidence／method-family／source counts、strength components、trigger links與limitations；V2 bounds語意沒有被靜默改寫。
- Product：Stock Detail Radar保留既有單一surface，Price Map改為R／P0／S階層、真實比例band、精確trigger虛線與菱形、現價基準、軸外證據摘要及native details完整明細。圖內標籤分成左側zone lane與右側current／trigger lane；2330、3711、5488在1280px CUA實機檢查均無label collision或horizontal overflow。
- Runtime：21:01由既有official launcher完成最終`RestartServices`；確認repo root、root `.venv`、Backend 8458與Frontend 3000 owner lineage。OpenAPI direct path與Frontend proxy均採用V3；沒有provider refresh、DB migration或DB write。
- Data audit：唯讀官方盤後資料確認2026-09-04收盤為2330=2410、3711=588、5488=12.10；三檔Price Map reference、canonical daily close與trade date完全一致，direct／proxy的version、reference、basis revision及zone count一致。所有15個研究區皆為positive-width，6個decision trigger皆連回Backend zone。
- Validation：Backend targeted regression `31 passed`，changed modules compileall通過，architecture guard `23 actual / 23 declared`；Next production build通過；static request-lifecycle與三股live Playwright共`14 passed`，final launcher restart後三股live再跑`1 passed`。檢查涵蓋V3 attributes、11 ticks、reference marker、zone contract、accessible details、label collision、horizontal overflow、page error與console error。
- Limitation：2330／3711維持truthful `partial`，5488維持truthful `missing`；三檔`decision_usable=false`。V3改善結構與呈現，不把資料限制升級成可交易判斷，也不代表全市場／盤中／current-session Live acceptance。

## 2026-09-06 Taiwan Stock Detail Radar V2 checkpoint

- Source：台股個股右側技術區已收斂為單一`TaiwanStockDetailRadarSurface`；`tw.stock.price_map.v2` additive contract由Backend提供display axis、ticks、reference marker、basis revision、daily horizon與typed Decision Changes。Frontend不推導legal limit、support／resistance、freshness或decision semantics。
- Product：Price Map使用比例座標與固定26rem skeleton；Scenario改為按需展開，Evidence／External Context可折疊。超出±10% display contract的zone改列於明確「軸外價位」，不再clamp成同一軸頂假位置；週／月／今日切換仍把價位證據標為`[日]`。
- Runtime：18:02由既有tray owner正式`RestartServices`；launcher採用repo root、root `.venv`、Backend 8458、Frontend 3000且`reload=False`。OpenAPI、direct API與frontend proxy均回`tw.stock.price_map.v2`。
- Live／data audit：唯讀查詢TWSE／TPEx 2026-09-04官方盤後資料；2330=2410、3711=588、動態抽樣TPEX 5488=12.10，三檔均與canonical daily、Price Map reference及direct／proxy stable fields一致。這是三檔completed-daily抽樣，不代表全市場或intraday Live acceptance。
- Browser：CUA在1280px實際操作2330情境試算、Evidence與External Context，並檢查3711／5488的比例軸、軸外價位與truthful partial／missing；Playwright live acceptance另在1920x1080與2560x1440通過三檔DOM、11 ticks、reference marker、水平overflow及page-error檢查。

## 2026-08-28 Taiwan consumer convergence checkpoint

- Source：completed daily exact/series/universe、official index exact/series、official breadth、valuation、next-session、ADR、volume pace、technical、chips、derivatives、Radar outcome/automation/backtest、dashboard baseline、index chart/contribution、stock market-cap與AI explicit trade-date均改用canonical owner；protected consumer raw imports由Guard v2阻擋。
- Historical research freshness同時套用release qualification與receipt available-at cutoff；storage future row、late backfill receipt與future checkpoint不會倒灌point-in-time consumer。
- Breadth：改由canonical daily universe聚合，TWSE OpenAPI與RWD不再形成兩套consumer truth；多receipt仍以`BREADTH_COMPONENT_LINEAGE_NOT_COHERENT` fail closed。
- Quality：20/20 request為complete；不足history、continuity或unit lineage仍truthful limited。ETF applicability在semantic quality前生效。
- Source validation：consumer primary matrix `254 passed / 8 subtests`；受cutover影響的extended matrix `110 passed / 5 subtests`；architecture `18 passed`；cold daily/index/breadth/quote/dashboard `19 passed`；compileall與diff-check通過。
- Full backend baseline：final source修正前完整suite為`2428 passed / 31 failed / 1 error / 476 subtests`。其中本輪相關21個failure已由extended matrix逐一轉綠；剩餘database fixed counts、KGI fixture schema、dark checkpoint、US旁線與Windows ACL未在本輪改動或宣告通過。
- Runtime：port 8400 health/ready與project root/interpreter正確，但live v4仍缺新`trade_value_unit` projection，證明running process尚未採用本輪source；未獲restart授權，因此Runtime/Product不得標accepted。

## 2026-08-29 Taiwan final-cleanup source checkpoint

- Historical technical observation：explicit `trade_date`已貫穿daily／weekly／monthly technical report、advanced evidence、TAIEX benchmark與corporate-action relevant analysis end；historical request不再混入today/current-partial evidence。
- Completed-session stock aggregate：market service以同一次canonical stock-only snapshot提供selected rows、active-stock denominator與TWSE／TPEX coverage counts；ETF不再污染sector/ranking。
- Outward quality：sector covered count欄位已對正；`market.sample_ranking`固定投影`sample_only`，Backend registry與repo MCP offline schema digest同步。
- Source validation：受影響regression `300 passed / 122 subtests`；architecture `18 passed`；guard `26 actual / 26 declared`；changed modules compileall通過。
- Runtime／Live／Product：本 checkpoint 未restart、未provider IO、未DB mutation，也未重新採用MCP host schema；維持partial／pending，不由Source測試推定accepted。

## 2026-08-30 Taiwan Fugle realtime resilience source checkpoint

- Fugle新增為TAIEX current index、單一active-stock quote與1m bar的`SUBSCRIPTION` capability；單一runtime／allocator固定一條physical connection，訂閱組合為indices加active-stock aggregates／candles，總上限5。
- Stream event先進bounded latest-state buffer，duplicate／out-of-order／malformed event fail closed；materializer重用既有raw receipt與current-index／public-quote／intraday-bar transaction，使用`WEBSOCKET` lineage並mandatory reread，沒有新增migration或平行outward type。
- TWSE MIS index、quote、depth／auction與breadth共用provider-wide guard；429與`Retry-After`投影為`rate_limited`／cooldown，cooldown內不再發request，過期只允許單一recovery probe。
- Current index與breadth scheduler已拆成獨立lane；index job只刷新index，breadth使用獨立60秒設定。第二輪將breadth改為逐批bounded I/O並依實際calls計帳，429／cooldown後停止新批次；fresh且required fields完整的Fugle TAIEX partial evidence不再觸發MIS。
- Viewer lease採subscription-only sequential fallback：KGI acquire成功時不啟動Fugle，KGI unavailable／timeout才清理失敗handle並嘗試Fugle，任一時間只綁定一個public lease。Fugle lease只有在connection、entitlement、requested-symbol subscription ACK與fresh record全數成立時才標live。
- Fugle active-stock quote／1m bars的source scope擴至TWSE／TPEX；TPEX index仍未廣告。Provider payload venue不一致時fail closed，`isTrial`只投影indicative，不以`lastTrial`偽裝confirmed trade。
- Integration boundary：Fugle lease port是精確授權的market-owned `research_lease` integration；Fugle runtime health由`tw_realtime_lease_platform`投影，`system` router不再直接import provider runtime。
- Third-round source closeout：Fugle TAIEX previous-close seed由market platform強制exact previous-session official優先、same-session non-Fugle fallback，拒絕跨日current row、future lineage與Fugle self-seed；pending content hash在安全seed後可重試。
- Viewer lease heartbeat在provider terminal或bounded transition grace到期後，會清理舊provider handle並以同一public lease ID原子切換下一條subscription route；provider generation保持private，併發heartbeat共用單一replacement。
- TWSE MIS provider guard以generation／single-use attempt token關聯每個request outcome；較舊或重複的success不能清除較新的429 cooldown，只有當代single recovery probe成功可恢復healthy。
- Pre-release consistency closeout：breadth的external-call budget已在provider descriptor、runtime requirement、dataset operation、TW catalog與Shared registry一致為20，並由repair lifecycle執行；quote acquisition scope、AI／depth provider attempts與source health改以actual selected evidence為準，公共MIS availability維持獨立axis。
- Capability provenance closeout：quote outward的`primary_provider`／`provider_attempts`只由quote capability自己的`MarketDataResultV1.acquisition`產生，bundle-level `acquisition_scope`維持獨立request telemetry；KGI／Fugle cached quote不會再被MIS depth attempt改寫。Typed quote-depth API現在保留provider attempts、bundle scope與component lineage，AI只轉譯backend projection，Frontend沒有provider selection邏輯。
- Taiwan index context不再固定宣告Yahoo，source refs改列實際讀取的canonical current／daily與可選chips／contributions／intraday surface；`PUBLIC_BEST_EFFORT_NO_SLA`也已從canonical quote dataset移回public acquisition operation。
- Fugle TAIEX previous-close input lineage尚未獨立持久化；被選中的Fugle current-index evidence會以`FUGLE_INDEX_PREVIOUS_CLOSE_INPUT_LINEAGE_NOT_PERSISTED`明示。Owner為current-market platform／persistence，解除gate為additive versioned component-lineage migration、cache reread與outward replay regression。
- Frontend只為既有持久化資料保留legacy composite intraday source label mapping；Backend architecture regression禁止再emit `nstock_minute_stock_data_twse_mis_volume`或`yahoo_finance_chart_twse_mis_volume`。此相容seam必須等retention或migration清除既有rows後才可移除。
- Pre-release consistency source validation：affected matrix `242 passed / 3 subtests`；architecture checker `22 actual / 22 declared`、architecture／TW boundary matrix `53 passed`；changed Python modules `py_compile`與`git diff --check`通過。未做runtime restart、provider I/O、migration apply或production DB mutation。
- Capability provenance source validation：focused `84 passed`、public quote／component serialization `43 passed`、TW registry／dataset／architecture `110 passed`；architecture checker `22 actual / 22 declared`、Frontend TypeScript與OpenAPI property probe通過。未做runtime restart、provider I/O、migration apply或production DB mutation。
- Third-round source validation：Shared／TW擴大regression `214 passed`；architecture checker `22 actual / 22 declared`、architecture pytest `18 passed`。未做runtime restart、provider I/O或production DB mutation。
- Source validation：final affected matrix `227 passed`；architecture checker `22 actual / 22 declared`、architecture pytest `18 passed`、compileall通過。完整backend suite跑到100%且log未出現test failure，但pytest session cleanup遭既有`.tmp` Windows ACL `WinError 5`，因此safe profile未clean exit。
- Second-round source validation：focused加public-quote `82 passed`；Shared／TW擴大regression `213 passed`；architecture checker `22 actual / 22 declared`、architecture pytest `18 passed`、changed modules `py_compile`通過。未做runtime restart、provider I/O或production DB mutation。
- Runtime／Live／Product：source default仍為off；本機ignored `.env`已在commit後設為on，但running Backend尚未採用本輪source。兩次bounded provider probe均使用一條連線：TAIEX單一subscription，以及TAIEX加2330 aggregates／candles共3/5 subscriptions，credential、auth、entitlement與全部subscription ACK成功；未啟動materializer且DB零變更。週日無data event，因此payload、正式交易時段重連、production runtime與REST／MCP／Frontend outward parity仍pending。

## 2026-08-31 Taiwan outward semantic closeout source checkpoint

- Current index：AI market aggregate與index compact context在Shared Core `current_data_core.index`存在時只做outward projection，不再讀minute cache後二次resolve；legacy輸入缺canonical component時才保留相容resolver。Active-session legacy summary candidate同時要求same trade date與240秒內event time，stale／missing time不得fallback成current。
- Index contributions：market owner統一判斷expected trade date、component coverage、reconciliation、confidence與estimate availability；AI只消費producer `decision_usable`，row count與tool execution completed不再等同quality ready。
- Hot groups／quote components：Dashboard v1 list改投影正式scheduler-owned intraday group snapshot，preopen無actual trade如實為空；order-book／auction各自使用component resolved health、dataset health與lineage event time，parent quote stale/current不再污染component。
- Post-close／Fugle：Today technical report使用canonical session close，pending時只呈現最後盤中成交且不給技術分數；Fugle current-index descriptor不再廣告POST_CLOSE materialization，index anomaly ratio改由market-owned constant單一維護。
- Source validation：affected matrix `143 passed`；extended TW／AI／current-market matrix `160 passed / 12 subtests`；safe quick profile的architecture checker、architecture pytest、backend compileall、Frontend TypeScript與diff check全數通過。
- Acceptance boundary：未做runtime restart、provider I/O、production DB write／migration、MCP host adoption、browser E2E、commit或push。Runtime、正式交易Live與Product parity維持pending，隔日需分09:00 current-session與13:30 session-close兩個時窗驗收。

## 2026-08-31 Taiwan closing-session convergence Source checkpoint

- Headline identity：Quote outward新增backend-owned `headline_*` evidence bundle；session close與official daily只更新headline，不再覆寫`last_trade_*`。AI與Frontend改讀headline，保留last trade作獨立觀測。
- Compatibility closeout：REST `last_price/change/change_pct`在最終projection alias至同一組`headline_*`，真正成交identity只由`last_trade_*`持有；QuoteDepth僅在當下auction／preview／replay允許indicative覆蓋，盤後殘留indicative不得壓過official／session headline。
- Closing lifecycle：只有exchange authority、合法close-resolution session／event window與confirmation boundary可形成`session_final`；KGI broker callback維持candidate。Official daily reconciliation改成append-only metadata，不再把session finalization改名成official daily。
- Capture／health：收盤capture改由market-owned session-close acquisition執行，transport success與semantic ready分開計數；13:33後沒有current `session_final`時只能是partial／missing或帶明確原因的truthful unavailable，不能以舊quote假綠。
- Intraday boundary：KGI已可把bounded minute-kbar stream轉成canonical finalized 1m bars；NStock session total volume不再灌入最後一根bar；series coverage以requested-at為界區分`complete_prefix`／`complete_session`／`trailing_window`等狀態，AI、technical與volume projection都保留partial；quote／depth／auction candidate read按registered provider公平取樣，不讓單一provider先吃滿global limit。
- Intraday finalization／projection：NStock與Yahoo以interval end boundary擁有current-day bar finalization；Today與history保留`bar_type/finalization/indicator_eligible/price_semantics`。Completed-session close marker是cache-only projection event，official優先、session close fallback；它不寫DB、不計入`cached_count`、不進technical indicator。
- Closing volume／depth（2026-09-01 Source）：session-close canonical projection保留closing-match `tv`與session cumulative `v`；official marker可沿用official price但不奪取volume lineage。Production closeout在close-resolution以既有depth transaction做bounded MIS capture，13:33後cache-only；盤後只投影同交易日`closing_auction|close_resolution`的`closing_session_snapshot`，Frontend與AI明示non-tradable且`decision_usable=false`。Runtime／Live／Product尚未驗收。
- Production closeout owner：新增獨立於fixed-slot acceptance capture的bounded session-close scheduler，於13:30:01至13:34:01執行五個retry，使用Tier-A target planner、already-final short circuit與per-symbol partial／failure result。
- Current source validation：closeout targeted matrix `112 passed / 3 subtests`、相鄰matrix `32 passed`、Frontend純契約Playwright `6 passed`；safe quick的architecture checker、architecture pytest、backend compileall、Frontend TypeScript與diff check全數通過，targeted ESLint亦通過。Validation log：`.tmp/validation/20260831-231308/`。
- Acceptance boundary：未做runtime restart、provider I/O、production DB write／migration、commit或push。Source accepted不代表running Backend已adopt；現行port 3000的兩個較大TPEX smoke受既有dev runtime測試proxy隔離失敗，不列為Product acceptance。09:00 current-session、13:30 close-resolution、15:15 official daily與產品畫面仍須分開驗收。

## 2026-08-29 United States daily Shared Core source checkpoint

- `us.daily.ohlcv`的provider descriptor、Gateway planning、canonical acquisition、raw receipt、atomic persistence、cache reread、Resolver、quality與outward projection已接成單一production binding；manifest source gate為`US_DAILY_BACKEND_V1_SOURCE_ACCEPTED`，effective runtime mode仍維持off／未採用。
- US expected completed session、stock／ETF／index identity與volume applicability由US market-owned typed ports提供；`^SOX`不依賴company／SEC row，index volume保持`not_applicable`而不是0。
- Priority research與full-market EOD共用同一platform／transaction owner；Shared lifecycle不再反向import US service、calendar、ORM或transaction。
- REST chart/history compatibility、AI compact context、technical／Radar、valuation、overnight impact、ADR／cross-market、regional freshness與agentic daily refresh均由canonical platform／resolved bars投影；AI、market與watchlist consumer重新import `USDailyPrice`會由architecture guard失敗。
- Historical research candidate read以raw receipt `available_at` cutoff排除當時尚未取得的回補資料；GET/read path保持cache-only，provider I/O只存在於explicit POST／job operation。
- Source validation與未授權邊界記錄於`docs/exec-plans/active/us-backend-shared-core-convergence-20260829/SourceAcceptance.md`。本checkpoint未apply production migration、未provider I/O、未restart、未enable scheduler，也未驗證API／MCP／Frontend running parity。

## 2026-08-29 United States daily M9.0 rollout stabilization checkpoint

- Daily outward read明確固定為canonical cache-only；production acquisition另外由Shared `CapabilityRolloutState`控制。`canary`只允許設定內target，`off/shadow/compare`禁止acquisition，`on`才允許全市場。
- `USDailyOhlcvPlatform.refresh()`在任何Gateway/provider I/O前fail closed；US full-market EOD scheduler只有Daily acquisition rollout=`on`才可建立job。這是source enforcement，不以本機TW-only `.env`取代。
- REST chart/refresh response model以additive欄位保留expected/latest trade date、selected source/provider、fallback/reason、facts/decision usability、limitations、persistence/postcondition與raw receipt IDs；deprecated provider query只允許`auto`。
- Validation：兩組targeted/cross-boundary矩陣共119 passed；architecture checker `22 actual / 22 declared`、architecture pytest與compileall通過。Full backend 2505 tests執行到100%且無test failure輸出，但pytest session cleanup遭既有`.tmp` Windows ACL拒絕，正式profile未clean exit。
- Runtime：使用者透過正式launcher restart；direct／proxy health與readyz、runtime OpenAPI、三檔cache-only GET及read-only EOD job inventory證明M9.0 source/config已採用。Read binding=`canonical`，acquisition=`canary/canary_targets`且target count=1；restart後沒有新US full-market job。
- Live／Product：本checkpoint未provider I/O、未production DB write。AAPL／TSM／`^SOX`均truthful missing／unusable，direct與proxy一致；三檔allowlist/live seed、MCP/Frontend完整parity與canary gate仍pending。
- 最終runtime readoption：14:32正式launcher restart後，unknown canonical identity在direct與proxy均回結構化404；AAPL／TSM／`^SOX`合法cache-only GET仍truthful missing且不觸發acquisition。Read-only DB確認migration與US scheduler無新增副作用，因此M9.0 Runtime gate accepted。
- Precommit semantic preflight：既有focused matrix仍為`101 passed / 12 subtests`，但額外negative probe可重現technical payload明示missing／unusable後被generic builder提升為available／ready，以及Daily missing的`refresh_recommended=true`被清成false；public diagnostics repair仍可進legacy refresh owner，Chart／consumer尚未完整保留canonical truth。這不撤銷M9.0 rollout/runtime acceptance，但會阻擋`US_DAILY_PRECOMMIT_CLEAN`，必須先完成active plan M9.0.5。
- M9.0.5 Source closeout：上述negative cases已成regression並轉綠；repair job改走canonical Platform，legacy candidate store移除，Chart／Frontend改承接Platform truth。Focused matrix為`256 passed / 27 subtests`、architecture `22 actual / 22 declared`、Frontend ESLint／TypeScript通過。Runtime尚未restart採用，故下一gate為M9.0.6而非Live accepted。
- M9.0.6 Runtime adoption：15:30由既有tray owner正式`RestartServices`；repo root、root `.venv`、8400／3000、direct/proxy/UI與OpenAPI皆採用本輪source。Migration維持`20260829_0073`、US job count未變、三檔canonical row仍為0；restart期間新增raw receipts皆為既有TW scheduler，沒有US provider side effect。下一gate為三檔bounded live seed。
- M9.1 AAPL live evidence：一次explicit refresh用滿Yahoo／Alpha Vantage 2-call budget；Yahoo receipt已持久化，但8/28 bar的`close=null`，canonicalizer只接受到8/27，Alpha Vantage request失敗。修正post-acquisition receipt cutoff後，running direct／proxy都能cache-only重建Yahoo selection並truthfully回stale／facts-only；因expected/latest不相等，Live gate保持partial且未進TSM／`^SOX`。
- M9.1 retry／M9.3 stale Product parity：唯一追加的Yahoo-only retry job 8128只執行1次external call；receipt `116418` HTTP 200但8/28 close仍null，故postcondition正確失敗並永久套用本輪stop rule。完成typed Daily -> capability quality -> `omi.decision.v4` stale projection修正後，direct REST、frontend proxy、running OMI Search MCP與可見Frontend一致呈現expected 8/28、latest 8/27、Yahoo、stale、facts-only、decision unusable與refresh recommended；cache-only decision/MCP呼叫前後raw receipt與job計數不變。MCP snapshot digest為`107685377b25ccd1bcca72f4273a321d2aeeb4f15bbdbd172725622412f1321b`，runtime build為`df381534481ac358`。這只接受stale path，不建立三檔Live gate、precommit clean或publication權限。
- M9.1A／M9.1B free-provider Source checkpoint：Shared `ProviderResourceHealth`新增相容的resource identity，Daily legacy policy改由V2 descriptors投影；Alpaca SIP Historical已具備bounded client、pure canonical adapter、STOCK／ETF P2 descriptor、typed failure、transaction metadata與Yahoo missing-expected-session deterministic fallback。Fixture acceptance證明Yahoo 8/28 malformed時Alpaca candidate可經persist／mandatory reread由Shared Resolver選中，Yahoo完整時P2零call，index不會誤送stock endpoint。Source accepted不等於Live：本機尚未設定Alpaca credential，production active tuple仍保留Yahoo／Alpha Vantage；read-only DB顯示AAPL 8/28只有缺lineage的legacy Yahoo row，canonical full-lineage row仍為0、latest canonical仍為8/27。
- M9.1D Twelve Data Source checkpoint：Quote／Intraday REST client、header auth、typed provider errors與pure canonical fixtures已完成；2026-08-30 source又將Yahoo／Twelve capability-keyed descriptors接入US Quote／Intraday Shared Core。`PARTIAL_US_MARKET_VOLUME`保持可見，Twelve仍未加入Daily。這是source binding，不代表credential、runtime或live acceptance。
- M9.1C／M9.1E stock／ETF Live cutover：本機ignored env已設定測試credential；AAPL與TSM bounded live均在Yahoo expected-session不完整後由Alpaca SIP final OHLCV補至2026-08-28，receipt／canonical transaction／mandatory reread與Shared Resolver fallback通過。Production及candidate descriptor、manifest與legacy priority現固定Yahoo→Alpaca，Alpha Vantage Daily不在production inventory；其Fundamentals／Corporate Actions與quarantined rollback parser不受影響。
- M9.3A Candidate history coverage：同一`us.daily.ohlcv` executable truth新增typed minimum-bar intent及bounded `us.ensure_daily_history_coverage` operation；Gateway／Resolver不再把fresh-but-short series視為coverage完成，ordinary read/refresh仍保留temporal usability，history operation另要求provider-coherent coverage postcondition。AAPL與TSM以operation-scoped Alpaca-first planning各寫入537根canonical bars，restart後direct／proxy均cache-only回260/260 complete、latest 2026-08-28。Index volume `not_applicable`、Alpaca pagination truncation與`legacy_compat` lineage均有fail-closed regression；這不提供`^SOX`第二個Daily provider，也不解除index fallback缺口。
- M9.2／M9.3 runtime/product readback：19:56正式launcher restart採用repo root、root `.venv`、8400／3000；direct與proxy對AAPL／TSM均回8/28 current、Alpaca fallback且逐欄一致，running OMI Search `omi.decision.v4`與可見Frontend AAPL同樣current。cache-only read期間新增receipt全屬既有TW scheduler，沒有US provider side effect。
- Index limitation：`^SOX`只規劃Yahoo，8/28 malformed後latest維持8/27 stale；Alpaca descriptor正確不接受INDEX。Twelve Data官方資料描述與本機credential probe未建立可用`^SOX` Daily contract，實際1day request為HTTP 404。因此stock／ETF gate accepted，但三檔fresh／closeout gate保持partial，不能以SOXX等ETF替代`^SOX`身份。

## 2026-08-29 OMI 4.4.0 TW／US Shared Core source consolidation checkpoint

- TW Daily：market service將canonical completed Daily的`latest_data_date`作為finalized-through boundary；同日期provisional intraday evidence不再移除official close／volume／trade value／transaction count，較新的未finalized session仍可overlay。
- US Daily INDEX：Yahoo canonical adapter依instrument applicability處理volume；raw `0`與`null`對INDEX都產生`volume=None`／`volume_status=not_applicable`，不影響STOCK／ETF與1m regular zero-volume語意。
- AI／outward：normalized `omi.decision.v4` selection limit由Backend傳成US Daily既有`bars` bound；AAPL／TSM 260根需求同時限制Platform與chart reader，Frontend／MCP沒有新增補資料或coverage重算。
- Source validation：Shared／TW／US／AI matrix `282 passed / 27 subtests`；AI／API／US boundary補充matrix `54 passed / 64 subtests`；architecture pytest `18 passed`、checker `22 actual / 22 declared`；affected compileall、Frontend ESLint與TypeScript通過。
- 版本：source surface設定為4.4.0，定位為TW／US Shared Core consolidation立腳點，不代表全市場production complete。
- Runtime／Live／Product：本checkpoint未restart、未provider I/O、未production DB mutation，也未重新adopt MCP host；running 4.4.0 behavior仍為pending。`^SOX`第二Daily provider、full-market rollout與publication維持獨立gate。

## 2026-08-30 US Quote／Intraday Shared Core source checkpoint

- Source：`us.quote.snapshot`與`us.intraday.bars`已拆成兩個registry lifecycle，共用`USIntradayMarketPlatform`。GET與AI compatibility reader為cache-only；explicit refresh才可經Yahoo／Twelve acquisition、raw receipt、transaction、mandatory reread與Shared Resolver。
- Persistence：Quote使用additive `us_quote_snapshot` migration；Intraday沿用`market_intraday_bar`，但只有inner-joined完整lineage rows可成為candidate。舊的lineage-free US rows保持在本機資料中但fail closed，不做隱性backfill。
- Daily dependency：Previous Close與Volume Pace改從`USDailyOhlcvPlatform`的resolved series取得；Volume Pace再以同一個resolved Intraday series做same-time comparison，不再query raw `USDailyPrice`做`max(volume)`。
- Consumer：REST legacy payload shape保留；AI fill owner拆成`us.refresh_quote`與`us.refresh_intraday_bars`，`us.read_intraday_trend`只保留為cache-only compatibility reader。Frontend與MCP維持既有stable outward contract，不新增provider selection。
- Acceptance：source tests與migration tests已建立；4.4.0 runtime adoption、Twelve credential/live probe、正式交易時段session驗證、restart readback與product acceptance尚未執行。Intraday canonical shadow在runtime／parity acceptance前保留。
- Persistent-read closeout：Twelve descriptor limitations會隨persisted candidate重建，evidence session由event timestamp擁有；Quote／Intraday identity與descriptor applicability fail closed。Intraday repository以provider-fair allocation遵守總`RequestBounds.max_rows`，35-day raw cache read與5-day provider acquisition requirement已分離。
- Product semantics closeout：Volume Pace同時檢查5／20-session sample depth，任一不足均維持partial；historical baseline改由bounded canonical lineage aggregate query讀取Resolver-selected provider／source，避免20日高密度1m資料突破raw row bound。Daily resolved read horizon增至30 bars，Previous Close不再以Intraday history替代resolved Daily。US manifest移除misleading singular Daily reader，只保留capability-keyed bindings。
- Retention：`us_quote_snapshot`定義為30-day recent canonical cache；Source已接上bounded daily cleanup job，只刪除horizon外Quote rows並保留raw receipt。Materializer與cleanup預設皆feature-off，因此大規模symbol polling仍禁止。
- Source acceptance：合併後US／Shared／AI／MCP／migration targeted matrix `188 passed / 78 subtests`；Fugle／TW integration boundary matrix `51 passed`，先前`test_market_data_v2_dark_boundary`與`test_tw_data_core_boundaries`兩個cross-branch failure已關閉。後段分段backend matrix另為`732 passed / 5 subtests`；architecture checker `22 actual / 22 declared`、architecture pytest `18 passed`與compileall通過。完整backend pytest的單一process仍受Windows basetemp ACL cleanup阻擋。Source gate為`US_INTRADAY_QUOTE_SOURCE_CLOSEOUT_ACCEPTED`；production migration apply、runtime restart、live provider／session與REST／AI／MCP／Frontend product parity仍pending。

## 2026-08-30 US Quote／Intraday materializer與outward Source checkpoint

- Materializer owner：新增feature-off的US market background owner；target universe由設定擁有，預設`AAPL,TSM`且hard bound為2。Quote預設300秒、Intraday預設60秒；只在US trading day的PRE_OPEN／CONTINUOUS／CLOSING_AUCTION／POST_CLOSE執行，Closed不開DB、不做provider I/O。Quote與Intraday共用non-blocking run lock，且每target的provider budget最多2。
- Persistence／retention：Materializer只呼叫既有`USIntradayMarketPlatform.refresh_quote()`／`refresh_intraday_bars()`，沒有第二套provider選擇、transaction或cache。Quote cleanup是獨立daily bounded batch，30-day horizon，不刪RawFetchResult或Intraday rows。
- Outward binding：REST新增cache-only resolved Quote GET；Intraday response嵌入同一份Quote projection與backend-owned `current_observation`。當Quote比最新resolved bar舊時，backend保留較新的bar作current observation；Ranking、AI、Detail Today與Regional Tape不自行選provider或觸發refresh。Yahoo delayed limitation不會被AI轉成live，Twelve provider與`PARTIAL_US_MARKET_VOLUME`維持可見。
- Source validation：materializer／US shared core／AI context／foundation seam／database contention／architecture targeted matrix `176 passed`；changed Python compile、Frontend ESLint／TypeScript與OpenAPI schema probe通過。這只是Source checkpoint；production migration apply、formal restart、Yahoo／Twelve live、session readback、MCP adoption、Frontend E2E與runtime p50／p95仍pending，尚不可宣告`US_INTRADAY_QUOTE_PRODUCT_CLOSEOUT_ACCEPTED`。

## 2026-08-30 US Market Core convergence Source checkpoint

- Priority Daily contract：`reconcile_us_priority_ohlc()`的executable intent已由monthly／72改為provider-coherent Daily／260；`^GSPC`、`^DJI`、`^IXIC`、`^SOX`、`^NDX`、`^VIX`仍共用`USDailyOhlcvPlatform`與既有canonical Daily repository。Temporal或minimum-history postcondition不足時維持partial與explicit coverage limitation，不以UI aggregation需求或provider best-effort冒充260根完成。
- Current observation lineage：Intraday outward現在分開提供`current_source_status`與`bar_source_status`；`source_status`只保留為chart／bar health相容alias。Backend依resolved Quote與resolved Bar的event time選`current_observation`，且該observation保留provider、source、freshness、fallback與limitations；headline與Regional Tape使用current evidence，professional intraday chart使用bar evidence。
- Consumer truth：AI intraday projection優先讀`bar_source_status`，不再把current Quote provider漏到bar contract；Frontend來源提示改為resolver-selected provider，並獨立呈現partial、delayed、stale、fallback與unavailable，不再將Twelve Data誤標成Yahoo。正式監控窗內的time-based stale優先於vendor delayed標記，避免較嚴重的老化被降級。
- Source validation：附件列出的US Daily／Index／Quote／Intraday／Materializer／Research／AI／Shared Technical affected matrix為`119 passed`；P1A／P1B聚焦矩陣為`66 passed`。Architecture checker、architecture pytest、backend compileall、Frontend TypeScript、targeted ESLint與`git diff --check`通過；pytest只有既有`.pytest_cache` ACL warning。
- Acceptance boundary：本checkpoint只建立`US_MARKET_CORE_CONVERGENCE_SOURCE_READY`。本輪沒有provider I/O、production DB write、migration apply、runtime restart、MCP host adoption、正式交易時段Live Gate、Frontend browser／E2E、commit或push；這些仍是獨立Runtime／Live／Product／Git gates。Worktree仍混有TW與Shared變更，後續只能exact file／hunk staging，禁止`git add .`。

## 2026-08-30 US Market Core Control Plane Source checkpoint

- Daily operation：priority repair現在執行operation-wide symbol、external-call、provider-attempt與runtime budgets，CANARY rollout由本次實際target universe建立；單一symbol失敗會rollback並記錄error result，不阻斷後續target。Daily candidate reader以跨registered providers與unregistered rejection lane共用的總`max_rows`做fair allocation與fail-closed sentinel。
- Daily eligibility：US-owned canonical eligibility specification現在同時要求row／raw receipt／Source Registry identity一致，且`raw.parser_version`與row contract為exact或`parser+suffix`相容；Daily repository與full-market EOD共用相同SQL-safe規則。Source mismatch、parser mismatch或其他不合格raw row只能回rejection／partial，不得誤判current。Shared candidate model未加入US-specific row-budget invariant，避免改寫TW repository行為。
- Current truth：current observation仍由resolved Quote／Bar event time決定，但Previous Close只接受exact expected completed-session Daily。Quote內的previous-close欄位只保留provider diagnostic；Daily缺失時REST／AI／Regional Tape保留null與`CANONICAL_US_DAILY_PREVIOUS_CLOSE_MISSING`，不在consumer端回退重算。
- Materialization：`USIntradayPlatformResult`正式擁有profile-aware postcondition，Materializer不再讀取Shared result不存在的欄位。`recurring_current`使用1-day acquisition／600 bars並要求current evidence；`bootstrap_latest_available`使用最多5-day／1000 bars，Closed session可將Friday canonical evidence判為bootstrap success，但health仍為stale且不冒充live。Yahoo range由typed requirement映射；executor在Gateway前強制`max_bars`與`max_rows`。Exception path以reservation守住operation external-call hard budget；runtime summary依lane + capability保留equity／index狀態。Explicit `us.bootstrap_current_market_cache`已接tracked internal Job、typed bounded operator POST與retry mapping；cache滿足時零call no-op，仍未接startup或GET。Quote retention可在materializer關閉時獨立註冊，所有新增enable flags預設off。
- Source validation：US／Shared／AI／cross-market targeted matrix `222 passed`；後續Canonical index fixture regression `3 passed`，US total-budget加TW boundary matrix `8 passed`，後段backend matrix `814 passed / 5 subtests`。Pre-runtime hygiene focused matrix `35 passed`，OpenAPI executable inventory同步為421 operations total／420個`/api` operations並明確守住Quote cache-only GET、refresh POST與Bootstrap operator POST。Architecture checker `22 actual / 22 declared`、architecture pytest `18 passed`，changed Python compile、Ruff、Frontend ESLint／TypeScript與`git diff --check`通過。完整single-process backend suite本輪未重跑；既有Windows default pycache／basetemp ACL風險不構成本Source gate的runtime證據。
- Final Closeout validation：Daily／Priority／Intraday／Bootstrap Job／EOD／AI boundary擴大矩陣`130 passed`，最終Platform／Materializer／acquisition focused matrix`46 passed`；architecture pytest `18 passed`，checker維持`22 actual / 22 declared`。Backend compileall、changed-file Ruff、Frontend TypeScript、targeted ESLint與`git diff --check`通過；pytest只有既有`.pytest_cache` ACL warning。
- Bootstrap budget／scheduler final Source closeout：Shared requirement新增typed `EvidenceTarget.CURRENT`／`LATEST_AVAILABLE`；Acquisition只把fresh evidence視為fresh，但Bootstrap遇到第一個required fields完整的usable stale candidate即可停止不必要fallback。加入Index Intraday lane後，Default cold-bootstrap budget固定為16個normal-path calls加2個fallback headroom；Sunday空cache的6 Index與AAPL／TSM各自Quote／Intraday fixture以16 calls完成，first-provider failure可在18-call hard bound內fallback，雙provider unusable維持fail-visible。Materializer ledger按actual acquisition summary計帳，persist／reread exception保留已知calls；pre-acquisition failure不再永久消耗後續lane budget。Scheduler尚未改為single owner，但runtime summary已累積每lane run outcome、lock contention、duration、provider calls與refreshed symbols；同lane連續兩個interval因`materializer_run_in_flight`跳過仍是明日Runtime starvation blocker。
- Final Source validation：Bootstrap／Gateway／Shared Core／Job／API inventory／manifest／architecture targeted matrix `142 passed / 64 subtests`；architecture checker維持`22 actual / 22 declared`。Changed-file Ruff、isolated Python compile與`git diff --check`通過。Executable integration manifest已交接至`US_MARKET_CORE_SOURCE_CHECKPOINT_READY`，但mixed-worktree dependency inventory仍未stage。
- Acceptance boundary：本輪沒有provider I/O、production DB write／migration apply、runtime restart、正式session Live Gate、MCP／Frontend runtime adoption、browser E2E、commit或push；Runtime／Live／Product／Git仍pending，scheduler contention必須在Runtime Gate實測，不能由Source counters取代。
- 22:23 Runtime preflight：官方8400／3000 runtime健康，backend identity為本repo root與root `.venv`，但running OpenAPI只有382 paths且沒有Bootstrap operator，materializer health也缺少current source的index lane與cumulative counters，因此仍是stale source、Runtime adoption未通過。Production DB已在Alembic `20260830_0074` head，但Quote cache與Bootstrap Job均為0；AAPL／TSM direct及frontend proxy cache-only GET如實回`policy_unsatisfied`與null quote，未觸發provider I/O。本次只做read-only probe，沒有migration、restart或DB mutation。

## 2026-08-30 US Index missing-data repair gate source checkpoint

- Control Plane新增獨立、預設啟用的六指數repair gate；每次interval先以canonical cache-only Daily／Quote read稽核，滿足時零provider call且不建立Job。GET、Frontend、MCP、AI與Shared Core未加入acquisition、enqueue或write。
- 缺口以`index-gate:<expected_trade_date>`建立tracked JobRun；active lease、30分鐘cooldown與同一completed-session最多2次attempt會抑制重複工作。單次Daily／Quote各有12 external-call hard budget，universe固定為`^GSPC`、`^DJI`、`^IXIC`、`^SOX`、`^NDX`、`^VIX`。
- Repair重用`reconcile_us_priority_ohlc`與`materialize_us_intraday_capability`的provider／transaction owner；只有持久化後重新讀取同時通過Daily temporal+260-bar coverage及Quote bootstrap-latest postcondition才標success。Priority ledger同步改用typed `AcquisitionSummary.external_calls`，不再讀取不存在的`attempts`。
- Source validation：新gate `10 passed`；priority+gate `18 passed`；scheduler／materializer／job retry／health／API inventory `66 passed / 64 subtests`；擴大US Daily／Intraday／Bootstrap matrix合計`149 passed`。Architecture checker為`22 actual / 22 declared`、architecture pytest `18 passed`，changed-file Ruff與isolated compile通過。Lineage migration第一次僅因sibling worktree `.tmp` sandbox權限失敗，取得精確目錄權限後同一測試通過。
- 已授權production repair JobRun `8377`保持truthful error：Quote 以6個Yahoo calls補齊6/6並由persisted reread通過；Daily取得每檔260 bars但最新只到2026-08-27，expected 2026-08-28仍缺一個session，因此6檔Daily postcondition未通過。Direct 8400與Frontend proxy 3000已可讀Quote價格及260根Daily，狀態仍為`stale`／`partial`。
- 後續cache-only planner回`cooldown`、attempt `1/2`且Quote缺口為0，沒有立即重打provider。Running process未restart採用新scheduler source，亦未做browser UI驗證；因此automatic Runtime adoption、完整Live freshness與browser Product acceptance仍pending。

## 2026-08-31 US temporal expectedness Source checkpoint

- Shared／US contract：Shared新增單一正交`CapabilityExpectation = not_expected | expected | required`；US policy依Backend calendar phase投影Quote／Intraday expectedness，session scope、descriptor support、instrument applicability、availability、evidence freshness、provider snapshot freshness與trade recency維持獨立欄位。`expected_but_missing`只作derived outcome，不能掩蓋producer／cache缺口。
- Quote freshness：Quote provider snapshot以`fetched_at`判斷，last trade以`event_at`判斷；fresh snapshot加old trade回`LAST_TRADE_OLD_BUT_PROVIDER_CURRENT`，不再把無新成交誤報為provider stale。Intraday bars仍以bar event age判freshness。
- Change reference：相容`previous_close`仍是exact expected completed-session Daily；新增`prior_regular_close`、`current_day_regular_close`與typed `change_reference_*`。盤前／正常盤只用prior regular close，盤後只用當日finalized regular close；缺失時回`CURRENT_DAY_REGULAR_CLOSE_PENDING`，不沿用前一交易日close。
- Outward consumer：REST Quote／Intraday、AI capability projection／brief與Frontend Today共用Backend `market_phase`、`capability_expectation`、source status及change reference。Frontend不從本地時鐘推session truth，也不把Daily close偽裝成current quote；missing、required missing、no trade與not expected使用不同文案。
- Source validation：Temporal／Shared Core／close-session `55 passed`；AI／US market `146 passed`；materializer／outward／foundation／capability `119 passed / 12 subtests`；US boundary／MCP補充`30 passed`。Architecture checker `22 actual / 22 declared`與architecture pytest `18 passed`；OpenAPI source probe、Frontend TypeScript／ESLint與mock Playwright `1 passed`。
- Acceptance boundary：`US_TEMPORAL_EXPECTEDNESS_SOURCE_ACCEPTED`只接受Source；Runtime restart、provider I/O、production DB mutation、正式盤前／盤中／盤後Live Gate、MCP host adoption與running browser Product驗證仍pending，不能由source tests取代。

## 2026-08-31 US regular-session runtime／consumer parity checkpoint

- Backend `current_observation`由未套presentation scope的current-session canonical Quote／Intraday evidence決定；`regular／extended／all`只過濾chart points，切換scope不得改變headline。`session_coverage`獨立揭露同一trade date的regular／extended coverage與requested slice count。
- Frontend不做silent session fallback；selected slice為空但其他session有資料時顯示明確可用筆數與切換提示。5秒cadence只標成local cache polling，不宣稱provider每5秒更新；internal pre-resolution code不當成warning，cache-only policy改以人類可讀文案呈現。
- 正式launcher於2026-08-31 22:14 Asia/Taipei採用bounded equity materializer設定，target固定AAPL／TSM；Quote與Intraday首輪均2/2成功、0失敗，Intraday使用2個external calls且無reentrant／lock skip。Index lane維持關閉，未擴大full market。
- TSM direct REST與Frontend proxy parity：regular 47、extended 295、all 342，三種scope headline相同；Quote provider snapshot fresh且trade current，Yahoo delayed limitation仍可見。實際browser Today regular圖表可見、scope切換不改headline、cache polling文案正確且console error為0。
- Source validation：Backend focused 161 passed；Frontend TypeScript、targeted ESLint、focused Playwright 1 passed；Architecture guard 22 actual／22 declared。此checkpoint接受bounded AAPL／TSM Runtime／Live／Product，不代表交易所級live entitlement或full-market coverage。

## 2026-08-31 US Realtime producer coverage repair Source checkpoint

- Producer owner：Index current lane 現在同時具有 feature-off 的 `quote.snapshot` 與 `intraday.bars` scheduler owner，兩者共用同一組 bounded 六指數 universe；cold-cache bootstrap 也同時覆蓋兩項 capability。Equity lane 可選擇由 configuration、active US portfolio holdings 與 enabled US watchlist 合併 universe，最終仍由 materializer hard bound 截斷；dynamic owner 預設關閉，不會自行擴張既有 AAPL／TSM runtime quota。
- Freshness contract：Shared freshness basis 新增明確 `event_time`／`received_time`／`fetched_time`；US Quote resolution 與 provider health 使用 fetched time，last-trade age 保持 event time，Intraday bars 使用最新 bar event time。Recurring profile 將 producer refresh-due 固定為 180 秒、consumer stale-after 固定為 300 秒；Quote scheduler tick 為 120 秒，避免 producer 與 consumer 同時跨過 stale boundary。
- Source health：US `GET /source-health` 已恢復純讀，不再 sync／commit snapshot；歷史 snapshot 改由明確 `POST /source-health/snapshot` mutation 擁有。Projection 納入 canonical Quote／Intraday provider-target rows、freshness basis、latest observed/fetched time、snapshot age、event age 與 descriptor limitations。
- Acceptance：本 checkpoint 只有 Source acceptance；尚未 restart 正式 launcher、未開啟 Index Intraday 或 dynamic universe、未做 provider I/O、未新增 production DB row，也未重新宣稱 Runtime／Live／Product accepted。
- Read-only runtime projection：8400 health 已可讀到 Quote 120 秒interval、Index `quote.snapshot,intraday.bars` capability 與新freshness contract，表示running API projection已載入source；但`index_intraday_enabled=false`，且本輪沒有producer run／provider／DB evidence，因此Runtime activation、Live與Product gate仍pending。

## 2026-09-01 US Index Runtime activation／TW freshness checkpoint

- Runtime adoption：本機ignored `.env`已開啟`ENABLE_US_INDEX_QUOTE_MATERIALIZER`與`ENABLE_US_INDEX_INTRADAY_MATERIALIZER`，並由正式launcher restart採用。Health回Index lane兩項capability均enabled；Quote連續run為6/6 success，Intraday連續run為5/6 partial，累積counter持續增加。
- Live evidence：`^GSPC`、`^DJI`、`^IXIC`、`^SOX`、`^NDX`的cache-only 1m read均有current-session bars、Yahoo lineage、fresh provider snapshot與`CURRENT_INTRADAY_BARS_AVAILABLE`。`^VIX`最後bar停在2026-08-31 23:51:46+08:00，outcome為stale／`PROVIDER_SNAPSHOT_STALE`，因此Runtime summary保留單一failure，不將它冒充current。
- Product evidence：正式Frontend選取SOX後，Today的regular bars由151持續推進至164，Yahoo Chart延遲標記與實際盤中折線可見；「今日走勢資料不足」不再出現，browser console error為0。Frontend只輪詢cache，沒有新增GET acquisition或consumer provider fallback。
- Taiwan freshness：Dashboard v1 freshness不再使用固定90／600秒wall-clock門檻判斷所有session。Active session使用scheduler cadence加grace；completed／previous session只有trade date相符且存在13:30後evidence時投影`latest_completed_session`。2026-09-01 00:00後Direct與Frontend proxy均回trade date 2026-08-31、`previous_session`與`completed_session_date` basis。
- Source validation：TW Dashboard、US Materializer、US Shared Core與System Health focused matrix為`85 passed`；changed-file Ruff通過；Architecture checker維持`22 actual / 22 declared`。
- Acceptance boundary：主要US index surfaces的Runtime／Live／Product已接受；VIX仍是明確partial，不代表六指數全綠或exchange-grade realtime entitlement。Yahoo仍帶`DELAYED_VENDOR_EVIDENCE`，canonical US Daily previous close缺口仍可見。本輪未commit、未push、未擴張symbol universe或新增provider quota。

## 2026-09-01 US realtime／daily root repair Source checkpoint

- Minute identity：Yahoo 1m adapter把provider秒級timestamp保留為lineage event time，canonical bar identity固定為minute-aligned `[start, start+1m)`；同分鐘重複row以最新provider timestamp deterministic dedupe。Transaction owner拒絕非整分鐘、非一分鐘duration或future lineage event，避免錯誤identity再次落盤。
- Existing-data safety：新增Yahoo 1m bounded integrity inspector，只讀回報非整分鐘、同分鐘衝突、缺lineage與recommended survivor；固定`dry_run=true`／`writes_performed=0`。本checkpoint未對production DB執行cleanup或write。
- Cadence／ownership：recurring producer refresh-due為45秒、consumer stale-after為180秒，Quote與Intraday tick都是60秒；source目標為正常交易時段current evidence age p95不超過90秒。Materializer lock改為`lane_id + capability` keyed owner；同key fail-fast，不同lane／capability可獨立執行。Counters分離provider acquisition、cache satisfied、persistence與selected evidence，不再把cache hit算作refresh。
- Temporal／fallback：Quote與completed Daily新增calendar-owned `omi.us.session_date_relation.v1`，同日、current-session對previous completed session、真正Daily lag分開投影。Yahoo不可用時仍只依typed descriptor讓Stock／ETF進Twelve fallback；Index維持Yahoo-only並明示`US_SINGLE_ELIGIBLE_PROVIDER`。Index repair從永久exhausted改為cooldown、bounded attempt window、manual-attention backoff後可重試，lifetime attempt持續可觀測。
- Product source：US headline在所有Today／Daily／Weekly／Monthly圖表週期都只讀Backend `current_observation`，不再退回最後一根chart close；無current quote時明示missing與歷史reference。所有畫面輪詢仍是cache-only，不新增consumer acquisition。
- Source validation：US canonical／Shared Core／materializer／temporal／repair／health／foundation／Daily相鄰matrix `204 passed`；AI／selection／Daily補充matrix `21 passed`；architecture tests `18 passed`，guard `22 actual / 22 declared`；Python compile、task-owned Ruff、Frontend TypeScript／targeted ESLint與mocked Playwright `2 passed`。Safe quick全數通過，log在`.tmp/validation/20260901-020145/`。Full selected-file Ruff另看見進場時已存在於大型dirty `service.py`與`intraday_transaction.py`的unused imports，本輪未跨task清理；排除F401後沒有其他lint finding。

## 2026-09-01 US realtime／daily root repair Round 2 Source checkpoint

- AI canonical truth：agentic gap scanner改讀US cache-only resolved Quote／Intraday的`capability_expectation`；tool execution只保留為session diagnostics，不能把missing canonical data提升為ready。Explicit capability要求逐項滿足；legacy combined trend相容路徑仍接受Quote或Intraday任一可用。
- Priority Daily／EOD：scheduler預設開啟且每輪受20 symbols／20 external calls／2 provider attempts限制；六個US indices與active holdings固定排在rotating watchlist之前，cursor不再延後critical targets。所有read／repair仍重用`USDailyOhlcvPlatform`。
- Existing-data repair：新增`omi.us.intraday_minute_repair.v1` bounded transaction與tracked POST job，dry-run預設且apply必須產生per-job audit manifest；rollback可還原survivor、deleted bars與lineage。有minute-aligned canonical bar時完整保留其OHLCV；只有provisional snapshots時依event order合成OHLC，volume／trade value採max。GET inspector維持純讀。
- Read-side hardening：US Yahoo 1m candidate遇到非整分鐘或同minute bucket重複時分別投影`NON_CANONICAL_MINUTE_IDENTITY`與`DUPLICATE_MINUTE_BUCKET`，resolved dataset維持partial而非complete。
- Production read-only evidence：SQLite `mode=ro`第一批200 conflict groups涵蓋35 symbols與2026-07-22，planned delete 689、missing lineage 889、仍有後續批次，`writes_performed=0`。本checkpoint未apply cleanup、未restart、未做provider IO或正式Live／Product驗收。
- Round 2 validation：AI freshness `4 passed`、Priority EOD／scheduler `19 passed`、job retry `2 passed`、repair／rollback／OHLC policy `3 passed`、read-side rejection `1 passed`；architecture guard維持`22 actual / 22 declared`，changed Python compileall與OpenAPI inventory probe通過。
- Acceptance boundary：這是Source acceptance。未apply production DB cleanup、未restart正式launcher、未做provider I/O或正式交易時段Live量測、未驗證running MCP／Frontend product adoption，也未commit或push。Active universe擴張維持deferred。

## 2026-09-01 Taiwan index／close-auction wiring Source checkpoint

- Index intraday owner：`tw.market_index.intraday` 由 `taiwan_current_index_snapshot` 的 lineage-complete canonical observations 衍生；同分鐘先按 provider/source resolution 再做 deterministic OHLC aggregation。Fugle TAIEX raw identity 必須是 `IX0001`，歷史 `IR0001`／TAIEX TRI 誤標 row 會以 typed rejection 排除。`/indices/{index_id}/intraday` 已切換到此 cache-only platform，production scheduler 不再寫入 legacy `taiwan_index_minute_snapshot`；legacy table 未刪除、未改寫。
- Close semantics：13:30 current index observation 若仍是 provisional，只能投影 `session_close_marker`／`session_close`；只有 release-qualified、非 provisional 且 final/corrected/official-final 的 official daily evidence 才能投影 `official_close_marker`／`official_close`。兩種 marker 都是 projection event，不納入 indicator 或 persisted coverage。
- Index directory：新增 `tw.market_index.directory` durable versioned snapshot/items 與 explicit refresh operation。GET 只讀 latest successful snapshot；missing schema／empty DB 回 typed missing，stale 保留 items 並明示限制，provider failure／empty refresh 不覆蓋前次成功版本。Additive migration source 已建立但未套用 production/local DB。
- Tier-A targets：Production intraday、session-close 與 quote-contract acceptance 共用 typed ordered plan，canonical origin 順序為 configured、holding、active lease、watchlist；acceptance canary 是明確 operation profile，不代表 production universe completeness。
- Acceptance boundary：本 checkpoint 僅代表 Source 接線與 targeted source evidence。未 apply local/production migration、未 restart 正式 launcher、未做 provider I/O／refresh、未執行正式交易窗口 Live gate、未驗證 running Frontend／MCP adoption，也未 commit 或 push；Runtime、Live、Product 與 Git publication 全部維持 pending。

## 2026-09-01 Taiwan canonical bootstrap／runtime closeout checkpoint

- Source：Stock/ETF canonical Base-1m與TAIEX/TPEX Base-1d都有explicit bounded tracked jobs；Stock/ETF使用Tier-A plan、1m/5d及既有acquisition/transaction，TAIEX保留最近最多260 sessions，TPEX最多20 sessions且HTTP 520最多重試3次。Legacy約226萬intraday rows沒有bulk promotion，GET/read仍cache-only。
- Projection semantics：post-close Index headline在official close未到位時可選trade-date相符、final且qualified的canonical Base-1d；Chart quote-side改讀canonical public quote projection，不再呼叫legacy intraday trend。VWAP只適用intraday且跨session reset；1d/1w/1mo明示not applicable。
- Runtime：launcher-owned精確restart後，8400 identity為本repo與`.venv`，3000 identity為本frontend且proxy指向8400。Running OpenAPI包含兩個bootstrap routes；3711 direct/proxy chart同時回quote value 610與Base-1m history missing，TAIEX post-close selected candidate為`completed_daily_bar`且official close保持pending。
- Product：3711 Today實頁顯示「最近完成交易日 610」與「1 分 K 尚未建立完整」；Daily／Weekly／Monthly日期分別顯示`YYYY/MM/DD`、`YYYY/MM/DD 週`、`YYYY/MM`。`last_verified_at=2026-09-01 Asia/Taipei`。
- Validation：targeted Backend `161 passed / 72 subtests`，bootstrap補強`2 passed`；Frontend TypeScript、targeted ESLint、production build與contract `5 passed`；architecture checker `22 actual / 22 declared`，safe quick PASS。
- Acceptance boundary：Source、Backend/Frontend Runtime adoption與上述cache/product truthfulness accepted；provider bootstrap未執行，正式09:00／13:24／13:31／15:15 Live windows與MCP host未重驗，因此完整Live／Product／Consumer parity仍pending。未commit、未push、未啟用pruning、未刪legacy data。

## 2026-09-01 US Market Truth convergence shadow Source checkpoint

- Contract owner：新增typed `USCloseEvidence` identity/version/fingerprint、close roles、latest/current/headline observations、comparison references、backend-owned numeric change metrics、named-policy reconciliation與Snapshot／Series component revisions；dangling identity、price-unit／currency／basis incompatibility與impossible-state由contract fail closed。
- Read owner：`market_truth.py`只使用caller-owned SQLAlchemy Session、caller-provided `evaluated_at`與既有resolved Quote／Intraday／Daily platform；不建立Session／clock，不做provider selection、provider I/O、refresh、repair、enqueue、commit或第二份cache。
- Close policy：released exact Daily優先；time落在close bucket的bar只形成unverified close-boundary evidence，沒有instrument-specific official proof就不能升格official。Provider previous-close hint採deterministic default-deny gate，只能在qualified context作display-limited reference，永遠不是research-usable或exchange authority。
- Session boundary：US session分類移到market-owned `session_policy.py`；`MarketSession.CLOSING_AUCTION`不再進legacy regular points、volume pace或current-day regular close。Series scheduled interval count由交易日calendar close動態計算，early close不固定390。
- Shadow surface：新增cache-only `GET /api/us-market/truth/{symbol}`，大型1m series由revision-linked `GET /api/us-market/truth/{symbol}/intraday`分離；既有intraday endpoint尚保留為rollback surface。Compatibility facade、shadow diff telemetry、AI／MCP／Frontend consumer cutover與legacy owner removal仍pending，故本checkpoint不是完整Market Truth convergence closeout。
- Source validation：targeted matrix `120 passed / 64 subtests`，新增route／contract focused matrix `29 passed / 64 subtests`；唯一pytest temp ACL setup error在sandbox外精確重跑為`1 passed`。Architecture checker `22 actual / 22 declared`、architecture pytest `27 passed`；safe quick的Backend compileall、Frontend TypeScript與`git diff --check`通過。Read-only production SQLite smoke驗證AAPL／TSM／`^SOX`可以compose且既有missing／limited／data-quality限制未被隱藏。本checkpoint未做provider I/O、production DB write、runtime restart、running OpenAPI／MCP adoption或browser Product驗證。

## 2026-09-01 US Market Truth core-closeout Source checkpoint

- Partial truth：Snapshot health改為typed quote／intraday／daily component status；單一或全部component missing都維持可序列化的partial／missing truth。Unknown symbol為404，已知client input為400，內部identity／contract錯誤不再被誤包成400。
- Close authority：移除evidence自帶的eligibility claim；`USCloseResolutionPolicy`依NASDAQ／NYSE／NYSE Arca venue或明確index identity採default-deny proof rule，policy context必須與evidence identity一致。沒有宣告的venue、index或proof source不能升格official close。
- Interval quality：final regular interval close必須同時通過parent facts health、minute identity／duplicate integrity與calendar-derived完整session coverage；正常390分鐘與2026-11-27 early-close 210分鐘均有regression。瑕疵evidence保留但`display_usable=false`；closing-auction bucket亦不再進volume pace。
- Comparison truth：Backend固定產生regular／extended／headline／research四種reference與metric purpose。After-hours只接受同交易日close；不能退回前一日或provider hint。Official-vs-interval差異標為cross-semantic `diverged`，真正same-semantic差異才是`mismatched`。
- Snapshot consistency與shadow：SQLite read path在首次component read前建立同一MVCC snapshot，真實WAL concurrent-writer regression確認Quote／Intraday／Daily讀到同generation。新增pure、bounded、diagnostic-only legacy／Truth shadow diff；未接router或consumer，不構成cutover。
- Source validation：core focused `51 passed / 64 subtests`；affected US regression `205 passed / 64 subtests`，唯一pytest temp-ACL setup error在sandbox外精確重跑為`1 passed`。Architecture checker維持`22 actual / 22 declared`、architecture pytest `28 passed`；safe quick的Backend compileall、Frontend TypeScript與`git diff --check`通過，log為`.tmp/validation/20260901-210807/`。Ruff未安裝，沒有宣稱Ruff通過。
- Acceptance boundary：本輪Market Truth Core Source已完成；Frontend／AI／MCP、legacy compatibility facade與consumer cutover仍pending。未做provider I/O、production DB write、runtime restart、running runtime adoption、browser Product驗證、commit或push。

## 2026-09-02 Taiwan index Truth convergence Source checkpoint

- Canonical owner：`ResolvedTaiwanIndexTruth`升為`tw.index.resolution.v4`，只組合已解析的current／intraday／completed daily／official-close evidence role，不擁有provider priority、I/O或storage winner selection；selected value、previous close、change與change percentage保留同一semantic lane及reference lineage，且previous close以selected trade date的前一交易日驗證`current／stale／missing／unknown`。REST summary、Dashboard、AI `market.indices`、AI compact quote與index contract snapshot共用同一resolution identity；`current_data_core.index`只保留diagnostic／live snapshot與明示版本、limitation的短期compatibility fallback。
- Intraday boundary：`tw.market_index.intraday` executable registry與Taiwan dataset catalog改指向`TaiwanBarService`，由Canonical Bar repository、Shared Gateway與既有Resolver產生`tw.bar.series_read.v1`；registered refresh依序acquire current evidence、沿用既有materializer/transaction落Base-1m、再reread Unified Bar。舊current-snapshot minute selector不再是production/registry可達owner，沒有新增provider、cache、table或manager。
- Finality truth：release-qualified、exchange-authority、final/corrected completed daily evidence可確認official close；未滿足者仍保留pending。Derived／pending-release completed evidence可明示為latest-completed reference，但保留`official_source=false`、`official_close_status=pending`與`provisional_estimate=true`，不把Unknown或provisional偽裝成official。
- Read-path：current index／breadth repository先查七日近期視窗，沒有資料才回退歷史cache；`20260902_0077`新增符合scope/provider/latest ordering的composite indexes。Read-only source probe由每次27 queries降至21，五次median約1.31秒；production DB尚未apply migration，故不是running runtime latency acceptance。
- Source validation：本checkpoint既有affected matrix `170 passed / 3 subtests`；headline adoption另通過`254 passed / 12 subtests`、architecture pytest `28 passed`、checker `22 actual / 22 declared`、backend compileall與`git diff --check`。Safe quick（含Frontend TypeScript）通過，log為`.tmp/validation/20260902-213049/`。Current-source cache-only smoke確認TAIEX／TPEX的REST summary、Dashboard及AI在value、previous close、change、source、provider與resolution ID一致，且未走compatibility fallback。Safe backend全量pytest超過420秒上限，wrapper終止child時先遇到Windows access denied，精確中斷wrapper後確認child已結束；此項不得記為pass或assertion failure。
- Runtime projection（2026-09-02 checkpoint）：當時cache-only GET已回`tw.index.resolution.v3`；2026-09-04 source已升為v4並加入typed previous-close status，必須以本輪隔離runtime或正式launcher重新證明adoption。先前PID與identity證據不可沿用為v4 Runtime acceptance。
- Acceptance boundary：Headline consumer Source accepted，summary／Dashboard runtime behavior accepted但launcher identity pending；未apply production migration、未做provider I/O、正式交易session Live、running AI／MCP transport parity、browser Product、commit或push。260-session historical coverage仍是獨立gate。

## 2026-09-02 US index architecture convergence Source checkpoint

- Phase A：US cash index canonical volume固定為`null`／`not_applicable`；transaction拒絕不合規輸入，repository對legacy rows fail-safe中和且不提供index volume sessions。新增bounded、dry-run-first、audited、reversible repair與tracked job；production SQLite query-only dry-run辨識6746 rows／6 symbols，`writes_performed=0`，尚未apply。
- Phase B：`app.us_market.market_indices`以單一caller-owned clock組合既有六份US Market Truth，固定`^GSPC`、`^DJI`、`^IXIC`、`^NDX`、`^SOX`、`^VIX`順序並保留selected lineage、freshness、fallback、reference、truth revision與partial/missing。新增cache-only `GET /api/us-market/indices`，`omi.decision.v4` `market.indices`擴充為TW／US且遵守bounded selection。
- Source validation：A+B targeted regression `95 passed`；US indices／Market Truth／AI capability `121 passed / 12 subtests`；MCP／outward contract `64 passed / 2 subtests`且offline snapshot digest已同步；audited repair rollback精確測試`1 passed`。Safe quick的architecture checker、architecture pytest、compileall、Frontend TypeScript與diff check全數通過，log在`.tmp/validation/20260902-221858/`。
- Read-only local evidence：query-only aggregate為6/6 complete並保留每項resolved Yahoo lineage；running 8400 OpenAPI尚未包含新indices／repair routes，本輪未restart，故Runtime adoption維持pending。這不代表外部provider live或產品端驗收；Massive維持source-ready canary-only，沒有production promotion。

## 2026-09-02 US intraday current-session date boundary Source checkpoint

- Calendar owner：`build_us_calendar_status()`新增獨立`current_session_trade_date`；active
  `pre_market／regular／after_hours`只接受紐約當地當日交易日。Completed Daily release
  規則沒有改動；2026-09-02 09:54 ET的Intraday expected date是09/02，Daily expected
  completed date仍是09/01。
- Selection owner：Compatibility intraday與Market Truth series共用
  `select_us_intraday_trade_date()`。Active session的cache若只有09/01，Today points與
  `trade_date`為空並明示expected 09/02、latest available 09/01、unsatisfied；mixed cache
  只選09/02；off-session才允許latest historical。
- Current truth：Quote provider snapshot freshness與event trade date保持正交。Fresh
  transport不再把前一交易日last trade升格current；source status回`historical`、
  `current_session_satisfied=false`、`decision_usable=false`。Market Truth current／headline
  與legacy `current_observation`同樣拒絕前一session Quote／Bar。
- Frontend：Today polling只消費Backend date-selection契約，不做browser timezone計算；
  mismatch／missing會主動清空上一輪chart state並抑制舊current price。Daily／previous
  close reference仍可獨立顯示。
- Source validation：boundary targeted matrix `104 passed / 3 subtests`；Frontend
  `tsc --noEmit`與targeted ESLint通過。未執行browser E2E，未restart runtime、未做provider
  I/O、production DB mutation、commit或push；Runtime／Live／Product acceptance均pending。

## 2026-09-03 US index temporal／AI final convergence Source checkpoint

- Temporal owner：`temporal_expectedness.py`新增pure selected-evidence assessment，Compatibility service與US Market Truth共用同一event-age、current-session與provider-snapshot判定。Recent `fetched_at`不再能把old／previous-session `event_at`升格current；`current_observation`改為session identity，freshness、trade recency與research usability保持獨立。
- Market Truth／aggregate：Quote與Bar observation additive保留provider snapshot freshness、trade recency、current-session expected／satisfied。VIX-like today-but-old evidence仍可facts display且保留current-session identity，但`freshness=stale`、`research_usable=false`；`market.indices`六項coverage仍可complete，aggregate `is_current=false`、`decision_usable=false`並帶stale limitation。
- AI／quality：US Quote compact與`quote.snapshot` default projection保留`source_status`、`session_date_relation`、expected/event trade date及current-session fields。Generic realtime先消費Backend normalized fields，不重算US calendar；valid-empty awaiting-first-trade不再提升previous price。Data Quality只接受typed aligned Quote／completed-Daily relation，真正mismatch仍blocking。MCP offline public contract snapshot已重生。
- Source evidence：核心temporal／Market Truth／indices／AI矩陣`177 passed / 15 subtests`；compatibility／capability／service矩陣`201 passed / 12 subtests`；architecture pytest `30 passed`，MCP／offline snapshot `34 passed / 2 subtests`，guard維持`22 actual / 22 declared`；Frontend TypeScript與9-file no-write AST compile通過。Active-session production SQLite query-only smoke顯示SOX current／research-usable，VIX current-session identity成立但`trade_recency=old`、`freshness=stale`、`research_usable=false`，aggregate 6/6但not-current／not-decision-usable。Running 8400唯讀對照仍回VIX live／decision-usable且AI quote缺relation／source-status，證明Phase C source尚未被runtime採用；本輪未restart、未provider I/O、未DB write、未commit／push，AI／MCP transport與Product parity仍是獨立gate。

## 2026-09-02 Taiwan index history／directory reconciliation closeout

- Source：TAIEX／TPEX daily history沿用`TaiwanBarService`與既有bounded tracked bootstrap owner；90-bar不足時不再回complete，outward coverage包含requested／available／returned、range、minimum、missing與bootstrap recommendation。TPEX historical materialization固定使用explicit formal-close component，TPEX專用version升為`tw.tpex.daily.materialize.v2`，舊version不再eligible；official daily存在時同一transaction flow會補做reconciliation。GET/read維持cache-only。
- Calendar／directory：2025年9月29日、10月24日、12月25日依交易所年度休市日程納入Taiwan calendar。Index directory將transport age與observation trade date分開；2026-09-02 live refresh中，TWSE為transport fresh但latest 09/01／expected 09/02，因此投影stale與`TW_INDEX_DIRECTORY_OBSERVATION_DATE_STALE`；TPEX latest／expected均09/02且為fresh。
- Production data：執行前SQLite backup為`data/backups/open_market_intelligence.before-tw-index-history-reconciliation.20260902.db`，quick check通過且SHA-256為`8013cbfa2de296ffbdc1d62849fb1f1b4904f666897aab7d684d45e8b84e7cd0`。Canonical readback為TAIEX 260／TPEX 260個唯一交易日、2025-08-08至2026-09-02、OHLC 520/520非空且無重複；TPEX 260/260均有v2 component receipt/hash lineage。TPEX 2026-09-01 derived close已由410.60重建為410.77，official reconciliation為matched。
- Runtime／Product：launcher收斂為本repo、`.venv`、single backend 8400；frontend採用3214並proxy至8400。Tracked jobs `11088`（historical 3-session reread）與`11090`（09/01 reconciliation）均為success／completed且postcondition true。TAIEX／TPEX的90與260 daily readback皆完整，latest為2026-09-02、日期嚴格遞增；canonical chart technical各260 points，兩者MA5／20／60皆非空。Chrome實頁驗收同時確認TAIEX／TPEX顯示`日K · 260 根`與K線／技術指標區塊。
- Validation：affected Backend matrix `96 passed`，postcondition／calendar focused matrix `33 passed`；architecture checker `22 actual / 22 declared`、architecture pytest `29 passed`；Frontend TypeScript、production build、contract Playwright `6 passed`與live Playwright `2 passed`。早期job `11067`／`11068`與`11079`保留為partial／runtime-adoption／postcondition失敗證據，不作PASS。未commit、未push；外部Fugle／Crypto連線失敗與本次index history acceptance無關。

## 2026-09-03 Taiwan index 300-session history extension

- Source／contract：TAIEX／TPEX canonical Base-1d bootstrap共用單一`TAIWAN_INDEX_DAILY_BOOTSTRAP_MAX_SESSIONS=300`上限；operator schema、retry fallback、validation與Frontend index Daily SSR／client request window同步採用300，一般台股仍維持260。相鄰Stock OHLC cache-only projection同步補齊既有required coverage fields，避免共用response model在非index路徑驗證失敗。GET/read仍為cache-only，沒有新增provider、table、fallback或consumer-owned market semantics。
- Runtime／data：launcher已採用本repo與root `.venv`，running OpenAPI兩個session上限均為300。Tracked job `11105`在bounded 2025-06-01～2025-08-07窗口寫入TAIEX 40根、TPEX 39根；TPEX 2025-08-06經3次HTTP 520後正確標記partial，沒有冒充成功。單日補跑job `11106` success且postcondition true。Canonical readback為TAIEX／TPEX各300個唯一交易日、2025-06-13至2026-09-02、OHLC 600/600非空；TPEX 300/300均為v2 materialization且具component receipt/hash lineage。
- Outward／Product：兩個`bars=300` index OHLC response皆為requested／available／returned 300、coverage complete、missing 0；canonical chart bundle各300 bars／300 technical points、history ready，最新MA5／20／60非空。3214實頁驗收確認TAIEX／TPEX皆顯示`日K · 300 根`與K線／技術指標區塊，沒有page error。
- Validation：Backend affected matrix `112 passed`；architecture pytest `30 passed`、guard `22 actual / 22 declared`；Frontend TypeScript與targeted ESLint通過，contract Playwright `6 passed`，首次contract＋live合跑`8 passed`，final restart後live覆核另`2 passed`；`git diff --check`通過（僅既有CRLF warning）。本checkpoint未commit、未push；job `11105`保留為真實partial證據，完成證據由`11106`與最終canonical reread共同提供。

## 2026-09-03 Taiwan current-session consumer convergence Source checkpoint

- Session owner：`TaiwanBarService.read_current_session_bars()`以`taiwan_presentation_session()`決定單一presentation trade date及09:00起的bounded window；Chart bundle新增`session_scope=current_session`與`presentation_trade_date`。Frontend Today只送intent，不從latest cached bar推交易日，refresh也只在同一trade date合併；Backend identity缺失或混入其他日期時fail visible。一般professional／historical intraday仍可跨session。
- Consumer cutover：Current market summary實際production read path與AI market index intraday pack都改讀`tw.market_index.intraday`的Unified Bar owner；dead summary attachment seam已移除，production consumer negative guard禁止回接`read_taiwan_index_minute_series`。Index resolution沿用summary的previous-close reference計算同一semantic lane的change，不新增provider或storage owner。
- AI quality：Current-session series帶出`expected_trade_date`；generic Data Quality會掃描所有nested index series，任何日期不一致都投影`CURRENT_SESSION_SERIES_DATE_MISMATCH`、coverage partial、`decision_usable=false`及`intraday_research_usable=false`。未宣告current-session的歷史multi-session series不受此gate影響。
- Source evidence：affected Backend matrix `175 passed / 12 subtests`；safe quick的architecture checker、architecture pytest、Backend compileall、Frontend TypeScript與`git diff --check`通過，log為`.tmp/validation/20260903-100453/`；targeted Frontend ESLint與TPEX Today Playwright `1 passed`。Current-source／production-SQLite cache-only readback在2026-09-03盤中確認3711、TAIEX、TPEX各自只含09/03，summary選到`intraday_last_trade`，AI pack的scope／expected date為current-session／09/03且兩個index series均只含09/03。
- Acceptance boundary：本checkpoint是Source與current-source cache-only evidence；沒有provider I/O、DB mutation、runtime restart、commit或push。Running 8400的launcher設定為`backend_reload=False`，因此Backend runtime adoption、正式transport／MCP與使用者實盤Product acceptance仍pending。Frontend production build因3000 dev runtime正在使用同一`.next`目錄而未執行，已由TypeScript、targeted ESLint及重用3000的focused Playwright覆蓋本次互動風險。

## 2026-09-03 Taiwan stock intraday pipeline convergence Source checkpoint

- Current-session resolution：台股Stock／ETF的current-session Base-1m改為cache-only `COMPOSE_BY_TIMESTAMP`。Resolver依單一minute identity局部選winner，只接受同presentation trade date、FINAL／CORRECTED且已關閉的bucket；KGI live tail不再整段shadow NStock／Yahoo baseline，active minute仍不進final series。
- Provider temporal boundary：`kgi.superpy.minute_kbars.v2`把provider callback timestamp視為bucket end並轉為canonical start，同時保留raw provider time；2026-09-03 production SQLite的20組KGI v2／NStock同minute樣本有19組OHLCV完全一致、1組不一致，因此一分鐘校正維持明確limitation而不宣稱完全等價。KGI `total_amount`依provider文件標成累計成交金額，只留raw receipt，不投影為minute turnover。Launcher runtime另暴露Yahoo `:10`／`:11`秒級bucket與NStock整分鐘bucket重疊；`yahoo.chart.v8.intraday.v2`改由provider adapter對齊minute grid並保留raw time，舊Yahoo／KGI v1與任何非minute-grid row均由binding／repository fail closed，沒有刪除或改寫production DB。
- Coverage／repair／presentation：Bar response新增typed current-session coverage與missing ranges，repair operation引用executable catalog的`tw.refresh_intraday_bars`。Frontend不再從read lifecycle自動POST repair，也不把理論expected bucket count當provider route gate；bounded Tier-A repair／materialization維持Backend scheduler owner、最短60秒週期、coalesce與single-instance。Today presentation cache是最多10 symbols的LRU，必須符合Backend calendar snapshot的presentation trade date，命中後先畫cache再用cache-only GET revalidate。
- Daily／Resolver failure boundary：timestamp composition逐Bar做hard eligibility，candidate最新一根hard-invalid不會抹除先前合法prefix。Current provisional Daily component若仍重疊，只略過當日derived projection並回`TW_CURRENT_SESSION_DAILY_PROJECTION_INVALID`；completed Daily history與其他contract failure不被吞掉。Watchlist ranking schema接受datetime並投影ISO 8601，修正與Daily overlap無關的`latest-batch` response validation 500。
- Lease edge：KGI viewer lease release前會先best-effort materialize buffer中所有已關閉minute，再釋放provider handle；flush失敗會記warning且不阻斷release。GET/read path維持零provider I/O、零enqueue、零寫入。
- Source validation：corrective affected Backend matrix `176 passed`；Frontend TypeScript、targeted ESLint與focused source-contract Playwright `7 passed`。最終Safe quick的architecture checker、architecture pytest、Backend compileall、Frontend TypeScript及`git diff --check`全數通過，log為`.tmp/validation/20260903-125838/`。Current-source／production-SQLite cache-only probe於12:58讀到3711 current 237 bars、0 overlap、contributors為NStock＋KGI v2；Daily回260 bars並含09/03 provisional。Watchlist group 45的4筆ranking可由新版schema序列化，first time為timezone-aware ISO 8601。
- Acceptance boundary：本checkpoint代表Source與current-source production-shaped cache-only acceptance；未執行provider I/O、production DB mutation、runtime restart、running OpenAPI adoption、正式盤中多次換股／延遲量測、MCP Product parity、production build、commit或push。KGI公開文件未明示KBar datetime是bucket start或end，且樣本仍有1組OHLCV差異，因此limitations與parser version必須持續保留；正式Live／Product gate仍需在新runtime逐bucket交叉驗證。

### Today snapshot Ready Gate follow-up

- Backend owner：`tw.bar.current_session_coverage.v2`由`TaiwanBarService`投影`warming | ready | degraded`、reason codes與完整snapshot revision／bar count／bounds；snapshot identity在response套用`limit`前建立，因此full與latest-8可判斷同一canonical snapshot。`trailing_window`不再等同可發布圖表；sparse只有在至少80% observed且missing不超過`max(3, expected/20向上取整)`時才degraded，過度稀疏仍warming。
- Client protocol：Today首次warming只保留quote並顯示準備狀態，不畫1～2根tail；以1／2／3／5秒cache-only small read觀察readiness。Backend轉ready或canonical history向左擴張時立即full recovery一次，完成後回latest-8；presentation cache拒絕warming與少於2點的snapshot。
- Command boundary：frontend viewer lease acquire會呼叫既有tracked Taiwan intraday bootstrap的per-symbol bounded enqueue；只在交易時段且coverage仍warming時發出，active job coalesce並以15秒success reuse收斂快速重複命令。Chart GET仍不enqueue、不等待provider、不寫DB。
- Source evidence：Backend Ready Gate matrix `56 passed`；Frontend TypeScript、targeted ESLint、pure contract Playwright `10 passed`與mocked browser recovery smoke `1 passed`。Browser smoke確認warming不畫tail，request序列為full／latest-8／full recovery，並在ready後返回latest-8，不需reload。Final Safe quick的architecture checker、architecture pytest、Backend compileall、Frontend TypeScript與`git diff --check`全數通過；log為`.tmp/validation/20260903-140208/`。
- Acceptance boundary：本follow-up未restart Backend、未做provider I/O或production DB mutation；3000 dev browser使用mocked API驗證Frontend protocol。Running OpenAPI adoption、2303／5347正式盤中baseline延遲、lease enqueue receipt與KGI/NStock Live仍pending；不得由Source／mock smoke推定Product accepted。

## 2026-09-03 Taiwan surface demand-driven loading convergence checkpoint

- Request ownership：台股個股畫面改為Bars-first，`/bars`與`/technical/{stock_id}/series`共用Backend-owned `session_scope`；Chart在Bars成功後立即ready。History Technical以response-local `series_revision`補齊；Current Session改用limit-independent `snapshot_revision`，Backend以完整snapshot計算後才依response `limit`裁切points，相同成功snapshot由Frontend去重。Bars owner保留bounded exact-snapshot cache，僅供後續Technical讀取剛回傳的同一revision；cache miss或revision改變仍走canonical read並fail closed。Technical Core只有在Chart ready且Technical面板進入需求範圍後才讀，並可明確省略volume pace的長歷史掃描。既有`/chart`保留為compatibility seam，沒有新增第二份session/freshness owner。
- Surface demand：SSR不再阻塞Chart bundle；Data tabs在使用者首次點擊後才讀且只載入active tab；Next Session／Overnight只在disclosure展開後讀。Ranking與Radar改為獨立lifecycle，Ranking watchlist排序不再逐檔計算完整signals；Radar先讀persisted snapshot，沒有snapshot時fail visible，不由consumer自行refresh或持久化。Quote depth完成後才啟動replay，避免同一切股瞬間並發兩條重讀。
- AI execution：明確target加Quote／Intraday／Freshness-only selection即使是general問句，也會鎖定`quote_only` focused reader；outward regression禁止退回完整`read_stock_context`。這只確認Source execution boundary，沒有執行AI POST、模型呼叫或MCP runtime驗收。
- Runtime／Product evidence：使用scheduler停用、lifespan停用的隔離Backend與production Frontend build做cache-only驗證；running OpenAPI已包含Bars／Technical的`session_scope`與Technical Core的`include_volume_pace`。同頁client-side切換2303、5347、2330時，Chart success分別為357／452／655 ms；100 ms內的target reads只包含Quote Depth、stock identity、Bars與realtime quote stream，Technical series在Bars後開始，沒有Institutional／Margin／Revenue／Next Session／Overnight等隱性讀取。Technical series人工延遲10秒或409時Chart仍ready；Radar 500時Ranking與Chart不受影響。Data chips明確點擊只讀chips coverage、shareholding與margin；secondary disclosures只在展開後讀各自cache-only endpoint。驗證時所有non-GET均被攔截，因此沒有lease、refresh、enqueue或DB side effect。
- Performance／validation：cache-only 20次量測的p95為Bars 217.10 ms、Technical series 136.28 ms、Quote Depth 287.89 ms、Technical Core 963.81 ms、Ranking group 45 1410.09 ms，全部0 errors。Backend affected matrix為`154 passed / 12 subtests`，AI outward focused regression另為`2 passed`；Frontend source-contract Playwright `19 passed`、targeted ESLint／TypeScript、production build均通過。Final safe quick的architecture checker、architecture pytest、Backend compileall、Frontend TypeScript與`git diff --check`全數通過，log為`.tmp/validation/20260903-154242/`。
- Corrective Source checkpoint：後續audit確認舊Current Session Technical在refresh `limit=8`時只用8根bar計算，且每次Bars成功都重算；上述舊timing不作corrective acceptance。修正後targeted Bars／Technical backend matrix為`31 passed`、Frontend TypeScript與19項source-contract Playwright通過；正式runtime、交易時段Live與Product latency仍待重新驗證。
- Acceptance boundary：本checkpoint接受Source與隔離Frontend stock-switch critical-path Product smoke；不是正式launcher、provider Live、交易時段持續量測、MCP／AI transport或整體Product closeout。所有77個watchlist groups目前都沒有persisted Radar snapshot，故Radar snapshot Product Gate仍pending；隔離Backend因停用lifespan而使readiness 503是預期限制。正式launcher維持停止；本輪未做provider I/O、production DB mutation、commit或push。

## 2026-09-03 Taiwan current-session technical correctness runtime checkpoint

- Current-session／coverage：explicit `read_current_session_bars()`在收盤後仍投影current-session coverage，current-date upper bound由calendar formal close截在13:31 exclusive。Snapshot gate把至少2點、coverage至少80%且missing不超過`max(3, ceil(expected/20))`的trailing window列為degraded；過度稀疏仍warming。因此TPEX 253／265與2330 262／265可如實顯示「走勢部分可用」，不再被隱藏或冒充complete。
- Quote／index correctness：public quote與realtime depth candidate read在provider priority及total bound前先套presentation trade date與allowed closing sessions，避免無關active rows擠掉同日MIS close-resolution evidence。Index summary刪除scalar-close合成OHLC fallback；completed daily或current-session aggregate只有在trade date與selected close一致時才附加，headline close／change／change percentage由同一resolved summary snapshot投影。
- AI／Frontend：AI index Today直接讀current-session Unified Bar，technical由同一series計算。Frontend actual-trade diagnostics只接受Backend `last_trade_price`，不再把session-close headline冒充last trade；Technical report是獨立secondary surface，首次read延後1.5秒，避免約1.7秒的同步計算與Bars首圖競爭，Technical series仍由Bars成功revision驅動。
- Runtime／Product：official launcher restart後，running Backend與Frontend proxy均載入本checkout。Browser逐一驗證加權45,857.66／265點、櫃買395.25／253點partial、3711為589／265點、2330為2,390／262點partial；指數另顯示canonical OHLC，3711與2330均顯示同日`TWSE MIS`收盤五檔快照及五組買賣價量。無fixture頁面內量測為加權655ms、櫃買538ms、3711 504ms、2330 522ms；2330→3711應用內stock switch首張Today為732ms，均低於Performance Plan的`<1s` target。硬式Next dev整頁導覽2.6～5.0秒是不同bootstrap口徑，不列為stock-switch gate通過證據。
- Validation／boundary：Backend affected matrix `119 passed, 1 warning`，warning僅Windows pytest cache權限；safe quick、targeted ESLint、Frontend TypeScript與isolated source-contract Playwright `9 passed`。Browser另以3711 Bars強制500驗證failure isolation：Chart為`error`，Technical endpoint仍回200並呈現`official_daily_finalized`。本checkpoint完成Source、Runtime adoption與收盤後cache-only Product evidence；沒有provider refresh、production DB mutation、AI／MCP transport、commit或push。正式交易時段new-minute freshness／persistence、5分鐘steady-state及快速切5檔p95仍是獨立Live gate。

## 2026-09-04 Taiwan intraday／auction session convergence checkpoint

- Event session：quote、depth與auction transaction依canonical observation `event_at`分類並保存session；request session不再覆寫evidence。`pre_open`與`opening_auction` applicability分離，08:20 evidence投影`waiting_preopen`，exact 13:30 closing match保存為`closing_auction`，13:33後confirmation只改變session-close projection status，不改寫原始event session。
- Consumer／finality：Ranking／Radar current overlay切到`TaiwanBarService` Unified Bar；Frontend移除MA／volume-MA硬編碼。Radar snapshot 404結束初始loading且不顯示錯誤，cache-only current computation延後交由既有60秒enhancement lifecycle，避免阻塞個股Chart critical path。Current-session AI `requested_at`先恢復typed aware datetime。Provisional Daily只接受同日、exchange authority、exact 13:30的session-close component，該component不製造1m bar且不冒充official daily。
- Frontend session：regular-session point截止改為13:25 exclusive，13:25～13:30保留closing-auction lane；圖表axis仍保留13:30 formal-close boundary。
- Source validation：affected Backend matrix `244 passed / 15 subtests`，touched Ruff全通過；Frontend targeted ESLint／TypeScript、source-contract Playwright `10 passed`及production build全通過。Radar最後修正後重跑Safe quick，architecture checker、architecture pytest、compileall、TypeScript與diff check亦通過，final log在`.tmp/validation/20260904-012556/`。
- Runtime／Product：official launcher已restart並確認8400／3000來自本checkout。最終效能證據另以8432 `--lifespan off` Backend與明確proxy至8432的43218 production Frontend隔離其他runtime負載；cold cache-only Bars為TAIEX 455ms、TPEX 108ms、3711 250ms、2330 122ms。實際browser Today為TAIEX 319ms／45,857.66／265點、TPEX 317ms／395.25／253點partial、3711 329ms／589／265點、2330 345ms／2,390／262點partial，皆符合`<1s` target。Access log確認四個Bars命中8432；Radar只有snapshot-only 404，沒有立即current recompute。
- AI runtime smoke：隔離3711 compact current-session context HTTP 200、約12秒，未再發生calendar字串傳入datetime-only boundary；此數字不屬於Chart `<1s` gate。
- Acceptance boundary：本checkpoint完成Source、Runtime adoption與收盤後cache-only Product gate。正式交易時段new-minute freshness、auction applicability、5分鐘steady-state及快速切5檔p95仍為獨立Live gate；本task不建立交易驗收排程或自動化，未commit／push。

## 2026-09-04 Taiwan coverage／formal-close product convergence checkpoint

- Hot Groups owner：`tw.intraday.group_snapshot.v2`改由完整 active `StockMaster` industry membership與enabled watchlist membership建立universe，再LEFT JOIN current state；`member_count = classified_count + unknown_count`可對帳，並分開揭露received／fresh／recent-trade coverage。Dashboard只把通過minimum member、observed與coverage policy的group納入正式ranking，raw snapshot仍保留不合格group與reason codes，缺observation不再讓整組消失。正式runtime的Dashboard由baseline `hot_groups=[]`恢復為8組；post-close stale／partial限制仍保留，未冒充decision usable。
- Calendar／outward contract：Taiwan calendar新增`previous_completed_trading_day`，不再讓legacy `previous_trading_day`同時承擔「當日」與「上一個完成交易日」；Index contribution REST schema保留component counts、coverage、estimate／reconciliation／confidence、status、reason codes與quality，API不再把Backend truth截掉。Production readback於17:28 Asia/Taipei回phase `post_close`、presentation date 2026-09-04、previous completed trading day 2026-09-03。
- Formal close presentation：Unified Bar Chart新增typed display-only `session_close_marker`，只由qualified formal-close component投影，不persist成1m Bar、不進regular-session coverage、不進technical input。3711與2330在Browser的Today header／最後更新都到2026-09-04 13:30；3711顯示588與266 display points，2330顯示2,410與263 display points。13:24 regular最後Bar仍保留，marker的`indicator_eligible=false`。
- Sparse post-close lifecycle：盤中excessive-gap sparse snapshot仍維持`warming`，避免不成熟tail冒充可用歷史；session completed後若已有至少2個觀測則投影`degraded`／`TW_CHART_SNAPSHOT_SPARSE_POST_CLOSE`，cold reload可顯示實際partial series。Browser重啟後TPEX顯示402.48、243點、`degraded`與「走勢部分可用」，不再永久白屏；TAIEX顯示46,551.13、265點、`ready`。2330維持`degraded`／`TW_CHART_SNAPSHOT_SPARSE`，沒有升成ready。
- Runtime／performance／Product：official launcher精確restart後，8400／3000採用本checkout。五次warm cache-only量測的Direct p95為TAIEX 15.23ms、TPEX 16.66ms、3711 86.32ms、2330 224.00ms；Frontend proxy p95依序27.44ms、16.02ms、48.23ms、178.56ms，全部低於Performance Plan `<1s` target。Browser DOM同時驗證四標的chart surface visible、point count與snapshot phase；TPEX的Browser gap是在驗收中發現後才修正並重啟重驗，不以API可用取代Product acceptance。
- Validation／boundary：final affected Backend matrix `242 passed / 6 subtests`，追加TPEX lifecycle targeted matrix `21 passed`；touched Ruff、Frontend TypeScript／targeted ESLint、focused source-contract Playwright `11 passed`與safe quick均通過。Index contribution component coverage在current runtime仍是TAIEX 0/1,073、TPEX 0/853並明確partial，TPEX 1m仍有22個missing buckets；正式交易時段30分鐘delivery telemetry、no-trade vs missing producer evidence、AI／MCP outward與全日preopen→post-close Live gate仍pending。本輪沒有provider refresh、production DB mutation、commit或push。

## 2026-09-04 Taiwan ETF Watchlist／OMI Ask convergence runtime checkpoint

- Ownership／scope：Dashboard Watchlist改讀Stock／ETF共用的cache-only canonical instrument projection，quote、qualified session close與official daily的選擇／freshness／semantics都留在Backend owner；Breadth仍沿用stock-only state。Producer只把active Watchlist ETF加入既有bounded universe，production intraday與session-close每輪上限為32，close tail另限3；沒有全市場ETF backfill或consumer-owned fallback。
- AI／MCP contract：`cache_only`只有在明確`require_live`時才會產生`live_requirement_not_satisfied`；qualified `official_close`是ready evidence，Data Quality會把單點Daily的partial進一步分類為`insufficient_history`。Frontend Today warming copy不再把in-flight history誤標為`missing`。HTTP `/api/ai/ask`對0050回`omi.decision.v4`、quality ready、freshness current；stdio MCP實際呼叫`omi.ask`對0056回`isError=false`、v4、ready／current與2026-09-04 official close。
- Runtime／Product：official launcher採用本checkout、root `.venv`、Backend 8400及Frontend 3000，`/omi-data` proxy指向8400。TAIEX、TPEX、3711、2330的Direct與proxy current-session Bars均回2026-09-04實際點位，final Direct warm p95為202／19／169／95ms。Browser DOM確認加權46,551.13／265點、櫃買402.48／243點、3711為588／266點、2330為2,410／263點，warm readiness依序302／302／302／467ms；全部低於`<1s` target，TPEX／2330的degraded狀態仍如實顯示。Watchlist Browser另確認0050 107.9、0056 55.4、006208 247.25、00981A 29.77，均為2026-09-04 official close。
- Validation／boundary：Backend relevant matrix `220 passed / 30 subtests`，architecture checker／pytest、compileall、Ruff與diff check通過；Frontend TypeScript、targeted ESLint、production build及source-contract Playwright `11 passed`。本checkpoint完成Source、正式Runtime adoption、HTTP／MCP與收盤後cache-only Product evidence；沒有provider refresh、production DB mutation、commit或push。正式交易時段new-minute delivery、長時間steady-state及完整session producer telemetry仍是後續Live gate。

## 2026-09-04 Taiwan post-close runtime convergence checkpoint

- Canonical owners：TPEX issued shares由typed daily table與official receipt parser擁有，daily persistence正常寫入；本次production backfill只解析既有raw receipt，不觸發provider I/O。Index contribution改讀release-qualified lightweight canonical rows並有專用read index；TAIEX／TPEX component coverage分別1073/1073與853/853，missing shares均為0，reconciliation皆within tolerance、quality high、decision usable。
- Outward contracts：ETF可走既有Dashboard detail contract並回傳typed instrument type；Technical calendar在post-close分別回傳previous completed 2026-09-03與latest completed 2026-09-04。Market chip只透過Index owner cache-only accessor投影同日close/change/percent/trade value；OMI index contribution不做external fetch或write。
- Account semantics：KGI actual position quantity不再相加total與component欄位；production 3711由240修正為120股，平均成本614.29、成本金額73,714.8。只有production account實際存在的3711可驗證，沒有虛構其他持倉作交叉證據。
- Runtime／Product：production DB採用`20260904_0080`，official launcher採用本checkout與root `.venv`。正式重啟後TAIEX／TPEX contribution direct reads分別78.842／63.596ms；四標的current-session Direct／Frontend proxy reads皆為HTTP 200且介於5.531–223.248／8.517–31.224ms；`omi.decision.v4` cache-only ask為4.144秒、低於20秒budget且兩個指數evidence皆ready。Browser DOM確認TAIEX 46,551.13、TPEX 402.48、3711 588及2330 2,410，均顯示2026-09-04實際資料；3711持倉顯示120股。
- Validation／boundary：Backend relevant matrix `198 passed`、AI／MCP `242 passed / 254 subtests`、migration `7 passed`；Ruff、architecture checks、Frontend TypeScript、diff check與safe quick均通過，log為`.tmp/validation/20260904-231148/`。下一交易時段的ETF 13:30 close-tail及盤中新分鐘telemetry仍是獨立Live gate；本輪未commit／push，未處理shared worktree無關變更。

## Governance v1 freeze boundary

## 2026-09-07 Taiwan MCP remaining convergence Source／isolated-runtime checkpoint

- AI／outward：market scope NLP改由executable capability registry選擇`market.institutional_flow`與`market.margin_short`，stock scope仍保留`chips.institutional`／`chips.margin`；`market.chips`不再反向拖累預設市場查詢。Freshness projection按availability、freshness、coverage、release與decision axes分流；Price Map有canonical price evidence但CA／plan不完整時為partial而非missing，TAIFEX明示stale／release delayed，不再出現同response標current的矛盾。
- Taiwan market semantics：Corporate Action history coverage必須到latest completed session；Hot Groups區分current session、latest completed session與stale-for-expected，facts與decision usability分離。Screening／Breadth outward提供不造零值的可閉合reconciliation partition。Sector alias與raw industry code收斂至單一canonical identity，Technical Relative Strength新增同trade-date的canonical sector equal-weight benchmark。
- Side sources：MOPS parser會區分valid data、valid empty、schema changed、maintenance與anti-bot／invalid response，且只有header／row shape／required fields通過才解析；既有partial fallback及成功cache保留。TAIFEX expected-date guard保留，scheduler採16:20／16:35／17:00三次有界嘗試、每次5 request、總budget 15，read contract會明示pending release、scheduled retry或retry exhausted。
- Isolated MCP evidence：working-tree Backend以8469、lifespan／scheduler／bootstrap停用方式載入；實際repo MCP JSON-RPC `omi.ask`市場routing通過，fixed-seed四檔8924／2538／8433／2431為4/4 transport、selection、false-missing與REST Price Map semantic parity通過。Hot Groups週末為latest-completed facts usable／decision unusable；2303／2330 sector benchmark均ready且stock／benchmark date為2026-09-04。這不是正式launcher adoption。
- Source evidence：final affected regression `446 passed / 46 subtests`；architecture checker維持`23 actual / 23 declared`，architecture pytest `31 passed`；safe quick的compileall、Frontend TypeScript與diff check全通過，log `.tmp/validation/20260907-011600/`。Public MCP snapshot為22 targets／69 capabilities，digest `bd3308e3eb3e470fbd660a621b5b139227d332f79f771ce62b7af760248af024`。
- Acceptance boundary：文件A–J仍未封版。Price Map production files仍untracked，故clean checkout未驗；Corporate Action checked-through仍為2026-09-01、落後analysis end 2026-09-04；Breadth新分類器可read-only把舊TPEX 51筆拆成valid-no-trade 26／mapping-error 25，但outward正式snapshot仍待producer refresh。TAIFEX structure仍為2026-09-03、positioning／expected為2026-09-04；雖已如實明示release-delayed、retry window exhausted與stale，但正式scheduler未restart，沒有本輪三次實際provider attempt的job evidence。本輪未做provider I/O、production DB mutation、正式runtime restart、Git stage／commit／push或Browser Product E2E。

Architecture Governance v1 自 2026-08-27 起視為 frozen：新增未宣告 violation 必須 fail，stale debt 必須 fail，既有 exact debt 僅在 manifest 精確對應時暫時允許；source violation 移除時必須同步移除 debt entry。

後續工程重心是逐筆消除 architecture debt，不再重寫 truth hierarchy、Temporal Contract、constraints schema 或建立第二份 inventory。只有實際工程案例證明現有 guard 漏網時，才以最小 rule／negative regression 擴充治理層。

## Source and runtime capability truth

- Source capability truth = source registry、typed contract 與 projection registry。
- Running capability truth = loaded runtime `/api/ai/tools`、OpenAPI／schema、migration 與 source identity。
- 若兩者不同，狀態是 runtime adoption mismatch；不得描述成兩份同時有效的 current truth。

## Update contract

更新本頁時每列至少保存 surface、Source、Runtime、Live、Product、`last_verified_at`、evidence path 與 limitations。只引用 durable evidence／task lineage，不貼完整 runtime log、秘密、provider payload、固定 PID／port 或容易過期的 capability inventory。

## 2026-10-29 Dedicated Execution Runtime Phase 0／1

Source `accepted`（owner reconciliation、共用 pure reducer、獨立 execution journal/session source、fake-only 垂直切片與跨 process crash 回歸）；Runtime `not_reverified`，Live `pending`，Product `pending`。原生 SDK、正式 process/service adoption、broker session、live order/callback/reconciliation 均 `UNVERIFIED`；本輪沒有連券商或寫 OMI DB。

M1 synthetic contract／M2A transaction owner 保留；IO 位於 adjacent `execution_runtime/`，原 constraints 不放寬。Phase 2–5 未做。完整 owner matrix 見 [Live Execution Runtime](LiveExecutionRuntime.md)，命令、測試數、rollback 與限制見 [Phase 1 驗收](../exec-plans/active/live-execution-plane-20261029/Phase1-Acceptance.md)。


## 2026-10-29 — Execution Phase 2 source／fake 預審確認

- 原 ExecutionRuntime／schema-v1 immutable Journal 同一 owner 下加入 typed Draft、USER_SPACE／AGENT_SPACE lineage、immutable Preview digest／revision／timestamp、Revise／Reject／exact Confirm 與一次 engine claim。
- 正常 client 為 ExecutionApplication／headless parser，raw submit 關閉；local executable harness 僅 Fake SDK。Query／exact cancel 不重新確認；claim 後 UNKNOWN 不重送。沒有 production service 接線。
- Strategy 仍由 Phase 3 負責可修改能力，review revision 與 strategy revision 分開；沒有 frozen strategy／SL/TP／UI／MCP。Native／Live／正式 runtime adoption／product 均 UNVERIFIED。
- 此 checkpoint 的測試與限制以 [Phase2-Acceptance](../exec-plans/active/live-execution-plane-20261029/Phase2-Acceptance.md) 為準；Phase1 history P2 的 Source/Fake gate 是本次 user supplied acceptance，不宣稱另有獨立 Reviewer。

## 2026-10-29 — Execution Phase 3 source／fake mutable strategy

- Source／Fake `PASS`：原 ExecutionRuntime／schema-v1 Journal 保存 strategy ID、space/review lineage、revision、source snapshot、mutable SL／TP；pure strategy replay 與原 shared order reducer 分工，KgiSessionOwner 保持 dumb。
- Fill-driven protection／target ownership／child reservation：60/100 stop 撤剩餘40並 exit60；late fill15 補 exit15；Entry remaining0、effective0、reserved0 且現有 evidence 相符才 CLOSED。後到 fill 可重新 reconciliation；UNKNOWN／cancelled／rejected child 不自動回收 reservation 或重送。
- 既有 consent 可修改保護、減碼、退出；新 Entry／曝險須 Preview／Confirm，屬本輪暫定可演進規則。CASH long／LOCAL_SYNTHETIC／explicit source price observation 為目前策略 scope，沒有持股 allocation、native stop 或新 transport。
- `last_verified_at=2026-10-29`；runtime fake suite 107 PASS、M1 72 PASS、M2A 95 PASS／1 baseline skip，三個 scoped checker 0 violations／0 debt，八個真 process crash windows 與兩個 fake demos PASS。正式 Runtime、Native Broker、Live、Product UI／MCP 皆 `UNVERIFIED`；未部署、restart、連券商或讀 credential。
- 完整 scope、exact commands、quantity/crash receipts、source diff/hash 與 rollback：[Phase3-Acceptance](../exec-plans/active/live-execution-plane-20261029/Phase3-Acceptance.md)。上方 Phase 2 的 strategy NOT_STARTED 僅為歷史 checkpoint。


### 2026-12-15 單股價格地圖讀回

原價格地圖 GET 可採用同基準、同週期且通過發布相依性檢查的快照。今日、假設收盤、失效或無法解析的快照沿原計算。單股 `price-map/recovery` GET 只讀當期或指定 Job，明示確認的本機 POST 交由原歷史需求與 JobService 去重、續接。日／週／月分別採日線地圖、中波段及含月線的盤後歷史窗。工作執行成功和結構可用性分別讀回。

TWSE 有量無價日先驗證個股 STOCK_DAY。已有月報但缺 OHLC 時保留 `PROVIDER_REQUIRED_OHLC_MISSING`，不可代填前收、推定停牌或零成交。未取得時才調用原區間取回，已有合格報價可重播。代表案例 1538 在 2026-12-14 的全市場表與個股月報均有 1,100 股及 4 筆，四價為空。1102 月線補入 805 個歷史日後，原地圖依 60 個完成月回傳四個區間。
