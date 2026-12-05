import { fetcher } from "./client";

export interface GpuHourRewardItem {
  id: number;
  source: "daily_checkin" | "batch_job_reward" | string;
  amount_hours: number;
  reason: string;
  reward_date: string;
  batch_job_id?: number | null;
  created_at?: string | null;
}

export interface GpuHourUsageSegmentItem {
  id: number;
  container_id?: number | null;
  container_name: string;
  gpu_count: number;
  started_at?: string | null;
  ended_at?: string | null;
  running: boolean;
  month_gpu_hours: number;
}

export interface GpuHoursSummary {
  month_key: string;
  exempt: boolean;
  group_id: number | null;
  group_name: string | null;
  monthly_gpu_hours_override?: number | null;
  quota_source?: "custom" | "group" | "default";
  base_quota_hours: number;
  bonus_hours: number;
  checkin_bonus_hours: number;
  batch_reward_hours: number;
  admin_adjust_hours?: number;
  total_quota_hours: number;
  used_hours: number;
  remaining_hours: number;
  overdraft_hours: number;
  exhausted: boolean;
  active_gpu_count: number;
  checked_in_today: boolean;
  today_checkin_hours: number | null;
  checkin_min_hours: number;
  checkin_max_hours: number;
  batch_reward_hours_per_job: number;
  next_reset_at: string;
  recent_rewards?: GpuHourRewardItem[];
  recent_usage_segments?: GpuHourUsageSegmentItem[];
}

export interface DailyCheckinResult {
  awarded_hours: number;
  date: string;
  month_key: string;
  summary: GpuHoursSummary;
}

export interface UserGroup {
  id: number;
  name: string;
  description: string;
  monthly_gpu_hours: number;
  member_count: number;
  member_ids: number[];
  created_at?: string | null;
  updated_at?: string | null;
}

export function formatGpuHours(hours: number): string {
  if (!Number.isFinite(hours)) return "0";
  const rounded = Math.round(hours * 100) / 100;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(2).replace(/0$/, "");
}

export function gpuHoursUsagePercent(summary: Pick<GpuHoursSummary, "used_hours" | "total_quota_hours">): number {
  if (!summary.total_quota_hours || summary.total_quota_hours <= 0) {
    return summary.used_hours > 0 ? 100 : 0;
  }
  return Math.min(100, Math.max(0, (summary.used_hours / summary.total_quota_hours) * 100));
}

export async function fetchMyGpuHours(includeLedger = false): Promise<GpuHoursSummary> {
  const path = includeLedger ? "/gpu-hours/me?include_ledger=true" : "/gpu-hours/me";
  return fetcher<GpuHoursSummary>(path);
}

export async function performDailyCheckin(): Promise<DailyCheckinResult> {
  return fetcher<DailyCheckinResult>("/gpu-hours/checkin", { method: "POST" });
}
