# database/manager.py — DatabaseManager и нормализация URL для asyncpg
import logging
import os
import math
import asyncio
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse, urlunparse

from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.sql import func

from dp_info.config import Config
from dp_info.database.models import Base, DropboxFile

logger = logging.getLogger(__name__)


def _normalize_db_url_for_asyncpg(url: str) -> str:
    """Подмена Unix-сокета/localhost на 127.0.0.1:5432, чтобы под cron не было
    UndefinedFileError (shared memory segment) у asyncpg."""
    if not url or "postgresql" not in url:
        return url

    original_url = url
    _log = logging.getLogger(__name__)

    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        port = parsed.port or 5432

        if not host or host in ("localhost", "127.0.0.1", "::1"):
            if parsed.username and parsed.password:
                netloc = f"{parsed.username}:{parsed.password}@127.0.0.1:{port}"
            elif parsed.username:
                netloc = f"{parsed.username}@127.0.0.1:{port}"
            else:
                netloc = f"127.0.0.1:{port}"

            normalized = urlunparse((
                parsed.scheme,
                netloc,
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            ))

            if normalized != original_url:
                _log.info(
                    f"Нормализация DATABASE_URL для cron: {original_url[:50]}... -> {normalized[:50]}..."
                )
            return normalized
        return url
    except Exception as e:
        _log.warning(f"Ошибка при нормализации DATABASE_URL: {e}, используем оригинальный URL")
        return url


class DatabaseManager:
    def __init__(self, database_url: str, schema: Optional[str] = None):
        schema = schema or os.getenv("DB_SCHEMA", "dropbox_monitor")

        if not database_url:
            raise ValueError("DATABASE_URL не указан")

        db_url = _normalize_db_url_for_asyncpg(database_url)
        db_url = db_url.replace("postgresql://", "postgresql+asyncpg://")

        _db_log = logging.getLogger(__name__)
        _db_log.info(
            f"Подключение к БД: {db_url.split('@')[0]}@*** (host из URL: {urlparse(db_url).hostname})"
        )

        self.engine = create_async_engine(
            db_url,
            echo=False,
            pool_pre_ping=True,
            pool_size=Config.DATABASE_POOL_SIZE,
            max_overflow=Config.DATABASE_MAX_OVERFLOW,
            pool_recycle=3600,
            pool_timeout=Config.DATABASE_TIMEOUT,
            connect_args={
                "server_settings": {"search_path": f"{schema}, public"},
                "command_timeout": 60,
                "statement_cache_size": 0,
            },
        )

        self.async_session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )

        self.schema = schema
        self._last_init_error = None
        logger.info(f"DatabaseManager initialized with schema: {schema}")

    def _make_timezone_aware(self, dt: Optional[datetime], default_tz=timezone.utc) -> Optional[datetime]:
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=default_tz)
        return dt.astimezone(default_tz)

    def _safe_datetime_compare(self, dt1: Optional[datetime], dt2: Optional[datetime]) -> bool:
        if dt1 is None or dt2 is None:
            return False
        try:
            dt1_aware = self._make_timezone_aware(dt1, timezone.utc)
            dt2_aware = self._make_timezone_aware(dt2, timezone.utc)
            return dt1_aware < dt2_aware
        except Exception as e:
            logger.warning(f"Error comparing datetimes {dt1} and {dt2}: {e}")
            return False

    def _get_datetime_diff_seconds(self, dt1: Optional[datetime], dt2: Optional[datetime]) -> float:
        if dt1 is None or dt2 is None:
            return 0.0
        try:
            dt1_aware = self._make_timezone_aware(dt1, timezone.utc)
            dt2_aware = self._make_timezone_aware(dt2, timezone.utc)
            return abs((dt2_aware - dt1_aware).total_seconds())
        except Exception as e:
            logger.warning(f"Error calculating datetime difference between {dt1} and {dt2}: {e}")
            return 0.0

    async def init_database(self) -> bool:
        try:
            logger.info("Initializing database...")
            async with self.engine.begin() as conn:
                await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {self.schema}"))
                await conn.run_sync(Base.metadata.create_all)
                result = await conn.execute(text("SELECT 1"))
                assert result.scalar() == 1
            logger.info("✅ Database initialized successfully")
            return True
        except Exception as e:
            self._last_init_error = f"{type(e).__name__}: {e}"
            logger.error(f"❌ Database initialization failed: {e}")
            logger.error(traceback.format_exc())
            return False

    @asynccontextmanager
    async def get_session(self):
        session = self.async_session()
        try:
            yield session
        except Exception as e:
            await session.rollback()
            logger.error(f"Database session error: {e}")
            raise
        finally:
            await session.close()

    async def get_existing_records(self, link: str) -> Dict[str, DropboxFile]:
        try:
            logger.debug("Fetching existing records for link...")
            async with self.get_session() as session:
                stmt = select(DropboxFile).where(DropboxFile.link == link)
                result = await session.execute(stmt)
                records = result.scalars().all()
                logger.debug(f"Found {len(records)} existing records")
                return {rec.uid: rec for rec in records}
        except Exception as e:
            logger.error(f"Error fetching existing records: {e}")
            return {}

    async def verify_data_consistency(self, link: str, items: List[Dict]) -> bool:
        try:
            async with self.get_session() as session:
                stmt = select(func.count(DropboxFile.id)).where(DropboxFile.link == link)
                result = await session.execute(stmt)
                db_count = result.scalar()
                current_count = len(items)
                if current_count < 5 or (db_count > 0 and current_count < db_count * 0.5):
                    logger.warning(f"Data consistency check failed: DB={db_count}, Current={current_count}")
                    return False
                return True
        except Exception as e:
            logger.error(f"Error checking data consistency: {e}")
            return False

    async def optimized_bulk_save_or_update_records_with_details(
        self, items: List[Dict]
    ) -> Tuple[int, int, List[str], List[Dict], List[Dict], List[Dict]]:
        try:
            logger.info(f"Optimized bulk saving {len(items)} records...")
            if not items:
                return 0, 0, [], [], [], []

            async with self.get_session() as session:
                link = items[0]["link"]
                existing_records = await self._get_existing_records_safe(session, link)
                new_records = []
                updated_records = []
                all_changes = []
                current_uids = set()
                new_items = []
                updated_items = []

                for item in items:
                    current_uids.add(item["uid"])

                for item in items:
                    existing = existing_records.get(item["uid"])
                    if existing:
                        changes = self._detect_changes(existing, item)
                        if changes:
                            updated_records.append((existing.id, item))
                            all_changes.extend(changes)
                            updated_items.append(item)
                    else:
                        new_records.append(item)
                        new_items.append(item)

                deleted_files_info = await self._get_deleted_files_full_info(
                    session, link, current_uids
                )
                new_count = 0
                updated_count = 0

                for item in new_records:
                    try:
                        if await self._safe_insert_record(session, item):
                            new_count += 1
                    except Exception as e:
                        logger.warning(f"Failed to insert record {item.get('name')}: {e}")

                for record_id, item in updated_records:
                    try:
                        if await self._safe_update_record(session, record_id, item):
                            updated_count += 1
                    except Exception as e:
                        logger.warning(f"Failed to update record {item.get('name')}: {e}")

                deleted_count = 0
                conditions_met = [
                    len(items) > 10,
                    len(deleted_files_info) > 0,
                    len(deleted_files_info) < len(existing_records) * 0.8,
                    len(current_uids) > len(existing_records) * 0.3,
                ]

                if all(conditions_met):
                    logger.info(f"Safe deletion conditions met: deleting {len(deleted_files_info)} items")
                    deleted_count = await self._safe_delete_missing_records(
                        session, link, current_uids
                    )
                    if deleted_count > len(existing_records) * 0.5:
                        logger.error(
                            f"CRITICAL: Too many deletions ({deleted_count}), rolling back!"
                        )
                        await session.rollback()
                        await session.begin()
                        deleted_count = 0
                        deleted_files_info = []
                else:
                    logger.warning("Deletion conditions not met - preserving existing data")
                    logger.warning(
                        f"Conditions: items={len(items)}, deleted={len(deleted_files_info)}, "
                        f"threshold={len(existing_records) * 0.8}, current_ratio={(len(current_uids) / max(len(existing_records), 1)):.2f}"
                    )
                    deleted_files_info = []

                await session.commit()
                logger.info(
                    f"✅ Database operation completed: {new_count} new, {updated_count} updated, {deleted_count} deleted"
                )
                return (
                    new_count,
                    updated_count,
                    all_changes,
                    new_items,
                    updated_items,
                    deleted_files_info,
                )
        except Exception as e:
            logger.error(f"Error in optimized bulk save/update: {e}")
            logger.error(traceback.format_exc())
            return 0, 0, [], [], [], []

    async def _get_deleted_files_full_info(
        self, session: AsyncSession, link: str, current_uids: Set[str]
    ) -> List[Dict]:
        if not current_uids:
            return []
        try:
            stmt = select(
                DropboxFile.name,
                DropboxFile.created_date,
                DropboxFile.modified_date,
                DropboxFile.file_type,
                DropboxFile.size_bytes,
                DropboxFile.last_check,
            ).where(DropboxFile.link == link, ~DropboxFile.uid.in_(current_uids))
            result = await session.execute(stmt)
            deleted_files_info = []
            current_time = datetime.now(timezone.utc)
            for row in result.fetchall():
                name, created_date, modified_date, file_type, size_bytes, last_check = row
                if name:
                    deleted_files_info.append(
                        {
                            "name": name,
                            "created_date": created_date,
                            "modified_date": modified_date,
                            "file_type": file_type,
                            "size_bytes": size_bytes or 0,
                            "last_check": last_check,
                            "deletion_date": current_time,
                        }
                    )
            logger.debug(f"Found {len(deleted_files_info)} files to be deleted with full info")
            return deleted_files_info
        except Exception as e:
            logger.error(f"Error getting deleted files full info: {e}")
            return []

    async def _get_deleted_items_names(
        self, session: AsyncSession, link: str, current_uids: Set[str]
    ) -> List[str]:
        if not current_uids:
            return []
        try:
            stmt = select(DropboxFile.name).where(
                DropboxFile.link == link, ~DropboxFile.uid.in_(current_uids)
            )
            result = await session.execute(stmt)
            return [row[0] for row in result.fetchall() if row[0]]
        except Exception as e:
            logger.error(f"Error getting deleted items names: {e}")
            return []

    async def _get_existing_records_safe(
        self, session: AsyncSession, link: str
    ) -> Dict[str, DropboxFile]:
        try:
            stmt = select(DropboxFile).where(DropboxFile.link == link)
            result = await session.execute(stmt)
            records = result.scalars().all()
            logger.debug(f"Found {len(records)} existing records for link")
            return {rec.uid: rec for rec in records}
        except Exception as e:
            logger.error(f"Error fetching existing records: {e}")
            return {}

    async def _safe_insert_record(
        self, session: AsyncSession, item: Dict, max_retries: int = 3
    ) -> bool:
        for attempt in range(max_retries):
            try:
                stmt = select(DropboxFile).where(
                    DropboxFile.link == item.get("link"),
                    DropboxFile.uid == item.get("uid"),
                )
                result = await session.execute(stmt)
                existing = result.scalar_one_or_none()
                if existing:
                    logger.debug(f"Record already exists: {item.get('name')}")
                    return False

                current_time = datetime.now(timezone.utc)
                new_record = DropboxFile(
                    property_id=item.get("property_id"),
                    property_title=item.get("property_title"),
                    property_company=item.get("property_company"),
                    link=item.get("link"),
                    uid=item.get("uid"),
                    name=item.get("name"),
                    path=item.get("path"),
                    created_date=item.get("created_date"),
                    modified_date=item.get("modified_date"),
                    author=item.get("author"),
                    size_bytes=item.get("size_bytes", 0),
                    content_hash=item.get("content_hash"),
                    revision=item.get("revision"),
                    file_type=item.get("file_type"),
                    level_in_tree=item.get("level_in_tree", 0),
                    tree_structure=item.get("tree_structure"),
                    last_check=current_time,
                )
                session.add(new_record)
                await session.flush()
                logger.debug(
                    f"Successfully inserted: {item.get('name')} with last_check: {current_time.isoformat()}"
                )
                return True
            except IntegrityError as e:
                await session.rollback()
                if "duplicate key value violates unique constraint" in str(e):
                    logger.debug(f"Duplicate key conflict for {item.get('name')}, skipping")
                    return False
                if attempt < max_retries - 1:
                    logger.warning(
                        f"Integrity error inserting {item.get('name')}, retry {attempt + 1}"
                    )
                    await asyncio.sleep(0.1 * (attempt + 1))
                    continue
                logger.error(f"Failed to insert {item.get('name')} after {max_retries} attempts: {e}")
                return False
            except Exception as e:
                await session.rollback()
                logger.error(f"Unexpected error inserting {item.get('name')}: {e}")
                return False
        return False

    async def _safe_update_record(
        self, session: AsyncSession, record_id: str, item: Dict
    ) -> bool:
        try:
            current_time = datetime.now(timezone.utc)
            stmt = (
                update(DropboxFile)
                .where(DropboxFile.id == record_id)
                .values(
                    name=item.get("name"),
                    path=item.get("path"),
                    created_date=item.get("created_date"),
                    modified_date=item.get("modified_date"),
                    author=item.get("author"),
                    size_bytes=item.get("size_bytes", 0),
                    content_hash=item.get("content_hash"),
                    revision=item.get("revision"),
                    level_in_tree=item.get("level_in_tree", 0),
                    tree_structure=item.get("tree_structure"),
                    last_check=current_time,
                )
            )
            result = await session.execute(stmt)
            await session.flush()
            if result.rowcount > 0:
                logger.debug(
                    f"Successfully updated: {item.get('name')} with last_check: {current_time.isoformat()}"
                )
                return True
            logger.warning(f"No rows updated for: {item.get('name')}")
            return False
        except Exception as e:
            await session.rollback()
            logger.error(f"Error updating record {item.get('name')}: {e}")
            return False

    async def _safe_delete_missing_records(
        self, session: AsyncSession, link: str, current_uids: Set[str]
    ) -> int:
        if not current_uids:
            return 0
        try:
            stmt = delete(DropboxFile).where(
                DropboxFile.link == link, ~DropboxFile.uid.in_(current_uids)
            )
            result = await session.execute(stmt)
            await session.flush()
            deleted_count = result.rowcount
            logger.debug(f"Deleted {deleted_count} missing records")
            return deleted_count
        except Exception as e:
            await session.rollback()
            logger.error(f"Error deleting missing records: {e}")
            return 0

    async def _bulk_insert_records(self, session: AsyncSession, items: List[Dict]) -> None:
        import uuid as uuid_mod

        try:
            records_to_insert = []
            for item in items:
                records_to_insert.append(
                    {
                        "id": str(uuid_mod.uuid4()),
                        "property_id": item.get("property_id"),
                        "property_title": item.get("property_title"),
                        "property_company": item.get("property_company"),
                        "link": item.get("link"),
                        "uid": item.get("uid"),
                        "name": item.get("name"),
                        "path": item.get("path"),
                        "created_date": item.get("created_date"),
                        "modified_date": item.get("modified_date"),
                        "author": item.get("author"),
                        "size_bytes": item.get("size_bytes", 0),
                        "content_hash": item.get("content_hash"),
                        "revision": item.get("revision"),
                        "file_type": item.get("file_type"),
                        "level_in_tree": item.get("level_in_tree", 0),
                        "tree_structure": item.get("tree_structure"),
                    }
                )
            await session.run_sync(
                lambda sync_session: sync_session.bulk_insert_mappings(
                    DropboxFile, records_to_insert
                )
            )
            logger.debug(f"Bulk inserted {len(records_to_insert)} records")
        except Exception as e:
            logger.error(f"Error in bulk insert: {e}")
            await self._fallback_insert_records(session, items)

    async def _fallback_insert_records(self, session: AsyncSession, items: List[Dict]) -> None:
        logger.warning("Using fallback insert method")
        for item in items:
            try:
                session.add(
                    DropboxFile(
                        property_id=item.get("property_id"),
                        property_title=item.get("property_title"),
                        property_company=item.get("property_company"),
                        link=item.get("link"),
                        uid=item.get("uid"),
                        name=item.get("name"),
                        path=item.get("path"),
                        created_date=item.get("created_date"),
                        modified_date=item.get("modified_date"),
                        author=item.get("author"),
                        size_bytes=item.get("size_bytes", 0),
                        content_hash=item.get("content_hash"),
                        revision=item.get("revision"),
                        file_type=item.get("file_type"),
                        level_in_tree=item.get("level_in_tree", 0),
                        tree_structure=item.get("tree_structure"),
                    )
                )
            except Exception as e:
                logger.warning(f"Error inserting record {item.get('name')}: {e}")

    async def _bulk_update_records(
        self, session: AsyncSession, updated_records: List[Tuple]
    ) -> None:
        try:
            batch_size = 100
            for i in range(0, len(updated_records), batch_size):
                batch = updated_records[i : i + batch_size]
                for record_id, item in batch:
                    stmt = (
                        update(DropboxFile)
                        .where(DropboxFile.id == record_id)
                        .values(
                            name=item.get("name"),
                            path=item.get("path"),
                            created_date=item.get("created_date"),
                            modified_date=item.get("modified_date"),
                            author=item.get("author"),
                            size_bytes=item.get("size_bytes", 0),
                            content_hash=item.get("content_hash"),
                            revision=item.get("revision"),
                            level_in_tree=item.get("level_in_tree", 0),
                            tree_structure=item.get("tree_structure"),
                            last_check=func.now(),
                        )
                    )
                    await session.execute(stmt)
                await session.flush()
                logger.debug(
                    f"Updated batch {i // batch_size + 1}/{(len(updated_records) - 1) // batch_size + 1}"
                )
        except Exception as e:
            logger.error(f"Error in bulk update: {e}")

    async def _verify_data_integrity_before_deletion(
        self,
        session: AsyncSession,
        link: str,
        current_uids: Set[str],
        existing_count: int,
    ) -> bool:
        try:
            current_count = len(current_uids)
            if current_count < 5:
                logger.warning(
                    f"Too few current items ({current_count}) for safe deletion analysis"
                )
                return False
            if existing_count > 0:
                ratio = current_count / existing_count
                if ratio < 0.3:
                    logger.warning(f"Current data ratio too low: {ratio:.2f} (need >= 0.3)")
                    return False
                if ratio > 3.0:
                    logger.warning(
                        f"Current data ratio too high: {ratio:.2f} (suspect data multiplication)"
                    )
                    return False
            stmt = (
                select(DropboxFile.name)
                .where(DropboxFile.link == link, DropboxFile.level_in_tree == 1)
                .limit(10)
            )
            result = await session.execute(stmt)
            top_level_files = [row[0] for row in result.fetchall()]
            if top_level_files:
                stmt_current = select(DropboxFile.name).where(
                    DropboxFile.link == link,
                    DropboxFile.uid.in_(current_uids),
                    DropboxFile.level_in_tree == 1,
                )
                result_current = await session.execute(stmt_current)
                current_top_level = [row[0] for row in result_current.fetchall()]
                preserved_ratio = len(current_top_level) / max(len(top_level_files), 1)
                if preserved_ratio < 0.5:
                    logger.warning(
                        f"Too many top-level files lost: {preserved_ratio:.2f} (need >= 0.5)"
                    )
                    return False
            logger.info(
                f"Data integrity check passed: {current_count}/{existing_count} items, "
                f"ratio: {current_count / max(existing_count, 1):.2f}"
            )
            return True
        except Exception as e:
            logger.error(f"Error in data integrity check: {e}")
            return False

    def _detect_changes(self, existing: DropboxFile, new_item: Dict) -> List[str]:
        changes = []
        last_check = existing.last_check
        current_time = datetime.now(timezone.utc)
        if last_check is None:
            last_check = current_time - timedelta(days=1)
            logger.debug(f"last_check отсутствует для {existing.name}, используем вчерашний день")
        if last_check.tzinfo is None:
            last_check = last_check.replace(tzinfo=timezone.utc)
        else:
            last_check = last_check.astimezone(timezone.utc)

        if existing.name != new_item.get("name"):
            old_name = existing.name or "Без названия"
            new_name = new_item.get("name") or "Без названия"
            changes.append(f"Переименован: '{old_name}' → '{new_name}'")
            logger.debug(f"Detected name change: {old_name} -> {new_name}")

        existing_modified = existing.modified_date
        new_modified = new_item.get("modified_date")
        if existing_modified and new_modified:
            try:
                if existing_modified.tzinfo is None:
                    existing_normalized = existing_modified.replace(tzinfo=timezone.utc)
                else:
                    existing_normalized = existing_modified.astimezone(timezone.utc)
                if new_modified.tzinfo is None:
                    new_normalized = new_modified.replace(tzinfo=timezone.utc)
                else:
                    new_normalized = new_modified.astimezone(timezone.utc)
                existing_normalized = existing_normalized.replace(microsecond=0)
                new_normalized = new_normalized.replace(microsecond=0)
                last_check_normalized = last_check.replace(microsecond=0)
                time_diff = abs((new_normalized - existing_normalized).total_seconds())
                threshold = getattr(Config, "TIME_CHANGE_THRESHOLD_SECONDS", 60)

                if time_diff > threshold:
                    if new_normalized > last_check_normalized:
                        old_date = self.format_date(existing_modified)
                        new_date = self.format_date(new_modified)
                        if new_normalized > existing_normalized:
                            changes.append(f"Обновлен: {old_date} → {new_date}")
                            logger.info(
                                f"Real change detected for {new_item.get('name')}: {old_date} -> {new_date} (after last_check: {self.format_date(last_check)})"
                            )
                        else:
                            changes.append(f"Дата изменена: {old_date} → {new_date}")
                            logger.info(
                                f"Date change detected for {new_item.get('name')}: {old_date} -> {new_date} (after last_check: {self.format_date(last_check)})"
                            )
                    elif (
                        abs((last_check_normalized - current_time).total_seconds()) < 3600
                    ):
                        same_day = (
                            new_normalized.date() == current_time.date()
                            or new_normalized.date() == last_check_normalized.date()
                        )
                        if same_day:
                            old_date = self.format_date(existing_modified)
                            new_date = self.format_date(new_modified)
                            changes.append(f"Обновлен сегодня: {old_date} → {new_date}")
                            logger.info(
                                f"Same-day change detected for {new_item.get('name')} on first run: {old_date} -> {new_date}"
                            )
                        else:
                            logger.debug(
                                f"Ignoring old change for {new_item.get('name')}: {self.format_date(new_modified)} is before last_check {self.format_date(last_check)}"
                            )
                    else:
                        logger.debug(
                            f"Ignoring old change for {new_item.get('name')}: {self.format_date(new_modified)} is before last_check {self.format_date(last_check)}"
                        )
                else:
                    logger.debug(
                        f"No significant time difference for {new_item.get('name')}: {time_diff}s < {threshold}s"
                    )
            except Exception as e:
                logger.warning(f"Error comparing dates for {new_item.get('name')}: {e}")
                logger.debug("Skipping date change notification due to comparison error")
        elif existing_modified != new_modified:
            if new_modified:
                new_normalized = (
                    new_modified.replace(tzinfo=timezone.utc)
                    if new_modified.tzinfo is None
                    else new_modified.astimezone(timezone.utc)
                )
                if new_normalized > last_check:
                    old_date = self.format_date(existing_modified)
                    new_date = self.format_date(new_modified)
                    changes.append(f"Дата добавлена: {old_date} → {new_date}")
                    logger.info(f"Date added for {new_item.get('name')}: -> {new_date}")
                else:
                    logger.debug(
                        f"Ignoring date addition for {new_item.get('name')}: {self.format_date(new_modified)} is before last_check"
                    )
            else:
                old_date = self.format_date(existing_modified)
                new_date = self.format_date(new_modified)
                changes.append(f"Дата удалена: {old_date} → {new_date}")
                logger.info(f"Date removed for {new_item.get('name')}: {old_date} -> (none)")

        existing_size = existing.size_bytes or 0
        new_size = new_item.get("size_bytes", 0)
        size_diff = abs(existing_size - new_size)
        if size_diff > 1024:
            old_size = self.format_size(existing_size)
            new_size_formatted = self.format_size(new_size)
            if new_size > existing_size:
                changes.append(f"Увеличен размер: {old_size} → {new_size_formatted}")
            else:
                changes.append(f"Уменьшен размер: {old_size} → {new_size_formatted}")
            logger.debug(
                f"Size change detected for {new_item.get('name')}: {old_size} -> {new_size_formatted}"
            )

        existing_hash = existing.content_hash
        new_hash = new_item.get("content_hash")
        if existing_hash and new_hash and existing_hash != new_hash:
            changes.append("Содержимое файла изменено")
            logger.info(
                f"Content hash changed for {new_item.get('name')}: {existing_hash[:8]}... -> {new_hash[:8]}..."
            )

        existing_path = existing.path or ""
        new_path = new_item.get("path", "")
        if existing_path != new_path:
            if existing_path and new_path:
                changes.append(f"Перемещен: {existing_path} → {new_path}")
            elif new_path:
                changes.append(f"Перемещен в: {new_path}")
            elif existing_path:
                changes.append(f"Перемещен из: {existing_path}")
            logger.debug(
                f"Path change detected for {new_item.get('name')}: {existing_path} -> {new_path}"
            )

        if changes:
            logger.info(f"Total changes detected for {new_item.get('name')}: {len(changes)} changes")
            for change in changes:
                logger.debug(f"  - {change}")
        return changes

    async def _conservative_delete_records(
        self,
        session: AsyncSession,
        link: str,
        current_uids: Set[str],
        existing_records: Dict,
    ) -> Tuple[int, List[str]]:
        if not current_uids:
            logger.warning("No current UIDs provided - skipping deletion")
            return 0, []
        try:
            to_delete_uids = set(existing_records.keys()) - current_uids
            if not to_delete_uids:
                logger.debug("No records to delete")
                return 0, []
            total_existing = len(existing_records)
            to_delete_count = len(to_delete_uids)
            deletion_ratio = to_delete_count / max(total_existing, 1)
            if deletion_ratio > 0.7:
                logger.warning(
                    f"Deletion ratio too high: {deletion_ratio:.2f} > 0.7 - aborting deletion"
                )
                return 0, []
            if len(current_uids) < total_existing * 0.2:
                logger.warning(
                    f"Too few current items for safe deletion: {len(current_uids)} < {total_existing * 0.2}"
                )
                return 0, []
            stmt = select(DropboxFile.name).where(
                DropboxFile.link == link, DropboxFile.uid.in_(to_delete_uids)
            )
            result = await session.execute(stmt)
            deleted_names = [row[0] for row in result.fetchall() if row[0]]
            stmt = delete(DropboxFile).where(
                DropboxFile.link == link, DropboxFile.uid.in_(to_delete_uids)
            )
            result = await session.execute(stmt)
            await session.flush()
            deleted_count = result.rowcount
            logger.info(
                f"Conservatively deleted {deleted_count} records ({deletion_ratio:.2f} ratio)"
            )
            return deleted_count, deleted_names
        except Exception as e:
            await session.rollback()
            logger.error(f"Error in conservative deletion: {e}")
            return 0, []

    async def backup_before_major_changes(
        self, link: str, threshold_ratio: float = 0.3
    ) -> bool:
        try:
            async with self.get_session() as session:
                stmt = select(func.count(DropboxFile.id)).where(DropboxFile.link == link)
                result = await session.execute(stmt)
                current_count = result.scalar()
                if current_count > 100:
                    logger.info(
                        f"Would create backup for {current_count} records (not implemented)"
                    )
                return True
        except Exception as e:
            logger.error(f"Error creating backup: {e}")
            return False

    async def _delete_missing_records(
        self, session: AsyncSession, link: str, current_uids: Set[str]
    ) -> int:
        if not current_uids:
            return 0
        try:
            stmt = delete(DropboxFile).where(
                DropboxFile.link == link, ~DropboxFile.uid.in_(current_uids)
            )
            result = await session.execute(stmt)
            return result.rowcount
        except Exception as e:
            logger.error(f"Error deleting missing records: {e}")
            return 0

    @staticmethod
    def format_size(size_bytes: int) -> str:
        if size_bytes == 0:
            return "0 Б"
        size_names = ["Б", "КБ", "МБ", "ГБ", "ТБ", "ПБ"]
        try:
            i = int(math.floor(math.log(size_bytes, 1024)))
            p = math.pow(1024, i)
            s = round(size_bytes / p, 2)
            return f"{s} {size_names[min(i, len(size_names) - 1)]}"
        except (ValueError, OverflowError):
            return f"{size_bytes} Б"

    @staticmethod
    def format_date(date_obj: Optional[datetime]) -> str:
        if date_obj is None:
            return "Не указано"
        try:
            if date_obj.tzinfo is not None:
                local_date = date_obj.astimezone()
                return local_date.strftime("%d.%m.%Y в %H:%M")
            return date_obj.strftime("%d.%m.%Y в %H:%M")
        except Exception as e:
            logger.warning(f"Error formatting date {date_obj}: {e}")
            return str(date_obj)

    async def close(self) -> None:
        await self.engine.dispose()
        logger.info("Database connection pool closed")
