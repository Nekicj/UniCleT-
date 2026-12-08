from __future__ import annotations

import asyncio
import ctypes
import json
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from types import SimpleNamespace

import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from playwright.async_api import async_playwright

import lecture_recorder as lr

BG = "#07070b"
CARD = "#0c0c14"
CARD_2 = "#13131f"
LINE = "#2a1d3d"
TEXT = "#e6e6f0"
MUTED = "#6f6a8a"
ACCENT = "#ff4fd8"
ACCENT_HOVER = "#2a0f27"
CYAN = "#4ff0ff"
GREEN = "#b6ff4f"
RED = "#ff3b6b"
AMBER = "#ffd84f"
LINE_TXT = "#4a3466"
MONO = "Consolas" if sys.platform == "win32" else "Menlo" if sys.platform == "darwin" else "DejaVu Sans Mono"
TITLE = "░▒▓ uninet auto watcher ▓▒░"

STATUS = {
    "queued": ("░ в очереди", MUTED),
    "watch": ("▓ смотрится", CYAN),
    "site": ("✧ засчитано", GREEN),
    "done": ("✧ записано", GREEN),
    "error": ("✕ не засчитано", RED),
    "retry": ("↻ повтор позже", AMBER),
    "stopped": ("‖ остановлено", AMBER),
}
DONE_STATUSES = ("site", "done")
TODO_STATUSES = ("queued", "retry")

GIVE_UP = 5
BROWSER_MAX_AGE = 45 * 60
ALL_WEEKS = 99
QUEUE_FILE = lr.ROOT / "queue.json"


NEON = (ACCENT, CYAN, GREEN, "#ffffff", "#9b7cff")
KONAMI = ["Up", "Up", "Down", "Down", "Left", "Right", "Left", "Right", "b", "a"]
ABOUT = """
 ░▒▓█ uninet auto watcher █▓▒░

   lectures watch themselves
   while you rot in your bedroom

   ✧ no sound ✧ no window ✧ no mercy ✧

        made at 3am  ·  nekicj
"""


def glitch(s: str, amount: float = 0.4) -> str:
    marks = "\u0334\u0335\u0336\u0337\u0338"
    return "".join(c + random.choice(marks) if c.strip() and random.random() < amount else c for c in s)


def short(e: BaseException) -> str:
    return (str(e).splitlines() or [type(e).__name__])[0][:160]


def find_video(wdata: dict, vid) -> dict | None:
    return next((v for c in wdata.get("content", []) for v in (c.get("videos") or []) if v["id"] == vid), None)


def save_queue(tasks, record: bool, plan=None) -> None:
    data = {
        "record": record,
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tasks": [{"course": {k: c[k] for k in ("id", "code", "name")}, "weeks": [min(wn), max(wn)]}
                  for c, wn in tasks],
        "videos": [{"course": lr.norm(c["code"]), "week": w["weekNumber"], "n": r["n"], "title": r["title"],
                    "url": r.get("url"), "status": r["status"]}
                   for c, w, items in (plan or []) for _, r in items],
    }
    try:
        QUEUE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def load_queue() -> dict | None:
    try:
        return json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def clear_queue() -> None:
    try:
        QUEUE_FILE.unlink()
    except OSError:
        pass


_inhibitor: subprocess.Popen | None = None


def keep_awake(on: bool) -> None:
    global _inhibitor
    if sys.platform == "win32":
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
        except Exception:
            pass
        return
    if _inhibitor:
        _inhibitor.terminate()
        _inhibitor = None
    if not on:
        return
    cmd = (["caffeinate", "-i", "-w", str(os.getpid())] if sys.platform == "darwin" else
           ["systemd-inhibit", "--what=sleep:idle", "--who=uninet-auto-watcher", "--why=watching", "sleep", "infinity"])
    try:
        _inhibitor = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def open_path(path) -> None:
    if sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


class Engine(threading.Thread):

    def __init__(self, events: queue.Queue):
        super().__init__(daemon=True)
        self.ev = events
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.args = SimpleNamespace(show=False, gui=True, headless=True, method="tab", monitor=False,
                                    mute=True, _login_failed=False)
        self.busy = False
        self.p = self.ctx = self.page = None
        self.browser_born = 0.0
        self.last_plan: dict = {}

    def emit(self, *msg):
        self.ev.put(msg)

    def run(self):
        asyncio.set_event_loop(self.loop)
        self.ready.set()
        self.loop.run_forever()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def _open_browser(self):
        if self.p is None:
            self.p = await async_playwright().start()
        self.ctx = await lr.launch_browser(self.p, show=False, mute=True, headless=True)
        self.browser_born = time.monotonic()
        self.sink = lr.ChunkSink()
        self.store = getattr(self, "store", None) or lr.ApiStore()
        await self.ctx.expose_binding("__lrChunk", self.sink.write)
        self.page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        self.page.on("response", self.store.on_response)
        await lr.ensure_logged_in(self.page, self.store, self.args)

    async def _close_browser(self):
        try:
            if self.ctx:
                await asyncio.wait_for(self.ctx.close(), 20)
        except Exception:
            try:
                await asyncio.wait_for(self.p.stop(), 10)
            except Exception:
                pass
            self.p = None
        self.ctx = self.page = None

    async def browser_alive(self) -> bool:
        try:
            return bool(self.page) and not self.page.is_closed() and await self.page.evaluate("1") == 1
        except Exception:
            return False

    async def restart_browser(self, why: str = ""):
        lr.log("Перезапускаю браузер" + (f" ({why})" if why else "") + "…")
        await self._close_browser()
        await self._open_browser()

    async def _safe_restart(self, why: str = ""):
        try:
            await self.restart_browser(why)
        except lr.Cancelled:
            raise
        except Exception as e:
            lr.log(f"Браузер не запустился ({short(e)}) — попробую позже")

    async def ensure_browser(self):
        if self.ctx is None:
            await self._open_browser()
        elif not await self.browser_alive():
            await self.restart_browser()

    async def _pause(self, sec: float):
        end = time.monotonic() + sec
        while time.monotonic() < end and not lr.CANCEL.is_set():
            await asyncio.sleep(1)

    async def _retry(self, what: str, fn, waits=(10, 30, 60, 120, 300, 600)):
        for i in range(len(waits) + 1):
            try:
                await self.ensure_browser()
                return await fn()
            except lr.Cancelled:
                raise
            except Exception as e:
                if i == len(waits) or lr.CANCEL.is_set():
                    raise
                lr.log(f"{what}: {short(e)} — повтор через {waits[i]} с с новым браузером")
                await self._pause(waits[i])
                if lr.CANCEL.is_set():
                    raise lr.Cancelled()
                await self._safe_restart()

    async def _week(self, course, w, waits=(10, 30, 60, 120, 300, 600)):
        return await self._retry(f"Неделя {w['weekNumber']}",
                                 lambda: lr.open_week(self.page, self.store, self.args, course["id"], w), waits)

    async def connect(self):
        try:
            self.emit("status", "Запуск браузера…", MUTED)
            await self._retry("Подключение", self.ensure_browser)
            lr.log(f"Подключено, курсов: {len(self.store.courses.get('courses', []))}")
            self.emit("courses", self.store.courses.get("courses", []))
            self.emit("status", "Готово", GREEN)
        except BaseException as e:
            traceback.print_exc()
            self.emit("fatal", f"Не удалось подключиться: {e}")

    async def _course_weeks(self, cid: int, fresh: bool = False) -> list[dict]:
        async def load():
            if fresh or cid not in self.store.course:
                for _ in range(2):
                    self.store.course.pop(cid, None)
                    await self.page.goto(f"{lr.BASE}/student/course-materials/{cid}/1", wait_until="domcontentloaded")
                    await lr.wait_until(lambda: cid in self.store.course or lr.on_login_page(self.page.url), 40)
                    if not lr.on_login_page(self.page.url):
                        break
                    await lr.ensure_logged_in(self.page, self.store, self.args)
                if cid not in self.store.course:
                    raise RuntimeError("сайт не отдал список недель")
            return self.store.course[cid]["weeks"]

        return await self._retry("Список недель", load, waits=(10, 60, 300))

    async def load_course(self, cid: int):
        try:
            self.emit("status", "Загружаю недели…", MUTED)
            weeks = await self._course_weeks(cid, fresh=True)
            self.emit("weeks", cid, weeks)
            self.emit("status", "Готово", GREEN)
        except Exception as e:
            self.emit("status", f"Ошибка: {short(e)}", RED)

    @staticmethod
    def _counted(v: dict, record: bool, state: dict) -> bool:
        return bool(v.get("completed")) and (not record or lr.is_recorded(v, state))

    def _status(self, v: dict, record: bool, state: dict, fails: dict) -> str:
        if self._counted(v, record, state):
            return "done" if record else "site"
        n = fails.get(v["id"], 0)
        return "error" if n >= GIVE_UP else "retry" if n else "queued"

    async def run_queue(self, tasks: list[tuple[dict, list[int]]], record: bool):
        self.busy = True
        lr.CANCEL.clear()
        keep_awake(True)
        state = lr.load_state()
        fails: dict = {}
        shown: set = set()
        self.last_plan = {}
        self.emit("clear")
        rnd = idle_rounds = 0
        try:
            while not lr.CANCEL.is_set():
                rnd += 1
                if rnd > 1:
                    await self._safe_restart("новый круг")
                plan, unread = await self._scan(tasks, record, state, fails, shown)
                save_queue(tasks, record, plan)
                todo = [r for *_, items in plan for _, r in items if r["status"] in ("queued", "retry")]
                if lr.CANCEL.is_set() or (not todo and not unread):
                    break
                lr.log(f"Круг {rnd}: без галочки {len(todo)} видео"
                       + (f", не прочитано недель: {unread}" if unread else ""))
                progress = False
                for course, w, items in plan:
                    for v, r in items:
                        if lr.CANCEL.is_set():
                            break
                        if r["status"] not in ("queued", "retry"):
                            continue
                        res = await self._watch_one(course, w, v, r, len(items), record, state)
                        if res is True:
                            progress = True
                            fails.pop(v["id"], None)
                        elif res is False:
                            fails[v["id"]] = fails.get(v["id"], 0) + 1
                            r["status"] = "error" if fails[v["id"]] >= GIVE_UP else "retry"
                            self.emit("row", v["id"], r["status"])
                    save_queue(tasks, record, plan)
                if lr.CANCEL.is_set():
                    break
                if progress:
                    idle_rounds = 0
                else:
                    idle_rounds += 1
                    wait = min(300 * idle_rounds, 1800)
                    lr.log(f"За круг ничего не засчиталось — жду {wait // 60} мин и пробую снова")
                    self.emit("status", f"Жду {wait // 60} мин, потом снова", AMBER)
                    await self._pause(wait)

            errors = sum(1 for *_, items in self.last_plan.values() for _, r in items if r["status"] == "error")
            if lr.CANCEL.is_set():
                self.emit("status", "Остановлено", AMBER)
            elif errors:
                self.emit("status", f"Готово, сайт не засчитал: {errors}", AMBER)
                lr.log(f"Готово. Не засчитано после {GIVE_UP} попыток: {errors} — запустите «Старт» ещё раз позже")
            else:
                self.emit("status", "Всё засчитано на сайте", GREEN)
                lr.log("Готово: у всех видео из очереди стоит галочка на сайте")
                clear_queue()
        except lr.Cancelled:
            self.emit("status", "Остановлено", AMBER)
        except Exception as e:
            traceback.print_exc()
            self.emit("status", f"Ошибка: {short(e)}", RED)
        finally:
            keep_awake(False)
            self.busy = False
            self.emit("idle")

    async def _scan(self, tasks, record, state, fails, shown):
        plan, unread = [], 0
        for course, week_numbers in tasks:
            if lr.CANCEL.is_set():
                break
            code = lr.norm(course["code"])
            try:
                weeks = [w for w in await self._course_weeks(course["id"], fresh=True)
                         if w.get("unlocked") and w["weekNumber"] in week_numbers]
            except lr.Cancelled:
                raise
            except Exception as e:
                lr.log(f"✘ {code}: список недель не загрузился ({short(e)})")
                unread += 1
                continue
            if course["id"] not in shown:
                shown.add(course["id"])
                self.emit("course_header", course)
            for w in weeks:
                if lr.CANCEL.is_set():
                    break
                key = ("week", course["id"], w["id"])
                self.emit("status", f"Проверяю {code}, неделю {w['weekNumber']}…", MUTED)
                try:
                    wdata = await self._week(course, w, waits=(10, 60))
                except lr.Cancelled:
                    raise
                except Exception as e:
                    fails[key] = fails.get(key, 0) + 1
                    lr.log(f"✘ {code}, неделя {w['weekNumber']} не открылась ({short(e)}) — вернусь к ней позже")
                    if fails[key] < GIVE_UP:
                        unread += 1
                    if key in self.last_plan:
                        plan.append(self.last_plan[key])
                    continue
                fails.pop(key, None)
                videos = [v for c in wdata.get("content", []) for v in (c.get("videos") or [])]
                items = [(v, {"id": v["id"], "n": i, "dur": v.get("durationSec") or 0, "title": v["title"],
                              "url": v.get("url"), "status": self._status(v, record, state, fails)})
                         for i, v in enumerate(videos, 1)]
                entry = (course, w, items)
                self.last_plan[key] = entry
                plan.append(entry)
                if key in shown:
                    for _, r in items:
                        self.emit("row", r["id"], r["status"])
                else:
                    shown.add(key)
                    self.emit("week_rows", course, w, [r for _, r in items])
        return plan, unread

    async def _watch_one(self, course, w, v, r, total, record, state):
        if time.monotonic() - self.browser_born > BROWSER_MAX_AGE:
            await self._safe_restart("плановый, чтобы сессия сайта не протухла")
        try:
            fresh = find_video(await self._week(course, w), v["id"]) or v
        except lr.Cancelled:
            return None
        except Exception as e:
            lr.log(f"✘ неделя {w['weekNumber']} не открылась: {short(e)}")
            return False
        if self._counted(fresh, record, state):
            r["status"] = "done" if record else "site"
            self.emit("row", v["id"], r["status"])
            return True

        self.args.method = "tab" if record and not lr.is_recorded(fresh, state) else "none"
        self.emit("row", v["id"], "watch")
        self.emit("now", f"{lr.norm(course['code'])} · неделя {w['weekNumber']} · видео {r['n']} из {total}",
                  w["theme"], v["id"], r["dur"])
        self.emit("status", "Идёт запись" if self.args.method == "tab" else "Смотрю", ACCENT)
        folder = lr.OUT_DIR / lr.safe_name(f"{lr.norm(course['code'])} {course['name']}") / lr.safe_name(
            f"Неделя {w['weekNumber']:02d} — {w['theme']}")
        out_base = folder / f"{r['n']:02d} - {lr.safe_name(v['title'], 60)}"
        if self.args.method == "tab":
            folder.mkdir(parents=True, exist_ok=True)
        try:
            path, method = await lr.process_video(self.page, self.store, self.args, course, w, fresh, out_base,
                                                  self.sink)
        except lr.Cancelled:
            self.emit("row", v["id"], "stopped")
            return None
        except Exception as e:
            lr.log(f"✘ {short(e)}")
            await self._safe_restart("после сбоя")
            return False
        if path is not None:
            state[str(v["id"])] = {
                "file": str(path.relative_to(lr.ROOT)), "method": method,
                "course": lr.norm(course["code"]), "week": w["weekNumber"], "title": v["title"],
                "kinescope": v["url"], "durationSec": v.get("durationSec"),
                "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            lr.save_state(state)

        try:
            after = find_video(await self._week(course, w, waits=(10, 60)), v["id"]) or {}
        except lr.Cancelled:
            return None
        except Exception:
            after = {}
        if self._counted(after, record, state):
            lr.log("   ✓ сайт засчитал")
            r["status"] = "done" if record else "site"
            self.emit("row", v["id"], r["status"])
            return True
        if after:
            lr.log(f"   сайт пока не засчитал (накоплено {after.get('cumulativeWatchSec')} из "
                   f"{after.get('requiredSec')} с) — пересмотрю в следующем круге")
        return False

    async def shutdown(self):
        try:
            await self.ctx.close()
            await self.p.stop()
        except Exception:
            pass


class Bedroom:
    SEARCH = "https://www.youtube.com/results?search_query=KUDOKUSHI+bedroom"
    EXTS = ("mp3", "wav", "m4a", "ogg", "flac", "wma")

    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.mci = False

    def track(self):
        for ext in self.EXTS:
            p = lr.ROOT / f"bedroom.{ext}"
            if p.exists():
                return p
        return None

    def play(self) -> str:
        self.stop()
        path = self.track()
        if not path:
            webbrowser.open(self.SEARCH)
            return "browser"
        if sys.platform == "win32":
            mci = ctypes.windll.winmm.mciSendStringW
            if mci(f'open "{path}" type mpegvideo alias bedroom', None, 0, None) == 0:
                mci("play bedroom repeat", None, 0, None)
                self.mci = True
                return "file"
            return "error"
        if sys.platform == "darwin":
            cmds = [["afplay", str(path)]]
        else:
            cmds = [["ffplay", "-nodisp", "-loop", "0", "-loglevel", "quiet", str(path)],
                    ["mpg123", "-q", "--loop", "-1", str(path)], ["paplay", str(path)]]
        for cmd in cmds:
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return "file"
            except OSError:
                continue
        return "error"

    def playing(self) -> bool:
        if self.mci:
            buf = ctypes.create_unicode_buffer(64)
            ctypes.windll.winmm.mciSendStringW("status bedroom mode", buf, 64, None)
            return buf.value == "playing"
        return bool(self.proc and self.proc.poll() is None)

    def stop(self):
        if self.mci:
            ctypes.windll.winmm.mciSendStringW("close bedroom", None, 0, None)
            self.mci = False
        if self.proc:
            self.proc.terminate()
            self.proc = None


def dpi_aware() -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


def dark_titlebar(win) -> None:
    if sys.platform != "win32":
        return
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        on = ctypes.c_int(1)
        for attr in (20, 19):
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on), ctypes.sizeof(on)) == 0:
                break
    except Exception:
        pass


def set_icon(win) -> None:
    if sys.platform != "win32":
        return
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    try:
        win.iconbitmap(str(base / "icon.ico"))
    except tk.TclError:
        pass


class Link(tk.Label):
    def __init__(self, parent, text, command=None, color=TEXT, font=None):
        super().__init__(parent, text=text, bg=BG, fg=color, font=font, cursor="hand2", padx=1, pady=0, bd=0)
        self.command, self.color, self.on = command, color, True
        self.bind("<Button-1>", lambda _e: self.on and self.command and self.command())
        self.bind("<Enter>", lambda _e: self.on and self.configure(bg=self.color, fg=BG))
        self.bind("<Leave>", lambda _e: self._paint())

    def _paint(self):
        self.configure(bg=BG, fg=self.color if self.on else MUTED, cursor="hand2" if self.on else "arrow")

    def enable(self, on: bool = True):
        self.on = on
        self._paint()

    def set(self, text=None, command=None, color=None):
        if text is not None:
            self.configure(text=text)
        if command is not None:
            self.command = command
        if color is not None:
            self.color = color
        self._paint()


class Selector(tk.Frame):
    def __init__(self, parent, width: int, font, command=None):
        super().__init__(parent, bg=BG)
        self.values: list[str] = []
        self.idx, self.width, self.font, self.command, self.on = 0, width, font, command, False
        self.prev = Link(self, "‹", lambda: self._step(-1), CYAN, font)
        self.label = Link(self, "", self._popup, TEXT, font)
        self.next = Link(self, "›", lambda: self._step(1), CYAN, font)
        for w in (self.prev, self.label, self.next):
            w.pack(side="left")
        self._show()

    def get(self) -> str:
        return self.values[self.idx] if self.values else "—"

    def set(self, value: str):
        if value in self.values:
            self.idx = self.values.index(value)
        self._show()

    def load(self, values: list[str]):
        self.values = list(values)
        self.idx = min(self.idx, max(0, len(self.values) - 1))
        self._show()

    def enable(self, on: bool = True):
        self.on = on and bool(self.values)
        for w in (self.prev, self.label, self.next):
            w.enable(self.on)

    def _show(self):
        v = self.get()
        v = v if len(v) <= self.width else v[: self.width - 1] + "…"
        self.label.set(text=f" {v.ljust(self.width)} ")

    def _step(self, d: int):
        if self.values:
            self.idx = (self.idx + d) % len(self.values)
            self._show()
            if self.command:
                self.command(self.get())

    def _popup(self):
        m = tk.Menu(self, tearoff=0, bg=CARD_2, fg=TEXT, activebackground=ACCENT, activeforeground=BG,
                    font=self.font, bd=0, relief="flat")
        for i, v in enumerate(self.values):
            m.add_command(label=f" {v} ", command=lambda i=i: self._pick(i))
        m.tk_popup(self.label.winfo_rootx(), self.label.winfo_rooty() + self.label.winfo_height())

    def _pick(self, i: int):
        self.idx = i
        self._show()
        if self.command:
            self.command(self.get())


class Toggle(Link):
    def __init__(self, parent, text, font):
        self.value, self.caption = False, text
        super().__init__(parent, "", self._flip, MUTED, font)
        self._render()

    def _flip(self):
        self.value = not self.value
        self._render()

    def _render(self):
        self.set(text=f"[{'x' if self.value else ' '}] {self.caption}", color=ACCENT if self.value else MUTED)

    def get(self) -> bool:
        return self.value

    def put(self, v: bool):
        self.value = bool(v)
        self._render()


class App(tk.Tk):
    def __init__(self):
        dpi_aware()
        super().__init__()
        self.k = self.winfo_fpixels("1i") / 96
        self.title("uninet auto watcher")
        self.geometry(f"{int(640 * self.k)}x{int(860 * self.k)}")
        self.minsize(int(560 * self.k), int(640 * self.k))
        self.configure(bg=BG)
        set_icon(self)

        self.events: queue.Queue = queue.Queue()
        self.engine = Engine(self.events)
        self.engine.start()
        self.engine.ready.wait()

        self.courses: list[dict] = []
        self.weeks_by_course: dict[int, list[dict]] = {}
        self.tasks: list[tuple[dict, int, int]] = []
        self.rows: dict[int, dict] = {}
        self.current: tuple | None = None
        self.progress_t = 0.0
        self.progress_d = 0.0

        lr.LOG_HOOK = lambda m: self.events.put(("log", m))
        lr.PROGRESS_HOOK = lambda vid, t, d: self.events.put(("progress", vid, t, d))
        lr.CREDENTIALS_PROVIDER = self.ask_credentials

        self._keys: list[str] = []
        self._clicks: list[float] = []
        self._glitched = False
        self._night_seen = ""
        self._rules: list[tuple[tk.Label, str]] = []
        self._cursor_on = True
        self.player = Bedroom()

        self._build()
        dark_titlebar(self)
        self._restore_queue()
        self.bind("<KeyPress>", self._on_key)
        self.bind("<Configure>", self._on_resize)
        self.after(20000, self._night_check)
        self.after(3000, self._ambient)
        self.after(530, self._blink)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._pump)
        self.engine.submit(self.engine.connect())

    def _build(self):
        self.f = tkfont.Font(family=MONO, size=10)
        self.fb = tkfont.Font(family=MONO, size=10, weight="bold")
        self.fs = tkfont.Font(family=MONO, size=9)
        self.ft = tkfont.Font(family=MONO, size=13, weight="bold")
        self.cw = self.f.measure("─")
        px = int(16 * self.k)

        head = tk.Frame(self, bg=BG)
        head.pack(fill="x", padx=px, pady=(int(14 * self.k), 0))
        self.title_lbl = tk.Label(head, text=TITLE, font=self.ft, bg=BG, fg=ACCENT, cursor="hand2")
        self.title_lbl.pack(side="left")
        self.title_lbl.bind("<Button-1>", self._on_title_click)
        self.status_lbl = tk.Label(head, text="● запуск…", font=self.fs, bg=BG, fg=MUTED)
        self.status_lbl.pack(side="right")
        tk.Label(self, text="    lectures watch themselves", font=self.fs, bg=BG, fg=MUTED, anchor="w").pack(
            fill="x", padx=px)

        self._rule("курс", px)
        row = self._line(px)
        self._txt(row, "> курс    ", MUTED)
        self.course_sel = Selector(row, 44, self.f, self.on_course)
        self.course_sel.pack(side="left")
        row = self._line(px)
        self._txt(row, "> недели  ", MUTED)
        self.from_sel = Selector(row, 2, self.f)
        self.from_sel.pack(side="left")
        self._txt(row, " → ", MUTED)
        self.to_sel = Selector(row, 2, self.f)
        self.to_sel.pack(side="left")
        self.add_btn = Link(row, "[ + в очередь ]", self.on_add, ACCENT, self.f)
        self.add_btn.pack(side="right")
        self.all_btn = Link(row, "[ всё ]", self.on_add_all, CYAN, self.f)
        self.all_btn.pack(side="right", padx=(0, int(10 * self.k)))

        self._rule("очередь", px)
        self.queue_box = tk.Frame(self, bg=BG)
        self.queue_box.pack(fill="x", padx=px)
        row = self._line(px)
        self.start_btn = Link(row, "[ старт ]", self.on_start, ACCENT, self.fb)
        self.start_btn.pack(side="left")
        self.folder_btn = Link(row, "[ папка ]", self.open_folder, TEXT, self.f)
        self.folder_btn.pack(side="left", padx=int(10 * self.k))
        self.record_sw = Toggle(row, "звук в файл", self.f)
        self.record_sw.pack(side="right")
        self._render_queue()

        self._rule("сейчас", px)
        self.now_title = self._txt(self._line(px), "ничего не смотрится", TEXT, self.fb)
        self.now_sub = self._txt(self._line(px), "добавь задания в очередь и жми [ старт ]", MUTED, self.fs)
        row = self._line(px)
        self.bar_lbl = self._txt(row, "", CYAN)
        self.now_time = self._txt(row, "", MUTED)
        self.now_time.pack_configure(side="right")
        self._draw_bar(0)

        self._rule("видео", px)
        self.list = self._textbox(px, expand=True)
        self._write(self.list, [("  ░ здесь появятся видео из очереди ░\n", "muted")])

        self._rule("лог", px)
        self.console = self._textbox(px, height=6)
        row = self._line(px)
        self.prompt = self._txt(row, "> █", ACCENT)
        self.total_lbl = self._txt(row, "", CYAN, self.fs)
        self.total_lbl.pack_configure(side="right")
        tk.Frame(self, bg=BG, height=int(10 * self.k)).pack()

    def _rule(self, title: str, px: int):
        lbl = tk.Label(self, text="", font=self.f, bg=BG, fg=LINE_TXT, anchor="w")
        lbl.pack(fill="x", padx=px, pady=(int(10 * self.k), int(2 * self.k)))
        self._rules.append((lbl, title))

    def _on_resize(self, e):
        if e.widget is not self:
            return
        n = max(10, int((e.width - 32 * self.k) / self.cw) - 1)
        for lbl, title in self._rules:
            head = f"┌─ {title} "
            lbl.configure(text=head + "─" * max(3, n - len(head)))
        self._draw_bar(self.progress_t / self.progress_d if self.progress_d else 0)

    def _line(self, px: int):
        row = tk.Frame(self, bg=BG)
        row.pack(fill="x", padx=px, pady=int(1 * self.k))
        return row

    def _txt(self, parent, text, color, font=None):
        lbl = tk.Label(parent, text=text, font=font or self.f, bg=BG, fg=color, anchor="w", padx=0, pady=0)
        lbl.pack(side="left")
        return lbl

    def _textbox(self, px: int, height: int = 10, expand: bool = False):
        t = tk.Text(self, height=height, bg=BG, fg=TEXT, font=self.f, bd=0, highlightthickness=0, wrap="none",
                    cursor="arrow", selectbackground=ACCENT_HOVER, insertwidth=0, padx=0, pady=0,
                    spacing1=int(2 * self.k))
        for tag, color in (("muted", MUTED), ("cyan", CYAN), ("accent", ACCENT), ("green", GREEN),
                           ("red", RED), ("amber", AMBER), ("text", TEXT)):
            t.tag_configure(tag, foreground=color)
        t.tag_configure("bold", font=self.fb)
        t.pack(fill="both" if expand else "x", expand=expand, padx=px)
        t.configure(state="disabled")
        return t

    @staticmethod
    def _write(t: tk.Text, parts, at: str = "end"):
        t.configure(state="normal")
        for text, *tags in parts:
            t.insert(at, text, tuple(tags))
        t.configure(state="disabled")

    def _draw_bar(self, frac: float):
        w = self.winfo_width() if self.winfo_width() > 50 else int(640 * self.k)
        n = max(10, int((w - 32 * self.k) / self.cw) - 16)
        k = int(round(n * max(0.0, min(1.0, frac))))
        self.bar_lbl.configure(text="▓" * k + "░" * (n - k))

    def log(self, msg: str, tag: str | None = None):
        msg = msg.strip()
        if not msg:
            return
        if tag is None:
            tag = ("green" if msg.startswith(("✓", "✔", "Готово")) else "red" if msg.startswith("✘")
                   else "amber" if "повтор" in msg or "Перезапуск" in msg else "accent" if self._glitched else "text")
        self.console.configure(state="normal")
        self.console.insert("end", time.strftime("%H:%M:%S "), ("muted",))
        self.console.insert("end", msg + "\n", (tag,))
        lines = int(self.console.index("end-1c").split(".")[0])
        if lines > 400:
            self.console.delete("1.0", f"{lines - 400}.0")
        self.console.configure(state="disabled")
        self.console.see("end")

    def _blink(self):
        self._cursor_on = not self._cursor_on
        self.prompt.configure(text="> █" if self._cursor_on else ">  ")
        self.after(530, self._blink)

    def _render_queue(self):
        for w in self.queue_box.winfo_children():
            w.destroy()
        if not self.tasks:
            tk.Label(self.queue_box, text="  пусто. выбери курс и недели → [ + в очередь ]  или [ всё ]",
                     font=self.f, bg=BG, fg=MUTED, anchor="w").pack(fill="x")
            return
        for i, (c, a, b) in enumerate(self.tasks):
            row = tk.Frame(self.queue_box, bg=BG)
            row.pack(fill="x")
            span = "все недели" if (a, b) == (1, ALL_WEEKS) else f"недели {a}–{b}" if a != b else f"неделя {a}"
            self._txt(row, f"  {i + 1:02d}  ", MUTED)
            self._txt(row, f"{lr.norm(c['code']):<10}", TEXT, self.fb)
            self._txt(row, span, MUTED)
            rm = Link(row, "[x]", lambda k=i: self.on_remove(k), RED, self.f)
            rm.pack(side="right")
            rm.enable(not self.engine.busy)

    def on_add(self):
        c = self._selected_course()
        try:
            a, b = sorted((int(self.from_sel.get()), int(self.to_sel.get())))
        except ValueError:
            return
        if c:
            self.tasks.append((c, a, b))
            self._render_queue()
            self.start_btn.enable(not self.engine.busy)

    def on_add_all(self):
        self.tasks = [(c, 1, ALL_WEEKS) for c in self.courses]
        self._render_queue()
        if self.tasks and not self.engine.busy:
            self.start_btn.enable(True)

    def on_remove(self, k):
        if not self.engine.busy and 0 <= k < len(self.tasks):
            self.tasks.pop(k)
            self._render_queue()

    def _pump(self):
        try:
            while True:
                self._handle(*self.events.get_nowait())
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def _controls(self, on: bool):
        for w in (self.course_sel, self.from_sel, self.to_sel, self.add_btn, self.all_btn, self.record_sw):
            w.enable(on)

    def _handle(self, kind, *a):
        if kind == "status":
            text = a[0][:1].lower() + a[0][1:]
            self.status_lbl.configure(text=f"● {text}", fg=a[1])
        elif kind == "log":
            self.log(a[0])
        elif kind == "fatal":
            self.status_lbl.configure(text="● ошибка", fg=RED)
            self.log(a[0], "red")
        elif kind == "courses":
            self.courses = a[0]
            names = [self._course_label(c) for c in self.courses]
            if names:
                self.course_sel.load(names)
                self.course_sel.enable(not self.engine.busy)
                self.all_btn.enable(not self.engine.busy)
                if self.tasks and not self.engine.busy:
                    self.start_btn.enable(True)
                self.on_course(names[0])
        elif kind == "weeks":
            cid, weeks = a
            self.weeks_by_course[cid] = weeks
            sel = self._selected_course()
            if sel and sel["id"] == cid:
                self._fill_week_menus(weeks)
        elif kind == "clear":
            self.list.configure(state="normal")
            self.list.delete("1.0", "end")
            self.list.configure(state="disabled")
            self.rows.clear()
        elif kind == "course_header":
            c = a[0]
            self._write(self.list, [(f"\n▓▒░ {lr.norm(c['code'])} · {c['name'].lower()}\n", "accent", "bold")])
        elif kind == "week_rows":
            self._add_week(*a)
            self._update_total()
        elif kind == "row":
            self._set_row(a[0], a[1])
            self._update_total()
        elif kind == "now":
            label, theme, vid, dur = a
            self.current = (vid, dur)
            self.progress_t, self.progress_d = 0, dur
            self.now_title.configure(text=label.lower())
            self.now_sub.configure(text=theme.lower())
            self._draw_bar(0)
            self.now_time.configure(text=f"0:00 / {lr.fmt_t(dur)}")
        elif kind == "progress":
            vid, t, d = a
            if self.current and self.current[0] == vid:
                d = d or self.current[1]
                self.progress_t, self.progress_d = t, d
                self._draw_bar(t / d if d else 0)
                self.now_time.configure(text=f"{lr.fmt_t(t)} / {lr.fmt_t(d)}")
                self._set_row(vid, "watch", f"▓ смотрится {int(100 * t / d) if d else 0}%")
                self._update_total()
        elif kind == "idle":
            self.current = None
            self.progress_t = self.progress_d = 0
            self.start_btn.set(text="[ старт ]", command=self.on_start, color=ACCENT)
            self.start_btn.enable(True)
            self._controls(True)
            self._render_queue()
            self.now_title.configure(text="ничего не смотрится")
            self.now_sub.configure(text="очередь пройдена ✧ можно добавить ещё" if not QUEUE_FILE.exists()
                                   else "очередь не закончена — [ старт ] продолжит с видео без галочки")
            self.now_time.configure(text="")
            self._draw_bar(0)

    def _fill_week_menus(self, weeks):
        open_weeks = [w for w in weeks if w.get("unlocked")]
        nums = [f"{w['weekNumber']:02d}" for w in open_weeks]
        cur = next((f"{w['weekNumber']:02d}" for w in open_weeks if w.get("current")), nums[-1] if nums else "—")
        on = bool(nums) and not self.engine.busy
        for s in (self.from_sel, self.to_sel):
            s.load(nums)
            s.enable(on)
        self.from_sel.set(nums[0] if nums else "—")
        self.to_sel.set(cur)
        self.add_btn.enable(on)
        if not self.engine.busy:
            self.start_btn.enable(bool(nums or self.tasks))

    def _add_week(self, course: dict, week: dict, rows: list[dict]):
        parts = [(f"── неделя {week['weekNumber']:02d}", "cyan", "bold"),
                 (f"  {week['theme'][:56].lower()}\n", "muted")]
        if not rows:
            parts.append(("   видео нет\n", "muted"))
        self._write(self.list, parts)
        for r in rows:
            title = r.get("title") or ""
            if not title or re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{27}", title.strip()):
                title = f"видео {r['n']}"
            title = title if len(title) <= 28 else title[:27] + "…"
            self._write(self.list, [(f"  {r['n']:02d}  ", "muted"), (f"{title:<29}", "text"),
                                    (f"{lr.fmt_t(r['dur']):>6}   ", "muted")])
            self.list.configure(state="normal")
            self.list.mark_set(f"m{r['id']}", "end-1c")
            self.list.mark_gravity(f"m{r['id']}", "left")
            self.list.insert("end", "\n")
            self.list.configure(state="disabled")
            self.rows[r["id"]] = {"dur": r["dur"], "status": r["status"]}
            self._set_row(r["id"], r["status"])

    def _set_row(self, vid, status, text: str | None = None):
        row = self.rows.get(vid)
        if not row:
            return
        row["status"] = status
        label, color = STATUS[status]
        tag = {MUTED: "muted", CYAN: "cyan", GREEN: "green", RED: "red", AMBER: "amber"}.get(color, "text")
        mark = f"m{vid}"
        t = self.list
        t.configure(state="normal")
        t.delete(mark, f"{mark} lineend")
        t.insert(mark, text or label, (tag,))
        t.configure(state="disabled")

    def _update_total(self):
        left = sum(r["dur"] for r in self.rows.values() if r["status"] in TODO_STATUSES)
        if self.current:
            left += max(0, self.current[1] - self.progress_t)
        done = sum(1 for r in self.rows.values() if r["status"] in DONE_STATUSES)
        eta = time.strftime("%H:%M", time.localtime(time.time() + left * 1.08 + 15)) if left else ""
        self.total_lbl.configure(
            text=(f"{done}/{len(self.rows)} ✧ осталось {lr.fmt_t(left)}"
                  + (f" ✧ до {eta}" if eta and self.engine.busy else "")) if self.rows else "")

    @staticmethod
    def _course_label(c):
        return f"{lr.norm(c['code'])} · {c['name'].lower()}"

    def _selected_course(self):
        label = self.course_sel.get()
        return next((c for c in self.courses if self._course_label(c) == label), None)

    def on_course(self, _label):
        c = self._selected_course()
        if not c:
            return
        if c["id"] in self.weeks_by_course:
            self._fill_week_menus(self.weeks_by_course[c["id"]])
        elif not self.engine.busy:
            for w in (self.from_sel, self.to_sel, self.add_btn):
                w.enable(False)
            self.engine.submit(self.engine.load_course(c["id"]))

    def _restore_queue(self):
        q = load_queue()
        if not q or not q.get("tasks"):
            return
        self.tasks = [(t["course"], t["weeks"][0], t["weeks"][1]) for t in q["tasks"]]
        self.record_sw.put(bool(q.get("record")))
        left = sum(1 for v in q.get("videos", []) if v.get("status") not in DONE_STATUSES)
        self._render_queue()
        self.now_sub.configure(text="очередь восстановлена"
                                    + (f" · без галочки: {left}" if left else "") + " · жми [ старт ]")

    def on_start(self):
        tasks = list(self.tasks)
        if not tasks:
            self.on_add()
            tasks = list(self.tasks)
        if not tasks:
            return
        self.start_btn.set(text="[ стоп ]", command=self.on_stop, color=RED)
        self.engine.busy = True
        self._controls(False)
        self._render_queue()
        engine_tasks = [(c, list(range(a, b + 1))) for c, a, b in tasks]
        record = self.record_sw.get()
        save_queue(engine_tasks, record)
        self.engine.submit(self.engine.run_queue(engine_tasks, record=record))

    def on_stop(self):
        lr.CANCEL.set()
        self.start_btn.set(text="[ стоп… ]")
        self.start_btn.enable(False)

    def open_folder(self):
        lr.OUT_DIR.mkdir(parents=True, exist_ok=True)
        open_path(lr.OUT_DIR)

    def ask_credentials(self):
        result: dict = {}
        done = threading.Event()
        self.after(0, lambda: self._credentials_dialog(result, done))
        done.wait()
        return result.get("value")

    def _toplevel(self, title: str):
        win = tk.Toplevel(self, bg=BG)
        win.title(title)
        win.resizable(False, False)
        win.transient(self)
        set_icon(win)
        dark_titlebar(win)
        return win

    def _credentials_dialog(self, result, done):
        win = self._toplevel("вход")
        win.grab_set()
        pad = int(22 * self.k)
        tk.Label(win, text="░▒▓ вход kbtu ▓▒░", font=self.ft, bg=BG, fg=ACCENT).pack(padx=pad, pady=(pad, 10))
        entries = []
        for caption, show in (("логин ", ""), ("пароль", "•")):
            row = tk.Frame(win, bg=BG)
            row.pack(fill="x", padx=pad, pady=2)
            tk.Label(row, text=f"> {caption} ", font=self.f, bg=BG, fg=MUTED).pack(side="left")
            e = tk.Entry(row, show=show, font=self.f, bg=CARD_2, fg=TEXT, insertbackground=ACCENT, relief="flat",
                         highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT, width=24)
            e.pack(side="left", ipady=int(3 * self.k))
            entries.append(e)
        u, p = entries
        tk.Label(win, text="хранится только на этом компьютере", font=self.fs, bg=BG, fg=MUTED).pack(pady=(6, 0))

        def finish(ok):
            if ok and u.get().strip() and p.get():
                result["value"] = (u.get().strip(), p.get())
            win.destroy()
            done.set()

        Link(win, "[ войти ]", lambda: finish(True), ACCENT, self.fb).pack(pady=(10, pad))
        win.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        p.bind("<Return>", lambda _e: finish(True))
        u.focus_set()

    def _on_key(self, e):
        if isinstance(e.widget, tk.Entry):
            return
        key = {"Cyrillic_i": "b", "Cyrillic_I": "b", "Cyrillic_ef": "a", "Cyrillic_EF": "a"}.get(e.keysym, e.keysym)
        self._keys = (self._keys + [key if len(key) > 1 else key.lower()])[-len(KONAMI):]
        if self._keys == KONAMI:
            self._keys = []
            self._glitch_mode()

    def _glitch_mode(self, frame: int = 0):
        if frame < 14:
            self.title_lbl.configure(text=glitch(TITLE, 0.7), fg=random.choice(NEON))
            self.after(70, self._glitch_mode, frame + 1)
            return
        self._glitched = not self._glitched
        if not self._glitched:
            self.player.stop()
            self.title_lbl.configure(text=TITLE, fg=ACCENT)
            self.bar_lbl.configure(fg=CYAN)
            self.log("♪ ░ тишина", "muted")
            return
        self.title_lbl.configure(text=glitch(TITLE, 0.3), fg=GREEN)
        self.bar_lbl.configure(fg=ACCENT)
        how = self.player.play()
        self.log({"file": "♪ now playing: KUDOKUSHI — bedroom  ░▒▓",
                  "browser": "♪ KUDOKUSHI — bedroom → браузер · кинь bedroom.mp3 рядом с программой",
                  "error": "♪ bedroom не включился ░"}[how], "accent")

    def _ambient(self, frames: int = 0):
        if frames:
            self.title_lbl.configure(text=glitch(TITLE, 0.5), fg=random.choice(NEON))
            self.after(60, self._ambient, frames - 1)
            return
        self.title_lbl.configure(text=glitch(TITLE, 0.3) if self._glitched else TITLE,
                                 fg=GREEN if self._glitched else ACCENT)
        self.after(random.randint(4000, 11000), self._ambient, random.randint(2, 4))

    def _on_title_click(self, _e=None):
        now = time.monotonic()
        self._clicks = [t for t in self._clicks if now - t < 3] + [now]
        if len(self._clicks) < 7:
            return
        self._clicks = []
        win = self._toplevel(glitch("about", 0.6))
        lbl = tk.Label(win, text=ABOUT, font=self.f, bg=BG, fg=NEON[0], justify="left")
        lbl.pack(padx=int(24 * self.k), pady=int(18 * self.k))

        def flicker():
            if not win.winfo_exists():
                return
            lbl.configure(fg=random.choice(NEON))
            win.after(random.choice((90, 160, 600, 1200)), flicker)
        flicker()

    def _night_check(self):
        stamp = time.strftime("%Y-%m-%d %H:%M")
        if stamp.endswith("03:33") and self._night_seen != stamp:
            self._night_seen = stamp
            self.log(glitch("03:33 ░ спи. лекции смотрят себя сами ░", 0.15), "cyan")
        self.after(20000, self._night_check)

    def on_close(self):
        lr.CANCEL.set()
        self.player.stop()
        self.status_lbl.configure(text="● закрываю…", fg=MUTED)
        self.update()
        try:
            self.engine.submit(self.engine.shutdown()).result(timeout=10)
        except Exception:
            pass
        self.destroy()


if __name__ == "__main__":
    if sys.stdout is None or getattr(sys, "frozen", False):
        sys.stdout = sys.stderr = open(lr.ROOT / "gui.log", "a", encoding="utf-8", buffering=1)
    App().mainloop()
