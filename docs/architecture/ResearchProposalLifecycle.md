> 2026-11-17：本文件的一般 append-only 刪除政策仍適用現行研究。使用者另外授權刪除被新版取代的舊 TW selector 研究鏈；該限定範圍由 Alembic 0102 精確清除，見 [退役匹配與保護範圍](MultiStrategyScreening.md#已授權舊研究清除與部署邊界)。不放寬日常 Journal API 的 immutable 規則，也不刪除 execution 資料。

# MCP 研究管理與人工執行

2026-11-06 Source checkpoint（其後模型／App 權限更新見 [Live Execution Runtime](LiveExecutionRuntime.md#2026-12-09-受限修訂)）：`ProposalVersion.workflow_origin` 為目前工作分類；缺省沿原 frozen nomination evidence 解析。移動只追加版本，不重寫原 evidence/hash。AI API 範圍為 AI_NOMINATION／OMI_SCREEN，台美共用。修訂可調策略與成本，反向 thesis 以新 proposal／新 initial risk 接替舊 proposal；舊歷史仍可查閱。

只有 AI_NOMINATION 可建立 research-linked manual_stage；盤後自動先轉分類。Stage 保留 creation/revision/original origin，使用者確認送出時再核對 current classification。AI 可修改未送 stage；模型可執行後續正式公開的已授權管理及受限草稿修訂，完整修訂與新增交易授權仍依原 App-only 契約。研究刪除不撤券商單，也不改已生效出場規則。

MCP model 使用固定 `/ai` research routes；交易管理依現行 OMI_search `docs/PublicContract.md#trading-writes` 的明列工具與限制，新增授權與完整修訂維持 App-only `_meta.ui.visibility=["app"]`。Host tool visibility 是協定分工，不能說成對任意持有本機權限程序的 OS 隔離。API／Native 不新增第二次人工審批。

人工直接送單不等待研究 eligibility、掃描條件或 AI verdict。Frontend 可調每單 price/quantity/protection，Backend 轉給既有 Native owner，不持有 SDK 或第二份交易帳本。Legacy conditional promotion 保留原 API；新 MCP 使用 stage 路線，避免 TP2 被丟棄。

以下為原研究生命週期說明；現行 MCP 工作分類、授權管理與人工執行以當前 executable contract 及上述新版契約為準。

# 研究提案的清單生命週期

台股 [三類篩選](MultiStrategyScreening.md) 使用同一 Journal，`tw.research.observation.v2` 可保存方向未明事件。分類篩選在分頁前執行。每個交易日的凍結觀察以 event ID 關聯，計算事件績效時按事件去重。`watching` 表示尚無結構或 R 不足，到期依原篩選期限判斷。到期的台股自動觀察經 0112 核對後可回收專屬證據。三類完整方案沿用 PROGRAM_NOMINATION 的清理政策，同一事件與參數版沿用原去重身分。

台股與美股共用 `trade_journal` 作為 proposal version 的唯一保存 owner。一般清單刪除追加 terminal revision。未採用且到期的台股自動篩選另適用 0112 實體回收規則。

## 刪除指令

`DELETE /api/research/trade-proposals/{creation_id}` 接受 `expected_revision_id`，在明確 transaction 中追加一筆 terminal version：`deleted_at == recorded_at`，保留原始市場、策略、evidence/hash、原始風險與 calendar。`effective_at` 仍是策略時間；刪除可見性由 `deleted_at`／knowledge time 擁有，因此已過期與尚未生效的提案均能立即從現行清單移除。

同一 deletion intent 重送回傳原 receipt；舊版 intent 回 409，不覆蓋其他人的修改。既有 revision／supersedes uniqueness 與 immutability triggers 仲裁競態；失敗 transaction 回滾。不存在回 404；已刪除的現行 detail、monitor、history、revise 與 promote 回 410 `PROPOSAL_DELETED`。刪除前的明確 knowledge time 仍可讀取當時證據與 paper replay。既有 Candidate 保留其已凍結的 provenance，新採用不接受 deleted head。

清單先取得最新已知 version，再排除 deleted head，最後做市場／來源／方向與分頁，不讓舊版頂替刪除版本。TW／US automatic nomination 仍依原 deterministic identity 去重；同筆已刪除提案回 `DELETED`，不產生替代 ID。新的交易日／策略 identity 仍可產生新的研究提案。

## 相容性與介面

清單投影由 Backend Journal HTTP service 擁有。`view=summary` 回傳
`research.proposal_list.summary.v1`，只含原 creation/revision、工作分類、方向、
資料日期、凍結評估限制與 evidence hash；`evidence_included=false`、
`execution_ready=false`。它不是完整 ProposalVersion，不能拿來驗證交易資格或重建 evidence。
研究候選頁使用 `view=stock_grouped_summary`，依 `market + symbol` 回傳每股符合篩選的所有
`scenarios`。Backend 先套用既有 head、事件去重及篩選規則，以每股最優先的情境決定股票順序。
`limit`、`offset` 及 `has_more` 以股票計算，分頁沿用第一頁的 `as_of` 固定 Journal 讀取時間。
各情境保有獨立的原摘要與 `creation_id`，沿原單筆 detail API 讀取完整凍結內容。
台美股一般、分股與 AI 研究清單在分頁前依證據交易日由新到舊排序，歷史補算不會因較晚寫入而排到新交易日之前。
同日保留既有最新事件的右側接近度優先規則，再依寫入時間降序與 creation_id 升序排列。
讀取時間仍限制可見版本。首筆只代表篩選範圍內排序最前的資料，仍須核對交易日、證據及限制。
AI `/ai` 清單預設 summary，以避免每頁重送所有 frozen snapshot；MCP 僅轉送投影選項。
既有完整清單仍可明確指定 `view=full`，一般 HTTP 清單缺省維持 full；
單筆 detail／revisions／mutation receipt 形狀與 evidence bytes 不變。台美股共用同一投影。

`ProposalVersion.deleted_at` 為 additive optional field，未刪除版本省略此欄位，既有 payload hash 與研究來源不變。Journal 維持 append-only；0107 的實體格式與換版條件見下節。現行列表和提案讀取不向 consumer 輸出 tombstone；DELETE 使用專用 receipt contract。

發布時先載入支援 deleted_at 的 backend，再開放 UI 刪除。首筆刪除寫入後，不得直接回退到無法解析該欄位的舊 backend；如需回退，須保留此 reader／terminal visibility 能力，不改寫已保存的歷史。

研究頁的美股自選股面板顯示 backend-owned 排程與同一工作進度，明確 POST 可啟動掃描與補值；GET 輪詢不做補值。提案旁提供明確刪除確認，成功才更新清單，失敗／未知先重新讀取，不自動重送。清單／監控等 GET 不寫入或觸發 scan。

## 從掃描核對到 AI 證據

1. 先按市場核對預期的已完成交易日及掃描範圍。台股分開看全市場初篩、流動性通過數、有效評估與待補資料。美股分開看自選股處理數、資料受阻與提名。固定研究另按凍結名單核對。`NO_SETUP` 代表已有評估但未達條件，資料受阻的成員仍屬缺口。
2. OMI_search 以 `omi_list_research_proposals` 指定 `market`、`origin=PROGRAM_NOMINATION` 和 `view=summary`。只統計目標 `as_of_trade_date`，分別按 `creation_id` 和 `market + symbol` 去重。AI 分頁可能跨越寫入時間，需精確比對時核對各頁 `as_of`，使用同一讀取時間的 Journal 重建。歷史提案會依保留政策退場，現存筆數無法還原當天首次提名量。
3. 以 `omi_read_research_proposal` 指定 `id=creation_id` 及 `read_scope=ai`，比對 `revision_id`、`evidence_hash`、方向及證據日期。版本不同時重新讀取摘要。另查 `omi_ask` 可指定 `mode=data_only`、`realtime_policy=cache_only`、`refresh_policy.mode=off` 並關閉外部取得、寫入及 LLM。只核對台股完整日線時，`technical.indicators` 可選 `intervals=["1d"]`、`include_partial=false`。保留各週期限制，單次日線可用不代表週、月線齊備。
4. `facts_ready`、研究資格、交易資格、使用者授權與停損監控各自核對。計畫啟用後仍要看券商回報、庫存對帳、行情與 `stop_monitoring_ready`。只供歷史查閱的計畫排除於當前監控數，未知數量保留未知。執行邊界見 [Live Execution Runtime](LiveExecutionRuntime.md)。

## 台美股自動研究的保留期限

2026-11-21 修訂。政策由 `research.proposal_retention` 判定，`jobs.research_retention` 是唯一的自動清理 owner。

- 原始提名快照證實為盤後自動 `OMI_SCREEN`，且目前仍在該分類時，以原始寫入後第一個完整交易時段的收盤為退場時間。台股使用台北交易日，美股使用紐約交易日和實際提早收盤時間。週五盤後產生的觀察若週一開市，週一收盤退場。週一休市則順延。重跑舊 basis 產生的新研究自實際提出後開始計時。
- `{market}.research.screen.next_complete_close.v2` 適用於未分析、watching、data_blocked、rejected。清單退場時，收據連到當時的 revision。仍保存原文的研究支援依 ID 讀取及退場前的 knowledge time 查詢。台股自動觀察一旦完成 0112 實體回收，單筆與歷史明細均回 410。右側快照的每日事件投影可更早隱藏舊訊號。
- 具有相符來源 ID 與 evidence hash 的後續升級方案、已被 Candidate 或 manual stage 採納的來源、AI 與人工提名保留。清單讀回也承認退場後才完成的採納。獨立 OMI_SCREEN 中線研究在原凍結窗口內保留。無法證實自動來源、凍結窗口或交易日時，保留並回報 blocked。
- 一般 `PROGRAM_NOMINATION` 以原始提名後的第三個已驗證開盤到期。具有 v2 management 的方案沿用最後觀察日後第一個已驗證開盤。這兩條規則仍由原 Journal 追加 terminal revision，清單、410、歷史 knowledge time 與重送語意相同。
- OwnedScheduler 每分鐘執行，0112 存量追趕可提早喚醒同一工作。原 writer 在單鏈交易內核對 head、採納、calendar，提交結果與游標。新到期與歷史鏈輪流取得時段，順序在重啟後保留。
- GET 只讀。`retention-status` 分列 examined、retired、deleted、blocked、errors 和秒數。清單用 `as_of` 固定知識時間，歷史明細獨立於清單 visibility receipt。

### Journal 實體格式與換版

0112 將 TW 自動篩選的到期政策延伸到專屬原文。只有能證實最初來自 OMI_SCREEN、仍在原分類且已到期的鏈才進入核對。固定研究與升級引用、有效中線、候選、pending、manual stage、保護策略、共享或活動中的 JobRun 都保留。舊失敗 attempt 可能在寫入 successor 後中斷，先保護可能的同股同日來源，待重編碼從原文補齊關係後再檢查。每次實刪前會檢查當前交易的引用索引、所有 attempts 與六條 JobRun 外鍵。外鍵啟用是必要條件。

回收在同一次提交中刪除專屬 terminal attempts、版本、投影和清單退場收據，留下 creation ID、末版 ID 與期限。過期 ID 在現行與歷史明細、AI/MCP 和 revisions 回 410 `RESEARCH_SCREEN_EXPIRED`。重掃沿原 identity 去重，舊 checkpoint 的 pending 分析遇到該回應就結束。US 及其他類別沿原政策。JobRun 的最大 ID 受保護，直到有較新工作後才能回收該鏈，避免無 AUTOINCREMENT 的 ID 被重用。

新 TW 自動篩選全文用 zlib-1，大於等於 4 KiB 且壓縮確有節省才寫入 envelope。保留的存量以同格式、zlib-6 在 writer 外準備及核驗，再用原 revision/hash 比對後短交易更新。原 expression index 的 market、symbol 與原 payload/evidence hash 保留。0107 terminal marker 仍由前版還原。實刪和重編碼的 trigger 授權僅限該連線的一個 revision。

#### 操作

由原 Launcher 執行 SchemaUpgrade，讀回同一 UUID 的終態收據，核對 readyz 與 loaded release。0112 接在美股 0111 之後，升級僅建立小型身分索引、工作狀態與 trigger。新 Backend 預設持續啟用 `TW_SCREEN_RECLAMATION_ENABLED=true`。存量依序經過 `indexing → purging → encoding → verifying → settled`。重編碼期間每輪先分配一半時間給新到期與歷史清理。單鏈提交後即釋放 writer；續跑間隔考慮實測交易耗時與 WAL 增長。

```powershell
.\.venv\Scripts\python.exe scripts/research-journal-maintenance.py status --database data/open_market_intelligence.db
.\.venv\Scripts\python.exe scripts/research-journal-maintenance.py preview --database data/open_market_intelligence.db
.\.venv\Scripts\python.exe scripts/research-journal-maintenance.py retained --database data/open_market_intelligence.db
Invoke-RestMethod 'http://127.0.0.1:8400/api/research/trade-proposals/retention-status'
```

`status` 讀取已提交 phase、累計、引用佇列、游標及 SQLite 頁數。預演採用唯讀連線與記憶體索引，按小頁釋放快照。freelist 表示可以重用的頁面，OS 檔案大小另計。

`retained` 使用已安裝的 0112 穩定引用索引，依目前分類與 terminal attempt 的實際引用欄位報數。每組最多取三個案例，列出下游 revision、現行類別與引用方向。核對已驗證的凍結工作庫時可傳入 `--as-of` 及收據上的 `inventory_at`。dirty 尚未消化時會中止診斷，避免讀取過時的引用索引。

取得 writer 沿用正式連線的 30 秒 busy timeout。排程分開記錄成功取得 writer 的最長等候 `max_writer_wait_seconds` 與取得後直到提交的 `max_transaction_seconds`。遇到 SQLite BUSY 或 LOCKED 時保留已提交游標。存量仍在處理時，同一排程按剛才耗時退避，每分鐘至多額外喚醒一次處理鎖競爭，原分鐘排程仍會執行。其他 DB 錯誤可由 `retention-status` 與 Backend 日誌查明。

executor 忙碌時保留已排入的單次清理，待取得執行緒再依當下時間與已提交游標核對。分鐘排程合併，最多一個實例，無需逐一補執行錯過的分鐘。

同一股票、同一 basis 的自動篩選若互相引用，Journal 會循已驗證的 predecessor、successor 與分析工作關係核對整組。每一成員都到期、所有工作皆已終止且無外部引用後，才在同一筆交易一併刪除。部分研究資料不足仍可能產生 successor，關閉自動分析時也可能只有 revision 而無分析工作。已解除的引用透過原 due 表喚醒；有效中線預排於凍結交易日收盤後再查。最終保留原因與數量記在停寫維護收據的 `retained_reasons`。

自動分析也會把已錯過進場時點的提名寫成歷史觀察。`historical_refs` 只有在每個下游 revision 確為 TW 自動觀察，且其 `source_id`、`source_hash` 分別符合該次分析的 parent creation ID 與 frozen evidence hash時，才能隨整組回收。已發布正式方案的 `proposal_refs` 維持保護，以支援後續移動與修訂。`fixed_selection_reassessment` 的雜湊須能對回當時證據，並於刪除時核對現行固定研究綁定及其他真實引用。

#### 停寫排空與實體縮檔

Windows 本機由同一個 ApplyUpdate 停止原服務、確認 Execution 已準備停機及 schema worker 已退出，再保有原 Launcher 與更新 mutex。工作者在 schema 鎖內沿原 retention 游標排空 TW 自動篩選並實測 WAL checkpoint 設定的吞吐。凍結時重新核對 dirty、due 與保留原因。此流程需要涵蓋排空、製作暫存庫、驗證及回存的停寫窗口。

```powershell
$request = [Guid]::NewGuid().ToString('D')
$entry = (Resolve-Path .\scripts\apply-omi-update.ps1).Path
.\scripts\omi-execution-control.ps1 -Action Stop
powershell.exe -NoProfile -File "$entry" -CompactRequestId $request -CompactVolume D:\
```

查同一 UUID 的 `logs/launcher/updates/<UUID>.json` 及 `<UUID>.compact.json`。後者的 `cycle.backlog`、`cycle.timings_seconds`、`sqlite_profiles` 可區分已提交數量、取得 writer 的等候、Journal 刪除以及提交成本。請保留原 UUID；因可復原錯誤中斷且舊服務仍已停止時，以同一命令追加 `-ResumeCompact`。資料庫僅在已核實來源、完整 D 庫及收據後進行切換；C 檔已新增提交時拒絕用舊 D 庫覆蓋。正常 Launcher 遇到維護 fence 會等待原操作完成。

來源 FK 全驗通過後才建立工作檔。D 上的 `.vacuum.json` 在 SQLite 完成重整、關閉連線及 fsync 後記為 `VACUUM_DURABLE`。同一 UUID 可在來源與工作檔身分、長度、mtime 仍吻合時接續驗證。來源與目的 FK、integrity、逐表計數、雜湊及發布各段的時間可從 worker stderr 查閱。C 回存後再驗 Backend/API、Journal 及原 Execution 狀態，通過才由原操作釋放 D 工作檔。

若來源 FK 指出已失去日價父列的 TPEx acquired lineage，先保留全庫逐表 FK 盤點及逐列 Raw／revision／自然鍵核對證據。經審核的 `<UUID>.daily-lineage-evidence.json.gz` 與 `<UUID>.source-fk-inventory.jsonl` 由同一停寫 owner 讀取。在原 resume 命令追加 `-RepairDailyLineageDigest <解壓縮後 JSON 的 SHA-256>`，只允許目前孤兒集合與逐列證據全相符且 CASCADE 契約仍有效時補做刪除。單一交易重驗 Raw 本文、父列缺失與 FK，成功後有獨立收據並重新完成 frozen sweep。

收到 `C_VERIFIED` 後仍須讀回 successor 的 release、readyz、0111、TW／US Journal 和失效 ID，並按原設定由 ExecutionStart 恢復連線及監控。D 工作庫須留到回讀成功。以主檔長度及兩個 volume 的可用 bytes 核算實體空間，另列 WAL 和 freelist。

`TW_SCREEN_TRANSACTION_MIB` 預設 64，只限制單鏈容量。若超額或 hash 錯誤，核對日誌、單一 revision 的 `octet_length(payload_json)` 與 `exceptions`；依實測調整容量或修正原因。到達 `attention_required` 後，下列指令重新排入原排程。需要暫停實刪及重編碼時，將正式設定檔的 `TW_SCREEN_RECLAMATION_ENABLED` 設為 `false`，經原 Launcher 載入相容 Backend。設回 `true` 即續跑。已提交的實刪無法由降版還原。

```powershell
.\.venv\Scripts\python.exe scripts/research-journal-maintenance.py retry --database data/open_market_intelligence.db --apply
```

Alembic 0107 對每個 immutable revision 建立可重建的排序、篩選、摘要投影。Journal writer 在同一 transaction 寫入 revision 與投影，舊 writer 會被 schema 拒絕。事件與股票分組先在投影上完成。完整 detail、paper replay 和摘要的 evidence hash 均沿用原 Journal。

0107 在單一 transaction 讀取並驗證既有 Journal revision，建立投影、索引與新 writer 的寫入限制。既有 payload bytes、雜湊和 immutable trigger 原樣保留，這項遷移不要求整庫備份。新 tombstone 僅保存前版連結與變動欄位。讀取時由直接前版重組，核對完整 payload hash 和 frozen evidence hash。已有退場收據或 compact marker 的資料庫需用相容 reader。

## 右側盤後預備的 active view

帶 `right_trend.version=tw.right_preparation.v1` 的日快照使用既有 F05 Writer／identity／revision。
新的完成交易日可使舊觀察提早退出 `latest_events=true` 的事件清單。到了下一個完整交易日收盤，
未升級、未採納且未受有效中線窗口保護的自動觀察，依上述 v2 政策退出所有當前清單。
事件折疊與一般退場保留原 revision；0112 回收無引用 TW 到期鏈後，明細與歷史依 ID 回應到期。
正式 `move_proposal` 的 AI_NOMINATION 或 USER_NOMINATION 保留原快照；只有明示工作分類
變更算採納。當日官方資料尚未到齊可能沒有當日卡片，不用舊資料補成「今日」。

篩選與排序由 Backend 在分頁之前執行；詳細條件見 [MultiStrategyScreening](MultiStrategyScreening.md)。
