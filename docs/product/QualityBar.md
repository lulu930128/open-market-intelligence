# Quality Bar

品質以正式 Consumer／交易路徑達成使用者需求為準，不以單次 API、局部 Job 或測試綠燈代替。

## 功能品質

- **交易保護**：全部實際持倉納入監控；已授權出場規則依合格即時成交執行。部分成交、跨日、斷線、重啟及對帳可恢復；未知委託不盲重送，不能保護時可觀察。保護數量依券商與原 Journal 真實狀態。
- **行情／MCP**：正常交易時明示刷新須取得來源可提供的最新有效資料，經 Canonical 與正式 Consumer 讀回；歷史補齊涵蓋研究所需日期及指標視窗。休市、來源延遲、不可取得或未完成須說明，不把 stale 冒充 live。
- **研究**：一般掃描完成指定市場／自選範圍；固定股逐交易日完整分析，保留 NO_SETUP、缺資料及失效理由。資料不足由既有補齊流程接續；不能將任意批次上限當作完整工作。
- **跨市場**：FX／Crypto／商品按需取得關鍵日 K；日韓主要指數可提供來源能力內的最新行情及分析。
- **操作**：UI／MCP 可掃描、可反覆使用、狀態可見；研究與交易事實分離。

## 資料及架構不變量

- Canonical observation 保留來源、event／received time、session、freshness、finalization、authority、release、reconciliation 與限制；Resolver 說明選擇及 fallback。Unknown != 0；No Quote、No Trade、Suspended 各異；Provider failure != Dataset failure；partial Account 不等於空持倉。
- Provider 不偽裝其他來源；Consumer 不重算市場語意、估值、決策或交易。純讀不隱性執行外部 IO 或寫入；refresh 由明確 command／owner 執行。
- 資料不可靜默遺失；交易、migration、commit／rollback 與 idempotency 由原 owner 負責；主庫與獨立 Execution Journal 均須保留可追溯性。
- 廣告支援的 capability 必須有正式 schema、projection 與可用路徑；refreshable 必須真的可補齊。未支援如實標示。

## 資源與驗證

- 充分利用來源 API 的批次、分頁、併發及授權容量；限制須有官方契約、實測、業務需求或權限依據。可恢復工作保留原身分與進度，完整完成所需範圍或提出明確終態。
- 依變更與風險選最小充分驗證：文件讀回及 diff；局部邏輯、契約及回歸採 targeted tests；資料、交易、排程及 MCP 優先正式路徑、資料與回報證據；跨架構邊界驗證受影響 invariant。
- 不把全量 pytest、全量 E2E、重啟或全量刷新列為例行開發／換版 Gate。只有具體理由才擴大測試；保留能防止實際 regression 的測試，不以數量為成果。
- Source、Runtime adoption、Live、Product acceptance 分開判定。沒有證據就標未驗證；局部 PASS 不代表原始問題解決。
