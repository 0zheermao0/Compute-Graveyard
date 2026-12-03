import { useEffect, useState } from "react";
import Editor from "@monaco-editor/react";
import { fetcher } from "../api/client";

export interface BatchNodeSummary {
  node_id: string;
  node_name: string;
  is_local: boolean;
  online: boolean;
  schedulable: boolean;
  batch_gpu_indices: number[];
  total_batch_gpus: number;
  free_batch_gpus: number;
  busy_batch_gpus: number;
  draining_batch_gpus: number;
  queued_count: number;
  running_count: number;
}

export interface BatchPolicy {
  default_image: string;
  allowed_images: string[];
  allow_custom_image: boolean;
  default_timeout_hours: number;
  max_timeout_hours: number;
  max_queued_jobs_per_user: number;
  max_running_jobs_per_user: number;
  mem_gb_per_gpu: number;
  user_max_gpus: number;
  user_queued_jobs: number;
  user_running_jobs: number;
  cluster_queued_jobs: number;
  cluster_running_jobs: number;
  nodes: BatchNodeSummary[];
}

export interface BatchJobDraft {
  name: string;
  placement_mode: "auto" | "local" | "specific";
  node_id: string;
  gpu_count: number;
  image: string;
  conda_env: string;
  setup_commands: string;
  script_mode: "inline" | "workspace_path";
  script_path: string;
  inline_script: string;
  working_dir: string;
  output_dir: string;
  extract_paths_text: string;
  timeout_hours: number;
  env_rows: { key: string; value: string }[];
}

export function validateBatchJobDraft(draft: BatchJobDraft, policy: BatchPolicy): string | null {
  if (!draft.name.trim()) return "请填写任务名称";
  if (draft.gpu_count < 1) return "至少需要选择 1 块 GPU";
  if (draft.timeout_hours <= 0 || draft.timeout_hours > policy.max_timeout_hours) {
    return `超时时间必须在 0 ~ ${policy.max_timeout_hours} 小时之间`;
  }
  if (draft.script_mode === "inline" && !draft.inline_script.trim()) {
    return "请编写运行脚本内容";
  }
  if (draft.script_mode === "workspace_path") {
    if (!draft.script_path.trim()) return "请填写工作区脚本相对路径";
    if (draft.script_path.trim().startsWith("/") || draft.script_path.includes("..")) {
      return "工作区脚本路径必须为相对路径且不能包含 ..";
    }
    if (draft.placement_mode === "auto") {
      return "使用工作区脚本路径时请指定具体节点（各节点工作区相互独立）";
    }
  }
  if (draft.output_dir.trim() && (draft.output_dir.trim().startsWith("/") || draft.output_dir.includes(".."))) {
    return "结果输出目录必须为工作区内相对路径且不能包含 ..";
  }
  if (draft.working_dir.trim() && (draft.working_dir.trim().startsWith("/") || draft.working_dir.includes(".."))) {
    return "工作目录必须为工作区内相对路径且不能包含 ..";
  }
  const hasCapableNode = policy.nodes.some((n) => {
    if (!n.schedulable) return false;
    if (draft.placement_mode === "local" && !n.is_local) return false;
    if (draft.placement_mode === "specific" && n.node_id !== draft.node_id) return false;
    return n.total_batch_gpus >= draft.gpu_count;
  });
  if (!hasCapableNode) {
    return `所选范围暂无满足 ${draft.gpu_count} 卡排队模式的 GPU 节点`;
  }
  return null;
}

interface Props {
  policy: BatchPolicy;
  isMaster: boolean;
  onClose: () => void;
  onSubmitted: () => void;
}

export default function SubmitBatchJobModal({ policy, isMaster, onClose, onSubmitted }: Props) {
  const defaultNode = policy.nodes.find((n) => n.total_batch_gpus > 0 && n.is_local)
    || policy.nodes.find((n) => n.total_batch_gpus > 0);
  const [draft, setDraft] = useState<BatchJobDraft>({
    name: "",
    placement_mode: isMaster && policy.nodes.length > 1 ? "auto" : "local",
    node_id: defaultNode?.node_id || "",
    gpu_count: 1,
    image: policy.default_image,
    conda_env: "",
    setup_commands: "",
    script_mode: "inline",
    script_path: "",
    inline_script: "#!/bin/bash\nset -e\nnvidia-smi\n# 将实验结果写入 /output（自动映射到个人工作区输出目录）\necho \"hello compute graveyard\" > /output/result.txt\n",
    working_dir: "",
    output_dir: "",
    extract_paths_text: "",
    timeout_hours: policy.default_timeout_hours,
    env_rows: [],
  });
  const [timeoutInput, setTimeoutInput] = useState(String(policy.default_timeout_hours));
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const parsedTimeout = Number(timeoutInput);
    const effectiveDraft: BatchJobDraft = {
      ...draft,
      timeout_hours: Number.isFinite(parsedTimeout) ? parsedTimeout : NaN,
    };
    const validationErr = validateBatchJobDraft(effectiveDraft, policy);
    if (validationErr) {
      setError(validationErr);
      return;
    }
    const env_vars: Record<string, string> = {};
    for (const row of draft.env_rows) {
      const k = row.key.trim();
      if (k) env_vars[k] = row.value;
    }
    const extract_paths = draft.extract_paths_text
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean);

    setSubmitting(true);
    setError("");
    try {
      await fetcher("/batch-jobs", {
        method: "POST",
        body: JSON.stringify({
          name: draft.name.trim(),
          placement_mode: draft.placement_mode,
          node_id: draft.placement_mode === "specific" ? draft.node_id : null,
          gpu_count: draft.gpu_count,
          image: draft.image.trim() || policy.default_image,
          conda_env: draft.conda_env.trim() || null,
          setup_commands: draft.setup_commands.trim() || null,
          script_mode: draft.script_mode,
          script_path: draft.script_mode === "workspace_path" ? draft.script_path.trim() : null,
          inline_script: draft.script_mode === "inline" ? draft.inline_script : null,
          working_dir: draft.working_dir.trim(),
          env_vars,
          output_dir: draft.output_dir.trim() || null,
          extract_paths,
          timeout_hours: effectiveDraft.timeout_hours,
        }),
      });
      onSubmitted();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "提交失败");
    } finally {
      setSubmitting(false);
    }
  };

  const maxGpuSelectable = Math.max(
    1,
    Math.min(
      policy.user_max_gpus || 8,
      Math.max(1, ...policy.nodes.map((n) => n.total_batch_gpus)),
    ),
  );

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="modal batch-modal" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>提交排队式批量任务</h2>
          <button type="button" className="btn btn-ghost btn-sm" aria-label="关闭弹窗" onClick={onClose}>×</button>
        </div>

        <form onSubmit={handleSubmit}>
          {error && <div className="batch-error" role="alert" style={{ marginBottom: "0.75rem" }}>{error}</div>}

          <section className="batch-form-section">
            <h3>01 基本信息与 GPU 资源</h3>
            <div className="batch-form-grid">
              <label className="batch-field">
                <span>任务名称 *</span>
                <input
                  required
                  maxLength={120}
                  placeholder="例如：resnet50-epoch100"
                  value={draft.name}
                  onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                />
              </label>
              <label className="batch-field">
                <span>独占 GPU 数量（上限 {maxGpuSelectable} 张）</span>
                <input
                  type="number"
                  min={1}
                  max={maxGpuSelectable}
                  value={draft.gpu_count}
                  onChange={(e) => setDraft({ ...draft, gpu_count: Math.max(1, Number(e.target.value) || 1) })}
                />
              </label>
              <label className="batch-field">
                <span>最长运行时长（小时，上限 {policy.max_timeout_hours}h）</span>
                <input
                  type="number"
                  min={0.1}
                  step="any"
                  max={policy.max_timeout_hours}
                  value={timeoutInput}
                  onChange={(e) => {
                    setTimeoutInput(e.target.value);
                    const val = Number(e.target.value);
                    if (Number.isFinite(val)) setDraft({ ...draft, timeout_hours: val });
                  }}
                />
              </label>
              {isMaster && (
                <label className="batch-field">
                  <span>调度节点</span>
                  <select
                    value={draft.placement_mode}
                    onChange={(e) => {
                      const nextMode = e.target.value as "auto" | "local" | "specific";
                      setDraft({
                        ...draft,
                        placement_mode: nextMode,
                        node_id: nextMode === "specific" ? (draft.node_id || defaultNode?.node_id || "") : "",
                      });
                    }}
                  >
                    <option value="auto">自动选择（按队列空余匹配）</option>
                    <option value="local">仅本机节点</option>
                    <option value="specific">指定节点</option>
                  </select>
                </label>
              )}
              {isMaster && draft.placement_mode === "specific" && (
                <label className="batch-field">
                  <span>目标节点</span>
                  <select
                    value={draft.node_id}
                    onChange={(e) => setDraft({ ...draft, node_id: e.target.value })}
                  >
                    {policy.nodes.map((node) => (
                      <option key={node.node_id} value={node.node_id} disabled={node.total_batch_gpus === 0}>
                        {node.node_name} ({node.node_id}) · 队列卡 {node.total_batch_gpus} 张 (空闲 {node.free_batch_gpus})
                      </option>
                    ))}
                  </select>
                </label>
              )}
            </div>
            <p className="batch-hint">
              每块 GPU 分配 {policy.mem_gb_per_gpu} GB 内存，任务独占所申请 GPU、按 FIFO 排队运行，结束后自动销毁容器环境。
            </p>
          </section>

          <section className="batch-form-section">
            <h3>02 环境要求</h3>
            <div className="batch-form-grid">
              <label className="batch-field">
                <span>容器镜像 *</span>
                {policy.allow_custom_image ? (
                  <input
                    value={draft.image}
                    onChange={(e) => setDraft({ ...draft, image: e.target.value })}
                    placeholder={policy.default_image}
                  />
                ) : (
                  <select value={draft.image} onChange={(e) => setDraft({ ...draft, image: e.target.value })}>
                    {policy.allowed_images.filter((img) => img !== "*").map((img) => (
                      <option key={img} value={img}>{img}</option>
                    ))}
                  </select>
                )}
              </label>
              <label className="batch-field">
                <span>Conda 环境名（可选，如 pytorch / /workspace/envs/myenv）</span>
                <input
                  value={draft.conda_env}
                  onChange={(e) => setDraft({ ...draft, conda_env: e.target.value })}
                  placeholder="留空则使用镜像默认环境"
                />
              </label>
            </div>
            <label className="batch-field" style={{ marginTop: "0.7rem" }}>
              <span>启动前环境准备命令（可选，如 pip install -r requirements.txt）</span>
              <textarea
                value={draft.setup_commands}
                onChange={(e) => setDraft({ ...draft, setup_commands: e.target.value })}
                placeholder="例如：pip install -r /workspace/proj/requirements.txt"
              />
            </label>
            <div style={{ marginTop: "0.7rem" }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "0.35rem" }}>
                <span style={{ fontSize: "0.82rem", color: "rgba(255,255,255,0.75)" }}>自定义环境变量（可选）</span>
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={() => setDraft({ ...draft, env_rows: [...draft.env_rows, { key: "", value: "" }] })}
                >
                  + 添加变量
                </button>
              </div>
              {draft.env_rows.map((row, idx) => (
                <div className="batch-env-row" key={idx}>
                  <input
                    placeholder="KEY"
                    value={row.key}
                    onChange={(e) => {
                      const next = [...draft.env_rows];
                      next[idx] = { ...row, key: e.target.value };
                      setDraft({ ...draft, env_rows: next });
                    }}
                  />
                  <input
                    placeholder="VALUE"
                    value={row.value}
                    onChange={(e) => {
                      const next = [...draft.env_rows];
                      next[idx] = { ...row, value: e.target.value };
                      setDraft({ ...draft, env_rows: next });
                    }}
                  />
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={() => setDraft({ ...draft, env_rows: draft.env_rows.filter((_, i) => i !== idx) })}
                  >
                    删除
                  </button>
                </div>
              ))}
            </div>
          </section>

          <section className="batch-form-section">
            <h3>03 运行脚本</h3>
            <div className="batch-tabs" style={{ marginBottom: "0.65rem" }}>
              <button
                type="button"
                className={`batch-tab ${draft.script_mode === "inline" ? "active" : ""}`}
                onClick={() => setDraft({ ...draft, script_mode: "inline" })}
              >
                在线编写 Bash 脚本
              </button>
              <button
                type="button"
                className={`batch-tab ${draft.script_mode === "workspace_path" ? "active" : ""}`}
                onClick={() => setDraft({
                  ...draft,
                  script_mode: "workspace_path",
                  placement_mode: draft.placement_mode === "auto" ? "local" : draft.placement_mode,
                })}
              >
                运行工作区脚本文件
              </button>
            </div>
            <div className="batch-form-grid">
              <label className="batch-field">
                <span>工作目录（相对 /workspace，留空为根目录）</span>
                <input
                  value={draft.working_dir}
                  onChange={(e) => setDraft({ ...draft, working_dir: e.target.value })}
                  placeholder="例如：projects/exp1"
                />
              </label>
              {draft.script_mode === "workspace_path" && (
                <label className="batch-field">
                  <span>工作区脚本路径（支持 .sh / .py）*</span>
                  <input
                    value={draft.script_path}
                    onChange={(e) => setDraft({ ...draft, script_path: e.target.value })}
                    placeholder="例如：projects/exp1/train.py"
                  />
                </label>
              )}
            </div>
            {draft.script_mode === "inline" && (
              <div className="batch-editor-wrap">
                <Editor
                  height="210px"
                  defaultLanguage="shell"
                  theme="vs-dark"
                  value={draft.inline_script}
                  onChange={(val) => setDraft({ ...draft, inline_script: val ?? "" })}
                  options={{ minimap: { enabled: false }, fontSize: 13, scrollBeyondLastLine: false }}
                />
              </div>
            )}
          </section>

          <section className="batch-form-section">
            <h3>04 结果提取与落盘目录</h3>
            <div className="batch-form-grid">
              <label className="batch-field">
                <span>个人工作区输出目录（相对 /workspace，留空自动生成）</span>
                <input
                  value={draft.output_dir}
                  onChange={(e) => setDraft({ ...draft, output_dir: e.target.value })}
                  placeholder="留空自动生成 batch_jobs/<job_uid>-<name>"
                />
              </label>
            </div>
            <label className="batch-field" style={{ marginTop: "0.65rem" }}>
              <span>额外提取容器内路径（可选，每行一个容器内绝对路径，结束时自动复制到 /output/extracted/）</span>
              <textarea
                value={draft.extract_paths_text}
                onChange={(e) => setDraft({ ...draft, extract_paths_text: e.target.value })}
                placeholder={"/tmp/metrics.json\n/root/checkpoints"}
              />
            </label>
            <p className="batch-hint">
              容器内 <code>/output</code> 直接绑定到个人工作区的 <code>&lt;output_dir&gt;/artifacts</code>，日志实时写入 <code>&lt;output_dir&gt;/logs/run.log</code>，完成后自动生成 <code>job_manifest.json</code> 并销毁容器。
            </p>
          </section>

          <div style={{ display: "flex", justifyContent: "flex-end", gap: "0.65rem" }}>
            <button type="button" className="btn btn-ghost" onClick={onClose}>取消</button>
            <button type="submit" className="btn btn-primary" disabled={submitting}>
              {submitting ? "校验并提交中…" : "提交并加入队列"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
