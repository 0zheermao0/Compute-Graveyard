import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { fetcher } from "../api/client";
import "./MyContainers.css";
import "./Admin.css";
import "./Notifications.css";

type NotificationType =
  | "share_approval_request"
  | "remote_share_approval_request"
  | "lease_renew_reminder_1d"
  | "share_waiting_for_others"
  | "disk_usage_90"
  | "disk_usage_100"
  | "disk_quota_stopped"
  | "disk_quota_destroyed"
  | "gpu_idle_warning"
  | "gpu_idle_reclaimed"
  | "gpu_idle_shrink_warning"
  | "gpu_idle_shrunk"
  | "batch_job_succeeded"
  | "batch_job_failed"
  | "batch_job_timed_out"
  | "batch_job_cancelled"
  | "gpu_mode_share_rejected"
  | "container_runtime_missing"
  | "container_sync_stopped";

interface NotificationItem {
  id: string;
  type: NotificationType;
  title: string;
  message: string;
  created_at: string;
  container_id?: number | null;
  container_name?: string | null;
  batch_job_id?: number | null;
  gpu_ids?: string | null;
  read_at?: string | null;
}

interface NotificationResponse {
  unread_count: number;
  items: NotificationItem[];
}

export default function Notifications() {
  const navigate = useNavigate();
  const [items, setItems] = useState<NotificationItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);
  const [markingAll, setMarkingAll] = useState(false);
  const hasUnreadEvents = items.some((item) => item.id.startsWith("event-") && !item.read_at);

  const load = async () => {
    try {
      const data = await fetcher<NotificationResponse>("/containers/notifications");
      setItems(data.items || []);
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载失败");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    const id = setInterval(load, 15000);
    return () => clearInterval(id);
  }, []);

  const grouped = useMemo(() => {
    return items.map((item) => {
      if (item.type === "share_approval_request" || item.type === "remote_share_approval_request") return { ...item, category: "审批", priority: 1 };
       if (item.type === "lease_renew_reminder_1d") return { ...item, category: "续租", priority: 2 };
       if (item.type.startsWith("disk_")) return { ...item, category: "磁盘", priority: 2 };
       if (item.type === "gpu_idle_shrink_warning") return { ...item, category: "缩卡预警", priority: 2 };
       if (item.type === "gpu_idle_shrunk") return { ...item, category: "自动缩卡", priority: 2 };
       if (item.type === "gpu_idle_warning") return { ...item, category: "回收预警", priority: 2 };
       if (item.type === "gpu_idle_reclaimed") return { ...item, category: "回收", priority: 2 };
       if (item.type.startsWith("batch_job_")) return { ...item, category: "排队任务", priority: 2 };
       if (item.type === "gpu_mode_share_rejected") return { ...item, category: "显卡模式", priority: 2 };
       if (item.type === "container_runtime_missing" || item.type === "container_sync_stopped") return { ...item, category: "容器同步", priority: 2 };
       return { ...item, category: "进度", priority: 3 };
    }).sort((a, b) => {
      if (a.priority !== b.priority) return a.priority - b.priority;
      return new Date(b.created_at).getTime() - new Date(a.created_at).getTime();
    });
  }, [items]);

  const approvalPath = (item: NotificationItem, action: "approve" | "reject") => {
    if (item.type === "remote_share_approval_request") {
      const prefix = "remote-share-approval-";
      const requestId = item.id.startsWith(prefix) ? item.id.slice(prefix.length) : "";
      return requestId ? `/containers/remote-share-requests/${encodeURIComponent(requestId)}/${action}` : null;
    }
    return item.container_id ? `/containers/${item.container_id}/${action}-share` : null;
  };

  const handleApprove = async (item: NotificationItem) => {
    const path = approvalPath(item, "approve");
    if (!path) return;
    setBusyId(item.id);
    try {
      await fetcher(path, { method: "POST", body: "{}" });
      await load();
    } catch (e) {
      alert(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusyId(null);
    }
  };

  const handleReject = async (item: NotificationItem) => {
    const path = approvalPath(item, "reject");
    if (!path) return;
    if (!confirm("确定拒绝该 GPU 共用申请？")) return;
    setBusyId(item.id);
    try {
      await fetcher(path, { method: "POST", body: "{}" });
      await load();
    } catch (e) {
      alert(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusyId(null);
    }
  };

  const markRead = async (item: NotificationItem) => {
    if (!item.id.startsWith("event-") || item.read_at) return;
    setBusyId(item.id);
    try {
      await fetcher(`/containers/notifications/${item.id.slice(6)}/read`, { method: "POST" });
      window.dispatchEvent(new Event("notifications-updated"));
      await load();
    } catch (e) {
      alert(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusyId(null);
    }
  };

  const markAllRead = async () => {
    if (markingAll || busyId !== null || !hasUnreadEvents) return;
    setMarkingAll(true);
    try {
      await fetcher("/containers/notifications/read-all", { method: "POST" });
      window.dispatchEvent(new Event("notifications-updated"));
      await load();
    } catch (e) {
      alert(e instanceof Error ? e.message : "标记已读失败，请重试");
    } finally {
      setMarkingAll(false);
    }
  };

  if (loading) return <div className="loading">加载中...</div>;
  if (error) return <div className="my-error">通知加载失败: {error}</div>;

  return (
    <div className="my-containers my-containers-twin">
      <div className="my-containers-bg" aria-hidden />
      <div className="my-containers-glow" aria-hidden />
      <h1>通知中心</h1>

      {items.length === 0 ? (
        <p className="empty">暂无通知</p>
      ) : (
        <section className="admin-section">
          <div className="notifications-toolbar">
            <h2>通知列表</h2>
            <button
              type="button"
              className="btn btn-frosted btn-sm"
              disabled={markingAll || busyId !== null || !hasUnreadEvents}
              onClick={markAllRead}
              title="将所有事件通知标为已读，待审批申请和实时续租、进度提醒不受影响"
              aria-busy={markingAll}
            >
              {markingAll ? "标记中..." : "全部标为已读"}
            </button>
          </div>
          <p className="notifications-read-hint">标记已读不影响待审批申请和实时续租、进度提醒。</p>
          <div className="admin-table-wrap">
            <table className="admin-table notifications-table">
            <thead>
              <tr>
                <th>类型</th>
                <th>标题</th>
                <th>内容</th>
                <th>时间</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {grouped.map((n) => (
                <tr key={n.id}>
                  <td>{n.category}</td>
                  <td>{n.title}</td>
                  <td style={{ maxWidth: 460 }}>{n.message}</td>
                  <td>{new Date(n.created_at).toLocaleString()}</td>
                  <td>
                    {n.type === "share_approval_request" || n.type === "remote_share_approval_request" ? (
                      <>
                        <button className="btn btn-primary btn-sm" disabled={markingAll || busyId === n.id} onClick={() => handleApprove(n)}>
                          {busyId === n.id ? "处理中..." : "同意"}
                        </button>
                        <button
                          className="btn btn-frosted btn-sm"
                          style={{ marginLeft: "0.5rem" }}
                          disabled={markingAll || busyId === n.id}
                          onClick={() => handleReject(n)}
                        >
                          拒绝
                        </button>
                      </>
                    ) : n.id.startsWith("event-") ? (
                      <>
                        {n.type.startsWith("batch_job_") && (
                          <button
                            className="btn btn-frosted btn-sm"
                            onClick={() => navigate(n.batch_job_id ? `/jobs?job=${n.batch_job_id}` : "/jobs")}
                          >
                            查看任务
                          </button>
                        )}
                        {n.type.startsWith("disk_usage_") && <button className="btn btn-frosted btn-sm" onClick={() => navigate("/workspace")}>查看工作区</button>}
                        {!n.type.startsWith("disk_usage_") && !n.type.startsWith("batch_job_") && <button className="btn btn-frosted btn-sm" onClick={() => navigate("/my")}>前往我的容器</button>}
                        {!n.read_at && <button className="btn btn-frosted btn-sm" style={{ marginLeft: "0.5rem" }} disabled={markingAll || busyId === n.id} onClick={() => markRead(n)}>标为已读</button>}
                      </>
                    ) : (
                      <button className="btn btn-frosted btn-sm" onClick={() => navigate("/my")}>前往我的容器</button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table></div>
        </section>
      )}
    </div>
  );
}
