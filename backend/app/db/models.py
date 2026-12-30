import datetime
from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, text
from sqlalchemy.orm import relationship
from backend.app.db.database import Base

class ProjectModel(Base):
    __tablename__ = "projects"
    project_id = Column(String(36), primary_key=True)
    owner_id = Column(String(100), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    workspace_path = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    __table_args__ = (UniqueConstraint("owner_id", "workspace_path", name="uq_project_owner_workspace"),)


class ConversationModel(Base):
    __tablename__ = "conversations"
    conversation_id = Column(String(36), primary_key=True)
    project_id = Column(String(36), ForeignKey("projects.project_id", ondelete="RESTRICT"), nullable=False, index=True)
    title = Column(String(200), nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)


class ConversationTaskModel(Base):
    """Additive link: existing task IDs, graph threads and evidence stay intact."""
    __tablename__ = "conversation_tasks"
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), primary_key=True)
    conversation_id = Column(String(36), ForeignKey("conversations.conversation_id", ondelete="RESTRICT"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)


class TaskModel(Base):
    __tablename__ = "tasks"

    task_id = Column(String(36), primary_key=True)
    user_request = Column(Text, nullable=False)
    status = Column(String(50), nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    current_step = Column(Integer, default=0, nullable=False)
    total_steps = Column(Integer, default=0, nullable=False)
    retry_count = Column(Integer, default=0, nullable=False)
    replan_count = Column(Integer, default=0, nullable=False)
    final_response = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    thread_id = Column(String(36), nullable=True)
    idempotency_key = Column(Text, nullable=True)
    task_metadata = Column(JSON, nullable=True)

    approvals = relationship("ApprovalModel", back_populates="task", cascade="all, delete-orphan")
    executions = relationship("ExecutionModel", back_populates="task", cascade="all, delete-orphan")
    events = relationship("EventModel", back_populates="task", cascade="all, delete-orphan")
    artifacts = relationship("ArtifactModel", back_populates="task", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_tasks_status", "status"),
        Index("ix_tasks_created_at", "created_at"),
        Index("ix_tasks_thread_id", "thread_id"),
        Index("uq_tasks_idempotency_key", "idempotency_key", unique=True),
    )

class ApprovalModel(Base):
    __tablename__ = "approvals"

    approval_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    step_id = Column(String(100), nullable=False)
    tool_name = Column(String(100), nullable=False)
    operation = Column(String(100), nullable=False)
    arguments_hash = Column(String(64), nullable=False)
    arguments_summary = Column(JSON, nullable=False)
    risk_level = Column(String(50), nullable=False)
    status = Column(String(50), nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    resolved_at = Column(DateTime, nullable=True)
    resolved_by = Column(String(100), nullable=True)
    resolution_reason = Column(Text, nullable=True)

    task = relationship("TaskModel", back_populates="approvals")

    __table_args__ = (
        Index("ix_approvals_task_id", "task_id"),
        Index("ix_approvals_status", "status"),
    )

class ExecutionModel(Base):
    __tablename__ = "executions"

    execution_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    step_id = Column(String(100), nullable=False)
    tool_name = Column(String(100), nullable=False)
    operation = Column(String(100), nullable=False)
    started_at = Column(DateTime, nullable=False)
    completed_at = Column(DateTime, nullable=True)
    duration_ms = Column(Integer, nullable=True)
    status = Column(String(50), nullable=False)
    risk_level = Column(String(50), nullable=True)
    output_summary = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    retry_number = Column(Integer, default=0, nullable=False)

    task = relationship("TaskModel", back_populates="executions")

    __table_args__ = (
        Index("ix_executions_task_id", "task_id"),
        Index("ix_executions_started_at", "started_at"),
    )

class EventModel(Base):
    __tablename__ = "events"

    event_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    timestamp = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    event_type = Column(String(50), nullable=False)
    step_id = Column(String(100), nullable=True)
    payload = Column(JSON, nullable=True)

    task = relationship("TaskModel", back_populates="events")

    __table_args__ = (
        Index("ix_events_task_id", "task_id"),
        Index("ix_events_timestamp", "timestamp"),
        Index("ix_events_event_type", "event_type"),
    )

class ArtifactModel(Base):
    __tablename__ = "artifacts"

    artifact_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    agent_id = Column(String(50), nullable=False)
    artifact_type = Column(String(50), nullable=False)
    content_hash = Column(String(64), nullable=False)
    content_json = Column(JSON, nullable=False)
    provenance = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    task = relationship("TaskModel", back_populates="artifacts")

    __table_args__ = (
        Index("ix_artifacts_task_id", "task_id"),
        Index("ix_artifacts_artifact_type", "artifact_type"),
        Index("ix_artifacts_content_hash", "content_hash"),
        Index("ix_artifacts_created_at", "created_at"),
    )

class AuditLogModel(Base):
    __tablename__ = "audit_logs"

    log_id = Column(String(36), primary_key=True)
    user_id = Column(String(100), nullable=True)
    user_role = Column(String(50), nullable=True)
    action = Column(String(100), nullable=False)
    target_entity = Column(String(100), nullable=True)
    target_id = Column(String(100), nullable=True)
    client_ip = Column(String(50), nullable=True)
    status = Column(String(50), nullable=False)  # SUCCESS, DENIED, FAILED
    details = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_audit_logs_action", "action"),
        Index("ix_audit_logs_user_id", "user_id"),
        Index("ix_audit_logs_created_at", "created_at"),
    )

class AgentPerformanceModel(Base):
    __tablename__ = "agent_performance"

    record_id = Column(String(36), primary_key=True)
    agent_type = Column(String(50), nullable=False)
    metrics = Column(JSON, nullable=False)
    updated_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_agent_performance_agent_type", "agent_type"),
        Index("ix_agent_performance_updated_at", "updated_at"),
    )

class TaskHistoryModel(Base):
    __tablename__ = "task_history"

    history_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    task_category = Column(String(100), nullable=False)
    strategy_used = Column(String(100), nullable=False)
    agents_involved = Column(JSON, nullable=True)
    success = Column(Integer, default=0, nullable=False)
    duration_seconds = Column(Integer, default=0, nullable=False)
    history_metadata = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_task_history_task_id", "task_id"),
        Index("ix_task_history_category", "task_category"),
    )

class TaskStrategyModel(Base):
    __tablename__ = "task_strategies"

    strategy_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    strategy = Column(String(100), nullable=False)
    strategy_metadata = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_task_strategies_task_id", "task_id"),
    )

class FailurePatternModel(Base):
    __tablename__ = "failure_patterns"

    pattern_id = Column(String(36), primary_key=True)
    category = Column(String(100), nullable=False)
    occurrence_count = Column(Integer, default=1, nullable=False)
    resolution = Column(Text, nullable=True)
    pattern_metadata = Column(JSON, nullable=True)
    updated_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_failure_patterns_category", "category"),
    )

class StrategyEvaluationModel(Base):
    __tablename__ = "strategy_evaluations"

    eval_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    strategy = Column(String(100), nullable=False)
    score = Column(Integer, default=0, nullable=False)
    eval_metadata = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_strategy_evaluations_task_id", "task_id"),
    )

class PlanEvaluationModel(Base):
    __tablename__ = "plan_evaluations"

    eval_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    score = Column(Integer, default=0, nullable=False)
    plan_metadata = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_plan_evaluations_task_id", "task_id"),
    )

class RoutingDecisionModel(Base):
    __tablename__ = "routing_decisions"

    decision_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    task_category = Column(String(100), nullable=False)
    provider = Column(String(50), nullable=False)
    model = Column(String(100), nullable=False)
    reason = Column(Text, nullable=False)
    confidence = Column(Float, default=0.0, nullable=False)
    estimated_cost = Column(Float, default=0.0, nullable=False)
    estimated_latency_ms = Column(Float, default=0.0, nullable=False)
    routing_metadata = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_routing_decisions_task_id", "task_id"),
        Index("ix_routing_decisions_created_at", "created_at"),
    )

class ExecutionEvaluationModel(Base):
    __tablename__ = "execution_evaluations"

    evaluation_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    success = Column(Boolean, default=False, nullable=False)
    quality_score = Column(Float, default=0.0, nullable=False)
    efficiency_score = Column(Float, default=0.0, nullable=False)
    safety_score = Column(Float, default=0.0, nullable=False)
    coordination_score = Column(Float, default=0.0, nullable=False)
    recommendations = Column(JSON, nullable=True)
    evaluation_metadata = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_execution_evaluations_task_id", "task_id"),
        Index("ix_execution_evaluations_created_at", "created_at"),
    )

class LearningExperienceModel(Base):
    __tablename__ = "learning_experiences"

    experience_id = Column(String(36), primary_key=True)
    task_id = Column(String(36), nullable=False)
    parent_task_id = Column(String(36), nullable=True)
    task_type = Column(String(100), nullable=False)
    task_description_hash = Column(String(64), nullable=False)
    task_complexity = Column(String(50), nullable=False)
    project_type = Column(String(100), nullable=False)
    framework = Column(String(100), nullable=True)
    selected_strategy = Column(String(100), nullable=False)
    selected_model = Column(String(100), nullable=True)
    selected_agents = Column(JSON, nullable=False)
    decomposition_summary = Column(JSON, nullable=False)
    plan_score = Column(Float, default=0.0, nullable=False)
    resource_budget = Column(JSON, nullable=False)
    execution_duration = Column(Float, default=0.0, nullable=False)
    tool_call_count = Column(Integer, default=0, nullable=False)
    token_usage = Column(Integer, default=0, nullable=False)
    success = Column(Boolean, default=False, nullable=False)
    failure_type = Column(String(100), nullable=True)
    failure_pattern = Column(String(100), nullable=True)
    regression_detected = Column(Boolean, default=False, nullable=False)
    approval_required = Column(Boolean, default=False, nullable=False)
    approval_outcome = Column(String(50), nullable=True)
    security_events = Column(JSON, nullable=False)
    evaluation_score = Column(Float, default=0.0, nullable=False)
    final_outcome = Column(Text, nullable=False)
    task_summary = Column(Text, nullable=True)
    evidence_ids = Column(JSON, nullable=False)
    learning_metadata = Column(JSON, nullable=False)
    timestamp = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    __table_args__ = (
        Index("ix_learning_experiences_task_id", "task_id"),
        Index("ix_learning_experiences_parent_task_id", "parent_task_id"),
        Index("ix_learning_experiences_task_type", "task_type"),
        Index("ix_learning_experiences_task_complexity", "task_complexity"),
        Index("ix_learning_experiences_selected_strategy", "selected_strategy"),
        Index("ix_learning_experiences_success", "success"),
        Index("ix_learning_experiences_failure_pattern", "failure_pattern"),
        Index("ix_learning_experiences_timestamp", "timestamp"),
        Index("ix_learning_experiences_task_description_hash", "task_description_hash"),
    )


class WorkerModel(Base):
    __tablename__ = "workers"

    worker_id = Column(String(64), primary_key=True)
    hostname = Column(String(255), nullable=False)
    process_id = Column(Integer, nullable=False)
    capabilities = Column(JSON, default=list, nullable=False)
    active_tasks = Column(Integer, default=0, nullable=False)
    max_tasks = Column(Integer, default=2, nullable=False)
    status = Column(String(50), default="STARTING", nullable=False)  # STARTING, READY, BUSY, DRAINING, UNHEALTHY, OFFLINE
    last_heartbeat = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    started_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    worker_metadata = Column(JSON, default=dict, nullable=False)

    leases = relationship("TaskLeaseModel", back_populates="worker", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_workers_status", "status"),
        Index("ix_workers_last_heartbeat", "last_heartbeat"),
    )


class TaskLeaseModel(Base):
    __tablename__ = "task_leases"

    lease_id = Column(String(64), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False)
    worker_id = Column(String(64), ForeignKey("workers.worker_id", ondelete="CASCADE"), nullable=False)
    fencing_token = Column(Integer, default=1, nullable=False)
    lease_started_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    lease_expires_at = Column(DateTime, nullable=False)
    last_renewed_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    status = Column(String(50), default="ACTIVE", nullable=False)  # ACTIVE, EXPIRED, RELEASED, REVOKED
    renew_count = Column(Integer, default=0, nullable=False)

    worker = relationship("WorkerModel", back_populates="leases")
    task = relationship("TaskModel")

    __table_args__ = (
        Index("ix_task_leases_task_id", "task_id"),
        Index("ix_task_leases_worker_id", "worker_id"),
        Index("ix_task_leases_status", "status"),
        Index("ix_task_leases_expires", "lease_expires_at"),
        Index(
            "uq_task_leases_one_active_per_task",
            "task_id",
            unique=True,
            sqlite_where=text("status = 'ACTIVE'"),
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        Index(
            "uq_task_leases_task_fencing_token",
            "task_id",
            "fencing_token",
            unique=True,
        ),
    )


class QueueEntryModel(Base):
    __tablename__ = "task_queue"

    queue_id = Column(String(64), primary_key=True)
    task_id = Column(String(36), ForeignKey("tasks.task_id", ondelete="CASCADE"), unique=True, nullable=False)
    priority = Column(Integer, default=2, nullable=False)  # 0=CRITICAL, 1=HIGH, 2=NORMAL, 3=LOW
    status = Column(String(50), default="QUEUED", nullable=False)  # QUEUED, DISPATCHED, RUNNING, PAUSED, CANCELLING, CANCELLED, RECOVERY_REQUIRED, FAILED, COMPLETED
    required_capabilities = Column(JSON, default=list, nullable=False)
    assigned_worker_id = Column(String(64), ForeignKey("workers.worker_id", ondelete="SET NULL"), nullable=True)
    current_fencing_token = Column(Integer, default=0, nullable=False)
    enqueued_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    dispatched_at = Column(DateTime, nullable=True)
    retry_count = Column(Integer, default=0, nullable=False)
    retry_limit = Column(Integer, default=3, nullable=False)
    idempotency_key = Column(String(64), nullable=True)
    queue_metadata = Column(JSON, default=dict, nullable=False)

    task = relationship("TaskModel")
    assigned_worker = relationship("WorkerModel")

    __table_args__ = (
        Index("ix_task_queue_status", "status"),
        Index("ix_task_queue_priority", "priority"),
        Index("ix_task_queue_enqueued_at", "enqueued_at"),
        Index("ix_task_queue_idempotency", "idempotency_key"),
    )



class WorkspacePreferenceModel(Base):
    __tablename__ = "workspace_preferences"
    key = Column(String(80), primary_key=True)
    value = Column(JSON, nullable=False)
