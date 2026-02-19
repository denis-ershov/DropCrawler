# dropbox/token_manager.py — DropboxTokenManager
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Dict, Optional, Tuple

from dropbox.oauth import DropboxOAuth2FlowNoRedirect

logger = logging.getLogger(__name__)


class DropboxTokenManager:
    """Управляет токенами доступа для разных Dropbox ссылок"""

    def __init__(
        self,
        app_key: str,
        app_secret: str,
        token_storage_path: str = "dropbox_tokens.json",
    ):
        self.app_key = app_key
        self.app_secret = app_secret
        self.token_storage_path = Path(token_storage_path)
        self.tokens: Dict = {}
        self.load_tokens()
        logger.info(f"DropboxTokenManager initialized with storage: {token_storage_path}")

    def load_tokens(self) -> None:
        try:
            if self.token_storage_path.exists():
                with open(self.token_storage_path, "r") as f:
                    self.tokens = json.load(f)
                logger.info(f"Loaded {len(self.tokens)} saved tokens")
            else:
                self.tokens = {}
                logger.info("No saved tokens found, starting fresh")
        except Exception as e:
            logger.error(f"Error loading tokens: {e}")
            self.tokens = {}

    def save_tokens(self) -> None:
        try:
            with open(self.token_storage_path, "w") as f:
                json.dump(self.tokens, f, indent=2)
            logger.info("Tokens saved successfully")
        except Exception as e:
            logger.error(f"Error saving tokens: {e}")

    def get_link_identifier(self, shared_link: str) -> str:
        if "/scl/" in shared_link and "rlkey=" in shared_link:
            try:
                scl_part = shared_link.split("/scl/")[-1]
                scl_clean = scl_part.split("?")[0]
                rlkey = ""
                if "rlkey=" in shared_link:
                    rlkey = shared_link.split("rlkey=")[-1].split("&")[0]
                unique_string = f"new_{scl_clean}_{rlkey}"
                return hashlib.md5(unique_string.encode()).hexdigest()[:12]
            except Exception as e:
                logger.warning(f"Error parsing new link format: {e}")
                base_link = shared_link.split("?")[0]
                return hashlib.md5(base_link.encode()).hexdigest()[:12]
        base_link = shared_link.split("?")[0]
        return hashlib.md5(base_link.encode()).hexdigest()[:12]

    def get_global_token(self) -> Optional[Dict]:
        """Возвращает глобальный токен (global_token) с refresh_token для автообновления."""
        data = self.tokens.get("global_token")
        if data and isinstance(data, dict) and data.get("access_token"):
            return data
        return None

    def get_token_for_link(self, shared_link: str) -> Optional[Dict]:
        link_id = self.get_link_identifier(shared_link)
        return self.tokens.get(link_id)

    def generate_auth_url(self, shared_link: str) -> Tuple[str, str]:
        auth_flow = DropboxOAuth2FlowNoRedirect(
            self.app_key,
            self.app_secret,
            token_access_type="offline",
        )
        authorize_url = auth_flow.start()
        link_id = self.get_link_identifier(shared_link)
        return authorize_url, link_id

    def save_token_for_link(self, shared_link: str, authorization_code: str) -> str:
        try:
            auth_flow = DropboxOAuth2FlowNoRedirect(
                self.app_key,
                self.app_secret,
                token_access_type="offline",
            )
            oauth_result = auth_flow.finish(authorization_code)
            access_token = oauth_result.access_token
            refresh_token = oauth_result.refresh_token
            link_id = self.get_link_identifier(shared_link)
            self.tokens[link_id] = {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "shared_link": shared_link,
                "created_at": time.time(),
            }
            self.save_tokens()
            logger.info(f"Token saved for link: {shared_link[:50]}...")
            return access_token
        except Exception as e:
            logger.error(f"Error saving token for link: {e}")
            raise

    def has_token_for_link(self, shared_link: str) -> bool:
        link_id = self.get_link_identifier(shared_link)
        return link_id in self.tokens

    def list_saved_links(self) -> Dict[str, str]:
        return {
            link_id: data.get("shared_link", "Unknown")
            for link_id, data in self.tokens.items()
        }
