# context.py — AnalysisContext, NotificationSettings, глобальное состояние и хелперы
import logging
import time
from datetime import datetime
from typing import Any, Dict, Optional

from dp_info.config import Config
from dp_info.utils.cache import TTLCache

logger = logging.getLogger(__name__)

# Глобальный XML-логгер (устанавливается из run.setup_logging)
xml_log: Optional[Any] = None


class NotificationSettings:
    """Централизованные настройки для системы уведомлений"""

    @staticmethod
    def should_notify_about_file(filename: str, size_bytes: int = 0) -> bool:
        if not Config.NOTIFICATIONS_ENABLED:
            return False
        if size_bytes < Config.NOTIFICATIONS_MIN_FILE_SIZE:
            return False
        if filename:
            from pathlib import Path

            file_ext = Path(filename).suffix.lower()
            if file_ext in Config.NOTIFICATIONS_EXCLUDE_EXTENSIONS:
                return False
        return True

    @staticmethod
    def is_important_file(filename: str) -> bool:
        if not filename:
            return False
        filename_lower = filename.lower()
        return any(
            keyword.strip().lower() in filename_lower
            for keyword in Config.NOTIFICATIONS_IMPORTANT_KEYWORDS
        )

    @staticmethod
    def should_notify_about_error(error_type: str) -> bool:
        if not Config.NOTIFICATIONS_ENABLED:
            return False
        technical_errors = ["rate_limit", "timeout", "connection_error", "api_error"]
        if error_type.lower() in technical_errors:
            return Config.NOTIFICATIONS_INCLUDE_TECHNICAL_ERRORS
        critical_errors = ["shared_link_not_found", "access_denied", "malformed_path"]
        return error_type.lower() in critical_errors

    @staticmethod
    def format_notification_header(notification_type: str, property_info: Dict) -> str:
        headers = {
            "new_file": "🆕 Новые файлы",
            "change": "📝 Изменения в файлах",
            "deleted_file": "🗑️ Удаленные файлы",
            "old_file": "⏰ Устаревшие файлы",
            "warning": "⚠️ Требуется внимание",
            "error": "🚨 Критическая ошибка",
            "info": "ℹ️ Информация",
        }
        header = headers.get(notification_type, "ℹ️ Информация")
        return f"{header}\n\n🏢 <b>Свойство:</b> {property_info.get('title', 'Неизвестно')}\n🏛️ <b>Компания:</b> {property_info.get('company', 'Неизвестно')}\n"

    @staticmethod
    def get_file_emoji(file_type: str) -> str:
        emoji_map = {
            "file": "📄",
            "folder": "📁",
            "image": "🖼️",
            "video": "🎥",
            "document": "📑",
            "archive": "📦",
            "spreadsheet": "📊",
            "presentation": "📽️",
            "pdf": "📕",
        }
        return emoji_map.get(file_type, "📄")

    @staticmethod
    def should_include_dropbox_link(notification_type: str) -> bool:
        return notification_type != "error"


def get_xml_logger() -> Optional[Any]:
    """Безопасно получает XML логгер"""
    return xml_log


def add_global_notification(message: str, notification_type: str = "info") -> None:
    """Глобальная функция для добавления уведомлений"""
    current_analysis.add_notification_safe(message, notification_type)


def xml_log_safe(level: str, message: str, **details: Any) -> None:
    """Безопасно логирует в XML"""
    if xml_log:
        try:
            getattr(xml_log, level.lower())(message, **details)
        except Exception as e:
            logger.error(f"Ошибка XML логирования: {e}")


class AnalysisContext:
    """Контекст анализа с thread-safe операциями и управлением уведомлениями"""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.all_data = []
        self.total_files = 0
        self.total_folders = 0
        self.total_size_bytes = 0
        self.errors_log = []
        if not hasattr(self, "notifications"):
            self.notifications = []
        self.folder_links_cache = TTLCache()
        self.failed_paths_cache = TTLCache(default_ttl=7200)
        self.processing_stats = {
            "start_time": time.time(),
            "properties_processed": 0,
            "api_requests_made": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "restricted_folders": 0,
            "separate_links_created": 0,
        }

    def clear_notifications(self) -> None:
        self.notifications = []

    def add_notification_safe(self, message: str, notification_type: str = "info") -> None:
        if not hasattr(self, "notifications"):
            self.notifications = []
        notification = {
            "timestamp": datetime.now().isoformat(),
            "type": notification_type,
            "message": message,
        }
        self.notifications.append(notification)
        logger.debug(f"Added notification ({notification_type}): {message[:100]}...")

    def get_notification_summary(self) -> Dict[str, int]:
        summary: Dict[str, int] = {}
        for notif in self.notifications:
            notif_type = notif.get("type", "unknown")
            summary[notif_type] = summary.get(notif_type, 0) + 1
        return summary


current_analysis = AnalysisContext()
