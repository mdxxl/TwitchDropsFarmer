"""
Модуль проверки и аналитики активных кампаний Twitch Drops (get_info_company).
Позволяет сканировать все активные кампании Twitch, сортировать их по ценности/популярности,
а также настраивать выделенный аккаунт для проверки через веб-панель.
"""
import asyncio
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx
import aiohttp
from aiohttp_socks import ProxyConnector

logger = logging.getLogger("campaigns")

CURRENT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = CURRENT_DIR.parent
GET_INFO_DIR = PROJECT_ROOT / "get_info_company"
SETTINGS_FILE = GET_INFO_DIR / "settings.json"
POPULAR_GAMES_FILE = GET_INFO_DIR / "popular_games.json"

# Константы Twitch GQL (Android Client ID позволяет запрашивать полный список всех кампаний)
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
ANDROID_CLIENT_ID = "kd1unb4b3q4t58fwlpcbzcbnm76a8fp"
ANDROID_USER_AGENT = (
    "Dalvik/2.1.0 (Linux; U; Android 14; Pixel 8 Build/UQ1A.240205.004) "
    "tv.twitch.android.app/18.6.0/1806000"
)

GQL_DROP_CAMPAIGNS_QUERY = """
query {
    currentUser {
        id
        login
        displayName
        dropCampaigns {
            id
            name
            status
            startAt
            endAt
            game {
                id
                displayName
                name
                slug
                boxArtURL
            }
            timeBasedDrops {
                id
                name
                requiredMinutesWatched
                benefitEdges {
                    benefit {
                        id
                        name
                        imageAssetURL
                    }
                }
            }
        }
    }
}
"""

DEFAULT_POPULAR_GAMES = {
    "rust": 1000,
    "warframe": 980,
    "tarkov": 950,
    "escape from tarkov": 950,
    "dead by daylight": 880,
    "apex legends": 870,
    "valorant": 860,
    "rainbow six": 850,
    "world of tanks": 840,
    "world of warships": 835,
    "sea of thieves": 830,
    "hunt: showdown": 825,
    "destiny 2": 820,
    "overwatch": 815,
    "path of exile": 810,
    "arena breakout": 800,
    "marvel rivals": 790,
    "fortnite": 780,
    "genshin": 770,
    "honkai": 760,
    "counter-strike": 750,
    "cs2": 750,
    "dota 2": 740,
    "pubg": 730,
    "the elder scrolls online": 720,
    "black desert": 710,
    "albion online": 700,
    "smite": 690,
    "world of warcraft": 680,
    "final fantasy": 670,
    "palworld": 660,
    "fallout 76": 650,
    "the first descendant": 640,
    "delta force": 630,
    "cyberpunk": 620,
    "brawlhalla": 610,
    "rocket league": 600,
    "elden ring": 590,
    "naraka": 580,
    "night crows": 550,
    "legend of ymir": 540,
    "predecessor": 530,
    "infinity nikki": 520,
    "league of legends": 765,
    "diablo": 755,
    "grand theft auto": 745,
    "gta": 745,
    "zenless zone zero": 735,
    "the division": 655,
    "payday": 625,
}

# Кэш кампаний в памяти
_cache_lock = asyncio.Lock()
_cached_data: Optional[dict] = None
_cached_timestamp: float = 0.0
_cached_raw_campaigns: Optional[list] = None
_cached_resolved_login: str = ""
_cached_source_desc: str = ""
CACHE_TTL_SECONDS = 600  # 10 минут


def parse_account_string(raw: str) -> dict:
    """
    Разбирает строку аккаунта любого популярного формата:
    - email:login:password:oauth_token:user_id:device_id (стандартный формат софта)
    - login:password:oauth_token
    - login:oauth_token
    - oauth:xxxx или просто токен xxxx
    """
    cleaned = (raw or "").strip()
    if not cleaned or cleaned.startswith("#") or cleaned.startswith("="):
        return {"raw": "", "oauth_token": "", "login": "", "is_valid": False}

    # Убираем кавычки, если пользователь случайно вставил в кавычках
    if (cleaned.startswith('"') and cleaned.endswith('"')) or (cleaned.startswith("'") and cleaned.endswith("'")):
        cleaned = cleaned[1:-1].strip()

    token = ""
    login = ""

    parts = [p.strip() for p in cleaned.split(":") if p.strip()]

    # Формат email:login:password:oauth_token:user_id:device_id
    if len(parts) >= 4 and "@" in parts[0]:
        login = parts[1]
        token = parts[3]
    # Формат login:oauth:token (например user1:oauth:5sar7...)
    elif len(parts) == 3 and parts[1].lower() == "oauth":
        login = parts[0]
        token = parts[2]
    # Формат login:password:oauth_token:...
    elif len(parts) >= 3 and "@" not in parts[0]:
        candidate = parts[2]
        if len(candidate) >= 15 or candidate.lower().startswith("oauth"):
            login = parts[0]
            token = candidate
        elif len(parts) >= 4:
            login = parts[1]
            token = parts[3]
    # Формат login:oauth_token
    elif len(parts) == 2:
        login = parts[0]
        token = parts[1]
    # Одиночный токен
    elif len(parts) == 1:
        token = parts[0]

    # Очищаем префикс oauth: или oauth 
    if token.lower().startswith("oauth:"):
        token = token[6:].strip()
    elif token.lower().startswith("oauth "):
        token = token[6:].strip()

    is_valid = bool(token and len(token) >= 10)
    return {
        "raw": cleaned,
        "oauth_token": token,
        "login": login,
        "is_valid": is_valid,
    }


def load_settings() -> dict:
    """Загрузить настройки модуля кампаний."""
    GET_INFO_DIR.mkdir(parents=True, exist_ok=True)
    defaults = {
        "account_raw": "",
        "oauth_token": "",
        "login": "",
        "proxy": "",
        "auto_use_bot_account": True,
        "last_checked": "",
        "last_status": "",
        "last_error": "",
    }

    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    defaults.update(data)
        except Exception as e:
            logger.warning(f"Ошибка загрузки настроек get_info_company: {e}")

    return defaults


def save_settings(new_data: dict) -> dict:
    """Сохранить настройки модуля кампаний."""
    GET_INFO_DIR.mkdir(parents=True, exist_ok=True)
    current = load_settings()
    current.update(new_data)

    # Если передан account_raw, актуализируем oauth_token и login
    if "account_raw" in new_data:
        parsed = parse_account_string(new_data["account_raw"])
        current["oauth_token"] = parsed["oauth_token"]
        if parsed["login"]:
            current["login"] = parsed["login"]

    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Ошибка сохранения настроек get_info_company: {e}")

    return current


def load_popular_games_map() -> Dict[str, int]:
    """Загрузить карту приоритетов игр."""
    if POPULAR_GAMES_FILE.exists():
        try:
            with open(POPULAR_GAMES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return {k.lower().strip(): int(v) for k, v in data.items()}
        except Exception:
            pass
    return dict(DEFAULT_POPULAR_GAMES)


def save_popular_games_map(priority_map: Dict[str, int]):
    """Сохранить карту приоритетов игр в get_info_company/popular_games.json."""
    GET_INFO_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with open(POPULAR_GAMES_FILE, "w", encoding="utf-8") as f:
            json.dump(priority_map, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Ошибка сохранения {POPULAR_GAMES_FILE}: {e}")


def set_game_tier(game_name: str, tier: str) -> dict:
    """
    Установить статус игры:
    - 'top': priority = 950 (★ Топ)
    - 'popular': priority = 800 (◆ Популярная)
    - 'normal' / 'other': priority = 0 (Обычная)
    Обновляет popular_games.json и мгновенно пересчитывает кэш кампаний.
    """
    global _cached_data, _cached_timestamp, _cached_raw_campaigns, _cached_resolved_login, _cached_source_desc
    priority_map = dict(load_popular_games_map())
    norm_key = (game_name or "").lower().strip()
    if not norm_key:
        return {"ok": False, "error": "Пустое имя игры"}

    tier_clean = tier.lower().strip()
    if tier_clean == "top":
        priority_map[norm_key] = 950
    elif tier_clean == "popular":
        priority_map[norm_key] = 800
    elif tier_clean in ("normal", "other", "none", "default"):
        priority_map[norm_key] = 0
    else:
        return {"ok": False, "error": f"Неизвестный статус: {tier}"}

    save_popular_games_map(priority_map)

    # Мгновенно пересчитываем список кампаний, если они есть в памяти
    if _cached_raw_campaigns:
        games_list, total_games, total_drops = process_campaigns(_cached_raw_campaigns, priority_map)
        now_str = datetime.now().strftime("%H:%M:%S")
        _cached_data = {
            "ok": True,
            "games": games_list,
            "total_games": total_games,
            "total_drops": total_drops,
            "top_games": sum(1 for g in games_list if g["tier"] in ("top", "popular")),
            "account_configured": True,
            "account_used": _cached_resolved_login or "TwitchUser",
            "source": _cached_source_desc or "",
            "checked_at": now_str,
            "cached": True,
            "error": None,
        }
        _cached_timestamp = time.time()
        return {
            "ok": True,
            "game": game_name,
            "tier": tier_clean,
            "priority": priority_map[norm_key],
            "campaigns_data": _cached_data,
            "message": f"Статус игры '{game_name}' изменён на '{tier_clean}'!"
        }
    else:
        _cached_data = None
        _cached_timestamp = 0.0
        return {
            "ok": True,
            "game": game_name,
            "tier": tier_clean,
            "priority": priority_map[norm_key],
            "message": f"Статус игры '{game_name}' изменён на '{tier_clean}'!"
        }



def get_game_priority(game_name: str, priority_map: Dict[str, int]) -> int:
    """Определить приоритет популярности игры по подстроке и ключевым словам."""
    norm = (game_name or "").lower().strip()
    if not norm:
        return 0
    if norm in priority_map:
        return priority_map[norm]

    best_score = 0
    for key, score in priority_map.items():
        if key in norm or norm in key:
            if score > best_score:
                best_score = score
    return best_score


MONTHS_RU = {
    1: "янв.", 2: "февр.", 3: "мар.", 4: "апр.",
    5: "мая", 6: "июн.", 7: "июл.", 8: "авг.",
    9: "сент.", 10: "окт.", 11: "нояб.", 12: "дек."
}


def format_date_str(iso_str: str) -> str:
    """Форматировать дату из ISO строки в вид '28 сент.'."""
    if not iso_str:
        return "?"
    try:
        clean_str = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean_str).astimezone()
        return f"{dt.day} {MONTHS_RU.get(dt.month, '')}"
    except Exception:
        return iso_str[:10]


def format_proxy_url(proxy_raw: Optional[str]) -> Optional[str]:
    """Привести строку прокси любого формата к валидному URL (http://user:pass@host:port)."""
    if not proxy_raw:
        return None
    p = str(proxy_raw).strip()
    if not p:
        return None
    try:
        from .proxy_checker import parse_single_proxy_line
        parsed = parse_single_proxy_line(p)
        if parsed and parsed.get("proxy_url"):
            return parsed["proxy_url"]
    except Exception:
        pass
    if p.startswith(("http://", "https://", "socks5://", "socks4://", "socks://")):
        return p
    parts = p.split(":")
    if len(parts) == 4:
        # host:port:user:pass -> http://user:pass@host:port
        return f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
    elif len(parts) == 2:
        # host:port -> http://host:port
        return f"http://{parts[0]}:{parts[1]}"
    return f"http://{p}"


def resolve_active_token(farmer=None) -> Tuple[str, str, str, Optional[str]]:
    """
    Определить рабочий OAuth токен и данные аккаунта:
    Возвращает: (oauth_token, login_or_label, source_desc, proxy).
    
    Приоритет:
    1. Настройки get_info_company (выделенный аккаунт для проверки)
    2. Если включено auto_use_bot_account:
       - Аккаунты в памяти бота farmer
       - Файлы games/*/accounts.txt
       - Корневой accounts.txt
    """
    cfg = load_settings()
    custom_token = (cfg.get("oauth_token") or "").strip()
    custom_login = (cfg.get("login") or "").strip()
    custom_proxy = format_proxy_url(cfg.get("proxy"))

    if custom_token:
        label = custom_login or "Выделенный аккаунт"
        return custom_token, label, "настройки get_info_company", custom_proxy

    if not cfg.get("auto_use_bot_account", True):
        return "", "", "не настроен", None

    # Поиск среди аккаунтов farmer
    if farmer:
        accs = getattr(farmer, "accounts", []) or getattr(farmer, "all_accounts", [])
        for a in accs:
            tok = getattr(a, "oauth_token", "")
            if tok:
                tok_clean = tok.replace("oauth:", "").strip()
                log_name = getattr(a, "login", "") or "Бот"
                prx = getattr(a, "proxy", None)
                return tok_clean, log_name, f"аккаунт бота ({log_name})", prx

    # Поиск по файлам games/*/accounts.txt
    games_dir = PROJECT_ROOT / "games"
    if games_dir.exists() and games_dir.is_dir():
        for g_folder in games_dir.iterdir():
            if g_folder.is_dir():
                acc_file = g_folder / "accounts.txt"
                if acc_file.exists():
                    try:
                        with open(acc_file, "r", encoding="utf-8") as f:
                            for line in f:
                                parsed = parse_account_string(line)
                                if parsed["is_valid"]:
                                    lbl = parsed["login"] or g_folder.name
                                    return parsed["oauth_token"], lbl, f"файл games/{g_folder.name}", None
                    except Exception:
                        pass

    # Поиск в корневом accounts.txt
    root_acc = PROJECT_ROOT / "accounts.txt"
    if root_acc.exists():
        try:
            with open(root_acc, "r", encoding="utf-8") as f:
                for line in f:
                    parsed = parse_account_string(line)
                    if parsed["is_valid"]:
                        lbl = parsed["login"] or "accounts.txt"
                        return parsed["oauth_token"], lbl, "файл accounts.txt", None
        except Exception:
            pass

    # Поиск в общем пуле accounts_pool.txt
    pool_acc = PROJECT_ROOT / "accounts_pool.txt"
    if pool_acc.exists():
        try:
            with open(pool_acc, "r", encoding="utf-8") as f:
                for line in f:
                    parsed = parse_account_string(line)
                    if parsed["is_valid"]:
                        lbl = parsed["login"] or "accounts_pool.txt"
                        return parsed["oauth_token"], lbl, "файл accounts_pool.txt", None
        except Exception:
            pass

    return "", "", "аккаунт не найден", None


async def fetch_campaigns_from_twitch(token: str, proxy: Optional[str] = None) -> Tuple[Optional[dict], List[dict]]:
    """Выполнить запрос к Twitch GQL API для получения всех кампаний."""
    headers = {
        "Client-ID": ANDROID_CLIENT_ID,
        "User-Agent": ANDROID_USER_AGENT,
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip, deflate",
    }
    if token:
        clean_token = token.replace("oauth:", "").strip()
        headers["Authorization"] = f"OAuth {clean_token}"

    payload = {"query": GQL_DROP_CAMPAIGNS_QUERY}

    clean_proxy = format_proxy_url(proxy)
    connector = None
    if clean_proxy:
        try:
            norm_p = clean_proxy
            if norm_p.startswith("socks://"):
                norm_p = "socks5://" + norm_p[len("socks://"):]
            elif norm_p.startswith("https://"):
                norm_p = "http://" + norm_p[len("https://"):]
            connector = ProxyConnector.from_url(norm_p, ssl=False)
        except Exception:
            connector = aiohttp.TCPConnector(ssl=False)
    else:
        connector = aiohttp.TCPConnector(ssl=False)

    timeout = aiohttp.ClientTimeout(total=20.0)
    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        async with session.post(TWITCH_GQL_URL, json=payload, headers=headers) as response:
            if response.status != 200:
                raw_txt = (await response.text())[:200]
                raise RuntimeError(f"Twitch GQL вернул статус HTTP {response.status}: {raw_txt}")
            data = await response.json(content_type=None)
            if "errors" in data and not data.get("data"):
                raise RuntimeError(f"Twitch GQL ошибки: {data['errors']}")

            current_user = data.get("data", {}).get("currentUser")
            if not current_user and token:
                raise RuntimeError("Не удалось получить данные пользователя. Возможно, OAuth токен устарел или недействителен.")

            campaigns = (current_user.get("dropCampaigns") if current_user else []) or []
            return current_user, campaigns


def process_campaigns(campaigns: List[dict], priority_map: Dict[str, int]) -> Tuple[List[dict], int, int]:
    """
    Обрабатывает и группирует кампании по играм.
    Исключает платные подписки (Support a Streamer) и дропы с 0 минут просмотра.
    Возвращает: (sorted_games_list, total_games, total_drops).
    """
    games_data: Dict[str, dict] = {}

    for camp in campaigns:
        if camp.get("status") != "ACTIVE":
            continue

        # Фильтруем timeBasedDrops: исключаем платные подписки (Support a Streamer) и 0-минутные просмотры
        valid_drops = []
        for drop in camp.get("timeBasedDrops") or []:
            req_min = drop.get("requiredMinutesWatched") or 0
            if req_min <= 0:
                continue
            drop_id = drop.get("id") or drop.get("name") or ""
            if not drop_id:
                continue
            drop_name = drop.get("name") or "Награда"
            benefit_edges = drop.get("benefitEdges") or []

            # Проверяем, содержит ли дроп несколько наград (в benefitEdges или через '+')
            parts = [p.strip() for p in drop_name.split("+") if p.strip()]

            if len(benefit_edges) > 1:
                for idx, b in enumerate(benefit_edges):
                    b_info = b.get("benefit") or {}
                    b_id = b_info.get("id") or f"{drop_id}_{idx}"
                    img_url = b_info.get("imageAssetURL") or ""
                    if len(parts) == len(benefit_edges):
                        item_name = parts[idx]
                    else:
                        item_name = b_info.get("name") or f"{drop_name} #{idx+1}"
                    valid_drops.append({
                        "id": b_id,
                        "name": item_name,
                        "required_minutes": req_min,
                        "image_url": img_url,
                    })
            elif len(parts) > 1:
                img_url = ""
                if benefit_edges:
                    img_url = (benefit_edges[0].get("benefit") or {}).get("imageAssetURL") or ""
                for idx, part in enumerate(parts):
                    valid_drops.append({
                        "id": f"{drop_id}_{idx}",
                        "name": part,
                        "required_minutes": req_min,
                        "image_url": img_url,
                    })
            else:
                img_url = ""
                if benefit_edges:
                    img_url = (benefit_edges[0].get("benefit") or {}).get("imageAssetURL") or ""
                valid_drops.append({
                    "id": drop_id,
                    "name": drop_name,
                    "required_minutes": req_min,
                    "image_url": img_url,
                })

        # Если в кампании нет наград за просмотр (только платные подписки с 0 мин), не учитываем кампанию
        if not valid_drops:
            continue

        game_obj = camp.get("game") or {}
        game_name = (game_obj.get("displayName") or game_obj.get("name") or "Неизвестная игра").strip()
        if not game_name:
            game_name = "Неизвестная игра"

        game_slug = (game_obj.get("slug") or "").strip()
        box_art = (game_obj.get("boxArtURL") or "").strip()

        if game_name not in games_data:
            games_data[game_name] = {
                "game_id": game_obj.get("id") or "",
                "slug": game_slug,
                "box_art_url": box_art,
                "drops_map": {},  # drop_id -> drop_info
                "starts": [],
                "ends": [],
                "campaign_names": set(),
            }
        else:
            if game_slug and not games_data[game_name].get("slug"):
                games_data[game_name]["slug"] = game_slug
            if box_art and not games_data[game_name].get("box_art_url"):
                games_data[game_name]["box_art_url"] = box_art

        c_name = camp.get("name")
        if c_name:
            games_data[game_name]["campaign_names"].add(c_name)

        start_at = camp.get("startAt")
        end_at = camp.get("endAt")
        if start_at:
            games_data[game_name]["starts"].append(start_at)
        if end_at:
            games_data[game_name]["ends"].append(end_at)

        for drop_info in valid_drops:
            games_data[game_name]["drops_map"][drop_info["id"]] = drop_info

    games_list: List[dict] = []
    total_drops_count = 0

    for g_name, g_info in games_data.items():
        drops = list(g_info["drops_map"].values())
        drops.sort(key=lambda d: d.get("required_minutes", 0))
        drop_count = len(drops)
        if drop_count <= 0:
            continue
        total_drops_count += drop_count
        priority = get_game_priority(g_name, priority_map)

        starts = g_info["starts"]
        ends = g_info["ends"]
        s_min = min(starts) if starts else None
        e_max = max(ends) if ends else None

        if s_min and e_max:
            period_str = f"{format_date_str(s_min)} - {format_date_str(e_max)}"
        elif s_min:
            period_str = f"с {format_date_str(s_min)}"
        elif e_max:
            period_str = f"до {format_date_str(e_max)}"
        else:
            period_str = "—"

        # Определение категории (Tier)
        if priority >= 900:
            tier = "top"
            tier_badge = "★"
        elif priority >= 700:
            tier = "popular"
            tier_badge = "◆"
        elif priority > 0:
            tier = "normal"
            tier_badge = "●"
        else:
            tier = "other"
            tier_badge = ""

        slug = g_info.get("slug") or ""
        if not slug:
            # Резервная генерация слага: строчные буквы, замена спецсимволов и пробелов на дефис
            cleaned = re.sub(r'[^a-zA-Z0-9\s-]', '', g_name.lower())
            slug = re.sub(r'[\s_]+', '-', cleaned).strip('-')

        category_url = f"https://www.twitch.tv/directory/category/{slug}" if slug else f"https://www.twitch.tv/directory/category/{quote(g_name)}"

        games_list.append({
            "game": g_name,
            "game_id": g_info["game_id"],
            "slug": slug,
            "box_art_url": g_info.get("box_art_url", ""),
            "category_url": category_url,
            "drop_count": drop_count,
            "priority": priority,
            "tier": tier,
            "tier_badge": tier_badge,
            "period": period_str,
            "starts_at": s_min or "",
            "ends_at": e_max or "",
            "campaign_names": sorted(list(g_info["campaign_names"])),
            "drops": drops,
        })

    # Сортировка: приоритет DESC, кол-во предметов DESC, имя игры ASC
    games_list.sort(key=lambda x: (-x["priority"], -x["drop_count"], x["game"].lower()))

    # Присваиваем порядковые номера
    for idx, item in enumerate(games_list, start=1):
        item["index"] = idx

    return games_list, len(games_list), total_drops_count


async def test_account_credentials(account_raw: str, proxy: Optional[str] = None) -> dict:
    """Проверить валидность введенного аккаунта/токена через тестовый запрос к Twitch GQL."""
    parsed = parse_account_string(account_raw)
    if not parsed["is_valid"]:
        return {
            "ok": False,
            "error": "Не удалось обнаружить OAuth-токен. Проверьте формат (email:login:password:oauth_token:... или login:oauth_token)."
        }

    token = parsed["oauth_token"]
    try:
        user_info, campaigns = await fetch_campaigns_from_twitch(token, proxy=proxy)
        login = (user_info.get("login") if user_info else "") or parsed["login"] or "TwitchUser"
        user_id = (user_info.get("id") if user_info else "") or ""
        camp_count = len(campaigns) if campaigns else 0
        return {
            "ok": True,
            "login": login,
            "user_id": user_id,
            "token_masked": f"{token[:4]}...{token[-4:]}" if len(token) > 8 else "***",
            "campaigns_count": camp_count,
            "message": f"Успешно! Аккаунт '{login}' авторизован, доступно кампаний: {camp_count}."
        }
    except Exception as e:
        return {
            "ok": False,
            "error": str(e)
        }


async def get_all_campaigns_data(farmer=None, force_refresh: bool = False) -> dict:
    """
    Получить структурированные данные по всем активным кампаниям с поддержкой кэширования.
    """
    global _cached_data, _cached_timestamp

    now = time.time()
    if not force_refresh and _cached_data is not None and (now - _cached_timestamp < CACHE_TTL_SECONDS):
        res = dict(_cached_data)
        res["cached"] = True
        return res

    async with _cache_lock:
        # Повторная проверка внутри блокировки
        if not force_refresh and _cached_data is not None and (now - _cached_timestamp < CACHE_TTL_SECONDS):
            res = dict(_cached_data)
            res["cached"] = True
            return res

        token, login_lbl, source_desc, proxy = resolve_active_token(farmer)

        if not token:
            cfg = load_settings()
            return {
                "ok": False,
                "error": "OAuth-токен не настроен! Перейдите в настройки (⚙️) и укажите твич-аккаунт для проверки кампаний.",
                "account_configured": False,
                "account_used": "Не настроен",
                "source": source_desc,
                "games": [],
                "total_games": 0,
                "total_drops": 0,
                "checked_at": datetime.now().strftime("%H:%M:%S"),
            }

        priority_map = load_popular_games_map()

        try:
            user_info, campaigns = await fetch_campaigns_from_twitch(token, proxy=proxy)
            resolved_login = (user_info.get("login") if user_info else "") or login_lbl or "TwitchUser"
            games_list, total_games, total_drops = process_campaigns(campaigns, priority_map)

            now_str = datetime.now().strftime("%H:%M:%S")

            # Обновляем статус в settings.json
            save_settings({
                "last_checked": now_str,
                "last_status": "ok",
                "last_error": "",
                "login": resolved_login if resolved_login != "TwitchUser" else cfg.get("login", ""),
            })

            data = {
                "ok": True,
                "games": games_list,
                "total_games": total_games,
                "total_drops": total_drops,
                "top_games": sum(1 for g in games_list if g["tier"] in ("top", "popular")),
                "account_configured": True,
                "account_used": resolved_login,
                "source": source_desc,
                "checked_at": now_str,
                "cached": False,
                "error": None,
            }

            _cached_data = data
            _cached_timestamp = time.time()
            _cached_raw_campaigns = campaigns
            _cached_resolved_login = resolved_login
            _cached_source_desc = source_desc
            return data

        except Exception as e:
            err_msg = str(e)
            logger.error(f"[CAMPAIGNS CHECK] Ошибка: {err_msg}")
            save_settings({
                "last_checked": datetime.now().strftime("%H:%M:%S"),
                "last_status": "error",
                "last_error": err_msg,
            })
            return {
                "ok": False,
                "error": f"Ошибка проверки Twitch Drops: {err_msg}",
                "account_configured": bool(token),
                "account_used": login_lbl or "Неизвестно",
                "source": source_desc,
                "games": [],
                "total_games": 0,
                "total_drops": 0,
                "checked_at": datetime.now().strftime("%H:%M:%S"),
            }


def clear_campaigns_cache():
    """Сбросить кэш кампаний."""
    global _cached_data, _cached_timestamp
    _cached_data = None
    _cached_timestamp = 0.0
