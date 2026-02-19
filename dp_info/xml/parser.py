# xml/parser.py — XMLFeedParser
import asyncio
import logging
import re
from typing import Dict, List, Optional

import aiohttp
import xml.etree.ElementTree as ET

from dp_info.config import Config
from dp_info.utils.cache import TTLCache

logger = logging.getLogger(__name__)

# Кэш результата parse_feed по URL фида (один фид на парсер)
_feed_cache: Optional[TTLCache] = None


def _get_feed_cache() -> Optional[TTLCache]:
    global _feed_cache
    if Config.FEED_CACHE_TTL <= 0:
        return None
    if _feed_cache is None:
        _feed_cache = TTLCache(default_ttl=Config.FEED_CACHE_TTL, max_size=10)
    return _feed_cache


class XMLFeedParser:
    def __init__(self, feed_url: str):
        if not feed_url:
            raise ValueError("Feed URL is required")

        self.feed_url = feed_url
        self.timeout = Config.FEED_TIMEOUT

        logger.info(f"XMLFeedParser initialized with URL: {feed_url}")

    async def parse_feed(self) -> List[Dict]:
        """Парсит XML фид и извлекает Dropbox ссылки с timeout и retry. При FEED_CACHE_TTL > 0 результат кэшируется."""
        cache = _get_feed_cache()
        if cache is not None:
            cached = cache.get(self.feed_url)
            if cached is not None:
                logger.info(f"Using cached XML feed result ({len(cached)} properties)")
                return cached

        max_retries = 3

        for attempt in range(max_retries):
            try:
                logger.info(f"Fetching and parsing XML feed (attempt {attempt + 1})...")

                timeout = aiohttp.ClientTimeout(total=self.timeout)

                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(self.feed_url) as response:
                        response.raise_for_status()
                        xml_content = await response.text()

                        # Валидация размера ответа
                        if len(xml_content) < 100:
                            raise ValueError("XML response too small")

                # Парсинг XML
                root = ET.fromstring(xml_content)
                properties = []

                # Улучшенный парсинг с проверками
                for property_elem in root.findall('.//property'):
                    try:
                        property_id = self._safe_get_text(property_elem, 'id', 'unknown')
                        title = self._safe_get_text(property_elem, 'title', 'unknown')
                        company = self._safe_get_text(property_elem, 'company', 'unknown')
                        presentation_link = self._safe_get_text(property_elem, 'presentation_link')

                        if presentation_link and 'dropbox.com' in presentation_link:
                            # ИСПРАВЛЕНО: Нормализация URL для API работы
                            link = self._normalize_dropbox_url_for_api(presentation_link)

                            property_data = {
                                'id': property_id,
                                'title': title,
                                'company': company,
                                'dropbox_link': link,
                                'original_link': presentation_link  # Сохраняем оригинальную ссылку для справки
                            }
                            properties.append(property_data)
                            logger.debug(f"Found property: {title} ({property_id}) - Original: {presentation_link} -> API: {link}")

                    except Exception as e:
                        logger.warning(f"Error parsing property element: {e}")
                        continue

                logger.info(f"✅ Parsed XML feed: found {len(properties)} properties with Dropbox links")
                if cache is not None and properties:
                    cache.set(self.feed_url, properties)
                return properties

            except aiohttp.ClientError as e:
                logger.error(f"HTTP error fetching feed (attempt {attempt + 1}): {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(2 ** attempt)
                    continue

            except ET.ParseError as e:
                logger.error(f"XML parsing error (attempt {attempt + 1}): {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(2 ** attempt)
                    continue

            except Exception as e:
                logger.error(f"Unexpected error parsing feed (attempt {attempt + 1}): {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(2 ** attempt)
                    continue

        logger.error(f"❌ Failed to parse XML feed after {max_retries} attempts")
        return []

    def _safe_get_text(self, parent_elem, tag_name: str, default: str = None) -> Optional[str]:
        """Безопасно извлекает текст из XML элемента"""
        elem = parent_elem.find(tag_name)
        if elem is not None and elem.text:
            return elem.text.strip()
        return default

    def _normalize_dropbox_url_for_api(self, url: str) -> str:
        """
        ИСПРАВЛЕНО: Нормализация URL для работы с новыми ссылками Dropbox (с rlkey)
        """
        url = url.strip()

        # КРИТИЧНО: НЕ ТРОГАЕМ новые ссылки с /scl/ и rlkey
        if '/scl/' in url and 'rlkey=' in url:
            logger.info(f"🔗 Detected new Dropbox link format with rlkey: {url[:60]}...")

            # Для новых ссылок только убеждаемся что dl=0
            if 'dl=1' in url:
                url = url.replace('dl=1', 'dl=0')
                logger.debug("Changed dl=1 to dl=0 for new link format")
            elif 'dl=0' not in url:
                # Добавляем dl=0 если его нет
                if '?' in url:
                    url += '&dl=0'
                else:
                    url += '?dl=0'
                logger.debug("Added dl=0 to new link format")

            return url

        # СТАРАЯ ЛОГИКА: Для традиционных ссылок (без /scl/)
        logger.debug(f"Processing traditional Dropbox link: {url[:60]}...")

        # Убираем все существующие параметры dl
        url = re.sub(r'[&?]dl=[01]', '', url)

        # Убираем trailing slash если есть
        url = url.rstrip('/')

        # Добавляем правильный параметр
        separator = '&' if '?' in url else '?'
        url += f'{separator}dl=0'

        # Очищаем дублирующиеся разделители
        url = re.sub(r'[?&]{2,}', '?', url)
        url = re.sub(r'&{2,}', '&', url)

        return url

    def _detect_dropbox_link_type(self, url: str) -> str:
        """
        НОВЫЙ МЕТОД: Определяет тип ссылки Dropbox
        """
        if '/scl/' in url and 'rlkey=' in url:
            return "new_format"  # Новый формат с rlkey
        elif '/s/' in url or '/sh/' in url:
            return "legacy_format"  # Старый формат
        else:
            return "unknown_format"

    def _validate_dropbox_link(self, url: str) -> bool:
        """
        НОВЫЙ МЕТОД: Проверяет валидность ссылки Dropbox
        """
        # Базовые проверки
        if not url or not isinstance(url, str):
            return False

        # Должна быть ссылка Dropbox
        if 'dropbox.com' not in url.lower():
            return False

        # Проверка формата
        link_type = self._detect_dropbox_link_type(url)

        if link_type == "new_format":
            # Новый формат должен содержать /scl/ и rlkey
            required_parts = ['/scl/', 'rlkey=']
            return all(part in url for part in required_parts)

        elif link_type == "legacy_format":
            # Старый формат должен содержать /s/ или /sh/
            return '/s/' in url or '/sh/' in url

        else:
            logger.warning(f"Unknown Dropbox link format: {url[:60]}...")
            return False

    def get_download_url(self, api_url: str) -> str:
        """
        Конвертирует API URL в URL для скачивания
        """
        if '?dl=0' in api_url:
            return api_url.replace('?dl=0', '?dl=1')
        elif '?dl=' not in api_url:
            separator = '&' if '?' in api_url else '?'
            return api_url + f'{separator}dl=1'
        return api_url

    def get_web_view_url(self, api_url: str) -> str:
        """
        Конвертирует API URL в URL для веб-просмотра (без dl параметра)
        """
        # Убираем все dl параметры
        clean_url = re.sub(r'[?&]dl=[01]', '', api_url)
        return clean_url
