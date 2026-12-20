# 離線行情品質分析

在 repo 根目錄用 Python 3.10 以上執行 [quote_quality.py](quote_quality.py)。只需標準函式庫。只提供本機已保存的 UTF-8 JSON 或 JSONL，勿用網路磁碟。工具不載入 OMI、SDK、環境設定或資料庫，不啟動收集器。私有收據和報表留在本機。所有狀態都只描述輸入的證據，沒有交易、保護或服務健康判定權。

## 重跑

```powershell
& C:/work/engineering/_shared/project-test-temp/ProjectTestTemp.ps1 -ProjectRoot $PWD.Path -Test {
    $tool = 'scripts/diagnostics/quote_quality.py'
    python -I -B $tool scripts/diagnostics/fixtures/quote_quality_synthetic.jsonl --kind synthetic
    python -I -B -m unittest discover -s scripts/diagnostics -p test_quote_quality.py -v

    # 自足的隔離驗收，會產生新檔，請讓每次的輸出目錄不同
    $run = 'scripts/diagnostics/quote_quality_acceptance.py'
    $out = Join-Path $env:PROJECT_TEST_TEMP 'quote-quality'
    python -I -B $run --output-dir $out
    python -I -B $tool "$out/part1.jsonl" "$out/part2.jsonl" --kind synthetic --as-of 2026-01-02T04:00:00Z --output "$out/manual.json"
    (Get-FileHash "$out/manual.json").Hash -eq (Get-FileHash "$out/long.json").Hash
}
```

[隔離驗收程式](quote_quality_acceptance.py) 逐案啟動兩個獨立 Python 程序，檢查報表內容完全一致，另實際中斷一個讀完首段的子程序。只有成功才產生 `acceptance.json`。保留錄製分段、各案原報表與 `*.repeat.json`。中斷後由首段完整重讀，沒有持久游標或自動接續尾端。輸入需固定不變，重跑後核對每段雜湊。輸出檔已存在時會拒絕覆蓋。

如果本機保留歷史收據，可加 `--saved`。下列完整比較另用先前的五份報表與原始分析器。缺少其中一項時，省略相應選項即可跑其他驗收。舊程式固定從 `data/verification/quote-quality/phase1-baseline/quote_quality.py` 讀入，只有符合本次基線 SHA-256 才會執行。

```powershell
& C:/work/engineering/_shared/project-test-temp/ProjectTestTemp.ps1 -ProjectRoot $PWD.Path -Test {
    $tool = 'scripts/diagnostics/quote_quality.py'
    $run = 'scripts/diagnostics/quote_quality_acceptance.py'
    $out = Join-Path $env:PROJECT_TEST_TEMP 'quote-quality'
    python -I -B $run --saved --baseline-dir data/verification/quote-quality/replay --compare-phase1 --output-dir $out

    $saved = 'docs/exec-plans/active'
    python -I -B $tool "$saved/native-market-processes-20261211/adoption/18c-tw-quote.json" --kind saved
    python -I -B $tool "$saved/us-stop-quote-evidence-20261204/REGULAR.json" --kind saved
    python -I -B $tool "$saved/tw-market-data-reliability-20261124/repair-20261203/broker-native-after.json" --kind saved
}
```

## 輸入與追溯

- `--kind saved` 或 `--kind synthetic` 必填，操作者負責來源標示。文件、列或內層行情欄位明示不同 kind 時拒絕。兩種來源請分開執行。雜湊只能核對內容，無法驗證宣告是否真實。
- 一個命令可依錄製順序提供多個檔案。不排序、不消除重複、不自動搜尋缺段。JSONL 逐行解碼並跳過空行。一般 JSON 逐檔整份解析，可用物件、陣列或 `{"records":[...]}`。無法解析的輸入會失敗。請先將未完成的錄製修復成完整檔案，再重播。
- 報表沿用 `omi.offline-quote-quality.v1`。單檔 `input.sha256` 為原始位元組的 SHA-256，多檔則按順序串接各段二進位摘要再做 SHA-256。`input.segments` 記錄檔名、摘要、筆數、全域列號範圍與回呼收據。列號從 1 開始，按展開後的輸入記錄計，與空白行無關。單張快照可有多組證據，共用該列號。
- 每組保留 `evidence`、`last_evidence`、時間差與異常樣本。可按全域列號和分段摘要定位原文，原始 event ID、時間、量與決策欄位以輸入為準。`--detail-limit` 預設 100，分別限制每組前幾筆證據、各類異常、時間差及全檔快照明細。統計、`observation_counts`、`snapshot_count`、ID 比對涵蓋所有列。需要完整明細可提高上限。
- 預設 stdout 輸出 JSON。可加 `--output "$env:PROJECT_TEST_TEMP/my-report.json"` 寫入已存在目錄的新檔。先完成暫存檔再用同檔案系統的硬連結發布，需支援硬連結。stderr 預設只列一次耗時收據，`--progress` 另逐段列出進度。

### 支援的來源

1. [合成檔](fixtures/quote_quality_synthetic.jsonl) 示範平面事件。也接受 `{"event":{...}}` 及單列 `raw/normalized` 回呼。保持原列順序，內層事件優先。
2. [observe_us_quote.py](../observe_us_quote.py) 的 `sample.callbacks[].raw/normalized` 或獨立 sample。保留觀測起迄、宣告與已存回呼數、訂閱事件、`snapshot_ns` 和來源時鐘。候選時區不當成確認時區。回呼內的資格欄位不會被重複當成快照事件。
3. 頂層或命名包裝中的快照，包含 `quote`、`price_source`、`result.price_source`、`diagnostics`、`quote_diagnostics`、`price_evidence`。取 `qualified_trade`、`last_qualified_trade`、`last_rejected_time`。快照的傳輸、訂閱、累計拒絕與五秒內資格留在 `input.snapshots`，不回填到歷史成交世代。空快照不造事件。平面快照請明示 `record_type=SNAPSHOT` 或 `QUOTE_SNAPSHOT`。同一筆成交可反覆出現在快照，故不計事件間隔，也不加總快照的佇列增量。

| 欄位 | 解讀 |
| --- | --- |
| `record_type`, `market`, `source`, `symbol`, `lot`, `trade_date`, `session`, `session_code`, `session_generation`, `quote_epoch` | 分組維度。平面事件預設類型為 EVENT。行情單位依序取 `quote_lot`、`lot`、`odd_lot`，世代可用 `generation`。缺身分時同組只代表可見欄位相同。分段邊界不會自行重置同組相鄰比較。 |
| `observed_at`, `received_at`, `source_precision` | 含時區的 ISO 8601 時間，至多六位小數。缺來源時間可讀 `source_time_raw`。14 位年月日時分秒視為無時區秒值。宣告精度與格式分列。無時區、無效、過細、`LOCAL_CALLBACK_RECEIPT` 回填值不參與跨時鐘計算。 |
| `initial_decision`, `revalidation`, `final_disposition` | 依同列明示結果統計三階段組合。重驗亦讀 `time_qualification`。不跨列猜配對，不把首次例外當最終拒絕。 |
| `event_id`, `total_volume` | 記錄同組重複 ID 的首次與再現列號，缺 ID 時整組重複總數未知。累計量接受 1–30 位非負十進位整數及尾端全零的小數，例如 `"42391.0"`。拒絕布林、負數、非零小數與指數形式。保留 JSON 小數 token，避免浮點四捨五入。缺值及無效值分列並中斷升平降比較。 |
| `queue_stats_enabled`, `queue_overflow_delta`, `queue_dropped_delta`, `queue_depth` | 需明確啟用及非負整數。深度是觀測當下的值，兩種增量必須是同組不重疊區間。禁止填入累計值或把共用佇列計數分派給各商品。部分覆蓋只有已觀測小計，總數未知。 |

## 診斷契約

`diagnostic.schema = omi.offline-quote-diagnostic.v1`。檔案層摘要與各組 `diagnostic` 分開判讀。

- `events` 有事件證據為 `OBSERVED`。每段回呼樣本都明示零回呼且無記錄為 `NO_EVENTS`。空檔、只有商品名、無宣告的空陣列或只有快照維持 `UNKNOWN`。
- `integrity` 只在明示正值丟棄量或宣告回呼多於已保存回呼時為 `CONFIRMED_GAP`。`gap_evidence` 分別標示佇列或錄製缺筆。回呼差異只記於檔案層，不能指派給某一商品。溢位次數、ID 重複、倒序、稀疏及零丟棄都不能證明完整性。
- `transport` 與 `subscription` 依明示狀態逐列計數。樣本內曾有訂閱成功事件、當地標籤、連線狀態及成交活動各自獨立。未提供則記 `UNKNOWN`。不從無成交推斷斷線。
- `--as-of` 可指定固定對照時間。未指定時，採同組末列的 `as_of`、回呼樣本結束時間或快照時間。以此減去有效事件接收時間最大值，得到 `last_event_age_us`。另以明示 `TRADE`、`trade_progress=true` 或合格成交的來源時間最大值計算 `last_trade_age_us`。無可用時鐘則未知。負值保留。快照的原始 `age_seconds` 另存，和重算時點可能不同。
- `clock` 分列來源、接收時鐘狀態。`queue` 列出深度與丟棄覆蓋。舊的組別 `queue` 保留溢位統計。沒有同期校時或端到端對帳，`inference` 的校時、網路延遲、缺口成因、端到端丟失筆數與比例均為未知。

`statistics` 單位為微秒。接收減來源保留正負，`signed_differences` 附列號。來源和接收間隔只比較同組相鄰列，缺時間中斷對應軸。接收間隔達 `--gap-us`（預設 5,000,000）列為 `receipt_gap`。各項列有效樣本數、極值與 nearest-rank 分位數。p50、p95、p99 分別至少需 1、20、100 筆，未達時為 `UNKNOWN`。

### 成本和比較限制

`read_ns` 量測讀檔，`parse_hash_ns` 含解碼、JSON 解析與雜湊，`adapt_stats_ns` 含適配、分組、統計及結果組裝。`offline_analysis_ns` 是後兩者之和。`output_ns` 含 JSON 序列化與輸出。`elapsed_ns` 含檔案操作和迴圈開銷，不含直譯器啟動、輸入生成及外層驗收。`peak_process_bytes` 是程序峰值工作集，含 Python 與量測開銷。JSONL 不保存所有原始列，但精確分位數樣本、ID 表、不同組別與回呼樣本中繼資料仍會隨輸入增長。

### 2026-12-14 隔離驗收

Windows、Python 3.13.9，27 項單元及 CLI 測試通過。完整驗收各跑兩次，11 案報表逐位元相同。結果摘要與原報表在本機 `data/verification/quote-quality/phase234-03/`。重跑時請用新目錄。

- 歷史 5 案。美股 PRE、PRE_LATE、REGULAR 分別 1、1、121 筆。台股 2 張快照，其中一張巢狀收據含兩組證據，`"10098.0"` 識別為有效量。四份舊歷史報表與原合成檔的既有欄位均一致。無歷史佇列深度或丟棄量可供比較。
- 合成 6 案。原 5 列分成 Common 和 Odd 兩組，Common 最小差 −125,000 µs、重複 ID 一次、溢位 2 次。另測 2 筆相隔 60 秒、5 筆不同精度、32 次佇列投遞、10,000 筆前段及 100,000 筆全檔。佇列使用容量 8 的 Python Queue，暫停消費，8 筆依序取出、24 筆明確丟棄。這是受控壓力情境。
- 第一段完成後終止隔離子程序，exit 1，沒有發布殘缺報表。重播從首段開始。第 10,001 列重現第 9,999 列 ID，來源與接收時間相對第 10,000 列都倒退 1 秒。兩個時鐘各有 99,999 筆間隔。合成時軸跨度 27 小時 46 分 39 秒，沒有持續連線或同等時長的實際運行。

| 同批 100,000 筆，31,431,280 bytes | 舊版兩次 | 新版兩次 |
| --- | --- | --- |
| 分析時間（秒） | 1.572 / 1.625 | 3.031 / 2.735 |
| 總耗時（秒） | 1.632 / 1.677 | 3.187 / 2.863 |
| 程序峰值（MiB） | 307.27 / 307.00 | 43.82 / 43.13 |
| 累計量變化 | 100,000 筆未知 | 上升 99,998、下降 1、未知 1 |

新版兩次讀取 62.5 / 53.3 ms，解析含雜湊 555.5 / 499.1 ms，適配與統計 2,475.1 / 2,235.9 ms。10,000 筆前段峰值 23.51 / 23.34 MiB。舊版使用合併單檔並輸出全量時間差，新版使用兩段、增加欄位診斷並限制明細。統計、異常和重複次數一致。兩次量測受檔案快取、程序負載、計時位置與輸出量影響，不能據此推估實盤吞吐、延遲、丟失率或正式服務資源需求。
