# -*- coding: utf-8 -*-
"""系统主题自动换 —— 核心逻辑（不依赖 winshun.py，可单独跑）。

负责四件事：
1. 读写 Windows 11 的浅色/深色设置（HKCU\\...\\Themes\\Personalize）并通知正在运行的程序；
2. 读 Windows 夜间模式（夜间光线）现在开着没有；
3. 算某地某天的日出日落；
4. 按网络出口 IP 估一个经纬度（只用来看日出日落）。

所有函数都不改主题以外的系统状态；set_theme() 是唯一写东西的函数。
"""

import ctypes
import json
import math
import os
import time
import urllib.error
import urllib.request
import winreg
from datetime import date, datetime, timedelta

PERSONALIZE = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"

_NIGHT_LIGHT_STATE = (
    r"Software\Microsoft\Windows\CurrentVersion\CloudStore\Store\DefaultAccount\Current"
    r"\default$windows.data.bluelightreduction.bluelightreductionstate"
    r"\windows.data.bluelightreduction.bluelightreductionstate"
)

MODE_CUSTOM = "custom"
MODE_SUN_IP = "sunrise_ip"
MODE_SUN_COORDS = "sunrise_coords"
MODE_NIGHTLIGHT = "nightlight"

MODES = (MODE_CUSTOM, MODE_SUN_IP, MODE_SUN_COORDS, MODE_NIGHTLIGHT)

LIGHT = "light"
DARK = "dark"

_WM_SETTINGCHANGE = 0x001A
_WM_THEMECHANGED = 0x031A
_HWND_BROADCAST = 0xFFFF
_SMTO_ABORTIFHUNG = 0x0002

_user32 = None


# ---- 主题 -------------------------------------------------------------------------

def _reg_read(path, name):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ) as key:
        value, _kind = winreg.QueryValueEx(key, name)
        return int(value)


def read_theme():
    """现在的主题：'light'、'dark'，两边不一致时 'mixed'，读不到 None。"""
    try:
        apps = _reg_read(PERSONALIZE, "AppsUseLightTheme")
        system = _reg_read(PERSONALIZE, "SystemUsesLightTheme")
    except OSError:
        return None
    if apps == system:
        return LIGHT if apps else DARK
    return "mixed"


def read_apps_dark():
    """应用是不是深色（决定“当前主题”最该看的那一项）；读不到 None。"""
    try:
        return not _reg_read(PERSONALIZE, "AppsUseLightTheme")
    except OSError:
        return None


def _broadcast(message, lparam=0):
    """广播一条窗口消息给所有顶层窗口；没人应答也不要紧。"""
    global _user32
    if _user32 is None:
        try:
            _user32 = ctypes.WinDLL("user32", use_last_error=True)
        except OSError:
            return False
    try:
        result = ctypes.c_size_t(0)
        _user32.SendMessageTimeoutW(
            ctypes.c_void_p(_HWND_BROADCAST), message, 0,
            ctypes.c_void_p(lparam), _SMTO_ABORTIFHUNG, 1500, ctypes.byref(result))
    except Exception:
        return False
    return True


def set_theme(dark, system=True):
    """把系统切成浅色（dark=False）或深色（dark=True）。

    写两张表：AppsUseLightTheme（应用）和 SystemUsesLightTheme（任务栏、开始菜单），
    再广播 WM_SETTINGCHANGE / WM_THEMECHANGED，让开着的程序自己重画。
    返回 (是否成功, 失败原因)；失败时不假装成功。
    """
    value = 0 if dark else 1
    try:
        key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, PERSONALIZE, 0,
                                 winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE)
        with key:
            winreg.SetValueEx(key, "AppsUseLightTheme", 0, winreg.REG_DWORD, value)
            if system:
                winreg.SetValueEx(key, "SystemUsesLightTheme", 0, winreg.REG_DWORD, value)
    except OSError as error:
        return False, "写注册表失败：%s" % (error,)

    # lParam 指向 "ImmersiveColorSet"，是 Windows 自己的“颜色设置变了”约定。
    string = ctypes.create_unicode_buffer("ImmersiveColorSet")
    _broadcast(_WM_SETTINGCHANGE, ctypes.addressof(string))
    _broadcast(_WM_THEMECHANGED)
    return True, ""


# ---- Windows 夜间模式 --------------------------------------------------------------

def night_light():
    """Windows 夜间模式现在开着没有：True / False / None（这台电脑从没开过，读不出来）。

    微软把这盏灯的开关存成 CloudStore 里一段二进制（Bond 格式）：
    开着的比关着的多两个字节（43 / 41），中间还有 0x15 / 0x13 的标记。
    从没开过夜间模式的电脑上这段数据很短（13 字节），这时只能老实说不知道。
    """
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _NIGHT_LIGHT_STATE, 0, winreg.KEY_READ) as key:
            data, _kind = winreg.QueryValueEx(key, "Data")
    except OSError:
        return None
    blob = bytes(data)
    if blob.count(b"\x43\x42\x01\x00") != 2:
        return None
    if len(blob) == 43:
        return True
    if len(blob) == 41:
        return False
    if len(blob) >= 19 and blob[18] in (0x13, 0x15):
        return blob[18] == 0x15
    return None


# ---- 日出日落 ---------------------------------------------------------------------

def local_offset_minutes(moment=None):
    """本机时区相对 UTC 的分钟数（含夏令时），按给的那一刻算。"""
    moment = moment or datetime.now()
    offset = moment.astimezone().utcoffset()
    return int(offset.total_seconds() // 60) if offset is not None else 0


def sun_times(day, latitude, longitude, offset_minutes):
    """day 这天在 (latitude, longitude) 的 (日出, 日落)，本地时间，都是 naive datetime。

    用 NOAA 的算法（赤纬 + 时间方程），误差一两分钟。极昼、极夜或参数离谱时返回 None。
    """
    if latitude is None or longitude is None or not -90.0 <= latitude <= 90.0:
        return None
    if not -180.0 <= longitude <= 180.0:
        return None

    n = day.timetuple().tm_yday
    gamma = 2.0 * math.pi / 365.0 * (n - 1)  # 按当天正午取的分数年
    equation_of_time = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma))
    declination = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma))

    lat_rad = math.radians(latitude)
    try:
        cos_hour_angle = (math.cos(math.radians(90.833))
                          / (math.cos(lat_rad) * math.cos(declination))
                          - math.tan(lat_rad) * math.tan(declination))
    except ZeroDivisionError:
        return None
    if cos_hour_angle < -1.0 or cos_hour_angle > 1.0:
        return None  # 极昼或极夜：这天太阳不升起也不落下
    hour_angle = math.degrees(math.acos(cos_hour_angle))

    midnight_utc = datetime(day.year, day.month, day.day)
    sunrise_utc = 720.0 - 4.0 * (longitude + hour_angle) - equation_of_time
    sunset_utc = 720.0 - 4.0 * (longitude - hour_angle) - equation_of_time
    shift = timedelta(minutes=offset_minutes)
    return (midnight_utc + timedelta(minutes=sunrise_utc) + shift,
            midnight_utc + timedelta(minutes=sunset_utc) + shift)


# ---- 按网络定位 ---------------------------------------------------------------------

_GEO_ENDPOINTS = (
    ("https://ipinfo.io/json", "ipinfo.io"),
    ("https://api.ip.sb/geoip", "ip.sb"),
    ("https://ipapi.co/json/", "ipapi.co"),
)

_GEO_FILE = "geo.json"
_GEO_MAX_AGE = 24 * 3600


def _first_number(mapping, keys):
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                continue
    return None


def _geo_from(endpoint, payload):
    """把各家 JSON 统一成 {lat, lon, label, offset, source}。"""
    if not isinstance(payload, dict):
        return None
    lat = _first_number(payload, ("latitude", "lat"))
    lon = _first_number(payload, ("longitude", "lng", "lon"))
    if lat is None or lon is None:
        loc = payload.get("loc")
        if isinstance(loc, str) and "," in loc:
            try:
                lat, lon = (float(part) for part in loc.split(",", 1))
            except ValueError:
                lat = lon = None
    if lat is None or lon is None:
        return None

    offset = None
    seconds = _first_number(payload, ("offset",))
    if seconds is not None:
        offset = int(seconds)
    else:
        utc_offset = payload.get("utc_offset")
        if isinstance(utc_offset, str) and (":" in utc_offset):
            sign = -1 if utc_offset.startswith("-") else 1
            body = utc_offset.lstrip("+-")
            try:
                hours, minutes = body.split(":", 1)
                offset = sign * (int(hours) * 3600 + int(minutes) * 60)
            except ValueError:
                offset = None

    label = " / ".join(str(payload.get(key)) for key in ("city", "region", "country")
                       if isinstance(payload.get(key), str) and payload.get(key).strip())
    return {"lat": round(lat, 4), "lon": round(lon, 4),
            "label": label or (payload.get("country_code") if isinstance(payload.get("country_code"), str) else ""),
            "offset": offset, "source": endpoint}


def fetch_location(timeout=6.0):
    """按网络出口 IP 估经纬度。全失败时返回 (None, 原因)。

    走 https，每个源最多等 timeout 秒；不读也不写剪贴板，不弹窗。
    """
    errors = []
    for url, name in _GEO_ENDPOINTS:
        request = urllib.request.Request(url, headers={
            "User-Agent": "WinShun-ThemeAuto/1.0 (+https://github.com/LingCore/WinShun)",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read(65536).decode("utf-8", "replace"))
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as error:
            errors.append("%s：%s" % (name, error))
            continue
        geo = _geo_from(name, payload)
        if geo is None:
            errors.append("%s：没给出经纬度" % name)
            continue
        geo["at"] = time.time()
        return geo, ""
    return None, "；".join(errors) or "没有可用的定位服务"


def load_location(data_dir):
    """读上次存下的定位（在数据文件夹里）。没有或者坏了就是 None。"""
    if not data_dir:
        return None
    try:
        with open(os.path.join(data_dir, _GEO_FILE), "r", encoding="utf-8") as handle:
            geo = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(geo, dict) or not isinstance(geo.get("lat"), (int, float)):
        return None
    return geo


def save_location(data_dir, geo):
    """把定位写进数据文件夹（只写 WS_DATA_DIR 里的 geo.json）。"""
    if not data_dir or not geo:
        return False
    path = os.path.join(data_dir, _GEO_FILE)
    temp = path + ".tmp"
    try:
        os.makedirs(data_dir, exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(geo, handle, ensure_ascii=False)
        os.replace(temp, path)
        return True
    except OSError:
        try:
            os.remove(temp)
        except OSError:
            pass
        return False


def geo_age(geo, now=None):
    """这份定位是多少秒以前拿到的；不知道时返回一个很大的数。"""
    if not geo or not isinstance(geo.get("at"), (int, float)):
        return 1e9
    return max(0.0, (now or time.time()) - float(geo["at"]))


# ---- 什么时候该切 ---------------------------------------------------------------

def _boundaries(pool):
    """把 [(时刻, 'light'|'dark')] 排好序，丢掉重复的同一时刻（相同时刻以后一个为准）。"""
    pool.sort(key=lambda pair: pair[0])
    return pool


def _pick(now, pool):
    """现在属于哪个区间、下一次什么时候切。"""
    pool = _boundaries(pool)
    last = None
    upcoming = None
    for moment, kind in pool:
        if moment <= now:
            last = (moment, kind)
        elif upcoming is None:
            upcoming = (moment, kind)
    if last is None:
        # 一个都还没到（只在“今天刚开始”这种极端情况下出现）：取最早的那个当目标
        if pool:
            return pool[0][1], (pool[0][0], pool[0][1])
        return None, None
    return last[1], upcoming


def _clock(minutes_of_day):
    return timedelta(minutes=minutes_of_day)


def custom_pool(now, light_hour, light_minute, dark_hour, dark_minute):
    """自定义时间：把这几天里的两个时刻都摆出来，好判断现在属于哪一段。"""
    pool = []
    for day_offset in (-1, 0, 1):
        day = (now + timedelta(days=day_offset)).date()
        base = datetime(day.year, day.month, day.day)
        pool.append((base + _clock(light_hour * 60 + light_minute), LIGHT))
        pool.append((base + _clock(dark_hour * 60 + dark_minute), DARK))
    return pool


def sun_pool(now, latitude, longitude):
    """日出日落：用昨天、今天、明天的日出日落拼出边界。

    返回 (边界列表, 今天的 (日出, 日落))；算不出来（极昼、极夜）时返回 (None, None)。
    """
    pool = []
    today = None
    offset = local_offset_minutes(now)
    for day_offset in (-1, 0, 1):
        times = sun_times((now + timedelta(days=day_offset)).date(), latitude, longitude, offset)
        if times is None:
            return None, None
        if day_offset == 0:
            today = times
        pool.append((times[0], LIGHT))
        pool.append((times[1], DARK))
    return pool, today


def plan(state, now=None, geo=None):
    """算这一刻该用哪种主题。返回 dict：

    enabled  用户的开关
    target   'light' / 'dark' / None（现在判断不出来）
    next     (datetime, 'light'|'dark') 或 None（不按时间切，或算不出来）
    note     给用户看的一句话，说清为什么不切
    sun      (日出, 日落) 或 None
    night_light  True / False / None（只在夜间模式方式里有意义）
    """
    now = now or datetime.now()
    mode = state.get("mode")
    result = {"mode": mode, "enabled": bool(state.get("enabled")), "target": None,
              "next": None, "note": "", "sun": None, "night_light": None, "lat": None,
              "lon": None}

    if mode == MODE_CUSTOM:
        light_at = (state["light_hour"], state["light_minute"])
        dark_at = (state["dark_hour"], state["dark_minute"])
        if light_at == dark_at:
            result["note"] = "浅色和深色的时间一样，没法切换。"
            return result
        target, upcoming = _pick(now, custom_pool(now, light_at[0], light_at[1], dark_at[0], dark_at[1]))
        result["target"] = target
        result["next"] = upcoming
        return result

    if mode in (MODE_SUN_IP, MODE_SUN_COORDS):
        if mode == MODE_SUN_COORDS:
            latitude, longitude = state.get("latitude"), state.get("longitude")
        else:
            latitude = geo.get("lat") if geo else None
            longitude = geo.get("lon") if geo else None
            if latitude is None and not geo:
                result["note"] = "还没有定位到，先在设置里连一次网或者改成指定坐标。"
        if latitude is None or longitude is None:
            result["note"] = result["note"] or "还没有可用的经纬度。"
            return result
        result["lat"], result["lon"] = latitude, longitude
        pool, today = sun_pool(now, latitude, longitude)
        if pool is None:
            result["note"] = "这个纬度上今天没有日出或日落（极昼/极夜），先不换。"
            return result
        result["sun"] = today
        target, upcoming = _pick(now, pool)
        result["target"] = target
        result["next"] = upcoming
        return result

    if mode == MODE_NIGHTLIGHT:
        light_on = night_light()
        result["night_light"] = light_on
        if light_on is None:
            result["note"] = ("Windows 里还没有夜间模式的记录（这台电脑没开过）。"
                              "先在 设置 › 系统 › 屏幕 › 夜间模式 里开关一次，回来这里就能用了。")
            return result
        result["target"] = DARK if light_on else LIGHT
        return result

    result["note"] = "不认识这个切换方式：" + str(mode)
    return result
