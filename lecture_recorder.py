#!/usr/bin/env python
"""
lecture_recorder.py — смотрит видеолекции на uninet.kbtu.kz под вашим аккаунтом
в реальном времени (скорость 1x, от начала до конца) и записывает их звук.

Как пишется звук:
  tab      — звук берётся прямо из плеера во вкладке (Web Audio + MediaRecorder).
             В колонки ничего не идёт, можно слушать своё — в запись не попадёт.
             Файл .webm (Opus).
  loopback — запасной вариант «как Bandicam»: пишется весь системный звук
             (WASAPI loopback). Во время записи на компьютере должно быть тихо.
             Файл .wav.
  auto     — tab, а если плеер не отдаёт звук (DRM/тишина) — loopback.

Примеры:
  python lecture_recorder.py --login-only
  python lecture_recorder.py --list
  python lecture_recorder.py --course MAT1245 --weeks 14
  python lecture_recorder.py --course MAT1245 --weeks 1-15 --show
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import json
import re
import sys
import threading
import time
import wave
from pathlib import Path

from playwright.async_api import async_playwright, Error as PWError

BASE = "https://uninet.kbtu.kz"
# Папка проекта: рядом с .exe (если собрано PyInstaller) или рядом с этим файлом.
ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
PROFILE_DIR = ROOT / "chrome-profile"
OUT_DIR = ROOT / "recordings"
STATE_FILE = OUT_DIR / "state.json"
KEYRING_SERVICE = "uninet.kbtu.kz-lecture-recorder"

# --------------------------------------------------------------------------- utils

# Хуки для GUI: GUI подставляет сюда свои функции.
LOG_HOOK = None            # fn(msg)
PROGRESS_HOOK = None       # fn(video_id, t, d)
CREDENTIALS_PROVIDER = None  # fn() -> (user, pw) | None
CANCEL = threading.Event()  # выставить, чтобы прервать текущую запись
LINGER_SEC = 15             # сколько секунд стоять на странице после конца ролика


class Cancelled(Exception):
    pass


class LoginError(RuntimeError):
    """Не удалось войти. Обычное исключение (не SystemExit), чтобы GUI мог подождать и повторить."""


def log(msg: str) -> None:
    print(time.strftime("[%H:%M:%S]"), msg, flush=True)
    if LOG_HOOK:
        try:
            LOG_HOOK(msg)
        except Exception:  # noqa: BLE001
            pass


def fmt_t(sec: float | None) -> str:
    if sec is None or sec != sec or sec == float("inf"):
        return "?:??"
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def safe_name(s: str, maxlen: int = 110) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s).strip(" .")
    return s[:maxlen].rstrip(" .") or "untitled"


_LOOKALIKES = str.maketrans("АВЕКМНОРСТХУ", "ABEKMHOPCTXY")


def norm(s: str) -> str:
    """Upper-case and map Cyrillic look-alike letters to Latin (сайт пишет «MAТ1245» с русской Т)."""
    return s.upper().translate(_LOOKALIKES)


def parse_weeks(spec: str | None) -> set[int] | None:
    if not spec or not spec.strip():
        return None
    # понимаем и «с 6 по 16», «6..16», «6 — 16», «6 16»
    spec = re.sub(r"(?i)(?<!\w)(с|from)(?!\w)", " ", spec)
    spec = re.sub(r"(?i)\s*(?:по|до|to|\.\.|—|–)\s*", "-", spec.strip())
    spec = re.sub(r"\s*-\s*", "-", spec)
    spec = re.sub(r"[\s;]+", ",", spec.strip())
    out: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        elif part:
            out.add(int(part))
    return out


def is_recorded(v: dict, state: dict) -> bool:
    rec = state.get(str(v["id"]))
    return bool(rec and rec.get("file") and (ROOT / rec["file"]).exists())


def is_done(v: dict, state: dict, method: str) -> bool:
    """Режим записи: уже есть файл. Режим «только просмотр»: сайт уже засчитал видео."""
    return bool(v.get("completed")) if method == "none" else is_recorded(v, state)


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


# --------------------------------------------------------------------------- credentials
# Логин и пароль хранятся в Диспетчере учётных данных Windows (keyring), не в файлах.

def get_credentials(reset: bool = False) -> tuple[str, str]:
    import keyring

    user = None if reset else keyring.get_password(KEYRING_SERVICE, "__username__")
    pw = keyring.get_password(KEYRING_SERVICE, user) if user else None
    if user and pw:
        return user, pw
    if CREDENTIALS_PROVIDER:
        got = CREDENTIALS_PROVIDER()
        if not got:
            raise LoginError("Вход отменён.")
        user, pw = got
        keyring.set_password(KEYRING_SERVICE, "__username__", user)
        keyring.set_password(KEYRING_SERVICE, user, pw)
        return user, pw
    if not sys.stdin or not sys.stdin.isatty():
        raise LoginError("Нет сохранённого логина. Запустите в терминале: python lecture_recorder.py --login-only")
    print("\nВход в KBTU. Данные сохранятся в Диспетчере учётных данных Windows.")
    user = input("  Логин: ").strip()
    pw = getpass.getpass("  Пароль (не отображается): ")
    keyring.set_password(KEYRING_SERVICE, "__username__", user)
    keyring.set_password(KEYRING_SERVICE, user, pw)
    return user, pw


def forget_credentials() -> None:
    import keyring

    user = keyring.get_password(KEYRING_SERVICE, "__username__")
    for key in filter(None, [user, "__username__"]):
        try:
            keyring.delete_password(KEYRING_SERVICE, key)
        except Exception:
            pass


# --------------------------------------------------------------------------- API capture
# Скрипт не ходит в API сам: он открывает страницы сайта и читает JSON, который
# сайт загружает своим токеном.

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


# --------------------------------------------------------------------------- login

def on_login_page(url: str) -> bool:
    return "key.kbtu.kz" in url or re.search(r"uninet\.kbtu\.kz/login", url) is not None


async def ensure_logged_in(page, store: ApiStore, args) -> None:
    for attempt in range(4):
        store.courses = None
        try:
            await page.goto(f"{BASE}/student/course-materials", wait_until="domcontentloaded")
        except PWError as e:  # нет интернета / сайт лежит — ждём и пробуем снова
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
        # пароль спрашиваем заново, только если сайт прямо сказал, что он неверный
        await do_login(page, args, reset=attempt > 0 and args._login_failed)
    raise LoginError("Не удалось войти. Попробуйте: python lecture_recorder.py --login-only --reset-password --show")


async def dump_debug(page, tag: str) -> None:
    """Сохраняет скриншот и HTML страницы в debug/ — чтобы разобраться, если что-то пошло не так."""
    try:
        d = ROOT / "debug"
        d.mkdir(exist_ok=True)
        stamp = time.strftime("%H%M%S")
        await page.screenshot(path=str(d / f"{stamp}-{tag}.png"))
        (d / f"{stamp}-{tag}.html").write_text(await page.content(), encoding="utf-8")
        log(f"   (скриншот и HTML страницы сохранены в debug/{stamp}-{tag}.*, адрес: {page.url.split('?')[0]})")
    except Exception:  # noqa: BLE001
        pass


USER_FIELD = "#username, input[name=username], input[name=login], input[type=email], input[autocomplete=username]"
PASS_FIELD = "#password, input[name=password], input[type=password]"
SUBMIT_BTN = "#kc-login, button[type=submit], input[type=submit]"


async def do_login(page, args, reset: bool = False) -> None:
    log("Нужен вход — выполняю авторизацию…")
    # пароль спрашиваем до работы с браузером и в отдельном потоке, чтобы не стопорить Playwright
    try:
        user, pw = await asyncio.to_thread(get_credentials, reset)
    except LoginError:
        if not args.show:
            raise
        log("Логин не сохранён — войдите вручную в окне браузера (жду до 5 минут)…")
        await page.wait_for_url(re.compile(r"uninet\.kbtu\.kz/student"), timeout=300000)
        return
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
            raise LoginError("Окно браузера закрыли во время входа. Не закрывайте его — скрипт сам его спрячет.")
        log(f"Не нашёл форму входа: {str(e).splitlines()[0]}")
        await dump_debug(page, "login")
        args._login_failed = False  # формы не было — это сбой сайта, а не неверный пароль
        if args.show:
            log("Завершите вход вручную в окне браузера (жду до 5 минут)…")
            await page.wait_for_url(re.compile(r"uninet\.kbtu\.kz/student"), timeout=300000)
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
    args._login_failed = bool(err)  # есть текст ошибки на странице входа — значит, неверный пароль
    log(f"Автовход не прошёл{': ' + err if err else ''}.")
    await dump_debug(page, "login-failed")
    if args.show or (getattr(args, "gui", False) and not getattr(args, "headless", False)):
        await show_window(page)
        log("Завершите вход вручную в окне браузера (жду до 5 минут)…")
        await page.wait_for_url(re.compile(r"uninet\.kbtu\.kz/student"), timeout=300000)
        args._login_failed = False
        if not args.show:
            await hide_window(page)


# --------------------------------------------------------------------------- player JS (runs inside the Kinescope iframe)

FIND = (
    "const __find = (root) => { const v = root.querySelector('video'); if (v) return v;"
    " for (const el of root.querySelectorAll('*')) { if (el.shadowRoot) { const r = __find(el.shadowRoot); if (r) return r; } }"
    " return null; };"
)

JS_PROBE = """(quiet) => { __FIND__ const v = __find(document); if (!v) return null;
  if (quiet && !(window.__lr && window.__lr.video === v)) v.muted = true;
  return { src: v.currentSrc || v.src || '', duration: v.duration, readyState: v.readyState,
           encrypted: !!v.mediaKeys, paused: v.paused }; }""".replace("__FIND__", FIND)

JS_PREPARE = """async () => { __FIND__ const v = __find(document);
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const once = (ev, ms) => new Promise(r => { const t = setTimeout(r, ms); v.addEventListener(ev, () => { clearTimeout(t); r(); }, { once: true }); });
  v.muted = true; v.volume = 1; v.playbackRate = 1; v.loop = false;
  // Kinescope при первом запуске сам перематывает туда, где остановились в прошлый раз.
  // Даём ему это сделать (без звука), и только потом возвращаем на начало.
  if (v.paused) { try { await Promise.race([v.play(), sleep(4000)]); } catch (e) {} await sleep(1200); }
  v.pause();
  if (v.currentTime > 0.3) { v.currentTime = 0; await once('seeked', 4000); }
  return v.currentTime; }""".replace("__FIND__", FIND)

JS_SEEK0 = """() => { __FIND__ const v = __find(document); if (v) v.currentTime = 0; return true; }""".replace("__FIND__", FIND)

# Режим «только смотреть»: звук плеера уходит в Web Audio с громкостью 0 и в колонки не попадает,
# а для сайта и плеера видео играет как обычно (не muted, громкость 1).
JS_SILENCE = """async () => { __FIND__ const v = __find(document); if (!v) return 'no-video';
  try {
    let S = window.__lr;
    if (!S || S.video !== v) {
      S = window.__lr = { video: v };
      S.ctx = new AudioContext();
      S.src = S.ctx.createMediaElementSource(v);
      S.analyser = S.ctx.createAnalyser(); S.analyser.fftSize = 2048;
      S.src.connect(S.analyser);
    }
    try { S.analyser.disconnect(); } catch (e) {}
    S.silent = S.ctx.createGain(); S.silent.gain.value = 0;
    S.analyser.connect(S.silent); S.silent.connect(S.ctx.destination);
    if (S.ctx.state !== 'running') await S.ctx.resume();
    window.__lrKeepMuted = false;
    return 'ok';
  } catch (e) {
    window.__lrKeepMuted = true; v.muted = true;  // запасной вариант — просто выключить звук у плеера
    return 'muted: ' + e; } }""".replace("__FIND__", FIND)

JS_PLAY = """async () => { __FIND__ const v = __find(document); if (!v) return 'no-video';
  v.muted = !!window.__lrKeepMuted; if (v.playbackRate !== 1) v.playbackRate = 1;
  try { await v.play(); return 'ok'; } catch (e) { return String(e); } }""".replace("__FIND__", FIND)

JS_STATUS = """() => { __FIND__ const v = __find(document); if (!v) return null; const S = window.__lr; let level = -1;
  if (S && S.analyser && S.video === v) { const a = new Float32Array(S.analyser.fftSize); S.analyser.getFloatTimeDomainData(a);
    level = 0; for (let i = 0; i < a.length; i++) { const x = Math.abs(a[i]); if (x > level) level = x; } }
  return { t: v.currentTime, d: v.duration, paused: v.paused, ended: v.ended, rate: v.playbackRate,
           level, encrypted: !!v.mediaKeys, rec: S && S.rec ? S.rec.state : null }; }""".replace("__FIND__", FIND)

JS_START_TAB = """async ({ recId, monitor }) => { __FIND__ const v = __find(document);
  let S = window.__lr;
  if (!S || S.video !== v) {
    S = window.__lr = { video: v };
    S.ctx = new AudioContext();
    S.src = S.ctx.createMediaElementSource(v);
    S.analyser = S.ctx.createAnalyser(); S.analyser.fftSize = 2048;
    S.src.connect(S.analyser);
  }
  try { S.analyser.disconnect(); } catch (e) {}
  if (S.ctx.state !== 'running') await S.ctx.resume();
  v.muted = false;  // звук уже перехвачен в Web Audio и в колонки не идёт
  S.dest = S.ctx.createMediaStreamDestination();
  S.analyser.connect(S.dest);
  if (monitor) S.analyser.connect(S.ctx.destination);
  const mime = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus'].find(m => MediaRecorder.isTypeSupported(m)) || '';
  const rec = new MediaRecorder(S.dest.stream, mime ? { mimeType: mime, audioBitsPerSecond: 96000 } : {});
  S.rec = rec; S.chain = Promise.resolve();
  rec.ondataavailable = (e) => { if (!e.data || !e.data.size) return; const blob = e.data;
    S.chain = S.chain.then(async () => {
      const buf = new Uint8Array(await blob.arrayBuffer()); let bin = '';
      for (let i = 0; i < buf.length; i += 0x8000) bin += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
      await window.__lrChunk(recId, btoa(bin));
    }).catch(err => console.error('lecture-recorder chunk', err)); };
  S.stopped = new Promise(r => { rec.onstop = r; });
  rec.start(5000);
  return rec.mimeType || mime; }""".replace("__FIND__", FIND)

JS_STOP_TAB = """async () => { const S = window.__lr; if (!S || !S.rec) return false;
  if (S.rec.state !== 'inactive') { S.rec.stop(); await S.stopped; }
  await S.chain; try { S.analyser.disconnect(); } catch (e) {} return true; }"""


# --------------------------------------------------------------------------- recorders

class ChunkSink:
    """Принимает куски .webm из браузера и дописывает в файл по мере записи."""

    def __init__(self) -> None:
        self.files: dict[str, object] = {}
        self.bytes: dict[str, int] = {}

    def open(self, rec_id: str, path: Path) -> None:
        self.files[rec_id] = open(path, "wb")
        self.bytes[rec_id] = 0

    def write(self, source, rec_id: str, b64: str) -> None:
        f = self.files.get(rec_id)
        if f is None:
            return
        data = base64.b64decode(b64)
        f.write(data)
        f.flush()
        self.bytes[rec_id] += len(data)

    def close(self, rec_id: str) -> int:
        f = self.files.pop(rec_id, None)
        if f:
            f.close()
        return self.bytes.pop(rec_id, 0)


class LoopbackRecorder:
    """Запись системного звука (что играет в колонках), как Bandicam/OBS."""

    def __init__(self, path: Path, samplerate: int = 48000) -> None:
        self.path, self.sr = path, samplerate
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: Exception | None = None
        self.peak = 0.0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            import numpy as np
            import soundcard as sc

            spk = sc.default_speaker()
            mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
            with mic.recorder(samplerate=self.sr, channels=2) as rec, wave.open(str(self.path), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(self.sr)
                while not self._stop.is_set():
                    data = rec.record(numframes=self.sr // 2)
                    if data.size:
                        self.peak = max(self.peak, float(np.abs(data).max()))
                    w.writeframes((np.clip(data, -1, 1) * 32767).astype("<i2").tobytes())
        except Exception as e:  # noqa: BLE001
            self.error = e

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)


class SilentCapture(Exception):
    pass


class Stalled(Exception):
    pass


# --------------------------------------------------------------------------- page helpers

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
    await asyncio.sleep(1.5)  # даём странице дорисоваться (и всплыть приветственному окну)
    await dismiss_dialogs(page)
    return store.weeks_by_id[week["id"]]


DIALOG_BUTTONS = re.compile(r"^(Continue|Продолжить|Жалғастыру|OK|ОК|Понятно|Close|Закрыть|Жабу)$", re.I)


async def dismiss_dialogs(page) -> None:
    """Закрывает всплывающие окна сайта (например «Welcome to the new WSP»), которые перекрывают страницу."""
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

    async def probe():
        try:
            return await frame.evaluate(JS_PROBE, True)
        except PWError:
            return None

    # ждём <video> внутри плеера; если плеер показывает только обложку — жмём по нему
    for i in range(60):
        st = await probe()
        if st and st["readyState"] >= 1:
            return frame, st
        if i == 15:
            box = await iframe.bounding_box()
            if box:
                await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        await asyncio.sleep(0.5)
    raise RuntimeError("Видео в плеере не загрузилось")


# --------------------------------------------------------------------------- watching

async def watch(page, frame, video: dict, method: str, out_base: Path, sink: ChunkSink, args) -> tuple[Path, float]:
    api_dur = float(video.get("durationSec") or 0)
    await frame.evaluate(JS_PREPARE)

    rec_id = f"{video['id']}-{int(time.time())}"
    loop_rec: LoopbackRecorder | None = None
    part: Path | None = None
    size = 0
    if method == "none":
        r = await frame.evaluate(JS_SILENCE)
        log("   просмотр без записи, без звука" + ("" if r == "ok" else f" ({r})"))
    elif method == "tab":
        part = Path(str(out_base) + ".webm.part")
        sink.open(rec_id, part)
        mime = await frame.evaluate(JS_START_TAB, {"recId": rec_id, "monitor": args.monitor})
        log(f"   запись из вкладки ({mime})")
    else:
        part = Path(str(out_base) + ".wav.part")
        loop_rec = LoopbackRecorder(part)
        loop_rec.start()
        await asyncio.sleep(0.5)
        if loop_rec.error:
            raise loop_rec.error
        log("   запись системного звука (loopback) — не включайте другие звуки")

    started = time.monotonic()
    last_t, last_move = -1.0, time.monotonic()
    peak, last_print = 0.0, 0.0
    finished = False
    jumped_back = False
    try:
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
                    finished = True  # плеер закрылся сам в самом конце (автопереход)
                    break
                raise Stalled("плеер пропал")
            t, d = s["t"], s["d"] if s["d"] and s["d"] == s["d"] and s["d"] != float("inf") else api_dur
            if PROGRESS_HOOK:
                PROGRESS_HOOK(video["id"], t, d)
            if CANCEL.is_set():
                raise Cancelled()
            peak = max(peak, s["level"]) if s["level"] is not None else peak
            if loop_rec:
                peak = max(peak, loop_rec.peak)
                if loop_rec.error:
                    raise loop_rec.error
            if s["ended"] or (d and t >= d - 0.3):
                finished = True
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
            if s["paused"]:
                await frame.evaluate(JS_PLAY)
            elif s["rate"] != 1:
                await frame.evaluate(JS_PLAY)
            if method != "none" and t > 25 and peak < 1e-5:
                raise SilentCapture("в записи тишина")
            if time.monotonic() - last_print >= 30:
                last_print = time.monotonic()
                log(f"   ▶ {fmt_t(t)} / {fmt_t(d)}")
            if time.monotonic() - started > max(api_dur, d or 0) * 2 + 600:
                raise Stalled("превышено время ожидания")
    finally:
        if method == "tab":
            try:
                await frame.evaluate(JS_STOP_TAB)
            except PWError:
                pass
            size = sink.close(rec_id)
        elif method == "loopback":
            loop_rec.stop()
            size = part.stat().st_size if part.exists() else 0
        if part and not finished and part.exists():
            part.unlink()

    # не уходим со страницы сразу: даём сайту отправить последние секунды просмотра,
    # иначе ролик может остаться «недосмотренным» (на сайте считается накопленное время)
    for _ in range(LINGER_SEC):
        if CANCEL.is_set():
            break
        await asyncio.sleep(1)
    if method == "none":
        log(f"   ✔ просмотрено до конца (реальное время {fmt_t(time.monotonic() - started)})")
        return None, last_t
    final = Path(str(part)[: -len(".part")])
    if final.exists():
        final.unlink()
    part.replace(final)
    log(f"   ✔ сохранено: {final.relative_to(ROOT)} ({size / 1e6:.1f} МБ, реальное время {fmt_t(time.monotonic() - started)})")
    return final, last_t


async def process_video(page, store, args, course, week, video, out_base, sink) -> tuple[Path, str]:
    methods = ["tab", "loopback"] if args.method == "auto" else [args.method]
    attempt = 0
    while True:
        method = methods[0]
        attempt += 1
        try:
            frame, st = await select_video(page, video)
            if method == "tab" and st.get("encrypted") and "loopback" in methods[1:]:
                log("   видео защищено DRM — переключаюсь на запись системного звука")
                methods.pop(0)
                continue
            path, _ = await watch(page, frame, video, method, out_base, sink, args)
            return path, method
        except SilentCapture:
            if len(methods) > 1:
                log("   плеер не отдаёт звук во вкладке — перезапускаю с записью системного звука")
                methods.pop(0)
            else:
                raise
        except (Stalled, PWError, RuntimeError) as e:
            if attempt >= 3:
                await dump_debug(page, "video-failed")
                raise
            log(f"   сбой ({str(e).splitlines()[0]}); перезапуск видео с начала")
        # перезагрузка страницы: сбрасывает плеер и перехват звука
        await open_week(page, store, args, course["id"], week)


# --------------------------------------------------------------------------- main

async def hide_window(page) -> None:
    """Уводит окно за край экрана. Не сворачиваем: свёрнутую вкладку Chrome считает скрытой,
    и плеер может вставать на паузу."""
    try:
        cdp = await page.context.new_cdp_session(page)
        w = await cdp.send("Browser.getWindowForTarget")
        await cdp.send("Browser.setWindowBounds", {"windowId": w["windowId"], "bounds": {"windowState": "normal"}})
        await cdp.send("Browser.setWindowBounds", {"windowId": w["windowId"], "bounds": {"left": -4000, "top": 0}})
    except Exception as e:  # noqa: BLE001
        log(f"(не удалось спрятать окно: {e})")


async def show_window(page) -> None:
    try:
        cdp = await page.context.new_cdp_session(page)
        w = await cdp.send("Browser.getWindowForTarget")
        await cdp.send("Browser.setWindowBounds", {"windowId": w["windowId"], "bounds": {"left": 80, "top": 40}})
        await page.bring_to_front()
    except Exception:  # noqa: BLE001
        pass


async def chrome_user_agent(p) -> str:
    """Обычный (не Headless) user-agent установленного Chrome — чтобы плеер не видел разницы."""
    b = await p.chromium.launch(channel="chrome", headless=True)
    major = b.version.split(".")[0]
    await b.close()
    return f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"


async def launch_browser(p, show: bool, mute: bool, headless: bool = False):
    """Chrome с отдельным профилем.
    headless=True — вообще без окна (самый «фоновый» режим);
    show=False — окно за краем экрана; mute=True — Chrome не выводит звук в колонки
    (запись из вкладки при этом работает)."""
    extra = [] if (show or headless) else ["--window-position=-4000,0"]
    if mute:
        extra.append("--mute-audio")
    ua = await chrome_user_agent(p) if headless else None
    return await p.chromium.launch_persistent_context(
        str(PROFILE_DIR),
        channel="chrome",
        headless=headless,
        user_agent=ua,
        viewport={"width": 1280, "height": 860},
        ignore_default_args=["--mute-audio", "--enable-automation"],
        args=[
            "--autoplay-policy=no-user-gesture-required",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=CalculateNativeWinOcclusion",
            "--window-size=1300,950",
            *extra,
        ],
    )


async def run(args) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    sink = ChunkSink()
    store = ApiStore()
    args._login_failed = False

    async with async_playwright() as p:
        if args.mute and args.method == "auto":
            args.method = "tab"  # при выключенном звуке системную запись делать не из чего
        ctx = await launch_browser(p, args.show, args.mute, getattr(args, "headless", False))
        await ctx.expose_binding("__lrChunk", sink.write)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        page.on("response", store.on_response)

        try:
            await ensure_logged_in(page, store, args)
            if args.login_only:
                log("Сессия сохранена в chrome-profile/. Готово.")
                return
            if not args.show:
                await hide_window(page)

            all_courses = store.courses.get("courses", [])
            interactive = sys.stdin.isatty() and not (args.course and args.weeks)

            async def ask(prompt: str) -> str:
                return (await asyncio.to_thread(input, prompt)).strip()

            async def ask_range(prompt: str, allowed: set[int] | None = None) -> set[int] | None:
                while True:
                    try:
                        nums = parse_weeks(await ask(prompt))
                    except ValueError:
                        print("  Не понял. Примеры: 6-16 | 3,5,7 | 14 | Enter = все")
                        continue
                    if nums and allowed is not None and not nums & allowed:
                        print("  Таких номеров нет, попробуйте ещё раз")
                        continue
                    return nums

            # ---- 1. какие курсы
            if args.course:
                wanted = [norm(c) for c in args.course]
                courses = [c for c in all_courses if any(
                    w == str(c["id"]) or w in norm(c["code"]) or w in norm(c["name"]) for w in wanted)]
            elif interactive:
                print("\nКурсы:")
                for i, c in enumerate(all_courses, 1):
                    print(f"  {i}. {norm(c['code']):<9} {c['name']} — {c.get('teacher', '')}")
                nums = await ask_range("\nКакие курсы? (1 | 1,2 | Enter = все): ", set(range(1, len(all_courses) + 1)))
                courses = [c for i, c in enumerate(all_courses, 1) if not nums or i in nums]
            else:
                courses = all_courses
            if not courses:
                raise SystemExit("Курсы не найдены (проверьте --course).")

            # ---- 2. какие недели в каждом курсе, и что в них лежит
            queue = []
            for course in courses:
                store.course.pop(course["id"], None)
                await page.goto(f"{BASE}/student/course-materials/{course['id']}/1", wait_until="domcontentloaded")
                if not await wait_until(lambda: course["id"] in store.course, 40):
                    log(f"! не загрузился курс {course['code']}")
                    continue
                weeks = store.course[course["id"]]["weeks"]
                if args.weeks:
                    week_filter = parse_weeks(args.weeks)
                elif interactive:
                    print(f"\n{norm(course['code'])} {course['name']} — недели:")
                    for w in weeks:
                        tag = "   ← текущая" if w.get("current") else ("" if w.get("unlocked") else "   (ещё закрыта)")
                        print(f"  {w['weekNumber']:>3}. {w['theme']}{tag}")
                    week_filter = await ask_range(
                        "С какой по какую неделю смотреть? (6-16 | 3,5,7 | 14 | Enter = все открытые): ",
                        {w["weekNumber"] for w in weeks})
                else:
                    week_filter = None
                log(f"Загружаю список видео {norm(course['code'])}…")
                for week in weeks:
                    if not week.get("unlocked") or (week_filter and week["weekNumber"] not in week_filter):
                        continue
                    wdata = await open_week(page, store, args, course["id"], week)
                    videos = [v for c in wdata.get("content", []) for v in (c.get("videos") or [])]
                    if args.videos:
                        pick = parse_weeks(args.videos)
                        for i, v in enumerate(videos, 1):
                            v["_skip"] = i not in pick
                    queue.append((course, week, wdata, videos))

            total = sum(float(v.get("durationSec") or 0) for *_, vs in queue for v in vs
                        if not v.get("_skip") and not is_done(v, state, args.method))
            print()
            for course, week, _, videos in queue:
                print(f"{norm(course['code'])}  Неделя {week['weekNumber']:>2} — {week['theme']}")
                for i, v in enumerate(videos, 1):
                    done = str(v["id"]) in state and (ROOT / state[str(v["id"])]["file"]).exists()
                    mark = "записано" if done else ("просмотрено на сайте" if v.get("completed") else "")
                    host = "" if "kinescope" in v["url"] else f"  [плеер не Kinescope: {v['url'].split('/')[2]}]"
                    print(f"      {i:>2}. {fmt_t(v.get('durationSec'))}  {v['title']}  {mark}{host}")
            print(f"\nОсталось записать: {fmt_t(total)} (запись идёт в реальном времени)\n")
            if args.list or not total:
                return
            if interactive:
                ans = await ask("Начать просмотр и запись? [Y/n]: ")
                if ans.lower() in ("n", "no", "н", "нет"):
                    return

            # ---- смотрим и пишем
            for course, week, wdata, videos in queue:
                todo = [v for v in videos if not v.get("_skip") and not is_done(v, state, args.method)]
                if not todo:
                    continue
                folder = OUT_DIR / safe_name(f"{norm(course['code'])} {course['name']}") / safe_name(
                    f"Неделя {week['weekNumber']:02d} — {week['theme']}")
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "week.json").write_text(json.dumps(wdata, ensure_ascii=False, indent=2), encoding="utf-8")
                await open_week(page, store, args, course["id"], week)
                for v in todo:
                    idx = videos.index(v) + 1
                    log(f"{norm(course['code'])} нед.{week['weekNumber']} — видео {idx}/{len(videos)} ({fmt_t(v.get('durationSec'))})")
                    out_base = folder / f"{idx:02d} - {safe_name(v['title'], 60)}"
                    try:
                        path, method = await process_video(page, store, args, course, week, v, out_base, sink)
                    except Exception as e:  # noqa: BLE001
                        log(f"   ✘ не удалось: {str(e).splitlines()[0]}")
                        continue
                    if path is None:  # режим «только просмотр»
                        continue
                    state[str(v["id"])] = {
                        "file": str(path.relative_to(ROOT)),
                        "method": method,
                        "course": norm(course["code"]),
                        "week": week["weekNumber"],
                        "title": v["title"],
                        "kinescope": v["url"],
                        "durationSec": v.get("durationSec"),
                        "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    save_state(state)
            log("Все выбранные видео обработаны.")
        finally:
            await ctx.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Смотрит лекции на uninet.kbtu.kz в реальном времени и пишет звук.")
    ap.add_argument("--course", action="append", help="код, id или часть названия курса (можно несколько раз)")
    ap.add_argument("--weeks", help="недели: 14 | 1-5 | 1,3,7-9 (по умолчанию все открытые)")
    ap.add_argument("--videos", help="только эти номера видео внутри недели: 5 | 1-3")
    ap.add_argument("--method", choices=["auto", "tab", "loopback", "none"], default="auto",
                    help="способ записи звука; none — только смотреть, без записи")
    ap.add_argument("--no-record", dest="method", action="store_const", const="none",
                    help="только смотреть видео, звук не записывать")
    ap.add_argument("--list", action="store_true", help="только показать список видео, ничего не записывать")
    ap.add_argument("--show", action="store_true", help="не сворачивать окно браузера")
    ap.add_argument("--monitor", action="store_true", help="слышать звук лекции во время записи (режим tab)")
    ap.add_argument("--mute", action="store_true", help="Chrome полностью без звука (только запись из вкладки)")
    ap.add_argument("--headless", action="store_true", help="Chrome вообще без окна")
    ap.add_argument("--login-only", action="store_true", help="только войти и сохранить сессию")
    ap.add_argument("--reset-password", action="store_true", help="заново ввести логин и пароль")
    ap.add_argument("--forget-password", action="store_true", help="удалить сохранённый логин и пароль")
    args = ap.parse_args()

    if args.forget_password:
        forget_credentials()
        print("Логин и пароль удалены из Диспетчера учётных данных.")
        return
    if args.reset_password:
        get_credentials(reset=True)
    try:
        asyncio.run(run(args))
    except LoginError as e:
        print(f"\n{e}")
    except KeyboardInterrupt:
        print("\nОстановлено. Недописанные файлы остались с расширением .part; при следующем запуске видео запишется заново.")


if __name__ == "__main__":
    main()
