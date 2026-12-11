# 原生 KGI headless 操作

2026-11-06 MCP 接線：使用者可在 AI 提名建立待送單，再從 MCP 前端送出；盤後自動須先轉 AI 提名。`desk-submit` 沿原 Native session 一次派送，`desk-cancel` 精確撤單，`desk-protection` 修改該單出場規則。每單停損、多段停利與比例可調；出場依實際成交量、本機行情與限價 ROD 執行，並非券商原生託管。此舊版使用同一登入。2026-12-11 常駐 Source 預設由 TW、US 獨立登入及恢復規則，明確 US=false override 與 simulation 保留。完整採用證據見 [MCP 接線進度](../docs/exec-plans/active/mcp-research-execution-20261106/Progress.md)。

## 分市程序切換

2026-12-11 常駐 Source。正式採用要另驗 Launcher、gateway 及各市場實際載入版本。[本次隔離證據與來源](../docs/exec-plans/active/native-market-processes-20261211/Evidence.md)。

- Launcher 和 launch supervisor 繼續持有原控制鏈與全域防雙開。原 public pipe 的 PID 指 gateway。gateway 不登入、不持有交易帳本寫者，分派執行緒不共用 SDK 操作鎖。市場子程序先加入 Windows Job Object 並核對父 PID、來源指紋，才取得該市 lease、重播及依需求登入。每個市場保留自己的 SDK session、回調、行情訂閱、優先停損、對帳與 foreground admission。SDK 本身的 login、帳戶清單與事件介面仍各自初始化。TW 只選證券帳戶，US 只綁複委託。維護用前景 stdin 與 probe 限 TW。US 操作走常駐 control。
- 正式台股沿用 production.sqlite，美股沿用 production.us.sqlite，台股模擬沿用 simulation.sqlite。沒有遷移或合併。US disabled 不啟動美股子程序。台北日與 US UTC 送單日分開，紐約時窗依當地時區。視窗沒有交易日曆保證。US 庫存經 US readback 讀 StockPositionReport，保留未驗完整性與數量語意。原 inventory-snapshot/refresh 是台股 Portfolio 契約。
- 使用 `python -B -m execution_runtime.control status` 讀 gateway，附 `--market TW` 或 `--market US` 讀該市場。頂層保留 TW 欄位，connection.us 來自 US。分市查 markets 下的 pid、process_generation、loaded_source、source_matches、connection.actual/ready、admission、日期、最後錯誤。狀態查詢只讀快照，心跳超過五秒明示未驗。launcher READY 表示至少一市已具對應連線日期，另一市可等待或受阻。等待視窗可以沒有 SDK。reconnect 只向指定市場提出恢復需求，未指定預設 TW。stop 停整組。
- 已知市場要帶 scope。只有未帶市場的舊 ID 才唯讀查找唯一 Journal 身分，查不到、衝突或無法核對都不得換市嘗試。readback 預設 TW，美股用 `readback --market US`。失去回應要查原身分，保留 UNKNOWN、ACK_ONLY 與原 claim。查狀態不登入。
- 換版前保存原 PID、版本、兩份 Journal 身分及前綴、未結單、各計畫／策略實際效果與授權。若當天不能交易且既有授權可能自然執行，先保持停止，等能符合條件再啟動。不可用 global false 推論全部停用。
- 用 `scripts/omi-execution-control.ps1 -Action Stop -RequestId <UUID>`，以 Status 核對 STOPPED、原程序退出和 lease 釋放。結果未知查原收據。Backend 與 Web 依原更新 owner 一起採用分市 consumer，避免舊 Backend 在換版期間發出不含市場的命令。以同一腳本的 Start 和新操作 UUID 啟用。查原 control、逐市來源、登入狀態、帳戶綁定、舊未決及授權。沒有訂單驗收需求，不以測試單驗證。
- 正常 Stop 允許已在途操作完成。卡住的 SDK 仍可停留 STOPPING，不能推定退出。若 logout 已回錯且 lifecycle 已結束，記錄失敗的市場、代次和退出結果，保留 MARKET_SHUTDOWN_UNVERIFIED。原 reconcile-stopped 僅在同代身分、實際退出與 lease 核對通過後釐清程序狀態，保留 logout_verified=false。先查原券商會話與未決，再決定何時明確啟動。監督者消失會收回所屬程序，不能據此認定正常登出。不得手刪鎖或強制重登。
- 回退也先正常 Stop 並核對所有 PID 和 lease。校對本輪 Manifest 的 postimage，再於隔離副本反套 Task.patch 比對前像。保留其他 WIP，按原流程同步回復 Native、Backend、Web。新事實只能交給能讀取同一 Journal 的版本，須保留 ROD 跨日及 Common 訊號相容驗證器。不能以回復舊 DB、刪除歷史或補假終態解除未決。若回退後無法核對，保持停止。

## 自動恢復與錯誤判讀

原 Launcher 啟用交易服務後，Native 在連線維持視窗內，於斷線 callback 或 health read 確認 transport failure 時，由同一 Runtime worker 恢復。SDK 登入前連線失敗／逾時且舊物件已清理時，status 顯示 `BACKOFF`、`KGI_CONNECT_FAILED`／`KGI_CONNECT_TIMEOUT` 與 `retry_at`；沿用既有 5 秒基準、jitter 及 300 秒上限，Stop 會停止後續嘗試。狀態 GET 不觸發登入。

`KGI_LOGIN_REJECTED`、未能分類的 `KGI_LOGIN_INCOMPLETE`、constructor outcome unknown 或 cleanup unverified 仍需人工介入。`KGI_LOGIN_RESPONSE_UNKNOWN` 依本次明確授權新增下述一次有界恢復，不當成一般 transport failure。SDK 欄位不符合已驗證型別時保守停止。重連成功不代表未知訂單失敗；仍需沿原 request／intent 查單，禁止重送。

### Unknown 登入的一次有界恢復

僅 partial facade 的精確 `FIsConnected is True / FIsLogon is None` 可進入此流程。原 factory 先呼叫 `close_api`／SDK 完整 `_logout`，確認無例外、facade 已移除 `_ObjOrder`／`_Q`，且保留的原 TradeCom `FIsConnected is False`，再核對原 native lease 有效。任一項未確認即 `KGI_SESSION_CLOSE_UNVERIFIED`／BLOCKED，不登入第二次。

驗證成功後以獨立 typed `SessionRecoveryRequired` 交原 worker，`actual=BACKOFF / last_error=KGI_LOGIN_RESPONSE_UNKNOWN`，預設 5 秒後在交易視窗內再呼叫一次 factory。使用相同 operation／SDK lane，不新增 Owner、factory、程序或排程。每個 Native Owner lifetime 最多一個 Unknown 恢復額度；視窗切換及成功連線都不重置額度，不能以自動重開程序重新取得額度。前景單次 prepare 沒有 managed worker 時會保留明確錯誤，不自行建立重試迴圈。

第二次仍 unknown、auth rejected、constructor outcome unknown、cleanup 不明或其他登入失敗都立即 BLOCKED，清除 retry_at。登入返回後必須完成原 reconcile/readback；UNAVAILABLE 回 `KGI_RECOVERY_READBACK_UNVERIFIED`／BLOCKED，不再登入。完成的 PARTIAL readback 保留 PARTIAL 與原 diagnostics／history 限制；只稱連線恢復，不表示 UNKNOWN 訂單已結案。

唯讀 `connection.login_recovery` 顯示 `retry_limit=1`、`retry_attempts=0/1`、`state=RETRY_PENDING/RETRYING/RECOVERED/BLOCKED`、`budget_scope=NATIVE_OWNER_LIFETIME` 與 `initial_cleanup_verified`。retry_attempts 計算 Runtime 恢復啟動嘗試，owner 檢查失敗可能在實際 SDK login 前停止；SDK 次數由 Fake fixture 另行核對。initial_cleanup_verified 只證明第一次清理，後續 cleanup 失敗仍以 last_error／error_code 明示。Stop 或視窗外不發動待重試的登入；status GET 不登入。

## 交易視窗連線維持（Source／Fake，尚未部署）

常駐 `start_managed()` 使用以下半開視窗，含起點、不含終點；每市在自己視窗內維持自己的 Native session。前景明確 `--connect` 與人工操作仍保留原語意，排程不作送單 admission 或交易日判斷。

| 市場 | 連線維持視窗 | 台北時間 |
|---|---|---|
| TW | `Asia/Taipei` 08:25 ≤ 時間 < 14:35（涵蓋盤後零股與讀回） | 同左 |
| US | `America/New_York` 09:20 ≤ 時間 < 16:05 | 夏令 21:20～翌日 04:05；冬令 22:20～翌日 05:05 |

**行事曆限制：目前只有各市場當地週一至週五的 best-effort 排程。假日、臨時休市與提前收盤未支援，不能保證只在正式交易日連線。** 不從 Backend 讀取或複製市場行事曆；status 的 `schedule.markets.<market>.calendar_status=WEEKDAYS_ONLY_HOLIDAYS_EARLY_CLOSE_UNSUPPORTED`、`trading_day_confirmed=null` 明示尚未獲交易日確認，週末也只表示排程不啟用，不作休市證明。US 視窗 identity 使用紐約日期，台北換日不另啟 Session。兩個 Python 環境均須能解析 ZoneInfo／tzdata；缺少時直接失敗，不猜固定 US offset。

視窗外不自動登入、重試或做 lifecycle broker health read；已 ONLINE 的 Session 可保持，斷線顯示 `WAITING_WINDOW`，不強制登出。`desired=ONLINE` 仍表示操作者已啟用維持連線，實際需求看 `schedule.required_online`。盤外／週末冷啟的 startup receipt 回 `WAITING_WINDOW / service_ready=true / broker_ready=false / code=WAITING_FOR_TRADING_WINDOW`，表示「服務已啟動、等待交易視窗」；background Launcher 立即回 exit 0，不等待 30 秒，也不宣稱券商 ONLINE。進窗後由同一 worker 連線，receipt 隨狀態變化更新 READY、RECOVERING／BACKOFF 或 BLOCKED；不因 health age 每次輪詢重寫。明確 Stop 的 durable OFFLINE 收據優先，後續監控不得覆蓋它，之後的視窗不自行啟動。

BLOCKED 在新的市場視窗至多重評估一次，沿用原 operation／SDK lane 與 process lease。只有確切 `FIsConnected is True` **且** `FIsLogon is True`、介面不完整且 facade cleanup 成功返回的 `KGI_LOGIN_INCOMPLETE`，才取得下一視窗重新嘗試的權限；已採用 Session 的明確 session-state 中斷也須先驗 owner 再成功關閉。`True/None` 的額度只由上節受限恢復授予，不因隔日解除；恢復失敗後的新視窗只顯示 STILL_BLOCKED，不再次登入。credential rejection、constructor unknown、malformed flags、Journal/schema failure、owner invalid 或 cleanup unverified 均維持 BLOCKED。`blocked_reassessment` 記錄視窗、`RETRY_ALLOWED/STILL_BLOCKED` 與原因；它不是 ready 證明。

夜間監控不呼叫 `ensure_us_execution`、不改 US enable 設定或 strategy effects。US 帳戶未綁定時，仍為 `live_execution=NOT_BOUND / account_bound=false / ready=false`；TW 或 shared Session ONLINE 不能當 US ready。本次不修改訂單、Journal schema、持倉或策略語意；重連保留既有 reconcile 與 UNKNOWN 不重送規則，既有已明確啟用的策略仍由原 owner 管理。

本版只做 Source／Fake SDK 驗證，未呼叫正式券商、未重啟或登入。精準差異、驗證與後續採用 gate 見 [交接紀錄](../docs/exec-plans/completed/kgi-connection-windows-20261110/Progress.md)。

## 美股手動正式送單（2026-11-06）

`us-order` 會透過現有 production session 直接送單，自動選取複委託帳戶；不必先跑 `us-probe` 或修改 `.env`。使用者的明確命令沿原 Runtime review／claim 寫入後只送一次，沒有額外審批步驟。以下命令僅由使用者自行執行；更換 request ID 代表新的一筆委託。

```powershell
Set-Location -LiteralPath 'C:\project\Open Market Intelligence'
$requestId = 'tsm-manual-20261106-001'
.\.venv-kgi\Scripts\python.exe -B -m execution_runtime.control us-order --request-id $requestId --symbol TSM --action Buy --quantity 1 --price 1 --settlement TWD
.\.venv-kgi\Scripts\python.exe -B -m execution_runtime.control us-status --request-id $requestId
```

以上為 TSM 1 股、USD 1 限價、台幣交割。外幣交割使用 MUT。`us-status` 不加 request ID 只綁定／查詢同一帳戶狀態，不送單；`us-cancel --request-id <原 request ID>` 對該筆執行精確撤單。

回應的 `submission_status=RETURNED` 是 SDK 返回，是否委託成功看 `broker.operations`／`broker.broker_status`／`status_code`，不是成交保證。逾時或 UNKNOWN 保留原 request ID 查詢；相同 request ID 重複呼叫不會重送。成交明細的未驗證部分保留未知，不影響手動委託交給券商受理。完整採用與測試紀錄見 [ManualProduction.md](../docs/exec-plans/active/kgi-us-execution-20261105/ManualProduction.md)。

## 歷史唯讀 checkpoint（2026-11-05，送單限制已由上節取代）

新 `us-probe` 是明確操作，透過 US 程序在自己的登入綁定複委託帳戶，讀取單一商品與委託／成交報表的成功狀態及列數。只輸出帳戶 alias 與白名單商品欄位，不輸出帳號、姓名或交易明細。

```powershell
.\.venv-kgi\Scripts\python.exe -B -m execution_runtime.control us-probe --symbol TSM
```

此入口不接受價格、數量、方向或 command payload，不呼叫 create_order／cancel_order，不保存草稿或修改 Journal，也不開第二個登入。probe-only binding 不啟用 US operational context，因此不改變原 TW 換日恢復政策；既有正式美股 effect gate 仍封鎖。未載入此版本的 Native 須先經原 Launcher 正常 stop/start 採用，不繞過 session lease。

2026-11-05 23:55（Asia/Taipei）已在 production 完成一次 TSM 唯讀驗證：商品 USD／board lot 1、兩份報表均 AVAILABLE，後續 TW 查詢與同一 session 保持正常。未建立委託。Native status 中 US operational `account_bound=false / US_DISABLED` 與獨立 probe 成功不矛盾：probe 沒有啟用正式 US execution context。完整紀錄見 [美股唯讀驗收](../docs/exec-plans/active/kgi-us-execution-20261105/ReadonlyAcceptance.md)。

## MCP 503 與控制命令逾時

先分別讀 Launcher 的 `ExecutionStatus` 和 Native 的 `control status`。`STOPPED / keep_online=false` 表示交易服務未啟用；Native 的 `FileNotFoundError / EXECUTOR_UNAVAILABLE` 只表示本機 pipe 不可達，不能單靠它判定券商網路原因。舊 startup JSON 的 READY 不代表程序仍存在。已載入 execution component 的 Launcher 可沿既有啟用入口操作；只有 loaded-source 不符時才安排正常採用，不預設重啟全部服務。

送出命令後的 timeout／EOF／無法解析回應維持 `EXECUTOR_RESPONSE_UNKNOWN`；client 退出不取消 Native 正在執行的命令。Backend 對已 claim 的 staged 操作保留 `SUBMISSION_UNKNOWN` 與原身份，不自動重送。只有明確收到 Native rejection code 才當已知拒絕；舊 controller 僅回 `error_type=ExecutionRejected` 而沒有 code 時，同樣按未知結果處理。這些分類是 Source 修正，正式 Backend／MCP 採用須另核對。

Native 發布收據遇到 `ReplaceFileW` 的 32／1175 時，原發布點會有界重試最多 0.5 秒；這是收據 IO 重試，不是交易重送。持續失敗、ACL 拒絕或部分移動仍回報錯誤，不手動刪除 receipt／lease 來繞過。隔離測試已重現 1175 導致 Native 退出，正式歷史故障仍沒有同一例外的證據。

2026-11-05 本輪唯讀 Status 已確認現有 Launcher 載入 execution component，當時為 `STOPPED / keep_online=false`；MCP HTTP 的 loaded build 與磁碟版本不同。因此後續採用先核對各 component 的 source，不直接照下方舊 checkpoint 一律重開 Launcher。實作、測試與後續正式啟用條件見 [本輪驗收](../docs/exec-plans/active/execution-always-online-20261105/PersistentRuntimeAcceptance.md)。

## 常駐部署的新入口（Source／隔離，尚未正式採用）

先由 Reviewer 核對 [部署驗收](../docs/exec-plans/active/execution-always-online-20261105/DeploymentAcceptance.md)，在本機原桌面 tray 正常 Exit，再經原桌面捷徑重開 Launcher，載入新的 execution component。舊 Launcher 不會熱載入；不可用 NORMAL 短命令重建 Launcher／Native 樹。以下是後續 Reviewer 核准的操作入口，本 job 未執行：

```powershell
.\scripts\omi-execution-control.ps1 -Action Status
.\scripts\omi-execution-control.ps1 -Action Start -RequestId <新的UUID>
.\scripts\omi-execution-control.ps1 -Action Status
.\scripts\omi-execution-control.ps1 -Action Stop -RequestId <新的UUID>
```

也可用原 tray 的「交易服務（維持連線）」選單。Start 是明確連線意圖，只由持續存在的 Launcher 建立唯一 supervisor；短 client 結束不結束服務。持續意圖保存在原 Launcher per-repo control directory 的 `settings/execution-preference.json`（非秘密、非交易 store）。未明確啟用時預設不登入；啟用後，下次正常 Launcher startup 自動採用一次。Stop 先保存 OFFLINE，重開也不會復活。不要把 STARTING／STOPPING 當完成，不自動重送 Start；用同 owner／startup id 的新 Status 追蹤。

Launcher Status 的 RUNNING 是 fresh heartbeat 與 retained OS lineage，不是券商 ONLINE。仍用原 `execution_runtime.control status` 驗 broker connection、loaded_source、trade_date、ready／busy 等獨立 axes。正常 Launcher Exit 必須先確認 Native/supervisor 退出，會保留 keep_online 供下次正常啟動；明確停用才清除它。換版前先 Stop 並確認 STOPPED／keep_online=false；未知狀態不 force-kill、不刪 lease、不自行改 receipt。

以下舊 `launch --background` 是歷史直接啟動入口，不能用作受短命令 Job 管理環境中的正式常駐部署；本節的 Launcher-owned 入口取代該部署方式。原 foreground/probe、Native 控制與 Journal 語意保留。首次正式採用、登入、OS cold-login 與長時間觀察皆仍待 Reviewer；本輪只用 Fake SDK／臨時 state 與隔離 OS 程序驗證。

## 2026-11-05 Source 交接入口

本版只完成 Source/Fake；下列正式命令**本 job 未執行**。Reviewer 應先核對 [Acceptance](../docs/exec-plans/active/execution-always-online-20261105/Acceptance.md)、task-only patch/hash 與已授權的部署範圍。以下舊 checkpoint 的正式登入結果不代表本版 loaded source 已驗收。

經獨立 review 與後續授權後，在 repo root 用既有設定啟動：

```powershell
.\.venv\Scripts\python.exe -B -m execution_runtime.launch --connect --background
.\.venv-kgi\Scripts\python.exe -B -m execution_runtime.control status
```

不要加入 `--enable-strategy-effects`。背景 launch 是唯一 supervisor；回 READY 需本次 identity 的 receipt。STARTING／RECOVERING 表示尚未就緒，不重複 launch。`loaded_source`、pid、interpreter、root、environment、connection axes 和正式唯讀結果必須分別核對；檔案快照與 source 測試不是 live health。

正常停用，含 Native pipe 不存在的 backoff：

```powershell
.\.venv\Scripts\python.exe -B -m execution_runtime.launch --stop
```

這個入口不讀帳密、不登入。只有 exact supervisor/request ACK 才是接受 OFFLINE；STOPPING 不是完成。檢查 `supervisor-status.json` 的同一 startup_id/stop_request_id，須 STOPPED、owner_released=true，並另核對 supervisor／Native process 已退出。無 ACK／owner 不符／SDK hang 維持 UNKNOWN/BLOCKED，不 force-kill、不刪 lease、不另啟第二個 owner。Native 活著時原 `execution_runtime.control stop` 仍可正常停用；durable OPERATOR_STOP 即使接著 child crash 也不會被 supervisor 復活。

Supervisor 異常退出時，保留最後心跳和失敗收據。新收據保留 Launcher 身分、失敗位置、例外類型和 OS 錯誤碼。若 Native 尚在，由操作者先核對最後心跳中的 Native 世代和本機 pipe server PID，再沿原 Native Stop 等待正常結束。待 Native 原 startup 出現 `STOPPED / OPERATOR_STOP / owner_released=true`，以原 Launcher PID、建立時間的十進位 FILETIME、及其唯讀 ExecutionStatus 所報 startup ID 執行：

```powershell
.\.venv\Scripts\python.exe -B -m execution_runtime.launch --reconcile-stopped --owner-pid <launcher-pid> --owner-created <launcher-filetime> --startup-id <supervisor-startup-id>
```

這個入口持有兩個既有 OS lease 至收據提交，驗證原 Launcher 與最後心跳相符、失敗世代與 Native 的正常退出收據相符，並核對 Supervisor、shim、Native 都已退出。完成後原 Launcher 可讀到 `STOPPED / SUPERVISOR_EXIT_RECONCILED` 的 startup 收據，其中保留原失敗收據。此入口不發出 Stop、不建立新 Session，亦不修改常駐偏好。正式換版仍由原 updater 接手，換版後依原 ExecutionStart 恢復先前的常駐意圖。

Source 回退：先完成上述停用與退出證據，再僅反向套用本輪 task-only patch；不要 reset worktree、刪 DB/Journal、改舊 intent 或覆蓋其他 WIP。本版未改 schema；既有歷史版本對 `SUBMIT_NOT_SENT` 等事件的限制仍適用。若前置 hashes 不符，先人工比較增量，不強行套 patch。

無 Windows service／排程／登入自啟動；supervisor 自身 crash 或 OS reboot 仍需明確重新啟動。本版不保證網路不中斷、SDK call 可取消、回補所有券商歷史或限價成交。詳見本輪驗收中的未驗證項目。

本入口全部位於 OMI，不依賴其他專案。Python 3.12.3 x64／kgisuperpy 2.1.0 native import 已驗證。2026-10-30 已完成正式登入、account selection、唯讀 order/deal query、正常 logout/reconnect，以及獨立背景程序驗收；未送買賣委託、未撤任何真單。官方 simulation probe 回 `KGI_LOGIN_INCOMPLETE`，維持 BLOCKED。最新 PID／Loaded Source 與原始限制見任務 Progress／Continuation-Validation.json。

## 啟動與設定

在 repo root 操作。安全的 import 檢查不讀 `.env`、移除繼承的 KGI 設定，也不登入；檢查期間禁止 socket connect／bind 與子程序。

```powershell
.\.venv-kgi\Scripts\python.exe -B -m execution_runtime native-check
.\.venv\Scripts\python.exe -B -m execution_runtime.launch --help
```

正式操作入口使用既有 `.venv` 的 `python-dotenv` 讀 OMI `.env`、再讀 `.env.runtime`，最後由 process env 覆蓋；只挑選 `KGI_SUPERPY_PERSON_ID`、`KGI_SUPERPY_PASSWORD`、`KGI_SUPERPY_TW_ACCOUNT`、`KGI_SUPERPY_SIMULATION` 給 child。既有帳密不必重填、不進 argv 或輸出。實際 SDK 程序固定使用同 repo `.venv-kgi\Scripts\python.exe`。沒有讀其他專案設定、Backend import、SDK 安裝或全域 Python fallback。

```powershell
# 官方測試環境；其餘帳密與帳戶沿用 OMI 本機設定。
$env:KGI_SUPERPY_SIMULATION = 'true'
.\.venv\Scripts\python.exe -B -m execution_runtime.launch --connect

# 正式環境：先正常結束舊程序，再啟動。這會真正登入，不要作一般 smoke test。
$env:KGI_SUPERPY_SIMULATION = 'false'
.\.venv\Scripts\python.exe -B -m execution_runtime.launch --connect
```

若安全啟動環境已注入所有 `KGI_SUPERPY_*`，可直接執行 `.\.venv-kgi\Scripts\python.exe -B -m execution_runtime native --connect`。直接入口只讀 process env；有 `.env` 設定時使用上面的 config bootstrap。缺失或無法解析的 simulation 設定會拒絕啟動，不靜默選正式環境。`true/1/yes/on` 與 `false/0/no/off` 分別傳原生 bool 給同一 `kgisuperpy.login(person, password, simulation)` 路徑。

前景模式是持續運作的 stdin／stdout 程序；stdin 保持開啟就保留同一 session，EOF 或 Ctrl+C 走正常 close。一次性的 shell pipeline 在 EOF 結束程序，不會持續保護策略。背景模式與一次性控制命令如下，控制程序退出不終止 runtime：

```powershell
.\.venv\Scripts\python.exe -B -m execution_runtime.launch --connect --background
.\.venv-kgi\Scripts\python.exe -B -m execution_runtime.control status
.\.venv-kgi\Scripts\python.exe -B -m execution_runtime.control query
.\.venv-kgi\Scripts\python.exe -B -m execution_runtime.control reconnect
.\.venv-kgi\Scripts\python.exe -B -m execution_runtime.control stop
```

2026-11-10 Source 更新：managed owner 的 `reconnect` 是非同步恢復需求，回 `RECOVERY_REQUESTED / resend=false`，可處理盤外冷啟；再用同一 `control status` 核對 broker/account/readback，不能以接受請求當作 READY。手動需求固定 15 分鐘，`connection.manual_demand` 提供 active/requested_at/expires_at；期間重複請求不延長期限或加開登入。需求到期保留健康連線，無排程需求時停止背景 login/probe。BLOCKED、Unknown 預算與 cleanup 未確認不由此操作解除；Stop 優先。這段 Source 行為尚待正式採用；舊已載入程序仍依其版本執行。

背景程序使用 Windows detached process／hidden startup，不依賴研究 Backend／Frontend 或控制程序存活。`STARTING` 的 PID 是 venv redirector，不等於 native PID；以新 control status 的 `pid/interpreter/project_root/loaded_source` 和 Windows process identity 一起驗證。`STOPPING` 不是停止完成，必須再確認該 native PID 退出。沒有 Windows service 安裝、排程、登入自動啟動或跨 reboot 保證。11/05 Source 的背景入口新增單一 supervisor 與 managed reconnect；其正式採用仍待本輪交接驗收。

控制通道是固定 OMI-local Windows named pipe，使用有界 bytes JSON，不用 pickle、TCP、MCP 或另一個 manager/store。雙向以 Windows process token 驗證同使用者；server 只接受 `ERROR_PIPE_LOCAL=229` 證明的本機 caller，未知 identity 拒絕。依據為 Microsoft [pipe client PID](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-getnamedpipeclientprocessid)、[token query](https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-gettokeninformation) 與 [ERROR_PIPE_LOCAL](https://github.com/MicrosoftDocs/win32/blob/docs/desktop-src/Debug/system-error-codes--0-499-.md) 文件。這是本機同一 OS principal 的操作入口，不授權遠端／不同使用者。

`loaded_source` 是程序啟動時 execution source＋共用 kernel 的 SHA-256 pin；`source_matches` 只顯示目前磁碟是否一致。後續 source 修改不封鎖已載入程序的 query／cancel／手動退出；更新採用以正常 stop、確認退出、再 start 處理。`data/execution-runtime/process-status.json` 只保存去識別程序 receipt，不能代替新的 pipe response 或 OS process 驗證。

程序在登入前取得固定 `data/execution-runtime/native-session.owner` OS lease；同一 checkout 不能用不同 mode、帳戶或 journal 參數繞過。factory 本身要求仍被持有的 `OwnerLease`。常駐模式先取得此 lease 再啟動子程序。各子程序在取得其市場 lease 後 discovery account，以同一個 SessionBinding 交給該市的 KgiSessionOwner。

帳戶選擇沿用 quote bridge 語意：篩選「證券」、去重；設定 `KGI_SUPERPY_TW_ACCOUNT` 時必須精確匹配，未設定且僅一個候選時自動選取，多個候選則拒絕。reconnect 必須先成功 logout，且不能換帳戶。本入口不修改、重用或終止 quote／holdings bridge session。

## stdin 協定與雙 Space

前景 query/readback/us-probe 與 command 會在原 SDK lane 等待，最多 15 秒、四個等待者，依進入次序執行；下一輪 heartbeat 讓出優先權。status／stop 不等待這條 lane。`connection.foreground_admission` 顯示 READY／WAITABLE／BLOCKED、pending 與最後 admission 的等待時間；WAITABLE 表示健康連線正在 heartbeat，可接受有界等待，並非已送出交易。

若等待逾期，回 `EXECUTOR_BUSY` 並移除尚未 dispatch 的請求，不在背景稍後執行；Stop 會使等待者回 `EXECUTOR_OFFLINE`。已 dispatch 的 SDK 操作不可中止，pipe timeout 仍保留 UNKNOWN／查原 request 的規則，不因新增 admission 上限自動重送。

每行一個 JSON object，格式 `{"id":"client-request-id","argv":["command","argument",...]}`。每行回一個 `id/ok/result` 或 `id/ok/error`。`id` 只負責傳輸關聯，durable idempotency 仍由 Draft 的 `request_id/intent_id` 與 review selector 擁有。格式錯誤不重播；超過 128 KiB 的行直接終止讀取，避免將後半段誤當下一個命令。

背景模式以 `.\.venv-kgi\Scripts\python.exe -B -m execution_runtime.control command --request-json '<同一個 id/argv JSON>'` 呼叫完全相同的 application routes；沒有第二份 submit/cancel engine。`status/query/reconnect/stop` 是程序控制命令；交易 review 的 status 仍放在 `command` 的 argv 中。

下例是輸入格式；`TEST`、日期、價量均須由操作者換成實際且已檢查的值，範例不會被啟動器自動執行。所有帳戶欄位都使用 `SELECTED`，實際帳戶只由目前 session 決定。

```json
{"id":"user-draft-1","argv":["draft","--draft-json","{\"command\":{\"account_id\":\"SELECTED\",\"trade_date\":\"2026-10-29\",\"request_id\":\"user-request-1\",\"intent_id\":\"user-intent-1\",\"symbol\":\"TEST\",\"action\":\"Buy\",\"quantity\":1,\"price\":\"50\",\"space_id\":\"USER_SPACE\"},\"owner_id\":\"local-user\",\"source\":\"MANUAL\"}"]}
{"id":"agent-draft-1","argv":["draft","--draft-json","{\"command\":{\"account_id\":\"SELECTED\",\"trade_date\":\"2026-10-29\",\"request_id\":\"agent-request-1\",\"intent_id\":\"agent-intent-1\",\"symbol\":\"TEST\",\"action\":\"Buy\",\"quantity\":1,\"price\":\"50\",\"space_id\":\"AGENT_SPACE\"},\"owner_id\":\"local-agent\",\"source\":\"AGENT_PROPOSAL\"}"]}
```

使用各次回傳的 `review_id`，逐步輸入：

```json
{"id":"preview-1","argv":["preview","<review_id>","--expected-revision","1"]}
{"id":"confirm-1","argv":["confirm","<review_id>","--expected-revision","1","--expected-digest","<snapshot.digest>"]}
{"id":"status-1","argv":["status","<review_id>"]}
{"id":"list-1","argv":["list"]}
{"id":"query-1","argv":["query"]}
```

Preview 是目前真實 session 下 canonical command 的純預審，無 SDK `create_order`，不宣稱券商已預核風控或接受。Confirm 會真的進入 engine，沒有新增另一個 execute flag。USER_SPACE 與 AGENT_SPACE 都使用同一流程，AGENT_SPACE 本身不會自動確認。Revise／Reject 沿用 `cli.py` 的 typed route；revision 改變後舊 Preview 無效。公開輸出遮蔽 account ID、移除 journal audit／原始 row diagnostics；digest 指向原始內部 snapshot，不能用遮蔽後的 JSON 重算。

每次 query 呼叫 SDK `Account.OrderReport()`、`Order.get_trades(full=True)`、成交報表。安裝版 2.1.0 的 public facade 將 `ExecReport` 放在 `Account`，所以使用 `Account.ExecReport` 並保留此 source 名稱；若 SDK 公開 `Order.ExecReport`，沿用該介面。這些 SDK 報表／cache 不保證新 session 的歷史完整性，`fill_history_complete=false` 不變。

精確撤單使用 confirm/status receipt 的 identity；不需重做 Preview／Confirm，沒有 cancel-all：

```json
{"id":"cancel-1","argv":["cancel","--execution-id","<execution_id>","--account-id","SELECTED","--trade-date","<trade_date>","--broker-order-id","<broker_order_id>"]}
```

Timeout／UNKNOWN 或任何傳輸中斷後，先以原 review 查 status／query，不換 request ID 重送。無 broker ID 不靠商品、價格、數量猜配。撤單 ACK 不是撤單 final；仍需 report 與 late fill reconciliation。

## 策略調整

初期策略只允許原有 CASH long 模型。Draft 的 command 加 `strategy_id`、`revision:1`，依原流程 Confirm 後建立策略。`StrategyRules`、`SourceSnapshot`、修改 request ID 與 expected revision 全部交原 Runtime；沒有第二份 position/order ledger。

CLI argv routes：

| 指令 | 參數 |
|---|---|
| `strategy-create <review_id>` | `--expected-digest <digest> --rules-json <JSON> --source-json <JSON>` |
| `strategy-status <strategy_id>` | 無額外參數 |
| `strategy-revise <strategy_id>` | `--request-id <stable-id> --expected-revision <n> --rules-json <JSON> --source-json <JSON>` |
| `strategy-exit <strategy_id>` | `--request-id <stable-id> --expected-revision <n> --source-json <JSON> [--target-position <shares>]` |
| `strategy-price <strategy_id>` | `--request-id <stable-id> --expected-revision <n> --source-json <JSON> --symbol <symbol> --price <price>` |

`rules-json` 範例：`{"stop_loss":"45","take_profit":"55","exit_limit_price":"45"}`；`source-json` 格式：`{"source_id":"operator-plan","observed_at":"<ISO timestamp with offset>","content":{"reason":"operator revision"}}`。JSON 作為 argv 的一個字串，與 draft 相同。

全域 `strategy_effects=false` 仍可能有個別已啟用的 Strategy 保護、已授權的台股交易計畫，以及受各自開關控制的既有 Exit Plan。啟動與重連會跑原 Journal 協調流程。採用前逐筆查閱當日未終結委託、跨日 UNKNOWN、各策略 effects、待處理 STOP、交易計畫與 Exit Plan。勿從全域值推定沒有交易效果。用原 Launcher 停止並確認 STOPPED 與釋放後再啟動。WAITING_WINDOW 只證明等待時窗。以 Native status、loaded_source、券商連線及原身分讀回分別驗證。歷史 ACCEPTED 單不會自動取得多日授權。

Native Runtime 的 SL/TP 價格只收同一 KgiSessionOwner session 的 `Quote.set_cb_all`＋`subscribe_all(symbol, odd_lot=...)`，有已確認策略才訂閱；不新登入，不借 quote bridge lifecycle。一般股與盤中零股分開對應策略 lot。`strategy-price` 在 native mode 回 `NATIVE_PRICE_CALLBACK_REQUIRED`，caller 任意標記來源不能偽裝真實 callback。

來源 `datetime` 支援 SDK 的 14 位 `YYYYMMDDHHMMSS`，以台北時區解析後轉 UTC；不得用 receipt time 補值。trial／suspend／delay／無量、未來時間、超過 5 秒的來源時間皆拒絕。combined callback 也含 depth，因此先建立累計成交量 baseline，只有 `total_volume` 增加才視為新成交價格。初次 sample／沒有事件／過期事件分別顯示 WAITING_TRADE_PROGRESS／WAITING_NATIVE_TRADE／STALE；訂閱方法可呼叫或 callback 已註冊不代表 native price 已驗收。

正常 tick 只更新原 Runtime `_prices` 投影，不讀寫 journal。只有首次符合 SL/TP 時，透過相同 `price_trigger` 判斷，保存來源／received timestamp 及觸發 evidence，交原 Runtime target/reservation/engine。重複／倒序／只有 depth 更新不重複 claim；已觸發 target 的後續 tick 不擴大 immutable journal。可修改已送策略，原 confirmed command 不改寫。實際 deploy 的 price source 尚為 WAITING_NATIVE_TRADE，不能宣稱真實停損／停利保護已生效。

策略修改不改寫已確認 entry snapshot。新增曝險仍須新的 Preview／Confirm；UNKNOWN child claim 不釋放 reservation、不自動 resend。沒有 AI 自動確認。跨台北日界線後舊 native binding 的 SDK IO 與 callback admission 仍拒絕；11/05 managed 背景入口由原 owner 正常關閉／重綁新日期，前景入口仍需明確重開。兩者皆不重送舊 intent。

2026-10-30 跨日修正：以新交易日 Session 開啟原 journal 後，前日策略仍訂閱同 Symbol／lot、可修 SL/TP、可明確退出；child exit 使用目前 Session 的交易日。舊 Entry、review digest、成交與原 broker identity 不改寫。昨日 ROD 未證實餘量顯示未知，不當作當日可撤單；exact identity 先驗證，再於任何 claim 前拒絕舊日取消。跨日與重連都不重送既有 child intent。

Native factory 強制啟用同 Session 的現股查核：使用 `Account.InventorySum("B")` 股數、依 OMI 既有正規化取 `max(NETQTY0, NETQTY9, 0)`，不相加，也不混入融資／融券。這是現股總量上限。[官方 InventorySum 契約](https://superpy.kgieworld.com.tw/kgipythonapi/guide/tw/accountInventorySum)定義 SALEQTY 為可出清餘額、AORDQTY 為可下單餘額；它們不是 OMI reservation／交割與原子下單授權的完整證明。Runtime 從原 Journal 計算所有 Space／策略／人工賣單 reservation，和同 Session 的 account order report 以精確 key 去重；已知手機賣單佔用與新的庫存減少都會降低上限。缺少 Symbol、資料失敗／超過 5 秒、未知數量單位或同 Symbol 疑義單不當成全額可賣。報表逐列 quarantine，無關 Symbol／已知歷史拒單不封鎖全帳戶。

券商庫存 readback 在同一次 B 查詢中分別讀 NETQTY0/9（現股／零股）、NETQTY3（融資）、NETQTY4（融券待回補），不依現股零值篩掉信用部位。closeable_shares／orderable_shares 是對應 SALEQTY／AORDQTY 的券商回報，sellable_shares 仍保留未驗證交易授權。Account 缺省沿用已綁定 Session scope；明確衝突才拒絕，不以私有 BrokerID 屬性設 gate。欄位缺失按 category 降級，不補零。

SDK 2.1.0 InventorySum 使用最多五秒／一秒無新增封包的收集方式，檢查首包 Code，沒有回傳完整批次或來源時間 watermark。因此 zero row 與 empty DataFrame 可呈現，但 complete=false、empty_confirmed=null；precise reasons 為 SDK_BATCH_COMPLETENESS_UNAVAILABLE、SOURCE_AS_OF_UNKNOWN。queried_at/received_at 只表示本機查詢區間，不冒充 source_as_of。現股 status 的 UNVERIFIED 明確屬 EXECUTION_SELLABLE_AUTHORITY，與 inventory_quality 分開。盤中採用證據見[本次修復紀錄](../docs/exec-plans/active/kgi-broker-inventory-20261116/Progress.md)。

自動 SL/TP 與明確 `strategy-exit` 分別顯示 `exit_initiation=AUTOMATIC_PRICE_TRIGGER/OPERATOR`，在有效已知上限內可派送；每筆 child SDK effect 前由同一 session lock 再查核一次，超過上限則不送。`cash_inventory.status=UNVERIFIED`／`sellable_quantity=null`／`report_complete=false` 持續揭露來源限制，不是永久禁止所有退出。只有新鮮可計算的部分可用；一般明確 Draft→Preview→Confirm 人工賣單入口仍保留，沒有新的全面交易 Gate。

送單前證實未呼叫 `create_order` 時記錄 `SUBMIT_NOT_SENT`、`submit_stage=NOT_SENT`、`broker_attempts_max=0`，本地 REJECTED 不是券商拒單。原 intent 保留且永不重送，其 reservation 釋放；新的策略修訂或新 operator request 才可建立下一個 child，query／restart／reconnect 不自動重試。已進入 SDK 的 exception 仍是 UNKNOWN、保留 reservation。status 的 `trigger_state`、`exit_execution_state`、`effective_position` 分開；`LOCAL_LIMIT_ROD` 不保證成交，`protection_guaranteed=false`／`exit_fill_guaranteed=false`。`protected_quantity` 僅保留歷史 lineage 數值，不代表券商保護或可立即賣出量。

## 保存、部署限制與回退

- 固定 OMI-local journal：`data/execution-runtime/simulation.sqlite` 與 `production.sqlite`；沿用原 schema v1／application ID／transaction owner。不同 mode 不共用 broker facts；兩個 Space 在同 mode 共用一份 journal。account metadata 不符會拒絕開啟，不能刪檔解決。
- 不碰 `data/open_market_intelligence.db`。執行狀態受既有 `.gitignore` 的 `data/*` 排除。不要提交、複製到公開 artifact 或讀印 private journal。
- stdout 是本機操作者的交易 receipt，不應送到公共 log。SDK stdout/stderr（包含 fd 1/2）持續抑制到程序結束，只有 protocol writer 持有原 stdout 副本。2026-10-30 首次 probe 的 teardown 污染保留為已修正 incident；修正後同一正式 readonly probe 只有兩行合法 JSON，子程序測試另覆蓋 context exit／atexit／原生 fd 輸出。錯誤只輸出固定狀態、exception type 與受控 `ExecutionRejected.code`。SDK 自身 native file logs 的 retention／權限仍未驗收；stdout clean 不是 vendor 不落地資料的證明。
- OS lease 僅證明同一 OMI checkout 的入口互斥，不保證其他 checkout／其他軟體／其他機器沒有同帳戶 session。沒有自動清 lock、force-kill 或破壞 quote runtime。
- SDK 呼叫沒有額外 thread timeout／force-kill；native hang、CA、帳戶權限、服務退出、callback recovery、跨日行為、真 broker history 完整性都是尚未驗收的 deployment gate。SDK import PASS 不能提升為可實盤使用。
- 本輪部署為 detached native process，未安裝 Windows service，也未重啟研究系統。回退先 control stop 並確認 native PID／owner 結束，只撤回本輪 source diff；保留所有 journal／原有 WIP／歷史 acceptance。未確認 logout 時不得另啟第二個 session。
- 若 journal 已產生新的 `SUBMIT_NOT_SENT` 事件，舊版 reader 不理解該狀態，不能直接換回舊版後刪／改事件來通過 verify；須保留能讀取此事件的版本。此次實機只有唯讀驗收、無 child claim，未產生此類正式交易事件。
