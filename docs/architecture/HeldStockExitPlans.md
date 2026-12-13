# 既有持股 Exit Plan

此頁保留既有固定限價計畫的執行契約，不是全部持倉保護的產品範圍。全部實際持倉（含手動買入）均應監控，有已授權出場規則才自動執行；新版 trade plan 與持倉保護沿 [Live Execution Runtime](LiveExecutionRuntime.md)。實際採用見 [Current Implementation State](CurrentImplementationState.md)。

2026-12-04 起，新持倉規劃可用 [trade-plans](LiveExecutionRuntime.md) 的 position_id，沿同一實體庫存與 sender。下列舊 Exit Plan 的單腿限制不適用新 Entry。舊日別 claim 於有確證終態或 NOT_SENT 時可於同日用新嘗試身分續處理餘量。UNKNOWN 不釋放。確認全平關閉舊計畫。

Exit Plan 是使用者明確授權、固定股數與限價的 execution 計畫。它不從研究建議建立持股，也不產生虛構 entry／fill。成本為 `USER_ASSERTED_NOT_A_FILL`；實際委託與成交沿用原 `ExecutionRuntime`、Journal、reducer 與 `KgiSessionOwner`。

## 所有權與授權

- `execution_runtime/exit_plan.py` 僅擁有固定計畫 contract、日別 intent 與事件 replay。Runtime 在既有 Journal transaction 寫入 version 1 `EXIT_PLAN_*` events；無新資料表、DB owner、order sender 或 broker session。
- 新計畫一律 `DRAFT`。arm／pause 必須帶原 `request_id`、`expected_revision`、`expected_digest`；相同請求只讀回原結果。計畫內容不可原地改價或改量。
- Native `exit_plan_effects` 預設 false。既有 Backend job 同時投遞已授權 Strategy 的保護證據，因此固定註冊；歷史 `enable_exit_plan_scheduler` 不再作為第二個自動出場 Gate。Native 的 `--enable-exit-plan-effects` 仍只控制 HeldStockExitPlan，不會改動 Strategy 的 `enabled` consent。正式部署須先完成獨立驗收。
- arm 授權有效日期內每日預掛，不以價格觸及為條件。`PRICE_TRIGGER` 明確拒絕。pause 停止新增委託，不撤銷已送券商的委託。

## 市場證據與每日執行

既有 Backend scheduler 註冊 `exit_plan_scheduler.run_exit_plan_cycle`，每 30 秒、單一 instance、coalescing；掃描所有 active 計畫，移除歷史 8 個計畫／20 秒 admission 限制。這是原 scheduler 內的 hook，沒有新常駐服務。單次 IPC timeout 是傳輸狀態，不能宣告已持久化的 STOP 任務結束。Strategy 在 submit／protection revision 後也立即投遞 cache-only 市場證據；STOP tick 和後續派送由 Native 原 effect pump 處理，不經 Backend scheduler。

Backend 透過 `read_taiwan_quote_snapshot` 讀取既有 Canonical／Resolver 的 cache-only snapshot，再使用既有 `trading_calendar` 與 `taiwan_price_rules`。使用當日 `SessionPriceLimits`，要求股票與市場相符、`AuthorityClass.EXCHANGE`、當日 event/trade date、非未來 receipt、content hash。Canonical exchange lineage 的 `cache_hit=true` 是既有資料保存方式；`AuthorityClass.CACHE`、vendor、broker、derived 不具此授權。沒有官方上下限就等待，不用昨收乘 1.1 推測委託價。

`omi.exit-market.v1` 經原 Backend → CLI → Native control 傳送，固定計畫 digest、symbol／venue／lot、trade date、acceptance window 與逐腿合法性。Native 校驗 identity、有效日、90 秒 TTL、證據時間單調性，並在 claim 與送單前重查。公開 HTTP／MCP 不能提交 market evidence。這是原同使用者 Native control trust boundary，並非新增加密簽章系統。

市場 owner 的 Common acceptance 為 08:30；Odd 在 2026-12-07 前為 09:00、首次撮合 09:10，其後為 08:30、首次撮合 09:00。已知交易日與當日價位證據均成立才派送，13:30 後不新增盤中 ROD。官方依據為 [TWSE 1150016624](https://twse-regulation.twse.com.tw/tw/int/DAT01.aspx?FLCODE=FE399225) 與 [TPEx 11500704631](https://www.tpex.org.tw/storage/eb_data/11508/11500704631.html)。

Scheduler 自動投遞當日證據並呼叫原 Native coordinator；不需要每日人工 POST。它不取得新報價、不登入、不重連，沿用市場更新與 Native 連線／換日 owner。owner 尚未就緒時維持等待。隔離測試以已註冊 callback 直接驅動原 CLI／Runtime／Fake SDK，涵蓋一次 arm、不同交易日、非法價、部分成交與日別剩餘量；這不等於正式全天 scheduler、實際市場來源或 broker 驗收。

## 數量、保留與續掛

Common 僅接受 1000 股、單腿，映射原 SDK 一張。Odd 接受總數 1～999 股、1～20 腿正整數，合計必須等於計畫股數，不合併、不縮量、不四捨五入。每日 intent 由 account／plan／leg／trade date 決定，不由重試次數或 clock 決定。

計畫未委託剩餘量、原 Journal claims、Native manual DRAFT／PREVIEW／CONFIRMED 與券商 open sells 共用 cash exit capacity。送 SDK 前再次讀庫存與檢查保留。Backend 尚未交 Native 的純 staged draft 不算券商委託；其後走 Native 時仍受同一 capacity gate。無法提供跨裝置原子保留保證。

已啟用 Strategy 的未 claim 持股也納入同一 capacity；兩個 intent plane 不得各自把同一庫存當成新額度。Strategy STOP 使用同 session 庫存上限與其後原 Journal 的成交／釋放證據做增量扣抵，不在每筆 TP 撤單後再次阻塞讀 `InventorySum`；詳細規則見 [優先停損](LiveExecutionRuntime.md#優先停損與預掛停利2026-11-17-source)。

沿用的 `InventorySum(B)` 是持股上限，既有契約仍標示 `sellable_status=UNVERIFIED`、`report_complete=false`、`protection_qualified=false`。本功能沒有把此 ceiling 升級成「已認證立即可賣股數」；實際 sellable 語意與正式 readback 是部署驗收缺口。缺股、未知單位、模糊 open sells、過期 inventory 或查詢失敗均不送；禁止僅靠成本與研究 proposal 推定成交。

日別 claim 先 durable commit，再由原 sender 送出。UNKNOWN／crash／未終結 ROD 不重送；日期經過不構成到期證據。前日 `FILLED`／`CANCELLED` 與原 `CORROBORATED_SNAPSHOT` 一致，或 adapter 證明 `NOT_SENT`，才允許下個交易日建立剩餘量。40／100 成交後可續 60 股，但不偽造 EXPIRED，也不替 broker 撤單。原 broker IDs、request IDs、fill IDs 與原始 reconciliation flag 保留；`prior_day_terminal_proven` 另外顯示既存證明。

## 對外入口與 UI

- HTTP：`/api/research/conditional-candidates/exit-plans` 提供 GET list、POST create；`/{plan_id}` GET；`/{plan_id}/preview|arm|pause|evaluate` POST。GET 不 query broker、不更新市場資料。
- MCP：`omi.exit_plan` 薄轉送相同 HTTP contract；不接受 consumer market evidence。
- UI：`/exit-plans`，Common 單腿、Odd 增刪腿與即時計算合計；草稿成功後清除 draft ID。已知 4xx 拒絕維持可編輯；傳輸未知鎖定變更並保留原 ID。一般 read 不解除鎖定；明確核對原 draft 內容或 Native control receipt 才解除，沒有自動重試。

## 相容性與部署限制

Journal schema 仍是 v1，新增事件由 Runtime replay 驗證。若已有 armed 計畫或保留，不可直接退回不懂 `EXIT_PLAN_*` 的舊 Runtime；須先由懂此契約的版本停用、核對未終結委託及保留，再決定退版。不能用刪 Journal／reset DB 取代遷移。

Source 與 Fake SDK 驗證、repo applied、loaded runtime、真實 broker、產品驗收是不同聲明。正式 runtime 本次維持 `NOT_DEPLOYED`；任何來源供應、當日 Native 日期、實際 inventory／order／deal 可用性缺口都必須繼續明示，不可把 HTTP 200 或 source PASS 當成正式下單就緒。
