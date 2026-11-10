# Mid-Swing 研究契約

<!-- phase4-current-start -->
## Lifecycle復原與repair交接

Mid-Swing將已知JobAdmissionClosed視為原未完成工作，保留同basis／source的待辦及Job ID；舊checkpoint只為未評估且未達每日上限的此類紀錄作additive恢復，不泛化RuntimeError。Admission關閉時原runner讓出，不做準備；正常cheap排除／EOD等待及deadline接回各自語意。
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

中線禁止 legacy Candidate promotion 與 research-linked Desk stage，回報 research only／unsupported，
不映射成 `TP1_FULL_QUANTITY_ONLY`。也禁止在同一 frozen setup 上手動改價／反向；需要重新提名。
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

## 盤後自動排程與配置

`start_scheduler` 只註冊 `taiwan_mid_swing_research` → `run_taiwan_mid_swing_research`。
舊 `ENABLE_TAIWAN_SWING_RESEARCH_SCHEDULER` 預設 false 且不再控制註冊，即使舊環境設 true 也不啟動 Daily 自動提名。
Daily 的 `run_taiwan_swing_research`、手動 nominations／discovery API 仍可明示使用。
這項切換不改行情、quote、bar、EOD 或獨立 Price Map producer 排程。

| 設定 | Source 預設與範圍 |
| --- | --- |
| `ENABLE_TAIWAN_MID_SWING_RESEARCH_SCHEDULER` | true；false 停止自動中線提名 |
| `TAIWAN_MID_SWING_RESEARCH_HORIZON_SESSIONS` | 20；可設 40 交易日 |
| `TAIWAN_MID_SWING_RESEARCH_RISK_BUDGET_TWD` | 12000；正數、有限值，只是假設性紙上毛停損預算 |
| `TAIWAN_MID_SWING_RESEARCH_LOT_SIZE` | 1000；可設 1 股 |
| `TAIWAN_MID_SWING_RESEARCH_ATR_MULTIPLE` | 1；0.5–3 |
| `TAIWAN_MID_SWING_RESEARCH_ENTRY_VALIDITY_SESSIONS` | 5；1–20 交易日 |
| `TAIWAN_MID_SWING_RESEARCH_MAX_NOTIONAL_TWD` | 未設定；可設正數紙上名目金額上限 |

上述值經既有 `SwingRiskBudget`／`SwingDiscoveryRequest` 驗證，只計算研究／紙上股數；
不是使用者真實承受風險、資金授權、下單量或 execution-ready 訊號。

沿用 `TAIWAN_SWING_RESEARCH_*` 的 bounded budget：batch 50（可選 100）、interval 5（可選 10）分鐘、
external calls 2（0–2）、time budget 60 秒（15–120）。Mid-Swing 分開準備資格與最終eligible，在當批可準備候選內持續工作到deadline，
不再使用 Daily 的 detail symbols 2（1–5）抽樣上限；不增加外部 IO 或 executor 併發。
Asia/Taipei 週一至週五 15:45 開始；5 分鐘模式末班 23:55，10 分鐘模式為 15:45、15:55、16:05…23:55。
沒有 startup catch-up；執行時另檢查 verified trading day、官方 release 與 latest completed session 必須為當日。
`coalesce=True`、`max_instances=1` 加同程序非阻塞研究鎖防止排程／明示呼叫重疊；鎖不是多程序租約，仍須由正式 Launcher 維持單一 Backend owner。

`swing_preparation_candidate`容許因missing／stale snapshot而limited的股票取得準備機會，不把limited改eligible；真實流動性／所請求方向全排除仍排除。
先以 `prepare_taiwan_mid_swing_history` 接納既有repair，再由原producer優先daily／weekly，最多2個snapshot、45秒且不超出tick剩餘時間。
發布後以新真實cutoff重讀cheap與原discovery，必要證據不足保持blocked／pending，不消耗虛假的有效分析。
Optional monthly在finally、所有本批必要工作獲機會後，用剩餘時間交同一producer；無selected的tick亦可處理原checkpoint deferred狀態，
不等待、不補optional歷史、不另建queue。新monthly revision可觸發既有每日最多2次重評，不冒認早先分析已含後來月線。
中線 repair scope 保留 F01 的 `DAILY_RESEARCH_INPUT_BARS` 輸入，另由現有 indicator method catalog 的最大 warmup
推導必要 daily sessions 與完整 weekly 數量，再透過原 Bar owner 明示讀取該範圍的 canonical day states。
範圍可早於 first-known bar，不把首筆本機資料當作上市日；monthly 仍為 optional。
Planner 與 executor 使用同一 requirement 下界；Daily 原 366 天限制不變，中線以必要範圍取代該限制，
仍為單股、單月且有界。未知年度日曆或超出 Canonical 本機讀取上限保留明確 blocker，不採 weekday fallback 或盲抓多年。
Daily usable 不等於 weekly usable；原 TaiwanTechnicalService 完整週線暖機、component continuity 與策略 gate 不放寬。
UNKNOWN 先由既有 instrument-event owner 釐清，再交官方日線 owner；官方仍缺證據就維持阻擋。
JobRun 保存 `repair_scope=mid_swing`、原日期集合及各月份 attempt，每步只做一股／一月／一個既有官方操作，timeout 8 秒。
同一 operation／缺日至多 3 次、cooldown 6 小時；逐日期 claim 位於同一 JobRun attempt，舊月份收據可投影成原日期 claim。
跨日新日期與已耗盡舊日期即使同月也分開計算；舊收據、prior Job ID 與 exhausted 限制保留，completion 不自行串接。
每次以 canonical 剩餘缺日規劃，成功月份／rows durable reuse；官方無歷史、狀態未知、停牌、verified no-trade、
alternate price 與 corporate-action blocker 保持不同原因，不將空回應當 ready，也不永久重試同一缺日。
接納／續作預先保留同一 tick 的 `external_calls` 預算（0–2），deadline 後不 enqueue；0 預算仍可使用已有完整證據。
中線 producer 呼叫維持 `allow_historical_repair=False`，避免同 tick 再從 producer 入口接納額外修補；一般 producer 的既有修補行為不變。
沒有新增 provider、背景掃描器或全市場刷新；修補和 Daily producer 共用原單股 JobRun dedupe／attempt owner。
中線 scope 的同一缺口只由中線 tick 續作；一般 producer 不續送該 JobRun，也不接納重疊缺口來繞過預算。獨立的新 Daily 缺口仍沿原入口處理。
原JobRun有界continuation頁最多50筆；原checkpoint保存repair_cursor_stock，整頁cooldown也推進游標，不讓51st due被永久遮住。
同tick原IO預算先給一筆due既有Job機會，再供一般due／fresh使用；active／未到期／無可執行step讓出。跨日保留輪轉，無新executor。
Bounded latest_job投影帶observed_at、job_updated_at、domain／continuation、remaining／blocked counts與最近3個operation receipts；
raw Job error、current operation error、unresolved及歷史outcomes分開。Repaired不因舊unresolved標failed；cached舊投影不冒稱目前worker狀態。
Paused Job的domain沿JobService對已持有JobRun的pure read adapter讀取；依原RESUME_KEY／validate／provenance規則辨識durable previous_result，
不掃全paused或呼叫restore／submit。Lifecycle仍paused並保留pause_reason／receipt_source，沒有合法可觀測domain時counts／after／attempt資訊是null／unknown，
不能拿outer lifecycle partial的缺欄當0或ready；repair_observation_missing也納入有觀測時間但domain unknown。
Blocked source重查只在真正仍blocked時消費revision；eligible待重評的deadline尾端保留，新source不被提前當已研究。
獨立 `ENABLE_TAIWAN_PRICE_MAP_SNAPSHOT_SCHEDULER=false` 不妨礙這個單股準備階段，也不會因本設定被打開。
所有 map 發布後才取得新的同日 evidence cutoff；跨日即停止舊 basis 的提名。
Deadline 為 cooperative budget，在 operation 邊界檢查，不中斷已開始的 DB／既有 bounded IO。

Producer 的 `pending_timeframes` 表示 lease、retry-not-due、未完成預算、失敗／superseded，並非資料品質。
daily／weekly pending 先等待續作，不消耗研究次數；monthly pending 可由原中線合約保留限制。
修補 queued／active／continued 回 `MID_SWING_HISTORY_REPAIR_PENDING`，也不消耗研究次數；cooldown 保留原 next_retry_at，不每個 tick 重送。
owner denied／exhausted／不可修狀態不無限重送，仍由研究 gate 如實回報資料不足。
已發布 partial／empty 仍交給原 evidence gate，週線不合格就 DATA_BLOCKED，絕不以 Daily 替代。
Daily timing coverage 不可覆蓋中線 quality，research-only 與 sample-only 一律保留。

## Checkpoint 與回滾

Daily 保留 `data/tw_swing_discovery_checkpoint/<date>.json`；Mid-Swing 使用其
`mid_swing/<date>.json` 子目錄與 `tw.mid_swing.rotation.v1`，凍結研究策略版本、profile、
horizon、risk、entry validity。當日檔案 basis 或研究設定不相容即回
`BLOCKED / CHECKPOINT_CONTRACT_MISMATCH`，不覆蓋、清空或重跑；可恢復原設定，或等待下一交易日。
跨日沿用同 profile／設定的待分析輪轉順序，優先保留未詳查與 pending 股票，再處理已完成股票的新日研究。
新日重新取得已完成 basis、official qualification 與研究證據；同日 attempt counter 重新計算，原日 counter、提案 refs、
repair／Job ID 保留在舊 checkpoint 與新紀錄的 prior_basis，不沿用舊分析結論。

Cheap cursor／checked_symbols 與 detail_cursor／detail_pending 分開。舊 `RESEARCH_SAMPLE_ONLY` 以 additive 欄位恢復待詳查，
不清空 checkpoint。Claim 在 IO 前保存；deadline 尾端、repair pending 與 snapshot pending 維持待辦並公平輪轉，
不占用其他股票的固定抽樣名額。Cheap scan complete 仍不表示 detail complete。

Cursor／unfinished claim 在 IO 前保存；同日每檔最多兩次詳細研究，來源未改不重算。
bounded version probe 每輪最多 10 檔，含 daily／weekly／monthly headers、generation、參數與外部 revision；
週線稍晚發布也能觸發有限重評。已發布但不合格結果保持穩定限制，不無界 rebuild。
中線 source token 含 `MID_SWING_READINESS_POLICY`；政策變更只重設 version-probe 位置，透過原 bounded probe 重評舊結果，保留主 cursor、舊收據與同日兩次研究上限，不重設 checkpoint。

每日 progress 分開 unique_detail_attempted、valid_completed（包含真正 valid_no_setup）、data_blocked、data_unknown、
detail_pending、repair_pending／repaired／failed 與 proposals_created／deduplicated。Repair 統計是最近已觀測 JobRun 的股票數，
不是以 HTTP job success 推論資料已 ready；未觀測到的新結果要等 owning tick reread。
`mid_swing_coverage.considered` 仍是方向 scenario 數；新增 stock_* 與 stock_outcomes 使用 distinct stock 分母。
同股只有全部 requested directions 都為合格結果或確定無 setup 才計 valid completed；long 合格而 short unknown 仍為 data blocked。

中線 prepare 若讀到同股仍為 queued／running／paused 的 Mid-Swing JobRun，先回傳原 Job 的 pending 收據，
不重建完整日／週線、不消耗外部 IO 預算，且明示 `canonical_read_observed=false`。這不是 readiness cache；
Job terminal 後仍須重新讀取當日 canonical inputs。Daily scope 保留原 admission 路徑。
無外部 IO 接納預算／deadline 已過時，gap 分類不保留 SQLite writer。中線帶 deadline 的接納使用原
JobService transaction owner，對 enqueue lock＋SQLite writer 的取得最多等待1秒（且不超過當輪剩餘預算）；
僅取得鎖之前的明確 contention 可回 `capacity_deferred`，保留待辦並退還未使用的 IO reservation。
已取得 writer 後保留原交易／去重／attempt／提交語意；完成前不搶斷，非 contention 錯誤不偽裝排隊。
連線的原 busy_timeout 在進入業務 mutation 前恢復，其他 caller 不提供等待上限時維持原行為。
單次歷史需求／readiness 計算共用既有 exchange-calendar read scope，下次呼叫重新觀察更新，不新增跨 tick TTL。
每輪 `last_result.performance` 記錄階段 calls／elapsed_seconds、pending reuse 與實際接納的外部步驟數。
時間範圍從版本檢查前到最後 checkpoint 寫入前，不含最末寫入，也不是 provider 執行時間或完整 worker 排隊時間。
沒有 detail rows 不可推為 NO_SETUP。Monthly limitation 不封鎖已完成的必要研究；weekly 未達 gate 不可計為有效無 setup。

本次盤中沒有可安全用假日期執行完整 scheduler 的 HTTP 入口；日期防護保留。後續以正式 repair owner integration 與
loaded backend discovery API 分別驗證真實補值／研究接回；真正 cron 與完整每日吞吐需於完整盤後時窗觀測，不能由短測外推。

安全回滾為 `ENABLE_TAIWAN_MID_SWING_RESEARCH_SCHEDULER=false`，保留 Daily 手動功能及所有新舊 checkpoint／Journal。
舊 Daily flag 不會重新啟動排程。不得整份退回不支援 Mid-Swing 的舊 reader，也不得刪改資料來回滾。
2026-11-09 使用者已授權此次修補後重啟後端並直接驗證；只透過正式 Launcher 與原市場資料 writer 執行。
不改私人 `.env`、不直接操作 DB、不刪改 checkpoint。最新 source／Runtime／Live 驗收記錄見 CurrentImplementationState 與對應 exec plan；來源測試通過不代表官方歷史已補齊。
