# Operating Model

產品目標見 [Product Vision](ProductVision.md)，驗收見 [Quality Bar](QualityBar.md)。實作與最新已驗證狀態由[架構索引](../architecture/index.md)導航。

## 責任與邊界

| Owner | 責任 |
| --- | --- |
| Provider | 授權、來源 IO、正規化與原始回執。 |
| Canonical／資料交易 owner | 保存 observation、來源、時間及 lineage，負責 migration、持久化與回滾。 |
| Resolver／Control／Job | 選擇、fallback、freshness、lease、刷新與補件。明示 operation 交由原 owner 執行。 |
| Market／Research／AI／API | 市場規則、研究、證據限制及唯一 `omi.decision.v4` 出口。 |
| Account／Execution | Account 取券商庫存與對帳事實。Execution 擁有出場授權、送單、續掛、恢復及獨立 Journal。 |
| Frontend／MCP／桌面助理 | 傳達意圖、呈現正式投影與限制，沿既有操作和授權入口。 |

## 交易與研究

- 以實際台美股持倉為監控宇宙，包含手動成交，優先使用合格即時成交。只有已授權的出場規則可自動執行或按原規則跨日續掛。未授權部位只監控。新倉另需既有授權。部分成交和未知委託由原 Journal 對帳，未知禁止盲目重送。
- 台股沿既有一般掃描，美股只掃既有分類自選股。特殊固定觀察名單獨立管理，依有效名單逐交易日完整研究，保留缺件、無訊號、資格限制與反證。一般掃描的流動性或交易資格不取消固定報告義務。正式採用的研究功能正常啟用，保留使用者停用設定。
- AI 可按需查詢、刷新、補齊、掃描、研究及操作已授權管理入口。既有來源、權限、交易及 App-only 界線有效。非持倉可依用途接受合理延遲，例如 15–30 分鐘，並顯示證據時間與限制。

## 行情策略

| Policy | 證據要求 |
| --- | --- |
| `cache_only` | 純讀既有證據，無外部 IO、排程或寫入。 |
| `prefer_live` | 優先合格即時證據，標示 fallback、來源及時效。 |
| `require_live` | 未達 live 要求時明示未滿足及原因。 |
| `completed_session` | 依市場與 dataset 選取已完成交易時段的證據，另判定發布和資料終態。 |

Viewer、Research、Collector 各沿既有 lease、授權與資源 owner。明示刷新須取得來源可供的最新有效資料，歷史補齊須涵蓋正式研究實用視窗。兩者都經正式資料路徑與 consumer 讀回核對，保留未完成或不可取得的理由。[後端架構](../architecture/BackendArchitecture.md)

## 資料與工程

- Dataset lifecycle 依交易日、適用資格、發布窗及完成條件判定。Session、instrument status、freshness、item finalization、authority、release、reconciliation 各自保留。Provider、Dataset、Resolved Evidence、Capability、Account、Runtime 各自揭露狀態。Unknown 保持 unknown，No Quote、No Trade、Suspended 分開判讀。[市場時間契約](../architecture/MarketTemporalContract.md)
- 充分使用 API 批次、併發、分頁與既有授權容量。非強制容量、timeout、retry、cooldown 或停用限制須有官方契約、實測、業務或權限依據。批次保留完整範圍，可恢復工作由原 owner 接續同一身分。
- 正式主庫由 Launcher 的 PostgreSQL 發布身分決定，SQLite 用於開發與相容遷移，Execution Journal 獨立。工程驗證以受影響契約、正式資料與 consumer 證據為準。Source、Runtime、Live、Product 的結果各自核對。[驗證品質](QualityBar.md)
