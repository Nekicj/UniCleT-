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

import customtkinter as ctk
from playwright.async_api import async_playwright

import watcher as lr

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
FONT = "Consolas" if sys.platform == "win32" else "Menlo" if sys.platform == "darwin" else "DejaVu Sans Mono"
TITLE = "░▒▓ uninet auto watcher ▓▒░"

STATUS = {
    "queued": ("░ в очереди", MUTED),
    "watch": ("▓ смотрится", CYAN),
    "site": ("✧ засчитано", GREEN),
    "error": ("✕ не засчитано", RED),
    "retry": ("↻ повтор позже", AMBER),
    "stopped": ("‖ остановлено", AMBER),
}
TODO_STATUSES = ("queued", "retry")

GIVE_UP = 5
BROWSER_MAX_AGE = 45 * 60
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
    marks = "̴̵̶̷̸"
    return "".join(c + random.choice(marks) if c.strip() and random.random() < amount else c for c in s)


def short(e: BaseException) -> str:
    return (str(e).splitlines() or [type(e).__name__])[0][:160]


def find_video(wdata: dict, vid) -> dict | None:
    return next((v for c in wdata.get("content", []) for v in (c.get("videos") or []) if v["id"] == vid), None)


def save_queue(plan) -> None:
    data = {
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "videos": [{"course": lr.norm(c["code"]), "week": w["weekNumber"], "n": r["n"], "title": r["title"],
                    "url": r.get("url"), "status": r["status"]}
                   for c, w, items in plan for _, r in items],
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


class Engine(threading.Thread):

    def __init__(self, events: queue.Queue):
        super().__init__(daemon=True)
        self.ev = events
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.args = SimpleNamespace(_login_failed=False)
        self.busy = False
        self.p = self.ctx = self.page = None
        self.store = lr.ApiStore()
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
        self.ctx = await lr.launch_browser(self.p)
        self.browser_born = time.monotonic()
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
            courses = self.store.courses.get("courses", [])
            lr.log(f"Подключено, курсов: {len(courses)}")
            self.emit("courses", courses)
            self.emit("status", "Готово", GREEN)
        except BaseException as e:
            traceback.print_exc()
            self.emit("fatal", f"Не удалось подключиться: {e}")

    async def _course_weeks(self, cid: int) -> list[dict]:
        async def load():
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

    @staticmethod
    def _status(v: dict, fails: dict) -> str:
        if v.get("completed"):
            return "site"
        n = fails.get(v["id"], 0)
        return "error" if n >= GIVE_UP else "retry" if n else "queued"

    async def run_all(self, courses: list[dict]):
        self.busy = True
        lr.CANCEL.clear()
        keep_awake(True)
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
                plan, unread = await self._scan(courses, fails, shown)
                save_queue(plan)
                todo = [r for *_, items in plan for _, r in items if r["status"] in TODO_STATUSES]
                if lr.CANCEL.is_set() or (not todo and not unread):
                    break
                lr.log(f"Круг {rnd}: без галочки {len(todo)} видео"
                       + (f", не прочитано недель: {unread}" if unread else ""))
                progress = False
                for course, w, items in plan:
                    for v, r in items:
                        if lr.CANCEL.is_set():
                            break
                        if r["status"] not in TODO_STATUSES:
                            continue
                        res = await self._watch_one(course, w, v, r, len(items))
                        if res is True:
                            progress = True
                            fails.pop(v["id"], None)
                        elif res is False:
                            fails[v["id"]] = fails.get(v["id"], 0) + 1
                            r["status"] = "error" if fails[v["id"]] >= GIVE_UP else "retry"
                            self.emit("row", v["id"], r["status"])
                    save_queue(plan)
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
                self.emit("status", f"Сайт не засчитал: {errors}", AMBER)
                lr.log(f"Не засчитано после {GIVE_UP} попыток: {errors} — нажми [ старт ] ещё раз позже")
            else:
                self.emit("status", "Всё засчитано", GREEN)
                lr.log("Готово: у всех видео стоит галочка на сайте")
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

    async def _scan(self, courses, fails, shown):
        plan, unread = [], 0
        for course in courses:
            if lr.CANCEL.is_set():
                break
            code = lr.norm(course["code"])
            try:
                weeks = [w for w in await self._course_weeks(course["id"]) if w.get("unlocked")]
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
                              "url": v.get("url"), "status": self._status(v, fails)})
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

    async def _watch_one(self, course, w, v, r, total):
        if time.monotonic() - self.browser_born > BROWSER_MAX_AGE:
            await self._safe_restart("плановый, чтобы сессия сайта не протухла")
        try:
            fresh = find_video(await self._week(course, w), v["id"]) or v
        except lr.Cancelled:
            return None
        except Exception as e:
            lr.log(f"✘ неделя {w['weekNumber']} не открылась: {short(e)}")
            return False
        if fresh.get("completed"):
            r["status"] = "site"
            self.emit("row", v["id"], "site")
            return True

        self.emit("row", v["id"], "watch")
        self.emit("now", f"{lr.norm(course['code'])} · неделя {w['weekNumber']} · видео {r['n']} из {total}",
                  w["theme"], v["id"], r["dur"])
        self.emit("status", "Смотрю", ACCENT)
        try:
            await lr.process_video(self.page, self.store, self.args, course, w, fresh)
        except lr.Cancelled:
            self.emit("row", v["id"], "stopped")
            return None
        except Exception as e:
            lr.log(f"✘ {short(e)}")
            await self._safe_restart("после сбоя")
            return False

        try:
            after = find_video(await self._week(course, w, waits=(10, 60)), v["id"]) or {}
        except lr.Cancelled:
            return None
        except Exception:
            after = {}
        if after.get("completed"):
            lr.log("   ✓ сайт засчитал")
            r["status"] = "site"
            self.emit("row", v["id"], "site")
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


def set_icon(win) -> None:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    ico = os.path.join(base, "icon.ico")
    if sys.platform == "win32" and os.path.exists(ico):
        win.after(250, lambda: win.iconbitmap(ico))


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        self.title("uninet auto watcher")
        self.geometry("560x680")
        self.minsize(480, 520)
        self.configure(fg_color=BG)
        set_icon(self)

        self.events: queue.Queue = queue.Queue()
        self.engine = Engine(self.events)
        self.engine.start()
        self.engine.ready.wait()

        self.courses: list[dict] = []
        self.rows: dict[int, dict] = {}
        self.current: tuple | None = None
        self.progress_t = 0.0

        lr.LOG_HOOK = lambda m: self.events.put(("log", m))
        lr.PROGRESS_HOOK = lambda vid, t, d: self.events.put(("progress", vid, t, d))
        lr.CREDENTIALS_PROVIDER = self.ask_credentials

        self._keys: list[str] = []
        self._clicks: list[float] = []
        self._glitched = False
        self._night_seen = ""
        self.player = Bedroom()

        self._build()
        self._restore_hint()
        self.bind("<KeyPress>", self._on_key)
        self.after(20000, self._night_check)
        self.after(3000, self._ambient)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._pump)
        self.engine.submit(self.engine.connect())

    def _button(self, parent, text, cmd, primary=False, **kw):
        base = dict(text=text, command=cmd, height=30, corner_radius=4, border_width=1,
                    font=self.f_bold if primary else self.f_body, fg_color="transparent",
                    border_color=ACCENT if primary else LINE, hover_color=ACCENT_HOVER,
                    text_color=ACCENT if primary else TEXT, text_color_disabled=MUTED)
        base.update(kw)
        return ctk.CTkButton(parent, **base)

    def _tag(self, parent, text):
        return ctk.CTkLabel(parent, text=f"[ {text} ]", font=self.f_small, text_color=CYAN, anchor="w")

    def _build(self):
        self.f_small = ctk.CTkFont(FONT, 11)
        self.f_body = ctk.CTkFont(FONT, 12)
        self.f_bold = ctk.CTkFont(FONT, 12, "bold")

        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(fill="x", padx=20, pady=(14, 8))
        brand = ctk.CTkFrame(head, fg_color="transparent")
        brand.pack(side="left")
        self.title_lbl = ctk.CTkLabel(brand, text=TITLE, font=ctk.CTkFont(FONT, 17, "bold"), text_color=ACCENT,
                                      anchor="w")
        self.title_lbl.pack(anchor="w")
        self.title_lbl.bind("<Button-1>", self._on_title_click)
        ctk.CTkLabel(brand, text="   lectures watch themselves", font=self.f_small, text_color=MUTED,
                     anchor="w").pack(anchor="w")
        self.status_lbl = ctk.CTkLabel(head, text="● запуск…", font=self.f_small, text_color=MUTED)
        self.status_lbl.pack(side="right", anchor="n", pady=(4, 0))

        now = ctk.CTkFrame(self, fg_color=CARD, corner_radius=4, border_width=1, border_color=LINE)
        now.pack(fill="x", padx=18, pady=(0, 10))
        top = ctk.CTkFrame(now, fg_color="transparent")
        top.pack(fill="x", padx=12, pady=(10, 2))
        self._tag(top, "сейчас").pack(side="left")
        self.start_btn = self._button(top, "[ старт ]", self.on_start, primary=True, width=96, state="disabled")
        self.start_btn.pack(side="right")
        self.now_title = ctk.CTkLabel(now, text="ничего не смотрится", font=self.f_bold, text_color=TEXT,
                                      anchor="w")
        self.now_title.pack(fill="x", padx=12)
        self.now_sub = ctk.CTkLabel(now, text="жди вход на сайт, потом жми [ старт ]", font=self.f_small,
                                    text_color=MUTED, anchor="w")
        self.now_sub.pack(fill="x", padx=12)
        bar_row = ctk.CTkFrame(now, fg_color="transparent")
        bar_row.pack(fill="x", padx=12, pady=(6, 12))
        self.bar = ctk.CTkProgressBar(bar_row, height=4, corner_radius=0, fg_color=CARD_2, progress_color=CYAN)
        self.bar.set(0)
        self.bar.pack(side="left", fill="x", expand=True)
        self.now_time = ctk.CTkLabel(bar_row, text="", font=self.f_body, text_color=MUTED, width=96, anchor="e")
        self.now_time.pack(side="right")

        box = ctk.CTkFrame(self, fg_color=CARD, corner_radius=4, border_width=1, border_color=LINE)
        box.pack(fill="both", expand=True, padx=18)
        self._tag(box, "видео").pack(fill="x", padx=12, pady=(8, 0))
        self.list = ctk.CTkScrollableFrame(box, fg_color=CARD, corner_radius=0, scrollbar_button_color=LINE,
                                           scrollbar_button_hover_color=ACCENT)
        self.list.pack(fill="both", expand=True, padx=4, pady=(0, 6))
        ctk.CTkLabel(self.list, text="░ все курсы · все недели · всё без галочки ░", font=self.f_small,
                     text_color=MUTED).pack(pady=40)

        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.pack(fill="x", padx=20, pady=(6, 12))
        self.log_lbl = ctk.CTkLabel(foot, text="", font=self.f_small, text_color=MUTED, anchor="w")
        self.log_lbl.pack(side="left", fill="x", expand=True)
        self.total_lbl = ctk.CTkLabel(foot, text="", font=self.f_small, text_color=CYAN)
        self.total_lbl.pack(side="right")

    def _pump(self):
        try:
            while True:
                self._handle(*self.events.get_nowait())
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def _handle(self, kind, *a):
        if kind == "status":
            text = a[0][:1].lower() + a[0][1:]
            self.status_lbl.configure(text=f"● {text}", text_color=a[1])
        elif kind == "log":
            self.log_lbl.configure(text="› " + a[0].strip()[:70], text_color=ACCENT if self._glitched else MUTED)
        elif kind == "fatal":
            self.status_lbl.configure(text="● ошибка", text_color=RED)
            self.log_lbl.configure(text="› " + a[0][:70])
        elif kind == "courses":
            self.courses = a[0]
            if self.courses and not self.engine.busy:
                self.start_btn.configure(state="normal")
                if not QUEUE_FILE.exists():
                    self.now_sub.configure(text=f"курсов: {len(self.courses)} · жми [ старт ]")
        elif kind == "clear":
            for w in self.list.winfo_children():
                w.destroy()
            self.rows.clear()
        elif kind == "course_header":
            c = a[0]
            ctk.CTkLabel(self.list, text=f"▓▒░ {lr.norm(c['code'])} · {c['name'].lower()[:44]}", font=self.f_bold,
                         text_color=ACCENT, anchor="w").pack(fill="x", padx=8, pady=(12, 0))
        elif kind == "week_rows":
            self._add_week(*a)
            self._update_total()
        elif kind == "row":
            self._set_row(a[0], a[1])
            self._update_total()
        elif kind == "now":
            label, theme, vid, dur = a
            self.current = (vid, dur)
            self.progress_t = 0
            self.now_title.configure(text=label.lower())
            self.now_sub.configure(text=theme.lower()[:64])
            self.bar.set(0)
            self.now_time.configure(text=f"0:00 / {lr.fmt_t(dur)}")
        elif kind == "progress":
            vid, t, d = a
            if self.current and self.current[0] == vid:
                self.progress_t = t
                d = d or self.current[1]
                self.bar.set(min(1, t / d) if d else 0)
                self.now_time.configure(text=f"{lr.fmt_t(t)} / {lr.fmt_t(d)}")
                row = self.rows.get(vid)
                if row:
                    row["status_lbl"].configure(text=f"▓ смотрится {int(100 * t / d) if d else 0}%")
                self._update_total()
        elif kind == "idle":
            self.current = None
            self.start_btn.configure(text="[ старт ]", border_color=ACCENT, text_color=ACCENT, state="normal",
                                     command=self.on_start)
            self.now_title.configure(text="ничего не смотрится")
            self.now_sub.configure(text="всё пройдено ✧" if not QUEUE_FILE.exists()
                                   else "не всё засчитано · [ старт ] продолжит с видео без галочки")
            self.now_time.configure(text="")
            self.bar.set(0)

    def _add_week(self, course: dict, week: dict, rows: list[dict]):
        hdr = ctk.CTkFrame(self.list, fg_color="transparent")
        hdr.pack(fill="x", padx=6, pady=(10, 2))
        ctk.CTkLabel(hdr, text=f"── неделя {week['weekNumber']:02d}", font=self.f_bold, text_color=CYAN).pack(
            side="left")
        ctk.CTkLabel(hdr, text=f"  {week['theme'][:44].lower()}", font=self.f_small, text_color=MUTED).pack(
            side="left")
        if not rows:
            ctk.CTkLabel(self.list, text="   видео нет", font=self.f_small, text_color=MUTED, anchor="w").pack(fill="x")
        for r in rows:
            line = ctk.CTkFrame(self.list, fg_color=CARD_2, corner_radius=3)
            line.pack(fill="x", padx=6, pady=2)
            ctk.CTkLabel(line, text=f"{r['n']:02d}", font=self.f_body, text_color=MUTED, width=26).pack(
                side="left", padx=(8, 0))
            title = r.get("title") or ""
            if not title or re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{27}", title.strip()):
                title = f"видео {r['n']}"
            title = title if len(title) <= 26 else title[:25] + "…"
            ctk.CTkLabel(line, text=title, font=self.f_body, text_color=TEXT).pack(side="left", padx=6)
            ctk.CTkLabel(line, text=lr.fmt_t(r["dur"]), font=self.f_body, text_color=MUTED).pack(side="left", padx=6)
            st = ctk.CTkLabel(line, text="", font=self.f_small, width=130, anchor="e")
            st.pack(side="right", padx=10, pady=4)
            self.rows[r["id"]] = {"status_lbl": st, "dur": r["dur"], "status": r["status"]}
            self._set_row(r["id"], r["status"])

    def _set_row(self, vid, status):
        row = self.rows.get(vid)
        if not row:
            return
        row["status"] = status
        text, color = STATUS[status]
        row["status_lbl"].configure(text=text, text_color=color)

    def _update_total(self):
        left = sum(r["dur"] for r in self.rows.values() if r["status"] in TODO_STATUSES)
        if self.current:
            left += max(0, self.current[1] - self.progress_t)
        done = sum(1 for r in self.rows.values() if r["status"] == "site")
        eta = time.strftime("%H:%M", time.localtime(time.time() + left * 1.08 + 15)) if left else ""
        self.total_lbl.configure(
            text=(f"{done}/{len(self.rows)} ✧ осталось {lr.fmt_t(left)}"
                  + (f" ✧ до {eta}" if eta and self.engine.busy else "")) if self.rows else "")

    def _restore_hint(self):
        q = load_queue()
        if not q:
            return
        left = sum(1 for v in q.get("videos", []) if v.get("status") != "site")
        self.now_sub.configure(text="прошлый раз не досмотрено" + (f" · без галочки: {left}" if left else "")
                                    + " · жми [ старт ]")

    def on_start(self):
        if not self.courses:
            return
        self.start_btn.configure(text="[ стоп ]", border_color=RED, text_color=RED, command=self.on_stop)
        self.engine.busy = True
        self.engine.submit(self.engine.run_all(list(self.courses)))

    def on_stop(self):
        lr.CANCEL.set()
        self.start_btn.configure(text="[ стоп… ]", state="disabled")

    def ask_credentials(self):
        result: dict = {}
        done = threading.Event()
        self.after(0, lambda: self._credentials_dialog(result, done))
        done.wait()
        return result.get("value")

    def _credentials_dialog(self, result, done):
        win = ctk.CTkToplevel(self)
        win.title("вход")
        win.geometry("330x240")
        win.configure(fg_color=BG)
        win.transient(self)
        win.grab_set()
        ctk.CTkLabel(win, text="░▒▓ вход kbtu ▓▒░", font=ctk.CTkFont(FONT, 15, "bold"), text_color=ACCENT).pack(
            pady=(18, 10))
        entry = dict(width=260, height=32, fg_color=CARD_2, border_width=1, border_color=LINE, corner_radius=4,
                     font=self.f_body, text_color=TEXT)
        u = ctk.CTkEntry(win, placeholder_text="логин", **entry)
        u.pack(pady=4)
        p = ctk.CTkEntry(win, placeholder_text="пароль", show="•", **entry)
        p.pack(pady=4)
        ctk.CTkLabel(win, text="сохранится только на этом компьютере", font=self.f_small,
                     text_color=MUTED).pack()

        def finish(ok):
            if ok and u.get().strip() and p.get():
                result["value"] = (u.get().strip(), p.get())
            win.destroy()
            done.set()

        self._button(win, "[ войти ]", lambda: finish(True), primary=True, width=260).pack(pady=10)
        win.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        p.bind("<Return>", lambda _e: finish(True))
        u.focus_set()

    def _on_key(self, e):
        key = {"Cyrillic_i": "b", "Cyrillic_I": "b", "Cyrillic_ef": "a", "Cyrillic_EF": "a"}.get(e.keysym, e.keysym)
        self._keys = (self._keys + [key if len(key) > 1 else key.lower()])[-len(KONAMI):]
        if self._keys == KONAMI:
            self._keys = []
            self._glitch_mode()

    def _glitch_mode(self, frame: int = 0):
        if frame < 14:
            self.title_lbl.configure(text=glitch(TITLE, 0.7), text_color=random.choice(NEON))
            self.after(70, self._glitch_mode, frame + 1)
            return
        self._glitched = not self._glitched
        if not self._glitched:
            self.player.stop()
            self.title_lbl.configure(text=TITLE, text_color=ACCENT)
            self.bar.configure(progress_color=CYAN)
            self.log_lbl.configure(text="", text_color=MUTED)
            return
        self.title_lbl.configure(text=glitch(TITLE, 0.3), text_color=GREEN)
        self.bar.configure(progress_color=ACCENT)
        how = self.player.play()
        msg = {"file": "♪ now playing: KUDOKUSHI — bedroom  ░▒▓",
               "browser": "♪ KUDOKUSHI — bedroom → браузер · кинь bedroom.mp3 рядом",
               "error": "♪ bedroom не включился ░"}[how]
        self.log_lbl.configure(text=msg, text_color=ACCENT)

    def _ambient(self, frames: int = 0):
        if frames:
            self.title_lbl.configure(text=glitch(TITLE, 0.5), text_color=random.choice(NEON))
            self.after(60, self._ambient, frames - 1)
            return
        self.title_lbl.configure(text=glitch(TITLE, 0.3) if self._glitched else TITLE,
                                 text_color=GREEN if self._glitched else ACCENT)
        self.after(random.randint(4000, 11000), self._ambient, random.randint(2, 4))

    def _on_title_click(self, _e=None):
        now = time.monotonic()
        self._clicks = [t for t in self._clicks if now - t < 3] + [now]
        if len(self._clicks) < 7:
            return
        self._clicks = []
        win = ctk.CTkToplevel(self)
        win.title(glitch("about", 0.6))
        win.configure(fg_color=BG)
        win.resizable(False, False)
        win.transient(self)
        lbl = ctk.CTkLabel(win, text=ABOUT, font=ctk.CTkFont(FONT, 13), text_color=NEON[0], justify="left")
        lbl.pack(padx=24, pady=18)

        def flicker():
            if not win.winfo_exists():
                return
            lbl.configure(text_color=random.choice(NEON))
            win.after(random.choice((90, 160, 600, 1200)), flicker)
        flicker()

    def _night_check(self):
        stamp = time.strftime("%Y-%m-%d %H:%M")
        if stamp.endswith("03:33") and self._night_seen != stamp:
            self._night_seen = stamp
            self.log_lbl.configure(text=glitch("03:33 ░ спи. лекции смотрят себя сами ░", 0.15), text_color=CYAN)
        self.after(20000, self._night_check)

    def on_close(self):
        lr.CANCEL.set()
        self.player.stop()
        self.status_lbl.configure(text="● закрываю…", text_color=MUTED)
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
