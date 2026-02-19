# DropCrawler

Мониторинг общих папок Dropbox по списку из XML-фида: сравнение с БД, детекция изменений и опциональные уведомления в Telegram.

---

## Возможности

- **Парсинг фида** — список объектов недвижимости (или иных «свойств») с Dropbox-ссылками загружается из XML по URL.
- **Сканирование Dropbox** — обход shared link, получение метаданных файлов (имя, размер, дата).
- **Хранение в PostgreSQL** — состояние файлов по каждой ссылке; bulk-вставка и обновление.
- **Детекция изменений** — новые, изменённые и удалённые файлы; пороги по размеру и времени.
- **Telegram** — уведомления о важных изменениях (настраиваемые ключевые слова, фильтры).
- **App-based OAuth** — один раз пройти авторизацию, токены сохраняются в `dropbox_tokens.json` и автоматически обновляются по `refresh_token`.

---

## Требования

- Python 3.10+
- PostgreSQL
- Dropbox App (App Console) с `App key` и `App secret`
- Опционально: Telegram-бот и chat ID для уведомлений

---

## Установка

```bash
git clone <repo>
cd DropCrawler
python -m venv venv
venv\Scripts\activate   # Windows
# source venv/bin/activate  # Linux/macOS
pip install -r requirements.txt
```

Скопируйте `.env.example` в `.env` (или создайте `.env` вручную) и заполните переменные.

---

## Конфигурация (.env)

| Переменная | Описание |
|------------|----------|
| `FEED_XML` | URL XML-фида со списком свойств (ссылки на Dropbox). |
| `DATABASE_URL` | Подключение к PostgreSQL, например `postgresql+asyncpg://user:pass@host:5432/dbname`. |
| `DROPBOX_APP_KEY` | App key из Dropbox App Console. |
| `DROPBOX_APP_SECRET` | App secret из Dropbox App Console. |
| `TELEGRAM_BOT_TOKEN` | Токен бота (если нужны уведомления). |
| `TELEGRAM_CHAT_ID` | ID чата для отправки сообщений. |

Дополнительные параметры (лимиты, кэш, таймауты) задаются в том же `.env`; полный список — в `dp_info/config.py`.

---

## Первый запуск: авторизация Dropbox

При использовании App-based auth нужно один раз получить токены и сохранить их в `dropbox_tokens.json`:

```bash
py dropbox_oauth.py
```

1. Скрипт выведет ссылку — откройте её в браузере.
2. Войдите в Dropbox и разрешите доступ приложению.
3. Скопируйте код с страницы и вставьте в консоль по запросу скрипта.
4. Токены будут записаны в `dropbox_tokens.json`; дальше монитор подхватит их сам и будет обновлять по `refresh_token`.

---

## Запуск монитора

```bash
py dp_info.py
```

Скрипт загружает фид, для каждого свойства проверяет Dropbox по shared link, сверяет данные с БД и при изменениях может отправлять уведомления в Telegram. Логи и XML-отчёты пишутся в каталог `logs/` (если включён XML-логгер).

---

## Структура проекта

```
DropCrawler/
├── dp_info.py              # Точка входа
├── dropbox_oauth.py        # Однократная OAuth-авторизация Dropbox
├── dropbox_tokens.json     # Токены (создаётся после OAuth, не коммитить)
├── requirements.txt
├── .env                    # Конфигурация (не коммитить)
│
└── dp_info/
    ├── config.py           # Загрузка настроек из .env
    ├── main.py             # DropboxMonitor, оркестрация
    ├── run.py              # Настройка логирования
    ├── context.py          # Контекст анализа
    │
    ├── database/           # PostgreSQL, модели, bulk-операции
    ├── dropbox/            # DropboxManager, токены, rate limit
    ├── telegram/           # Отправка уведомлений
    ├── xml/                # Парсер фида, XML-логгер
    └── utils/              # Кэш, анализаторы важности файлов
```

---

## Оптимизация парсинга

- **Кэш фида** — `FEED_CACHE_TTL` (сек.), кэш результата парсинга XML.
- **Кэш метаданных** — `METADATA_CACHE_TTL` (сек.), кэш ответов Dropbox по shared link.
- **Параллелизм** — `MAX_CONCURRENT_PROPERTIES` (рекомендуется 2–3 при стабильном лимите API).
- **Пул потоков Dropbox** — `DROPBOX_EXECUTOR_WORKERS` (по умолчанию 6) для вызовов SDK.

---

## Лицензия

DropCrawler распространяется под лицензией **GNU General Public License v3.0** (GPL-3.0).  
Текст лицензии: [LICENSE](LICENSE), общее описание: <https://www.gnu.org/licenses/gpl-3.0.html>.
