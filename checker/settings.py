"""
Настройки Twitch Account Checker.
"""
from pathlib import Path

# Файлы и папки (пути проверяются в папке games/<GameName>/, корне проекта или текущей папке)
GAMES_DIR = "games"
ACCOUNTS_FILE = "accounts.txt"
READY_FILE = "ready_for_sale.txt"
PROXIES_FILE = "proxies.txt"
STATE_FILE = "state.json"

# Ограничения и распределение прокси
MAX_ACCOUNTS = 0              # Сколько аккаунтов загружать (0 = все)
ACCOUNTS_PER_PROXY = 5        # Аккаунтов на 1 прокси (как в основном боте)
USE_PROXIES = True            # Использовать ли прокси из proxies.txt при их наличии

try:
    from config import TOTAL_PROXY_MODE
except ImportError:
    TOTAL_PROXY_MODE = True

# Производительность
MAX_CONCURRENT_CHECKS = 10    # Максимальное количество параллельных проверок
REQUEST_TIMEOUT = 15.0        # Таймаут запроса в секундах
