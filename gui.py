from __future__ import annotations

import asyncio
import ctypes
import json
import os
import queue
import random
import shutil
import subprocess
import sys
import threading
import time
import traceback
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
ABOUT = """
 ░▒▓█ uninet auto watcher █▓▒░

   lectures watch themselves
   while you rot in your bedroom

   ✧ no sound ✧ no window ✧ no mercy ✧

        made at 3am  ·  nekicj
"""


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


def background_file():
    for ext in ("png", "jpg", "jpeg", "webp"):
        p = lr.ROOT / f"background.{ext}"
        if p.exists():
            return p
    return None


def make_background(side: int, panel: tuple[int, int, int, int], k: float):
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter
    path = background_file()
    img = None
    if path:
        try:
            src = Image.open(path).convert("RGB")
            s = max(side / src.width, 1.35 * side / src.height)
            big = src.resize((max(1, round(src.width * s)), max(1, round(src.height * s))), Image.LANCZOS)
            if s > 1:
                big = big.filter(ImageFilter.UnsharpMask(radius=2, percent=90, threshold=2))
            ox = (side - big.width) // 2
            oy = min(0, max(side - big.height, round(0.22 * side - 0.42 * big.height)))
            img = Image.new("RGB", (side, side), BG)
            img.paste(big, (ox, oy))
            img = ImageEnhance.Brightness(img).enhance(0.5)
        except Exception:
            traceback.print_exc()
            img = None
    if img is None:
        rnd = random.Random(27674)
        img = Image.new("RGB", (side, side), BG)
        d = ImageDraw.Draw(img)
        for y in range(side):
            t = y / side
            c = (int(38 - 20 * t), int(22 - 6 * t), int(70 - 40 * t))
            d.line((0, y, side, y), fill=c if y % 3 else (10, 10, 18))
        for _ in range(14):
            y = rnd.randrange(side)
            h = rnd.randrange(2, int(10 * k) + 3)
            x = rnd.randrange(-side // 3, side)
            w = rnd.randrange(side // 6, side // 2)
            d.rectangle((x, y, x + w, y + h), fill=rnd.choice(((60, 30, 120), (24, 70, 110), (90, 30, 90))))
    shade = Image.new("L", img.size, 0)
    ImageDraw.Draw(shade).rounded_rectangle(panel, radius=int(14 * k), fill=185)
    return Image.composite(Image.new("RGB", img.size, BG), img, shade)


def set_icon(win) -> None:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    ico = os.path.join(base, "icon.ico")
    if sys.platform == "win32" and os.path.exists(ico):
        win.after(250, lambda: win.iconbitmap(ico))


class App(ctk.CTk):
    SIDE = 680

    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        self.title("Лекции KBTU")
        self.configure(fg_color=BG)
        self.resizable(False, False)
        set_icon(self)

        self.events: queue.Queue = queue.Queue()
        self.engine = Engine(self.events)
        self.engine.start()
        self.engine.ready.wait()

        self.courses: list[dict] = []
        self.pick = 0
        self.rows: dict[int, dict] = {}
        self.current: tuple | None = None
        self.progress = (0.0, 0)
        self.status = ("Запуск…", MUTED)
        self.now = ("Ничего не смотрится", "Подключаюсь к сайту…")
        self.log_text = ""
        self.mode = "wait"
        self._dialog = None
        self._clicks: list[float] = []
        self._night_seen = ""
        self._drag = (0, 0)
        self._bg = None

        lr.LOG_HOOK = lambda m: self.events.put(("log", m))
        lr.PROGRESS_HOOK = lambda vid, t, d: self.events.put(("progress", vid, t, d))
        lr.CREDENTIALS_PROVIDER = self.ask_credentials

        self._build()
        self._restore_hint()
        self.after(20000, self._night_check)
        self.after(400, self._pulse_edge)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._pump)
        if lr.saved_user():
            self.engine.submit(self.engine.connect())
        else:
            self.status = ("Нужен вход", AMBER)
            self._handle("need_login")
            self.after(500, self._login_prompt)
        self._render()

    def _build(self):
        k = self.k = self._get_window_scaling()
        side = self.side = int(self.SIDE * k)
        self.geometry(f"{self.SIDE}x{self.SIDE}")
        self.canvas = c = tk.Canvas(self, width=side, height=side, bg=BG, highlightthickness=0, cursor="fleur")
        c.pack(fill="both", expand=True)
        c.bind("<ButtonPress-1>", self._drag_start)
        c.bind("<B1-Motion>", self._drag_move)

        pw, ph = int(330 * k), int(252 * k)
        x0 = (side - pw) // 2
        y0 = side - int(172 * k) - ph
        self._bg = self._photo(make_background(side, (x0, y0, x0 + pw, y0 + ph), k))
        c.create_image(0, 0, image=self._bg, anchor="nw")
        for inset, tag in ((3, "edge"), (13, "inner")):
            c.create_polygon(side // 2, inset, side - inset, side // 2, side // 2, side - inset, inset, side // 2,
                             fill="", outline=ACCENT if tag == "edge" else CARD_2, width=3 if tag == "edge" else 1,
                             tags=tag)

        f = lambda size, bold=False: (UI_BOLD if bold else UI, -int(size * k))
        pad = int(16 * k)
        X0, X1, Y = x0 + pad, x0 + pw - pad, y0 + pad
        c.create_text(X0, Y, text=TITLE, anchor="nw", fill=TEXT, font=f(17, True), tags=("btn", "title"))
        c.tag_bind("title", "<Button-1>", self._on_title_click)
        c.create_text(X1, Y + int(5 * k), anchor="ne", font=f(11), tags="status")
        c.create_text(X0, Y + int(28 * k), anchor="nw", fill=MUTED, font=f(11), tags="account")
        c.create_text(X0, Y + int(28 * k), text="выйти", anchor="nw", fill=ACCENT, font=f(11),
                      tags=("btn", "logout"))
        c.tag_bind("logout", "<Button-1>", lambda _e: self.on_logout())
        c.create_text(X0, Y + int(52 * k), anchor="nw", fill=ACCENT, font=f(12, True), tags=("btn", "course"))
        c.tag_bind("course", "<Button-1>", lambda _e: self._cycle_course(1))
        c.tag_bind("course", "<Button-3>", lambda _e: self._cycle_course(-1))
        c.create_text(X0, Y + int(80 * k), anchor="nw", fill=TEXT, font=f(12), tags="now")
        c.create_text(X0, Y + int(99 * k), anchor="nw", fill=MUTED, font=f(11), tags="sub")
        by, bh = Y + int(124 * k), int(5 * k)
        c.create_rectangle(X0, by, X1, by + bh, fill=CARD_2, width=0)
        c.create_rectangle(X0, by, X0, by + bh, fill=ACCENT, width=0, tags="bar")
        c.create_text(X0, by + int(12 * k), anchor="nw", fill=MUTED, font=(MONO, -int(11 * k)), tags="time")
        c.create_text(X1, by + int(12 * k), anchor="ne", fill=MUTED, font=f(11), tags="total")
        ty, th, r = by + int(38 * k), int(34 * k), int(9 * k)
        pts = [X0 + r, ty, X1 - r, ty, X1, ty, X1, ty + r, X1, ty + th - r, X1, ty + th, X1 - r, ty + th,
               X0 + r, ty + th, X0, ty + th, X0, ty + th - r, X0, ty + r, X0, ty]
        c.create_polygon(pts, smooth=True, outline="", tags=("btn", "start", "start_bg"))
        c.create_text((X0 + X1) // 2, ty + th // 2, font=f(13, True), tags=("btn", "start", "start_txt"))
        c.tag_bind("start", "<Button-1>", lambda _e: self._press_start())
        c.create_text(X0, ty + th + int(9 * k), anchor="nw", fill=MUTED, font=f(10), tags="log")
        self._bar = (X0, X1, by, bh)

        if sys.platform == "win32":
            cy, gap = y0 - int(34 * k), int(16 * k)
            for dx, glyph, tag, cmd in ((-gap, "—", "min", self._minimize), (gap, "✕", "close", self.on_close)):
                c.create_text(side // 2 + dx, cy, text=glyph, fill=MUTED, font=f(14, True), tags=("btn", tag))
                c.tag_bind(tag, "<Button-1>", lambda _e, fn=cmd: fn())
                c.tag_bind(tag, "<Enter>", lambda _e, t=tag: c.itemconfigure(t, fill=TEXT))
                c.tag_bind(tag, "<Leave>", lambda _e, t=tag: c.itemconfigure(t, fill=MUTED))
            self.after(50, self._make_diamond)

    def _photo(self, img):
        from PIL import ImageTk
        return ImageTk.PhotoImage(img)

    def _hwnd(self):
        return ctypes.windll.user32.GetParent(self.winfo_id())

    def _make_diamond(self):
        user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
        area = (ctypes.c_long * 4)(0, 0, self.winfo_screenwidth(), self.winfo_screenheight())
        user32.SystemParametersInfoW(0x30, 0, area, 0)
        left, top, right, bottom = area
        x = left + (right - left - self.side) // 2
        y = top + max(0, (bottom - top - self.side) // 2)
        self.overrideredirect(True)
        self.geometry(f"{self.SIDE}x{self.SIDE}+{x}+{y}")
        self.update_idletasks()
        hwnd = self._hwnd()
        style = user32.GetWindowLongW(hwnd, -20)
        user32.SetWindowLongW(hwnd, -20, (style & ~0x80) | 0x40000)
        s = self.side
        pts = (ctypes.c_long * 8)(s // 2, 0, s, s // 2, s // 2, s, 0, s // 2)
        user32.SetWindowRgn(hwnd, gdi32.CreatePolygonRgn(pts, 4, 1), True)
        self.withdraw()
        self.after(30, self._show_front)

    def _show_front(self):
        self.deiconify()
        self.attributes("-topmost", True)
        self.lift()
        self.focus_force()
        self.after(400, lambda: self.attributes("-topmost", False))

    def _minimize(self):
        if sys.platform == "win32":
            ctypes.windll.user32.ShowWindow(self._hwnd(), 6)
        else:
            self.iconify()

    def _pulse_edge(self):
        self.canvas.itemconfigure("edge", outline=random.choice(NEON))
        self.after(random.choice((180, 350, 700, 1200)), self._pulse_edge)

    def _drag_start(self, e):
        self._drag = (e.x_root - self.winfo_x(), e.y_root - self.winfo_y())

    def _drag_move(self, e):
        if "btn" not in self.canvas.gettags("current"):
            self.geometry(f"+{e.x_root - self._drag[0]}+{e.y_root - self._drag[1]}")

    @staticmethod
    def _course_label(c):
        return f"{lr.norm(c['code'])} · {c['name']}"

    def _selected_courses(self) -> list[dict]:
        if not self.courses:
            return []
        return list(self.courses) if self.pick == 0 else [self.courses[self.pick - 1]]

    def _cycle_course(self, step):
        if self.engine.busy or not self.courses:
            return
        self.pick = (self.pick + step) % (len(self.courses) + 1)
        self._render()

    def _render(self):
        c = self.canvas
        cut = lambda s, n: s if len(s) <= n else s[:n - 1] + "…"
        c.itemconfigure("status", text=f"● {self.status[0]}", fill=self.status[1])
        user = lr.saved_user() if self.courses or self.mode in ("start", "stop") else None
        c.itemconfigure("account", text=f"UniNet: {cut(user, 22)}" if user else "вход не выполнен")
        bbox = c.bbox("account")
        c.coords("logout", bbox[2] + int(8 * self.k), bbox[1])
        c.itemconfigure("logout", state="normal" if user and not self.engine.busy else "hidden")
        if self.courses:
            label = "Все предметы" if self.pick == 0 else self._course_label(self.courses[self.pick - 1])
            c.itemconfigure("course", text=f"‹ {cut(label, 34)} ›",
                            fill=MUTED if self.engine.busy else ACCENT)
        else:
            c.itemconfigure("course", text="предметы появятся после входа", fill=MUTED)
        c.itemconfigure("now", text=cut(self.now[0], 42))
        c.itemconfigure("sub", text=cut(self.now[1], 48))
        x0, x1, by, bh = self._bar
        t, d = self.progress
        c.coords("bar", x0, by, x0 + (x1 - x0) * (min(1, t / d) if d else 0), by + bh)
        c.itemconfigure("time", text=f"{lr.fmt_t(t)} / {lr.fmt_t(d)}" if self.current else "")
        c.itemconfigure("total", text=self._total())
        label, fill, fg = {
            "login": ("Войти", ACCENT, "#ffffff"),
            "start": ("Старт", ACCENT, "#ffffff"),
            "stop": ("Стоп", "#3a3d5c", "#ffffff"),
            "retry": ("Повторить", ACCENT, "#ffffff"),
            "stopping": ("Стоп…", CARD_2, MUTED),
            "wait": ("…", CARD_2, MUTED),
        }[self.mode]
        c.itemconfigure("start_bg", fill=fill)
        c.itemconfigure("start_txt", text=label, fill=fg)
        c.itemconfigure("log", text=cut(self.log_text, 52))

    def _total(self):
        if not self.rows:
            return ""
        left = sum(r["dur"] for r in self.rows.values() if r["status"] in TODO_STATUSES)
        if self.current:
            left += max(0, self.current[1] - self.progress[0])
        done = sum(1 for r in self.rows.values() if r["status"] == "site")
        return f"готово {done}/{len(self.rows)} · осталось {lr.fmt_t(left)}"

    def _pump(self):
        changed = False
        try:
            while True:
                self._handle(*self.events.get_nowait())
                changed = True
        except queue.Empty:
            pass
        if changed:
            self._render()
        self.after(100, self._pump)

    def _handle(self, kind, *a):
        if kind == "status":
            self.status = (a[0], a[1])
        elif kind == "log":
            self.log_text = a[0].strip()
        elif kind == "fatal":
            self.status = ("Ошибка", RED)
            self.log_text = a[0]
            self.mode = "retry"
        elif kind == "need_login":
            self.courses = []
            self.pick = 0
            self.now = ("Ничего не смотрится", "Войдите под своим логином и паролем UniNet")
            self.mode = "login"
        elif kind == "courses":
            self.courses = a[0]
            self.pick = min(self.pick, len(self.courses))
            if not self.engine.busy:
                self.mode = "start"
                if not QUEUE_FILE.exists():
                    self.now = ("Ничего не смотрится", f"Предметов: {len(self.courses)} — выберите и нажмите «Старт»")
        elif kind == "clear":
            self.rows.clear()
        elif kind == "week_rows":
            for r in a[2]:
                self.rows[r["id"]] = {"dur": r["dur"], "status": r["status"]}
        elif kind == "row":
            if a[0] in self.rows:
                self.rows[a[0]]["status"] = a[1]
        elif kind == "now":
            label, theme, vid, dur = a
            self.current = (vid, dur)
            self.progress = (0.0, dur)
            self.now = (label, theme)
        elif kind == "progress":
            vid, t, d = a
            if self.current and self.current[0] == vid:
                self.progress = (t, d or self.current[1])
        elif kind == "idle":
            self.current = None
            self.progress = (0.0, 0)
            self.mode = "start" if self.courses else "login"
            self.now = ("Ничего не смотрится", "Всё засчитано." if not QUEUE_FILE.exists()
                        else "Не всё засчитано — «Старт» продолжит с видео без галочки.")

    def _restore_hint(self):
        q = load_queue()
        if q:
            left = sum(1 for v in q.get("videos", []) if v.get("status") != "site")
            self.now = ("Ничего не смотрится", "Прошлый раз не досмотрено"
                        + (f" (без галочки: {left})" if left else "") + " — нажмите «Старт»")

    def _press_start(self):
        {"login": self._login_prompt, "start": self.on_start, "stop": self.on_stop,
         "retry": self._reconnect}.get(self.mode, lambda: None)()
        self._render()

    def on_start(self):
        courses = self._selected_courses()
        if not courses or self.engine.busy:
            return
        self.mode = "stop"
        self.engine.busy = True
        self.engine.submit(self.engine.run_all(courses))

    def on_stop(self):
        lr.CANCEL.set()
        self.mode = "stopping"

    def on_logout(self):
        if self.engine.busy or not lr.saved_user():
            return
        self.mode = "wait"
        self.engine.submit(self.engine.logout())
        self._render()

    def _reconnect(self):
        if not lr.saved_user():
            self._login_prompt()
            return
        self.mode = "wait"
        self.engine.submit(self.engine.connect())

    def _login_prompt(self):
        if self._dialog is not None:
            return

        def done(value):
            if not value:
                return
            lr._kr_set(*value)
            self.mode = "wait"
            self.now = ("Ничего не смотрится", "Вхожу на сайт…")
            self.engine.submit(self.engine.connect(fresh=True))
            self._render()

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
        win.attributes("-topmost", True)
        win.after(150, win.grab_set)
        f_small, f_body = ctk.CTkFont(UI, 12), ctk.CTkFont(UI, 13)
        ctk.CTkLabel(win, text="Вход в UniNet", font=ctk.CTkFont(UI_BOLD, 17), text_color=TEXT).pack(pady=(18, 0))
        ctk.CTkLabel(win, text="логин и пароль от uninet.kbtu.kz", font=f_small, text_color=MUTED).pack(pady=(0, 10))
        entry = dict(width=270, height=34, fg_color=CARD_2, border_width=0, font=f_body)
        u = ctk.CTkEntry(win, placeholder_text="Логин", **entry)
        u.pack(pady=4)
        p = ctk.CTkEntry(win, placeholder_text="Пароль", show="•", **entry)
        p.pack(pady=4)
        last = lr._kr_get("__username__") or (lr._SESSION_CREDS or ("",))[0]
        if last:
            u.insert(0, last)
        err = ctk.CTkLabel(win, text=error, font=f_small, text_color=RED)
        err.pack()
        ctk.CTkLabel(win, text="Пароль хранится только на этом компьютере\n"
                               "и вводится только на сайте KBTU (key.kbtu.kz)",
                     font=f_small, text_color=MUTED, justify="center").pack()

        def finish(ok):
            value = (u.get().strip(), p.get()) if ok else None
            if ok and not (value[0] and value[1]):
                err.configure(text="Введите логин и пароль")
                return
            self._dialog = None
            win.destroy()
            on_done(value)

        self._dialog = lambda: finish(False)
        ctk.CTkButton(win, text="Войти", command=lambda: finish(True), width=270, height=34, corner_radius=10,
                      font=ctk.CTkFont(UI_BOLD, 13), fg_color=ACCENT, hover_color=ACCENT_HOVER,
                      text_color="#ffffff").pack(pady=(10, 0))
        win.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        u.bind("<Return>", lambda _e: p.focus_set())
        p.bind("<Return>", lambda _e: finish(True))
        win.after(200, (p if last else u).focus_set)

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
        win.attributes("-topmost", True)
        ctk.CTkLabel(win, text=ABOUT, font=ctk.CTkFont(MONO, 13), text_color=ACCENT, justify="left").pack(
            padx=24, pady=18)

    def _night_check(self):
        stamp = time.strftime("%Y-%m-%d %H:%M")
        if stamp.endswith("03:33") and self._night_seen != stamp:
            self._night_seen = stamp
            self.log_text = "03:33 — спи. лекции смотрят себя сами"
            self._render()
        self.after(20000, self._night_check)

    def on_close(self):
        lr.CANCEL.set()
        if self._dialog is not None:
            self._dialog()
        self.status = ("Закрываю…", MUTED)
        self._render()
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
