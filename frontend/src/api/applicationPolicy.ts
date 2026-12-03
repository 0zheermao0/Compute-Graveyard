import { fetcher } from "./client";

// Public capabilities, lease limits, and memory limits only; never expose scoring data.
export interface ApplicationPolicy {
  gpu_max_lease_days: number;
  cpu_max_lease_days: number;
  gpu_renew_allowed: boolean;
  gpu_share_allowed: boolean;
  cpu_mem_gb: number;
  gpu_mem_gb_per_gpu: number;
  max_memory_gb: number | null;
  max_container_memory_gb: number;
}

const isPositiveInt = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 1;

export async function fetchApplicationPolicy(): Promise<ApplicationPolicy> {
  const policy = await fetcher<Partial<ApplicationPolicy>>("/containers/application-policy").catch(() => {
    throw new Error("使用期限加载失败，请重试");
  });
  if (!policy || !isPositiveInt(policy.gpu_max_lease_days) || !isPositiveInt(policy.cpu_max_lease_days)) {
    throw new Error("使用期限加载失败，请重试");
  }
  if (policy.cpu_mem_gb !== undefined && !isPositiveInt(policy.cpu_mem_gb)) {
    throw new Error("使用期限加载失败，请重试");
  }
  if (policy.gpu_mem_gb_per_gpu !== undefined && !isPositiveInt(policy.gpu_mem_gb_per_gpu)) {
    throw new Error("使用期限加载失败，请重试");
  }
  if (policy.max_memory_gb !== undefined && policy.max_memory_gb !== null && !isPositiveInt(policy.max_memory_gb)) {
    throw new Error("使用期限加载失败，请重试");
  }
  if (policy.max_container_memory_gb !== undefined && !isPositiveInt(policy.max_container_memory_gb)) {
    throw new Error("使用期限加载失败，请重试");
  }
  return {
    gpu_max_lease_days: policy.gpu_max_lease_days,
    cpu_max_lease_days: policy.cpu_max_lease_days,
    gpu_renew_allowed: policy.gpu_renew_allowed !== false,
    gpu_share_allowed: policy.gpu_share_allowed !== false,
    cpu_mem_gb: policy.cpu_mem_gb ?? 8,
    gpu_mem_gb_per_gpu: policy.gpu_mem_gb_per_gpu ?? 32,
    max_memory_gb: policy.max_memory_gb ?? null,
    max_container_memory_gb: policy.max_container_memory_gb ?? 1024,
  };
}
