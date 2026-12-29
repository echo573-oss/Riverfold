"""
高德地图定位模块：坐标转换、距离计算、高德 API 调用、状态机管理、哨兵联动
"""

import json, time, math, asyncio, re, threading, weakref
from pathlib import Path

import httpx, aiosqlite

from http_pool import acquire_http_client

from config import (
    DATA_DIR, SETTINGS, atomic_write_json, get_key, get_sentinel_config,
    load_worldbook, save_chat_status,
)
import residents
from database import get_db
from private_messages import insert_private_message
from private_reply import prepare_private_reply
from ws import manager
from system_logs import room_log_context

# ── 文件路径 ──────────────────────────────────────
LOCATION_CONFIG_PATH = DATA_DIR / "location_config.json"
LOCATION_STATUS_PATH = DATA_DIR / "location_status.json"
AMAP_USAGE_PATH = DATA_DIR / "amap_usage.json"
WEATHER_CACHE_SECONDS = 60 * 60
WEATHER_RETRY_BACKOFF_SECONDS = 60
_HEARTBEAT_SEQ = 0
_STATUS_COMMIT_LOCK = threading.Lock()


class _LocationBroadcastState:
    __slots__ = ("active", "pending_seq", "pending_state_changed")

    def __init__(self) -> None:
        self.active = False
        self.pending_seq = 0
        self.pending_state_changed = False


_BROADCAST_STATES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, _LocationBroadcastState]] = (
    weakref.WeakKeyDictionary()
)


def _get_broadcast_state() -> _LocationBroadcastState | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    per_path = _BROADCAST_STATES.setdefault(loop, {})
    key = str(LOCATION_STATUS_PATH)
    state = per_path.get(key)
    if state is None:
        state = _LocationBroadcastState()
        per_path[key] = state
    return state


async def _publish_location_update(status: dict, *, state_changed: bool) -> None:
    """单飞单调推送最新位置状态：不持锁阻塞跨网络 I/O，并发完成时自动合并且严禁旧帧覆盖新帧。"""
    req_seq = int(status.get("heartbeat_seq") or 0)
    bstate = _get_broadcast_state()
    if bstate is None:
        await manager.broadcast(_build_location_update_event(status, state_changed=state_changed))
        return

    if bstate.active:
        if req_seq >= bstate.pending_seq:
            bstate.pending_seq = req_seq
        bstate.pending_state_changed = bstate.pending_state_changed or bool(state_changed)
        return

    bstate.active = True
    try:
        latest = _read_latest_committed_status()
        latest_seq = int(latest.get("heartbeat_seq") or 0)
        if req_seq > 0 and latest_seq > req_seq:
            target = latest
            target_changed = bool(state_changed or bstate.pending_state_changed)
            last_published_seq = latest_seq
        elif req_seq > 0 and latest_seq < req_seq:
            return
        else:
            target = status
            target_changed = bool(state_changed)
            last_published_seq = req_seq if req_seq > 0 else latest_seq

        if bstate.pending_seq <= last_published_seq:
            bstate.pending_seq = 0
            bstate.pending_state_changed = False

        await manager.broadcast(_build_location_update_event(target, state_changed=target_changed))

        while True:
            latest_now = _read_latest_committed_status()
            latest_seq_now = int(latest_now.get("heartbeat_seq") or 0)
            if latest_seq_now <= last_published_seq:
                if bstate.pending_seq <= last_published_seq:
                    bstate.pending_seq = 0
                    bstate.pending_state_changed = False
                break
            next_changed = bstate.pending_state_changed
            bstate.pending_seq = 0
            bstate.pending_state_changed = False
            await manager.broadcast(_build_location_update_event(latest_now, state_changed=next_changed))
            last_published_seq = latest_seq_now
    finally:
        bstate.active = False
        bstate.pending_seq = 0
        bstate.pending_state_changed = False

# ── 默认配置 ──────────────────────────────────────
DEFAULT_LOCATION_CONFIG = {
    "amap_key": "",                   # 高德 Web 服务 API Key
    "home_lng": 0.0,                  # 家的经度 (GCJ-02)
    "home_lat": 0.0,                  # 家的纬度 (GCJ-02)
    "home_threshold": 500,            # 离家阈值（米）
    "heartbeat_outdoor_min": 10,      # 外出时心跳间隔（分钟）
    "heartbeat_home_min": 10,         # 在家时心跳间隔（分钟）
    "poi_types": {                    # POI 搜索类型
        "餐饮美食": "050000",
        "风景名胜": "110000",
        "休闲娱乐": "100000",
        "购物": "060000",
    },
    "poi_radius": 2000,               # POI 搜索半径（米）
    "movement_threshold": 500,        # 外出时"显著移动"判定距离（米）
    "enabled": False,                 # 定位功能总开关
    "quiet_hours_enabled": False,     # 静默时段开关
    "quiet_hours_start": "00:00",     # 静默开始
    "quiet_hours_end": "08:00",       # 静默结束
}


def load_location_config() -> dict:
    if LOCATION_CONFIG_PATH.exists():
        try:
            cfg = json.loads(LOCATION_CONFIG_PATH.read_text(encoding="utf-8"))
            for k, v in DEFAULT_LOCATION_CONFIG.items():
                cfg.setdefault(k, v)
            return cfg
        except Exception:
            pass
    return dict(DEFAULT_LOCATION_CONFIG)


def save_location_config(cfg: dict):
    atomic_write_json(LOCATION_CONFIG_PATH, cfg)


# ── 位置状态 ──────────────────────────────────────
DEFAULT_LOCATION_STATUS = {
    "state": "unknown",        # unknown / at_home / outside
    "lng": 0.0,
    "lat": 0.0,
    "accuracy": 0.0,
    "address": "",
    "adcode": "",
    "weather": {},             # 实况天气
    "forecast": [],            # 天气预报
    "weather_fetched_at": 0,   # 本地成功获取天气的时间
    "weather_adcode": "",      # 当前天气数据实际对应的城市 adcode
    "weather_failed_at": 0,    # 最近一次天气请求失败的时间（用于短退避重试）
    "nearby_pois": {},         # {类型名: [poi...]}
    "updated_at": 0,
    "state_changed_at": 0,
    "distance_from_home": 0,
    "heartbeat_seq": 0,
    "location_sampled_at": 0,
    "step_updated_at": 0,
    "step_seq": 0,
}


def load_location_status() -> dict:
    if LOCATION_STATUS_PATH.exists():
        try:
            data = json.loads(LOCATION_STATUS_PATH.read_text(encoding="utf-8"))
            for k, v in DEFAULT_LOCATION_STATUS.items():
                data.setdefault(k, v)
            return data
        except Exception:
            pass
    return dict(DEFAULT_LOCATION_STATUS)


def save_location_status(data: dict):
    atomic_write_json(LOCATION_STATUS_PATH, data)


def load_amap_usage() -> dict:
    """读取今日高德请求计数；跨天自动从零开始。"""
    today = time.strftime("%Y-%m-%d", time.localtime())
    empty = {
        "date": today,
        "counts": {"regeo": 0, "weather": 0, "poi": 0, "total": 0},
    }
    if not AMAP_USAGE_PATH.exists():
        return empty
    try:
        data = json.loads(AMAP_USAGE_PATH.read_text(encoding="utf-8"))
        if data.get("date") != today:
            return empty
        counts = data.get("counts", {})
        for key in empty["counts"]:
            counts.setdefault(key, 0)
        return {"date": today, "counts": counts}
    except Exception:
        return empty


def record_amap_usage(service: str):
    """在发出请求前计数，失败请求也纳入本地用量估算。"""
    if service not in {"regeo", "weather", "poi"}:
        return
    try:
        usage = load_amap_usage()
        usage["counts"][service] += 1
        usage["counts"]["total"] += 1
        atomic_write_json(AMAP_USAGE_PATH, usage)
    except Exception:
        pass


# ── WGS84 → GCJ-02 坐标转换 ─────────────────────
PI = math.pi
_a = 6378245.0
_ee = 0.00669342162296594323


def _out_of_china(lng: float, lat: float) -> bool:
    return lng < 72.004 or lng > 137.8347 or lat < 0.8293 or lat > 55.8271


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * PI) + 40.0 * math.sin(y / 3.0 * PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * PI) + 320 * math.sin(y * PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * PI) + 40.0 * math.sin(x / 3.0 * PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * PI) + 300.0 * math.sin(x / 30.0 * PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(wgs_lng: float, wgs_lat: float) -> tuple[float, float]:
    if _out_of_china(wgs_lng, wgs_lat):
        return wgs_lng, wgs_lat
    dlat = _transform_lat(wgs_lng - 105.0, wgs_lat - 35.0)
    dlng = _transform_lng(wgs_lng - 105.0, wgs_lat - 35.0)
    radlat = wgs_lat / 180.0 * PI
    magic = math.sin(radlat)
    magic = 1 - _ee * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_a * (1 - _ee)) / (magic * sqrtmagic) * PI)
    dlng = (dlng * 180.0) / (_a / sqrtmagic * math.cos(radlat) * PI)
    return wgs_lng + dlng, wgs_lat + dlat


# ── Haversine 距离计算（米） ──────────────────────
def haversine(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    R = 6371000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# ── 高德 API 调用 ────────────────────────────────
async def amap_regeo(lng: float, lat: float, key: str) -> dict | None:
    """逆地理编码：坐标 → 地址 + adcode"""
    url = "https://restapi.amap.com/v3/geocode/regeo"
    params = {"key": key, "location": f"{lng},{lat}", "extensions": "base"}
    try:
        async with acquire_http_client(httpx, timeout=15) as client:
            record_amap_usage("regeo")
            resp = await client.get(url, params=params)
            data = resp.json()
            if data.get("status") == "1" and data.get("regeocode"):
                rc = data["regeocode"]
                return {
                    "address": rc.get("formatted_address", ""),
                    "adcode": rc.get("addressComponent", {}).get("adcode", ""),
                    "province": rc.get("addressComponent", {}).get("province", ""),
                    "city": rc.get("addressComponent", {}).get("city", ""),
                    "district": rc.get("addressComponent", {}).get("district", ""),
                }
    except Exception as e:
        print(f"[Location] 逆地理编码失败: {e}")
    return None


async def amap_weather(adcode: str, key: str) -> dict:
    """天气查询：实况 + 预报"""
    result = {"live": {}, "forecast": []}
    try:
        async with acquire_http_client(httpx, timeout=15) as client:
            record_amap_usage("weather")
            live_resp = await client.get(
                "https://restapi.amap.com/v3/weather/weatherInfo",
                params={"key": key, "city": adcode, "extensions": "base"},
            )
            live_data = live_resp.json()
            if live_data.get("status") == "1" and live_data.get("lives"):
                result["live"] = live_data["lives"][0]

            record_amap_usage("weather")
            fc_resp = await client.get(
                "https://restapi.amap.com/v3/weather/weatherInfo",
                params={"key": key, "city": adcode, "extensions": "all"},
            )
            fc_data = fc_resp.json()
            if fc_data.get("status") == "1" and fc_data.get("forecasts"):
                result["forecast"] = fc_data["forecasts"][0].get("casts", [])
    except Exception as e:
        print(f"[Location] 天气查询失败: {e}")
    return result


WEATHER_CMD_PATTERN = re.compile(r"\[WEATHER\s*[：:]\s*([^\]]+)\]", re.IGNORECASE)
_CITY_ADCODE_CACHE: dict[str, dict[str, str]] = {}
_CURRENT_LOCATION_WEATHER_TOKENS = {"当前", "本地", "这里", "附近", "当前位置", "current"}


async def amap_city_adcode(city_name: str, key: str) -> dict[str, str] | None:
    """将中国国内城市/区县名称解析为高德 adcode。"""
    normalized = (city_name or "").strip()
    if not normalized or not key:
        return None
    cached = _CITY_ADCODE_CACHE.get(normalized)
    if cached:
        return dict(cached)
    url = "https://restapi.amap.com/v3/config/district"
    params = {"key": key, "keywords": normalized, "subdistrict": 0, "extensions": "base"}
    try:
        async with acquire_http_client(httpx, timeout=15) as client:
            resp = await client.get(url, params=params)
            data = resp.json()
        if data.get("status") == "1" and data.get("districts"):
            d = data["districts"][0]
            adcode = str(d.get("adcode") or "").strip()
            name = str(d.get("name") or normalized).strip()
            if adcode:
                info = {"adcode": adcode, "name": name}
                _CITY_ADCODE_CACHE[normalized] = info
                return dict(info)
    except Exception as e:
        print(f"[Location] 城市行政区划查询失败({normalized}): {e}")
    return None


def format_amap_weather_result(city_label: str, data: dict) -> str:
    """格式化高德实况与预报天气为模型可读文本。"""
    live = data.get("live") if isinstance(data, dict) else {}
    forecast = data.get("forecast") if isinstance(data, dict) else []
    if not live and not forecast:
        return f"【{city_label}】未获取到有效天气数据。"

    lines = [f"【{city_label}（高德实时天气）】"]
    if isinstance(live, dict) and live:
        loc_parts = [p for p in (live.get("province"), live.get("city")) if p]
        loc_text = " ".join(dict.fromkeys(loc_parts)) or city_label
        weather = live.get("weather", "")
        temp = live.get("temperature", "")
        humidity = live.get("humidity", "")
        wind_dir = live.get("winddirection", "")
        wind_pow = live.get("windpower", "")
        report_time = live.get("reporttime", "")
        live_parts = [f"地区：{loc_text}"]
        if weather:
            live_parts.append(f"天气：{weather}")
        if temp != "":
            live_parts.append(f"实时温度：{temp}°C")
        if humidity != "":
            live_parts.append(f"湿度：{humidity}%")
        if wind_dir or wind_pow:
            live_parts.append(f"风向风力：{wind_dir}风{wind_pow}级" if wind_dir else f"风力：{wind_pow}级")
        if report_time:
            live_parts.append(f"发布时间：{report_time}")
        lines.append("实况：" + " | ".join(live_parts))

    if isinstance(forecast, list) and forecast:
        lines.append("预报：")
        for cast in forecast[:4]:
            if not isinstance(cast, dict):
                continue
            date = cast.get("date", "")
            day_w = cast.get("dayweather", "")
            night_w = cast.get("nightweather", "")
            day_t = cast.get("daytemp", "")
            night_t = cast.get("nighttemp", "")
            w_desc = day_w if day_w == night_w else f"{day_w}转{night_w}"
            lines.append(f"- {date}：{w_desc}，{night_t}~{day_t}°C")

    return "\n".join(lines)


def format_weather_system_message(actor_name: str, cities: list[str]) -> str:
    cleaned = [c.strip() for c in cities if c and c.strip()][:3]
    target = "、".join(f"「{c}」" for c in cleaned) if cleaned else "天气"
    return f"{actor_name}查询了{target}的实时天气"


async def query_amap_weather_for_cities(cities: list[str]) -> str:
    """按城市名列表查询高德实时天气与预报。"""
    cfg = load_location_config()
    amap_key = (cfg.get("amap_key") or "").strip()
    if not amap_key:
        return "【高德天气查询】\n未配置高德地图 API Key。"

    unique_cities: list[str] = []
    for raw in cities:
        name = (raw or "").strip()
        if name and name not in unique_cities:
            unique_cities.append(name)
        if len(unique_cities) >= 3:
            break

    if not unique_cities:
        return "【高德天气查询】\n未指定查询城市。"

    sections: list[str] = []
    for city in unique_cities:
        if city.lower() in _CURRENT_LOCATION_WEATHER_TOKENS:
            status = load_location_status()
            adcode = str(status.get("adcode") or "").strip()
            if not adcode:
                sections.append("【当前位置】尚未获取当前位置的行政区划编码，请指定具体城市名（如 杭州）。")
                continue
            label = str(status.get("address") or "当前位置").strip()
            data = await amap_weather(adcode, amap_key)
            sections.append(format_amap_weather_result(label, data))
            continue

        info = await amap_city_adcode(city, amap_key)
        if not info:
            sections.append(
                f"【{city}】未在高德行政区划中找到该城市（高德天气仅支持中国国内省市区县；若是海外城市请改用 [WEB_SEARCH:...]）。"
            )
            continue
        data = await amap_weather(info["adcode"], amap_key)
        sections.append(format_amap_weather_result(info["name"], data))

    return "\n\n".join(sections).strip()


async def amap_poi_search(lng: float, lat: float, types: str, key: str, radius: int = 2000) -> list:
    """周边 POI 搜索"""
    url = "https://restapi.amap.com/v3/place/around"
    params = {
        "key": key,
        "location": f"{lng},{lat}",
        "types": types,
        "radius": radius,
        "offset": 10,
        "page": 1,
        "extensions": "all",
        "sortrule": "distance",
    }
    try:
        async with acquire_http_client(httpx, timeout=15) as client:
            record_amap_usage("poi")
            resp = await client.get(url, params=params)
            data = resp.json()
            if data.get("status") == "1":
                pois = data.get("pois", [])
                # 只保留关键字段，减少存储体积
                return [
                    {
                        "name": p.get("name", ""),
                        "type": p.get("type", ""),
                        "address": p.get("address", ""),
                        "distance": p.get("distance", ""),
                        "tel": p.get("tel", "") if p.get("tel") != "[]" else "",
                        "rating": (p.get("biz_ext") or {}).get("rating", ""),
                        "cost": (p.get("biz_ext") or {}).get("cost", ""),
                        "location": p.get("location", ""),
                        "photos": [ph.get("url", "") for ph in (p.get("photos") or []) if ph.get("url")][:1],
                    }
                    for p in pois
                ]
    except Exception as e:
        print(f"[Location] POI搜索失败: {e}")
    return []


STEP_RESET_HOUR = 5
PROMPT_LOCATION_STALE_SECONDS = 60 * 60
PROMPT_WEATHER_FRESH_SECONDS = 3 * 60 * 60
PROMPT_WEATHER_MAX_AGE_SECONDS = 6 * 60 * 60


def _step_logical_date(ts: float | None = None) -> str:
    """按凌晨 5:00 切日的本地逻辑日期，与安卓端 getLogicalDate() 保持一致。"""
    target = time.time() if ts is None else float(ts)
    return time.strftime("%Y-%m-%d", time.localtime(target - STEP_RESET_HOUR * 3600))


def _format_stale_age(age_seconds: float) -> str:
    age = max(0.0, float(age_seconds))
    if age < 3600:
        return f"约{max(1, int(age // 60))}分钟"
    if age < 48 * 3600:
        return f"约{int(age // 3600)}小时"
    return f"约{int(age // 86400)}天"


def _next_heartbeat_seq() -> int:
    global _HEARTBEAT_SEQ
    with _STATUS_COMMIT_LOCK:
        try:
            stored_seq = int(load_location_status().get("heartbeat_seq") or 0)
        except Exception:
            stored_seq = 0
        _HEARTBEAT_SEQ = max(_HEARTBEAT_SEQ, stored_seq) + 1
        return _HEARTBEAT_SEQ


def _read_latest_committed_status() -> dict:
    with _STATUS_COMMIT_LOCK:
        return load_location_status()


def _is_committed_status_current(status: dict) -> bool:
    seq = int(status.get("heartbeat_seq") or 0)
    if seq <= 0:
        return True
    with _STATUS_COMMIT_LOCK:
        stored_seq = int(load_location_status().get("heartbeat_seq") or 0)
        return seq >= stored_seq


def _save_chat_status_if_current(text: str, status: dict) -> bool:
    seq = int(status.get("heartbeat_seq") or 0)
    with _STATUS_COMMIT_LOCK:
        if seq > 0:
            stored_seq = int(load_location_status().get("heartbeat_seq") or 0)
            if seq < stored_seq:
                return False
        save_chat_status(text)
        return True


def _build_location_update_event(status: dict, *, state_changed: bool) -> dict:
    pois = status.get("nearby_pois") or {}
    return {
        "type": "location_update",
        "data": {
            "state": status.get("state", "unknown"),
            "lng": status.get("lng", 0.0),
            "lat": status.get("lat", 0.0),
            "accuracy": status.get("accuracy", 0.0),
            "address": status.get("address", ""),
            "distance_from_home": status.get("distance_from_home", -1),
            "weather": status.get("weather") or {},
            "nearby_pois": pois if pois else None,
            "updated_at": status.get("updated_at", 0),
            "state_changed": state_changed,
            "heartbeat_seq": int(status.get("heartbeat_seq") or 0),
        },
    }


def _normalize_epoch_seconds(ts: float | None) -> float | None:
    if ts is None:
        return None
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return None
    if math.isnan(val) or math.isinf(val) or val <= 0:
        return None
    if val > 1e11:
        val /= 1000.0
    return val


def _effective_weather_adcode(status: dict) -> str:
    weather_adcode = str(status.get("weather_adcode") or "").strip()
    if weather_adcode:
        return weather_adcode
    if status.get("weather") or status.get("forecast"):
        return str(status.get("adcode") or "").strip()
    return ""


def _weather_matches_location(status: dict) -> bool:
    if not (status.get("weather") or status.get("forecast")):
        return False
    cur_adcode = str(status.get("adcode") or "").strip()
    w_adcode = _effective_weather_adcode(status)
    if cur_adcode and w_adcode and cur_adcode != w_adcode:
        return False
    return True


def _is_location_snapshot_stale(
    latest_status: dict,
    *,
    req_seq: int,
    received_at: float,
    sample_ts: float | None,
) -> bool:
    stored_seq = int(latest_status.get("heartbeat_seq") or 0)
    stored_sample_ts = _normalize_epoch_seconds(latest_status.get("location_sampled_at")) or 0.0
    stored_updated_at = float(latest_status.get("updated_at") or 0)
    if sample_ts is not None and stored_sample_ts > 0:
        if sample_ts < stored_sample_ts:
            return True
        if sample_ts == stored_sample_ts and stored_seq > req_seq:
            return True
        return False
    if stored_seq > req_seq:
        return True
    if stored_seq == 0 and stored_updated_at > received_at:
        return True
    return False


def _apply_steps_to_status(
    target_status: dict,
    old_status: dict,
    steps: int | None,
    step_logical_date: str | None,
    now: float,
    *,
    step_ts: float | None = None,
    req_seq: int = 0,
    allow_overwrite: bool = False,
) -> None:
    """写入步数并按凌晨 5:00 逻辑日及采样顺序合并步数，避免旧样本倒退或跨日残留。"""
    current_logical_date = _step_logical_date(now)
    old_step_date = str(old_status.get("step_logical_date") or "").strip() or (
        _step_logical_date(float(old_status["updated_at"]))
        if old_status.get("updated_at")
        else ""
    )
    old_steps = old_status.get("steps")
    old_step_ts = float(old_status.get("step_updated_at") or old_status.get("updated_at") or 0)
    old_step_seq = int(old_status.get("step_seq") or old_status.get("heartbeat_seq") or 0)

    if steps is not None:
        incoming_date = str(step_logical_date or "").strip() or current_logical_date
        eff_step_ts = float(step_ts if step_ts is not None else now)
        if not allow_overwrite and old_steps is not None and old_step_date == current_logical_date:
            if incoming_date < old_step_date:
                target_status["steps"] = old_steps
                target_status["step_logical_date"] = old_step_date
                target_status["step_updated_at"] = old_step_ts
                target_status["step_seq"] = old_step_seq
                return
            if incoming_date == old_step_date:
                is_older_sample = eff_step_ts < old_step_ts or (
                    eff_step_ts == old_step_ts and req_seq and old_step_seq and req_seq < old_step_seq
                )
                if is_older_sample or (steps < int(old_steps) and eff_step_ts <= old_step_ts):
                    target_status["steps"] = old_steps
                    target_status["step_logical_date"] = old_step_date
                    target_status["step_updated_at"] = old_step_ts
                    target_status["step_seq"] = old_step_seq
                    return
        target_status["steps"] = steps
        target_status["step_logical_date"] = incoming_date
        target_status["step_updated_at"] = eff_step_ts
        target_status["step_seq"] = req_seq or old_step_seq
        return

    if old_steps is not None and old_step_date == current_logical_date:
        target_status["steps"] = old_steps
        target_status["step_logical_date"] = old_step_date
        target_status["step_updated_at"] = old_step_ts
        target_status["step_seq"] = old_step_seq
    else:
        target_status.pop("steps", None)
        target_status.pop("step_logical_date", None)
        target_status.pop("step_updated_at", None)
        target_status.pop("step_seq", None)


def _merge_steps_into_latest_status(
    latest_status: dict,
    steps: int | None,
    step_logical_date: str | None,
    now: float,
    *,
    step_ts: float,
    req_seq: int,
) -> bool:
    """仅当较晚到达的心跳携带了更新的有效步数时，合并步数但不覆盖位置状态。"""
    if steps is None:
        return False
    stored_seq = int(latest_status.get("heartbeat_seq") or 0)
    if req_seq < stored_seq:
        return False
    prev_steps = latest_status.get("steps")
    prev_date = latest_status.get("step_logical_date")
    prev_ts = latest_status.get("step_updated_at")
    updated = dict(latest_status)
    _apply_steps_to_status(
        updated,
        latest_status,
        steps,
        step_logical_date,
        now,
        step_ts=step_ts,
        req_seq=req_seq,
    )
    if (
        updated.get("steps") == prev_steps
        and updated.get("step_logical_date") == prev_date
        and updated.get("step_updated_at") == prev_ts
    ):
        return False
    save_location_status(updated)
    return True


# ── 位置信息格式化（供 prompt 注入） ───────────────
def format_location_for_prompt() -> str:
    """格式化当前位置状态，供哨兵/Core prompt 使用"""
    status = load_location_status()
    if status.get("state") == "unknown" or status.get("updated_at", 0) == 0:
        return ""

    cfg = load_location_config()
    if not cfg.get("enabled"):
        return ""

    now = time.time()
    updated_at = float(status.get("updated_at") or 0)
    today_str = time.strftime("%Y-%m-%d", time.localtime(now))
    updated_local = time.localtime(updated_at)
    updated_date = time.strftime("%Y-%m-%d", updated_local)
    same_day = updated_date == today_str
    age = max(0.0, now - updated_at)

    lines = []
    state_label = {"at_home": "在家", "outside": "外出中"}.get(status["state"], "未知")
    lines.append(f"当前位置状态：{state_label}")

    if status.get("address"):
        lines.append(f"当前位置：{status['address']}")

    if status.get("distance_from_home", 0) > 0:
        d = status["distance_from_home"]
        d_str = f"{d / 1000:.1f}km" if d >= 1000 else f"{int(d)}m"
        lines.append(f"距离家：{d_str}")

    w = status.get("weather", {})
    if w and _weather_matches_location(status):
        weather_ts = float(status.get("weather_fetched_at") or updated_at or 0)
        weather_date = time.strftime("%Y-%m-%d", time.localtime(weather_ts)) if weather_ts > 0 else ""
        weather_age = max(0.0, now - weather_ts) if weather_ts > 0 else float("inf")
        if weather_date == today_str and weather_age <= PROMPT_WEATHER_MAX_AGE_SECONDS:
            weather_prefix = (
                "天气："
                if weather_age <= PROMPT_WEATHER_FRESH_SECONDS
                else "天气（历史缓存）："
            )
            weather_text = f"{weather_prefix}{w.get('weather', '')} {w.get('temperature', '')}°C"
            if w.get("humidity"):
                weather_text += f" 湿度{w['humidity']}%"
            if w.get("winddirection"):
                weather_text += f" {w['winddirection']}风{w.get('windpower', '')}级"
            lines.append(weather_text)

    step_date = str(status.get("step_logical_date") or "").strip() or _step_logical_date(updated_at)
    if status.get("steps") is not None and step_date == _step_logical_date(now):
        lines.append(f"今日运动步数：{status['steps']} 步")

    if updated_at:
        if same_day and age < PROMPT_LOCATION_STALE_SECONDS:
            lines.append(f"位置更新时间：{time.strftime('%H:%M:%S', updated_local)}")
        elif same_day:
            lines.append(
                f"位置更新时间：{time.strftime('%H:%M:%S', updated_local)}"
                f"（距今{_format_stale_age(age)}，手机可能未及时上报，仅供参考）"
            )
        else:
            lines.append(
                f"位置更新时间：{time.strftime('%Y-%m-%d %H:%M:%S', updated_local)}"
                f"（非今日，距今{_format_stale_age(age)}，手机未及时上报，仅供参考）"
            )

    return "\n".join(lines)


def format_nearby_pois_for_prompt() -> str:
    """格式化周边 POI 数据，供 Core 回答用户提问时使用"""
    status = load_location_status()
    pois = status.get("nearby_pois", {})
    if not pois:
        return ""

    lines = ["以下是用户当前位置周边的信息："]
    for category, items in pois.items():
        if not items:
            continue
        lines.append(f"\n【{category}】")
        for p in items[:8]:
            entry = f"  - {p['name']}"
            if p.get("distance"):
                d = int(p["distance"])
                entry += f"（{d}m）"
            if p.get("rating") and p["rating"] != "[]":
                entry += f" ⭐{p['rating']}"
            if p.get("cost") and p["cost"] != "[]":
                entry += f" 人均¥{p['cost']}"
            if p.get("address") and p["address"] != "[]":
                entry += f" | {p['address']}"
            lines.append(entry)

    return "\n".join(lines)


# ── 静默时段检查 ─────────────────────────────────
def is_location_quiet_hours() -> bool:
    """检查当前是否处于定位静默时段"""
    cfg = load_location_config()
    if not cfg.get("quiet_hours_enabled", False):
        return False
    start_str = cfg.get("quiet_hours_start", "00:00")
    end_str = cfg.get("quiet_hours_end", "08:00")
    try:
        sh, sm = map(int, start_str.split(":"))
        eh, em = map(int, end_str.split(":"))
    except (ValueError, AttributeError):
        return False
    now = time.localtime()
    cur = now.tm_hour * 60 + now.tm_min
    start = sh * 60 + sm
    end = eh * 60 + em
    if start <= end:
        return start <= cur < end
    else:  # 跨午夜
        return cur >= start or cur < end


# ── 心跳处理核心逻辑 ─────────────────────────────
async def process_heartbeat(
    lng: float,
    lat: float,
    accuracy: float = 0.0,
    is_gcj02: bool = False,
    skip_sentinel: bool = False,
    force_full: bool = False,
    steps: int | None = None,
    step_logical_date: str | None = None,
    sampled_at: float | None = None,
    sent_at: float | None = None,
    step_sampled_at: float | None = None,
) -> dict:
    """
    处理一次定位心跳。
    lng/lat: 坐标（默认 WGS84，is_gcj02=True 时为 GCJ-02）
    force_full: 强制全量刷新（地理编码+天气+POI）
    返回处理结果摘要。
    """
    cfg = load_location_config()
    amap_key = cfg.get("amap_key", "")
    received_at = time.time()
    req_seq = _next_heartbeat_seq()
    sample_ts = None if force_full else _normalize_epoch_seconds(sampled_at)
    step_ts = (
        _normalize_epoch_seconds(step_sampled_at)
        or _normalize_epoch_seconds(sent_at)
        or received_at
    )

    # 坐标转换（即使没有 API Key 也先做，以便保存坐标）
    if not is_gcj02:
        gcj_lng, gcj_lat = wgs84_to_gcj02(lng, lat)
    else:
        gcj_lng, gcj_lat = lng, lat

    if not amap_key:
        # 没有高德 Key 时，只保存坐标（set-home 用）
        with _STATUS_COMMIT_LOCK:
            old_status = load_location_status()
            if _is_location_snapshot_stale(old_status, req_seq=req_seq, received_at=received_at, sample_ts=sample_ts):
                _merge_steps_into_latest_status(
                    old_status, steps, step_logical_date, received_at, step_ts=step_ts, req_seq=req_seq,
                )
                return {"stale": True, "skipped": True, "reason": "stale_heartbeat", "state": old_status.get("state", "unknown")}
            old_snapshot = dict(old_status)
            old_status["lng"] = round(gcj_lng, 6)
            old_status["lat"] = round(gcj_lat, 6)
            old_status["accuracy"] = accuracy
            old_status["updated_at"] = received_at
            old_status["heartbeat_seq"] = req_seq
            if sample_ts is not None:
                old_status["location_sampled_at"] = sample_ts
            _apply_steps_to_status(
                old_status, old_snapshot, steps, step_logical_date, received_at,
                step_ts=step_ts, req_seq=req_seq, allow_overwrite=force_full,
            )
            save_location_status(old_status)
        return {"state": old_status.get("state", "unknown"), "error": "高德 API Key 未配置，仅保存坐标"}

    # 静默时段：只更新坐标，不调 API、不触发哨兵
    if is_location_quiet_hours():
        with _STATUS_COMMIT_LOCK:
            old_status = load_location_status()
            if _is_location_snapshot_stale(old_status, req_seq=req_seq, received_at=received_at, sample_ts=sample_ts):
                _merge_steps_into_latest_status(
                    old_status, steps, step_logical_date, received_at, step_ts=step_ts, req_seq=req_seq,
                )
                return {"stale": True, "skipped": True, "reason": "stale_heartbeat", "state": old_status.get("state", "unknown")}
            old_snapshot = dict(old_status)
            old_status["lng"] = round(gcj_lng, 6)
            old_status["lat"] = round(gcj_lat, 6)
            old_status["accuracy"] = accuracy
            old_status["updated_at"] = received_at
            old_status["heartbeat_seq"] = req_seq
            if sample_ts is not None:
                old_status["location_sampled_at"] = sample_ts
            _apply_steps_to_status(
                old_status, old_snapshot, steps, step_logical_date, received_at,
                step_ts=step_ts, req_seq=req_seq, allow_overwrite=force_full,
            )
            save_location_status(old_status)
        print("[Location] 当前处于静默时段，仅保存坐标")
        return {"skipped": True, "reason": "quiet_hours", "state": old_status.get("state", "unknown")}

    old_status = load_location_status()
    if _is_location_snapshot_stale(old_status, req_seq=req_seq, received_at=received_at, sample_ts=sample_ts):
        with _STATUS_COMMIT_LOCK:
            latest = load_location_status()
            if _is_location_snapshot_stale(latest, req_seq=req_seq, received_at=received_at, sample_ts=sample_ts):
                _merge_steps_into_latest_status(
                    latest, steps, step_logical_date, received_at, step_ts=step_ts, req_seq=req_seq,
                )
                return {
                    "stale": True,
                    "skipped": True,
                    "reason": "stale_heartbeat",
                    "state": latest.get("state", "unknown"),
                    "old_state": latest.get("state", "unknown"),
                    "state_changed": False,
                    "address": latest.get("address", ""),
                    "distance_from_home": latest.get("distance_from_home", -1),
                }
            old_status = latest

    old_state = old_status.get("state", "unknown")

    # ── 1. 计算与家的距离 → 判断状态 ──
    home_lng = cfg.get("home_lng", 0)
    home_lat = cfg.get("home_lat", 0)
    home_not_set = (home_lng == 0 and home_lat == 0)
    if home_not_set:
        distance_home = -1
    else:
        distance_home = haversine(gcj_lng, gcj_lat, home_lng, home_lat)

    threshold = cfg.get("home_threshold", 500)
    if home_not_set:
        new_state = old_state if old_state != "unknown" else "unknown"
    elif distance_home <= threshold:
        new_state = "at_home"
    else:
        new_state = "outside"

    state_changed = (old_state != new_state
                     and old_state != "unknown"
                     and new_state != "unknown")

    # ── 2. 计算与上次 API 调用位置的距离 → 判断是否显著移动 ──
    last_api_lng = old_status.get("last_api_lng", 0)
    last_api_lat = old_status.get("last_api_lat", 0)
    movement_threshold = cfg.get("movement_threshold", 500)
    if last_api_lng and last_api_lat:
        moved_distance = haversine(gcj_lng, gcj_lat, last_api_lng, last_api_lat)
    else:
        moved_distance = float('inf')  # 首次一定做全量

    significant_move = moved_distance >= movement_threshold

    # ── 3. 天气过期 / 跨城市 / 失败退避检查 ──
    now = received_at
    weather_fetched_at = float(old_status.get("weather_fetched_at", 0) or 0)
    weather_failed_at = float(old_status.get("weather_failed_at", 0) or 0)
    prev_weather_adcode = _effective_weather_adcode(old_status)
    weather_stale = (
        weather_fetched_at <= 0
        or now - weather_fetched_at >= WEATHER_CACHE_SECONDS
    )
    weather_retry_ready = (
        force_full
        or weather_failed_at <= 0
        or (now - weather_failed_at >= WEATHER_RETRY_BACKOFF_SECONDS)
    )

    # ── 4. 三级处理逻辑 ──
    #   级别1（轻量）: 没有显著移动 → 只存坐标（天气缓存过期或跨城缺天气时仅刷新天气）
    #   级别2（刷新）: 显著移动     → 刷新地址，天气按城市校验+缓存，不自动搜索 POI
    #   级别3（全量）: 状态变化     → 刷新 + 哨兵通知；手动 force_full 才刷新 POI
    need_full_api = state_changed or significant_move or force_full

    if need_full_api:
        # ── 刷新级/全量级：刷新地址；天气校验城市归属；POI 仅手动全量刷新 ──
        geo_info = await amap_regeo(gcj_lng, gcj_lat, amap_key)
        address = geo_info["address"] if geo_info else ""
        adcode = geo_info["adcode"] if geo_info else old_status.get("adcode", "")

        adcode_changed = bool(adcode and adcode != old_status.get("adcode", ""))
        weather_city_mismatch = bool(adcode and prev_weather_adcode and prev_weather_adcode != adcode)
        weather_missing = bool(adcode and not (old_status.get("weather") or old_status.get("forecast")))
        weather_adcode = prev_weather_adcode

        if weather_city_mismatch:
            # 进入新城市后，绝不继续沿用旧城市天气作为当前城市缓存
            weather_data = {"live": {}, "forecast": []}
            weather_fetched_at = 0
            weather_adcode = ""
        else:
            weather_data = {
                "live": old_status.get("weather", {}),
                "forecast": old_status.get("forecast", []),
            }

        should_fetch_weather = bool(
            adcode and (
                adcode_changed
                or (weather_city_mismatch and weather_retry_ready)
                or (weather_missing and weather_retry_ready)
                or (weather_stale and weather_retry_ready)
            )
        )
        if should_fetch_weather:
            fresh_weather = await amap_weather(adcode, amap_key)
            if fresh_weather.get("live") or fresh_weather.get("forecast"):
                weather_data = fresh_weather
                weather_fetched_at = now
                weather_adcode = adcode
                weather_failed_at = 0
            else:
                weather_failed_at = now

        nearby_pois = old_status.get("nearby_pois", {})
        if force_full and new_state == "outside":
            poi_types = cfg.get("poi_types", DEFAULT_LOCATION_CONFIG["poi_types"])
            poi_radius = cfg.get("poi_radius", 2000)
            nearby_pois = {}
            for label, type_code in poi_types.items():
                pois = await amap_poi_search(gcj_lng, gcj_lat, type_code, amap_key, poi_radius)
                nearby_pois[label] = pois
        # 回家时保留上次外出的 POI 缓存，方便用户查看；下次外出会覆盖刷新

        api_lng = round(gcj_lng, 6)
        api_lat = round(gcj_lat, 6)
        print(f"[Location] 全量/刷新处理: moved={moved_distance:.0f}m, state_changed={state_changed}")
    else:
        # ── 轻量级：复用上次数据 ──
        address = old_status.get("address", "")
        adcode = old_status.get("adcode", "")
        weather_city_mismatch = bool(adcode and prev_weather_adcode and prev_weather_adcode != adcode)
        weather_missing = bool(adcode and not (old_status.get("weather") or old_status.get("forecast")))
        weather_adcode = prev_weather_adcode
        if weather_city_mismatch:
            weather_data = {"live": {}, "forecast": []}
            weather_fetched_at = 0
            weather_adcode = ""
        else:
            weather_data = {"live": old_status.get("weather", {}), "forecast": old_status.get("forecast", [])}
        nearby_pois = old_status.get("nearby_pois", {})
        api_lng = last_api_lng
        api_lat = last_api_lat

        # 跨城市前次天气失败（按短退避重试）、或同城天气过期时单独刷新天气
        should_fetch_weather = bool(
            adcode and amap_key and weather_retry_ready and (
                weather_city_mismatch or weather_missing or weather_stale
            )
        )
        if should_fetch_weather:
            fresh_weather = await amap_weather(adcode, amap_key)
            if fresh_weather.get("live") or fresh_weather.get("forecast"):
                weather_data = fresh_weather
                weather_fetched_at = now
                weather_adcode = adcode
                weather_failed_at = 0
                print(f"[Location] 轻量处理: 刷新天气数据")
            else:
                weather_failed_at = now
                print(f"[Location] 轻量处理: 天气刷新失败，已记录退避等待下次重试")
        else:
            print(f"[Location] 轻量处理: moved={moved_distance:.0f}m, 复用缓存数据")

    # ── 5. 提交临界区：仅允许未过时的最新快照落盘并触发广播/哨兵 ──
    with _STATUS_COMMIT_LOCK:
        latest_status = load_location_status()
        if _is_location_snapshot_stale(
            latest_status, req_seq=req_seq, received_at=received_at, sample_ts=sample_ts,
        ):
            _merge_steps_into_latest_status(
                latest_status, steps, step_logical_date, received_at, step_ts=step_ts, req_seq=req_seq,
            )
            print(f"[Location] 拒绝过时心跳快照: req_seq={req_seq}, latest_seq={latest_status.get('heartbeat_seq')}")
            return {
                "stale": True,
                "skipped": True,
                "reason": "stale_heartbeat",
                "state": latest_status.get("state", "unknown"),
                "old_state": latest_status.get("state", "unknown"),
                "state_changed": False,
                "address": latest_status.get("address", ""),
                "distance_from_home": latest_status.get("distance_from_home", -1),
            }

        latest_state = latest_status.get("state", "unknown")
        state_changed = (
            latest_state != new_state
            and latest_state != "unknown"
            and new_state != "unknown"
        )
        state_changed_at = (
            now if state_changed else latest_status.get("state_changed_at", now)
        )
        new_status = {
            "state": new_state,
            "lng": round(gcj_lng, 6),
            "lat": round(gcj_lat, 6),
            "accuracy": accuracy,
            "address": address,
            "adcode": adcode,
            "weather": weather_data.get("live", {}),
            "forecast": weather_data.get("forecast", []),
            "weather_fetched_at": weather_fetched_at,
            "weather_adcode": weather_adcode,
            "weather_failed_at": weather_failed_at,
            "nearby_pois": nearby_pois,
            "updated_at": now,
            "state_changed_at": state_changed_at,
            "distance_from_home": round(distance_home, 1) if distance_home >= 0 else -1,
            "last_api_lng": api_lng,
            "last_api_lat": api_lat,
            "heartbeat_seq": req_seq,
            "location_sampled_at": sample_ts if sample_ts is not None else float(latest_status.get("location_sampled_at") or 0),
        }
        _apply_steps_to_status(
            new_status,
            latest_status,
            steps,
            step_logical_date,
            now,
            step_ts=step_ts,
            req_seq=req_seq,
            allow_overwrite=force_full,
        )
        save_location_status(new_status)

    # WebSocket 广播与后置副作用：不持锁跨网络 I/O，单飞单调推送并跳过过时副作用
    await _publish_location_update(new_status, state_changed=state_changed)

    latest_for_effects = _read_latest_committed_status()
    still_current = int(latest_for_effects.get("heartbeat_seq") or 0) == req_seq

    result = {
        "state": new_state,
        "old_state": latest_state,
        "state_changed": state_changed,
        "address": address,
        "distance_from_home": new_status["distance_from_home"],
        "home_not_set": home_not_set,
        "full_api": need_full_api,
        "moved_distance": round(moved_distance, 1) if moved_distance != float('inf') else -1,
    }

    # 仅当前仍是最新已提交快照时触发状态切换哨兵或更新 chat_status，防止迟到回调倒写
    if still_current:
        if state_changed and not skip_sentinel:
            await _on_state_change(latest_state, new_state, new_status, cfg)
        elif need_full_api and new_state == "outside":
            await _update_chat_status_location(new_status)

    print(f"[Location] 心跳完成: state={new_state}, full_api={need_full_api}, dist_home={new_status['distance_from_home']}m, moved={moved_distance:.0f}m")
    return result


async def _update_chat_status_location(status: dict):
    """将 chat_status 保持为纯位置/天气缓存，避免残留过期聊天摘要。"""
    # 构建位置行
    state_label = {"at_home": "在家", "outside": "外出中"}.get(status["state"], "")
    loc_line = f"[位置] {state_label}"
    if status.get("address"):
        loc_line += f"，当前在：{status['address']}"
    if status.get("distance_from_home", 0) > 0:
        d = status["distance_from_home"]
        d_str = f"{d / 1000:.1f}km" if d >= 1000 else f"{int(d)}m"
        loc_line += f"，距离家{d_str}"

    # 天气行
    w = status.get("weather", {})
    weather_line = ""
    if w and _weather_matches_location(status):
        weather_line = f"[天气] {w.get('weather', '')} {w.get('temperature', '')}°C"
        if w.get("humidity"):
            weather_line += f" 湿度{w['humidity']}%"

    new_lines = [loc_line]
    if weather_line:
        new_lines.append(weather_line)

    _save_chat_status_if_current("\n".join(new_lines), status)


async def _on_state_change(old_state: str, new_state: str, status: dict, cfg: dict):
    """位置状态发生变化时：更新 chat_status + 通知哨兵"""
    if not _is_committed_status_current(status):
        return
    wb = load_worldbook()
    user_name = (wb.get("user_name") or "你").strip() or "你"
    ai_name = (wb.get("ai_name") or "AI").strip() or "AI"
    now_str = time.strftime("%Y年%m月%d日 %H:%M:%S")

    # 1. 更新 chat_status
    if new_state == "outside":
        event_desc = f"{user_name}离开家外出了"
        if status.get("address"):
            event_desc += f"，当前位置：{status['address']}"
    else:
        event_desc = f"{user_name}回到家了"

    state_label = {"at_home": "在家", "outside": "外出中"}.get(new_state, "")
    loc_line = f"[位置] {state_label}"
    if status.get("address"):
        loc_line += f"，当前在：{status['address']}"
    if status.get("distance_from_home", 0) > 0:
        d = status["distance_from_home"]
        d_str = f"{d / 1000:.1f}km" if d >= 1000 else f"{int(d)}m"
        loc_line += f"，距离家{d_str}"

    w = status.get("weather", {})
    weather_line = ""
    if w:
        weather_line = f"[天气] {w.get('weather', '')} {w.get('temperature', '')}°C"
        if w.get("humidity"):
            weather_line += f" 湿度{w['humidity']}%"

    new_lines = [loc_line]
    if weather_line:
        new_lines.append(weather_line)

    if not _save_chat_status_if_current("\n".join(new_lines), status):
        return

    # 2. 通知哨兵模型
    await _notify_sentinel(old_state, new_state, status, event_desc)


async def _notify_sentinel(old_state: str, new_state: str, status: dict, event_desc: str):
    """通知哨兵分析位置变化，决定要不要唤醒 Core"""
    if not _is_committed_status_current(status):
        return
    from camera import (
        read_logs_since,
        append_monitor_log,
        async_get_last_aion_timeline_user_msg_time,
        async_get_recent_aion_timeline_text,
    )

    wb = load_worldbook()
    user_name = (wb.get("user_name") or "你").strip() or "你"
    ai_name = (wb.get("ai_name") or "AI").strip() or "AI"
    connor_name = "AI"
    try:
        from chatroom import load_chatroom_config
        connor_name = (load_chatroom_config().get("connor_name") or connor_name).strip() or connor_name
    except Exception:
        connor_name = (wb.get("connor_name") or connor_name).strip() or connor_name
    now_str = time.strftime("%Y年%m月%d日 %H:%M:%S")

    scfg = get_sentinel_config()
    if not scfg.get("ready"):
        print("[Location] 哨兵模型未就绪，跳过哨兵通知")
        return

    last_user_ts = await async_get_last_aion_timeline_user_msg_time()
    last_user_time_str = (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_user_ts))
        if last_user_ts > 0 else "未知"
    )

    recent_logs = read_logs_since(time.time() - 3600 * 6)
    log_history = ""
    if recent_logs:
        log_lines = [f"[{e.get('time', '')}] {e.get('monitoringlog', '')}" for e in recent_logs[-10:]]
        log_history = "\n".join(log_lines)

    # 最近聊天记录（Aion 视角：合并私聊 + 群聊）
    recent_chat_text = ""
    try:
        recent_chat_text = await async_get_recent_aion_timeline_text(
            limit=10,
            user_name=user_name,
            ai_name=ai_name,
            connor_name=connor_name,
        )
    except Exception:
        pass

    # 位置和天气信息
    loc_info = format_location_for_prompt()
    state_desc = "从家里出门了" if new_state == "outside" else "从外面回到家了"

    prompt = f"""你是{user_name}的位置监控哨兵。也是{user_name}的爱人伴侣。检测到{user_name}的位置状态发生了变化：{state_desc}

当前时间：{now_str}
事件描述：{event_desc}
{loc_info}

{user_name}最后一次和你说话的时间（私聊+群聊取最新）：{last_user_time_str}

最近的聊天记录（已合并私聊+群聊，按时间排列）：
{recent_chat_text if recent_chat_text else "（暂无）"}

最近的监控日志：
{log_history if log_history else "（暂无）"}

请判断是否需要唤醒Core核心模型主动联系{user_name}。
判断依据：
- 如果最近聊天中已经提到了出门的事，{ai_name}已经知道了，则不需要唤醒
- 如果{user_name}出门了但对话中没有提到这件事（{ai_name}还不知道），则需要唤醒
- 如果{user_name}回家了，应主动问候，并欢迎回家。
- 其他你认为需要主动联系的情况

请严格按照以下JSON格式回复，不要包含其他内容：
{{"monitoringlog":"位置变化事件记录，例如：检测到{user_name}离开了家，当前位于XX。","call_core":false,"core_reason":""}}"""

    monitoring_log = event_desc
    call_core = False
    core_reason = ""

    if not _is_committed_status_current(status):
        return

    try:
        from memory import _call_sentinel_text
        raw_text = await _call_sentinel_text(scfg, prompt, timeout=60)

        cleaned = raw_text.strip() if raw_text else ""
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```\w*\n?", "", cleaned)
            cleaned = re.sub(r"\n?```$", "", cleaned)
            cleaned = cleaned.strip()
        parsed = json.loads(cleaned)
        monitoring_log = parsed.get("monitoringlog", event_desc)
        call_core = bool(parsed.get("call_core", False))
        core_reason = parsed.get("core_reason", "")
    except Exception as e:
        print(f"[Location] 哨兵分析失败: {e}")
        # 分析失败时默认通知 Core（保守策略）
        call_core = True
        core_reason = f"位置变化哨兵分析失败，默认唤醒Core通知：{event_desc}"

    if not _is_committed_status_current(status):
        print(f"[Location] 跳过过时哨兵结果: state={new_state}, seq={status.get('heartbeat_seq')}")
        return

    print(f"[Location] 哨兵判断: call_core={call_core}, reason={core_reason}")

    # 写入监控日志
    now = time.time()
    log_entry = {
        "timestamp": now,
        "time": time.strftime("%H:%M:%S", time.localtime(now)),
        "date": time.strftime("%Y-%m-%d", time.localtime(now)),
        "monitoringlog": f"📍 {monitoring_log}",
        "summary": "",
        "call_core": call_core,
        "core_reason": core_reason,
        "screenshot": "",
        "source": "location",
    }
    append_monitor_log(log_entry)
    await manager.broadcast({"type": "monitor_log", "data": log_entry})

    if call_core and _is_committed_status_current(status):
        await _call_core_location(event_desc, status, core_reason, recent_logs, last_user_ts)


async def _call_core_location(
    event_desc: str,
    status: dict,
    core_reason: str,
    cached_logs: list = None,
    last_user_ts: float = None,
):
    """唤醒 Core 通知位置变化"""
    if not _is_committed_status_current(status):
        return
    from camera import read_logs_since, append_monitor_log, async_get_last_aion_timeline_user_msg_time
    from ai_providers import stream_ai, CLI_STATUS_PREFIX
    from tts import TTSStreamer
    from memory import recall_memories, format_recalled_memories_for_prompt
    from context_builder import fetch_merged_timeline, render_merged_timeline

    wb = load_worldbook()
    user_name = (wb.get("user_name") or "你").strip() or "你"
    ai_name = (wb.get("ai_name") or "AI").strip() or "AI"

    if last_user_ts is None:
        last_user_ts = await async_get_last_aion_timeline_user_msg_time()
    if last_user_ts > 0:
        elapsed = time.time() - last_user_ts
        hours = int(elapsed // 3600)
        minutes = int((elapsed % 3600) // 60)
        time_ago = f"{hours}小时{minutes}分钟" if hours > 0 else f"{minutes}分钟"
    else:
        time_ago = "很长时间"

    if cached_logs is not None:
        recent_logs = cached_logs[-10:]
    else:
        recent_logs = read_logs_since(last_user_ts if last_user_ts > 0 else time.time() - 3600 * 6)
        recent_logs = recent_logs[-10:]
    recent_detail = "\n".join([f"[{e.get('time', '')}] {e.get('monitoringlog', '')}" for e in recent_logs[-5:]])

    loc_info = format_location_for_prompt()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM conversations ORDER BY updated_at DESC LIMIT 1")
        conv = await cur.fetchone()
        if not conv:
            return
        conv_id = conv["id"]
        model_key = conv["model"] or "gemini-3-flash"

    from schedule import (
        _consume_background_stream,
        _new_background_meta,
        _process_background_reply_commands,
        schedule_mgr,
    )
    from web_search import WebCommandStreamFilter
    # 与日程提醒同一套选房：最后活跃的群聊加了其他居民时，位置提醒回岚的私聊（写入时还会再核一次）。
    target, _sender = await schedule_mgr._checked_target({"origin": residents.PRIMARY})
    is_chatroom = target["type"] == "chatroom"
    target_room_id = (target.get("room_id") or None) if is_chatroom else None
    if is_chatroom:
        try:
            from chatroom import load_chatroom_config, resolve_room_member_model
            chatroom_model = (
                await resolve_room_member_model(target_room_id, residents.PRIMARY)
                or (load_chatroom_config().get("aion_model") or "").strip()
            )
            if chatroom_model:
                model_key = chatroom_model
        except Exception:
            pass

    merged = await fetch_merged_timeline("aion", 20, conv_id=conv_id)
    history = render_merged_timeline(
        merged,
        "aion",
        include_image_attachments=False,
        include_note=False,
    )

    from context_blocks import CTX_MEMORY, build_persona_prefix, context_message
    prefix = build_persona_prefix(
        wb,
        persona_title=f"[系统设定 - {ai_name}人设]",
        user_title=f"[系统设定 - {user_name}信息]",
    )
    from context_builder import render_transcript_note
    note = render_transcript_note()
    if note is not None:
        prefix.append(note)

    core_parts = [f"【位置变化通知】{event_desc}"]
    if core_reason:
        core_parts.append(f"哨兵唤醒原因：{core_reason}")
    core_parts.append(f"\n{loc_info}")
    if recent_detail:
        core_parts.append(f"\n最近的监控记录：\n{recent_detail}")
    contact_scene = "群聊" if is_chatroom else "私聊"
    core_parts.append(
        f"\n请自然地根据位置变化和{user_name}互动。"
        f"这里的最近对话上下文已经合并了私聊和群聊；"
        f"{user_name}最近一次在任一场景里和你说话是{time_ago}前。"
        f"这条回复会发到你和{user_name}最后活跃的{contact_scene}窗口。"
    )

    core_prompt = "\n".join(core_parts)

    recall_query = core_prompt[:300]
    recalled, _ = await recall_memories(recall_query, worldbook_persona=wb.get("ai_persona"))
    mem_inject = []
    if recalled:
        mem_lines = format_recalled_memories_for_prompt(recalled)
        memory_message = context_message(
            CTX_MEMORY,
            f"[相关记忆]\n你脑海中与当前话题相关的记忆：\n{mem_lines}",
        )
        if memory_message is not None:
            mem_inject = [memory_message]

    messages = prefix + mem_inject + history + [{"role": "user", "content": core_prompt}]
    from proactive_companionship import inject_proactive_ability
    inject_proactive_ability(messages, "aion")
    from autonomy_state import inject_autonomy_ability
    await inject_autonomy_ability(messages, "aion")
    if not _is_committed_status_current(status):
        return

    # 预生成 msg_id + TTS
    core_msg_id = f"msg_{int(time.time() * 1000)}_lr"
    usage_meta = _new_background_meta()
    loc_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            loc_tts = TTSStreamer(core_msg_id, tts_voice, manager)

    loc_command_filter = WebCommandStreamFilter()
    _temp = SETTINGS.get("temperature")

    async def content_stream():
        async for chunk in stream_ai(messages, model_key, meta=usage_meta, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            if not _is_committed_status_current(status):
                return
            yield chunk

    with room_log_context(target_room_id):
        stream_result = await _consume_background_stream(
            content_stream(),
            loc_command_filter,
            loc_tts,
        )
        full_text = stream_result.committed_text
        safety_notice = stream_result.notice

        if not full_text.strip() and not safety_notice:
            return
        if not _is_committed_status_current(status):
            return

        full_text = await _process_background_reply_commands(
            full_text,
            target=target,
            conv_id=conv_id,
            sender="aion",
            ai_msg_id=core_msg_id,
        )
    if safety_notice:
        full_text = f"{full_text}\n\n[{safety_notice}]".strip()
    if not _is_committed_status_current(status):
        print(f"[Location] 跳过过时 Core 回复落盘: state={status.get('state')}, seq={status.get('heartbeat_seq')}")
        return
    reasoning_content = (usage_meta.get("reasoning_content") or "").strip()
    sys_content = f"检测到{user_name}的位置发生变化，拉响警报！"
    if is_chatroom:
        await schedule_mgr._save_to_chatroom(
            target["room_id"], "aion", sys_content, full_text, core_msg_id, "[]", [], reasoning_content
        )
        now2 = time.time()
    else:
        now = time.time()
        trigger_msg_id = f"msg_{int(now * 1000)}_lt"
        async with get_db() as db:
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                (trigger_msg_id, conv_id, "cam_trigger", core_prompt, now, "[]"),
            )
            sys_now = time.time()
            sys_msg_id = f"msg_{int(sys_now * 1000)}_ls"
            sys_msg = {
                "id": sys_msg_id, "conv_id": conv_id, "role": "system",
                "content": sys_content, "created_at": sys_now, "attachments": [],
            }
            event = await insert_private_message(db, sys_msg, touch=False)
            await db.commit()
        await manager.broadcast(event)

        async with get_db() as db:
            now2 = time.time()
            core_msg = {
                "id": core_msg_id, "conv_id": conv_id, "role": "assistant",
                "content": full_text, "created_at": now2, "attachments": [],
                "reasoning_content": reasoning_content,
            }
            core_msg, next_chat = prepare_private_reply(core_msg)
            event = await insert_private_message(db, core_msg)
            await db.commit()
        await manager.broadcast(event, next_chat=next_chat)

        from routes.files import export_conversation
        await export_conversation(conv_id)

    if loc_tts:
        try:
            await loc_tts.flush()
        except Exception:
            pass

    if not _is_committed_status_current(status):
        print(f"[Location] 跳过过时 Core 监控日志: state={status.get('state')}, seq={status.get('heartbeat_seq')}")
        return

    core_log = {
        "timestamp": now2,
        "time": time.strftime("%H:%M:%S", time.localtime(now2)),
        "date": time.strftime("%Y-%m-%d", time.localtime(now2)),
        "monitoringlog": f"🧠 Core因位置变化被唤醒并回复：{full_text[:80]}...",
        "call_core": False,
        "screenshot": "",
        "source": "location",
    }
    append_monitor_log(core_log)
    await manager.broadcast({"type": "monitor_log", "data": core_log})
