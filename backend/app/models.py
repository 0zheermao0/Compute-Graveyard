"""Pydantic 请求/响应模型"""
from datetime import datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


class UserBase(BaseModel):
    username: str
    display_name: Optional[str] = None


class UserCreate(UserBase):
    password: str


class UserRegister(BaseModel):
    """用户自助注册"""
    username: str  # 名字全拼
    password: str
    real_name: str  # 实名
    contact_type: str  # phone | wechat
    contact_value: str  # 手机号或微信号


class UserProfileUpdate(BaseModel):
    """用户修改个人信息"""
    display_name: Optional[str] = None
    real_name: Optional[str] = None
    contact_type: Optional[str] = None  # phone | wechat
    contact_value: Optional[str] = None


class UserPasswordChange(BaseModel):
    """用户修改密码"""
    old_password: str
    new_password: str


class UserResponse(UserBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: str
    real_name: Optional[str] = None
    contact_type: Optional[str] = None
    contact_value: Optional[str] = None
    approved: Optional[bool] = None
    created_at: datetime



class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse


class GPUInfo(BaseModel):
    index: int
    name: str
    memory_used_mb: Optional[int] = None
    memory_total_mb: Optional[int] = None
    memory_percent: Optional[float] = None
    temperature: Optional[int] = None
    utilization: Optional[int] = None


class SystemLoad(BaseModel):
    cpu_percent: float
    memory_used_gb: float
    memory_total_gb: float
    memory_percent: float
    disk_free_gb: float
    disk_total_gb: float


class ContainerOccupancy(BaseModel):
    gpu_index: int  # -1 表示 CPU 容器
    container_name: str
    username: str
    origin: Optional[str] = None
    display_name: str
    real_name: Optional[str] = None
    contact_type: Optional[str] = None
    contact_value: Optional[str] = None
    created_at: Optional[datetime] = None
    duration_hours: Optional[float] = None  # 已使用时长（小时）
    expires_at: datetime
    ssh_port: Optional[int] = None


class RunningContainerContact(BaseModel):
    """运行中容器及占用者联系方式，便于他人联系"""
    container_name: str
    username: str
    display_name: str
    real_name: Optional[str] = None
    contact_type: Optional[str] = None
    contact_value: Optional[str] = None
    gpu_ids: str  # 空为 CPU
    created_at: Optional[datetime] = None
    duration_hours: Optional[float] = None
    expires_at: datetime
    ssh_port: Optional[int] = None


class UsageRankItem(BaseModel):
    rank: int
    username: str
    real_name: Optional[str] = None
    total_hours: float


class DiskRankItem(BaseModel):
    rank: int
    username: str
    real_name: Optional[str] = None
    usage_bytes: int


class GPUUtilRankItem(BaseModel):
    rank: int
    username: str
    real_name: Optional[str] = None
    estimated_percent: float


class ReminderRankItem(BaseModel):
    username: str
    real_name: str
    unread_count: int


class GPUSharingStatus(BaseModel):
    """单卡共用占用情况（用于申请页展示全部 GPU）"""
    gpu_index: int
    occupant_count: int  # 当前该卡上不同用户数（运行中容器）
    max_sharing: int  # 管理员配置的单卡最多共用人数上限
    selectable: bool  # 是否仍可选择（未满员）
    external_occupied: bool = False
    unknown_occupant_count: int = 0
    external_container_names: List[str] = Field(default_factory=list)
    worker_shareable: bool = False
    mode: Literal["preemptive_ssh", "queued_batch"] = "preemptive_ssh"
    draining: bool = False
    drain_reason: Optional[str] = None
    active_batch_job_id: Optional[int] = None
    active_batch_job_uid: Optional[str] = None
    active_batch_job_name: Optional[str] = None
    active_batch_username: Optional[str] = None
    queued_batch_count: int = 0


class DashboardNode(BaseModel):
    node_id: str
    node_name: str
    online: bool
    schedulable: bool
    public_host: Optional[str] = None
    is_local: bool = False
    gpus: List[GPUInfo] = Field(default_factory=list)
    system_load: Optional[SystemLoad] = None
    container_count: int = 0
    occupancies: List[ContainerOccupancy] = Field(default_factory=list)
    gpu_sharing: List[GPUSharingStatus] = Field(default_factory=list)
    queued_batch_gpu_count: int = 0
    batch_queue_length: int = 0
    batch_running_count: int = 0
    error: Optional[str] = None


class AvailableNode(BaseModel):
    """可调度在线节点；gpus 仅包含未占用的 GPU，负载不代表 CPU 配额。"""
    node_id: str
    node_name: str
    gpus: List[GPUInfo] = Field(default_factory=list)
    system_load: Optional[SystemLoad] = None


class DashboardResponse(BaseModel):
    gpus: List[GPUInfo]
    system_load: SystemLoad
    occupancies: List[ContainerOccupancy]
    all_containers: List[RunningContainerContact]
    weekly_ranking: List[UsageRankItem]
    monthly_ranking: List[UsageRankItem]
    disk_ranking: List[DiskRankItem] = Field(default_factory=list)
    weekly_gpu_ranking: List[GPUUtilRankItem] = Field(default_factory=list)
    monthly_gpu_ranking: List[GPUUtilRankItem] = Field(default_factory=list)
    reminder_ranking: List[ReminderRankItem] = Field(default_factory=list)
    gpu_sharing: List[GPUSharingStatus] = Field(default_factory=list)
    max_gpu_sharing_users: int = 4  # 与 gpu_sharing 中 max_sharing 一致，便于前端单独展示
    nodes: List[DashboardNode] = Field(default_factory=list)


class ContainerApplyRequest(BaseModel):
    cpu_only: bool = False  # True 为纯 CPU 容器
    gpu_ids: Optional[List[int]] = None  # GPU 时选中的 ID，如 [0,1]
    lease_days: int = 3
    placement_mode: Literal["local", "specific", "auto"] = "local"
    node_id: Optional[str] = None
    target_container_id: Optional[int] = None
    mem_limit_gb: Optional[int] = None

    @field_validator("gpu_ids")
    @classmethod
    def validate_gpu_ids(cls, value):
        if value is None:
            return value
        if any(not isinstance(gpu_id, int) or isinstance(gpu_id, bool) or gpu_id < 0 for gpu_id in value):
            raise ValueError("GPU ID 必须是非负整数")
        if len(value) != len(set(value)):
            raise ValueError("GPU ID 不能重复")
        return value

    @field_validator("mem_limit_gb", mode="before")
    @classmethod
    def validate_mem_limit_gb(cls, value):
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("容器内存上限必须是大于等于 1 的整数（GB）")
        return value


class ShareApproverInfo(BaseModel):
    user_id: int
    username: str
    approved: bool
    approved_at: Optional[datetime] = None


class ContainerResponse(BaseModel):
    id: int
    name: str
    container_id: Optional[str]
    gpu_ids: str  # 空表示纯 CPU
    mem_limit_gb: Optional[int] = None
    ssh_port: int  # 待审批时尚未分配时为 0
    ssh_password: Optional[str] = None
    extra_ports: Optional[dict] = None  # {容器端口: 宿主机端口}，如 {"8888":30123,"6006":30124}
    status: str
    expires_at: datetime
    owner_username: str
    created_at: datetime
    stop_reason: Optional[str] = None
    node_id: Optional[str] = None
    node_name: Optional[str] = None
    access_host: Optional[str] = None
    service_scheme: Optional[str] = None
    ssh_host: Optional[str] = None
    ssh_url: Optional[str] = None
    service_urls: Optional[dict] = None
    # 以下为 GPU 共用审批（仅 pending_share_approval 时有意义）
    share_approvers: Optional[List[ShareApproverInfo]] = None
    pending_lease_days: Optional[int] = None
    target_container_id: Optional[int] = None


class ContainerApplyResult(BaseModel):
    """申请接口返回：立即创建成功或进入待审批"""
    container: ContainerResponse
    pending_share_approval: bool = False
    message: Optional[str] = None


class LeaseRenewRequest(BaseModel):
    lease_days: int = 3


class NotifyRequest(BaseModel):
    webhook_url: Optional[str] = None
    notify_12h: bool = True
    notify_2h: bool = True


class NotificationItem(BaseModel):
    id: str
    type: str
    title: str
    message: str
    created_at: datetime
    container_id: Optional[int] = None
    container_name: Optional[str] = None
    batch_job_id: Optional[int] = None
    gpu_ids: Optional[str] = None
    read_at: Optional[datetime] = None


class NotificationListResponse(BaseModel):
    unread_count: int
    items: List[NotificationItem]


class GpuModeUpdateRequest(BaseModel):
    mode: Literal["preemptive_ssh", "queued_batch"]


class BatchJobCreateRequest(BaseModel):
    name: str
    placement_mode: Literal["auto", "local", "specific"] = "auto"
    node_id: Optional[str] = None
    gpu_count: int = Field(default=1, ge=1)
    image: Optional[str] = None
    conda_env: Optional[str] = None
    setup_commands: Optional[str] = None
    script_mode: Literal["inline", "workspace_path"] = "inline"
    script_path: Optional[str] = None
    inline_script: Optional[str] = None
    working_dir: str = ""
    env_vars: dict[str, str] = Field(default_factory=dict)
    output_dir: Optional[str] = None
    extract_paths: List[str] = Field(default_factory=list)
    timeout_hours: Optional[float] = None


class BatchJobResponse(BaseModel):
    id: int
    job_uid: str
    name: str
    user_id: int
    username: str
    placement_mode: str
    requested_node_id: Optional[str] = None
    assigned_node_id: Optional[str] = None
    assigned_node_name: Optional[str] = None
    gpu_count: int
    assigned_gpu_ids: str = ""
    mem_limit_gb: int
    image: str
    conda_env: Optional[str] = None
    setup_commands: Optional[str] = None
    script_mode: str
    script_path: Optional[str] = None
    inline_script: Optional[str] = None
    working_dir: str = ""
    env_vars: dict[str, str] = Field(default_factory=dict)
    output_dir: str
    extract_paths: List[str] = Field(default_factory=list)
    timeout_seconds: int
    status: str
    container_id: Optional[str] = None
    container_name: Optional[str] = None
    container_cleaned: bool = False
    exit_code: Optional[int] = None
    oom_killed: bool = False
    error_message: Optional[str] = None
    result_summary: Optional[dict] = None
    queue_position: Optional[int] = None
    can_open_in_workspace: bool = False
    created_at: datetime
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    cancel_requested_at: Optional[datetime] = None
    cancelled_by: Optional[str] = None

