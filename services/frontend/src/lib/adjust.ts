import type { Plan } from "./types";

/**
 * The plan with the grower's chat adjustment applied: run time and litres scaled by
 * 1 + percent/100, as the agent's get_plan does. Soil levels stay as the planner computed them.
 */
export function applyAdjustment(plan: Plan, percent: number): Plan {
  if (percent === 0) return plan;
  const factor = 1 + percent / 100;
  return {
    ...plan,
    days: plan.days.map((day) => ({
      ...day,
      run_minutes: day.run_minutes * factor,
      litres: day.litres * factor,
    })),
  };
}

/** "+15%" or "−10%", for the note by the sign. */
export function formatPercent(percent: number): string {
  return `${percent > 0 ? "+" : "−"}${Math.abs(percent)}%`;
}
