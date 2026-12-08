from __future__ import annotations

import asyncio
import re
import sys
import threading
import time
from pathlib import Path

from playwright.async_api import Error as PWError

BASE = "https://uninet.kbtu.kz"


def _app_root() -> Path:
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    if sys.platform == "win32":
        return Path(sys.executable).resolve().parent
    d = Path.home() / ".uninet-auto-watcher"
    d.mkdir(parents=True, exist_ok=True)
    return d


ROOT = _app_root()
PROFILE_DIR = ROOT / "chrome-profile"
KEYRING_SERVICE = "uninet.kbtu.kz-lecture-recorder"

LOG_HOOK = None
PROGRESS_HOOK = None
CREDENTIALS_PROVIDER = None
CANCEL = threading.Event()
LINGER_SEC = 15

BEDROOM = (
    "",
    "   ░░▒▒▓▓██  u n i n e t   a u t o   w a t c h e r  ██▓▓▒▒░░",
    "",
    "        3:33 am. экран погас. лекции идут.",
    "        никто не смотрит, но всё засчитано.",
    "",
    "        ♪ KUDOKUSHI — bedroom",
    "",
    "   ✧･ﾟ: *✧･ﾟ:*   go back to sleep   *:･ﾟ✧*:･ﾟ✧",
    "",
)


class Cancelled(Exception):
    pass


class LoginError(RuntimeError):
    pass


class LoginCancelled(LoginError):
    pass


class Stalled(Exception):
    pass


def log(msg: str) -> None:
    print(time.strftime("[%H:%M:%S]"), msg, flush=True)
    if LOG_HOOK:
        try:
            LOG_HOOK(msg)
        except Exception:
            pass


def fmt_t(sec: float | None) -> str:
    if sec is None or sec != sec or sec == float("inf"):
        return "?:??"
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


_LOOKALIKES = str.maketrans("АВЕКМНОРСТХУ", "ABEKMHOPCTXY")


def norm(s: str) -> str:
    return s.upper().translate(_LOOKALIKES)


_SESSION_CREDS: tuple[str, str] | None = None


def _kr_get(key: str) -> str | None:
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, key)
    except Exception:
        return None


def _kr_set(user: str, pw: str) -> None:
    global _SESSION_CREDS
    _SESSION_CREDS = (user, pw)
    try:
        import keyring
        keyring.set_password(KEYRING_SERVICE, "__username__", user)
        keyring.set_password(KEYRING_SERVICE, user, pw)
    except Exception:
        log("(системное хранилище паролей недоступно — логин запомнен только до закрытия программы)")


def saved_user() -> str | None:
    user = _kr_get("__username__")
    if user and _kr_get(user):
        return user
    return _SESSION_CREDS[0] if _SESSION_CREDS else None


def forget_credentials() -> None:
    global _SESSION_CREDS
    _SESSION_CREDS = None
    try:
        import keyring
        user = keyring.get_password(KEYRING_SERVICE, "__username__")
        for key in filter(None, (user, "__username__")):
            try:
                keyring.delete_password(KEYRING_SERVICE, key)
            except Exception:
                pass
    except Exception:
        pass


def get_credentials(reset: bool = False) -> tuple[str, str]:
    if not reset:
        user = _kr_get("__username__")
        pw = _kr_get(user) if user else None
        if user and pw:
            return user, pw
        if _SESSION_CREDS:
            return _SESSION_CREDS
    if not CREDENTIALS_PROVIDER:
        raise LoginError("Нет сохранённого логина.")
    got = CREDENTIALS_PROVIDER(reset)
    if not got:
        raise LoginCancelled("Вход отменён.")
    _kr_set(*got)
    return got


class ApiStore:
    def __init__(self) -> None:
        self.courses: dict | None = None
        self.course: dict[int, dict] = {}
        self.weeks_by_id: dict[int, dict] = {}

    async def on_response(self, resp) -> None:
        url = resp.url.split("?")[0]
        if "/api/courses" not in url or resp.request.method != "GET" or resp.status != 200:
            return
        try:
            data = await resp.json()
        except Exception:
            return
        if not isinstance(data, dict):
            return
        if url.endswith("/api/courses/student"):
            self.courses = data
            return
        m = re.search(r"/api/courses/(\d+)$", url)
        if m and "weeks" in data:
            self.course[int(m.group(1))] = data
            cw = data.get("currentWeek")
            if cw and cw.get("week"):
                self.weeks_by_id[cw["week"]["id"]] = cw
            return
        m = re.search(r"/api/courses/week/(\d+)$", url)
        if m and "week" in data:
            self.weeks_by_id[int(m.group(1))] = data


async def wait_until(pred, timeout: float, step: float = 0.25) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(step)
    return pred()


def on_login_page(url: str) -> bool:
    return "key.kbtu.kz" in url or re.search(r"uninet\.kbtu\.kz/login", url) is not None


async def ensure_logged_in(page, store: ApiStore, args) -> None:
    for attempt in range(4):
        store.courses = None
        try:
            await page.goto(f"{BASE}/student/course-materials", wait_until="domcontentloaded")
        except PWError as e:
            if page.is_closed():
                raise
            log(f"Сайт не открылся ({str(e).splitlines()[0]}), жду минуту…")
            await asyncio.sleep(60)
            continue
        await wait_until(lambda: store.courses is not None or on_login_page(page.url), 40)
        if store.courses is not None:
            return
        if not on_login_page(page.url):
            log("Сайт не ответил, жду 30 секунд…")
            await asyncio.sleep(30)
            continue
        await do_login(page, args, reset=attempt > 0 and args._login_failed)
    raise LoginError("Не удалось войти.")


async def dump_debug(page, tag: str) -> None:
    try:
        d = ROOT / "debug"
        d.mkdir(exist_ok=True)
        stamp = time.strftime("%H%M%S")
        await page.screenshot(path=str(d / f"{stamp}-{tag}.png"))
        (d / f"{stamp}-{tag}.html").write_text(await page.content(), encoding="utf-8")
        log(f"   (скриншот страницы: debug/{stamp}-{tag}.png)")
    except Exception:
        pass


USER_FIELD = "#username, input[name=username], input[name=login], input[type=email], input[autocomplete=username]"
PASS_FIELD = "#password, input[name=password], input[type=password]"
SUBMIT_BTN = "#kc-login, button[type=submit], input[type=submit]"


async def do_login(page, args, reset: bool = False) -> None:
    log("Нужен вход — выполняю авторизацию…")
    user, pw = await asyncio.to_thread(get_credentials, reset)
    try:
        if "key.kbtu.kz" not in page.url:
            btn = page.locator("button, a").filter(has_text=re.compile(r"Sign in with|Войти через|арқылы", re.I)).first
            await btn.click(timeout=20000)
            await page.wait_for_url(re.compile(r"key\.kbtu\.kz"), timeout=30000)
        await page.locator(USER_FIELD).first.fill(user, timeout=30000)
        await page.locator(PASS_FIELD).first.fill(pw, timeout=10000)
        await page.locator(SUBMIT_BTN).first.click(timeout=10000)
    except PWError as e:
        if page.is_closed():
            raise
        log(f"Не нашёл форму входа: {str(e).splitlines()[0]}")
        await dump_debug(page, "login")
        args._login_failed = False
        return
    try:
        await page.wait_for_url(re.compile(r"uninet\.kbtu\.kz/(student|silent|$)"), timeout=30000)
        log("Вход выполнен.")
        args._login_failed = False
        return
    except PWError:
        pass
    err = ""
    for sel in ("#input-error", ".kc-feedback-text", ".alert-error", "[class*=error]"):
        loc = page.locator(sel).first
        if await loc.count() and await loc.is_visible():
            err = (await loc.inner_text()).strip()
            break
    args._login_failed = bool(err)
    log(f"Автовход не прошёл{': ' + err if err else ''}.")
    await dump_debug(page, "login-failed")


FIND = (
    "const __find = (root) => { const v = root.querySelector('video'); if (v) return v;"
    " for (const el of root.querySelectorAll('*')) { if (el.shadowRoot) { const r = __find(el.shadowRoot); if (r) return r; } }"
    " return null; };"
)

JS_PROBE = """() => { __FIND__ const v = __find(document); if (!v) return null;
  if (!(window.__uw && window.__uw.video === v)) v.muted = true;
  return { duration: v.duration, readyState: v.readyState, paused: v.paused }; }""".replace("__FIND__", FIND)

JS_PREPARE = """async () => { __FIND__ const v = __find(document);
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const once = (ev, ms) => new Promise(r => { const t = setTimeout(r, ms); v.addEventListener(ev, () => { clearTimeout(t); r(); }, { once: true }); });
  v.muted = true; v.volume = 1; v.playbackRate = 1; v.loop = false;
  if (v.paused) { try { await Promise.race([v.play(), sleep(4000)]); } catch (e) {} await sleep(1200); }
  v.pause();
  if (v.currentTime > 0.3) { v.currentTime = 0; await once('seeked', 4000); }
  return v.currentTime; }""".replace("__FIND__", FIND)

JS_SEEK0 = """() => { __FIND__ const v = __find(document); if (v) v.currentTime = 0; return true; }""".replace("__FIND__", FIND)

JS_SILENCE = """async () => { __FIND__ const v = __find(document); if (!v) return 'no-video';
  try {
    let S = window.__uw;
    if (!S || S.video !== v) {
      S = window.__uw = { video: v };
      S.ctx = new AudioContext();
      S.src = S.ctx.createMediaElementSource(v);
      S.gain = S.ctx.createGain(); S.gain.gain.value = 0;
      S.src.connect(S.gain); S.gain.connect(S.ctx.destination);
    }
    if (S.ctx.state !== 'running') await S.ctx.resume();
    window.__uwMuted = false;
    return 'ok';
  } catch (e) {
    window.__uwMuted = true; v.muted = true;
    return 'muted: ' + e; } }""".replace("__FIND__", FIND)

JS_PLAY = """async () => { __FIND__ const v = __find(document); if (!v) return 'no-video';
  v.muted = !!window.__uwMuted; if (v.playbackRate !== 1) v.playbackRate = 1;
  try { await v.play(); return 'ok'; } catch (e) { return String(e); } }""".replace("__FIND__", FIND)

JS_STATUS = """() => { __FIND__ const v = __find(document); if (!v) return null;
  return { t: v.currentTime, d: v.duration, paused: v.paused, ended: v.ended, rate: v.playbackRate }; }""".replace(
    "__FIND__", FIND)


def embed_id(video: dict) -> str:
    return video["url"].rstrip("/").split("/")[-1]


def find_frame(page, eid: str):
    for f in page.frames:
        if "kinescope" in f.url and eid in f.url:
            return f
    return None


async def open_week(page, store: ApiStore, args, course_id: int, week: dict) -> dict:
    store.weeks_by_id.pop(week["id"], None)
    await page.goto(f"{BASE}/student/course-materials/{course_id}/{week['weekNumber']}", wait_until="domcontentloaded")
    ok = await wait_until(lambda: week["id"] in store.weeks_by_id or on_login_page(page.url), 40)
    if on_login_page(page.url):
        await ensure_logged_in(page, store, args)
        return await open_week(page, store, args, course_id, week)
    if not ok:
        raise RuntimeError(f"Не загрузились данные недели {week['weekNumber']}")
    await asyncio.sleep(1.5)
    await dismiss_dialogs(page)
    return store.weeks_by_id[week["id"]]


DIALOG_BUTTONS = re.compile(r"^(Continue|Продолжить|Жалғастыру|OK|ОК|Понятно|Close|Закрыть|Жабу)$", re.I)


async def dismiss_dialogs(page) -> None:
    for _ in range(3):
        dlg = page.locator("[role=dialog], [role=alertdialog]").first
        if not await dlg.count() or not await dlg.is_visible():
            return
        text = " ".join((await dlg.inner_text()).split())[:120]
        log(f"   закрываю окно сайта: «{text}…»")
        never = dlg.locator("label, button[role=checkbox], [role=checkbox]").filter(
            has_text=re.compile(r"Don.t show|Больше не показывать|Не показывать", re.I)).first
        try:
            if await never.count():
                await never.click(timeout=3000)
        except PWError:
            pass
        btn = dlg.locator("button").filter(has_text=DIALOG_BUTTONS).first
        try:
            if await btn.count():
                await btn.click(timeout=5000)
            else:
                await page.keyboard.press("Escape")
        except PWError:
            await page.keyboard.press("Escape")
        await asyncio.sleep(0.7)


async def select_video(page, video: dict):
    eid = embed_id(video)
    await dismiss_dialogs(page)
    frame = find_frame(page, eid)
    if frame is None:
        exact = re.compile(r"^\s*\d+\.\s*" + re.escape(video["title"].strip()) + r"\s*(\n|\d+:\d|$)")
        btn = page.locator("button").filter(has_text=exact).first
        if not await btn.count():
            btn = page.locator("button").filter(has_text=video["title"]).first
        await btn.scroll_into_view_if_needed()
        try:
            await btn.click(timeout=10000)
        except PWError:
            await dismiss_dialogs(page)
            await btn.click(timeout=15000)
        await wait_until(lambda: find_frame(page, eid) is not None, 30)
        frame = find_frame(page, eid)
    if frame is None:
        raise RuntimeError("Плеер не появился после выбора видео")
    iframe = page.locator(f'iframe[src*="{eid}"]').first
    await iframe.scroll_into_view_if_needed()

    for i in range(60):
        try:
            st = await frame.evaluate(JS_PROBE)
        except PWError:
            st = None
        if st and st["readyState"] >= 1:
            return frame
        if i == 15:
            box = await iframe.bounding_box()
            if box:
                await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        await asyncio.sleep(0.5)
    raise RuntimeError("Видео в плеере не загрузилось")


async def watch(frame, video: dict) -> None:
    api_dur = float(video.get("durationSec") or 0)
    await frame.evaluate(JS_PREPARE)
    r = await frame.evaluate(JS_SILENCE)
    log("   смотрю без звука" + ("" if r == "ok" else f" ({r})"))

    started = time.monotonic()
    last_t, last_move, last_print = -1.0, time.monotonic(), 0.0
    jumped_back = False
    r = await frame.evaluate(JS_PLAY)
    if r != "ok":
        log(f"   play(): {r}")
    while True:
        await asyncio.sleep(1)
        try:
            s = await frame.evaluate(JS_STATUS)
        except PWError:
            s = None
        if s is None:
            if last_t > 0 and api_dur and last_t >= api_dur - 3:
                break
            raise Stalled("плеер пропал")
        t, d = s["t"], s["d"] if s["d"] and s["d"] == s["d"] and s["d"] != float("inf") else api_dur
        if PROGRESS_HOOK:
            PROGRESS_HOOK(video["id"], t, d)
        if CANCEL.is_set():
            raise Cancelled()
        if s["ended"] or (d and t >= d - 0.3):
            break
        if t > last_t + 0.2:
            last_t, last_move = t, time.monotonic()
        elif time.monotonic() - last_move > 120:
            raise Stalled(f"видео стоит на {fmt_t(t)} больше 2 минут")
        elapsed = time.monotonic() - started
        if elapsed < 30 and t > elapsed + 5 and not jumped_back:
            log(f"   плеер перескочил на {fmt_t(t)} — возвращаю на начало")
            await frame.evaluate(JS_SEEK0)
            jumped_back = True
            last_t, last_move = -1.0, time.monotonic()
            continue
        if s["paused"] or s["rate"] != 1:
            await frame.evaluate(JS_PLAY)
        if time.monotonic() - last_print >= 30:
            last_print = time.monotonic()
            log(f"   ▶ {fmt_t(t)} / {fmt_t(d)}")
        if time.monotonic() - started > max(api_dur, d or 0) * 2 + 600:
            raise Stalled("превышено время ожидания")

    for _ in range(LINGER_SEC):
        if CANCEL.is_set():
            break
        await asyncio.sleep(1)
    log(f"   ✔ просмотрено до конца ({fmt_t(time.monotonic() - started)})")


async def process_video(page, store, args, course, week, video) -> None:
    for attempt in range(1, 4):
        try:
            frame = await select_video(page, video)
            await watch(frame, video)
            return
        except (Stalled, PWError, RuntimeError) as e:
            if attempt >= 3:
                await dump_debug(page, "video-failed")
                raise
            log(f"   сбой ({str(e).splitlines()[0]}); перезапуск видео с начала")
        await open_week(page, store, args, course["id"], week)


async def chrome_user_agent(p) -> str:
    b = await p.chromium.launch(channel="chrome", headless=True)
    major = b.version.split(".")[0]
    await b.close()
    return f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"


async def launch_browser(p):
    return await p.chromium.launch_persistent_context(
        str(PROFILE_DIR),
        channel="chrome",
        headless=True,
        user_agent=await chrome_user_agent(p),
        viewport={"width": 1280, "height": 860},
        ignore_default_args=["--enable-automation"],
        args=[
            "--mute-audio",
            "--autoplay-policy=no-user-gesture-required",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=CalculateNativeWinOcclusion",
        ],
    )


if __name__ == "__main__":
    for line in BEDROOM:
        print(line, flush=True)
        time.sleep(0.06)
