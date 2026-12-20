# 美股自選股技術研究

美股一般掃描使用既有分類自選股的啟用成員，經流動性、技術評分、Price Map 寫入共用 append-only Journal。空名單不擴成全市場；獨立固定研究名單見下文，不因一般篩選或交易資格而省略每個有效交易日的完整研究。設定與結果市場分開，台股維持原市場政策。

## 網站群組雷達

日線平台仍需解析使用者選擇的完整歷史窗，檢查價格基準、日期、資格與來源。
輕量雷達在每檔解析後保留最近 60 根有效日 K，供現有最長 60 日均線與
量能基準日前 20 根使用。末段日期或四價不完整，或量能基準日過早時，
保留整段歷史。若雷達新增需要更長資料的判斷，同步調整投影及等價測試。

網站漸進式讀取可在群組雷達 GET 指定 `terminal_view=true`。非盤中、6 至 500 檔、
每檔 20 至 500 根的日線讀取，與台股群組完整排行共用一個名額，最多借用兩個已空閒的
研究程序。主程序取得成員和當日排名，分段一次最多十檔，使用相同的 PostgreSQL
唯讀快照、截止時間、交易日曆和各檔量能基準日。沒有空位或分段不完整時，由原程序
合併讀取剩餘標的。日曆版本改變時放棄分段結果，重新走一般讀取。排序、分組和
結果上限由原雷達在所有成員返回後統一處理，不分段套用。其他讀取、研究工作及
盤中報價不使用此路徑。

## 工作與資料路徑

`us.watchlist_observation` 是一個完整工作，凍結成員與已完成紐約交易日。每批先補最近 20 個交易日，排除不具流動性的標的；合格者再補日／週技術分析所需歷史。所需根數由啟用指標週期決定。單一工作連續完成所有批次，不建立每 25 檔或每 30 秒的 cursor 子工作。`resume_job_id` 舊協定已移除。

`us_market.history_platform` → 共用 acquisition planner → Alpaca batch adapter → canonical raw receipt/日線 transaction → canonical reread → `us_market.observation_research` → Journal。

- Alpaca SIP 日線使用多 symbol `/v2/stocks/bars`、raw prices、每頁最多 10000 筆（所有 symbol 合計）。沿 `next_page_token` 連續取完。中間失敗保留成功頁，重做時只持久化缺少日期，不改寫既有好資料。
- Alpaca `/v1/corporate-actions` 按多 symbol 連續取完所有頁，再以 raw receipt、日期範圍、查詢基準 process_date、取得時間保存 `MarketDatasetCoverageCheckpoint`。空事件本身不是證明，完成分頁的範圍 checkpoint 才是本次取得範圍的證據。
- 公司事件可能延後發布，coverage 只代表查詢當時供應商回傳的完整頁數，不保證未來不修訂。查詢包含額外一年 process_date 緩衝，保留這項限制。raw 日線不變；日／週分析用獨立調整價，支援拆併股及現金股利；無法確認或未支援事件會阻擋並列明原因。
- 每次補完以新的知識截止時間讀回，確認最新交易日、歷史長度與中間連續性，不用工作建立時間去排除剛取得資料。週線只由完整交易週日線組成。
- 新工作依日線每頁容量、消費端所需視窗與公司行動 route 容量決定每批檔數，並按凍結的批數與 descriptor 配給呼叫／時間預算。批次是同一工作的續作單位。可重試的網路／429／5xx 錯誤計入 route 預算；耗盡時保留原因與未完成的固定研究義務。舊工作依原 ledger 的預算與身分恢復。產品驗收要求完成全指定範圍或明確不可取得終態，不能將預算耗盡或局部批次 PASS 視為研究完成；容量依 [Quality Bar](../product/QualityBar.md) 審查。
- 工作使用既有 background execution lane、OwnerWork checkpoint，批次交易完成後可由 Launcher 暫停／續行。同一工作 inline 執行詳細分析，避免等待自己的 executor；詳細分析仍有獨立 JobRun receipt。

## 分流與設定

`GET/PUT /api/settings/observation-screening?market=US` 是美股獨立設定。第一關以最近 20 日平均成交量、收盤價乘量估算的 USD 成交金額、有成交日數排除流動性過低標的。第二關共用日／週技術因子與權重公式，使用全域技術週期。

技術評分合格保存 `research.observation.v1`／`us.research.observation.v1`，來源 `OMI_SCREEN`，UI 顯示「盤後自動」。不要求進場、停損、目標或 Price Map 才能保存。確定性的 observation ID 防止重跑重複，已刪除候選不復活。

啟用自動詳細分析時，`us.program_nomination` 根據完成日／週線建立 USD Price Map：已確認且後續未失效的五根 pivot，加上均線價位，依 ATR／價格容忍距離分區。條件式回測／反彈進場必須有已確認區域、ATR 停損緩衝與兩個實際反向目標區，第一目標毛報酬風險至少 1.5。沒有完整結構就駁回；缺資料與駁回分開。

合格結構保存來源 `PROGRAM_NOMINATION`，顯示「程式提名」。USD／股數、未知費用與券源保留，不套台股 tick、張數或稅率。仍為研究資料，不自動下單，也不允許升格進入台股 execution。

## 入口與排程

`POST /api/research/trade-proposals/us-watchlist-scan` 建立工作，預設全部啟用自選股，可提供 `symbols` 子集做受控驗收；子集仍須屬於自選股。`GET` 只讀進度。前端只在活躍工作時輪詢，顯示觀察／程式提名／缺資料數，手動重掃使用明確 POST。

`ENABLE_US_WATCHLIST_RESEARCH_SCHEDULER` 控制盤後排程，日線發布後 10 分鐘起每 10 分鐘檢查，至次日紐約 04:00。新交易日啟動一個完整工作，當日成功、失敗或未知工作都不由 timer 無限重播。舊 `us_watchlist_research` 分段工作不再被排程讀取或續跑。

## 保留與人工接手

共用 Journal retention 依各市場已驗證交易日曆判定：詳細分析已證明駁回的盤後觀察於下個交易日開盤到期；程式提名完整保留接續兩個交易日，第三個開盤到期。週五盤後產生、週一二皆交易時，週三開盤移除。美股使用紐約 09:30 並遵守 DST／休市；日曆未驗證則保留並回報阻擋。

兩種候選皆可由使用者移至 AI 提名，移動後不適用自動到期。刪除採 Journal append-only tombstone，維持稽核證據，不破壞資料庫。

## 驗收邊界

市場掃描本身不需要固定名單的資料表。Source、隔離回歸、Launcher 採用與 live 自選股工作結果分開記錄於 `docs/exec-plans/completed/us-watchlist-observation-20261114/Progress.md`。舊的手動日線 pivot 提名 API 仍保留原契約與較保守的公司事件 gate；盤後自動已改走此處的新 owner，不以舊路徑產生全市場報告。

## 個人固定盤後研究

`/research?market=US` 提供美股固定名單與逐股報告。名單來源是既有 settings／fixed roster owner 的 US timeline。讀寫沿用 `/api/settings/observation-screening/fixed-stocks?market=US`，GET 加 `basis=YYYY-MM-DD` 可讀歷史名單。PUT 驗證完整有序成員及 `expected_revision`。美股收盤後、假日的修改由下一個紐約交易日起生效。Migration 0111 僅在設定不存在時建立種子，空名單與停用狀態都會保留。

排程在原 US JobRun 凍結交易日的啟用成員、成員順序、評分設定與技術參數。固定成員優先取得日／週研究的完整視窗，與當日市場掃描重疊時共用取得結果。日 K 必須正好到達該交易日、視窗連續、狀態為 final 或 corrected，且能從 raw 日 K 與公司行動證據建立分析價。沒有合格方向也會保存均線、ATR、價格結構、方向門檻與限制。市場比較使用 SPY 與個股相同起訖交易日的調整後報酬。產業比較在已有分類與價格的同業樣本中選取，並保留分類來源與生效日未知的限制。SEC 申報與事件另受申報日、期間及快取取得時間約束。盤後補齊或修訂的價格以實際知識截止時間標示。

固定研究從交易基準日起查看至第 40 個日曆日的財報、股利及分割。與一般事件查詢共用公告、修訂及撤回資料，依報告截止時間重建當時已取得的有效版本。報告列出前十筆，以 `has_more` 標明是否另有事件。有紀錄標為 `partial`，查無可採證據標為 `unknown`。後來取得的資料不能證明當時沒有事件。

`GET /api/research/trade-proposals/fixed-postclose?market=US` 讀取最近保存的交易日。附上 `basis` 讀全名單、僅附 `stock_id` 讀跨日歷史、兩者並用讀完整報告。成員資格以該交易日的凍結版本為準。美股回應明示 `market="US"`。Frontend 與 MCP 會核對市場，並在 US PUT 本文帶入同一個 market，避免舊 Backend 忽略查詢參數而寫錯名單。MCP 的 `omi_read_fixed_research_roster`、`omi_update_fixed_research_roster` 與 `omi_read_fixed_postclose` 接受相同市場。

每次 tick 優先服務當日全名單掃描，接著補 adoption 之後尚未建檔的交易日與到期的逐股義務。每次固定補件只接一個交易日，續用原 JobRun owner 的批次 checkpoint。暫時缺資料保存 DATA_BLOCKED、原因與下次檢查時間。若不同紐約日期的兩次完整獨立查詢，用不同原始收據證明同一批必要日期持續缺列，報告標 DATA_UNAVAILABLE 並保留兩份證據。之後若 canonical 庫出現該缺日的新版完成日 K，既有排程重開該筆義務。已完成的 SETUP／NO_SETUP 以當次 cutoff 保存，與掃描提名的到期規則獨立。
