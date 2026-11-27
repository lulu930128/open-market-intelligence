# Market Temporal / Evidence Axes Contract

本文件定義 OMI 如何分離市場時間、evidence lifecycle、authority、release、reconciliation 與 freshness。它不建立 universal `TemporalState`，也不以 Markdown 取代 source 中的 typed contract。

## Canonical owner

- Shared typed axes 以 `backend/app/market_data/contracts.py` 為 executable truth。
- Market-specific calendar、session transition 與 release window 留在各 market owner。
- Outward AI／API projection 必須保留正交 axes，不重新壓成單一 readiness 或 finalization 字串。
- 缺少的 axis 優先 additive typed extension；只有改變既有 serialized value、field meaning 或 consumer contract 時才需要 migration／version gate。

## 台股一般交易日 K 的早期研究資格

免費官方 RWD 的同日 OHLCV 若明載僅一般交易，原 Provider／Transaction 可保存
`regular_research` 版本及 scope、Raw Receipt、immutable revision。Regular bucket 的
`final` 不代表正式 EOD 已發布。Repository／SQL／freshness 的預設仍使用正式
15:15 receipt 資格；明示研究讀取可使用已證實的早期版本，並保留
`OFFICIAL_FINAL_PENDING`、一般交易量能範圍與 decision denial。Chart／AI／MCP
投影保留這些 axes；1d bar 的 `include_partial=false` 維持 strict。
早期完整 regular coverage 不完成正式 EOD postcondition；原 15:20 起的取得與修訂
仍由原 EOD Owner 執行。TPEx early availability 未證實時維持原正式路徑。

## 台股官方廣度彙總與時段選擇

官方 published breadth aggregate 與每日 OHLCV 有獨立可用資格。13:30 僅開啟當日
彙總的觀測窗口；不是固定發布時間，也不表示已取得資料。原 OfficialBreadthRepository
驗證 persisted snapshot 的官方 source／reliability、HTTP 200 無錯誤、日期／venue／scope、
非空母體與分類 partition，以及收據 fetched_at 介於該日收盤與 requested_at。
只有通過 Gateway／Resolver 的 qualified published aggregate 可投影為 official_final；
unknown 仍限制 decision_usable，不能當平盤。Event time 表示統計所屬收盤，fetched_at
表示選中收據取得時間；沒有獨立收件證據時 received_at 保持 null，兩者皆不宣稱官方首發。

盤前顯示最近完成交易日的官方彙總；09:00 至 13:30 前（含收盤競價）使用 MIS
當輪快照及實際覆蓋。13:30 起主廣度等待當日 qualified official receipt，缺失時 pending
且觀測數字為 null；MIS 仍獨立保留供診斷。兩種母體不混算，TPEx published scope
包含換股權利證書。日 OHLCV 的 15:15 正式 gate 與 early regular research 資格不變。
Acquisition、transaction 與 reader 共用該彙總觀測邊界；TWSE early regular 回應中已通過
日期／scope／partition 驗證的 published 表可由原 transaction 同批保存，不提升日 K 資格。
Summary、Dashboard 與 Web 共用 backend 選擇；requested_at 必須從入口一致傳遞。

## US daily 修訂與比較基準

美股 16:05／early-close 13:05 是 expected release window，不是 vendor 數值已準確或不可修訂的證明。
Yahoo 當個 exchange date 取得的 daily candle 保持 provisional；已存為 final 的同日 receipt
在 canonical candidate eligibility 層拒用，且不回寫舊資料。較晚 exchange date 的新 receipt
才可作 historical vendor daily candidate。這是保守的歷史資料資格門檻，不宣稱午夜後價格必然正確，
也不把 vendor authority 升為 official。較晚的 OHLCV 修訂經原 transaction 更新為 `corrected`，
保留舊 raw receipt；相同 payload 的新取得時間也有獨立 receipt，原始 receipt 時間不被刷新。

最新 expected completed daily 的 Yahoo evidence，在下一個有效交易日 pre-market 開始後，
若尚未取得該 exchange date 的 receipt，標為 revision check due／stale；週末與休市日不以固定秒數過期。
這個檢查只影響最新 completed-session 需求，較早指定歷史日期不被每日重驗。GET 只投影狀態，
取得較新 receipt 仍須既有明示、限量的 Gateway refresh。新 receipt 通過 lineage、raw basis、
OHLCV quality 與 resolver 選取後才恢復 usability；既有 early-close calendar 保持獨立。

`quote.previous_close` 是 Market Truth `headline_change` 已選定的 exact reference。
Pre-market／regular 使用 expected completed session；after-hours 使用當日 regular close，
不足時為 null + reason，不用前日資料代替。Yahoo metadata previousClose 沒有獨立日期證明，
只保留為 `provider_previous_close_hint`，日期為 null、price basis 為 `provider_default`，
不可作 close role 或計算變動。Typed `USCloseEvidence.trade_date` 只允許這類 hint 為 null；
其他 close evidence 仍必須有日期。Daily comparison 使用 `daily_vs_*`，不把 vendor daily 稱為 official。

## US 形成中日／週／月 K 的展示

US 圖表的 opt-in `intraday_overlay` 由 US market owner 從當日 canonical regular 1m bars 合成，
`point` 保留當日日 K；新增的 `display_timeframe`／`display_point` 將同一期已定稿日線與當日
暫定資料合成日／週／月最後一根，週以週一、月以一日為 key。Consumer 僅按 key 替換顯示，
並依 backend daily／intraday／calendar revisions 重讀。`points`、research／AI／Tape 仍使用
原已定稿資料；形成中的同 key 不配上舊 finalized indicator。舊版僅日 K overlay 的展示仍相容。
正常時段開始前、指定歷史日期、無合格 regular evidence 或已有當日 finalized daily 時不合成。
盤前／盤後交易不混入 regular OHLC。缺少本期歷史交易日由 `display_missing_trade_dates` 與
limitation 揭露；缺歷史日或任一組成量未知時 period volume 為 null，不將已知小計當完整量。
Overlay 維持 provisional／derived／decision-unusable，保留 intraday freshness、coverage、
release 與 source 限制；GET 不 acquisition、不寫入、不補值。

## 台股指數開盤證據

台股指數的第一個 current snapshot 不自動等於正式開盤。Index minute materializer
可使用同 provider、同指數、同交易日的明示 opening receipt，依其開盤 event time
排除更早的參考點，並以明示開盤值組成首分鐘 OHLC。伴隨收據保有獨立 source、
parser 與 content hash；opening candidate contract 的第一個 component 是該收據，
Transaction 與 Repository 都驗證它，不將 HTTP 收據偽裝成串流。原始收據不覆寫；
既有 minute transaction 可有界重播修正 Bar，derived daily 由相同 canonical Bar 重讀。
缺少有效開盤證據時，Fugle 恰於 09:00 的 index reference 不可直接物化成首分鐘；
等於昨收本身不是排除條件。Receipt／event 不得晚於本次 materialization cutoff。
這項資格不把 vendor 開盤升格為 official daily，也不代表盤中日 K 已定稿。

## Independent axes

台股 current breadth 的 receipt freshness、trade-state resolution 與 last-trade recency 分開投影。`valid_no_trade` 是獨立且有效的 state，不合併 `unchanged`，也不算 provider missing；`unknown_count` 仍保留非方向 partition 以完成 reconciliation。Observation coverage 使用 received/universe，directional coverage 僅使用 classified/universe；含未成交標的時，後者仍是 partial，即使 trade-state resolution 已 complete。

Same-session last-trade cache 必須有原始 event／receipt lineage 與 confirmed cumulative volume。只有當前 volume 與 confirmed volume 相等才可沿用；增加、倒退或缺乏基準皆不沿用。Full-market current-breadth refresh 後的 missing-z rescue 沿用現有 TWSE MIS batch、guard 與 canonical receipt transaction，受 symbol／batch／timeout／backoff 限制，cache-only read 不會觸發。Rescue 只接受同日、時間與累計量未倒退的正式 actual-trade evidence。

當新事件不能驗證 current price，既有 price-state companion 可保留同日最後確認成交，並標記 `current_price_verified=false`；resolver 將它列為 stale，不能補入 current directional counts。通過 unchanged-volume guard 的 `session_cache` 仍保留原 `price_as_of` 與 receipt lineage，`current_price_verified=true` 不表示新事件有新成交；decision／execution 仍依原成交時間判斷。AI 的 `price_decision_usable` 映射 market owner 的 usability；明確 headline denial 優先。缺 headline 的既有 completed-close payload 只由 market owner 映射 session-close 的 explicit decision，或已確認、非 stale 的官方收盤契約，不能以一般 price availability 放行。此相容路徑於 pre-headline close payload 退役後移除，保留 denial／stale negative tests。

空 quote observation 由 `twse_mis_observation` 判定 `NO_SNAPSHOT`／unknown。`AWAITING_FIRST_TRADE` 必須有同日開盤後已知零成交證據；未知 volume 不等於零，盤前試撮保持獨立語意。

MIS breadth acquisition 在既有 cache 保存下一輪 scan cursor；批次失敗後從未完成區段開始，仍維持單輪 deadline、每 venue IO slot 與 backoff。Receipt 的 `scan_start_code`／`scan_next_code` 記錄實際掃描範圍，每輪 coverage 只計該輪收到的 rows，不合併舊輪來宣稱完整。Scheduler 的 breadth derived market-minute／stock-state 更新共用一次 commit；較早 canonical receipt transaction 與獨立 index job 的提交責任不變。

Breadth command 的 acquisition plan 保持原 requested_at；完成後由 aware、單調的
completion clock 推進 `resolution_at`，供 canonical reread 與 outward freshness
projection 使用。Derived minute／stock state 以完成時間檢查資格，event／receipt
時間保持來源值。Cache-only／歷史讀取不推進截止：repository 在 candidate bound 與
provider 去重前排除晚於 requested_at 的 event、receipt、snapshot fetch 及 raw fetch。
MIS parse failure 的內部 batch receipt 可保留原因碼、HTTP status、content type、
response byte count 與 digest；不保存 response body，不增加重試或 provider budget。

Stock-state 的 `event_time`／`snapshot_as_of` 保持 provider event 語意；receipt time 從 component lineage 獨立投影。Group／sector 可保留近期 receipt 內較舊成交的當日方向事實；`breadth_usable` 不豁免 decision、execution 或短期 rolling metric 的 recency gate。

盤前 indicative ranking 沿用 market owner 的有限 observation age policy；試撮資格
不因 latency 必然失效，也不因此取得 decision／execution 資格。Price Map 的 receipt
來自 component lineage，不能將 snapshot event time 當成收件時間；future receipt 或
event 晚於 receipt 的觀測不得取得即時資格。

### 1. Market Session

`MarketSession` 回答「市場現在或 observation 所屬的交易階段」。目前 shared values 是：

- `pre_open`
- `opening_auction`
- `continuous`
- `closing_auction`
- `close_resolution`
- `post_close`
- `closed`
- `unknown`

Market-specific presentation 可以顯示 `regular` 等 label，但不得把 presentation label 反向寫成 shared canonical value。

### 2. Instrument Trading Status

`InstrumentTradability` 回答個別商品能否交易。Market closed 不代表 instrument suspended；No Quote、No Trade、Halted 與 Suspended 不互相推導。

### 3. Evidence-object finalization

Finalization 必須由 evidence object 的 contract 定義，不建立跨所有 evidence 的大一統 enum。

- `BarObservation` 使用 `BarFinalization = provisional | final | corrected | unknown`，描述該 bar／time bucket 的成熟程度。
- `final` 本身不代表 exchange authority、official daily 已發布或 reconciliation 已完成。
- Session-close quote 是獨立 projection contract；它可以有 `resolving`／`session_final` 等 status，但不得因此擴張 generic `BarFinalization`。

台股 index 的 completed daily proxy 可以 `final` 且可供研究，但未獲正式收盤確認時，
`decision_usable=false`。`index_resolution` 擁有 research／decision 資格與 authority 的
一致性；AI v4 保留 source、authority、finalization、provisional 與明確 decision denial。

台股 Market Minute State 的 finalized 只表示該次保存的成熟度，不改寫成交值來源的
事件時鐘。保存分鐘取 `owns_trade_value` component 的原始 event minute；例如 13:32
估算值保存及比較於 13:32，不標成 13:30 官方收盤額。兩市場與歷史樣本仍須同交易日、
同分鐘、相容 scope／semantic／authority 並具完整 lineage。舊 13:30 bucket 搭配
13:32 event 的 row 維持不合格，讀取不重新詮釋或回寫；歷史修復須另有 migration／
backfill 評估與授權。沒有足夠合格樣本時 ratio 保持 null。

### 4. Authority and lineage

`SourceLineage.authority` 回答來源權威類型，例如 exchange、broker、vendor、derived、cache。Authority 不代表資料已發布或已 final；exchange realtime 與 exchange official daily 仍是不同 dataset／evidence。

### 5. Release / publication

Release 回答特定 dataset 是否已到合法發布窗口並實際可用，例如 `pending_release`、`released`、`unavailable`、`unknown`。在 shared typed owner 尚未建立前，既有 outward `release_status` 是 projection semantics，不得被誤當 `MarketSession` 或 `BarFinalization`。

若新增 shared `ReleaseStatus`，必須是 additive source contract，並由 dataset lifecycle／market release policy 提供，而不是 frontend 或 consumer 依時鐘猜測。

### 6. Reconciliation

Reconciliation 比較兩份已具 identity 的 evidence，例如 session close 與 official daily close。常見狀態是 `pending`、`matched`、`mismatched`、`not_applicable`；比較結果不得覆寫任一原始 observation 的 session、authority 或 finalization。

### 7. Freshness

Freshness 回答 evidence 相對需求與時間是否仍可用。`current`／`fresh`／`live` 不代表 official final；official evidence 也可能 stale。Freshness 必須考慮 requested policy、instrument eligibility、event time、received／fetched time與 market session。

台股 order book／auction 使用既有 `FreshnessBasis.RECEIVED_TIME`，並獨立驗證
event 的交易日與 session。近期 receipt、同 session 舊 event 可保留為 `fresh`
snapshot facts，但不宣稱 `live`；缺少獨立 feed activity 證據時，無法區分穩定
掛單與 frozen／replayed feed，保留 `TW_QUOTE_EVENT_RECENCY_UNVERIFIED` 並限制
research／decision usability。新 fetched_at 不會更新舊 received_at 的 currency。
Quote 的實際成交仍以原 event recency 判斷；indicative snapshot 可使用 receipt
currency，但始終不是 actual trade。各 component 保留自己的 lineage、時間基準
與 resolved health，parent quote 的 stale 不傳染 depth／auction。

Completed-session evidence 使用 market-specific expected trade date 驗證，不用
固定 wall-clock 秒數決定跨週末／休市日後是否仍有效。台股 session close 的
candidate 必須對齊 `taiwan_presentation_session()` 所給 expected trade date；新一個
completed session 出現後，舊 session 才失效。

Market-specific emergency closure overlay 高於 annual schedule cache。年度快取中
「該日不存在」只代表未列於原年度排程，不得壓過後續宣布的颱風或其他臨時休市；
所有 continuity、expected date 與 presentation-session 計算共用相同 calendar owner。

### 8. Capability Expectedness

`CapabilityExpectation = not_expected | expected | required` 回答「這個 capability
在目前 market policy checkpoint 是否理應存在」。它不攜帶 session、support、
availability 或 freshness，因此不得加入 `expected_extended`、`required_regular`、
`unsupported` 或 `not_applicable` 這類混合值；這些語意由獨立欄位保存。

US owner 位於 `backend/app/us_market/temporal_expectedness.py`，並只使用 Backend
`America/New_York` calendar projection：

| phase | `quote.snapshot` | `intraday.bars` | expected scope |
| --- | --- | --- | --- |
| `pre_market_pending` | `not_expected` | `not_expected` | `none` |
| `pre_market` | `expected` | `expected` | `extended` |
| `regular` | `required` | `required` | `regular` |
| `after_hours` | `expected` | `expected` | `extended` |
| `post_close`／`market_closed` | `not_expected` | `not_expected` | `none` |

Outward `omi.us.capability_expectation.v1` 同時保留 expectation、requested／expected
session scope、instrument applicability、descriptor-derived support／live support、
availability、evidence freshness、provider snapshot freshness、trade state／recency、derived outcome 與
reason code。`expected_but_missing` 是 derived outcome，不是 primitive expectation。

Quote 的 provider snapshot freshness 以 `fetched_at` 判斷；last trade recency 以
`event_at` 判斷。Provider 剛回應不代表舊交易日的成交可成為 current observation；
active phase 只接受Backend calendar投影的`current_session_trade_date`。若cache只有較早
交易日，provider snapshot仍可保持`fresh`，但trade recency必須是`historical`、current
session requirement不滿足，Today series不得回退到latest cached date。Intraday bar
freshness仍以最新bar event time判斷；off-session才可明示投影latest historical session。

明示 US intraday `trade_date` 由 `historical_intraday.requested_us_intraday_scope()` 統一區分 current session、completed history 與 ineligible。當日 exchange date 在 requested scope 的可觀測時窗內，沿用 current canonical Market Truth；regular 在正常／early close 後才進 completed history，extended/all 則等到 calendar-owned post-market close。Reader、gap scan、planner、fill state 與 acquisition 共用此判定，consumer 不計算 session，日期與 session/interval 保留到 continuation identity。

Completed history 仍由 `completed_intraday_window()` 驗證已完成交易時窗與 bounded horizon；read path 僅從 canonical cache 讀取指定交易日。獲授權的 acquisition 才將該時窗傳入 provider，經 transaction persistence 後 mandatory reread。Regular completeness 依交易日曆（含 early close）的逐分鐘時槽、重複／缺段與 finalization 判定，不以總筆數單獨推定完整。Partial evidence 保持可見，historical projection 與其 points 不宣稱 live／realtime／decision usable。Extended completeness 尚不升級為 complete。Exact Daily close 的 release/eligibility 獨立判斷，盤中 quote/minute evidence 不得代替尚未發布的指定日收盤價。

一般 US Today 讀取選到已完成 regular session 時，也傳遞 Market Truth 的
`regular_session_coverage` 與 `regular_session_completed`。Compatibility API 保存
expected／observed／missing／gap 與 finalization，綁定 `requested_trade_date` 供既有
historical fill contract 使用；連續的半天資料不能升格為 complete。圖表聚合不得
覆寫來源明示的 partial／未 finalized；來源 unknown finalization 同樣不能升格。

US Quote／Intraday selected evidence 的event recency由
`evaluate_us_selected_evidence_temporal()`單一pure owner判定，Compatibility service與
US Market Truth共同消費。Market Truth的`current_observation`只表示observation屬於目前
expected session；它可以同時是`freshness=stale`、`trade_recency=old`與
`research_usable=false`。Consumer不得用`current_observation` identity反推freshness或
decision usability，也不得用recent `fetched_at`覆寫舊`event_at`。

Producer refresh-due 與 consumer stale-after 是兩個不同門檻。US recurring
Quote／Intraday producer 在 evidence age 達 45 秒時即可 refresh；cache-only consumer
要到 180 秒才標 stale。Quote／Intraday scheduler tick 目前都是 60 秒，因此正常交易
時段每個 tick 都能重新評估已到期 evidence；tick 本身不代表必定呼叫 provider，
Shared Core 仍先讀 canonical cache，只有 refresh-due 才進 acquisition。這組契約的
source 目標是 current evidence age p95 不超過 90 秒；Runtime／Live 必須另行量測，
Consumer 不得把 producer cadence 複製成自己的 stale 規則。

US current-market comparison base 是另一個獨立 projection：盤前／正常盤使用
`prior_regular_close`，盤後／extended 結束後使用 exact finalized
`current_day_regular_close`。相容欄位 `previous_close` 仍表示 exact expected
completed-session Daily；consumer 不得用它猜測盤後漲跌基準。若當日正常盤 close
尚未可證明，`change_reference_status=missing` 並回
`CURRENT_DAY_REGULAR_CLOSE_PENDING`，不得沿用前一交易日 close。

## Capability-scoped request dates

AI request 的日期正規化由 `market_date_request.py` 擁有，並消費既有 US market
scope classification；market calendar 不反向依賴 AI。Legacy `trade_date` 搭配
current-session `intraday.bars` 時只限制 current quote／intraday，Daily／technical
預設交由 Daily owner 選 latest completed session。Daily-only 明示日期、completed
historical mixed request 與 `require_daily_close=true` 仍保持 exact date；未發布的
指定日收盤不得 fallback。Context 與 gap scan 共用同一正規化結果，不自行猜日期。

## Derived labels

`official_final` 若需要作為 outward convenience label，只能是 derived state，不是 primitive enum member。至少同時需要：

```text
dataset_semantics == official_daily
and authority == exchange
and release_status == released
and item_finalization in {final, corrected}
```

Derived label 必須保留其 constituent fields；consumer 不得只收到單一 `official_final=true` 而失去 lineage、release 或 correction semantics。

## Taiwan session-close example

交易所收盤後依個股最後成交價計算的即時廣度，可以同時具有 `post_close` 與 `provisional=true`。正式發布的收盤廣度仍須符合發布及確認條件。個股最後成交、收盤快照與快照收件時間各自保留。若沒有收盤撮合成交，當日完整整股分時紀錄可用相同交易日、標的與市場的交易所收盤累計量交叉核對。已驗證的無成交分鐘只增加覆蓋，不產生 OHLCV。

14:00 後、official daily 尚未發布：

```text
request_market_session = post_close
observation.market_session = closing_auction
session_close.status = session_final
session_close.authority = exchange
official_daily.release_status = pending_release
reconciliation.status = pending
```

Official daily 到達後：

```text
request_market_session = post_close
observation.market_session = closing_auction
session_close.status = session_final
official_daily.release_status = released
official_daily.finalization = final
official_daily.authority = exchange
reconciliation.status = matched | mismatched
```

Official daily 的到達不應把 session-close observation 從 `session_final` 改成另一種跨軸狀態；兩份 evidence 與 comparison result 應分別保存。

Quote／depth／auction persistence 的 `market_session` 一律由 observation
`event_at` 經 Taiwan calendar owner 分類，不得沿用 acquisition request 的 session。
因此 08:20 evidence 保存為 `pre_open`，不是 09:01 request 的 `continuous`；13:30:00
closing match 保存為 `closing_auction`，13:33 後的 request 則是控制面
`close_resolution`／`post_close`。`pre_open` 只是開盤集合競價前等待階段，只有
`opening_auction` 才可投影 opening-auction applicability。

Today／intraday history若需要在13:30顯示completed-session close，必須新增projection event，而不是製造或回寫一根成交bar：

```text
bar_type = official_close_marker | session_close_marker
price_semantics = official_close | session_close
display_eligible = true
indicator_eligible = false
synthetic = false
projection_event_count += 1
cached_count unchanged
```

`session_close_marker` 表示13:30 formal close 已有同交易日的 session-close evidence；即使該 evidence 具 exchange authority，只要仍是 provisional，就不得升格成 `official_close_marker`。`official_close_marker` 只接受 release-qualified、非 provisional 且 final/corrected/official-final 的 official daily evidence。當兩者都合格時 official marker 優先。Marker可引用canonical close evidence，但其圖表時間是formal close boundary；evidence event time、trade date、authority與finalization必須另行保留。Consumer不得把marker納入EMA、RSI、MACD、VWAP、TWAP、bar volume或persisted coverage count。

Marker可以攜帶兩個獨立的volume facts：closing-match volume與session cumulative volume。兩者必須來自session-close canonical observation並保留各自source field／event time；official close只擁有price axis。Interval bar sum與`bar_volume_latest_time`仍排除marker，technical若使用session cumulative volume，必須改用其volume event time與`session_final`狀態，不得把marker時間誤稱為最後一根interval bar。

收盤五檔也是獨立temporal evidence。`depth_available`只代表當下live order book；盤後保存值使用`depth_snapshot_*`，只接受同交易日且stored market session為`closing_auction`或`close_resolution`的canonical depth。它的語意固定為`closing_session_snapshot`、`decision_usable=false`，盤後read path為cache-only，Consumer必須明示該資料不代表目前可成交掛單。Regular-session殘留值或前一交易日depth不得升格為收盤snapshot。

## Invariants

- Market Session != Instrument Trading Status。
- Market Session != item finalization。
- Freshness != finalization。
- Capability expectedness != availability／freshness／support。
- Fresh provider snapshot != fresh last trade。
- No Trade != missing evidence。
- Authority != release。
- `BarFinalization.final` != official daily released。
- Session final != official daily final。
- Post close != official daily released。
- Live order book != closing-session depth snapshot。
- Reconciliation 不得 mutate 原始 evidence semantics。
- `post_close + session_final + pending_release` 是合法組合。
- release window 已到但 canonical official daily evidence 尚未到達時，必須投影為 released-but-unavailable；不得繼續顯示 `pending_release`，也不得用前一交易日 official close 假裝當日資料。

## 台股 quote、breadth 與 screening 的對外一致性

- MIS 單檔與 batch 的新成交判讀共用 `resolve_twse_mis_actual_trade`；試撮、非有限數值、交易日不符與缺少成交證據不得成為新成交。Batch 可保留同日先前實際成交，但必須保留原 price event time 與 `session_cache` lineage，不能用新試撮時間更新舊價格。
- Midpoint 是研究估計，只能保存在獨立估計欄位與帶 `is_estimate` 的結構；不能填入 `price`、`latest_price` 或 `last_price`。
- `quote.session_close` 預設 outward projection 保留 facts／research／decision usability。Quality 按此 dataset 解讀 `session_final`，保留 official-daily reconciliation pending，但不把 pending 本身視為 availability blocker；mismatch 與未滿足 require-live policy 仍會限制 decision。
- Breadth 的完成 session projection 保留 `observation_market_session`；canonical persisted observation 的 provisional 不因讀取時鐘而變更。只有 classified constituents 全部具 closing-match evidence、exchange authority 與收盤確認邊界後的 receipt，producer 才能持久化非 provisional observation。Unknown／missing coverage 仍獨立存在，不因 finality 歸零。
- Screening 與 Hot Groups／Sectors 在排序、分頁、mean／median／momentum 聚合前共用 `tw_intraday_state` ranking eligibility：expected session、actual trade、完整 lineage、成交與 receipt 時間都必須符合 current gate；receipt current 不使 old trade 可排名。Completed-session 候選需經既有 canonical session-close owner 確認 price、trade date、event time 與 lineage；沒有確認的 cache 不參與排名。Observation coverage 與 ranking coverage 分開，排除 stale 不縮小 universe。
- Breadth registered-universe reader、intraday screener 與 groups 委派 `tw_universe` ordinary-stock reader；沿用 `regular_stock_code`，bounded stock IDs 同時約束 numerator 與 denominator。
- 5m／15m return 的 reference 使用成交時間、必須在目標時間以前且 gap 不超過 `ROLLING_REFERENCE_MAX_GAP_SECONDS`；稀疏或舊版已存 metrics 在讀取時重新投影為 insufficient_data／null。全市場 state 沒有 canonical 1m volume-weighted 輸入時，VWAP deviation 為 unavailable，公式 owner 保持 `TaiwanTechnicalService.session_average()`。Full-market depth imbalance 沒有 producer 時回 unsupported，不逐檔抓 depth。
- Quote 先合併已確認的同 session 成交事實，再由既有 observation classifier 重算 instrument phase／reason；保留原成交時間，不因收到新 snapshot 升格成新成交或 official close。
- Taiwan Bar owner 將 explicit presentation date 與 implicit current session 綁到同一 window；其他 exact date 限制 from/to，不回退到其他日期。對外保留 expected／observed dates、history identity 與 materialization state；`not_materialized` 不代表任意標的已取得 Tier-A 資格。

## 台股盤前／盤中 evidence lane

- Quote snapshot 的價格、OHLC、quote time 與來源由原 snapshot 擁有。`current_price` 是獨立的 `resolved_current_price` 物件；其 value 只接受既有 Market quote owner 的 typed `decision_price` 資格。1m、midpoint、stale 成交候選保留在明示 research-only 的 `research_price`，不覆寫 snapshot、不作 decision price。TW position reader／calculator 在價格資格缺失或 owner denial 時不得回退 quote aliases、bar、daily 或 technical price；confirmed close 可供估值，但不因此取得 current execution 資格。
- Quote component 的 freshness 由選中 canonical candidate 傳遞；Resolved Evidence 為 stale 時，即使 `facts_usable=true`，也不得升為 current/live/decision usable。數值仍可作為帶時間的事實保留。
- `AuctionBreadthObservation` 是 actual breadth 同次 acquisition 的 typed companion，保存自己的 lineage、event time、session、indicative partition 與 provisional 語意。使用既有 transaction/repository 儲存，GET 不解析 raw receipt 或觸發 acquisition。它不進 actual breadth／regular screening 的計算。
- Auction breadth 在 requested session 過期時標 stale；離開對應 auction session 標 not_applicable。Unknown coverage 不補成 unchanged。Canonical companion 的持久化需要對應 Alembic migration；舊資料不推算出不存在的試撮 observation。
- Breadth acquisition diagnostics 分開描述 snapshot failed batches 與 latest attempt/fallback；partial attempt 不取代 transport-complete last-good baseline。Latest stock rows 不合併舊列偽裝 current。
- MIS acquisition 的 scan／IO admission budget 與 cooperative finalization allowance 分開；fetch+decode completion 在 classification／digest 前核對 deadline，及時 admitted batch 不因尾端處理被重標 transport timeout。Receipt 保留各 phase timing、total elapsed 與超限事實；Python finalization 無強制 preemption 時不得聲稱 total hard deadline。超 cooperative ceiling 的結果保留真實 rows／lineage，標 partial／decision unusable，不升格 last-good。外層 lock queue／persistence 不在 receipt finalization 截止的 elapsed 內。
- Actual-trade screening 只讀 expected session；盤前標 not_applicable。`observation_received_freshness`、`last_trade_recency`、`facts_usable_for_ranking` 與 decision/execution usability 分開；不放寬既有成交 age gate。
- Health 的 acceptance canary、bounded Tier-A 與 request-symbol scope 必須明示；單一標的缺資料不重定義全域 health。

## Today 行情摘要

`tw_session_summary.py` 是既有台股 market owner 的唯讀顯示投影；typed contract 擁有實際欄位。它不新增 persistence、provider selection 或 refresh。前端的圖表週期只改視圖，行情摘要固定引用同一顯示交易日的 1m canonical bars。

- 分時均價由 `TaiwanTechnicalService.session_average` 重用 canonical HLC3-volume 指標方法；明示估算、coverage 與 bars 範圍。零量沒有權重，缺量或不合格 bar 不可重啟後綴均價冒充整個 session。
- 分時成交值不含獨立 close marker；缺少真實 turnover 時的 close-volume 乘積只能標估算。部分有值只呈現 partial subtotal。
- 昨量錨定顯示交易日的前一交易日，保留 official daily aggregate 與 quote cumulative 的範圍差異；同時段相對量引用既有 volume-pace owner。
- Quote freshness、官方收盤確認及各欄位時間仍各自保留。摘要不因收盤價確認而升格 stale quote，不以 bar 尾端時刻重新推定 canonical coverage。

## 台股收盤 evidence 與有界回查

- Public quote 候選先通過顯示交易日與角色資格，再套 provider candidate bound。Current breadth price-state bridge 保留原始 trade receipt；讀取時點不能製造 session-close confirmation。Tier-A 收盤確認仍是有界股票集合與時窗，不能代表全市場確認。
- Session-close repository 的單檔 decode、breadth bridge、batch preload／SQL 候選資格及 outward `confirmed_at` 只使用該價格 observation 的 `received_at`。`RawFetchResult.fetched_at` 與 lineage fetch time 僅保留 acquisition／可見性用途，可能代表 cache／fallback attempt，不能取兩者最大值或作為替代 confirmation。缺少原 receipt 即未確認；真正 post-confirmation receipt 可確認合法 closing-match event，不套用盤中成交 TTL。
- Index official-close 最早評估時間由 `official_index_contract.py` 擁有，與股票 Daily release 分開。最早評估不代表 provider 發布保證；reconciliation 必須驗證官方日期、receipt、authority 與 finalization，breadth ready 不足以停止重試。
- 官方指數 close／change 合格但市場總量缺失時，Resolver 可選用 factual partial，摘要可確認官方收盤價；總量仍為 null、dataset／resolved health 保持 partial、research usability 為 false。完整資料的 refresh postcondition 與 scheduler completion 不因此放行，缺漏總量仍需有界回查。
- 指數盤後 reconciliation 的廣度完成條件接受已選用、當日、同市場且 observation coverage complete 的正式 published aggregate；typed published limits、scope、universe 與 receipt 必須一致。它不要求此獨立統計範圍變成 `full_market / ready`，也不提升 partial、directional coverage 或 decision usability。缺失、暫定或不一致的 aggregate 仍需核對，且兩個指數價格的 official-close 條件仍獨立必要。
- Bar 的 market phase 由 `TaiwanBarService` 傳遞至 AI compact／capability；current interval bar 可以滿足研究用 freshness，但不因此取得 execution usability。
- 成交值與 baseline 組合由 `taiwan_market_state.py` 擁有。兩市場 component 需有可比日期、分鐘、scope 與明示 authority；baseline 另需相同 comparison date、minute、component scope 與足夠樣本。Warnings、ratio、field status 隨資格重算。AI 只委派組合與投影。
- Baseline readiness 每次 composition 依當前 qualification 雙向重算；current unavailable／unqualified 不預測再等 5／20 天即可 ready，缺樣本數仍保留。合格 current 且歷史不足才標 warming_up；empty／missing reader 維持原 availability。原始 owns_trade_value event minute 不因盤後而 clamp，無同分鐘合格樣本可正確拒絕比較。
- Breadth 的參考價缺失、實際成交價缺失各有 coverage partition，diagnostic reasons 另行核對；舊 `mapping_error` partition 仍可讀，新分類不將缺價解釋為 symbol mapping failure。Trade-value semantics／estimate flag 經既有 canonical companion 保存；舊 row 缺 metadata 保留 unknown，不推定 official。
- `TaiwanAuctionRepository` 依交易日及可見 receipt 時間查詢；歷史 reader 位於既有 realtime platform，與 current applicability 分開。盤後 history 可讀但保持 indicative／provisional，decision／indicator／execution usability 均為 false。沒有可見 row 僅表示 missing，不能證明從未採集；不引用 acceptance capture table 作 production fallback。
- Shared EOD coverage 由 job composition 注入 `qualify_taiwan_eod_universe`，以既有 Daily batch source／receipt／OHLC 資格判 current。拒絕原因與 provider receipt diagnostics 分開，不把 transport success 當 coverage success，也不縮小 active ordinary-stock 分母。Diagnostic parser 只處理有界已存 receipts，不 acquire 或寫入。

## 台股盤中觀察修復的讀取契約

- `TaiwanBarService.read_current_session_presentation_events` 是 chart 與 AI 共用的收盤展示事件 owner。即使當日分 K 為空，仍可呈現符合日期、receipt 與 authority 的收盤 evidence；`presentation_events`、`display_event_count` 不計入 bar count、coverage、materialization 或 technical eligibility。Official close 的價格來源與 session-close 成交量來源分別保存，事件使用獨立 evidence ID，修正事件不改寫 Bar revision。
- 完成交易日的 intraday ranking 與 Hot Groups 使用同一 session-close requirement 進行有界批次讀取，再以 detached input 更新價格、漲跌幅、累計量及估算成交值。收盤時窗與可見 receipt 在 candidate bound 前過濾；不用新價格搭配舊 rolling volume 或短週期報酬。不改寫 scheduler rows、不縮減原始 universe 分母。Partial group 可保留 `facts_usable`，但 `ranking_scope=qualified_sample_only`、`is_complete=false`、`decision_usable=false`。
- Completed-session 讀取明確傳遞 market-owned trade date；`requested_at` 只保留當次可見時間，不能用週末日曆日期取代最近交易日，也不能移動 receipt cutoff 製造 confirmation。Breadth companion 在有界選取前檢查 snapshot 與 raw receipt 可見性，逐 symbol 再驗原始 lineage；一般 ingestion／live reader 未指定 trade date 時仍限當日。Single／batch close 共用此日期語意。Detached ranking input 的 observation phase 由成交 event time 決定，與 request phase 分開。
- Current breadth 的 `auction_breadth` 仍表示當前時段適用性。`latest_completed_auctions` 從既有 canonical snapshots 讀取當日已完成的開盤／收盤試撮，各至多一筆；驗證 phase、trade date、receipt 可見性與 lineage。盤後保留 historical／indicative／provisional，current／live／decision 為 false，不用它補 current actual breadth。 Actual breadth 缺失時保留既有 `breadth=null`，由 index summary 的獨立 `latest_completed_auctions` 提供歷史證據；HTTP／AI／廣度明細都不以零值補出 actual counts。
- MIS batch diagnostics 分開記錄 attempted、failed、skipped，並保留安全的 HTTP／timeout／parse／budget／guard 原因。429 後未送出的批次不算 failure；成功批次保留 partial coverage，retry 不擴大既有 budget。Last-good fallback 保留原始 event 與 observation receipt；新嘗試的 raw fetch 時間不能使舊 evidence 變 current。
- Bounded scan 可將因 deadline 剩餘不足而失敗的 batch 排到下一輪；較早的 parse／HTTP failure 不得持續將 cursor 拉回同一 prefix。輪替只改 admission 順序，不跨輪合併 coverage、不縮小原始 universe，也不放寬 actual-trade gate。
- Source-health 單項 malformed metadata 以 unavailable diagnostic 回報，其他 entries 繼續可讀；這不等同 provider failure，也不能取代當時的 provider error／raw receipt。
- Current-session Bar 的 `read_diagnostics` 分開 snapshot cache、canonical store 與最終 series revision。Recent snapshot reuse 先比對有界 DB row／lineage revision；新增、刪除或修正後必須重新解析。按指定 revision 取 immutable snapshot 的既有語意不變。Canonical Bar projection 明示 persisted hit／miss，不以 missing legacy cache metadata 推斷 miss。
- Futures volume metadata 由已實作的 futures provider parser／persistence owner 宣告 contracts、interval／session／trading-day 語意與 contract month，經 normalization、technical report 與 outward quality 原樣傳遞。AI 不依 TXF 名稱補單位；未知 provider 或 metadata 仍不能通過 volume unit guard。
- 同分鐘量能 baseline 額外揭露歷史 session 數、可用樣本數及 date／minute／market component／scope／lineage 篩除原因。零樣本不補零或插值，一個 prior-session sample 仍為 warming-up。離線 latency 與 bytes 量測不表示 runtime／live SLO 已驗收。

## 台股累計量值與分鐘估值

- 累計量值使用獨立的 source event time、交易日、交易範圍、幣別、股／張單位、receipt lineage 與 freshness。價格新鮮不代表累計金額新鮮；相反方向亦然。明示刷新命令可要求 fresh amount，cache-only 組合可保留 stale amount 供參考，但不能滿足該命令需求。Vendor actual 不等於 official。
- 分鐘估值由 Market owner `tw_intraday_value` 處理；AI 僅投影。實際分鐘金額優先，缺少時以 HLC3 × canonical shares 估算，累計均價不能乘當分鐘量作為精確金額。VWAP 只使用有對應金額的量；零量正金額保留原始 evidence，但不進 VWAP 或可用 session cumulative。Daily turnover 不走分鐘估值。
- Interval end 與 observed cutoff 分開。Provisional bar 不宣稱已觀測至未來區間終點；部分窗口與 consumer 截短均不冒充完整 session。量差核對要求同日、同單位、同範圍與時間對齊；負差保留為 correction／scope diagnostic，不能補零或分配到某分鐘。
- `data_only` 的明示行情補值續接可走既有 market-cache Job owner，仍保留 `allow_llm=false`、`allow_write=false`。Action 在任何 IO 前綁定 target／capability／effective date／interval／session；相同 action 重送重讀 postcondition。Quote、session-close、graph read 與 intraday command 共用剩餘時間，cache-only／refresh off 不出網。

## 市場金額、開盤證據與已完成區間的讀取界線

- 指數價格與市場累計成交額是分開的 canonical roles。金額保留自己的 `total.time`、currency、scope、semantic 與 lineage；較新的價格 stream 不淘汰仍合格的 HTTP amount，也不能替它更新時間。Vendor reported actual、official 與 estimate 分開，歷史同時點比較必須保留相同 authority／scope identity；新 selection 不沿用舊 composition 或 delta。
- 歷史／報告讀取的 receipt cutoff 必須穿透原始資料、canonical repository 與 persisted fallback。明示 refresh 的取得計畫保持 immutable；Gateway 可從實際 acquisition receipt 推進 `resolution_at`，只供 command completion 重讀。此時間不依是否通過完整 coverage 或是否有 selected bars 決定，也不改變 cache-only 的原始 as-of cutoff。
- 開盤尚無成交需要同 symbol／date／regular scope 的正向證據。合格 Fugle `openTime` 表示首筆實際成交，可在原 receipt 可見範圍內解釋前綴空桶；試撮、單純缺列或第一根已取得 bar 不能自行證明 no-trade。較早的合格實際成交會否決矛盾的 opening proof；price-only observation 不滿足 positive cumulative 角色。
- 已驗證 no-trade 可滿足 bucket coverage，但不增加 actual bar count、不合成 OHLC／volume。Opening evidence 參與 snapshot revision；若 bar storage revision 不可靠而為 `None`，仍禁止 snapshot reuse。補值 operation 按原 desired end 判斷完成，同時保留最新 tail 與 market semantics／quality 限制。
- 聚合 interval 已結束只決定 finalization。缺少 base 1m evidence 的已結束 5m 仍為 partial、不可用於 technical；形成中的 tail 不把未來分鐘當歷史缺漏。Technical owner 可保留完整 completed prefix，將唯一且已流逝部分無缺口的 forming tail 放在既有 current-partial observation，不能升格為 completed 或隱藏內部 closed hole。Fill plan 使用 canonical coverage 與既有 refresh eligibility，repair recommendation 不覆蓋明示的 provider／market／budget denial。
- 台灣早盤可顯示 US owner 選中的完整 regular interval close，但維持 provisional、非官方、research unusable 與日線修訂待確認。所有支撐完整性的 bars 均受 receipt cutoff 約束；盤後 headline 不替代 completed role。隔夜漲跌須有 exact prior US session reference；缺前一 session 時保留價格並將 change 設為 unavailable。Quote price date 與 completed-daily volume date 分別對外傳遞。

## 交易日曆逐年 receipt

Exchange-calendar cache schema v1 可附帶 `year_receipts`，逐年保留 provider／source／source_url／fetched_at。
更新一個年度不更新其他年度的 receipt。舊格式沒有此欄位時，以原市場 receipt 作相容讀取及首次合併；
新格式缺少某年 receipt 或其內容 malformed 時維持未知，不借最新年度的時間。這不新增歷史 acquisition
能力、不變更 verified-year／holiday 的市場判定，也不宣稱已實作 calendar 的完整 point-in-time 重建。

## Negative acceptance


任何下列變更都必須被 architecture／contract review 拒絕：

- 建立混合 `pre_open`、`continuous`、`session_final`、`official_final` 的 universal enum。
- 以 exchange authority 自動推導 released／official final。
- 以 `current` 自動推導 live 或 official final。
- 讓 frontend、MCP 或 AI consumer 自行依時間決定 release／finalization。
- Official reconciliation 完成後覆寫原始 session-close authority、event time 或 session status。

## 台股衍生市場分鐘發布與重播

`taiwan_market_state` 依台北 event minute 分別選取指數、方向家數與累計成交額。每組數值與其來源、scope、原 receipt 和事件時間一起比較。Canonical 指數 projection 提供該 receipt 的價格。官方發布的廣度使用選中 lane 自身的 lineage。獨立成交額使用自己的時間及資格。舊衍生列在同鍵重新投影時，可用同一 Canonical receipt 修正錯配的 headline。未能重新核實的舊價格或廣度維持限制。成交額更正時，同交易日的下一筆分鐘也要重新檢查可比性與累計值。

獨立發布由 `persist_taiwan_market_minute_state` 擁有 commit/rollback。廣度排程先取得並核對個股 companions，再以 `stage_taiwan_market_minute_state` 和原個股 writer 共用一次 commit。SQLite 寫入資格在讀取同鍵之前取得，相同交易內的重複鍵可見。暫時鎖衝突由原 owner rollback 後重播同一份取得結果一次，持續失敗保留錯誤。未知提交結果可用同一 receipt 重播及讀回。GET 繼續唯讀。

盤後 reconciliation 與帶 `trade_date` 的既有 `POST /api/market/indices/summary/refresh-job` 能從指定交易日、截止時間前已保存的合格證據重建分鐘。逐批提交後核對事件分鐘與 lineage；可得的資料量決定工作量，來源沒有事件的分鐘保留空缺。盤後讀回包含來源列數、拒絕原因、實際新增、更正及已驗證的市場鍵數。Base-1m 繼續使用自己的 transaction，以分頁讀取來源與批次比對目標保留開盤依賴與歷史修訂。

廣度的 typed coverage counts 與成交額語意可由原 receipt 核對。通過核對的 metadata 不降低方向家數資格，格式錯誤、實際缺報與來源的 partial、stale 或 indicative 狀態仍對 Consumer 可見。來源健康時鐘與錯誤訊息也不改變已保存股票分 K 的版本。Alembic `20261120_0105` 收窄既有 intraday revision trigger，使來源身分或設定實際更動時才依 OLD/NEW 關聯使股票版本失效。它不更新歷史 bar 或既有 generation 值。

### 台股完整日量與歷史資格

股票與 ETF 的官方最終日量必須有同交易日、已發布的交易所證據，並涵蓋完整成交範圍且精確至股。一般交易範圍、以張編製的月表、發布資格缺失的舊資料可以保留其原始證據。可選來源與 parser 由既有 daily provider contract 定義。缺少合格交易日會進入歷史缺口；完整 seed 的判定須包含計算區間前端。盤後 EOD 的逐來源修補終態與合格日線覆蓋獨立計算，無合格報價的股票仍計入 eligible 母體。逐日原始收據及來源能力支持的不可補原因留在原 checkpoint。
