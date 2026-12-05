"""
Twitch Account Checker & Drops Verifier.
Проверка валидности аккаунтов, блокировок со стороны Twitch и сверка инвентаря наград.
"""
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

# Настройка UTF-8 для корректного отображения таблицы и кириллицы в Windows консоли
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import httpx
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console()

CURRENT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = CURRENT_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(CURRENT_DIR))

# Импорт настроек чекера
try:
    from settings import (
        GAMES_DIR,
        ACCOUNTS_FILE,
        PROXIES_FILE,
        READY_FILE,
        STATE_FILE,
        MAX_ACCOUNTS,
        ACCOUNTS_PER_PROXY,
        USE_PROXIES,
        TOTAL_PROXY_MODE,
        MAX_CONCURRENT_CHECKS,
        REQUEST_TIMEOUT,
    )
except ImportError:
    GAMES_DIR = "games"
    ACCOUNTS_FILE = "accounts.txt"
    PROXIES_FILE = "proxies.txt"
    READY_FILE = "ready_for_sale.txt"
    STATE_FILE = "state.json"
    MAX_ACCOUNTS = 0
    ACCOUNTS_PER_PROXY = 5
    USE_PROXIES = True
    TOTAL_PROXY_MODE = True
    MAX_CONCURRENT_CHECKS = 10
    REQUEST_TIMEOUT = 15.0

try:
    from config import MAX_PROXY_RETRIES
except ImportError:
    MAX_PROXY_RETRIES = 5

_cli_checker_proxy_mgr = None

def get_cli_checker_proxy_manager():
    global _cli_checker_proxy_mgr
    if _cli_checker_proxy_mgr is None:
        try:
            from boost_core.checker_network import get_or_create_checker_proxy_mgr
            _cli_checker_proxy_mgr = get_or_create_checker_proxy_mgr()
        except Exception:
            _cli_checker_proxy_mgr = None
    return _cli_checker_proxy_mgr


# Twitch API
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


def find_file(filename: str) -> Optional[Path]:
    """Найти файл в текущей папке или корне проекта."""
    candidates = [
        CURRENT_DIR / filename,
        PROJECT_ROOT / filename,
        Path(filename),
    ]
    for p in candidates:
        if p.exists() and p.is_file():
            return p
    return None


def find_game_proxy_file(folder: Optional[Path]) -> Optional[Path]:
    """Найти файл прокси в папке игры (proxies.txt или proxyes.txt)."""
    if not folder:
        return None
    candidates = [
        folder / PROXIES_FILE,
        folder / "proxies.txt",
        folder / "proxyes.txt",
    ]
    for c in candidates:
        if c.exists() and c.is_file():
            return c
    return None


def parse_proxy_line(line: str) -> Optional[str]:
    """Преобразовать строку прокси в url http://..."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if not line.startswith("http"):
        parts = line.split(":")
        if len(parts) == 4:
            return f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
        elif len(parts) == 2:
            return f"http://{parts[0]}:{parts[1]}"
    return line


def load_proxies_from_file(p_file: Optional[Path]) -> List[str]:
    """Загрузить список прокси из конкретного файла."""
    if not p_file or not p_file.exists():
        return []
    proxies = []
    try:
        with open(p_file, "r", encoding="utf-8") as f:
            for line in f:
                p = parse_proxy_line(line)
                if p:
                    proxies.append(p)
    except Exception as e:
        console.print(f"[yellow]Предупреждение: Не удалось прочитать {p_file}: {e}[/yellow]")
    return proxies


def load_proxies_list(filepath: Optional[Path | str] = None) -> List[str]:
    """Загрузить прокси из файла proxies.txt."""
    if not USE_PROXIES:
        return []

    p_file = Path(filepath) if filepath else find_file(PROXIES_FILE)
    return load_proxies_from_file(p_file)


def discover_games() -> Dict[str, Path]:
    """Найти все папки с играми в games/."""
    games = {}
    games_path = PROJECT_ROOT / GAMES_DIR
    if games_path.exists() and games_path.is_dir():
        for d in sorted(games_path.iterdir(), key=lambda p: p.name.lower()):
            if d.is_dir():
                games[d.name] = d
    return games


def select_game_sources(filename: str) -> Tuple[str, List[Path]]:
    """Позволить пользователю выбрать игру или проверить все игры."""
    games = discover_games()
    valid_games = {g: path for g, path in games.items() if (path / filename).exists()}

    root_file = PROJECT_ROOT / filename
    if not valid_games and root_file.exists():
        return "Корень проекта", [PROJECT_ROOT]

    if not valid_games:
        return "", []

    if len(valid_games) == 1:
        g_name = list(valid_games.keys())[0]
        return g_name, [valid_games[g_name]]

    console.print(f"\n[bold yellow]Обнаружено игр с файлом {filename}: {len(valid_games)}[/bold yellow]")
    console.print(f"  [bold cyan]0[/bold cyan] — [bold white]Все игры сразу[/bold white] ({', '.join(valid_games.keys())})")
    game_list = list(valid_games.keys())
    for i, g in enumerate(game_list, start=1):
        console.print(f"  [bold cyan]{i}[/bold cyan] — [white]{g}[/white]")

    choice = input(f"\nВыберите игру [0-{len(game_list)}] (по умолчанию 0): ").strip()
    if choice.isdigit() and 1 <= int(choice) <= len(game_list):
        chosen = game_list[int(choice) - 1]
        return chosen, [valid_games[chosen]]

    return f"Все игры ({len(valid_games)})", list(valid_games.values())


def load_accounts_list(target_dirs: Optional[List[Path]] = None, filename: str = ACCOUNTS_FILE) -> List[dict]:
    """Загрузить валидные аккаунты из указанных папок или корня проекта."""
    if target_dirs is None:
        games = discover_games()
        target_dirs = list(games.values()) if games else [PROJECT_ROOT]

    accounts = []
    for d in target_dirs:
        acc_file = d / filename
        if not acc_file.exists():
            continue
        game_name = d.name if d != PROJECT_ROOT else "—"
        try:
            with open(acc_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or line.startswith("=") or line.startswith("💡") or line.startswith("🥷") or line.startswith("↓"):
                        continue
                    parts = line.split(":")
                    if len(parts) >= 4 and "@" in parts[0]:
                        email = parts[0].strip()
                        login = parts[1].strip()
                        pwd = parts[2].strip()
                        token = parts[3].strip().replace("oauth:", "")
                        uid = parts[4].strip() if len(parts) >= 5 else ""
                        if login and token:
                            accounts.append({
                                "login": login,
                                "token": token,
                                "email": email,
                                "password": pwd,
                                "user_id": uid,
                                "game": game_name,
                                "source_file": str(acc_file),
                                "proxy": None,
                                "raw_line": line,
                            })
                            if MAX_ACCOUNTS > 0 and len(accounts) >= MAX_ACCOUNTS:
                                break
        except Exception as e:
            console.print(f"[yellow]Ошибка чтения {acc_file}: {e}[/yellow]")

    return accounts


def assign_proxies_to_accounts(accounts: List[dict], global_proxies: Optional[List[str]] = None) -> str:
    """
    Привязать прокси к списку аккаунтов.
    Если TOTAL_PROXY_MODE = True: общий пул прокси делится на все аккаунты равномерно.
    Если TOTAL_PROXY_MODE = False: для каждой игры берётся свой файл proxies.txt (или proxyes.txt)
    из папки games/<GameName>/.
    Возвращает строку описания используемых прокси для информационного баннера.
    """
    if not USE_PROXIES:
        for acc in accounts:
            acc["proxy"] = None
        return "Прокси: отключены в настройках"

    if TOTAL_PROXY_MODE:
        proxies = global_proxies if global_proxies is not None else load_proxies_list()
        if not proxies:
            for acc in accounts:
                acc["proxy"] = None
            return "Прокси: файл proxies.txt пуст или не найден (прямое подключение)"
        for i, acc in enumerate(accounts):
            p_idx = i // ACCOUNTS_PER_PROXY
            if p_idx < len(proxies):
                acc["proxy"] = proxies[p_idx]
            else:
                acc["proxy"] = proxies[p_idx % len(proxies)]
        return f"Прокси (общий пул TOTAL_PROXY_MODE=True): {len(proxies)} шт. (по ~{ACCOUNTS_PER_PROXY} акк/прокси)"

    # TOTAL_PROXY_MODE = False: изолированные прокси по играм
    by_game: Dict[str, List[dict]] = {}
    for acc in accounts:
        by_game.setdefault(acc.get("game", "—"), []).append(acc)

    total_loaded_proxies = 0
    games_path = PROJECT_ROOT / GAMES_DIR
    info_parts = []

    for game_name, game_accs in by_game.items():
        game_folder = games_path / game_name if game_name != "—" else None
        p_file = find_game_proxy_file(game_folder) if game_folder and game_folder.exists() else None

        if p_file:
            game_proxies = load_proxies_from_file(p_file)
        else:
            if game_name == "—":
                game_proxies = global_proxies if global_proxies is not None else load_proxies_list()
            else:
                game_proxies = []

        total_loaded_proxies += len(game_proxies)
        if game_proxies:
            for i, acc in enumerate(game_accs):
                p_idx = i // ACCOUNTS_PER_PROXY
                if p_idx < len(game_proxies):
                    acc["proxy"] = game_proxies[p_idx]
                else:
                    acc["proxy"] = game_proxies[p_idx % len(game_proxies)]
            info_parts.append(f"{game_name}: {len(game_proxies)} прокси")
        else:
            for acc in game_accs:
                acc["proxy"] = None
            if game_name != "—":
                info_parts.append(f"{game_name}: без прокси")

    summary_detail = f" ({', '.join(info_parts)})" if info_parts else ""
    return f"Прокси (по папкам игр TOTAL_PROXY_MODE=False): {total_loaded_proxies} шт. суммарно{summary_detail}"


async def validate_twitch_token(
    token: str,
    proxy: Optional[str] = None,
    login: str = "",
) -> Tuple[bool, str, dict]:
    """
    Проверка токена через id.twitch.tv/oauth2/validate с ретраями (до 5 попыток) и ротацией прокси.
    Возвращает: (is_valid, reason, info_dict)
    """
    if not token:
        return False, "Токен отсутствует", {}

    pm = get_cli_checker_proxy_manager() if USE_PROXIES else None
    try:
        from boost_core.checker_network import checker_validate_token_with_retries
        is_val, reason, data, _ = await checker_validate_token_with_retries(
            token,
            proxy=proxy,
            login=login,
            proxy_mgr=pm,
            use_proxies=USE_PROXIES,
            max_retries=MAX_PROXY_RETRIES,
            timeout=REQUEST_TIMEOUT,
        )
        return is_val, reason, data
    except Exception as e:
        return False, f"Ошибка проверки токена: {e}", {}


async def fetch_account_inventory(
    token: str,
    proxy: Optional[str] = None,
    login: str = "",
) -> Tuple[bool, str, dict]:
    """
    Запрос инвентаря аккаунта через GQL API Twitch с ретраями (до 5 попыток) и ротацией прокси.
    Возвращает: (success, error_msg, inv_data)
    """
    pm = get_cli_checker_proxy_manager() if USE_PROXIES else None
    try:
        from boost_core.checker_network import checker_fetch_inventory_with_retries
        success, error_msg, inv_data, _ = await checker_fetch_inventory_with_retries(
            token,
            proxy=proxy,
            login=login,
            proxy_mgr=pm,
            use_proxies=USE_PROXIES,
            max_retries=MAX_PROXY_RETRIES,
            timeout=REQUEST_TIMEOUT,
        )
        return success, error_msg, inv_data
    except Exception as e:
        return False, str(e), {}



def normalize_game_name(name: str) -> str:
    """Удаляет пробелы и знаки препинания для нечеткого сопоставления названий игр."""
    import re
    return re.sub(r'[^a-zA-Z0-9а-яА-ЯёЁ]', '', name or "").lower()


def parse_drop_tokens(name: str):
    """Извлекает нормализованные слова, множитель x1/x2/x6 и время просмотра (6ч, 10ч)."""
    import re
    s = (name or "").lower().replace("×", "x").replace("-", " ")
    s = s.replace("temporary", "temp")

    hours = None
    m_hour = re.search(r"\(?(\d+)\s*(?:ч|h|hours|мин|m|min)\)?", s)
    if m_hour:
        hours = int(m_hour.group(1))
        s = s[:m_hour.start()] + s[m_hour.end():]

    mult = None
    m_mult = re.search(r"\bx\s*(\d+)\b", s)
    if m_mult:
        mult = int(m_mult.group(1))
        s = s[:m_mult.start()] + s[m_mult.end():]

    clean = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ]", " ", s)
    words = set(w for w in clean.split() if len(w) > 1 and not w.isdigit())
    return words, mult, hours


def match_drop_name(name1: str, name2: str, req_hours1: Optional[int] = None, req_hours2: Optional[int] = None) -> bool:
    """Проверяет соответствие между названием предмета из каталога и дропом/бенефитом из Twitch."""
    if not name1 or not name2:
        return False
    if name1.strip().lower() == name2.strip().lower():
        return True

    w1, m1, h1 = parse_drop_tokens(name1)
    w2, m2, h2 = parse_drop_tokens(name2)

    eff_h1 = h1 if h1 is not None else req_hours1
    eff_h2 = h2 if h2 is not None else req_hours2
    if eff_h1 is not None and eff_h2 is not None and eff_h1 != eff_h2:
        return False

    eff_m1 = m1 if m1 is not None else 1
    eff_m2 = m2 if m2 is not None else 1
    if eff_m1 != eff_m2:
        return False

    common = w1 & w2
    if not common:
        return False
    min_len = min(len(w1), len(w2))
    if min_len <= 2:
        return w1 == w2 or (len(common) == min_len)
    return len(common) >= min_len - 1 and len(common) >= 2


def load_game_catalog(game_name: str) -> dict:
    """Загрузить catalog.json для игры из games/<game_name>/catalog.json."""
    if not game_name:
        return {}
    games_dir = PROJECT_ROOT / GAMES_DIR
    if games_dir.exists():
        norm_req = normalize_game_name(game_name)
        for d in games_dir.iterdir():
            if d.is_dir() and normalize_game_name(d.name) == norm_req:
                cat_file = d / "catalog.json"
                if cat_file.exists():
                    try:
                        with open(cat_file, "r", encoding="utf-8") as f:
                            return json.load(f)
                    except Exception:
                        pass
    return {}


def evaluate_inventory_for_game(
    target_game: str,
    inv_data: dict,
    catalog: dict,
    state_drops_total: int = 0,
) -> dict:
    """
    Точный расчет и сверка полученных наград для игры.
    Каждая награда из каталога учитывается строго один раз:
      - claimed_drops: подтвержденные заклеймленные награды
      - pending_drops: выфармленные на 100%, но ожидающие привязки к игре
      - missing_drops: не начатые или недофармленные награды
    """
    campaigns = inv_data.get("campaigns") or []
    game_event_drops = inv_data.get("game_event_drops") or []
    all_cat_drops = catalog.get("all_drops") or []
    expected_total = catalog.get("total_drops") or len(all_cat_drops) or state_drops_total or 0

    norm_tg = normalize_game_name(target_game)

    # 1. Поиск кампании игры в прогрессе
    target_campaign = None
    for camp in campaigns:
        c_game = camp.get("game") or ""
        norm_cg = normalize_game_name(c_game)
        if norm_tg and (norm_tg in norm_cg or norm_cg in norm_tg):
            target_campaign = camp
            break
        elif not norm_tg and not target_game:
            target_campaign = camp
            break

    # 2. Декомпозиция timeBasedDrops активной кампании на индивидуальные предметы
    decomposed_campaign_drops = []
    if target_campaign:
        raw_drops = list(target_campaign.get("drops") or [])
        # ОБЯЗАТЕЛЬНО сортируем по required_minutes, так как Twitch API возвращает их в случайном порядке!
        raw_drops.sort(key=lambda d: d.get("required_minutes", 0))

        base_counts = {}
        for d in raw_drops:
            bn = d.get("name", "").strip()
            base_counts[bn] = base_counts.get(bn, 0) + 1

        for d in raw_drops:
            req_m = d.get("required_minutes", 0)
            cur_m = d.get("current_minutes", 0)
            is_claimed = bool(d.get("is_claimed"))
            is_pending = bool(d.get("is_pending_link"))
            raw_name = d.get("name", "").strip()
            benefit_names = d.get("benefit_names") or []
            parts = [p.strip() for p in raw_name.split("+") if p.strip()]

            if len(benefit_names) > 1 and len(parts) == len(benefit_names):
                sub_items = parts
            elif len(benefit_names) > 1:
                sub_items = benefit_names
            elif len(parts) > 1:
                sub_items = parts
            else:
                if base_counts.get(raw_name, 0) > 1:
                    time_lbl = f"{req_m // 60} ч" if (req_m >= 60 and req_m % 60 == 0) else (f"{req_m} мин" if req_m > 0 else "")
                    disp = f"{raw_name} ({time_lbl})" if time_lbl else raw_name
                else:
                    disp = raw_name
                sub_items = [disp]

            req_h = (req_m // 60) if (req_m >= 60 and req_m % 60 == 0) else None

            for sub_name in sub_items:
                decomposed_campaign_drops.append({
                    "name": sub_name,
                    "raw_name": raw_name,
                    "benefit_names": benefit_names,
                    "required_minutes": req_m,
                    "required_hours": req_h,
                    "current_minutes": cur_m,
                    "is_claimed": is_claimed,
                    "is_pending_link": is_pending,
                })

    # 3. Список полученных дропов из game_event_drops (инвентарь "Получено")
    claimed_event_drop_names = []
    for ged in game_event_drops:
        g_name = ged.get("game") or ""
        d_name = (ged.get("name") or "").strip()
        if not d_name:
            continue
        norm_ged_g = normalize_game_name(g_name)
        if not norm_ged_g or not norm_tg or norm_tg in norm_ged_g or norm_ged_g in norm_tg:
            claimed_event_drop_names.append(d_name)

    # 4. Сопоставление с каталогом
    claimed_set = []
    pending_set = []
    missing_set = []

    if all_cat_drops:
        used_camp_indices = set()
        used_event_indices = set()

        for cat_d in all_cat_drops:
            _, _, cat_h = parse_drop_tokens(cat_d)
            matched_idx = None

            # Приоритет 1: Сопоставление по точному имени (с учетом часов)
            for idx, c_drop in enumerate(decomposed_campaign_drops):
                if idx in used_camp_indices:
                    continue
                if match_drop_name(cat_d, c_drop["name"], req_hours1=cat_h, req_hours2=c_drop.get("required_hours")):
                    matched_idx = idx
                    break

            # Приоритет 2: Сопоставление по raw_name или benefits (с обязательной проверкой часов)
            if matched_idx is None:
                for idx, c_drop in enumerate(decomposed_campaign_drops):
                    if idx in used_camp_indices:
                        continue
                    c_h = c_drop.get("required_hours")
                    if (match_drop_name(cat_d, c_drop["raw_name"], req_hours1=cat_h, req_hours2=c_h) or 
                        any(match_drop_name(cat_d, b, req_hours1=cat_h, req_hours2=c_h) for b in c_drop["benefit_names"])):
                        matched_idx = idx
                        break

            if matched_idx is not None:
                used_camp_indices.add(matched_idx)
                c_item = decomposed_campaign_drops[matched_idx]
                if c_item["is_claimed"]:
                    claimed_set.append(cat_d)
                elif c_item["is_pending_link"]:
                    pending_set.append(cat_d)
                else:
                    missing_set.append(cat_d)
            else:
                # Если в активной кампании не найден (например, кампания не в прогрессе), проверяем game_event_drops
                matched_event = False
                for e_idx, e_name in enumerate(claimed_event_drop_names):
                    if e_idx in used_event_indices:
                        continue
                    if match_drop_name(cat_d, e_name, req_hours1=cat_h):
                        used_event_indices.add(e_idx)
                        claimed_set.append(cat_d)
                        matched_event = True
                        break
                if not matched_event:
                    missing_set.append(cat_d)

    else:
        # Каталога нет - используем декомпозированные дропы кампании
        for c_drop in decomposed_campaign_drops:
            if c_drop["is_claimed"]:
                claimed_set.append(c_drop["name"])
            elif c_drop["is_pending_link"]:
                pending_set.append(c_drop["name"])
            else:
                missing_set.append(c_drop["name"])

        # Если кампании вообще не было в прогрессе, но есть game_event_drops:
        if not decomposed_campaign_drops and claimed_event_drop_names:
            claimed_set = list(claimed_event_drop_names)

        expected_total = len(claimed_set) + len(pending_set) + len(missing_set) or state_drops_total or 0

    total_valid = len(claimed_set) + len(pending_set)

    return {
        "claimed_count": len(claimed_set),
        "pending_count": len(pending_set),
        "total_valid": total_valid,
        "expected_total": expected_total,
        "claimed_drops": claimed_set,
        "pending_drops": pending_set,
        "missing_drops": missing_set,
    }


# ══════════════════════════════════════════════════════════════════════════════
# РЕЖИМ 1: ПРОВЕРКА ЧЕРЕЗ state.json СО СВЕРКОЙ НАГРАД
# ══════════════════════════════════════════════════════════════════════════════

async def check_single_state_account(
    login: str,
    state_item: dict,
    acc_map: Dict[str, dict],
    sem: asyncio.Semaphore,
) -> dict:
    """Проверить один аккаунт из state.json со сверкой drops_claimed."""
    async with sem:
        target_game = state_item.get("target_game", "Rust")
        state_claimed = state_item.get("drops_claimed", [])
        state_total = state_item.get("drops_total", 0)

        acc_info = acc_map.get(login.lower())
        if not acc_info or not acc_info.get("token"):
            return {
                "login": login,
                "game": target_game,
                "status_code": "NOT_FOUND",
                "status_label": "[bold red][НЕВАЛИД][/bold red]",
                "reason": "Аккаунт или токен не найден в accounts.txt",
                "state_count": len(state_claimed),
                "state_total": state_total,
                "api_count": 0,
                "missing_in_api": set(state_claimed),
                "extra_in_api": set(),
                "claimed_count": 0,
                "pending_count": 0,
            }

        token = acc_info["token"]
        proxy = acc_info.get("proxy")

        # 1. Проверка валидности и бана
        is_valid, valid_desc, val_data = await validate_twitch_token(token, proxy=proxy, login=login)
        if not is_valid:
            return {
                "login": login,
                "game": target_game,
                "status_code": "BANNED_OR_INVALID",
                "status_label": "[bold red][НЕВАЛИД][/bold red]",
                "reason": valid_desc,
                "state_count": len(state_claimed),
                "state_total": state_total,
                "api_count": 0,
                "missing_in_api": set(state_claimed),
                "extra_in_api": set(),
                "claimed_count": 0,
                "pending_count": 0,
            }

        # 2. Проверка инвентаря
        inv_ok, inv_err, inv_data = await fetch_account_inventory(token, proxy=proxy, login=login)
        if not inv_ok:
            return {
                "login": login,
                "game": target_game,
                "status_code": "INV_ERROR",
                "status_label": "[bold red][ОШИБКА][/bold red]",
                "reason": inv_err,
                "state_count": len(state_claimed),
                "state_total": state_total,
                "api_count": 0,
                "missing_in_api": set(state_claimed),
                "extra_in_api": set(),
                "claimed_count": 0,
                "pending_count": 0,
            }

        # 3. Сверка заявленных drops_claimed с фактически полученными в API
        cat = load_game_catalog(target_game)
        if not cat and state_claimed:
            cat = {"game_name": target_game, "all_drops": state_claimed, "total_drops": len(state_claimed)}

        ev = evaluate_inventory_for_game(target_game, inv_data, cat, state_drops_total=state_total)

        total_valid = ev["total_valid"]
        expected_total = ev["expected_total"]
        claimed_count = ev["claimed_count"]
        pending_count = ev["pending_count"]
        missing_drops = ev["missing_drops"]

        if expected_total > 0 and total_valid >= expected_total:
            status_code = "VALID"
            if pending_count > 0:
                status_label = f"[bold green][ВАЛИД ({claimed_count} инв. + {pending_count} прив.)][/bold green]"
                reason = f"Все {total_valid}/{expected_total} наград подтверждены ({claimed_count} заклеймлены + {pending_count} ждут привязки)"
            else:
                status_label = "[bold green][ВАЛИД][/bold green]"
                reason = f"Все {total_valid}/{expected_total} наград заклеймлены и подтверждены в инвентаре API"
        else:
            status_code = "MISMATCH"
            status_label = "[bold red][РАСХОЖДЕНИЕ][/bold red]"
            reason = f"Не хватает в инвентаре: {len(missing_drops)} из {expected_total} наград"

        return {
            "login": login,
            "game": target_game,
            "status_code": status_code,
            "status_label": status_label,
            "reason": reason,
            "state_count": len(state_claimed),
            "state_total": state_total,
            "api_count": total_valid,
            "missing_in_api": set(missing_drops),
            "extra_in_api": set(),
            "claimed_count": claimed_count,
            "pending_count": pending_count,
        }


async def run_state_checker(only_completed: bool):
    """Выполнение проверки по state.json с поддержкой нескольких игр."""
    game_label, target_dirs = select_game_sources(STATE_FILE)
    if not target_dirs:
        console.print(f"[bold red]Ошибка:[/bold red] Файлы {STATE_FILE} не найдены ни в папках {GAMES_DIR}/, ни в корне!")
        return

    # Загружаем state.json из всех выбранных папок
    combined_state = {}
    for g_dir in target_dirs:
        g_name = g_dir.name if g_dir != PROJECT_ROOT else ""
        s_path = g_dir / STATE_FILE
        try:
            with open(s_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                for login, item in data.items():
                    if g_name and ("target_game" not in item or not item.get("target_game")):
                        item["target_game"] = g_name
                    combined_state[login] = item
        except Exception as e:
            console.print(f"[yellow]Ошибка чтения {s_path}: {e}[/yellow]")

    if not combined_state:
        console.print(f"[yellow]Файлы {STATE_FILE} пусты.[/yellow]")
        return

    # Фильтрация аккаунтов
    if only_completed:
        filtered_state = {}
        for login, item in combined_state.items():
            claimed = item.get("drops_claimed", [])
            total = item.get("drops_total", 0)
            is_comp = item.get("is_complete", False) or (len(claimed) >= total and total > 0)
            if is_comp:
                filtered_state[login] = item
        filter_title = "Только аккаунты с ПОЛНЫМ комплектом наград (100% завершённые)"
    else:
        filtered_state = combined_state
        filter_title = "Все аккаунты без ограничения по количеству (сверка имеющихся в drops_claimed)"

    if not filtered_state:
        console.print("[yellow]Нет аккаунтов, удовлетворяющих выбранному условию.[/yellow]")
        return

    # Загрузка базы аккаунтов (ищем в accounts.txt и в ready_for_sale.txt)
    accounts = load_accounts_list(target_dirs, filename=ACCOUNTS_FILE)
    ready_accounts = load_accounts_list(target_dirs, filename=READY_FILE)
    all_accs = accounts + ready_accounts
    proxy_info = assign_proxies_to_accounts(all_accs)
    acc_map = {acc["login"].lower(): acc for acc in all_accs}
    console.print(
        Panel(
            f"[bold cyan]Режим проверки: state.json — {game_label}[/bold cyan]\n"
            f"[white]{filter_title}[/white]\n"
            f"[dim]Аккаунтов к проверке: {len(filtered_state)} | {proxy_info}[/dim]",
            border_style="cyan",
            expand=False,
        )
    )

    sem = asyncio.Semaphore(MAX_CONCURRENT_CHECKS)
    with console.status("[bold green]Проверка аккаунтов и сверка дропов с серверами Twitch...[/bold green]", spinner="dots"):
        tasks = [
            check_single_state_account(login, item, acc_map, sem)
            for login, item in filtered_state.items()
        ]
        results = await asyncio.gather(*tasks)

    # Отрисовка таблицы
    table = Table(
        title=f"[bold yellow]Результаты проверки аккаунтов (state.json) — {game_label}[/bold yellow]",
        box=box.ROUNDED,
        header_style="bold cyan",
        show_lines=False,
    )

    table.add_column("№", justify="center", style="cyan", width=5)
    table.add_column("Игра", justify="left", style="magenta", min_width=12)
    table.add_column("Аккаунт", justify="left", style="bold white", min_width=18)
    table.add_column("Статус", justify="center", min_width=16)
    table.add_column("В state.json", justify="center", style="white", min_width=14)
    table.add_column("В инвентаре API", justify="center", style="bold green", min_width=16)
    table.add_column("Детали проверки", justify="left", min_width=32)

    valid_count = 0
    discrepancies = []

    for idx, res in enumerate(results, start=1):
        login = res["login"]
        game = res.get("game", "—")
        status_label = res["status_label"]
        reason = res["reason"]
        state_count = res["state_count"]
        api_count = res["api_count"]
        status_code = res["status_code"]
        missing = res["missing_in_api"]
        extra = res["extra_in_api"]

        if status_code == "VALID":
            valid_count += 1
            if extra:
                details_str = f"[green]{reason}[/green] [dim](+{len(extra)} доп.)[/dim]"
            else:
                details_str = f"[green]{reason}[/green]"
        else:
            details_str = f"[red]{reason}[/red]"
            if missing:
                discrepancies.append((login, missing, extra))

        if res.get("pending_count", 0) > 0 and res["status_code"] in ("VALID", "MISMATCH"):
            api_disp = f"{api_count}/{state_count} ({res.get('claimed_count', 0)} инв. + {res.get('pending_count', 0)} прив.)"
        else:
            api_disp = f"{api_count} наград" if res["status_code"] in ("VALID", "MISMATCH") else "[dim]—[/dim]"

        table.add_row(
            str(idx),
            game,
            login,
            status_label,
            f"{state_count} наград",
            api_disp,
            details_str,
        )

    console.print()
    console.print(table)

    # Детальный отчет по расхождениям
    if discrepancies:
        console.print("\n[bold red]Список недостающих предметов:[/bold red]")
        for login, missing, extra in discrepancies:
            console.print(f"  [bold red]Аккаунт {login}:[/bold red]")
            console.print(f"    [red]НЕ найдены в инвентаре Twitch API ({len(missing)}):[/red] {', '.join(sorted(missing))}")
            if extra:
                console.print(f"    [dim cyan]Дополнительно в API ({len(extra)}):[/dim cyan] {', '.join(sorted(extra))}")

    console.print(
        f"\n[bold green]✔ Проверка завершена:[/bold green] "
        f"Валидных и подтвержденных: [bold white]{valid_count}/{len(results)}[/bold white]"
    )


# ══════════════════════════════════════════════════════════════════════════════
# РЕЖИМ 2: ПРОВЕРКА accounts.txt НА БАН / ВАЛИДНОСТЬ
# ══════════════════════════════════════════════════════════════════════════════

async def check_single_txt_account(acc: dict, sem: asyncio.Semaphore) -> dict:
    """Проверить один аккаунт из txt на бан/валид."""
    async with sem:
        login = acc.get("login", "")
        token = acc.get("token", "")
        email = acc.get("email", "")
        proxy = acc.get("proxy")
        game = acc.get("game", "—")

        is_valid, reason, val_data = await validate_twitch_token(token, proxy=proxy, login=login)
        user_id = val_data.get("user_id", "") or acc.get("user_id", "")

        if is_valid:
            status_label = "[bold green][ВАЛИД][/bold green]"
            status_desc = "[green]Токен активен, блокировок нет[/green]"
        else:
            status_label = "[bold red][НЕВАЛИД][/bold red]"
            status_desc = f"[red]{reason}[/red]"

        return {
            "login": login,
            "email": email,
            "user_id": user_id,
            "game": game,
            "is_valid": is_valid,
            "status_label": status_label,
            "status_desc": status_desc,
        }


async def run_accounts_txt_checker(filename: str = ACCOUNTS_FILE):
    """Выполнение быстрой проверки аккаунтов на бан и валидность (accounts.txt или ready_for_sale.txt)."""
    game_label, target_dirs = select_game_sources(filename)
    if not target_dirs:
        console.print(f"[bold red]Ошибка:[/bold red] Файл {filename} не найден ни в одной папке {GAMES_DIR}/, ни в корне!")
        return

    accounts = load_accounts_list(target_dirs, filename=filename)
    if not accounts:
        console.print(f"[bold red]Ошибка:[/bold red] Не найдено аккаунтов в {filename} ({game_label})!")
        return

    proxy_info = assign_proxies_to_accounts(accounts)
    console.print(
        Panel(
            f"[bold cyan]Режим проверки: {filename}[/bold cyan]\n"
            f"[white]Игры: [bold yellow]{game_label}[/bold yellow] | Быстрая проверка аккаунтов на бан и валидность токена[/white]\n"
            f"[dim]Аккаунтов к проверке: {len(accounts)} | {proxy_info}[/dim]",
            border_style="cyan",
            expand=False,
        )
    )

    sem = asyncio.Semaphore(MAX_CONCURRENT_CHECKS)
    with console.status("[bold green]Проверка токенов через Twitch OAuth...[/bold green]", spinner="dots"):
        tasks = [check_single_txt_account(acc, sem) for acc in accounts]
        results = await asyncio.gather(*tasks)

    table = Table(
        title=f"[bold yellow]Результаты проверки аккаунтов ({filename}) — {game_label}[/bold yellow]",
        box=box.ROUNDED,
        header_style="bold cyan",
        show_lines=False,
    )

    table.add_column("№", justify="center", style="cyan", width=5)
    table.add_column("Игра", justify="left", style="magenta", min_width=12)
    table.add_column("Аккаунт", justify="left", style="bold white", min_width=18)
    table.add_column("Результат", justify="center", min_width=14)
    table.add_column("Статус / Причина", justify="left", min_width=32)
    table.add_column("User ID", justify="center", style="dim", min_width=14)
    table.add_column("Email", justify="left", style="white", min_width=24)

    valid_count = 0
    for idx, res in enumerate(results, start=1):
        if res["is_valid"]:
            valid_count += 1
        table.add_row(
            str(idx),
            res["game"],
            res["login"],
            res["status_label"],
            res["status_desc"],
            str(res["user_id"]) if res["user_id"] else "—",
            res["email"] or "—",
        )

    console.print()
    console.print(table)
    console.print(
        f"\n[bold green]✔ Проверка завершена:[/bold green] "
        f"Валидных: [bold white]{valid_count}/{len(results)}[/bold white]"
    )


async def check_single_ready_account(
    acc: dict,
    combined_state: Dict[str, dict],
    game_campaign_drops: Dict[str, Set[str]],
    sem: asyncio.Semaphore,
) -> dict:
    """
    Проверка готового к продаже аккаунта со сверкой наград в API:
    1. Валидация OAuth-токена (бан / активность)
    2. Запрос инвентаря наград из Twitch GQL API
    3. Сверка наград:
       - Если есть запись в state.json: сверяем с drops_claimed этой записи
       - Если нет индивидуальной записи: сверяем с эталоном кампании этой игры (из других аккаунтов state.json)
       - Если эталона нет: проверяем наличие наград (> 0) в API
    """
    async with sem:
        login = acc.get("login", "")
        token = acc.get("token", "")
        proxy = acc.get("proxy")
        game = acc.get("game", "—")
        email = acc.get("email", "")

        # 1. Проверка токена
        is_valid, valid_desc, val_data = await validate_twitch_token(token, proxy=proxy, login=login)
        if not is_valid:
            return {
                "account": acc,
                "login": login,
                "game": game,
                "status_code": "INVALID_TOKEN",
                "status_label": "[bold red][НЕВАЛИД][/bold red]",
                "reason": valid_desc,
                "expected_count": 0,
                "api_count": 0,
                "missing_in_api": set(),
                "extra_in_api": set(),
            }

        # 2. Запрос инвентаря наград
        inv_ok, inv_err, inv_data = await fetch_account_inventory(token, proxy=proxy, login=login)
        if not inv_ok:
            return {
                "account": acc,
                "login": login,
                "game": game,
                "status_code": "INV_ERROR",
                "status_label": "[bold red][ОШИБКА][/bold red]",
                "reason": inv_err,
                "expected_count": 0,
                "api_count": 0,
                "claimed_count": 0,
                "pending_count": 0,
                "missing_in_api": set(),
                "extra_in_api": set(),
            }

        # 3. Определение ожидаемых наград
        state_item = combined_state.get(login.lower(), {})
        state_claimed = state_item.get("drops_claimed", [])

        if state_claimed:
            expected_set = set(state_claimed)
            target_game = state_item.get("target_game") or game
        elif game in game_campaign_drops and game_campaign_drops[game]:
            expected_set = set(game_campaign_drops[game])
            target_game = game
        else:
            expected_set = set()
            target_game = game

        cat = load_game_catalog(target_game)
        if not cat and expected_set:
            cat = {"game_name": target_game, "all_drops": list(expected_set), "total_drops": len(expected_set)}

        ev = evaluate_inventory_for_game(target_game, inv_data, cat, state_drops_total=len(expected_set))

        total_valid = ev["total_valid"]
        expected_total = ev["expected_total"]
        claimed_count = ev["claimed_count"]
        pending_count = ev["pending_count"]
        missing_drops = ev["missing_drops"]

        # 4. Сверка наград
        if expected_total > 0 and total_valid >= expected_total:
            status_code = "VALID"
            if pending_count > 0:
                status_label = f"[bold green][ВАЛИД ({claimed_count} инв. + {pending_count} прив.)][/bold green]"
                reason = f"Все {total_valid}/{expected_total} наград подтверждены ({claimed_count} заклеймлены + {pending_count} ждут привязки)"
            else:
                status_code = "VALID"
                status_label = "[bold green][ГОТОВ К ПРОДАЖЕ][/bold green]"
                reason = f"Все {total_valid}/{expected_total} наград подтверждены в API"
        elif total_valid > 0 and expected_total > 0:
            status_code = "MISMATCH"
            status_label = "[bold red][РАСХОЖДЕНИЕ][/bold red]"
            reason = f"Не хватает в инвентаре: {len(missing_drops)} из {expected_total} наград"
        elif total_valid > 0 and expected_total == 0:
            status_code = "VALID"
            status_label = "[bold green][НАГРАДЫ ЕСТЬ][/bold green]"
            reason = f"В инвентаре API подтверждено {total_valid} наград"
        else:
            status_code = "EMPTY"
            status_label = "[bold red][НЕТ НАГРАД][/bold red]"
            reason = "В инвентаре Twitch API 0 наград! Не готов к продаже"

        return {
            "account": acc,
            "login": login,
            "game": target_game,
            "status_code": status_code,
            "status_label": status_label,
            "reason": reason,
            "expected_count": expected_total,
            "api_count": total_valid,
            "claimed_count": claimed_count,
            "pending_count": pending_count,
            "missing_in_api": set(missing_drops),
            "extra_in_api": set(),
        }


async def run_ready_for_sale_checker():
    """Проверка готовых к продаже аккаунтов из ready_for_sale.txt со сверкой наград в API."""
    game_label, target_dirs = select_game_sources(READY_FILE)
    if not target_dirs:
        console.print(f"[bold red]Ошибка:[/bold red] Файл {READY_FILE} не найден ни в одной папке {GAMES_DIR}/, ни в корне!")
        return

    ready_accounts = load_accounts_list(target_dirs, filename=READY_FILE)
    if not ready_accounts:
        console.print(f"[bold red]Ошибка:[/bold red] В {READY_FILE} ({game_label}) нет аккаунтов!")
        return

    # Загружаем state.json для сопоставления ожидаемых наград
    combined_state = {}
    game_campaign_drops = {}
    for g_dir in target_dirs:
        g_name = g_dir.name if g_dir != PROJECT_ROOT else ""
        s_path = g_dir / STATE_FILE
        if s_path.exists():
            try:
                with open(s_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    all_game_drops = set()
                    for login, item in data.items():
                        if g_name and ("target_game" not in item or not item.get("target_game")):
                            item["target_game"] = g_name
                        combined_state[login.lower()] = item
                        for drop_name in item.get("drops_claimed", []):
                            all_game_drops.add(drop_name)
                    if all_game_drops:
                        game_campaign_drops[g_name] = all_game_drops
            except Exception:
                pass

    # Привязываем прокси
    proxy_info = assign_proxies_to_accounts(ready_accounts)
    console.print(
        Panel(
            f"[bold cyan]Предпродажная проверка: {READY_FILE} — {game_label}[/bold cyan]\n"
            f"[white]Проверка валидности токенов, банов и сверка наград в инвентаре Twitch API[/white]\n"
            f"[dim]Аккаунтов к проверке: {len(ready_accounts)} | {proxy_info}[/dim]",
            border_style="cyan",
            expand=False,
        )
    )

    sem = asyncio.Semaphore(MAX_CONCURRENT_CHECKS)
    with console.status("[bold green]Проверка аккаунтов и сверка наград в Twitch API...[/bold green]", spinner="dots"):
        tasks = [
            check_single_ready_account(acc, combined_state, game_campaign_drops, sem)
            for acc in ready_accounts
        ]
        results = await asyncio.gather(*tasks)

    # Отрисовка таблицы
    table = Table(
        title=f"[bold yellow]Результаты предпродажной проверки ({READY_FILE}) — {game_label}[/bold yellow]",
        box=box.ROUNDED,
        header_style="bold cyan",
        show_lines=False,
    )

    table.add_column("№", justify="center", style="cyan", width=5)
    table.add_column("Игра", justify="left", style="magenta", min_width=12)
    table.add_column("Аккаунт", justify="left", style="bold white", min_width=18)
    table.add_column("Статус", justify="center", min_width=18)
    table.add_column("Ожидалось", justify="center", style="white", min_width=14)
    table.add_column("В инвентаре API", justify="center", style="bold green", min_width=16)
    table.add_column("Детали проверки", justify="left", min_width=32)

    valid_count = 0
    mismatch_count = 0
    invalid_count = 0
    discrepancies = []
    verified_accounts = []

    for idx, res in enumerate(results, start=1):
        login = res["login"]
        game = res.get("game", "—")
        status_label = res["status_label"]
        reason = res["reason"]
        expected_count = res["expected_count"]
        api_count = res["api_count"]
        status_code = res["status_code"]
        missing = res["missing_in_api"]
        extra = res["extra_in_api"]

        if status_code == "VALID":
            valid_count += 1
            verified_accounts.append(res["account"])
            if extra:
                details_str = f"[green]{reason}[/green] [dim](+{len(extra)} доп.)[/dim]"
            else:
                details_str = f"[green]{reason}[/green]"
        elif status_code == "MISMATCH":
            mismatch_count += 1
            details_str = f"[red]{reason}[/red]"
            if missing:
                discrepancies.append((login, missing, extra))
        else:
            invalid_count += 1
            details_str = f"[red]{reason}[/red]"

        expected_disp = f"{expected_count} наград" if expected_count > 0 else "[dim]—[/dim]"
        if res.get("pending_count", 0) > 0 and res["status_code"] in ("VALID", "MISMATCH"):
            api_disp = f"{api_count}/{expected_count} ({res.get('claimed_count', 0)} инв. + {res.get('pending_count', 0)} прив.)"
        else:
            api_disp = f"{api_count} наград" if res["status_code"] in ("VALID", "MISMATCH") else "[dim]—[/dim]"


        table.add_row(
            str(idx),
            game,
            login,
            status_label,
            expected_disp,
            api_disp,
            details_str,
        )

    console.print()
    console.print(table)

    # Детальный отчет по расхождениям
    if discrepancies:
        console.print("\n[bold red]Список недостающих предметов:[/bold red]")
        for login, missing, extra in discrepancies:
            console.print(f"  [bold red]Аккаунт {login}:[/bold red]")
            console.print(f"    [red]НЕ найдены в инвентаре Twitch API ({len(missing)}):[/red] {', '.join(sorted(missing))}")
            if extra:
                console.print(f"    [dim cyan]Дополнительно в API ({len(extra)}):[/dim cyan] {', '.join(sorted(extra))}")

    console.print(
        f"\n[bold green]✔ Предпродажная проверка завершена:[/bold green] "
        f"Готовы к продаже (награды подтверждены): [bold white]{valid_count}/{len(results)}[/bold white] | "
        f"Расхождений по наградам: [bold yellow]{mismatch_count}[/bold yellow] | "
        f"Невалид / бан / ошибки: [bold red]{invalid_count}[/bold red]"
    )

    if verified_accounts and len(verified_accounts) < len(results):
        try:
            save_choice = input("\nСохранить только подтверждённые валидные аккаунты в файл ready_for_sale_verified.txt? [y/N]: ").strip().lower()
            if save_choice in ("y", "yes", "д", "да", "1"):
                by_dir = {}
                for acc in verified_accounts:
                    src_path = Path(acc.get("source_file", ""))
                    parent = src_path.parent if src_path.exists() else PROJECT_ROOT
                    by_dir.setdefault(parent, []).append(acc)

                for p_dir, accs in by_dir.items():
                    out_path = p_dir / "ready_for_sale_verified.txt"
                    try:
                        with open(out_path, "w", encoding="utf-8") as f:
                            for acc in accs:
                                line = acc.get("raw_line")
                                if not line:
                                    line = f"{acc['email']}:{acc['login']}:{acc['password']}:{acc['token']}"
                                    if acc.get("user_id"):
                                        line += f":{acc['user_id']}"
                                f.write(line + "\n")
                        console.print(f"[bold green]✔ Сохранено {len(accs)} проверенных аккаунтов в {out_path}[/bold green]")
                    except Exception as e:
                        console.print(f"[bold red]Ошибка сохранения {out_path}: {e}[/bold red]")
        except (KeyboardInterrupt, EOFError):
            pass


async def main_async():
    console.print(
        Panel(
            "[bold cyan]TWITCH ACCOUNT CHECKER & INVENTORY VERIFIER[/bold cyan]\n"
            "[dim]Проверка валидности аккаунтов, банов и сверка полученных наград[/dim]",
            border_style="cyan",
            expand=False,
        )
    )

    console.print("[bold yellow]Выберите режим проверки:[/bold yellow]")
    console.print("  [bold cyan]1[/bold cyan] — [white]state.json[/white]         (проверка аккаунтов со сверкой наград drops_claimed)")
    console.print("  [bold cyan]2[/bold cyan] — [white]accounts.txt[/white]       (быстрая проверка аккаунтов на бан и валидность)")
    console.print("  [bold cyan]3[/bold cyan] — [white]ready_for_sale.txt[/white] (предпродажная проверка: бан + сверка наград в Twitch API)")

    choice = input("\nВведите номер режима [1/2/3] (по умолчанию 1): ").strip()

    if choice == "2":
        console.print()
        await run_accounts_txt_checker(filename=ACCOUNTS_FILE)
    elif choice == "3":
        console.print()
        await run_ready_for_sale_checker()
    else:
        console.print()
        console.print("[bold yellow]Какие аккаунты из state.json проверять?[/bold yellow]")
        console.print("  [bold cyan]1[/bold cyan] — [white]Только у кого получены ВСЕ награды[/white] (100% завершенные)")
        console.print("  [bold cyan]2[/bold cyan] — [white]Все аккаунты без требования к числу наград[/white] (проверяет все имеющиеся в drops_claimed)")
        sub_choice = input("\nВведите вариант [1/2] (по умолчанию 2): ").strip()
        console.print()
        only_comp = (sub_choice == "1")
        await run_state_checker(only_completed=only_comp)


def main():
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        console.print("\n[yellow]Прервано пользователем.[/yellow]")
    except Exception as e:
        console.print(f"\n[bold red]Непредвиденная ошибка:[/bold red] {e}")
    finally:
        try:
            input("\nНажмите Enter, чтобы закрыть окно...")
        except (KeyboardInterrupt, EOFError):
            pass


if __name__ == "__main__":
    main()
