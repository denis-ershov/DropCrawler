# dropbox/rate_limiter.py — RateLimiter
import asyncio
import logging
import os
import random
import time

from dp_info.config import Config
from dp_info.context import current_analysis
from dp_info.dropbox.errors import DropboxErrorCategories

logger = logging.getLogger(__name__)


class RateLimiter:
    """Улучшенный контроллер частоты запросов с экспоненциальной задержкой"""

    def __init__(
        self,
        requests_per_minute: int = Config.DROPBOX_REQUESTS_PER_MINUTE,
        burst_requests: int = Config.DROPBOX_BURST_REQUESTS,
        cooldown_after_error: int = Config.DROPBOX_COOLDOWN_AFTER_ERROR,
    ):
        self.requests_per_minute = requests_per_minute
        self.burst_requests = burst_requests
        self.cooldown_after_error = cooldown_after_error
        self.request_times: list = []
        self.error_counts: dict = {}
        self.last_error_time: dict = {}
        self.burst_count = 0
        self.last_burst_reset = time.time()
        self.min_delay = 60 / max(requests_per_minute, 1)
        self.lock = asyncio.Lock()
        logger.info(
            f"RateLimiter init: {requests_per_minute}/min, burst: {burst_requests}, cooldown: {cooldown_after_error}s"
        )

    async def wait_if_needed(self, operation_type: str = "default") -> bool:
        max_wait_time = float(os.getenv("MAX_RATE_LIMIT_WAIT", "30.0"))

        async with self.lock:
            # 1. Экспоненциальный backoff по ошибкам
            current_time = time.time()
            if operation_type in self.last_error_time:
                time_since_error = current_time - self.last_error_time[operation_type]
                error_count = self.error_counts.get(operation_type, 0)
                exponential_cooldown = self.cooldown_after_error * (
                    2 ** min(error_count, 3)
                )
                if time_since_error < exponential_cooldown:
                    wait_time = min(
                        exponential_cooldown - time_since_error, max_wait_time
                    )
                    logger.warning(
                        f"Exponential backoff for {operation_type}: {wait_time:.1f}s (errors: {error_count})"
                    )
                    try:
                        await asyncio.wait_for(
                            asyncio.sleep(wait_time), timeout=max_wait_time + 5
                        )
                    except asyncio.TimeoutError:
                        logger.error(
                            f"Rate limiter timeout for {operation_type} after {max_wait_time}s"
                        )
                        return False

            # 2. Окно в 60 секунд + защита без рекурсии
            attempts = 0
            while True:
                current_time = time.time()

                if current_time - self.last_burst_reset > 60:
                    self.burst_count = 0
                    self.last_burst_reset = current_time

                cutoff_time = current_time - 60
                self.request_times = [t for t in self.request_times if t > cutoff_time]

                if len(self.request_times) < self.requests_per_minute:
                    break  # лимит не превышен, можно идти дальше

                attempts += 1
                if attempts > 3:
                    logger.error(
                        f"Too many rate limit wait attempts for {operation_type}"
                    )
                    return False

                wait_time = min(
                    61 - (current_time - self.request_times[0]), max_wait_time
                )
                logger.info(
                    f"Rate limit reached for {operation_type}, waiting {wait_time:.1f}s (attempt {attempts})"
                )
                try:
                    await asyncio.wait_for(
                        asyncio.sleep(wait_time), timeout=max_wait_time + 5
                    )
                except asyncio.TimeoutError:
                    logger.error(f"Rate limit wait timeout after {max_wait_time}s")
                    return False

            # 3. burst‑лимит и небольшой джиттер
            if self.burst_count >= self.burst_requests:
                wait_time = min(self.min_delay, 2.0)
                logger.debug(f"Burst limit reached, waiting {wait_time:.1f}s")
                await asyncio.sleep(wait_time)

            jitter = random.uniform(0.01, 0.1)
            await asyncio.sleep(jitter)
            self.request_times.append(time.time())
            self.burst_count += 1
            current_analysis.processing_stats["api_requests_made"] += 1
            return True

    def record_error(self, operation_type: str, error_type: str) -> None:
        if any(
            cat in error_type.lower() for cat in DropboxErrorCategories.NON_RETRYABLE
        ):
            logger.debug(f"Non-retryable error for {operation_type}: {error_type}")
            return
        self.last_error_time[operation_type] = time.time()
        self.error_counts[operation_type] = self.error_counts.get(
            operation_type, 0
        ) + 1
        logger.warning(
            f"Recorded retryable error for {operation_type}: {error_type} (count: {self.error_counts[operation_type]})"
        )

    def record_success(self, operation_type: str) -> None:
        if operation_type in self.error_counts:
            del self.error_counts[operation_type]
        if operation_type in self.last_error_time:
            del self.last_error_time[operation_type]
