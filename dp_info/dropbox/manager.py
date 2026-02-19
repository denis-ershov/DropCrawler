# dropbox/manager.py — DropboxManager, SkippedFolderException
import asyncio
import functools
import hashlib
import json
import logging
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional, Any

import dropbox
from dropbox.files import SharedLink
from dropbox.oauth import DropboxOAuth2FlowNoRedirect

from dp_info.config import Config
from dp_info.context import current_analysis
from dp_info.dropbox.errors import DropboxErrorCategories
from dp_info.dropbox.rate_limiter import RateLimiter
from dp_info.dropbox.token_manager import DropboxTokenManager
from dp_info.utils.cache import TTLCache

logger = logging.getLogger(__name__)

# Общий пул потоков для вызовов синхронного Dropbox SDK (ограничивает число потоков, переиспользование)
_dropbox_executor: Optional[ThreadPoolExecutor] = None


def _get_dropbox_executor() -> Optional[ThreadPoolExecutor]:
    global _dropbox_executor
    if _dropbox_executor is None:
        max_workers = Config.DROPBOX_EXECUTOR_WORKERS
        _dropbox_executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="dropbox")
        logger.debug(f"Dropbox ThreadPoolExecutor created with max_workers={max_workers}")
    return _dropbox_executor

# Кэш метаданных shared link по URL (сокращает повторные запросы в одном прогоне)
_metadata_cache: Optional[TTLCache] = None


def _get_metadata_cache() -> Optional[TTLCache]:
    global _metadata_cache
    if getattr(Config, "METADATA_CACHE_TTL", 0) <= 0:
        return None
    if _metadata_cache is None:
        _metadata_cache = TTLCache(
            default_ttl=Config.METADATA_CACHE_TTL,
            max_size=min(500, getattr(Config, "MAX_CACHE_SIZE", 10000)),
        )
    return _metadata_cache

class SkippedFolderException(Exception):
    """Исключение для папок, которые нужно пропустить"""
    pass

class DropboxManager:
    def __init__(self, access_token: str = None, app_key: str = None, app_secret: str = None):
        self.access_token = access_token
        self.app_key = app_key
        self.app_secret = app_secret
        
        # Инициализируем token manager если есть app credentials
        if app_key and app_secret:
            self.token_manager = DropboxTokenManager(app_key, app_secret)
            self.dynamic_tokens = True
        else:
            self.token_manager = None
            self.dynamic_tokens = False
        
        # Основной клиент: при app auth предпочитаем токен из файла (с автообновлением)
        if access_token:
            # Статический токен без refresh_token
            self.dbx = self._create_client(access_token, None)
        elif self.token_manager:
            global_data = self.token_manager.get_global_token()
            if global_data and global_data.get("access_token"):
                self.dbx = self._create_client(
                    global_data.get("access_token"),
                    global_data.get("refresh_token"),
                )
                logger.info("Using Dropbox token from dropbox_tokens.json (will auto-refresh when expired)")
            else:
                self.dbx = None
        else:
            self.dbx = None
            
        self.active_clients: dict[str, dropbox.Dropbox] = {}
        self.rate_limiter = RateLimiter()
        self.max_retries = Config.DROPBOX_MAX_RETRIES
        
        logger.info(f"DropboxManager initialized (dynamic_tokens: {self.dynamic_tokens}, max_retries: {self.max_retries})")

    def _create_client(
        self,
        access_token: Optional[str],
        refresh_token: Optional[str] = None,
    ) -> dropbox.Dropbox:
        """Создает Dropbox-клиента, по возможности с поддержкой auto-refresh."""
        if refresh_token and self.app_key and self.app_secret:
            # Клиент с auto-refresh через OAuth2 refresh token
            return dropbox.Dropbox(
                oauth2_refresh_token=refresh_token,
                app_key=self.app_key,
                app_secret=self.app_secret,
            )
        if access_token:
            # Клиент только с access_token (без auto-refresh)
            return dropbox.Dropbox(access_token)
        raise ValueError("Cannot create Dropbox client without any token data")
    
    def get_client_for_link(self, shared_link: str) -> dropbox.Dropbox:
        """Получает подходящий клиент для ссылки"""
        if not self.dynamic_tokens:
            # Используем статический токен
            if not self.dbx:
                raise ValueError("No Dropbox token configured")
            return self.dbx
        
        # Пробуем найти специфический токен для ссылки
        token_data = self.token_manager.get_token_for_link(shared_link)
        
        if token_data:
            access_token = token_data.get('access_token')
            refresh_token = token_data.get('refresh_token')
            # Стабильный ключ для клиента
            client_key = token_data.get('id') or refresh_token or access_token
            if client_key:
                if client_key not in self.active_clients:
                    self.active_clients[client_key] = self._create_client(
                        access_token,
                        refresh_token,
                    )
                return self.active_clients[client_key]
        
        # Fallback на основной токен
        if self.dbx:
            return self.dbx
        
        raise ValueError(f"No suitable token found for link: {shared_link[:50]}...")
    
    async def check_link_authorization(self, shared_link: str) -> tuple[bool, str]:
        """ИСПРАВЛЕНО: Улучшенная проверка авторизации для ссылок"""
        try:
            client = self.get_client_for_link(shared_link)
            
            # КРИТИЧНО: Добавляем таймаут
            await self.rate_limiter.wait_if_needed("auth_check")
            
            # Используем более мягкий подход - сначала пробуем без SharedLink объекта
            try:
                metadata = await asyncio.get_running_loop().run_in_executor(
                    _get_dropbox_executor(), 
                    lambda: client.sharing_get_shared_link_metadata(url=shared_link)
                )
                
                logger.debug(f"✅ Direct link access successful: {shared_link[:60]}...")
                return True, "Access granted"
                
            except dropbox.exceptions.ApiError as api_error:
                error_str = str(api_error).lower()
                
                # Классифицируем ошибки более точно
                if 'shared_link_not_found' in error_str:
                    return False, "Link not found or expired"
                elif 'shared_link_access_denied' in error_str:
                    return False, "Access denied - may need different permissions"
                elif 'malformed_path' in error_str:
                    return False, "Malformed link"
                else:
                    # Для других API ошибок пробуем альтернативный метод
                    logger.debug(f"Primary check failed, trying alternative method: {api_error}")
                    return await self._try_alternative_access_check(client, shared_link)
            
        except dropbox.exceptions.AuthError as e:
            error_str = str(e).lower()
            if 'expired_access_token' in error_str:
                return False, "Token expired - authentication required"
            return False, "Authentication required"
            
        except Exception as e:
            logger.warning(f"Unexpected error in auth check: {e}")
            return False, f"Check failed: {e}"
        
    async def _try_alternative_access_check(self, client, shared_link: str) -> tuple[bool, str]:
        """НОВЫЙ: Альтернативный метод проверки доступа"""
        try:
            # Пробуем получить список файлов в корне
            shared_link_obj = SharedLink(url=shared_link)
            
            result = await asyncio.get_running_loop().run_in_executor(
                _get_dropbox_executor(),
                lambda: client.files_list_folder(
                    path="",
                    shared_link=shared_link_obj,
                    recursive=False,
                    limit=2000,
                )
            )
            
            logger.debug(f"✅ Alternative access check successful: {len(result.entries)} items")
            return True, "Access granted via folder listing"
            
        except Exception as e:
            logger.debug(f"Alternative access check failed: {e}")
            return False, f"Alternative check failed: {e}"
    
    async def handle_authorization_flow(self, shared_link: str) -> bool:
        """Обрабатывает процесс авторизации для ссылки"""
        if not self.dynamic_tokens:
            logger.error("Dynamic token management not available. Configure DROPBOX_APP_KEY and DROPBOX_APP_SECRET")
            return False
        
        try:
            # Проверяем, есть ли уже код авторизации в переменных окружения
            processed = await self.process_pending_auth_codes()
            if processed > 0:
                logger.info(f"Processed {processed} authorization codes")
                # Проверяем доступ еще раз
                has_access, _ = await self.check_link_authorization(shared_link)
                return has_access
            
            # Проверяем глобальный код авторизации
            global_auth_code = os.getenv('DROPBOX_GLOBAL_AUTH_CODE')
            if global_auth_code:
                logger.info("Found global authorization code, processing...")
                try:
                    # Создаем глобальный токен
                    auth_flow = DropboxOAuth2FlowNoRedirect(
                        self.app_key, 
                        self.app_secret,
                        token_access_type='offline'
                    )
                    
                    oauth_result = auth_flow.finish(global_auth_code)
                    access_token = oauth_result.access_token
                    refresh_token = oauth_result.refresh_token
                    
                    # Обновляем основной клиент с поддержкой auto-refresh
                    self.dbx = self._create_client(access_token, refresh_token)
                    # Сбрасываем кэш клиентов по ссылкам — чтобы не использовать старые инстансы
                    self.active_clients.clear()
                    
                    logger.info("✅ Successfully processed global authorization code!")
                    logger.info(f"💾 New token: {access_token[:20]}...")
                    logger.info("🧹 Clear the auth code: unset DROPBOX_GLOBAL_AUTH_CODE")
                    
                    # Очищаем переменную окружения
                    if 'DROPBOX_GLOBAL_AUTH_CODE' in os.environ:
                        del os.environ['DROPBOX_GLOBAL_AUTH_CODE']
                    
                    # Сохраняем токен в файл tokens тоже
                    global_id = "global_token"
                    self.token_manager.tokens[global_id] = {
                        'access_token': access_token,
                        'refresh_token': refresh_token,
                        'shared_link': 'GLOBAL_ACCESS',
                        'created_at': time.time()
                    }
                    self.token_manager.save_tokens()
                    
                    return True
                    
                except Exception as e:
                    logger.error(f"Error processing global authorization code: {e}")
                    logger.error("Please make sure the code is correct")
            
            # Генерируем новый URL для авторизации
            link_id = self.token_manager.get_link_identifier(shared_link)
            
            if self.token_manager.has_token_for_link(shared_link):
                logger.info(f"Token already exists for link {link_id}")
                return True
            
            auth_url, _ = self.token_manager.generate_auth_url(shared_link)
            
            # Выводим инструкции - сначала для глобального токена
            self._print_global_authorization_instructions(auth_url)
            
            return False  # Требуется ручная авторизация
            
        except Exception as e:
            logger.error(f"Error in authorization flow: {e}")
            return False
    
    def _print_global_authorization_instructions(self, auth_url: str):
        """Выводит инструкции по глобальной авторизации"""
        logger.info("\n" + "="*80)
        logger.info("🔐 ТРЕБУЕТСЯ АВТОРИЗАЦИЯ DROPBOX")
        logger.info("="*80)
        logger.info("Обнаружен expired токен. Для продолжения работы необходимо получить новый токен.")
        logger.info("")
        logger.info("🎯 РЕКОМЕНДУЕМЫЙ СПОСОБ (глобальная авторизация):")
        logger.info("")
        logger.info("1. 📋 Откройте эту ссылку в браузере:")
        logger.info(f"   {auth_url}")
        logger.info("")
        logger.info("2. 🔑 Авторизуйте приложение и скопируйте код авторизации")
        logger.info("")
        logger.info("3. 💾 Установите переменную окружения:")
        logger.info("   export DROPBOX_GLOBAL_AUTH_CODE='ваш_код_авторизации'")
        logger.info("")
        logger.info("   Или добавьте в .env файл:")
        logger.info("   DROPBOX_GLOBAL_AUTH_CODE=ваш_код_авторизации")
        logger.info("")
        logger.info("4. 🔄 Перезапустите скрипт: python dp_info.py")
        logger.info("")
        logger.info("ℹ️  Этот токен будет работать для всех ссылок Dropbox")
        logger.info("="*80)
    
    def _print_authorization_instructions(self, link_id: str, shared_link: str, auth_url: str):
        """Выводит инструкции по авторизации"""
        logger.info("\n" + "="*80)
        logger.info("🔐 ТРЕБУЕТСЯ АВТОРИЗАЦИЯ DROPBOX")
        logger.info("="*80)
        logger.info(f"Link ID: {link_id}")
        logger.info(f"Shared Link: {shared_link}")
        logger.info("")
        logger.info("Для доступа к этой ссылке необходимо авторизовать приложение:")
        logger.info("")
        logger.info("1. Откройте эту ссылку в браузере:")
        logger.info(f"   {auth_url}")
        logger.info("")
        logger.info("2. Авторизуйте приложение и скопируйте код авторизации")
        logger.info("")
        logger.info("3. Установите переменную окружения:")
        logger.info(f"   export DROPBOX_AUTH_CODE_{link_id}='ваш_код_авторизации'")
        logger.info("")
        logger.info("4. Перезапустите скрипт")
        logger.info("")
        logger.info("Альтернативно, вы можете добавить в .env файл:")
        logger.info(f"   DROPBOX_AUTH_CODE_{link_id}=ваш_код_авторизации")
        logger.info("="*80)
    
    async def process_pending_auth_codes(self) -> int:
        """Обрабатывает коды авторизации из переменных окружения"""
        if not self.dynamic_tokens:
            return 0
        
        processed = 0
        
        for key, value in os.environ.items():
            if key.startswith('DROPBOX_AUTH_CODE_') and value:
                try:
                    link_id = key.replace('DROPBOX_AUTH_CODE_', '')
                    
                    # Ищем ссылку для этого ID в сохраненных токенах или создаем новую запись
                    target_link = self._find_link_by_id(link_id)
                    
                    if not target_link:
                        logger.warning(f"No matching link found for auth code: {link_id}. This might be a new link.")
                        # Пропускаем, так как нам нужна исходная ссылка для сохранения токена
                        continue
                    
                    # Обрабатываем код авторизации
                    access_token = self.token_manager.save_token_for_link(target_link, value)
                    logger.info(f"✅ Успешно обработан код авторизации для {link_id}")
                    
                    # Создаем новый клиент для этой ссылки
                    if access_token:
                        token_data = self.token_manager.tokens.get(link_id, {})
                        refresh_token = token_data.get("refresh_token")
                        client_key = token_data.get("id") or refresh_token or access_token
                        if client_key:
                            self.active_clients[client_key] = self._create_client(
                                access_token,
                                refresh_token,
                            )
                    
                    # Очищаем переменную окружения
                    del os.environ[key]
                    processed += 1
                        
                except Exception as e:
                    logger.error(f"Ошибка обработки кода авторизации для {link_id}: {e}")
        
        return processed
    
    def _find_link_by_id(self, link_id: str) -> Optional[str]:
        """Находит ссылку по её ID в сохраненных токенах"""
        if not self.token_manager:
            return None
        
        # Проверяем сохраненные токены
        for saved_id, data in self.token_manager.tokens.items():
            if saved_id == link_id:
                return data.get('shared_link')
        
        return None
    
    async def verify_credentials(self) -> bool:
        """Проверяет корректность токена доступа с retry и восстановлением"""
        # Сначала проверяем глобальный код авторизации
        if self.dynamic_tokens:
            global_auth_code = os.getenv('DROPBOX_GLOBAL_AUTH_CODE')
            if global_auth_code:
                logger.info("🔧 Found global authorization code, processing...")
                try:
                    auth_flow = DropboxOAuth2FlowNoRedirect(
                        self.app_key, 
                        self.app_secret,
                        token_access_type='offline'
                    )
                    
                    oauth_result = auth_flow.finish(global_auth_code)
                    access_token = oauth_result.access_token
                    refresh_token = oauth_result.refresh_token
                    
                    # Обновляем основной клиент с поддержкой auto-refresh
                    self.dbx = self._create_client(access_token, refresh_token)
                    self.active_clients.clear()
                    
                    logger.info("✅ Global authorization processed successfully!")
                    logger.info(f"💾 New access token obtained")
                    logger.info("🧹 Recommendation: Clear DROPBOX_GLOBAL_AUTH_CODE from environment")
                    
                    # Очищаем переменную окружения
                    if 'DROPBOX_GLOBAL_AUTH_CODE' in os.environ:
                        del os.environ['DROPBOX_GLOBAL_AUTH_CODE']
                    
                    # Сохраняем токен в файл tokens
                    if self.token_manager:
                        global_id = "global_token"
                        self.token_manager.tokens[global_id] = {
                            'access_token': access_token,
                            'refresh_token': refresh_token,
                            'shared_link': 'GLOBAL_ACCESS',
                            'created_at': time.time(),
                        }
                        self.token_manager.save_tokens()
                    
                    # Теперь проверяем новый токен
                    return await self._verify_client_credentials()
                    
                except Exception as e:
                    logger.error(f"❌ Error processing global authorization code: {e}")
                    logger.error("Please verify the authorization code is correct")
                    return False
        
        # Стандартная проверка
        return await self._verify_client_credentials()
    
    async def _verify_client_credentials(self) -> bool:
        """Внутренний метод проверки credentials"""
        for attempt in range(self.max_retries):
            try:
                await self.rate_limiter.wait_if_needed("auth")
                logger.info(f"Verifying Dropbox credentials (attempt {attempt + 1}/{self.max_retries})...")
                
                # Если есть динамические токены, проверим основной токен или создадим временный
                if self.dynamic_tokens and not self.dbx:
                    logger.info("No default token available, using app-based authentication")
                    return True  # Для app-based auth проверяем токены по мере необходимости
                
                if not self.dbx:
                    logger.error("No Dropbox client available for verification")
                    return False
                
                # Используем правильный способ вызова синхронного метода
                account_info = await asyncio.get_running_loop().run_in_executor(
                    _get_dropbox_executor(), 
                    self.dbx.users_get_current_account
                )
                
                logger.info(f"✅ Dropbox token valid. User: {account_info.name.display_name}")
                self.rate_limiter.record_success("auth")
                return True
                
            except dropbox.exceptions.AuthError as e:
                error_str = str(e).lower()
                if 'expired_access_token' in error_str:
                    logger.warning(f"❌ Dropbox token expired (attempt {attempt + 1})")
                    if self.dynamic_tokens and attempt == 0:
                        # При первой попытке и expired token запускаем восстановление
                        logger.info("🔧 Attempting token recovery...")
                        if await self._attempt_token_recovery():
                            continue  # Пробуем еще раз с новым токеном
                        else:
                            logger.info("Token recovery requires manual authorization")
                            return False
                    elif self.dynamic_tokens:
                        logger.info("Will use app-based authentication for individual links")
                        return True
                else:
                    logger.error(f"❌ Dropbox auth error (attempt {attempt + 1}): {e}")
                
                self.rate_limiter.record_error("auth", str(e))
                
                if attempt < self.max_retries - 1:
                    wait_time = 2 ** attempt  # Экспоненциальная задержка
                    logger.info(f"Retrying in {wait_time}s...")
                    await asyncio.sleep(wait_time)
                else:
                    if self.dynamic_tokens:
                        logger.warning("Default token verification failed, but app-based auth is available")
                        return True
                    return False
                    
            except Exception as e:
                logger.error(f"❌ Dropbox credentials verification failed (attempt {attempt + 1}): {e}")
                self.rate_limiter.record_error("auth", str(e))
                
                if attempt < self.max_retries - 1:
                    wait_time = 2 ** attempt
                    logger.info(f"Retrying in {wait_time}s...")
                    await asyncio.sleep(wait_time)
                else:
                    return False
        
        return False
    
    async def _attempt_token_recovery(self) -> bool:
        """Пытается восстановить токен автоматически используя refresh token"""
        if not self.dynamic_tokens:
            return False
        
        try:
            # Сначала пробуем использовать refresh token если есть
            if await self._try_refresh_token():
                return True
            
            # Если refresh не сработал, пробуем найти работающий токен в сохраненных
            if await self._try_existing_tokens():
                return True
            
            # В крайнем случае запускаем процесс новой авторизации
            return await self._initiate_auth_flow()
            
        except Exception as e:
            logger.error(f"Error in token recovery: {e}")
            return False
    
    async def _try_refresh_token(self) -> bool:
        """Пытается обновить токен используя refresh token"""
        try:
            # Ищем токены с refresh token
            for token_id, token_data in self.token_manager.tokens.items():
                refresh_token = token_data.get('refresh_token')
                if refresh_token:
                    logger.info("🔄 Attempting to refresh token using saved refresh token...")
                    
                    # Используем refresh token для получения нового access token
                    new_token = await self._refresh_access_token(refresh_token)
                    if new_token:
                        # Обновляем основной клиент с поддержкой auto-refresh
                        self.dbx = self._create_client(new_token, refresh_token)
                        
                        # Сохраняем новый токен
                        token_data['access_token'] = new_token
                        token_data['created_at'] = time.time()
                        self.token_manager.save_tokens()
                        
                        logger.info("✅ Successfully refreshed token automatically!")
                        return True
            
            logger.debug("No refresh tokens available")
            return False
            
        except Exception as e:
            logger.error(f"Error refreshing token: {e}")
            return False
    
    async def _refresh_access_token(self, refresh_token: str) -> str:
        """Обновляет access token используя refresh token"""
        try:
            import aiohttp
            
            data = {
                'grant_type': 'refresh_token',
                'refresh_token': refresh_token,
                'client_id': self.app_key,
                'client_secret': self.app_secret
            }
            
            async with aiohttp.ClientSession() as session:
                async with session.post('https://api.dropboxapi.com/oauth2/token', data=data) as response:
                    if response.status == 200:
                        result = await response.json()
                        return result.get('access_token')
                    else:
                        logger.error(f"Failed to refresh token: {response.status}")
                        return None
                        
        except Exception as e:
            logger.error(f"Error in refresh token request: {e}")
            return None
    
    async def _try_existing_tokens(self) -> bool:
        """Пытается найти работающий токен среди сохраненных"""
        try:
            logger.info("🔍 Checking existing saved tokens...")
            
            for token_id, token_data in self.token_manager.tokens.items():
                access_token = token_data.get('access_token')
                refresh_token = token_data.get('refresh_token')
                if access_token or refresh_token:
                    try:
                        # Тестируем токен (по возможности с auto-refresh)
                        test_client = self._create_client(access_token, refresh_token)
                        
                        # Простой тест API
                        await asyncio.get_running_loop().run_in_executor(
                            _get_dropbox_executor(),
                            test_client.users_get_current_account
                        )
                        
                        # Если дошли сюда - токен работает
                        self.dbx = test_client
                        logger.info(f"✅ Found working token: {token_id}")
                        return True
                        
                    except dropbox.exceptions.AuthError:
                        logger.debug(f"Token {token_id} is expired")
                        continue
                    except Exception as e:
                        logger.debug(f"Token {token_id} test failed: {e}")
                        continue
            
            logger.info("No working tokens found in saved tokens")
            return False
            
        except Exception as e:
            logger.error(f"Error checking existing tokens: {e}")
            return False
    
    async def _initiate_auth_flow(self) -> bool:
        """Инициирует автоматический auth flow с генерацией ссылки"""
        try:
            # Генерируем короткую ссылку для авторизации
            auth_flow = DropboxOAuth2FlowNoRedirect(
                self.app_key, 
                self.app_secret,
                token_access_type='offline'
            )
            
            authorize_url = auth_flow.start()
            
            # Сохраняем состояние авторизации
            auth_state = {
                'authorize_url': authorize_url,
                'timestamp': time.time(),
                'status': 'pending'
            }
            
            # Сохраняем в файл для внешних скриптов
            auth_file = Path('dropbox_auth_request.json')
            with open(auth_file, 'w') as f:
                json.dump(auth_state, f, indent=2)
            
            logger.info("\n" + "="*80)
            logger.info("🤖 АВТОМАТИЧЕСКАЯ АВТОРИЗАЦИЯ АКТИВИРОВАНА")
            logger.info("="*80)
            logger.info("Система готова к автоматическому получению токена.")
            logger.info("")
            logger.info("📋 ВАРИАНТЫ АВТОМАТИЗАЦИИ:")
            logger.info("")
            logger.info("1. 🌐 Webhook endpoint (рекомендуется):")
            logger.info("   - Настройте webhook на /oauth/callback")
            logger.info("   - Перенаправьте пользователей на:")
            logger.info(f"     {authorize_url}")
            logger.info("")
            logger.info("2. 🔄 Автоматический парсинг redirect URL:")
            logger.info("   - Используйте selenium/playwright для автоматизации браузера")
            logger.info("   - Парсите код из redirect URL")
            logger.info("")
            logger.info("3. 📱 Telegram bot для получения кодов:")
            logger.info("   - Отправьте ссылку пользователю через Telegram")
            logger.info("   - Получите код через bot API")
            logger.info("")
            logger.info("4. 📧 Email уведомления:")
            logger.info("   - Отправьте ссылку администратору")
            logger.info("   - Ожидайте код через API")
            logger.info("")
            logger.info(f"🔗 Authorization URL сохранен в: {auth_file}")
            logger.info("="*80)
            
            return False  # Требуется внешнее вмешательство
            
        except Exception as e:
            logger.error(f"Error initiating auth flow: {e}")
            return False
    
    async def get_shared_link_metadata(self, url: str) -> Any:
        """ИСПРАВЛЕНО: Более устойчивое получение метаданных. При METADATA_CACHE_TTL > 0 результат кэшируется."""
        meta_cache = _get_metadata_cache()
        if meta_cache is not None:
            cached = meta_cache.get(url)
            if cached is not None:
                logger.debug(f"Using cached metadata for link: {url[:50]}...")
                return cached

        link_type = self._detect_link_type(url)
        logger.info(f"🔗 Processing {link_type} Dropbox link")
        
        # Проверяем токены и обрабатываем коды авторизации
        if self.dynamic_tokens:
            await self.process_pending_auth_codes()
        
        # НОВОЕ: Более гибкая проверка авторизации
        has_access, message = await self.check_link_authorization(url)
        
        if not has_access:
            logger.warning(f"Authorization issue for link: {message}")
            
            # ИСПРАВЛЕНО: Более точная обработка разных типов ошибок
            if any(keyword in message.lower() for keyword in ['token', 'auth', 'expired']):
                if self.dynamic_tokens:
                    logger.info("Attempting to resolve authorization issue...")
                    auth_started = await self.handle_authorization_flow(url)
                    if not auth_started:
                        link_id = self.token_manager.get_link_identifier(url)
                        self.token_manager.tokens[link_id] = {
                            'shared_link': url,
                            'pending_auth': True,
                            'link_type': link_type,
                            'created_at': time.time()
                        }
                        self.token_manager.save_tokens()
                        
                        # КРИТИЧНО: НЕ поднимаем исключение сразу, пробуем продолжить
                        logger.warning(f"Authorization pending for: {url[:60]}...")
                else:
                    # Статический токен - проверяем его
                    logger.error("Static token may be invalid or expired")
                    
            elif any(keyword in message.lower() for keyword in ['not found', 'expired', 'malformed']):
                # Проблема с самой ссылкой
                raise Exception(f"Link issue: {message}")
            else:
                # Пробуем продолжить несмотря на проблемы
                logger.warning(f"Proceeding despite access issue: {message}")
        
        # ИСПРАВЛЕНО: Пробуем получить метаданные с retry и fallback
        client = self.get_client_for_link(url)
        
        for attempt in range(self.max_retries + 1):  # +1 дополнительная попытка
            try:
                await self.rate_limiter.wait_if_needed("metadata")
                
                # Основной способ
                metadata = await asyncio.get_running_loop().run_in_executor(
                    _get_dropbox_executor(), 
                    functools.partial(
                        client.sharing_get_shared_link_metadata,
                        url=url
                    )
                )
                
                self.rate_limiter.record_success("metadata")
                logger.info(f"✅ Successfully got metadata: {metadata.name}")
                if meta_cache is not None:
                    meta_cache.set(url, metadata)
                return metadata
                
            except dropbox.exceptions.ApiError as e:
                error_category = self._classify_error(e)
                error_str = str(e).lower()
                
                # НОВОЕ: Более детальная обработка ошибок
                if 'shared_link_access_denied' in error_str:
                    # Пробуем обойти через list_folder
                    logger.warning(f"Access denied for metadata, trying folder listing...")
                    try:
                        metadata_fallback = await self._get_metadata_via_folder_listing(client, url)
                        if meta_cache is not None:
                            meta_cache.set(url, metadata_fallback)
                        return metadata_fallback
                    except Exception:
                        pass
                
                if error_category in DropboxErrorCategories.RETRYABLE and attempt < self.max_retries:
                    logger.warning(f"Retryable API error (attempt {attempt + 1}): {e}")
                    self.rate_limiter.record_error("metadata", error_category)
                    
                    wait_time = (2 ** attempt) + random.uniform(0, 1)
                    await asyncio.sleep(wait_time)
                    continue
                
                logger.error(f"API error getting metadata: {e}")
                raise
                
            except Exception as e:
                logger.error(f"Unexpected error getting metadata: {e}")
                if attempt == self.max_retries:
                    raise
                await asyncio.sleep(2 ** attempt)
        
        raise Exception(f"Max retries exceeded for metadata: {url}")
    
    async def _get_metadata_via_folder_listing(self, client, url: str):
        """НОВЫЙ: Получение метаданных через listing папки"""
        try:
            shared_link_obj = SharedLink(url=url)
            
            result = await asyncio.get_running_loop().run_in_executor(
                _get_dropbox_executor(),
                lambda: client.files_list_folder(
                    path="",
                    shared_link=shared_link_obj,
                    recursive=False,
                    limit=2000,
                )
            )
            
            # Создаем фиктивный metadata объект
            class FakeMetadata:
                def __init__(self, name="Shared Folder"):
                    self.name = name
                    self.path_display = ""
            
            logger.info(f"✅ Got metadata via folder listing: {len(result.entries)} items")
            return FakeMetadata("Shared Folder")
            
        except Exception as e:
            logger.error(f"Failed to get metadata via folder listing: {e}")
            raise
    
    def _detect_link_type(self, url: str) -> str:
        """Определяет тип ссылки Dropbox"""
        if '/scl/' in url and 'rlkey=' in url:
            return "new_format_with_rlkey"
        elif '/s/' in url or '/sh/' in url:
            return "legacy_format"
        else:
            return "unknown_format"
    
    async def list_folder(self, path: str, shared_link: str):
        """ИСПРАВЛЕНО: Получает содержимое папки с поддержкой новых ссылок"""
        
        link_type = self._detect_link_type(shared_link)
        
        # Проверяем кэш неудачных путей ПЕРЕД запросом
        failed_cache_key = f"failed:{hashlib.md5((shared_link + path).encode()).hexdigest()}"
        if current_analysis.failed_paths_cache.get(failed_cache_key):
            logger.debug(f"⏭️ Skipping known problematic path: {path}")
            raise SkippedFolderException(f"Skipping known problematic path: {path}")
        
        # НЕ делаем запрос для очевидно проблемных путей
        if self._is_likely_restricted_path(path):
            logger.debug(f"🔒 Pre-filtering likely restricted path: {path}")
            current_analysis.failed_paths_cache.set(failed_cache_key, True, ttl=86400)
            current_analysis.processing_stats['restricted_folders'] += 1
            raise SkippedFolderException(f"Pre-filtered restricted path: {path}")
        
        client = self.get_client_for_link(shared_link)
        
        for attempt in range(self.max_retries):
            try:
                # КРИТИЧНО: Добавляем таймаут для предотвращения зависания
                operation_timeout = int(os.getenv('OPERATION_TIMEOUT', '30'))
                
                async with asyncio.timeout(operation_timeout):
                    await self.rate_limiter.wait_if_needed("list_folder")
                    logger.debug(f"Listing folder: {path} (attempt {attempt + 1}) [{link_type}]")
                    
                    # КРИТИЧНО: Создаем SharedLink объект с оригинальным URL
                    shared_link_obj = SharedLink(url=shared_link)
                    
                    result = await asyncio.get_running_loop().run_in_executor(
                        _get_dropbox_executor(),
                        functools.partial(
                            client.files_list_folder,
                            path=path,
                            shared_link=shared_link_obj,
                            recursive=False,
                            limit=2000,
                        )
                    )
                    
                    all_entries = result.entries[:]
                    
                    # Обрабатываем пагинацию с паузами
                    while result.has_more:
                        logger.debug("Loading additional entries...")
                        await self.rate_limiter.wait_if_needed("list_folder_continue")
                        
                        result = await asyncio.get_running_loop().run_in_executor(
                            _get_dropbox_executor(),
                            client.files_list_folder_continue,
                            result.cursor
                        )
                        all_entries.extend(result.entries)
                    
                    logger.debug(f"Found {len(all_entries)} entries in {path} [{link_type}]")
                    self.rate_limiter.record_success("list_folder")
                    return all_entries
                
            except asyncio.TimeoutError:
                logger.error(f"Timeout listing folder {path} after {operation_timeout}s")
                if attempt < self.max_retries - 1:
                    await asyncio.sleep(2 ** attempt)
                    continue
                else:
                    raise Exception(f"Timeout after {self.max_retries} attempts")
                    
            except SkippedFolderException:
                logger.debug(f"Folder skipped: {path}")
                raise
                
            except dropbox.exceptions.ApiError as e:
                error_category = self._classify_error(e)
                
                # НОВОЕ: Специальная обработка для новых ссылок
                if link_type == "new_format_with_rlkey" and "shared_link_access_denied" in str(e):
                    logger.warning(f"🔒 Access denied for new format link path: {path}")
                    logger.debug("This is normal for restricted folders in new format links")
                
                # Для restricted_content и similar - немедленно кэшируем и прекращаем
                if error_category in ['restricted_content', 'access_denied', 'not_found']:
                    logger.debug(f"🔒 Caching problematic folder: {path} ({error_category}) [{link_type}]")
                    current_analysis.failed_paths_cache.set(failed_cache_key, True, ttl=86400)
                    current_analysis.processing_stats['restricted_folders'] += 1
                    raise SkippedFolderException(f"Permanently problematic folder: {path}")
                
                # Для retryable ошибок - повторяем
                if error_category in DropboxErrorCategories.RETRYABLE and attempt < self.max_retries - 1:
                    logger.warning(f"Retryable error listing folder {path} (attempt {attempt + 1}): {e}")
                    self.rate_limiter.record_error("list_folder", error_category)
                    
                    wait_time = (2 ** attempt) + random.uniform(0, 1)
                    await asyncio.sleep(wait_time)
                    continue
                
                logger.error(f"Failed to list folder {path}: {e}")
                raise
                
            except Exception as e:
                logger.error(f"Unexpected error listing folder {path}: {e}")
                if attempt == self.max_retries - 1:
                    raise
                await asyncio.sleep(2 ** attempt)
        
        raise Exception(f"Max retries exceeded for list_folder: {path}")

    def _is_likely_restricted_path(self, path: str) -> bool:
        """Предварительно фильтрует пути, которые вероятно ограничены"""
        path_lower = path.lower()
        
        # Список паттернов для restricted папок
        restricted_patterns = [
            'area beach',
            'building license',
            'building specifications',
            'licencia de obra',
            'memoria de calidades',
            'fotos',
            'videos',
            'vídeos',
            'photos',
            'floor plans',
            'planos',
            'extras',
            'plans',
            'mapas ubicación',
            '(sold out)',
            'finalizado pro'
        ]
        
        for pattern in restricted_patterns:
            if pattern in path_lower:
                return True
        
        return False

    def _classify_error(self, error) -> str:
        """Классифицирует ошибку API"""
        if not hasattr(error, 'error'):
            return "unknown_error"
        
        error_detail = error.error
        error_str = str(error_detail).lower()
        
        # Проверяем конкретные типы ошибок
        if hasattr(error_detail, 'is_shared_link_not_found') and error_detail.is_shared_link_not_found():
            return "shared_link_not_found"
        elif hasattr(error_detail, 'is_shared_link_access_denied') and error_detail.is_shared_link_access_denied():
            return "access_denied"
        elif hasattr(error_detail, 'is_path_not_found') and error_detail.is_path_not_found():
            return "path_not_found"
        elif hasattr(error_detail, 'is_malformed_path') and error_detail.is_malformed_path():
            return "malformed_path"
        
        # Проверяем строковые содержания
        if 'restricted_content' in error_str:
            return "restricted_content"
        elif 'rate_limit' in error_str or 'too_many_requests' in error_str:
            return "rate_limit"
        elif 'internal_error' in error_str or 'service_unavailable' in error_str:
            return "internal_error"
        elif 'not_found' in error_str:
            return "not_found"
        elif 'expired_access_token' in error_str:
            return "expired_access_token"
        
        return "unknown_api_error"
    
    async def get_or_create_folder_link(self, folder_path: str) -> Optional[str]:
        """Получает существующую или создает новую публичную ссылку с проверкой кэша"""
        
        # Проверяем кэш неудачных попыток создания ссылки
        failed_link_key = f"failed_link:{hashlib.md5(folder_path.encode()).hexdigest()}"
        if current_analysis.failed_paths_cache.get(failed_link_key):
            logger.debug(f"⏭️ Skipping known failed link creation: {folder_path}")
            return None
        
        try:
            cache_key = f"folder_link:{hashlib.md5(folder_path.encode()).hexdigest()}"
            
            # Проверяем кэш успешных ссылок
            cached_link = current_analysis.folder_links_cache.get(cache_key)
            if cached_link:
                current_analysis.processing_stats['cache_hits'] += 1
                logger.debug(f"Using cached link for {folder_path}")
                return cached_link
            
            current_analysis.processing_stats['cache_misses'] += 1
            
            # Используем основной клиент для создания ссылок
            client = self.dbx if self.dbx else None
            if not client and self.active_clients:
                # Берем первый доступный клиент
                client = list(self.active_clients.values())[0]
            
            if not client:
                logger.warning("No Dropbox client available for link creation")
                return None
            
            for attempt in range(self.max_retries):
                try:
                    await self.rate_limiter.wait_if_needed("create_link")
                    
                    # Пробуем создать новую ссылку
                    settings = dropbox.sharing.SharedLinkSettings(
                        requested_visibility=dropbox.sharing.RequestedVisibility.public,
                        allow_download=True
                    )
                    
                    res = await asyncio.get_running_loop().run_in_executor(
                        _get_dropbox_executor(),
                        functools.partial(
                            client.sharing_create_shared_link_with_settings,
                            path=folder_path,
                            settings=settings
                        )
                    )
                    
                    link_url = res.url
                    logger.info(f"✅ Created new public link for folder: {folder_path}")
                    self.rate_limiter.record_success("create_link")
                    current_analysis.processing_stats['separate_links_created'] += 1
                    
                    # Сохраняем в кэш
                    current_analysis.folder_links_cache.set(cache_key, link_url)
                    return link_url
                    
                except dropbox.exceptions.ApiError as e:
                    error_category = self._classify_error(e)
                    
                    if hasattr(e.error, "is_shared_link_already_exists") and e.error.is_shared_link_already_exists():
                        logger.debug(f"Link already exists for {folder_path}, retrieving...")
                        
                        await self.rate_limiter.wait_if_needed("list_links")
                        
                        links = await asyncio.get_running_loop().run_in_executor(
                            _get_dropbox_executor(),
                            functools.partial(
                                client.sharing_list_shared_links,
                                path=folder_path
                            )
                        )
                        
                        if links.links:
                            link_url = links.links[0].url
                            logger.info(f"✅ Retrieved existing link for folder: {folder_path}")
                            self.rate_limiter.record_success("list_links")
                            current_analysis.processing_stats['separate_links_created'] += 1
                            
                            # Сохраняем в кэш
                            current_analysis.folder_links_cache.set(cache_key, link_url)
                            return link_url
                        else:
                            logger.warning(f"Link exists but couldn't retrieve for {folder_path}")
                            # Кэшируем как неудачный
                            current_analysis.failed_paths_cache.set(failed_link_key, True)
                            return None
                    
                    elif error_category in ['not_found', 'access_denied', 'restricted_content']:
                        logger.info(f"❌ Cannot create link for {folder_path}: {error_category} - caching as failed")
                        # Кэшируем неудачную попытку на долгий срок
                        current_analysis.failed_paths_cache.set(failed_link_key, True, ttl=86400)  # 24 часа
                        return None
                    
                    elif error_category in DropboxErrorCategories.RETRYABLE and attempt < self.max_retries - 1:
                        wait_time = (2 ** attempt) + random.uniform(0, 1)
                        logger.warning(f"Retryable error creating link (attempt {attempt + 1}): {e}")
                        await asyncio.sleep(wait_time)
                        continue
                    else:
                        logger.error(f"API error creating link for {folder_path}: {e}")
                        # Кэшируем как неудачный на короткий срок
                        current_analysis.failed_paths_cache.set(failed_link_key, True, ttl=3600)  # 1 час
                        return None
                
                except Exception as e:
                    logger.error(f"Unexpected error getting/creating link for {folder_path}: {e}")
                    if attempt == self.max_retries - 1:
                        current_analysis.failed_paths_cache.set(failed_link_key, True, ttl=3600)
                        return None
                    await asyncio.sleep(2 ** attempt)
            
            return None
            
        except Exception as e:
            logger.error(f"Critical error in get_or_create_folder_link for {folder_path}: {e}")
            current_analysis.failed_paths_cache.set(failed_link_key, True, ttl=3600)
            return None

