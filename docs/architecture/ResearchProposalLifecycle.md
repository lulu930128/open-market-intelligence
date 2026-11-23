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

`ProposalVersion.deleted_at` 為 additive optional field，未刪除版本省略此欄位，既有 payload hash 與研究來源不變。Journal 維持 append-only；0107 的實體格式與換版條件見下節。現行列表和提案讀取不向 consumer 輸出 tombstone；DELETE 使用專用 receipt contract。

發布時先載入支援 deleted_at 的 backend，再開放 UI 刪除。首筆刪除寫入後，不得直接回退到無法解析該欄位的舊 backend；如需回退，須保留此 reader／terminal visibility 能力，不改寫已保存的歷史。

研究頁的美股自選股面板顯示 backend-owned 排程與同一工作進度，明確 POST 可啟動掃描與補值；GET 輪詢不做補值。提案旁提供明確刪除確認，成功才更新清單，失敗／未知先重新讀取，不自動重送。清單／監控等 GET 不寫入或觸發 scan。

## 台美股自動研究的保留期限

2026-11-21 修訂。政策由 `research.proposal_retention` 判定，`jobs.research_retention` 是唯一的自動清理 owner。

- 原始提名快照證實為盤後自動 `OMI_SCREEN`，且目前仍在該分類時，以原始寫入後第一個完整交易時段的收盤為退場時間。台股使用台北交易日，美股使用紐約交易日和實際提早收盤時間。週五盤後產生的觀察若週一開市，週一收盤退場。週一休市則順延。重跑舊 basis 產生的新研究自實際提出後開始計時。
- `{market}.research.screen.next_complete_close.v2` 取代依 rejected Job 翌日開盤刪除的舊規則。未分析、watching、data_blocked、rejected 都適用相同清單期限。退場收據連到當時的 revision；單筆、歷史及既有分析輸入仍可依 ID 讀取。退場前的 knowledge time 保有原清單。右側快照的每日事件投影可更早隱藏舊訊號。
- 具有相符來源 ID 與 evidence hash 的後續升級方案、已被 Candidate 或 manual stage 採納的來源、AI 與人工提名保留。清單讀回也承認退場後才完成的採納。獨立 OMI_SCREEN 中線研究在原凍結窗口內保留。無法證實自動來源、凍結窗口或交易日時，保留並回報 blocked。
- 一般 `PROGRAM_NOMINATION` 以原始提名後的第三個已驗證開盤到期。具有 v2 management 的方案沿用最後觀察日後第一個已驗證開盤。這兩條規則仍由原 Journal 追加 terminal revision，清單、410、歷史 knowledge time 與重送語意相同。
- OwnedScheduler 每分鐘執行。每次先保留 SQLite writer，在同一短交易內核對 current head、採納與 calendar，提交退場或刪除及下一個 creation ID。每批最多取 50 個，預設每輪 10 秒；每個已取回的非空批次至少檢查一筆。超時後下個整分從已提交的 checkpoint 繼續。掃到底回到起點，之後能重查新進資料及先前 blocked 項。
- GET 只讀。`retention-status` 分列 examined、retired、deleted、blocked、errors 和秒數。清單用 `as_of` 固定知識時間，歷史明細獨立於清單 visibility receipt。

### Journal 實體格式與換版

Alembic 0107 對每個 immutable revision 建立可重建的排序、篩選、摘要投影。Journal writer 在同一 transaction 寫入 revision 與投影，舊 writer 會被 schema 拒絕。事件與股票分組先在投影上完成。完整 detail、paper replay 和摘要的 evidence hash 均沿用原 Journal。

0107 在單一 transaction 讀取並驗證既有 Journal revision，建立投影、索引與新 writer 的寫入限制。既有 payload bytes、雜湊和 immutable trigger 原樣保留，這項遷移不要求整庫備份。新 tombstone 僅保存前版連結與變動欄位。讀取時由直接前版重組，核對完整 payload hash 和 frozen evidence hash。已有退場收據或 compact marker 的資料庫需用相容 reader。

## 右側盤後預備的 active view

帶 `right_trend.version=tw.right_preparation.v1` 的日快照使用既有 F05 Writer／identity／revision。
新的完成交易日可使舊觀察提早退出 `latest_events=true` 的事件清單。到了下一個完整交易日收盤，
未升級、未採納且未受有效中線窗口保護的自動觀察，依上述 v2 政策退出所有當前清單。
兩種退場均保留原 revision、frozen hash，以及可依 creation ID 獨立讀取的明細與歷史。
正式 `move_proposal` 的 AI_NOMINATION 或 USER_NOMINATION 保留原快照；只有明示工作分類
變更算採納。當日官方資料尚未到齊可能沒有當日卡片，不用舊資料補成「今日」。

篩選與排序由 Backend 在分頁之前執行；詳細條件見 [MultiStrategyScreening](MultiStrategyScreening.md)。
