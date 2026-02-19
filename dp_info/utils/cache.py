# utils/cache.py — TTLCache
import time
from typing import Optional

from dp_info.config import Config


class TTLCache:
    """Простой кэш с TTL и поддержкой различных TTL для разных ключей"""

    def __init__(
        self,
        default_ttl: Optional[int] = None,
        max_size: Optional[int] = None,
    ):
        self.default_ttl = default_ttl if default_ttl is not None else Config.CACHE_TTL
        self.max_size = max_size if max_size is not None else Config.MAX_CACHE_SIZE
        self.cache: dict = {}
        self.timestamps: dict = {}
        self.custom_ttl: dict = {}

    def get(self, key: str, default=None):
        """Получает значение из кэша"""
        if key not in self.cache:
            return default
        ttl = self.custom_ttl.get(key, self.default_ttl)
        if time.time() - self.timestamps[key] > ttl:
            self.delete(key)
            return default
        return self.cache[key]

    def set(self, key: str, value, ttl: Optional[int] = None) -> None:
        """Сохраняет значение в кэш"""
        if len(self.cache) >= self.max_size:
            self._cleanup_old_entries()
        self.cache[key] = value
        self.timestamps[key] = time.time()
        if ttl is not None:
            self.custom_ttl[key] = ttl

    def delete(self, key: str) -> None:
        """Удаляет ключ из кэша"""
        self.cache.pop(key, None)
        self.timestamps.pop(key, None)
        self.custom_ttl.pop(key, None)

    def _cleanup_old_entries(self) -> None:
        """Очищает старые записи"""
        current_time = time.time()
        keys_to_remove = []
        for key, timestamp in self.timestamps.items():
            ttl = self.custom_ttl.get(key, self.default_ttl)
            if current_time - timestamp > ttl:
                keys_to_remove.append(key)
        for key in keys_to_remove:
            self.delete(key)
        if len(self.cache) >= self.max_size:
            sorted_keys = sorted(self.timestamps.keys(), key=lambda k: self.timestamps[k])
            for key in sorted_keys[: len(self.cache) // 4]:
                self.delete(key)
