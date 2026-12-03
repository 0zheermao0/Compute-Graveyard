import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { fetcher, triggerApiDownload } from "../api/client";

export interface BatchJob {
  id: number;
  job_uid: string;
  name: string;
  user_id: number;
  username: string;
  placement_mode: string;
  requested_node_id?: string | null;
  assigned_node_id?: string | null;
  assigned_node_name?: string | null;
  gpu_count: number;
  assigned_gpu_ids: string;
  mem_limit_gb: number;
  image: string;
  conda_env?: string | null;
  setup_commands?: string | null;
  script_mode: string;
  script_path?: string | null;
  inline_script?: string | null;
  working_dir: string;
  env_vars: Record<string, string>;
  output_dir: string;
  extract_paths: string[];
  timeout_seconds: number;
  status: string;
  container_id?: string | null;
  container_name?: string | null;
  container_cleaned: boolean;
  exit_code?: number | null;
  oom_killed: boolean;
  error_message?: string | null;
  result_summary?: { file_count?: number; total_bytes?: number; preview_files?: { path: string; size: number }[] } | null;
  queue_position?: number | null;
  can_open_in_workspace: boolean;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
  cancel_requested_at?: string | null;
  cancelled_by?: string | null;
}

interface ArtifactItem {
  name: string;
  path: string;
  is_dir: boolean;
  size: number | null;
}

export const BATCH_STATUS_LABELS: Record<string, string> = {
  queued: "排队中",
  starting: "启动中",
  running: "运行中",
  finalizing: "收尾清理中",
  succeeded: "已完成",
  failed: "运行失败",
  timed_out: "已超时",
  cancelled: "已取消",
};

function formatBytes(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${bytes} B`;
}

interface Props {
  jobId: number;
  onClose: () => void;
  onUpdated: () => void;
}

export default function BatchJobDetailModal({ jobId, onClose, onUpdated }: Props) {
  const navigate = useNavigate();
  const [job, setJob] = useState<BatchJob | null>(null);
  const [tab, setTab] = useState<"logs" | "artifacts" | "spec">("logs");
  const [logs, setLogs] = useState("");
  const [logsTruncated, setLogsTruncated] = useState(false);
  const [artifactPath, setArtifactPath] = useState("");
  const [artifacts, setArtifacts] = useState<ArtifactItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const loadJob = useCallback(async () => {
    try {
      const detail = await fetcher<BatchJob>(`/batch-jobs/${jobId}`);
      setJob(detail);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载任务详情失败");
    } finally {
      setLoading(false);
    }
  }, [jobId]);

  const loadLogs = useCallback(async () => {
    try {
      const res = await fetcher<{ content: string; truncated: boolean }>(`/batch-jobs/${jobId}/logs?tail=500`);
      setLogs(res.content || "");
      setLogsTruncated(Boolean(res.truncated));
    } catch {
      // 日志可能尚未生成
    }
  }, [jobId]);

  const loadArtifacts = useCallback(async (subpath: string) => {
    try {
      const q = subpath ? `?path=${encodeURIComponent(subpath)}` : "";
      const res = await fetcher<{ path: string; items: ArtifactItem[] }>(`/batch-jobs/${jobId}/artifacts${q}`);
      setArtifacts(res.items || []);
    } catch {
      setArtifacts([]);
    }
  }, [jobId]);

  useEffect(() => {
    setTab("logs");
    setArtifactPath("");
    setLogs("");
    setArtifacts([]);
    setLoading(true);
    setError("");
    loadJob();
    loadLogs();
  }, [jobId, loadJob, loadLogs]);

  useEffect(() => {
    loadArtifacts(artifactPath);
  }, [artifactPath, loadArtifacts]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const isActive = job && ["queued", "starting", "running", "finalizing"].includes(job.status);

  useEffect(() => {
    if (!isActive) return;
    const id = setInterval(() => {
      loadJob();
      if (tab === "logs") loadLogs();
      if (tab === "artifacts") loadArtifacts(artifactPath);
    }, 3000);
    return () => clearInterval(id);
  }, [isActive, tab, artifactPath, loadJob, loadLogs, loadArtifacts]);

  const handleCancel = async () => {
    if (!job || !confirm(`确定取消任务「${job.name}」？`)) return;
    setBusy(true);
    try {
      await fetcher(`/batch-jobs/${job.id}/cancel`, { method: "POST" });
      await loadJob();
      onUpdated();
    } catch (err) {
      alert(err instanceof Error ? err.message : "取消失败");
    } finally {
      setBusy(false);
    }
  };

  const handleDownload = async (subpath: string, fallbackName: string) => {
    if (!job) return;
    setBusy(true);
    try {
      const q = subpath ? `?path=${encodeURIComponent(subpath)}` : "";
      await triggerApiDownload(`/batch-jobs/${job.id}/download${q}`, fallbackName);
    } catch (err) {
      alert(err instanceof Error ? err.message : "下载失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="modal batch-modal" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div>
            <h2 style={{ margin: 0 }}>{job ? job.name : `任务 #${jobId}`}</h2>
            {job && (
              <small style={{ color: "rgba(255,255,255,0.58)", fontFamily: "var(--font-mono)" }}>
                {job.job_uid} · {job.username}
              </small>
            )}
          </div>
          <button type="button" className="btn btn-ghost btn-sm" aria-label="关闭弹窗" onClick={onClose}>×</button>
        </div>

        {loading && <div className="loading">加载中...</div>}
        {error && <div className="batch-error">{error}</div>}

        {job && (
          <>
            <div className="batch-detail-meta">
              <div>
                <span>状态</span>
                <strong>
                  <span className={`batch-status-badge batch-status-${job.status}`}>
                    {BATCH_STATUS_LABELS[job.status] || job.status}
                    {job.status === "queued" && job.queue_position ? ` #${job.queue_position}` : ""}
                  </span>
                </strong>
              </div>
              <div>
                <span>执行节点与 GPU</span>
                <strong>
                  {job.assigned_node_name || job.requested_node_id || "自动调度"}
                  {job.assigned_gpu_ids ? ` · GPU ${job.assigned_gpu_ids}` : ` · ${job.gpu_count} 卡`}
                </strong>
              </div>
              <div>
                <span>退出码 / 容器清理</span>
                <strong>
                  {job.exit_code != null ? `exit=${job.exit_code}` : "-"}
                  {job.oom_killed ? " (OOM)" : ""} · {job.container_cleaned ? "容器已清理" : "运行/待清理"}
                </strong>
              </div>
              <div>
                <span>工作区结果目录</span>
                <strong style={{ fontFamily: "var(--font-mono)", fontSize: "0.78rem" }}>{job.output_dir}</strong>
              </div>
            </div>

            {job.error_message && (
              <div className="batch-error" style={{ marginBottom: "0.85rem" }}>{job.error_message}</div>
            )}

            <div className="batch-toolbar" style={{ marginBottom: "0.85rem" }}>
              <div className="batch-tabs">
                <button type="button" className={`batch-tab ${tab === "logs" ? "active" : ""}`} onClick={() => { setTab("logs"); loadLogs(); }}>
                  运行日志
                </button>
                <button type="button" className={`batch-tab ${tab === "artifacts" ? "active" : ""}`} onClick={() => { setTab("artifacts"); loadArtifacts(artifactPath); }}>
                  产出结果 {job.result_summary?.file_count != null ? `(${job.result_summary.file_count})` : ""}
                </button>
                <button type="button" className={`batch-tab ${tab === "spec" ? "active" : ""}`} onClick={() => setTab("spec")}>
                  任务规范
                </button>
              </div>
              <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
                {job.can_open_in_workspace && (
                  <button
                    type="button"
                    className="btn btn-frosted btn-sm"
                    onClick={() => {
                      onClose();
                      navigate(`/workspace?path=${encodeURIComponent(job.output_dir)}`);
                    }}
                  >
                    在工作区打开
                  </button>
                )}
                {job.status !== "queued" && (
                  <button
                    type="button"
                    className="btn btn-frosted btn-sm"
                    disabled={busy}
                    onClick={() => handleDownload("", `${job.job_uid}-artifacts.tar.gz`)}
                  >
                    打包下载全部结果
                  </button>
                )}
                {isActive && (
                  <button type="button" className="btn btn-frosted btn-sm btn-danger" disabled={busy} onClick={handleCancel}>
                    取消任务
                  </button>
                )}
              </div>
            </div>

            {tab === "logs" && (
              <div>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "0.4rem" }}>
                  <span className="batch-hint" style={{ margin: 0 }}>
                    {logsTruncated ? "仅展示最近 500 行（完整日志已保存在工作区 logs/run.log）" : "实时同步 logs/run.log"}
                  </span>
                  <button type="button" className="btn btn-ghost btn-sm" onClick={loadLogs}>刷新日志</button>
                </div>
                <pre className="batch-log-box">{logs || (job.status === "queued" ? "任务正在队列中等待空闲 GPU..." : "暂无日志输出")}</pre>
              </div>
            )}

            {tab === "artifacts" && (
              <div>
                {artifactPath && (
                  <div style={{ marginBottom: "0.5rem", display: "flex", alignItems: "center", gap: "0.5rem" }}>
                    <button
                      type="button"
                      className="btn btn-ghost btn-sm"
                      onClick={() => {
                        const parts = artifactPath.split("/").filter(Boolean);
                        parts.pop();
                        setArtifactPath(parts.join("/"));
                      }}
                    >
                      ← 返回上级
                    </button>
                    <code style={{ fontSize: "0.8rem" }}>/output/{artifactPath}</code>
                  </div>
                )}
                <div className="admin-table-wrap">
                  <table className="admin-table">
                    <thead>
                      <tr>
                        <th>文件 / 目录</th>
                        <th>大小</th>
                        <th>操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {artifacts.length === 0 ? (
                        <tr><td colSpan={3} style={{ textAlign: "center", opacity: 0.65 }}>暂无产出文件</td></tr>
                      ) : (
                        artifacts.map((item) => (
                          <tr key={item.path}>
                            <td>
                              {item.is_dir ? (
                                <button type="button" className="row-name-btn" onClick={() => setArtifactPath(item.path)}>
                                  📁 {item.name}
                                </button>
                              ) : (
                                <span>📄 {item.name}</span>
                              )}
                            </td>
                            <td className="col-mono">{item.size != null ? formatBytes(item.size) : "-"}</td>
                            <td>
                              <button
                                type="button"
                                className="btn btn-frosted btn-sm"
                                disabled={busy}
                                onClick={() => handleDownload(item.path, item.is_dir ? `${item.name}.tar.gz` : item.name)}
                              >
                                {item.is_dir ? "打包下载" : "下载"}
                              </button>
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {tab === "spec" && (
              <div className="batch-form-section" style={{ marginBottom: 0 }}>
                <p><strong>镜像：</strong><code>{job.image}</code></p>
                {job.conda_env && <p><strong>Conda 环境：</strong><code>{job.conda_env}</code></p>}
                <p><strong>工作目录：</strong><code>/workspace{job.working_dir ? `/${job.working_dir}` : ""}</code></p>
                <p><strong>超时上限：</strong>{Math.round(job.timeout_seconds / 60)} 分钟 · <strong>内存配额：</strong>{job.mem_limit_gb} GB</p>
                {job.script_mode === "workspace_path" ? (
                  <p><strong>脚本路径：</strong><code>/workspace/{job.script_path}</code></p>
                ) : (
                  <div>
                    <strong>内联脚本：</strong>
                    <pre className="batch-log-box" style={{ maxHeight: 220, marginTop: "0.4rem" }}>{job.inline_script || ""}</pre>
                  </div>
                )}
                {job.extract_paths.length > 0 && (
                  <p style={{ marginTop: "0.6rem" }}><strong>额外提取路径：</strong><code>{job.extract_paths.join(", ")}</code></p>
                )}
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}
