# 正式主機的台股行情快照驗收

在正式 checkout 根目錄執行一次。此命令讀取運行中的 Launcher 與 TW Native，只有經授權的正式環境觀測才執行。

```powershell
& C:/work/engineering/_shared/project-test-temp/ProjectTestTemp.ps1 -ProjectRoot $PWD.Path -Test {
    .\.venv-kgi\Scripts\python.exe -I -B scripts/diagnostics/quote_quality_tw_status.py
}
```

[診斷入口](quote_quality_tw_status.py) 先透過 Launcher 的 ExecutionStatus 核對程序，將預期的閘道 PID 交給一次性的 [Runtime 觀測程式](../../execution_runtime/diagnostics/tw_quote_status.py)。只有觀測程式會透過本機控制管道讀取 TW status，總共 61 次，間隔一秒。它只接受 `--expected-pid`，每次讀取上限五秒，輸出篩選過的報價 JSONL。成功時另回傳 `omi.tw.quote-status.v1` 收據。

程式不啟動服務、不登入、不訂閱、不重新連線、不讀取 Journal、不派送交易指令。身分改變或中途失敗會保留部分資料並停止。完整取樣後再核對 Launcher、來源及身分，將固定的 JSONL 交給[既有離線分析器](quote_quality.md)。

每輪使用 `PROJECT_TEST_TEMP` 下的 `tw-status-<request_id>/`。原始行情快照 `snapshots.jsonl` 及報表 `report.json` 僅留本機。只有完整通過核對才寫入 `receipt.json`。未完成時保留已取得的快照，無自動重試。此工具由操作人員按需啟動，沒有常駐工作或 Native 載入步驟。

快照來自閘道快取，`at` 是 Native 狀態時間，`read_at` 是診斷程式取得狀態的時間。多次取樣可能讀到同一份狀態或同一筆成交。`FRESH` 表示該次有任一合格行情，無法證明每個商品持續更新。最新合格成交與最近時間例外各自獨立，不能按同列配對。累計計數差值、負時間差與輪詢間隔均不得換算為丟失率或網路延遲。

下列隔離測試不連正式環境。

```powershell
& C:/work/engineering/_shared/project-test-temp/ProjectTestTemp.ps1 -ProjectRoot $PWD.Path -Test {
    .\.venv\Scripts\python.exe -I -B -m unittest discover -s scripts/diagnostics -p 'test_quote_quality*.py'
    if ($LASTEXITCODE) { throw 'Offline diagnostic failed' }
    .\.venv\Scripts\python.exe -B -m unittest execution_runtime.tests.test_tw_quote_status execution_runtime.tests.test_boundaries
}
```
