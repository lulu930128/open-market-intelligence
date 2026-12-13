from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Table,
    Time,
    UniqueConstraint,
    column,
    desc,
    text,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.schema import conv


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class AppSetting(Base):
    __tablename__ = "app_setting"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    setting_key: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    value_json: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(80), default="user", index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class FixedResearchSession(Base):
    __tablename__ = "tw_fixed_research_session"

    basis: Mapped[date] = mapped_column(Date, primary_key=True)
    policy_json: Mapped[str] = mapped_column(Text)
    policy_revision: Mapped[str] = mapped_column(String(64))
    roster_revision: Mapped[str] = mapped_column(String(64))
    enabled_json: Mapped[str] = mapped_column(Text)


class FixedResearchResult(Base):
    __tablename__ = "tw_fixed_research_result"
    __table_args__ = (Index("ix_tw_fixed_due", "next_check", "basis", "stock_id"),
                      Index("ix_tw_fixed_symbol_basis", "stock_id", "basis"))

    basis: Mapped[date] = mapped_column(ForeignKey("tw_fixed_research_session.basis"), primary_key=True)
    stock_id: Mapped[str] = mapped_column(String(8), primary_key=True)
    position: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_check: Mapped[datetime | None] = mapped_column(DateTime)
    summary_json: Mapped[str | None] = mapped_column(Text)
    result_json: Mapped[str | None] = mapped_column(Text)


class USFixedResearchSession(Base):
    __tablename__ = "us_fixed_research_session"

    basis: Mapped[date] = mapped_column(Date, primary_key=True)
    policy_json: Mapped[str] = mapped_column(Text)
    policy_revision: Mapped[str] = mapped_column(String(64))
    roster_revision: Mapped[str] = mapped_column(String(64))
    enabled_json: Mapped[str] = mapped_column(Text)


class USFixedResearchResult(Base):
    __tablename__ = "us_fixed_research_result"
    __table_args__ = (Index("ix_us_fixed_due", "status", "next_check", "basis", "stock_id"),
                      Index("ix_us_fixed_symbol_basis", "stock_id", "basis"))

    basis: Mapped[date] = mapped_column(ForeignKey("us_fixed_research_session.basis"), primary_key=True)
    stock_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    position: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_check: Mapped[datetime | None] = mapped_column(DateTime)
    summary_json: Mapped[str | None] = mapped_column(Text)
    result_json: Mapped[str | None] = mapped_column(Text)


class SourceRegistry(Base):
    __tablename__ = "source_registry"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    source_type: Mapped[str] = mapped_column(String(50), index=True)
    category: Mapped[str] = mapped_column(String(80), index=True)

    endpoint_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    fetch_interval_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)

    parser_type: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    auth_type: Mapped[str] = mapped_column(String(50), default="none")
    reliability_level: Mapped[str] = mapped_column(String(50), default="unknown")

    last_success_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    fetch_logs: Mapped[list["FetchLog"]] = relationship(
        back_populates="source",
        cascade="all, delete-orphan",
    )

    raw_results: Mapped[list["RawFetchResult"]] = relationship(
        back_populates="source",
        cascade="all, delete-orphan",
    )


class FetchLog(Base):
    __tablename__ = "fetch_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=True,
        index=True,
    )

    job_name: Mapped[str] = mapped_column(String(120), index=True)
    status: Mapped[str] = mapped_column(String(50), index=True)

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    source: Mapped[Optional["SourceRegistry"]] = relationship(back_populates="fetch_logs")


class RawFetchResult(Base):
    __tablename__ = "raw_fetch_result"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    fetch_log_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("fetch_log.id"),
        nullable=True,
        index=True,
    )

    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    method: Mapped[str] = mapped_column(String(20), default="GET")

    status_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    content_type: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)

    content_hash: Mapped[Optional[str]] = mapped_column(String(128), index=True, nullable=True)

    raw_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    raw_file_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    parser_version: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    source: Mapped["SourceRegistry"] = relationship(back_populates="raw_results")


_US_EOD_OBLIGATION = text("job_type = 'us.intraday_eod_obligation'")
_TW_ACTIVE_DEMAND = text(
    "job_type = 'tw.bootstrap_intraday_base_1m' "
    "AND substr(target, 1, 10) = 'tw-demand:' "
    "AND status IN ('queued', 'running')"
)


class JobRun(Base):
    __tablename__ = "job_run"
    __table_args__ = (
        Index("ix_job_run_type_target_id", "job_type", "target", "id"),
        Index("ix_job_run_type_status_id", "job_type", "status", "id"),
        Index("ix_job_run_type_created", "job_type", "created_at"),
        Index(
            "uq_job_run_us_eod_obligation", "job_type", "target", unique=True,
            sqlite_where=_US_EOD_OBLIGATION,
            postgresql_where=_US_EOD_OBLIGATION,
        ).ddl_if(dialect=("sqlite", "postgresql")),
        Index(
            "uq_job_run_tw_intraday_active_demand",
            "job_type", "target", unique=True,
            sqlite_where=_TW_ACTIVE_DEMAND,
            postgresql_where=_TW_ACTIVE_DEMAND,
        ).ddl_if(dialect=("sqlite", "postgresql")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    job_type: Mapped[str] = mapped_column(String(100), index=True)
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    target: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)

    progress_current: Mapped[int] = mapped_column(Integer, default=0)
    progress_total: Mapped[int] = mapped_column(Integer, default=1)

    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    request_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanIntradaySchedulerState(Base):
    """Durable scheduler checkpoints; never acquisition jobs."""

    __tablename__ = "tw_intraday_scheduler_state"
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    revision: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class TaiwanIntradayRepairItem(Base):
    """One coverage obligation; normal ingestion hands this same row to recovery."""

    __tablename__ = "tw_intraday_repair_item"
    __table_args__ = (
        CheckConstraint("status IN ('pending','active','complete','unfillable','not_applicable')",
                        name="ck_tw_intraday_repair_status"),
        Index("ix_tw_intraday_repair_due", "trade_date", "status", "next_check_at"),
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    stock_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    status: Mapped[str] = mapped_column(String(24), default="pending")
    acquisition_lane: Mapped[str] = mapped_column(String(16), default="repair", server_default="repair")
    scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    normal_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_reason: Mapped[str | None] = mapped_column(String(160), nullable=True)
    coverage_json: Mapped[str] = mapped_column(Text, default="{}")
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DispatchRecipientGroup(Base):
    __tablename__ = "dispatch_recipient_group"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    emails_json: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    deliveries: Mapped[list["DispatchDelivery"]] = relationship(
        back_populates="recipient_group",
    )
    schedules: Mapped[list["DispatchSchedule"]] = relationship(
        back_populates="recipient_group",
    )


class DispatchDelivery(Base):
    __tablename__ = "dispatch_delivery"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    job_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_run.id"),
        nullable=True,
        index=True,
    )
    recipient_group_id: Mapped[int | None] = mapped_column(
        ForeignKey("dispatch_recipient_group.id"),
        nullable=True,
        index=True,
    )

    template_key: Mapped[str] = mapped_column(String(80), index=True)
    scope_type: Mapped[str] = mapped_column(String(50), index=True)
    scope_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    subject: Mapped[str] = mapped_column(String(240))
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    recipient_count: Mapped[int] = mapped_column(Integer, default=0)
    recipients_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    preview_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    message_id: Mapped[str | None] = mapped_column(
        String(240),
        nullable=True,
        unique=True,
        index=True,
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    recipient_group: Mapped[DispatchRecipientGroup | None] = relationship(
        back_populates="deliveries",
    )


class DispatchSchedule(Base):
    __tablename__ = "dispatch_schedule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    recipient_group_id: Mapped[int | None] = mapped_column(
        ForeignKey("dispatch_recipient_group.id"),
        nullable=True,
        index=True,
    )

    name: Mapped[str] = mapped_column(String(120), index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    send_time: Mapped[str] = mapped_column(String(5), index=True)
    day_of_week: Mapped[str] = mapped_column(String(80), default="mon-fri", index=True)
    timezone: Mapped[str] = mapped_column(String(80), default="Asia/Taipei", index=True)

    template_key: Mapped[str] = mapped_column(String(80), index=True)
    scope_type: Mapped[str] = mapped_column(String(50), index=True)
    scope_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    request_json: Mapped[str] = mapped_column(Text)

    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    calendar_mode: Mapped[str] = mapped_column(
        String(30),
        default="weekdays",
        index=True,
    )
    catchup_mode: Mapped[str] = mapped_column(
        String(30),
        default="latest_only",
        index=True,
    )
    misfire_policy: Mapped[str] = mapped_column(
        String(20),
        default="catch_up",
        index=True,
    )
    misfire_grace_minutes: Mapped[int] = mapped_column(Integer, default=15)
    max_retries: Mapped[int] = mapped_column(Integer, default=2)
    retry_interval_seconds: Mapped[int] = mapped_column(Integer, default=300)
    readiness_profile: Mapped[str] = mapped_column(
        String(40),
        default="generic",
        index=True,
    )
    readiness_policy: Mapped[str] = mapped_column(
        String(30),
        default="immediate",
        index=True,
    )
    readiness_deadline_minutes: Mapped[int] = mapped_column(Integer, default=60)
    readiness_retry_interval_seconds: Mapped[int] = mapped_column(Integer, default=300)

    last_queued_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_skipped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_status: Mapped[str] = mapped_column(
        String(30),
        default="never_run",
        index=True,
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )

    last_run_key: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_delivery_id: Mapped[int | None] = mapped_column(
        ForeignKey("dispatch_delivery.id"),
        nullable=True,
        index=True,
    )
    last_job_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_run.id"),
        nullable=True,
        index=True,
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    recipient_group: Mapped[DispatchRecipientGroup | None] = relationship(
        back_populates="schedules",
    )
    runs: Mapped[list["DispatchScheduleRun"]] = relationship(
        back_populates="schedule",
    )


class DispatchScheduleRun(Base):
    __tablename__ = "dispatch_schedule_run"
    __table_args__ = (
        UniqueConstraint(
            "schedule_id",
            "scheduled_slot_key",
            name="uq_dispatch_schedule_run_scheduled_slot",
        ),
        Index(
            "ix_dispatch_schedule_run_action_due",
            "status",
            "next_action_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    run_token: Mapped[str] = mapped_column(
        String(36),
        unique=True,
        index=True,
    )
    schedule_id: Mapped[int] = mapped_column(
        ForeignKey("dispatch_schedule.id"),
        nullable=False,
        index=True,
    )
    retry_of_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("dispatch_schedule_run.id"),
        nullable=True,
        index=True,
    )
    trigger_type: Mapped[str] = mapped_column(
        String(20),
        default="scheduled",
        index=True,
    )
    scheduled_for: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    scheduled_slot_key: Mapped[str | None] = mapped_column(
        String(80),
        nullable=True,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(30),
        default="claimed",
        index=True,
    )
    schedule_snapshot_json: Mapped[str] = mapped_column(Text)
    readiness_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    readiness_check_count: Mapped[int] = mapped_column(Integer, default=0)
    delivery_attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    max_delivery_attempts: Mapped[int] = mapped_column(Integer, default=1)
    next_action_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    retryable: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    error_code: Mapped[str | None] = mapped_column(
        String(80),
        nullable=True,
        index=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivery_id: Mapped[int | None] = mapped_column(
        ForeignKey("dispatch_delivery.id"),
        nullable=True,
        unique=True,
        index=True,
    )
    job_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_run.id"),
        nullable=True,
        index=True,
    )
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    queued_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    sending_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    skipped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )

    schedule: Mapped[DispatchSchedule] = relationship(back_populates="runs")
    delivery: Mapped[DispatchDelivery | None] = relationship()
    job_run: Mapped[JobRun | None] = relationship()


class AiMemory(Base):
    __tablename__ = "ai_memory"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    memory_type: Mapped[str] = mapped_column(String(50), index=True)
    scope_type: Mapped[str] = mapped_column(String(50), default="global", index=True)
    scope_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    title: Mapped[str] = mapped_column(String(200), index=True)
    content: Mapped[str] = mapped_column(Text)

    tags_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    importance: Mapped[int] = mapped_column(Integer, default=50, index=True)
    status: Mapped[str] = mapped_column(String(30), default="active", index=True)
    source: Mapped[str] = mapped_column(String(80), default="user")
    created_by: Mapped[str | None] = mapped_column(String(120), nullable=True)

    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class AiReport(Base):
    __tablename__ = "ai_report"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    report_type: Mapped[str] = mapped_column(String(80), index=True)
    scope_type: Mapped[str] = mapped_column(String(50), index=True)
    scope_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    strategy_profile: Mapped[str] = mapped_column(String(80), default="balanced", index=True)
    title: Mapped[str | None] = mapped_column(String(240), nullable=True)
    as_of: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    status: Mapped[str] = mapped_column(String(30), default="success", index=True)
    model_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    job_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_run.id"),
        nullable=True,
        index=True,
    )

    summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    missing_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    warnings_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_refs_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    memory_refs_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    tool_calls: Mapped[list["AiToolCall"]] = relationship(
        back_populates="report",
        cascade="all, delete-orphan",
    )


class AiToolCall(Base):
    __tablename__ = "ai_tool_call"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    report_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_report.id"),
        nullable=True,
        index=True,
    )

    tool_name: Mapped[str] = mapped_column(String(140), index=True)
    status: Mapped[str] = mapped_column(String(30), default="success", index=True)
    source: Mapped[str] = mapped_column(String(80), default="backend")

    arguments_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    report: Mapped[AiReport | None] = relationship(back_populates="tool_calls")


class DataQualityCheck(Base):
    __tablename__ = "data_quality_check"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    fetch_log_id: Mapped[int | None] = mapped_column(
        ForeignKey("fetch_log.id"),
        nullable=True,
        index=True,
    )

    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )

    status: Mapped[str] = mapped_column(String(30), index=True)
    check_name: Mapped[str] = mapped_column(String(120), index=True)

    message: Mapped[str] = mapped_column(Text)
    row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    is_duplicate: Mapped[bool] = mapped_column(Boolean, default=False)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ProviderEvent(Base):
    __tablename__ = "provider_event"

    __table_args__ = (
        Index(
            "ix_provider_event_market_resource_target_time",
            "market",
            "resource",
            "target",
            "event_time",
            "id",
        ),
        Index(
            "ix_provider_event_market_resource_provider_target_time",
            "market",
            "resource",
            "provider",
            "target",
            "event_time",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    market: Mapped[str] = mapped_column(String(20), index=True)
    provider: Mapped[str] = mapped_column(String(80), default="unknown", index=True)
    resource: Mapped[str] = mapped_column(String(120), index=True)
    target: Mapped[str] = mapped_column(String(160), default="all", index=True)

    status: Mapped[str] = mapped_column(String(40), index=True)
    severity: Mapped[str] = mapped_column(String(30), default="info", index=True)
    event_type: Mapped[str] = mapped_column(String(60), default="fetch", index=True)

    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    http_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    rate_limited: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    retry_after_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    job_run_id: Mapped[int | None] = mapped_column(ForeignKey("job_run.id"), nullable=True, index=True)
    fetch_log_id: Mapped[int | None] = mapped_column(ForeignKey("fetch_log.id"), nullable=True, index=True)
    raw_result_id: Mapped[int | None] = mapped_column(ForeignKey("raw_fetch_result.id"), nullable=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SourceHealthSnapshot(Base):
    __tablename__ = "source_health_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "market",
            "resource",
            "target",
            "provider",
            name="uq_source_health_market_resource_target_provider",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    market: Mapped[str] = mapped_column(String(20), index=True)
    resource: Mapped[str] = mapped_column(String(120), index=True)
    target: Mapped[str] = mapped_column(String(160), default="all", index=True)
    provider: Mapped[str] = mapped_column(String(80), default="all", index=True)

    status: Mapped[str] = mapped_column(String(40), index=True)
    ok: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    required: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    data_quality: Mapped[str] = mapped_column(String(60), default="unknown", index=True)

    latest_data_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    latest_data_key: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    latest_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    expected_data_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    freshness_lag_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    release_status: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    latest_event_id: Mapped[int | None] = mapped_column(ForeignKey("provider_event.id"), nullable=True, index=True)
    latest_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    latest_event_status: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    latest_event_severity: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)
    latest_event_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    recent_event_count: Mapped[int] = mapped_column(Integer, default=0)
    recent_error_count: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_error_count: Mapped[int] = mapped_column(Integer, default=0)

    snapshot_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class MarketDatasetCoverageCheckpoint(Base):
    __tablename__ = "market_dataset_coverage_checkpoint"

    __table_args__ = (
        UniqueConstraint(
            "dataset_id",
            "scope_key",
            "expected_trade_date",
            "universe_hash",
            name="uq_market_dataset_coverage_identity",
        ),
        CheckConstraint(
            "universe_count >= 0 AND current_count >= 0 AND partial_count >= 0 "
            "AND stale_count >= 0 AND missing_count >= 0",
            name="ck_market_dataset_coverage_non_negative",
        ),
        CheckConstraint(
            "current_count + partial_count + stale_count + missing_count = universe_count",
            name="ck_market_dataset_coverage_partition",
        ),
        Index(
            "ix_market_dataset_coverage_latest",
            "market",
            "dataset_id",
            "scope_key",
            "expected_trade_date",
            "checked_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    checkpoint_version: Mapped[str] = mapped_column(
        String(64),
        default="omi.market.eod_coverage.v1",
    )
    dataset_id: Mapped[str] = mapped_column(String(128), index=True)
    market: Mapped[str] = mapped_column(String(16), index=True)
    scope_kind: Mapped[str] = mapped_column(String(64), index=True)
    scope_key: Mapped[str] = mapped_column(String(128), index=True)
    expected_trade_date: Mapped[date] = mapped_column(Date, index=True)
    latest_data_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    universe_source: Mapped[str] = mapped_column(String(128))
    universe_hash: Mapped[str] = mapped_column(String(64), index=True)
    universe_count: Mapped[int] = mapped_column(Integer, default=0)
    current_count: Mapped[int] = mapped_column(Integer, default=0)
    partial_count: Mapped[int] = mapped_column(Integer, default=0)
    stale_count: Mapped[int] = mapped_column(Integer, default=0)
    missing_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), index=True)

    repair_status: Mapped[str] = mapped_column(String(32), default="idle", index=True)
    repair_provider: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    cursor_symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempted_count: Mapped[int] = mapped_column(Integer, default=0)
    succeeded_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_error_count: Mapped[int] = mapped_column(Integer, default=0)
    last_job_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_run.id"),
        nullable=True,
        index=True,
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_success_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class MarketRefreshPriority(Base):
    """Expiring foreground demand; market evidence remains in canonical tables."""

    __tablename__ = "market_refresh_priority"
    __table_args__ = (
        UniqueConstraint("market", "venue", "symbol", name="uq_market_refresh_priority_identity"),
        Index("ix_market_refresh_priority_expiry", "market", "expires_at"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(8), nullable=False)
    venue: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MarketDailyPrice(Base):
    __tablename__ = "market_daily_price"

    __table_args__ = (
        Index("ix_market_daily_stock_date_read", "stock_id", "trade_date"),
        UniqueConstraint(
            "source_id",
            "stock_id",
            "trade_date",
            name="uq_market_daily_source_stock_date",
        ),
        Index(
            "uq_market_daily_tw_canonical_candidate",
            "source_id",
            "canonical_market",
            "venue",
            "instrument_type",
            "stock_id",
            "trade_date",
            unique=True,
            sqlite_where=text("canonical_market IS NOT NULL"),
            postgresql_where=text("canonical_market IS NOT NULL"),
        ),
        Index(
            "ix_market_daily_tw_contribution_read",
            "trade_date",
            "venue",
            "instrument_type",
            "stock_id",
            "source_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )

    trade_date: Mapped[date] = mapped_column(Date, index=True)

    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    canonical_market: Mapped[str | None] = mapped_column(
        String(20), nullable=True, index=True
    )
    venue: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    instrument_type: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )

    trade_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trade_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)

    price_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    transaction_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    authority: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    finalization: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )
    official: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    release_status: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )
    reconciliation_status: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )
    derivation_kind: Mapped[str | None] = mapped_column(String(96), nullable=True)
    aggregation_version: Mapped[str | None] = mapped_column(String(96), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class MarketDailyPriceRevision(Base):
    """Immutable acquired daily rows; current projection retains its original ID.

    Reuse the canonical row shape, without its mutable-projection uniqueness or
    defaults. The receipt is part of the identity, so PIT ORM reads cannot reuse
    a later revision already present in the Session identity map.
    """

    __table__ = Table(
        "market_daily_price_revision", Base.metadata,
        *(Column(column.name, column.type,
                 primary_key=column.name in {"id", "raw_result_id"},
                 nullable=False if column.name in {"id", "raw_result_id"} else column.nullable)
          for column in MarketDailyPrice.__table__.columns),
        Index("ix_market_daily_revision_source_stock_date", "source_id", "stock_id", "trade_date"),
        Index("ix_market_daily_revision_stock_date_read", "stock_id", "trade_date"),
    )


class MarketDailyPriceLineage(Base):
    __tablename__ = "market_daily_price_lineage"

    __table_args__ = (
        UniqueConstraint(
            "daily_price_id",
            name="uq_market_daily_price_lineage_daily_price_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    daily_price_id: Mapped[int] = mapped_column(
        ForeignKey("market_daily_price.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )
    evidence_kind: Mapped[str] = mapped_column(String(48), index=True)
    source_interval: Mapped[str] = mapped_column(String(16))
    materialization_version: Mapped[str | None] = mapped_column(
        String(96), nullable=True
    )
    component_raw_result_ids_json: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    component_content_hashes_json: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    lineage_digest: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class MarketDailyPriceReconciliation(Base):
    __tablename__ = "market_daily_price_reconciliation"

    __table_args__ = (
        UniqueConstraint(
            "daily_price_id",
            "source_id",
            "raw_result_id",
            name="uq_market_daily_reconciliation_evidence",
        ),
        Index(
            "ix_market_daily_reconciliation_evidence_status",
            "status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    daily_price_id: Mapped[int] = mapped_column(
        ForeignKey("market_daily_price.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"), nullable=False, index=True
    )
    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(32))
    candidate_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    official_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class MarketIntradayBar(Base):
    __tablename__ = "market_intraday_bar"

    __table_args__ = (
        Index(
            "ix_market_intraday_bar_stock_market_interval_time",
            "stock_id",
            "market",
            "interval",
            "bar_time",
            "id",
        ),
        UniqueConstraint(
            "provider",
            "stock_id",
            "interval",
            "bar_time",
            name="uq_market_intraday_provider_stock_interval_time",
        ),
        Index(
            "uq_market_intraday_tw_canonical_candidate",
            "source_id",
            "canonical_market",
            "venue",
            "instrument_type",
            "stock_id",
            "interval",
            "bar_time",
            unique=True,
            sqlite_where=text(
                "canonical_market IS NOT NULL AND source_id IS NOT NULL"
            ),
            postgresql_where=text(
                "canonical_market IS NOT NULL AND source_id IS NOT NULL"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_registry.id"), nullable=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(60), index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    market: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    canonical_market: Mapped[str | None] = mapped_column(
        String(20), nullable=True, index=True
    )
    venue: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    instrument_type: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )
    symbol: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    interval: Mapped[str] = mapped_column(String(10), index=True)
    bar_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    trade_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    volume_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    trade_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USIntradayObservationState(Base):
    """Latest validated receipt per US bar, separate from materialized provenance."""

    __tablename__ = "us_intraday_observation_state"

    bar_id: Mapped[int] = mapped_column(
        ForeignKey("market_intraday_bar.id", ondelete="CASCADE"),
        primary_key=True, autoincrement=False,
    )
    observed_fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    observed_content_hash: Mapped[str] = mapped_column(String(128), nullable=False)


class MarketIntradayBarLineage(Base):
    __tablename__ = "market_intraday_bar_lineage"

    __table_args__ = (
        UniqueConstraint(
            "bar_id",
            name="uq_market_intraday_bar_lineage_bar_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    bar_id: Mapped[int] = mapped_column(
        ForeignKey("market_intraday_bar.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(60), index=True)
    source: Mapped[str] = mapped_column(String(120), index=True)
    authority: Mapped[str] = mapped_column(String(30))
    raw_contract_version: Mapped[str] = mapped_column(String(128))
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    finalization: Mapped[str] = mapped_column(String(30))
    source_interval: Mapped[str] = mapped_column(String(16))
    provider_timeframe: Mapped[str | None] = mapped_column(String(32), nullable=True)
    calculation_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    component_raw_result_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanStockQuoteSnapshot(Base):
    __tablename__ = "taiwan_stock_quote_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "stock_id",
            "quote_time",
            name="uq_tw_stock_quote_provider_stock_time",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=True,
        index=True,
    )
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )

    provider: Mapped[str] = mapped_column(String(60), index=True)
    market: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    exchange_channel: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    session_phase: Mapped[str] = mapped_column(String(40), index=True)
    trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    quote_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    change: Mapped[float | None] = mapped_column(Float, nullable=True)
    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    total_volume_lots: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_trade_volume_lots: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )
    best_bid_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_bid_size_lots: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    best_ask_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_ask_size_lots: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    bid_total_size_lots: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ask_total_size_lots: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    bid_levels_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    ask_levels_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    observation_state: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
    )
    market_session: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
    )
    trade_state: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
    )
    raw_contract_version: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanStockDepthSnapshot(Base):
    __tablename__ = "taiwan_stock_depth_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "stock_id",
            "event_at",
            name="uq_tw_stock_depth_provider_stock_time",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"), nullable=False, index=True
    )
    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(60), index=True)
    source: Mapped[str] = mapped_column(String(120), index=True)
    market: Mapped[str] = mapped_column(String(20), index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    market_session: Mapped[str] = mapped_column(String(40), index=True)
    observation_state: Mapped[str] = mapped_column(String(30))
    depth_capability: Mapped[str] = mapped_column(String(30))
    raw_contract_version: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TaiwanStockDepthLevel(Base):
    __tablename__ = "taiwan_stock_depth_level"
    __table_args__ = (
        UniqueConstraint(
            "snapshot_id",
            "side",
            "level",
            name="uq_tw_stock_depth_level_identity",
        ),
        CheckConstraint("side IN ('bid', 'ask')", name="ck_tw_stock_depth_level_side"),
        CheckConstraint("level >= 1 AND level <= 20", name="ck_tw_stock_depth_level_rank"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("taiwan_stock_depth_snapshot.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    side: Mapped[str] = mapped_column(String(4), index=True)
    level: Mapped[int] = mapped_column(Integer)
    price: Mapped[Decimal | None] = mapped_column(Numeric(24, 8), nullable=True)
    quantity_value: Mapped[Decimal | None] = mapped_column(
        Numeric(28, 8), nullable=True
    )
    quantity_unit: Mapped[str | None] = mapped_column(String(30), nullable=True)
    original_value: Mapped[Decimal | None] = mapped_column(
        Numeric(28, 8), nullable=True
    )
    original_unit: Mapped[str | None] = mapped_column(String(30), nullable=True)
    scale: Mapped[Decimal | None] = mapped_column(Numeric(28, 8), nullable=True)
    price_state: Mapped[str] = mapped_column(String(30))


class TaiwanStockAuctionSnapshot(Base):
    __tablename__ = "taiwan_stock_auction_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "stock_id",
            "event_at",
            "auction_type",
            name="uq_tw_stock_auction_provider_stock_time_type",
        ),
        CheckConstraint(column("provisional") == true(), name="ck_tw_stock_auction_provisional"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"), nullable=False, index=True
    )
    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(60), index=True)
    source: Mapped[str] = mapped_column(String(120), index=True)
    market: Mapped[str] = mapped_column(String(20), index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    market_session: Mapped[str] = mapped_column(String(40), index=True)
    observation_state: Mapped[str] = mapped_column(String(30))
    auction_type: Mapped[str] = mapped_column(String(30), index=True)
    indicative_price: Mapped[Decimal | None] = mapped_column(
        Numeric(24, 8), nullable=True
    )
    indicative_quantity_value: Mapped[Decimal | None] = mapped_column(
        Numeric(28, 8), nullable=True
    )
    indicative_quantity_unit: Mapped[str | None] = mapped_column(
        String(30), nullable=True
    )
    indicative_original_value: Mapped[Decimal | None] = mapped_column(
        Numeric(28, 8), nullable=True
    )
    indicative_original_unit: Mapped[str | None] = mapped_column(
        String(30), nullable=True
    )
    indicative_scale: Mapped[Decimal | None] = mapped_column(
        Numeric(28, 8), nullable=True
    )
    best_bid_price: Mapped[Decimal | None] = mapped_column(
        Numeric(24, 8), nullable=True
    )
    best_bid_level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    best_bid_quantity_value: Mapped[Decimal | None] = mapped_column(
        Numeric(28, 8), nullable=True
    )
    best_bid_quantity_unit: Mapped[str | None] = mapped_column(
        String(30), nullable=True
    )
    best_bid_price_state: Mapped[str | None] = mapped_column(
        String(30), nullable=True
    )
    best_ask_price: Mapped[Decimal | None] = mapped_column(
        Numeric(24, 8), nullable=True
    )
    best_ask_level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    best_ask_quantity_value: Mapped[Decimal | None] = mapped_column(
        Numeric(28, 8), nullable=True
    )
    best_ask_quantity_unit: Mapped[str | None] = mapped_column(
        String(30), nullable=True
    )
    best_ask_price_state: Mapped[str | None] = mapped_column(
        String(30), nullable=True
    )
    provisional: Mapped[bool] = mapped_column(Boolean, default=True)
    raw_contract_version: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TaiwanQuoteContractSnapshot(Base):
    __tablename__ = "taiwan_quote_contract_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "stock_id",
            "trade_date",
            "capture_slot",
            name="uq_tw_quote_contract_stock_date_slot",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)
    market: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    capture_slot: Mapped[str] = mapped_column(String(5), index=True)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    quote_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    session_phase: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
        index=True,
    )
    capture_status: Mapped[str] = mapped_column(String(30), index=True)
    refresh_outcome: Mapped[str | None] = mapped_column(String(30), nullable=True)
    freshness_status: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
        index=True,
    )
    source: Mapped[str] = mapped_column(
        String(120),
        default="twse_mis_quote_depth",
    )
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class TaiwanIndexContractSnapshot(Base):
    __tablename__ = "taiwan_index_contract_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "index_id",
            "trade_date",
            "capture_slot",
            name="uq_tw_index_contract_index_date_slot",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    index_id: Mapped[str] = mapped_column(String(20), index=True)
    market: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    capture_slot: Mapped[str] = mapped_column(String(5), index=True)
    scheduled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
    )
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
    )
    session_phase: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
        index=True,
    )
    capture_status: Mapped[str] = mapped_column(String(30), index=True)
    selected_candidate: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
    )
    selected_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    selection_reason: Mapped[str | None] = mapped_column(
        String(160),
        nullable=True,
    )
    official_close_status: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
        index=True,
    )
    source: Mapped[str] = mapped_column(
        String(120),
        default="taiwan_index_contract_capture",
    )
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class TaiwanIndexMinuteSnapshot(Base):
    __tablename__ = "taiwan_index_minute_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "index_id",
            "minute_at",
            name="uq_tw_index_minute_provider_index_time",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    provider: Mapped[str] = mapped_column(String(60), index=True)
    index_id: Mapped[str] = mapped_column(String(20), index=True)
    market: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    minute_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    event_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )

    open_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_close: Mapped[float | None] = mapped_column(Float, nullable=True)

    source_interval: Mapped[str] = mapped_column(
        String(20),
        default="snapshot",
        index=True,
    )
    source_point_count: Mapped[int] = mapped_column(Integer, default=1)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    indicator_eligible: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        index=True,
    )
    quality_status: Mapped[str] = mapped_column(
        String(30),
        default="partial",
        index=True,
    )
    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class TaiwanFuturesQuoteSnapshot(Base):
    __tablename__ = "taiwan_futures_quote_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "contract_month",
            "session",
            "quote_time",
            name="uq_tw_futures_quote_provider_symbol_contract_session_time",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(60), index=True)
    market: Mapped[str] = mapped_column(String(20), default="TAIFEX", index=True)
    symbol: Mapped[str] = mapped_column(String(20), index=True)
    product_code: Mapped[str] = mapped_column(String(20), index=True)
    product_name: Mapped[str] = mapped_column(String(80))
    contract_symbol: Mapped[str] = mapped_column(String(40), index=True)
    contract_month: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    session: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    quote_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    reference_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    settlement_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    change: Mapped[float | None] = mapped_column(Float, nullable=True)
    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    amplitude_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    total_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    bid_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    bid_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ask_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanFuturesIntradayBar(Base):
    __tablename__ = "taiwan_futures_intraday_bar"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "contract_month",
            "interval",
            "bar_time",
            name="uq_tw_futures_bar_provider_symbol_contract_interval_time",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(60), index=True)
    market: Mapped[str] = mapped_column(String(20), default="TAIFEX", index=True)
    symbol: Mapped[str] = mapped_column(String(20), index=True)
    product_code: Mapped[str] = mapped_column(String(20), index=True)
    product_name: Mapped[str] = mapped_column(String(80))
    contract_symbol: Mapped[str] = mapped_column(String(40), index=True)
    contract_month: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    session: Mapped[str] = mapped_column(String(20), index=True)
    interval: Mapped[str] = mapped_column(String(10), index=True)
    bar_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanFuturesDailyBar(Base):
    __tablename__ = "taiwan_futures_daily_bar"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "contract_month",
            "trade_date",
            name="uq_tw_futures_daily_provider_symbol_contract_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(60), index=True)
    market: Mapped[str] = mapped_column(String(20), default="TAIFEX", index=True)
    symbol: Mapped[str] = mapped_column(String(20), index=True)
    product_code: Mapped[str] = mapped_column(String(20), index=True)
    product_name: Mapped[str] = mapped_column(String(80))
    contract_symbol: Mapped[str] = mapped_column(String(40), index=True)
    contract_month: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    settlement_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    change: Mapped[float | None] = mapped_column(Float, nullable=True)
    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    after_hours_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    regular_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    bid_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    historical_high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    historical_low_price: Mapped[float | None] = mapped_column(Float, nullable=True)

    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanOptionChainDaily(Base):
    __tablename__ = "taiwan_option_chain_daily"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "trade_date",
            "product_code",
            "contract_month",
            "strike_price",
            "option_type",
            "session",
            name="uq_tw_option_chain_contract_strike_session",
        ),
        Index(
            "ix_tw_option_chain_date_contract_strike",
            "trade_date",
            "product_code",
            "contract_month",
            "strike_price",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    provider: Mapped[str] = mapped_column(String(60), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    product_code: Mapped[str] = mapped_column(String(20), index=True)
    contract_month: Mapped[str] = mapped_column(String(20), index=True)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    strike_price: Mapped[float] = mapped_column(Float, index=True)
    option_type: Mapped[str] = mapped_column(String(10), index=True)
    session: Mapped[str] = mapped_column(String(20), index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    settlement_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    bid_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    historical_high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    historical_low_price: Mapped[float | None] = mapped_column(Float, nullable=True)

    official_delta: Mapped[float | None] = mapped_column(Float, nullable=True)
    implied_volatility_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    gamma: Mapped[float | None] = mapped_column(Float, nullable=True)
    vega_per_vol_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    theta_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    spot_reference: Mapped[float | None] = mapped_column(Float, nullable=True)
    pricing_source: Mapped[str | None] = mapped_column(String(40), nullable=True)
    calculation_model: Mapped[str | None] = mapped_column(String(80), nullable=True)
    calculation_status: Mapped[str] = mapped_column(String(50), index=True)
    risk_free_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    dividend_yield: Mapped[float | None] = mapped_column(Float, nullable=True)

    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    delta_source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanDerivativesLargeTraderDaily(Base):
    __tablename__ = "taiwan_derivatives_large_trader_daily"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "trade_date",
            "instrument_type",
            "contract_code",
            "option_type",
            "settlement_bucket",
            "trader_type",
            name="uq_tw_deriv_large_trader_contract_bucket",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    provider: Mapped[str] = mapped_column(String(60), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    instrument_type: Mapped[str] = mapped_column(String(20), index=True)
    contract_code: Mapped[str] = mapped_column(String(20), index=True)
    contract_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    option_type: Mapped[str] = mapped_column(String(20), default="not_applicable", index=True)
    settlement_bucket: Mapped[str] = mapped_column(String(20), index=True)
    trader_type: Mapped[str] = mapped_column(String(30), index=True)

    top5_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    top5_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    top10_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    top10_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    market_open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanFuturesTermStructureDaily(Base):
    __tablename__ = "taiwan_futures_term_structure_daily"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "trade_date",
            "symbol",
            "contract_month",
            name="uq_tw_futures_curve_symbol_month_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    provider: Mapped[str] = mapped_column(String(60), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    symbol: Mapped[str] = mapped_column(String(20), index=True)
    product_code: Mapped[str] = mapped_column(String(20), index=True)
    contract_month: Mapped[str] = mapped_column(String(20), index=True)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    settlement_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    spot_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    basis_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    basis_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    annualized_basis_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    calculation_status: Mapped[str] = mapped_column(String(50), index=True)

    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoTickerSnapshot(Base):
    __tablename__ = "crypto_ticker_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            name="uq_crypto_ticker_provider_symbol_instrument",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="spot", index=True)

    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    bid_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    bid_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change_pct_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    base_volume_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    quote_volume_24h: Mapped[float | None] = mapped_column(Float, nullable=True)

    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoOrderBookSnapshot(Base):
    __tablename__ = "crypto_order_book_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "depth_limit",
            name="uq_crypto_order_book_provider_symbol_instrument_depth",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="spot", index=True)
    depth_limit: Mapped[int] = mapped_column(Integer, default=5, index=True)

    best_bid_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_bid_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_ask_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_ask_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    bids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    asks_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoOhlcvBar(Base):
    __tablename__ = "crypto_ohlcv_bar"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "interval",
            "bar_time",
            name="uq_crypto_ohlcv_provider_symbol_instrument_interval_time",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="spot", index=True)
    interval: Mapped[str] = mapped_column(String(10), index=True)
    bar_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    base_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    quote_volume: Mapped[float | None] = mapped_column(Float, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoDerivativesMetric(Base):
    __tablename__ = "crypto_derivatives_metric"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            name="uq_crypto_derivatives_provider_symbol_instrument",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="perpetual", index=True)

    mark_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    index_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    funding_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    next_funding_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    open_interest: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_interest_value: Mapped[float | None] = mapped_column(Float, nullable=True)

    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoMarketCapSnapshot(Base):
    __tablename__ = "crypto_market_cap_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "coin_id",
            "vs_currency",
            name="uq_crypto_market_cap_provider_coin_currency",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    coin_id: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(20), index=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    vs_currency: Mapped[str] = mapped_column(String(10), default="usd", index=True)

    current_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    market_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    market_cap_rank: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    total_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change_pct_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    circulating_supply: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_supply: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_supply: Mapped[float | None] = mapped_column(Float, nullable=True)

    last_updated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoSpreadSnapshot(Base):
    __tablename__ = "crypto_spread_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "base_asset",
            "local_provider",
            "global_provider",
            "local_symbol",
            "global_symbol",
            "fx_symbol",
            name="uq_crypto_spread_base_local_global_fx",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), default="TWD", index=True)
    local_provider: Mapped[str] = mapped_column(String(40), index=True)
    global_provider: Mapped[str] = mapped_column(String(40), index=True)
    fx_provider: Mapped[str] = mapped_column(String(40), index=True)
    local_symbol: Mapped[str] = mapped_column(String(40), index=True)
    global_symbol: Mapped[str] = mapped_column(String(40), index=True)
    fx_symbol: Mapped[str] = mapped_column(String(40), index=True)

    local_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    global_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    fx_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    implied_twd_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    source_state_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoTickerHistory(Base):
    __tablename__ = "crypto_ticker_history"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "sampled_at",
            name="uq_crypto_ticker_history_provider_symbol_instrument_sampled",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="spot", index=True)

    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    bid_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    bid_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change_pct_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    base_volume_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    quote_volume_24h: Mapped[float | None] = mapped_column(Float, nullable=True)

    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoLiquidityHistory(Base):
    __tablename__ = "crypto_liquidity_history"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "depth_limit",
            "sampled_at",
            # Preserve legacy SQLite names while allowing dialect-length hash suffixes.
            name=conv("uq_crypto_liquidity_history_provider_symbol_instrument_depth_sampled"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="spot", index=True)
    depth_limit: Mapped[int] = mapped_column(Integer, default=5, index=True)

    best_bid_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_bid_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_ask_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_ask_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    bids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    asks_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoDerivativesMetricHistory(Base):
    __tablename__ = "crypto_derivatives_metric_history"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "sampled_at",
            name=conv("uq_crypto_derivatives_history_provider_symbol_instrument_sampled"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="perpetual", index=True)

    mark_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    index_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    funding_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    next_funding_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    open_interest: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_interest_value: Mapped[float | None] = mapped_column(Float, nullable=True)

    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoSpreadHistory(Base):
    __tablename__ = "crypto_spread_history"

    __table_args__ = (
        UniqueConstraint(
            "base_asset",
            "local_provider",
            "global_provider",
            "local_symbol",
            "global_symbol",
            "fx_symbol",
            "sampled_at",
            name="uq_crypto_spread_history_base_local_global_fx_sampled",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), default="TWD", index=True)
    local_provider: Mapped[str] = mapped_column(String(40), index=True)
    global_provider: Mapped[str] = mapped_column(String(40), index=True)
    fx_provider: Mapped[str] = mapped_column(String(40), index=True)
    local_symbol: Mapped[str] = mapped_column(String(40), index=True)
    global_symbol: Mapped[str] = mapped_column(String(40), index=True)
    fx_symbol: Mapped[str] = mapped_column(String(40), index=True)

    local_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    global_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    fx_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    implied_twd_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source_state_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoLiquidationEvent(Base):
    __tablename__ = "crypto_liquidation_event"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "event_time",
            "liquidation_side",
            "price",
            "quantity",
            name="uq_crypto_liquidation_event_identity",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="perpetual", index=True)

    liquidation_side: Mapped[str] = mapped_column(String(20), index=True)
    order_side: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    average_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    quantity: Mapped[float | None] = mapped_column(Float, nullable=True)
    notional: Mapped[float | None] = mapped_column(Float, nullable=True)

    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoLiquidationHeatmapCell(Base):
    __tablename__ = "crypto_liquidation_heatmap_cell"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "source_kind",
            "method",
            "symbol",
            "instrument_type",
            "time_bucket",
            "bucket_seconds",
            "price_bucket",
            "liquidation_side",
            name="uq_crypto_liquidation_heatmap_cell_identity",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    source_kind: Mapped[str] = mapped_column(String(40), index=True)
    method: Mapped[str] = mapped_column(String(80), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="perpetual", index=True)

    time_bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    bucket_seconds: Mapped[int] = mapped_column(Integer, default=300, index=True)
    price_bucket: Mapped[float] = mapped_column(Float, index=True)
    price_bucket_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    liquidation_side: Mapped[str] = mapped_column(String(20), index=True)
    liquidation_notional: Mapped[float | None] = mapped_column(Float, nullable=True)
    liquidation_quantity: Mapped[float | None] = mapped_column(Float, nullable=True)
    event_count: Mapped[int] = mapped_column(Integer, default=0)
    intensity: Mapped[float | None] = mapped_column(Float, nullable=True)

    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoCvdHistory(Base):
    __tablename__ = "crypto_cvd_history"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "bucket_seconds",
            "sampled_at",
            name="uq_crypto_cvd_history_provider_symbol_instrument_bucket_sampled",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="spot", index=True)

    bucket_seconds: Mapped[int] = mapped_column(Integer, default=60, index=True)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    buy_base_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    sell_base_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    buy_quote_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    sell_quote_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_base_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_quote_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    cumulative_base_delta: Mapped[float | None] = mapped_column(Float, nullable=True)
    cumulative_quote_delta: Mapped[float | None] = mapped_column(Float, nullable=True)
    trade_count: Mapped[int] = mapped_column(Integer, default=0)

    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class CryptoLongShortRatioHistory(Base):
    __tablename__ = "crypto_long_short_ratio_history"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "ratio_scope",
            "sampled_at",
            name="uq_crypto_long_short_ratio_provider_symbol_scope_sampled",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(60), index=True)
    base_asset: Mapped[str] = mapped_column(String(20), index=True)
    quote_asset: Mapped[str] = mapped_column(String(20), index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="perpetual", index=True)
    ratio_scope: Mapped[str] = mapped_column(String(60), default="global_account", index=True)

    long_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    short_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    long_short_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)

    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class ResourceMarketInstrument(Base):
    __tablename__ = "resource_market_instrument"

    __table_args__ = (
        UniqueConstraint("key", name="uq_resource_market_instrument_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    key: Mapped[str] = mapped_column(String(80), index=True)
    root_folder: Mapped[str] = mapped_column(String(40), default="commodity", index=True)
    group: Mapped[str] = mapped_column(String(40), index=True)
    asset_class: Mapped[str] = mapped_column(String(40), index=True)
    name: Mapped[str] = mapped_column(String(120))
    display_name: Mapped[str] = mapped_column(String(120))
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(80), index=True)
    base_asset: Mapped[str] = mapped_column(String(30), index=True)
    quote_asset: Mapped[str] = mapped_column(String(30), default="USD", index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="futures", index=True)
    contract_type: Mapped[str] = mapped_column(String(40), default="front_month", index=True)
    tradable: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    trade_candidate: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    resources_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_status: Mapped[str] = mapped_column(String(40), default="provider_pending", index=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class ResourceQuoteSnapshot(Base):
    __tablename__ = "resource_quote_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "contract_key",
            name="uq_resource_quote_provider_symbol_instrument_contract",
        ),
        Index(
            "ix_resource_quote_symbol_fetched",
            "symbol",
            "fetched_at",
            "id",
        ),
        Index(
            "ix_resource_quote_contract_fetched",
            "provider",
            "symbol",
            "instrument_type",
            "contract_key",
            "fetched_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(80), index=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    root_folder: Mapped[str] = mapped_column(String(40), default="commodity", index=True)
    group: Mapped[str] = mapped_column(String(40), index=True)
    asset_class: Mapped[str] = mapped_column(String(40), index=True)
    base_asset: Mapped[str] = mapped_column(String(30), index=True)
    quote_asset: Mapped[str] = mapped_column(String(30), default="USD", index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="futures", index=True)
    contract_key: Mapped[str] = mapped_column(String(80), default="front_month", index=True)
    contract_month: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)

    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    bid_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_interest: Mapped[float | None] = mapped_column(Float, nullable=True)

    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class ResourceOhlcvBar(Base):
    __tablename__ = "resource_ohlcv_bar"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "instrument_type",
            "contract_key",
            "interval",
            "bar_time",
            name=conv("uq_resource_ohlcv_provider_symbol_instrument_contract_interval_time"),
        ),
        Index(
            "ix_resource_ohlcv_symbol_interval_bar_time",
            "symbol",
            "interval",
            "bar_time",
            "id",
        ),
        Index(
            "ix_resource_ohlcv_contract_interval_bar_time",
            "provider",
            "symbol",
            "instrument_type",
            "contract_key",
            "interval",
            "bar_time",
            "id",
        ),
        Index(
            "ix_resource_ohlcv_contract_interval_fetched",
            "provider",
            "symbol",
            "instrument_type",
            "contract_key",
            "interval",
            "fetched_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    exchange: Mapped[str] = mapped_column(String(80), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    provider_symbol: Mapped[str] = mapped_column(String(80), index=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    root_folder: Mapped[str] = mapped_column(String(40), default="commodity", index=True)
    group: Mapped[str] = mapped_column(String(40), index=True)
    asset_class: Mapped[str] = mapped_column(String(40), index=True)
    base_asset: Mapped[str] = mapped_column(String(30), index=True)
    quote_asset: Mapped[str] = mapped_column(String(30), default="USD", index=True)
    instrument_type: Mapped[str] = mapped_column(String(30), default="futures", index=True)
    contract_key: Mapped[str] = mapped_column(String(80), default="front_month", index=True)
    contract_month: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    interval: Mapped[str] = mapped_column(String(10), index=True)
    bar_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_interest: Mapped[float | None] = mapped_column(Float, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class ChartDrawingSnapshot(Base):
    __tablename__ = "chart_drawing_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "market",
            "symbol",
            "timeframe",
            name="uq_chart_drawing_snapshot_market_symbol_timeframe",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    market: Mapped[str] = mapped_column(String(20), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    timeframe: Mapped[str] = mapped_column(String(20), index=True)

    label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    time_mode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    selected_drawing_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    drawing_count: Mapped[int] = mapped_column(Integer, default=0)

    drawings_json: Mapped[str] = mapped_column(Text, default="[]")
    summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(80), default="frontend", index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class MarketIndexDailyStat(Base):
    __tablename__ = "market_index_daily_stat"

    __table_args__ = (
        UniqueConstraint(
            "index_id",
            "trade_date",
            name="uq_market_index_daily_stat_index_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    index_id: Mapped[str] = mapped_column(String(20), index=True)
    market: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)

    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=True,
        index=True,
    )
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )

    trade_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trade_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    transaction_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    close_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change: Mapped[float | None] = mapped_column(Float, nullable=True)

    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanCurrentIndexSnapshot(Base):
    __tablename__ = "taiwan_current_index_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "source",
            "index_id",
            "event_at",
            name="uq_tw_current_index_provider_source_event",
        ),
        Index(
            "ix_tw_current_index_scope_provider_latest",
            "index_id",
            "provider",
            desc("event_at"),
            desc("id"),
            "trade_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"), index=True
    )
    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"), index=True
    )
    provider: Mapped[str] = mapped_column(String(80), index=True)
    source: Mapped[str] = mapped_column(String(120), index=True)
    authority: Mapped[str] = mapped_column(String(40), index=True)
    raw_contract_version: Mapped[str] = mapped_column(String(96))
    index_id: Mapped[str] = mapped_column(String(20), index=True)
    venue: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    session: Mapped[str] = mapped_column(String(40), index=True)
    close_value: Mapped[float] = mapped_column(Float)
    price_change: Mapped[float] = mapped_column(Float)
    previous_close_reference_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    trade_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trade_volume_unit: Mapped[str | None] = mapped_column(String(24), nullable=True)
    trade_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    transaction_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    observation_state: Mapped[str] = mapped_column(String(24), index=True)
    value_semantics: Mapped[str] = mapped_column(String(64))
    finalization: Mapped[str] = mapped_column(String(24), index=True)
    official: Mapped[bool] = mapped_column(Boolean, default=False)
    provisional: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TaiwanMarketIndexDirectorySnapshot(Base):
    __tablename__ = "taiwan_market_index_directory_snapshot"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"), index=True
    )
    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"), unique=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(80), index=True)
    source: Mapped[str] = mapped_column(String(120), index=True)
    authority: Mapped[str] = mapped_column(String(40), index=True)
    raw_contract_version: Mapped[str] = mapped_column(String(96))
    market: Mapped[str] = mapped_column(String(20), index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    content_hash: Mapped[str] = mapped_column(String(128), index=True)
    item_count: Mapped[int] = mapped_column(Integer)
    observation_state: Mapped[str] = mapped_column(String(24), index=True)
    limitations_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TaiwanMarketIndexDirectoryItem(Base):
    __tablename__ = "taiwan_market_index_directory_item"

    __table_args__ = (
        UniqueConstraint(
            "snapshot_id",
            "rank",
            name="uq_tw_market_index_directory_snapshot_rank",
        ),
        UniqueConstraint(
            "snapshot_id",
            "name",
            name="uq_tw_market_index_directory_snapshot_name",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("taiwan_market_index_directory_snapshot.id"), index=True
    )
    rank: Mapped[int] = mapped_column(Integer)
    market: Mapped[str] = mapped_column(String(20), index=True)
    name: Mapped[str] = mapped_column(String(160), index=True)
    close_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class TaiwanPublishedBreadthSnapshot(Base):
    __tablename__ = "taiwan_published_breadth_snapshot"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    venue: Mapped[str] = mapped_column(String(32), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    raw_result_id: Mapped[int] = mapped_column(ForeignKey("raw_fetch_result.id"), unique=True, nullable=False)
    payload_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_code: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    __table_args__ = (Index("ix_tw_published_breadth_date", "venue", "trade_date", "raw_result_id"),)


class TaiwanCurrentBreadthSnapshot(Base):
    __tablename__ = "taiwan_current_breadth_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "source",
            "venue",
            "event_at",
            name="uq_tw_current_breadth_provider_source_event",
        ),
        Index(
            "ix_tw_current_breadth_scope_provider_latest",
            "venue",
            "provider",
            desc("event_at"),
            desc("id"),
            "trade_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"), index=True
    )
    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"), index=True
    )
    provider: Mapped[str] = mapped_column(String(80), index=True)
    source: Mapped[str] = mapped_column(String(120), index=True)
    authority: Mapped[str] = mapped_column(String(40), index=True)
    raw_contract_version: Mapped[str] = mapped_column(String(96))
    venue: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    session: Mapped[str] = mapped_column(String(40), index=True)
    scope: Mapped[str] = mapped_column(String(64), index=True)
    universe_source: Mapped[str] = mapped_column(String(192))
    universe_count: Mapped[int] = mapped_column(Integer)
    advance_count: Mapped[int] = mapped_column(Integer)
    decline_count: Mapped[int] = mapped_column(Integer)
    unchanged_count: Mapped[int] = mapped_column(Integer)
    received_unclassified_count: Mapped[int] = mapped_column(Integer, default=0)
    not_received_count: Mapped[int] = mapped_column(Integer, default=0)
    price_states_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    limits_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    classification_diagnostics_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    trade_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    observation_state: Mapped[str] = mapped_column(String(24), index=True)
    price_semantics: Mapped[str] = mapped_column(String(64))
    official: Mapped[bool] = mapped_column(Boolean, default=False)
    provisional: Mapped[bool] = mapped_column(Boolean, default=True)
    decision_usable: Mapped[bool] = mapped_column(Boolean, default=False)
    limitations_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    auction_observation_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    acquisition_diagnostics_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TaiwanMarketMinuteState(Base):
    __tablename__ = "taiwan_market_minute_state"

    __table_args__ = (
        UniqueConstraint(
            "market",
            "index_id",
            "minute_at",
            name="uq_tw_market_minute_state_market_index_time",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    market: Mapped[str] = mapped_column(String(20), index=True)
    index_id: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    minute_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    session_status: Mapped[str] = mapped_column(String(30), index=True)
    breadth_session_phase: Mapped[str] = mapped_column(
        String(30),
        default="unknown",
        index=True,
    )
    breadth_contract_version: Mapped[str] = mapped_column(
        String(80),
        default="legacy_unverified",
        index=True,
    )
    breadth_decision_usable: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        index=True,
    )
    breadth_is_provisional: Mapped[bool] = mapped_column(Boolean, default=True)
    breadth_snapshot_as_of: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    breadth_oldest_price_as_of: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    breadth_newest_price_as_of: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    quote_quality_status: Mapped[str] = mapped_column(
        String(30),
        default="unknown",
        index=True,
    )
    breadth_status: Mapped[str] = mapped_column(String(30), index=True)
    breadth_scope: Mapped[str | None] = mapped_column(String(40).with_variant(String(), "postgresql"), nullable=True)
    trade_value_quality_status: Mapped[str] = mapped_column(
        String(30),
        default="unknown",
        index=True,
    )
    quality_status: Mapped[str] = mapped_column(String(30), index=True)

    index_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    index_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    index_change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    advance_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decline_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    unchanged_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    limit_up_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    limit_down_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    unknown_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    missing_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    cumulative_trade_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    estimated_full_day_trade_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trade_value_semantics: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
    )
    trade_value_confidence: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
    )
    trade_value_is_estimate: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
    )

    source: Mapped[str] = mapped_column(String(120), index=True)
    source_category: Mapped[str] = mapped_column(String(40), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    official_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    derived_flag: Mapped[bool] = mapped_column(Boolean, default=True)
    component_raw_result_ids_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    component_sources_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    component_event_times_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    component_time_skew_seconds: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    calculation_version: Mapped[str | None] = mapped_column(
        String(96),
        nullable=True,
    )
    lineage_complete: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanTechnicalInputRevision(Base):
    """Independent daily and intraday generations maintained by storage triggers."""

    __tablename__ = "taiwan_technical_input_revision"
    stock_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    intraday_generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")


class TaiwanPriceMapSnapshot(Base):
    """One atomically published generation per instrument and structure period."""

    __tablename__ = "taiwan_price_map_snapshot"
    stock_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    timeframe: Mapped[str] = mapped_column(String(16), primary_key=True)
    claim_token: Mapped[str] = mapped_column(String(64), nullable=False)
    input_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    parameter_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    corporate_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    methodology_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    basis_date: Mapped[date] = mapped_column(Date, nullable=False)
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(120))
    payload_json: Mapped[str | None] = mapped_column(Text)


class TaiwanIntradayStockState(Base):
    __tablename__ = "taiwan_intraday_stock_state"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "market",
            "stock_id",
            name="uq_tw_intraday_state_provider_market_stock",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    provider: Mapped[str] = mapped_column(String(60), index=True)
    market: Mapped[str] = mapped_column(String(20), index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    event_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
    )
    snapshot_as_of: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    price_as_of: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    price_semantics: Mapped[str] = mapped_column(
        String(40),
        default="legacy_unverified",
        index=True,
    )
    price_source: Mapped[str | None] = mapped_column(String(40), nullable=True)
    has_actual_trade: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        index=True,
    )
    indicative_match_available: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
    )
    indicative_match_price: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    indicative_match_volume_lots: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )
    session_phase: Mapped[str] = mapped_column(
        String(30),
        default="unknown",
        index=True,
    )
    state_contract_version: Mapped[str] = mapped_column(
        String(80),
        default="tw.intraday_stock_state.v1",
        index=True,
    )
    decision_usable: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        index=True,
    )

    current_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    cumulative_volume_lots: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )
    estimated_trade_value: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )

    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    distance_from_high_pct: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    rebound_from_low_pct: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    five_minute_return: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    fifteen_minute_return: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    intraday_range_pct: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    vwap_estimate: Mapped[float | None] = mapped_column(Float, nullable=True)
    vwap_deviation_pct: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    order_book_imbalance: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )

    sample_count: Mapped[int] = mapped_column(Integer, default=0)
    samples_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    freshness_status: Mapped[str] = mapped_column(
        String(30),
        default="unknown",
        index=True,
    )
    quality_status: Mapped[str] = mapped_column(
        String(30),
        default="partial",
        index=True,
    )
    trade_value_semantics: Mapped[str] = mapped_column(
        String(120),
        default="estimated_current_price_x_cumulative_volume_lots",
    )
    source: Mapped[str] = mapped_column(String(120), index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    component_raw_result_ids_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    component_sources_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    component_event_times_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    component_time_skew_seconds: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    calculation_version: Mapped[str | None] = mapped_column(
        String(96),
        nullable=True,
    )
    lineage_complete: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class MarketChipDaily(Base):
    __tablename__ = "market_chip_daily"

    __table_args__ = (
        UniqueConstraint(
            "index_id",
            "trade_date",
            name="uq_market_chip_daily_index_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    index_id: Mapped[str] = mapped_column(String(20), index=True)
    market: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)

    close_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    trade_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    foreign_futures_net_oi: Mapped[int | None] = mapped_column(Integer, nullable=True)
    foreign_futures_net_oi_change: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retail_futures_net_oi: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retail_futures_net_oi_change: Mapped[int | None] = mapped_column(Integer, nullable=True)

    put_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    call_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    put_call_volume_ratio_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    put_open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    call_open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    put_call_open_interest_ratio_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    total_institutional_net_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    foreign_investor_net_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    investment_trust_net_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dealer_net_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dealer_self_net_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dealer_hedge_net_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    government_bank_net_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    margin_balance_change_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    margin_balance_change_shares: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    short_balance_change_shares: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source_grade: Mapped[str] = mapped_column(String(50), default="mixed", index=True)
    source_details_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class InstitutionalTradeDaily(Base):
    __tablename__ = "institutional_trade_daily"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "stock_id",
            "trade_date",
            name="uq_institutional_trade_source_stock_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=False,
        index=True,
    )

    trade_date: Mapped[date] = mapped_column(Date, index=True)

    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)

    foreign_investor_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    foreign_investor_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    foreign_investor_net: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    foreign_dealer_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    foreign_dealer_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    foreign_dealer_net: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    investment_trust_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    investment_trust_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    investment_trust_net: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    dealer_self_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dealer_self_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dealer_self_net: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    dealer_hedge_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dealer_hedge_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dealer_hedge_net: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    dealer_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dealer_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dealer_net: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    total_institutional_net: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class MarginTradingDaily(Base):
    __tablename__ = "margin_trading_daily"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "stock_id",
            "trade_date",
            name="uq_margin_trading_source_stock_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=False,
        index=True,
    )

    trade_date: Mapped[date] = mapped_column(Date, index=True)

    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)

    margin_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    margin_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    margin_cash_repayment: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    margin_previous_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    margin_today_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    margin_next_limit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    short_covering: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    short_sale: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    short_stock_repayment: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    short_previous_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    short_today_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    short_next_limit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    offset: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class BrokerBranchTradeDaily(Base):
    __tablename__ = "broker_branch_trade_daily"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "stock_id",
            "trade_date",
            "branch_code",
            name="uq_broker_branch_source_stock_date_branch",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=False,
        index=True,
    )

    trade_date: Mapped[date] = mapped_column(Date, index=True)

    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)

    branch_code: Mapped[str] = mapped_column(String(20), index=True)
    branch_name: Mapped[str] = mapped_column(String(160), index=True)

    buy_lots: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sell_lots: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    net_lots: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    buy_avg_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    sell_avg_price: Mapped[float | None] = mapped_column(Float, nullable=True)

    buy_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sell_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)

    source_label: Mapped[str | None] = mapped_column(String(120), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class BrokerBranchSnapshotQuality(Base):
    __tablename__ = "broker_branch_snapshot_quality"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "stock_id",
            "expected_trade_date",
            name="uq_broker_branch_snapshot_quality_selected_state",
        ),
        CheckConstraint(
            "observed_branch_count >= 0",
            name="ck_broker_branch_snapshot_quality_observed_non_negative",
        ),
        CheckConstraint(
            "buy_rank_limit IS NULL OR buy_rank_limit > 0",
            name="ck_broker_branch_snapshot_quality_buy_rank_positive",
        ),
        CheckConstraint(
            "sell_rank_limit IS NULL OR sell_rank_limit > 0",
            name="ck_broker_branch_snapshot_quality_sell_rank_positive",
        ),
        Index(
            "ix_broker_branch_snapshot_quality_date_status",
            "expected_trade_date",
            "coverage_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    expected_trade_date: Mapped[date] = mapped_column(Date, index=True)
    provider_trade_date: Mapped[date | None] = mapped_column(
        Date,
        nullable=True,
        index=True,
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        index=True,
    )

    coverage_mode: Mapped[str] = mapped_column(String(32), index=True)
    buy_rank_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sell_rank_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    observed_branch_count: Mapped[int] = mapped_column(Integer, default=0)
    absence_semantics: Mapped[str] = mapped_column(String(40), index=True)
    coverage_status: Mapped[str] = mapped_column(String(32), index=True)
    fetch_status: Mapped[str] = mapped_column(String(40), index=True)
    source_contract_version: Mapped[str] = mapped_column(String(80), index=True)
    includes_block_trades: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    warnings_json: Mapped[str] = mapped_column(Text, default="[]")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class BrokerBranchBehaviorFeatureSnapshot(Base):
    __tablename__ = "broker_branch_behavior_feature_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "branch_identity_key",
            "scope_type",
            "scope_id",
            "as_of_trade_date",
            "lookback_sessions",
            "methodology_version",
            name="uq_broker_branch_behavior_feature_identity",
        ),
        CheckConstraint(
            "observation_count >= 0 AND eligible_initial_count >= 0 "
            "AND reobserved_count >= 0 AND opposite_observed_count >= 0 "
            "AND same_direction_observed_count >= 0 AND censored_count >= 0 "
            "AND session_count >= 0 AND stock_count >= 0",
            name="ck_broker_branch_behavior_counts_non_negative",
        ),
        CheckConstraint(
            "reobserved_count + censored_count = eligible_initial_count",
            name="ck_broker_branch_behavior_eligible_partition",
        ),
        CheckConstraint(
            "opposite_observed_count + same_direction_observed_count = "
            "reobserved_count",
            name="ck_broker_branch_behavior_reobserved_partition",
        ),
        Index(
            "ix_broker_branch_behavior_feature_latest",
            "source_id",
            "as_of_trade_date",
            "history_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )
    branch_identity_key: Mapped[str] = mapped_column(String(96), index=True)
    branch_code: Mapped[str] = mapped_column(String(20))
    scope_type: Mapped[str] = mapped_column(String(20))
    scope_id: Mapped[str] = mapped_column(String(64))
    as_of_trade_date: Mapped[date] = mapped_column(Date, index=True)
    lookback_sessions: Mapped[int] = mapped_column(Integer)
    methodology_version: Mapped[str] = mapped_column(String(80), index=True)

    observation_count: Mapped[int] = mapped_column(Integer, default=0)
    eligible_initial_count: Mapped[int] = mapped_column(Integer, default=0)
    reobserved_count: Mapped[int] = mapped_column(Integer, default=0)
    opposite_observed_count: Mapped[int] = mapped_column(Integer, default=0)
    same_direction_observed_count: Mapped[int] = mapped_column(Integer, default=0)
    censored_count: Mapped[int] = mapped_column(Integer, default=0)
    session_count: Mapped[int] = mapped_column(Integer, default=0)
    stock_count: Mapped[int] = mapped_column(Integer, default=0)
    gross_visible_lots: Mapped[int] = mapped_column(BigInteger, default=0)
    net_visible_lots: Mapped[int] = mapped_column(BigInteger, default=0)

    reappearance_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    reappearance_interval_low: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    reappearance_interval_high: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    reverse_given_reappearance_rate: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    reverse_interval_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    reverse_interval_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    same_direction_given_reappearance_rate: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    same_direction_interval_low: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    same_direction_interval_high: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    censored_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    censored_interval_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    censored_interval_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    gross_netting_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    observed_sequence_persistence: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    max_stock_observation_share: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )

    candidate_session_count: Mapped[int] = mapped_column(Integer, default=0)
    high_coverage_session_count: Mapped[int] = mapped_column(Integer, default=0)
    universe_count: Mapped[int] = mapped_column(Integer, default=0)
    min_session_coverage_ratio: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    coverage_status: Mapped[str] = mapped_column(String(40))
    history_status: Mapped[str] = mapped_column(String(40), index=True)
    calibration_status: Mapped[str] = mapped_column(String(40))
    decision_usable: Mapped[bool] = mapped_column(Boolean, default=False)

    source_as_of: Mapped[date | None] = mapped_column(Date, nullable=True)
    price_source_as_of: Mapped[date | None] = mapped_column(
        Date,
        nullable=True,
    )
    derived_as_of: Mapped[date] = mapped_column(Date, index=True)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    input_fingerprint: Mapped[str] = mapped_column(String(64))
    warnings_json: Mapped[str] = mapped_column(Text, default="[]")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class ShareholdingDistributionWeekly(Base):
    __tablename__ = "shareholding_distribution_weekly"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "stock_id",
            "data_date",
            "holding_level",
            name="uq_shareholding_source_stock_date_level",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=False,
        index=True,
    )

    data_date: Mapped[date] = mapped_column(Date, index=True)

    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)

    holding_level: Mapped[str] = mapped_column(String(20), index=True)
    holding_level_order: Mapped[int | None] = mapped_column(Integer, nullable=True)

    holder_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    share_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    share_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class MonthlyRevenue(Base):
    __tablename__ = "monthly_revenue"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "stock_id",
            "period",
            name="uq_monthly_revenue_source_stock_period",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=False,
        index=True,
    )

    report_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    period: Mapped[date] = mapped_column(Date, index=True)

    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    market: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    industry: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    monthly_revenue: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    previous_month_revenue: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    previous_year_month_revenue: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    month_over_month_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    year_over_year_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    cumulative_revenue: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    previous_year_cumulative_revenue: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cumulative_year_over_year_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class FinancialMetricQuarterly(Base):
    __tablename__ = "financial_metric_quarterly"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "stock_id",
            "fiscal_year",
            "quarter",
            name="uq_financial_metric_source_stock_year_quarter",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=False,
        index=True,
    )

    # Compatibility alias for source-declared publication dates. Never use fetch time here.
    report_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    released_at: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    filed_at: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    fiscal_year: Mapped[int] = mapped_column(Integer, index=True)
    quarter: Mapped[int] = mapped_column(Integer, index=True)
    period: Mapped[str] = mapped_column(String(12), index=True)

    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    market: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)

    revenue: Mapped[float | None] = mapped_column(Float, nullable=True)
    gross_profit: Mapped[float | None] = mapped_column(Float, nullable=True)
    operating_income: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_income: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_income_attributable_parent: Mapped[float | None] = mapped_column(Float, nullable=True)
    eps: Mapped[float | None] = mapped_column(Float, nullable=True)

    total_assets: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    parent_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    book_value_per_share: Mapped[float | None] = mapped_column(Float, nullable=True)

    roe: Mapped[float | None] = mapped_column(Float, nullable=True)
    roa: Mapped[float | None] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanFinancialFiling(Base):
    __tablename__ = "tw_financial_filing"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "stock_id",
            "source_document_id",
            "content_hash",
            name="uq_tw_financial_filing_source_document_version",
        ),
        Index(
            "ix_tw_financial_filing_stock_period_known",
            "stock_id",
            "period_end",
            "known_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )
    supersedes_filing_id: Mapped[int | None] = mapped_column(
        ForeignKey("tw_financial_filing.id"),
        nullable=True,
        index=True,
    )

    stock_id: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    source_document_id: Mapped[str] = mapped_column(String(160), nullable=False)
    source_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    filing_kind: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    fiscal_quarter: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    period_end: Mapped[date] = mapped_column(Date, nullable=False, index=True)

    announced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    filed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    provider_generated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    known_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    parser_version: Mapped[str] = mapped_column(String(80), nullable=False, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class TaiwanFinancialParseRun(Base):
    __tablename__ = "tw_financial_parse_run"

    __table_args__ = (
        UniqueConstraint(
            "filing_id",
            "parser_version",
            "output_hash",
            name="uq_tw_financial_parse_run_output",
        ),
        CheckConstraint(
            "parse_status IN ('succeeded', 'failed')",
            name="ck_tw_financial_parse_run_status",
        ),
        CheckConstraint(
            "review_status IN ('pending', 'approved', 'rejected', 'revoked')",
            name="ck_tw_financial_parse_run_review_status",
        ),
        CheckConstraint(
            "parse_status != 'succeeded' OR output_hash IS NOT NULL",
            name="ck_tw_financial_parse_run_success_hash",
        ),
        Index(
            "ix_tw_financial_parse_run_canonical_selection",
            "filing_id",
            "parse_status",
            "review_status",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    filing_id: Mapped[int] = mapped_column(
        ForeignKey("tw_financial_filing.id"),
        nullable=False,
        index=True,
    )
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )
    parser_version: Mapped[str] = mapped_column(
        String(80),
        nullable=False,
        index=True,
    )
    parsed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    parse_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="succeeded",
        index=True,
    )
    review_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        index=True,
    )
    output_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        index=True,
    )
    fact_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    diagnostics_json: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="{}",
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    reviewed_by: Mapped[str | None] = mapped_column(
        String(160),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class TaiwanFinancialParseRunReview(Base):
    __tablename__ = "tw_financial_parse_run_review"

    __table_args__ = (
        CheckConstraint(
            "decision IN ('approved', 'rejected', 'revoked')",
            name="ck_tw_financial_parse_run_review_decision",
        ),
        Index(
            "ix_tw_financial_parse_run_review_as_of",
            "parse_run_id",
            "decided_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    parse_run_id: Mapped[int] = mapped_column(
        ForeignKey("tw_financial_parse_run.id"),
        nullable=False,
        index=True,
    )
    decision: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        index=True,
    )
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    decided_by: Mapped[str] = mapped_column(String(160), nullable=False)
    output_hash_snapshot: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        index=True,
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )


class TaiwanFinancialStatementFact(Base):
    __tablename__ = "tw_financial_statement_fact"

    __table_args__ = (
        UniqueConstraint(
            "parse_run_id",
            "fact_key",
            name="uq_tw_financial_statement_fact_parse_run_key",
        ),
        CheckConstraint(
            "period_kind IN ('duration', 'instant')",
            name="ck_tw_financial_statement_fact_period_kind",
        ),
        CheckConstraint(
            "presentation_role IN ('current_period', 'comparative_period')",
            name="ck_tw_financial_statement_fact_presentation_role",
        ),
        CheckConstraint(
            "eps_kind IN ('basic', 'diluted', 'not_applicable')",
            name="ck_tw_financial_statement_fact_eps_kind",
        ),
        CheckConstraint(
            "source_restated_status IN ('confirmed', 'not_restated', 'unknown')",
            name="ck_tw_financial_statement_fact_restatement",
        ),
        Index(
            "ix_tw_financial_statement_fact_stock_metric_period",
            "stock_id",
            "metric_code",
            "period_end",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    filing_id: Mapped[int] = mapped_column(
        ForeignKey("tw_financial_filing.id"),
        nullable=False,
        index=True,
    )
    parse_run_id: Mapped[int] = mapped_column(
        ForeignKey("tw_financial_parse_run.id"),
        nullable=False,
        index=True,
    )
    stock_id: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    fact_key: Mapped[str] = mapped_column(String(180), nullable=False)
    metric_code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    source_label: Mapped[str] = mapped_column(String(240), nullable=False)
    source_value: Mapped[Decimal] = mapped_column(Numeric(30, 10), nullable=False)
    source_value_text: Mapped[str | None] = mapped_column(String(120), nullable=True)
    source_unit: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    unit_inference_source: Mapped[str | None] = mapped_column(Text, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)

    statement_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    period_kind: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    period_scope: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    period_start: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    period_end: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    months_covered: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    fiscal_quarter: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    consolidation_scope: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="unknown",
        index=True,
    )
    attribution_scope: Mapped[str] = mapped_column(
        String(60),
        nullable=False,
        default="not_applicable",
        index=True,
    )
    eps_kind: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="not_applicable",
        index=True,
    )
    presentation_role: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="current_period",
        index=True,
    )
    source_share_basis_id: Mapped[str | None] = mapped_column(
        String(160),
        nullable=True,
        index=True,
    )
    source_restated: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    source_restated_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="unknown",
        index=True,
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class TaiwanFinancialCorporateAction(Base):
    __tablename__ = "tw_financial_corporate_action"

    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "stock_id",
            "action_type",
            "effective_date",
            "adjustment_purpose",
            "source_document_id",
            name="uq_tw_financial_corporate_action_source_identity",
        ),
        CheckConstraint(
            "adjustment_purpose IN "
            "('price_series', 'per_share_financials', 'shares_outstanding', "
            "'informational_only')",
            name="ck_tw_financial_corporate_action_purpose",
        ),
        CheckConstraint(
            "status IN ('confirmed', 'unverified', 'disputed', 'revoked')",
            name="ck_tw_financial_corporate_action_status",
        ),
        Index(
            "ix_tw_financial_corporate_action_stock_effective",
            "stock_id",
            "effective_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )
    stock_id: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    action_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    announced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    record_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    old_share_basis: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    new_share_basis: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    adjustment_ratio: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    adjustment_purpose: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        index=True,
    )
    source_document_id: Mapped[str] = mapped_column(String(160), nullable=False)
    source_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="unverified",
        index=True,
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class TaiwanFinancialNormalizedFact(Base):
    __tablename__ = "tw_financial_normalized_fact"

    __table_args__ = (
        UniqueConstraint(
            "source_fact_id",
            "comparison_basis_id",
            "normalization_version",
            "normalization_mode",
            name="uq_tw_financial_normalized_fact_version",
        ),
        CheckConstraint(
            "normalization_status IN "
            "('normalized', 'unchanged', 'blocked', 'disputed', 'not_applicable')",
            name="ck_tw_financial_normalized_fact_status",
        ),
        CheckConstraint(
            "normalization_mode IN ('current_comparable', 'as_reported_as_of')",
            name="ck_tw_financial_normalized_fact_mode",
        ),
        Index(
            "ix_tw_financial_normalized_fact_basis_status",
            "comparison_basis_id",
            "normalization_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_fact_id: Mapped[int] = mapped_column(
        ForeignKey("tw_financial_statement_fact.id"),
        nullable=False,
        index=True,
    )
    comparison_basis_id: Mapped[str] = mapped_column(
        String(160),
        nullable=False,
        index=True,
    )
    normalization_mode: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        index=True,
    )
    normalized_value: Mapped[Decimal | None] = mapped_column(
        Numeric(30, 10),
        nullable=True,
    )
    normalized_unit: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
        index=True,
    )
    adjustment_factor: Mapped[Decimal | None] = mapped_column(
        Numeric(24, 10),
        nullable=True,
    )
    normalization_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        index=True,
    )
    normalization_version: Mapped[str] = mapped_column(
        String(80),
        nullable=False,
        index=True,
    )
    derived_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    decision_usable: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
    )
    issue_codes_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    lineage_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class TaiwanFinancialBasisAssessment(Base):
    __tablename__ = "tw_financial_basis_assessment"

    __table_args__ = (
        UniqueConstraint(
            "stock_id",
            "normalization_mode",
            "assessment_type",
            "evidence_package_hash",
            name="uq_tw_financial_basis_assessment_evidence",
        ),
        CheckConstraint(
            "normalization_mode IN ('current_comparable', 'as_reported_as_of')",
            name="ck_tw_financial_basis_assessment_mode",
        ),
        CheckConstraint(
            "outcome IN ('blocked', 'resolved', 'revoked')",
            name="ck_tw_financial_basis_assessment_outcome",
        ),
        Index(
            "ix_tw_financial_basis_assessment_active",
            "stock_id",
            "normalization_mode",
            "assessment_type",
            "reviewed_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=True,
        index=True,
    )
    stock_id: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    normalization_mode: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        index=True,
    )
    assessment_type: Mapped[str] = mapped_column(
        String(60),
        nullable=False,
        index=True,
    )
    outcome: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        index=True,
    )
    effective_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    issue_code: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        index=True,
    )
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    resolution_requirements_json: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="[]",
    )
    evidence_package_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
    )
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False)
    known_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    reviewed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    reviewed_by: Mapped[str] = mapped_column(String(160), nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class PortfolioReceipt(Base):
    """One committed operation and its outcome. Revision is local to this database."""

    __tablename__ = "portfolio_receipt"
    observation_accepted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    before_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    __table_args__ = (Index("ix_portfolio_receipt_scope", "market", "account_ref", "revision"),)

    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(180), unique=True)
    kind: Mapped[str] = mapped_column(String(32))
    market: Mapped[str] = mapped_column(String(10))
    account_ref: Mapped[str] = mapped_column(String(128))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    evidence_json: Mapped[str] = mapped_column(Text)
    result_json: Mapped[str] = mapped_column(Text)


class PortfolioHolding(Base):
    __tablename__ = "portfolio_holding"

    account_ref: Mapped[str] = mapped_column(String(128), default="unbound", server_default="unbound")
    position_type: Mapped[str] = mapped_column(String(32), default="cash", server_default="legacy_unclassified")
    side: Mapped[str] = mapped_column(String(12), default="long", server_default="long")
    quantity_unit: Mapped[str] = mapped_column(String(16), default="SHARES", server_default="SHARES")
    revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    reconciliation_status: Mapped[str] = mapped_column(String(40), default="unconfirmed", server_default="unconfirmed")
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")

    __table_args__ = (
        UniqueConstraint(
            "account_ref", "market", "symbol", "position_type", "side",
            name="uq_portfolio_position",
        ),
        Index("ix_portfolio_holding_market_symbol", "market", "symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    market: Mapped[str] = mapped_column(String(10), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    symbol_name: Mapped[str | None] = mapped_column(String(240), nullable=True)

    quantity: Mapped[float] = mapped_column(Float)
    cost_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str] = mapped_column(String(10), index=True)
    source: Mapped[str] = mapped_column(String(40), default="manual", index=True)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[str | None] = mapped_column(Text, nullable=True)
    strategy_horizon: Mapped[str | None] = mapped_column(String(40), nullable=True)
    opened_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)




class StockMaster(Base):
    __tablename__ = "stock_master"

    __table_args__ = (
        UniqueConstraint(
            "stock_id",
            name="uq_stock_master_stock_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    stock_id: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)

    market: Mapped[str] = mapped_column(String(50), default="unknown", index=True)
    instrument_type: Mapped[str] = mapped_column(String(50), default="unknown", index=True)
    industry: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    category: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanEtfProfile(Base):
    __tablename__ = "taiwan_etf_profile"

    __table_args__ = (
        UniqueConstraint("stock_id", name="uq_taiwan_etf_profile_stock_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    stock_id: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    market: Mapped[str] = mapped_column(String(20), default="TWSE", index=True)
    report_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    fund_short_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    fund_name: Mapped[str | None] = mapped_column(String(320), nullable=True)
    fund_name_en: Mapped[str | None] = mapped_column(String(320), nullable=True)
    fund_type: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    benchmark_name: Mapped[str | None] = mapped_column(String(320), nullable=True)
    is_customized_index: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    investment_scope: Mapped[str | None] = mapped_column(Text, nullable=True)
    has_performance_benchmark: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    performance_benchmark_name: Mapped[str | None] = mapped_column(String(320), nullable=True)
    has_foreign_components: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    tax_id: Mapped[str | None] = mapped_column(String(20), nullable=True)
    established_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    listed_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    fund_manager: Mapped[str | None] = mapped_column(String(160), nullable=True)
    issued_units: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    custodian: Mapped[str | None] = mapped_column(String(160), nullable=True)
    issuer_name: Mapped[str | None] = mapped_column(String(240), nullable=True)

    source: Mapped[str] = mapped_column(String(80), default="twse_openapi", index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanEtfNavDaily(Base):
    __tablename__ = "taiwan_etf_nav_daily"

    __table_args__ = (
        UniqueConstraint(
            "stock_id",
            "nav_date",
            name="uq_taiwan_etf_nav_daily_stock_date",
        ),
        Index(
            "ix_taiwan_etf_nav_daily_stock_date",
            "stock_id",
            "nav_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    nav_date: Mapped[date] = mapped_column(Date, index=True)
    issuer_name: Mapped[str | None] = mapped_column(String(240), nullable=True)
    fund_name: Mapped[str | None] = mapped_column(String(320), nullable=True)

    nav: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    previous_nav: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    nav_change: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    nav_change_pct: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    close_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    premium_discount_pct: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)

    benchmark_name: Mapped[str | None] = mapped_column(String(320), nullable=True)
    benchmark_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    benchmark_close: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    benchmark_previous_close: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    benchmark_change: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    benchmark_change_pct: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)

    source: Mapped[str] = mapped_column(String(80), default="mops", index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanEtfPcfSnapshot(Base):
    __tablename__ = "taiwan_etf_pcf_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "stock_id",
            "effective_date",
            name="uq_taiwan_etf_pcf_snapshot_stock_date",
        ),
        Index(
            "ix_taiwan_etf_pcf_snapshot_stock_date",
            "stock_id",
            "effective_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    effective_date: Mapped[date] = mapped_column(Date, index=True)
    reference_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    fund_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    fund_name: Mapped[str | None] = mapped_column(String(320), nullable=True)
    full_name: Mapped[str | None] = mapped_column(String(480), nullable=True)
    name_en: Mapped[str | None] = mapped_column(String(480), nullable=True)
    total_net_assets: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    issued_units: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    unit_nav: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    creation_unit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    estimated_creation_value: Mapped[Decimal | None] = mapped_column(
        Numeric(24, 6), nullable=True
    )
    estimated_cash_component: Mapped[Decimal | None] = mapped_column(
        Numeric(24, 6), nullable=True
    )
    unit_change: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    actual_cash_component: Mapped[Decimal | None] = mapped_column(
        Numeric(24, 6), nullable=True
    )
    redemption_method: Mapped[str] = mapped_column(String(40), default="unknown", index=True)
    source_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    source: Mapped[str] = mapped_column(String(80), default="yuanta_etfs", index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TaiwanEtfPcfComponent(Base):
    __tablename__ = "taiwan_etf_pcf_component"

    __table_args__ = (
        UniqueConstraint(
            "snapshot_id",
            "order_index",
            name="uq_taiwan_etf_pcf_component_snapshot_order",
        ),
        Index(
            "ix_taiwan_etf_pcf_component_snapshot_asset",
            "snapshot_id",
            "asset_type",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("taiwan_etf_pcf_snapshot.id", ondelete="CASCADE"),
        index=True,
    )
    source_section: Mapped[str] = mapped_column(String(40), index=True)
    asset_type: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(80), index=True)
    name: Mapped[str | None] = mapped_column(String(320), nullable=True)
    name_en: Mapped[str | None] = mapped_column(String(480), nullable=True)
    contract_month: Mapped[str | None] = mapped_column(String(20), nullable=True)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    weight_pct: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    cash_in_lieu: Mapped[str | None] = mapped_column(String(20), nullable=True)
    minimum_creation: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    order_index: Mapped[int] = mapped_column(Integer)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TaiwanEtfInavSnapshot(Base):
    __tablename__ = "taiwan_etf_inav_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "stock_id",
            "observed_at",
            name="uq_taiwan_etf_inav_snapshot_stock_time",
        ),
        Index(
            "ix_taiwan_etf_inav_snapshot_stock_time",
            "stock_id",
            "observed_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    fund_short_name: Mapped[str | None] = mapped_column(String(320), nullable=True)
    investment_area: Mapped[str | None] = mapped_column(String(20), nullable=True)
    estimated_nav: Mapped[Decimal] = mapped_column(Numeric(20, 6))
    nav_change: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    market_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    price_change: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    premium_discount_pct: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 6).with_variant(Numeric(), "postgresql"), nullable=True
    )

    source: Mapped[str] = mapped_column(String(80), default="yuanta_etfs", index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class StockProfile(Base):
    __tablename__ = "stock_profile"

    __table_args__ = (
        UniqueConstraint(
            "stock_id",
            name="uq_stock_profile_stock_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )

    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=False,
        index=True,
    )

    report_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    stock_id: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    company_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    short_name: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    market: Mapped[str] = mapped_column(String(50), default="TWSE", index=True)
    industry: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    listed_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    established_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    paid_in_capital: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    issued_shares: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    private_placement_shares: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    preferred_shares: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    chairman: Mapped[str | None] = mapped_column(String(120), nullable=True)
    general_manager: Mapped[str | None] = mapped_column(String(120), nullable=True)
    spokesman: Mapped[str | None] = mapped_column(String(120), nullable=True)
    spokesman_title: Mapped[str | None] = mapped_column(String(120), nullable=True)

    phone: Mapped[str | None] = mapped_column(String(80), nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    website: Mapped[str | None] = mapped_column(Text, nullable=True)
    email: Mapped[str | None] = mapped_column(String(160), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USStockMaster(Base):
    __tablename__ = "us_stock_master"

    __table_args__ = (
        UniqueConstraint(
            "symbol",
            name="uq_us_stock_master_symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    symbol: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    security_name: Mapped[str | None] = mapped_column(String(240).with_variant(String(), "postgresql"), nullable=True)

    exchange: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    asset_type: Mapped[str] = mapped_column(String(40), default="unknown", index=True)
    listing_source: Mapped[str] = mapped_column(String(40), default="nasdaq_trader", index=True)

    market_category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    financial_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    cqs_symbol: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    nasdaq_symbol: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)

    cik: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    sec_company_name: Mapped[str | None] = mapped_column(String(240), nullable=True)

    is_etf: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    is_test_issue: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    round_lot_size: Mapped[int | None] = mapped_column(Integer, nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USDailyPrice(Base):
    __tablename__ = "us_daily_price"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "trade_date",
            name="uq_us_daily_price_provider_symbol_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    currency: Mapped[str] = mapped_column(String(10), default="USD", index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    adjusted_close: Mapped[float | None] = mapped_column(Float, nullable=True)

    trade_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dividend_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    split_coefficient: Mapped[float | None] = mapped_column(Float, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    # Exact canonical shares; legacy integer remains null for fractional values.
    trade_volume_decimal: Mapped[str | None] = mapped_column(String(64), nullable=True)

    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_registry.id"), nullable=True, index=True
    )
    raw_result_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_fetch_result.id"), nullable=True, index=True
    )
    authority: Mapped[str | None] = mapped_column(String(32), nullable=True)
    raw_contract_version: Mapped[str | None] = mapped_column(String(96), nullable=True)
    event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finalization: Mapped[str | None] = mapped_column(String(32), nullable=True)
    price_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)
    volume_unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    volume_status: Mapped[str | None] = mapped_column(String(32), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class TaiwanIssuedSharesDaily(Base):
    __tablename__ = "taiwan_issued_shares_daily"

    __table_args__ = (
        UniqueConstraint(
            "market",
            "stock_id",
            "trade_date",
            name="uq_tw_issued_shares_market_stock_date",
        ),
        Index(
            "ix_tw_issued_shares_market_date_stock",
            "market",
            "trade_date",
            "stock_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"),
        nullable=False,
        index=True,
    )
    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"),
        nullable=False,
        index=True,
    )
    market: Mapped[str] = mapped_column(String(20), index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    issued_shares: Mapped[int] = mapped_column(BigInteger)
    authority: Mapped[str] = mapped_column(String(32), default="exchange", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class USQuoteSnapshot(Base):
    __tablename__ = "us_quote_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "event_at",
            name="uq_us_quote_snapshot_provider_symbol_event",
        ),
        Index(
            "ix_us_quote_snapshot_symbol_event",
            "symbol",
            "event_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_registry.id"), nullable=False, index=True
    )
    raw_result_id: Mapped[int] = mapped_column(
        ForeignKey("raw_fetch_result.id"), nullable=False, index=True
    )

    provider: Mapped[str] = mapped_column(String(40), index=True)
    source: Mapped[str] = mapped_column(String(128), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    venue: Mapped[str] = mapped_column(String(40), index=True)
    instrument_type: Mapped[str] = mapped_column(String(24))
    trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    currency: Mapped[str | None] = mapped_column(String(10), nullable=True)
    observation_state: Mapped[str] = mapped_column(String(32))
    trade_state: Mapped[str] = mapped_column(String(32))
    last_trade_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_trade_quantity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cumulative_quantity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    provider_timeframe: Mapped[str | None] = mapped_column(String(32), nullable=True)

    authority: Mapped[str] = mapped_column(String(32))
    raw_contract_version: Mapped[str] = mapped_column(String(96))
    raw_payload_hash: Mapped[str] = mapped_column(String(128), index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class JPStockMaster(Base):
    __tablename__ = "jp_stock_master"

    __table_args__ = (
        UniqueConstraint(
            "symbol",
            name="uq_jp_stock_master_symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    symbol: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    local_code: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    security_name: Mapped[str | None] = mapped_column(String(240), nullable=True)

    exchange: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    market_segment: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    sector_33_code: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    sector_33_name: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    sector_17_code: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    sector_17_name: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    size_code: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    size_name: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    asset_type: Mapped[str] = mapped_column(String(40), default="unknown", index=True)
    listing_source: Mapped[str] = mapped_column(String(40), default="discovered_yahoo_chart", index=True)
    currency: Mapped[str] = mapped_column(String(10), default="JPY", index=True)
    exchange_timezone_name: Mapped[str | None] = mapped_column(String(80), nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class JPDailyPrice(Base):
    __tablename__ = "jp_daily_price"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "trade_date",
            name="uq_jp_daily_price_provider_symbol_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    currency: Mapped[str] = mapped_column(String(10), default="JPY", index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    adjusted_close: Mapped[float | None] = mapped_column(Float, nullable=True)

    trade_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class JPBarEvidence(Base):
    """Immutable JP canonical bar revisions; raw payloads live in RawFetchResult."""

    __tablename__ = "jp_bar_evidence"
    __table_args__ = (
        UniqueConstraint("observation_id", name="uq_jp_bar_evidence_observation"),
        Index("ix_jp_bar_evidence_read", "symbol", "venue", "interval", "trade_date", "available_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    observation_id: Mapped[str] = mapped_column(String(128))
    symbol: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str] = mapped_column(String(32))
    instrument_type: Mapped[str] = mapped_column(String(24))
    provider: Mapped[str] = mapped_column(String(64))
    interval: Mapped[str] = mapped_column(String(16))
    trade_date: Mapped[date] = mapped_column(Date)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    price_basis: Mapped[str] = mapped_column(String(24))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    raw_result_id: Mapped[int] = mapped_column(ForeignKey("raw_fetch_result.id"))
    observation_json: Mapped[str] = mapped_column(Text)


class JPCompanyFundamental(Base):
    __tablename__ = "jp_company_fundamental"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            name="uq_jp_company_fundamental_provider_symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    company_name: Mapped[str | None] = mapped_column(String(240), nullable=True)
    exchange: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    sector: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    industry: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    currency: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)

    market_cap: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    enterprise_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trailing_pe: Mapped[float | None] = mapped_column(Float, nullable=True)
    forward_pe: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_to_book: Mapped[float | None] = mapped_column(Float, nullable=True)
    dividend_yield: Mapped[float | None] = mapped_column(Float, nullable=True)
    beta: Mapped[float | None] = mapped_column(Float, nullable=True)

    disclosed_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    fiscal_period: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    fiscal_year_end: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    document_type: Mapped[str | None] = mapped_column(String(120), nullable=True)

    eps_ttm: Mapped[float | None] = mapped_column(Float, nullable=True)
    forward_eps: Mapped[float | None] = mapped_column(Float, nullable=True)
    revenue_ttm: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    net_sales: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    operating_profit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ordinary_profit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    profit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    forecast_net_sales: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    forecast_operating_profit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    forecast_ordinary_profit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    forecast_profit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gross_margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    operating_margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    profit_margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    return_on_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    return_on_assets: Mapped[float | None] = mapped_column(Float, nullable=True)
    revenue_growth: Mapped[float | None] = mapped_column(Float, nullable=True)
    earnings_growth: Mapped[float | None] = mapped_column(Float, nullable=True)

    total_assets: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    equity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    equity_to_asset_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_cash: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_debt: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    operating_cash_flow: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    investing_cash_flow: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    financing_cash_flow: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    debt_to_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    current_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    quick_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    shares_outstanding: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    book_value: Mapped[float | None] = mapped_column(Float, nullable=True)

    earnings_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    ex_dividend_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class JPMarginInterest(Base):
    __tablename__ = "jp_margin_interest"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "report_date",
            name="uq_jp_margin_interest_provider_symbol_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    report_date: Mapped[date] = mapped_column(Date, index=True)

    short_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    long_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    short_negotiable_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    long_negotiable_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    short_standardized_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    long_standardized_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    issue_type: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class JPInvestorType(Base):
    __tablename__ = "jp_investor_type"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "section",
            "published_date",
            "start_date",
            "end_date",
            name="uq_jp_investor_type_provider_section_period",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    section: Mapped[str] = mapped_column(String(80), index=True)
    published_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    proprietary_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    proprietary_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    proprietary_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    proprietary_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    broker_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    broker_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    broker_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    broker_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    total_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_traded: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    individual_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    individual_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    individual_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    individual_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    foreign_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    foreign_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    foreign_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    foreign_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    investment_trust_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    investment_trust_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    investment_trust_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    investment_trust_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    trust_bank_sell: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trust_bank_buy: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trust_bank_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trust_bank_balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class JPWatchlistGroup(Base):
    __tablename__ = "jp_watchlist_group"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("jp_watchlist_group.id"),
        nullable=True,
        index=True,
    )

    group_name: Mapped[str] = mapped_column(String(120), index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    sort_order: Mapped[int] = mapped_column(Integer, default=100, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class JPWatchlistItem(Base):
    __tablename__ = "jp_watchlist_item"

    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "symbol",
            name="uq_jp_watchlist_item_group_symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    group_id: Mapped[int] = mapped_column(
        ForeignKey("jp_watchlist_group.id"),
        nullable=False,
        index=True,
    )

    symbol: Mapped[str] = mapped_column(String(32), index=True)

    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=100, index=True)

    tags: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KRBarEvidence(Base):
    """Immutable receipt-backed KR bars; legacy price tables remain untouched."""

    __tablename__ = "kr_bar_evidence"
    __table_args__ = (
        UniqueConstraint("observation_id", name="uq_kr_bar_evidence_observation"),
        Index("ix_kr_bar_evidence_read", "symbol", "venue", "interval", "trade_date", "available_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    observation_id: Mapped[str] = mapped_column(String(128))
    symbol: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(64))
    interval: Mapped[str] = mapped_column(String(16))
    trade_date: Mapped[date] = mapped_column(Date)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    raw_result_id: Mapped[int] = mapped_column(ForeignKey("raw_fetch_result.id"))
    observation_json: Mapped[str] = mapped_column(Text)
    observation_hash: Mapped[str] = mapped_column(String(64))


class KRStockMaster(Base):
    __tablename__ = "kr_stock_master"

    __table_args__ = (
        UniqueConstraint(
            "symbol",
            name="uq_kr_stock_master_symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    symbol: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    local_code: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    security_name: Mapped[str | None] = mapped_column(String(240), nullable=True)
    security_name_kr: Mapped[str | None] = mapped_column(String(240), nullable=True)

    exchange: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    market_segment: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    sector: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    industry: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    asset_type: Mapped[str] = mapped_column(String(40), default="unknown", index=True)
    listing_source: Mapped[str] = mapped_column(String(40), default="krx_data", index=True)
    currency: Mapped[str] = mapped_column(String(10), default="KRW", index=True)
    exchange_timezone_name: Mapped[str | None] = mapped_column(String(80), nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KRDailyPrice(Base):
    __tablename__ = "kr_daily_price"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "trade_date",
            name="uq_kr_daily_price_provider_symbol_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    currency: Mapped[str] = mapped_column(String(10), default="KRW", index=True)

    open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    adjusted_close: Mapped[float | None] = mapped_column(Float, nullable=True)

    price_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    trade_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trade_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    market_cap: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    listed_shares: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KRMarketIndex(Base):
    __tablename__ = "kr_market_index"

    __table_args__ = (
        UniqueConstraint(
            "index_id",
            name="uq_kr_market_index_index_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    index_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    provider_symbol: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(160))
    short_name: Mapped[str] = mapped_column(String(80))
    name_kr: Mapped[str | None] = mapped_column(String(160), nullable=True)
    market_segment: Mapped[str] = mapped_column(String(80), index=True)
    index_family: Mapped[str] = mapped_column(String(80), index=True)
    provider: Mapped[str] = mapped_column(String(40), default="naver_sise_index", index=True)
    currency: Mapped[str] = mapped_column(String(10), default="KRW", index=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    exchange_timezone_name: Mapped[str] = mapped_column(String(80), default="Asia/Seoul")
    sort_order: Mapped[int] = mapped_column(Integer, default=100, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KRIndexDailyPrice(Base):
    __tablename__ = "kr_index_daily_price"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "index_id",
            "trade_date",
            name="uq_kr_index_daily_provider_index_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    index_id: Mapped[str] = mapped_column(String(32), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    currency: Mapped[str] = mapped_column(String(10), default="KRW", index=True)

    open_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_value: Mapped[float | None] = mapped_column(Float, nullable=True)

    price_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    trade_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KRCompanyFundamental(Base):
    __tablename__ = "kr_company_fundamental"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "fiscal_year",
            "report_code",
            "statement_name",
            "account_name",
            name="uq_kr_company_fundamental_provider_symbol_account",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    corp_code: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    stock_code: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    company_name: Mapped[str | None] = mapped_column(String(240), nullable=True)

    fiscal_year: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    report_code: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    report_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    statement_name: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    account_name: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    account_id: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)

    current_amount: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    previous_amount: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)
    disclosed_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    receipt_no: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KRInvestorTradeDaily(Base):
    __tablename__ = "kr_investor_trade_daily"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "trade_date",
            "investor_type",
            name="uq_kr_investor_trade_provider_symbol_date_type",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    investor_type: Mapped[str] = mapped_column(String(80), index=True)
    buy_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sell_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    net_buy_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    buy_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sell_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    net_buy_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KRWatchlistGroup(Base):
    __tablename__ = "kr_watchlist_group"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("kr_watchlist_group.id"),
        nullable=True,
        index=True,
    )

    group_name: Mapped[str] = mapped_column(String(120), index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    sort_order: Mapped[int] = mapped_column(Integer, default=100, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KRWatchlistItem(Base):
    __tablename__ = "kr_watchlist_item"

    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "symbol",
            name="uq_kr_watchlist_item_group_symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    group_id: Mapped[int] = mapped_column(
        ForeignKey("kr_watchlist_group.id"),
        nullable=False,
        index=True,
    )

    symbol: Mapped[str] = mapped_column(String(32), index=True)

    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=100, index=True)

    tags: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSecCompanyFact(Base):
    __tablename__ = "us_sec_company_fact"

    __table_args__ = (
        UniqueConstraint(
            "fact_key",
            name="uq_us_sec_company_fact_key",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    fact_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    cik: Mapped[str] = mapped_column(String(20), index=True)
    symbol: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    entity_name: Mapped[str | None] = mapped_column(String(240), nullable=True)

    taxonomy: Mapped[str] = mapped_column(String(40), index=True)
    tag: Mapped[str] = mapped_column(String(160).with_variant(String(), "postgresql"), index=True)
    label: Mapped[str | None] = mapped_column(String(240), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    unit: Mapped[str] = mapped_column(String(80), index=True)

    fiscal_year: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    fiscal_period: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    form: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    filed_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    period_start_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    period_end_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    accession_number: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    frame: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)

    value_numeric: Mapped[float | None] = mapped_column(Float, nullable=True)
    value_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSecDatasetRelease(Base):
    __tablename__ = "us_sec_dataset_release"

    __table_args__ = (
        UniqueConstraint(
            "dataset_code",
            "period_key",
            "source_sha256",
            name="uq_us_sec_dataset_release_identity",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    dataset_code: Mapped[str] = mapped_column(String(60), index=True)
    period_key: Mapped[str] = mapped_column(String(40), index=True)
    source_url: Mapped[str] = mapped_column(Text)
    source_sha256: Mapped[str] = mapped_column(String(64), index=True)
    source_size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    downloaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    schema_version: Mapped[str | None] = mapped_column(String(80), nullable=True)
    parser_version: Mapped[str | None] = mapped_column(String(80), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="discovered", index=True)
    source_row_counts_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    persisted_row_counts_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    quarantined_row_counts_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSecIngestionCheckpoint(Base):
    __tablename__ = "us_sec_ingestion_checkpoint"

    __table_args__ = (
        UniqueConstraint(
            "dataset_release_id",
            "stage_code",
            "partition_key",
            name="uq_us_sec_ingestion_checkpoint_stage",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    dataset_release_id: Mapped[int] = mapped_column(
        ForeignKey("us_sec_dataset_release.id"),
        index=True,
    )
    stage_code: Mapped[str] = mapped_column(String(60), index=True)
    partition_key: Mapped[str] = mapped_column(String(120), default="all", index=True)
    cursor_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSec13FWarehousePartition(Base):
    __tablename__ = "us_sec_13f_warehouse_partition"

    __table_args__ = (
        UniqueConstraint(
            "dataset_release_id",
            name="uq_us_sec_13f_warehouse_partition_release",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    dataset_release_id: Mapped[int] = mapped_column(
        ForeignKey("us_sec_dataset_release.id"), unique=True, index=True
    )
    period_key: Mapped[str] = mapped_column(String(40), index=True)
    source_sha256: Mapped[str] = mapped_column(String(64), index=True)
    holdings_path: Mapped[str] = mapped_column(Text)
    holdings_sha256: Mapped[str] = mapped_column(String(64), index=True)
    row_count: Mapped[int] = mapped_column(BigInteger, default=0)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    distinct_cusip_count: Mapped[int] = mapped_column(Integer, default=0)
    total_reported_value_usd_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="staged", index=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSec13FManager(Base):
    __tablename__ = "us_sec_13f_manager"

    __table_args__ = (UniqueConstraint("cik", name="uq_us_sec_13f_manager_cik"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    cik: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(240), index=True)
    form13f_file_number: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)
    address_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    first_seen_release_id: Mapped[int | None] = mapped_column(
        ForeignKey("us_sec_dataset_release.id"), nullable=True, index=True
    )
    last_seen_release_id: Mapped[int | None] = mapped_column(
        ForeignKey("us_sec_dataset_release.id"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSec13FFiling(Base):
    __tablename__ = "us_sec_13f_filing"

    __table_args__ = (
        UniqueConstraint(
            "dataset_release_id",
            "accession_number",
            name="uq_us_sec_13f_filing_release_accession",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    dataset_release_id: Mapped[int] = mapped_column(
        ForeignKey("us_sec_dataset_release.id"), index=True
    )
    manager_id: Mapped[int] = mapped_column(ForeignKey("us_sec_13f_manager.id"), index=True)
    accession_number: Mapped[str] = mapped_column(String(40), index=True)
    submission_type: Mapped[str] = mapped_column(String(12), index=True)
    filing_date: Mapped[date] = mapped_column(Date, index=True)
    period_of_report: Mapped[date] = mapped_column(Date, index=True)
    report_calendar_or_quarter: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    is_amendment: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    amendment_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    amendment_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    report_type: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    form13f_file_number: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)
    other_included_managers_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    table_entry_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    table_value_total_raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    table_value_unit: Mapped[str | None] = mapped_column(String(30), nullable=True)
    table_value_total_usd_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_confidential_omitted: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    is_notice_only: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    effective_status: Mapped[str] = mapped_column(String(30), default="as_filed", index=True)
    supersedes_accession_number: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    source_url: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSec13FOtherManager(Base):
    __tablename__ = "us_sec_13f_other_manager"

    __table_args__ = (
        UniqueConstraint(
            "filing_id",
            "source_row_sequence",
            name="uq_us_sec_13f_other_manager_source_row",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    filing_id: Mapped[int] = mapped_column(ForeignKey("us_sec_13f_filing.id"), index=True)
    source_row_sequence: Mapped[int] = mapped_column(Integer)
    sequence_number: Mapped[int] = mapped_column(Integer)
    cik: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    form13f_file_number: Mapped[str | None] = mapped_column(String(30), nullable=True)
    name: Mapped[str] = mapped_column(String(240), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class USSecurityIdentifierMap(Base):
    __tablename__ = "us_security_identifier_map"

    __table_args__ = (
        UniqueConstraint(
            "identifier_type",
            "identifier_value",
            "mapping_version",
            name="uq_us_security_identifier_map_version",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    identifier_type: Mapped[str] = mapped_column(String(20), index=True)
    identifier_value: Mapped[str] = mapped_column(String(80), index=True)
    mapping_version: Mapped[str] = mapped_column(String(80), index=True)
    figi: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    composite_figi: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    share_class_figi: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    symbol: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    issuer_cik: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    exchange_code: Mapped[str | None] = mapped_column(String(20).with_variant(String(), "postgresql"), nullable=True)
    market_sector: Mapped[str | None] = mapped_column(String(40), nullable=True)
    security_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    security_type2: Mapped[str | None] = mapped_column(String(80), nullable=True)
    mapping_source: Mapped[str] = mapped_column(String(40), index=True)
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    confidence: Mapped[str] = mapped_column(String(20), default="unverified", index=True)
    manual_override: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    evidence_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSec13FSymbolQuarter(Base):
    __tablename__ = "us_sec_13f_symbol_quarter"

    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "report_quarter",
            "mapping_version",
            "source_release_id",
            name="uq_us_sec_13f_symbol_quarter_projection",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    issuer_cik: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    report_quarter: Mapped[str] = mapped_column(String(12), index=True)
    report_period_end: Mapped[date] = mapped_column(Date, index=True)
    mapping_version: Mapped[str] = mapped_column(String(80), index=True)
    source_release_id: Mapped[int] = mapped_column(
        ForeignKey("us_sec_dataset_release.id"), index=True
    )
    reporting_manager_count: Mapped[int] = mapped_column(Integer, default=0)
    reported_row_count: Mapped[int] = mapped_column(Integer, default=0)
    reported_long_shares_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    reported_long_value_usd_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    reported_put_value_usd_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    reported_call_value_usd_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_manager_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    increased_manager_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reduced_manager_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exited_manager_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mapping_row_coverage: Mapped[float] = mapped_column(Float, default=0.0)
    mapping_value_coverage: Mapped[float] = mapped_column(Float, default=0.0)
    unresolved_row_count: Mapped[int] = mapped_column(Integer, default=0)
    unresolved_value_usd_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="partial", index=True)
    limitations_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    top_managers_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class USSecOwnershipSyncState(Base):
    __tablename__ = "us_sec_ownership_sync_state"

    __table_args__ = (
        UniqueConstraint("symbol", name="uq_us_sec_ownership_sync_state_symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    symbol: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    issuer_cik: Mapped[str] = mapped_column(String(20), index=True)
    status: Mapped[str] = mapped_column(String(30), default="missing", index=True)
    latest_accession_number: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    latest_filing_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    warning_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSecOwnershipFiling(Base):
    __tablename__ = "us_sec_ownership_filing"

    __table_args__ = (
        UniqueConstraint("accession_number", name="uq_us_sec_ownership_filing_accession"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    dataset_release_id: Mapped[int | None] = mapped_column(
        ForeignKey("us_sec_dataset_release.id"),
        nullable=True,
        index=True,
    )
    accession_number: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    form_type: Mapped[str] = mapped_column(String(12), index=True)
    schema_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    issuer_cik: Mapped[str] = mapped_column(String(20), index=True)
    issuer_name: Mapped[str] = mapped_column(String(240))
    issuer_trading_symbol: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    period_of_report: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    original_submission_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    filing_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    is_amendment: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    supersedes_accession_number: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    aff10b5_one: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_url: Mapped[str] = mapped_column(Text)
    source_sha256: Mapped[str] = mapped_column(String(64), index=True)
    parser_version: Mapped[str] = mapped_column(String(80))
    issue_codes_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSecReportingOwner(Base):
    __tablename__ = "us_sec_reporting_owner"

    __table_args__ = (
        UniqueConstraint("cik", name="uq_us_sec_reporting_owner_cik"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    cik: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(240), index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSecFilingReportingOwner(Base):
    __tablename__ = "us_sec_filing_reporting_owner"

    __table_args__ = (
        UniqueConstraint(
            "filing_id",
            "reporting_owner_id",
            name="uq_us_sec_filing_reporting_owner_link",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    filing_id: Mapped[int] = mapped_column(ForeignKey("us_sec_ownership_filing.id"), index=True)
    reporting_owner_id: Mapped[int] = mapped_column(ForeignKey("us_sec_reporting_owner.id"), index=True)
    is_director: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_officer: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_ten_percent_owner: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_other: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    officer_title: Mapped[str | None] = mapped_column(String(240), nullable=True)
    other_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USSecOwnershipTransaction(Base):
    __tablename__ = "us_sec_ownership_transaction"

    __table_args__ = (
        UniqueConstraint(
            "filing_id",
            "row_sequence",
            name="uq_us_sec_ownership_transaction_row",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    filing_id: Mapped[int] = mapped_column(ForeignKey("us_sec_ownership_filing.id"), index=True)
    row_sequence: Mapped[int] = mapped_column(Integer)
    table_type: Mapped[str] = mapped_column(String(30), index=True)
    security_title: Mapped[str | None] = mapped_column(String(320), nullable=True, index=True)
    transaction_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    deemed_execution_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    transaction_form_type: Mapped[str | None] = mapped_column(String(12), nullable=True)
    transaction_code: Mapped[str | None] = mapped_column(String(8), nullable=True, index=True)
    equity_swap_involved: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    acquired_disposed_code: Mapped[str | None] = mapped_column(String(4), nullable=True, index=True)
    shares_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    price_per_share_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    post_transaction_shares_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    direct_indirect_code: Mapped[str | None] = mapped_column(String(4), nullable=True, index=True)
    nature_of_ownership: Mapped[str | None] = mapped_column(Text, nullable=True)
    conversion_exercise_price_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    exercise_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    expiration_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    underlying_security_title: Mapped[str | None] = mapped_column(String(320), nullable=True)
    underlying_shares_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    footnote_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    issue_codes_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_row_hash: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class USSecOwnershipPosition(Base):
    __tablename__ = "us_sec_ownership_position"

    __table_args__ = (
        UniqueConstraint(
            "filing_id",
            "row_sequence",
            name="uq_us_sec_ownership_position_row",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    filing_id: Mapped[int] = mapped_column(ForeignKey("us_sec_ownership_filing.id"), index=True)
    row_sequence: Mapped[int] = mapped_column(Integer)
    table_type: Mapped[str] = mapped_column(String(30), index=True)
    security_title: Mapped[str | None] = mapped_column(String(320), nullable=True, index=True)
    post_transaction_shares_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    direct_indirect_code: Mapped[str | None] = mapped_column(String(4), nullable=True, index=True)
    nature_of_ownership: Mapped[str | None] = mapped_column(Text, nullable=True)
    conversion_exercise_price_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    exercise_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    expiration_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    underlying_security_title: Mapped[str | None] = mapped_column(String(320), nullable=True)
    underlying_shares_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    footnote_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    issue_codes_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_row_hash: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class USSecOwnershipFootnote(Base):
    __tablename__ = "us_sec_ownership_footnote"

    __table_args__ = (
        UniqueConstraint(
            "filing_id",
            "footnote_id",
            name="uq_us_sec_ownership_footnote_identity",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    filing_id: Mapped[int] = mapped_column(ForeignKey("us_sec_ownership_filing.id"), index=True)
    footnote_id: Mapped[str] = mapped_column(String(40), index=True)
    footnote_text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class USCompanyProfile(Base):
    __tablename__ = "us_company_profile"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            name="uq_us_company_profile_provider_symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    company_name: Mapped[str | None] = mapped_column(String(240), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    exchange: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    sector: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    industry: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    country: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    currency: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)

    market_cap: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ebitda: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pe_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    peg_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    beta: Mapped[float | None] = mapped_column(Float, nullable=True)
    dividend_yield: Mapped[float | None] = mapped_column(Float, nullable=True)
    eps: Mapped[float | None] = mapped_column(Float, nullable=True)
    revenue_ttm: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    profit_margin: Mapped[float | None] = mapped_column(Float, nullable=True)

    fiscal_year_end: Mapped[str | None] = mapped_column(String(40), nullable=True)
    latest_quarter: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USCorporateAction(Base):
    __tablename__ = "us_corporate_action"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "action_type",
            "event_date",
            name="uq_us_corporate_action_provider_symbol_type_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    action_type: Mapped[str] = mapped_column(String(40), index=True)
    event_date: Mapped[date] = mapped_column(Date, index=True)

    declaration_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    record_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    split_from: Mapped[float | None] = mapped_column(Float, nullable=True)
    split_to: Mapped[float | None] = mapped_column(Float, nullable=True)
    split_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USCorporateEvent(Base):
    __tablename__ = "us_corporate_event"

    __table_args__ = (
        UniqueConstraint(
            "event_uid",
            name="uq_us_corporate_event_uid",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    event_uid: Mapped[str] = mapped_column(String(180), unique=True, index=True)
    provider: Mapped[str] = mapped_column(String(40), index=True)
    source_event_id: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)

    symbol: Mapped[str] = mapped_column(String(32), index=True)
    company_name: Mapped[str | None] = mapped_column(String(240), nullable=True)
    event_type: Mapped[str] = mapped_column(String(40), index=True)
    event_subtype: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(320))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    event_status: Mapped[str] = mapped_column(String(40), default="scheduled", index=True)
    verification_status: Mapped[str] = mapped_column(
        String(40),
        default="third_party",
        index=True,
    )
    event_date: Mapped[date] = mapped_column(Date, index=True)
    event_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    timezone_name: Mapped[str] = mapped_column(
        String(80),
        default="America/New_York",
    )
    market_session: Mapped[str] = mapped_column(
        String(30),
        default="unknown",
        index=True,
    )
    is_all_day: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    fiscal_year: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    fiscal_quarter: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    fiscal_period_end: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    estimated_eps: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class USShortVolumeDaily(Base):
    __tablename__ = "us_short_volume_daily"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "symbol",
            "trade_date",
            "market_center",
            name="uq_us_short_volume_provider_symbol_date_market",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    market_center: Mapped[str] = mapped_column(String(40), default="", index=True)

    short_volume: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    short_exempt_volume: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    total_volume: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    short_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class MacroSeriesObservation(Base):
    __tablename__ = "macro_series_observation"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "series_id",
            "observation_date",
            name="uq_macro_series_observation_provider_series_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    provider: Mapped[str] = mapped_column(String(40), index=True)
    series_id: Mapped[str] = mapped_column(String(80), index=True)
    series_name: Mapped[str | None] = mapped_column(String(240), nullable=True)
    observation_date: Mapped[date] = mapped_column(Date, index=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit: Mapped[str | None] = mapped_column(String(80), nullable=True)
    frequency: Mapped[str | None] = mapped_column(String(80), nullable=True)

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload_hash: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USWatchlistGroup(Base):
    __tablename__ = "us_watchlist_group"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("us_watchlist_group.id"),
        nullable=True,
        index=True,
    )

    group_name: Mapped[str] = mapped_column(String(120), index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    sort_order: Mapped[int] = mapped_column(Integer, default=100, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class USWatchlistItem(Base):
    __tablename__ = "us_watchlist_item"

    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "symbol",
            name="uq_us_watchlist_item_group_symbol",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    group_id: Mapped[int] = mapped_column(
        ForeignKey("us_watchlist_group.id"),
        nullable=False,
        index=True,
    )

    symbol: Mapped[str] = mapped_column(String(32), index=True)

    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=100, index=True)

    tags: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class WatchlistGroup(Base):
    __tablename__ = "watchlist_group"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("watchlist_group.id"),
        nullable=True,
        index=True,
    )

    group_name: Mapped[str] = mapped_column(String(120), index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    sort_order: Mapped[int] = mapped_column(Integer, default=100, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class WatchlistItem(Base):
    __tablename__ = "watchlist_item"

    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "stock_id",
            name="uq_watchlist_item_group_stock",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    group_id: Mapped[int] = mapped_column(
        ForeignKey("watchlist_group.id"),
        nullable=False,
        index=True,
    )

    stock_id: Mapped[str] = mapped_column(String(20), index=True)

    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=100, index=True)

    tags: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class WatchlistRadarSnapshotRun(Base):
    __tablename__ = "watchlist_radar_snapshot_run"

    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "mode",
            "snapshot_date",
            "radar_rule_version",
            "include_children",
            "enabled_only",
            name="uq_watchlist_radar_snapshot_scope",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    group_id: Mapped[int] = mapped_column(
        ForeignKey("watchlist_group.id"),
        nullable=False,
        index=True,
    )

    include_children: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    enabled_only: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    mode: Mapped[str] = mapped_column(String(40), index=True)
    max_results: Mapped[int] = mapped_column(Integer, default=30)
    calculation_limit: Mapped[int] = mapped_column(Integer, default=100)
    radar_rule_version: Mapped[str] = mapped_column(String(80), default="radar_v1", index=True)

    snapshot_date: Mapped[date] = mapped_column(Date, index=True)
    trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    target_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    current_stock_count: Mapped[int] = mapped_column(Integer, default=0)
    stale_stock_count: Mapped[int] = mapped_column(Integer, default=0)

    requested_stock_count: Mapped[int] = mapped_column(Integer, default=0)
    ranked_count: Mapped[int] = mapped_column(Integer, default=0)
    matched_count: Mapped[int] = mapped_column(Integer, default=0)
    radar_count: Mapped[int] = mapped_column(Integer, default=0)
    no_data_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)

    buckets_json: Mapped[str] = mapped_column(Text, default="[]")
    data_limitations_json: Mapped[str] = mapped_column(Text, default="[]")
    request_json: Mapped[str] = mapped_column(Text, default="{}")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class WatchlistRadarSnapshotItem(Base):
    __tablename__ = "watchlist_radar_snapshot_item"

    __table_args__ = (
        UniqueConstraint(
            "snapshot_run_id",
            "rank",
            "stock_id",
            "bucket",
            name="uq_watchlist_radar_snapshot_item_rank",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    snapshot_run_id: Mapped[int] = mapped_column(
        ForeignKey("watchlist_radar_snapshot_run.id"),
        nullable=False,
        index=True,
    )

    rank: Mapped[int] = mapped_column(Integer, index=True)
    source_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    bucket: Mapped[str] = mapped_column(String(80), index=True)
    bucket_label: Mapped[str] = mapped_column(String(120))
    urgency: Mapped[str] = mapped_column(String(40), index=True)
    priority_score: Mapped[float] = mapped_column(Float, default=0)
    technical_evidence_score: Mapped[float] = mapped_column(Float, default=0)
    technical_score: Mapped[float] = mapped_column(Float, default=0)
    technical_grade: Mapped[str] = mapped_column(String(40), default="watch", index=True)
    direction: Mapped[str] = mapped_column(String(40), default="neutral", index=True)

    signal_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    limit_status: Mapped[str | None] = mapped_column(String(40), nullable=True)

    action_label: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    signal_keys_json: Mapped[str] = mapped_column(Text, default="[]")
    matched_signal_keys_json: Mapped[str] = mapped_column(Text, default="[]")
    context_signals_json: Mapped[str] = mapped_column(Text, default="[]")
    factor_scores_json: Mapped[str] = mapped_column(Text, default="{}")
    price_levels_json: Mapped[str] = mapped_column(Text, default="{}")
    raw_item_json: Mapped[str] = mapped_column(Text, default="{}")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class WatchlistRadarOutcome(Base):
    __tablename__ = "watchlist_radar_outcome"

    __table_args__ = (
        UniqueConstraint("snapshot_item_id", name="uq_watchlist_radar_outcome_item"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    snapshot_run_id: Mapped[int] = mapped_column(
        ForeignKey("watchlist_radar_snapshot_run.id"),
        nullable=False,
        index=True,
    )
    snapshot_item_id: Mapped[int] = mapped_column(
        ForeignKey("watchlist_radar_snapshot_item.id"),
        nullable=False,
        index=True,
    )

    group_id: Mapped[int] = mapped_column(Integer, index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    bucket: Mapped[str] = mapped_column(String(80), index=True)
    snapshot_date: Mapped[date] = mapped_column(Date, index=True)
    outcome_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    status: Mapped[str] = mapped_column(String(40), index=True)
    reason: Mapped[str] = mapped_column(Text, default="")

    signal_close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    outcome_open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    outcome_high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    outcome_low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    outcome_close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    outcome_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    open_gap_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_return_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_favorable_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_adverse_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    intraday_range_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume_change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class RadarRuleConfig(Base):
    __tablename__ = "radar_rule_config"

    __table_args__ = (
        UniqueConstraint(
            "contract_type",
            "version",
            "config_hash",
            name="uq_radar_rule_config_contract_version_hash",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    contract_type: Mapped[str] = mapped_column(String(40), index=True)
    version: Mapped[str] = mapped_column(String(80), index=True)
    config_hash: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(30), default="shadow", index=True)
    config_json: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    code_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class RadarFeatureSnapshot(Base):
    __tablename__ = "radar_feature_snapshot"

    __table_args__ = (
        UniqueConstraint(
            "market",
            "stock_id",
            "signal_trade_date",
            "feature_basis",
            "feature_version",
            "feature_config_hash",
            "input_manifest_hash",
            name="uq_radar_feature_snapshot_identity",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    market: Mapped[str] = mapped_column(String(20), default="TW", index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    signal_trade_date: Mapped[date] = mapped_column(Date, index=True)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source_available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
    )
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    feature_basis: Mapped[str] = mapped_column(String(40), index=True)
    source_timeframe: Mapped[str] = mapped_column(String(20), default="daily", index=True)
    feature_version: Mapped[str] = mapped_column(String(80), index=True)
    feature_config_hash: Mapped[str] = mapped_column(String(64), index=True)
    input_manifest_hash: Mapped[str] = mapped_column(String(64), index=True)
    market_data_revision: Mapped[str | None] = mapped_column(String(128), nullable=True)

    data_status: Mapped[str] = mapped_column(String(30), default="current", index=True)
    freshness_status: Mapped[str] = mapped_column(String(30), default="current", index=True)
    freshness_score: Mapped[float] = mapped_column(Float, default=1.0)
    completeness_score: Mapped[float] = mapped_column(Float, default=1.0)
    source_quality_score: Mapped[float] = mapped_column(Float, default=1.0)
    data_quality_score: Mapped[float] = mapped_column(Float, default=1.0)
    is_provisional: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_stale: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    signal_atr: Mapped[float | None] = mapped_column(Float, nullable=True)

    features_json: Mapped[str] = mapped_column(Text, default="{}")
    signals_json: Mapped[str] = mapped_column(Text, default="[]")
    input_manifest_json: Mapped[str] = mapped_column(Text, default="{}")
    data_limitations_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RadarRuleEvaluation(Base):
    __tablename__ = "radar_rule_evaluation"

    __table_args__ = (
        UniqueConstraint(
            "feature_snapshot_id",
            "rule_version",
            "rule_config_hash",
            name="uq_radar_rule_evaluation_feature_rule_hash",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    feature_snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("radar_feature_snapshot.id"),
        nullable=False,
        index=True,
    )
    rule_version: Mapped[str] = mapped_column(String(80), index=True)
    rule_config_hash: Mapped[str] = mapped_column(String(64), index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    signal_trade_date: Mapped[date] = mapped_column(Date, index=True)

    direction: Mapped[int] = mapped_column(Integer, default=0, index=True)
    direction_score: Mapped[float] = mapped_column(Float, default=0)
    evidence_score: Mapped[float] = mapped_column(Float, default=0)
    within_family_conflict_score: Mapped[float] = mapped_column(Float, default=0)
    cross_family_conflict_score: Mapped[float] = mapped_column(Float, default=0)
    timeframe_conflict_score: Mapped[float] = mapped_column(Float, default=0)
    conflict_score: Mapped[float] = mapped_column(Float, default=0)
    risk_score: Mapped[float] = mapped_column(Float, default=0)
    confidence_score: Mapped[float] = mapped_column(Float, default=0)
    priority_score: Mapped[float] = mapped_column(Float, default=0)
    context_alignment_score: Mapped[float] = mapped_column(Float, default=0)

    primary_bucket: Mapped[str] = mapped_column(String(80), index=True)
    urgency: Mapped[str] = mapped_column(String(30), default="low", index=True)
    evidence_grade: Mapped[str] = mapped_column(String(30), default="insufficient", index=True)
    instrument_regime: Mapped[str] = mapped_column(String(40), default="transition", index=True)
    market_regime: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    instrument_regime_clarity: Mapped[float] = mapped_column(Float, default=0)
    market_regime_clarity: Mapped[float | None] = mapped_column(Float, nullable=True)

    state_tags_json: Mapped[str] = mapped_column(Text, default="[]")
    risk_tags_json: Mapped[str] = mapped_column(Text, default="[]")
    family_scores_json: Mapped[str] = mapped_column(Text, default="{}")
    signal_contributions_json: Mapped[str] = mapped_column(Text, default="[]")
    context_json: Mapped[str] = mapped_column(Text, default="{}")
    limitations_json: Mapped[str] = mapped_column(Text, default="[]")
    raw_evaluation_json: Mapped[str] = mapped_column(Text, default="{}")
    decision_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RadarSignalEvent(Base):
    __tablename__ = "radar_signal_event"

    __table_args__ = (
        UniqueConstraint(
            "market",
            "stock_id",
            "event_key",
            "direction",
            "onset_trade_date",
            "rule_version",
            "rule_config_hash",
            name="uq_radar_signal_event_identity",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    market: Mapped[str] = mapped_column(String(20), default="TW", index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    event_key: Mapped[str] = mapped_column(String(120), index=True)
    family: Mapped[str] = mapped_column(String(40), index=True)
    direction: Mapped[int] = mapped_column(Integer, default=0, index=True)
    signal_type: Mapped[str] = mapped_column(String(30), index=True)
    status: Mapped[str] = mapped_column(String(30), default="active", index=True)
    rule_version: Mapped[str] = mapped_column(String(80), index=True)
    rule_config_hash: Mapped[str] = mapped_column(String(64), index=True)

    onset_feature_snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("radar_feature_snapshot.id"),
        nullable=False,
        index=True,
    )
    onset_evaluation_id: Mapped[int] = mapped_column(
        ForeignKey("radar_rule_evaluation.id"),
        nullable=False,
        index=True,
    )
    latest_evaluation_id: Mapped[int] = mapped_column(
        ForeignKey("radar_rule_evaluation.id"),
        nullable=False,
        index=True,
    )
    onset_trade_date: Mapped[date] = mapped_column(Date, index=True)
    last_active_trade_date: Mapped[date] = mapped_column(Date, index=True)
    last_observed_trade_date: Mapped[date] = mapped_column(Date, index=True)
    observation_status: Mapped[str] = mapped_column(
        String(30),
        default="observed_active",
        index=True,
    )
    exit_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    persistence_trading_days: Mapped[int] = mapped_column(Integer, default=1)
    retrigger_count: Mapped[int] = mapped_column(Integer, default=0)
    alert_cooldown_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    event_metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class RadarUniverseObservation(Base):
    __tablename__ = "radar_universe_observation"

    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "mode",
            "snapshot_date",
            "stock_id",
            "rule_version",
            "rule_config_hash",
            name="uq_radar_universe_observation_scope",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("watchlist_group.id"),
        nullable=False,
        index=True,
    )
    mode: Mapped[str] = mapped_column(String(40), index=True)
    snapshot_date: Mapped[date] = mapped_column(Date, index=True)
    market: Mapped[str] = mapped_column(String(20), default="TW", index=True)
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    stock_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    observation_status: Mapped[str] = mapped_column(String(30), index=True)
    selected: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    evaluation_id: Mapped[int | None] = mapped_column(
        ForeignKey("radar_rule_evaluation.id"),
        nullable=True,
        index=True,
    )
    source_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    universe_scope: Mapped[str] = mapped_column(String(50), index=True)
    rule_version: Mapped[str] = mapped_column(String(80), index=True)
    rule_config_hash: Mapped[str] = mapped_column(String(64), index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class RadarEvaluationEventLink(Base):
    __tablename__ = "radar_evaluation_event_link"

    __table_args__ = (
        UniqueConstraint(
            "evaluation_id",
            "signal_event_id",
            name="uq_radar_evaluation_event_link",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    evaluation_id: Mapped[int] = mapped_column(
        ForeignKey("radar_rule_evaluation.id"),
        nullable=False,
        index=True,
    )
    signal_event_id: Mapped[int] = mapped_column(
        ForeignKey("radar_signal_event.id"),
        nullable=False,
        index=True,
    )
    relation: Mapped[str] = mapped_column(String(30), default="active", index=True)
    contribution_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RadarWatchlistProjection(Base):
    __tablename__ = "radar_watchlist_projection"

    __table_args__ = (
        UniqueConstraint(
            "evaluation_id",
            "group_id",
            "mode",
            "snapshot_date",
            name="uq_radar_watchlist_projection_scope",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    evaluation_id: Mapped[int] = mapped_column(
        ForeignKey("radar_rule_evaluation.id"),
        nullable=False,
        index=True,
    )
    group_id: Mapped[int] = mapped_column(
        ForeignKey("watchlist_group.id"),
        nullable=False,
        index=True,
    )
    snapshot_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("watchlist_radar_snapshot_run.id"),
        nullable=True,
        index=True,
    )
    snapshot_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("watchlist_radar_snapshot_item.id"),
        nullable=True,
        index=True,
    )
    mode: Mapped[str] = mapped_column(String(40), index=True)
    snapshot_date: Mapped[date] = mapped_column(Date, index=True)
    rank: Mapped[int] = mapped_column(Integer, index=True)
    rank_percentile: Mapped[float | None] = mapped_column(Float, nullable=True)
    selected: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    projection_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RadarOutcomePath(Base):
    __tablename__ = "radar_outcome_path"

    __table_args__ = (
        UniqueConstraint(
            "evaluation_id",
            "outcome_contract_version",
            "outcome_config_hash",
            "horizon_trading_days",
            name="uq_radar_outcome_path_evaluation_contract_horizon",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    evaluation_id: Mapped[int] = mapped_column(
        ForeignKey("radar_rule_evaluation.id"),
        nullable=False,
        index=True,
    )
    signal_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("radar_signal_event.id"),
        nullable=True,
        index=True,
    )
    stock_id: Mapped[str] = mapped_column(String(20), index=True)
    signal_trade_date: Mapped[date] = mapped_column(Date, index=True)
    horizon_trading_days: Mapped[int] = mapped_column(Integer, index=True)
    horizon_end_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    outcome_contract_version: Mapped[str] = mapped_column(String(80), index=True)
    outcome_config_hash: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    summary_state: Mapped[str] = mapped_column(String(40), default="pending", index=True)
    direction: Mapped[int] = mapped_column(Integer, default=0, index=True)
    reference_direction: Mapped[int] = mapped_column(Integer, default=0, index=True)

    reference_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    reference_price_type: Mapped[str] = mapped_column(String(40), default="signal_close")
    entry_proxy_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_proxy_price_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    entry_proxy_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    signal_atr: Mapped[float | None] = mapped_column(Float, nullable=True)

    path_open_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    path_high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    path_low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    path_close_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    path_volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    signal_open_gap_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    signal_close_return_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    signal_mfe_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    signal_mae_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_close_return_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_mfe_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_mae_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_r: Mapped[float | None] = mapped_column(Float, nullable=True)
    mfe_r: Mapped[float | None] = mapped_column(Float, nullable=True)
    mae_r: Mapped[float | None] = mapped_column(Float, nullable=True)

    intraday_triggered: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    close_confirmed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    adverse_triggered: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    reversed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    whipsaw: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    invalidated: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    return_basis: Mapped[str] = mapped_column(String(40), default="raw_price", index=True)
    corporate_action_status: Mapped[str] = mapped_column(
        String(30),
        default="not_checked",
        index=True,
    )
    corporate_actions_json: Mapped[str] = mapped_column(Text, default="[]")
    outcome_source: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    outcome_quality: Mapped[str] = mapped_column(String(30), default="unknown", index=True)
    path_order_quality: Mapped[str] = mapped_column(
        String(30),
        default="unknown",
        index=True,
    )
    tradability_status: Mapped[str] = mapped_column(
        String(30),
        default="not_assessed",
        index=True,
    )
    limitations_json: Mapped[str] = mapped_column(Text, default="[]")
    raw_path_json: Mapped[str] = mapped_column(Text, default="{}")
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class RadarOutcomeEventLink(Base):
    __tablename__ = "radar_outcome_event_link"

    __table_args__ = (
        UniqueConstraint(
            "outcome_path_id",
            "signal_event_id",
            name="uq_radar_outcome_event_link",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    outcome_path_id: Mapped[int] = mapped_column(
        ForeignKey("radar_outcome_path.id"),
        nullable=False,
        index=True,
    )
    signal_event_id: Mapped[int] = mapped_column(
        ForeignKey("radar_signal_event.id"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RadarBacktestRun(Base):
    __tablename__ = "radar_backtest_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    run_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    rule_version: Mapped[str] = mapped_column(String(80), index=True)
    rule_config_hash: Mapped[str] = mapped_column(String(64), index=True)
    feature_version: Mapped[str] = mapped_column(String(80), index=True)
    feature_config_hash: Mapped[str] = mapped_column(String(64), index=True)
    outcome_contract_version: Mapped[str] = mapped_column(String(80), index=True)
    outcome_config_hash: Mapped[str] = mapped_column(String(64), index=True)
    period_start: Mapped[date] = mapped_column(Date, index=True)
    period_end: Mapped[date] = mapped_column(Date, index=True)
    purge_trading_days: Mapped[int] = mapped_column(Integer, default=0)
    embargo_trading_days: Mapped[int] = mapped_column(Integer, default=0)
    requested_sample_count: Mapped[int] = mapped_column(Integer, default=0)
    eligible_sample_count: Mapped[int] = mapped_column(Integer, default=0)
    excluded_sample_count: Mapped[int] = mapped_column(Integer, default=0)
    coverage_ratio: Mapped[float] = mapped_column(Float, default=0)
    horizons_json: Mapped[str] = mapped_column(Text, default="[]")
    universe_json: Mapped[str] = mapped_column(Text, default="{}")
    coverage_json: Mapped[str] = mapped_column(Text, default="{}")
    split_json: Mapped[str] = mapped_column(Text, default="{}")
    baseline_json: Mapped[str] = mapped_column(Text, default="{}")
    metrics_json: Mapped[str] = mapped_column(Text, default="{}")
    limitations_json: Mapped[str] = mapped_column(Text, default="[]")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class CrossMarketRelation(Base):
    __tablename__ = "cross_market_relation"
    __table_args__ = (
        UniqueConstraint(
            "source_canonical_symbol",
            "target_canonical_symbol",
            "relation_type",
            "valid_from",
            name="uq_cross_market_relation_identity_valid_from",
        ),
        UniqueConstraint(
            "source_canonical_symbol",
            "target_canonical_symbol",
            "relation_type",
            "version",
            name="uq_cross_market_relation_identity_version",
        ),
        CheckConstraint(
            "base_weight >= 0 AND base_weight <= 1",
            name="ck_cross_market_relation_base_weight_range",
        ),
        CheckConstraint(
            "confidence_tier IN ('A', 'B', 'C', 'D')",
            name="ck_cross_market_relation_confidence_tier",
        ),
        CheckConstraint(
            "review_status IN ('candidate', 'approved', 'rejected', 'revoked')",
            name="ck_cross_market_relation_review_status",
        ),
        CheckConstraint(
            "valid_to IS NULL OR valid_to >= valid_from",
            name="ck_cross_market_relation_validity_range",
        ),
        CheckConstraint(
            "((relation_type IN ('same_equity_dr', 'secondary_listing') "
            "AND ratio_numerator IS NOT NULL AND ratio_numerator > 0 "
            "AND ratio_denominator IS NOT NULL AND ratio_denominator > 0) OR "
            "(relation_type NOT IN ('same_equity_dr', 'secondary_listing') "
            "AND ratio_numerator IS NULL AND ratio_denominator IS NULL))",
            name="ck_cross_market_relation_ratio_semantics",
        ),
        Index(
            "ix_cross_market_relation_target_validity",
            "target_market",
            "target_canonical_symbol",
            "is_active",
            "valid_from",
            "valid_to",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    source_market: Mapped[str] = mapped_column(String(16), index=True)
    source_instrument_type: Mapped[str] = mapped_column(String(32), index=True)
    source_canonical_symbol: Mapped[str] = mapped_column(String(80), index=True)
    source_provider_symbol: Mapped[str | None] = mapped_column(String(80), nullable=True)
    source_exchange: Mapped[str | None] = mapped_column(String(40), nullable=True)
    source_currency: Mapped[str | None] = mapped_column(String(12), nullable=True)

    target_market: Mapped[str] = mapped_column(String(16), index=True)
    target_instrument_type: Mapped[str] = mapped_column(String(32), index=True)
    target_canonical_symbol: Mapped[str] = mapped_column(String(80), index=True)
    target_provider_symbol: Mapped[str | None] = mapped_column(String(80), nullable=True)
    target_exchange: Mapped[str | None] = mapped_column(String(40), nullable=True)
    target_currency: Mapped[str | None] = mapped_column(String(12), nullable=True)

    relation_type: Mapped[str] = mapped_column(String(40), index=True)
    relation_subtype: Mapped[str | None] = mapped_column(String(80), nullable=True)
    bucket: Mapped[str] = mapped_column(String(40), index=True)
    directionality: Mapped[str] = mapped_column(String(30), default="positive")

    base_weight: Mapped[Decimal] = mapped_column(Numeric(8, 6), default=Decimal("0"))
    confidence_tier: Mapped[str] = mapped_column(String(2), index=True)
    evidence_grade: Mapped[str] = mapped_column(String(40), index=True)

    ratio_numerator: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 8),
        nullable=True,
    )
    ratio_denominator: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 8),
        nullable=True,
    )
    depositary: Mapped[str | None] = mapped_column(String(160), nullable=True)
    listing_tier: Mapped[str | None] = mapped_column(String(40), nullable=True)

    valid_from: Mapped[date] = mapped_column(Date, index=True)
    valid_to: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    review_status: Mapped[str] = mapped_column(
        String(20),
        default="candidate",
        index=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)

    created_by: Mapped[str] = mapped_column(String(160))
    reviewed_by: Mapped[str | None] = mapped_column(String(160), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    change_reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )

    evidence: Mapped[list["CrossMarketRelationEvidence"]] = relationship(
        back_populates="relation",
        cascade="all, delete-orphan",
        order_by="CrossMarketRelationEvidence.id",
    )


class CrossMarketRelationEvidence(Base):
    __tablename__ = "cross_market_relation_evidence"
    __table_args__ = (
        UniqueConstraint(
            "relation_id",
            "content_hash",
            name="uq_cross_market_relation_evidence_content",
        ),
        CheckConstraint(
            "source_grade IN ('A', 'B', 'C', 'D')",
            name="ck_cross_market_relation_evidence_source_grade",
        ),
        CheckConstraint(
            "review_status IN ('candidate', 'approved', 'rejected', 'revoked')",
            name="ck_cross_market_relation_evidence_review_status",
        ),
        Index(
            "ix_cross_market_relation_evidence_primary",
            "relation_id",
            "is_primary",
            "review_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    relation_id: Mapped[int] = mapped_column(
        ForeignKey("cross_market_relation.id"),
        nullable=False,
        index=True,
    )
    source_type: Mapped[str] = mapped_column(String(40), index=True)
    source_grade: Mapped[str] = mapped_column(String(2), index=True)
    source_label: Mapped[str] = mapped_column(String(240))
    source_url: Mapped[str] = mapped_column(Text)
    statement: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    review_status: Mapped[str] = mapped_column(
        String(20),
        default="candidate",
        index=True,
    )
    supersedes_evidence_id: Mapped[int | None] = mapped_column(
        ForeignKey("cross_market_relation_evidence.id"),
        nullable=True,
        index=True,
    )
    created_by: Mapped[str] = mapped_column(String(160))
    reviewed_by: Mapped[str | None] = mapped_column(String(160), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )

    relation: Mapped[CrossMarketRelation] = relationship(back_populates="evidence")


class CrossMarketSignalSnapshot(Base):
    __tablename__ = "cross_market_signal_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "snapshot_id",
            name="uq_cross_market_signal_snapshot_id",
        ),
        UniqueConstraint(
            "target_canonical_symbol",
            "decision_at",
            "methodology_version",
            name="uq_cross_market_signal_snapshot_target_decision_method",
        ),
        CheckConstraint(
            "status IN ('ready', 'partial', 'stale', 'limited', 'blocked', 'not_applicable')",
            name="ck_cross_market_signal_snapshot_status",
        ),
        CheckConstraint(
            "projection_source = 'materialized_snapshot'",
            name="ck_cross_market_signal_snapshot_projection_source",
        ),
        Index(
            "ix_cross_market_signal_snapshot_target_decision",
            "target_canonical_symbol",
            "decision_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    snapshot_id: Mapped[str] = mapped_column(String(40), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    methodology_version: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    relation_snapshot_version: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        index=True,
    )

    target_market: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    target_canonical_symbol: Mapped[str] = mapped_column(
        String(80),
        nullable=False,
        index=True,
    )
    target_provider_symbol: Mapped[str | None] = mapped_column(
        String(80),
        nullable=True,
        index=True,
    )
    decision_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    as_of: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    decision_usable: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
    )
    coverage_ratio: Mapped[Decimal] = mapped_column(
        Numeric(10, 8),
        nullable=False,
        default=Decimal("0"),
    )
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    projection_source: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="materialized_snapshot",
        index=True,
    )
    source_cutoff_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    materialized_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        index=True,
    )
    materialized_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        index=True,
    )
