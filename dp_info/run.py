# run.py — setup_logging, logger
import logging
import os
import traceback
from pathlib import Path

from dp_info import context
from dp_info.config import Config
from dp_info.xml.logger import SimpleXMLLogger

logger = logging.getLogger(__name__)


def setup_logging() -> logging.Logger:
    """Настраивает систему логирования с XML логгером"""
    log_level = os.getenv('LOG_LEVEL', 'INFO').upper()
    log_file = os.getenv('LOG_FILE', 'dropbox_monitor.log')

    logging.basicConfig(
        level=getattr(logging, log_level),
        format='%(asctime)s - %(name)s - %(levelname)s - [%(funcName)s:%(lineno)d] - %(message)s',
        handlers=[
            logging.FileHandler(log_file, encoding='utf-8'),
            logging.StreamHandler()
        ]
    )

    # Уменьшаем уровень логирования для внешних библиотек
    logging.getLogger('aiohttp').setLevel(logging.WARNING)
    logging.getLogger('asyncio').setLevel(logging.WARNING)
    logging.getLogger('sqlalchemy').setLevel(logging.WARNING)
    logging.getLogger('dropbox').setLevel(logging.WARNING)

    logger_instance = logging.getLogger(__name__)

    # Инициализируем XML логгер и сохраняем в контексте
    if Config.XML_LOG_ENABLED:
        try:
            log_dir = Path(Config.XML_LOG_DIR)
            log_dir.mkdir(exist_ok=True, parents=True)

            xml_logger = SimpleXMLLogger(Config.XML_LOG_DIR)
            xml_logger.info(
                "Система логирования инициализирована",
                log_level=log_level,
                log_file=log_file,
                xml_enabled=True
            )
            logger_instance.info(f"✅ XML логгер включен: {xml_logger.get_log_path()}")
            context.xml_log = xml_logger
        except Exception as e:
            logger_instance.error(f"❌ Не удалось инициализировать XML логгер: {e}")
            logger_instance.error(traceback.format_exc())
            context.xml_log = None
    else:
        context.xml_log = None
        logger_instance.info("XML логгер отключен (XML_LOG_ENABLED=false)")

    return logger_instance
