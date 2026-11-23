export const stockGroupedProjection = "research.proposal_list.stock_grouped_summary.v1";

export function stockProposalGroups<T extends { market: string; symbol: string; stock_name?: string | null }>(items: T[]) {
  const groups = new Map<string, { market: string; symbol: string; stock_name: string | null; scenarios: T[] }>();
  for (const item of items) {
    const key = `${item.market}:${item.symbol}`;
    const group = groups.get(key) ?? { market: item.market, symbol: item.symbol, stock_name: null, scenarios: [] };
    group.stock_name ??= item.stock_name ?? null;
    group.scenarios.push(item);
    groups.set(key, group);
  }
  return [...groups.values()];
}
