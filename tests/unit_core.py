# -*- coding: utf-8 -*-
"""不碰系统、不联网的那部分逻辑的单元测试。

    python tests/unit_core.py

盯住几件容易出错的事：夜间模式那段二进制的判定、日出日落算得准不准、
“现在属于哪一段”“下一次什么时候”在跨午夜时对不对、以及设置被手改坏之后还能不能用。
"""

import os
import sys
from datetime import date, datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import theme_core as core  # noqa: E402
import theme_ui as ui  # noqa: E402
import main as plugin  # noqa: E402  （只为了用它的 normalize）

FAILED = []


def check(name, condition, detail=""):
    print("%s %s%s" % ("OK  " if condition else "FAIL", name,
                       ("  ← " + str(detail)) if detail and not condition else ""))
    if not condition:
        FAILED.append(name)


def night_light_blob_check():
    """Windows 把夜间模式开关存成 Bond/CloudStore 二进制：43 字节=开，41=关，13=从没用过。"""
    from unittest import mock

    def blob(size, mark, magic_at=20):
        data = bytearray(size)
        data[0:4] = b"\x43\x42\x01\x00"
        data[magic_at:magic_at + 4] = b"\x43\x42\x01\x00"
        data[18] = mark
        return bytes(data)

    def with_blob(payload):
        real_query = core.winreg.QueryValueEx

        def fake_query(key, name):
            if isinstance(key, _FakeKey):
                return key.blob, core.winreg.REG_BINARY
            return real_query(key, name)

        with mock.patch.object(core.winreg, "OpenKey", side_effect=lambda *a, **k: _FakeKey(payload)), \
                mock.patch.object(core.winreg, "QueryValueEx", side_effect=fake_query):
            return core.night_light()

    check("夜间模式：43 字节算开着", with_blob(blob(43, 0x15)) is True, with_blob(blob(43, 0x15)))
    check("夜间模式：41 字节算关着", with_blob(blob(41, 0x13)) is False, with_blob(blob(41, 0x13)))
    check("夜间模式：长度怪就看标记字节", with_blob(blob(45, 0x15)) is True)
    check("夜间模式：还没写过就说不认识", with_blob(b"\x43\x42\x01\x00\x0a\x02\x01\x00\x2a\x2a\x00\x00\x00") is None)
    check("夜间模式：读不到注册表也算不认识", _night_light_missing())


class _FakeKey:
    """假装是一个 winreg 的键。"""

    def __init__(self, blob):
        self.blob = blob

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _night_light_missing():
    from unittest import mock

    with mock.patch.object(core.winreg, "OpenKey", side_effect=OSError("no key")):
        return core.night_light() is None


def sun_check():
    cases = [
        # 北京、上海、深圳：2026-12-11 的日出日落（误差容忍 4 分钟）
        (date(2026, 12, 11), 39.9042, 116.4074, "07:25", "16:49"),
        (date(2026, 12, 11), 31.2304, 121.4737, "06:42", "16:52"),
        (date(2026, 12, 11), 22.5431, 114.0579, "06:53", "17:40"),
        # 夏至的伦敦（UTC+0 时用 offset 0 算）
        (date(2026, 6, 21), 51.5072, -0.1276, "03:43", "20:21"),
    ]
    for day, lat, lon, rise, setting in cases:
        offset = 480 if lon > 60 else 0
        times = core.sun_times(day, lat, lon, offset)
        got_rise = times[0].strftime("%H:%M") if times else "算不出来"
        got_set = times[1].strftime("%H:%M") if times else "算不出来"
        ok = times is not None and _within(got_rise, rise, 4) and _within(got_set, setting, 4)
        check("日出日落 %s %.1f,%.1f：%s / %s" % (day, lat, lon, got_rise, got_set), ok,
              (got_rise, got_set, rise, setting))

    check("极夜算不出来", core.sun_times(date(2026, 12, 21), 78.2, 15.6, 60) is None)
    check("极昼算不出来", core.sun_times(date(2026, 6, 21), 78.2, 15.6, 60) is None)
    check("纬度离谱时不算", core.sun_times(date(2026, 6, 21), 120.0, 0.0, 0) is None)


def _within(got, want, minutes):
    def seconds(text):
        hour, minute = text.split(":")
        return int(hour) * 60 + int(minute)

    try:
        return abs(seconds(got) - seconds(want)) <= minutes
    except ValueError:
        return False


def boundary_check():
    """自定义时间：跨午夜也要算对。"""
    base = {"enabled": True, "mode": "custom", "latitude": None, "longitude": None}

    def plan_at(hour, minute, light, dark):
        state = dict(base, light_hour=light[0], light_minute=light[1],
                     dark_hour=dark[0], dark_minute=dark[1])
        return core.plan(state, datetime(2026, 12, 11, hour, minute), None)

    day = plan_at(12, 0, (9, 0), (19, 0))
    check("9:00–19:00 之间是浅色", day["target"] == core.LIGHT, day["target"])
    check("下一次是今天 19:00", day["next"][0] == datetime(2026, 12, 11, 19, 0)
          and day["next"][1] == core.DARK, day["next"])

    night = plan_at(20, 30, (9, 0), (19, 0))
    check("19:00 以后是深色", night["target"] == core.DARK, night["target"])
    check("下一次是明天 9:00", night["next"][0] == datetime(2026, 12, 12, 9, 0), night["next"])

    early = plan_at(8, 0, (9, 0), (19, 0))
    check("早上 8:00 还是昨天的深色", early["target"] == core.DARK, early["target"])

    midnight_light = plan_at(23, 30, (22, 0), (6, 0))
    check("22:00–6:00 是浅色（写反也认）", midnight_light["target"] == core.LIGHT,
          midnight_light["target"])
    midnight_still_light = plan_at(3, 0, (22, 0), (6, 0))
    check("凌晨 3:00 还在浅色段里", midnight_still_light["target"] == core.LIGHT,
          midnight_still_light["target"])
    morning_dark = plan_at(7, 0, (22, 0), (6, 0))
    check("6:00 以后是深色", morning_dark["target"] == core.DARK, morning_dark["target"])

    same = plan_at(12, 0, (9, 0), (9, 0))
    check("两个时刻一样时明说不切", same["target"] is None and "一样" in same["note"], same)

    told = ui.next_text(night, datetime(2026, 12, 11, 20, 30))
    check("下一次的说法像人话", "明天 09:00 切到浅色" in told, told)


def normalize_check():
    state = plugin.normalize({"lightHour": "7", "lightMinute": 99, "darkHour": -3,
                              "darkMinute": "abc", "latitude": "31.23", "longitude": "121,47",
                              "mode": "???", "enabled": 1})
    check("时被拉回 0–23", state["light_hour"] == 7 and state["dark_hour"] == 0, state)
    check("分被拉回 0–59", state["light_minute"] == 59 and state["dark_minute"] == 0, state)
    check("不认识的模式回到自定义时间", state["mode"] == core.MODE_CUSTOM, state["mode"])
    check("开关按真假算", state["enabled"] is True, state["enabled"])
    check("半角逗号也当小数点", state["longitude"] == 121.47, state["longitude"])
    check("纬度留着", state["latitude"] == 31.23, state["latitude"])

    broken = plugin.normalize({"latitude": "abc", "longitude": "200"})
    check("坐标写错就当作没填", broken["latitude"] is None and broken["longitude"] is None, broken)

    plan = core.plan(dict(plugin.normalize({}), mode=core.MODE_SUN_COORDS,
                          latitude=None, longitude=None), datetime.now(), None)
    check("没坐标时不下判断", plan["target"] is None and plan["note"], plan)


def geo_payload_check():
    payloads = [
        ("ipinfo.io", {"loc": "37.3394,-121.8950", "city": "San Jose", "region": "California",
                       "country": "US"}, 37.3394, -121.895),
        ("ip.sb", {"latitude": 39.9, "longitude": 116.4, "city": "Beijing", "offset": 28800},
         39.9, 116.4),
        ("ipapi.co", {"latitude": "31.23", "longitude": "121.47", "city": "Shanghai",
                      "utc_offset": "+08:00"}, 31.23, 121.47),
    ]
    for source, payload, lat, lon in payloads:
        geo = core._geo_from(source, payload)
        check("定位结果能读懂 %s" % source,
              geo and abs(geo["lat"] - lat) < 0.01 and abs(geo["lon"] - lon) < 0.01, geo)
    check("坏的定位结果丢掉", core._geo_from("x", {"foo": 1}) is None)

    beijing = {"lat": 39.9, "lon": 116.4, "label": "Beijing", "offset": 28800}
    check("北京定位不算时区对不上", ui.timezone_mismatch(beijing) is False)
    proxy = {"lat": 37.3, "lon": -121.9, "label": "San Jose", "offset": -28800}
    check("走代理的定位要报警", ui.timezone_mismatch(proxy) is True)


def main():
    night_light_blob_check()
    sun_check()
    boundary_check()
    normalize_check()
    geo_payload_check()
    print()
    if FAILED:
        print("失败 %d 项：%s" % (len(FAILED), "，".join(FAILED)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
