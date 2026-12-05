import { useState, useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { CheckCircle2, Clock, HardDrive, Sparkles } from "lucide-react";
import { fetcher } from "../api/client";
import {
  fetchMyGpuHours,
  formatGpuHours,
  gpuHoursUsagePercent,
  performDailyCheckin,
  type GpuHoursSummary,
} from "../api/gpuHours";
import ApplyModal from "../components/ApplyModal";
import GPUTwin from "../components/GPUTwin";
import GPUHistory from "../components/GPUHistory";
import "./Dashboard.css";

export interface GPUInfo {
  index: number;
  name: string;
  memory_used_mb: number | null;
  memory_total_mb: number | null;
  memory_percent: number | null;
  temperature?: number | null;
  utilization?: number | null;
}

interface Occupancy {
  gpu_index: number;
  origin?: string | null;
  container_name: string;
  username: string;
  display_name: string;
  real_name?: string | null;
  contact_type?: string | null;
  contact_value?: string | null;
  created_at?: string | null;
  duration_hours?: number | null;
  expires_at: string;
  ssh_port?: number;
}

interface RunningContainer {
  container_name: string;
  username: string;
  display_name: string;
  real_name?: string | null;
  contact_type?: string | null;
  contact_value?: string | null;
  gpu_ids: string;
  created_at?: string | null;
  duration_hours?: number | null;
  expires_at: string;
  ssh_port?: number;
}

interface UsageRankItem {
  rank: number;
  username: string;
  real_name?: string | null;
  total_hours: number;
}

interface DiskRankItem {
  rank: number;
  username: string;
  real_name?: string | null;
  usage_bytes: number;
}

interface ReminderRankItem {
  username: string;
  real_name: string;
  unread_count: number;
}

type RankingCategory = "duration" | "disk" | "gpu";
const rankingCategories: RankingCategory[] = ["duration", "disk", "gpu"];

export interface GpuSharingStatus {
  gpu_index: number;
  occupant_count: number;
  unknown_occupant_count?: number;
  external_container_names?: string[];
  max_sharing: number;
  selectable: boolean;
  external_occupied?: boolean;
  worker_shareable?: boolean;
  mode?: "preemptive_ssh" | "queued_batch";
  draining?: boolean;
  drain_reason?: string | null;
  active_batch_job_id?: number | null;
  active_batch_job_uid?: string | null;
  active_batch_job_name?: string | null;
  active_batch_username?: string | null;
  queued_batch_count?: number;
}

interface QuotaStatus {
  quota_bytes: number;
  usage_bytes: number;
  over_quota: boolean;
  blocked: boolean;
  scan_complete: boolean;
  quota_exempt: boolean;
}

const GIB = 1024 ** 3;

function formatGiB(bytes: number): string {
  return `${(bytes / GIB).toFixed(1)} GiB`;
}

function quotaPercent(quota: QuotaStatus): number {
  if (!quota.quota_bytes) return 0;
  return Math.min(100, quota.usage_bytes / quota.quota_bytes * 100);
}

interface SystemLoad {
  cpu_percent: number;
  memory_used_gb: number;
  memory_total_gb: number;
  memory_percent: number;
  disk_free_gb: number;
  disk_total_gb: number;
}

export interface DashboardNode {
  node_id: string;
  node_name: string;
  online: boolean;
  schedulable: boolean;
  public_host?: string | null;
  is_local: boolean;
  gpus: GPUInfo[];
  system_load?: SystemLoad | null;
  container_count: number;
  occupancies: Occupancy[];
  gpu_sharing: GpuSharingStatus[];
  queued_batch_gpu_count?: number;
  batch_queue_length?: number;
  batch_running_count?: number;
  error?: string | null;
}

interface DashboardData {
  gpus: GPUInfo[];
  system_load: SystemLoad;
  occupancies: Occupancy[];
  all_containers: RunningContainer[];
  weekly_ranking: UsageRankItem[];
  monthly_ranking: UsageRankItem[];
  disk_ranking: DiskRankItem[];
  reminder_ranking: ReminderRankItem[];
  gpu_sharing?: GpuSharingStatus[];
  max_gpu_sharing_users?: number;
  nodes?: DashboardNode[];
}

export default function Dashboard() {
  const navigate = useNavigate();
  const [data, setData] = useState<DashboardData | null>(null);
  const [error, setError] = useState("");
  const [showApply, setShowApply] = useState(false);
  const [isMaster, setIsMaster] = useState(false);
  const [nodeRole, setNodeRole] = useState<string>("standalone");
  const [rankCategory, setRankCategory] = useState<RankingCategory>("gpu");
  const [rankPeriod, setRankPeriod] = useState<"weekly" | "monthly">("weekly");
  const [rankHovered, setRankHovered] = useState(false);
  const [rankFocused, setRankFocused] = useState(false);
  const [reducedMotion, setReducedMotion] = useState(() => window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  const [quota, setQuota] = useState<QuotaStatus | null>(null);
  const [quotaLoading, setQuotaLoading] = useState(true);
  const [quotaError, setQuotaError] = useState(false);
  const [gpuHours, setGpuHours] = useState<GpuHoursSummary | null>(null);
  const [checkinBusy, setCheckinBusy] = useState(false);
  const [checkinBanner, setCheckinBanner] = useState<{
    type: "ok" | "err";
    text: string;
  } | null>(null);
  const [remoteLoaded, setRemoteLoaded] = useState(false);
  const [remoteError, setRemoteError] = useState("");
  const localPending = useRef(false);
  const remotePending = useRef(false);
  const remoteLoadedRef = useRef(false);
  const mounted = useRef(false);
  const localRequestId = useRef(0);
  const appliedLocalRequestId = useRef(0);

  const normalizeData = (d: DashboardData): DashboardData => ({
    ...d,
    weekly_ranking: d.weekly_ranking ?? [],
    monthly_ranking: d.monthly_ranking ?? [],
    disk_ranking: d.disk_ranking ?? [],
    reminder_ranking: d.reminder_ranking ?? [],
    gpu_sharing: d.gpu_sharing ?? [],
  });

  const loadLocal = async () => {
    if (localPending.current) return;
    localPending.current = true;
    const requestId = ++localRequestId.current;
    try {
      const local = normalizeData(await fetcher<DashboardData>("/dashboard?local_only=true"));
      if (!mounted.current || requestId < appliedLocalRequestId.current) return;
      appliedLocalRequestId.current = requestId;
      setData((previous) => {
        if (!previous || !remoteLoadedRef.current) return local;
        const localNode = local.nodes?.find((node) => node.is_local);
        return {
          ...previous,
          gpus: local.gpus,
          system_load: local.system_load,
          gpu_sharing: local.gpu_sharing,
          nodes: previous.nodes?.map((node) => node.is_local && localNode ? localNode : node),
        };
      });
      setError("");
    } catch (e) {
      if (mounted.current) setError(e instanceof Error ? e.message : "加载失败");
    } finally {
      localPending.current = false;
    }
  };

  const loadRemote = async () => {
    if (remotePending.current) return;
    remotePending.current = true;
    const requestId = ++localRequestId.current;
    try {
      const full = normalizeData(await fetcher<DashboardData>("/dashboard"));
      if (!mounted.current) return;
      const preserveLocal = requestId < appliedLocalRequestId.current;
      if (!preserveLocal) appliedLocalRequestId.current = requestId;
      setData((previous) => {
        const localNode = preserveLocal ? previous?.nodes?.find((node) => node.is_local) : undefined;
        return {
          ...full,
          gpus: localNode?.gpus ?? full.gpus,
          gpu_sharing: localNode?.gpu_sharing ?? full.gpu_sharing,
          system_load: localNode?.system_load ?? full.system_load,
          nodes: full.nodes?.map((node) => node.is_local && localNode ? localNode : node),
        };
      });
      remoteLoadedRef.current = true;
      setRemoteLoaded(true);
      setRemoteError("");
      setError("");
    } catch (e) {
      if (mounted.current) {
        setRemoteError(e instanceof Error ? e.message : "远端节点加载失败");
        remoteLoadedRef.current = false;
        setRemoteLoaded(false);
        setData((previous) => previous ? {
          ...previous,
          nodes: previous.nodes?.map((node) => node.is_local ? node : { ...node, online: false, gpus: [], gpu_sharing: [], occupancies: [] }),
        } : previous);
      }
    } finally {
      remotePending.current = false;
    }
  };

  const loadQuota = async (refresh = false) => {
    try {
      const value = await fetcher<QuotaStatus>(
        refresh ? "/workspace/usage/refresh" : "/workspace/usage",
        refresh ? { method: "POST" } : undefined,
      );
      setQuota(value);
      setQuotaError(false);
    } catch {
      setQuota(null);
      setQuotaError(true);
    } finally {
      setQuotaLoading(false);
    }
  };

  const loadGpuHours = async () => {
    try {
      const value = await fetchMyGpuHours();
      if (mounted.current) setGpuHours(value);
    } catch {
      // 不阻断主看板渲染
    }
  };

  const handleDailyCheckin = async () => {
    if (checkinBusy || gpuHours?.checked_in_today) return;
    setCheckinBusy(true);
    setCheckinBanner(null);
    try {
      const result = await performDailyCheckin();
      setGpuHours(result.summary);
      setCheckinBanner({
        type: "ok",
        text: `签到成功！随机获得 +${result.awarded_hours} GPU时，本月剩余 ${formatGpuHours(result.summary.remaining_hours)} GPU时`,
      });
    } catch (err) {
      setCheckinBanner({
        type: "err",
        text: err instanceof Error ? err.message : "签到失败，请稍后重试",
      });
      await loadGpuHours();
    } finally {
      setCheckinBusy(false);
    }
  };

  useEffect(() => {
    let active = true;
    mounted.current = true;
    fetcher<{ role: string }>("/health").then((health) => {
      if (active) {
        setIsMaster(health.role === "master");
        setNodeRole(health.role || "standalone");
      }
    }).catch(() => {
      if (active) setIsMaster(false);
    });
    loadLocal();
    loadRemote();
    loadQuota(true);
    loadGpuHours();
    const id = setInterval(() => {
      loadLocal();
      loadRemote();
      loadQuota();
      loadGpuHours();
    }, 10000);
    return () => {
      active = false;
      mounted.current = false;
      clearInterval(id);
    };
  }, []);

  useEffect(() => {
    const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
    const updatePreference = () => setReducedMotion(preference.matches);
    preference.addEventListener("change", updatePreference);
    updatePreference();
    return () => preference.removeEventListener("change", updatePreference);
  }, []);

  useEffect(() => {
    if (rankHovered || rankFocused || reducedMotion) return;
    const id = setInterval(() => {
      setRankCategory((category) => rankingCategories[(rankingCategories.indexOf(category) + 1) % rankingCategories.length]);
    }, 6000);
    return () => clearInterval(id);
  }, [rankHovered, rankFocused, rankCategory, reducedMotion]);

  const ranking = rankCategory === "disk"
    ? (data?.disk_ranking ?? [])
    : (rankPeriod === "weekly" ? data?.weekly_ranking ?? [] : data?.monthly_ranking ?? []);
  const dashboardNodes: DashboardNode[] = data
    ? data.nodes?.length
      ? data.nodes
      : [{
          node_id: "local",
          node_name: "本机节点",
          online: true,
          schedulable: true,
          is_local: true,
          gpus: data.gpus,
          system_load: data.system_load,
          container_count: data.all_containers.length,
          occupancies: data.occupancies,
          gpu_sharing: data.gpu_sharing ?? [],
        }]
    : [];
  const quotaBlocked = Boolean(quota && !quota.quota_exempt && (!quota.scan_complete || quota.blocked));
  const gpuHoursExhausted = Boolean(gpuHours && !gpuHours.exempt && gpuHours.exhausted);
  const applyDisabled = quotaLoading || quotaError || quotaBlocked;

  if (error && !data) {
    return <div className="dashboard-error">加载看板失败: {error}</div>;
  }

  return (
    <div className="dashboard dashboard-twin">
      <div className="dashboard-twin-bg" aria-hidden />
      <div className="dashboard-twin-glow" aria-hidden />
      <div className="dashboard-header">
        <h1>资源看板</h1>
        <div className="dashboard-header-actions">
          {((quota && !quota.quota_exempt) || gpuHours) && (
            <div className="dashboard-quota-strip" aria-label="个人配额概览">
              {quota && !quota.quota_exempt && (
                <button
                  type="button"
                  className={`dashboard-quota-chip ${quotaBlocked ? "over" : ""}`}
                  onClick={() => navigate("/workspace")}
                  title={`工作区空间：已用 ${formatGiB(quota.usage_bytes)} / ${formatGiB(quota.quota_bytes)}（点击前往工作区）`}
                >
                  <HardDrive size={13} aria-hidden="true" />
                  <span className="dashboard-quota-chip-text">
                    {formatGiB(quota.usage_bytes)}/{formatGiB(quota.quota_bytes)}
                  </span>
                  <span className="dashboard-chip-meter">
                    <span style={{ width: `${quotaPercent(quota)}%` }} />
                  </span>
                </button>
              )}
              {gpuHours && (
                <button
                  type="button"
                  className={`dashboard-quota-chip ${gpuHoursExhausted ? "over" : gpuHoursUsagePercent(gpuHours) >= 80 && !gpuHours.exempt ? "warn" : ""}`}
                  onClick={() => navigate("/profile?tab=gpu-hours")}
                  title={
                    gpuHours.exempt
                      ? `管理员豁免 GPU 时配额 · 本月已用 ${formatGpuHours(gpuHours.used_hours)} GPU时（点击查看明细）`
                      : `${gpuHours.quota_source === "custom" ? "个人自定义配额" : gpuHours.group_name || "默认配额"} · 剩余 ${formatGpuHours(gpuHours.remaining_hours)} / ${formatGpuHours(gpuHours.total_quota_hours)} GPU时（基础 ${formatGpuHours(gpuHours.base_quota_hours)} + 奖励/调整 ${formatGpuHours(gpuHours.bonus_hours)} · 已用 ${formatGpuHours(gpuHours.used_hours)}${gpuHours.active_gpu_count > 0 ? ` · ${gpuHours.active_gpu_count}卡计费中` : ""}，点击查看明细）`
                  }
                >
                  <Clock size={13} aria-hidden="true" />
                  <span className="dashboard-quota-chip-text">
                    {gpuHours.exempt
                      ? "GPU时 豁免"
                      : `${formatGpuHours(gpuHours.remaining_hours)}/${formatGpuHours(gpuHours.total_quota_hours)} GPU时`}
                  </span>
                  {!gpuHours.exempt && (
                    <span className="dashboard-chip-meter">
                      <span style={{ width: `${gpuHoursUsagePercent(gpuHours)}%` }} />
                    </span>
                  )}
                </button>
              )}
            </div>
          )}
          {nodeRole !== "worker" && dashboardNodes.some((n) => (n.queued_batch_gpu_count ?? 0) > 0) && (
            <button
              className="btn btn-frosted"
              onClick={() => navigate("/jobs?new=1")}
              disabled={applyDisabled}
              title={quotaError ? "暂时无法确认工作区容量" : quotaBlocked ? "工作区超过磁盘配额，请先清理文件" : "提交排队式批量实验任务"}
            >
              提交排队任务
            </button>
          )}
          <button
            type="button"
            className={`btn btn-frosted dashboard-checkin-btn ${gpuHours?.checked_in_today ? "checked" : ""}`}
            onClick={() => void handleDailyCheckin()}
            disabled={checkinBusy || Boolean(gpuHours?.checked_in_today)}
            title={
              gpuHours?.checked_in_today
                ? `今日已签到，获得 +${gpuHours.today_checkin_hours ?? 0} GPU时`
                : `每日签到随机领取 ${gpuHours?.checkin_min_hours ?? 1}–${gpuHours?.checkin_max_hours ?? 6} GPU时配额`
            }
          >
            {gpuHours?.checked_in_today ? (
              <>
                <CheckCircle2 size={16} aria-hidden="true" />
                今日已签到 (+{gpuHours.today_checkin_hours ?? 0} GPU时)
              </>
            ) : (
              <>
                <Sparkles size={16} aria-hidden="true" />
                {checkinBusy ? "签到中…" : "每日签到"}
              </>
            )}
          </button>
          <button
            className="btn btn-primary"
            onClick={() => setShowApply(true)}
            disabled={applyDisabled}
            title={
              quotaError
                ? "暂时无法确认工作区容量"
                : quotaBlocked
                  ? "工作区超过磁盘配额，请先清理文件"
                  : gpuHoursExhausted
                    ? "本月 GPU 时配额已耗尽，仅可申请纯 CPU 容器"
                    : undefined
            }
          >
            {quotaError ? "容量不可用，无法申请" : quotaBlocked ? "空间超限，无法申请" : "申请 GPU 容器"}
          </button>
        </div>
      </div>
      {checkinBanner && (
        <div
          className={`dashboard-checkin-banner ${checkinBanner.type}`}
          role={checkinBanner.type === "err" ? "alert" : "status"}
        >
          <span>{checkinBanner.text}</span>
          <button
            type="button"
            className="dashboard-banner-close"
            aria-label="关闭提示"
            onClick={() => setCheckinBanner(null)}
          >
            ×
          </button>
        </div>
      )}
      {(quotaError || quotaBlocked) && (
        <div className="dashboard-quota-alert">
          {quotaError || (quota && !quota.scan_complete)
            ? "暂时无法确认工作区容量，为安全起见已暂停新容器申请，请稍后重试。"
            : `工作区已使用 ${formatGiB(quota!.usage_bytes)} / ${formatGiB(quota!.quota_bytes)}，请前往工作区清理文件后再申请。`}
        </div>
      )}
      {gpuHoursExhausted && (
        <div className="dashboard-quota-alert">
          本月 GPU 时配额已耗尽（已用 {formatGpuHours(gpuHours!.used_hours)} / 总计 {formatGpuHours(gpuHours!.total_quota_hours)} GPU时），暂时无法申请新 GPU 容器、合并 GPU 或续租 GPU 容器。可通过每日签到或完成排队式 GPU 任务获取额外配额（纯 CPU 容器不受影响）。
        </div>
      )}

      <div className="dashboard-body">
        <div className="dashboard-main">
          <section className="dashboard-nodes">
            {dashboardNodes.map((node) => (
              <article className={`dashboard-node ${node.online ? "online" : "offline"}`} key={node.node_id}>
                <div className="dashboard-node-header">
                  <div>
                    <strong>{node.node_name}</strong>
                    <code>{node.node_id}</code>
                  </div>
                  <div className="dashboard-node-badges">
                     <span>{node.online ? "在线" : !node.is_local && !remoteLoaded && !remoteError ? "加载中" : "离线"}</span>
                    <span>{node.schedulable ? "可调度" : "不可调度"}</span>
                    <span>{node.container_count} 个容器</span>
                    {(node.queued_batch_gpu_count ?? 0) > 0 && (
                      <span>{node.queued_batch_gpu_count} 张队列卡 · 排队 {node.batch_queue_length ?? 0}</span>
                    )}
                  </div>
                </div>
                {node.public_host && <div className="dashboard-node-host">{node.public_host}</div>}
                 {(node.error || (!node.is_local && !remoteLoaded && remoteError)) && <div className="dashboard-node-error">{node.error || remoteError}</div>}
                {node.system_load && (
                  <div className="load-cards dashboard-node-load">
                    <div className="load-card"><span className="load-label">CPU</span><span className="load-value">{node.system_load.cpu_percent}%</span></div>
                    <div className="load-card"><span className="load-label">内存</span><span className="load-value">{node.system_load.memory_used_gb} / {node.system_load.memory_total_gb} GB ({node.system_load.memory_percent}%)</span></div>
                    <div className="load-card"><span className="load-label">磁盘可用</span><span className="load-value">{node.system_load.disk_free_gb} / {node.system_load.disk_total_gb} GB</span></div>
                  </div>
                )}
                {node.online ? (
                  <GPUTwin gpus={node.gpus} occupancies={node.occupancies} gpuSharing={node.gpu_sharing} />
                ) : (
                   <div className="dashboard-node-unavailable">{!node.is_local && !remoteLoaded && !remoteError ? "正在加载节点资源…" : "节点资源暂不可用"}</div>
                )}
              </article>
            ))}
          </section>

          {/* 全部运行中容器及联系方式 */}
          {data?.all_containers && data.all_containers.length > 0 && (
            <section className="occupancy-table">
              <h2>当前占用（含联系方式，便于联系）</h2>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>类型</th>
                      <th>容器名</th>
                      <th>使用者</th>
                      <th>联系方式</th>
                      <th>开始时间</th>
                      <th>已用时长</th>
                      <th>到期时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.all_containers.map((c, i) => (
                      <tr key={`${c.container_name}-${i}`}>
                        <td>{c.gpu_ids === "CPU" ? "CPU" : `GPU ${c.gpu_ids}`}</td>
                        <td>{c.container_name}</td>
                        <td>{c.real_name || c.display_name || c.username}</td>
                        <td>
                          {c.contact_value ? (
                            <span>{c.contact_type === "wechat" ? "微信 " : "手机 "}{c.contact_value}</span>
                          ) : (
                            "-"
                          )}
                        </td>
                        <td>{c.created_at ? new Date(c.created_at).toLocaleString() : "-"}</td>
                        <td className="duration-cell">
                          {c.duration_hours != null ? `${c.duration_hours} 小时` : "-"}
                        </td>
                        <td>{new Date(c.expires_at).toLocaleString()}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}

        </div>

        <div className="dashboard-sidebar">
        <aside className="ranking-panel" onMouseEnter={() => setRankHovered(true)} onMouseLeave={() => setRankHovered(false)} onFocusCapture={() => setRankFocused(true)} onBlurCapture={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setRankFocused(false); }}>
          <h2>{rankCategory === "duration" ? "使用时长排行" : rankCategory === "disk" ? "磁盘使用排行" : "GPU 利用统计"}</h2>
          <div className="ranking-tabs" aria-label="排行类型">
            {rankingCategories.map((category) => (
              <button key={category} type="button" className={rankCategory === category ? "active" : ""} aria-pressed={rankCategory === category} onClick={() => setRankCategory(category)}>
                {category === "duration" ? "时长" : category === "disk" ? "磁盘" : "GPU"}
              </button>
            ))}
          </div>
          {rankCategory === "duration" && (
            <div className="ranking-tabs" aria-label="排行周期">
              <button type="button" className={rankPeriod === "weekly" ? "active" : ""} aria-pressed={rankPeriod === "weekly"} onClick={() => setRankPeriod("weekly")}>本周</button>
              <button type="button" className={rankPeriod === "monthly" ? "active" : ""} aria-pressed={rankPeriod === "monthly"} onClick={() => setRankPeriod("monthly")}>本月</button>
            </div>
          )}
          <div hidden={rankCategory !== "gpu"}>
            <GPUHistory
              visible={rankCategory === "gpu"}
              activeNodes={data ? dashboardNodes.filter((node) => node.online && !node.error && (node.is_local || remoteLoaded)) : undefined}
            />
          </div>
          {rankCategory !== "gpu" && <>
          <p className="ranking-note">{rankCategory === "disk" ? "当前已完成扫描的用户空间快照；非周/月累计" : "容器累计使用时长"}</p>
          <ul className="ranking-list" key={`${rankCategory}-${rankCategory === "disk" ? "current" : rankPeriod}`}>
            {ranking.length ? (
              ranking.map((r) => (
                <li key={r.username}>
                  <span className="rank-num">{r.rank}</span>
                  <span className="rank-user">{r.real_name || r.username}</span>
                  <span className="rank-hours">{"usage_bytes" in r ? formatGiB(r.usage_bytes) : `${r.total_hours}h`}</span>
                </li>
              ))
            ) : (
              <li className="rank-empty">暂无数据</li>
            )}
          </ul>
          </>}
        </aside>
        {!!data?.reminder_ranking?.length && (
          <aside className="ranking-panel reminder-panel" aria-labelledby="reminder-heading">
            <h2 id="reminder-heading">提醒ta</h2>
            <ul className="ranking-list">
              {data.reminder_ranking.map((user, index) => (
                <li key={user.username}>
                  <span className="rank-num">{index + 1}</span>
                  <span className="rank-user">{user.real_name || user.username}</span>
                  <span className="rank-hours" aria-label={`${user.unread_count} 条未读通知`}>{user.unread_count} 条</span>
                </li>
              ))}
            </ul>
          </aside>
        )}
        </div>
      </div>

      {showApply && (
        <ApplyModal
          gpuSharing={data?.gpu_sharing ?? []}
          nodes={dashboardNodes}
          isMaster={isMaster}
          onClose={() => setShowApply(false)}
          onSuccess={() => {
            setShowApply(false);
            loadLocal();
            loadRemote();
            loadGpuHours();
          }}
        />
      )}
    </div>
  );
}
