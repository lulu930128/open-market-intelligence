# OMI Architecture Index

本頁是架構文件的導航入口，不保存短期 implementation inventory。

## Current Product / Architecture Truth

- [Product Vision](../product/ProductVision.md)：產品定位、市場角色與非目標。
- [Operating Model](../product/OperatingModel.md)：各 plane 的責任與互動方式。
- [Quality Bar](../product/QualityBar.md)：資料、架構、AI、UX 與驗證品質門檻。
- [Backend Architecture](BackendArchitecture.md)：dependency direction、ownership、transaction、health 與 migration 原則。
- [Runtime Control](RuntimeControl.md)：launcher-owned 固定 runtime API、專用授權、durable receipt 與尚未解鎖的 restart gate。
- [Execution Simulator Qualification](ExecutionSimulatorQualification.md)：獨立 SDK 檢查、LOCAL MOCK command boundary 與真實模擬環境封鎖條件。
- [Dedicated Execution Runtime](LiveExecutionRuntime.md)：獨立 Journal／KGI session owner、typed 雙 Space 與 mutable strategy；native stdin／local pipe、正式唯讀 Session 與 detached process 已驗證，真實 Order/Deal callback、live order 與 native SL/TP protection 尚未驗收。
- [Held Stock Exit Plans](HeldStockExitPlans.md)：既有持股固定股數／限價計畫、原 Journal 保留、當日市場證據與每日 scheduler hook；預設關閉，正式 runtime／broker 尚未部署驗收。
- [OMI Decision Contract](OmiDecisionContract.md)：唯一 outward AI decision contract。
- [Atlas Company News](AtlasCompanyNews.md)：OLA 個股新聞 Document 的唯讀 API 與 omi.ask 整合。
- [Financial Date Semantics](FinancialDateSemantics.md)：財務期間與日期語意。
- [Market Temporal Contract](MarketTemporalContract.md)：Market Session、item finalization、authority、release、reconciliation 與 freshness 的正交 axes。
- [Taiwan Technical Research](TaiwanTechnicalResearch.md)：技術參數、Price Map 結構、背景 snapshot 與唯讀 Scanner 的責任與驗收。
- [Mid-Swing Research](MidSwingResearch.md)：中線日／週／月證據、風險股數、進場／持有期、bounded discovery 與 research-only 邊界。
- [Multi-Strategy Screening](MultiStrategyScreening.md)：台股七向研究分類、異常爆量／蓄勢放量特殊事件、同股歷史比較、可調參數與事件關聯；舊台股 selector 退役與精確清除，獨立 Mid-Swing／美股及共用能力保留。
- [US Watchlist Research](USWatchlistResearch.md)：美股觀察名單技術研究、Journal 市場邊界、分批掃描與公司行動資料限制。
- [Research Proposal Lifecycle](ResearchProposalLifecycle.md)：台股／美股研究候選的刪除、版本保留、分頁與重掃去重。
- [Radar v2](RadarV2.md)：Radar contract、evaluation 與 legacy audit boundary。
- [Intraday Radar v1](IntradayRadarV1.md)：全市場輕量 discovery、coverage 與 deterministic candidate source seam；runtime／live 尚未驗收。

## Planned Direction

- [Roadmap](../product/Roadmap.md)：milestone 與尚未完成的產品方向；planned／target／future 項目不得推定為已支援。

## 最後已記錄的實作狀態

- [Current Implementation State](CurrentImplementationState.md) 只整理最後一次有證據的 source／runtime／live／product checkpoint。
- 它不是即時 health page；實際 runtime 仍以 launcher identity、selected port、migration、API 與正式 session evidence 為準。

## Executable truth

Dataset、capability、owner、refresh operation、projection、health 與 lineage 必須由 source 內 typed registry／catalog／contract提供。文件可以說明理由與讀取方式，不複製完整 inventory 或固定數量。

Architecture constraint 與已接受 debt 應由 machine-readable constraint／debt manifest 與 architecture tests 執法；若尚未建立，文件必須如實標記，不得把文字規則描述成已機械保護。

Source capability truth 由 source registry／typed contract 擁有；running capability truth 由 runtime `/api/ai/tools`、loaded source identity 與 migration 判定。兩者不一致時是 runtime adoption mismatch，不是兩份同時有效的 current truth。

## 歷史與任務文件

- `docs/exec-plans/active/`：新任務的 active Prompt／Plan／Progress。
- `docs/exec-plans/completed/`：已完成任務的執行紀錄。
- `docs/agent-runs/`：既有歷史任務資料，不是 current truth。
- `docs/archive/architecture/`：歷史 architecture review／snapshot。

Durable 結論回寫本目錄或 `docs/product/`；短期進度、單次 acceptance artifact 與 dated rollout state 留在 task／archive surface。
