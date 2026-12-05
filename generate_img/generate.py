"""
Генератор продающего превью для FunPay / маркетплейсов.
Создает горизонтальное изображение 1280x720 с полученными Twitch Drops.
Полностью адаптирован под мульти-игровую структуру папок (games/<GameName>/).

Использование:
    python generate_img/generate.py
    python generate_img/generate.py "Rust"
"""
import os
import sys
import json
import shutil
import asyncio
import hashlib
import random
import re
import tempfile
from io import BytesIO
from pathlib import Path
from typing import Optional

# UTF-8 консоль для Windows (убирает кракозябры в терминале)
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import httpx
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageFilter, ImageOps

# Добавляем корень проекта в путь
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

try:
    from config import TARGET_GAME, GAMES_DIR
except ImportError:
    TARGET_GAME = ""
    GAMES_DIR = "games"

SETTINGS_FILE = Path(__file__).resolve().parent / "settings.json"
CANVAS_WIDTH = 1280
CANVAS_HEIGHT = 720
CACHE_DIR = Path(__file__).resolve().parent / "cache"
OUTPUT_DIR = Path(__file__).resolve().parent
GENERATOR_STYLE_DEFAULTS = {
    "card_theme": "matte_carbon",
    "background_mode": "auto",
    "show_campaign_name": True,
    "show_watch_time": True,
    "show_reward_count": True,
    "show_reward_check": True,
    "seasonal_effect": "none",
}
SEASONAL_EFFECTS = ("none", "winter", "spring", "summer", "autumn")
MAX_BACKGROUND_BYTES = 12 * 1024 * 1024
MAX_BACKGROUND_PIXELS = 24_000_000


def load_settings() -> dict:
    """Загрузить настройки из generate_img/settings.json."""
    defaults = {
        "game": TARGET_GAME or "Rust",
        "drop_name": "",
        "test_mode": True,
        "use_catalog": False,
        **GENERATOR_STYLE_DEFAULTS,
    }
    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {**defaults, **data}
        except Exception as e:
            print(f"[!] Ошибка чтения {SETTINGS_FILE}: {e}")
    return defaults


def discover_games() -> dict[str, Path]:
    """Найти все папки игр в games/."""
    games = {}
    games_path = BASE_DIR / GAMES_DIR
    if games_path.exists() and games_path.is_dir():
        for d in sorted(games_path.iterdir(), key=lambda p: p.name.lower()):
            if d.is_dir() and not d.name.startswith((".", "_")):
                games[d.name] = d
    return games


def sanitize_folder_name(name: str) -> str:
    """Очистить имя игры от недопустимых символов для безопасного создания папки (Windows / Linux)."""
    import re
    cleaned = re.sub(r'[:/\\*?"<>|]', ' - ', name)
    cleaned = re.sub(r'\s*-\s*-\s*', ' - ', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip('. ')
    return cleaned or "Game"


def resolve_game(cli_game: str, settings_game: str) -> tuple[str, Path]:
    """
    Определить целевую игру и путь к её папке:
    1. Аргумент командной строки (например python generate_img/generate.py Rust)
    2. settings.json ('game')
    3. Автовыбор (если в games/ ровно одна игра)
    4. Интерактивный выбор в терминале (если доступен stdin и несколько игр)
    5. Fallback на TARGET_GAME или 'Rust'
    """
    all_games = discover_games()

    # 1. Аргумент командной строки
    if cli_game:
        safe_cli = sanitize_folder_name(cli_game)
        for g_name, g_path in all_games.items():
            if g_name.lower() in (cli_game.lower(), safe_cli.lower()):
                return g_name, g_path
        return cli_game, BASE_DIR / GAMES_DIR / safe_cli

    # 2. Из settings.json
    if settings_game and settings_game.lower() not in ("auto", ""):
        for g_name, g_path in all_games.items():
            if g_name.lower() == settings_game.lower():
                return g_name, g_path
        return settings_game, BASE_DIR / GAMES_DIR / settings_game

    # 3. Если найдена ровно 1 игра в папке games/
    if len(all_games) == 1:
        g_name, g_path = next(iter(all_games.items()))
        return g_name, g_path

    # 4. Если игр несколько и запуск интерактивный
    if len(all_games) > 1 and sys.stdin.isatty():
        print("\n[?] Найдено несколько игр в папке games/:")
        game_list = list(all_games.keys())
        for idx, g in enumerate(game_list, 1):
            print(f"  [{idx}] {g}")
        try:
            choice = input(f"\nВыберите игру [1-{len(game_list)}] (по умолчанию 1): ").strip()
            if choice.isdigit() and 1 <= int(choice) <= len(game_list):
                chosen = game_list[int(choice) - 1]
                return chosen, all_games[chosen]
        except Exception:
            pass
        chosen = game_list[0]
        return chosen, all_games[chosen]

    # 5. Fallback
    def_name = TARGET_GAME or "Rust"
    return def_name, BASE_DIR / GAMES_DIR / def_name


def get_system_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """Загрузить системный шрифт Windows или дефолтный."""
    font_dir = Path(os.environ.get("WINDIR", "C:\\Windows")) / "Fonts"
    font_names = ["segoeuib.ttf", "arialbd.ttf"] if bold else ["segoeui.ttf", "arial.ttf"]
    bundled_font = "GoogleSans-Bold.ttf" if bold else "GoogleSans-Regular.ttf"
    paths = [*(font_dir / name for name in font_names), BASE_DIR / "boost_core" / "web" / "fonts" / bundled_font]
    for path in paths:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size)
            except Exception:
                pass
    return ImageFont.load_default()


def wrap_text_to_lines(text: str, font: ImageFont.FreeTypeFont, max_width: int, max_lines: int = 2) -> list[str]:
    """Разбить текст на 1 или 2 строки с центрированием и контролем ширины."""
    bbox = font.getbbox(text)
    if (bbox[2] - bbox[0]) <= max_width:
        return [text]

    words = text.split()
    if len(words) <= 1:
        cur = text
        while font.getbbox(cur + "..")[2] - font.getbbox(cur + "..")[0] > max_width and len(cur) > 3:
            cur = cur[:-1]
        return [cur + (".." if cur != text else "")]

    lines = []
    current_line = []
    for word in words:
        test_line = " ".join(current_line + [word])
        w = font.getbbox(test_line)[2] - font.getbbox(test_line)[0]
        if w <= max_width:
            current_line.append(word)
        else:
            if current_line:
                lines.append(" ".join(current_line))
                current_line = [word]
            else:
                lines.append(word)
                current_line = []
            if len(lines) == max_lines - 1:
                break

    if current_line and len(lines) < max_lines:
        lines.append(" ".join(current_line))
    elif current_line and len(lines) >= max_lines:
        last_line = lines[-1] + " " + " ".join(current_line)
        while font.getbbox(last_line + "..")[2] - font.getbbox(last_line + "..")[0] > max_width and len(last_line) > 3:
            last_line = last_line[:-1]
        lines[-1] = last_line + ".."

    return lines[:max_lines]


def load_state_account(
    game_name: str,
    game_dir: Path,
    test_mode: bool,
    preferred_account: str = "",
    use_catalog: bool = False,
) -> Optional[dict]:
    """
    Найти подходящий аккаунт для превью:
    1. Если включен use_catalog=True или нет аккаунтов, но есть catalog.json — берем все дропы из каталога.
    2. Проверяем state.json в папке игры (games/<GameName>/state.json), затем в корне проекта.
    3. Если preferred_account задан — берем его.
    4. test_mode=True: аккаунт с максимальным числом полученных наград.
    5. test_mode=False: аккаунт со 100% полученных наград.
    """
    catalog_file = game_dir / "catalog.json"
    catalog_data = {}
    if catalog_file.exists():
        try:
            with open(catalog_file, "r", encoding="utf-8") as f:
                catalog_data = json.load(f)
        except Exception as e:
            print(f"[!] Ошибка чтения {catalog_file}: {e}")

    catalog_drops = catalog_data.get("all_drops") or []

    # 1. Если пользователь явно выбрал режим каталога (все награды раздачи)
    if use_catalog and catalog_drops:
        print(f"[+] [use_catalog] Использован полный каталог кампании: {len(catalog_drops)} наград")
        return {
            "login": "Каталог кампании",
            "game": catalog_data.get("game_name", game_name),
            "claimed": catalog_drops,
            "claimed_count": len(catalog_drops),
            "total": catalog_data.get("total_drops", len(catalog_drops)),
            "is_complete": True,
            "source": str(catalog_file),
        }

    # 2. Ищем state.json: в первую очередь в папке игры, затем в корне
    data = {}
    found_state_file = None
    for s_path in [game_dir / "state.json", BASE_DIR / "state.json"]:
        if s_path.exists():
            try:
                with open(s_path, "r", encoding="utf-8") as f:
                    file_data = json.load(f)
                    if isinstance(file_data, dict) and file_data:
                        data = file_data
                        found_state_file = s_path
                        break
            except Exception as e:
                print(f"[!] Ошибка чтения {s_path}: {e}")

    if not data:
        # Если state.json пуст или отсутствует, но есть catalog.json — используем его
        if catalog_drops:
            print(f"[i] state.json пуст или не найден, но обнаружен {catalog_file.name}!")
            print(f"[+] Автоматически загружены все {len(catalog_drops)} наград из каталога.")
            return {
                "login": "Каталог кампании",
                "game": catalog_data.get("game_name", game_name),
                "claimed": catalog_drops,
                "claimed_count": len(catalog_drops),
                "total": catalog_data.get("total_drops", len(catalog_drops)),
                "is_complete": True,
                "source": str(catalog_file),
            }
        print(f"[!] Файл состояния state.json не найден ни в {game_dir}, ни в корне!")
        return None

    # 3. Если пользователь указал конкретный логин в settings.json
    if preferred_account and preferred_account in data:
        info = data[preferred_account]
        claimed = info.get("drops_claimed", [])
        total = info.get("drops_total", 0) or len(claimed)
        is_complete = info.get("is_complete", False) or (len(claimed) >= total and total > 0)
        print(f"[+] Выбран указанный в настройках аккаунт: {preferred_account} ({len(claimed)} наград)")
        return {
            "login": preferred_account,
            "game": info.get("target_game", game_name),
            "claimed": claimed,
            "claimed_count": len(claimed),
            "total": total,
            "is_complete": is_complete,
            "source": str(found_state_file),
        }

    # 4. Собираем кандидатов для целевой игры
    candidates = []
    for login, info in data.items():
        if not isinstance(info, dict):
            continue
        acc_game = info.get("target_game", "")
        if game_name and acc_game and acc_game.lower() != game_name.lower():
            continue

        claimed = info.get("drops_claimed", [])
        total = info.get("drops_total", 0) or len(claimed)
        is_complete = info.get("is_complete", False) or (len(claimed) >= total and total > 0)

        candidates.append({
            "login": login,
            "game": acc_game or game_name,
            "claimed": claimed,
            "claimed_count": len(claimed),
            "total": total,
            "is_complete": is_complete,
            "source": str(found_state_file),
        })

    # Если с фильтром по игре не нашли, берем кандидатов из всех аккаунтов файла
    if not candidates:
        for login, info in data.items():
            if not isinstance(info, dict):
                continue
            claimed = info.get("drops_claimed", [])
            total = info.get("drops_total", 0) or len(claimed)
            is_complete = info.get("is_complete", False) or (len(claimed) >= total and total > 0)
            candidates.append({
                "login": login,
                "game": info.get("target_game", game_name),
                "claimed": claimed,
                "claimed_count": len(claimed),
                "total": total,
                "is_complete": is_complete,
                "source": str(found_state_file),
            })

    if not candidates:
        if catalog_drops:
            print(f"[i] В {found_state_file} нет подходящих аккаунтов, берем каталог ({len(catalog_drops)} наград).")
            return {
                "login": "Каталог кампании",
                "game": catalog_data.get("game_name", game_name),
                "claimed": catalog_drops,
                "claimed_count": len(catalog_drops),
                "total": catalog_data.get("total_drops", len(catalog_drops)),
                "is_complete": True,
                "source": str(catalog_file),
            }
        return None

    if test_mode:
        # В режиме теста: выбираем аккаунт с самым большим количеством полученных предметов
        candidates.sort(key=lambda x: x["claimed_count"], reverse=True)
        best = candidates[0]
        print(f"[+] [test_mode] Выбран аккаунт '{best['login']}' с наибольшим числом наград ({best['claimed_count']} из {best['total']})")
        return best
    else:
        # В обычном режиме: нужны только завершенные аккаунты (100%)
        completed = [c for c in candidates if c["is_complete"] and c["claimed_count"] > 0]
        if not completed:
            if catalog_drops:
                print(f"[i] В {found_state_file} ещё нет 100% завершённых аккаунтов. Загружаем все {len(catalog_drops)} наград из catalog.json!")
                return {
                    "login": "Каталог кампании",
                    "game": catalog_data.get("game_name", game_name),
                    "claimed": catalog_drops,
                    "claimed_count": len(catalog_drops),
                    "total": catalog_data.get("total_drops", len(catalog_drops)),
                    "is_complete": True,
                    "source": str(catalog_file),
                }
            return None
        completed.sort(key=lambda x: x["claimed_count"], reverse=True)
        best = completed[0]
        print(f"[+] Выбран завершённый аккаунт '{best['login']}' ({best['claimed_count']}/{best['total']} наград)")
        return best


def find_oauth_token(game_dir: Path) -> str:
    """Найти OAuth токен любого доступного аккаунта для обращения к Twitch API."""
    from boost_core import load_accounts

    check_paths = [
        game_dir / "accounts.txt",
    ]

    games_root = BASE_DIR / GAMES_DIR
    if games_root.exists() and games_root.is_dir():
        for d in games_root.iterdir():
            if d.is_dir() and d != game_dir:
                check_paths.append(d / "accounts.txt")

    check_paths.append(BASE_DIR / "accounts.txt")

    # Сначала проверяем токен из модуля get_info_company
    info_settings = BASE_DIR / "get_info_company" / "settings.json"
    if info_settings.exists():
        try:
            with open(info_settings, "r", encoding="utf-8") as f:
                d = json.load(f)
                tok = (d.get("oauth_token") or "").replace("oauth:", "").strip()
                if tok and len(tok) >= 10:
                    return tok
        except Exception:
            pass

    for p in check_paths:
        if p.exists():
            try:
                accs = load_accounts(str(p))
                for a in accs:
                    tok = getattr(a, "oauth_token", "")
                    if tok and len(tok) >= 15:
                        return tok
            except Exception:
                pass

    return ""


def find_proxy() -> Optional[str]:
    """Найти прокси из get_info_company/settings.json."""
    info_settings = BASE_DIR / "get_info_company" / "settings.json"
    if info_settings.exists():
        try:
            with open(info_settings, "r", encoding="utf-8") as f:
                d = json.load(f)
                raw_p = (d.get("proxy") or "").strip()
                if raw_p:
                    if raw_p.startswith(("http://", "https://", "socks5://")):
                        return raw_p
                    parts = raw_p.split(":")
                    if len(parts) == 4:
                        return f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
                    elif len(parts) == 2:
                        return f"http://{parts[0]}:{parts[1]}"
                    return f"http://{raw_p}"
        except Exception:
            pass
    return None


async def fetch_game_drop_images(
    game_name: str, game_dir: Path, drop_minutes: Optional[dict[str, int]] = None,
) -> tuple[dict[str, str], str]:
    """
    Получить через Twitch API соответствие: название_предмета -> URL_картинки,
    а также общее название кампании/темы дропа.
    """
    token = find_oauth_token(game_dir)
    if not token:
        print("[!] Предупреждение: Не найден OAuth токен в accounts.txt / get_info_company (запрос к API будет без авторизации)")

    query = """
    query {
        currentUser {
            dropCampaigns {
                name
                game { displayName }
                timeBasedDrops {
                    name
                    requiredMinutesWatched
                    benefitEdges {
                        benefit {
                            name
                            imageAssetURL
                        }
                    }
                }
            }
        }
    }
    """
    clean_token = token.replace("oauth:", "").strip() if token else ""
    headers = {
        "Client-ID": "kd1unb4b3q4t58fwlpcbzcbnm76a8fp",
        "Authorization": f"OAuth {clean_token}" if clean_token else "",
        "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 14; Pixel 8 Build/UQ1A.240205.004) tv.twitch.android.app/18.6.0/1806000",
        "Content-Type": "application/json",
    }

    item_images = {}
    detected_campaign = ""
    client_kwargs = {"timeout": 15}
    proxy = find_proxy()
    if proxy:
        client_kwargs["proxy"] = proxy

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post("https://gql.twitch.tv/gql", json={"query": query}, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                current_user = data.get("data", {}).get("currentUser") if data.get("data") else None
                camps = (current_user.get("dropCampaigns") if current_user else []) or []
                for c in camps:
                    if c.get("game", {}).get("displayName", "").lower() == game_name.lower():
                        c_name = c.get("name", "")
                        if not detected_campaign and c_name:
                            if "General Drops" in c_name:
                                detected_campaign = c_name.replace("General Drops", "").strip()
                            elif "Drops" in c_name:
                                detected_campaign = c_name.replace("Drops", "").strip()
                            else:
                                detected_campaign = c_name

                        for d in c.get("timeBasedDrops") or []:
                            req_m = d.get("requiredMinutesWatched", 0) or 0
                            if req_m <= 0:
                                continue
                            d_name = d.get("name", "")
                            benefit_edges = d.get("benefitEdges") or []
                            parts = [p.strip() for p in d_name.split("+") if p.strip()]

                            if len(benefit_edges) > 1:
                                for idx, b in enumerate(benefit_edges):
                                    benefit = b.get("benefit") or {}
                                    img_url = benefit.get("imageAssetURL", "")
                                    b_name = benefit.get("name", "")
                                    if len(parts) == len(benefit_edges):
                                        item_part = parts[idx]
                                    else:
                                        item_part = b_name or f"{d_name} #{idx+1}"
                                    if drop_minutes is not None:
                                        drop_minutes.setdefault(item_part, req_m)
                                        if b_name:
                                            drop_minutes.setdefault(b_name, req_m)
                                    if img_url:
                                        item_images[item_part] = img_url
                                        if b_name:
                                            item_images[b_name] = img_url
                                        item_images[f"{item_part} ({req_m // 60} ч)" if req_m >= 60 else f"{item_part} ({req_m} мин)"] = img_url
                            elif len(parts) > 1:
                                img_url = ""
                                if benefit_edges:
                                    img_url = (benefit_edges[0].get("benefit") or {}).get("imageAssetURL", "")
                                for idx, part in enumerate(parts):
                                    if drop_minutes is not None:
                                        drop_minutes.setdefault(part, req_m)
                                    if img_url:
                                        item_images[part] = img_url
                                        item_images[f"{part} ({req_m // 60} ч)" if req_m >= 60 else f"{part} ({req_m} мин)"] = img_url
                            else:
                                if drop_minutes is not None and d_name:
                                    drop_minutes.setdefault(d_name, req_m)
                                for b in benefit_edges:
                                    benefit = b.get("benefit") or {}
                                    img_url = benefit.get("imageAssetURL", "")
                                    b_name = benefit.get("name", "") or d_name
                                    if drop_minutes is not None and b_name:
                                        drop_minutes.setdefault(b_name, req_m)
                                    if img_url:
                                        item_images[d_name] = img_url
                                        if b_name != d_name:
                                            item_images[b_name] = img_url
    except Exception as e:
        print(f"[!] Ошибка получения картинок из API: {e}")

    return item_images, detected_campaign


async def download_image(url: str, filename: str) -> Optional[Path]:
    """Скачать картинку в кэш."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    target = CACHE_DIR / filename
    if target.exists() and target.stat().st_size > 0:
        return target

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(url)
            if r.status_code == 200:
                with open(target, "wb") as f:
                    f.write(r.content)
                return target
    except Exception as e:
        print(f"[!] Ошибка скачивания {url}: {e}")
    return None


def round_corners(im: Image.Image, radius: int) -> Image.Image:
    """Скруглить углы изображения."""
    mask = Image.new("L", im.size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([(0, 0), im.size], radius=radius, fill=255)
    out = Image.new("RGBA", im.size, (0, 0, 0, 0))
    out.paste(im, (0, 0), mask=mask)
    return out


# ─── ТЕМЫ ОФОРМЛЕНИЯ КАРТОЧЕК ────────────────────────────────
CARD_THEMES = {
    "panel_dark": {
        "name": "Default",
        "card_bg": (25, 25, 27, 255),
        "card_border": (45, 45, 48, 255),
        "text_color": (237, 237, 238, 255),
        "muted_text": (170, 170, 176, 255),
        "check_bg": (35, 35, 37, 255),
        "check_outline": (64, 105, 79, 255),
        "check_mark": (131, 198, 158, 255),
        "canvas_bg": (17, 17, 18, 255),
        "header_badge_bg": (35, 35, 37, 255),
        "header_badge_border": (56, 56, 60, 255),
        "header_badge_text": (131, 198, 158, 255),
    },
    "black_liquid_glass": {
        "name": "Black Liquid Glass",
        "card_bg": (15, 17, 18, 255),
        "card_border": (47, 51, 53, 255),
        "text_color": (233, 235, 236, 255),
        "muted_text": (167, 174, 178, 255),
        "check_bg": (18, 20, 21, 255),
        "check_outline": (57, 61, 64, 255),
        "check_mark": (225, 228, 230, 255),
        "canvas_bg": (8, 9, 10, 255),
        "canvas_lights": (
            ((-290, -320, 920, 420), (43, 48, 51, 141)),
            ((570, 250, 1570, 980), (28, 32, 34, 128)),
        ),
        "glass_tint": (9, 10, 11, 152),
        "header_divider": (45, 50, 52, 255),
        "header_badge_bg": (15, 17, 18, 255),
        "header_badge_border": (51, 55, 58, 255),
        "header_badge_text": (211, 217, 220, 255),
    },
    "default": {
        "name": "Sapphire Slate (Текущий графит/сапфир)",
        "card_bg": (17, 23, 36, 255),
        "card_border": (52, 68, 98, 255),
        "text_color": (241, 245, 249, 255),
        "check_bg": (16, 185, 129, 255),
        "check_outline": (52, 211, 153, 255),
        "canvas_bg": (11, 16, 27, 255),
        "canvas_lights": (
            ((-160, -360, 950, 410), (43, 82, 145, 145)),
            ((560, 350, 1470, 980), (28, 63, 117, 110)),
        ),
        "header_divider": (48, 65, 93, 255),
    },
    "ember": {
        "name": "Rust Amber (Тёплый янтарь / бронза Rust)",
        "card_bg": (23, 18, 22, 255),
        "card_border": (194, 95, 14, 255),
        "text_color": (254, 243, 199, 255),
        "check_bg": (234, 88, 12, 255),
        "check_outline": (251, 191, 36, 255),
        "canvas_bg": (23, 15, 14, 255),
        "canvas_lights": (
            ((-350, 140, 740, 1000), (150, 65, 28, 139)),
            ((540, -280, 1430, 260), (99, 56, 38, 100)),
        ),
        "header_divider": (85, 55, 39, 255),
    },
    "neon_violet": {
        "name": "Twitch Neon (Неоновый электрик-фиолет)",
        "card_bg": (20, 16, 32, 255),
        "card_border": (139, 92, 246, 255),
        "text_color": (245, 243, 255, 255),
        "check_bg": (124, 58, 237, 255),
        "check_outline": (192, 132, 252, 255),
        "canvas_bg": (16, 11, 27, 255),
        "canvas_lights": (
            ((530, -300, 1570, 550), (107, 50, 182, 143)),
            ((-310, 260, 690, 1040), (70, 38, 121, 112)),
        ),
        "header_divider": (65, 47, 94, 255),
    },
    "matte_carbon": {
        "name": "Matte Carbon (Матовый графитовый карбон)",
        "card_bg": (25, 33, 47, 255),
        "card_border": (62, 78, 108, 255),
        "text_color": (255, 255, 255, 255),
        "check_bg": (16, 185, 129, 255),
        "check_outline": (52, 211, 153, 255),
        "canvas_bg": (18, 21, 28, 255),
        "canvas_lights": (
            ((160, -570, 1630, 440), (71, 82, 100, 147)),
            ((-210, 510, 750, 940), (46, 52, 65, 113)),
        ),
        "header_divider": (54, 60, 72, 255),
    },
    "emerald": {
        "name": "Cyber Emerald (Изумрудный кибер-стиль)",
        "card_bg": (12, 24, 22, 255),
        "card_border": (16, 185, 129, 255),
        "text_color": (236, 253, 245, 255),
        "check_bg": (16, 185, 129, 255),
        "check_outline": (110, 231, 183, 255),
        "canvas_bg": (9, 20, 17, 255),
        "canvas_lights": (
            ((-370, -120, 690, 570), (23, 111, 78, 115)),
            ((450, 260, 1520, 880), (17, 81, 64, 158)),
        ),
        "header_divider": (33, 75, 58, 255),
    },
}


def get_generator_settings(settings: Optional[dict] = None) -> dict:
    settings = load_settings() if settings is None else settings
    style = {key: settings.get(key, default) for key, default in GENERATOR_STYLE_DEFAULTS.items()}
    for key, default in GENERATOR_STYLE_DEFAULTS.items():
        if type(style[key]) is not type(default):
            style[key] = default
    if style["card_theme"] not in CARD_THEMES:
        style["card_theme"] = GENERATOR_STYLE_DEFAULTS["card_theme"]
    if style["background_mode"] not in ("auto", "custom"):
        style["background_mode"] = "auto"
    if style["seasonal_effect"] not in SEASONAL_EFFECTS:
        style["seasonal_effect"] = "none"
    background = _custom_background_path(settings)
    return {**style, "has_custom_background": bool(background and background.is_file())}


def validate_generator_style(style: dict, fallback: Optional[dict] = None) -> dict:
    if not isinstance(style, dict):
        raise ValueError("Некорректные настройки генератора")
    style = {**(fallback or GENERATOR_STYLE_DEFAULTS), **style}
    for key, default in GENERATOR_STYLE_DEFAULTS.items():
        if type(style.get(key)) is not type(default):
            raise ValueError("Некорректные настройки генератора")
    if style["card_theme"] not in CARD_THEMES:
        raise ValueError("Выберите доступный стиль карточек")
    if style["background_mode"] == "game":
        style["background_mode"] = "auto"
    if style["background_mode"] not in ("auto", "custom"):
        raise ValueError("Выберите доступный режим фона")
    if style["seasonal_effect"] not in SEASONAL_EFFECTS:
        raise ValueError("Выберите доступный сезонный эффект")
    return {key: style[key] for key in GENERATOR_STYLE_DEFAULTS}


def _custom_background_path(settings: dict) -> Optional[Path]:
    digest = settings.get("custom_background_id")
    if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
        return SETTINGS_FILE.parent / "backgrounds" / f"{digest}.png"
    return None


def load_uploaded_background(content: bytes) -> Image.Image:
    if not content or len(content) > MAX_BACKGROUND_BYTES:
        raise ValueError("Выберите изображение размером до 12 МБ")
    try:
        with Image.open(BytesIO(content)) as image:
            if image.format not in ("PNG", "JPEG", "WEBP"):
                raise ValueError("Поддерживаются изображения PNG, JPEG и WebP")
            if image.width * image.height > MAX_BACKGROUND_PIXELS:
                raise ValueError("Разрешение фона должно быть не больше 24 мегапикселей")
            return ImageOps.fit(
                ImageOps.exif_transpose(image).convert("RGBA"),
                (CANVAS_WIDTH, CANVAS_HEIGHT),
                method=Image.Resampling.LANCZOS,
            )
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Не удалось прочитать изображение фона") from exc


def _write_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp_path = Path(handle.name)
            handle.write(content)
        os.replace(temp_path, path)
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)


def save_generator_settings(style: dict, background: Optional[bytes] = None) -> dict:
    settings = load_settings()
    style = validate_generator_style(style, get_generator_settings(settings))
    if style["background_mode"] == "custom":
        if background is not None:
            image = load_uploaded_background(background)
            buf = BytesIO()
            image.save(buf, format="PNG")
            content = buf.getvalue()
            settings["custom_background_id"] = hashlib.sha256(content).hexdigest()
            path = _custom_background_path(settings)
            if not path.is_file():
                _write_atomic(path, content)
        elif not get_generator_settings(settings)["has_custom_background"]:
            raise ValueError("Выберите изображение для своего фона")

    settings.update(style)
    _write_atomic(SETTINGS_FILE, (json.dumps(settings, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return get_generator_settings(settings)


def draw_glow_card(
    draw: ImageDraw.Draw,
    box: tuple[int, int, int, int],
    radius: int = 10,
    bg_color: tuple = (22, 28, 42, 255),
    border_color: tuple = (56, 189, 248, 255),
):
    """Нарисовать стильную карточку с рамкой."""
    draw.rounded_rectangle(box, radius=radius, fill=bg_color, outline=border_color, width=1)


def draw_liquid_glass_card(
    canvas: Image.Image,
    backdrop: Image.Image,
    box: tuple[int, int, int, int],
    radius: int,
    tint: tuple[int, int, int, int],
) -> None:
    left, top, right, bottom = box
    width, height = right - left + 1, bottom - top + 1
    size = (width, height)
    edge = (0, 0, width - 1, height - 1)

    # Лёгкое увеличение размытого фона имитирует преломление под стеклом.
    inset = max(1, min(width, height) // 24)
    glass = backdrop.crop((left + inset, top + inset, right + 1 - inset, bottom + 1 - inset))
    glass = glass.resize(size, Image.Resampling.BICUBIC)
    glass.alpha_composite(Image.new("RGBA", size, tint))

    reflection = Image.new("RGBA", size)
    light = ImageDraw.Draw(reflection)
    light.ellipse((-width // 3, -height // 2, width * 4 // 5, height // 3), fill=(187, 198, 203, 38))
    light.ellipse((width // 2, height * 8 // 9, width * 6 // 5, height * 4 // 3), fill=(139, 151, 158, 20))
    glass.alpha_composite(reflection.filter(ImageFilter.GaussianBlur(radius * 2)))

    outline = Image.new("L", size)
    ImageDraw.Draw(outline).rounded_rectangle(edge, radius=radius, outline=255)
    rim_light = Image.new("L", (1, height))
    rim_light.putdata([int(25 + 64 * (1 - y / (height - 1)) ** 2) for y in range(height)])
    rim = Image.new("RGBA", size, (182, 191, 197))
    rim.putalpha(ImageChops.multiply(outline, rim_light.resize(size)))
    glass.alpha_composite(rim)

    mask = Image.new("L", size)
    ImageDraw.Draw(mask).rounded_rectangle(edge, radius=radius, fill=255)
    canvas.paste(glass, (left, top), mask)


def resolve_generator_background(settings: dict) -> Optional[Image.Image]:
    if settings["background_mode"] != "custom":
        return None
    path = _custom_background_path(settings)
    if path and path.is_file():
        try:
            with Image.open(path) as image:
                return image.convert("RGBA")
        except OSError as exc:
            print(f"[!] Не удалось загрузить свой фон: {exc}")
    return None


def render_theme_background(theme: dict) -> Image.Image:
    canvas = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), theme["canvas_bg"])
    for box, color in theme.get("canvas_lights", ()):
        light = Image.new("RGBA", canvas.size)
        ImageDraw.Draw(light).ellipse(box, fill=color)
        canvas.alpha_composite(light.filter(ImageFilter.GaussianBlur(radius=85)))
    return canvas


def draw_reward_count(draw: ImageDraw.Draw, theme: dict, claimed: int, total: int, header_y: int) -> int:
    font = get_system_font(14, bold=True)
    caption = f"ПОЛУЧЕНО {claimed} / {total} НАГРАД"
    left, top, right, bottom = font.getbbox(caption)
    width = right - left + 44
    height = bottom - top + 18
    x = CANVAS_WIDTH - width - 45
    y = header_y + 4
    color = theme.get("header_badge_text", (52, 211, 153, 255))
    draw.rounded_rectangle(
        (x, y, x + width, y + height),
        radius=8,
        fill=theme.get("header_badge_bg", (16, 28, 24, 255)),
        outline=theme.get("header_badge_border", (16, 185, 129, 255)),
    )
    center_y = y + height / 2
    draw.ellipse((x + 11, center_y - 4, x + 19, center_y + 4), fill=color)
    draw.text((x + 27, int(center_y - (top + bottom) / 2)), caption, font=font, fill=color)
    return x


def draw_reward_check(draw: ImageDraw.Draw, theme: dict, x: int, y: int, width: int, height: int) -> None:
    size = 28 if height >= 350 else (22 if height >= 200 else 18)
    inset = 10 if height >= 350 else 7
    left = x + width - inset - size
    top = y + inset
    right, bottom = left + size, top + size
    draw.rounded_rectangle((left + 1, top + 2, right + 1, bottom + 2), radius=5, fill=(0, 0, 0, 160))
    draw.rounded_rectangle((left, top, right, bottom), radius=5, fill=theme["check_bg"], outline=theme["check_outline"])
    scale = size / 22
    points = [(left + int(px * scale), top + int(py * scale)) for px, py in ((5, 10), (8, 14), (16, 6))]
    color = theme.get("check_mark", (255, 255, 255, 255))
    line_width = 3 if size >= 26 else 2
    draw.line(points[:2], fill=color, width=line_width)
    draw.line(points[1:], fill=color, width=line_width)


def render_snow_drift(width: int, variant: int) -> Image.Image:
    scale = 3
    width = max(24, int(width * (1, 0.79, 0.92)[variant]))
    pad = 5
    size = ((width + 2 * pad) * scale, 32 * scale)
    profile = (
        (16, 10, 5, 6, 9, 7, 9, 13, 16),
        (16, 12, 9, 10, 6, 7, 9, 11, 16),
        (16, 11, 7, 8, 11, 8, 11, 14, 16),
    )[variant]
    front = (
        (16, 20, 23, 24, 21, 22, 19, 18, 16),
        (16, 18, 20, 22, 24, 21, 23, 19, 16),
        (16, 19, 23, 21, 21, 24, 19, 18, 16),
    )[variant]
    rng = random.Random(221 + variant)

    def profile_at(heights: tuple, position: float) -> float:
        step = position * (len(heights) - 1)
        index = min(int(step), len(heights) - 2)
        fraction = step - index
        eased = fraction * fraction * (3 - 2 * fraction)
        return heights[index] * (1 - eased) + heights[index + 1] * eased

    surface = Image.new("RGBA", size)
    pixels = surface.load()
    for column in range(width * scale + 1):
        position = column / (width * scale)
        top = profile_at(profile, position) * scale
        bottom = profile_at(front, position) * scale
        depth = max(1, bottom - top)
        light = 1 - position * 0.25
        for row in range(round(top), round(bottom)):
            fraction = max(0, (row - top) / depth)
            shaded = 1 - light * (1 - fraction ** 2.2)
            grain = rng.randint(-7, 7)
            if rng.randrange(19) == 0:
                grain += 9
            pixels[column + pad * scale, row] = (
                min(255, int(251 - 66 * shaded) + grain),
                min(255, int(252 - 49 * shaded) + grain),
                min(255, int(255 - 31 * shaded) + grain),
                255,
            )

    shadow_mask = Image.new("L", size)
    shadow_mask.paste(surface.getchannel("A"), (0, 3 * scale))
    shadow = Image.new("RGBA", size, (4, 12, 22))
    shadow.putalpha(shadow_mask.filter(ImageFilter.GaussianBlur(2 * scale)).point(lambda alpha: alpha * 3 // 5))
    shadow.alpha_composite(surface)
    return shadow.resize((width + 2 * pad, 32), Image.Resampling.LANCZOS)


def render_summer_leaf() -> Image.Image:
    scale = 3
    layer = Image.new("RGBA", (37 * scale, 27 * scale))
    draw = ImageDraw.Draw(layer)

    def points(*coords):
        return [(x * scale, y * scale) for x, y in coords]

    draw.line(points((5, 23), (11, 18), (17, 15)), fill=(102, 150, 88, 255), width=scale)
    draw.polygon(points((10, 19), (11, 14), (15, 9), (21, 6), (28, 5), (34, 3), (33, 8),
                        (31, 14), (27, 19), (22, 22), (16, 22)), fill=(88, 152, 100, 255))
    draw.polygon(points((10, 19), (17, 16), (24, 12), (34, 3), (33, 8), (31, 14), (27, 19), (22, 22),
                        (16, 22)), fill=(57, 118, 79, 255))
    draw.line(points((10, 20), (17, 16), (24, 12), (30, 7)), fill=(173, 202, 130, 255), width=2)
    draw.line(points((17, 16), (18, 10)), fill=(143, 184, 114, 255), width=2)
    draw.line(points((23, 13), (26, 16)), fill=(119, 170, 109, 255), width=2)
    return layer.resize((37, 27), Image.Resampling.LANCZOS)


def draw_seasonal_effects(canvas: Image.Image, season: str, cards: list, card_width: int) -> None:
    accents = {
        "winter": (217, 234, 246, 165),
        "spring": (229, 160, 177, 175),
        "summer": (118, 167, 107, 130),
        "autumn": (220, 147, 84, 175),
    }
    if season not in accents or not cards:
        return

    layer = Image.new("RGBA", canvas.size)
    draw = ImageDraw.Draw(layer)
    accent = accents[season]
    snow_drifts = [render_snow_drift(min(146, int(card_width * 0.42)), i) for i in range(3)] if season == "winter" else []
    summer_leaf = render_summer_leaf() if season == "summer" else None
    for x, y, size in ((27, 159, 2), (25, 487, 3), (36, 655, 2), (CANVAS_WIDTH - 26, 201, 2),
                       (CANVAS_WIDTH - 31, 425, 3), (CANVAS_WIDTH - 23, 619, 2)):
        draw.ellipse((x - size, y - size, x + size, y + size), fill=accent)

    for index, (card_x, y, _) in enumerate(cards):
        x = card_x + 12
        if season != "winter" and len(cards) > 6 and index % 2:
            continue

        if season == "winter":
            layer.alpha_composite(snow_drifts[index % len(snow_drifts)], (x - 4 + 5 * (index % 2), y - 16))
        elif season == "spring":
            center = x + 16
            draw.line(((x, y + 5), (center, y - 3), (x + 43, y + 1)), fill=(119, 170, 125, 225), width=2)
            draw.ellipse((x + 28, y - 6, x + 42, y - 1), fill=(143, 191, 142, 235))
            draw.ellipse((x + 25, y, x + 36, y + 5), fill=(97, 150, 106, 235))
            for petal_x, petal_y in ((-5, 0), (0, -5), (5, 0), (0, 5)):
                px, py = center + petal_x, y - 3 + petal_y
                draw.ellipse((px - 4, py - 4, px + 4, py + 4), fill=(233, 173, 189, 255))
            draw.ellipse((center - 3, y - 6, center + 3, y), fill=(249, 222, 169, 255))
        elif season == "summer":
            layer.alpha_composite(summer_leaf, (x - 3, y - 14))
        elif season == "autumn":
            leaf = x + 17 + 3 * (index % 2)
            color = (218, 147, 82, 255) if index % 2 else (209, 113, 70, 255)
            draw.polygon(((leaf - 10, y - 6), (leaf - 4, y - 5), (leaf - 6, y - 12),
                          (leaf + 1, y - 8), (leaf + 4, y - 15), (leaf + 7, y - 7),
                          (leaf + 14, y - 8), (leaf + 10, y - 1), (leaf + 15, y + 2),
                          (leaf + 8, y + 6), (leaf, y + 5), (leaf - 6, y + 2)), fill=color)
            draw.line((leaf - 3, y + 9, leaf + 5, y - 9), fill=(134, 72, 49, 255), width=1)

    canvas.alpha_composite(layer)


def generate_funpay_banner(
    game_name: str,
    acc_data: dict,
    items_map: dict[str, Path | Image.Image],
    output_path: Path | BytesIO,
    drop_name: str = "",
    custom_bg: Optional[Image.Image] = None,
    card_theme: str = "matte_carbon",
    *,
    show_campaign_name: bool = True,
    show_watch_time: bool = True,
    show_reward_count: bool = True,
    show_reward_check: bool = True,
    seasonal_effect: str = "none",
):
    """Собрать и сохранить горизонтальное превью 1280x720."""
    th = CARD_THEMES.get(card_theme, CARD_THEMES["matte_carbon"])
    card_bg = th["card_bg"]
    card_border = th["card_border"]
    text_color = th["text_color"]
    muted_text = th.get("muted_text", (170, 170, 176, 255))
    canvas = custom_bg.convert("RGBA") if custom_bg is not None else render_theme_background(th)
    glass_tint = th.get("glass_tint")
    glass_backdrop = canvas.filter(ImageFilter.GaussianBlur(12)) if glass_tint else None
    draw = ImageDraw.Draw(canvas)
    title_font = get_system_font(32, bold=True)

    header_y = 28
    drop_suffix = f" • {drop_name.upper()}" if show_campaign_name and drop_name else ""
    main_title = f"{game_name.upper()}{drop_suffix}"
    title_limit = CANVAS_WIDTH - 90
    if show_reward_count:
        claimed = len(acc_data["claimed"])
        badge_x = draw_reward_count(draw, th, claimed, acc_data["total"] or claimed, header_y)
        title_limit = badge_x - 61
    if title_font.getlength(main_title) > title_limit:
        title_font = get_system_font(26, bold=True)
        if title_font.getlength(main_title) > title_limit:
            while main_title and title_font.getlength(main_title + "…") > title_limit:
                main_title = main_title[:-1]
            main_title = main_title.rstrip() + "…"
    draw.text((45, header_y), main_title, font=title_font, fill=text_color)

    # Тонкая линия под шапкой
    draw.line(
        [(45, header_y + 54), (CANVAS_WIDTH - 45, header_y + 54)],
        fill=th.get("header_divider", card_border),
        width=1,
    )

    # 4. Сетка предметов (Items Grid) с умным адаптивным размером
    num_items = len(acc_data["claimed"])
    if num_items <= 6:
        cols = max(1, num_items)
        spacing_x = 18 if num_items == 6 else (20 if num_items == 5 else (24 if num_items == 4 else 28))
        card_w = (1190 - (cols - 1) * spacing_x) // cols

        if num_items <= 3:
            card_h = 440
            img_size = min(310, card_w - 40)
            font_size = 23
            spacing_y = 0
        elif num_items == 4:
            card_h = 390
            img_size = min(240, card_w - 36)
            font_size = 20
            spacing_y = 0
        elif num_items == 5:
            card_h = 330
            img_size = min(190, card_w - 30)
            font_size = 18
            spacing_y = 0
        else:  # 6 карточек
            card_h = 280
            img_size = min(168, card_w - 24)
            font_size = 17
            spacing_y = 0
        actual_rows = 1
    else:
        if 7 <= num_items <= 10:
            cols = 5
            spacing_x = 20
            card_w = (1190 - (cols - 1) * spacing_x) // cols
        else:
            cols = 6
            spacing_x = 18
            card_w = 183
        actual_rows = (num_items + cols - 1) // cols

        if actual_rows == 2:
            card_h = 274
            img_size = 168
            spacing_y = 26
            font_size = 17
        elif actual_rows == 3:
            card_h = 180
            img_size = 120
            spacing_y = 16
            font_size = 14
        else:  # 4 строки (19-24 наград)
            card_h = 136
            img_size = 90
            spacing_y = 12
            font_size = 12

    card_title_font = get_system_font(font_size, bold=True)
    time_font_size = max(10, min(16, font_size - 2))
    time_font = get_system_font(time_font_size)
    drop_minutes = acc_data.get("drop_required_minutes") or {}
    total_grid_h = actual_rows * card_h + (actual_rows - 1) * spacing_y
    top_limit = 95
    bottom_limit = 685
    start_y = top_limit + (bottom_limit - top_limit - total_grid_h) // 2

    # Рассчитываем точные координаты всех карточек
    card_positions = []
    card_rad = 14 if card_h >= 300 else 12
    for idx, item_name in enumerate(acc_data["claimed"]):
        r = idx // cols
        c = idx % cols
        items_in_this_row = min(cols, num_items - r * cols)
        row_w = items_in_this_row * card_w + (items_in_this_row - 1) * spacing_x
        row_start_x = (CANVAS_WIDTH - row_w) // 2
        x = row_start_x + c * (card_w + spacing_x)
        y = start_y + r * (card_h + spacing_y)
        card_positions.append((x, y, item_name))

    # Слой мягкой объемной тени позади карточек
    shadow_layer = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow_layer)
    for x, y, _ in card_positions:
        sdraw.rounded_rectangle([(x, y + 3), (x + card_w, y + card_h + 5)], radius=card_rad, fill=(0, 0, 0, 170))
        sdraw.rounded_rectangle([(x - 2, y + 6), (x + card_w + 2, y + card_h + 12)], radius=card_rad, fill=(0, 0, 0, 130))

    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=8))
    canvas = Image.alpha_composite(canvas, shadow_layer)
    draw = ImageDraw.Draw(canvas)

    for x, y, item_name in card_positions:
        legacy_time = re.search(r" \((\d+) (ч|мин)\)(?= #\d+$|$)", item_name)
        clean_name = item_name
        minutes = drop_minutes.get(item_name, 0)
        if legacy_time:
            clean_name = item_name[:legacy_time.start()] + item_name[legacy_time.end():]
            if not minutes:
                minutes = int(legacy_time[1]) * (60 if legacy_time[2] == "ч" else 1)
        time_label = ""
        if show_watch_time and isinstance(minutes, int) and minutes > 0:
            hours, remaining = divmod(minutes, 60)
            if hours:
                time_label = f"{hours} ч"
            if remaining:
                time_label = f"{time_label} {remaining} мин".strip()

        box = (x, y, x + card_w, y + card_h)
        if glass_backdrop is not None:
            draw_liquid_glass_card(canvas, glass_backdrop, box, card_rad, glass_tint)
        else:
            draw_glow_card(draw, box, radius=card_rad, bg_color=card_bg, border_color=card_border)

        # Вставляем картинку предмета
        top_pad = 16 if card_h >= 350 else (12 if card_h >= 240 else (8 if card_h >= 160 else 6))
        time_line_h = time_font_size + 5 if time_label else 0
        card_img_size = min(img_size, card_h - top_pad - 2 * (font_size + 4) - time_line_h - 8) if time_label else img_size
        item_src = items_map.get(item_name)
        if item_src is not None:
            try:
                if isinstance(item_src, Image.Image):
                    item_img = item_src.convert("RGBA")
                else:
                    with Image.open(item_src) as image:
                        item_img = image.convert("RGBA")
                item_img = item_img.resize((card_img_size, card_img_size), Image.Resampling.LANCZOS)
                item_img_rounded = round_corners(item_img, 10 if card_img_size >= 200 else 8)
                img_x = x + (card_w - card_img_size) // 2
                img_y = y + top_pad
                canvas.paste(item_img_rounded, (img_x, img_y), mask=item_img_rounded)
            except Exception:
                pass

        if show_reward_check:
            draw_reward_check(draw, th, x, y, card_w, card_h)

        # Очистка префикса игры или кампании из названия для читаемости
        for prefix in [f"{game_name} ", "Rust Isles ", "Rustoria "]:
            if clean_name.lower().startswith(prefix.lower()):
                clean_name = clean_name[len(prefix):]
                break

        # Разбиваем на строки
        max_text_w = card_w - (24 if card_w >= 250 else 16)
        lines = wrap_text_to_lines(clean_name, card_title_font, max_width=max_text_w, max_lines=2)

        # Центрирование текста между картинкой и низом карточки
        text_top_bound = y + top_pad + card_img_size
        text_bottom_bound = y + card_h
        avail_text_h = text_bottom_bound - text_top_bound
        line_h = font_size + 4
        total_text_h = len(lines) * line_h + time_line_h
        text_start_y = text_top_bound + (avail_text_h - total_text_h) // 2

        for l_idx, line_str in enumerate(lines):
            l_bbox = card_title_font.getbbox(line_str)
            l_w = l_bbox[2] - l_bbox[0]
            l_x = x + (card_w - l_w) // 2
            l_y = text_start_y + l_idx * line_h
            draw.text((l_x, l_y), line_str, font=card_title_font, fill=text_color)
        if time_label:
            time_x = x + (card_w - time_font.getlength(time_label)) / 2
            time_y = text_start_y + len(lines) * line_h
            draw.text((time_x, time_y), time_label, font=time_font, fill=muted_text)

    draw_seasonal_effects(canvas, seasonal_effect, card_positions, card_w)

    # Сохраняем результат в чистый непрозрачный RGB (без альфа-канала),
    # чтобы исключить любую полупрозрачность на белом фоне сайтов и просмотрщиков
    final_img = canvas.convert("RGB")
    final_img.save(output_path, "PNG", quality=95)
    if isinstance(output_path, Path):
        print(f"\n[+] Превью успешно создано: {output_path}")
        print(f"[i] Размер: {CANVAS_WIDTH}x{CANVAS_HEIGHT} px | Предметов отображено: {len(acc_data['claimed'])}")


def render_generator_sample(style: dict, game_name: str, background: Optional[bytes] = None) -> bytes:
    settings = load_settings()
    style = validate_generator_style(style, get_generator_settings(settings))
    settings.update(style)
    if style["background_mode"] == "custom" and background is not None:
        canvas_bg = load_uploaded_background(background)
    else:
        canvas_bg = resolve_generator_background(settings)
        if style["background_mode"] == "custom" and canvas_bg is None:
            raise ValueError("Выберите изображение для своего фона")

    rewards = {"Значок": 60, "Амулет": 180, "Знамя": 360}
    icons = {}
    for name, (sides, color) in zip(rewards, ((8, "#82bfa7"), (4, "#d8ae75"), (6, "#a5aacb"))):
        icon = Image.new("RGBA", (256, 256))
        icon_draw = ImageDraw.Draw(icon)
        icon_draw.regular_polygon((128, 128, 89), n_sides=sides, rotation=22, fill=color)
        icon_draw.regular_polygon((128, 128, 62), n_sides=sides, rotation=22, fill="#232325")
        icon_draw.regular_polygon((128, 128, 34), n_sides=sides, rotation=22, fill=color)
        icons[name] = icon

    output = BytesIO()
    generate_funpay_banner(
        game_name or "Twitch Drops",
        {"claimed": list(rewards), "total": len(rewards), "drop_required_minutes": rewards},
        icons,
        output,
        drop_name="Пример кампании",
        custom_bg=canvas_bg,
        card_theme=style["card_theme"],
        show_campaign_name=style["show_campaign_name"],
        show_watch_time=style["show_watch_time"],
        show_reward_count=style["show_reward_count"],
        show_reward_check=style["show_reward_check"],
        seasonal_effect=style["seasonal_effect"],
    )
    return output.getvalue()


async def generate_preview_for_game(
    game_name: str,
    drop_name: str = "",
    drops_info: Optional[list] = None,
    card_theme: str = "",
) -> tuple[bool, str, Optional[Path]]:
    """
    Генерирует продающее превью 1280x720 для указанной игры.
    Используется веб-панелью при нажатии кнопки 'Создать картинку' и CLI.
    """
    settings = load_settings()
    style = get_generator_settings(settings)
    game_name = game_name.strip()
    if not game_name:
        return False, "Не указано имя игры", None

    safe_folder = sanitize_folder_name(game_name)
    all_games = discover_games()
    game_dir = None
    for g_n, g_p in all_games.items():
        if g_n.lower() in (game_name.lower(), safe_folder.lower()):
            game_dir = g_p
            break

    if not game_dir:
        game_dir = BASE_DIR / GAMES_DIR / safe_folder

    try:
        game_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"[!] Ошибка создания папки {game_dir}: {e}")

    drop_minutes = {}
    images_url_map = {}
    catalog_file = game_dir / "catalog.json"
    drop_names = []
    # Если передан список предметов из кампании — сохраняем/обновляем catalog.json
    if drops_info:
        # Исключаем 0-минутные просмотры и платные подписки
        drops_info = [
            d for d in drops_info
            if not isinstance(d, dict) or (d.get("required_minutes", 1) or 0) > 0
        ]
        name_counts = {}
        for d in drops_info:
            n = d.get("name", "") if isinstance(d, dict) else str(d)
            if n:
                name_counts[n] = name_counts.get(n, 0) + 1

        seen_names = set()
        for d in drops_info:
            req_m = 0
            if isinstance(d, dict):
                n = d.get("name", "")
                req_m = d.get("required_minutes", 0)
                if name_counts.get(n, 0) > 1 and req_m:
                    if req_m >= 60 and req_m % 60 == 0:
                        disp = f"{n} ({req_m // 60} ч)"
                    else:
                        disp = f"{n} ({req_m} мин)"
                else:
                    disp = n
            else:
                disp = str(d)
            if disp:
                base_disp = disp
                cnt = 2
                while disp in seen_names:
                    disp = f"{base_disp} #{cnt}"
                    cnt += 1
                seen_names.add(disp)
                drop_names.append(disp)
                if req_m > 0:
                    drop_minutes[disp] = req_m
                    drop_minutes.setdefault(n, req_m)
                if isinstance(d, dict) and d.get("image_url"):
                    images_url_map[disp] = d["image_url"]
                    images_url_map.setdefault(n, d["image_url"])

        if drop_names:
            catalog_data = {
                "game_name": game_name,
                "all_drops": drop_names,
                "total_drops": len(drop_names),
                "drop_required_minutes": drop_minutes,
            }
            try:
                with open(catalog_file, "w", encoding="utf-8") as f:
                    json.dump(catalog_data, f, ensure_ascii=False, indent=2)
            except Exception as e:
                print(f"[!] Ошибка сохранения {catalog_file}: {e}")
    elif style["show_watch_time"] and catalog_file.is_file():
        try:
            data = json.loads(catalog_file.read_text(encoding="utf-8"))
            known_minutes = data.get("drop_required_minutes") if isinstance(data, dict) else None
            if isinstance(known_minutes, dict):
                drop_minutes.update(known_minutes)
        except (OSError, ValueError):
            pass

    # 1. Загружаем аккаунт или каталог наград
    test_mode = settings.get("test_mode", True)
    use_catalog = settings.get("use_catalog", False) or bool(drops_info)
    preferred_account = settings.get("account", "").strip()

    acc_data = load_state_account(
        game_name,
        game_dir,
        test_mode=test_mode,
        preferred_account=preferred_account,
        use_catalog=use_catalog,
    )
    if not acc_data:
        # Fallback если state.json и catalog.json не прочитались, но есть drops_info
        if drop_names:
            acc_data = {
                "login": "Каталог кампании",
                "game": game_name,
                "claimed": drop_names,
                "claimed_count": len(drop_names),
                "total": len(drop_names),
                "is_complete": True,
                "source": "campaigns",
            }
        else:
            return False, f"Не удалось найти данные наград для игры '{game_name}'", None

    # Если картинок не хватает — запрашиваем через Twitch GQL
    missing = [name for name in acc_data["claimed"] if name not in images_url_map]
    detected_campaign = ""
    if missing or not images_url_map:
        twitch_map, detected = await fetch_game_drop_images(game_name, game_dir, drop_minutes if style["show_watch_time"] else None)
        detected_campaign = detected
        for k, v in twitch_map.items():
            if k not in images_url_map:
                images_url_map[k] = v

    # 3. Скачиваем недостающие изображения в кэш
    items_file_map = {}
    for idx, item_name in enumerate(acc_data["claimed"]):
        url = images_url_map.get(item_name)
        if not url:
            for k, v in images_url_map.items():
                if item_name.lower() in k.lower() or k.lower() in item_name.lower():
                    url = v
                    break

        safe_name = "".join(c for c in item_name if c.isalnum() or c in (" ", "_", "-")).rstrip()
        filename = f"{safe_name.replace(' ', '_').lower()}.jpg"
        cached_file = CACHE_DIR / filename

        if cached_file.exists() and cached_file.stat().st_size > 0:
            items_file_map[item_name] = cached_file
        elif url:
            img_path = await download_image(url, filename)
            if img_path:
                items_file_map[item_name] = img_path

    # 4. Рендерим изображение
    safe_game_fname = "".join(c for c in game_name if c.isalnum() or c in (" ", "_", "-")).rstrip().replace(' ', '_').lower()
    out_file = OUTPUT_DIR / f"preview_{safe_game_fname}.png"
    game_out_file = game_dir / "preview.png"
    game_out_file_named = game_dir / f"preview_{safe_game_fname}.png"
    setting_drop = settings.get("drop_name", "").strip() if settings.get("game", "").lower() == game_name.lower() else ""
    final_drop_name = drop_name or setting_drop or detected_campaign
    if "round 53" in final_drop_name.lower():
        final_drop_name = ""
    theme = card_theme or style["card_theme"]
    custom_bg = resolve_generator_background({**settings, **style})
    acc_data["drop_required_minutes"] = drop_minutes

    try:
        generate_funpay_banner(
            game_name,
            acc_data,
            items_file_map,
            out_file,
            drop_name=final_drop_name,
            custom_bg=custom_bg,
            card_theme=theme,
            show_campaign_name=style["show_campaign_name"],
            show_watch_time=style["show_watch_time"],
            show_reward_count=style["show_reward_count"],
            show_reward_check=style["show_reward_check"],
            seasonal_effect=style["seasonal_effect"],
        )
    except Exception as e:
        return False, f"Ошибка рендеринга изображения: {e}", None

    # Копируем в папку игры
    try:
        shutil.copyfile(out_file, game_out_file)
        shutil.copyfile(out_file, game_out_file_named)
    except Exception:
        pass

    return True, f"Превью для {game_name} успешно создано!", out_file


async def main():
    settings = load_settings()
    cli_arg = sys.argv[1].strip() if len(sys.argv) > 1 else ""
    game_setting = settings.get("game", "").strip()

    # Определение игры и её папки
    game_name, game_dir = resolve_game(cli_arg, game_setting)

    drop_name_setting = settings.get("drop_name", "").strip()

    print("=" * 60)
    print("  ГЕНЕРАТОР ПРЕВЬЮ ДЛЯ FUNPAY (1280x720)")
    try:
        rel_game_dir = game_dir.relative_to(BASE_DIR)
    except Exception:
        rel_game_dir = game_dir
    print(f"  Игра: {game_name} (папка: {rel_game_dir})")
    if drop_name_setting:
        print(f"  Дроп/Раунд: {drop_name_setting}")
    print("=" * 60)

    success, msg, out_file = await generate_preview_for_game(
        game_name=game_name,
        drop_name=drop_name_setting,
    )
    if not success:
        print(f"[!] {msg}")
    else:
        print(f"[+] {msg}: {out_file}")


if __name__ == "__main__":
    asyncio.run(main())
