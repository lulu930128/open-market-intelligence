# Mid-Swing 研究契約

## 2026-11-14：自動入口改採三類，舊策略預留

Source 的自動觀察依 [三類篩選契約](MultiStrategyScreening.md) 產生左側反轉、異常爆量、區間整理出方向。舊 `mid_swing` 手動 API、凍結提案與監看仍保留；以下週線方向、週／月結構規則只適用舊策略。新三類沿用排程註冊名稱、checkpoint lane、bounded repair 與 `MidSwingWindow` 的持有時計，不代表沿用舊策略判斷。正式 runtime 尚未採用，實際載入行為須另驗證。

## 2026-11-11：週期研究輸入與進度計數修正

Price Map methodology 3.2.0 的週／月方向分數與結構，統一使用 technical_evidence.period_research_input_requirement：從既有 method catalog 推導必要暖機，加既有 5 根計算緩衝並保留 1000 根上限，只讀完成週期；價格調整 anchor 同一 completed reference 日。一般 technical report 的 180 週／120 月顯示範圍維持原契約。範圍內 analysis basis、連續性或暖機不足仍拒絕決策；方向分數缺失時整張週／月圖不得 ready。0 分與負分可用。沒有改動方向門檻、部位預算或提案規則。

進度 outcome_count_semantics=last_research_result_with_current_qualification.v2：valid_completed／valid_no_setup 保留最後有效研究結果，另列 valid_completed_current、valid_no_setup_current 與 valid_completed_pending_recheck；後者含資料版本變更或目前資格尚未重驗。data_blocked／data_unknown 僅計已完成研究的結果；尚未研究的準備阻擋計 preparation_blocked，detail_not_attempted 與 detail_attempted_without_result 分列。各欄為不同觀測軸，不能全數相加。

Job 摘要明示 repair_scope。repair_repaired 僅計當 checkpoint basis 日觀察到、domain receipt 已觀察且 scope=mid_swing 的 repaired 摘要；缺 scope、舊觀察或 Daily 的舊 repaired 改計 repair_repaired_unverified。這是 checkpoint 最近觀察，仍不等同即時 canonical 就緒。既有 checkpoint／Job／Journal 不由讀取路徑改寫；新計數由下一個合格自然 tick 保存。新 methodology 透過原 snapshot_matches 失效舊快照，由原 bounded producer 重建；凍結提案歷史不改寫。



<!-- phase4-current-start -->
## Lifecycle復原與repair交接

Mid-Swing將已知JobAdmissionClosed視為原未完成工作，保留同basis／source的待辦及Job ID；舊checkpoint為未評估的此類紀錄作additive恢復，不泛化RuntimeError。Admission關閉時原runner讓出，不做準備；正常cheap排除／EOD等待及deadline接回各自語意。
Repair priority在mid scope中讀JobRun，prepare摘要跟隨實際admission Job ID；無Job的ready不冒附別的最新Job。已repaired且原checkpoint仍等repair者，每合格tick最多1股取得本機handoff，與fresh整體去重；舊basis Job只是喚醒，當日canonical與daily／weekly新revision仍必要。Handoff不占外部IO reservation，真正新gap回原repair owner；未讀canonical的deadline延期、snapshot lease/pending/superseded或研究中斷不提前消費。Monthly仍optional、研究次數／價格基準／品質門檻不變。
Source E2僅證明聯合dispatcher及資料owner接線；具fixture geometry／unknown研究sink的案例不可當作策略數值、Journal或自然cron E4。Runtime與本輪證據見對應exec plan的Review-phase4。
<!-- phase4-current-end -->

2026-11-10 source；本次 runtime 換版／live／完整盤後吞吐驗收：pending。

既有 `stock_nomination` 與 `discover_trade_proposals` 接受明示 `mid_swing` profile，
持有期為 20／40 個交易日。缺省 daily 的 10／15 日、手動 API／原函數與舊 Journal 讀取維持原語意；自動提名排程只註冊 Mid-Swing。
研究策略由 Backend 擁有；沒有新增 scanner、manager、cache、Provider IO 或 Price Map 計算。

## 證據與價位

2026-11-10 分析價格基準 source：F01 completed daily、report／evidence、daily next-session geometry 及週／月 Price Map
透過 TaiwanBarService 明示 analysis view，按官方可見權息證據先調日K再聚合，anchor固定同一 completed reference 日。
raw/default/chart 介面不變；latest close／reference與entry／stop／targets處在當前可交易raw尺度。
Corporate contract 保留成功事件audit與逐事件factor、anchor、revision，成功調整後不再當作raw斷點排除；缺參數／衝突仍阻擋。
同一分析basis隨既有daily／period maps與ATR evidence凍結，不把ProposalEvidence.price_basis整批改成adjusted，
因此既有未來raw paper replay仍可正確比對。Cheap momentum只重用原snapshot已驗證因子處理短窗；無可比較基準保持unknown。
Methodology3.1.0使原持久化ready／partial快照由原bounded producer重建；不能只restart就宣稱已採用。
本輪source／正式資料只讀schema預檢已通過；正式loaded API、producer發布與研究結果待Reviewer後的唯一Launcher換版驗證。

- 原 bounded prefilter 選 Top-N，原 F01 completed-daily 詳查提供 timing；中線的日線 timing 使用 10 日觀察窗，與持有期分開。cheap momentum window 使用所選持有期。
- `price_map_snapshot_repository` 唯讀取得已發布 weekly／monthly snapshots，由原 `snapshot_matches` 驗證 generation、參數、外部依賴、methodology 與 basis date。凍結 payload、publication、dependency header、basis revision 與 ATR technical／bar revision。
- Weekly 必須 ready、decision usable、已發布且有 completed-period provenance。原 TechnicalReport signed score 至少 +3／至多 -3 才通過多／空方向；缺漏、partial、stale、錯誤身份或 cutoff 後證據均阻擋，不降級成 daily。
- Entry 取實際 daily zone。Stop 超出選定 weekly swing／support-resistance／Donchian 結構與 daily entry 帶；有重疊且合格的 monthly 結構時一併涵蓋，再加既有 TaiwanTechnicalService 的 ATR14 緩衝並向不利方向 tick rounding。ATR 參數不是 14 或值缺失即阻擋。
- TP1／TP2 取兩個分離的 weekly／monthly canonical zones；不把近端 daily 摩擦區當整筆出場，也不補造 R 倍數目標。Monthly 不可用保留具體限制且不用其 payload；沒有兩個有效長週期目標即無 setup。
- 股數按毛停損風險預算、進場單位與可選 notional cap 向下取整。TP1 分配整數股的一半向下取整，TP2 取剩餘股；各段可為零股。一張可拆成 500／500 股，至少需要 2 股才能有兩段。預算只涵蓋 entry-to-stop 毛風險，費用、滑價、跳空損失不保證受此預算限制。
- 保留 short 價格嚴格小於 200 與 F04 的 borrow、events、funding、broker unknown；研究可評估不代表 execution ready。

## 期限、回測與監控

`ProposalVersion.mid_swing` 凍結 entry validity（預設 5 日）、20／40 日持有期與 stop policy。
Calendar 一次凍結 `entry_validity + holding - 1` 個交易日，無 migration 或正式 DB 改寫。
Paper 只在進場有效期內模擬成交；從成交當日開始算完整持有期。未成交可到期；資料缺漏中斷可評估 prefix，不能以後面的 bar 補橋。Receipt cutoff、price basis、corporate-action 限制、gap-stop 實際 open 價與日 K 無法判定順序的 ambiguous 狀態保留。

Monitor 的有效期是候選進場有效期，並非持倉到期日；它不保存持倉。中線確認需重新讀取合格 daily／weekly 證據。完成日 K 的 adverse extreme 觸及原 buffered stop 才使研究失效；單筆盤中 stop observation 只回報 entry bracket 不可用，不能宣稱完成結構失效或成交。Paper 的 price-touch stop 是假設性日 K 模擬，並非 Native 保護單。

中線仍禁止 legacy Candidate promotion，不映射成 `TP1_FULL_QUANTITY_ONLY`。
AI 提名可經原 `research_order_service` 建立本地待送單：保存原始版本、策略、evidence hash、
`MidSwingWindow`、完整交易日曆與 research monitor lineage，不呼叫 Native／券商。
原 `CandidateService` 保留 client intent 去重與 revision／digest；Stage 的操作價量可修改，研究快照與管理時計不可抹除。
Native `StrategyRules.research_management` 承載 `omi.mid-swing-management.v1`：ROD 真實成交日含首日計算觀察期，
20／40 sessions 不自動轉成強制清倉日。停損維持 buffered price touch，
研究 completed-daily 結構失效仍屬原研究 monitor，兩者不互充。現股整股進場可由原出場 Owner 建立 500 股零股子單；
信用交易維持既有整股交易單位。Native 未載入管理契約時，送單回 NOT_ATTEMPTED，Stage 仍可保存與讀回。
同一 frozen research setup 的改價／反向仍需重新提名；不把操作單修訂偽裝成原研究證據。

`strategy.management` 存在的三類篩選 v2 另外保存 `omi.screening-management.v2` 與全部管理參數。
完成日 K 保本／ATR trailing／收盤失效由 Backend 原研究規則計算，沿 Candidate durable delivery 交同一 Native Journal。
Native 以實際 entry／第一段停利成交及精確 position digest 核對；Backend 使用 Canonical 的 final/corrected raw 日線、
真實 receipt／release 與原交易日曆，不使用 paper fill 或 UI 價格推定持倉。下一交易日由既有 Native qualified tick 執行。
只有明訂 `time_exit_sessions` 才產生時間出場；3702 的 null 不產生時間退出，窗口結束後持續管理。
Native status 宣告已載入契約，未載入則保留原 NOT_ATTEMPTED／Stage。實際採用與 3702 驗收另記 exec plan，
不能以 Source capability 宣告代替 loaded Runtime 證據。
舊 daily promotion 維持原行為。新資料寫入後，舊版只接受 20 日 calendar 的 reader 不能直接回退使用；回退須保留新 reader，不能刪除或改寫既有 Journal。

## 入口與 coverage

UI「指定股票研究」可選中線與風險預算；自動 discovery 使用原 G4 continuation，明示命令：

```http
POST /api/research/trade-proposals/discovery
```

```json
{"request":{"as_of_trade_date":"2026-10-27","requested_at":"2026-10-27T18:00:00+08:00","strategy_profile":"mid_swing","horizon_sessions":20,"risk":{"risk_budget_twd":"12000","lot_size":1000},"batch_size":100,"max_batches":1,"top_n":20,"detail_batch_size":10,"max_detail_batches":1}}
```

重送時帶回相同 request 與回傳的 `checkpoint`。該命令只保存研究提案，不讀 broker、不觸發 refresh。
自動來源為 OMI_SCREEN，dedupe identity 包含 symbol、direction、basis、strategy version、holding horizon、risk 設定與 entry validity；checkpoint 同樣綁定所選 request，不能跨 profile／horizon 續接。

原 `coverage` 與 snapshot 只描述 daily prefilter／timing；`mid_swing_coverage` 另列 detailed scenarios 的 qualified、data_unknown、blocked 與原因。Top-N／sample-only 不代表全市場中線 coverage；零筆 detailed scenarios 不可宣稱中線 coverage complete。週線缺漏時 daily detail 可以通過，中線仍不可標示 decision usable。GET discovery 不保存提案。

## 盤後自動與程式提名

自動流程由使用者於 2026-11-13 確認為：流動性初篩 → 技術評分 → 盤後自動觀察 → Price Map 進出場分析 → 程式提名。
本節取代舊自動流程的「完整交易結構才准進盤後自動」門檻。上方手動 Mid-Swing 的完整交易結構、風險股數與 paper 限制仍適用於詳細分析。

- 第一關沿用 `observation_preparation_candidate` 的官方完成日線與成交金額判定，排除成交過少、未知流動性或全部方向被排除的股票。歷史缺口與未建立 Price Map 不當作流動性不合格。
- 所有 history repair 接納（含既有 due job 優先機會）都在第一關之後。初篩排除的股票不補歷史、不跑評分、不產生 Price Map。
- 第二關由 `research.observation_screening` 消費既有 Canonical Bar / TaiwanTechnicalService 完成日線與週線，提供日／週比重及均線、MACD、RSI、ADX、MFI 因子權重。未知、NaN、非有限值及不可用 technical quality 不計為零或合格。
- 設定由原 AppSetting store 保存，GET／PUT `/api/settings/observation-screening` 讀寫；`ObservationSettings` 是參數與預設的 source owner。權重為零停用因子，至少啟用一項。分數為 −100～100，多／空依相反門檻判定；short 原價格限制保留。
- 權重版本改變時，僅重新評估已通過初篩的股票；已凍結觀察保留當時版本與證據。全域指標週期仍由原 technical parameter owner 管理。
- 達標立即保存 `research.observation.v1` 到原 append-only Journal，來源 `OMI_SCREEN`（盤後自動）。不需要 Price Map，不補造 entry／stop／targets／shares／風險金額／交易日期。原 Journal 的查詢、移動、刪除與證據完整性繼續適用。
- 觀察不能 stage、promote、修訂成假交易或 paper evaluate；HTTP 與純計算 owner 均拒絕。AI 可讀取完整證據另作研究，不因此取得交易權限。
- 詳細分析由 `tw.program_nomination` JobService 工作處理；使用原 JobService admission／pause／resume／drain 管理的 research 通道，一個 worker、最多兩個 in-flight，不等待 provider backfill 的 default 通道。執行通道由 task owner 決定，已持久化且尚未開始的 claim 亦依同一規則續作。排程將當批已保存觀察逐筆建立 durable 工作（單輪上限沿用既有 research batch），超過兩個 in-flight 時由 JobService 保存 paused claim，完成後自動續作，無每五分鐘只處理兩檔的額外限制；可於觀察詳情明示啟動。`automatic_analysis` 控制自動接納，不改變技術評分。
- 每筆觀察只建立一個詳細分析 job；讀取與重複命令回傳既有收據。NO_SETUP、data blocked、error 都不是無限重試指令。Job 在開始前重驗觀察及當下技術條件，再以原 producer 建立 daily／weekly map，單股、最多兩張、45 秒、`allow_historical_repair=False`；不掃全市場或另抓歷史。
- 詳細分析重用原 `stock_nomination` / `mid_swing` 的真實進場帶、結構停損、兩個目標及研究資格。完整且合格才新增 `PROGRAM_NOMINATION`（程式提名）；缺價位不硬湊。明確無 setup 為 `rejected`，資料不足為 `data_blocked`，原因與原觀察均保存。原觀察不因詳細分析而改寫或刪除。
- 程式提名凍結 observation ID／evidence hash、技術重驗與既有 Price Map 證據，使用不同於舊自動提名的 deterministic identity。重播不重複建立提案。完整 Mid-Swing 提案可明確移至 AI 提名後建立本地待送單；研究路徑不送券商、不做 legacy promotion。
- UI 來源順序為人工提名、AI 提名、程式提名、盤後自動。API／MCP 的 Journal read owner 接受程式提名；public create／move 不提供直接冒充程式判定的入口。
- 使用者確認的保留政策：駁回觀察下一交易日開盤移除，程式提名完整保留兩個交易日、第三個開盤移除；手動移至 AI 提名後不自動到期。沿原 Journal 軟刪除與交易日曆，詳細規則見 `ResearchProposalLifecycle.md`。

## 排程、歷史修補與退役

`start_scheduler` 仍只註冊原 `taiwan_mid_swing_research` 自動入口；舊 Daily flag 不會重新啟動 Daily 自動提名。手動 Daily／Mid-Swing API 保留。
既有 batch、interval、tick deadline、release、verified calendar、coalesce、單程序研究鎖與 JobService admission／drain 繼續適用。
交易日 15:45 起，每 5 或 10 分鐘輪轉，跨夜至 07:30；交易日 07:30 後至 15:45 前不開始研究。`TAIWAN_MID_SWING_CLOSED_DAY_CONTINUATION=true`（預設）使休市日全天接續最近已完成 session，同一 cron job 在候選時點喚醒，再由 market calendar／release gate 決定可否工作。週一凌晨可沿用週五 basis；交易日 08:00 起回到當日 release gate，當日 15:45 才進入新輪。日曆涵蓋不足即跳過，跨年同時驗證當前年與 basis 年。設為 false 可回到原週一至週五盤後／週二至週六 07:30 的排程。沒有 startup catch-up，也不偽造 requested_at；休市日保留真實執行時間及原 basis checkpoint。

歷史修補沿原 `prepare_taiwan_mid_swing_history` owner：

- Daily requirement 包含 `DAILY_INDICATOR_INPUT_BARS`（report 的 400 根），weekly 涵蓋 method owner 的 read_limit。與最終消費者使用相同 analysis price view、暖機及完整週期判斷；不縮短暖機換取合格。
- Planner / executor 使用同一日期下界與上市證據。未知日曆不以 weekday 代替；本機最早 bar 不冒充上市日。上市時間不足或官方沒有歷史保留限制。
- 單股一次預留完整歷史批次，預設最多 64 個有界官方操作、600 秒，在同一 JobRun 處理必要範圍；完成即停。每次只寫明示缺日，重查 Canonical qualification，保留已有有效列與原 Raw lineage。
- 原公告 receipt 可在 30 分鐘內重解析；只有明確 acquisition reuse / zero request 才退還操作計數，本機重用步驟仍有上限。attempt／cooldown／quota 不因退役或跨日被清空。
- 同一 operation / 缺日至多 3 次，6 小時 cooldown；source unsupported、no-trade、停牌、corporate blocker、空回應與 unknown 分別保留。Job success 不等於研究 ready。
- 活躍原 Job 回傳帶時間的 pending receipt，明示 canonical 未重讀；terminal 後再讀 canonical。沒有接納預算時不持有 SQLite writer；writer contention 在 mutation 前 bounded defer。
- Drain 保存已完成步驟與 remaining；一般 Price Map producer 不接管或重複建立同股中線缺口。獨立 producer 的既有入口不改成全市場報告生成。
- 使用者明示汰舊後，`retire_legacy_history_jobs` 只接受指定、terminal、1–2 操作的舊 history Job IDs。保留資料、attempt receipts 及歷史狀態，將 continuation 標記 retired；新 admission 跳過舊工作但仍繼承其缺日消耗限制。active 或新 64 操作 Job 不可被此 maintenance 變更。

自動觀察不發布 optional monthly map，也不因 monthly revision 重評。詳細分析可使用已存在且有效的月線結構，缺少時保留原限制。

## Checkpoint 與驗收

原 `mid_swing/<basis>.json` 改用 `tw.observation.rotation.v1`。同 basis 的已知舊 `tw.mid_swing.rotation.v1` 明確移到 `mid_swing/retired/` 再建立新流程；未知版本、錯誤 profile 或 basis 仍阻擋，不任意覆蓋。
被退役 selector 的 checkpoint 不續跑。保留策略的相容 checkpoint 可沿原 basis 續作；新日仍重新驗證初篩與證據，不沿用舊結論。

Cheap cursor、detail pending、history repair 與 program-analysis admission 分開。初篩、技術評分及詳細交易分析各有結果；官方 EOD qualified 不是初篩通過數，初篩通過不是程式提名數。
Progress 列出 prefilter passed / excluded / not evaluated、實際 technical attempts、資料不足、合格觀察與提案數。每輪 performance 記錄階段 calls、elapsed、實際修補接納，不以 queued 或函式回傳冒稱資料完整。
同一來源的有效結果保持穩定，來源版本變更才重新判定；SQLite 寫入衝突、lifecycle 中斷及暫時失敗不因累計兩次而永久失去續作資格。每輪 deadline 限制開始下一檔，已完成計算的當檔仍經原 Journal 保存。Checkpoint 替換沿原 Windows 有限重試，不重送整輪 IO。

詳細研究的 `eligible_detail_remaining` 與 `research_work_complete` 描述整份 checkpoint，不能以一輪 success 或 shortlist 已消耗代替完成。`sample_only` 只有在 universe 掃描及全部待辦收斂後才為 false；不可補的資料缺口仍保留具體原因與 waiting_data。新 basis 承接股票優先順序；原 basis 另由同一 owner 續作，不因 rollover 宣稱完成。

已完成 assessment 的 checkpoint 投影保留決策原因、缺口、設定與來源 revision、完整 assessment hash，將重複 `input_quality.day_states` 改為明示未含明細的數量。Journal frozen payload 不變；尚未保存成功的完整 assessment 不壓縮、不丟棄。

日線 observation 以 `screening_daily` 向既有歷史補件 Job 請求啟用方法所需的資料。獨立日線 Price Map 使用 `price_map_daily`，固定盤後研究另讀完整週、月期間。各需求記錄 symbol、venue、basis、模式、參數與方法。每次重讀另存實際依賴指紋、方法種子、可知時間與缺項。來源取得、canonical 讀回、Map 發布與研究結論各有自己的收據。

補件 Job 每次從同一需求重新計畫，可包含新發現的事件前收與有官方來源的年度資料。日曆缺當年度時走現行交易所日曆 refresh，已結束年度走歷史初始化。Scheduler 將已評估的補件收據 token 保存在原 checkpoint。新的有效依賴可再次觸發評估。同一張收據在重啟後仍可去重。

Observation 依實際讀取保留日線 seed、前次事件、形態引用的 Map 與觸發後延長的蓄勢歷史。歷史重建保留原 basis，PIT 另固定原 evidence cutoff。取得時間較晚的資料可用於當前重建。凍結後的研究在相同模式下重讀，相關輸入變更時由原 Journal 保存後繼結果。

Journal 寫入由原 caller transaction owner 在計算結束後取得 SQLite `BEGIN IMMEDIATE`，在同一短交易重驗來源與 deterministic identity 再 append；失敗整筆 rollback。Program 的寫入中斷可由原 recovery owner 以同一 frozen evidence、原 Job linkage 續作，不花掉 substantive no-setup／data-quality 的重試額度。最新 AI_NOMINATION head 不因 program 重算改回 PROGRAM_NOMINATION。Journal immutable market／symbol 的 head 查詢由 migration `20261117_0104` expression index 支援；讀取路徑不建立 schema。

跨日未完成工作保留原 basis 與設定，由同一 scheduler lock／checkpoint owner 輪流服務當日與歷史檔；小型
`basis-rotation.json` 只存排程游標，每次重讀實際 checkpoint。設定切換前將原工作保存在 `previous-settings/`，
新設定不覆寫原進度。無法精確還原 frozen 設定的舊工作明示 blocked，不阻止當日工作或宣稱已完成。
當前 checkpoint 中屬於舊設定的 assessment，只有逐項比對與已保存的同 basis archive 完全相等時，才改存
`prior_assessment_checkpoint` 引用，避免每次存檔複製大型舊 payload；唯一副本、內容不同或當前設定的 assessment 不移除。
歷史續作保存 `historical_reconstruction`、knowledge cutoff 與原設定 revision，明示使用目前 cache 重建，
不冒稱當年 receipt-time 回測。已保存終態不再因當日來源修訂重評；缺資料仍沿原 repair owner。

寫入中斷留下的完整 assessment 只有在 settings／technical parameters／Canonical input／external／technical
revisions 全數一致時才重用。Program 恢復與這項比對共用 `inputs_only`，避免再跑策略分類與 Journal 歷史；
壓縮過的完成態 assessment 不可作為新的 frozen evidence。

關閉自動排程可停止新掃描；既有 JobService 工作由正式 Launcher 的 admission / drain 管理。不得回退成不認識觀察 variant 的 reader、刪除 Journal 或市場資料來回滾。
Source 測試、loaded runtime、官方資料與 UI acceptance 分開記錄；本次驗證見 `docs/exec-plans/completed/tw-observation-screening-20261113/`。
