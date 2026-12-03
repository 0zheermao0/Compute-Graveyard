import { useCallback, useEffect, useState } from "react";
import { fetcher } from "../api/client";
import { BATCH_STATUS_LABELS, type BatchJob } from "./BatchJobDetailModal";
import "../pages/BatchJobs.css";

interface AdminGpuItem {
  index: number;
  name: string;
  memory_used_mb?: number | null;
  memory_total_mb?: number | null;
  memory_percent?: number | null;
  utilization?: number | null;
  temperature?: number | null;
  mode: "preemptive_ssh" | "queued_batch";
  draining: boolean;
  drain_reason?: string | null;
  ssh_occupants: string[];
  active_batch_job?: {
    id: number;
    job_uid: string;
    name: string;
    username: string;
    status: string;
  } | null;
}

interface AdminNodeGpuModes {
  node: {
    id: string;
    name: string;
    is_local: boolean;
    enabled: boolean;
    schedulable: boolean;
  };
  online: boolean;
  error?: string | null;
  queued_batch_gpu_count: number;
  queued_jobs_count: number;
  gpus: AdminGpuItem[];
}

interface Props {
  onToast: (msg: string, type?: "success" | "error" | "info") => void;
  onConfirm: (message: string, action: () => void) => void;
}

export function AdminGpuModesPanel({ onToast, onConfirm }: Props) {
  const [nodes, setNodes] = useState<AdminNodeGpuModes[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const data = await fetcher<AdminNodeGpuModes[]>("/admin/gpu-modes");
      setNodes(data);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载显卡模式失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const applyMode = async (nodeId: string, gpuIndex: number, mode: "preemptive_ssh" | "queued_batch") => {
    const key = `${nodeId}:${gpuIndex}`;
    setBusyKey(key);
    try {
      const res = await fetcher<{ draining: boolean; rejected_pending_shares?: number }>(
        `/admin/nodes/${encodeURIComponent(nodeId)}/gpus/${gpuIndex}/mode`,
        { method: "PUT", body: JSON.stringify({ mode }) },
      );
      const label = mode === "queued_batch" ? "排队式任务" : "抢占式 SSH";
      const extras = [
        res.draining ? "当前负载将平滑排空" : "",
        res.rejected_pending_shares ? `已自动驳回 ${res.rejected_pending_shares} 条冲突共用申请` : "",
      ].filter(Boolean).join("，");
      onToast(`GPU ${gpuIndex} 已切换为「${label}」${extras ? `（${extras}）` : ""}`, "success");
      await load();
    } catch (e) {
      onToast(e instanceof Error ? e.message : "切换显卡模式失败", "error");
    } finally {
      setBusyKey(null);
    }
  };

  const handleSelectMode = (node: AdminNodeGpuModes, gpu: AdminGpuItem, targetMode: "preemptive_ssh" | "queued_batch") => {
    if (gpu.mode === targetMode) return;
    const occupiedByOld =
      (targetMode === "queued_batch" && gpu.ssh_occupants.length > 0) ||
      (targetMode === "preemptive_ssh" && Boolean(gpu.active_batch_job));
    if (occupiedByOld) {
      const msg =
        targetMode === "queued_batch"
          ? `节点 ${node.node.name} 的 GPU ${gpu.index} 当前有 SSH 占用（${gpu.ssh_occupants.join("、")}）。切换为「排队式任务」后将立即禁止新 SSH 申请并驳回待审批共用单，现有 SSH 容器不受中断、待释放后自动进入队列调度。确认切换？`
          : `节点 ${node.node.name} 的 GPU ${gpu.index} 当前正在运行排队任务「${gpu.active_batch_job?.name}」。切换为「抢占式 SSH」后当前任务会继续跑完并自动清理，之后恢复 SSH 申请。确认切换？`;
      onConfirm(msg, () => void applyMode(node.node.id, gpu.index, targetMode));
    } else {
      void applyMode(node.node.id, gpu.index, targetMode);
    }
  };

  return (
    <section className="admin-section" style={{ marginTop: "1.25rem" }}>
      <div className="admin-module-heading">
        <div>
          <h2>显卡模式分配（抢占式 SSH / 排队式任务）</h2>
          <p>按单卡配置用途。切换模式采用平滑排空（Drain），不强制中断正在运行的容器或实验任务。</p>
        </div>
        <button type="button" className="btn btn-frosted btn-sm" disabled={loading} onClick={() => void load()}>
          {loading ? "刷新中…" : "刷新显卡模式"}
        </button>
      </div>
      {error && <div className="admin-load-error" role="alert">{error}</div>}
      {!loading && !error && nodes.length === 0 && <p className="admin-empty">暂无可配置节点</p>}
      {nodes.map((entry) => (
        <div key={entry.node.id} style={{ marginBottom: "1.2rem" }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "0.5rem" }}>
            <div>
              <strong>{entry.node.name}</strong>{" "}
              <code style={{ opacity: 0.65 }}>{entry.node.id}</code>
              {entry.node.is_local && <span className="twin-mode-pill mode-ssh" style={{ marginLeft: "0.45rem" }}>本机</span>}
              {!entry.online && <span className="twin-mode-pill mode-draining" style={{ marginLeft: "0.45rem" }}>离线</span>}
            </div>
            <small style={{ opacity: 0.7 }}>
              排队模式显卡：{entry.queued_batch_gpu_count} / {entry.gpus.length} · 排队任务：{entry.queued_jobs_count}
            </small>
          </div>
          {entry.error && <p className="batch-error" style={{ marginTop: "0.5rem" }}>{entry.error}</p>}
          {entry.gpus.length === 0 && !entry.error ? (
            <p className="batch-hint">该节点未检测到 GPU。</p>
          ) : (
            <div className="batch-gpu-mode-grid">
              {entry.gpus.map((gpu) => {
                const key = `${entry.node.id}:${gpu.index}`;
                const busy = busyKey === key;
                return (
                  <div className="batch-gpu-mode-card" key={key}>
                    <div className="batch-gpu-mode-top">
                      <div>
                        <strong>GPU {gpu.index}</strong>{" "}
                        <small style={{ opacity: 0.7 }}>{gpu.name}</small>
                      </div>
                      {gpu.draining && (
                        <span className="twin-mode-pill mode-draining">排空中</span>
                      )}
                    </div>
                    <div style={{ fontSize: "0.78rem", opacity: 0.75 }}>
                      显存 {gpu.memory_percent ?? "-"}% · 利用率 {gpu.utilization ?? "-"}%
                      {gpu.ssh_occupants.length > 0 && ` · SSH: ${gpu.ssh_occupants.join("、")}`}
                      {gpu.active_batch_job && ` · 任务: ${gpu.active_batch_job.name} (${gpu.active_batch_job.username})`}
                    </div>
                    <div className="batch-mode-segment" role="group" aria-label={`GPU ${gpu.index} 模式`}>
                      <button
                        type="button"
                        disabled={busy || !entry.online}
                        className={gpu.mode === "preemptive_ssh" ? "active-ssh" : ""}
                        onClick={() => handleSelectMode(entry, gpu, "preemptive_ssh")}
                      >
                        抢占式 SSH
                      </button>
                      <button
                        type="button"
                        disabled={busy || !entry.online}
                        className={gpu.mode === "queued_batch" ? "active-batch" : ""}
                        onClick={() => handleSelectMode(entry, gpu, "queued_batch")}
                      >
                        排队式任务
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      ))}
    </section>
  );
}

export function AdminBatchJobsPanel({ onToast, onConfirm }: Props) {
  const [jobs, setJobs] = useState<BatchJob[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const qs = statusFilter !== "all" ? `?status=${encodeURIComponent(statusFilter)}` : "";
      const data = await fetcher<BatchJob[]>(`/admin/batch-jobs${qs}`);
      setJobs(data);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载排队任务失败");
    } finally {
      setLoading(false);
    }
  }, [statusFilter]);

  useEffect(() => {
    load();
  }, [load]);

  const handleForceCancel = (job: BatchJob) => {
    onConfirm(`确定强制取消用户 ${job.username} 的排队任务「${job.name}」？`, async () => {
      try {
        await fetcher(`/admin/batch-jobs/${job.id}/cancel`, { method: "POST" });
        onToast(`已取消任务「${job.name}」`, "success");
        await load();
      } catch (e) {
        onToast(e instanceof Error ? e.message : "取消任务失败", "error");
      }
    });
  };

  return (
    <section className="admin-section" style={{ marginTop: "1.25rem" }}>
      <div className="admin-module-heading">
        <div>
          <h2>排队式任务运维</h2>
          <p>查看所有用户的排队与历史批量任务，必要时可强制取消。</p>
        </div>
        <div style={{ display: "flex", gap: "0.5rem", alignItems: "center" }}>
          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            style={{ background: "rgba(0,0,0,0.35)", color: "#fff", border: "1px solid rgba(255,255,255,0.14)", borderRadius: 8, padding: "0.35rem 0.6rem" }}
          >
            <option value="all">全部状态</option>
            <option value="queued">排队中</option>
            <option value="running">运行中</option>
            <option value="succeeded">已完成</option>
            <option value="failed">失败</option>
            <option value="timed_out">超时</option>
            <option value="cancelled">已取消</option>
          </select>
          <button type="button" className="btn btn-frosted btn-sm" disabled={loading} onClick={() => void load()}>
            {loading ? "刷新中…" : "刷新"}
          </button>
        </div>
      </div>
      {error && <div className="admin-load-error" role="alert">{error}</div>}
      {!loading && !error && jobs.length === 0 && <p className="admin-empty">暂无排队任务记录</p>}
      {jobs.length > 0 && (
        <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr>
                <th>任务</th>
                <th>用户</th>
                <th>状态</th>
                <th>节点 / GPU</th>
                <th>镜像</th>
                <th>提交时间</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {jobs.map((job) => {
                const active = ["queued", "starting", "running", "finalizing"].includes(job.status);
                return (
                  <tr key={job.id}>
                    <td>
                      <strong>{job.name}</strong>
                      <div style={{ fontSize: "0.74rem", opacity: 0.6, fontFamily: "var(--font-mono)" }}>{job.job_uid}</div>
                    </td>
                    <td>{job.username}</td>
                    <td>
                      <span className={`batch-status-badge batch-status-${job.status}`}>
                        {BATCH_STATUS_LABELS[job.status] || job.status}
                      </span>
                    </td>
                    <td>
                      {job.assigned_node_name || job.requested_node_id || "自动"} ·{" "}
                      {job.assigned_gpu_ids ? `GPU ${job.assigned_gpu_ids}` : `${job.gpu_count} 卡`}
                    </td>
                    <td style={{ fontFamily: "var(--font-mono)", fontSize: "0.78rem" }}>{job.image}</td>
                    <td>{new Date(job.created_at).toLocaleString()}</td>
                    <td>
                      {active ? (
                        <button type="button" className="btn btn-frosted btn-sm btn-danger" onClick={() => handleForceCancel(job)}>
                          强制取消
                        </button>
                      ) : (
                        <span style={{ opacity: 0.6, fontSize: "0.78rem" }}>
                          {job.exit_code != null ? `exit=${job.exit_code}` : "已结束"}
                        </span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
