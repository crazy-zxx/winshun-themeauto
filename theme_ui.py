# -*- coding: utf-8 -*-
"""系统主题自动换 —— 搜索结果里的行。

这里只摆“长什么样”：所有判断都在 theme_core.plan() 里做完，这里只负责把结果
说成用户看得懂的话。顺序是：状态 → 现在切换 → 开关 → 日出日落 → 夜间模式。

设置本身都在 Win顺 插件卡片上（plugin.json 的 settings），这里不再做第二套界面。
"""

from datetime import datetime, timedelta

import winshun
import theme_core as core

MODE_TITLES = {
    core.MODE_CUSTOM: "自定义时间",
    core.MODE_SUN_IP: "日出日落（按网络定位）",
    core.MODE_SUN_COORDS: "日出日落（指定坐标）",
    core.MODE_NIGHTLIGHT: "跟随 Windows 夜间模式",
}

MODE_NOTES = {
    core.MODE_CUSTOM: "到点按你设的两个时刻切换。",
    core.MODE_SUN_IP: "按网络出口 IP 估一个位置，日出变浅色、日落变深色；估不准时请用指定坐标。",
    core.MODE_SUN_COORDS: "按你填的经纬度算日出日落，日出变浅色、日落变深色。",
    core.MODE_NIGHTLIGHT: "Windows 的夜间模式开着就用深色，关着就用浅色。",
}

THEME_TITLES = {core.LIGHT: "浅色", core.DARK: "深色", "mixed": "浅色和深色不一致", None: "读不到"}


# ---- 说话 -------------------------------------------------------------------------

def fmt_time(moment):
    return moment.strftime("%H:%M") if isinstance(moment, datetime) else ""


def fmt_span(seconds):
    """“还有 2 小时 49 分”这样的说法。"""
    seconds = int(max(0, seconds))
    if seconds < 60:
        return "不到 1 分钟"
    minutes = seconds // 60
    if minutes < 60:
        return "%d 分钟" % minutes
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return ("%d 小时" % hours) + (" %d 分" % minutes if minutes else "")
    days, hours = divmod(hours, 24)
    return "%d 天 %d 小时" % (days, hours)


def next_text(plan, now=None):
    """下一次切换什么时候、还有多久。"""
    upcoming = plan.get("next")
    if not upcoming:
        return ""
    moment = upcoming[0]
    now = now or datetime.now()
    if moment.date() != now.date():
        day = "明天" if moment.date() == now.date() + timedelta(days=1) else "后天"
        when = "%s %s" % (day, fmt_time(moment))
    else:
        when = fmt_time(moment)
    return "%s 切到%s（还有 %s）" % (when, THEME_TITLES.get(upcoming[1], ""),
                                    fmt_span((moment - now).total_seconds()))


def next_short(plan, now=None):
    upcoming = plan.get("next")
    if not upcoming:
        return ""
    moment = upcoming[0]
    now = now or datetime.now()
    when = fmt_time(moment) if moment.date() == now.date() else "明天 " + fmt_time(moment)
    return "%s → %s" % (when, THEME_TITLES.get(upcoming[1], ""))


def sun_text(plan):
    """“日出 07:25 · 日落 16:49”。"""
    sun = plan.get("sun")
    if not sun:
        return ""
    return "日出 %s · 日落 %s" % (fmt_time(sun[0]), fmt_time(sun[1]))


def place_text(state, plan, geo):
    """定位那一行：谁给的坐标、什么时候更新的。"""
    mode = plan.get("mode")
    if mode == core.MODE_SUN_COORDS:
        if plan.get("lat") is None:
            return "还没填经纬度。"
        return "指定坐标 %.4f, %.4f" % (plan["lat"], plan["lon"])
    if mode != core.MODE_SUN_IP:
        return ""
    if not geo:
        return "还没有定位到。"
    label = geo.get("label") or "未知位置"
    age = core.geo_age(geo)
    if age < 90:
        fresh = "刚刚"
    elif age < 3600:
        fresh = "%d 分钟前" % (age // 60)
    elif age < 86400 * 2:
        fresh = "%d 小时前" % (age // 3600)
    else:
        fresh = "很久以前"
    return "%s · %.3f, %.3f · %s更新" % (label, geo.get("lat", 0.0), geo.get("lon", 0.0), fresh)


def timezone_mismatch(geo, now=None):
    """定位到的地方和本机时钟对不上：多半走了代理，日出日落会算偏。

    查两件事：IP 服务给的时区偏移（有的话），以及“这个地方的经度该在几点钟”。
    两者任一差得远就算对不上。
    """
    if not geo:
        return False
    local_hours = core.local_offset_minutes(now) / 60.0
    offset = geo.get("offset")
    if isinstance(offset, (int, float)) and abs(offset / 3600.0 - local_hours) > 3.0:
        return True
    longitude = geo.get("lon")
    if not isinstance(longitude, (int, float)):
        return False
    expected = float(longitude) / 15.0          # 东经 120° 差不多是 UTC+8
    difference = (local_hours - expected + 12.0) % 24.0 - 12.0
    return abs(difference) > 4.0


def mismatch_text(place, geo):
    """对不上时给用户的那句话。"""
    longitude = geo.get("lon") if geo else None
    where = ("，经度 %.1f°，" % longitude) if isinstance(longitude, (int, float)) else "，"
    return ("%s%s和本机时钟差了好几个时区，多半是走了代理，算出来的日出日落会偏。"
            "建议改用“日出日落（指定坐标）”。" % (place, where))


def status_line(state, plan, theme):
    """一句话说清现在是什么情况（卡片、搜索框第一行都用它）。"""
    current = THEME_TITLES.get(theme, "读不到")
    if not state["enabled"]:
        return "自动切换已关闭 · 现在%s" % current
    head = "%s · 现在%s" % (MODE_TITLES.get(state["mode"], state["mode"]), current)
    upcoming = next_text(plan)
    if upcoming:
        return head + " · " + upcoming
    if plan.get("note"):
        return head
    return head


# ---- 搜索结果里的行 ---------------------------------------------------------------

def _item(**kwargs):
    return winshun.item(**kwargs)


def rows(state, plan, theme, now=None, geo=None):
    """关键字“主题”下的几行。查询只读，Enter 才动东西。"""
    now = now or datetime.now()
    items = []

    head = status_line(state, plan, theme)
    subtitle = next_text(plan) or MODE_NOTES.get(state["mode"], "")
    if plan.get("note"):
        subtitle = plan["note"]
    items.append(_item(
        id="status", title=head, subtitle=subtitle, copy=head, valid=False,
        icon="ph:arrows-clockwise"))

    target = core.DARK if theme != core.DARK else core.LIGHT
    other = core.LIGHT if target == core.DARK else core.DARK
    items.append(_item(
        id="switch:%s" % target,
        title="现在切到%s" % THEME_TITLES[target],
        subtitle="Enter 立刻切过去；自动切换照常进行",
        icon="ph:moon" if target == core.DARK else "ph:sun",
        favorite=True,
        actions=[winshun.action("switch:%s" % target, "切换", "Enter")],
        data={"theme": target}))
    items.append(_item(
        id="switch:%s" % other,
        title="现在切到%s" % THEME_TITLES[other],
        subtitle="当前已经是%s" % THEME_TITLES[other] if theme == other else "和上面那一行相反",
        icon="ph:sun" if other == core.LIGHT else "ph:moon",
        favorite=True,
        actions=[winshun.action("switch:%s" % other, "切换", "Enter")],
        data={"theme": other}))

    if state["enabled"]:
        items.append(_item(
            id="auto:off", title="暂停自动切换", subtitle="保留现在的主题，不再到点切换",
            icon="ph:pause", actions=[winshun.action("auto:off", "暂停", "Enter")]))
    else:
        items.append(_item(
            id="auto:on", title="开启自动切换", subtitle="按现在的设置（%s）到点切换"
                                                        % MODE_TITLES.get(state["mode"], ""),
            icon="ph:play", actions=[winshun.action("auto:on", "开启", "Enter")]))

    if state["mode"] in (core.MODE_SUN_IP, core.MODE_SUN_COORDS):
        sun = sun_text(plan)
        if sun:
            place = place_text(state, plan, geo)
            if geo and timezone_mismatch(geo):
                subtitle = mismatch_text(place, geo)
            else:
                subtitle = ("%s；日出变浅色，日落变深色" % place) if place else ""
            items.append(_item(
                id="sun", title="今天" + sun, subtitle=subtitle,
                copy=sun, valid=False, icon="ph:sun-horizon"))
        else:
            items.append(_item(
                id="sun:refresh", title="日出日落还没算出来", subtitle=plan.get("note") or "点一下重新定位",
                icon="ph:warning-circle",
                actions=[winshun.action("sun:refresh", "重新定位", "Enter")]))

    if state["mode"] == core.MODE_NIGHTLIGHT and plan.get("note"):
        items.append(_item(
            id="nl", title="Windows 夜间模式还读不出来", subtitle=plan["note"],
            icon="ph:warning-circle", valid=False))

    return items
