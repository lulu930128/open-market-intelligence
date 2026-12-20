# OMI 專案分工與驗證產物

接手一項需求，先找出誰能判定這件事，再決定檔案位置。業務規則和狀態由原模組負責，入口處理參數，畫面呈現結果。現有公開入口、排程與資料位置都有使用者，搬動前先列出讀取端與回退方式。

## 修改放哪裡

| 需求 | 第一個檢查的位置 | 交付前要證明的事 |
| --- | --- | --- |
| 新資料來源、共用行情、時間或新鮮度 | `backend/app/market_data/`、原市場模組、`market_sessions/` | 保持既有來源優先序與時間語意。缺資料、停牌、無成交可分辨 |
| 掃股、研究與指標 | 市場模組與 `backend/app/research/` | 同一份證據可重播。研究結果不產生委託 |
| AI、API、MCP 與網站 | `backend/app/ai/`、`backend/app/routers/`、`agents/`、`frontend/src/` | 傳遞既有契約。讀取不會觸發補資料或寫入 |
| 資料表、歷史封存與排程 | `backend/alembic/`、`backend/app/db/`、`backend/app/jobs/` | 每個寫入點有明確負責者。驗證遷移時使用可拋棄的資料庫，跨不可逆版本要分開測試 |
| 交易執行、授權、Journal 與狀態觀測 | `execution/`、`execution_runtime/` | 交易與行情查詢權限分離。離線測試覆蓋拒絕與逾時，保留原有交易授權範圍 |
| 模擬與驗證工具 | 各模組的 `tests/`、`frontend/e2e/`、`scripts/validation/` | 測試有獨立輸出目錄。模擬通過只證明受測契約 |
| 操作入口與維運 | `scripts/`、`scripts/diagnostics/`、`Installer/` | 操作入口只協調已定義的指令，安裝、換版、重啟各有獨立驗收 |

完整目錄見[開發指南](../guides/development.md#repository-map)。跨模組前先核對[後端架構](BackendArchitecture.md)、[交易執行](LiveExecutionRuntime.md)及 `architecture/` 下的規則。架構檢查報錯時修正依賴方向，新增豁免須另有具體責任與退場條件。

## 唯讀診斷的範例

[台股報價診斷](../../scripts/diagnostics/quote_quality_tw_status.md)把工作切成三段。

1. `scripts/diagnostics/quote_quality_tw_status.py` 核對 Launcher 回傳的身分，啟動一次觀測程序，記錄前後身分與輸入摘要。
2. `execution_runtime/diagnostics/tw_quote_status.py` 僅接受預期的閘道 PID，固定讀取台股快取狀態。每筆快照經欄位篩選後輸出到標準輸出，完整取樣才回傳 `omi.tw.quote-status.v1` 收據。程序沒有自由指定操作、標的市場或重試的介面。
3. `scripts/diagnostics/quote_quality.py` 只分析檔案。身分改變、樣本不完整或逾時，留下已取得的資料供追查，不簽發本輪成功收據。

執行中的閘道不載入觀測工具。離線回歸使用模擬資料，正式觀測須獨立核對主機、授權與當下身分。

## 檔案如何保留

| 類型 | 儲存位置 | 生命週期 |
| --- | --- | --- |
| 程式碼、合成資料與可公開的固定測試輸入 | 原模組、`tests/fixtures/` | 版本控制，測試期間唯讀 |
| 測試資料庫、快取、建置、報告、影片、截圖、執行記錄 | `temp/run-<32 位十六進位識別碼>/` | 每輪獨立。程序結束後交給專案既有清理機制 |
| 必須長期保留的驗收資料 | 既有驗收位置。報價比較基準在 `data/verification/quote-quality/` | 自測試結果挑選，核對雜湊與讀取端，限制存取，保留來源日期 |
| 歷史資料封存的工作檔 | `data/market-history-staging/` | 封存程式自己建立、釋放每輪目錄。異常中斷由封存維運程序處理 |
| 正式資料庫、Journal、交易紀錄、備份與還原資料 | 原服務管理的位置 | 依服務的授權和保留規則處理，測試清理工具不接管 |
| 架構與長期決策 | `docs/architecture/`、`docs/product/`、`docs/guides/` | 記錄穩定契約、理由與操作方式。單次任務保留引用與驗收結論 |
| 跨版本事故與修復紀錄 | [工程事故目錄](../engineering/issues/) | 保留日期、當時觀測與驗收範圍。修復後將仍適用的規則寫回架構文件 |

根目錄保留專案入口、建置設定、授權、版本與貢獻說明。跨多次修復的問題可以從[盤中行情事件](../engineering/issues/TW_INTRADAY_QUOTE_INCIDENT_2026-10-12.md)接到[整合問題盤點](../engineering/issues/TW_INTEGRATION_ISSUES_2026-10-16.md)及[修復計畫](../engineering/issues/TW_INTEGRATION_G8_REPAIR_PLAN_2026-10-16.md)。接手時核對[現在的實作狀態](CurrentImplementationState.md)，再決定要重跑哪些驗證。

歷史收據內的路徑保留原貌。需要重播時先找原始輸入及摘要，將新結果寫到本輪目錄。停用舊路徑時先改寫入端，確認讀取端與排程，再搬移能完整辨識的項目。遇到無法讀取、連結到其他專案、仍在使用或無法確認責任的項目，保留原位與原因。

## 新增測試或檢查

- 從[安全驗證入口](../guides/development.md#safe-validation)啟動。PowerShell 使用 `Get-OmiTestRun`，Python 用 `tmp_path`、`TemporaryDirectory()` 或 `run_output(...)`，Node 使用 `testOutput(...)`。作業系統暫存變數由入口提供。
- Playwright 的新設定引用 `frontend/scripts/test-workspace.cjs`，呼叫 `playwrightPaths("daily-chart")`。代號限小寫英數與連字號，各套件分開。畫面證據使用 `test.info().outputPath(...)`。每次預覽建置在自己的 `preview/` 工作副本執行。
- 會自行清空目錄的工具只取得專屬子目錄。不得把專案、整輪目錄或既有證據傳給這些工具。Windows 子程序使用最少必要的環境變數，保留已展開的 `SystemDrive` 與 `ProgramData`。
- [路徑檢查](../../scripts/check-test-output.py)攔截已知舊目錄字串與未採用共用輸出的 Playwright 設定。動態路徑仍須使用各語言的範圍檢查，並用負向測試驗證越界、連結及既有目錄。
- 交付分列原始碼驗證、實際載入版本、真實服務與使用者操作結果。只執行過離線測試時，明確寫出尚未驗證的部分。
