# Конфигурация из переменных окружения (единая точка для всего приложения)
import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


class Config:
    # Dropbox API
    DROPBOX_APP_KEY = os.getenv("DROPBOX_APP_KEY")
    DROPBOX_APP_SECRET = os.getenv("DROPBOX_APP_SECRET")
    DROPBOX_ACCESS_TOKEN = os.getenv("DROPBOX_ACCESS_TOKEN")
    DROPBOX_REQUESTS_PER_MINUTE = int(os.getenv("DROPBOX_REQUESTS_PER_MINUTE", "20"))
    DROPBOX_BURST_REQUESTS = int(os.getenv("DROPBOX_BURST_REQUESTS", "3"))
    DROPBOX_COOLDOWN_AFTER_ERROR = int(os.getenv("DROPBOX_COOLDOWN_AFTER_ERROR", "15"))
    DROPBOX_MAX_RETRIES = int(os.getenv("DROPBOX_MAX_RETRIES", "2"))
    DROPBOX_EXECUTOR_WORKERS = int(os.getenv("DROPBOX_EXECUTOR_WORKERS", "6"))  # потоков для run_in_executor

    # Database
    DATABASE_URL = os.getenv("DATABASE_URL")
    DATABASE_POOL_SIZE = int(os.getenv("DATABASE_POOL_SIZE", "15"))
    DATABASE_MAX_OVERFLOW = int(os.getenv("DATABASE_MAX_OVERFLOW", "30"))
    DATABASE_TIMEOUT = int(os.getenv("DATABASE_TIMEOUT", "30"))

    # XML Feed
    FEED_XML_URL = os.getenv("FEED_XML")
    FEED_TIMEOUT = int(os.getenv("FEED_TIMEOUT", "60"))
    FEED_CACHE_TTL = int(os.getenv("FEED_CACHE_TTL", "300"))  # 0 = отключить кэш фида

    # XML Logger
    XML_LOG_ENABLED = os.getenv("XML_LOG_ENABLED", "true").lower() == "true"
    XML_LOG_DIR = os.getenv("XML_LOG_DIR", "logs")

    # Telegram
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
    TELEGRAM_MESSAGE_MAX_LENGTH = int(os.getenv("TELEGRAM_MESSAGE_MAX_LENGTH", "4000"))
    TELEGRAM_MESSAGE_TIMEOUT = int(os.getenv("TELEGRAM_MESSAGE_TIMEOUT", "45"))
    TELEGRAM_TOTAL_TIMEOUT = int(os.getenv("TELEGRAM_TOTAL_TIMEOUT", "1800"))
    TELEGRAM_RATE_DELAY = float(os.getenv("TELEGRAM_RATE_DELAY", "1.2"))
    TELEGRAM_MAX_RETRIES = int(os.getenv("TELEGRAM_MAX_RETRIES", "3"))

    # Processing
    MAX_CONCURRENT_PROPERTIES = int(os.getenv("MAX_CONCURRENT_PROPERTIES", "1"))
    PROPERTY_PROCESSING_DELAY = float(os.getenv("PROPERTY_PROCESSING_DELAY", "2.0"))

    # Cache
    CACHE_TTL = int(os.getenv("CACHE_TTL", "3600"))
    MAX_CACHE_SIZE = int(os.getenv("MAX_CACHE_SIZE", "10000"))
    METADATA_CACHE_TTL = int(os.getenv("METADATA_CACHE_TTL", "180"))  # кэш get_shared_link_metadata, 0 = отключить

    # Изменения и уведомления
    SIZE_CHANGE_THRESHOLD_BYTES = int(os.getenv("SIZE_CHANGE_THRESHOLD_BYTES", "1024"))
    NOTIFICATIONS_ENABLED = os.getenv("NOTIFICATIONS_ENABLED", "true").lower() == "true"
    NOTIFICATIONS_INCLUDE_TECHNICAL_ERRORS = os.getenv("NOTIFICATIONS_INCLUDE_TECHNICAL_ERRORS", "false")
    NOTIFICATIONS_IMPORTANT_ONLY = os.getenv("NOTIFICATIONS_IMPORTANT_ONLY", "true")
    NOTIFICATIONS_IMPORTANT_KEYWORDS = (
        os.getenv(
            "NOTIFICATIONS_IMPORTANT_KEYWORDS",
            "pricelist,price,prices,availability,disponibilidad,прайс,цена,цены,наличие,stock,inventory,tariff,тариф",
        ).split(",")
    )
    NOTIFICATIONS_MIN_FILE_SIZE = int(os.getenv("NOTIFICATIONS_MIN_FILE_SIZE", "0"))
    NOTIFICATIONS_EXCLUDE_EXTENSIONS = (
        os.getenv("NOTIFICATIONS_EXCLUDE_EXTENSIONS", "").split(",")
        if os.getenv("NOTIFICATIONS_EXCLUDE_EXTENSIONS")
        else []
    )
    NOTIFICATIONS_INCLUDE_OLD_FILES = os.getenv("NOTIFICATIONS_INCLUDE_OLD_FILES", "false").lower() == "true"
    NOTIFICATIONS_OLD_FILE_THRESHOLD_DAYS = int(os.getenv("NOTIFICATIONS_OLD_FILE_THRESHOLD_DAYS", "40"))

    # Таймауты
    OPERATION_TIMEOUT = int(os.getenv("OPERATION_TIMEOUT", "30"))
    PROPERTY_TIMEOUT = int(os.getenv("PROPERTY_TIMEOUT", "300"))
    MAX_RATE_LIMIT_WAIT = float(os.getenv("MAX_RATE_LIMIT_WAIT", "30.0"))
    TIME_CHANGE_THRESHOLD_SECONDS = int(os.getenv("TIME_CHANGE_THRESHOLD_SECONDS", "60"))

    SAME_DAY_DETECTION_ENABLED = os.getenv("SAME_DAY_DETECTION_ENABLED", "true").lower() == "true"
    FIRST_RUN_DETECTION_HOURS = int(os.getenv("FIRST_RUN_DETECTION_HOURS", "1"))

    PRIORITY_KEYWORDS = [
        "pricelist", "price list", "price-list", "prices", "price", "pricing",
        "прайс", "прайслист", "прайс-лист", "цена", "цены", "ценник", "стоимость",
        "лист", "lista", "precio", "precios",
        "availability", "available", "stock", "inventory", "наличие", "в наличии",
        "disponible", "disponibilidad", "disponibles", "inventario",
        "свободно", "доступно", "резерв",
        "tariff", "тариф", "тарифы", "rate", "rates", "условия", "payment",
        "оплата", "платеж", "condiciones", "pago", "tarifa",
        "update", "updated", "new", "latest", "current", "actual",
        "обновление", "обновлен", "новый", "актуальный", "свежий",
        "actualizado", "nuevo", "actual",
        "offer", "special", "discount", "promotion", "sale",
        "предложение", "скидка", "акция", "распродажа", "спецпредложение",
        "oferta", "descuento", "promocion", "rebaja",
    ]

    URGENT_KEYWORDS = [
        "urgent", "срочно", "emergency", "важно", "critical", "hot",
        "urgente", "importante", "critico",
    ]


class SafetyConfig:
    """Конфигурация безопасности для предотвращения ложных удалений"""

    DELETION_ENABLED = os.getenv("ENABLE_DROPBOX_DELETION", "false").lower() == "true"
    DEBUG_MODE = os.getenv("DROPBOX_DEBUG_MODE", "false").lower() == "true"

    @classmethod
    def log_configuration(cls) -> None:
        import logging
        log = logging.getLogger(__name__)
        log.info("🛡️ SAFETY CONFIGURATION:")
        log.info("   Deletion enabled: %s", cls.DELETION_ENABLED)
        log.info("   Debug mode: %s", cls.DEBUG_MODE)
