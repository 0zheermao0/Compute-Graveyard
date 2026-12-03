import { useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { fetcher } from "../api/client";
import SubmitBatchJobModal, { type BatchPolicy } from "../components/SubmitBatchJobModal";
import BatchJobDetailModal, { BATCH_STATUS_LABELS, type BatchJob } from "../components/BatchJobDetailModal";
import "./BatchJobs.css";

export default function BatchJobs() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [scope, setScope] = useState<"mine" | "queue">("mine");
  const [policy, setPolicy] = useState<BatchPolicy | null>(null);
  const [jobs, setJobs] = useState<BatchJob[]>([]);
  const [isMaster, setIsMaster] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [showSubmit, setShowSubmit] = useState(() => searchParams.get("new") === "1");
  const [selectedJobId, setSelectedJobId] = useState<number | null>(() => {
    const raw = searchParams.get("job");
    return raw && /^\d+$/.test(raw) ? Number(raw) : null;
  });
  const requestIdRef = useRef(0);

  useEffect(() => {
    if (searchParams.get("new") === "1") setShowSubmit(true);
    const raw = searchParams.get("job");
    if (raw && /^\d+$/.test(raw)) {
      setSelectedJobId(Number(raw));
    } else if (!raw) {
      setSelectedJobId(null);
    }
  }, [searchParams]);

  const loadAll = useCallback(async () => {
    const reqId = ++requestIdRef.current;
    try {
      const [pol, list] = await Promise.all([
        fetcher<BatchPolicy>("/batch-jobs/policy"),
        fetcher<BatchJob[]>(`/batch-jobs?scope=${scope}`),
      ]);
      if (reqId !== requestIdRef.current) return;
      setPolicy(pol);
      setJobs(list);
      setError("");
    } catch (err) {
      if (reqId !== requestIdRef.current) return;
      setError(err instanceof Error ? err.message : "加载排队任务失败");
    } finally {
      if (reqId === requestIdRef.current) setLoading(false);
    }
  }, [scope]);

  useEffect(() => {
    fetcher<{ role: string }>("/health").then((h) => setIsMaster(h.role === "master")).catch(() => setIsMaster(false));
  }, []);

  useEffect(() => {
    loadAll();
    const id = setInterval(loadAll, 5000);
    return () => clearInterval(id);
  }, [loadAll]);

  const totalBatchGpus = (policy?.nodes ?? []).reduce((acc, n) => acc + n.total_batch_gpus, 0);
  const freeBatchGpus = (policy?.nodes ?? []).reduce((acc, n) => acc + n.free_batch_gpus, 0);
  const drainingBatchGpus = (policy?.nodes ?? []).reduce((acc, n) => acc + n.draining_batch_gpus, 0);

  const openDetail = (id: number) => {
    setSelectedJobId(id);
    setSearchParams({ job: String(id) }, { replace: true });
  };

  const closeDetail = () => {
    setSelectedJobId(null);
    setSearchParams({}, { replace: true });
  };

  const handleCancel = async (job: BatchJob) => {
    if (!confirm(`确定取消任务「${job.name}」？`)) return;
    try {
      await fetcher(`/batch-jobs/${job.id}/cancel`, { method: "POST" });
      await loadAll();
    } catch (err) {
      alert(err instanceof Error ? err.message : "取消失败");
    }
  };

  const handleDelete = async (job: BatchJob) => {
    if (!confirm(`确定删除任务记录「${job.name}」？（工作区结果文件会保留）`)) return;
    try {
      await fetcher(`/batch-jobs/${job.id}`, { method: "DELETE" });
      await loadAll();
    } catch (err) {
      alert(err instanceof Error ? err.message : "删除失败");
    }
  };

  return (
    <div className="batch-page">
      <div className="batch-header">
        <div>
          <h1>排队式实验任务</h1>
          <p className="batch-header-sub">
            提交符合规范的容器环境、运行脚本与输出路径，按 FIFO 独占排队显卡运行，结果自动落盘至个人工作区并清理容器。
          </p>
        </div>
        <div style={{ display: "flex", gap: "0.6rem" }}>
          <button type="button" className="btn btn-frosted" onClick={() => loadAll()}>刷新</button>
          <button
            type="button"
            className="btn btn-primary"
            disabled={!policy || totalBatchGpus === 0}
            title={totalBatchGpus === 0 ? "当前集群暂无管理员分配给排队模式的显卡" : undefined}
            onClick={() => setShowSubmit(true)}
          >
            + 提交排队任务
          </button>
        </div>
      </div>

      {error && <div className="batch-error" role="alert">{error}</div>}

      {policy && (
        <>
          <div className="batch-kpi-grid">
            <div className="batch-kpi-card">
              <span>排队模式显卡</span>
              <strong>{freeBatchGpus} / {totalBatchGpus}</strong>
              <small>空闲 / 总数{drainingBatchGpus > 0 ? ` · ${drainingBatchGpus} 张排空中` : ""}</small>
            </div>
            <div className="batch-kpi-card">
              <span>集群队列深度</span>
              <strong>{policy.cluster_queued_jobs}</strong>
              <small>当前运行中 {policy.cluster_running_jobs} 个任务</small>
            </div>
            <div className="batch-kpi-card">
              <span>我的排队配额</span>
              <strong>{policy.user_queued_jobs} / {policy.max_queued_jobs_per_user}</strong>
              <small>同时运行上限 {policy.user_running_jobs} / {policy.max_running_jobs_per_user}</small>
            </div>
            <div className="batch-kpi-card">
              <span>单任务上限</span>
              <strong>{policy.max_timeout_hours}h · {policy.user_max_gpus} 卡</strong>
              <small>默认超时 {policy.default_timeout_hours}h · {policy.mem_gb_per_gpu}GB/卡</small>
            </div>
          </div>

          <div className="batch-node-strip">
            {policy.nodes.map((node) => (
              <div key={node.node_id} className={`batch-node-pill ${node.total_batch_gpus === 0 ? "empty" : ""}`}>
                <strong>{node.node_name}</strong>
                <span>
                  {node.total_batch_gpus > 0
                    ? `队列 GPU [${node.batch_gpu_indices.join(",")}] · 空闲 ${node.free_batch_gpus}/${node.total_batch_gpus} · 运行 ${node.running_count}`
                    : "未配置排队模式显卡"}
                </span>
              </div>
            ))}
          </div>
        </>
      )}

      <div className="batch-toolbar">
        <div className="batch-tabs">
          <button type="button" className={`batch-tab ${scope === "mine" ? "active" : ""}`} onClick={() => setScope("mine")}>
            我的任务
          </button>
          <button type="button" className={`batch-tab ${scope === "queue" ? "active" : ""}`} onClick={() => setScope("queue")}>
            集群实时队列
          </button>
        </div>
      </div>

      {loading ? (
        <div className="loading">加载中...</div>
      ) : (
        <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr>
                <th>任务名称</th>
                {scope === "queue" && <th>用户</th>}
                <th>状态</th>
                <th>节点 / GPU</th>
                <th>镜像</th>
                <th>提交时间</th>
                <th>退出 / 清理</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {jobs.length === 0 ? (
                <tr>
                  <td colSpan={scope === "queue" ? 8 : 7} style={{ textAlign: "center", opacity: 0.65 }}>
                    {scope === "mine" ? "暂无排队任务，点击右上角“提交排队任务”开始实验。" : "当前集群队列空闲。"}
                  </td>
                </tr>
              ) : (
                jobs.map((job) => {
                  const active = ["queued", "starting", "running", "finalizing"].includes(job.status);
                  return (
                    <tr key={job.id}>
                      <td>
                        <strong>{job.name}</strong>
                        <div style={{ fontSize: "0.74rem", opacity: 0.58, fontFamily: "var(--font-mono)" }}>{job.job_uid}</div>
                      </td>
                      {scope === "queue" && <td>{job.username}</td>}
                      <td>
                        <span className={`batch-status-badge batch-status-${job.status}`}>
                          {BATCH_STATUS_LABELS[job.status] || job.status}
                          {job.status === "queued" && job.queue_position ? ` #${job.queue_position}` : ""}
                        </span>
                      </td>
                      <td>
                        {job.assigned_node_name || job.requested_node_id || "自动"}
                        {" · "}
                        {job.assigned_gpu_ids ? `GPU ${job.assigned_gpu_ids}` : `${job.gpu_count} 卡`}
                      </td>
                      <td style={{ fontFamily: "var(--font-mono)", fontSize: "0.78rem" }}>{job.image}</td>
                      <td>{new Date(job.created_at).toLocaleString()}</td>
                      <td>
                        {job.exit_code != null ? `exit=${job.exit_code}` : "-"}
                        {job.container_cleaned ? " · 已清理" : ""}
                      </td>
                      <td style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
                        {scope === "mine" && (
                          <button type="button" className="btn btn-frosted btn-sm" onClick={() => openDetail(job.id)}>
                            日志与结果
                          </button>
                        )}
                        {scope === "mine" && active && (
                          <button type="button" className="btn btn-frosted btn-sm btn-danger" onClick={() => handleCancel(job)}>
                            取消
                          </button>
                        )}
                        {scope === "mine" && !active && (
                          <button type="button" className="btn btn-ghost btn-sm" onClick={() => handleDelete(job)}>
                            删除记录
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      )}

      {showSubmit && policy && (
        <SubmitBatchJobModal
          policy={policy}
          isMaster={isMaster}
          onClose={() => {
            setShowSubmit(false);
            if (searchParams.get("new")) setSearchParams({}, { replace: true });
          }}
          onSubmitted={loadAll}
        />
      )}

      {selectedJobId !== null && (
        <BatchJobDetailModal
          jobId={selectedJobId}
          onClose={closeDetail}
          onUpdated={loadAll}
        />
      )}
    </div>
  );
}
