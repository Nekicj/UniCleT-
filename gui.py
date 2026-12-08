from __future__ import annotations

import asyncio
import ctypes
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from types import SimpleNamespace

import tkinter as tk

import customtkinter as ctk
from playwright.async_api import async_playwright

import watcher as lr

BG = "#12131f"
CARD = "#1a1c2e"
CARD_2 = "#222540"
TEXT = "#e8e9f3"
MUTED = "#8a8fb0"
ACCENT = "#7c83ff"
ACCENT_HOVER = "#6970f0"
GREEN = "#3ecf8e"
RED = "#ff6b6b"
AMBER = "#e0b050"
UI = "Segoe UI" if sys.platform == "win32" else "Helvetica Neue" if sys.platform == "darwin" else "DejaVu Sans"
UI_BOLD = "Segoe UI Semibold" if sys.platform == "win32" else UI
MONO = "Consolas" if sys.platform == "win32" else "Menlo" if sys.platform == "darwin" else "DejaVu Sans Mono"
TITLE = "Лекции"

STATUS = {
    "queued": ("в очереди", MUTED),
    "watch": ("смотрится", ACCENT),
    "site": ("✓ засчитано", GREEN),
    "error": ("не засчитано", RED),
    "retry": ("повтор позже", AMBER),
    "stopped": ("остановлено", AMBER),
}
TODO_STATUSES = ("queued", "retry")

GIVE_UP = 5
BROWSER_MAX_AGE = 45 * 60
QUEUE_FILE = lr.ROOT / "queue.json"

NEON = (ACCENT, GREEN, AMBER, "#ffffff", "#a9aeff")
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
            except (lr.Cancelled, lr.LoginCancelled):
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

    async def connect(self, fresh: bool = False):
        try:
            if fresh:
                await self._wipe_session()
            self.emit("status", "Вхожу на сайт…", MUTED)
            await self._retry("Подключение", self.ensure_browser)
            courses = self.store.courses.get("courses", [])
            lr.log(f"Подключено, курсов: {len(courses)}")
            self.emit("courses", courses)
            self.emit("status", "Готово", GREEN)
        except lr.LoginCancelled:
            lr.forget_credentials()
            await self._close_browser()
            self.emit("status", "Нужен вход", AMBER)
            self.emit("need_login")
        except BaseException as e:
            traceback.print_exc()
            self.emit("fatal", f"Не удалось подключиться: {short(e)}")

    async def _wipe_session(self):
        await self._close_browser()
        self.store = lr.ApiStore()
        for _ in range(10):
            await asyncio.to_thread(shutil.rmtree, lr.PROFILE_DIR, True)
            if not lr.PROFILE_DIR.exists():
                break
            await asyncio.sleep(1)

    async def logout(self):
        self.emit("status", "Выхожу…", MUTED)
        lr.forget_credentials()
        await self._wipe_session()
        self.emit("status", "Нужен вход", AMBER)
        self.emit("need_login")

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


def shape_file():
    for ext in ("png", "webp", "gif"):
        p = lr.ROOT / f"shape.{ext}"
        if p.exists():
            return p
    return None


def set_icon(win) -> None:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    ico = os.path.join(base, "icon.ico")
    if sys.platform == "win32" and os.path.exists(ico):
        win.after(250, lambda: win.iconbitmap(ico))




ALL = "Все предметы"


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        self.title("Лекции KBTU")
        self.geometry("560x700")
        self.minsize(480, 540)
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
        self._dialog = None

        lr.LOG_HOOK = lambda m: self.events.put(("log", m))
        lr.PROGRESS_HOOK = lambda vid, t, d: self.events.put(("progress", vid, t, d))
        lr.CREDENTIALS_PROVIDER = self.ask_credentials

        self._keys: list[str] = []
        self._clicks: list[float] = []
        self._glitched = False
        self._diamond = False
        self._normal_geo = ""
        self._edge_job = None
        self._mini_job = None
        self._mini_geom = (0, 0, 0, 0)
        self._art = None
        self._drag = (0, 0)
        self._night_seen = ""
        self.player = Bedroom()

        self._build()
        self._restore_hint()
        self.bind("<KeyPress>", self._on_key)
        self.after(20000, self._night_check)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._pump)
        if lr.saved_user():
            self.account_lbl.configure(text=f"UniNet: {lr.saved_user()}")
            self.engine.submit(self.engine.connect())
        else:
            self._handle("status", "Нужен вход", AMBER)
            self._handle("need_login")
            self.after(400, self._login_prompt)

    def _button(self, parent, text, cmd, primary=False, **kw):
        base = dict(text=text, command=cmd, height=34, corner_radius=10,
                    font=self.f_bold if primary else self.f_body,
                    fg_color=ACCENT if primary else CARD_2, hover_color=ACCENT_HOVER if primary else "#2c3052",
                    text_color="#ffffff" if primary else TEXT)
        base.update(kw)
        return ctk.CTkButton(parent, **base)

    def _build(self):
        self.f_small = ctk.CTkFont(UI, 12)
        self.f_body = ctk.CTkFont(UI, 13)
        self.f_mono = ctk.CTkFont(MONO, 12)
        self.f_bold = ctk.CTkFont(UI_BOLD, 13)

        self.edge = tk.Canvas(self, bg=BG, highlightthickness=0, cursor="fleur")
        self.edge.bind("<ButtonPress-1>", self._drag_start)
        self.edge.bind("<B1-Motion>", self._drag_move)
        self.body = tk.Frame(self, bg=BG)
        self.body.pack(fill="both", expand=True)

        head = ctk.CTkFrame(self.body, fg_color="transparent")
        head.pack(fill="x", padx=20, pady=(14, 10))
        brand = ctk.CTkFrame(head, fg_color="transparent")
        brand.pack(side="left")
        self.title_lbl = ctk.CTkLabel(brand, text=TITLE, font=ctk.CTkFont(UI_BOLD, 20), text_color=TEXT, anchor="w")
        self.title_lbl.pack(anchor="w")
        self.title_lbl.bind("<Button-1>", self._on_title_click)
        acc = ctk.CTkFrame(brand, fg_color="transparent")
        acc.pack(anchor="w")
        self.account_lbl = ctk.CTkLabel(acc, text="вход не выполнен", font=self.f_small, text_color=MUTED)
        self.account_lbl.pack(side="left")
        self.logout_lbl = ctk.CTkLabel(acc, text="", font=self.f_small, text_color=ACCENT, cursor="hand2")
        self.logout_lbl.pack(side="left", padx=(8, 0))
        self.logout_lbl.bind("<Button-1>", lambda _e: self.on_logout())
        self.status_lbl = ctk.CTkLabel(head, text="●  Запуск…", font=self.f_small, text_color=MUTED)
        self.status_lbl.pack(side="right", anchor="n", pady=(4, 0))

        pick = ctk.CTkFrame(self.body, fg_color=CARD, corner_radius=14)
        pick.pack(fill="x", padx=20)
        row = ctk.CTkFrame(pick, fg_color="transparent")
        row.pack(fill="x", padx=14, pady=14)
        self.course_menu = ctk.CTkOptionMenu(
            row, values=["загрузка…"], font=self.f_body, dropdown_font=self.f_body, fg_color=CARD_2,
            button_color=CARD_2, button_hover_color=ACCENT, text_color=TEXT, dropdown_fg_color=CARD_2,
            dropdown_hover_color=ACCENT, corner_radius=10, height=34, state="disabled", dynamic_resizing=False)
        self.course_menu.pack(side="left", fill="x", expand=True)
        self.start_btn = self._button(row, "Старт", self.on_start, primary=True, width=104, state="disabled")
        self.start_btn.pack(side="right", padx=(10, 0))

        now = ctk.CTkFrame(self.body, fg_color=CARD, corner_radius=14)
        now.pack(fill="x", padx=20, pady=12)
        self.now_title = ctk.CTkLabel(now, text="Ничего не смотрится", font=self.f_body, text_color=TEXT, anchor="w")
        self.now_title.pack(fill="x", padx=14, pady=(12, 0))
        self.now_sub = ctk.CTkLabel(now, text="Подключаюсь к сайту…", font=self.f_small, text_color=MUTED,
                                    anchor="w")
        self.now_sub.pack(fill="x", padx=14)
        bar_row = ctk.CTkFrame(now, fg_color="transparent")
        bar_row.pack(fill="x", padx=14, pady=(8, 12))
        self.bar = ctk.CTkProgressBar(bar_row, height=6, corner_radius=3, fg_color=CARD_2, progress_color=ACCENT)
        self.bar.set(0)
        self.bar.pack(side="left", fill="x", expand=True)
        self.now_time = ctk.CTkLabel(bar_row, text="", font=self.f_mono, text_color=MUTED, width=96, anchor="e")
        self.now_time.pack(side="right")

        self.list = ctk.CTkScrollableFrame(self.body, fg_color=CARD, corner_radius=14,
                                           scrollbar_button_color=CARD_2, scrollbar_button_hover_color=ACCENT)
        self.list.pack(fill="both", expand=True, padx=20)
        ctk.CTkLabel(self.list, text="Выберите предмет или «Все предметы» и нажмите «Старт».\n"
                                     "Смотрятся только видео, где на сайте нет галочки.",
                     font=self.f_small, text_color=MUTED, justify="center").pack(pady=40)

        foot = ctk.CTkFrame(self.body, fg_color="transparent")
        foot.pack(side="bottom", fill="x", padx=22, pady=(8, 14), after=now)
        self.log_lbl = ctk.CTkLabel(foot, text="", font=self.f_small, text_color=MUTED, anchor="w")
        self.log_lbl.pack(side="left", fill="x", expand=True)
        self.total_lbl = ctk.CTkLabel(foot, text="", font=self.f_small, text_color=MUTED)
        self.total_lbl.pack(side="right")

    @staticmethod
    def _course_label(c):
        name = c["name"] if len(c["name"]) < 40 else c["name"][:38] + "…"
        return f"{lr.norm(c['code'])}  ·  {name}"

    def _selected_courses(self) -> list[dict]:
        label = self.course_menu.get()
        if label == ALL:
            return list(self.courses)
        return [c for c in self.courses if self._course_label(c) == label]

    def _set_idle_controls(self):
        logged = bool(self.courses)
        self.course_menu.configure(state="normal" if logged else "disabled")
        self.logout_lbl.configure(text="Выйти" if lr.saved_user() else "")
        if logged:
            self.start_btn.configure(text="Старт", fg_color=ACCENT, hover_color=ACCENT_HOVER, state="normal",
                                     command=self.on_start)

    def _pump(self):
        try:
            while True:
                self._handle(*self.events.get_nowait())
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def _handle(self, kind, *a):
        if kind == "status":
            self.status_lbl.configure(text=f"●  {a[0]}", text_color=a[1])
        elif kind == "log":
            self.log_lbl.configure(text=a[0].strip()[:72])
        elif kind == "fatal":
            self.status_lbl.configure(text="●  Ошибка", text_color=RED)
            self.log_lbl.configure(text=a[0][:72])
            self.start_btn.configure(text="Повторить", fg_color=ACCENT, hover_color=ACCENT_HOVER, state="normal",
                                     command=self._reconnect)
        elif kind == "need_login":
            self.courses = []
            self.course_menu.configure(values=["—"], state="disabled")
            self.course_menu.set("—")
            self.account_lbl.configure(text="вход не выполнен")
            self.logout_lbl.configure(text="")
            self.now_sub.configure(text="Войдите под своим логином и паролем UniNet")
            self.start_btn.configure(text="Войти", fg_color=ACCENT, hover_color=ACCENT_HOVER, state="normal",
                                     command=self._login_prompt)
        elif kind == "courses":
            self.courses = a[0]
            user = lr.saved_user()
            self.account_lbl.configure(text=f"UniNet: {user}" if user else "вход выполнен")
            values = [ALL] + [self._course_label(c) for c in self.courses]
            self.course_menu.configure(values=values)
            if self.course_menu.get() not in values:
                self.course_menu.set(ALL)
            if not self.engine.busy:
                self._set_idle_controls()
                if not QUEUE_FILE.exists():
                    self.now_sub.configure(text=f"Предметов: {len(self.courses)} — выберите и нажмите «Старт»")
        elif kind == "clear":
            for w in self.list.winfo_children():
                w.destroy()
            self.rows.clear()
        elif kind == "course_header":
            c = a[0]
            ctk.CTkLabel(self.list, text=f"{lr.norm(c['code'])}  ·  {c['name'][:48]}", font=self.f_bold,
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
            self.now_title.configure(text=label)
            self.now_sub.configure(text=theme[:60])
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
                    row["status_lbl"].configure(text=f"смотрится  {int(100 * t / d) if d else 0}%")
                self._update_total()
        elif kind == "idle":
            self.current = None
            self._set_idle_controls()
            self.now_title.configure(text="Ничего не смотрится")
            self.now_sub.configure(text="Всё засчитано." if not QUEUE_FILE.exists()
                                   else "Не всё засчитано — «Старт» продолжит с видео без галочки.")
            self.now_time.configure(text="")
            self.bar.set(0)

    def _add_week(self, course: dict, week: dict, rows: list[dict]):
        hdr = ctk.CTkFrame(self.list, fg_color="transparent")
        hdr.pack(fill="x", padx=6, pady=(8, 2))
        ctk.CTkLabel(hdr, text=f"Неделя {week['weekNumber']}", font=self.f_bold, text_color=TEXT).pack(side="left")
        ctk.CTkLabel(hdr, text=f"  {week['theme'][:50]}", font=self.f_small, text_color=MUTED).pack(side="left")
        if not rows:
            ctk.CTkLabel(self.list, text="   видео нет", font=self.f_small, text_color=MUTED, anchor="w").pack(fill="x")
        for r in rows:
            line = ctk.CTkFrame(self.list, fg_color=CARD_2, corner_radius=8)
            line.pack(fill="x", padx=6, pady=2)
            ctk.CTkLabel(line, text=f"{r['n']:>2}", font=self.f_mono, text_color=MUTED, width=28).pack(
                side="left", padx=(8, 0))
            title = r.get("title") or ""
            if not title or re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{27}", title.strip()):
                title = f"Видео {r['n']}"
            title = title if len(title) <= 28 else title[:27] + "…"
            ctk.CTkLabel(line, text=title, font=self.f_body, text_color=TEXT).pack(side="left", padx=6)
            ctk.CTkLabel(line, text=lr.fmt_t(r["dur"]), font=self.f_mono, text_color=MUTED).pack(side="left", padx=6)
            st = ctk.CTkLabel(line, text="", font=self.f_small, width=120, anchor="e")
            st.pack(side="right", padx=10, pady=5)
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
            text=(f"готово {done}/{len(self.rows)}  ·  осталось {lr.fmt_t(left)}"
                  + (f"  ·  ≈ до {eta}" if eta and self.engine.busy else "")) if self.rows else "")

    def _restore_hint(self):
        q = load_queue()
        if not q:
            return
        left = sum(1 for v in q.get("videos", []) if v.get("status") != "site")
        self.now_sub.configure(text="Прошлый раз не досмотрено" + (f" (без галочки: {left})" if left else "")
                                    + " — нажмите «Старт»")

    def on_start(self):
        courses = self._selected_courses()
        if not courses or self.engine.busy:
            return
        self.start_btn.configure(text="Стоп", fg_color="#3a3d5c", hover_color=RED, command=self.on_stop)
        self.course_menu.configure(state="disabled")
        self.logout_lbl.configure(text="")
        self.engine.busy = True
        self.engine.submit(self.engine.run_all(courses))

    def on_stop(self):
        lr.CANCEL.set()
        self.start_btn.configure(text="Стоп…", state="disabled")

    def on_logout(self):
        if self.engine.busy or not self.logout_lbl.cget("text"):
            return
        self.logout_lbl.configure(text="")
        self.start_btn.configure(state="disabled")
        self.course_menu.configure(state="disabled")
        self.engine.submit(self.engine.logout())

    def _reconnect(self):
        if not lr.saved_user():
            self._login_prompt()
            return
        self.start_btn.configure(state="disabled")
        self.engine.submit(self.engine.connect())

    def _login_prompt(self):
        if self._dialog is not None:
            return

        def done(value):
            if not value:
                return
            lr._kr_set(*value)
            self.account_lbl.configure(text=f"UniNet: {value[0]}")
            self.start_btn.configure(state="disabled")
            self.now_sub.configure(text="Вхожу на сайт…")
            self.engine.submit(self.engine.connect(fresh=True))

        self._credentials_dialog(done)

    def ask_credentials(self, reset: bool = False):
        result: dict = {}
        ready = threading.Event()

        def done(value):
            result["value"] = value
            ready.set()

        self.after(0, lambda: self._credentials_dialog(done, "Неверный логин или пароль" if reset else ""))
        ready.wait()
        return result.get("value")

    def _credentials_dialog(self, on_done, error: str = ""):
        win = ctk.CTkToplevel(self)
        win.title("Вход в UniNet")
        win.geometry("340x320")
        win.resizable(False, False)
        win.configure(fg_color=BG)
        win.transient(self)
        win.after(150, win.grab_set)
        ctk.CTkLabel(win, text="Вход в UniNet", font=ctk.CTkFont(UI_BOLD, 17), text_color=TEXT).pack(pady=(18, 0))
        ctk.CTkLabel(win, text="логин и пароль от uninet.kbtu.kz", font=self.f_small, text_color=MUTED).pack(
            pady=(0, 10))
        u = ctk.CTkEntry(win, placeholder_text="Логин", width=270, height=34, fg_color=CARD_2, border_width=0,
                         font=self.f_body)
        u.pack(pady=4)
        p = ctk.CTkEntry(win, placeholder_text="Пароль", show="•", width=270, height=34, fg_color=CARD_2,
                         border_width=0, font=self.f_body)
        p.pack(pady=4)
        last = lr._kr_get("__username__") or (lr._SESSION_CREDS or ("",))[0]
        if last:
            u.insert(0, last)
        err = ctk.CTkLabel(win, text=error, font=self.f_small, text_color=RED)
        err.pack()
        ctk.CTkLabel(win, text="Пароль хранится только на этом компьютере\n"
                               "и вводится только на сайте KBTU (key.kbtu.kz)",
                     font=self.f_small, text_color=MUTED, justify="center").pack()

        def finish(ok):
            value = (u.get().strip(), p.get()) if ok else None
            if ok and not (value[0] and value[1]):
                err.configure(text="Введите логин и пароль")
                return
            self._dialog = None
            win.destroy()
            on_done(value)

        self._dialog = lambda: finish(False)
        self._button(win, "Войти", lambda: finish(True), primary=True, width=270).pack(pady=(10, 0))
        win.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        u.bind("<Return>", lambda _e: p.focus_set())
        p.bind("<Return>", lambda _e: finish(True))
        win.after(200, (p if last else u).focus_set)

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
        self.title_lbl.configure(text=TITLE, text_color=ACCENT if self._glitched else TEXT)
        self._set_shape(self._glitched)
        if not self._glitched:
            self.player.stop()
            self.log_lbl.configure(text="")
            return
        how = self.player.play()
        self.log_lbl.configure(text={"file": "♪ KUDOKUSHI — bedroom",
                                     "browser": "♪ KUDOKUSHI — bedroom → браузер · положите bedroom.mp3 рядом",
                                     "error": "♪ bedroom не включился"}[how])

    def _work_area(self):
        area = (ctypes.c_long * 4)(0, 0, self.winfo_screenwidth(), self.winfo_screenheight())
        ctypes.windll.user32.SystemParametersInfoW(0x30, 0, area, 0)
        return tuple(area)

    def _place_shape(self, wpx: int, hpx: int):
        left, top, right, bottom = self._work_area()
        cx = self.winfo_rootx() + self.winfo_width() // 2
        cy = self.winfo_rooty() + self.winfo_height() // 2
        x = min(max(left, cx - wpx // 2), right - wpx)
        y = min(max(top, cy - hpx // 2), bottom - hpx)
        scale = self._get_window_scaling()
        self.minsize(50, 50)
        self.overrideredirect(True)
        self.geometry(f"{round(wpx / scale)}x{round(hpx / scale)}+{x}+{y}")
        self.body.pack_forget()
        self.edge.delete("all")
        self.edge.place(x=0, y=0, relwidth=1, relheight=1)

    def _set_shape(self, on: bool):
        if sys.platform != "win32" or on == self._diamond:
            return
        self._diamond = on
        if not on:
            for job in (self._edge_job, self._mini_job):
                if job:
                    self.after_cancel(job)
            self._edge_job = self._mini_job = None
            ctypes.windll.user32.SetWindowRgn(ctypes.windll.user32.GetParent(self.winfo_id()), None, True)
            self.overrideredirect(False)
            self.edge.place_forget()
            self.edge.delete("all")
            self._art = None
            self.body.place_forget()
            self.body.pack(fill="both", expand=True)
            self.minsize(480, 540)
            self.geometry(self._normal_geo)
            return
        self._normal_geo = self.geometry()
        art = shape_file()
        if art:
            try:
                self._enter_art(art)
                return
            except Exception:
                traceback.print_exc()
        self._enter_diamond()

    def _enter_diamond(self):
        scale = self._get_window_scaling()
        left, top, right, bottom = self._work_area()
        side = int(min(940 * scale, bottom - top - 20 * scale, right - left - 20 * scale))
        self._place_shape(side, side)
        h = int(side * 0.53)
        self.body.place(relx=0.5, rely=0.5, anchor="center", width=side - h - int(8 * scale), height=h)
        self.body.lift()
        self.update()
        w, h = self.winfo_width(), self.winfo_height()
        self._apply_region([(w // 2, 0), (w, h // 2), (w // 2, h), (0, h // 2)])
        c = self.edge
        for inset, tag in ((3, "edge"), (14, "inner")):
            c.create_polygon(w // 2, inset, w - inset, h // 2, w // 2, h - inset, inset, h // 2,
                             fill="", outline=ACCENT if tag == "edge" else CARD_2, width=3 if tag == "edge" else 1,
                             tags=tag)
        top = (h - self.body.winfo_height()) // 2
        self._corner_buttons(w // 2, int(top * 0.72), 18)
        self._pulse_edge()

    def _apply_region(self, points=None, rects=None):
        user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
        if points:
            arr = (ctypes.c_long * (len(points) * 2))(*[v for p in points for v in p])
            rgn = gdi32.CreatePolygonRgn(arr, len(points), 1)
        else:
            n = len(rects)
            right = max(r[2] for r in rects)
            bottom = max(r[3] for r in rects)
            head = (ctypes.c_ulong * 8)(32, 1, n, n * 16, 0, 0, right, bottom)
            body = (ctypes.c_long * (n * 4))(*[v for r in rects for v in r])
            blob = bytes(head) + bytes(body)
            rgn = gdi32.ExtCreateRegion(None, len(blob), blob)
            if not rgn:
                rgn = gdi32.CreateRectRgn(0, 0, 0, 0)
                for r in rects:
                    part = gdi32.CreateRectRgn(*r)
                    gdi32.CombineRgn(rgn, rgn, part, 2)
                    gdi32.DeleteObject(part)
        user32.SetWindowRgn(user32.GetParent(self.winfo_id()), rgn, True)

    def _enter_art(self, path):
        from PIL import Image, ImageDraw, ImageEnhance, ImageTk
        scale = self._get_window_scaling()
        left, top, right, bottom = self._work_area()
        img = Image.open(path).convert("RGBA")
        fit = min((bottom - top - 20 * scale) / img.height, (right - left - 20 * scale) / img.width,
                  1000 * scale / img.height)
        img = img.resize((max(1, int(img.width * fit)), max(1, int(img.height * fit))), Image.LANCZOS)
        w, h = img.size
        mask = img.getchannel("A").point(lambda a: 255 if a > 127 else 0)
        pw, ph = int(330 * scale), int(236 * scale)
        x0, y0 = self._panel_spot(mask, pw, ph)

        dark = ImageEnhance.Brightness(img.convert("RGB")).enhance(0.62)
        shade = Image.new("L", img.size, 0)
        ImageDraw.Draw(shade).rounded_rectangle((x0, y0, x0 + pw, y0 + ph), radius=int(14 * scale), fill=165)
        dark = Image.composite(Image.new("RGB", img.size, BG), dark, shade)
        bg = Image.new("RGB", img.size, BG)
        bg.paste(dark, mask=mask)

        self._place_shape(w, h)
        self.update()
        rows = mask.tobytes()
        rects = [(m.start(), y, m.end(), y + 1) for y in range(h)
                 for m in re.finditer(rb"\xff+", rows[y * w:(y + 1) * w])]
        self._apply_region(rects=rects)
        self._art = ImageTk.PhotoImage(bg)
        self.edge.create_image(0, 0, image=self._art, anchor="nw")
        self._build_mini(x0, y0, pw, ph, scale)

    def _panel_spot(self, mask, pw, ph):
        step = 6
        gw, gh = mask.width // step, mask.height // step
        small = mask.resize((gw, gh), 0).tobytes()
        filled = [[0] * (gw + 1) for _ in range(gh + 1)]
        for y in range(gh):
            run = 0
            for x in range(gw):
                run += small[y * gw + x] > 127
                filled[y + 1][x + 1] = filled[y][x + 1] + run
        cw, ch = -(-pw // step), -(-ph // step)
        best = None
        for gy in range(0, gh - ch + 1):
            for gx in range(0, gw - cw + 1):
                total = filled[gy + ch][gx + cw] - filled[gy][gx + cw] - filled[gy + ch][gx] + filled[gy][gx]
                if total == cw * ch:
                    score = (abs(gy + ch / 2 - gh / 2) // 4, -abs(gx + cw / 2 - gw / 2))
                    if best is None or score > best[0]:
                        best = (score, gx, gy)
        if not best:
            return max(0, (mask.width - pw) // 2), max(0, (mask.height - ph) // 2)
        return best[1] * step, best[2] * step

    def _build_mini(self, x0, y0, pw, ph, k):
        c = self.edge
        pad = int(16 * k)
        f = lambda size, bold=False: (UI_BOLD if bold else UI, -int(size * k))
        X0, X1, Y = x0 + pad, x0 + pw - pad, y0 + pad
        c.create_text(X0, Y, text=TITLE, anchor="nw", fill=TEXT, font=f(17, True), tags="m_title")
        self._corner_buttons(X1 - int(36 * k), Y + int(11 * k), int(16 * k), font=f(13, True))
        c.create_text(X0, Y + int(30 * k), text="", anchor="nw", font=f(11), tags="m_status")
        c.create_text(X0, Y + int(52 * k), text="", anchor="nw", fill=ACCENT, font=f(12, True),
                      tags=("btn", "m_course"))
        c.create_text(X0, Y + int(80 * k), text="", anchor="nw", fill=TEXT, font=f(12), tags="m_now")
        c.create_text(X0, Y + int(99 * k), text="", anchor="nw", fill=MUTED, font=f(11), tags="m_sub")
        by = Y + int(124 * k)
        c.create_rectangle(X0, by, X1, by + int(5 * k), fill=CARD_2, width=0)
        c.create_rectangle(X0, by, X0, by + int(5 * k), fill=ACCENT, width=0, tags="m_bar")
        c.create_text(X0, by + int(12 * k), text="", anchor="nw", fill=MUTED, font=(MONO, -int(11 * k)),
                      tags="m_time")
        c.create_text(X1, by + int(12 * k), text="", anchor="ne", fill=MUTED, font=f(11), tags="m_total")
        ty = by + int(38 * k)
        r = int(9 * k)
        pts = [X0 + r, ty, X1 - r, ty, X1, ty, X1, ty + r, X1, ty + int(34 * k) - r, X1, ty + int(34 * k),
               X1 - r, ty + int(34 * k), X0 + r, ty + int(34 * k), X0, ty + int(34 * k), X0, ty + int(34 * k) - r,
               X0, ty + r, X0, ty]
        c.create_polygon(pts, smooth=True, fill=ACCENT, outline="", tags=("btn", "m_start", "m_start_bg"))
        c.create_text((X0 + X1) // 2, ty + int(17 * k), text="", fill="#ffffff", font=f(13, True),
                      tags=("btn", "m_start", "m_start_txt"))
        c.tag_bind("m_start", "<Button-1>", lambda _e: self._mini_start())
        c.tag_bind("m_course", "<Button-1>", lambda _e: self._mini_course())
        self._mini_geom = (X0, X1, by, int(5 * k))
        self._mini_sync()

    def _mini_start(self):
        if str(self.start_btn.cget("state")) == "normal":
            self.start_btn.invoke()
            self._mini_sync(again=False)

    def _mini_course(self):
        if self.engine.busy or str(self.course_menu.cget("state")) != "normal":
            return
        values = list(self.course_menu.cget("values"))
        cur = self.course_menu.get()
        self.course_menu.set(values[(values.index(cur) + 1) % len(values)] if cur in values else values[0])
        self._mini_sync(again=False)

    def _mini_sync(self, again: bool = True):
        if not self._diamond or not self._art:
            return
        c = self.edge
        cut = lambda s, n: s if len(s) <= n else s[:n - 1] + "…"
        c.itemconfigure("m_status", text=self.status_lbl.cget("text").replace("●  ", "● "),
                        fill=self.status_lbl.cget("text_color"))
        course = self.course_menu.get()
        c.itemconfigure("m_course", text=f"‹ {cut(course, 34)} ›" if self.courses else cut(course, 34))
        c.itemconfigure("m_now", text=cut(self.now_title.cget("text"), 40))
        c.itemconfigure("m_sub", text=cut(self.now_sub.cget("text"), 46))
        x0, x1, by, bh = self._mini_geom
        c.coords("m_bar", x0, by, x0 + (x1 - x0) * float(self.bar.get()), by + bh)
        c.itemconfigure("m_time", text=self.now_time.cget("text"))
        c.itemconfigure("m_total", text=self.total_lbl.cget("text").split("  ·  ≈")[0])
        enabled = str(self.start_btn.cget("state")) == "normal"
        stop = self.start_btn.cget("text").startswith("Стоп")
        c.itemconfigure("m_start_bg", fill=(("#3a3d5c" if stop else ACCENT) if enabled else CARD_2))
        c.itemconfigure("m_start_txt", text=self.start_btn.cget("text"), fill="#ffffff" if enabled else MUTED)
        if again:
            self._mini_job = self.after(300, self._mini_sync)

    def _corner_buttons(self, x, y, gap, font=None):
        c = self.edge
        font = font or (UI_BOLD, 14)
        c.create_text(x - gap, y, text="◇", fill=MUTED, font=font, tags=("btn", "shape"))
        c.create_text(x + gap, y, text="✕", fill=MUTED, font=font, tags=("btn", "close"))
        c.tag_bind("shape", "<Button-1>", lambda _e: self._glitch_mode())
        c.tag_bind("close", "<Button-1>", lambda _e: self.on_close())
        for tag in ("shape", "close"):
            c.tag_bind(tag, "<Enter>", lambda _e, t=tag: c.itemconfigure(t, fill=TEXT))
            c.tag_bind(tag, "<Leave>", lambda _e, t=tag: c.itemconfigure(t, fill=MUTED))

    def _pulse_edge(self):
        if not self._diamond:
            return
        self.edge.itemconfigure("edge", outline=random.choice(NEON))
        self._edge_job = self.after(random.choice((180, 350, 700)), self._pulse_edge)

    def _drag_start(self, e):
        if "btn" not in self.edge.gettags("current"):
            self._drag = (e.x_root - self.winfo_x(), e.y_root - self.winfo_y())

    def _drag_move(self, e):
        if self._diamond and "btn" not in self.edge.gettags("current"):
            self.geometry(f"+{e.x_root - self._drag[0]}+{e.y_root - self._drag[1]}")

    def _on_title_click(self, _e=None):
        now = time.monotonic()
        self._clicks = [t for t in self._clicks if now - t < 3] + [now]
        if len(self._clicks) < 7:
            return
        self._clicks = []
        win = ctk.CTkToplevel(self)
        win.title("about")
        win.configure(fg_color=BG)
        win.resizable(False, False)
        win.transient(self)
        ctk.CTkLabel(win, text=ABOUT, font=ctk.CTkFont(MONO, 13), text_color=ACCENT, justify="left").pack(
            padx=24, pady=18)

    def _night_check(self):
        stamp = time.strftime("%Y-%m-%d %H:%M")
        if stamp.endswith("03:33") and self._night_seen != stamp:
            self._night_seen = stamp
            self.log_lbl.configure(text="03:33 — спи. лекции смотрят себя сами")
        self.after(20000, self._night_check)

    def on_close(self):
        lr.CANCEL.set()
        self.player.stop()
        if self._dialog is not None:
            self._dialog()
        self.status_lbl.configure(text="●  Закрываю…", text_color=MUTED)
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
