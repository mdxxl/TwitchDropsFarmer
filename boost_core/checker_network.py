"""
Модуль сетевого взаимодействия и ротации прокси для чекера аккаунтов Twitch.
Обеспечивает:
1. Ретраи (до 5 попыток) при сетевых таймаутах, semaphore timeout и ошибках прокси.
2. Поддержку HTTP, HTTPS, SOCKS4 и SOCKS5 через aiohttp и aiohttp-socks без сбоев socksio.
3. Немедленную замену неработающего прокси на лету из пула ProxyManager.
4. Автоматическое пополнение и проверку свежих прокси из внешних URL-источников при опустошении пула
   или серийных сбоях локальных прокси.
5. Выявление блокировок Cloudflare/HTML-капчи Twitch и смену заблокированного прокси.
"""

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List

import aiohttp
from aiohttp_socks import ProxyConnector

from .logger import log, _clean_proxy
from .proxy_checker import parse_single_proxy_line
from .proxy_manager import ProxyManager
from .proxy_auto_replenish import proxy_auto_replenish_mgr
from config import (
    MAX_PROXY_RETRIES,
    ACCOUNTS_PER_PROXY,
    PROXIES_FILE,
    GAMES_DIR,
)

TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
TWITCH_VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
ANDROID_CLIENT_ID = "kd1unb4b3q4t58fwlpcbzcbnm76a8fp"
ANDROID_USER_AGENT = (
    "Dalvik/2.1.0 (Linux; U; Android 14; Pixel 8 Build/UQ1A.240205.004) "
    "tv.twitch.android.app/18.6.0/1806000"
)

INVENTORY_QUERY = """
query {
    currentUser {
        id
        login
        displayName
        email
        inventory {
            dropCampaignsInProgress {
                id
                game { displayName }
                timeBasedDrops {
                    id
                    name
                    requiredMinutesWatched
                    benefitEdges {
                        benefit {
                            id
                            name
                        }
                    }
                    self {
                        currentMinutesWatched
                        isClaimed
                        dropInstanceID
                    }
                }
            }
            gameEventDrops {
                id
                name
                totalCount
                game { displayName }
            }
        }
    }
}
"""


def normalize_checker_proxy(proxy_raw: Optional[str]) -> Optional[str]:
    """Привести строку прокси к валидному URL для aiohttp_socks (http://, socks4://, socks5://)."""
    if not proxy_raw:
        return None
    p = str(proxy_raw).strip()
    if not p or p == "—":
        return None
    try:
        parsed = parse_single_proxy_line(p)
        if parsed and parsed.get("proxy_url"):
            p = parsed["proxy_url"]
    except Exception:
        pass

    # Нормализуем схему
    if p.startswith("socks://"):
        p = "socks5://" + p[len("socks://"):]
    elif p.startswith("https://"):
        p = "http://" + p[len("https://"):]

    if p.startswith(("http://", "socks5://", "socks4://", "socks5h://", "socks4a://")):
        return p

    parts = p.split(":")
    if len(parts) == 4:
        return f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
    elif len(parts) == 2:
        return f"http://{parts[0]}:{parts[1]}"
    return f"http://{p}"


def create_checker_session(proxy_url: Optional[str], timeout_sec: float) -> aiohttp.ClientSession:
    """Создать ClientSession с правильным коннектором (ProxyConnector для socks/http или TCPConnector)."""
    connector = None
    if proxy_url:
        try:
            connector = ProxyConnector.from_url(proxy_url, ssl=False)
        except Exception as e:
            log.warning(f"[ЧЕКЕР] Ошибка создания ProxyConnector для {_clean_proxy(proxy_url)}: {e}")
            connector = aiohttp.TCPConnector(ssl=False)
    else:
        connector = aiohttp.TCPConnector(ssl=False)

    timeout = aiohttp.ClientTimeout(total=timeout_sec, connect=min(8.0, timeout_sec))
    return aiohttp.ClientSession(connector=connector, timeout=timeout)


def is_network_or_proxy_error(exc: Exception) -> bool:
    """Проверяет, является ли исключение сетевым сбоем или отказом прокси."""
    if isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
        return True
    try:
        from python_socks import ProxyError as PySocksError
        if isinstance(exc, PySocksError):
            return True
    except ImportError:
        pass
    err_str = str(exc).lower()
    return any(pat in err_str for pat in (
        "proxy", "timeout", "timed out", "connect", "connection",
        "semaphore", "errno 22", "errno 10060", "errno 10061", "errno 10054",
        "unreachable", "reset by peer", "remotedisconnected", "handshake",
        "tunnel", "socks", "0 bytes read"
    ))


async def rotate_checker_proxy(
    login: str,
    dead_proxy: Optional[str],
    proxy_mgr: Optional[ProxyManager],
    reason: str = "",
    use_auto_replenish: bool = True,
    force_replenish: bool = False,
) -> Optional[str]:
    """
    Замена неработающего прокси для чекера:
    1. Исключает неработающий прокси из пула и с диска (proxies.txt).
    2. Если force_replenish=True — принудительно ищет и проверяет свежие прокси из внешних URL.
    3. Ищет доступный незанятый прокси в пуле (< ACCOUNTS_PER_PROXY).
    4. Если свободных прокси в пуле нет и включено автопополнение — скачивает и проверяет из URL.
    5. Если автопополнение не нашло прокси — берёт наименее загруженный существующий.
    """
    clean_dead = _clean_proxy(dead_proxy) if dead_proxy else "—"

    if proxy_mgr and dead_proxy:
        proxy_mgr.mark_dead(dead_proxy)

    new_p = None

    # Принудительное обращение к URL, если локальные прокси серийно падают
    if force_replenish and use_auto_replenish and proxy_auto_replenish_mgr.is_enabled():
        log.info(
            f"[ЧЕКЕР] 🔍 Серийный сбой локальных прокси для '{login}'. "
            f"Запускаем поиск свежих рабочих прокси по внешним URL-ссылкам..."
        )
        new_p = await proxy_auto_replenish_mgr.replenish_working_proxies(
            proxy_mgr=proxy_mgr,
            target_login=login,
            current_proxy=dead_proxy,
            force_fetch=True,
        )

    # Поиск доступного прокси в пуле
    if not new_p and proxy_mgr:
        new_p = proxy_mgr.get_unused_proxy(
            login,
            current_proxy=dead_proxy,
            allow_overload=not (use_auto_replenish and proxy_auto_replenish_mgr.is_enabled())
        )

    # Если в пуле нет свободного прокси (< per_proxy) и автопополнение включено
    if not new_p and use_auto_replenish and proxy_auto_replenish_mgr.is_enabled():
        log.info(
            f"[ЧЕКЕР] 🔍 В пуле нет живых прокси для '{login}'. "
            f"Запускаем автопополнение из внешних URL-источников..."
        )
        new_p = await proxy_auto_replenish_mgr.replenish_working_proxies(
            proxy_mgr=proxy_mgr,
            target_login=login,
            current_proxy=dead_proxy,
        )

    # Резервный выбор с перегрузкой
    if not new_p and proxy_mgr and proxy_mgr.has_proxies:
        new_p = proxy_mgr.get_unused_proxy(
            login,
            current_proxy=dead_proxy,
            allow_overload=True
        )

    if new_p:
        reason_str = f" ({reason})" if reason else ""
        log.warning(
            f"[ЧЕКЕР] [СМЕНА ПРОКСИ] Прокси {clean_dead} заменён на {_clean_proxy(new_p)}{reason_str} для аккаунта '{login}'"
        )
    else:
        log.error(
            f"[ЧЕКЕР] ❌ Для аккаунта '{login}' не удалось найти рабочий прокси на замену {clean_dead}"
        )

    return new_p


async def checker_validate_token_with_retries(
    token: str,
    proxy: Optional[str] = None,
    login: str = "",
    proxy_mgr: Optional[ProxyManager] = None,
    use_proxies: bool = True,
    max_retries: int = MAX_PROXY_RETRIES,
    timeout: float = 12.0,
    max_rotations: int = 5,
) -> Tuple[bool, str, dict, Optional[str]]:
    """
    Проверка OAuth токена через Twitch Validate API с ретраями (до 5 попыток)
    и автоматической ротацией прокси / автопополнением из URL при отказе.
    Возвращает: (is_valid, reason, user_data, current_proxy)
    """
    if not token:
        return False, "Токен отсутствует", {}, proxy

    headers = {"Authorization": f"OAuth {token}"}
    current_proxy = proxy
    rotations_done = 0
    max_retries = max(1, int(max_retries or 5))

    while True:
        formatted_proxy = normalize_checker_proxy(current_proxy) if (use_proxies and current_proxy) else None

        for attempt in range(max_retries):
            try:
                session = create_checker_session(formatted_proxy, timeout)
                async with session:
                    async with session.get(TWITCH_VALIDATE_URL, headers=headers) as r:
                        if r.status == 200:
                            try:
                                data = await r.json(content_type=None)
                                return True, "Активен", data, current_proxy
                            except Exception:
                                pass
                        elif r.status == 401:
                            return False, "Токен недействителен / отозван (401)", {}, current_proxy
                        elif r.status == 403:
                            return False, "Бан / Доступ заблокирован Twitch (403)", {}, current_proxy
                        elif r.status == 429:
                            wait = min(15, 3 * (attempt + 1))
                            log.warning(f"[ЧЕКЕР] [{login or '—'}] Rate limit (429). Ждём {wait}с...")
                            await asyncio.sleep(wait)
                            continue
                        else:
                            log.warning(
                                f"[ЧЕКЕР] [{login or '—'}] Validate HTTP {r.status}. "
                                f"Попытка {attempt + 1}/{max_retries}"
                            )
                            await asyncio.sleep(2)
                            continue
            except Exception as e:
                clean_p_str = _clean_proxy(current_proxy) if current_proxy else "без прокси"
                if is_network_or_proxy_error(e):
                    log.warning(
                        f"[ЧЕКЕР] [{login or '—'}] Сеть ({clean_p_str}): {e}. "
                        f"Попытка {attempt + 1}/{max_retries}"
                    )
                else:
                    log.warning(
                        f"[ЧЕКЕР] [{login or '—'}] Ошибка: {e}. "
                        f"Попытка {attempt + 1}/{max_retries}"
                    )

                if attempt + 1 >= max_retries:
                    break

                await asyncio.sleep(2)

        # Исчерпаны все попытки подключения через этот прокси:
        if use_proxies and current_proxy and rotations_done < max_rotations:
            rotations_done += 1
            log.error(
                f"[ЧЕКЕР] [{login or '—'}] [СБОЙ СЕТИ] Исчерпаны все {max_retries} попыток подключения "
                f"через прокси {_clean_proxy(current_proxy)}. Запускаем смену прокси..."
            )
            # Если 2 ротации подряд из локального пула сбоили — принудительно тянем свежие из URL
            force_replenish = (rotations_done >= 2 and proxy_auto_replenish_mgr.is_enabled())
            new_p = await rotate_checker_proxy(
                login or "checker_account",
                current_proxy,
                proxy_mgr,
                reason=f"Исчерпаны все {max_retries} попыток подключения",
                use_auto_replenish=True,
                force_replenish=force_replenish,
            )
            if new_p and new_p != current_proxy:
                current_proxy = new_p
                continue

        break

    return False, f"Ошибка сети (исчерпаны все {max_retries} попыток)", {}, current_proxy


async def checker_fetch_inventory_with_retries(
    token: str,
    proxy: Optional[str] = None,
    login: str = "",
    proxy_mgr: Optional[ProxyManager] = None,
    use_proxies: bool = True,
    max_retries: int = MAX_PROXY_RETRIES,
    timeout: float = 15.0,
    max_rotations: int = 5,
) -> Tuple[bool, str, dict, Optional[str]]:
    """
    Запрос инвентаря наград через Twitch GQL API с ретраями (до 5 попыток)
    и автоматической ротацией прокси / автопополнением из URL при отказе.
    Возвращает: (success, error_msg, inv_data, current_proxy)
    """
    headers = {
        "Client-ID": ANDROID_CLIENT_ID,
        "Authorization": f"OAuth {token}",
        "User-Agent": ANDROID_USER_AGENT,
        "Content-Type": "application/json",
    }
    payload = {"query": INVENTORY_QUERY}

    current_proxy = proxy
    rotations_done = 0
    max_retries = max(1, int(max_retries or 5))

    while True:
        formatted_proxy = normalize_checker_proxy(current_proxy) if (use_proxies and current_proxy) else None

        for attempt in range(max_retries):
            try:
                session = create_checker_session(formatted_proxy, timeout)
                async with session:
                    async with session.post(TWITCH_GQL_URL, json=payload, headers=headers) as r:
                        if r.status == 200:
                            try:
                                data = await r.json(content_type=None)
                            except Exception:
                                raw_text = (await r.text())[:200]
                                is_blocked = any(k in raw_text.lower() for k in ("challenge", "cloudflare", "turnstile", "captcha", "access denied", "blocked"))
                                log.warning(
                                    f"[ЧЕКЕР] [{login or '—'}] [БЛОКИРОВКА ПРОКСИ] Twitch ответил 200 OK, но вернул HTML вместо JSON "
                                    f"через {_clean_proxy(current_proxy)}. Попытка {attempt + 1}/{max_retries}"
                                )
                                if (is_blocked or attempt >= 1) and use_proxies and current_proxy and rotations_done < max_rotations:
                                    break
                                await asyncio.sleep(2)
                                continue

                            if "errors" in data and not data.get("data"):
                                err_msg = data["errors"][0].get("message", "Unknown GQL error")
                                return False, f"Twitch API: {err_msg}", {}, current_proxy

                            current_user = data.get("data", {}).get("currentUser")
                            if not current_user:
                                return False, "Бан аккаунта или сессия закрыта (currentUser: null)", {}, current_proxy

                            inv = current_user.get("inventory") or {}
                            claimed_names = set()
                            pending_names = set()
                            game_event_drops = []
                            campaigns = []

                            for drop in (inv.get("gameEventDrops") or []):
                                name = drop.get("name")
                                g_info = (drop.get("game") or {}).get("displayName", "")
                                if name:
                                    claimed_names.add(name.strip())
                                    game_event_drops.append({"name": name.strip(), "game": g_info})

                            for camp in (inv.get("dropCampaignsInProgress") or []):
                                camp_game = (camp.get("game") or {}).get("displayName", "")
                                camp_drops = []
                                for drop in (camp.get("timeBasedDrops") or []):
                                    s = drop.get("self") or {}
                                    raw_name = drop.get("name")
                                    if not raw_name:
                                        continue
                                    clean_name = raw_name.strip()
                                    req_m = drop.get("requiredMinutesWatched", 0)
                                    cur_m = s.get("currentMinutesWatched", 0)
                                    is_claimed = bool(s.get("isClaimed"))
                                    is_pending = bool(not is_claimed and cur_m >= req_m and req_m > 0)
                                    benefit_edges = drop.get("benefitEdges") or []
                                    benefit_names = [
                                        (b.get("benefit") or {}).get("name", "").strip()
                                        for b in benefit_edges
                                        if (b.get("benefit") or {}).get("name")
                                    ]
                                    if is_claimed:
                                        claimed_names.add(clean_name)
                                        for bn in benefit_names:
                                            claimed_names.add(bn)
                                    elif is_pending:
                                        pending_names.add(clean_name)
                                        for bn in benefit_names:
                                            pending_names.add(bn)

                                    camp_drops.append({
                                        "name": clean_name,
                                        "required_minutes": req_m,
                                        "current_minutes": cur_m,
                                        "is_claimed": is_claimed,
                                        "is_pending_link": is_pending,
                                        "benefit_names": benefit_names,
                                    })
                                campaigns.append({
                                    "game": camp_game,
                                    "drops": camp_drops,
                                })

                            user_info = {
                                "id": current_user.get("id", ""),
                                "login": current_user.get("login", ""),
                                "displayName": current_user.get("displayName", ""),
                                "email": current_user.get("email", ""),
                            }
                            return True, "", {
                                "claimed_names": claimed_names,
                                "pending_names": pending_names,
                                "game_event_drops": game_event_drops,
                                "campaigns": campaigns,
                                "user_info": user_info,
                            }, current_proxy

                        elif r.status == 429:
                            wait = min(15, 3 * (attempt + 1))
                            log.warning(f"[ЧЕКЕР] [{login or '—'}] Rate limit GQL (429). Ждём {wait}с...")
                            await asyncio.sleep(wait)
                            continue
                        else:
                            log.warning(
                                f"[ЧЕКЕР] [{login or '—'}] GQL {r.status}. "
                                f"Попытка {attempt + 1}/{max_retries}"
                            )
                            await asyncio.sleep(2)
                            continue
            except Exception as e:
                clean_p_str = _clean_proxy(current_proxy) if current_proxy else "без прокси"
                if is_network_or_proxy_error(e):
                    log.warning(
                        f"[ЧЕКЕР] [{login or '—'}] Сеть GQL ({clean_p_str}): {e}. "
                        f"Попытка {attempt + 1}/{max_retries}"
                    )
                else:
                    log.warning(
                        f"[ЧЕКЕР] [{login or '—'}] Ошибка GQL: {e}. "
                        f"Попытка {attempt + 1}/{max_retries}"
                    )

                if attempt + 1 >= max_retries:
                    break

                await asyncio.sleep(2)

        if use_proxies and current_proxy and rotations_done < max_rotations:
            rotations_done += 1
            log.error(
                f"[ЧЕКЕР] [{login or '—'}] [СБОЙ СЕТИ GQL] Исчерпаны все {max_retries} попыток подключения "
                f"через прокси {_clean_proxy(current_proxy)}. Запускаем смену прокси..."
            )
            force_replenish = (rotations_done >= 2 and proxy_auto_replenish_mgr.is_enabled())
            new_p = await rotate_checker_proxy(
                login or "checker_account",
                current_proxy,
                proxy_mgr,
                reason=f"Исчерпаны все {max_retries} попыток GQL",
                use_auto_replenish=True,
                force_replenish=force_replenish,
            )
            if new_p and new_p != current_proxy:
                current_proxy = new_p
                continue

        break

    return False, f"Ошибка сети инвентаря (исчерпаны все {max_retries} попыток)", {}, current_proxy


def get_or_create_checker_proxy_mgr(
    game_name: str = "",
    farmer: Any = None,
) -> ProxyManager:
    """
    Получить или создать экземпляр ProxyManager для работы чекера.
    Если у фермера уже есть активный менеджер, берет его или создает независимый.
    """
    if farmer and hasattr(farmer, "get_proxy_manager") and game_name:
        try:
            pm = farmer.get_proxy_manager(game_name)
            if pm and pm.has_proxies:
                return pm
        except Exception:
            pass

    if farmer and getattr(farmer, "global_proxy_mgr", None):
        return farmer.global_proxy_mgr

    from .loader import load_proxies
    game_folder = Path(GAMES_DIR) / game_name if game_name and game_name != "—" else None
    proxies: List[str] = []
    if game_folder and (game_folder / PROXIES_FILE).exists():
        proxies = load_proxies(str(game_folder / PROXIES_FILE), silent=True)
    if not proxies and Path(PROXIES_FILE).exists():
        proxies = load_proxies(PROXIES_FILE, silent=True)

    return ProxyManager(proxies, per_proxy=ACCOUNTS_PER_PROXY)
