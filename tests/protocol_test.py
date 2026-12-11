# -*- coding: utf-8 -*-
"""不用 Win顺 也能跑的协议往返测试：假装自己是主程序，跟 main.py 说 JSON-RPC。

    python tests/protocol_test.py            # 只提问、切主题、改设置
    python tests/protocol_test.py --switch   # 额外真的切一次系统主题（会改你的桌面，结束时恢复）

覆盖：initialize / query（空输入、过滤、无匹配）/ action / settingsChanged /
status 通知（按钮是开关和切换，没有“设置”）/ 托盘菜单 / shutdown。没有设置窗口。
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import theme_core as core  # noqa: E402

DEFAULTS = {
    "enabled": False,
    "mode": "custom",
    "lightHour": 9,
    "lightMinute": 0,
    "darkHour": 19,
    "darkMinute": 0,
    "latitude": "",
    "longitude": "",
}

FAILED = []


def check(name, condition, detail=""):
    mark = "OK  " if condition else "FAIL"
    print("%s %s%s" % (mark, name, ("  ← " + str(detail)) if detail and not condition else ""))
    if not condition:
        FAILED.append(name)


class FakeHost:
    """一个只会说协议、不会画界面的“主程序”。"""

    def __init__(self, data_dir):
        self.next_id = 100
        self.lines = queue.Queue()
        self.stderr = []
        self.notifications = []
        self.tool_calls = []
        self.proc = subprocess.Popen(
            [sys.executable, "-u", "main.py"], cwd=HERE,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        self.data_dir = data_dir

    def _read_stdout(self):
        for raw in self.proc.stdout:
            try:
                self.lines.put(json.loads(raw.decode("utf-8")))
            except ValueError:
                self.lines.put({"bad": raw.decode("utf-8", "replace")})

    def _read_stderr(self):
        for raw in self.proc.stderr:
            self.stderr.append(raw.decode("utf-8", "replace").rstrip())

    def send(self, payload):
        payload.setdefault("jsonrpc", "2.0")
        self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def call(self, method, params=None, timeout=6.0):
        self.next_id += 1
        call_id = self.next_id
        payload = {"id": call_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)
        return self.wait(call_id, timeout)

    def notify(self, method, params=None):
        payload = {"method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)

    def wait(self, call_id, timeout=6.0):
        end = time.time() + timeout
        while time.time() < end:
            try:
                message = self.lines.get(timeout=max(0.05, end - time.time()))
            except queue.Empty:
                break
            if message.get("method") == "winshun/tool":
                self._answer_tool(message)
                continue
            if message.get("method"):
                self.notifications.append(message)
                continue
            if message.get("id") == call_id:
                return message
        raise AssertionError("等不到 id=%s 的回答" % call_id)

    def _answer_tool(self, message):
        name = (message.get("params") or {}).get("name")
        self.tool_calls.append((name, message.get("params")))
        if name == "ui_open":
            result = {"windowId": "w1", "open": True}
        elif name == "ui_close":
            result = {"closed": 1}
        elif name == "register_hotkeys":
            result = {"errors": {}}
        else:
            result = {"ok": True}
        self.send({"id": message["id"], "result": result})

    def drain(self, seconds=2.5):
        """收一会儿通知（status、ui_update 是单向的）。"""
        end = time.time() + seconds
        while time.time() < end:
            try:
                message = self.lines.get(timeout=0.1)
            except queue.Empty:
                continue
            if message.get("method") == "winshun/tool":
                self._answer_tool(message)
            elif message.get("method"):
                self.notifications.append(message)

    def close(self):
        try:
            self.call("shutdown", {}, timeout=3)
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def settings_with(**changes):
    values = dict(DEFAULTS)
    values.update(changes)
    return values


def main():
    switch = "--switch" in sys.argv
    data_dir = os.path.join(HERE, "data")
    os.makedirs(data_dir, exist_ok=True)
    original = core.read_theme()

    host = FakeHost(data_dir)
    try:
        reply = host.call("initialize", {
            "protocolVersion": "1", "winshun": "0.85.0",
            "pluginDir": HERE, "dataDir": data_dir, "locale": "zh", "theme": "light",
            "settings": settings_with(),
            "capabilities": {"hostUi": True, "hostHotkeys": True, "statusLinks": True},
            "appearance": {"uiStyle": "brand", "theme": "light"},
        })
        check("initialize 回话", reply.get("result", {}).get("protocolVersion") == "1", reply)

        rows = host.call("query", {"queryId": 1, "command": "theme", "trigger": "keyword",
                                   "keyword": "主题", "text": "", "raw": "主题", "limit": 200})
        items = rows.get("result", {}).get("items", [])
        ids = [item.get("id") for item in items]
        check("空输入给出状态行", ids and ids[0] == "status", ids)
        check("有切换的行", "switch:dark" in ids or "switch:light" in ids, ids)
        check("搜索结果里没有第二套设置入口", "settings" not in ids, ids)
        check("关着时说“已关闭”", "已关闭" in items[0].get("title", ""), items[0].get("title"))

        filtered = host.call("query", {"queryId": 2, "command": "theme", "trigger": "keyword",
                                       "keyword": "主题", "text": "现在切到", "raw": "主题 现在切到"})
        filtered_ids = [item.get("id") for item in filtered.get("result", {}).get("items", [])]
        check("按文字过滤", "switch:dark" in filtered_ids and "status" not in filtered_ids, filtered_ids)

        nothing = host.call("query", {"queryId": 3, "command": "theme", "trigger": "keyword",
                                      "keyword": "主题", "text": "量子", "raw": "主题 量子"})
        nothing_items = nothing.get("result", {}).get("items", [])
        check("没匹配时给一句提示", nothing_items and nothing_items[0].get("id") == "no-match",
              nothing_items and nothing_items[0].get("id"))

        # 指定坐标：能算出今天的日出日落
        host.notify("settingsChanged", {"settings": settings_with(
            mode="sunrise_coords", latitude="31.2304", longitude="121.4737")})
        host.drain(0.3)
        sun_rows = host.call("query", {"queryId": 6, "command": "theme", "trigger": "keyword",
                                       "keyword": "主题", "text": "", "raw": "主题"})
        sun_items = sun_rows.get("result", {}).get("items", [])
        sun_titles = " ".join(item.get("title", "") for item in sun_items)
        check("指定坐标算出日出日落", "日出" in sun_titles and "日落" in sun_titles, sun_titles)

        # 坐标写错：不许编一个时间出来
        host.notify("settingsChanged", {"settings": settings_with(
            mode="sunrise_coords", latitude="abc", longitude="")})
        host.drain(0.3)
        bad_rows = host.call("query", {"queryId": 7, "command": "theme", "trigger": "keyword",
                                       "keyword": "主题", "text": "", "raw": "主题"})
        bad_items = bad_rows.get("result", {}).get("items", [])
        bad_titles = " ".join(item.get("title", "") for item in bad_items)
        check("坐标无效时说实话", "还没算出来" in bad_titles and "今天日出" not in bad_titles, bad_titles)

        # 没有设置窗口：万一主程序还发 showSettings（旧清单缓存），也只回空、不开窗口
        show = host.call("showSettings", {}, timeout=3)
        check("收到 showSettings 也只回空", "result" in show and not show["result"], show)
        host.drain(0.4)
        ui_calls = [name for name, _ in host.tool_calls if str(name).startswith("ui_")]
        check("不再打开设置窗口", not ui_calls, ui_calls)

        # 改成“跟随夜间模式”：读不出来时要老实说，并且不动主题
        host.notify("settingsChanged", {"settings": settings_with(enabled=True, mode="nightlight")})
        host.drain(1.2)
        status = [n for n in host.notifications if n.get("method") == "winshun/status"]
        check("卡片上有状态", bool(status), host.notifications)
        if status:
            buttons = [button.get("id") for button in (status[-1]["params"].get("actions") or [])]
            check("卡片按钮一个开关、一个切换，没有设置",
                  buttons == ["status:toggle", "status:switch"], buttons)
        if status and core.night_light() is None:
            check("夜间模式读不出来时报警", status[-1]["params"].get("tone") in ("warn", "idle"),
                  status[-1]["params"])

        # 关着的时候改时间也不许动主题
        host.notify("settingsChanged", {"settings": settings_with(
            enabled=False, mode="custom", lightHour=23, lightMinute=0, darkHour=0, darkMinute=1)})
        host.drain(2.5)
        if switch:
            check("关着时不动主题", core.read_theme() == original, core.read_theme())

            # 卡片上的“切成…”按钮：和手动切换走同一条路
            before_button = core.read_theme()
            host.call("action", {"command": "theme", "action": "status:switch", "item": {},
                                 "text": "", "trigger": "status"})
            expected = core.LIGHT if before_button == core.DARK else core.DARK
            check("卡片按钮能切主题", core.read_theme() == expected, core.read_theme())

            before = core.read_theme()
            print("   切换前：%s" % before)

            # 打开开关：现在该是深色（最近一次边界是今天 0:01 的深色）
            host.notify("settingsChanged", {"settings": settings_with(
                enabled=True, mode="custom", lightHour=23, lightMinute=0, darkHour=0, darkMinute=1)})
            deadline = time.time() + 10
            switched = False
            while time.time() < deadline:
                host.drain(1.0)
                if core.read_theme() == core.DARK:
                    switched = True
                    break
            check("到点真的切成了深色", switched, core.read_theme())

            # 把浅色挪到 0:01：现在该是浅色
            host.notify("settingsChanged", {"settings": settings_with(
                enabled=True, mode="custom", lightHour=0, lightMinute=1, darkHour=23, darkMinute=0)})
            deadline = time.time() + 10
            back = False
            while time.time() < deadline:
                host.drain(1.0)
                if core.read_theme() == core.LIGHT:
                    back = True
                    break
            check("到点又切回浅色", back, core.read_theme())

        # 手动切换 + 暂停 + 托盘
        host.notify("settingsChanged", {"settings": settings_with(enabled=False)})
        host.drain(0.4)
        paused_rows = host.call("query", {"queryId": 4, "command": "theme", "trigger": "keyword",
                                          "keyword": "主题", "text": "", "raw": "主题"})
        paused_ids = [item.get("id") for item in paused_rows.get("result", {}).get("items", [])]
        check("暂停后出现“开启自动切换”", "auto:on" in paused_ids, paused_ids)

        tray = host.call("trayMenu", {})
        tray_items = tray.get("result", {}).get("items", [])
        check("托盘有菜单", bool(tray_items), tray_items)

        unknown = host.call("query", {"queryId": 5, "command": "theme", "trigger": "keyword",
                                      "keyword": "主题", "text": "", "raw": "主题"})
        check("再问一次还正常", bool(unknown.get("result", {}).get("items")), unknown)

        on_off = host.call("action", {"command": "theme", "action": "auto:on", "item": {}, "text": ""})
        effects = on_off.get("result", {}).get("effects", [])
        check("Enter 能开启自动切换", any(e.get("type") == "notify" for e in effects), effects)
        host.drain(0.8)
        host.notify("settingsChanged", {"settings": settings_with(enabled=True, mode="custom")})

        check("stderr 里没有 Traceback", not any("Traceback" in line for line in host.stderr),
              [line for line in host.stderr if "Traceback" in line][:3])
    finally:
        host.close()
        if switch and original in (core.LIGHT, core.DARK):
            core.set_theme(original == core.DARK)
            print("   已恢复原来的主题：%s" % original)

    print()
    if FAILED:
        print("失败 %d 项：%s" % (len(FAILED), "，".join(FAILED)))
        return 1
    print("全部通过（%d 项）" % 0 if False else "全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
