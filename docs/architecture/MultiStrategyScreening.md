# 台股三類自動篩選

本文件描述台股三類自動觀察的 source 契約；首次後端採用與查詢驗證記錄於本機執行計畫，正式 runtime 仍須另行驗證。台股自動觀察改用左側反轉、異常爆量、區間整理出方向，舊 Mid-Swing 保留明示手動與歷史能力。美股仍沿用原觀察設定。

## 責任與資料

`research/screening_contract.py` 擁有 typed 設定及凍結訊號；`research/multi_strategy.py` 是無 IO 的分類評估器。`observation_screening` 只讀同一完成日的 Canonical analysis 日線，由 `TaiwanTechnicalService` 計算 MA／ATR 與已確認轉折。技術輸出省略的 OHLC，依日期連回同一份 Canonical series；不另讀 raw 價格，不重新實作指標。

日線共同資格包含 owner 的連續性、資料時點與價格基準資格。各類另用 owner 的 method availability；MA 暖機不足不連帶排除單純爆量，ATR 未合格時不得形成需 ATR 的交易方案。日線缺漏仍透過既有 bounded history Job 處理；目前沿用既有 Mid-Swing preparation 範圍，缺料時可能仍準備週線。日線已可用則直接評估三類，不等待週線或 Price Map。這是有界、已存在的 repair owner，沒有新增 provider 路徑。

## 分類定義

| 類別 | 觀察成立 | 詳細交易分析 |
|---|---|---|
| 左側反轉 `reversal` | 回看累積漲跌幅及 MA 偏離達門檻，且接近已確認的支撐／壓力轉折；涵蓋跌深與漲多 | 對應日線結構區進場，區外 ATR 緩衝停損；不要求週線順勢 |
| 異常爆量 `volume` | 當日量／前 N 日均量達門檻；分母排除當日，缺量不當作零 | 收盤位置與價格突破同時支持方向，且 ATR 可用時才分析延續方案；其餘保留方向型或無方向觀察 |
| 區間整理出方向 `range` | 上下緣各有足夠、相互間隔的觸及，區間寬度落在設定範圍；不要求 Squeeze | 固定原區間追蹤突破、回測守住、回區失敗與到期；以突破邊緣回測進場、對側結構加 ATR 停損 |

同股可同時符合多類。`rank_value` 僅表達各類本身的數值強度，不作跨類勝率或綜合加總。所有期間計算只使用基準日前已完成的 bars，轉折必須有可見的 `confirmed_at`。

區間以 anchor 起訖日期及 event ID 固定；下一個交易日重用最近一筆、同參數版的區間觀察。價格還原尺度改變時，從當次 Canonical series 的相同 anchor 日期重建上下緣，不拿舊尺度直接比較新價格。anchor 資料缺少則 blocked。終止事件後可形成新區間。

## 設定、保存與追蹤

設定沿用 `/api/settings/observation-screening`，台股增加 `screening`；各類啟用、窗口與門檻、流動性、風險預算、股數單位、R 與持有期均由 typed model 驗證。畫面直接保存 Backend 回傳的完整設定。舊 client 未送 `screening` 時保留既有三類設定；舊分數權重留作相容欄位，不作台股新三類的入選門檻。

參數變更會讓排程重新評估先前入選與排除的股票，仍受既有輪轉與每輪預算控制；不保證按下保存後全市場立即完成。新評估凍結完整參數、設定 hash、技術參數版與輸入 revision；舊紀錄不重算。

休市日可自動續跑最近已完成的交易日，不建立休市日 K 線或 checkpoint，不重新發出相同事件方案。時段開關、verified calendar 與原補資料上限見 [排程契約](MidSwingResearch.md#排程歷史修補與退役)。週末可延長原流程的工作時間，不代表補資料或研究已全部完成。

保存仍只有 F05 Journal，不增加資料表。外層 `research.observation.v1` 保持 observation 身分；新 `strategy.version=tw.research.observation.v2` 與 typed `screening` 增加方向 `0`，明確表示未判明方向。舊 payload 不序列化缺省 screening，既有 evidence hash 不變。新讀者可讀舊紀錄；舊二進位不能讀新的 enum／欄位，採用時必須同步 Backend／Frontend／MCP reader，不能在新紀錄寫入後直接退回不支援它們的 reader。

觀察以股票、基準日、類別、事件及設定／技術版本去重；跨日保留分開的評估證據並共享 event ID。一般與 `/ai` 清單可依 `screening_family` 和 `direction=neutral` 過濾。`latest_events=true` 在方向篩選及分頁前以市場、股票、契約、工作分類、policy、類別、參數版及事件選最新已知 head；刪除最新事件不復活舊觸發。Frontend 預設使用此投影並可取消，API 缺省仍回所有已保存紀錄。這些跨日觀察不能當作獨立回測樣本。

詳細分析沿用 `tw.program_nomination` Job。v1 同一筆凍結觀察只分析一次；v2 資料受阻或 error 可在 Price Map metadata token 改變後重試，含首次最多 3 次，同輸入不重跑。Canonical／技術參數改變則需新觀察，不能拿舊凍結輸入套新資料。排程沿原 deadline 每輪最多檢查 10 筆現有 jobs，以 cursor 接續；不增加 provider 修補額度。未有方向、R 不足、結構目標不足回傳 `watching`，資料問題為 `data_blocked`，均保留觀察。`expired`／`invalidated` 保留歷史而不代表繼續有效。保存政策見 [研究提案生命週期](ResearchProposalLifecycle.md)。

## 交易方案與監看

`screening_setup` 使用日線 Price Map 的兩個獨立有利結構目標，沿用台股 tick、F03 的分段加權毛 R 與 F04 資格。風險預算及名目上限先決定股數，再以兩段股數計算 R。低於門檻則保留觀察，不移動停損或捏造遠目標；成本未知仍保留未知。

新方案版本為 `tw.screening.<family>.v1`，持有時計沿用已存在的 `MidSwingWindow`（20／40 完成交易日、另計進場有效期），該欄位在新方案只代表時間契約。`screening_setup`／`screening_settings` 保存新策略數值；不混入舊週線策略證據。同一類事件、方向、設定與技術參數版只建立一次方案；來源觀察 id 或新基準日不能重複建立同一事件方案。

唯讀 monitor 對新方案使用完成日線品質、固定結構失效、當前實際成交與 F03 當前加權 R；不要求舊 Mid-Swing 週線分數或 F01 setup。既有舊方案監看不變。所有三類方案仍 research-only，禁止 promotion／stage；GET 不寫 Journal、enqueue 或修補資料。

## 可選品質規則 v2

`screening.quality` 省略或 null 維持 v1 序列化與規則；存在時由 `ScreeningQualitySettings` 與 `FamilyPlanQuality` 擁有參數、單位、範圍與相依驗證，GET settings additive `quality_defaults` 供 UI 使用，不在展示層複製預設值。訊號 policy 為 `tw.screening.three_families.v2`，方案為 `tw.screening.<family>.v2`，參數與管理規則凍結於 Journal。

- 左側分結構附近試單／價格收復；檢查結構年齡及確認後失守。收復依前一日高低價與明示 ATR 緩衝，不要求週線轉向。
- 爆量記錄原事件量能及邊界，可跨正常量交易日追蹤突破／回測；新爆量不覆蓋未終止事件。失效及到期終止該事件。
- 區間需要有序交替觸邊；單根日 K 同碰上下緣不提供順序證據。突破／回測入場各有明示模式。
- Price Map 真實結構才可作固定目標；Fib 等衍生區保留為障礙。近障礙距離不符 ATR／R 就不成方案，不能跳過；停損是結構外緩衝，再檢查總距離上下限。容量用前期常態成交金額並排除當日量。
- 目前支援兩個固定結構目標、可調分批比例、首段後移至進場價及選用 ATR 追蹤；沒有無固定 TP2 的 runner 模式。毛 R 是目標情境，不是期望值。週線／市場背景和組合曝險目前保持 unknown，未新增強制週線閘門。
- 管理的 ATR 凍結於方案建立時；保護只收緊，已完成日 K 決定的新保護下一根才生效。收盤失守／明示時間退出於下一根開盤模擬執行；同日順序無法確定仍為 ambiguous。
- v2 `MidSwingWindow.holding_sessions` 是有界觀察窗；40 日窗可讀 20／40 節點，20 日窗只能讀 20。到觀察截止不強制平倉，已退出、部分已實現、未實現與未結案分開。v1 原到期回放保留。
- monitor 重驗凍結失效與現價的 ATR、R、追價及風險上限；所有方案仍 research-only，不產生執行許可。未知成本不當零，淨資格不宣稱合格。

Backend 與 Frontend 已增加 reader；MCP 原樣轉送 backend proposal／summary，沒有另一份策略計算。首筆 v2 寫入後回退只能關閉新產生規則，保留 v2 reader；不可用刪除資料配合舊二進位。此段是 source 契約，正式採用及即時驗收需另外查 runtime receipt。

## 驗證限制

隔離合成資料可驗證公式、邊界、時點、舊紀錄相容、參數保存與操作畫面，不能證明策略勝率、真實市場入選數、自然排程吞吐或正式 runtime 已載入。預設門檻是研究起點；後續績效驗證須按事件去重、保留當時 universe／參數／資料截止時間，再做樣本外評估。
