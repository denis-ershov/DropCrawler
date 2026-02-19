# dropbox/errors.py — исключения и категории ошибок Dropbox


class RetryableError(Exception):
    """Исключение для ошибок, которые можно повторить"""
    pass


class RateLimitExceededError(Exception):
    """Исключение при превышении лимитов API"""
    pass


class DropboxErrorCategories:
    """Классификация ошибок Dropbox API"""

    NON_RETRYABLE = [
        "shared_link_not_found",
        "malformed_path",
        "not_found",
        "access_denied",
        "restricted_content",
        "insufficient_space",
        "disallowed_name",
        "expired_access_token",
    ]

    RETRYABLE = [
        "rate_limit",
        "too_many_requests",
        "internal_error",
        "service_unavailable",
        "timeout",
    ]

    NEEDS_SEPARATE_LINK = [
        "restricted_content",
        "access_denied",
    ]
