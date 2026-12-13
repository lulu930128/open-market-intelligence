"""Relational contract of the 0112 retention owner, separate from Base.

The migration owns initialization, triggers and Journal permissions. This metadata
alone does not authorize reclamation or provide a usable retention database.
"""

from sqlalchemy import (
    BigInteger, CheckConstraint, Column, Index, Integer, MetaData, Table, Text, UniqueConstraint,
)

metadata = MetaData()

expired = Table(
    "research_proposal_expired", metadata,
    Column("creation_id", Text, primary_key=True),
    Column("revision_id", Text, nullable=False),
    Column("expires_at", Text, nullable=False),
)
predecessor = Table(
    "research_screen_predecessor", metadata,
    Column("revision_id", Text, primary_key=True),
    Column("source_id", Text, nullable=False),
    Index("ix_screen_predecessor", "source_id"),
)
due = Table(
    "research_screen_due", metadata,
    Column("creation_id", Text, primary_key=True),
    Column("check_at", Text, nullable=False),
    Index("ix_screen_due_at", "check_at", "creation_id"),
)
backlog = Table(
    "research_screen_backlog", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    CheckConstraint("id = 1"),
    Column("phase", Text, nullable=False),
    Column("purged", BigInteger, nullable=False, server_default="0"),
    Column("payload_bytes", BigInteger, nullable=False, server_default="0"),
    Column("encoded", BigInteger, nullable=False, server_default="0"),
    Column("saved_bytes", BigInteger, nullable=False, server_default="0"),
    Column("exceptions", BigInteger, nullable=False, server_default="0"),
    Column("prefer_due", Integer, nullable=False, server_default="1"),
    Column("format_used", Integer, nullable=False, server_default="0"),
)
permit = Table(
    "research_journal_permit", metadata,
    Column("operation", Text, nullable=False),
    Column("revision_id", Text, primary_key=True),
)
references = Table(
    "research_retention_ref", metadata,
    Column("owner", Text, primary_key=True),
    Column("source_key", Text, primary_key=True),
    Column("token", Text, primary_key=True),
    Index("ix_retention_reference", "token", "owner", "source_key"),
    sqlite_with_rowid=False,
)
dirty = Table(
    "research_retention_dirty", metadata,
    Column("generation", BigInteger().with_variant(Integer, "sqlite"), primary_key=True),
    Column("owner", Text, nullable=False),
    Column("source_key", Text, nullable=False),
    UniqueConstraint("owner", "source_key"),
    sqlite_autoincrement=True,
)
