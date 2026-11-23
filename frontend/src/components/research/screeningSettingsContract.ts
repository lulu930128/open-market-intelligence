import type { ScreeningQuality } from "./ScreeningQualitySettings";
import { preparationFields, type DirectionSettings } from "./ScreeningDirectionSettings";
import type { AccumulationConfig } from "./AccumulationSettings";
import type { LeftReversalConfig } from "./LeftReversalSettings";
import type { ConsolidationConfig } from "./ConsolidationSettings";

export type ScreeningGroup = "reversal" | "volume" | "range" | "plan";
type Screening = { minimum_turnover_twd: number; version: 4; quality: ScreeningQuality;
  directions: DirectionSettings; accumulation?: AccumulationConfig | null;
  left_reversal: LeftReversalConfig; consolidation: ConsolidationConfig;
} & Record<ScreeningGroup, Record<string, number | boolean>>;
export type ScreeningPolicy = { automatic_analysis: boolean; screening: Screening; [key: string]: unknown };
export type ScreeningSettingsResponse = { settings: unknown; direction_defaults?: unknown;
  accumulation_defaults?: AccumulationConfig };

function object(value: unknown, path: string, allowEmpty = false): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value) || (!allowEmpty && !Object.keys(value).length))
    throw new Error(`研究設定不完整（${path}），請重新讀取 Backend 設定。`);
  return value as Record<string, unknown>;
}

/** Normalize the wire representation once, before form state exists.
 * Numeric defaults belong to the Backend. Preserve all unrelated keys and values;
 * omitted/null preparation means its published defaults, never an empty form.
 */
export function normalizeScreeningPolicy(raw: unknown, directionDefaults?: unknown): ScreeningPolicy {
  const policy = object(raw, "settings");
  const screening = object(policy.screening, "screening");
  for (const key of ["reversal", "volume", "range", "plan", "left_reversal", "consolidation"])
    object(screening[key], `screening.${key}`);
  const quality = object(screening.quality, "screening.quality");
  for (const key of ["reversal_plan", "volume_plan", "range_plan"])
    object(quality[key], `screening.quality.${key}`);
  const directions = object(screening.directions, "screening.directions");
  object(directions.trend_plan, "screening.directions.trend_plan");
  const defaults = directionDefaults == null ? undefined : object(directionDefaults, "direction_defaults");
  const preparationDefaults = defaults?.preparation == null ? undefined : object(defaults.preparation, "direction_defaults.preparation");
  const stored = directions.preparation == null ? undefined : object(directions.preparation, "screening.directions.preparation", true);
  if (!stored && !preparationDefaults)
    throw new Error("Backend 未提供右側預備研究的生效預設，無法安全編輯設定。");
  const preparation = { ...preparationDefaults, ...stored };
  if (preparationFields.some(key => typeof preparation[key] !== "number" || !Number.isFinite(preparation[key])) ||
      Object.values(preparation).some(value => typeof value !== "number" || !Number.isFinite(value)))
    throw new Error("右側預備研究設定包含無效數值，請重新讀取 Backend 設定。");
  return { ...policy, screening: { ...screening, directions: { ...directions, preparation } } } as ScreeningPolicy;
}
