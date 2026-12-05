"""
Ядро Twitch Drops Farmer (boost_core).
Содержит API-клиент, менеджер состояния, модели данных, логгер и загрузчик.
"""
from .models import Account, StreamerInfo, DropProgress, ClaimResult
from .twitch_api import TwitchAPI, DropsPulse, PulseResult, normalize_game_name, matches_game_name
from .loader import (
    load_accounts,
    load_all_game_accounts,
    load_proxies,
    load_all_game_proxies,
    find_game_proxy_file,
    assign_proxies,
    save_ready_account,
)
from .state import StateManager, MultiGameStateManager, AccountState
from .logger import log, console, _clean_proxy
from .proxy_manager import ProxyManager
from .proxy_auto_replenish import ProxyAutoReplenishManager, proxy_auto_replenish_mgr

__all__ = [
    "Account",
    "StreamerInfo",
    "DropProgress",
    "ClaimResult",
    "TwitchAPI",
    "DropsPulse",
    "PulseResult",
    "normalize_game_name",
    "matches_game_name",
    "load_accounts",
    "load_all_game_accounts",
    "load_proxies",
    "load_all_game_proxies",
    "find_game_proxy_file",
    "assign_proxies",
    "save_ready_account",
    "StateManager",
    "MultiGameStateManager",
    "AccountState",
    "log",
    "console",
    "_clean_proxy",
    "ProxyManager",
    "ProxyAutoReplenishManager",
    "proxy_auto_replenish_mgr",
]

