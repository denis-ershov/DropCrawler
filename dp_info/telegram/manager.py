# telegram/manager.py — TelegramManager
import asyncio
import logging
import time
from typing import Dict, List

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError

from dp_info.config import Config

logger = logging.getLogger(__name__)


class TelegramManager:
    def __init__(self, bot_token: str, chat_id: str):
        if not bot_token or not chat_id:
            raise ValueError("Bot token and chat ID are required")

        self.bot = Bot(
            token=bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML)
        )
        self.chat_id = chat_id
        self.max_message_length = Config.TELEGRAM_MESSAGE_MAX_LENGTH
        self.message_timeout = Config.TELEGRAM_MESSAGE_TIMEOUT
        self.total_timeout = Config.TELEGRAM_TOTAL_TIMEOUT
        self.rate_limit_delay = Config.TELEGRAM_RATE_DELAY
        self.max_retries_per_message = Config.TELEGRAM_MAX_RETRIES

        logger.info(f"TelegramManager initialized for chat: {chat_id}")
        logger.info(f"Timeouts: message={self.message_timeout}s, total={self.total_timeout}s")

    async def send_notifications(self, notifications: List[Dict]) -> bool:
        """ИСПРАВЛЕНО: Отправляет ВСЕ уведомления, разбивая длинные"""
        if not notifications:
            logger.info("No notifications to send")
            return True

        start_time = time.time()

        try:
            logger.info(f"Sending ALL {len(notifications)} notifications (will split long messages)")

            # Группируем уведомления
            grouped = self._group_notifications_improved(notifications)

            # Отправляем все уведомления
            async with asyncio.timeout(self.total_timeout):
                sent_count = await self._send_all_grouped_notifications_full(grouped)

            elapsed = time.time() - start_time
            logger.info(f"✅ Successfully sent {sent_count} message(s) in {elapsed:.1f}s")
            return True

        except asyncio.TimeoutError:
            elapsed = time.time() - start_time
            logger.error(f"❌ Notifications timeout after {elapsed:.1f}s")
            return False

        except Exception as e:
            elapsed = time.time() - start_time
            logger.error(f"❌ Error sending notifications after {elapsed:.1f}s: {e}")
            return False

    async def _send_all_grouped_notifications_full(self, grouped: Dict[str, List[str]]) -> int:
        """НОВЫЙ МЕТОД: Отправляет все уведомления полностью, разбивая длинные"""
        sent_count = 0

        # Приоритетный порядок
        priority_order = [
            'priority_new_file', 'priority_change', 'priority_warning', 'priority_error',
            'new_file', 'change', 'deleted_file', 'old_file', 'warning', 'info', 'error'
        ]

        for notif_type in priority_order:
            if notif_type not in grouped:
                continue

            messages = grouped[notif_type]

            # Определяем заголовок
            if notif_type.startswith('priority_'):
                base_type = notif_type.replace('priority_', '')
                header = f"🚨 ПРИОРИТЕТ: {self._get_header_for_type(base_type)}"
            else:
                header = self._get_header_for_type(notif_type)

            # Обрабатываем каждое сообщение
            for msg_index, message in enumerate(messages):
                # Проверяем длину сообщения
                if len(message) <= self.max_message_length - 200:
                    # Сообщение помещается целиком
                    if await self._send_message_with_timeout_and_retry(message):
                        sent_count += 1
                else:
                    # Разбиваем длинное сообщение
                    logger.info(f"Splitting long message ({len(message)} chars) for {notif_type}")
                    message_parts = self._split_long_message(message, header)

                    for part_index, part in enumerate(message_parts):
                        if await self._send_message_with_timeout_and_retry(part):
                            sent_count += 1
                        else:
                            logger.warning(f"Failed to send part {part_index + 1} of {notif_type}")

                        # Пауза между частями
                        if part_index < len(message_parts) - 1:
                            await asyncio.sleep(0.5)

                # Пауза между сообщениями разных типов
                if msg_index < len(messages) - 1:
                    delay = 0.5 if notif_type.startswith('priority_') else self.rate_limit_delay
                    await asyncio.sleep(delay)

        return sent_count

    def _group_notifications_improved(self, notifications: List[Dict]) -> Dict[str, List[str]]:
        """ИСПРАВЛЕНО: Группировка с приоритизацией важных уведомлений"""
        grouped = {}

        for notif in notifications:
            notif_type = notif.get('type', 'info')
            message = notif.get('message', '')

            # Определяем приоритет уведомления
            is_priority = any(keyword in message.lower() for keyword in [
                'важные', 'срочно', 'важно', 'critical', 'urgent', 'прайс', 'price'
            ])

            # Добавляем префикс для приоритетных уведомлений
            if is_priority:
                notif_type = f"priority_{notif_type}"

            if notif_type not in grouped:
                grouped[notif_type] = []

            grouped[notif_type].append(message)

        return grouped

    async def _send_all_grouped_notifications(self, grouped: Dict[str, List[str]]) -> int:
        """ИСПРАВЛЕНО: Отправляет приоритетные уведомления первыми"""
        sent_count = 0

        # НОВЫЙ порядок: сначала приоритетные, потом обычные
        priority_order = [
            'priority_new_file', 'priority_change', 'priority_warning', 'priority_error',  # Приоритетные
            'new_file', 'change', 'deleted_file', 'old_file', 'warning', 'info', 'error'   # Обычные
        ]

        for notif_type in priority_order:
            if notif_type not in grouped:
                continue

            messages = grouped[notif_type]

            # Определяем заголовок
            if notif_type.startswith('priority_'):
                base_type = notif_type.replace('priority_', '')
                header = f"🚨 ПРИОРИТЕТ: {self._get_header_for_type(base_type)}"
            else:
                header = self._get_header_for_type(notif_type)

            # Разбиваем на сообщения по лимиту Telegram
            message_batches = self._split_messages_by_length(messages, header)

            for batch_index, batch_text in enumerate(message_batches):
                if len(message_batches) > 1:
                    header_with_part = f"{header} (Часть {batch_index + 1}/{len(message_batches)})"
                    final_text = batch_text.replace(header, header_with_part)
                else:
                    final_text = batch_text

                if await self._send_message_with_timeout_and_retry(final_text):
                    sent_count += 1
                else:
                    logger.warning(f"Failed to send batch {batch_index + 1} for type: {notif_type}")

                # Приоритетные сообщения отправляем быстрее
                if notif_type.startswith('priority_'):
                    await asyncio.sleep(0.5)  # Меньше задержки
                else:
                    await asyncio.sleep(self.rate_limit_delay)

        return sent_count

    def _split_messages_by_length(self, messages: List[str], header: str) -> List[str]:
        """ИСПРАВЛЕНО: Умная разбивка сообщений с сохранением контекста"""
        message_batches = []

        for message in messages:
            # Если сообщение помещается в один батч
            if len(message) <= self.max_message_length - 200:
                message_batches.append(message)
            else:
                # Разбиваем длинное сообщение на части
                parts = self._split_long_message(message, header)
                message_batches.extend(parts)

        return message_batches

    def _split_long_message(self, message: str, header: str) -> List[str]:
        """НОВЫЙ МЕТОД: Разбивает длинное сообщение на логические части"""
        lines = message.split('\n')
        parts = []
        current_part = []
        current_length = 0

        # Извлекаем заголовок и информацию о свойстве
        property_info_lines = []
        content_lines = []

        in_header = True
        for line in lines:
            if in_header and (line.startswith('🏢') or line.startswith('🏛️') or line.startswith('🆕') or line.startswith('📝')):
                property_info_lines.append(line)
            elif line.strip() == "":
                if in_header:
                    in_header = False
                content_lines.append(line)
            else:
                in_header = False
                content_lines.append(line)

        # Формируем части
        part_number = 1
        current_part = property_info_lines[:]  # Начинаем с информации о свойстве
        current_length = len('\n'.join(current_part))

        i = 0
        while i < len(content_lines):
            line = content_lines[i]
            line_length = len(line) + 1  # +1 для \n

            # Проверяем группы файлов
            if line.startswith('⭐') or line.startswith('📄') or line.startswith('🔗'):
                # Начало новой секции - проверяем, поместится ли вся секция
                section_lines = [line]
                section_length = line_length

                # Собираем всю секцию до следующего заголовка
                j = i + 1
                while j < len(content_lines):
                    next_line = content_lines[j]
                    if next_line.startswith('⭐') or next_line.startswith('📄') or next_line.startswith('🔗') or next_line.startswith('📊'):
                        break
                    section_lines.append(next_line)
                    section_length += len(next_line) + 1
                    j += 1

                # Если секция помещается в текущую часть
                if current_length + section_length < self.max_message_length - 300:
                    current_part.extend(section_lines)
                    current_length += section_length
                    i = j
                else:
                    # Завершаем текущую часть и начинаем новую
                    if len(current_part) > len(property_info_lines):
                        # Добавляем номер части к заголовку
                        part_header = f"{current_part[0]} (Часть {part_number})"
                        current_part[0] = part_header
                        parts.append('\n'.join(current_part))
                        part_number += 1

                    # Начинаем новую часть
                    current_part = property_info_lines[:]
                    current_part.extend(section_lines)
                    current_length = len('\n'.join(current_part))
                    i = j
            else:
                # Обычная строка
                if current_length + line_length < self.max_message_length - 300:
                    current_part.append(line)
                    current_length += line_length
                    i += 1
                else:
                    # Завершаем текущую часть
                    if len(current_part) > len(property_info_lines):
                        part_header = f"{current_part[0]} (Часть {part_number})"
                        current_part[0] = part_header
                        parts.append('\n'.join(current_part))
                        part_number += 1

                    # Начинаем новую часть
                    current_part = property_info_lines[:]
                    current_part.append(line)
                    current_length = len('\n'.join(current_part))
                    i += 1

        # Добавляем последнюю часть
        if len(current_part) > len(property_info_lines):
            if part_number > 1:
                part_header = f"{current_part[0]} (Часть {part_number})"
                current_part[0] = part_header
            parts.append('\n'.join(current_part))

        return parts

    async def _send_message_with_timeout_and_retry(self, message_text: str) -> bool:
        """Отправляет сообщение с таймаутом и повторными попытками"""
        for attempt in range(self.max_retries_per_message):
            try:
                async with asyncio.timeout(self.message_timeout):
                    await self.bot.send_message(
                        chat_id=self.chat_id,
                        text=message_text
                    )
                return True

            except asyncio.TimeoutError:
                logger.warning(f"Message timeout on attempt {attempt + 1}/{self.max_retries_per_message}")
                if attempt < self.max_retries_per_message - 1:
                    await asyncio.sleep(2.0 * (attempt + 1))
                    continue
                return False

            except TelegramAPIError as e:
                error_str = str(e).lower()

                # Неретраимая ошибка: бот не является участником канала
                if 'bot is not a member of the channel chat' in error_str:
                    logger.error(
                        "Telegram error: bot is not a member of the channel chat. "
                        "Добавьте бота в канал и дайте ему права отправки сообщений."
                    )
                    return False

                # Для rate limit ошибок - ждем дольше
                if 'rate limit' in error_str or 'too many requests' in error_str:
                    wait_time = 10.0 * (attempt + 1)
                    logger.warning(f"Telegram rate limit, waiting {wait_time}s (attempt {attempt + 1})")
                    await asyncio.sleep(wait_time)
                    continue

                # Для других API ошибок - короткая задержка
                elif 'bad request' not in error_str:
                    logger.warning(f"Telegram API error (attempt {attempt + 1}): {e}")
                    if attempt < self.max_retries_per_message - 1:
                        await asyncio.sleep(3.0 * (attempt + 1))
                        continue

                logger.error(f"Telegram API error: {e}")
                return False

            except Exception as e:
                logger.error(f"Unexpected error sending message (attempt {attempt + 1}): {e}")
                if attempt < self.max_retries_per_message - 1:
                    await asyncio.sleep(3.0 * (attempt + 1))
                    continue
                return False

        return False

    def _get_header_for_type(self, notif_type: str) -> str:
        """Возвращает заголовок для типа уведомления"""
        headers = {
            "change": "📝 ИЗМЕНЕНИЯ В ФАЙЛАХ",
            "new_file": "🆕 НОВЫЕ ФАЙЛЫ",
            "deleted_file": "🗑️ УДАЛЕННЫЕ ФАЙЛЫ",
            "old_file": "⏰ УСТАРЕВШИЕ ФАЙЛЫ",
            "warning": "⚠️ ПРЕДУПРЕЖДЕНИЯ",
            "info": "ℹ️ ИНФОРМАЦИЯ",
            "error": "🚨 КРИТИЧЕСКИЕ ОШИБКИ"
        }
        return headers.get(notif_type, "ℹ️ ИНФОРМАЦИЯ")

    async def send_summary_notification(self, total_properties: int, total_time: float,
                                      stats: Dict) -> bool:
        """Отправляет итоговое уведомление с краткой статистикой"""
        try:
            summary_text = f"""
<b>📊 ОТЧЕТ DROPBOX MONITOR</b>

⏱️ <b>Время выполнения:</b> {total_time:.1f} секунд
🏢 <b>Обработано свойств:</b> {total_properties}
📡 <b>API запросов:</b> {stats.get('api_requests_made', 0)}
💾 <b>Попаданий в кэш:</b> {stats.get('cache_hits', 0)}
🔒 <b>Ограниченных папок:</b> {stats.get('restricted_folders', 0)}
🔗 <b>Создано ссылок:</b> {stats.get('separate_links_created', 0)}

✅ <b>Мониторинг завершен успешно</b>
            """

            async with asyncio.timeout(15):  # Короткий таймаут для итогового сообщения
                await self.bot.send_message(
                    chat_id=self.chat_id,
                    text=summary_text.strip()
                )

            logger.info("✅ Summary notification sent")
            return True

        except Exception as e:
            logger.error(f"Failed to send summary notification: {e}")
            return False

    async def send_error_notification(self, error_message: str) -> bool:
        """Отправляет экстренное уведомление об ошибке"""
        try:
            error_text = f"""
<b>🚨 КРИТИЧЕСКАЯ ОШИБКА</b>

❌ <b>Ошибка:</b> {error_message[:500]}

⚠️ Требуется проверка системы мониторинга
            """

            async with asyncio.timeout(10):  # Очень короткий таймаут для экстренных сообщений
                await self.bot.send_message(
                    chat_id=self.chat_id,
                    text=error_text.strip()
                )

            return True

        except Exception as e:
            logger.error(f"Failed to send error notification: {e}")
            return False

    async def close(self):
        """Закрывает сессию бота"""
        try:
            await self.bot.session.close()
            logger.info("Telegram bot session closed")
        except Exception as e:
            logger.error(f"Error closing Telegram session: {e}")
