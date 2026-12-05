"""
Асинхронный легковесный веб-сервер панели управления на базе aiohttp.
"""
import asyncio
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Set, Any, Dict, List, Tuple

from aiohttp import web, WSMsgType

from config import (
    WEB_HOST,
    WEB_PORT,
    WEB_USERNAME,
    WEB_PASSWORD,
    WEB_SECRET,
    GAMES_DIR,
    TOTAL_PROXY_MODE,
    PROXIES_FILE,
    ACCOUNTS_FILE,
    ACCOUNTS_POOL_FILE,
    ACCOUNTS_PER_PROXY,
    READY_FILE,
)
STATE_FILE = "state.json"
from ..models import Account
from ..proxy_manager import ProxyManager
from ..loader import load_proxies
from ..logger import log, _clean_proxy, web_panel_url, detect_local_ips

CURRENT_DIR = Path(__file__).resolve().parent
HTML_FILE = CURRENT_DIR / "index.html"
FONTS_DIR = CURRENT_DIR / "fonts"
FONTS_DIR.mkdir(parents=True, exist_ok=True)


def sanitize_folder_name(name: str) -> str:
    """Очистить имя игры от недопустимых символов для безопасного создания папки (Windows / Linux)."""
    import re
    cleaned = re.sub(r'[:/\\*?"<>|]', ' - ', name)
    cleaned = re.sub(r'\s*-\s*-\s*', ' - ', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip('. ')
    return cleaned or "Game"


def normalize_game_name(name: str) -> str:
    """Удаляет пробелы, знаки препинания и приводит к нижнему регистру для надежного сопоставления названий игр."""
    import re
    return re.sub(r'[^a-zA-Z0-9а-яА-ЯёЁ]', '', name or "").lower()


def resolve_game_folder(game_name: str) -> Path:
    """Найти путь к папке игры, поддерживая точное имя, санированное и нормализованное."""
    folder = Path(GAMES_DIR) / sanitize_folder_name(game_name)
    if folder.exists():
        return folder
    direct = Path(GAMES_DIR) / game_name
    if direct.exists():
        return direct
    norm = normalize_game_name(game_name)
    games_path = Path(GAMES_DIR)
    if games_path.exists():
        for d in games_path.iterdir():
            if d.is_dir() and normalize_game_name(d.name) == norm:
                return d
    return folder


# Глобальный раннер веб-сервера
_runner: Optional[web.AppRunner] = None
_farmer_ref = None


def _generate_token(username: str, expire_seconds: int = 30 * 86400) -> str:
    """Генерация подписанного HMAC токена с временем истечения."""
    exp = int(time.time()) + expire_seconds
    payload = f"{username}:{exp}"
    signature = hmac.new(
        WEB_SECRET.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return f"{payload}:{signature}"


def _verify_token(token: Optional[str]) -> Optional[str]:
    """Проверка валидности HMAC токена. Возвращает username при успехе."""
    if not token:
        return None
    try:
        parts = token.strip().split(":")
        if len(parts) != 3:
            return None
        user, exp_str, sig = parts
        exp = int(exp_str)
        if exp < time.time():
            return None  # Истёк срок

        expected_sig = hmac.new(
            WEB_SECRET.encode("utf-8"),
            f"{user}:{exp}".encode("utf-8"),
            hashlib.sha256
        ).hexdigest()

        if hmac.compare_digest(sig, expected_sig):
            return user
    except Exception:
        pass
    return None


def _get_auth_from_request(request: web.Request) -> Optional[str]:
    """Извлечь и проверить авторизацию из заголовков или куки."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header.split("Bearer ", 1)[1].strip()
        user = _verify_token(token)
        if user:
            return user

    # Проверяем cookie
    cookie_token = request.cookies.get("tw_auth_token")
    if cookie_token:
        user = _verify_token(cookie_token)
        if user:
            return user

    # Проверяем query параметр (?token=...)
    query_token = request.query.get("token")
    if query_token:
        user = _verify_token(query_token)
        if user:
            return user

    return None


async def handle_index(request: web.Request) -> web.Response:
    """Отдать главную страницу веб-дашборда."""
    if not HTML_FILE.exists():
        return web.Response(text="index.html not found", status=404)
    content = HTML_FILE.read_text(encoding="utf-8")
    return web.Response(text=content, content_type="text/html", charset="utf-8")


async def handle_login(request: web.Request) -> web.Response:
    """Аутентификация пользователя (логин/пароль + галочка 'Запомнить меня')."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Неверный формат запроса"}, status=400)

    username = str(data.get("username", "")).strip()
    password = str(data.get("password", "")).strip()
    remember = bool(data.get("remember", True))

    if username == WEB_USERNAME and password == WEB_PASSWORD:
        expire_time = 30 * 86400 if remember else 86400  # 30 дней или 1 день
        token = _generate_token(username, expire_seconds=expire_time)

        resp = web.json_response({
            "ok": True,
            "token": token,
            "user": username,
            "expires_in": expire_time,
        })
        if remember:
            resp.set_cookie("tw_auth_token", token, max_age=expire_time, httponly=False)
        return resp

    return web.json_response({"ok": False, "error": "Неверный логин или пароль"}, status=401)


async def handle_verify(request: web.Request) -> web.Response:
    """Проверка валидности текущей сессии."""
    user = _get_auth_from_request(request)
    if user:
        return web.json_response({"authenticated": True, "user": user})
    return web.json_response({"authenticated": False}, status=401)


def _get_catalog_for_game(farmer, game_name: str) -> dict:
    """Получить каталог всех дропов и стримеров для игры (из памяти воркеров, файла или состояния)."""
    if not game_name:
        game_name = "Rust"

    norm_g = normalize_game_name(game_name)

    # 1. Из кэша farmer
    if farmer and hasattr(farmer, "game_catalogs") and isinstance(farmer.game_catalogs, dict):
        if game_name in farmer.game_catalogs:
            cat = farmer.game_catalogs[game_name]
            if isinstance(cat, dict) and cat.get("all_drops"):
                return cat
        for k, cat in list(farmer.game_catalogs.items()):
            if normalize_game_name(k) == norm_g and isinstance(cat, dict) and cat.get("all_drops"):
                return cat

    # 2. Из любого активного воркера
    if farmer and hasattr(farmer, "active_workers") and isinstance(farmer.active_workers, dict):
        for w in list(farmer.active_workers.values()):
            w_game = getattr(w, "_target_game", "") or ""
            if w_game.lower() == game_name.lower() or normalize_game_name(w_game) == norm_g:
                cat = getattr(w, "_catalog", None)
                if isinstance(cat, dict) and cat.get("all_drops"):
                    if hasattr(farmer, "game_catalogs") and isinstance(farmer.game_catalogs, dict):
                        farmer.game_catalogs[game_name] = cat
                    return cat

    # 3. Из файла catalog.json в папке игры
    try:
        folder = resolve_game_folder(game_name)
        cat_file = folder / "catalog.json"
        if cat_file.exists():
            with open(cat_file, "r", encoding="utf-8") as f:
                cat = json.load(f)
                if isinstance(cat, dict) and cat.get("all_drops"):
                    if farmer and hasattr(farmer, "game_catalogs") and isinstance(farmer.game_catalogs, dict):
                        farmer.game_catalogs[game_name] = cat
                    return cat
    except Exception:
        pass

    # 4. Fallback: собрать список всех когда-либо полученных дропов по всем аккаунтам
    all_known = set()
    if farmer and hasattr(farmer, "state_mgr"):
        try:
            all_states = farmer.state_mgr.get_all_states() if hasattr(farmer.state_mgr, "get_all_states") else {}
            if isinstance(all_states, dict):
                for s in all_states.values():
                    if not s:
                        continue
                    s_game = getattr(s, "target_game", "") or ""
                    if s_game.lower() == game_name.lower() or normalize_game_name(s_game) == norm_g:
                        for d in (getattr(s, "drops_claimed", []) or []):
                            if d is not None:
                                all_known.add(str(d).strip())
                        for d in (getattr(s, "pending_link_drops", []) or []):
                            if d is not None:
                                all_known.add(str(d).strip())
        except Exception:
            pass

    sorted_known = sorted([x for x in all_known if x])
    return {
        "game_name": game_name,
        "total_drops": len(sorted_known) or 22,
        "all_drops": sorted_known,
        "exclusive_drops": {},
        "general_drops": sorted_known,
        "streamer_to_drops": {},
    }


async def handle_account_drops(request: web.Request) -> web.Response:
    """Получить подробную информацию о полученных и недостающих дропах аккаунта со ссылками на стримеров."""
    try:
        user = _get_auth_from_request(request)
        if not user:
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        login = request.query.get("login", "").strip()
        game_param = request.query.get("game", "").strip()
        if not login:
            return web.json_response({"ok": False, "error": "Login required"}, status=400)

        farmer = _farmer_ref
        if not farmer:
            return web.json_response({"ok": False, "error": "Farmer not available"}, status=503)

        login_lower = login.lower()

        # 1. Ищем активного воркера
        active_worker = None
        if hasattr(farmer, "active_workers") and isinstance(farmer.active_workers, dict):
            for l_key, w in list(farmer.active_workers.items()):
                if str(l_key).strip().lower() == login_lower:
                    active_worker = w
                    break

        # 2. Ищем состояние аккаунта:
        state = None
        if active_worker and getattr(active_worker, "_state", None):
            state = active_worker._state

        if not state and hasattr(farmer, "state_mgr"):
            try:
                if game_param and hasattr(farmer.state_mgr, "get"):
                    state = farmer.state_mgr.get(login, game_param)
                elif hasattr(farmer.state_mgr, "get"):
                    state = farmer.state_mgr.get(login)
            except Exception:
                pass

        if not state and hasattr(farmer, "state_mgr") and hasattr(farmer.state_mgr, "get_all_states"):
            try:
                all_states = farmer.state_mgr.get_all_states() or {}
                if isinstance(all_states, dict):
                    for k, s in all_states.items():
                        if str(k).strip().lower() == login_lower:
                            state = s
                            break
            except Exception:
                pass

        game_name = game_param
        if not game_name and state and getattr(state, "target_game", None):
            game_name = state.target_game
        if not game_name and active_worker:
            game_name = getattr(active_worker, "_target_game", None)
        if not game_name:
            game_name = "Rust"

        claimed_drops = []
        if state and getattr(state, "drops_claimed", None):
            for d in state.drops_claimed:
                if d is not None:
                    claimed_drops.append(str(d).strip())

        pending_link_drops = []
        if state and getattr(state, "pending_link_drops", None):
            for d in state.pending_link_drops:
                if d is not None:
                    pending_link_drops.append(str(d).strip())

        # Защита для Arena Breakout: Infinite:
        # На сервере Twitch без привязки забираются ТОЛЬКО первые 3 дропа (<= 120 мин).
        # Если в claimed_drops попали дропы > 120 мин (из старых записей state.json), переносим их в pending_link_drops.
        if "arena breakout" in game_name.lower() or any("skin return" in d.lower() or "breakout" in d.lower() for d in (claimed_drops + pending_link_drops)):
            tier1_keys = ("universal key", "gift box ×1", "gift box x1", "quick kit")
            fixed_claimed = []
            for d in claimed_drops:
                d_low = d.lower()
                is_t1 = any(k in d_low for k in tier1_keys) and not any(h in d_low for h in ("×2", "x2", "×6", "x6", "8 ч", "10 ч", "12 ч", "bundle", "skin"))
                if is_t1:
                    fixed_claimed.append(d)
                else:
                    if d not in pending_link_drops:
                        pending_link_drops.append(d)
            claimed_drops = fixed_claimed

        claimed_set_lower = {d.lower() for d in claimed_drops}
        pending_set_lower = {d.lower() for d in pending_link_drops}

        catalog = {}
        try:
            catalog = _get_catalog_for_game(farmer, game_name) or {}
        except Exception as c_err:
            log.warning(f"Error getting catalog for {game_name}: {c_err}")
            catalog = {}

        raw_all = catalog.get("all_drops") or []
        all_drops = []
        for d in raw_all:
            if d is not None:
                d_str = str(d).strip()
                if d_str and not any(d_str.lower() == x.lower() for x in all_drops):
                    all_drops.append(d_str)

        for c_drop in (claimed_drops + pending_link_drops):
            if c_drop and not any(c_drop.lower() == x.lower() for x in all_drops):
                all_drops.append(c_drop)

        exclusive_map = catalog.get("exclusive_drops") or {}
        if not isinstance(exclusive_map, dict):
            exclusive_map = {}

        current_streamer = ""
        current_streamer_login = ""
        is_actively_watching = False
        active_exclusive_target = ""

        if active_worker:
            is_actively_watching = bool(getattr(active_worker, "is_actively_watching", False))
            if getattr(active_worker, "current_streamer", None):
                current_streamer = str(getattr(active_worker.current_streamer, "display_name", "") or "")
                current_streamer_login = str(getattr(active_worker.current_streamer, "login", "") or "").strip().lower()
                active_exclusive_target = str(getattr(active_worker.current_streamer, "exclusive_drop_name", "") or "").strip().lower()
            if not active_exclusive_target:
                active_exclusive_target = str(getattr(active_worker, "_active_exclusive_target", "") or "").strip().lower()

        catalog_req_mins = catalog.get("drop_required_minutes") or {}
        if not isinstance(catalog_req_mins, dict):
            catalog_req_mins = {}

        worker_prog_map = getattr(active_worker, "_drop_progress_map", {}) if active_worker else {}
        if not isinstance(worker_prog_map, dict):
            worker_prog_map = {}

        state_prog_map = getattr(state, "drop_progress", {}) if state else {}
        if not isinstance(state_prog_map, dict):
            state_prog_map = {}

        # Недостающие предметы
        missing_items = []
        for drop_name in all_drops:
            drop_str = str(drop_name).strip()
            drop_lower = drop_str.lower()
            if drop_lower not in claimed_set_lower:
                streamers = []
                for k, v in exclusive_map.items():
                    if str(k).strip().lower() == drop_lower and isinstance(v, list):
                        streamers = [str(s).strip() for s in v if s]
                        break
                if not streamers:
                    raw_s = exclusive_map.get(drop_str)
                    if isinstance(raw_s, list):
                        streamers = [str(s).strip() for s in raw_s if s]

                if streamers:
                    item_type = "exclusive"
                    primary_streamer = streamers[0]
                    twitch_url = f"https://twitch.tv/{primary_streamer}"
                    streamer_label = f"Стример: {primary_streamer}"
                else:
                    item_type = "general"
                    primary_streamer = ""
                    twitch_url = f"https://twitch.tv/directory/category/{game_name.lower()}"
                    streamer_label = f"Любой стример {game_name}"

                is_now_farming = False
                if is_actively_watching and (current_streamer or current_streamer_login):
                    if active_exclusive_target and drop_lower == active_exclusive_target:
                        is_now_farming = True
                    elif streamers:
                        streamers_lower = [s.lower() for s in streamers]
                        if current_streamer_login in streamers_lower or (current_streamer and current_streamer.lower() in streamers_lower):
                            is_now_farming = True
                    elif not streamers and item_type == "general" and not active_exclusive_target:
                        is_now_farming = True

                # Извлекаем детальный прогресс этого дропа (в минутах и процентах)
                dp = worker_prog_map.get(drop_name) or worker_prog_map.get(drop_str)
                if not dp:
                    for k, v in worker_prog_map.items():
                        if str(k).strip().lower() == drop_lower:
                            dp = v
                            break
                if not dp:
                    dp = state_prog_map.get(drop_name) or state_prog_map.get(drop_str)
                    if not dp:
                        for k, v in state_prog_map.items():
                            if str(k).strip().lower() == drop_lower:
                                dp = v
                                break

                req_m = 0
                for k, v in catalog_req_mins.items():
                    if str(k).strip().lower() == drop_lower:
                        try:
                            req_m = int(v)
                        except Exception:
                            req_m = 0
                        break

                cur_m = 0
                pct = 0.0
                ready_claim = False

                is_pending_link = bool(drop_lower in pending_set_lower)

                if is_pending_link:
                    cur_m = req_m or 60
                    req_m = req_m or 60
                    pct = 100.0
                    ready_claim = False
                elif isinstance(dp, dict):
                    cur_m = dp.get("current_minutes", 0) or 0
                    if dp.get("required_minutes", 0) and dp["required_minutes"] > 0:
                        req_m = dp["required_minutes"]
                    pct = float(dp.get("progress_pct", 0.0) or 0.0)
                    ready_claim = bool(dp.get("is_ready_to_claim", False))
                    if not ready_claim and req_m > 0 and cur_m >= req_m:
                        ready_claim = True
                elif req_m > 0 and state and getattr(state, "total_watch_minutes", 0) > 0:
                    cur_m = min(req_m, state.total_watch_minutes)
                    pct = min(100.0, round(cur_m / req_m * 100.0, 1))
                    if cur_m >= req_m:
                        ready_claim = True

                eta_m = max(0, req_m - cur_m) if req_m > 0 else 0

                missing_items.append({
                    "name": drop_str,
                    "type": item_type,
                    "streamer": primary_streamer,
                    "streamer_label": streamer_label,
                    "streamers": streamers,
                    "url": twitch_url,
                    "is_now_farming": is_now_farming,
                    "current_minutes": cur_m,
                    "required_minutes": req_m,
                    "progress_pct": round(pct, 1),
                    "is_ready_to_claim": ready_claim and not is_pending_link,
                    "is_pending_link": is_pending_link,
                    "eta_minutes": eta_m,
                })

        # Полученные предметы
        claimed_items = []
        for drop_name in claimed_drops:
            drop_str = str(drop_name).strip()
            drop_lower = drop_str.lower()
            streamers = []
            for k, v in exclusive_map.items():
                if str(k).strip().lower() == drop_lower and isinstance(v, list):
                    streamers = [str(s).strip() for s in v if s]
                    break
            primary_streamer = streamers[0] if streamers else ""

            req_m = 0
            for k, v in catalog_req_mins.items():
                if str(k).strip().lower() == drop_lower:
                    try:
                        req_m = int(v)
                    except Exception:
                        req_m = 0
                    break

            claimed_items.append({
                "name": drop_str,
                "streamer": primary_streamer,
                "current_minutes": req_m,
                "required_minutes": req_m,
                "progress_pct": 100.0,
                "is_ready_to_claim": False,
                "is_claimed": True,
            })

        total_drops = getattr(state, "drops_total", 0) if state else 0
        if not isinstance(total_drops, int) or total_drops <= 0:
            total_drops = len(all_drops) or (len(claimed_items) + len(missing_items))
        if total_drops < (len(claimed_items) + len(pending_link_drops)):
            total_drops = len(claimed_items) + len(pending_link_drops)

        is_complete = bool(getattr(state, "is_complete", False)) if state else (len(claimed_items) >= total_drops and total_drops > 0)
        pending_link_count = len(pending_link_drops)

        return web.json_response({
            "ok": True,
            "login": login,
            "game": game_name,
            "claimed_count": len(claimed_items),
            "total_count": total_drops,
            "missing_count": len(missing_items),
            "pending_link_count": pending_link_count,
            "is_complete": is_complete,
            "current_streamer": current_streamer,
            "missing": missing_items,
            "claimed": claimed_items,
        })
    except Exception as e:
        import traceback
        log.error(f"[ACCOUNT_DROPS ERROR] {e}\n{traceback.format_exc()}")
        return web.json_response({"ok": False, "error": f"Ошибка сервера: {e}"}, status=500)


async def handle_export_ready(request: web.Request) -> web.Response:
    """Экспорт готовых аккаунтов (22/22) для указанной игры в виде .txt файла."""
    try:
        user = _get_auth_from_request(request)
        if not user:
            return web.Response(status=401, text="Unauthorized")

        game_name = request.query.get("game", "").strip()
        if not game_name:
            return web.Response(
                status=400,
                text="Ошибка: игра не выбрана. Пожалуйста, укажите нужную игру.\n",
                content_type="text/plain",
                charset="utf-8"
            )
        farmer = _farmer_ref

        # Находим все логины со статусом готов / 22/22
        ready_logins = set()

        # 1. Из state_mgr
        norm_g = normalize_game_name(game_name)
        if farmer and hasattr(farmer, "state_mgr"):
            try:
                all_states = farmer.state_mgr.get_all_states()
                for login, s in all_states.items():
                    s_game = getattr(s, "target_game", None) or ""
                    if s_game.lower() == game_name.lower() or normalize_game_name(s_game) == norm_g:
                        req_drops = getattr(s, "drops_total", 0) or 0
                        claimed = getattr(s, "drops_claimed", [])
                        claimed_cnt = len(claimed) if isinstance(claimed, (list, set)) else int(claimed or 0)
                        if (req_drops > 0 and claimed_cnt >= req_drops) or (getattr(s, "is_complete", False) and claimed_cnt > 0):
                            ready_logins.add(login.lower())
            except Exception as e_mgr:
                log.warning(f"[EXPORT READY] Ошибка чтения state_mgr: {e_mgr}")

        # 2. Из farmer.all_accounts
        if farmer and hasattr(farmer, "all_accounts"):
            try:
                for a in farmer.all_accounts:
                    a_game = getattr(a, "target_game", None) or ""
                    if a_game.lower() == game_name.lower() or normalize_game_name(a_game) == norm_g:
                        req_drops = getattr(a, "drops_total", 0) or 0
                        claimed = getattr(a, "drops_claimed", 0)
                        claimed_cnt = len(claimed) if isinstance(claimed, (list, set)) else int(claimed or 0)
                        if (req_drops > 0 and claimed_cnt >= req_drops) or (getattr(a, "is_complete", False) and claimed_cnt > 0):
                            ready_logins.add(a.login.lower())
            except Exception as e_acc:
                log.warning(f"[EXPORT READY] Ошибка чтения all_accounts: {e_acc}")

        # 3. Из файлов state.json
        for st_path in [resolve_game_folder(game_name) / "state.json", Path(GAMES_DIR) / game_name / "state.json", Path("state.json")]:
            if st_path.exists():
                try:
                    with open(st_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if isinstance(data, dict):
                            for acc_log, item in data.items():
                                if isinstance(item, dict):
                                    g = item.get("target_game") or ""
                                    if g.lower() == game_name.lower() or normalize_game_name(g) == norm_g:
                                        d_total = item.get("drops_total") or 0
                                        d_claimed = item.get("drops_claimed") or []
                                        c_cnt = len(d_claimed) if isinstance(d_claimed, list) else int(d_claimed or 0)
                                        if (d_total > 0 and c_cnt >= d_total) or (item.get("is_complete") and c_cnt > 0):
                                            ready_logins.add(acc_log.lower())
                except Exception:
                    pass

        collected_lines = []
        seen_collected = set()

        # 1. Из games/<game>/ready_for_sale.txt
        ready_file = resolve_game_folder(game_name) / "ready_for_sale.txt"
        file_had_duplicates = False
        if ready_file.exists():
            with open(ready_file, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#") and not stripped.startswith("="):
                        parts = stripped.split(":")
                        acc_login = parts[1].strip().lower() if len(parts) >= 2 else parts[0].strip().lower()
                        if acc_login not in seen_collected:
                            seen_collected.add(acc_login)
                            collected_lines.append(stripped)
                        else:
                            file_had_duplicates = True

            # Если в ready_for_sale.txt были дубликаты, сразу перезаписываем чистый файл на диске!
            if file_had_duplicates:
                try:
                    with open(ready_file, "w", encoding="utf-8") as f:
                        for cl in collected_lines:
                            f.write(cl + "\n")
                    log.info(f"[READY_FILE] Файл {ready_file} очищен от дубликатов на диске!")
                except Exception as err:
                    log.warning(f"Ошибка перезаписи {ready_file}: {err}")

        # Проверяем и очищаем корневой ready_for_sale.txt, если он существует
        root_ready = Path("ready_for_sale.txt")
        if root_ready.exists() and root_ready.resolve() != ready_file.resolve():
            clean_root = []
            seen_r = set()
            root_dup = False
            try:
                with open(root_ready, "r", encoding="utf-8") as f:
                    for line in f:
                        s = line.strip()
                        if s and not s.startswith("#") and not s.startswith("="):
                            parts = s.split(":")
                            key = parts[1].strip().lower() if len(parts) >= 2 else parts[0].strip().lower()
                            if key not in seen_r:
                                seen_r.add(key)
                                clean_root.append(s)
                            else:
                                root_dup = True
                if root_dup:
                    with open(root_ready, "w", encoding="utf-8") as f:
                        for cl in clean_root:
                            f.write(cl + "\n")
            except Exception:
                pass

        # 2. Из games/<game>/accounts.txt
        game_acc_file = Path(GAMES_DIR) / game_name / "accounts.txt"
        if game_acc_file.exists():
            with open(game_acc_file, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#") and not stripped.startswith("="):
                        parts = stripped.split(":")
                        acc_login = parts[1].strip().lower() if len(parts) >= 2 else parts[0].strip().lower()
                        if acc_login in ready_logins and acc_login not in seen_collected:
                            seen_collected.add(acc_login)
                            collected_lines.append(stripped)

        # 3. Fallback: корневой accounts.txt
        if len(collected_lines) < len(ready_logins):
            root_acc_file = Path("accounts.txt")
            if root_acc_file.exists():
                with open(root_acc_file, "r", encoding="utf-8") as f:
                    for line in f:
                        stripped = line.strip()
                        if stripped and not stripped.startswith("#") and not stripped.startswith("="):
                            parts = stripped.split(":")
                            acc_login = parts[1].strip().lower() if len(parts) >= 2 else parts[0].strip().lower()
                            if acc_login in ready_logins and acc_login not in seen_collected:
                                seen_collected.add(acc_login)
                                collected_lines.append(stripped)

        # 4. Если логин в ready_logins, но в файлах строк не нашлось, добавляем строку с логином
        for r_log in ready_logins:
            if r_log not in seen_collected:
                seen_collected.add(r_log)
                collected_lines.append(f"{r_log}:ready")

        if not collected_lines:
            return web.Response(
                status=404,
                text=f"Для игры «{game_name}» нет готовых аккаунтов для скачивания.\n",
                content_type="text/plain",
                charset="utf-8"
            )

        export_format = request.query.get("format", "full").strip().lower()
        if export_format in ("simple", "login_pass", "login_password", "short", "credentials"):
            def _to_login_pass(l_str: str) -> str:
                s = l_str.strip()
                if not s or s.startswith("#") or s.startswith("="):
                    return s
                pts = s.split(":")
                # Если в начале email (содержит @): email:login:password:...
                if len(pts) >= 3 and "@" in pts[0]:
                    return f"{pts[1].strip()}:{pts[2].strip()}"
                # Если в начале login: login:password:...
                elif len(pts) >= 2:
                    return f"{pts[0].strip()}:{pts[1].strip()}"
                return s

            final_lines = [_to_login_pass(line) for line in collected_lines]
            filename = f"ready_{game_name}_login_pass.txt"
        else:
            final_lines = collected_lines
            filename = f"ready_{game_name}_full.txt"

        content = "\n".join(final_lines)
        if content:
            content += "\n"

        return web.Response(
            text=content,
            content_type="text/plain",
            charset="utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"'
            }
        )
    except Exception as e:
        log.error(f"[EXPORT READY ERROR] Ошибка при экспорте готовых аккаунтов: {e}")
        return web.Response(
            text=f"Ошибка при экспорте готовых аккаунтов: {e}\n",
            status=500,
            content_type="text/plain",
            charset="utf-8"
        )


async def handle_add_accounts(request: web.Request) -> web.Response:
    """Добавить новые аккаунты для выбранной игры."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    game_name = str(body.get("game", "Rust")).strip() or "Rust"
    raw_data = str(body.get("data", "")).strip()
    if not raw_data:
        return web.json_response({"ok": False, "error": "Данные аккаунтов пустые"}, status=400)

    lines = [line.strip() for line in raw_data.splitlines() if line.strip() and not line.startswith("#") and not line.startswith("=")]
    if not lines:
        return web.json_response({"ok": False, "error": "Нет валидных строк с аккаунтами"}, status=400)

    folder = resolve_game_folder(game_name)
    folder.mkdir(parents=True, exist_ok=True)
    acc_file = folder / "accounts.txt"

    # Сохраняем catalog.json с официальным именем игры
    cat_file = folder / "catalog.json"
    if not cat_file.exists():
        try:
            with open(cat_file, "w", encoding="utf-8") as f_cat:
                json.dump({"game_name": game_name}, f_cat, ensure_ascii=False, indent=2)
        except Exception:
            pass

    existing_logins = set()
    if acc_file.exists():
        with open(acc_file, "r", encoding="utf-8") as f:
            for l in f:
                p = l.strip().split(":")
                if len(p) >= 2:
                    existing_logins.add(p[1].strip().lower())
                elif len(p) == 1 and p[0].strip():
                    existing_logins.add(p[0].strip().lower())

    new_lines = []
    new_accounts = []

    for line in lines:
        acc = Account.from_line(line)
        if not acc:
            # Гибкий парсинг: email:login:pass:token:... или login:pass:token:...
            p = line.split(":")
            if len(p) >= 4 and "@" in p[0]:
                acc = Account(
                    email=p[0],
                    login=p[1],
                    password=p[2],
                    oauth_token=p[3],
                    user_id=p[4] if len(p) > 4 else "",
                    device_id=p[5] if len(p) > 5 else "",
                )
            elif len(p) >= 3 and "@" not in p[0]:
                acc = Account(
                    email="",
                    login=p[0],
                    password=p[1],
                    oauth_token=p[2],
                    user_id=p[3] if len(p) > 3 else "",
                    device_id=p[4] if len(p) > 4 else "",
                )
        if acc:
            acc_log_lower = acc.login.lower()
            if acc_log_lower not in existing_logins:
                existing_logins.add(acc_log_lower)
                new_lines.append(line)
                acc.target_game = game_name
                acc.ready_file = str(folder / "ready_for_sale.txt")
                acc.state_file = str(folder / "state.json")
                acc.game_dir = str(folder)
                new_accounts.append(acc)

    if not new_lines:
        return web.json_response({"ok": False, "error": "Все указанные аккаунты уже есть в файле"}, status=400)

    with open(acc_file, "a", encoding="utf-8") as f:
        for nl in new_lines:
            f.write(f"\n{nl}")

    farmer = _farmer_ref
    if farmer:
        if hasattr(farmer, "_known_account_keys"):
            for acc in new_accounts:
                farmer._known_account_keys.add((acc.login.lower(), (acc.target_game or "").lower()))

        if hasattr(farmer, "ensure_game_proxy_manager"):
            farmer.ensure_game_proxy_manager(game_name)

        if hasattr(farmer, "all_accounts"):
            farmer.all_accounts.extend(new_accounts)
            farmer.total_accounts_count = len(farmer.all_accounts)

        if hasattr(farmer, "account_queue"):
            for acc in new_accounts:
                farmer.account_queue.put_nowait(acc)

        if hasattr(farmer, "_ensure_worker_slots"):
            farmer._ensure_worker_slots()

        if hasattr(farmer, "_sync_stats"):
            farmer._sync_stats()

        log.success(f"[ВЕБ-ПАНЕЛЬ] Добавлено {len(new_accounts)} новых аккаунтов в игру '{game_name}' и поставлено в очередь")

    return web.json_response({
        "ok": True,
        "added": len(new_accounts),
        "message": f"Успешно добавлено {len(new_accounts)} аккаунтов для {game_name}"
    })


async def handle_cancel_farm(request: web.Request) -> web.Response:
    """
    Отменить фарм игры (или конкретного аккаунта) и вернуть аккаунты назад в общий пул (accounts_pool.txt).
    """
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    game_name = str(body.get("game", "")).strip()
    target_login = str(body.get("login", "")).strip().lower()
    return_to_pool = bool(body.get("return_to_pool", True))

    if not game_name:
        return web.json_response({"ok": False, "error": "Не указана игра для отмены фарма"}, status=400)

    folder = resolve_game_folder(game_name)
    safe_folder = folder.name
    norm_game = normalize_game_name(game_name)
    acc_file = folder / "accounts.txt"

    farmer = _farmer_ref

    # 1. Считываем все исходные строки аккаунтов из файла игры (если он есть)
    raw_lines = []
    if acc_file.exists():
        try:
            with open(acc_file, "r", encoding="utf-8") as f:
                for line in f:
                    cl = line.strip()
                    if cl and not cl.startswith(("#", "=")):
                        raw_lines.append(cl)
        except Exception as e:
            log.error(f"[ОТМЕНА ФАРМА] Ошибка чтения {acc_file}: {e}")

    # Сопоставляем логины со строками
    login_to_line = {}
    for line in raw_lines:
        acc_obj = Account.from_line(line)
        if acc_obj:
            login_to_line[acc_obj.login.lower()] = line
        else:
            parts = line.split(":")
            if len(parts) >= 2 and "@" in parts[0]:
                login_to_line[parts[1].strip().lower()] = line
            elif len(parts) >= 1 and parts[0].strip():
                login_to_line[parts[0].strip().lower()] = line

    # Если в файле аккаунтов не было или их меньше, чем в памяти farmer
    if farmer and hasattr(farmer, "all_accounts"):
        for a in farmer.all_accounts:
            if normalize_game_name(a.target_game or "") == norm_game:
                l_low = a.login.lower()
                if l_low not in login_to_line:
                    login_to_line[l_low] = f"{a.email}:{a.login}:{a.password}:{a.oauth_token}:{a.user_id}:{a.device_id}"

    # Определяем список логинов для отмены
    if target_login:
        cancelled_logins = [l for l in login_to_line.keys() if l == target_login]
        if not cancelled_logins:
            cancelled_logins = [target_login]
    else:
        cancelled_logins = list(login_to_line.keys())

    if not cancelled_logins:
        # Также проверяем активных воркеров
        if farmer and hasattr(farmer, "active_workers"):
            for l_w, w in list(farmer.active_workers.items()):
                w_game = (getattr(w, "_target_game", "") or "").strip()
                if not w_game and getattr(w, "account", None) is not None:
                    w_game = (w.account.target_game or "").strip()
                if normalize_game_name(w_game) == norm_game:
                    cancelled_logins.append(l_w.lower())

    if not cancelled_logins and farmer and hasattr(farmer, "state_mgr"):
        # Последний шанс: состояние могло сохраниться под другим именем папки
        try:
            states = farmer.state_mgr.get_all_states()
        except Exception:
            states = {}
        for s_login, st in states.items():
            if normalize_game_name(getattr(st, "target_game", "") or "") == norm_game:
                cancelled_logins.append(s_login.lower())

    if not cancelled_logins:
        return web.json_response({
            "ok": False,
            "error": f"Для игры '{game_name}' не найдено аккаунтов для отмены"
        }, status=400)

    cancelled_set = {l.lower() for l in cancelled_logins}

    # 2. Останавливаем активных воркеров для этих аккаунтов
    if farmer and hasattr(farmer, "active_workers"):
        for login_str, worker in list(farmer.active_workers.items()):
            if login_str.lower() in cancelled_set:
                try:
                    worker._cancelled = True
                    await worker.stop(cancelled=True)
                except Exception as e:
                    log.error(f"[ОТМЕНА ФАРМА] Ошибка остановки воркера {login_str}: {e}")
                
                # Освобождаем прокси
                p_mgr = farmer.get_proxy_manager(game_name)
                if p_mgr:
                    try:
                        p_mgr.release(login_str)
                    except Exception:
                        pass
                farmer.active_workers.pop(login_str, None)
                log.clear_account_statuses(login_str)

    # 3. Удаляем аккаунты из очереди farmer.account_queue
    if farmer and hasattr(farmer, "account_queue"):
        new_q = asyncio.Queue()
        while not farmer.account_queue.empty():
            try:
                queued_acc = farmer.account_queue.get_nowait()
                farmer.account_queue.task_done()
                if queued_acc.login.lower() not in cancelled_set:
                    new_q.put_nowait(queued_acc)
            except asyncio.QueueEmpty:
                break
        farmer.account_queue = new_q

    # 4. Удаляем из farmer.all_accounts и farmer._known_account_keys
    if farmer and hasattr(farmer, "all_accounts"):
        farmer.all_accounts = [
            a for a in farmer.all_accounts
            if not (a.login.lower() in cancelled_set and normalize_game_name(a.target_game or "") == norm_game)
        ]
        farmer.total_accounts_count = len(farmer.all_accounts)

    if farmer and hasattr(farmer, "_known_account_keys"):
        farmer._known_account_keys = {
            k for k in farmer._known_account_keys
            if not (k[0].lower() in cancelled_set and normalize_game_name(k[1]) == norm_game)
        }

    if farmer and hasattr(farmer, "account_proxy_map"):
        for l_c in cancelled_set:
            farmer.account_proxy_map.pop(l_c, None)

    # 5. Возвращаем аккаунты в общий пул (accounts_pool.txt)
    lines_to_return = []
    for l_c in cancelled_set:
        line_str = login_to_line.get(l_c)
        if line_str:
            lines_to_return.append(line_str)

    added_to_pool = 0
    total_pool = _get_accounts_pool_count()
    if return_to_pool and lines_to_return:
        added_to_pool, total_pool = _add_to_accounts_pool("\n".join(lines_to_return))

    # 6. Обновляем или удаляем файл accounts.txt игры
    if acc_file.exists():
        try:
            if target_login:
                remaining_lines = [
                    l for l in raw_lines
                    if not any(l == login_to_line.get(c_l) for c_l in cancelled_set)
                ]
                with open(acc_file, "w", encoding="utf-8") as f:
                    for rl in remaining_lines:
                        f.write(rl + "\n")
            else:
                acc_file.unlink(missing_ok=True)
        except Exception as e:
            log.error(f"[ОТМЕНА ФАРМА] Ошибка обновления {acc_file}: {e}")

    # Очищаем состояние в StateManager и на диске
    if farmer and hasattr(farmer, "state_mgr"):
        game_mgr = farmer.state_mgr.managers.get(game_name) or farmer.state_mgr.managers.get(safe_folder)
        if not target_login:
            if game_mgr:
                game_mgr._states.clear()
            farmer.state_mgr.managers.pop(game_name, None)
            farmer.state_mgr.managers.pop(safe_folder, None)
            for c_l in cancelled_set:
                farmer.state_mgr.root_manager._states.pop(c_l, None)
        else:
            if game_mgr:
                for c_l in cancelled_set:
                    game_mgr._states.pop(c_l, None)
                game_mgr.save()
            for c_l in cancelled_set:
                farmer.state_mgr.root_manager._states.pop(c_l, None)

    if not target_login:
        state_file = folder / "state.json"
        if state_file.exists():
            try:
                state_file.unlink(missing_ok=True)
            except Exception:
                pass
        # Если в папке игры нет пользовательских файлов (прокси или готовых аккаунтов), удаляем саму папку
        has_user_files = any((folder / fname).exists() for fname in ("proxies.txt", "proxyes.txt", "ready_for_sale.txt"))
        if folder.exists() and not has_user_files:
            try:
                import shutil
                shutil.rmtree(folder, ignore_errors=True)
            except Exception as e:
                log.warning(f"[ОТМЕНА ФАРМА] Ошибка удаления папки {folder}: {e}")

    # 7. Синхронизируем статистику
    if farmer and hasattr(farmer, "_sync_stats"):
        farmer._sync_stats()

    log.warning(
        f"[ОТМЕНА ФАРМА] Фарм игры '{game_name}' отменён ({len(cancelled_set)} аккаунтов). "
        f"Возвращено в общий пул: {added_to_pool} (всего в пуле: {total_pool})."
    )

    return web.json_response({
        "ok": True,
        "game": game_name,
        "cancelled_count": len(cancelled_set),
        "returned_to_pool": added_to_pool,
        "total_in_pool": total_pool,
        "message": f"Фарм игры '{game_name}' успешно отменён! Возвращено в пул: {added_to_pool} аккаунтов (всего в пуле: {total_pool})."
    })


async def handle_delete_account(request: web.Request) -> web.Response:
    """
    Полное удаление аккаунта отовсюду:
    1. Из ready_for_sale.txt (в корне и в папках игр games/<Game>/ready_for_sale.txt)
    2. Из accounts.txt (в корне и в папках игр games/<Game>/accounts.txt)
    3. Из accounts_pool.txt (общий пул)
    4. Из state.json (в корне и во всех папках игр)
    5. Из памяти работающего бота farmer:
       - остановка воркера (если сейчас онлайн/фармит)
       - удаление из active_workers, account_queue, all_accounts, _known_account_keys, account_proxy_map
       - удаление из state_mgr (root_manager и всех game managers)
    6. Из результатов чекера (_checker_state)
    """
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    try:
        target_login = str(body.get("login", "")).strip().lower()
        game_name = str(body.get("game", "")).strip()

        if not target_login:
            return web.json_response({"ok": False, "error": "Не указан логин аккаунта"}, status=400)

        total_txt_removed = 0

        def _remove_login_from_txt(f_path: Path, login_val: str) -> int:
            if not f_path.exists() or not f_path.is_file():
                return 0
            try:
                with open(f_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                new_lines = []
                rem = 0
                for l in lines:
                    acc = parse_account_line(l)
                    if acc and acc.get("login", "").strip().lower() == login_val:
                        rem += 1
                        continue
                    s_line = l.strip()
                    if s_line and not s_line.startswith(('#', '=')):
                        parts = s_line.split(":")
                        if len(parts) >= 2 and "@" in parts[0] and parts[1].strip().lower() == login_val:
                            rem += 1
                            continue
                        if len(parts) >= 1 and parts[0].strip().lower() == login_val:
                            rem += 1
                            continue
                    new_lines.append(l)
                if rem > 0:
                    with open(f_path, "w", encoding="utf-8") as f:
                        f.writelines(new_lines)
                return rem
            except Exception as e:
                log.error(f"[DELETE ACC] Ошибка удаления из {f_path}: {e}")
                return 0

        def _remove_login_from_state(f_path: Path, login_val: str) -> bool:
            if not f_path.exists() or not f_path.is_file():
                return False
            try:
                with open(f_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    return False
                matches = [k for k in data.keys() if str(k).strip().lower() == login_val]
                if matches:
                    for k in matches:
                        data.pop(k, None)
                    with open(f_path, "w", encoding="utf-8") as f:
                        json.dump(data, f, indent=2, ensure_ascii=False)
                    return True
            except Exception as e:
                log.error(f"[DELETE ACC] Ошибка удаления из state {f_path}: {e}")
            return False

        # 1. Очищаем все текстовые файлы (ready_for_sale, accounts, accounts_pool)
        txt_files_to_check = [
            Path(READY_FILE),
            Path("ready_for_sale.txt"),
            Path(ACCOUNTS_FILE),
            Path("accounts.txt"),
            Path(ACCOUNTS_POOL_FILE),
            Path("accounts_pool.txt"),
        ]

        games_dir = Path(GAMES_DIR)
        if games_dir.exists():
            for g_folder in games_dir.iterdir():
                if g_folder.is_dir():
                    txt_files_to_check.append(g_folder / "ready_for_sale.txt")
                    txt_files_to_check.append(g_folder / "accounts.txt")

        seen_txt_paths = set()
        for tf in txt_files_to_check:
            try:
                r_tf = tf.resolve()
                if r_tf not in seen_txt_paths:
                    seen_txt_paths.add(r_tf)
                    cnt = _remove_login_from_txt(tf, target_login)
                    total_txt_removed += cnt
            except Exception:
                pass

        # 2. Очищаем все state.json файлы
        state_files_to_check = [
            Path(STATE_FILE),
            Path("state.json"),
        ]
        if games_dir.exists():
            for g_folder in games_dir.iterdir():
                if g_folder.is_dir():
                    state_files_to_check.append(g_folder / "state.json")

        seen_state_paths = set()
        for sf in state_files_to_check:
            try:
                r_sf = sf.resolve()
                if r_sf not in seen_state_paths:
                    seen_state_paths.add(r_sf)
                    _remove_login_from_state(sf, target_login)
            except Exception:
                pass

        # 3. Очищаем состояние в памяти бота farmer
        farmer = _farmer_ref
        if farmer:
            # Останавливаем воркера если активен
            if hasattr(farmer, "active_workers") and isinstance(farmer.active_workers, dict):
                for l_key, worker in list(farmer.active_workers.items()):
                    if str(l_key).strip().lower() == target_login:
                        try:
                            worker._cancelled = True
                            await worker.stop(cancelled=True)
                        except Exception as e:
                            log.error(f"[DELETE ACC] Ошибка остановки воркера {l_key}: {e}")
                        g_name = getattr(worker, "_target_game", "") or game_name
                        p_mgr = farmer.get_proxy_manager(g_name) if hasattr(farmer, "get_proxy_manager") else None
                        if p_mgr:
                            try:
                                p_mgr.release(l_key)
                            except Exception:
                                pass
                        farmer.active_workers.pop(l_key, None)
                        if hasattr(log, "clear_account_statuses"):
                            log.clear_account_statuses(l_key)

            # Удаляем из очереди ожидания
            if hasattr(farmer, "account_queue"):
                new_q = asyncio.Queue()
                while not farmer.account_queue.empty():
                    try:
                        q_acc = farmer.account_queue.get_nowait()
                        farmer.account_queue.task_done()
                        if getattr(q_acc, "login", "").strip().lower() != target_login:
                            new_q.put_nowait(q_acc)
                    except asyncio.QueueEmpty:
                        break
                farmer.account_queue = new_q

            # Удаляем из all_accounts и _known_account_keys
            if hasattr(farmer, "all_accounts"):
                farmer.all_accounts = [
                    a for a in farmer.all_accounts
                    if getattr(a, "login", "").strip().lower() != target_login
                ]
                farmer.total_accounts_count = len(farmer.all_accounts)

            if hasattr(farmer, "_known_account_keys"):
                farmer._known_account_keys = {
                    k for k in farmer._known_account_keys
                    if not (k[0].strip().lower() == target_login)
                }

            if hasattr(farmer, "account_proxy_map"):
                for k in list(farmer.account_proxy_map.keys()):
                    if k.strip().lower() == target_login:
                        farmer.account_proxy_map.pop(k, None)

            # Удаляем из StateManager
            if hasattr(farmer, "state_mgr"):
                sm = farmer.state_mgr
                if hasattr(sm, "root_manager") and hasattr(sm.root_manager, "_states"):
                    for k in list(sm.root_manager._states.keys()):
                        if k.strip().lower() == target_login:
                            sm.root_manager._states.pop(k, None)
                    try:
                        sm.root_manager.save()
                    except Exception:
                        pass
                if hasattr(sm, "managers") and isinstance(sm.managers, dict):
                    for gm in sm.managers.values():
                        if hasattr(gm, "_states"):
                            for k in list(gm._states.keys()):
                                if k.strip().lower() == target_login:
                                    gm._states.pop(k, None)
                            try:
                                gm.save()
                            except Exception:
                                pass

            if hasattr(farmer, "_sync_stats"):
                farmer._sync_stats()

        # 4. Очищаем из результатов чекера (_checker_state)
        global _checker_state
        if _checker_state and "results" in _checker_state:
            orig_res_len = len(_checker_state["results"])
            _checker_state["results"] = [
                r for r in _checker_state["results"]
                if str(r.get("login", "")).strip().lower() != target_login
            ]
            diff = orig_res_len - len(_checker_state["results"])
            if diff > 0:
                _checker_state["checked"] = max(0, _checker_state.get("checked", 0) - diff)
                _checker_state["total"] = max(0, _checker_state.get("total", 0) - diff)
            if "verified_accounts" in _checker_state:
                _checker_state["verified_accounts"] = [
                    line for line in _checker_state["verified_accounts"]
                    if target_login not in line.lower()
                ]

        log.warning(f"[DELETE ACC] Аккаунт '{target_login}' полностью удален отовсюду (файлы: {total_txt_removed} строк, состояние, память).")
        return web.json_response({
            "ok": True,
            "login": target_login,
            "removed_lines": total_txt_removed,
            "message": f"Аккаунт '{target_login}' успешно удалён отовсюду"
        })
    except Exception as e:
        import traceback
        log.error(f"[DELETE ACC ERROR] {e}\n{traceback.format_exc()}")
        return web.json_response({"ok": False, "error": f"Ошибка сервера: {e}"}, status=500)


async def handle_delete_game(request: web.Request) -> web.Response:
    """
    Удалить игру полностью: остановить воркеров (если есть), удалить папку games/<GameName> и очистить состояние.
    """
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    game_name = str(body.get("game", "")).strip()
    if not game_name:
        return web.json_response({"ok": False, "error": "Не указано название игры"}, status=400)

    safe_folder = sanitize_folder_name(game_name)
    folder = Path(GAMES_DIR) / safe_folder

    farmer = _farmer_ref

    # 1. Останавливаем воркеров этой игры
    if farmer and hasattr(farmer, "active_workers"):
        for login_str, worker in list(farmer.active_workers.items()):
            w_game = (getattr(worker, "_target_game", "") or "").lower()
            if w_game == game_name.lower() or w_game == safe_folder.lower():
                try:
                    worker._cancelled = True
                    await worker.stop(cancelled=True)
                except Exception as e:
                    log.error(f"[УДАЛЕНИЕ ИГРЫ] Ошибка остановки воркера {login_str}: {e}")
                
                p_mgr = farmer.get_proxy_manager(game_name)
                if p_mgr:
                    try:
                        p_mgr.release(login_str)
                    except Exception:
                        pass
                farmer.active_workers.pop(login_str, None)
                log.clear_account_statuses(login_str)

    # 2. Очищаем очередь farmer.account_queue от аккаунтов этой игры
    if farmer and hasattr(farmer, "account_queue"):
        new_q = asyncio.Queue()
        while not farmer.account_queue.empty():
            try:
                queued_acc = farmer.account_queue.get_nowait()
                farmer.account_queue.task_done()
                q_game = (queued_acc.target_game or "").lower()
                if q_game != game_name.lower() and q_game != safe_folder.lower():
                    new_q.put_nowait(queued_acc)
            except asyncio.QueueEmpty:
                break
        farmer.account_queue = new_q

    # 3. Удаляем из farmer.all_accounts и farmer._known_account_keys
    if farmer and hasattr(farmer, "all_accounts"):
        farmer.all_accounts = [
            a for a in farmer.all_accounts
            if not ((a.target_game or "").lower() in (game_name.lower(), safe_folder.lower()))
        ]
        farmer.total_accounts_count = len(farmer.all_accounts)

    if farmer and hasattr(farmer, "_known_account_keys"):
        farmer._known_account_keys = {
            k for k in farmer._known_account_keys
            if k[1].lower() not in (game_name.lower(), safe_folder.lower())
        }

    # 4. Очищаем StateManager
    if farmer and hasattr(farmer, "state_mgr"):
        game_mgr = farmer.state_mgr.managers.get(game_name) or farmer.state_mgr.managers.get(safe_folder)
        if game_mgr:
            game_mgr._states.clear()
        farmer.state_mgr.managers.pop(game_name, None)
        farmer.state_mgr.managers.pop(safe_folder, None)

    # 5. Очищаем кэш каталога
    if farmer and hasattr(farmer, "game_catalogs"):
        farmer.game_catalogs.pop(game_name, None)
        farmer.game_catalogs.pop(safe_folder, None)

    # 6. Удаляем папку игры с диска
    deleted_folder = False
    if folder.exists():
        try:
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
            deleted_folder = True
            log.warning(f"[УДАЛЕНИЕ ИГРЫ] Папка игры '{safe_folder}' ({folder}) полностью удалена с диска!")
        except Exception as e:
            log.error(f"[УДАЛЕНИЕ ИГРЫ] Ошибка удаления папки {folder}: {e}")

    # 7. Синхронизируем статистику
    if farmer and hasattr(farmer, "_sync_stats"):
        farmer._sync_stats()

    return web.json_response({
        "ok": True,
        "game": game_name,
        "folder_deleted": deleted_folder,
        "message": f"Игра '{game_name}' и её папка успешно удалены!"
    })


async def handle_add_proxies(request: web.Request) -> web.Response:
    """Добавить новые прокси для выбранной игры."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    game_name = str(body.get("game", "Rust")).strip() or "Rust"
    raw_data = str(body.get("data", "")).strip()
    if not raw_data:
        return web.json_response({"ok": False, "error": "Данные прокси пустые"}, status=400)

    lines = [line.strip() for line in raw_data.splitlines() if line.strip() and not line.startswith("#")]
    if not lines:
        return web.json_response({"ok": False, "error": "Нет валидных строк с прокси"}, status=400)

    if TOTAL_PROXY_MODE:
        proxy_file = Path(PROXIES_FILE)
    else:
        safe_folder = sanitize_folder_name(game_name)
        folder = Path(GAMES_DIR) / safe_folder
        folder.mkdir(parents=True, exist_ok=True)
        proxy_file = folder / "proxies.txt"

    existing_proxies = set()
    if proxy_file.exists():
        with open(proxy_file, "r", encoding="utf-8") as f:
            for l in f:
                cl = l.strip()
                if cl:
                    existing_proxies.add(cl)

    new_proxies = [p for p in lines if p not in existing_proxies]
    if not new_proxies:
        return web.json_response({"ok": False, "error": "Все указанные прокси уже есть в файле"}, status=400)

    with open(proxy_file, "a", encoding="utf-8") as f:
        for np in new_proxies:
            f.write(f"\n{np}")

    farmer = _farmer_ref
    if farmer:
        p_mgr = farmer.get_proxy_manager(game_name)
        if p_mgr:
            p_mgr.add_proxies(new_proxies)
        if hasattr(farmer, "_ensure_worker_slots"):
            farmer._ensure_worker_slots()
        log.success(f"[ВЕБ-ПАНЕЛЬ] Добавлено {len(new_proxies)} новых прокси для '{game_name}'")

    return web.json_response({
        "ok": True,
        "added": len(new_proxies),
        "message": f"Успешно добавлено {len(new_proxies)} прокси для {game_name}"
    })


def _get_accounts_pool_count() -> int:
    """Получить текущее количество валидных аккаунтов в общем пуле (accounts_pool.txt)."""
    pool_file = Path(ACCOUNTS_POOL_FILE)
    if not pool_file.exists():
        return 0
    try:
        with open(pool_file, "r", encoding="utf-8") as f:
            return sum(1 for line in f if line.strip() and not line.strip().startswith(('#', '=')))
    except Exception:
        return 0


def _pop_from_accounts_pool(count: int) -> tuple:
    """
    Извлечь count валидных аккаунтов из начала общего пула и удалить их из файла.
    Возвращает (список_извлеченных_строк, количество_оставшихся_аккаунтов).
    """
    if count <= 0:
        return [], _get_accounts_pool_count()

    pool_file = Path(ACCOUNTS_POOL_FILE)
    if not pool_file.exists():
        return [], 0

    try:
        with open(pool_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception as e:
        log.error(f"[ПУЛ] Ошибка чтения {ACCOUNTS_POOL_FILE}: {e}")
        return [], 0

    popped = []
    remaining_lines = []

    for line in lines:
        stripped = line.strip()
        if len(popped) < count and stripped and not stripped.startswith(('#', '=')):
            popped.append(stripped)
        else:
            remaining_lines.append(line)

    try:
        with open(pool_file, "w", encoding="utf-8") as f:
            f.writelines(remaining_lines)
    except Exception as e:
        log.error(f"[ПУЛ] Ошибка перезаписи {ACCOUNTS_POOL_FILE}: {e}")

    remaining_count = sum(1 for l in remaining_lines if l.strip() and not l.strip().startswith(('#', '=')))
    return popped, remaining_count


def _add_to_accounts_pool(raw_data: str) -> tuple:
    """
    Добавить строки аккаунтов в общий пул accounts_pool.txt.
    Возвращает (добавлено_строк, общее_количество_в_пуле).
    """
    lines_to_add = [
        line.strip() for line in raw_data.splitlines()
        if line.strip() and not line.strip().startswith(('#', '='))
    ]
    if not lines_to_add:
        return 0, _get_accounts_pool_count()

    pool_file = Path(ACCOUNTS_POOL_FILE)
    try:
        exists = pool_file.exists() and pool_file.stat().st_size > 0
        with open(pool_file, "a", encoding="utf-8") as f:
            if not exists:
                f.write("# Общий пул купленных аккаунтов Twitch\n")
                f.write("# Формат: email:login:password:oauth_token:user_id:device_id (или login:password:oauth_token)\n\n")
            for l in lines_to_add:
                f.write(f"{l}\n")
    except Exception as e:
        log.error(f"[ПУЛ] Ошибка добавления в {ACCOUNTS_POOL_FILE}: {e}")

    return len(lines_to_add), _get_accounts_pool_count()


async def handle_get_accounts_pool(request: web.Request) -> web.Response:
    """Получить количество аккаунтов в общем пуле (или полный список/текст файла)."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    cnt = _get_accounts_pool_count()
    include_full = request.query.get("full", "0") in ("1", "true")

    resp_data = {"ok": True, "count": cnt}
    if include_full:
        pool_file = Path(ACCOUNTS_POOL_FILE)
        raw_text = ""
        valid_lines = []
        if pool_file.exists():
            try:
                with open(pool_file, "r", encoding="utf-8") as f:
                    raw_text = f.read()
                    valid_lines = [
                        l.strip() for l in raw_text.splitlines()
                        if l.strip() and not l.strip().startswith(('#', '='))
                    ]
            except Exception as e:
                log.error(f"[ПУЛ] Ошибка чтения {ACCOUNTS_POOL_FILE}: {e}")
        resp_data["raw_content"] = raw_text
        resp_data["accounts"] = valid_lines
        resp_data["count"] = len(valid_lines)

    return web.json_response(resp_data)


async def handle_save_accounts_pool(request: web.Request) -> web.Response:
    """Сохранить обновлённый текст пула аккаунтов целиком."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    raw_data = str(body.get("data", "")).strip()
    pool_file = Path(ACCOUNTS_POOL_FILE)
    try:
        with open(pool_file, "w", encoding="utf-8") as f:
            if raw_data:
                f.write(raw_data + "\n")
            else:
                f.write("# Общий пул купленных аккаунтов Twitch\n")
    except Exception as e:
        log.error(f"[ПУЛ] Ошибка сохранения {ACCOUNTS_POOL_FILE}: {e}")
        return web.json_response({"ok": False, "error": f"Ошибка записи файла: {e}"}, status=500)

    new_count = _get_accounts_pool_count()
    log.info(f"[ПУЛ] Содержимое общего пула обновлено вручную. Всего аккаунтов: {new_count}")
    return web.json_response({
        "ok": True,
        "count": new_count,
        "message": f"Пул успешно сохранён! Аккаунтов в пуле: {new_count}"
    })


async def handle_pop_accounts_pool(request: web.Request) -> web.Response:
    """Извлечь указанное количество аккаунтов из общего пула и удалить их из файла."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    try:
        count = int(body.get("count", 1))
    except (ValueError, TypeError):
        return web.json_response({"ok": False, "error": "Некорректное число аккаунтов"}, status=400)

    if count <= 0:
        return web.json_response({"ok": False, "error": "Количество должно быть больше 0"}, status=400)

    total_available = _get_accounts_pool_count()
    if total_available == 0:
        return web.json_response({"ok": False, "error": "Общий пул аккаунтов пуст! Пополните его."}, status=400)

    popped, remaining = _pop_from_accounts_pool(count)
    log.info(f"[ПУЛ] Извлечено {len(popped)} аккаунтов из общего пула (осталось {remaining})")

    return web.json_response({
        "ok": True,
        "accounts": popped,
        "count": len(popped),
        "remaining": remaining,
        "message": f"Извлечено {len(popped)} аккаунтов из пула (в пуле осталось {remaining})"
    })


async def handle_add_to_accounts_pool(request: web.Request) -> web.Response:
    """Пополнить общий пул новыми строками аккаунтов."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    raw_data = str(body.get("data", "")).strip()
    if not raw_data:
        return web.json_response({"ok": False, "error": "Данные аккаунтов пустые"}, status=400)

    added_count, total = _add_to_accounts_pool(raw_data)
    if added_count == 0:
        return web.json_response({"ok": False, "error": "Нет валидных строк с аккаунтами"}, status=400)

    log.success(f"[ПУЛ] Добавлено {added_count} аккаунтов в общий пул (всего в пуле: {total})")
    return web.json_response({
        "ok": True,
        "added": added_count,
        "total": total,
        "message": f"Добавлено {added_count} аккаунтов в общий пул! Всего в пуле: {total}"
    })


def _get_proxies_pool_count() -> int:
    """Получить текущее количество валидных прокси в общем пуле (proxies.txt)."""
    p_file = Path(PROXIES_FILE)
    if not p_file.exists():
        return 0
    try:
        with open(p_file, "r", encoding="utf-8") as f:
            return sum(1 for line in f if line.strip() and not line.strip().startswith(('#', '=')))
    except Exception:
        return 0


def _notify_farmer_proxies_updated():
    """Обновить менеджер прокси в работающем боте farmer при изменении корневого proxies.txt."""
    farmer = _farmer_ref
    if farmer:
        try:
            import config
            if getattr(config, "TOTAL_PROXY_MODE", False):
                proxies = load_proxies(PROXIES_FILE, silent=True)
                farmer.global_proxy_mgr = ProxyManager(proxies, per_proxy=getattr(config, "ACCOUNTS_PER_PROXY", 5))
                if hasattr(farmer, "_ensure_worker_slots"):
                    farmer._ensure_worker_slots()
                log.info(f"[ПУЛ ПРОКСИ] Общий пул прокси обновлён в работающем боте ({len(proxies)} шт.)")
        except Exception as e:
            log.warning(f"[ПУЛ ПРОКСИ] Ошибка синхронизации с farmer: {e}")


def _add_to_proxies_pool(raw_data: str) -> tuple:
    """
    Добавить строки прокси в общий пул proxies.txt.
    Возвращает (добавлено_строк, общее_количество_в_пуле).
    """
    lines_to_add = [
        line.strip() for line in raw_data.splitlines()
        if line.strip() and not line.strip().startswith(('#', '='))
    ]
    if not lines_to_add:
        return 0, _get_proxies_pool_count()

    p_file = Path(PROXIES_FILE)
    try:
        exists = p_file.exists() and p_file.stat().st_size > 0
        with open(p_file, "a", encoding="utf-8") as f:
            if not exists:
                f.write("# Общий пул прокси (proxies.txt)\n")
                f.write("# Формат: ip:port:user:pass или http://user:pass@ip:port (или ip:port)\n\n")
            for l in lines_to_add:
                f.write(f"{l}\n")
    except Exception as e:
        log.error(f"[ПУЛ ПРОКСИ] Ошибка добавления в {PROXIES_FILE}: {e}")

    _notify_farmer_proxies_updated()
    return len(lines_to_add), _get_proxies_pool_count()


async def handle_get_proxies_pool(request: web.Request) -> web.Response:
    """Получить количество прокси в общем пуле (или полный список/текст файла proxies.txt с аналитикой использования в играх)."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    cnt = _get_proxies_pool_count()
    include_full = request.query.get("full", "0") in ("1", "true")

    resp_data = {"ok": True, "count": cnt}
    if include_full:
        p_file = Path(PROXIES_FILE)
        raw_text = ""
        valid_lines = []
        if p_file.exists():
            try:
                with open(p_file, "r", encoding="utf-8") as f:
                    raw_text = f.read()
                    valid_lines = [
                        l.strip() for l in raw_text.splitlines()
                        if l.strip() and not l.strip().startswith(('#', '='))
                    ]
            except Exception as e:
                log.error(f"[ПУЛ ПРОКСИ] Ошибка чтения {PROXIES_FILE}: {e}")
        resp_data["raw_content"] = raw_text
        resp_data["proxies"] = valid_lines
        resp_data["count"] = len(valid_lines)

        # Собираем актуальное использование прокси в играх и аккаунтах
        proxy_usage = {}
        farmer = _farmer_ref
        if farmer:
            state = _collect_full_state(farmer)
            for acc in state.get("accounts", []):
                p_str = acc.get("proxy", "")
                if p_str and p_str != "—" and p_str != "Прямое":
                    clean_key = _clean_proxy(p_str).lower()
                    if clean_key not in proxy_usage:
                        proxy_usage[clean_key] = {
                            "games": set(),
                            "accounts": [],
                            "active_count": 0,
                            "total_count": 0,
                        }
                    proxy_usage[clean_key]["total_count"] += 1
                    if acc.get("game") and acc["game"] != "—":
                        proxy_usage[clean_key]["games"].add(acc["game"])
                    st = acc.get("status", "")
                    is_active = acc.get("is_watching", False) or "В работе" in st
                    if is_active:
                        proxy_usage[clean_key]["active_count"] += 1
                    proxy_usage[clean_key]["accounts"].append({
                        "login": acc.get("login", ""),
                        "game": acc.get("game", ""),
                        "status": st,
                        "is_watching": is_active,
                    })

        proxies_detail = []
        for idx, line in enumerate(valid_lines, 1):
            c_key = _clean_proxy(line).lower()
            usage = proxy_usage.get(c_key, {
                "games": set(),
                "accounts": [],
                "active_count": 0,
                "total_count": 0,
            })
            games_list = sorted(list(usage["games"]))
            proxies_detail.append({
                "index": idx,
                "raw": line,
                "clean": _clean_proxy(line),
                "games": games_list,
                "active_count": usage["active_count"],
                "total_count": usage["total_count"],
                "accounts": usage["accounts"],
                "status": "В работе" if usage["active_count"] > 0 else ("В очереди" if usage["total_count"] > 0 else "В резерве"),
            })

        resp_data["proxies_detail"] = proxies_detail
        resp_data["in_use_count"] = sum(1 for p in proxies_detail if p["total_count"] > 0)
        resp_data["active_workers_count"] = sum(p["active_count"] for p in proxies_detail)
        resp_data["idle_count"] = sum(1 for p in proxies_detail if p["total_count"] == 0)

    return web.json_response(resp_data)


async def handle_delete_proxy_from_pool(request: web.Request) -> web.Response:
    """Удалить одну строку прокси из общего пула proxies.txt."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    proxy_target = str(body.get("proxy", "")).strip()
    if not proxy_target:
        return web.json_response({"ok": False, "error": "Прокси не указан"}, status=400)

    p_file = Path(PROXIES_FILE)
    if not p_file.exists():
        return web.json_response({"ok": False, "error": "Файл proxies.txt не найден"}, status=404)

    target_clean = _clean_proxy(proxy_target).lower()
    new_lines = []
    removed = False

    try:
        with open(p_file, "r", encoding="utf-8") as f:
            for line in f:
                s_line = line.strip()
                if not s_line or s_line.startswith(('#', '=')):
                    new_lines.append(line)
                    continue
                if s_line == proxy_target or _clean_proxy(s_line).lower() == target_clean:
                    removed = True
                    continue
                new_lines.append(line)

        if removed:
            with open(p_file, "w", encoding="utf-8") as f:
                f.writelines(new_lines)
            _notify_farmer_proxies_updated()
            log.info(f"[ПУЛ ПРОКСИ] Прокси '{target_clean}' удалена из общего пула")
            return web.json_response({
                "ok": True,
                "message": f"Прокси {target_clean} успешно удалена",
                "count": _get_proxies_pool_count()
            })
        else:
            return web.json_response({"ok": False, "error": "Прокси не найдена в файле"}, status=404)
    except Exception as e:
        log.error(f"[ПУЛ ПРОКСИ] Ошибка удаления прокси: {e}")
        return web.json_response({"ok": False, "error": str(e)}, status=500)


async def handle_save_proxies_pool(request: web.Request) -> web.Response:
    """Сохранить обновлённый текст общего пула proxies.txt целиком."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    raw_data = str(body.get("data", "")).strip()
    p_file = Path(PROXIES_FILE)
    try:
        with open(p_file, "w", encoding="utf-8") as f:
            if raw_data:
                f.write(raw_data + "\n")
            else:
                f.write("# Общий пул прокси (proxies.txt)\n")
    except Exception as e:
        log.error(f"[ПУЛ ПРОКСИ] Ошибка сохранения {PROXIES_FILE}: {e}")
        return web.json_response({"ok": False, "error": f"Ошибка записи файла: {e}"}, status=500)

    new_count = _get_proxies_pool_count()
    _notify_farmer_proxies_updated()
    log.info(f"[ПУЛ ПРОКСИ] Содержимое proxies.txt обновлено вручную. Всего прокси: {new_count}")
    return web.json_response({
        "ok": True,
        "count": new_count,
        "message": f"Пул прокси успешно сохранён! Прокси в пуле: {new_count}"
    })


async def handle_add_to_proxies_pool(request: web.Request) -> web.Response:
    """Пополнить общий пул новыми строками прокси."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    raw_data = str(body.get("data", "")).strip()
    if not raw_data:
        return web.json_response({"ok": False, "error": "Данные прокси пустые"}, status=400)

    added_count, total = _add_to_proxies_pool(raw_data)
    if added_count == 0:
        return web.json_response({"ok": False, "error": "Нет валидных строк с прокси"}, status=400)

    log.success(f"[ПУЛ ПРОКСИ] Добавлено {added_count} прокси в общий пул (всего в пуле: {total})")
    return web.json_response({
        "ok": True,
        "added": added_count,
        "total": total,
        "message": f"Добавлено {added_count} прокси в общий пул! Всего в пуле: {total}"
    })


async def handle_proxy_checker_start(request: web.Request) -> web.Response:
    """Запуск чекера бесплатных прокси."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    proxies_raw = str(body.get("proxies", "")).strip()
    if not proxies_raw:
        return web.json_response({"ok": False, "error": "Список прокси для проверки пуст"}, status=400)

    protocol = str(body.get("protocol", "http")).strip().lower()
    target = str(body.get("target", "twitch")).strip().lower()
    timeout = float(body.get("timeout", 5.0))
    concurrency = int(body.get("concurrency", 30))

    from boost_core.proxy_checker import proxy_checker_mgr
    res = await proxy_checker_mgr.start(
        raw_text=proxies_raw,
        protocol=protocol,
        target=target,
        timeout=timeout,
        concurrency=concurrency,
    )
    return web.json_response(res)


async def handle_proxy_checker_stop(request: web.Request) -> web.Response:
    """Остановка выполняющейся проверки прокси."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    from boost_core.proxy_checker import proxy_checker_mgr
    res = proxy_checker_mgr.stop()
    return web.json_response(res)


async def handle_proxy_checker_status(request: web.Request) -> web.Response:
    """Получение текущего прогресса и результатов проверки прокси."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        since_idx = int(request.query.get("since_index", "0"))
    except ValueError:
        since_idx = 0

    from boost_core.proxy_checker import proxy_checker_mgr
    st = proxy_checker_mgr.get_status(since_index=since_idx)
    return web.json_response(st)


async def handle_proxy_checker_transfer(request: web.Request) -> web.Response:
    """Перенос проверенных рабочих прокси в общий пул proxies.txt."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        body = {}

    selected_list = body.get("proxies", None)
    skip_dup = bool(body.get("deduplicate", True))

    from boost_core.proxy_checker import proxy_checker_mgr
    added, skipped, total = proxy_checker_mgr.transfer_working_to_pool(
        selected_proxies=selected_list,
        skip_duplicates=skip_dup,
    )

    msg = f"Добавлено {added} рабочих прокси в общий пул (всего в пуле: {total})"
    if skipped > 0:
        msg += f". Пропущено дубликатов: {skipped}."

    return web.json_response({
        "ok": True,
        "added": added,
        "skipped": skipped,
        "total": total,
        "message": msg,
    })


async def handle_get_proxy_auto_config(request: web.Request) -> web.Response:
    """Получение настроек автоматического режима пополнения прокси из URL и ретраев."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    import config
    from boost_core.proxy_auto_replenish import proxy_auto_replenish_mgr
    cfg = proxy_auto_replenish_mgr.get_config_dict()
    cfg["max_proxy_retries"] = getattr(config, "MAX_PROXY_RETRIES", 5)
    return web.json_response({"ok": True, "config": cfg})


async def handle_save_proxy_auto_config(request: web.Request) -> web.Response:
    """Сохранение настроек автоматического режима пополнения прокси из URL и ретраев."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    import config
    from boost_core.proxy_auto_replenish import proxy_auto_replenish_mgr
    updated = proxy_auto_replenish_mgr.save_config(body)

    # Обновляем MAX_PROXY_RETRIES если передан
    if "max_proxy_retries" in body:
        try:
            r = max(1, min(60, int(body["max_proxy_retries"])))
            config.MAX_PROXY_RETRIES = r
            updated["max_proxy_retries"] = r
            cfg_file = Path("config.py")
            if cfg_file.exists():
                with open(cfg_file, "r", encoding="utf-8") as f_cfg:
                    cfg_txt = f_cfg.read()
                import re
                cfg_txt_new = re.sub(r'MAX_PROXY_RETRIES\s*=\s*\d+', f'MAX_PROXY_RETRIES = {r}', cfg_txt)
                with open(cfg_file, "w", encoding="utf-8") as f_cfg:
                    f_cfg.write(cfg_txt_new)
                log.info(f"[НАСТРОЙКИ] Лимит попыток через прокси изменён на: {r}")
        except Exception as e_cfg:
            log.warning(f"[CONFIG] Ошибка сохранения MAX_PROXY_RETRIES в config.py: {e_cfg}")

    updated["max_proxy_retries"] = getattr(config, "MAX_PROXY_RETRIES", 5)
    return web.json_response({"ok": True, "config": updated, "message": "Настройки автопополнения сохранены"})


async def handle_fetch_proxy_auto_sources(request: web.Request) -> web.Response:
    """Загрузить прокси со всех настроенных URL и вернуть их текстом для вставки в чекер."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        body = {}

    limit_per_source = int(body.get("limit_per_source", 100))
    from boost_core.proxy_auto_replenish import proxy_auto_replenish_mgr
    candidates = await proxy_auto_replenish_mgr.fetch_all_sources_candidates(limit_per_source=limit_per_source)
    if not candidates:
        return web.json_response({"ok": False, "error": "Не удалось загрузить ни одного прокси по указанным ссылкам"})

    lines = [item["pool_line"] for item in candidates]
    return web.json_response({
        "ok": True,
        "count": len(lines),
        "text": "\n".join(lines),
        "sources_count": len(proxy_auto_replenish_mgr.sources),
    })


async def handle_get_campaigns(request: web.Request) -> web.Response:
    """Получить список активных кампаний Twitch Drops с сортировкой."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    force = request.query.get("refresh", "0") in ("1", "true")
    from boost_core.campaigns import get_all_campaigns_data
    data = await get_all_campaigns_data(_farmer_ref, force_refresh=force)
    return web.json_response(data)


async def handle_refresh_campaigns(request: web.Request) -> web.Response:
    """Принудительно обновить список кампаний из Twitch GQL."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    from boost_core.campaigns import get_all_campaigns_data
    data = await get_all_campaigns_data(_farmer_ref, force_refresh=True)
    return web.json_response(data)


async def handle_get_campaign_settings(request: web.Request) -> web.Response:
    """Получить текущие настройки аккаунта для проверки кампаний."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    from boost_core.campaigns import load_settings, resolve_active_token
    cfg = load_settings()
    token, label, source, _ = resolve_active_token(_farmer_ref)

    raw_token = cfg.get("oauth_token", "")
    masked_token = f"{raw_token[:4]}...{raw_token[-4:]}" if len(raw_token) > 8 else ("***" if raw_token else "")

    return web.json_response({
        "ok": True,
        "settings": {
            "account_raw": cfg.get("account_raw", ""),
            "login": cfg.get("login", ""),
            "proxy": cfg.get("proxy", ""),
            "auto_use_bot_account": cfg.get("auto_use_bot_account", True),
            "oauth_token_masked": masked_token,
            "has_custom_token": bool(raw_token),
            "active_login": label,
            "active_source": source,
            "last_checked": cfg.get("last_checked", ""),
            "last_status": cfg.get("last_status", ""),
            "last_error": cfg.get("last_error", ""),
        }
    })


async def handle_save_campaign_settings(request: web.Request) -> web.Response:
    """Сохранить настройки аккаунта для проверки кампаний."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    from boost_core.campaigns import save_settings, clear_campaigns_cache, parse_account_string

    account_raw = str(body.get("account_raw", "")).strip()
    proxy = str(body.get("proxy", "")).strip()
    auto_use_bot = bool(body.get("auto_use_bot_account", True))

    update_payload = {
        "account_raw": account_raw,
        "proxy": proxy,
        "auto_use_bot_account": auto_use_bot,
    }

    if account_raw:
        parsed = parse_account_string(account_raw)
        update_payload["oauth_token"] = parsed["oauth_token"]
        if parsed["login"]:
            update_payload["login"] = parsed["login"]
    else:
        update_payload["oauth_token"] = ""
        update_payload["login"] = ""

    saved = save_settings(update_payload)
    clear_campaigns_cache()

    log.info("[CAMPAIGNS] Настройки аккаунта для проверки кампаний сохранены через веб-панель")
    return web.json_response({
        "ok": True,
        "message": "Настройки аккаунта для проверки успешно сохранены",
        "has_token": bool(saved.get("oauth_token")),
        "login": saved.get("login", "")
    })


async def handle_test_campaign_account(request: web.Request) -> web.Response:
    """Протестировать данные аккаунта перед сохранением."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    account_raw = str(body.get("account_raw", "")).strip()
    proxy = str(body.get("proxy", "")).strip() or None

    from boost_core.campaigns import test_account_credentials
    result = await test_account_credentials(account_raw, proxy=proxy)
    return web.json_response(result)


async def handle_set_campaign_tier(request: web.Request) -> web.Response:
    """Изменить статус игры (top / popular / other) в popular_games.json."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    game_name = str(body.get("game", "")).strip()
    tier = str(body.get("tier", "other")).strip().lower()

    if not game_name:
        return web.json_response({"ok": False, "error": "Не указано имя игры"}, status=400)

    from boost_core.campaigns import set_game_tier
    res = set_game_tier(game_name, tier)
    return web.json_response(res)


async def handle_get_generator_settings(request: web.Request) -> web.Response:
    if not _get_auth_from_request(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    from generate_img.generate import CARD_THEMES, MAX_BACKGROUND_BYTES, get_generator_settings

    return web.json_response({
        "ok": True,
        "settings": get_generator_settings(),
        "themes": [{"id": key, "name": theme["name"].split(" (", 1)[0]} for key, theme in CARD_THEMES.items()],
        "max_background_bytes": MAX_BACKGROUND_BYTES,
    })


async def _read_generator_form(request: web.Request) -> tuple[dict, str, Optional[bytes]]:
    from generate_img.generate import MAX_BACKGROUND_BYTES

    limits = {"options": 8192, "background": MAX_BACKGROUND_BYTES}
    fields = {}
    reader = await request.multipart()
    async for part in reader:
        if part.name not in limits or part.name in fields:
            raise ValueError("Некорректная форма генератора")
        content = bytearray()
        while chunk := await part.read_chunk():
            if len(content) + len(chunk) > limits[part.name]:
                message = "Выберите изображение размером до 12 МБ" if part.name == "background" else "Некорректные настройки генератора"
                raise ValueError(message)
            content.extend(chunk)
        fields[part.name] = bytes(content)

    options = json.loads(fields.get("options", b"{}"))
    if not isinstance(options, dict) or not isinstance(options.get("game", ""), str):
        raise ValueError("Некорректные настройки генератора")
    return options.get("style"), options.get("game", "").strip()[:120], fields.get("background")


_generator_settings_lock = asyncio.Lock()


async def handle_save_generator_settings(request: web.Request) -> web.Response:
    if not _get_auth_from_request(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    from generate_img.generate import save_generator_settings

    try:
        style, _, background = await _read_generator_form(request)
        async with _generator_settings_lock:
            settings = await asyncio.to_thread(save_generator_settings, style, background)
        return web.json_response({"ok": True, "settings": settings})
    except (ValueError, AssertionError) as exc:
        return web.json_response({"ok": False, "error": str(exc) or "Некорректная форма генератора"}, status=400)
    except Exception as exc:
        log.error(f"[GENERATE_IMG] Ошибка сохранения настроек: {exc}")
        return web.json_response({"ok": False, "error": "Не удалось сохранить настройки генератора"}, status=500)


async def handle_generator_sample(request: web.Request) -> web.Response:
    if not _get_auth_from_request(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    from generate_img.generate import render_generator_sample

    try:
        style, game, background = await _read_generator_form(request)
        content = await asyncio.to_thread(render_generator_sample, style, game, background)
        return web.Response(body=content, content_type="image/png", headers={"Cache-Control": "no-store"})
    except (ValueError, AssertionError) as exc:
        return web.json_response({"ok": False, "error": str(exc) or "Некорректная форма генератора"}, status=400)
    except Exception as exc:
        log.error(f"[GENERATE_IMG] Ошибка отрисовки образца: {exc}")
        return web.json_response({"ok": False, "error": "Не удалось обновить пример оформления"}, status=500)


async def handle_generate_campaign_image(request: web.Request) -> web.Response:
    """Генерация продающего превью 1280x720 для игры из модуля generate_img."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    game_name = str(body.get("game", "")).strip()
    if not game_name:
        return web.json_response({"ok": False, "error": "Не указано имя игры"}, status=400)

    campaign_name = str(body.get("campaign_name", "")).strip()
    drops = body.get("drops", [])

    log.info(f"[GENERATE_IMG] Запуск создания превью для игры '{game_name}' ({len(drops)} наград)...")
    try:
        from generate_img.generate import generate_preview_for_game
        success, message, out_path = await generate_preview_for_game(
            game_name=game_name,
            drop_name=campaign_name,
            drops_info=drops,
        )
        if not success:
            log.warning(f"[GENERATE_IMG] Ошибка создания превью для '{game_name}': {message}")
            return web.json_response({"ok": False, "error": message}, status=400)

        log.info(f"[GENERATE_IMG] Превью для '{game_name}' успешно создано: {out_path}")
        safe_fname = "".join(c for c in game_name if c.isalnum() or c in (" ", "_", "-")).rstrip().replace(' ', '_').lower()
        while "__" in safe_fname:
            safe_fname = safe_fname.replace("__", "_")
        safe_fname = safe_fname.strip("_") or "preview"
        from urllib.parse import quote
        enc_name = quote(game_name)
        timestamp = int(time.time())
        return web.json_response({
            "ok": True,
            "message": f"Превью для {game_name} успешно сгенерировано!",
            "game": game_name,
            "image_url": f"/api/campaigns/preview/{enc_name}?t={timestamp}",
            "filename": f"preview_{safe_fname}.png"
        })
    except Exception as e:
        log.error(f"[GENERATE_IMG] Исключение при генерации превью: {e}")
        return web.json_response({"ok": False, "error": str(e)}, status=500)


async def handle_get_campaign_preview(request: web.Request) -> web.StreamResponse:
    """Отдать сгенерированное превью (PNG) для отображения в браузере или скачивания."""
    user = _get_auth_from_request(request)
    if not user:
        return web.Response(status=401, text="Unauthorized")

    game_name = request.match_info.get("game", "").strip()
    if not game_name:
        return web.Response(status=404, text="Game not specified")

    safe_name = "".join(c for c in game_name if c.isalnum() or c in (" ", "_", "-")).rstrip().replace(' ', '_').lower()
    while "__" in safe_name:
        safe_name = safe_name.replace("__", "_")
    safe_name = safe_name.strip("_") or "preview"

    import re
    safe_folder = re.sub(r'[:/\\*?"<>|]', ' - ', game_name)
    safe_folder = re.sub(r'\s*-\s*-\s*', ' - ', safe_folder).strip('. ')

    candidates = [
        Path("generate_img") / f"preview_{safe_name}.png",
        Path("games") / safe_folder / f"preview_{safe_name}.png",
        Path("games") / safe_folder / "preview.png",
        Path("generate_img") / f"preview_{game_name.lower()}.png",
    ]
    games_root = Path("games")
    if games_root.exists() and games_root.is_dir():
        for d in games_root.iterdir():
            if d.is_dir() and (d.name.lower() == safe_name or d.name.lower() == safe_folder.lower() or safe_name in d.name.lower()):
                candidates.extend([
                    d / f"preview_{safe_name}.png",
                    d / "preview.png",
                ])

    target_file = None
    for p in candidates:
        if p.exists() and p.is_file():
            target_file = p
            break

    if not target_file:
        return web.Response(status=404, text="Preview image not found")

    download = request.query.get("download") == "1"
    headers = {
        "Content-Type": "image/png",
        "Cache-Control": "no-cache, no-store, must-revalidate",
    }
    if download:
        headers["Content-Disposition"] = f'attachment; filename="preview_{safe_name}.png"'

    try:
        with open(target_file, "rb") as f:
            content = f.read()
        return web.Response(body=content, headers=headers)
    except Exception as e:
        return web.Response(status=500, text=str(e))


async def handle_get_proxy_mode(request: web.Request) -> web.Response:
    """Получить текущий режим прокси (TOTAL_PROXY_MODE)."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    import config
    return web.json_response({
        "ok": True,
        "total_proxy_mode": bool(getattr(config, "TOTAL_PROXY_MODE", False))
    })


async def handle_set_proxy_mode(request: web.Request) -> web.Response:
    """Переключить режим прокси (TOTAL_PROXY_MODE: True = общий пул, False = по папкам игр)."""
    user = _get_auth_from_request(request)
    if not user:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    mode = bool(body.get("total_proxy_mode", False))
    import config
    config.TOTAL_PROXY_MODE = mode

    # Перезаписываем настройку в config.py, чтобы она сохранялась между перезапусками
    try:
        cfg_file = Path("config.py")
        if cfg_file.exists():
            with open(cfg_file, "r", encoding="utf-8") as f:
                cfg_txt = f.read()
            import re
            cfg_txt_new = re.sub(r'TOTAL_PROXY_MODE\s*=\s*(True|False)', f'TOTAL_PROXY_MODE = {mode}', cfg_txt)
            with open(cfg_file, "w", encoding="utf-8") as f:
                f.write(cfg_txt_new)
    except Exception as e:
        log.warning(f"[PROXY_MODE] Ошибка сохранения в config.py: {e}")

    # Обновляем runtime состояние farmer
    farmer = _farmer_ref
    if farmer:
        if mode:
            if hasattr(farmer, "ensure_game_proxy_manager"):
                farmer.ensure_game_proxy_manager()
            elif not getattr(farmer, "global_proxy_mgr", None):
                proxies = load_proxies(PROXIES_FILE, silent=True)
                farmer.global_proxy_mgr = ProxyManager(proxies, per_proxy=ACCOUNTS_PER_PROXY)
        if hasattr(farmer, "_ensure_worker_slots"):
            farmer._ensure_worker_slots()
        mode_desc = "ОБЩИЙ ПУЛ (корневой proxies.txt)" if mode else "ПО ПАПКАМ (games/<Игра>/proxies.txt)"
        log.info(f"[ВЕБ-ПАНЕЛЬ] Режим прокси переключен: {mode_desc}")

    return web.json_response({
        "ok": True,
        "total_proxy_mode": mode,
        "message": f"Режим прокси переключен: {'Общий пул' if mode else 'По папкам игр'}"
    })


def _collect_full_state(farmer) -> dict:
    """Сбор полного снимка состояния бота для передачи в браузер."""
    if not farmer:
        return {"games": [], "accounts": [], "stats": {}}

    # 1. Список известных игр (папки в games/ + загруженные аккаунты)
    # Нормализуем по normalize_game_name, чтобы избежать дубликатов (например, с ":" и "-")
    canonical_games: dict[str, str] = {}
    games_path = Path(GAMES_DIR)
    if games_path.exists() and games_path.is_dir():
        for d in games_path.iterdir():
            if d.is_dir():
                g_title = d.name
                cat_file = d / "catalog.json"
                if cat_file.exists():
                    try:
                        with open(cat_file, "r", encoding="utf-8") as f_cat:
                            c_data = json.load(f_cat)
                            if c_data.get("game_name"):
                                g_title = c_data["game_name"]
                    except Exception:
                        pass
                norm = normalize_game_name(g_title)
                if norm not in canonical_games or cat_file.exists():
                    canonical_games[norm] = g_title

    all_accs = getattr(farmer, "all_accounts", [])
    for acc in all_accs:
        if acc.target_game:
            norm = normalize_game_name(acc.target_game)
            if norm in canonical_games:
                acc.target_game = canonical_games[norm]
            else:
                canonical_games[norm] = acc.target_game

    games_list = sorted(list(canonical_games.values()))
    games_set = set(games_list)

    # 2. Собираем активных воркеров
    active_map = {}
    if hasattr(farmer, "active_workers"):
        for l_key, w in list(farmer.active_workers.items()):
            active_map[l_key.lower()] = w

    # 3. Полный список аккаунтов (все аккаунты из StateManager + fallback из all_accounts)
    accounts_list = []
    seen_logins = set()
    proxy_map = getattr(farmer, "account_proxy_map", {})

    all_accs_logins = {a.login.lower() for a in all_accs}
    all_accs_by_login = {a.login.lower(): a for a in all_accs}

    if hasattr(farmer, "state_mgr"):
        try:
            all_states = farmer.state_mgr.get_all_states() if hasattr(farmer.state_mgr, "get_all_states") else {}
        except Exception:
            all_states = {}
        for login, s in (all_states.items() if isinstance(all_states, dict) else []):
            login_key = login.lower()
            # Игра аккаунта из games/<Game>/accounts.txt — источник истины.
            # state.target_game может быть устаревшим или пустым (плейсхолдер),
            # поэтому он используется только как fallback.
            g_name = ""
            acc_ref = all_accs_by_login.get(login_key)
            if acc_ref is not None:
                g_name = (acc_ref.target_game or "").strip()
            if not g_name:
                worker_ref = active_map.get(login_key)
                if worker_ref is not None:
                    g_name = (getattr(worker_ref, "_target_game", "") or "").strip()
                    if not g_name and getattr(worker_ref, "account", None) is not None:
                        g_name = (worker_ref.account.target_game or "").strip()
            if not g_name:
                g_name = (s.target_game or "").strip()

            norm_g = normalize_game_name(g_name) if g_name else ""
            if norm_g and norm_g in canonical_games:
                g_name = canonical_games[norm_g]
            has_matching_game = bool(g_name) and (
                (g_name in games_set)
                or any(normalize_game_name(gs) == norm_g for gs in games_set)
            )
            # Если папка игры была удалена (и нет активного воркера), не выводим её старые аккаунты
            if games_set and g_name and not has_matching_game and login_key not in active_map:
                continue
            if not games_set and login_key not in active_map:
                continue

            # Если аккаунт не в активных воркерах, не в all_accounts и не завершён (is_complete) — не показываем его как "В очереди"
            if login_key not in active_map and login_key not in all_accs_logins and not s.is_complete:
                continue

            seen_logins.add(login_key)
            if not g_name:
                g_name = "—"

            # Проверяем, активен ли прямо сейчас в воркере
            w = active_map.get(login.lower())
            if w:
                is_watching = w.is_actively_watching
                eta_val = w._active_drop_eta if is_watching else "AFK"
                proxy_str = _clean_proxy(w.account.proxy) if (w.account and w.account.proxy) else proxy_map.get(login.lower(), "—")
                current_streamer = w.current_streamer.display_name if w.current_streamer else ""
            else:
                is_watching = False
                eta_val = None
                proxy_str = proxy_map.get(login.lower(), "—")
                current_streamer = ""

            # Формирование статуса
            if s.is_complete:
                st_label = f"Готов [{s.claimed_count}/{s.drops_total}]" if s.drops_total > 0 else f"Готов [{s.claimed_count}]"
            elif w:
                if is_watching:
                    if eta_val == 0:
                        st_label = "В работе [ГОТОВ]"
                    elif isinstance(eta_val, int) and eta_val > 0:
                        st_label = f"В работе [{eta_val}м]"
                    else:
                        st_label = "В работе"
                else:
                    st_label = "Ожидание стрима"
            else:
                st_label = "В очереди"

            # Расчет прогресса текущего клейма (0..100%)
            if s.is_complete:
                claim_prog = 100.0
            elif w and is_watching:
                if eta_val == 0:
                    claim_prog = 100.0
                else:
                    claim_prog = getattr(w, "_active_drop_progress_pct", None)
                    if (claim_prog is None or claim_prog <= 0.0) and isinstance(eta_val, int) and eta_val > 0:
                        req_m = getattr(w, "_active_drop_req", 60) or 60
                        claim_prog = max(0.0, min(99.0, round((req_m - eta_val) / req_m * 100.0, 1)))

                    # Защита от проседания в 0%: проверяем сохраненный прогресс дропов в s.drop_progress
                    # ВАЖНО: исключаем дропы, которые уже заклеймлены или ожидают линковки!
                    if (claim_prog is None or claim_prog <= 0.0) and hasattr(s, "drop_progress") and s.drop_progress:
                        for dp_name, dp_data in s.drop_progress.items():
                            if (
                                not dp_data.get("is_claimed", False)
                                and not s.is_drop_already_claimed(dp_name)
                                and not s.is_drop_pending_link(dp_name)
                            ):
                                p = dp_data.get("progress_pct", 0.0)
                                if 0 < p < 100:
                                    claim_prog = max(claim_prog or 0.0, p)

                    # Дополнительная защита: если аккаунт активно смотрит стрим и набрал минуты
                    if (claim_prog is None or claim_prog <= 0.0) and s.total_watch_minutes > 0:
                        req_m = getattr(w, "_active_drop_req", 60) or 60
                        cur_m = s.total_watch_minutes % req_m
                        if cur_m > 0:
                            claim_prog = round(cur_m / req_m * 100.0, 1)

                    if claim_prog is None:
                        claim_prog = 0.0

                    # Если eta_val не определен, но есть прогресс — вычисляем расчетный ETA
                    if (eta_val is None or not isinstance(eta_val, int)) and claim_prog > 0:
                        req_m = getattr(w, "_active_drop_req", 60) or 60
                        eta_val = max(1, int(round(req_m * (1.0 - claim_prog / 100.0))))
                        st_label = f"В работе [{eta_val}м]"
            else:
                claim_prog = 0.0

            accounts_list.append({
                "login": login,
                "game": g_name,
                "drops": s.progress_summary,
                "mins": s.total_watch_minutes,
                "proxy": proxy_str,
                "status": st_label,
                "eta_minutes": eta_val,
                "is_watching": is_watching,
                "is_complete": s.is_complete,
                "streamer": current_streamer,
                "claim_progress": round(claim_prog, 1),
                "active_drop_name": getattr(w, "_active_drop_name", "") if w else "",
            })

    # Добавляем любые аккаунты из all_accounts, которые ещё не попали в state_mgr
    for acc in all_accs:
        if acc.login.lower() not in seen_logins:
            seen_logins.add(acc.login.lower())
            norm_acc = normalize_game_name(acc.target_game or "")
            g_name = canonical_games.get(norm_acc, (acc.target_game or "").strip())
            if not g_name:
                acc_worker = active_map.get(acc.login.lower())
                if acc_worker is not None:
                    g_name = (getattr(acc_worker, "_target_game", "") or "").strip()
            if not g_name:
                g_name = "—"
            p_str = proxy_map.get(acc.login.lower(), _clean_proxy(acc.proxy) if acc.proxy else "—")
            g_cat = _get_catalog_for_game(farmer, g_name) if g_name and g_name != "—" else {}
            g_tot = g_cat.get("total_drops", 22) if g_cat else 22
            accounts_list.append({
                "login": acc.login,
                "game": g_name,
                "drops": f"0/{g_tot}",
                "mins": 0,
                "proxy": p_str,
                "status": "В очереди",
                "eta_minutes": None,
                "is_watching": False,
                "is_complete": False,
                "streamer": "",
                "claim_progress": 0.0,
                "active_drop_name": "",
            })

    # Сортировка по умолчанию:
    # 0: В работе (активный просмотр стрима)
    # 1: Готов / Завершён (чтобы готовые аккаунты оставались наверху и не пропадали из вида)
    # 2: Ожидание стрима
    # 3: В очереди
    def sort_key(item):
        if item["is_watching"]:
            return 0
        if item["is_complete"] or "готов" in item["status"].lower() or "завершён" in item["status"].lower():
            return 1
        if item["status"] == "Ожидание стрима":
            return 2
        return 3

    accounts_list.sort(key=sort_key)

    # 4. Сводка фарма
    stats = farmer.state_mgr.get_summary() if hasattr(farmer, "state_mgr") else {}
    stats["total_accounts"] = getattr(farmer, "total_accounts_count", len(accounts_list))
    stats["complete"] = sum(1 for a in accounts_list if a["is_complete"])
    stats["in_progress"] = len(active_map)
    q_size = farmer.account_queue.qsize() if hasattr(farmer, "account_queue") else 0
    stats["queue"] = q_size
    all_st_vals = []
    if hasattr(farmer, "state_mgr"):
        try:
            all_st_vals = list(farmer.state_mgr.get_all_states().values()) if hasattr(farmer.state_mgr, "get_all_states") else []
        except Exception:
            all_st_vals = []
    stats["total_drops_needed"] = sum(getattr(s, "drops_total", 0) or 0 for s in all_st_vals)

    import config
    return {
        "games": games_list,
        "accounts": accounts_list,
        "stats": stats,
        "total_proxy_mode": bool(getattr(config, "TOTAL_PROXY_MODE", False)),
        "accounts_pool_count": _get_accounts_pool_count(),
        "proxies_pool_count": _get_proxies_pool_count(),
    }


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    """WebSocket эндпоинт для живого стриминга логов и состояния в браузер."""
    user = _get_auth_from_request(request)
    if not user:
        return web.Response(status=401, text="Unauthorized")

    ws = web.WebSocketResponse(heartbeat=15.0)
    await ws.prepare(request)

    farmer = _farmer_ref
    log_queue = asyncio.Queue()
    log.add_log_subscriber(log_queue)

    # Отправляем первоначальный полный снимок
    try:
        initial_data = _collect_full_state(farmer)
        initial_data["type"] = "init"
        initial_data["logs"] = log.get_recent_logs(600)
        await ws.send_str(json.dumps(initial_data, ensure_ascii=False))
    except Exception as e:
        log.remove_log_subscriber(log_queue)
        await ws.close()
        return ws

    # Фоновая задача 1: Стриминг логов в реальном времени
    async def log_streamer():
        try:
            while not ws.closed:
                entry = await log_queue.get()
                if ws.closed:
                    break
                await ws.send_str(json.dumps({"type": "log", "entry": entry}, ensure_ascii=False))
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    # Фоновая задача 2: Периодическое обновление таблицы и прогресса (каждые 1.5 сек)
    async def state_broadcaster():
        try:
            while not ws.closed:
                await asyncio.sleep(1.5)
                if ws.closed:
                    break
                snapshot = _collect_full_state(farmer)
                snapshot["type"] = "update"
                await ws.send_str(json.dumps(snapshot, ensure_ascii=False))
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    log_task = asyncio.create_task(log_streamer())
    state_task = asyncio.create_task(state_broadcaster())

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                # Клиент может отправлять пинги
                pass
            elif msg.type == WSMsgType.ERROR:
                break
    finally:
        log.remove_log_subscriber(log_queue)
        log_task.cancel()
        state_task.cancel()

    return ws


async def handle_deploy_update(request: web.Request) -> web.Response:
    """
    Приём обновлений файлов проекта и автоматический перезапуск бота.
    Защищён секретным ключом X-Deploy-Secret или токеном веб-панели.
    """
    try:
        secret = request.headers.get("X-Deploy-Secret", "").strip()
        auth_user = _get_auth_from_request(request)

        valid = False
        if secret and secret == WEB_SECRET:
            valid = True
        elif auth_user:
            valid = True

        if not valid:
            return web.json_response({"ok": False, "error": "Неверный секретный ключ или токен"}, status=403)

        data = await request.json()
        files = data.get("files", {})  # {relative_path: content_str}
        do_restart = data.get("restart", True)

        if not isinstance(files, dict) or not files:
            return web.json_response({"ok": False, "error": "Список файлов пуст"}, status=400)

        # Корень проекта (где лежит bot.py)
        root_dir = Path(__file__).resolve().parent.parent.parent
        updated_files = []

        for rel_path, content in files.items():
            clean_rel = rel_path.replace("\\", "/").lstrip("/")
            target_path = (root_dir / clean_rel).resolve()
            # Защита от path traversal: проверяем что путь лежит строго внутри root_dir
            if not str(target_path).startswith(str(root_dir)):
                return web.json_response({"ok": False, "error": f"Недопустимый путь: {rel_path}"}, status=400)

            target_path.parent.mkdir(parents=True, exist_ok=True)
            with open(target_path, "w", encoding="utf-8") as f:
                f.write(content)
            updated_files.append(clean_rel)
            log.info(f"[DEPLOY] Обновлен файл: {clean_rel}")

        if do_restart:
            log.warning(f"[DEPLOY] Успешно заменено {len(updated_files)} файлов. Инициируется перезапуск бота...")

            async def _restart_process():
                await asyncio.sleep(0.5)
                # Сохраняем состояние аккаунтов перед выходом
                if _farmer_ref and hasattr(_farmer_ref, "state_mgr"):
                    try:
                        _farmer_ref.state_mgr.save()
                    except Exception as e:
                        log.error(f"[DEPLOY] Ошибка сохранения состояния: {e}")

                python = sys.executable
                script_path = str(root_dir / "bot.py")

                if os.name == "nt":
                    # На Windows: порождаем независимый (DETACHED) процесс, который
                    # подождёт 1.5 сек (пока закроется старый процесс и освободится порт 8080)
                    # и запустит bot.py в новом окне консоли
                    relaunch_code = f"import time, subprocess; time.sleep(1.5); subprocess.Popen([{repr(python)}, {repr(script_path)}], cwd={repr(str(root_dir))}, creationflags=subprocess.CREATE_NEW_CONSOLE)"
                    subprocess.Popen(
                        [python, "-c", relaunch_code],
                        cwd=str(root_dir),
                        creationflags=subprocess.DETACHED_PROCESS
                    )
                else:
                    cmd = f'sleep 2 && "{python}" "{script_path}"'
                    subprocess.Popen(f'sh -c "{cmd}" &', shell=True, cwd=str(root_dir))

                os._exit(0)

            asyncio.create_task(_restart_process())
            return web.json_response({
                "ok": True,
                "message": f"Обновлено файлов: {len(updated_files)}. Бот перезапускается!",
                "updated": updated_files,
                "restarting": True
            })

        return web.json_response({
            "ok": True,
            "message": f"Обновлено файлов: {len(updated_files)}.",
            "updated": updated_files,
            "restarting": False
        })
    except Exception as e:
        import traceback
        log.error(f"[DEPLOY ERROR] {e}\n{traceback.format_exc()}")
        return web.json_response({"ok": False, "error": str(e)}, status=500)


# ══════════════════════════════════════════════════════════════════════════════
# ЧЕКЕР ГОТОВЫХ АККАУНТОВ (TWITCH GQL INVENTORY CHECKER)
# ══════════════════════════════════════════════════════════════════════════════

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


_checker_state = {
    "running": False,
    "task": None,
    "should_stop": False,
    "started_at": 0,
    "game": "",
    "source": "",
    "total": 0,
    "checked": 0,
    "valid_count": 0,
    "mismatch_count": 0,
    "banned_count": 0,
    "error_count": 0,
    "results": [],
    "verified_accounts": [],
}


def parse_account_line(line: str, game_name: str = "") -> Optional[dict]:
    """Распарсить строку аккаунта в словарь с логином, токеном и реквизитами."""
    line = line.strip()
    if not line or line.startswith("#") or line.startswith("=") or line.startswith("💡") or line.startswith("🥷") or line.startswith("↓"):
        return None
    parts = line.split(":")
    email, login, password, token, user_id, device_id = "", "", "", "", "", ""
    if len(parts) >= 4 and "@" in parts[0]:
        email = parts[0].strip()
        login = parts[1].strip()
        password = parts[2].strip()
        token = parts[3].strip().replace("oauth:", "")
        if len(parts) >= 5:
            user_id = parts[4].strip()
        if len(parts) >= 6:
            device_id = parts[5].strip()
    elif len(parts) >= 3:
        login = parts[0].strip()
        password = parts[1].strip()
        token = parts[2].strip().replace("oauth:", "")
        if len(parts) >= 4:
            user_id = parts[3].strip()
        if len(parts) >= 5:
            device_id = parts[4].strip()
    elif len(parts) == 2:
        login = parts[0].strip()
        token = parts[1].strip().replace("oauth:", "")
    elif len(parts) == 1:
        login = parts[0].strip()

    if not login:
        return None
    return {
        "login": login,
        "token": token,
        "email": email,
        "password": password,
        "user_id": user_id,
        "device_id": device_id,
        "game": game_name,
        "raw_line": line,
        "proxy": None,
    }


async def checker_validate_token(token: str, proxy: Optional[str] = None, timeout: float = 12.0) -> tuple[bool, str, dict]:
    """Проверка OAuth токена через Twitch Validate API с ретраями и ротацией."""
    from boost_core.checker_network import checker_validate_token_with_retries
    is_val, desc, data, _ = await checker_validate_token_with_retries(token, proxy=proxy, timeout=timeout)
    return is_val, desc, data


async def checker_fetch_inventory(token: str, proxy: Optional[str] = None, timeout: float = 14.0) -> tuple[bool, str, dict]:
    """Запрос инвентаря наград через Twitch GQL API с ретраями и ротацией."""
    from boost_core.checker_network import checker_fetch_inventory_with_retries
    ok, err, data, _ = await checker_fetch_inventory_with_retries(token, proxy=proxy, timeout=timeout)
    return ok, err, data



def gather_checker_accounts(game_name: str, source: str) -> list[dict]:
    """Собрать аккаунты для чекера с полными реквизитами."""
    farmer = _farmer_ref
    norm_g = normalize_game_name(game_name) if game_name else ""
    game_folder = resolve_game_folder(game_name) if game_name else None

    acc_map: dict[str, dict] = {}

    def _parse_and_map(filepath: Path):
        if not filepath.exists():
            return
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                for line in f:
                    acc = parse_account_line(line, game_name)
                    if acc and acc.get("login"):
                        l_key = acc["login"].lower()
                        if l_key not in acc_map or (not acc_map[l_key].get("token") and acc.get("token")):
                            acc_map[l_key] = acc
        except Exception:
            pass

    if game_folder:
        _parse_and_map(game_folder / ACCOUNTS_FILE)
    if game_name:
        _parse_and_map(Path(GAMES_DIR) / game_name / ACCOUNTS_FILE)
    _parse_and_map(Path(ACCOUNTS_FILE))

    if farmer and hasattr(farmer, "all_accounts"):
        for a in farmer.all_accounts:
            l_key = (getattr(a, "login", "") or "").lower()
            if l_key and (l_key not in acc_map or not acc_map[l_key].get("token")):
                acc_map[l_key] = {
                    "login": getattr(a, "login", ""),
                    "token": getattr(a, "token", "").replace("oauth:", "") if getattr(a, "token", "") else "",
                    "email": getattr(a, "email", "") or "",
                    "password": getattr(a, "password", "") or "",
                    "user_id": getattr(a, "user_id", "") or "",
                    "device_id": getattr(a, "device_id", "") or "",
                    "game": getattr(a, "target_game", "") or game_name,
                    "raw_line": f"{getattr(a, 'login', '')}:{getattr(a, 'token', '')}",
                    "proxy": getattr(a, "proxy", None),
                }

    collected = []
    seen = set()

    if source in ("ready", "ready_file"):
        ready_paths = []
        if game_folder:
            ready_paths.append(game_folder / "ready_for_sale.txt")
        if game_name:
            ready_paths.append(Path(GAMES_DIR) / game_name / "ready_for_sale.txt")
        ready_paths.append(Path("ready_for_sale.txt"))

        for rp in ready_paths:
            if rp.exists():
                try:
                    with open(rp, "r", encoding="utf-8") as f:
                        for line in f:
                            acc = parse_account_line(line, game_name)
                            if acc and acc.get("login"):
                                l_key = acc["login"].lower()
                                if l_key not in seen:
                                    seen.add(l_key)
                                    if not acc.get("token") and l_key in acc_map:
                                        acc["token"] = acc_map[l_key].get("token", "")
                                        acc["email"] = acc.get("email") or acc_map[l_key].get("email", "")
                                        acc["password"] = acc.get("password") or acc_map[l_key].get("password", "")
                                        acc["user_id"] = acc.get("user_id") or acc_map[l_key].get("user_id", "")
                                    collected.append(acc)
                except Exception:
                    pass

        if source == "ready":
            ready_state_logins = set()
            if farmer and hasattr(farmer, "state_mgr"):
                try:
                    all_states = farmer.state_mgr.get_all_states()
                    for login, s in all_states.items():
                        s_game = getattr(s, "target_game", None) or ""
                        if not game_name or s_game.lower() == game_name.lower() or normalize_game_name(s_game) == norm_g:
                            req_drops = getattr(s, "drops_total", 0) or 0
                            claimed = getattr(s, "drops_claimed", [])
                            c_cnt = len(claimed) if isinstance(claimed, (list, set)) else int(claimed or 0)
                            p_cnt = len(getattr(s, "pending_link_drops", []) or [])
                            if (req_drops > 0 and (c_cnt + p_cnt) >= req_drops) or getattr(s, "is_complete", False):
                                ready_state_logins.add(login.lower())
                except Exception:
                    pass

            for l_key in ready_state_logins:
                if l_key not in seen and l_key in acc_map:
                    seen.add(l_key)
                    collected.append(acc_map[l_key])

    elif source == "all_accounts":
        acc_paths = []
        if game_folder:
            acc_paths.append(game_folder / ACCOUNTS_FILE)
        if game_name:
            acc_paths.append(Path(GAMES_DIR) / game_name / ACCOUNTS_FILE)
        acc_paths.append(Path(ACCOUNTS_FILE))

        for ap in acc_paths:
            if ap.exists():
                try:
                    with open(ap, "r", encoding="utf-8") as f:
                        for line in f:
                            acc = parse_account_line(line, game_name)
                            if acc and acc.get("login"):
                                l_key = acc["login"].lower()
                                if l_key not in seen:
                                    seen.add(l_key)
                                    collected.append(acc)
                except Exception:
                    pass

    return collected


def assign_checker_proxies(
    accounts: list[dict],
    game_name: str,
    use_proxies: bool,
    checker_proxy_mgr: Optional[Any] = None,
):
    """Распределить прокси по аккаунтам для чекера."""
    if not use_proxies:
        for a in accounts:
            a["proxy"] = None
        return

    if checker_proxy_mgr and checker_proxy_mgr.has_proxies:
        for a in accounts:
            l = a.get("login") or "checker_acc"
            a["proxy"] = checker_proxy_mgr.get_unused_proxy(l, allow_overload=True)
        return

    proxies = []
    farmer = _farmer_ref
    if farmer and hasattr(farmer, "proxies") and farmer.proxies:
        proxies = list(farmer.proxies)
    if not proxies:
        game_folder = resolve_game_folder(game_name) if game_name else None
        p_file = (game_folder / PROXIES_FILE) if game_folder and (game_folder / PROXIES_FILE).exists() else Path(PROXIES_FILE)
        if p_file.exists():
            proxies = load_proxies(str(p_file))

    if not proxies:
        for a in accounts:
            a["proxy"] = None
        return

    for i, a in enumerate(accounts):
        p_idx = (i // ACCOUNTS_PER_PROXY) % len(proxies)
        a["proxy"] = proxies[p_idx]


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


async def check_single_account(
    acc: dict,
    game_name: str,
    catalog_info: dict,
    state_drops_total: int,
    sem: asyncio.Semaphore,
    proxy_mgr: Optional[Any] = None,
    use_proxies: bool = True,
) -> dict:
    """Проверить один аккаунт (токен, бан, инвентарь) со сверкой наград."""
    async with sem:
        login = acc.get("login", "")
        token = acc.get("token", "")
        proxy = acc.get("proxy")
        target_game = acc.get("game") or game_name or "—"

        masked_token = f"oauth:{token[:4]}...{token[-4:]}" if len(token) >= 8 else (token or "—")

        # 1. Валидация токена и проверка на бан (с ретраями до 5 попыток и ротацией/пополнением прокси)
        from boost_core.checker_network import (
            checker_validate_token_with_retries,
            checker_fetch_inventory_with_retries,
        )

        is_val, val_desc, val_data, proxy = await checker_validate_token_with_retries(
            token,
            proxy=proxy,
            login=login,
            proxy_mgr=proxy_mgr,
            use_proxies=use_proxies,
        )
        acc["proxy"] = proxy

        if not is_val:
            status_type = "BANNED" if ("403" in val_desc or "Бан" in val_desc) else ("INVALID_TOKEN" if "401" in val_desc else "NETWORK_ERROR")
            status_label = "[БАН TWITCH]" if "403" in val_desc else ("[НЕВАЛИД ТОКЕН]" if "401" in val_desc else "[ОШИБКА]")
            return {
                "login": login,
                "game": target_game,
                "status": status_type,
                "status_label": status_label,
                "status_code": "error",
                "reason": val_desc,
                "claimed_count": 0,
                "pending_count": 0,
                "total_valid": 0,
                "expected_total": catalog_info.get("total_drops") or state_drops_total or 0,
                "missing_drops": [],
                "masked_token": masked_token,
                "user_info": {},
                "proxy": _clean_proxy(proxy) if proxy else "—",
                "raw_line": acc.get("raw_line", ""),
            }

        # 2. Запрос инвентаря наград через GQL API (с ретраями до 5 попыток и ротацией/пополнением прокси)
        inv_ok, inv_err, inv_data, proxy = await checker_fetch_inventory_with_retries(
            token,
            proxy=proxy,
            login=login,
            proxy_mgr=proxy_mgr,
            use_proxies=use_proxies,
        )
        acc["proxy"] = proxy

        if not inv_ok:
            return {
                "login": login,
                "game": target_game,
                "status": "INV_ERROR",
                "status_label": "[ОШИБКА API]",
                "status_code": "error",
                "reason": inv_err,
                "claimed_count": 0,
                "pending_count": 0,
                "total_valid": 0,
                "expected_total": catalog_info.get("total_drops") or state_drops_total or 0,
                "missing_drops": [],
                "masked_token": masked_token,
                "user_info": {},
                "proxy": _clean_proxy(proxy) if proxy else "—",
                "raw_line": acc.get("raw_line", ""),
            }

        campaigns = inv_data.get("campaigns") or []
        user_info = inv_data.get("user_info") or {}

        # 3. Сверка наград для игры
        cat = catalog_info or {}
        if (not cat or not cat.get("all_drops")) and target_game and target_game != "—":
            try:
                cat = _get_catalog_for_game(_farmer_ref, target_game)
            except Exception:
                cat = {}

        if (not target_game or target_game == "—") and campaigns:
            detected_game = campaigns[0].get("game")
            if detected_game:
                target_game = detected_game
                if not cat or not cat.get("all_drops"):
                    try:
                        cat = _get_catalog_for_game(_farmer_ref, target_game)
                    except Exception:
                        cat = {}

        ev = evaluate_inventory_for_game(target_game, inv_data, cat, state_drops_total)

        total_valid = ev["total_valid"]
        expected_total = ev["expected_total"]
        claimed_count = ev["claimed_count"]
        pending_count = ev["pending_count"]
        missing_drops = ev["missing_drops"]

        # 4. Формирование статуса
        if expected_total > 0 and total_valid >= expected_total:
            status = "VALID"
            status_code = "valid"
            if pending_count > 0:
                status_label = f"[ВАЛИД ({claimed_count} инв. + {pending_count} привязка)]"
                reason = f"Все {total_valid}/{expected_total} наград подтверждены ({claimed_count} заклеймлены + {pending_count} ждут привязки к игре)"
            else:
                status_label = f"[ВАЛИД {total_valid}/{expected_total}]"
                reason = f"Все {total_valid}/{expected_total} наград успешно заклеймлены в инвентаре"
        elif total_valid > 0 and expected_total > 0 and total_valid < expected_total:
            status = "MISMATCH"
            status_code = "mismatch"
            diff = expected_total - total_valid
            status_label = f"[РАСХОЖДЕНИЕ {total_valid}/{expected_total}]"
            miss_preview = f" (не хватает: {', '.join(missing_drops[:2])}{'...' if len(missing_drops) > 2 else ''})" if missing_drops else ""
            reason = f"Не хватает {diff} из {expected_total} наград{miss_preview}"
        elif total_valid > 0 and expected_total == 0:
            status = "VALID"
            status_code = "valid"
            status_label = f"[ВАЛИД ({total_valid} наград)]"
            reason = f"Подтверждено {total_valid} наград в инвентаре API"
        else:
            status = "EMPTY"
            status_code = "mismatch"
            status_label = "[НЕТ НАГРАД]"
            reason = "В инвентаре Twitch API 0 наград для этой игры! Не готов"

        return {
            "login": login,
            "game": target_game,
            "status": status,
            "status_label": status_label,
            "status_code": status_code,
            "reason": reason,
            "claimed_count": claimed_count,
            "pending_count": pending_count,
            "total_valid": total_valid,
            "expected_total": expected_total,
            "missing_drops": missing_drops,
            "masked_token": masked_token,
            "user_info": user_info,
            "proxy": _clean_proxy(proxy) if proxy else "—",
            "raw_line": acc.get("raw_line", ""),
        }


async def _run_checker_task(game_name: str, source: str, concurrency: int, use_proxies: bool):
    """Асинхронная фоновая задача выполнения проверки аккаунтов."""
    global _checker_state
    try:
        accounts = gather_checker_accounts(game_name, source)
        if not accounts:
            _checker_state["running"] = False
            _checker_state["error_count"] = 1
            _checker_state["results"] = [{
                "login": "—",
                "game": game_name or "—",
                "status": "ERROR",
                "status_label": "[НЕТ АККАУНТОВ]",
                "status_code": "error",
                "reason": f"Не найдено аккаунтов для проверки (источник: {source})",
                "claimed_count": 0, "pending_count": 0, "total_valid": 0, "expected_total": 0,
                "missing_drops": [], "masked_token": "—", "user_info": {}, "proxy": "—", "raw_line": ""
            }]
            return

        from boost_core.checker_network import get_or_create_checker_proxy_mgr
        from boost_core.proxy_auto_replenish import proxy_auto_replenish_mgr

        checker_proxy_mgr = None
        if use_proxies:
            checker_proxy_mgr = get_or_create_checker_proxy_mgr(game_name, _farmer_ref)
            # Если пул прокси пуст, но включено автопополнение — сразу ищем рабочие прокси из URL
            if (not checker_proxy_mgr or not checker_proxy_mgr.has_proxies) and proxy_auto_replenish_mgr.is_enabled():
                log.info("[ЧЕКЕР] 📦 В пуле нет прокси для чекера. Запускаем поиск рабочих прокси по URL-ссылкам...")
                needed = min(15, max(5, len(accounts) // 5 + 1))
                await proxy_auto_replenish_mgr.replenish_working_proxies(
                    proxy_mgr=checker_proxy_mgr,
                    min_working_to_find=needed,
                )

        assign_checker_proxies(accounts, game_name, use_proxies, checker_proxy_mgr=checker_proxy_mgr)

        catalog_info = _get_catalog_for_game(_farmer_ref, game_name) if game_name else {}
        state_drops_total = 0
        if _farmer_ref and hasattr(_farmer_ref, "state_mgr"):
            try:
                for s in _farmer_ref.state_mgr.get_all_states().values():
                    if s and (not game_name or normalize_game_name(getattr(s, "target_game", "")) == normalize_game_name(game_name)):
                        dt = getattr(s, "drops_total", 0) or 0
                        if dt > 0:
                            state_drops_total = dt
                            break
            except Exception:
                pass

        _checker_state["running"] = True
        _checker_state["should_stop"] = False
        _checker_state["started_at"] = time.time()
        _checker_state["game"] = game_name
        _checker_state["source"] = source
        _checker_state["total"] = len(accounts)
        _checker_state["checked"] = 0
        _checker_state["valid_count"] = 0
        _checker_state["mismatch_count"] = 0
        _checker_state["banned_count"] = 0
        _checker_state["error_count"] = 0
        _checker_state["results"] = []
        _checker_state["verified_accounts"] = []

        sem = asyncio.Semaphore(max(1, min(concurrency, 30)))
        tasks = [
            asyncio.create_task(check_single_account(
                acc, game_name, catalog_info, state_drops_total, sem,
                proxy_mgr=checker_proxy_mgr, use_proxies=use_proxies
            ))
            for acc in accounts
        ]

        for coro in asyncio.as_completed(tasks):
            if _checker_state.get("should_stop"):
                for t in tasks:
                    if not t.done():
                        t.cancel()
                break

            try:
                res = await coro
                _checker_state["results"].append(res)
                _checker_state["checked"] += 1

                if res["status"] == "VALID":
                    _checker_state["valid_count"] += 1
                    if res.get("raw_line"):
                        _checker_state["verified_accounts"].append(res["raw_line"])
                elif "BANNED" in res["status"] or "INVALID_TOKEN" in res["status"]:
                    _checker_state["banned_count"] += 1
                elif "MISMATCH" in res["status"] or "EMPTY" in res["status"]:
                    _checker_state["mismatch_count"] += 1
                else:
                    _checker_state["error_count"] += 1
            except asyncio.CancelledError:
                break
            except Exception as e:
                _checker_state["checked"] += 1
                _checker_state["error_count"] += 1
                log.error(f"[CHECKER WORKER ERROR] {e}")

    except Exception as e:
        log.error(f"[CHECKER TASK ERROR] {e}")
    finally:
        _checker_state["running"] = False


async def handle_checker_start(request: web.Request) -> web.Response:
    """Запуск чекера аккаунтов."""
    user = _get_auth_from_request(request)
    if not user:
        return web.Response(status=401, text="Unauthorized")

    global _checker_state
    if _checker_state.get("running"):
        return web.json_response({"ok": False, "error": "Чекер уже выполняется!"})

    try:
        data = await request.json()
    except Exception:
        data = {}

    game = (data.get("game") or "").strip()
    source = (data.get("source") or "ready").strip()
    concurrency = int(data.get("concurrency") or 10)
    use_proxies = bool(data.get("use_proxies", True))

    _checker_state["task"] = asyncio.create_task(_run_checker_task(game, source, concurrency, use_proxies))
    return web.json_response({"ok": True, "message": "Чекер успешно запущен"})


async def handle_checker_stop(request: web.Request) -> web.Response:
    """Остановка чекера аккаунтов."""
    user = _get_auth_from_request(request)
    if not user:
        return web.Response(status=401, text="Unauthorized")

    global _checker_state
    _checker_state["should_stop"] = True
    task = _checker_state.get("task")
    if task and not task.done():
        task.cancel()

    _checker_state["running"] = False
    return web.json_response({"ok": True, "message": "Чекер остановлен"})


async def handle_checker_status(request: web.Request) -> web.Response:
    """Получение текущего статуса и результатов чекера."""
    user = _get_auth_from_request(request)
    if not user:
        return web.Response(status=401, text="Unauthorized")

    global _checker_state
    results_list = list(_checker_state.get("results", []))
    return web.json_response({
        "ok": True,
        "running": bool(_checker_state.get("running")),
        "total": _checker_state.get("total", 0),
        "checked": _checker_state.get("checked", 0),
        "valid_count": _checker_state.get("valid_count", 0),
        "mismatch_count": _checker_state.get("mismatch_count", 0),
        "banned_count": _checker_state.get("banned_count", 0),
        "error_count": _checker_state.get("error_count", 0),
        "game": _checker_state.get("game", ""),
        "source": _checker_state.get("source", ""),
        "results": results_list,
    })


async def handle_checker_export_valid(request: web.Request) -> web.Response:
    """Скачать список только 100% валидных аккаунтов из последнего чека."""
    user = _get_auth_from_request(request)
    if not user:
        return web.Response(status=401, text="Unauthorized")

    global _checker_state
    verified = _checker_state.get("verified_accounts", [])
    if not verified:
        verified = [
            r.get("raw_line") for r in _checker_state.get("results", [])
            if r.get("status") == "VALID" and r.get("raw_line")
        ]

    if not verified:
        return web.Response(
            status=404,
            text="Нет подтверждённых валидных аккаунтов для экспорта. Запустите чекер.\n",
            content_type="text/plain",
            charset="utf-8"
        )

    game_label = sanitize_folder_name(_checker_state.get("game", "") or "all")
    content = "\n".join(verified) + "\n"
    return web.Response(
        body=content,
        content_type="text/plain",
        charset="utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="ready_verified_{game_label}.txt"'
        }
    )


async def handle_checker_export_all(request: web.Request) -> web.Response:
    """Скачать полный отчёт проверки."""
    user = _get_auth_from_request(request)
    if not user:
        return web.Response(status=401, text="Unauthorized")

    global _checker_state
    results = _checker_state.get("results", [])
    if not results:
        return web.Response(status=404, text="Результаты чекера пусты.\n", content_type="text/plain", charset="utf-8")

    lines = [
        f"# ОТЧЕТ ПРОВЕРКИ АККАУНТОВ TWITCH",
        f"# Игра: {_checker_state.get('game', 'Все')} | Всего проверено: {len(results)} | Валидных: {_checker_state.get('valid_count', 0)}",
        f"# " + ("=" * 70),
    ]
    for idx, r in enumerate(results, start=1):
        lines.append(f"{idx}. {r.get('status_label', '')} {r.get('login', '')} [{r.get('game', '')}] | {r.get('reason', '')} | Токен: {r.get('masked_token', '')} | Строка: {r.get('raw_line', '')}")

    game_label = sanitize_folder_name(_checker_state.get("game", "") or "all")
    return web.Response(
        body="\n".join(lines) + "\n",
        content_type="text/plain",
        charset="utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="checker_report_{game_label}.txt"'
        }
    )


async def start_web_server(farmer, host: str = WEB_HOST, port: int = WEB_PORT):
    """Запуск встроенного асинхронного веб-сервера."""
    global _runner, _farmer_ref
    _farmer_ref = farmer

    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_post("/api/login", handle_login)
    app.router.add_get("/api/verify", handle_verify)
    app.router.add_get("/api/account_drops", handle_account_drops)
    app.router.add_get("/api/export_ready", handle_export_ready)
    app.router.add_post("/api/add_accounts", handle_add_accounts)
    app.router.add_post("/api/cancel_farm", handle_cancel_farm)
    app.router.add_post("/api/delete_account", handle_delete_account)
    app.router.add_post("/api/delete_game", handle_delete_game)
    app.router.add_post("/api/add_proxies", handle_add_proxies)
    app.router.add_get("/api/accounts_pool", handle_get_accounts_pool)
    app.router.add_post("/api/accounts_pool/pop", handle_pop_accounts_pool)
    app.router.add_post("/api/accounts_pool/add", handle_add_to_accounts_pool)
    app.router.add_post("/api/accounts_pool/save", handle_save_accounts_pool)
    app.router.add_get("/api/proxies_pool", handle_get_proxies_pool)
    app.router.add_post("/api/proxies_pool/add", handle_add_to_proxies_pool)
    app.router.add_post("/api/proxies_pool/save", handle_save_proxies_pool)
    app.router.add_post("/api/proxies_pool/delete", handle_delete_proxy_from_pool)
    app.router.add_post("/api/proxies_pool/checker/start", handle_proxy_checker_start)
    app.router.add_post("/api/proxies_pool/checker/stop", handle_proxy_checker_stop)
    app.router.add_get("/api/proxies_pool/checker/status", handle_proxy_checker_status)
    app.router.add_post("/api/proxies_pool/checker/transfer", handle_proxy_checker_transfer)
    app.router.add_get("/api/proxies_pool/auto_config", handle_get_proxy_auto_config)
    app.router.add_post("/api/proxies_pool/auto_config", handle_save_proxy_auto_config)
    app.router.add_post("/api/proxies_pool/auto_fetch_sources", handle_fetch_proxy_auto_sources)
    app.router.add_get("/api/campaigns", handle_get_campaigns)
    app.router.add_post("/api/campaigns/refresh", handle_refresh_campaigns)
    app.router.add_get("/api/campaigns/settings", handle_get_campaign_settings)
    app.router.add_post("/api/campaigns/settings", handle_save_campaign_settings)
    app.router.add_post("/api/campaigns/set_tier", handle_set_campaign_tier)
    app.router.add_post("/api/campaigns/test", handle_test_campaign_account)
    app.router.add_get("/api/campaigns/generator/settings", handle_get_generator_settings)
    app.router.add_post("/api/campaigns/generator/settings", handle_save_generator_settings)
    app.router.add_post("/api/campaigns/generator/sample", handle_generator_sample)
    app.router.add_post("/api/campaigns/generate_img", handle_generate_campaign_image)
    app.router.add_get("/api/campaigns/preview/{game}", handle_get_campaign_preview)
    app.router.add_get("/api/proxy_mode", handle_get_proxy_mode)
    app.router.add_post("/api/proxy_mode", handle_set_proxy_mode)
    app.router.add_post("/api/deploy_update", handle_deploy_update)
    app.router.add_post("/api/checker/start", handle_checker_start)
    app.router.add_post("/api/checker/stop", handle_checker_stop)
    app.router.add_get("/api/checker/status", handle_checker_status)
    app.router.add_get("/api/checker/export_valid", handle_checker_export_valid)
    app.router.add_get("/api/checker/export_all", handle_checker_export_all)
    app.router.add_get("/ws", handle_ws)
    app.router.add_static("/fonts/", path=str(FONTS_DIR), name="fonts")

    _runner = web.AppRunner(app)
    await _runner.setup()

    site = web.TCPSite(_runner, host, port)
    try:
        await site.start()
        ip_note = ""
        if host in ("0.0.0.0", "::", ""):
            ips = detect_local_ips()
            if len(ips) > 1:
                ip_note = f" | IP: {', '.join(ips)}"
        log.success(
            f"[ВЕБ-ПАНЕЛЬ] Запущена: {web_panel_url(host, port)} "
            f"(логин: {WEB_USERNAME}){ip_note} | Доступна по сети!"
        )
    except Exception as e:
        log.error(f"[ВЕБ-ПАНЕЛЬ] Не удалось запустить веб-сервер на {host}:{port}: {e}")


async def stop_web_server():
    """Корректная остановка веб-сервера."""
    global _runner
    if _runner:
        try:
            await _runner.cleanup()
        except Exception:
            pass
        _runner = None
