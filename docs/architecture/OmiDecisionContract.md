# OMI 統一決策出口

台股個股 `technical.price_map` 的日、週、月現況讀取與 HTTP 價位圖共用
`horizon_comparison`（`tw.structure.horizons.v1`）。短線用日線，中期波段預設用週線，
中長期用月線。三者比較同股、同一正式收盤日、同價與同技術參數版本的已完成結構。
各列保留來源版本、限制及警告。缺單邊結構標示 partial，無法比對或證據不可用則 blocked，
不得以另一週期補價。今日盤中、自訂收盤及歷史查詢不附現況比較。

在各自週期的合格結構中，依序優先考慮與其他週期同側區域重疊數、原價位圖強度、
方法家族數、近端距離。距離為相對正式收盤的絕對百分比。Vegas 僅供日線背景，
不影響排序或資格。觀察窗口可延伸，區域與距離不能當作委託、停損、成交機率或強制到期規則。
此欄位由單股讀取時計算，不回寫掃描快照，不改動提名或執行契約。

美股個股明選同一能力時，沿用已完成的美股日線、公司行動調整、正式交易日曆和五棒確認轉折。
`us.structure.price_map.v1` 只支援當前完成日，排除缺日或未結束的週、月。區域為轉折價加減
收盤價的 0.2% 與近 14 日日內平均振幅的 15% 兩者較大值。Vegas 仍只提供背景。

兩市 `horizon_comparison.opportunity` 提供多空試探、標準、深度回測。試探以收盤作參考，
標準採日線近端與週線防守，深度採週線近端與月線或週線防守，外加 0.25 倍近 14 日平均真實波幅。
目標取前方週月結構及至少 60 日的整理邊界，相隔不足半個平均真實波幅時合併，最多三段。
沒有目標仍可觀察。保護參考只取進場與第一目標間原已確認的同側結構，沒有就留空。
試探不估成交率。回測沿用相對收盤距離，從基準日往回切不重疊的完整等待窗口，
至少 20 組才顯示歷史觸價比。低於 10%、距離逾三倍平均真實波幅、同價或樣本不足均標示限制。
沒有模擬委託排隊、費用、滑價或成交後報酬。

研究頁 GET `/api/research/trade-proposals/swing-board` 從各市場當期掃描讀取獨立方向排名。
台股採訊號成熟度、同向策略確認、計畫資格與反向衝突，美股採方向分數與既有方案證據。
新掃描額外保存中大型區間訊號。個股回讀以最新完成日重新評估前 30、60、120、250 日區間，
邊界兩側各 15% 內至少四次交替測試，間隔至少三日且跨度至少半個窗口，最後一日只判斷突破。
舊批次沒有此欄位時保留未知，不以補算改寫原始研究。排名是市場內優先順序，尚未做績效校準。

R2 B/C 以原 `technical.indicators` catalog additive 暴露 `keltner`、`supertrend`、`williams_r`、
`squeeze`；`omi.decision.v4` envelope、adapter trust flags 與 65,536 bytes 預設不變。
四方法的 `default_read=false` 保留 legacy implicit evidence 集合；明選 scope 才加入其方法／品質與參數。
Squeeze 的 state／released／momentum／direction 各自有語意，false、0、null 不互換。
超額保留 `RESPONSE_BUDGET_TOO_SMALL`；consumer 可改用窄週期／方法／bounded read，不能丟品質冒充成功。
US shared engine 的新增數值不表示 US 支援 TW 專用 scope。新增 evidence 不改研究評分、early probe 或交易 gate。

狀態：`omi.decision.v4` 是唯一 public request/response contract。

TW technical 的 additive `input_quality.availability` 保留數值可用性、價格基準、實際輸入範圍及
逐方法依賴／資格。`coverage_status` 由原 Technical evidence owner 投影，shared quality／budget
不能退回以無關的 corporate-action coverage 覆蓋量指標選取的品質。價格方法及策略的原 gate 不變，
未知 metadata 仍保守降級。既有 `omi.decision.v4` envelope 與 read-only request schema 不變。
TW stock 的按需技術讀取沿用 `selection.parameters`：`technical.indicators` 接受原 method catalog
key、精確 `intervals`、`view=snapshot|series|detail`、計算範圍及頁面選取；`analysis_horizon`
仍是分析期限。Schema 由原 CapabilitySpec／generator 發布，其他市場不因新參數假裝獲得 TW 能力。
新 bounded projection 明示 `projection_version=tw.technical.read.v2`；完整 audit 不再每週期重複 inline，
相同品質群組以 `shared_evidence[shared_ref]` 在同一回應內解析，各週期的值、資格與缺口仍獨立。
共享品質摘要的 occurrence counts 與非連續日期聲明維持 inline；`scope`、`details_projection`、
`details_field` 的完整說明只保存在 reference 指向的物件，consumer 需先解析 reference 再讀詳細路徑。
`detail_read` 指向同一 capability 的可呼叫參數，`read_page` 是資料續讀，與 `continuation.fill_plan`
的 acquisition 語意分開。舊 caller 明示 full 且未選新 scope 時保留 legacy full evidence 形態。

Cursor 綁定 instrument、全部選取、計算範圍、receipt cutoff、價格基準／anchor、參數與全範圍
revision。每頁從相同計算起點算完所選週期才切頁，不重設 EMA／RSI seed；沒有匹配舊資料時回
`TECHNICAL_VERSION_CONFLICT`，不跨版合併。沒有新增持久 cache／snapshot／executor。Adapter
保留 text 與 structuredContent；HTTP business error 的 code／stage／request_id／status 可供
consumer 呈現，transport timeout 與資料 partial 分開且不自動重送。

V4 的 raw `result.data` 僅供 readiness／capability projection 唯讀；先完成選取與既有品質摘要，
再隔離投影結果。未選取的完整歷史不為輸出重複複製。Metadata、selected evidence 與 provider
acquisition contract 仍保持 caller isolation；HTTP／SSE／MCP 的值、限制與 budget 語意不變。
技術分析的 raw price levels 與分析摘要共用 sufficiency gate；未通過時只保留行情／
指標事實，不得由固定百分比補出 ATR、進場或停損價。US 技術摘要使用 selected canonical
evidence 與已解析的 facts/decision usability，文字呈現不提升決策資格；自然語句突破問題
選取目標市場既有能力，明確要求不支援的 capability 仍回 unsupported。

TW 若已取得 selected 技術事實但原答案僅是 context_status_summary，也使用相同 factual composer 讀取 daily.completed 的 MA／RSI／MACD／ATR／KD／量能；不把 current_partial 當日線收盤，保留原始價格未還原權息限制。既有完整 TW 研究答案與 auction 答案不被這個 fallback 覆蓋。

Technical capability 的 row limit 不再遞迴裁切品質原因、警告、公司行動、來源或各週期資格。
TW AI projection 沿用 Market workspace 的精確 day-state 分組，保留所有語意群組、總筆數、
日期上下界及非日期限制；日期邊界不宣稱連續。quality_projection 指明 canonical technical
series 明細入口，後續讀取須匹配 instrument／interval／history range 並核對 revision。
完整 canonical input_quality 與 workspace full projection 不變；summary 也保留每個 timeframe
的 decision_usable、input_quality 與 corporate_action。若必要品質資訊仍超過 byte budget，
沿用明確拒絕回應，不可截掉原因後宣稱 required_payload_preserved。

Selected freshness 的 availability 與 freshness 分開：只有 stale 的既存 observation 不可
因 readiness blocked 被重新標成 missing。保留 owner 的 selected event time，stale／delayed
與 decision gate 仍由原 canonical status pipeline 判斷，不因有時間戳而升格。

US market distribution payload 升為 v2：尚未物化快照的 counts 為 null，與已計算的
零值區分。HTTP、MCP 與前端同步接受此限制；v4 envelope 不變。舊 v1 checkpoint 僅由
原 reader 接受，在記憶體投影為 v2；producer 下次物化後消除該 checkpoint 的相容需求。
Frontend 在此次部署過渡期可讀 v1/v2，下一次 consumer migration 可移除 v1 接受分支。

`omi.decision.v3` 與 `omi.ai.ask.v2` 只保留在 backend 私有 builder 與測試
seam，不再由 HTTP、SSE、MCP 或 OpenAPI 接受/宣告。

台股完成日線 Swing research 沿用同一 v4 selection、CapabilitySpec.paths、query planner
及市場 reader。首版以 `target.type=market, market=TW` 明示股票及 10/15 交易日參數；
有界 subset 的 coverage、sample-only、排除原因、receipt cutoff 與 owner revisions 隨 evidence
保留，不推廣為全市場。數值方案由既有 Market pure evaluator 計算，Decimal 以字串保留
精度，缺成本保持 unknown；proposed 不推導 trigger 或 execution。事件／法規只讀既有
cache，沒有後端報價、券商券源與資金證據時維持 unknown。窄 field projection 保留品質
限制；reader 不 refresh、不建 Journal、不寫 DB。Public MCP schema 由既有 snapshot
generator 產生，Source 接線完成與 running Backend／external MCP adoption 分開驗收。

US canonical quote 的 previous close 與 change reference 由 Market Truth 選取。AI compact
projection 保留 exact reference 的 null、reason、trade date 與 price basis；不得用 latest cached
Daily 回填被拒絕的 reference。無日期證明的 provider metadata 只作 hint，不能因 HTTP／MCP／AI
投影而獲得日期或 decision usability。Quote API 的新增診斷欄位為 additive；v4 envelope 不變。

US 指定歷史日期的 `quote.snapshot` 與 `intraday.bars` 可同時選取：quote 使用 canonical Daily 的目標交易日與前一交易日，不以當前 quote 或最後一根 partial intraday bar 替代收盤；盤中讀取保留指定日期、逐分鐘 coverage、partial 與來源限制。Data Quality 完成最終 confidence cap 後，localized confidence label 與回答文字必須由同一最終值重新呈現。

US historical intraday 的 `fill_state` 由 capability contract 依 canonical coverage、completed-session eligibility 與 resolution registry 建立。Fill partition 與 refresh reconciliation 共用此滿足條件；`latest_completed_session` 不代表分鐘資料完整。Quality projection 保留 historical fill requirement，且不得抬高來源的 `decision_usable=false`。Historical continuation 保留並綁定 trade_date、session_scope 與 interval；cache-only 可展示補洞動作，但不執行 provider I/O。完整歷史資料可 satisfied，同時仍維持非即時與非交易決策證據。

TW Base-1m 亦由 market owner 判定 completed-session repair eligibility，透過同一 capability manifest／fill plan 提供指定日期的有界補資料。`series_coverage` 保留 canonical 缺口與 snapshot 狀態；TW continuation 綁定 trade_date 與 intraday_interval。Quote-only reader 的禁止外部 IO 不阻止明示授權的 intraday materialization command，但 command 不擴張至其他資料域；cache-only 不 dispatch。`require_live` 不能用 completed-session repair 滿足，稀疏分鐘資料不得因 acquisition 成功改標完整。

台股指數的 `technical.indicators` 與個股共用 capability／v4 projection。Index context
直接投影 TaiwanChartService 同一 bundle 的 technical 結果，沿用 calculation window、
參數、warmup、input quality、revision 與 lineage，不另算 RSI／MACD。Completed cut
由 Technical owner 的 decision_bar_count 決定；當日日線及形成中的週／月線分列
current_partial，維持 decision_usable=false。指數價格單位是 index_points；缺值仍為 null。
明確的指數技術指標／日 K 問句依使用者詢問展開 selection，不將一般指數概況的
market.breadth 預設要求混入；明示廣度與 caller selection 仍維持原要求。
共用 response budget 的 technical point 摘要仍保留 completed／partial 標籤、
decision denial、price／volume applicability、observation revision 與限制；
不能只留下形成中數字而刪除其不可用於決策的資格。

按需技術 snapshot 的 `shared_evidence_version=tw.technical.shared.v1` 允許品質物件內的
`shared_ref` 遞迴指向同一回應的 `shared_evidence`。Reference 是該儲存物件 canonical JSON 的
SHA-256；展開後保留完整逐方法資格、範圍、原因及未知值。直接可讀的 status／decision_usable
不替代完整品質。數值 completed／current_partial、read_scope、parameter_contract、catalog
與 read_page 保持原值，shared map 不跨回應快取。Legacy full 無 bounded read_scope 時維持原形態。
共享只在計入 table entry 與 admission stub 後能減少 UTF-8 bytes 時採用。父物件共享後僅剩
一次引用的品質物件會無損放回 inline；受影響的祖先 reference 重新計算 content hash。
這是同一回應內的序列化選擇，並不刪除品質、改變資料 revision 或增加持久 cache。
專用 Workspace research GET 的 technical 投影接受同一計算範圍、basis、anchor、partial 與
detail sections；timeframe 決定週期。省略參數不覆寫 cursor 已固定的選取。這些新 scope 不適用
full/workspace report，顯式傳入時回輸入錯誤，避免把不同計算當同輸入 parity。

## 架構原則

台股廣度沿用 indices summary 已選定的 `breadth_lanes`。官方日彙總待發布時，AI 保留
pending／pending_release、原原因及各市場證據，不因 `breadth=null` 改報 missing。
任一市場仍待發布時，跨市合計數量保持 null；已發布市場的數量留在各市場 component，
盤中 registered 資料僅保留為診斷，不能補成官方日彙總。

Canonical read selection 不以 external acquisition／fallback permission 為條件；明確排除的能力仍不讀取。`require_live` 可讀取本機 evidence，但必須獨立通過既有 realtime policy，不能把 cache 存在視為即時成功。

TW stock 的 public v4 selection 由 `capability_resolution_registry` 編譯為 `capability_graph`，在同一 logical `omi.ask` 執行 selected readers、必要 trust metadata 與 read dependency closure。Read nodes 與 fill operations 分開宣告；read 不根據 fill operation 自動 acquisition。Compact／standard／full 使用同一 graph 與 canonical market readers，差別由 output projection、fields、limits 與 byte budget 處理；wide selection 只合併 graph，不回退 monolithic standard context。`data.freshness` 只讀 selected datasets 的 freshness，不隱含完整 source health 或跨市場資料。

既有 quote `reader_fetch` command 由 ask orchestration 在 graph 前呼叫 canonical acquisition owner，僅限明確選取、server 允許 external fetch、非 cache-only、啟用 before-answer refresh 且 command/fetch budget 非零的 request；graph 本身仍不 acquisition。取得失敗保留警告與 canonical cache 的原始品質限制。

Graph 在 request 內循序執行且去重；相同輸入的 TaiwanBarService 讀取可在該 request 內共用，不建立持久 cache。每個 read node 在同一 thread 擁有獨立 read-only Session／transaction，SQLite VM execution 與 lock wait 受 deadline 約束。Pure Python 計算依 canonical row／iteration limits 有界，deadline 在返回時檢查，不宣稱可強制中斷任意 Python code。Node timeout／error 保留其他 evidence，透過 missing、limitations 與既有 quality gate 降級；必要能力缺失仍可 blocked。Debug `execution.query_plan.read_execution` 記錄 planned／actual nodes、狀態與耗時，tool_runs 不代表所有普通 reader 工作。既有 freshness guard、brief／report owner 使用同一份 pre-read evidence；另行授權的成功 fill 後才重讀同一 graph。`continuation.fill_plan` 繼續代表 acquisition，不是 payload pagination。

ReadExecution 的逐 node 診斷保留既有 `duration_ms`，並附加同值 `wall_ms`、當前 thread 的 `thread_cpu_ms`、connection acquisition／PRAGMA 的 `connection_setup_ms` 與 reader callback 的 `reader_ms`。未進入的階段為 null；耗時含該階段失敗前的時間，node wall／CPU 亦涵蓋 cleanup。SQLite 失敗只公開 driver 的整數 `sqlite_errorcode` 與相符的已知 `sqlite_errorname`，不公開 SQL、參數、rows 或原始 exception 字串。這些欄位沿同一 `execution.query_plan.read_execution` 投影；不改 deadline、freshness、quality 或讀取／acquisition 邊界，wall 與 CPU 差值本身不能判定等待原因。

市場 Human Answer 由既有 answer composer 渲染同一份 selected canonical evidence，再進單一 v4 projection。Breadth、指數與盤中 ranking 不另讀 snapshot；排名保留時間、metric 與 eligible／universe 的有限樣本限制。非 `evidence_only` 的 `answer_ready` 需在最終 response budget projection 後仍有實質文字；`response_ready` 只代表回應已完成。必要盤中 bars 不可用時，intraday 主結論與 action synthesis 必須由 canonical quality 降級，完成日線只作有日期的背景。

TW current quote 與 completed daily technical structure 的跨日融合，只接受 backend 已分類的 expected session-date relation，且 target、日線 timeframe、completed snapshot、raw-unadjusted basis 與 daily lineage 相符。此例外不要求 caller 額外選 `daily.ohlcv`，也不提升原本 stale／unusable technical evidence。

TW `tw.technical.indicators.v4` 若附有頂層 corporate-action contract，capability coverage 讀取 technical owner 頂層的已收盤分析 coverage／corporate-action coverage，不以遞迴遇到的第一個週期或 `current_partial` coverage 取代。沒有個股 corporate-action contract 的指數不套用此規則。每個週期與形成中投影仍保留各自的 coverage、暖機與 decision 限制；頂層 unknown／missing／partial 或 owner decision=false 不因形成中資料完整而被提升。HTTP／SSE／MCP 共用此 v4 quality projection，沒有新的 consumer 判斷或版本分支。

`quote.snapshot` 若附有唯一對應 `selected_candidate` 的候選紀錄，release 判定只讀選中候選及主報價；未選中的歷史收盤候選不可把當前 live quote 降為 pending_release。所有候選仍完整保留供稽核，選中候選本身的 pending_release 也不得被隱藏；未能唯一對應時不套用此例外。

已選取的技術事實文字使用 completed snapshot 的時間／owner as_of，不把含 current_partial 的最大觀測日期標在已收盤指標上。形成中投影與其他週期的暖機限制另列。TW 指數沿用同一 factual composer，呈現已選取報價與技術資料；不套用沒有指數證據的個股評分摘要。若必要分鐘資料不足，盤中限制優先，但仍保留有日期的已收盤技術背景，且不產生進出場建議。

已授權的 TW／US 個股 external refresh 執行可在
`enable_market_refresh_priority` 啟用後，向 jobs transaction owner 登記有限時效的
foreground demand。EOD scheduler 在既有 provider／release／quota 邊界內優先調度；
不改變 capability 或 provider 選擇。`execution.tool_runs[].repair_priority` 與既有
job identity 在 compact projection 中保留。cache-only／禁止 external fetch 的請求
不登記需求。此功能需要對應 migration，預設關閉；目前消費者是 Daily EOD，並不
表示所有資料集已完成優先隊列整合。

OMI backend 是 target resolution、capability registry、資料 freshness、
bounded refresh、tool orchestration、AI reasoning、decision readiness 與
outward projection 的唯一 owner。Frontend、MCP、Kuro 模型與其他 consumer
都使用同一份 contract；consumer 只選擇所需資料與輸出用途，不重建市場語意。

Kuro 是一般模型 consumer。OMI 回傳結構化市場 evidence 與 decision；Kuro 端
負責可朗讀稿、persona、語氣、斷句、呈現與 TTS。OMI 不提供 Kuro、桌寵或語音
專用 response shape。

「單一出口」是單一業務語意 contract，不是把所有 API 或所有資料塞進一個巨大
response：

| 平面 | 對外入口 | 用途 |
| --- | --- | --- |
| Decision plane | `POST /api/ai/ask`、`POST /api/ai/ask/stream`、MCP `omi.ask` | 問答、選取資料、決策、限制與續補 |
| Data plane | `/api/market/*` 與 market services | 圖表、表格、資料探索及 backend AI tools |
| Operations plane | `/api/system/*`、jobs、scheduler、settings | runtime、provider health 與維運 |

```mermaid
flowchart LR
  C["Frontend / MCP / Kuro model / external model"] --> A["omi.ask v4"]
  A --> R["target + multi-intent resolution"]
  R --> S["capability selection + bounded query plan"]
  S --> L["cache readers + trusted granular refresh"]
  L --> F["freshness + realtime validator"]
  F --> D["decision core"]
  D --> P["bounded v4 projection"]
  P --> C
  F --> M["manifest + selective fill plan"]
  M --> A
```

HTTP body、SSE `final` 與 MCP result 必須保留相同 envelope 語意。Transport 可以
不同，但 `ok`、`request_status`、target、readiness、freshness、limitations、
fill plan 與 error 不得分叉。

Capability payload 明確回報 `unsupported`／`unavailable` 時，quality 與 manifest
保留該 availability outcome、owner reason code 與不可用事實；底層 observation 的
`current`／`delayed`／`stale` 僅保留在 freshness axis，不得將無 producer 的 metric
提升為可用資料。`unsupported` 不建議或宣稱可立即 refresh。

## Request v4

```json
{
  "contract_version": "omi.decision.v4",
  "question": "2330 的趨勢與最新報價，可以怎麼規劃？",
  "target": {
    "type": "tw_stock",
    "id": "2330",
    "market": "TW"
  },
  "intents": ["analysis", "data_freshness"],
  "mode": "brief",
  "output": "decision_with_evidence",
  "realtime_policy": "prefer_live",
  "selection": {
    "include": [
      "quote.snapshot",
      "technical.structure"
    ],
    "optional": ["intraday.bars"],
    "exclude": [],
    "fields": {
      "quote.snapshot": [
        "price",
        "change_pct",
        "quote_time",
        "fetched_at",
        "provider"
      ]
    },
    "limits": {
      "intraday.bars": 60
    },
    "max_response_bytes": 65536
  },
  "allow_llm": false,
  "allow_write": false,
  "allow_external_fetch": true,
  "tool_budget": {
    "max_calls": 4,
    "max_external_fetches": 2,
    "max_total_seconds": 25
  }
}
```

### 資料選擇

- `output`：`evidence_only`、`decision` 或 `decision_with_evidence`。這是資料
  用途，不是 consumer profile。
- `realtime_policy`：
  - `cache_only`：不得為即時性呼叫外部 provider。
  - `prefer_live`：可在 trust 與 budget 允許時補 live；失敗時保留可用 cache，
    但必須揭露 stale/delayed。
- `require_live`：選定的即時 capability 未達 live 時，明確標記 policy 未滿足。
- 台股 `intraday.bars` 在 `prefer_live` 且 `fallback_to_cached=true` 時，已可用的
  canonical partial evidence 可以完成回答；`tw.refresh_intraday_bars` 的 pending
  JobRun 保留於 execution tool runs，不單獨將回答改成 background_in_progress。
  Coverage、missing、repair_recommended 與資料限制仍保留，require_live 不放寬。
- `selection.include` / `required`：必要 capabilities。
- `selection.optional`：可用時包含，不足時不阻塞整個要求。
- `selection.exclude`：明確排除；`target.identity` 與 `data.freshness` 仍由
  backend 保留為最小 trust metadata。
- `selection.fields`：只能選 capability registry allowlist 中的欄位。
- `selection.limits`：每個 capability 的 bounded row/item limit。
- `selection.max_response_bytes`：outward response hard budget；backend 仍會套用
  server-side 上下限。

自然語言 selection inference 將「不要用昨日日 K 冒充今天分 K」視為替代限制，
不把其中提到的資料誤當成正向要求或整個 domain 排除。明示的 v4 selection 優先；
市場大盤、廣度、量能與熱門族群可合併選取，排行、Price Map 與 auction aliases
各走既有 capability。只要量能或族群時不隱性追加法人排行。

Response budget 不得悄悄移除 required capability 的 explicit fields 或所需 rows。
未明示 byte budget 時，必要 evidence 可在 capability contract 的 density 上限內適應；
optional context 仍先裁切，明示 `max_response_bytes` 不自動擴張。
若保留 required evidence 後仍超出上限，回 `RESPONSE_BUDGET_TOO_SMALL`。
收盤 presentation events 與 Bar count 分開投影；brief response 保留展示事件與其
cache diagnostics，不能藉收盤事件使 missing bars 變成可用分 K。

Consumer 不得指定 SQL、內部 Python function、任意 provider URL 或無界 backfill。
`/api/ai/tools` 是 public request schema 與 capability catalog 的真相來源，
並包含 registry version 與 capability metadata。Repo MCP
`tools/list` 從此 endpoint 取得 schema，只添加 adapter-local
`include_raw`；backend 無法連線時才使用相容 fallback schema。

舊 `requested_domains`、`excluded_domains`、`market_data_params` 與
`payload_level` 仍可使用，backend 會將它們正規化到 v4 selection。

## Response v4

v4 的固定 sections 是 status、answer、decision、limitations、execution、
continuation 與 error；evidence 使用明確的 bounded projection：

```json
{
  "kind": "omi_decision",
  "contract_version": "omi.decision.v4",
  "ok": true,
  "request_status": "completed",
  "target": {},
  "status": {
    "readiness": {
      "response_ready": true,
      "facts_ready": true,
      "analysis_ready": true,
      "answer_ready": true,
      "decision_ready": true,
      "decision_blocked": false
    }
  },
  "answer": {},
  "decision": {},
  "evidence": {
    "passport": {
      "source_trust": {},
      "upstream_source_trust": {},
      "decision_readiness": {}
    },
    "freshness": {},
    "freshness_by_domain": {},
    "freshness_by_capability": {},
    "slots": {},
    "manifest": {
      "version": "omi.data.manifest.v1",
      "capabilities": []
    },
    "quality": {
      "version": "omi.data.quality.v1",
      "status": "ready",
      "trust_level": "high",
      "trust_scope": "decision_readiness",
      "capabilities": {},
      "fusion": {
        "status": "ready",
        "issues": []
      }
    },
    "realtime": {},
    "data": {
      "quote.snapshot": {},
      "technical.structure": {}
    },
    "source_refs": []
  },
  "limitations": {
    "missing": [],
    "warnings": [],
    "provider_failures": [],
    "supplemental_context_gaps": {
      "scope": "unselected_capabilities",
      "affects_selected_quality": false,
      "missing": [],
      "warnings": []
    }
  },
  "execution": {
    "selection": {
      "version": "omi.capability.selection.v2"
    },
    "capability_catalog_version": "omi.capability.registry.v3",
    "query_plan": {},
    "tool_plan": {},
    "tool_runs": [],
    "refresh_reconciliation": {
      "version": "omi.refresh.reconciliation.v1",
      "attempted": false,
      "capabilities": {},
      "remaining_action_ids": []
    }
  },
  "continuation": {
    "fill_plan": {
      "version": "omi.fill.plan.v1",
      "plan_id": "",
      "actions": [],
      "deferred_actions": [],
      "partition": {
        "version": "omi.fill.partition.v1",
        "selected_capabilities": [],
        "already_satisfied": [],
        "actions": [],
        "jobs": [],
        "deferred": [],
        "unfillable": [],
        "not_applicable": [],
        "complete": true
      }
    }
  },
  "error": {},
  "compatibility": {
    "public_contract": "omi.decision.v4",
    "legacy_contracts_accepted": false
  },
  "projection": {
    "version": "omi.response.projection.v1",
    "truncated": false,
    "trimmed_fields": [],
    "trimmed_lists": {},
    "omitted_capabilities": []
  }
}
```

v4 不再把 legacy `result` 複製到 `evidence.result`。未選取 capability 不會出現在
`evidence.data`；超過 byte budget 時，以 omission metadata、limitations 或
continuation 表達，不靜默回傳完整大包。

### 欄位責任

- `status`：request outcome 與 readiness 的唯一 canonical 判定。
- `answer`：backend 的 consumer-neutral 摘要；不等同特定呈現稿。
- `decision`：情境、進場/等待/失效條件、反證、風險、價位與部位結構。
- `evidence.manifest`：每個選定 capability 的 required、status、
  `decision_usable`、realtime、欄位、limit 與 payload 是否包含。
- `evidence.freshness_by_capability`：單一 capability 的 dataset、latest、
  expected、release/cooldown 與 refresh 建議。Quality authority 優先使用此層；
  `freshness_by_domain` 只做總覽與缺少細粒度資料時的 fallback。
  對已進入 Market Data Foundation 的資料，這一層以 canonical `DatasetHealth`
  與 `ResolvedEvidenceHealth` 為 truth owner；provider/source health 只保留獨立
  diagnostic。缺少 source-health row 代表 provider diagnostic unknown，不得把已
  healthy/current 的 canonical dataset 改判為 missing。
- `evidence.quality`：availability、freshness、completeness、release phase、
  temporal alignment、unit、continuity、facts usability 與 decision usability
  的唯一 canonical 結論；manifest、slots、passport 與 readiness 都引用此層。
  Payload存在不等於coverage complete；`is_full_market=false`的
  `market.sample_ranking`固定為`coverage_status=sample_only`，不得由generic
  payload truthiness升級成complete或decision usable。
  `screening.price_map` 的 coverage 沿用 market owner 對完整 requested universe 的判定；
  partial universe 中仍可存在合格 research rows。其 `intraday_research_usable` 保留
  owner 的獨立資格及 request policy 限制，不因此提升整體 decision／execution usability。
- `evidence.passport.source_trust`：依本次 selected capabilities 的 canonical
  quality 聚合，`trust_scope=selected_capabilities`；不得被未選取的基本面或跨市場
  context 缺口降級。producer 原始 passport trust 保留在
  `evidence.passport.upstream_source_trust`，供診斷使用。
- `evidence.realtime`：即時能力的 session-aware 判定。
- `evidence.data`：只包含選定且通過 field/limit projection 的資料。
- `limitations`：selected capability 的 missing、realtime policy 未滿足、warning
  與 provider failure。未選取的基本面／跨市場缺口只放
  `supplemental_context_gaps`，並標示 `affects_selected_quality=false`。
- `execution`：selection、tool、trust、budget、diagnostics、cancellation 與
  `refresh_reconciliation`。後者區分 tool call 成功、payload 是否實際進入
  evidence、quality 是否仍受限，以及剩餘 fill action。
- `continuation.fill_plan`：精準補資料 actions；不是全市場 refresh。
  正常 release window 或 no-new-data cooldown 期間不建立立即 action，而以
  `deferred_actions` 揭露 `release_status` 與 `next_eligible_refresh_at`。其中
  `partition` 將每個 selected capability 恰好分到 `already_satisfied`、`actions`、
  `jobs`、`deferred`、`unfillable` 或 `not_applicable` 一組；compact projection
  也必須保留這份 backend-owned 分類。
- `error`：structured business error。Consumer 不得只看 HTTP status。

## Capability 與補資料

AI 可依研究需求自主發起既有授權的 refresh／fill／continuation，不必逐次詢問。正常市場刷新取得來源所能提供的最新有效證據；歷史補齊涵蓋 Consumer 所需日期與指標視窗。單次 budget／action count 是請求邊界，不是整體需求上限；可恢復缺口由原 owner 接續，完成後正式讀回。確實不可取得時回報原因與終態，保留原有 trust 與 cache-only 契約。

下列為 capability 語意示例，實際清單以 executable registry／runtime schema 為準：

- 共用：target identity、quote snapshot、intraday bars、daily OHLCV、
  technical structure、source health、data freshness。
- 台股：三大法人、融資券、券商分點、股權分散、營收、財報、跨市場 context、
  market breadth。
- 美股：quote/intraday、daily price、technical indicators／structure、SEC company facts，以及market scope的六指數`market.indices`；technical quality會保留raw price basis、corporate-action coverage、warm-up與decision-usability限制。US Index Daily沿用同一Canonical OHLCV與Shared Technical Engine，但volume與company corporate actions明示`not_applicable`；不得套用equity shares／corporate-action completeness規則，也不得以`0`取代不適用值。六指數aggregate固定組合`^GSPC`、`^DJI`、`^IXIC`、`^NDX`、`^SOX`、`^VIX`既有Market Truth，逐項保留selected provider/source、provider snapshot freshness、trade recency、current-session identity、fallback、comparison reference與truth revision；單項缺失維持partial，單項屬於current session但event stale時保留facts、將aggregate `is_current`與`decision_usable`降為false，不得由AI、MCP或Frontend自行選provider或補值。US `quote.snapshot`另保留Backend產生的`session_date_relation`，Data Quality只依該typed relation接受current Quote對previous completed Daily，不得用固定相差一天的heuristic放寬真正mismatch。
- 跨市場 public capability identity 使用 provider-neutral `omi.market.quote.snapshot.v1` 與 `omi.market.bars.v1`；`tw.quote.snapshot.v2`、`tw.intraday.bars.v2`只列入明示 compatibility versions，不得再宣稱為US canonical schema。Refresh tool compact result只代表acquisition diagnostics，AI consumer必須cache-only reread canonical Quote；projection與Data Quality必須monotonic保留upstream typed usability。`technical.indicators`的Daily依賴由resolution registry展開，US圖表所需逐點indicator series與1m／5m／15m aggregation均由Backend Shared Technical Engine產生，Frontend production path只投影，不重算成第二份truth。

美股current-market projection中的相容欄位`previous_close`仍只接受exact expected completed-session的resolved Daily。`change`與`change_pct`則必須使用Backend明示的`change_reference_price`：盤前／正常盤為`prior_regular_close`，盤後為exact finalized `current_day_regular_close`；`change_reference_type`、trade date、source與status必須一併保留。Quote provider payload內的previous close只能留在diagnostic evidence；所需reference缺失時outward值維持`null`並揭露對應limitation／reason code，HTTP、AI、MCP與Frontend不得自行從Quote、Intraday history或時鐘推導替代值。
- Crypto：ticker/quote、OHLCV、order book、derivatives。

Generic 台股 quote intent 只預設要求 `quote.snapshot`；`quote.session_close` 只有
在 explicit selection 或問題明確要求今日／當日／盤後 completed-session close 時
加入。Session close 不得成為所有 quote 問題的隱性 blocking dependency。

`quote.session_close`可攜帶closing-match volume與session cumulative volume，但price、volume、official release與reconciliation仍是不同axes。`quote.order_book`的`available`可以表示live book或明示的closing-session snapshot；Consumer必須讀`live_available`、`snapshot_available`、`snapshot_semantics`、`snapshot_trade_date`、`snapshot_session`與`snapshot_decision_usable`，不得把盤後snapshot說成即時掛單或decision-ready evidence。

`CapabilitySpec.paths` 是 outward capability projection 的唯一 executable path
owner。`capability_projection_registry` 的 advertised projector 必須由這組 paths
派生；shadow producer（例如 advanced technical shadow payload）不得另建一套可
advertise 的 production path vocabulary。

缺資料或 stale 時，backend 只為該 capability 建立一個 deterministic
`action_id`。Action 說明 target、operation、fields、limit、預估 calls、
timeout、是否寫 cache、是否需 external fetch，以及可重新呼叫 `omi.ask` 的
`invoke.arguments`。

Consumer 若要執行其中一項，必須回傳同一 `plan_id` 與選定
`selected_action_ids`：

```json
{
  "contract_version": "omi.decision.v4",
  "target": {"type": "crypto_asset", "id": "BTCUSDT", "market": "CRYPTO"},
  "selection": {
    "include": ["crypto.order_book"],
    "limits": {"crypto.order_book": 20}
  },
  "allow_external_fetch": true,
  "continuation": {
    "plan_id": "plan_...",
    "plan_action_ids": ["fill_..."],
    "selected_action_ids": ["fill_..."]
  }
}
```

Backend 會驗證 `plan_id`、完整 `plan_action_ids`、selected subset，並重新依
target、selection 與 registry 驗證 selected action ID；未知、跨 target 或非
executable action 會被拒絕。TW、US 與 crypto 都使用 capability 級規劃；
單一缺口不得觸發全資料、全市場或所有 provider 刷新。Action 中的 `operation`
是 backend-owned operation，不表示 consumer 可以直接呼叫內部 agentic tool。
`continuation.selected_action_ids` 最多 8 個；runtime、OpenAPI、backend tool schema
與 MCP schema 使用相同限制。

`allow_external_fetch=true` 或 standalone adapter 的
`refresh_if_missing=true` 代表允許主規劃器在 budget 內嘗試 bounded refresh，
不是「同一次請求自動執行所有 fill action」的保證。Consumer 應以
`execution.refresh_reconciliation` 判斷實際 attempts 與 outcomes，再以
`continuation.fill_plan` 判斷仍可補哪些能力。成功 tool call 若沒有可投影
payload，仍保留 fill action；成功且 payload 已進 evidence 時，不重複建立同一
action。

Background `ai.tool_refresh` 由 `GET /api/ai/refresh-status/{job_id}` 與 MCP
`omi.read_refresh_status` 提供 redacted operational contract。它只公開 operation、
produced capabilities、bounded progress/result summary、evidence rebuild 狀態與
cache-only `resume`。`operation_status=completed` 不等於 evidence 已更新；caller
必須在 `evidence_status=rebuild_required|partial_rebuild_required` 時以 `resume`
重建 evidence。未知 job、非 AI refresh job 與不可公開 job 使用相同 predictable
404，避免 job enumeration 或 request payload 洩漏。

台股法人、融資券與股權分散分別使用
`institutional_trade_daily`、`margin_trading_daily` 與
`shareholding_distribution_weekly` freshness；單一 weekly stale/pending
不得污染同一 chips domain 的其他 capability。TDCC weekly observation 以
可見的保守 release window 推進 expected date；無新資料的 refresh 會留下
bounded cooldown，而不是立即重複抓取。

## Realtime contract

`current` 不等於 `live`。即時判定同時考慮：

- 帶 timezone 的 provider event time。
- backend received/fetched time。
- provider/source 與 quote semantics。
- 市場 session、regular/extended/closed 或 crypto continuous。
- age、delay window 與 stale threshold。

Canonical states：

- `live`
- `delayed`
- `stale`
- `latest_completed_session`
- `final_snapshot`
- `unavailable`

台股/美股休市時，最新已完成 session 可以用於分析，但不會冒充 live，也不會因
`require_live` 自動排出無意義的休市刷新。Crypto 24/7 必須同時通過 event time
與 received/fetched time；舊 timestamp 不會因 provider 標記 `current` 而升級。

每個 realtime assessment 至少提供 state、status class、policy 是否滿足、
decision usable、refresh 是否建議/可行與 reason。未滿足 `require_live` 會進入
`limitations.missing` 與 `warnings`。

## Trust、付費 API 與 side effects

- `caller_profile` 只供識別與 logging，不構成信任。
- `allow_external_fetch`、`allow_llm`、`allow_write` 是 caller intent，
  最終權限由 server-side trust policy 決定。
- 外部 refresh 必須受 capability target、provider policy、call count、timeout、
  response limit、cache write 與 telemetry 約束。
- LLM analysis/report 需要 `allow_llm=true`；報告/記憶寫入另需
  `allow_write=true`。
- Provider/LLM 的 timeout、rate limit、credential failure 與 fallback 必須出現在
  `tool_runs`、`provider_failures`、`warnings` 或 `error`。
- 允許付費 API 不表示可以無界消耗；實際付費 smoke 仍需明確 cost budget。

## Transport semantics

### HTTP

HTTP 2xx 只表示 request 已成功傳輸與解析。Business outcome 讀：
`ok`、`request_status`、`status.readiness`、`limitations` 與 `error`。

### SSE

`final` 是完整 canonical envelope；`done` 只描述 stream transport completion，
不得取代 `final`。

### MCP

`omi.ask` 與 `omi.ask_stream` 是 thin adapter。Structured business rejection
仍是成功傳輸的 MCP result，`isError=false`；只有 protocol、transport、
serialization 或 adapter internal failure 使用 `isError=true`。

`include_raw` 是已棄用但仍可傳入的 transport flag；v4 下不得投影或重組
canonical envelope。Payload 大小只能由 backend selection 與 byte budget
控制。

`projection.truncated=true` 時，`trimmed_fields`、`trimmed_lists` 或
`omitted_capabilities` 至少一項必須非空。`trimmed_lists` 記錄 available 與
returned 數量；warning 只描述實際發生的裁切，不會在
`omitted_capabilities=[]` 時要求 consumer 查看不存在的 capability omission。

Brief 模式的 byte budget 先裁切 execution diagnostics，再把 selected evidence
降為 capability-aware summary；`daily.ohlcv`／`intraday.bars` 保留計數與最新一
筆、券商分點保留 Top 3、技術面保留 selected analysis 與關鍵價位。摘要 payload
以 `projection_level=summary` 標示，核心 evidence 只有在摘要化後仍無法滿足 hard
budget 時才會進入 `omitted_capabilities`。

Series projection 共用 pure temporal helper 排序與選取最新點；Daily history 先排序再裁切，
同一 evidence snapshot 的 latest identity 不隨 requested limit 改變。摘要保留 canonical
bar timestamps；若 Daily latest point 與已提供的 selected event／明示 latest date 矛盾，
以 `DAILY_LATEST_POINT_TEMPORAL_MISMATCH` 阻擋 latest summary，不另行推算 session 或 freshness。

`selected_source_health` 必須有 resolved／selected projection 的 provider 與 resource 證據，並符合 request target；capability/domain 的文字相關性只界定需求，不證明 provider 已被選中。未選中的 eligible/stale provider 留在 `supplemental_source_health`，完整 source-health evidence 與歷史 provider events 保留；缺少 selected identity 時不可猜測 selected。

`diagnostics.source_health` 使用逐級降級：完整 entries → summary 加 20 筆問題 →
summary 加 5 筆問題 → summary only。其 summary 明確分離
`total_entry_count`／`returned_entry_count` 與
`total_problem_count`／`returned_problem_count`；snapshot freshness 依
`checked_at` 計算，1 小時內為 current、1 至 24 小時為 stale、超過 24 小時為
expired。

Rejected target 使用精簡 v4 envelope：requested target 會標
`identity_status=unresolved`，manifest 只保留 blocked 的
`target.identity`，不建立 quality 大包或無效 fill actions，也不啟動 tool。

## Public v4 邊界

- 所有 in-repo 與外部 consumer 使用 `omi.decision.v4`。
- 明確傳入 `omi.decision.v3` 或 `omi.ai.ask.v2` 會在 public request validation
  階段拒絕，不會靜默轉換。
- v4 目前由既有 decision pipeline 經 backend-owned v4 canonicalizer 投影；
  這是 private implementation detail，consumer 不得依賴 predecessor 或
  source contract metadata。
- Public `omi.decision.v4` 不得隨意 breaking；改變既有 consumer contract 必須有明確 impact、版本或 migration window、cutover 與 removal gate。Backend private predecessor／builder 不屬於 public API，不因曾有 caller 就自動永久相容。任何暫留 seam 都必須有明確 owner、reason、scope、consumer、sunset condition、removal gate、negative test 與必要 architecture debt，且不得擴張成新的 caller contract。
- Private seam 的最後已記錄狀態由 [`CurrentImplementationState.md`](CurrentImplementationState.md) 導航；source inventory 由 tests／architecture debt 提供，不在本文件固定列舉。

Temporal evidence 必須遵守 [`MarketTemporalContract.md`](MarketTemporalContract.md)：Market Session、item finalization、authority、release、reconciliation 與 freshness 分別輸出。`official_final` 若存在只能是保留 constituent fields 的 derived label，不是混合 session／release 的 primitive enum。

## 程式所有權

| 責任 | 位置 |
| --- | --- |
| Capability registry、selection、manifest、fill plan | `backend/app/ai/capability_contract.py` |
| Canonical data quality 與 fusion gate | `backend/app/ai/data_quality_contract.py` |
| Realtime validator | `backend/app/ai/realtime_contract.py` |
| v4 envelope 與 payload budget | `backend/app/ai/decision_envelope_v4.py` |
| 私有 predecessor builder 與 readiness seam | `backend/app/ai/decision_envelope.py` |
| Request policy / schema | `backend/app/ai/ask_policy.py`、`backend/app/ai/schemas.py` |
| Scope、multi-intent、query plan | `backend/app/ai/scope_resolution.py`、`backend/app/ai/query_plan.py` |
| Granular planning / execution | `backend/app/ai/agentic_planning.py`、`backend/app/ai/agentic_execution.py` |
| HTTP/SSE | `backend/app/routers/ai.py`、`backend/app/ai/streaming.py` |
| Public schema catalog | `backend/app/ai/tool_catalog.py` |
| Repo MCP adapter | `agents/omi_mcp_server/server.py` |
| OMI Dock consumer | `frontend/src/components/OmiAskDock.tsx` |

## 驗證要求

合法且 target 已解析的 `background_in_progress` 保留 request validity、target、safe tool progress 與 job／poll reference；背景工作未終止時 `execution_completed=false`。既有 cached evidence 的 usability 仍受原 policy／quality gate 限制，pending 不代表資料 ready。Fill plan 的 active jobs 優先保留等待資訊；terminal success／failed 不再列為等待中。Budget projection 同樣保留追蹤欄位，真正 invalid／clarification／unresolved 沿原拒絕路徑。

Quote summary 保留已存在的 `cumulative_trade_value` 與整組 `cumulative_trade_value_evidence`，包含獨立 event／freshness clock；不重算或提升 stale amount。TW 分 K fill invoke 與 cache-only resume 明示公開 `analysis_horizon=intraday`，仍經既有 trusted external-fetch policy 與 continuation binding 驗證。

`technical.indicators` 的時點 metadata 僅使用分析本身的 as_of／完成日及明確 analysis lineage clock；歷史 corporate-action 事件不充當當前時點，缺 clock 保留 null。Watchlist ranking／radar results 的 selection limit 保留既有排序前端與實際 returned_count，total ranked／matched 不變；時間序列仍保留最新端。TW canonical Quantity 單位沿 technical／signal／ranking row 投影傳遞，不由 AI 補猜或轉換成交量。

Intraday payload 的 `is_partial=true` 與 canonical partial coverage 是硬性降級訊號；回傳片段 continuity 與 transport trimming 不得將它升格 complete。Required intraday 不可決策時，analysis readiness 不得重新升格。Market chips capability 的 aggregate 與 per-stock 欄位沿現有 owner 名稱輸出，不可因 registry 欄位過時而只留下 status。

`market.volume_state` 的 capability coverage 沿用 owner 的 trade_value_coverage_status；consumer projection coverage 仍獨立。Resource daily／intraday 各自發布最新 relevant bar event time 與 interval health，receipt 不改寫 event clock，合讀舊分 K 不使 daily freshness 降級；watch_only、delayed、interval mismatch 與未確認單位仍保留。

Taiwan intraday demand 的 terminal partial 可以同時保有 cached evidence 與 acquisition error。
Refresh status 公開 allowlisted last_failure reason／stage／subphase／exception type／attempt，
不輸出原始訊息、stack 或 private payload；不明 physical HTTP／寫入數保持 null。
Gateway 已知的 post-acquisition external-call 數可保留，仍須 canonical reread 才能宣告 ready。

單股 intraday Source Health 的 resolved coverage 使用與 1d chart 相同的 TaiwanBarService read 與 series identity；latest provider storage 僅作診斷。Acquisition selection 另列 selected/not_selected 與 bounded plan reason，不與資料新鮮度合成單一狀態。

Quote/depth observation 的 auction 歸屬依 event time 判定，presentation clock 不可重分類舊 regular depth。Session/official close 是独立 evidence；其成立不得清除舊 snapshot 的 stale 標記。

台股 Technical 的 canonical series 同時輸出 `input_quality` 與 `decision_usable`：適用指標的 required bar count、計算範圍內交易日連續性與 bar eligibility 共同限制下游。資料筆數足夠不代表日期連續；下游可以保留已知 facts，但不得把明確不足的 technical evidence 升格為 analysis-ready 或正式評分。缺少可用個股跨市場證據時，市場因子僅供背景，方向為 unknown、score 為 null。

Market chips projection 與 Source Health 共用 calendar release window 的 expected trade date 判定 freshness，不能因為有資料便標為 current。Quote bundle 的 provider attempts 分 capability 保留；depth acquisition 不得改寫 cached quote 的 provider provenance。

台股 `quote.snapshot` 的頂層 price／OHLC／event time 保留 snapshot evidence；其中 `current_price` 是獨立 resolved current-price 物件，帶有來源、時間、freshness 與拒絕原因。其 value 只接受 Market owner 合格的 `decision_price`；canonical 1m、midpoint、stale 或前收參考保留在 `research_price`，不能供 PnL／停損或提高 snapshot quality。合法 completed-session close 可供決策估值，但不具 execution usability。HTTP/SSE/MCP 均由同一 capability projection 傳遞；不新增 price alias 或 consumer-side fallback。

公開行情 scope 不授權讀取 Account。`ask` 只有在明示個人持倉需求、`position_risk_decision` intent 或 portfolio scope 時，才可查詢 saved position context；未解析完成的 target 不查詢。Caller 已提供 position context 或自然語言假設成本時，不自動補入私人持倉。`data_only`／`evidence_only` 本身不構成 Account 意圖；均價、機構持股或一般 quote 能力也不構成授權。真正 portfolio capability 仍走既有 portfolio scope／Account owner。

`market.breadth.auction_breadth` 來自 canonical indicative companion，各市場有自己的 lineage、時間、coverage 與 freshness。盤前 generic overview 將正式成交尚未開始與試搓廣度分開呈現，不將 indicative counts 寫入 actual fields。

`screening.intraday` 與 `market.hot_groups` 的 additive `lane` parameter 由 executable registry 擁有。兩者沿用 `TaiwanIntradayStockState`，在 market owner 內共用 indicative observation normalization、eligibility 與原有 coverage/freshness 門檻；不新增 provider、cache 或 ranking service。Screening 未指定 lane 時仍為 actual，盤前 actual screening 明示 not_applicable；Hot Groups 未指定 lane 時由 market owner 在盤前選 indicative，正常盤及完成交易日維持 actual。明示試搓的自然問句選 indicative；正常盤不把舊 auction 當目前行情。

Indicative return 取已留存的 indicative match price 與同筆 canonical state 的 provider reference，保留交易日、event/receipt time、provider/source 與 raw receipt lineage。Rows/groups 明示 provisional、price semantics、coverage/exclusions，decision/execution usability 固定 false；成交量、成交值與 5/15 分鐘報酬等 actual-only metrics 保持 unavailable。族群 membership 沿既有交易所產業及 user-curated watchlist，不由 AI 猜測。漲跌停相關問句只能呈現試搓變化，不能據此宣稱正式漲跌停。Screening/Hot Groups 的 ranking-facts 軸不取代 decision gate。Legacy dashboard breadth 仍須等待正式 session acceptance 後才移除。

Dashboard hot-group projection 同樣保留 canonical lane、price semantics、observation freshness、lineage 與 execution usability；不自行重算排名資格。存在試搓價格但未通過 lineage/freshness gate 的觀測保留 coverage/exclusion，不進入排名。Public ask 與 dashboard snapshots 分別由既有 generator 從 executable registry／typed contract 產生。

台股 quote component 的明示／NLP selection 驅動相同 bounded canonical quote evidence path。純 quote 問句不擴張成無關日線分析；混合技術需求保留 wider reader，selected quote component 獨立於 `intraday.bars`／`include_intraday` 執行。僅由一般分析自動附帶的 snapshot 不新增 provider acquisition，cache-only 全程純讀。Auction comparison 所需 exchange reference 是既有 quote bundle owner 的同次 snapshot dependency：同一 bounded adapter fetch 後 canonical reread，保留原 event/receipt lineage，且不把未驗證日期的 provider reference 標成昨收。Backend answer composer 呈現 canonical auction 與 market-owned 計算結果，HTTP/SSE/MCP 不各自推導。

台股五檔／試撮的自然語言選擇沿用 bounded quote reader，explicit selection 仍優先於 NLP。
Backend 自動加入的 optional evidence（例如 Atlas 的 `auto_planning` selection）不構成使用者 explicit selection。Planner 先完成自然語言選取，再消耗 automatic planning hint，避免 normalization 將已限定的 Price Map／Hot Groups／intraday ranking 擴張成整個 legacy screening domain；保留 caller exclusions、optional evidence 與 typed parameters。正向需求、否定與替代限制共用中文／英文句界，包含全形問號、驚嘆號與換行。
Market source-health-only read 不附帶建立市場 breadth 或 daily universe；dataset 在 builder 前篩選，limit 同時限制建構資源與回傳數量。受限結果明示 truncated／partial，summary 僅描述已檢查部分，不代表全市場已健康。

Reader 內的 canonical provider attempts 另傳入 refresh reconciliation；它可以回報 provider fetch attempted 而 tool run attempted 為 false，不虛構額外 tool invocation。MCP schema fallback 由 backend public-contract generator 產生；source snapshot 通過不代表外部 client 已 reload。

KR canonical daily 的 gated consumer 使用同一 Shared Gateway resolved series；`daily.ohlcv` 保留 price basis、listing board／venue、coverage／missing dates 與每點 receipt lineage。日期 current 與 venue scope verified 是不同條件；未知 provider venue coverage 不取得 decision usability。History command 必須驗證所需 coverage，不能只因最新一天存在而略過補歷史；補取仍不足時只能保留獨立的 partial facts。

KR intraday bar close 是 market-owned price reference，不能宣稱是獨立 last trade、live quote 或可供盤中決策。Daily close reference 不合成 minute bar 或補造 minute volume。Source Health 的保存快照 freshness 與 `resolved_datasets` 的當前 canonical health 分開；KR dataset 帶有 active reader 與 rollout status，disabled／missing 不得因舊 provider snapshot 正常而升格。所有上述欄位由 v4 共用 projection 保留到 HTTP／MCP。

- Contract：v4 normal、partial、clarification、rejected、timeout、fallback，
  並驗證 public v2/v3 rejection。
- Selection：unknown/incompatible capability、field allowlist、limits、byte budget。
- Fill：TW/US/crypto 單一 capability、單 target、單 provider/operation、
  continuation revalidation。
- Realtime：TW closed、US regular/extended/closed、crypto continuous、
  delayed/stale/provider failure。
- Semantics：multi-intent target 保留、headline/stance 一致、readiness 不過度宣稱。
- Transport：HTTP/SSE final parity；MCP schema、valid call、business error、
  transport error。
- Consumer：Frontend lint/typecheck、MCP tests，以及外部 consumer contract tests。
- Runtime：launcher selected PID/port、`/api/ai/tools`、TW/US/crypto bounded calls、
  payload bytes/latency；付費 LLM 只做一次明確有 cost bound 的 smoke。

TW 純自然 quote/auction 問句的 bounded selection 不被自動 optional 補充（如 Atlas shadow）擴成 standard reader。使用者明確選取的 optional 能力與 mixed quote+technical 維持正常 wider path，selected quote 仍進入同一 canonical quote owner。`market.volume_state` 的 `comparison_identity`、baseline diagnostics/sample dates 與 authority 由 executable capability field registry 投影到 v4 evidence；HTTP typed volume schema 同樣保留，不由 MCP/AI/Frontend 另做 normalization。

Planner 的「盤前」語意以 target market 決定：TW 保留 auction／indicative，US
pre-market 選 quote／intraday 並提供 extended session intent。Answer 的 auction
判斷同樣必須傳入 market；未指定 market 時不把模糊的「盤前」推為 auction。
US 有具體 capability／domain 需求時不套用 vague-stock 的廣泛 required defaults；
technical 的資料品質依賴由既有 dependency layer 擁有，不升格為 user-required。
