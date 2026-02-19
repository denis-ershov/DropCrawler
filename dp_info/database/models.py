import os
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, DateTime, Index, Integer, JSON, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _db_schema() -> str:
    return os.getenv("DB_SCHEMA", "dropbox_monitor")


class DropboxFile(Base):
    __tablename__ = "dropbox_files"
    __table_args__ = (
        Index("idx_dropbox_files_link", "link"),
        Index("idx_dropbox_files_uid", "uid"),
        Index("idx_dropbox_files_modified_date", "modified_date"),
        Index("idx_dropbox_files_link_uid", "link", "uid", unique=True),
        Index("idx_dropbox_files_property_id", "property_id"),
        Index("idx_dropbox_files_last_check", "last_check"),
        {"schema": _db_schema()},
    )

    id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    property_id: Mapped[Optional[str]] = mapped_column(String(255), index=True)
    property_title: Mapped[Optional[str]] = mapped_column(String(500))
    property_company: Mapped[Optional[str]] = mapped_column(String(500))
    link: Mapped[str] = mapped_column(String(1000), nullable=False)
    uid: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(1000))
    path: Mapped[Optional[str]] = mapped_column(Text)
    created_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    modified_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    author: Mapped[Optional[str]] = mapped_column(String(500))
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    content_hash: Mapped[Optional[str]] = mapped_column(String(255))
    revision: Mapped[Optional[str]] = mapped_column(String(255))
    file_type: Mapped[Optional[str]] = mapped_column(String(50))
    level_in_tree: Mapped[int] = mapped_column(Integer, default=0)
    tree_structure: Mapped[Optional[dict]] = mapped_column(JSON)
    last_check: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        index=True,
    )
