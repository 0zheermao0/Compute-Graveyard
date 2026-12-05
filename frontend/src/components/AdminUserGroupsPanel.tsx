import { useMemo, useState } from "react";
import {
  Check,
  Edit3,
  FolderKanban,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  UserPlus,
  Users,
  X,
} from "lucide-react";
import { fetcher } from "../api/client";
import type { UserGroup } from "../api/gpuHours";
import type { User } from "../pages/Admin";
import "./AdminUserGroupsPanel.css";

interface AdminUserGroupsPanelProps {
  groups: UserGroup[];
  users: User[];
  defaultMonthlyGpuHours: number;
  loading: boolean;
  error: string;
  onRefresh: () => Promise<void>;
  onReloadAll: () => Promise<void>;
  onToast: (msg: string, type?: "success" | "error" | "info") => void;
  onConfirm: (message: string, onConfirm: () => void) => void;
}

type MemberFilter = "all" | "in_group" | "unassigned";

export default function AdminUserGroupsPanel({
  groups,
  users,
  defaultMonthlyGpuHours,
  loading,
  error,
  onRefresh,
  onReloadAll,
  onToast,
  onConfirm,
}: AdminUserGroupsPanelProps) {
  // 创建用户组状态
  const [createOpen, setCreateOpen] = useState(false);
  const [newName, setNewName] = useState("");
  const [newHours, setNewHours] = useState(String(defaultMonthlyGpuHours));
  const [newDesc, setNewDesc] = useState("");
  const [newMemberIds, setNewMemberIds] = useState<number[]>([]);
  const [createSearch, setCreateSearch] = useState("");
  const [creating, setCreating] = useState(false);

  // 编辑用户组状态
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editName, setEditName] = useState("");
  const [editHours, setEditHours] = useState("");
  const [editDesc, setEditDesc] = useState("");
  const [savingEdit, setSavingEdit] = useState(false);

  // 多选成员分配状态
  const [managingGroupId, setManagingGroupId] = useState<number | null>(null);
  const [selectedMembers, setSelectedMembers] = useState<number[]>([]);
  const [memberSearch, setMemberSearch] = useState("");
  const [memberFilter, setMemberFilter] = useState<MemberFilter>("all");
  const [savingMembers, setSavingMembers] = useState(false);

  const [deletingId, setDeletingId] = useState<number | null>(null);

  const usersById = useMemo(
    () => new Map(users.map((u) => [u.id, u])),
    [users],
  );

  const groupsById = useMemo(
    () => new Map(groups.map((g) => [g.id, g])),
    [groups],
  );

  const filteredCreateUsers = useMemo(() => {
    const q = createSearch.trim().toLowerCase();
    return users.filter((u) => {
      if (!q) return true;
      return [u.username, u.display_name, u.real_name, u.group_name, String(u.id)]
        .some((v) => v?.toLowerCase().includes(q));
    });
  }, [users, createSearch]);

  const managingGroup = managingGroupId != null ? groupsById.get(managingGroupId) ?? null : null;

  const filteredManageUsers = useMemo(() => {
    const q = memberSearch.trim().toLowerCase();
    return users.filter((u) => {
      if (memberFilter === "in_group" && !selectedMembers.includes(u.id)) return false;
      if (memberFilter === "unassigned" && u.group_id != null) return false;
      if (!q) return true;
      return [u.username, u.display_name, u.real_name, u.group_name, String(u.id)]
        .some((v) => v?.toLowerCase().includes(q));
    });
  }, [users, memberSearch, memberFilter, selectedMembers]);

  const toggleId = (list: number[], id: number) =>
    list.includes(id) ? list.filter((item) => item !== id) : [...list, id];

  const handleCreateGroup = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = newName.trim();
    const parsedHours = Number(newHours);
    if (!trimmed) {
      onToast("请输入用户组名称", "error");
      return;
    }
    if (!Number.isSafeInteger(parsedHours) || parsedHours < 0 || parsedHours > 1_000_000) {
      onToast("月 GPU 时配额必须为 0–1000000 之间的整数", "error");
      return;
    }
    setCreating(true);
    try {
      await fetcher("/admin/user-groups", {
        method: "POST",
        body: JSON.stringify({
          name: trimmed,
          monthly_gpu_hours: parsedHours,
          description: newDesc.trim(),
          user_ids: newMemberIds,
        }),
      });
      setNewName("");
      setNewHours(String(defaultMonthlyGpuHours));
      setNewDesc("");
      setNewMemberIds([]);
      setCreateSearch("");
      setCreateOpen(false);
      await onReloadAll();
      onToast(`用户组「${trimmed}」已创建`, "success");
    } catch (err) {
      onToast(err instanceof Error ? err.message : "创建用户组失败", "error");
    } finally {
      setCreating(false);
    }
  };

  const startEdit = (group: UserGroup) => {
    setEditingId(group.id);
    setEditName(group.name);
    setEditHours(String(group.monthly_gpu_hours));
    setEditDesc(group.description || "");
  };

  const handleSaveEdit = async (groupId: number) => {
    const trimmed = editName.trim();
    const parsedHours = Number(editHours);
    if (!trimmed) {
      onToast("用户组名称不能为空", "error");
      return;
    }
    if (!Number.isSafeInteger(parsedHours) || parsedHours < 0 || parsedHours > 1_000_000) {
      onToast("月 GPU 时配额必须为 0–1000000 之间的整数", "error");
      return;
    }
    setSavingEdit(true);
    try {
      await fetcher(`/admin/user-groups/${groupId}`, {
        method: "PUT",
        body: JSON.stringify({
          name: trimmed,
          monthly_gpu_hours: parsedHours,
          description: editDesc.trim(),
        }),
      });
      setEditingId(null);
      await onReloadAll();
      onToast("用户组配置已更新，当月基础配额立即生效", "success");
    } catch (err) {
      onToast(err instanceof Error ? err.message : "更新用户组失败", "error");
    } finally {
      setSavingEdit(false);
    }
  };

  const handleDeleteGroup = (group: UserGroup) => {
    onConfirm(
      `确定删除用户组「${group.name}」吗？组内 ${group.member_count} 名用户将自动恢复使用系统默认月 GPU 时配额（${defaultMonthlyGpuHours} GPU时）。`,
      async () => {
        setDeletingId(group.id);
        try {
          await fetcher(`/admin/user-groups/${group.id}`, { method: "DELETE" });
          if (managingGroupId === group.id) setManagingGroupId(null);
          if (editingId === group.id) setEditingId(null);
          await onReloadAll();
          onToast(`用户组「${group.name}」已删除`, "success");
        } catch (err) {
          onToast(err instanceof Error ? err.message : "删除用户组失败", "error");
        } finally {
          setDeletingId(null);
        }
      },
    );
  };

  const openMemberManager = (group: UserGroup) => {
    setManagingGroupId(group.id);
    setSelectedMembers([...group.member_ids]);
    setMemberSearch("");
    setMemberFilter("all");
  };

  const handleSaveMembers = async () => {
    if (managingGroupId == null) return;
    setSavingMembers(true);
    try {
      await fetcher(`/admin/user-groups/${managingGroupId}/members`, {
        method: "PUT",
        body: JSON.stringify({ user_ids: selectedMembers, mode: "replace" }),
      });
      setManagingGroupId(null);
      await onReloadAll();
      onToast("用户组成员已更新", "success");
    } catch (err) {
      onToast(err instanceof Error ? err.message : "保存成员分配失败", "error");
    } finally {
      setSavingMembers(false);
    }
  };

  const unassignedCount = users.filter((u) => u.role !== "admin" && u.group_id == null).length;

  return (
    <section className="admin-section admin-groups-panel" aria-label="用户组管理">
      <div className="admin-module-heading">
        <div>
          <h2>用户组与月 GPU 时配额</h2>
          <p>
            按用户组统一设置每月 SSH GPU 容器可用时长；未分组普通用户使用默认配额{" "}
            <strong>{defaultMonthlyGpuHours} GPU时/月</strong>（管理员豁免）。
          </p>
        </div>
        <div className="admin-heading-actions">
          <button
            type="button"
            className="btn btn-frosted btn-sm"
            disabled={loading}
            onClick={() => void onRefresh()}
          >
            <RefreshCw size={15} aria-hidden="true" />
            {loading ? "刷新中…" : "刷新"}
          </button>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            onClick={() => {
              if (!createOpen) setNewHours(String(defaultMonthlyGpuHours));
              setCreateOpen((v) => !v);
            }}
          >
            <Plus size={15} aria-hidden="true" />
            {createOpen ? "收起表单" : "新建用户组"}
          </button>
        </div>
      </div>

      <div className="admin-groups-summary-bar">
        <span>
          <FolderKanban size={15} aria-hidden="true" />
          共 <strong>{groups.length}</strong> 个用户组
        </span>
        <span>
          <Users size={15} aria-hidden="true" />
          未分组普通用户：<strong>{unassignedCount}</strong> 人（默认 {defaultMonthlyGpuHours} GPU时/月）
        </span>
      </div>

      {error && (
        <div className="admin-load-error" role="alert">
          {error}
        </div>
      )}

      {createOpen && (
        <form className="admin-group-form" onSubmit={handleCreateGroup}>
          <div className="admin-group-form-header">
            <h3>新建用户组</h3>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={() => setCreateOpen(false)}
            >
              <X size={16} aria-hidden="true" />
            </button>
          </div>
          <div className="admin-group-form-grid">
            <label className="admin-group-field">
              <span>用户组名称 *</span>
              <input
                type="text"
                maxLength={64}
                required
                placeholder="例如：博士生组、硕士生组、访问学者"
                value={newName}
                disabled={creating}
                onChange={(e) => setNewName(e.target.value)}
              />
            </label>
            <label className="admin-group-field">
              <span>月 GPU 时配额（GPU时 / 月）*</span>
              <input
                type="number"
                min={0}
                max={1000000}
                step={1}
                required
                value={newHours}
                disabled={creating}
                onChange={(e) => setNewHours(e.target.value)}
              />
            </label>
            <label className="admin-group-field admin-group-field-wide">
              <span>备注说明（可选）</span>
              <input
                type="text"
                maxLength={256}
                placeholder="简述该用户组的算力用途或适用人员"
                value={newDesc}
                disabled={creating}
                onChange={(e) => setNewDesc(e.target.value)}
              />
            </label>
          </div>

          <div className="admin-group-member-picker">
            <div className="admin-group-picker-head">
              <strong>初始成员（可选多选 · 已选 {newMemberIds.length} 人）</strong>
              <div className="admin-group-picker-tools">
                <label className="admin-group-search">
                  <Search size={14} aria-hidden="true" />
                  <input
                    type="search"
                    placeholder="搜索用户…"
                    value={createSearch}
                    onChange={(e) => setCreateSearch(e.target.value)}
                  />
                </label>
                <button
                  type="button"
                  className="btn btn-frosted btn-sm"
                  onClick={() =>
                    setNewMemberIds((prev) =>
                      Array.from(new Set([...prev, ...filteredCreateUsers.map((u) => u.id)])),
                    )
                  }
                >
                  全选当前
                </button>
                <button
                  type="button"
                  className="btn btn-frosted btn-sm"
                  onClick={() => setNewMemberIds([])}
                >
                  清空
                </button>
              </div>
            </div>
            <div className="admin-group-checkbox-grid">
              {filteredCreateUsers.map((u) => {
                const checked = newMemberIds.includes(u.id);
                return (
                  <label
                    key={u.id}
                    className={`admin-group-user-option ${checked ? "selected" : ""}`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => setNewMemberIds((prev) => toggleId(prev, u.id))}
                    />
                    <span className="admin-group-user-info">
                      <strong>{u.real_name || u.display_name || u.username}</strong>
                      <small>
                        @{u.username}
                        {u.role === "admin" ? " · 管理员(豁免)" : ""}
                        {u.group_name ? ` · 当前：${u.group_name}` : " · 未分组"}
                      </small>
                    </span>
                  </label>
                );
              })}
              {filteredCreateUsers.length === 0 && (
                <p className="admin-group-empty-hint">无匹配用户</p>
              )}
            </div>
          </div>

          <div className="admin-group-form-actions">
            <button type="submit" className="btn btn-primary" disabled={creating}>
              {creating ? "创建中…" : "确认创建用户组"}
            </button>
            <button
              type="button"
              className="btn btn-frosted"
              disabled={creating}
              onClick={() => setCreateOpen(false)}
            >
              取消
            </button>
          </div>
        </form>
      )}

      {managingGroup && (
        <div className="admin-group-member-modal">
          <div className="admin-group-member-modal-header">
            <div>
              <h3>
                <UserPlus size={18} aria-hidden="true" />
                管理成员 · {managingGroup.name}（{managingGroup.monthly_gpu_hours} GPU时/月）
              </h3>
              <p>
                勾选属于该用户组的用户（已选 <strong>{selectedMembers.length}</strong> 人）。勾选其他组的用户将自动移入本组；取消勾选将恢复为未分组默认配额。
              </p>
            </div>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={() => setManagingGroupId(null)}
            >
              <X size={18} aria-hidden="true" />
            </button>
          </div>

          <div className="admin-group-picker-tools">
            <label className="admin-group-search">
              <Search size={14} aria-hidden="true" />
              <input
                type="search"
                placeholder="搜索姓名、用户名、当前分组或 ID…"
                value={memberSearch}
                onChange={(e) => setMemberSearch(e.target.value)}
              />
            </label>
            <div className="admin-group-filter-pills">
              {(
                [
                  ["all", "全部用户"],
                  ["in_group", `已选 (${selectedMembers.length})`],
                  ["unassigned", "仅未分组"],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className={memberFilter === key ? "active" : ""}
                  onClick={() => setMemberFilter(key)}
                >
                  {label}
                </button>
              ))}
            </div>
            <button
              type="button"
              className="btn btn-frosted btn-sm"
              onClick={() =>
                setSelectedMembers((prev) =>
                  Array.from(new Set([...prev, ...filteredManageUsers.map((u) => u.id)])),
                )
              }
            >
              全选当前
            </button>
            <button
              type="button"
              className="btn btn-frosted btn-sm"
              onClick={() =>
                setSelectedMembers((prev) =>
                  prev.filter((id) => !filteredManageUsers.some((u) => u.id === id)),
                )
              }
            >
              取消当前
            </button>
          </div>

          <div className="admin-group-checkbox-grid">
            {filteredManageUsers.map((u) => {
              const checked = selectedMembers.includes(u.id);
              const inOtherGroup = u.group_id != null && u.group_id !== managingGroup.id;
              return (
                <label
                  key={u.id}
                  className={`admin-group-user-option ${checked ? "selected" : ""}`}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => setSelectedMembers((prev) => toggleId(prev, u.id))}
                  />
                  <span className="admin-group-user-info">
                    <strong>{u.real_name || u.display_name || u.username}</strong>
                    <small>
                      @{u.username}
                      {u.role === "admin" ? " · 管理员(豁免)" : ""}
                      {inOtherGroup
                        ? ` · 当前：${u.group_name}（勾选将移入）`
                        : u.group_id === managingGroup.id
                          ? " · 本组成员"
                          : " · 未分组"}
                    </small>
                  </span>
                </label>
              );
            })}
            {filteredManageUsers.length === 0 && (
              <p className="admin-group-empty-hint">无符合条件的用户</p>
            )}
          </div>

          <div className="admin-group-form-actions">
            <button
              type="button"
              className="btn btn-primary"
              disabled={savingMembers}
              onClick={() => void handleSaveMembers()}
            >
              <Check size={15} aria-hidden="true" />
              {savingMembers ? "保存中…" : `保存成员分配（${selectedMembers.length} 人）`}
            </button>
            <button
              type="button"
              className="btn btn-frosted"
              disabled={savingMembers}
              onClick={() => setManagingGroupId(null)}
            >
              取消
            </button>
          </div>
        </div>
      )}

      {groups.length === 0 ? (
        <div className="admin-groups-empty">
          <FolderKanban size={28} aria-hidden="true" />
          <strong>暂无自定义用户组</strong>
          <p>
            点击右上角「新建用户组」创建不同等级的月度 GPU 时配额组，并支持多选用户批量分配。
          </p>
        </div>
      ) : (
        <div className="admin-groups-grid">
          {groups.map((group) => {
            const isEditing = editingId === group.id;
            const members = group.member_ids
              .map((uid) => usersById.get(uid))
              .filter((u): u is User => Boolean(u));
            return (
              <article key={group.id} className="admin-group-card">
                {isEditing ? (
                  <div className="admin-group-edit-form">
                    <label className="admin-group-field">
                      <span>组名称</span>
                      <input
                        type="text"
                        maxLength={64}
                        value={editName}
                        disabled={savingEdit}
                        onChange={(e) => setEditName(e.target.value)}
                      />
                    </label>
                    <label className="admin-group-field">
                      <span>月 GPU 时配额</span>
                      <input
                        type="number"
                        min={0}
                        max={1000000}
                        step={1}
                        value={editHours}
                        disabled={savingEdit}
                        onChange={(e) => setEditHours(e.target.value)}
                      />
                    </label>
                    <label className="admin-group-field">
                      <span>备注说明</span>
                      <input
                        type="text"
                        maxLength={256}
                        value={editDesc}
                        disabled={savingEdit}
                        onChange={(e) => setEditDesc(e.target.value)}
                      />
                    </label>
                    <div className="admin-group-card-actions">
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        disabled={savingEdit}
                        onClick={() => void handleSaveEdit(group.id)}
                      >
                        {savingEdit ? "保存中…" : "保存"}
                      </button>
                      <button
                        type="button"
                        className="btn btn-frosted btn-sm"
                        disabled={savingEdit}
                        onClick={() => setEditingId(null)}
                      >
                        取消
                      </button>
                    </div>
                  </div>
                ) : (
                  <>
                    <div className="admin-group-card-top">
                      <div>
                        <h3>{group.name}</h3>
                        {group.description && (
                          <p className="admin-group-desc">{group.description}</p>
                        )}
                      </div>
                      <span className="admin-group-quota-pill">
                        {group.monthly_gpu_hours} GPU时 / 月
                      </span>
                    </div>

                    <div className="admin-group-members-preview">
                      <span className="admin-group-member-count">
                        <Users size={14} aria-hidden="true" />
                        {group.member_count} 名成员
                      </span>
                      <div className="admin-group-member-chips">
                        {members.length === 0 ? (
                          <span className="admin-group-empty-chip">暂无成员</span>
                        ) : (
                          <>
                            {members.slice(0, 8).map((m) => (
                              <span key={m.id} className="admin-group-member-chip">
                                {m.real_name || m.display_name || m.username}
                              </span>
                            ))}
                            {members.length > 8 && (
                              <span className="admin-group-member-chip more">
                                +{members.length - 8}
                              </span>
                            )}
                          </>
                        )}
                      </div>
                    </div>

                    <div className="admin-group-card-actions">
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        onClick={() => openMemberManager(group)}
                      >
                        <UserPlus size={14} aria-hidden="true" />
                        多选管理成员
                      </button>
                      <button
                        type="button"
                        className="btn btn-frosted btn-sm"
                        onClick={() => startEdit(group)}
                      >
                        <Edit3 size={14} aria-hidden="true" />
                        编辑
                      </button>
                      <button
                        type="button"
                        className="btn btn-frosted btn-sm btn-danger"
                        disabled={deletingId === group.id}
                        onClick={() => handleDeleteGroup(group)}
                      >
                        <Trash2 size={14} aria-hidden="true" />
                        {deletingId === group.id ? "删除中…" : "删除"}
                      </button>
                    </div>
                  </>
                )}
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}
