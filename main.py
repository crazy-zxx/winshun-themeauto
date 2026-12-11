# -*- coding: utf-8 -*-
"""系统主题自动换 —— 常驻插件入口。

Win顺 一行一条 JSON-RPC 地跟这个进程说话：搜索框里打“主题”来查，卡片上的设置区
改开关、方式、时间、坐标。协议之外，进程自己每 20 秒看一眼：该换了吗？到点了就换，
并广播给开着的程序。查询只读，什么都不改；只有到点、或者用户按了 Enter 才动主题。
"""

import os
import sys
import threading
import time
import traceback
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import winshun  # noqa: E402  （SDK 就放在这个文件旁边）
import theme_core as core  # noqa: E402
import theme_ui as ui  # noqa: E402

POLL_SECONDS = 20          # 多久看一次“该换了没有”
GEO_RETRY_SECONDS = 600    # 定位失败后隔多久再试
GEO_MAX_AGE = 24 * 3600    # 定位多久算过期（换了网络才需要重新估）


def _clamp_int(value, low, high, fallback):
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


def _coordinate(value, low, high):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value or "").strip().replace("，", ".").replace(",", ".")
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    if not low <= number <= high:
        return None
    return number


def normalize(settings):
    """把设置文件里可能被手改过的值收拾成能用的。"""
    settings = settings or {}
    mode = settings.get("mode")
    if mode not in core.MODES:
        mode = core.MODE_CUSTOM
    return {
        "enabled": bool(settings.get("enabled")),
        "mode": mode,
        "light_hour": _clamp_int(settings.get("lightHour"), 0, 23, 9),
        "light_minute": _clamp_int(settings.get("lightMinute"), 0, 59, 0),
        "dark_hour": _clamp_int(settings.get("darkHour"), 0, 23, 19),
        "dark_minute": _clamp_int(settings.get("darkMinute"), 0, 59, 0),
        "latitude": _coordinate(settings.get("latitude"), -90.0, 90.0),
        "longitude": _coordinate(settings.get("longitude"), -180.0, 180.0),
    }


class App:
    """一个进程里只有一份：状态和后台轮询线程。"""

    def __init__(self):
        self.sdk = None
        self.raw = {}
        self.state = normalize({})
        self.data_dir = ""
        self.geo = None
        self.geo_error = ""
        self.geo_failed_at = 0.0
        self.geo_force = False
        self.geo_busy = False
        self.lock = threading.Lock()
        self.last_status = None
        self.applied = None
        self.force_apply = True
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = None

    # ---- 生命周期 ----

    def start(self, sdk):
        self.sdk = sdk
        self.raw = dict(sdk.settings or {})
        self.state = normalize(self.raw)
        try:
            self.data_dir = sdk.data_dir or winshun.data_dir()
        except OSError:
            self.data_dir = ""
        self.geo = core.load_location(self.data_dir)
        theme = core.read_theme()
        self.applied = theme if theme in (core.LIGHT, core.DARK) else None
        self.force_apply = True
        self.thread = threading.Thread(target=self._loop, name="themeauto", daemon=True)
        self.thread.start()

    def shutdown(self):
        self.stop.set()
        thread = self.thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def _loop(self):
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:  # 出错只记账，不让一个异常把后台线程带走
                winshun.debug("themeauto: tick 失败\n" + traceback.format_exc())
            self.wake.wait(POLL_SECONDS)
            self.wake.clear()

    # ---- 状态 ----

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def theme(self):
        return core.read_theme()

    # ---- 后台这一次检查 ----

    def tick(self, now=None):
        state = self.snapshot()
        now = now or datetime.now()
        if state["mode"] == core.MODE_SUN_IP:
            self._maintain_geo()

        plan = core.plan(state, now, self.geo)
        target = plan.get("target")

        if state["enabled"] and target:
            current = self.theme()
            if self.force_apply or target != self.applied:
                if current == target:
                    self.applied = target
                    self.force_apply = False
                else:
                    ok, error = core.set_theme(target == core.DARK)
                    if ok:
                        self.applied = target
                        self.force_apply = False
                        self._log("按计划切到%s（%s）" % (ui.THEME_TITLES.get(target, target),
                                                    plan.get("mode", "")))
                    else:
                        self._log("切换失败：%s" % error, "error")

        self._publish(state, plan)

    def _publish(self, state, plan):
        """把“现在怎么样”写到插件卡片上（设置 › 插件）。状态没变就不重发。"""
        sdk = self.sdk
        if sdk is None:
            return
        theme = self.theme()
        text = ui.status_line(state, plan, theme)
        tone = "ok" if state["enabled"] else "idle"
        if state["enabled"] and (plan.get("note") or (state["mode"] == core.MODE_SUN_IP and self.geo_error)):
            tone = "warn"
        target = core.LIGHT if theme == core.DARK else core.DARK
        actions = [{"id": "status:toggle", "title": "暂停" if state["enabled"] else "开启"},
                   {"id": "status:switch", "title": "切到%s" % ui.THEME_TITLES.get(target, "")}]
        key = (text, tone, tuple(action["title"] for action in actions))
        if key == self.last_status:
            return
        self.last_status = key
        sdk.status(text, tone=tone, actions=actions)

    def _maintain_geo(self):
        """按网络定位：没有、过期、或者用户点了“重新定位”时去问一次。"""
        if self.geo_busy:
            return
        fresh = self.geo is not None and core.geo_age(self.geo) <= GEO_MAX_AGE
        if fresh and not self.geo_force:
            return
        if not self.geo_force and time.time() - self.geo_failed_at < GEO_RETRY_SECONDS:
            return
        self.geo_force = False
        self._fetch_geo()

    def _fetch_geo(self):
        self.geo_busy = True
        try:
            geo, error = core.fetch_location(timeout=6.0)
            if geo:
                self.geo = geo
                self.geo_error = ""
                core.save_location(self.data_dir, geo)
                self._log("定位到 %s（%s）" % (geo.get("label") or "未知位置", geo.get("source")))
            else:
                self.geo_error = error
                self.geo_failed_at = time.time()
                self._log("定位失败：%s" % error, "warn")
        finally:
            self.geo_busy = False

    def _log(self, text, level="info"):
        if self.sdk is not None:
            self.sdk.log(text, level)
        else:
            winshun.debug(text)

    # ---- 搜索框 ----

    def query(self, q):
        state = self.snapshot()
        now = datetime.now()
        theme = self.theme()
        plan = core.plan(state, now, self.geo)
        items = ui.rows(state, plan, theme, now, self.geo)
        text = (q.text or "").strip()
        if text:
            items = self._filter(items, text)
        return items

    def _filter(self, items, text):
        needle = text.lower()
        matched = [row for row in items
                   if needle in (str(row.get("title", "")) + " " + str(row.get("subtitle", ""))).lower()]
        if matched:
            return matched
        return [winshun.item("no-match", "没有“%s”这一项" % text,
                             "可以试试：浅色、深色、暂停、日出、定位",
                             valid=False, icon="ph:magnifying-glass")]

    # ---- Enter / 动作 ----

    def action(self, request):
        choice = request.action or ""
        if choice in ("", "default"):
            choice = str(request.item.get("id") or "")

        if choice.startswith("switch:"):
            return self._switch(choice.split(":", 1)[1])
        if choice in ("auto:on", "auto:off", "status:toggle"):
            if choice == "status:toggle":
                wanted = not self.snapshot()["enabled"]
            else:
                wanted = choice == "auto:on"
            self.set_setting("enabled", wanted)
            return [winshun.notify("自动切换已开启" if wanted else "已暂停自动切换"),
                    winshun.hide()]
        if choice == "status:switch":
            theme = self.theme()
            return self._switch(core.LIGHT if theme == core.DARK else core.DARK)
        if choice in ("sun:refresh", "sun"):
            self.refresh_location()
            return [winshun.notify("正在按网络定位…"), winshun.hide()]
        return [winshun.hide()]

    def _switch(self, target, from_ui=False):
        if target not in (core.LIGHT, core.DARK):
            return [winshun.hide()]
        ok, error = core.set_theme(target == core.DARK)
        if not ok:
            message = "没切成：%s" % error
            if from_ui and self.sdk is not None:
                self.sdk.notify_user(message)
            return [winshun.notify(message), winshun.hide()]
        self.applied = target
        self.force_apply = False
        self._log("手动切到%s" % ui.THEME_TITLES.get(target, target))
        message = "已切到%s" % ui.THEME_TITLES.get(target, target)
        if self.sdk is not None:
            if from_ui:
                self.sdk.notify_user(message)
            state = self.snapshot()
            self._publish(state, core.plan(state, datetime.now(), self.geo))
            self.sdk.refresh()  # 列表里的“当前主题”得跟着变
        return [winshun.notify(message), winshun.hide()]

    def refresh_location(self):
        self.geo_force = True
        self.geo_failed_at = 0.0
        if self.geo_busy:
            return
        threading.Thread(target=self._refresh_location_worker, name="themeauto-geo",
                         daemon=True).start()

    def _refresh_location_worker(self):
        self._fetch_geo()
        try:
            self.tick()
        except Exception:
            winshun.debug("themeauto: 定位后刷新失败\n" + traceback.format_exc())
        if self.sdk is not None:
            self.sdk.refresh()

    # ---- 设置 ----

    def set_setting(self, key, value):
        """插件自己改设置：先改本地，再告诉 Win顺（它会存进设置文件并回 settingsChanged）。"""
        with self.lock:
            self.raw[key] = value
            self.state = normalize(self.raw)
            state = dict(self.state)
        if key == "enabled" and state["enabled"]:
            self.force_apply = True
        self.sdk.update_settings({key: value})
        self._publish(state, core.plan(state, datetime.now(), self.geo))
        self.wake.set()   # 用户刚改完，别等下一个 20 秒

    def settings_changed(self, settings):
        with self.lock:
            self.raw = dict(settings or {})
            before = self.state
            self.state = normalize(self.raw)
            state = dict(self.state)
        if state["enabled"] and (state != before):
            self.force_apply = True
        self.last_status = None
        self._publish(state, core.plan(state, datetime.now(), self.geo))
        self.wake.set()

    # ---- 托盘 ----

    def tray_menu(self):
        state = self.snapshot()
        items = [
            {"id": "auto:on" if not state["enabled"] else "auto:off",
             "title": "开启自动切换" if not state["enabled"] else "暂停自动切换"},
            {},
            {"id": "switch:light", "title": "切到浅色"},
            {"id": "switch:dark", "title": "切到深色"},
        ]
        return items

    def menu(self, item_id):
        if item_id in ("auto:on", "auto:off"):
            self.set_setting("enabled", item_id == "auto:on")
            return
        if item_id.startswith("switch:"):
            self._switch(item_id.split(":", 1)[1], from_ui=True)


APP = App()


# ---- 接到 SDK 上的那几个回调 -------------------------------------------------------

def on_initialized(sdk):
    APP.start(sdk)


def on_query(q, sdk):
    return APP.query(q)


def on_action(request, sdk):
    return APP.action(request)


def on_settings_changed(settings, sdk):
    APP.settings_changed(settings)


def on_tray_menu(sdk):
    return APP.tray_menu()


def on_menu(item_id, sdk):
    APP.menu(item_id)


def on_shutdown(sdk):
    APP.shutdown()


def main():
    winshun.serve(
        on_query=on_query,
        on_action=on_action,
        on_settings=on_settings_changed,
        on_initialized=on_initialized,
        on_tray_menu=on_tray_menu,
        on_menu=on_menu,
        on_shutdown=on_shutdown,
        name="themeauto",
    )


if __name__ == "__main__":
    main()
