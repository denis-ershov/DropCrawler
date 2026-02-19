# Точка входа: загрузка окружения, настройка логирования, запуск main()
import asyncio
from pathlib import Path

from dotenv import load_dotenv

# Загрузка .env из директории скрипта (важно для cron: у него другая CWD)
PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(PROJECT_ROOT / ".env")

from dp_info.run import setup_logging
from dp_info.main import main

if __name__ == "__main__":
    setup_logging()
    asyncio.run(main())
