import type { ResearchCategory, ResearchMarket, ScreeningSignal } from "@/types/researchTrade";

type StrategyQuery = ["screening_family", ScreeningSignal["family"]]
  | ["research_category", ResearchCategory]
  | ["event_subtype", "volume_anomaly" | "accumulation_launch"];
export type StrategyEventValue = "" | "fixed" | StrategyQuery[1];
export type CandidateDirection = "" | "long" | "short" | "neutral";
type StrategyOption = { label: string; query: StrategyQuery; direction?: Exclude<CandidateDirection, ""> };

// One presentation mapping owns both native options and their existing API filter.
// Directional categories already constrain direction; do not send a second filter.
export const strategyEventGroups: { label: string; options: StrategyOption[] }[] = [
  { label: "左側交易", options: [
    { label: "全部左側", query: ["screening_family", "reversal"] },
    { label: "左側做多", query: ["research_category", "LEFT_LONG"], direction: "long" },
    { label: "左側做空", query: ["research_category", "LEFT_SHORT"], direction: "short" },
  ] },
  { label: "右側交易", options: [
    { label: "全部右側", query: ["screening_family", "trend"] },
    { label: "右側做多", query: ["research_category", "RIGHT_LONG"], direction: "long" },
    { label: "右側做空", query: ["research_category", "RIGHT_SHORT"], direction: "short" },
  ] },
  { label: "整理／收斂", options: [
    { label: "全部整理", query: ["screening_family", "range"] },
    { label: "整理做多", query: ["research_category", "CONSOLIDATION_LONG"], direction: "long" },
    { label: "整理做空", query: ["research_category", "CONSOLIDATION_SHORT"], direction: "short" },
    { label: "整理方向未定", query: ["research_category", "CONSOLIDATION_UNDECIDED"], direction: "neutral" },
  ] },
  { label: "特殊量價事件", options: [
    { label: "全部量價事件", query: ["screening_family", "volume"] },
    { label: "異常爆量", query: ["event_subtype", "volume_anomaly"] },
    { label: "蓄勢後放量啟動", query: ["event_subtype", "accumulation_launch"] },
  ] },
];

const options = strategyEventGroups.flatMap(group => group.options);
export function candidateStrategyFilter(value: StrategyEventValue, market: ResearchMarket) {
  return market === "TW" ? options.find(option => option.query[1] === value) : undefined;
}
