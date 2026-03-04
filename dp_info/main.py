# main.py — DropboxAnalyzer, DropboxMonitor, main
import asyncio
import hashlib
import logging
import os
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from dp_info.config import Config, SafetyConfig
from dp_info.context import (
    AnalysisContext,
    current_analysis,
    get_current_analysis,
    merge_task_context_to_global,
    reset_task_analysis_context,
    set_task_analysis_context,
    xml_log_safe,
)
from dp_info.database.manager import DatabaseManager
from dp_info.database.models import DropboxFile
from dp_info.dropbox import DropboxManager, SkippedFolderException
from dp_info.telegram import TelegramManager
from dp_info.utils.cache import TTLCache
from dp_info.xml.logger import SimpleXMLLogger
from dp_info.xml.parser import XMLFeedParser

logger = logging.getLogger(__name__)

# Логируем конфигурацию безопасности при загрузке модуля
SafetyConfig.log_configuration()

class DropboxAnalyzer:
    """Исправленная версия DropboxAnalyzer с безопасной логикой"""
    
    def __init__(self, db_manager, dropbox_manager):
        self.db = db_manager
        self.dropbox = dropbox_manager
        self.max_concurrent_folders = int(os.getenv('MAX_CONCURRENT_FOLDERS', '5'))
        
        # НОВОЕ: Флаг для отключения удаления
        self.deletion_enabled = os.getenv('ENABLE_DROPBOX_DELETION', 'false').lower() == 'true'
        self.debug_mode = os.getenv('DROPBOX_DEBUG_MODE', 'false').lower() == 'true'
        
        logger.info(f"DropboxAnalyzer initialized (deletion_enabled: {self.deletion_enabled})")
    
    def _create_truly_stable_uid(self, metadata, property_id: str, traversal_path: str = "") -> str:
        """ИСПРАВЛЕНО: Создает действительно стабильный UID с правильными путями"""
        try:
            name = getattr(metadata, 'name', 'unknown')
            
            # Определяем тип объекта более надежно
            if hasattr(metadata, '__class__'):
                class_name = metadata.__class__.__name__
                if 'Folder' in class_name:
                    object_type = "folder"
                else:
                    object_type = "file"
            else:
                object_type = "unknown"
            
            # ИСПРАВЛЕНО: Создаем стабильный путь правильно
            if hasattr(metadata, 'path_display') and metadata.path_display:
                # Используем официальный путь
                relative_path = metadata.path_display.strip('/')
            elif traversal_path and traversal_path != "":
                # Строим путь из traversal_path
                clean_path = traversal_path.strip('/')
                if clean_path:
                    relative_path = f"{clean_path}/{name}"
                else:
                    relative_path = name
            else:
                relative_path = name
            
            # Нормализуем путь
            relative_path = relative_path.replace('//', '/').strip('/')
            
            # Создаем уникальный ключ
            stable_key = f"prop_{property_id}::{object_type}::{relative_path}"
            
            # Используем SHA-256 для уникальности
            stable_uid = hashlib.sha256(stable_key.encode('utf-8')).hexdigest()[:20]
            
            if SafetyConfig.DEBUG_MODE:
                logger.debug(f"Stable UID: {stable_key} -> {stable_uid}")
                
            return stable_uid
            
        except Exception as e:
            logger.error(f"Error creating stable UID: {e}")
            # Fallback UID
            fallback_key = f"error_{property_id}_{getattr(metadata, 'name', 'unknown')}_{datetime.now().timestamp()}"
            return hashlib.md5(fallback_key.encode()).hexdigest()[:16]
        
    def _get_importance_message(self, filename: str) -> str:
        """НОВЫЙ МЕТОД: Возвращает сообщение о важности файла"""
        if not filename:
            return ""
        
        filename_lower = filename.lower()
        
        if any(keyword in filename_lower for keyword in ['pricelist', 'прайс', 'price', 'precio']):
            return "💰 <b>Важно:</b> файл содержит прайс-лист — возможно, обновлены цены"
        elif any(keyword in filename_lower for keyword in ['availability', 'наличие', 'disponibilidad', 'stock']):
            return "📦 <b>Важно:</b> файл содержит информацию о наличии — возможно, обновлен склад"
        elif any(keyword in filename_lower for keyword in ['update', 'обновление', 'new', 'actualizado']):
            return "🔄 <b>Внимание:</b> файл содержит обновления — проверьте изменения"
        elif any(keyword in filename_lower for keyword in ['offer', 'предложение', 'discount', 'oferta']):
            return "🎯 <b>Внимание:</b> файл содержит спецпредложения — возможны новые акции"
        elif any(keyword in filename_lower for keyword in ['tariff', 'тариф', 'rate', 'условия']):
            return "📋 <b>Важно:</b> файл содержит тарифы или условия"
        else:
            return "⭐ <b>Важно:</b> файл содержит ключевые данные"
    
    def extract_file_info_fixed(self, metadata, level: int = 0, shared_link_used: str = None, 
                           property_info: Dict = None, traversal_path: str = "") -> Dict:
        """ИСПРАВЛЕНО: Извлечение информации о файле с правильными путями"""
        try:
            property_id = property_info.get('id', 'unknown') if property_info else 'unknown'
            
            # КРИТИЧНО: Используем исправленный метод создания UID
            stable_uid = self._create_truly_stable_uid(metadata, property_id, traversal_path)
            
            name = getattr(metadata, 'name', 'Без названия')
            
            # Получаем размер безопасно
            size_bytes = 0
            if hasattr(metadata, 'size') and metadata.size is not None:
                size_bytes = int(metadata.size)
            
            # Получаем даты безопасно
            client_modified = getattr(metadata, 'client_modified', None)
            server_modified = getattr(metadata, 'server_modified', None)
            
            # Нормализуем даты
            final_modified_date = self._normalize_datetime(server_modified or client_modified)
            final_created_date = self._normalize_datetime(client_modified or server_modified)
            
            # ИСПРАВЛЕНО: Получаем путь правильно
            if hasattr(metadata, 'path_display') and metadata.path_display:
                # Используем официальный путь от Dropbox
                stable_path = metadata.path_display.lstrip('/')
            elif traversal_path:
                # Строим путь из traversal_path
                if traversal_path.startswith('/'):
                    stable_path = f"{traversal_path.lstrip('/')}/{name}"
                else:
                    stable_path = f"{traversal_path}/{name}" if traversal_path else name
            else:
                stable_path = name
            
            # Остальная информация
            author = self._extract_author_safely(metadata)
            content_hash = getattr(metadata, 'content_hash', None)
            rev = getattr(metadata, 'rev', None)
            
            # Определяем тип файла
            file_type = self._determine_file_type(name)
            
            file_info = {
                "property_id": property_id,
                "property_title": property_info.get('title', 'unknown') if property_info else 'unknown',
                "property_company": property_info.get('company', 'unknown') if property_info else 'unknown',
                "link": shared_link_used or '',
                "uid": stable_uid,
                "name": name,
                "path": stable_path,
                "created_date": final_created_date,
                "modified_date": final_modified_date,
                "author": author,
                "size_bytes": size_bytes,
                "content_hash": str(content_hash) if content_hash else None,
                "revision": str(rev) if rev else None,
                "file_type": file_type,
                "level_in_tree": level,
                "tree_structure": {
                    "type": file_type,
                    "name": name,
                    "level": level,
                    "stable_path": stable_path,
                    "stable_uid": stable_uid,
                    "property_id": property_id
                }
            }
            
            logger.debug(f"✅ File info extracted: {name} (UID: {stable_uid}, Property: {property_id})")
            return file_info
            
        except Exception as e:
            logger.error(f"Error extracting file info: {e}")
            return self._create_fallback_file_info(metadata, property_info, level, shared_link_used)
    
    def reset_analysis_data_completely(self):
        """ИСПРАВЛЕНО: Полная изоляция данных между анализами с безопасной проверкой property_id"""
        global current_analysis
        
        # ИСПРАВЛЕНО: Безопасная проверка current_property_info
        current_property_id = None
        if hasattr(self, '_current_property_info') and self._current_property_info is not None:
            current_property_id = str(self._current_property_info.get('id', ''))
        
        # Создаем новые объекты вместо очистки существующих
        old_count = len(current_analysis.all_data)
        
        # КРИТИЧНО: Проверяем cross-contamination ТОЛЬКО если знаем property_id
        if old_count > 0 and current_property_id:
            contaminated_items = []
            for item in current_analysis.all_data:
                item_property_id = str(item.get('property_id', ''))
                if item_property_id != current_property_id:
                    contaminated_items.append(item_property_id)
            
            if contaminated_items:
                logger.error(f"🚨 CROSS-CONTAMINATION BEFORE RESET: {len(contaminated_items)} items from other properties!")
                logger.error(f"Expected: {current_property_id}, Found: {set(contaminated_items)}")
        
        # Полная очистка данных
        current_analysis.all_data = []
        current_analysis.total_files = 0
        current_analysis.total_folders = 0
        current_analysis.total_size_bytes = 0
        current_analysis.errors_log = []
        
        # НЕ ОЧИЩАЕМ уведомления - они накапливаются между свойствами
        # current_analysis.notifications = []  # УБРАНО!
        
        # КРИТИЧНО: Создаем новые кэши для полной изоляции
        current_analysis.folder_links_cache = TTLCache()
        current_analysis.failed_paths_cache = TTLCache(default_ttl=7200)
        
        # КРИТИЧНО: Принудительная сборка мусора
        import gc
        gc.collect()
        
        # Проверяем полную изоляцию
        if len(current_analysis.all_data) != 0:
            raise RuntimeError(f"CRITICAL: Data isolation failed! Still has {len(current_analysis.all_data)} items")
        
        if old_count > 0:
            logger.warning(f"🧹 Cleared {old_count} items from previous analysis")
        
        logger.info("✅ Analysis data completely isolated and reset")
        
    async def analyze_property(self, property_info: Dict):
        """ИСПРАВЛЕНО: Анализ с фильтрацией технических ошибок. Контекст изолирован по задаче (нет cross-contamination)."""
        self._current_property_info = property_info
        # Изолированный контекст для этого свойства — при параллельном анализе данные не смешиваются
        task_ctx = AnalysisContext()
        set_task_analysis_context(task_ctx)
        try:
            await self._analyze_property_impl(property_info)
        finally:
            merge_task_context_to_global(get_current_analysis())
            reset_task_analysis_context()

    async def _analyze_property_impl(self, property_info: Dict):
        """Внутренняя реализация анализа одного свойства (вызывается с уже установленным task-контекстом)."""
        property_timeout = int(os.getenv('PROPERTY_TIMEOUT', '300'))
        max_retries = 2
        retry_delay = 3.0
        
        logger.info(f"🚀 Starting analysis: {property_info['title']}")
        
        for attempt in range(max_retries):
            try:
                async with asyncio.timeout(property_timeout):
                    xml_log_safe("info", f"Начинаем анализ свойства: {property_info['title']} (попытка {attempt + 1}/{max_retries})")
                    
                    self.reset_analysis_data_completely()
                    
                    shared_link = property_info['dropbox_link']
                    
                    try:
                        async with asyncio.timeout(45):
                            metadata = await self.dropbox.get_shared_link_metadata(shared_link)
                            logger.info(f"✅ Link accessible: {metadata.name}")
                        
                        async with asyncio.timeout(property_timeout - 90):
                            await self._traverse_and_extract(shared_link, "", property_info)
                        
                        if len(current_analysis.all_data) == 0:
                            if attempt < max_retries - 1:
                                logger.warning(f"No data found on attempt {attempt + 1}, retrying...")
                                await asyncio.sleep(retry_delay * (attempt + 1))
                                continue
                            else:
                                # ИСПРАВЛЕНО: Отправляем уведомление только для пустых ссылок
                                self._send_manual_check_notification(
                                    property_info, 
                                    "Ссылка пустая или содержимое недоступно"
                                )
                                return
                        
                        # Финальная проверка и сохранение
                        property_id = str(property_info['id'])
                        valid_data = [item for item in current_analysis.all_data 
                                    if str(item.get('property_id', '')) == property_id]
                        
                        if len(valid_data) != len(current_analysis.all_data):
                            logger.warning(f"Filtered {len(current_analysis.all_data) - len(valid_data)} contaminated items")
                            current_analysis.all_data = valid_data
                        
                        await self.conservative_save_to_database(property_info)
                        
                        xml_log_safe("info", f"Анализ свойства завершен успешно: {property_info['title']}")
                        return
                        
                    except Exception as link_error:
                        error_msg = str(link_error).lower()
                        
                        # ИСПРАВЛЕНО: Классификация с фильтрацией технических ошибок
                        if any(err_type in error_msg for err_type in [
                            'shared_link_not_found', 'link not found', 'expired', 'malformed'
                        ]):
                            # Отправляем уведомление - это важная ошибка
                            logger.error(f"Link issue for {property_info['title']}: {link_error}")
                            self._send_manual_check_notification(property_info, f"Проблема с ссылкой: {link_error}")
                            return
                        
                        elif any(err_type in error_msg for err_type in [
                            'access_denied', 'access denied', 'unauthorized', 'forbidden'
                        ]):
                            if attempt < max_retries - 1:
                                logger.warning(f"Access issue, retrying {property_info['title']}: {link_error}")
                                await asyncio.sleep(retry_delay * (attempt + 1))
                                continue
                            else:
                                # Отправляем уведомление - это важная ошибка
                                logger.error(f"Persistent access issue for {property_info['title']}: {link_error}")
                                self._send_manual_check_notification(property_info, f"Доступ ограничен: {link_error}")
                                return
                        
                        elif any(err_type in error_msg for err_type in [
                            'rate_limit', 'timeout', 'internal_error', 'connection', 'temporary'
                        ]):
                            # ТЕХНИЧЕСКАЯ ОШИБКА - НЕ отправляем уведомление
                            if attempt < max_retries - 1:
                                wait_time = retry_delay * (2 ** attempt)
                                logger.warning(f"Technical issue for {property_info['title']}: {link_error}")
                                await asyncio.sleep(wait_time)
                                continue
                            else:
                                # Даже после всех попыток - не отправляем уведомление для технических ошибок
                                logger.error(f"Persistent technical issue for {property_info['title']}: {link_error}")
                                logger.info(f"Not sending notification for technical error: {link_error}")
                                return
                        else:
                            # Неизвестная ошибка - тоже считаем технической
                            if attempt < max_retries - 1:
                                logger.warning(f"Unknown error for {property_info['title']}: {link_error}")
                                await asyncio.sleep(retry_delay * (attempt + 1))
                                continue
                            else:
                                # НЕ отправляем уведомление для неизвестных ошибок
                                logger.error(f"Unknown persistent error for {property_info['title']}: {link_error}")
                                logger.info(f"Not sending notification for unknown error: {link_error}")
                                return
                                
            except asyncio.TimeoutError:
                # ТЕХНИЧЕСКАЯ ОШИБКА - НЕ отправляем уведомление
                logger.error(f"⏰ TIMEOUT: Property analysis exceeded {property_timeout}s: {property_info['title']}")
                
                if attempt < max_retries - 1:
                    logger.info(f"Retrying after timeout (attempt {attempt + 2}/{max_retries})")
                    self.reset_analysis_data_completely()
                    await asyncio.sleep(retry_delay * (attempt + 1))
                    continue
                else:
                    # Даже при окончательном таймауте - не отправляем уведомление
                    logger.error(f"Final timeout for {property_info['title']}")
                    logger.info(f"Not sending notification for timeout error")
                    return
                    
            except Exception as e:
                # ТЕХНИЧЕСКАЯ ОШИБКА - НЕ отправляем уведомление
                logger.error(f"Critical error analyzing {property_info['title']} (attempt {attempt + 1}): {e}")
                
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay * (attempt + 1))
                    continue
                else:
                    # Даже при критической ошибке - не отправляем уведомление
                    logger.error(f"Final critical error for {property_info['title']}: {e}")
                    logger.info(f"Not sending notification for critical error")
                    return
        
            finally:
                self._current_property_info = None

    def _send_manual_check_notification(self, property_info: Dict, error_details: str):
        """ИСПРАВЛЕНО: Отправляет уведомления только для важных ошибок, исключая технические"""
        
        # Определяем тип проблемы
        error_lower = error_details.lower()
        
        # НОВОЕ: Фильтруем технические ошибки - НЕ отправляем уведомления
        technical_errors = [
            "rate_limit", "timeout", "превышено время", "лимиты api",
            "internal_error", "connection", "соединение", "сеть",
            "техническая ошибка", "technical error", "временная недоступность",
            "api error", "retry", "повтор", "temporary", "временно"
        ]
        
        # Проверяем является ли ошибка технической
        if any(tech_error in error_lower for tech_error in technical_errors):
            logger.info(f"Skipping technical error notification for: {property_info['title']} - {error_details}")
            xml_log_safe("info", f"Техническая ошибка пропущена для уведомлений: {property_info['title']}", 
                        error_details=error_details,
                        reason="technical_error_filtered")
            return  # НЕ отправляем уведомление
        
        # Обрабатываем только важные ошибки
        if "пустая" in error_lower or "no data" in error_lower or "empty" in error_lower:
            problem_icon = "📭"
            problem_desc = "Ссылка пустая или недоступна"
        elif "access_denied" in error_lower or "доступ" in error_lower:
            problem_icon = "🔒"
            problem_desc = "Ограничен доступ к содержимому"
        elif "not_found" in error_lower or "не найден" in error_lower:
            problem_icon = "❓"
            problem_desc = "Ссылка не найдена или недействительна"
        elif "expired" in error_lower or "истек" in error_lower:
            problem_icon = "⏰"
            problem_desc = "Ссылка истекла или неактивна"
        elif "malformed" in error_lower or "неправильный формат" in error_lower:
            problem_icon = "🔗"
            problem_desc = "Неправильный формат ссылки"
        else:
            # ИСПРАВЛЕНО: Для всех остальных случаев тоже НЕ отправляем уведомления
            logger.info(f"Skipping generic error notification for: {property_info['title']} - {error_details}")
            xml_log_safe("info", f"Общая ошибка пропущена для уведомлений: {property_info['title']}", 
                        error_details=error_details,
                        reason="generic_error_filtered")
            return  # НЕ отправляем уведомление
        
        # Формируем уведомление только для важных ошибок
        notification_lines = [
            f"⚠️ <b>Требуется ручная проверка</b>",
            f"🏢 <b>Свойство:</b> {property_info['title']}",
            f"🏛️ <b>Компания:</b> {property_info['company']}",
            f"{problem_icon} <b>Проблема:</b> {problem_desc}",
            f"🔗 <b>Ссылка:</b>",
            f"<code>{property_info.get('original_link', property_info['dropbox_link'])}</code>",
            f"💡 <b>Действие:</b> Проверить ссылку вручную"
        ]
        
        # Добавляем детали только если они короткие и полезные
        if error_details and len(error_details) < 100 and not any(tech in error_lower for tech in technical_errors):
            notification_lines.insert(-1, f"📋 <b>Детали:</b> {error_details}")
        
        notification_message = '\n'.join(notification_lines)
        
        # Отправляем уведомление
        self.add_notification(notification_message, "warning")
        
        logger.warning(f"Manual check notification sent for: {property_info['title']} - {problem_desc}")
        xml_log_safe("warning", f"Отправлено уведомление о ручной проверке: {property_info['title']}", 
                    problem=problem_desc,
                    dropbox_link=property_info['dropbox_link'])

    async def _traverse_and_extract(self, shared_link: str, path: str, property_info: Dict, level: int = 0):
        """ИСПРАВЛЕНО: Рекурсивно обходит папки с правильными путями"""
        max_retries = 2
        
        for attempt in range(max_retries):
            try:
                # Получаем содержимое папки
                entries = await self.dropbox.list_folder(path, shared_link)
                
                if not entries:
                    logger.debug(f"Empty folder: {path}")
                    return
                
                logger.debug(f"Found {len(entries)} entries in {path}")
                
                for entry in entries:
                    try:
                        # ИСПРАВЛЕНО: Используем path_display или правильно строим путь
                        if hasattr(entry, 'path_display') and entry.path_display:
                            # Используем официальный путь от Dropbox
                            entry_path = entry.path_display
                        else:
                            # Строим путь правильно
                            if path and path != "":
                                if path.startswith('/'):
                                    entry_path = f"{path}/{entry.name}"
                                else:
                                    entry_path = f"/{path}/{entry.name}"
                            else:
                                entry_path = f"/{entry.name}"
                        
                        # Извлекаем информацию о файле/папке
                        file_info = self.extract_file_info_fixed(
                            entry, 
                            level=level, 
                            shared_link_used=shared_link,
                            property_info=property_info,
                            traversal_path=path
                        )
                        
                        # Добавляем в данные анализа
                        current_analysis.all_data.append(file_info)
                        
                        # Обновляем статистику
                        if hasattr(entry, '__class__') and 'Folder' in entry.__class__.__name__:
                            current_analysis.total_folders += 1
                            
                            # ИСПРАВЛЕНО: Передаем правильный путь для рекурсии
                            if level < 10:  # Максимальная глубина
                                try:
                                    await self._traverse_and_extract(
                                        shared_link, 
                                        entry_path,  # Используем правильный путь
                                        property_info, 
                                        level + 1
                                    )
                                except SkippedFolderException:
                                    logger.debug(f"Skipped restricted folder: {entry_path}")
                                except Exception as folder_error:
                                    logger.warning(f"Error traversing folder {entry_path}: {folder_error}")
                                    continue
                        else:
                            current_analysis.total_files += 1
                            size_bytes = getattr(entry, 'size', 0) or 0
                            current_analysis.total_size_bytes += size_bytes
                            
                    except Exception as entry_error:
                        logger.warning(f"Error processing entry {getattr(entry, 'name', 'unknown')}: {entry_error}")
                        continue
                
                # Успешно обработали папку
                return
                
            except SkippedFolderException:
                logger.debug(f"Folder skipped: {path}")
                raise
                
            except Exception as e:
                error_msg = str(e).lower()
                
                # Определяем можно ли повторить попытку
                if any(err_type in error_msg for err_type in ['restricted_content', 'access_denied', 'not_found']):
                    logger.debug(f"Non-retryable error for path {path}: {e}")
                    raise SkippedFolderException(f"Access denied or not found: {path}")
                    
                elif any(err_type in error_msg for err_type in ['rate_limit', 'timeout', 'internal_error']):
                    if attempt < max_retries - 1:
                        wait_time = 1.0 * (attempt + 1)
                        logger.warning(f"Retryable error for path {path} (attempt {attempt + 1}): {e}")
                        await asyncio.sleep(wait_time)
                        continue
                    else:
                        logger.error(f"Failed to traverse path {path} after {max_retries} attempts: {e}")
                        raise
                else:
                    if attempt < max_retries - 1:
                        logger.warning(f"Unknown error for path {path} (attempt {attempt + 1}): {e}")
                        await asyncio.sleep(1.0)
                        continue
                    else:
                        logger.error(f"Unknown error persisted for path {path}: {e}")
                        raise

    def add_notification(self, message: str, notification_type: str = "info"):
        """Добавляет уведомление"""
        current_analysis.add_notification_safe(message, notification_type)

    async def _get_existing_records_safely(self, session, property_id: str) -> Dict[str, any]:
        """Безопасно получает существующие записи из базы данных по property_id"""
        try:
            from sqlalchemy import select
            
            stmt = select(DropboxFile).where(DropboxFile.property_id == property_id)
            result = await session.execute(stmt)
            records = result.scalars().all()
            
            logger.debug(f"Found {len(records)} existing records for property_id {property_id}")
            return {rec.uid: rec for rec in records}
            
        except Exception as e:
            logger.error(f"Error fetching existing records for property {property_id}: {e}")
            return {}

    async def _insert_new_records_safely(self, session, new_records: List[Dict]) -> int:
        """Безопасно вставляет новые записи"""
        if not new_records:
            return 0
        
        inserted_count = 0
        for record_data in new_records:
            try:
                success = await self.db._safe_insert_record(session, record_data)
                if success:
                    inserted_count += 1
            except Exception as e:
                logger.warning(f"Failed to insert record {record_data.get('name')}: {e}")
        
        return inserted_count

    async def _update_existing_records_safely(self, session, updated_records: List[tuple]) -> int:
        """Безопасно обновляет существующие записи"""
        if not updated_records:
            return 0
        
        updated_count = 0
        for record_id, record_data in updated_records:
            try:
                success = await self.db._safe_update_record(session, record_id, record_data)
                if success:
                    updated_count += 1
            except Exception as e:
                logger.warning(f"Failed to update record {record_data.get('name')}: {e}")
        
        return updated_count

    def _format_new_files_message_safe(self, new_items: List[Dict], property_info: Dict) -> str:
        """ИСПРАВЛЕНО: Форматирует ПОЛНОЕ сообщение о новых файлах без сокращений"""
        if not new_items:
            return ""
        
        # Разделяем на важные и обычные файлы
        important_files = []
        regular_files = []
        
        for item in new_items:
            name = item.get('name', 'Без названия')
            if self._is_important_file(name):
                important_files.append(item)
            else:
                regular_files.append(item)
        
        # Заголовок
        if important_files:
            header = "🆕 <b>Новые файлы</b> ⭐ <b>ЕСТЬ ВАЖНЫЕ!</b>"
        else:
            header = "🆕 <b>Новые файлы</b>"
        
        lines = [
            header,
            f"🏢 <b>Свойство:</b> {property_info['title']}",
            f"🏛️ <b>Компания:</b> {property_info['company']}"
        ]
        
        # ПОКАЗЫВАЕМ ВСЕ важные файлы
        if important_files:
            lines.append("")
            lines.append("⭐ <b>ВАЖНЫЕ ФАЙЛЫ:</b>")
            
            for item in important_files:
                name = item.get('name', 'Без названия')
                size_bytes = item.get('size_bytes', 0)
                created_date = item.get('created_date')
                file_type = item.get('file_type', 'file')
                
                if file_type == 'folder':
                    lines.append(f"🚨 📁 <b>{name}/</b>")
                else:
                    lines.append(f"🚨 📑 <b>{name}</b>")
                
                # Добавляем сообщение о важности
                importance_msg = self._get_importance_message(name)
                if importance_msg:
                    lines.append(f"   {importance_msg}")
                
                # Размер файла
                if size_bytes > 0 and file_type != 'folder':
                    size_formatted = self._format_size_safely(size_bytes)
                    lines.append(f"   💾 Размер: {size_formatted}")
                
                # Дата создания
                if created_date:
                    date_formatted = self._format_date_safely(created_date)
                    lines.append(f"   📅 Создан: {date_formatted}")
                
                lines.append("")  # Пустая строка между файлами
        
        # ПОКАЗЫВАЕМ ВСЕ обычные файлы (без сокращений!)
        if regular_files:
            if important_files:
                lines.append("📄 <b>Другие файлы:</b>")
            
            for item in regular_files:
                name = item.get('name', 'Без названия')
                size_bytes = item.get('size_bytes', 0)
                created_date = item.get('created_date')
                file_type = item.get('file_type', 'file')
                
                if file_type == 'folder':
                    lines.append(f"📁 {name}/")
                else:
                    lines.append(f"📑 {name}")
                
                # Размер файла (только для файлов)
                if size_bytes > 0 and file_type != 'folder':
                    size_formatted = self._format_size_safely(size_bytes)
                    lines.append(f"   💾 Размер: {size_formatted}")
                
                # Дата создания
                if created_date:
                    date_formatted = self._format_date_safely(created_date)
                    lines.append(f"   📅 Создан: {date_formatted}")
        
        # Статистика
        lines.append("")
        lines.append(f"📊 <b>Итого:</b> {len(new_items)} новых файлов")
        if important_files:
            lines.append(f"⭐ Важных: {len(important_files)}")
        
        # Ссылка
        lines.extend([
            "",
            "🔗 <b>Открыть в Dropbox:</b>",
            property_info.get('original_link', property_info['dropbox_link'])
        ])
        
        return '\n'.join(lines)

    def _format_updated_files_message_safe(self, updated_items: List[Dict], changes: List[str], property_info: Dict) -> str:
        """ИСПРАВЛЕНО: Форматирует сообщение об обновленных файлах с правильным change_idx"""
        if not updated_items:
            return ""
        
        # Разделяем на важные и обычные файлы
        important_updates = []
        regular_updates = []
        
        for item in updated_items:
            name = item.get('name', 'Без названия')
            if self._is_important_file(name):
                important_updates.append(item)
            else:
                regular_updates.append(item)
        
        # Заголовок
        if important_updates:
            header = "📝 <b>Изменения в файлах</b> ⭐ <b>ВАЖНЫЕ ОБНОВЛЕНИЯ!</b>"
        else:
            header = "📝 <b>Изменения в файлах</b>"
        
        lines = [
            header,
            f"🏢 <b>Свойство:</b> {property_info['title']}",
            f"🏛️ <b>Компания:</b> {property_info['company']}"
        ]
        
        # ИСПРАВЛЕНО: Инициализируем change_idx
        change_idx = 0
        
        # ПОКАЗЫВАЕМ ВСЕ важные обновления
        if important_updates:
            lines.append("")
            lines.append("⭐ <b>ВАЖНЫЕ ОБНОВЛЕНИЯ:</b>")
            
            for item in important_updates:
                name = item.get('name', 'Без названия')
                file_type = item.get('file_type', 'file')
                
                if file_type == 'folder':
                    lines.append(f"🚨 📁 <b>{name}/</b>")
                else:
                    lines.append(f"🚨 📑 <b>{name}</b>")
                
                # Сообщение о важности
                importance_msg = self._get_importance_message(name)
                if importance_msg:
                    lines.append(f"   {importance_msg}")
                
                # Детали изменений
                if change_idx < len(changes):
                    change_text = changes[change_idx]
                    lines.append(f"   🔄 {change_text}")
                    change_idx += 1
                
                lines.append("")
        
        # ПОКАЗЫВАЕМ ВСЕ обычные изменения
        if regular_updates:
            if important_updates:
                lines.append("📄 <b>Другие изменения:</b>")
            
            for item in regular_updates:
                name = item.get('name', 'Без названия')
                file_type = item.get('file_type', 'file')
                
                if file_type == 'folder':
                    lines.append(f"📁 {name}/")
                else:
                    lines.append(f"📑 {name}")
                
                # Детали изменений
                if change_idx < len(changes):
                    change_text = changes[change_idx]
                    lines.append(f"   🔄 {change_text}")
                    change_idx += 1
        
        # Статистика
        lines.append("")
        lines.append(f"📊 <b>Итого:</b> {len(updated_items)} измененных файлов")
        if important_updates:
            lines.append(f"⭐ Важных: {len(important_updates)}")
        
        # Ссылка
        lines.extend([
            "",
            "🔗 <b>Открыть в Dropbox:</b>",
            property_info.get('original_link', property_info['dropbox_link'])
        ])
        
        return '\n'.join(lines)

    def _format_empty_link_warning(self, property_info: Dict) -> str:
        """Форматирует предупреждение о пустой ссылке"""
        return f"""⚠️ <b>Пустая ссылка Dropbox</b>

    🏢 <b>Свойство:</b> {property_info['title']}
    🏛️ <b>Компания:</b> {property_info['company']}

    ❌ <b>Проблема:</b> Не найдено файлов для анализа

    🔍 <b>Возможные причины:</b>
    • Ссылка пуста или содержит только папки без файлов
    • Ограничен доступ к содержимому
    • Временная недоступность Dropbox

    🔗 <b>Проверить ссылку:</b>
    <code>{property_info.get('original_link', property_info['dropbox_link'])}</code>"""
    
    def _format_no_data_info(self, property_info: Dict) -> str:
        """ДОБАВЛЕНО: Форматирует информационное сообщение когда нет данных"""
        return f"""ℹ️ <b>Нет данных для анализа</b>

        🏢 <b>Свойство:</b> {property_info['title']}
        🏛️ <b>Компания:</b> {property_info['company']}

        📭 <b>Статус:</b> Не найдено файлов для анализа

        🔗 <b>Ссылка:</b>
        <code>{property_info.get('original_link', property_info['dropbox_link'])}</code>

        💡 <b>Возможные причины:</b>
        • Пустая папка Dropbox
        • Все файлы находятся в ограниченных подпапках
        • Временная недоступность содержимого"""

    async def conservative_save_to_database(self, property_info: Dict):
        """ИСПРАВЛЕНО: Консервативное сохранение с защитой от ложного удаления и обработкой пустых данных"""
        try:
            property_id = str(property_info['id'])
            total_items = len(current_analysis.all_data)
            
            logger.info(f"Conservative database save for property: {property_info['title']} ({total_items} items)")
            
            # КРИТИЧЕСКАЯ ПРОВЕРКА: Фильтрация данных текущего свойства
            correct_data = []
            wrong_data_count = 0
            
            for item in current_analysis.all_data:
                item_property_id = str(item.get('property_id', ''))
                if item_property_id == property_id:
                    correct_data.append(item)
                else:
                    wrong_data_count += 1
            
            if wrong_data_count > 0:
                logger.error(f"🚨 CROSS-CONTAMINATION DETECTED: {wrong_data_count} items from other properties!")
                logger.error(f"Expected property_id: {property_id}, found items with different IDs")
                current_analysis.all_data = correct_data
                logger.warning(f"✅ Data filtered: {len(current_analysis.all_data)} items remain")
            
            # Проверка на пустые данные
            if len(current_analysis.all_data) == 0:
                logger.warning(f"Empty data for property: {property_info['title']}")
                
                try:
                    # Проверяем есть ли данные в базе для этого свойства
                    async with self.db.get_session() as session:
                        from sqlalchemy import select, func
                        
                        stmt = select(func.count(DropboxFile.id)).where(
                            DropboxFile.property_id == property_id
                        )
                        result = await session.execute(stmt)
                        existing_count = result.scalar() or 0
                        
                        if existing_count > 0:
                            # Есть данные в базе, но сейчас ничего не найдено - подозрительно
                            warning_message = self._format_empty_data_warning(property_info, existing_count)
                            self.add_notification(warning_message, "warning")
                        else:
                            # Нет данных ни в базе, ни сейчас - просто информируем
                            info_message = self._format_no_data_info(property_info)
                            self.add_notification(info_message, "info")
                            
                except Exception as db_error:
                    logger.error(f"Error checking existing data for empty property: {db_error}")
                    # Fallback уведомление
                    fallback_message = f"""⚠️ <b>Нет данных для анализа</b>
                    
    🏢 <b>Свойство:</b> {property_info['title']}
    🏛️ <b>Компания:</b> {property_info['company']}

    📭 Не найдено файлов для анализа

    🔗 <b>Ссылка:</b> {property_info.get('original_link', property_info['dropbox_link'])}"""
                    
                    self.add_notification(fallback_message, "info")
                
                return
            
            # БЕЗОПАСНОЕ сохранение с отключенным удалением
            new_count, updated_count, changes, new_items, updated_items, deleted_files_info = await self._safe_database_operation(current_analysis.all_data)
            
            # Генерируем уведомления только если есть значимые изменения
            if new_count > 0 and new_items:
                # Фильтруем старые файлы из уведомлений о новых файлах.
                # Используем максимальную из дат (modified_date, created_date) как
                # дату «актуальности» файла. Папки и файлы без дат не фильтруем.
                filtered_new_items = []
                current_time = datetime.now(timezone.utc)
                # Порог в днях (по умолчанию 3 дня)
                threshold_days = int(os.getenv('NEW_FILE_NOTIFICATION_THRESHOLD_DAYS', '3'))
                
                def _make_aware(dt):
                    if dt is None:
                        return None
                    if dt.tzinfo is None:
                        return dt.replace(tzinfo=timezone.utc)
                    return dt.astimezone(timezone.utc)

                for item in new_items:
                    mod_date = _make_aware(item.get('modified_date'))
                    created_date = _make_aware(item.get('created_date'))
                    
                    # Берём самую свежую из двух дат
                    candidate_dates = [d for d in (mod_date, created_date) if d is not None]
                    
                    if candidate_dates:
                        newest_date = max(candidate_dates)
                        days_old = (current_time - newest_date).days
                        if days_old <= threshold_days:
                            filtered_new_items.append(item)
                        else:
                            logger.info(
                                f"Skipping notification for old file found for first time: "
                                f"{item.get('name')} ({days_old} days old, newest date: {newest_date.date()})"
                            )
                    else:
                        # Нет ни одной даты — considéré nouveau только для файлов (не папок)
                        if item.get('file_type') != 'folder':
                            filtered_new_items.append(item)
                        else:
                            logger.debug(f"Skipping folder without dates from notification: {item.get('name')}")

                if filtered_new_items:
                    new_message = self._format_new_files_message_safe(filtered_new_items, property_info)
                    self.add_notification(new_message, "new_file")
                else:
                    logger.info(f"All {len(new_items)} new files were older than {threshold_days} days. No notification sent.")
            
            if updated_count > 0 and updated_items and changes:
                updated_message = self._format_updated_files_message_safe(updated_items, changes, property_info)
                self.add_notification(updated_message, "change")
            
            # ОСТОРОЖНО с удаленными файлами
            if deleted_files_info and self.deletion_enabled:
                deleted_message = self._format_deleted_files_with_warning(deleted_files_info, property_info)
                self.add_notification(deleted_message, "deleted_file")
            elif deleted_files_info and not self.deletion_enabled:
                logger.info(f"⚠️ Would delete {len(deleted_files_info)} files, but deletion is disabled")
            
            logger.info(f"✅ Conservative save completed: {new_count} new, {updated_count} updated")
            
        except Exception as e:
            logger.error(f"Error in conservative database save: {e}")
            logger.error(traceback.format_exc())
            error_message = f"❌ <b>Ошибка сохранения данных</b>\n\n🏢 <b>Свойство:</b> '{property_info['title']}'\n❌ <b>Ошибка:</b> {str(e)[:200]}"
            self.add_notification(error_message, "error")

    def _format_empty_data_warning(self, property_info: Dict, existing_count: int) -> str:
        """Форматирует предупреждение о пустых данных когда в базе есть записи"""
        return f"""⚠️ Требуется ручная проверка
    🏢 Свойство: {property_info['title']}
    🏛️ Компания: {property_info['company']}
    📭 Проблема: Не найдено файлов, но в базе есть {existing_count} записей
    🔗 {property_info.get('original_link', property_info['dropbox_link'])}
    💡 Необходимо: Проверить доступность ссылки"""

    async def _safe_database_operation(self, items: List[Dict]) -> Tuple[int, int, List[str], List[Dict], List[Dict], List[Dict]]:
        """БЕЗОПАСНАЯ операция с базой данных без агрессивного удаления"""
        try:
            if not items:
                return 0, 0, [], [], [], []
            
            link = items[0]['link']
            property_id = items[0]['property_id']
            
            async with self.db.get_session() as session:
                # Получаем существующие записи (теперь по property_id для стабильности при смене ссылок)
                existing_records = await self._get_existing_records_safely(session, property_id)
                
                new_records = []
                updated_records = []
                all_changes = []
                new_items = []
                updated_items = []
                
                current_uids = {item['uid'] for item in items}
                
                # Строим вспомогательный словарь по (name, path) для fallback-поиска
                # при нестабильных UID (например, shared-links без path_display)
                existing_by_name_path = {
                    (rec.name, rec.path): rec
                    for rec in existing_records.values()
                }
                
                # Разделяем на новые и обновляемые
                for item in items:
                    existing = existing_records.get(item['uid'])
                    
                    # Fallback: если UID не совпал — ищем по name+path
                    if not existing:
                        existing = existing_by_name_path.get(
                            (item.get('name'), item.get('path'))
                        )
                        if existing:
                            logger.debug(
                                f"UID mismatch fallback match by name+path: "
                                f"{item.get('name')} (old uid: {existing.uid}, new uid: {item['uid']})"
                            )
                    
                    if existing:
                        # Проверяем изменения
                        changes = self._detect_changes_carefully(existing, item)
                        if changes:
                            updated_records.append((existing.id, item))
                            all_changes.extend(changes)
                            updated_items.append(item)
                    else:
                        new_records.append(item)
                        new_items.append(item)
                
                # Сохраняем новые записи (bulk для скорости)
                if new_records:
                    await self.db._bulk_insert_records(session, new_records)
                new_count = len(new_records)
                
                # Обновляем существующие (bulk)
                if updated_records:
                    await self.db._bulk_update_records(session, updated_records)
                updated_count = len(updated_records)
                
                # КРИТИЧНО: Консервативная логика удаления
                deleted_files_info = []
                if self.deletion_enabled:
                    deleted_files_info = await self._conservative_deletion_logic(session, link, current_uids, existing_records)
                
                # Коммитим изменения
                await session.commit()
                
                logger.info(f"✅ Safe database operation: {new_count} new, {updated_count} updated, {len(deleted_files_info)} deleted")
                return new_count, updated_count, all_changes, new_items, updated_items, deleted_files_info
                
        except Exception as e:
            logger.error(f"Error in safe database operation: {e}")
            return 0, 0, [], [], [], []

    async def _conservative_deletion_logic(self, session, link: str, current_uids: Set[str], existing_records: Dict) -> List[Dict]:
        """КОНСЕРВАТИВНАЯ логика удаления с множественными проверками"""
        
        if not current_uids or not existing_records:
            logger.info("🛡️ No data for deletion analysis")
            return []
        
        total_existing = len(existing_records)
        current_count = len(current_uids)
        to_delete = set(existing_records.keys()) - current_uids
        to_delete_count = len(to_delete)
        
        logger.info(f"📊 Deletion analysis: {current_count} current, {total_existing} existing, {to_delete_count} to delete")
        
        # СТРОГИЕ условия безопасности
        safety_conditions = [
            current_count >= 30,  # Минимум 30 файлов в новых данных
            to_delete_count <= total_existing * 0.2,  # Удаляем максимум 20% (было 80%)
            current_count >= total_existing * 0.8,  # Сохраняем минимум 80% (было 30%)
            to_delete_count <= 10,  # Максимум 10 файлов за раз
        ]
        
        # Дополнительные проверки
        integrity_checks = [
            await self._verify_key_files_preserved(session, link, current_uids),
            await self._verify_no_mass_loss(session, link, current_uids),
            await self._verify_timestamp_consistency(session, link),
        ]
        
        all_checks_passed = all(safety_conditions + integrity_checks)
        
        if not all_checks_passed:
            logger.warning("🛡️ SAFETY CHECKS FAILED - Preserving all existing data")
            logger.warning(f"Safety conditions: {safety_conditions}")
            logger.warning(f"Integrity checks: {integrity_checks}")
            return []
        
        # Дополнительная проверка: анализируем что именно удаляется
        files_to_delete = await self._analyze_deletion_candidates(session, link, to_delete)
        
        # Проверяем что не удаляем важные файлы
        important_files_count = sum(1 for f in files_to_delete if self._is_important_file(f.get('name', '')))
        
        if important_files_count > 0:
            logger.warning(f"🚨 BLOCKING DELETION: Would delete {important_files_count} important files")
            return []
        
        # Если все проверки прошли, выполняем удаление
        logger.info(f"✅ All safety checks passed. Proceeding with deletion of {to_delete_count} files")
        
        deleted_count = await self._execute_safe_deletion(session, link, to_delete)
        
        if deleted_count > 0:
            logger.info(f"✅ Successfully deleted {deleted_count} files")
            return files_to_delete
        else:
            logger.warning("❌ Deletion failed")
            return []

    async def _verify_key_files_preserved(self, session, link: str, current_uids: Set[str]) -> bool:
        """Проверяет что ключевые файлы не потерялись"""
        try:
            from sqlalchemy import select, func
            
            # Получаем большие файлы (вероятно важные)
            stmt = select(DropboxFile.name, DropboxFile.size_bytes).where(
                DropboxFile.link == link,
                DropboxFile.file_type == 'file',
                DropboxFile.size_bytes > 1024 * 1024  # Файлы больше 1MB
            ).limit(10)
            
            result = await session.execute(stmt)
            key_files = result.fetchall()
            
            if not key_files:
                return True  # Нет ключевых файлов для проверки
            
            # Проверяем что ключевые файлы остались в текущих данных
            stmt_current = select(DropboxFile.name).where(
                DropboxFile.link == link,
                DropboxFile.uid.in_(current_uids),
                DropboxFile.size_bytes > 1024 * 1024
            )
            
            result_current = await session.execute(stmt_current)
            current_key_files = {row[0] for row in result_current.fetchall()}
            
            # Считаем потерянные ключевые файлы
            lost_count = 0
            for file_name, _ in key_files:
                if file_name not in current_key_files:
                    lost_count += 1
                    logger.debug(f"Key file potentially lost: {file_name}")
            
            loss_ratio = lost_count / len(key_files) if key_files else 0
            
            if loss_ratio > 0.1:  # Потеряли больше 10% ключевых файлов
                logger.warning(f"🔑 Too many key files lost: {loss_ratio:.1%} ({lost_count}/{len(key_files)})")
                return False
            
            logger.debug(f"✅ Key files preserved: {loss_ratio:.1%} loss rate")
            return True
            
        except Exception as e:
            logger.error(f"Error verifying key files: {e}")
            return False  # В случае ошибки - блокируем удаление

    async def _verify_no_mass_loss(self, session, link: str, current_uids: Set[str]) -> bool:
        """Проверяет что нет массовой потери файлов"""
        try:
            from sqlalchemy import select, func
            
            # Проверяем файлы первого уровня (обычно самые важные)
            stmt = select(func.count(DropboxFile.id)).where(
                DropboxFile.link == link,
                DropboxFile.level_in_tree <= 2  # Первые 2 уровня
            )
            result = await session.execute(stmt)
            total_top_level = result.scalar()
            
            if total_top_level == 0:
                return True
            
            # Считаем сколько осталось
            stmt_current = select(func.count(DropboxFile.id)).where(
                DropboxFile.link == link,
                DropboxFile.uid.in_(current_uids),
                DropboxFile.level_in_tree <= 2
            )
            result_current = await session.execute(stmt_current)
            current_top_level = result_current.scalar()
            
            preservation_ratio = current_top_level / total_top_level if total_top_level > 0 else 1
            
            if preservation_ratio < 0.9:  # Потеряли больше 10% файлов верхнего уровня
                logger.warning(f"📁 Mass loss detected: {preservation_ratio:.1%} top-level files preserved")
                return False
            
            logger.debug(f"✅ No mass loss: {preservation_ratio:.1%} top-level files preserved")
            return True
            
        except Exception as e:
            logger.error(f"Error checking mass loss: {e}")
            return False

    async def _verify_timestamp_consistency(self, session, link: str) -> bool:
        """Проверяет консистентность временных меток"""
        try:
            from sqlalchemy import select, func
            
            # Проверяем когда последний раз данные обновлялись
            stmt = select(func.max(DropboxFile.last_check)).where(
                DropboxFile.link == link
            )
            result = await session.execute(stmt)
            last_check = result.scalar()
            
            if not last_check:
                return True  # Нет данных для проверки
            
            # Проверяем что прошло достаточно времени с последней проверки
            current_time = datetime.now(timezone.utc)
            time_diff = (current_time - last_check).total_seconds()
            
            if time_diff < 300:  # Меньше 5 минут с последней проверки
                logger.warning(f"⏰ Too soon since last check: {time_diff:.0f}s")
                return False
            
            logger.debug(f"✅ Timestamp consistency OK: {time_diff:.0f}s since last check")
            return True
            
        except Exception as e:
            logger.error(f"Error checking timestamp consistency: {e}")
            return False

    async def _analyze_deletion_candidates(self, session, link: str, uids_to_delete: Set[str]) -> List[Dict]:
        """Анализирует файлы которые будут удалены"""
        try:
            from sqlalchemy import select
            
            if not uids_to_delete:
                return []
            
            stmt = select(
                DropboxFile.name,
                DropboxFile.created_date,
                DropboxFile.modified_date,
                DropboxFile.file_type,
                DropboxFile.size_bytes,
                DropboxFile.last_check
            ).where(
                DropboxFile.link == link,
                DropboxFile.uid.in_(uids_to_delete)
            )
            
            result = await session.execute(stmt)
            deletion_candidates = []
            
            for row in result.fetchall():
                name, created_date, modified_date, file_type, size_bytes, last_check = row
                
                file_info = {
                    'name': name,
                    'created_date': created_date,
                    'modified_date': modified_date,
                    'file_type': file_type,
                    'size_bytes': size_bytes or 0,
                    'last_check': last_check,
                    'deletion_date': datetime.now(timezone.utc)
                }
                deletion_candidates.append(file_info)
            
            logger.debug(f"📋 Analyzed {len(deletion_candidates)} deletion candidates")
            return deletion_candidates
            
        except Exception as e:
            logger.error(f"Error analyzing deletion candidates: {e}")
            return []

    async def _execute_safe_deletion(self, session, link: str, uids_to_delete: Set[str]) -> int:
        """Выполняет безопасное удаление записей"""
        try:
            from sqlalchemy import delete
            
            if not uids_to_delete:
                return 0
            
            stmt = delete(DropboxFile).where(
                DropboxFile.link == link,
                DropboxFile.uid.in_(uids_to_delete)
            )
            
            result = await session.execute(stmt)
            await session.flush()
            
            deleted_count = result.rowcount
            logger.info(f"🗑️ Safely deleted {deleted_count} records")
            return deleted_count
            
        except Exception as e:
            await session.rollback()
            logger.error(f"Error in safe deletion: {e}")
            return 0
    
    def _detect_changes_carefully(self, existing, new_item: Dict) -> List[str]:
        """ИСПРАВЛЕНО: Осторожное обнаружение изменений с учетом last_check"""
        changes = []
        
        # Получаем дату последней проверки
        last_check = existing.last_check
        current_time = datetime.now(timezone.utc)
        
        if last_check is None:
            last_check = current_time - timedelta(days=1)
        
        # Нормализуем last_check
        if last_check.tzinfo is None:
            last_check = last_check.replace(tzinfo=timezone.utc)
        else:
            last_check = last_check.astimezone(timezone.utc)
        
        # Проверка изменения имени
        if existing.name != new_item.get('name'):
            old_name = existing.name or 'Без названия'
            new_name = new_item.get('name') or 'Без названия'
            changes.append(f"Переименован: '{old_name}' → '{new_name}'")
        
        # КРИТИЧНО: Осторожная проверка изменения даты
        existing_modified = existing.modified_date
        new_modified = new_item.get('modified_date')
        
        if existing_modified and new_modified:
            try:
                # Нормализация для сравнения
                if existing_modified.tzinfo is None:
                    existing_norm = existing_modified.replace(tzinfo=timezone.utc)
                else:
                    existing_norm = existing_modified.astimezone(timezone.utc)
                
                if new_modified.tzinfo is None:
                    new_norm = new_modified.replace(tzinfo=timezone.utc)
                else:
                    new_norm = new_modified.astimezone(timezone.utc)
                
                # Убираем микросекунды
                existing_norm = existing_norm.replace(microsecond=0)
                new_norm = new_norm.replace(microsecond=0)
                last_check_norm = last_check.replace(microsecond=0)
                
                time_diff = abs((new_norm - existing_norm).total_seconds())
                
                # Значимое изменение времени (больше 2 минут)
                if time_diff > 120:
                    # Проверяем что изменение произошло ПОСЛЕ последней проверки
                    # ИЛИ это первый запуск и файл изменялся сегодня
                    
                    if new_norm > last_check_norm:
                        # Реальное изменение после последней проверки
                        old_date = self._format_date_safely(existing_modified)
                        new_date = self._format_date_safely(new_modified)
                        changes.append(f"Обновлен: {old_date} → {new_date}")
                        logger.debug(f"Real change detected: {new_item.get('name')} - {old_date} -> {new_date}")
                        
                    elif abs((last_check_norm - current_time).total_seconds()) < 7200:  # Первый запуск (в пределах 2 часов)
                        # Проверяем что файл изменялся недавно (в пределах 3 дней)
                        days_since_change = (current_time - new_norm).days
                        
                        if days_since_change <= 3:
                            old_date = self._format_date_safely(existing_modified)
                            new_date = self._format_date_safely(new_modified)
                            changes.append(f"Недавно обновлен: {old_date} → {new_date}")
                            logger.debug(f"Recent change on first run: {new_item.get('name')} - {old_date} -> {new_date}")
                    else:
                        # Старое изменение - игнорируем
                        logger.debug(f"Ignoring old change for {new_item.get('name')}: {self._format_date_safely(new_modified)} before last_check")
                        
            except Exception as e:
                logger.warning(f"Error comparing dates for {new_item.get('name')}: {e}")
        
        # Проверка изменения размера (только значительные изменения)
        existing_size = existing.size_bytes or 0
        new_size = new_item.get('size_bytes', 0)
        size_diff = abs(existing_size - new_size)
        
        if size_diff > 10240:  # Больше 10KB
            old_size = self._format_size_safely(existing_size)
            new_size_formatted = self._format_size_safely(new_size)
            
            if new_size > existing_size:
                changes.append(f"Увеличен: {old_size} → {new_size_formatted}")
            else:
                changes.append(f"Уменьшен: {old_size} → {new_size_formatted}")
        
        # Проверка content_hash (надежный индикатор изменений)
        existing_hash = existing.content_hash
        new_hash = new_item.get('content_hash')
        
        if existing_hash and new_hash and existing_hash != new_hash:
            changes.append(f"Содержимое изменено")
        
        return changes
    
    def _format_deleted_files_with_warning(self, deleted_files_info: List[Dict], property_info: Dict) -> str:
        """Форматирует сообщение об удаленных файлах с предупреждением о возможной ошибке"""
        
        message_parts = [
            f"🗑️ <b>Удаленные файлы</b>\n",
            f"🏢 <b>Свойство:</b> {property_info['title']}",
            f"🏛️ <b>Компания:</b> {property_info['company']}\n"
        ]
        
        # Добавляем предупреждение в начало
        message_parts.extend([
            "⚠️ <b>ВНИМАНИЕ:</b> Если файлы фактически НЕ удалялись,",
            "это может быть ошибка мониторинга. Проверьте Dropbox вручную!\n"
        ])
        
        max_files = 8  # Меньше файлов для читаемости
        shown_files = 0
        
        for file_info in deleted_files_info:
            if shown_files >= max_files:
                break
                
            name = file_info.get('name', 'Без названия')
            created_date = file_info.get('created_date')
            size_bytes = file_info.get('size_bytes', 0)
            
            message_parts.append(f"❌ <b>{name}</b>")
            
            if size_bytes > 0:
                size_formatted = self._format_size_safely(size_bytes)
                message_parts.append(f"   💾 Размер: {size_formatted}")
            
            if created_date:
                created_formatted = self._format_date_safely(created_date)
                message_parts.append(f"   📅 Был создан: {created_formatted}")
            
            if self._is_important_file(name):
                message_parts.append(f"   ⭐ <b>ВАЖНО:</b> Файл с прайсами/наличием!")
            
            message_parts.append("")
            shown_files += 1
        
        if len(deleted_files_info) > max_files:
            hidden_count = len(deleted_files_info) - max_files
            message_parts.append(f"📋 <i>... и еще {hidden_count} файлов</i>\n")
        
        # Инструкции по проверке
        message_parts.extend([
            "🔍 <b>Как проверить:</b>",
            "1. Откройте ссылку ниже в браузере",
            "2. Убедитесь что файлы действительно удалены",
            "3. Если файлы на месте - сообщите об ошибке мониторинга\n"
        ])
        
        message_parts.append(f"🔗 <b>Проверить в Dropbox:</b>")
        message_parts.append(f"<code>{property_info.get('original_link', property_info['dropbox_link'])}</code>")
        
        return '\n'.join(message_parts)
    
    # Вспомогательные методы для безопасности
    def _format_date_safely(self, date_obj) -> str:
        """Безопасное форматирование даты"""
        if date_obj is None:
            return "Не указано"
        
        try:
            if date_obj.tzinfo is not None:
                local_date = date_obj.astimezone()
                return local_date.strftime("%d.%m.%Y в %H:%M")
            else:
                return date_obj.strftime("%d.%m.%Y в %H:%M")
        except Exception as e:
            logger.warning(f"Error formatting date {date_obj}: {e}")
            return str(date_obj)
    
    def _format_size_safely(self, size_bytes: int) -> str:
        """Безопасное форматирование размера"""
        if size_bytes == 0:
            return "0 Б"
        
        try:
            size_names = ["Б", "КБ", "МБ", "ГБ", "ТБ"]
            import math
            
            i = int(math.floor(math.log(size_bytes, 1024)))
            p = math.pow(1024, i)
            s = round(size_bytes / p, 2)
            return f"{s} {size_names[min(i, len(size_names)-1)]}"
        except (ValueError, OverflowError, ZeroDivisionError):
            return f"{size_bytes} Б"
    
    def _is_important_file(self, filename: str) -> bool:
        """ИСПРАВЛЕНО: Проверяет важность файла с расширенным списком"""
        if not filename:
            return False
            
        filename_lower = filename.lower()
        
        # Расширенный список важных ключевых слов
        important_keywords = [
            # Прайс-листы
            'pricelist', 'price list', 'price-list', 'prices', 'price', 'pricing',
            'прайс', 'прайслист', 'прайс-лист', 'цена', 'цены', 'ценник', 'стоимость',
            'лист', 'lista', 'precio', 'precios',
            
            # Наличие и доступность  
            'availability', 'available', 'stock', 'inventory', 'наличие', 'в наличии',
            'disponible', 'disponibilidad', 'disponibles', 'резерв', 'свободно',
            
            # Тарифы и условия
            'tariff', 'тариф', 'тарифы', 'rate', 'rates', 'условия', 'payment',
            'оплата', 'платеж', 'condiciones', 'pago', 'tarifa',
            
            # Обновления
            'update', 'updated', 'new', 'latest', 'current', 'actual',
            'обновление', 'обновлен', 'новый', 'актуальный', 'свежий',
            
            # Спецпредложения
            'offer', 'special', 'discount', 'promotion', 'sale',
            'предложение', 'скидка', 'акция', 'распродажа', 'спецпредложение'
        ]
        
        return any(keyword.lower() in filename_lower for keyword in important_keywords)
    
    def _normalize_datetime(self, dt) -> Optional[datetime]:
        """Нормализует datetime к UTC"""
        if dt is None:
            return None
        
        try:
            if dt.tzinfo is not None:
                utc_dt = dt.astimezone(timezone.utc)
            else:
                utc_dt = dt.replace(tzinfo=timezone.utc)
            
            return utc_dt.replace(microsecond=0)
        except Exception as e:
            logger.warning(f"Failed to normalize datetime {dt}: {e}")
            return None
    
    def _extract_author_safely(self, metadata) -> str:
        """Безопасное извлечение автора"""
        try:
            if hasattr(metadata, 'sharing_info') and metadata.sharing_info:
                sharing_info = metadata.sharing_info
                if hasattr(sharing_info, 'modified_by') and sharing_info.modified_by:
                    return str(sharing_info.modified_by)
        except Exception:
            pass
        return 'Не указан'
    
    def _determine_file_type(self, name: str) -> str:
        """Определяет тип файла"""
        if not name:
            return "unknown"
        
        ext = name.lower().split('.')[-1] if '.' in name else ''
        
        if ext in ['jpg', 'jpeg', 'png', 'gif', 'bmp', 'webp']:
            return "image"
        elif ext in ['pdf']:
            return "document"
        elif ext in ['doc', 'docx', 'txt', 'xlsx', 'xls']:
            return "document"
        elif ext in ['mp4', 'avi', 'mkv', 'mov', 'wmv']:
            return "video"
        elif ext in ['zip', 'rar', '7z', 'tar', 'gz']:
            return "archive"
        else:
            return "file"
    
    def _create_fallback_file_info(self, metadata, property_info: Dict, level: int, shared_link_used: str) -> Dict:
        """Создает fallback информацию о файле при ошибках"""
        property_id = property_info.get('id', 'unknown') if property_info else 'unknown'
        fallback_uid = hashlib.md5(f"error_{property_id}_{datetime.now().timestamp()}".encode()).hexdigest()[:16]
        
        return {
            "property_id": property_id,
            "property_title": property_info.get('title', 'unknown') if property_info else 'unknown',
            "property_company": property_info.get('company', 'unknown') if property_info else 'unknown',
            "link": shared_link_used or '',
            "uid": fallback_uid,
            "name": getattr(metadata, 'name', 'ERROR'),
            "path": "",
            "created_date": None,
            "modified_date": None,
            "author": 'Error',
            "size_bytes": 0,
            "content_hash": None,
            "revision": None,
            "file_type": "unknown",
            "level_in_tree": level,
            "tree_structure": {"type": "error", "name": "ERROR", "level": level}
        }



class DropboxMonitor:
    def __init__(self):
        logger.info("Initializing DropboxMonitor...")
        
        # Убедимся что XML логгер инициализирован
        self._ensure_xml_logger()
        
        # Проверяем обязательные переменные окружения
        self._validate_config()
        
        # Инициализируем менеджеры
        self.db_manager = DatabaseManager(Config.DATABASE_URL)
        
        # Определяем режим работы с Dropbox
        if Config.DROPBOX_APP_KEY and Config.DROPBOX_APP_SECRET:
            logger.info("Using app-based Dropbox authentication (token from file, auto-refresh)")
            # Не передаём access_token из .env — используем токен из dropbox_tokens.json с автообновлением
            self.dropbox_manager = DropboxManager(
                app_key=Config.DROPBOX_APP_KEY,
                app_secret=Config.DROPBOX_APP_SECRET
            )
        elif Config.DROPBOX_ACCESS_TOKEN:
            logger.info("Using token-based Dropbox authentication")
            self.dropbox_manager = DropboxManager(access_token=Config.DROPBOX_ACCESS_TOKEN)
        else:
            raise ValueError("Either DROPBOX_ACCESS_TOKEN or (DROPBOX_APP_KEY + DROPBOX_APP_SECRET) must be provided")
        
        self.xml_parser = XMLFeedParser(Config.FEED_XML_URL)
        
        self.telegram_manager = None
        if Config.TELEGRAM_BOT_TOKEN and Config.TELEGRAM_CHAT_ID:
            self.telegram_manager = TelegramManager(Config.TELEGRAM_BOT_TOKEN, Config.TELEGRAM_CHAT_ID)
        else:
            logger.warning("Telegram credentials not provided - notifications disabled")
        
        self.analyzer = DropboxAnalyzer(self.db_manager, self.dropbox_manager)
        self._cleanup_done = False

        logger.info("DropboxMonitor initialized successfully")
    
    def _validate_config(self):
        """Проверяет наличие обязательных настроек"""
        required_vars = {
            'FEED_XML': Config.FEED_XML_URL,
            'DATABASE_URL': Config.DATABASE_URL
        }
        
        missing = [var for var, value in required_vars.items() if not value]
        
        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")
        
        # Проверяем Dropbox конфигурацию
        if not Config.DROPBOX_ACCESS_TOKEN and not (Config.DROPBOX_APP_KEY and Config.DROPBOX_APP_SECRET):
            raise ValueError("Either DROPBOX_ACCESS_TOKEN or (DROPBOX_APP_KEY + DROPBOX_APP_SECRET) must be provided")
        
    def _ensure_xml_logger(self):
        """Обеспечивает инициализацию XML логгера"""
        from dp_info import context
        
        if Config.XML_LOG_ENABLED and context.xml_log is None:
            try:
                # Создаем директорию если не существует
                log_dir = Path(Config.XML_LOG_DIR)
                log_dir.mkdir(exist_ok=True, parents=True)
                
                context.xml_log = SimpleXMLLogger(Config.XML_LOG_DIR)
                logger.info(f"✅ XML логгер инициализирован в DropboxMonitor: {context.xml_log.get_log_path()}")
                
            except Exception as e:
                logger.error(f"❌ Ошибка инициализации XML логгера в DropboxMonitor: {e}")
                context.xml_log = None

    async def _cleanup(self) -> None:
        """Закрывает соединения с БД, сессию Telegram-бота и прочие ресурсы (идемпотентно)."""
        if getattr(self, "_cleanup_done", True):
            return
        try:
            if hasattr(self, "telegram_manager") and self.telegram_manager:
                await self.telegram_manager.close()
        except Exception as e:
            logger.warning("Ошибка при закрытии Telegram: %s", e)
        try:
            if hasattr(self, "db_manager") and self.db_manager:
                await self.db_manager.close()
        except Exception as e:
            logger.warning("Ошибка при закрытии соединений: %s", e)
        finally:
            self._cleanup_done = True
    
    async def run(self):
        """Основная функция запуска с XML логированием"""
        from dp_info import context
        xml_log = context.xml_log
        
        monitor_start_time = time.time()
        
        try:
            if xml_log:
                xml_log.info("🚀 ЗАПУСК МОНИТОРИНГА DROPBOX")
                xml_log.start_section("initialization", "Инициализация системы мониторинга")
            
            logger.info("🚀 STARTING DROPBOX MONITOR")
            logger.info("="*80)
            
            # Сбрасываем контекст
            current_analysis.reset()
            
            # Проверка учетных данных
            if xml_log:
                xml_log.info("Проверка учетных данных Dropbox...")
            
            if not await self.dropbox_manager.verify_credentials():
                if not self.dropbox_manager.dynamic_tokens:
                    error_msg = "❌ Проверка учетных данных Dropbox не прошла и app-based авторизация недоступна"
                    logger.error(error_msg)
                    if xml_log:
                        xml_log.error(error_msg)
                        xml_log.end_section("initialization", "failed", error_msg)
                        xml_log.finalize("failed", error_msg)
                    return
                else:
                    if xml_log:
                        xml_log.warning("Основной токен недоступен, используется app-based авторизация")
                    logger.info("Continuing with app-based authentication")
            else:
                if xml_log:
                    xml_log.info("✅ Учетные данные Dropbox проверены успешно")
            
            if xml_log:
                xml_log.end_section("initialization", "completed", "Система инициализирована")
            
            # Инициализация базы данных
            if xml_log:
                xml_log.start_section("database", "Инициализация базы данных")
                xml_log.info("Подключение к базе данных и создание таблиц...")
            
            if not await self.db_manager.init_database():
                detail = getattr(self.db_manager, '_last_init_error', None) or "см. логи"
                error_msg = f"Не удалось инициализировать базу данных ({detail})"
                logger.error("Database initialization failed")
                if xml_log:
                    xml_log.error(error_msg)
                    if getattr(self.db_manager, '_last_init_error', None):
                        xml_log.info("Детали ошибки БД (для отладки cron)", error_details=self.db_manager._last_init_error)
                    xml_log.end_section("database", "failed", error_msg)
                    xml_log.finalize("failed", error_msg)
                return
            
            if xml_log:
                xml_log.info("✅ База данных инициализирована успешно")
                xml_log.end_section("database", "completed", "База данных готова к работе")
            
            # Парсинг XML фида
            if xml_log:
                xml_log.start_section("xml_parsing", "Парсинг XML фида")
                xml_log.info(f"Загрузка XML фида из: {Config.FEED_XML_URL}")
            
            feed_start = time.time()
            properties = await self.xml_parser.parse_feed()
            feed_duration = time.time() - feed_start
            
            if not properties:
                error_msg = "❌ В XML фиде не найдено свойств для анализа"
                logger.error("❌ No properties found for analysis")
                if xml_log:
                    xml_log.error(error_msg)
                    xml_log.end_section("xml_parsing", "failed", error_msg)
                    xml_log.finalize("failed", error_msg)
                return
            
            if xml_log:
                xml_log.info(f"✅ XML фид обработан успешно за {feed_duration:.2f} сек", 
                            properties_found=len(properties),
                            processing_time=f"{feed_duration:.2f} сек")
                xml_log.end_section("xml_parsing", "completed", f"Найдено {len(properties)} свойств")
            
            logger.info(f"Found {len(properties)} properties to analyze")
            
            # Анализ свойств
            if xml_log:
                xml_log.start_section("properties_analysis", f"Анализ {len(properties)} свойств")
                xml_log.info(f"Начинаем анализ {len(properties)} свойств с concurrency = {Config.MAX_CONCURRENT_PROPERTIES}")
            
            # Анализируем свойства
            semaphore = asyncio.Semaphore(Config.MAX_CONCURRENT_PROPERTIES)
            analysis_tasks = [
                self._analyze_property_with_semaphore_xml(semaphore, i, property_info, len(properties))
                for i, property_info in enumerate(properties, 1)
            ]
            
            analysis_start = time.time()
            interrupted = False
            try:
                await asyncio.gather(*analysis_tasks, return_exceptions=True)
            except asyncio.CancelledError:
                interrupted = True
                logger.info("Received interrupt (Ctrl+C), shutting down gracefully...")
                if xml_log:
                    xml_log.info("Получен сигнал прерывания (Ctrl+C), завершение работы...")
                    xml_log.finalize("interrupted", "Работа прервана пользователем")
            
            if not interrupted:
                analysis_duration = time.time() - analysis_start
                
                if xml_log:
                    xml_log.info(f"✅ Анализ всех свойств завершен за {analysis_duration:.2f} сек",
                                total_properties=len(properties),
                                processing_time=f"{analysis_duration:.2f} сек",
                                avg_time_per_property=f"{analysis_duration/len(properties):.2f} сек")
                    xml_log.end_section("properties_analysis", "completed", f"Обработано {len(properties)} свойств")
                
                # Отправка уведомлений
                if xml_log:
                    xml_log.start_section("notifications", "Отправка уведомлений")
                
                await self._send_final_notifications()
                
                if xml_log:
                    notifications_count = len(current_analysis.notifications)
                    if notifications_count > 0:
                        xml_log.info(f"✅ Отправлено {notifications_count} уведомлений в Telegram")
                    else:
                        xml_log.info("📭 Изменений не обнаружено, уведомления не отправлялись")
                    xml_log.end_section("notifications", "completed", f"Обработано {notifications_count} уведомлений")
                
                monitor_time = time.time() - monitor_start_time
                
                # Финальная статистика
                self._log_final_statistics_xml(monitor_time)
                
                if xml_log:
                    xml_log.finalize("completed", f"Мониторинг завершен успешно за {monitor_time:.2f} сек")
            
        except Exception as e:
            error_msg = f"❌ Критическая ошибка в основном процессе: {e}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            
            if xml_log:
                xml_log.error(f"Критическая ошибка в основном процессе: {e}", 
                            exception_type=type(e).__name__,
                            traceback=traceback.format_exc())
                xml_log.finalize("failed", f"Критическая ошибка: {e}")
            
            # Отправляем уведомление об критической ошибке
            if self.telegram_manager:
                try:
                    await self.telegram_manager.send_notifications([{
                        "type": "error",
                        "message": f"🚨 Критическая ошибка мониторинга: {e}"
                    }])
                except Exception:
                    pass
        
        finally:
            # Закрываем соединения
            await self._cleanup()
    
    async def _analyze_property_with_semaphore(self, semaphore: asyncio.Semaphore, 
                                             index: int, property_info: Dict, total: int):
        """Анализирует свойство с семафором и heartbeat мониторингом"""
        async with semaphore:
            # Показываем прогресс и ETA
            elapsed = time.time() - current_analysis.processing_stats['start_time']
            if index > 1:
                avg_time = elapsed / (index - 1)
                remaining = total - index
                eta_seconds = remaining * avg_time
                eta_hours = eta_seconds / 3600
                
                logger.info(f"\n📊 Processing {index}/{total}: {property_info['title']}")
                logger.info(f"⏱️ Progress: {((index-1)/total)*100:.1f}% | ETA: {eta_hours:.1f}h | Avg: {avg_time:.1f}s/property")
            else:
                logger.info(f"\n📊 Processing {index}/{total}: {property_info['title']}")
            
            # Прогрессивная пауза между свойствами (уменьшенная)
            if index > 1:
                base_delay = Config.PROPERTY_PROCESSING_DELAY
                progressive_delay = base_delay + (index - 1) * 0.05  # Уменьшено с 0.1
                delay = min(progressive_delay, 3.0)  # Максимум 3 секунды вместо 10
                
                logger.info(f"⏳ Pausing {delay:.1f}s before processing...")
                await asyncio.sleep(delay)
            
            try:
                # Добавляем heartbeat логирование
                start_time = time.time()
                logger.info(f"🚀 Starting analysis of {property_info['title']} at {datetime.now().strftime('%H:%M:%S')}")
                
                # Запускаем анализ с периодическим heartbeat
                analysis_task = asyncio.create_task(self.analyzer.analyze_property(property_info))
                
                # Heartbeat каждые 30 секунд
                heartbeat_interval = 30
                last_heartbeat = start_time
                
                while not analysis_task.done():
                    try:
                        await asyncio.wait_for(analysis_task, timeout=heartbeat_interval)
                        break  # Задача завершена
                    except asyncio.TimeoutError:
                        current_time = time.time()
                        elapsed_analysis = current_time - start_time
                        logger.info(f"💓 Heartbeat: {property_info['title']} still processing... ({elapsed_analysis:.1f}s elapsed)")
                        last_heartbeat = current_time
                        
                        # Если анализ идет слишком долго (более 10 минут), отменяем
                        if elapsed_analysis > 600:
                            logger.error(f"⏰ Canceling {property_info['title']} - exceeded 10 minute limit")
                            analysis_task.cancel()
                            break
                
                # Получаем результат
                if not analysis_task.cancelled():
                    await analysis_task
                
                elapsed_total = time.time() - start_time
                logger.info(f"✅ Completed {property_info['title']} in {elapsed_total:.1f}s")
                
            except asyncio.CancelledError:
                logger.warning(f"❌ Analysis of {property_info['title']} was cancelled")
                current_analysis.notifications.append({
                    "type": "error",
                    "message": f"❌ Анализ '{property_info['title']}' отменен из-за таймаута",
                    "timestamp": datetime.now().isoformat()
                })
                
            except Exception as e:
                logger.error(f"Failed to analyze property {property_info['title']}: {e}")
                current_analysis.notifications.append({
                    "type": "error",
                    "message": f"❌ Ошибка анализа '{property_info['title']}': {e}",
                    "timestamp": datetime.now().isoformat()
                })
                
                # Уменьшенная пауза после ошибки
                await asyncio.sleep(2.0)  # Вместо 5.0
    
    async def _send_final_notifications(self):
        """ИСПРАВЛЕНО: Отправляет финальные уведомления без сокращений"""
        if not self.telegram_manager:
            notification_count = len(current_analysis.notifications)
            if notification_count > 0:
                logger.warning(f"Found {notification_count} notifications but Telegram not configured")
                # Логируем все уведомления в консоль
                for notif in current_analysis.notifications:
                    logger.info(f"NOTIFICATION [{notif['type']}]: {notif['message']}")
            else:
                logger.info("\n✅ No changes detected - no notifications to send")
            return
        
        notification_count = len(current_analysis.notifications)
        
        if notification_count == 0:
            logger.info("\n✅ No changes detected - no notifications to send")
            
            # Отправляем краткое итоговое уведомление
            stats = current_analysis.processing_stats
            total_time = time.time() - stats['start_time']
            
            await self.telegram_manager.send_summary_notification(
                total_properties=stats.get('properties_processed', 0),
                total_time=total_time,
                stats=stats
            )
            return
        
        logger.info(f"\n📱 Sending ALL {notification_count} notifications to Telegram...")
        
        try:
            # ИСПРАВЛЕНО: Увеличиваем таймаут для большого количества уведомлений
            total_timeout = max(300, notification_count * 5)  # минимум 5 минут или 5 секунд на уведомление
            
            start_time = time.time()
            success = False
            
            # Отправляем уведомления с адаптивным таймаутом
            async with asyncio.timeout(total_timeout):
                success = await self.telegram_manager.send_notifications(current_analysis.notifications)
            
            elapsed = time.time() - start_time
            
            if success:
                logger.info(f"✅ Successfully sent {notification_count} notifications in {elapsed:.1f}s")
            else:
                logger.error(f"❌ Failed to send some of {notification_count} notifications after {elapsed:.1f}s")
                
                # Отправляем экстренное уведомление о проблемах
                await self.telegram_manager.send_error_notification(
                    f"Не удалось отправить {notification_count} уведомлений полностью"
                )
                
        except asyncio.TimeoutError:
            elapsed = time.time() - start_time
            logger.error(f"❌ Notifications timeout after {elapsed:.1f}s")
            
            # Пытаемся отправить экстренное уведомление
            try:
                await self.telegram_manager.send_error_notification(
                    f"Таймаут при отправке {notification_count} уведомлений после {elapsed:.1f}s"
                )
            except Exception:
                pass  # Игнорируем ошибки экстренных уведомлений
                
        except Exception as e:
            elapsed = time.time() - start_time
            logger.error(f"❌ Critical error sending notifications after {elapsed:.1f}s: {e}")
            
            # Пытаемся отправить экстренное уведомление
            try:
                await self.telegram_manager.send_error_notification(f"Критическая ошибка отправки уведомлений: {e}")
            except Exception:
                pass  # Игнорируем ошибки экстренных уведомлений
            
    #Метод для анализа свойств с XML логированием
    async def _analyze_property_with_semaphore_xml(self, semaphore: asyncio.Semaphore, 
                                             index: int, property_info: Dict, total: int):
        """ИСПРАВЛЕНО: Анализирует свойство с правильным счетчиком"""
        from dp_info import context
        xml_log = context.xml_log
        
        async with semaphore:
            property_name = property_info['title']
            
            # ИСПРАВЛЕНО: Увеличиваем счетчик обработанных свойств
            current_analysis.processing_stats['properties_processed'] += 1
            
            if xml_log:
                xml_log.start_section(f"property_{index}", f"Анализ свойства: {property_name}")
                xml_log.info(f"🏢 [{index}/{total}] Начинаем анализ свойства: {property_name}",
                            property_id=property_info['id'],
                            company=property_info['company'],
                            progress=f"{index}/{total}",
                            dropbox_link=property_info['dropbox_link'])
            
            # Показываем прогресс и ETA
            elapsed = time.time() - current_analysis.processing_stats['start_time']
            if index > 1:
                avg_time = elapsed / (index - 1)
                remaining = total - index
                eta_seconds = remaining * avg_time
                eta_hours = eta_seconds / 3600
                
                logger.info(f"\n📊 Processing {index}/{total}: {property_info['title']}")
                logger.info(f"⏱️ Progress: {((index-1)/total)*100:.1f}% | ETA: {eta_hours:.1f}h | Avg: {avg_time:.1f}s/property")
            else:
                logger.info(f"\n📊 Processing {index}/{total}: {property_info['title']}")
            
            # Прогрессивная пауза между свойствами
            if index > 1:
                base_delay = Config.PROPERTY_PROCESSING_DELAY
                progressive_delay = base_delay + (index - 1) * 0.05
                delay = min(progressive_delay, 3.0)
                
                if xml_log:
                    xml_log.info(f"⏳ Пауза {delay:.1f} сек перед обработкой...")
                
                logger.info(f"⏳ Pausing {delay:.1f}s before processing...")
                await asyncio.sleep(delay)
            
            try:
                # Запускаем анализ
                start_time = time.time()
                
                if xml_log:
                    xml_log.info(f"🚀 Запуск анализа свойства в {datetime.now().strftime('%H:%M:%S')}")
                
                logger.info(f"🚀 Starting analysis of {property_info['title']} at {datetime.now().strftime('%H:%M:%S')}")
                
                await self.analyzer.analyze_property(property_info)
                
                analysis_time = time.time() - start_time
                
                if xml_log:
                    xml_log.info(f"✅ Анализ свойства завершен успешно за {analysis_time:.1f} сек",
                                duration_seconds=analysis_time,
                                files_found=current_analysis.total_files,
                                folders_found=current_analysis.total_folders,
                                total_size=DatabaseManager.format_size(current_analysis.total_size_bytes))
                    xml_log.end_section(f"property_{index}", "completed", 
                                    f"Найдено {current_analysis.total_files} файлов и {current_analysis.total_folders} папок")
                
                logger.info(f"✅ Completed {property_info['title']} in {analysis_time:.1f}s")
                
            except asyncio.CancelledError:
                error_msg = f"❌ Анализ свойства '{property_name}' отменен из-за таймаута"
                logger.warning(f"❌ Analysis of {property_info['title']} was cancelled")
                
                if xml_log:
                    xml_log.warning(error_msg)
                    xml_log.end_section(f"property_{index}", "timeout", "Анализ отменен по таймауту")
                
                # НЕ добавляем уведомления об ошибках, только логируем
                logger.warning(f"Property {property_name} analysis was cancelled due to timeout")
                
            except Exception as e:
                error_msg = f"❌ Ошибка анализа свойства '{property_name}': {e}"
                logger.error(f"Failed to analyze property {property_info['title']}: {e}")
                
                if xml_log:
                    xml_log.error(error_msg,
                                exception_type=type(e).__name__,
                                property_id=property_info['id'])
                    xml_log.end_section(f"property_{index}", "failed", f"Ошибка: {e}")
                
                # НЕ добавляем техничесие ошибки в уведомления
                logger.error(f"Property {property_name} analysis failed: {e}")
                
                # Пауза после ошибки
                await asyncio.sleep(2.0)
                
    # Метод для финальной статистики
    def _log_final_statistics_xml(self, total_time: float):
        """ИСПРАВЛЕНО: Логирует корректную финальную статистику"""
        from dp_info import context
        xml_log = context.xml_log
        
        stats = current_analysis.processing_stats
        
        if xml_log:
            xml_log.info("🎉 АНАЛИЗ ЗАВЕРШЕН - ИТОГОВАЯ СТАТИСТИКА")
            xml_log.info(f"⏱️ Общее время выполнения: {total_time:.2f} секунд")
            xml_log.info(f"🏢 Обработано свойств: {stats['properties_processed']}")
            xml_log.info(f"📡 Выполнено API запросов: {stats['api_requests_made']}")
            xml_log.info(f"💾 Попаданий в кэш: {stats['cache_hits']}")
            xml_log.info(f"🔍 Промахов кэша: {stats['cache_misses']}")
            xml_log.info(f"🔒 Ограниченных папок: {stats['restricted_folders']}")
            xml_log.info(f"🔗 Создано отдельных ссылок: {stats['separate_links_created']}")
            xml_log.info(f"📧 Создано уведомлений: {len(current_analysis.notifications)}")
            xml_log.info(f"❌ Зарегистрировано ошибок: {len(current_analysis.errors_log)}")
            
            # Показываем разбивку уведомлений по типам
            notification_types = {}
            for notif in current_analysis.notifications:
                notif_type = notif.get('type', 'unknown')
                notification_types[notif_type] = notification_types.get(notif_type, 0) + 1
            
            if notification_types:
                xml_log.info("📊 Разбивка уведомлений по типам:")
                for notif_type, count in notification_types.items():
                    xml_log.info(f"   {notif_type}: {count}")
            
            if stats['cache_hits'] + stats['cache_misses'] > 0:
                hit_rate = stats['cache_hits'] / (stats['cache_hits'] + stats['cache_misses']) * 100
                xml_log.info(f"📊 Эффективность кэша: {hit_rate:.1f}%")
            
            # Показываем путь к XML логу
            xml_log.info(f"📋 Детальный XML лог сохранен: {xml_log.get_log_path()}")
        
        # Обычное логирование
        logger.info("\n" + "="*80)
        logger.info("🎉 ANALYSIS COMPLETED")
        logger.info("="*80)
        
        if xml_log:
            logger.info(f"📋 Детальный XML лог: {xml_log.get_log_path()}")
            logger.info("-" * 80)
        
        logger.info(f"⏱️  Total time: {total_time:.2f}s")
        logger.info(f"🏢 Properties processed: {stats['properties_processed']}")
        logger.info(f"📡 API requests made: {stats['api_requests_made']}")
        logger.info(f"💾 Cache hits: {stats['cache_hits']}")
        logger.info(f"🔍 Cache misses: {stats['cache_misses']}")
        logger.info(f"🔒 Restricted folders: {stats['restricted_folders']}")
        logger.info(f"🔗 Separate links created: {stats['separate_links_created']}")
        logger.info(f"📧 Notifications created: {len(current_analysis.notifications)}")
        logger.info(f"❌ Errors logged: {len(current_analysis.errors_log)}")
        
        # Показываем разбивку уведомлений
        notification_types = {}
        for notif in current_analysis.notifications:
            notif_type = notif.get('type', 'unknown')
            notification_types[notif_type] = notification_types.get(notif_type, 0) + 1
        
        if notification_types:
            logger.info("📊 Notification breakdown:")
            for notif_type, count in notification_types.items():
                logger.info(f"   {notif_type}: {count}")
        
        if stats['cache_hits'] + stats['cache_misses'] > 0:
            hit_rate = stats['cache_hits'] / (stats['cache_hits'] + stats['cache_misses']) * 100
            logger.info(f"📊 Cache hit rate: {hit_rate:.1f}%")
        
        logger.info("="*80)

    
    def _log_final_statistics(self, total_time: float):
        """Логирует финальную статистику"""
        stats = current_analysis.processing_stats
        
        logger.info("\n" + "="*80)
        logger.info("🎉 ANALYSIS COMPLETED")
        logger.info("="*80) 
        logger.info(f"⏱️  Total time: {total_time:.2f}s")
        logger.info(f"🏢 Properties processed: {stats['properties_processed']}")
        logger.info(f"📡 API requests made: {stats['api_requests_made']}")
        logger.info(f"💾 Cache hits: {stats['cache_hits']}")
        logger.info(f"🔍 Cache misses: {stats['cache_misses']}")
        logger.info(f"🔒 Restricted folders: {stats['restricted_folders']}")
        logger.info(f"🔗 Separate links created: {stats['separate_links_created']}")
        logger.info(f"📧 Notifications sent: {len(current_analysis.notifications)}")
        logger.info(f"❌ Errors logged: {len(current_analysis.errors_log)}")
        
        if stats['cache_hits'] + stats['cache_misses'] > 0:
            hit_rate = stats['cache_hits'] / (stats['cache_hits'] + stats['cache_misses']) * 100
            logger.info(f"📊 Cache hit rate: {hit_rate:.1f}%")
        
        logger.info("="*80)
    


async def main():
    """ИСПРАВЛЕНО: Точка входа с правильным управлением уведомлениями и XML логированием"""
    from dp_info import context
    xml_log = context.xml_log
    PROJECT_ROOT = Path(__file__).resolve().parent.parent
    
    # При запуске из cron рабочая директория может быть другой — переходим в каталог скрипта
    os.chdir(PROJECT_ROOT)
    
    monitor = None
    
    try:
        logger.info("🚀 STARTING DROPBOX MONITOR")
        
        # Очищаем уведомления при старте
        current_analysis.clear_notifications()
        
        # Создаем монитор (XML логгер создается в setup_logging)
        monitor = DropboxMonitor()
        
        # Если используется динамическая авторизация, проверяем pending codes
        if hasattr(monitor.dropbox_manager, 'dynamic_tokens') and monitor.dropbox_manager.dynamic_tokens:
            pending_codes = await monitor.dropbox_manager.process_pending_auth_codes()
            if pending_codes > 0:
                logger.info(f"Processed {pending_codes} pending authorization codes")
        
        # Запускаем основной процесс
        await monitor.run()
        
        # Выводим финальную статистику уведомлений
        notification_summary = current_analysis.get_notification_summary()
        if notification_summary:
            logger.info("\n📊 FINAL NOTIFICATION SUMMARY:")
            total_notifications = sum(notification_summary.values())
            logger.info(f"Total notifications created: {total_notifications}")
            for notif_type, count in notification_summary.items():
                logger.info(f"  {notif_type}: {count}")
        else:
            logger.info("\n✅ No notifications were generated - no changes detected")
        
    except ValueError as e:
        error_msg = str(e).lower()
        if "auth" in error_msg or "требуется авторизация" in error_msg:
            logger.info("\n🔧 AUTHORIZATION WORKFLOW INITIATED")
            logger.info("Please follow the instructions above and restart the script.")
            logger.info("The script will automatically continue once authorization is complete.")
            
            if xml_log:
                xml_log.error("Требуется авторизация", error_details=str(e))
                xml_log.finalize("auth_required", "Требуется авторизация")
            return
        else:
            logger.error(f"Configuration error: {e}")
            if xml_log:
                xml_log.error(f"Ошибка конфигурации: {e}", exception_type=type(e).__name__)
                xml_log.finalize("failed", f"Ошибка конфигурации: {e}")
            
    except asyncio.CancelledError:
        logger.info("Received interrupt (Ctrl+C), shutting down gracefully...")
        if xml_log:
            xml_log.info("Получен сигнал прерывания, завершение работы...")
            xml_log.finalize("interrupted", "Работа прервана пользователем")
        
    except KeyboardInterrupt:
        logger.info("Received KeyboardInterrupt, shutting down...")
        if xml_log:
            xml_log.info("Получен сигнал прерывания, завершение работы...")
            xml_log.finalize("interrupted", "Работа прервана пользователем")
        
    except Exception as e:
        error_msg = str(e)
        if "требуется авторизация" in error_msg.lower() or "authentication required" in error_msg.lower():
            logger.info("\n🔧 AUTHORIZATION REQUIRED")
            logger.info("Authorization workflow has been initiated.")
            logger.info("Follow the instructions above and restart the script with the authorization code.")
            
            if xml_log:
                xml_log.finalize("auth_required", "Требуется авторизация")
            return
        
        logger.error(f"Unhandled exception in main: {e}")
        logger.error(traceback.format_exc())
        
        if xml_log:
            xml_log.error(f"Необработанное исключение: {e}",
                         exception_type=type(e).__name__,
                         traceback=traceback.format_exc())
            xml_log.finalize("failed", f"Необработанная ошибка: {e}")
        
    finally:
        if monitor:
            await monitor._cleanup()