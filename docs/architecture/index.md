# OMI Architecture Index

本頁按任務導航現行契約，不複製產品規格、能力清單或 Runtime 狀態；產品方向與驗收見下列 product 文件，現況與歷史 checkpoint 分開判讀。

## Current Product / Architecture Truth

- [專案分工與驗證產物](ProjectOrganization.md)提供新增功能、唯讀診斷與測試的目錄選擇和驗收方式。
- [Product Vision](../product/ProductVision.md)：產品定位、市場角色與非目標。
- [Operating Model](../product/OperatingModel.md)：各 plane 的責任與互動方式。
- [Quality Bar](../product/QualityBar.md)：資料、架構、AI、UX 與驗證品質門檻。
- [Backend Architecture](BackendArchitecture.md)：dependency direction、ownership、transaction、health 與 migration 原則。
- [Runtime Control](RuntimeControl.md)：Launcher-owned 生命週期、固定命令、授權與 durable receipt；採用狀態另查 Runtime 證據。
- [Execution Simulator Qualification](ExecutionSimulatorQualification.md)：獨立 SDK 檢查、LOCAL MOCK command boundary 與真實模擬環境封鎖條件。
- [Dedicated Execution Runtime](LiveExecutionRuntime.md)：獨立 Journal／KGI owner、台美股執行與已授權出場；Source、Loaded Runtime、券商及保護驗收另見狀態與對應證據。
- [Held Stock Exit Plans](HeldStockExitPlans.md)：既有持股限價計畫、授權、當日市場證據與每日 scheduler hook；與新版 trade plan／持倉保護的關係見執行契約。
- [OMI Decision Contract](OmiDecisionContract.md)：唯一 outward AI decision contract。
- [Atlas Company News](AtlasCompanyNews.md)：OLA 個股新聞 Document 的唯讀 API 與 omi.ask 整合。
- [Financial Date Semantics](FinancialDateSemantics.md)：財務期間與日期語意。
- [Market Temporal Contract](MarketTemporalContract.md)：Market Session、item finalization、authority、release、reconciliation 與 freshness 的正交 axes。
- [Taiwan Technical Research](TaiwanTechnicalResearch.md)：技術參數、Price Map 結構、背景 snapshot 與唯讀 Scanner 的責任與驗收。
- [Swing Research V2](SwingResearch.md)
- [台美股研究收尾與跨資產能力盤點](CrossAssetResearchStatus.md)
- [Mid-Swing Research](MidSwingResearch.md)：中線日／週／月證據、風險股數、進場／持有期、bounded discovery 與 research-only 邊界。
- [Multi-Strategy Screening](MultiStrategyScreening.md)：台股七向研究分類、異常爆量／蓄勢放量特殊事件、同股歷史比較、可調參數與事件關聯；舊台股 selector 退役與精確清除，獨立 Mid-Swing／美股及共用能力保留。
- [US Watchlist Research](USWatchlistResearch.md)：既有分類自選股掃描、獨立固定研究名單、Journal、批次取得與公司行動語意。
- [Research Proposal Lifecycle](ResearchProposalLifecycle.md)：台股／美股研究候選的刪除、版本保留、分頁與重掃去重。
- [Radar v2](RadarV2.md)：Radar contract、evaluation 與 legacy audit boundary。
- [Intraday Radar v1](IntradayRadarV1.md)：台股全市場輕量 discovery、coverage 與 deterministic candidate source seam；實際採用另查驗收證據。

## Planned Direction

- [Roadmap](../product/Roadmap.md)：台美股交易保護、MCP 資料、掃描及跨市場維護的優先順序；不作為已支援聲明。

## 最後已記錄的實作狀態

- [Current Implementation State](CurrentImplementationState.md) 依日期與受影響 surface 保存已驗證 checkpoint。較早的「最新」狀態只代表當時，不是整體現況。
- 它不是即時 health page；實際 runtime 仍以 launcher identity、selected port、migration、API 與正式 session evidence 為準。

## Executable truth

Dataset、capability、owner、refresh operation、projection、health 與 lineage 必須由 source 內 typed registry／catalog／contract提供。文件可以說明理由與讀取方式，不複製完整 inventory 或固定數量。

Architecture constraint 與已接受 debt 應由 machine-readable constraint／debt manifest 與 architecture tests 執法；若尚未建立，文件必須如實標記，不得把文字規則描述成已機械保護。

Source capability truth 由 source registry／typed contract 擁有；running capability truth 由 runtime `/api/ai/tools`、loaded source identity 與 migration 判定。兩者不一致時是 runtime adoption mismatch，不是兩份同時有效的 current truth。

## 歷史與任務文件

- `docs/exec-plans/active/`：按需保存可續作任務的目標、進度與證據，格式見 本機 `docs/exec-plans/index.md`。
- `docs/exec-plans/completed/`：已完成任務的執行紀錄。
- `docs/agent-runs/`：既有歷史任務資料，不是 current truth。
- `docs/archive/architecture/`：歷史 architecture review／snapshot。

Durable 結論回寫本目錄或 `docs/product/`；短期進度、單次 acceptance artifact 與 dated rollout state 留在 task／archive surface。
