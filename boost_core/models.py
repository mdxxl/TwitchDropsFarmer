"""
Модели данных: Account, Proxy, DropCampaign.
"""
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Account:
    """Один аккаунт Twitch."""
    email: str
    login: str
    password: str
    oauth_token: str
    user_id: str
    device_id: str

    # Рантайм-состояние
    current_streamer: Optional[str] = None
    current_streamer_login: Optional[str] = None
    proxy: Optional[str] = None
    is_watching: bool = False
    drops_claimed: int = 0
    errors: int = 0
    target_game: Optional[str] = None
    ready_file: Optional[str] = None
    state_file: Optional[str] = None
    game_dir: Optional[str] = None

    @classmethod
    def from_line(cls, line: str) -> Optional["Account"]:
        """Парсинг строки email:login:password:oauth_token:user_ID:device_ID."""
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("=") or ":" not in line:
            return None
        parts = line.split(":")
        if len(parts) < 4:
            return None
        # Проверяем что первый элемент похож на email
        if "@" not in parts[0]:
            return None
        return cls(
            email=parts[0],
            login=parts[1],
            password=parts[2],
            oauth_token=parts[3],
            user_id=parts[4] if len(parts) > 4 else "",
            device_id=parts[5] if len(parts) > 5 else "",
        )

    @property
    def auth_header(self) -> str:
        return f"OAuth {self.oauth_token}"


@dataclass
class StreamerInfo:
    """Информация о стримере с дропами."""
    login: str
    display_name: str
    game_name: str
    viewer_count: int
    channel_id: str = ""
    broadcast_id: str = ""
    game_id: str = ""
    is_live: bool = True
    drop_campaign_id: Optional[str] = None
    campaign_name: str = ""
    is_exclusive: bool = False
    exclusive_drop_name: str = ""


@dataclass
class DropProgress:
    """Прогресс конкретного дропа."""
    drop_id: str
    drop_instance_id: Optional[str]
    campaign_id: str
    name: str
    game_name: str
    current_minutes: int
    required_minutes: int
    is_claimed: bool = False
    is_link_required: bool = False

    @property
    def progress_pct(self) -> float:
        if self.required_minutes == 0:
            return 100.0
        return min(100.0, (self.current_minutes / self.required_minutes) * 100)

    @property
    def is_ready_to_claim(self) -> bool:
        return self.current_minutes >= self.required_minutes and not self.is_claimed and not self.is_link_required


@dataclass
class ClaimResult:
    """Результат попытки клейма дропа."""
    success: bool
    status: str = ""
    error_code: str = ""
    error_message: str = ""
    is_account_connected: bool = False

    def __bool__(self) -> bool:
        return self.success

    @property
    def is_link_required(self) -> bool:
        if self.error_code in ("ACCOUNT_LINK_REQUIRED", "USER_ACCOUNT_NOT_LINKED", "LINK_REQUIRED"):
            return True
        msg = (self.error_message or "").lower()
        if any(w in msg for w in ("привяж", "link", "connect", "учетн")):
            return True
        if not self.is_account_connected and (self.error_code or self.error_message):
            return True
        return False
