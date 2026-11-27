> 2026-11-17：本文件的一般 append-only 刪除政策仍適用現行研究。使用者另外授權刪除被新版取代的舊 TW selector 研究鏈；該限定範圍由 Alembic 0102 精確清除，見 [退役匹配與保護範圍](MultiStrategyScreening.md#已授權舊研究清除與部署邊界)。不放寬日常 Journal API 的 immutable 規則，也不刪除 execution 資料。

# MCP 研究管理與人工執行

2026-11-06 current source：`ProposalVersion.workflow_origin` 為目前工作分類；缺省沿原 frozen nomination evidence 解析。移動只追加版本，不重寫原 evidence/hash。AI API 範圍為 AI_NOMINATION／OMI_SCREEN，台美共用。修訂可調策略與成本，反向 thesis 以新 proposal／新 initial risk 接替舊 proposal；舊歷史仍可查閱。

只有 AI_NOMINATION 可建立 research-linked manual_stage；盤後自動先轉分類。Stage 保留 creation/revision/original origin，使用者確認送出時再核對 current classification。AI 可修改未送 stage，不能呼叫 execution mutation。研究刪除不撤券商單，也不改已生效出場規則。

MCP model 使用固定 `/ai` routes；正式 submit/cancel/protection 透過標準 `_meta.ui.visibility=["app"]` 供 MCP frontend。Host tool visibility 是協定分工，不能說成對任意持有本機權限程序的 OS 隔離。API／Native 不新增第二次人工審批。

人工直接送單不等待研究 eligibility、掃描條件或 AI verdict。Frontend 可調每單 price/quantity/protection，Backend 轉給既有 Native owner，不持有 SDK 或第二份交易帳本。Legacy conditional promotion 保留原 API；新 MCP 使用 stage 路線，避免 TP2 被丟棄。

以下為原研究生命週期說明；現行 MCP 工作分類與人工執行以以上 source 契約為準。

# 研究提案的清單生命週期

2026-11-14 source：台股 [三類篩選](MultiStrategyScreening.md) 使用同一 Journal，`tw.research.observation.v2` 可保存方向未明事件。分類篩選在分頁前執行；每個交易日保留獨立凍結觀察並以 event ID 關聯，不能當成獨立事件績效樣本。詳細分析的 `watching`（尚無結構／R 不足）不是 `rejected`，不觸發翌日清理；整理事件失效或到期仍保留當日證據。新三類完整方案繼續遵守 PROGRAM_NOMINATION 的既有清理政策，且同一事件／參數版去重不因新一日觀察而重建已刪除方案。

台股與美股共用 `trade_journal` 作為 proposal version 的唯一保存 owner。清理候選清單不覆寫或刪除歷史證據，也不取消已採用到 Candidate 的條件候選。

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
AI `/ai` 清單預設 summary，以避免每頁重送所有 frozen snapshot；MCP 僅轉送投影選項。
既有完整清單仍可明確指定 `view=full`，一般 HTTP 清單缺省維持 full；
單筆 detail／revisions／mutation receipt 形狀與 evidence bytes 不變。台美股共用同一投影。

`ProposalVersion.deleted_at` 為 additive optional field，未刪除版本省略此欄位，既有 payload hash 與研究來源不變。沿用既有 Journal table，不新增 migration、不放寬 UPDATE／DELETE trigger。現行列表和提案讀取不向 consumer 輸出 tombstone；DELETE 使用專用 receipt contract。

發布時先載入支援 deleted_at 的 backend，再開放 UI 刪除。首筆刪除寫入後，不得直接回退到無法解析該欄位的舊 backend；如需回退，須保留此 reader／terminal visibility 能力，不改寫已保存的歷史。

研究頁的美股自選股面板顯示 backend-owned 排程與同一工作進度，明確 POST 可啟動掃描與補值；GET 輪詢不做補值。提案旁提供明確刪除確認，成功才更新清單，失敗／未知先重新讀取，不自動重送。清單／監控等 GET 不寫入或觸發 scan。

## 台美股自動研究的保留期限

使用者於 2026-11-13 確認以下清理政策，由 `research.proposal_retention` 擁有，2026-11-14 擴充到美股相同工作分類：

- `OMI_SCREEN` 的 `research.observation.v1`：只有其對應詳細分析 Job 已完成，且 domain 為 `rejected`，才從駁回完成時間計算下一次交易日開盤到期。Job error、data_blocked、尚未分析及來源不一致均保留。完成時間而非 evidence basis 或 enqueue 時間作為基準。
- `PROGRAM_NOMINATION`：以原提名建立時間為準，完整保留往後兩個交易日，第三個交易日開盤到期。週五盤後產生、週一週二開市時，週三開盤移除。建立於盤前則當天尚未到來的開盤可作第一個完整交易日；開盤當下或盤中建立，從下一個開盤起算。
- 具有 v2 `strategy.management` 的台股分類方案例外：保留到原始 frozen calendar 最後觀察日之後的下一個已驗證開盤，政策為 `tw.research.program.observation_window.v2`。到期只影響清單可見性，不代表退出成交；AI 保留及手動刪除規則相同。未知 calendar 不刪。舊 v1 完整保留原兩日政策。
- 工作分類移至 `AI_NOMINATION` 即不受這兩條自動清理政策影響；沿用 move API 和兩種候選詳情的「移至 AI 提名」。工作分類移動不改寫策略、evidence/hash 或交易資格。

日期與開盤時間取自各市場 trading calendar owner，台股為台北 09:00，美股為紐約 09:30（含 DST），採 verified year／假日／臨時休市／補交易日；不以單純 weekday 猜測未知年度。掃描時計算有效期限，日曆不明時保留並記錄 blocked。往後開盤計算有 62 個曆日上限，不發出 provider IO。

`jobs.research_retention` 掛在正式 OwnedScheduler，每分鐘整分執行（含 09:00），開盤前不刪；主程式當時離線，恢復後在後續分鐘補處理已到期項目。清理與 provider JobService 佇列分離，每輪最多檢查 500 筆／10 秒，keyset cursor 避免刪除造成 offset 跳項，待辦在後續輪次接續。整個 Scheduler 關閉時不執行。

每筆 mutation 重新讀 current head、分類與證據來源，沿既有 revision/supersedes CAS 和 transaction 追加 tombstone；手動移動或刪除先完成時，不用舊 intent 覆蓋新 head。既有 history／evidence、JobRun、行情與交易帳務不刪除；刪除原因保存政策版本與實際到期日，重跑不重複新增 tombstone。GET 不作清理。

`GET /api/research/trade-proposals/retention-status` 只讀目前程序內最後一輪狀態、時間、檢查／刪除／blocked／conflict／error 數與耗時；不查 DB、不觸發維護，也不宣稱未來開盤已驗收。剛重啟尚未執行時明示 `not_started`。

## 右側盤後預備的 active view

帶 `right_trend.version=tw.right_preparation.v1` 的日快照使用既有 F05 Writer／identity／revision。
新完成交易日的未採納觀察只退出 `latest_events=true` 清單；不是物理刪除，也不由既有
rejection retention 產生 tombstone。一般 history／detail API 與 frozen hash 保留。
正式 `move_proposal` 的 AI_NOMINATION 或 USER_NOMINATION 保留原快照；只有明示工作分類
變更算採納。當日官方資料尚未到齊可能沒有當日卡片，不用舊資料補成「今日」。

篩選與排序由 Backend 在分頁之前執行；詳細條件見 [MultiStrategyScreening](MultiStrategyScreening.md)。
