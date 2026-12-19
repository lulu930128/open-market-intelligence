# 台股研究方向與特殊事件篩選

## 台股日 K Vegas Tunnel

台股圖表與中線輪巡共用 `market.tw_vegas`。以最近 936 根完成日 K 為上限，從基準日向前取交易日連續、價格基礎已確認且技術可用的區段。EMA 用各週期 SMA 起算。訊號用公司行動調整後的 OHLC，畫在原價圖表時將通道換回當日價格尺度。缺口後重新暖機。

- 169 根可畫短帶，170 根可比較前後收盤。昨日收盤在昨日上緣或以下、今日收盤站上今日上緣為突破。昨日在帶上、今日最低價落入帶內且收回上緣之上為回踩。可見計算區段內曾突破且其後收盤持續在帶上，標為突破後回踩。
- 滿 676 根才有長帶權重。收盤 > EMA576 > EMA676 加一級，上方長帶下緣距收盤 0～5% 降一級。長帶不足保留空值，與中性同順位，同級依代號排列。
- `GET /api/market/bars/{instrument_id}/vegas` 讀日線。中線掃描 `GET /api/research/trade-proposals/vegas?signal=pullback` 或 `breakout` 讀最近應發布日的中線 checkpoint，依當日輪巡已評估範圍呈現，排除待重驗來源。舊紀錄缺 Vegas 時列為未評估。此篩選獨立於 Journal 提案及七方向資格，長帶不足不觸發補件。

### 第三方歷史研究

研究頁的台、美股「第三方歷史研究」讀取有日期的本機快照，與台股中線輪巡分開列示。匯入命令
`scripts/import-vegas-history.py TW` 或 `US` 依已發布主庫的股票名單取得 Yahoo Chart 五年日線。
美股範圍限 active、非測試、stock 且代號為 1～5 個英文字母。原始回應和雜湊留在
`data/vegas-research/{市場}/{基準日}/`，同日續跑略過已取得檔案。

`scripts/publish-vegas-study.py TW YYYY-MM-DD` 或 `US YYYY-MM-DD` 唯讀檢查該批資料。
加 `--publish` 才寫入內容定址的合格日 K，並以單次檔案替換發布該市場的 `latest.json`。
比對代號、市場、時區、幣別及基準日，排除未完成日期、無效 OHLC、缺價、無量及交易日缺口。
基準日須有 OMI 對照價，近五個交易日有對照價時，Yahoo 收盤與 TW 交易所或 US Alpaca
相差超過 0.0051 元即排除。歷史 OHLC 按 Adj Close／Close 比率換算，統一到基準日收盤尺度。

台股另可重播本地 `TW/reports/{TWSE或TPEX}-YYYY-MM-DD.json.gz` 的整市場原始報表。
各檔首行是含網址、取得時間和 SHA-256 的 JSON，後續為原始內容。驗證雜湊、原交易所 parser、
市場和交易日後，只補至多兩個相鄰缺日，兩端原有交易日的 Yahoo／官方收盤比與還原因子須穩定。
補件保留三份報表雜湊。圖表及排序沿用同一組 Vegas 計算。研究匯入不寫入主庫、Journal 或交易執行。

唯讀路徑為 `GET /api/research/trade-proposals/vegas/history?market=TW&signal=breakout`
及 `GET /api/research/trade-proposals/vegas/history/{symbol}?market=TW&basis=YYYY-MM-DD`。
個股讀回核對快照日期、檔案雜湊及重算後的最後一筆訊號，圖表使用最近 260 根合格日 K。

## 盤後固定研究股

一般市場掃描與特殊固定觀察名單是不同研究需求。固定成員逐有效交易日完整研究，不因一般流動性、交易資格或無進場訊號省略；缺資料由原 owner 補齊並接續同一義務。完成以正式研究結果讀回為準，見 [Quality Bar](../product/QualityBar.md)。

固定名單由 observation-screening 的 `fixed-stocks` 子資源管理，使用原 AppSetting store。策略 revision 與名單 revision 各自保存。PUT 需帶讀取時的名單 revision，並以 StockMaster 的 active TWSE／TPEx 普通股驗證新增及啟用項目。空名單持久有效。名單按台北日期保存變更，同一交易日已執行的研究保留。

原 swing scheduler 在完成日、官方發布、執行窗口及 admission 檢查後，按交易日與代號建立每檔啟用股票的義務，提交至 JobService，再於同一 tick 執行一般輪巡。JobService 依可用 worker 續取下一檔，各自開啟 DB session。逐日設定與逐股結果由 migration 0109 的資料表保存，原全市場 checkpoint 持續使用原游標與策略 revision。停機期間按名單時間線及可驗證日曆補建，跨日重建保留當次 knowledge cutoff。

缺資料時，原歷史補件 Job 以官方交易日、日／週／月方法需求與公司事件證據決定工作。每次提交保留確切日期及官方回執；仍有可執行缺口即接續同一 Job，於月份邊界可讓出已有其他工作等待的容量。完成補件與價格結構發布後，喚醒對應交易日和股票。重查依據為輸入版本、實際錯誤的到期時間及未完成的 owner 工作。同交易場所、同年度報表沿用同一快取及來源範圍。個別 family 有結果時保留其觀察；全體狀態另檢查各啟用 family 的資料完整性。

固定研究先算七方向及量能事件，另讀日／週／月的完成技術、可用價格結構、量價、公司事件、法人與財務資料，再由原資格 owner 判斷能否繼續進出場研究。未出現訊號時保留 NO_SETUP，資料不足時保存 DATA_BLOCKED 與重查時間。Journal observation 與 program analysis 沿用既有 identity。研究結果的交易日、取得時間、各方向資格與方案狀態可分別查證。

`GET /api/research/trade-proposals/fixed-postclose` 預設讀最近已建義務的交易日。單一 `basis` 讀當日清單，單一 `stock_id` 讀個股歷史，兩者同時提供則讀取完整個股當日證據與 Journal 引用。未建義務的日期回報 `session_recorded=false`。

## 整理分析器與首次突破研究（方案 B）

`screening.version=4` 只執行 LEFT V2、RIGHT V2、Consolidation V1，以及獨立 volume／選配 accumulation。
quality、directions、left_reversal、consolidation 為必要設定；使用各 family 的 enabled 開關，沒有切回舊演算法的開關。
設定由原 AppSetting Owner 與 Alembic 0103 一次遷移，GET 不轉換舊設定。正式 Runtime 採用須另驗證。

右側 `directions.preparation` 的 omitted／null 都由 `RightPreparationSettings` 正規化，
GET 與 `direction_defaults.preparation` 使用同一 typed defaults。前端在設定進入表單前，
以同次 GET 的 defaults 補齊 preparation，完整保留自訂值及其他策略／風控設定；不自行複製數字預設，
也不將 `{}` 當成可保存的完成設定。PUT 回應若未重附 defaults，沿用本次已讀的 defaults。
其他必要子設定缺失會顯示設定讀取錯誤，不建立可寫入的空表單。這只是 wire 正規化，
不執行舊設定遷移、不啟動舊策略，也不在 GET 寫入資料。

Research 純函式 `screening_consolidation` 只描述結構與完成日事件；`screening_setup` 原方案層
再研究進場、結構停損、真實 TP 與 R。兩層均沒有新 Service、Writer、Queue、provider 或指標引擎。
ATR、BandWidth、日線 Volume 重用原 Canonical／Technical Owner；缺值保留 unknown。

- BOX 沿原上下各兩次、有間隔及交替觸邊、2～12 ATR 窗口；不強制量縮。COIL 將同一窗口分成
  四個按時間排列的包絡，要求上界不升、下界不降、兩側各有可調 ATR 收斂及末／首寬度比例；
  保存四段實際界限，不外推斜線。非 BOX 的 COIL 用最後已知包絡作固定觸發界限。
- CONTRACTION 為後半／前半平均日波幅與平均成交量同時收縮；可以與 BOX／COIL 多標籤。
  原窗口、RVOL1.3、CLV0.6／0.4、突破0.2 ATR、追蹤10／60日等主要門檻不改。
  型態資格與品質證據分開；觸邊數、收斂比例、ATR／BandWidth 比例及反證可檢算，不新增品質分數硬門檻。
- background 為結構開始前完成窗口的價格變動／該窗口末日 Owner ATR，標示 uptrend_pause、
  downtrend_pause、neutral、unknown。它只表示整理前背景，不推定突破方向。量能窗口跨已知公司行動
  時量比未知；不自行還原成交量。
- additive `consolidation.phase` 分 WATCHING、BREAKOUT_ATTEMPT、BREAKOUT_CONFIRMED、RETEST_HELD、
  FAILED_BREAKOUT、INVALIDATED、EXPIRED。影線越界、量不足、未知量或弱 CLV 只為 attempt；
  `observed_breakout_direction` 與七方向／plan_ready 分開，確認前仍是 C3、direction=0。
  收盤與前日 ATR 門檻、前20完成日均量（不含事件日）、CLV 同時成立才 C1／C2。
  回到突破邊界內為 FAILED_BREAKOUT，穿越對側含緩衝為 INVALIDATED；舊 state 都投影成 invalidated。
  逐日 transition 保存當時數值，回放只讀當次可見合格完成 bars；不重寫過去 observation。
- 已確認事件沿同一 range event_id。新模式的首次突破可以進價格研究，與舊 range_entry_mode=retest
  分離；之後回測守住可研究 retest。RIGHT MA／Swing 趨勢資格不阻擋整理。C3 不產生方向性價格方案。
  `plan_ready` 只准進詳細研究，正式提名仍走原資料、Price Map、流動性、資金、F03／F04 gate。
  新整理觀察與 RIGHT 一樣不受正式做空價格上限排除；獨立 volume 過濾不變，正式空方方案仍檢查上限。
- 原 PriceResearch additive `tw.consolidation_price_research.v1` 顯示 breakout／retest 兩個情境。
  停損必須有涵蓋突破邊界的 daily 真實 Price Map zone；Fib 或單純繪製區間不可補造 zone。
  同一 build_setup 驗證結構外停損、距離、近障礙、兩段 TP、加權毛 R 與股數；不足保持具體理由。
  每次只按該事件已確認的 entry mode 建正式方案。方案 identity 在舊 event／settings／technical
  revision 後增加 mode，breakout／retest 不互相覆蓋，同模式跨 observation 重跑仍去重。
- `screening_structures` 是 RIGHT／整理共用的 completed-window 與結構 reference 純函式。
  啟用新整理模式時，兩策略各保留自己的 event_id，重疊時間與價格且方向相容者附雙向 related_event_ids、
  relationship 及同一 sample_group_id。這是相關市場事件，不是兩筆獨立成功；同一整理的不同進場方案
  也共享該 sample group。後續統計須先按 group／事件處理重疊，不能直接加總日快照或兩種 entry mode。

原 F05 Journal、一般及 AI API、OMI_search 機械轉送、候選清單／詳情／設定頁呈現同一 contract。
七方向與事件 state 的外部名稱不變，phase 與交易資格分開。Source／隔離 Consumer 測試與正式 Runtime／Host／自然排程驗收分開。

## 右側 V2 盤後預備研究

啟用既有 `screening.directions.trend_enabled` 後，新評估由同一 Research owner 產生
`right_trend.version=tw.right_preparation.v1`；七方向與 v3 policy 不變，舊 frozen
payload 不增欄位、不重新宣稱量價確認。`directions.preparation` 可調區間近度、最小寬度、
正常 RVOL、CLV 及收斂參數；新評估凍結實際生效值。
這些值是研究起點，未經最佳化。詳細驗收見
[右側 V2 規格](../exec-plans/active/TW_RightTrend_PostClose_Preparation_20261117.md)。

- 前置方向沿 MA5／MA20／3 日斜率；MA20 斜率與 MA20／60 距離除前日 ATR。
  confirmed Swing 高低點序列、ADX14／DI、長週期均線分 pass／fail／unknown，不以 ADX25
  或 Swing 全部成熟作聯合硬門檻。未知 MA／ATR、未合格日 K 仍由原 Technical 資格阻擋。
- 先以排除當日的價格窗口，或 confirmed impulse 後修正的水平包絡定義上下緣；有 confirmed
  支撐／壓力才使用回測／續勢局部觸發。通用推進／回檔／壓縮／延續可附類旗形、窄幅標籤。
  類旗形只宣稱水平包絡，斜向動態邊界尚未估計。無完整 Swing 仍可有方向性 WATCHING。
- 區間內且寬度至少 0.5 前日 ATR 才給合法距離；多 `(upper-close)/width`、空鏡像，
  初值 ≤0.20 為 NEAR_TRIGGER。區間外、極窄與未知不截零、不參與近觸發排序。
  單根影線穿越不確認。新右側數值均以凍結 evidence 的前日 ATR 作比較尺度。
- 正式確認須收盤越過前20根窗口高／低加 0.2 前日 ATR，前20完成日均量（不含當日）RVOL≥1.3，
  多 CLV≥0.6／空≤0.4 才為 CLOSE_CONFIRMED／plan_ready。低量、未知量與弱收盤位置
  分別保留研究原因。原異常爆量2倍及整理規則不變。原始成交量窗口跨公司行動則量比未知。
  局部回檔邊界與完整窗口確認價各自可見；僅局部續勢越界不升級正式確認。
- Fib 的方向性 confirmed impulse 選擇由 Research 擁有，數值與精度重用原 Technical
  `build_fibonacci_evidence`，不另建指標引擎。保存所有可見錨點、日期、價格基準與 revision；
  Technical 目前未區分 major/minor 的錨點明示 `owner_confirmed`，不虛構級別。
  回撤／延伸與真實結構逐點交集可見，未對齊仍是投影。回檔與推進均量比、MA 延伸分軸顯示。
- `screening_setup.build_price_research` 同時服務左右側；右側輸出
  `tw.right_price_research.v1`，S1/S2 或 R1/R2 各有突破、回測、延續價格情境。
  無相應局部結構的延續情境明示未確認。結構外1 ATR、1～4 ATR 距離、真實 TP、近障礙、
  資金與流動性分別保留原因。Fib 不作 stop/TP；正式 `build_setup` 仍拒絕無真實停損結構者。
  缺 TP、低毛 R 或零股數不刪研究。
- 原 Scheduler 保持全市場輪轉與既有預算，不以 cheap top-N 截斷慢趨勢。右側觀察不受
  正式做空200元上限影響，其餘策略方向過濾保持原值；正式空方資格仍在方案層。
- 原 F05 identity 保存日快照及設定／技術版本，同輸入重跑去重。`latest_events=true`
  對新右側未採納 OMI_SCREEN 依股票／方向／子型態取最新 head，且只展示已驗證日曆的
  最近完成交易日；該日期是 active view 邊界，不宣稱官方資料已到齊。無新候選則舊卡退出。
  依合法區間距離排序後分頁，無合法距離者另組。AI_NOMINATION／USER_NOMINATION
  沿原正式 move revision 保留原 frozen evidence，不從聊天或 PROGRAM_NOMINATION 推定採納。
  歷史 API（latest_events=false）可讀全部日快照，retention 不對新右側自動寫 tombstone。

以上為 Source contract；Launcher 採用、MCP Host schema cache 與自然盤後全市場產出必須另驗。

## 蓄勢後放量啟動特殊事件

`screening.accumulation` 是 optional 設定，缺省不序列化，既有設定及 Journal hash 不變。啟用後在原 `volume` family additive `event_subtype=accumulation_launch`，`research_category` 保持空值，與七方向及原異常爆量並存。`event_subtype=volume_anomaly` 篩選原未帶 subtype 的爆量，避免把新事件接到舊爆量的續追 anchor。原 F05 Journal、觀察排程、repair、Job 與 Reader 都不換 Owner，沒有新 table／migration／Service／Writer。

純函式 `screening_accumulation` 只吃原 Bar／Technical Owner 完成日線及 ATR。前期窗口排除事件當日，檢查整理寬度，並把低點墊高、下影收復次數、前後半均量比、前後半波幅比列為獨立可解釋跡象。當日另要求量比、正報酬、紅 K、強勢收盤，以及漲幅或實體／前日 ATR 達標。門檻由 typed settings 與原設定頁調整；不是單一 RVOL 條件，也不要求漲停或遠離突破位。

提前 watching、第一根 triggered、price-volume confirmed、上影／後續回吐、invalidated、expired 分開呈現。跳過一次排程仍沿 anchor 重播當時可見完成 bars，保留第一個觸發日。同一事件跨日 observation 共享 ID，每日凍結獨立證據；原 `latest_events` 投影選最新，重掃同輸入不再建立觀察。所有此 subtype 都保持 `plan_ready=false`，不建立持倉、委託或交易方案。這是量價代理證據，不識別主力；量價指標的用途與限制可參考 [Fidelity Accumulation Distribution](https://www.fidelity.com/learning-center/trading-investing/technical-analysis/technical-indicator-guide/accumulation-distribution)，本實作沒有複製 OBV／CMF 指標。

歷史研究沿同一 Owner 讀取本機 cache：預設重用既有 400 根；更長窗口只在觸發候選時讀取，範圍由原 Bar contract 上限與設定驗證。沒有外部 refresh、額外 scheduler 時間切片或永久 pending。歷史事件以各自截面可見的蓄勢數、寬度／位置、量比、實體／CLV、漲幅及突破特徵做標準化等權距離，相似度 `1 - mean(min(1, distance/scale))`。先依時間去除同一 follow-up 事件，再對符合相似門檻者保留最早且後續 20 日窗口不重疊的樣本；後續報酬不參與選樣。

每個事件以事件收盤為參考，分別計算後續 1/3/5/10/20 個 owner-confirmed expected sessions：`end_close/event_close - 1`、`max(0, max(high)/event_close - 1)`、`min(0, min(low)/event_close - 1)`，輸出為百分比。跌回突破位只在原事件已突破者統計，跌回起漲區用事件前收盤；回吐用事件當日漲幅的設定比例，皆檢查後續任一收盤，不推定日內 OHLC 先後。完整／缺值／未成熟各期限分開計數，未成熟和缺值不列入分母；未知保持 null。逐事件含日期、feature distances、參考價／期末價／最高最低，可檢算。

所有價格與 reference levels 使用同一 `analysis_anchor`／basis revision；公司行動或日曆資格不明則 history data_blocked，仍保留已合格的新候選。成交量沿 Owner 的 raw shares，偵測窗口跨已知公司行動者保守排除，不捏造量能還原。資料是目前可見 cache 的歷史重建，不宣稱當年 receipt-time 完整回測。樣本不足顯示無法推定，高回吐加 `HISTORICAL_GIVEBACK_RISK_*D`，均不淘汰候選或暗示收益保證。

歷史 section 凍結在各自 observation；不複製到同股其他方向的 evidence。清單摘要保留各期限數字與限制，`events_included=false`，逐事件明細從原 detail endpoint 讀取。普通 API、`/ai`、OMI_search 機械轉送同一 subtype filter／payload，Frontend 不重算市場語意。清單由 Backend 提供 `event_subtype_filter_supported=true`；缺少旗標時停用該篩選，避免舊 Runtime 忽略新參數而展示未篩選結果。正式啟用需 Backend／consumer adoption 與設定保存；Source／合成 E2E／本機 cache 測試不代表自然排程或 Launcher 部署驗收。

## 七方向、設定與正式 Consumer

七方向保持 LEFT_LONG／SHORT、RIGHT_LONG／SHORT、CONSOLIDATION_LONG／SHORT／UNDECIDED。
異常爆量與蓄勢放量沒有第八方向，C3 只有觀察資格。`multi_strategy.evaluate_screens` 直接呼叫各新版純函式一次，
`screening_primitives` 保存共用數值／日期／觸邊／事件 identity，`screening_volume` 擁有獨立量價事件續追。
不再有遞迴執行 v1 後覆蓋 v2／v3 的分支，`screening_events_v2`、`screening_directions` 已移除。

TW factor score／日週權重 selector 已移除；相同運算仍被美股正式使用，已歸到 `us_market.observation_scoring`。
TW Daily zone_rebound 提名、舊 scanner HTTP 與 `screening.swing`／`screening.swing_discovery` MCP capability 已移除。
獨立 Mid-Swing 手動研究仍使用原日線 timing、週線結構、風控與 Journal；公開 discovery 只接受 Mid-Swing。
當前三策略使用 `assess_tw_swing_inputs` 的資料／流動性／Price Map 資格，不能反向依賴舊 F01 timing selector。
一般市場技術排行仍是資料能力，不產生第二套交易提名。

原觀察 scheduler、修補與 checkpoint Owner 不變；只有當完成日線不可用時才需要歷史修補。
新版設定修訂會令既有 checkpoint 重新評估。同股多 family／方向事件以原 event／settings／technical revision 去重；
最新事件篩選在分頁之前執行。刪除 head 不復活舊 observation，跨日快照不能當成獨立成功樣本。

方案沿原 `screening_setup`、F03／F04、Price Map、tick、兩段真實目標、加權毛 R 與股數／風險預算資格。
沒有結構或障礙空間就回具體理由，不製造目標。RIGHT 趨勢資格不約束整理首次突破／回測。
quality 是現行必備風控，不是版本開關；持有觀察窗及 ATR 管理、成本 unknown、同根順序 ambiguous 均保留。
已保留的新策略與量價事件的 frozen risk 由 `FrozenScreeningRisk` 只投影必要風控值，不載入已退役 selector 設定。

`tw.program_nomination` 接受現行 v4 與切版前保留下來的新策略 frozen observation。歷史設定僅由 Research 的
`screening_frozen_settings` 讀取：必須精確往返原序列化／settings revision，且原訊號有保留的新版策略 evidence；
不開放舊設定 GET／PUT、不恢復被退役的 selector，也不把新設定寫回舊證據。detail API 的 `program_analysis_supported`
由 Backend 決定，Frontend 不猜版本。恢復仍重驗 Canonical／technical／parameter revision，資料變動回 data_blocked。
這個 private compatibility seam 在支援的 frozen observation／checkpoint 均有終態、命令相容期退休後移除；
negative tests 拒絕被退役策略、未知版本、改變序列化與 revision 不符。
一般 HTTP、AI API、MCP 都使用同一 Journal 投影與 typed schema；GET 不隱性分析、修補或寫入。

## 已授權舊研究清除與部署邊界

2026-11-17 使用者授權移除被新版取代的舊 TW 歷史，不要求保留其 frozen Journal reader。
Alembic `20261117_0102` 按 market、策略版本及 evidence owner 逐鏈匹配，沒有日期切線：

- `tw.research.observation.v1` 的 TW factor score 與 `tw.nomination.zone_rebound.v1`。
- 已知 screening policy 的 reversal／trend／range，缺少相應 `tw.left_reversal.v1`／`tw.right_preparation.v1`／`tw.consolidation.v1` evidence。
- 由上述 observation_source 衍生的舊 Mid-Swing 程式方案；獨立 Mid-Swing 不匹配。
- 沿研究引用刪除純研究 conditional Candidate／Pending，以及該 creation_id 的 terminal `tw.program_nomination` Job。

所有 volume（含 accumulation）、新版 evidence、美股、獨立 Mid-Swing、manual stage 或有 Native／execution 引用的候選都排除。
不開啟或改寫 execution DB、真實命令、成交、持倉、訂單成本與風控日誌。Journal immutable triggers 僅在 migration
同一 transaction 內暫時移除並恢復；revision 從子到父刪除，失敗 rollback。混合新舊 chain 不做猜測刪除。

Alembic `20261117_0103` 只改 `tw_observation_screening` 設定列：移除 minimum_score、daily_weight、weekly_weight、factors、
reversal.lookback／minimum_move_pct／minimum_deviation_atr、plan.stop_buffer_atr、quality.range_entry_mode；
保留現行門檻、風控、各 family 開關與 accumulation 啟用狀態。原設定 Owner 沒有獨立歷史設定表。
schema 必須先到 0103 才載入新 Source，不能在舊 Runtime 上單獨寫入 v4 設定。

正式 SchemaUpgrade 由原 Launcher 執行，流程包含 stop／migration／successor，見 [RuntimeControl](RuntimeControl.md)。
本輪未授權 restart，因此實體 purge 與正式設定遷移尚未套用。已透過原 Journal DELETE API 追加精確刪除標記，
讓匹配舊候選退出有效清單；這不等於實體清除。實際 receipt 與待刪數量記於本次執行紀錄。

## 左側自適應波動、價格研究與反應追蹤

`screening.left_reversal` 是現行必備設定，使用 `reversal.enabled` 控制新觀察。
訊號以 `reversal_evidence.version=tw.left_reversal.v1`、價格研究以 `tw.left_price_research.v1` 明示規則。
不再執行固定漲跌幅／當日 ATR 舊判定，也不計算舊門檻 benchmark。

- 異常判斷：3／5／10／20 完成日累積報酬，分別和同期間歷史報酬比較；任一方向相符的尾端分位即可作異常證據，不要求固定 10%、1.5 ATR 或振盪指標反轉。預設尾端 5%、最多 252 筆、最低 60 筆；平均、sample standard deviation（ddof=1）、midrank percentile、線性插值分位與 Z 可檢算。歷史窗口結束不晚於當次報酬窗口起點；重疊歷史窗口不視為獨立交易績效。Canonical 缺期／未合格窗口排除並計數；本次窗口不足則 unknown。
- 前期波動：預設使用前一完成日 ATR，可改用前 20 根 ATR 中位數，均排除事件當日；當日 ATR、前日、中位數與擴張比同時保存。ATR 是價格尺度，不冒稱 n 日標準差。零 variance 保留 Z unknown。
- 結構：仍需 confirmed Swing、結構年齡與近端距離；新入選前曾有效破位的結構不可重新當成完整支撐。`quality.structure_break_margin_atr` 與 `reclaim_margin_atr` 分開；遷移明確化既有有效值，新設定預設兩者各 0.2 ATR。K 棒實體、上下影、CLV、量比與 DMI 是附加證據／反證，不增加全部必過的右側 gate。
- 反應：原 Journal 最新同方向觀察供應原 event／anchor，從 Swing 確認日（結構首次可知）重播首次觸及。完成日數從觸及後開始，首根日 K 不假定觸及與高低點先後，MFE 以首觸收盤作參考，從下一完成日計算。預設觸及容許 0.25 ATR、反彈檢視 0.5 ATR、反向量比 1.5、追蹤窗 40 完成日。3／5／10 日狀態、零反彈、再次測試、回吐與放量破位均是研究檢視，不是持倉報酬或強制退場。失效／到期歷史保留。
- 價格研究：`screening_setup` 從具來源的 daily Price Map zone 選包含原 Swing 的 S1／R1，再選不重疊的下一層 S2／R2。每個方案獨立使用自身 zone 入場、結構外 buffer 停損、近端障礙及真實目標，缺第二層明示 unknown；不自動將原持倉改用第二層。每股風險與理論加權 R 先計算，預算／股數／流動性資格再附上。單一目標、低 R、買不起整張保留價格研究；正式提名仍經原 `build_setup`、F03／F04 與候選去重，預設採第一方案。
- 保存／讀取：原 observation writer 可附現成 qualified Price Map 價格研究；詳細分析若之後產生 Price Map，原 `tw.program_nomination` Job result 保留 `price_research`。目前 proposal detail read additive `program_analysis`，與 frozen `proposal.evidence` 明確分開；historical `decision_at` 不混入新 Job 結果。HTTP／MCP／Frontend 使用同一 Backend 值，不新增 Writer、table、queue、provider 或讀取時修補。
- 新左側正式方案的 `management.close_invalidation_action=warning_only` 區分研究收盤失效與硬停損；原 proposal 的 stop 與 management 不被新版覆寫。監看即使超過進場期限仍可提供左側完成日反應，期限仍保持過期。

最新 observation monitor 另外以 frozen settings 及當前合格完成日線重播原 anchor；技術參數 revision 改變明示 unknown，不改 frozen evidence。未終止事件保持原 anchor；失效或到期後僅更晚確認的新結構可形成新 event，不能復活原失效支撐。

以上為 Source 契約；正式 release、自然 scheduler 及市場績效須分別驗收。

## 驗證限制

隔離合成資料可驗證公式、邊界、時點、保留資料與精確清除、參數保存與操作畫面，不能證明策略勝率、真實市場入選數、自然排程吞吐或正式 runtime 已載入。預設門檻是研究起點；後續績效驗證須按事件去重、保留當時 universe／參數／資料截止時間，再做樣本外評估。
