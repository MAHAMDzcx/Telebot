"""بوت ترجمة المحاضرات (إنجليزي -> عربي) على تيليجرام.

الملفات:  bot.py (هذا الملف) · engine.py (الترجمة وبناء PDF) · store.py (قاعدة البيانات)
          texts.py (كل الرسائل والأزرار)
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    """يقرأ ملف .env بسيط (KEY=VALUE) بدون مكتبات إضافية."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(BASE_DIR / ".env")

from telegram import BotCommand, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update  # noqa: E402
from telegram.constants import ParseMode  # noqa: E402
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError  # noqa: E402
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler,  # noqa: E402
                          CommandHandler, ContextTypes, MessageHandler, filters)

import engine  # noqa: E402
import texts as T  # noqa: E402
from engine import Cancelled, Ctl, NoTextError, TranslationError  # noqa: E402
from store import Store  # noqa: E402


# ------------------------------------------------------------------ الإعدادات
def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


DATA_DIR = Path(os.environ.get("DATA_DIR") or BASE_DIR / "data")
DAILY_LIMIT = _int("DAILY_LIMIT", 5)              # ملفات يومياً للمجاني
FREE_PAGES = _int("FREE_PAGES", 30)               # صفحات لكل ملف للمجاني
VIP_PAGES = _int("VIP_PAGES", 60)                 # صفحات لكل جزء لـ VIP
MAX_FILE_MB = _int("MAX_FILE_MB", 20)             # حد تيليجرام لتنزيل ملفات البوت
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
WORKERS = max(1, _int("WORKERS", 1))
JOB_TTL = _int("JOB_TTL_HOURS", 3) * 3600         # مدة الاحتفاظ بالملف الأصلي لزر التكبير
TIMEZONE = os.environ.get("TIMEZONE", "Asia/Riyadh")
SUPPORT = os.environ.get("SUPPORT_USERNAME", "").strip()
FORCE_CHANNEL = os.environ.get("FORCE_CHANNEL", "").strip()
FORCE_CHANNEL_LINK = os.environ.get("FORCE_CHANNEL_LINK", "").strip()
ADMIN_IDS = {int(x) for x in re.findall(r"\d+", os.environ.get("ADMIN_IDS", ""))}
STATUS_RUNNING_EVERY = 5.0
STATUS_WAITING_EVERY = 20.0
DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

log = logging.getLogger("lecture-bot")


class RedactToken(logging.Filter):
    """يمنع ظهور توكن البوت في أي سجل."""
    PAT = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if self.PAT.search(msg):
                record.msg, record.args = self.PAT.sub("<token>", msg), ()
        except Exception:
            pass
        return True


# ------------------------------------------------------------------ الحالة
@dataclass
class Job:
    id: str
    user_id: int
    dir: Path
    file_name: str
    ext: str
    size_bytes: int
    src: Path
    pdf: Path | None = None
    pages: int = 0
    limit: int = FREE_PAGES
    split: str = "none"                # none | all | first
    parts: int = 1
    max_parts: int | None = None
    charge: int = 0                    # كم ملفاً خُصم من الرصيد
    settings: dict = field(default_factory=dict)
    chat_id: int = 0
    status_msg_id: int = 0
    state: str = "setup"               # setup|waiting|running|done|failed|cancelled
    ctl: Ctl = field(default_factory=Ctl)
    est: float = 30.0
    created: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0
    shared: bool = False               # يشارك مجلد ملف سابق (زر التكبير)
    part: tuple[int, int] = (1, 1)
    next_edit: float = 0.0
    last_text: str = ""

    @property
    def stem(self) -> str:
        return Path(self.file_name).stem or "file"


STORE: Store
QUEUE: asyncio.Queue
JOBS: dict[str, Job] = {}
WAITING: list[Job] = []
RUNNING: dict[str, Job] = {}


# ------------------------------------------------------------------ أدوات
def btn(text: str, data: str) -> Btn:
    return Btn(text, callback_data=data)


def kb(*rows: list[Btn]) -> Kb:
    return Kb([list(r) for r in rows])


def vip_button() -> Btn:
    if SUPPORT:
        return Btn("💎 اشتراك VIP", url=f"https://t.me/{SUPPORT.lstrip('@')}")
    return btn("💎 اشتراك VIP", "vip:info")


def remaining_quota(uid: int) -> int | None:
    """None = بلا حد (VIP)."""
    if STORE.is_vip(uid):
        return None
    return max(0, DAILY_LIMIT - STORE.used_today(uid))


def page_limit(uid: int) -> int:
    return VIP_PAGES if STORE.is_vip(uid) else FREE_PAGES


async def safe_edit(bot, chat_id: int, message_id: int, text: str,
                    markup: Kb | None = None) -> bool:
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id,
                                    parse_mode=ParseMode.HTML, reply_markup=markup)
        return True
    except RetryAfter as exc:
        await asyncio.sleep(min(exc.retry_after, 30))
        return False
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            log.debug("edit failed: %s", exc)
        return False
    except TelegramError as exc:
        log.debug("edit failed: %s", exc)
        return False


async def show(message, text: str, markup: Kb | None = None) -> None:
    """يعدّل رسالة الخطوة الحالية (عند ضغط زر)."""
    try:
        await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            log.debug("show failed: %s", exc)
    except RetryAfter as exc:
        await asyncio.sleep(min(exc.retry_after, 30))


async def reply(message, text: str, markup: Kb | None = None):
    return await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


def drop_job(job: Job, keep_dir: bool = False) -> None:
    JOBS.pop(job.id, None)
    if job in WAITING:
        WAITING.remove(job)
    if not keep_dir and not job.shared:
        shutil.rmtree(job.dir, ignore_errors=True)


def user_active_job(uid: int) -> Job | None:
    for j in JOBS.values():
        if j.user_id == uid and j.state in ("waiting", "running"):
            return j
    return None


def discard_setup_jobs(uid: int) -> None:
    for j in list(JOBS.values()):
        if j.user_id == uid and j.state == "setup":
            drop_job(j)


# ------------------------------------------------------------------ الاشتراك
async def is_subscribed(bot, uid: int) -> bool:
    if not FORCE_CHANNEL:
        return True
    try:
        member = await bot.get_chat_member(FORCE_CHANNEL, uid)
    except TelegramError as exc:       # البوت ليس مشرفاً في القناة: لا نقفل الجميع
        log.warning("subscription check unavailable: %s", exc)
        return True
    if member.status == "restricted":
        return bool(getattr(member, "is_member", True))
    return member.status in ("member", "administrator", "creator")


def sub_keyboard() -> Kb:
    link = FORCE_CHANNEL_LINK or (f"https://t.me/{FORCE_CHANNEL.lstrip('@')}"
                                  if FORCE_CHANNEL.startswith("@") else "")
    rows = []
    if link:
        rows.append([Btn("📢 اشترك في القناة", url=link)])
    rows.append([btn("✅ تحققت من الاشتراك", "sub:check")])
    return kb(*rows)


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user, msg = update.effective_user, update.effective_message
    if user is None or msg is None:
        return False
    STORE.touch_user(user.id, user.username, user.first_name)
    if STORE.is_banned(user.id):
        await reply(msg, T.BANNED)
        return False
    if not await is_subscribed(context.bot, user.id):
        await reply(msg, T.SUB_REQUIRED, sub_keyboard())
        return False
    return True


# ------------------------------------------------------------ لوحات الخطوات
def kb_cancel(job: Job) -> list[Btn]:
    return [btn("إلغاء ❌", f"cx:{job.id}")]


def kb_split(job: Job) -> Kb:
    return kb([btn("نعم، قسّم الملف تلقائياً 🪄", f"sp:{job.id}:y")],
              [btn(f"لا، ترجم أول {job.limit} صفحة فقط", f"sp:{job.id}:n")],
              kb_cancel(job))


def kb_prev(job: Job) -> Kb:
    return kb([btn("ترجم بنفس الإعدادات السابقة ✅", f"ps:{job.id}:same")],
              [btn("ترجم بإعدادات جديدة ⚙️", f"ps:{job.id}:new")],
              kb_cancel(job))


def kb_mode(job: Job) -> Kb:
    rows = [[btn(label, f"md:{job.id}:{key}")] for key, label in T.MODE_BUTTONS.items()]
    return kb(*rows, kb_cancel(job))


def kb_size(job: Job) -> Kb:
    sizes = [btn(str(n), f"sz:{job.id}:{n}") for n in T.SIZES]
    rows = [sizes[i:i + 4] for i in range(0, len(sizes), 4)]
    rows.append([btn("تلقائي 🪄", f"sz:{job.id}:auto"), btn("حجم مخصص ✏️", f"sz:{job.id}:custom")])
    rows.append(kb_cancel(job))
    return kb(*rows)


def kb_color(job: Job) -> Kb:
    items = [btn(f"{emoji} {name}", f"cl:{job.id}:{key}") for key, (name, _, emoji) in T.COLORS.items()]
    items.append(btn("🎲 عشوائي", f"cl:{job.id}:random"))
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    rows.append(kb_cancel(job))
    return kb(*rows)


def kb_status(job: Job) -> Kb:
    return kb([btn("إلغاء الترجمة", f"qc:{job.id}")])


# --------------------------------------------------------------- قائمة الانتظار
def waiting_list() -> list[Job]:
    return [j for j in WAITING if j.state == "waiting"]


def queue_numbers(job: Job) -> tuple[int, int, int, float]:
    waiting = waiting_list()
    idx = waiting.index(job) if job in waiting else 0
    pos = idx + len(RUNNING) + 1
    total = len(waiting) + len(RUNNING)
    now = time.time()
    sec = sum(max(0.0, j.est - (now - j.started)) for j in RUNNING.values())
    sec += sum(j.est for j in waiting[:idx])
    return pos, max(total, pos), pos - 1, sec / WORKERS


def work_pages(job: Job) -> int:
    if job.pdf is None or job.pages <= 0:
        return 5
    if job.split == "none":
        return job.pages
    return min(job.pages, job.parts * job.limit)


def render_status(job: Job) -> tuple[str, Kb | None]:
    if job.state == "waiting":
        pos, total, ahead, start = queue_numbers(job)
        return T.queued(job.file_name, job.size_bytes, pos, total, ahead,
                        start, start + job.est), kb_status(job)
    frac = job.ctl.fraction
    elapsed = time.time() - job.started
    remaining = elapsed * (1 - frac) / frac if frac >= 0.08 else max(0.0, job.est - elapsed)
    return T.running(job.file_name, frac, job.ctl.label, elapsed, remaining, job.part), kb_status(job)


async def enqueue(app: Application, job: Job, message) -> None:
    job.chat_id = message.chat_id
    job.status_msg_id = message.message_id
    job.state = "waiting"
    job.est = max(10.0, work_pages(job) * STORE.get_avg_sec_per_page())
    STORE.consume(job.user_id, job.charge)
    WAITING.append(job)
    await QUEUE.put(job)
    text, markup = render_status(job)
    job.last_text = text
    job.next_edit = time.time() + STATUS_WAITING_EVERY
    await show(message, text, markup)


async def status_loop(app: Application) -> None:
    while True:
        await asyncio.sleep(2.0)
        try:
            now = time.time()
            for job in list(RUNNING.values()) + waiting_list():
                every = STATUS_RUNNING_EVERY if job.state == "running" else STATUS_WAITING_EVERY
                if now < job.next_edit:
                    continue
                job.next_edit = now + every
                text, markup = render_status(job)
                if text != job.last_text:
                    job.last_text = text
                    await safe_edit(app.bot, job.chat_id, job.status_msg_id, text, markup)
                    await asyncio.sleep(0.1)
        except Exception:
            log.exception("status loop")


# ------------------------------------------------------------------ العامل
def result_keyboard(job: Job, vip: bool) -> Kb:
    rows = []
    if not vip:
        rows.append([vip_button()])
    rows.append([btn("🔍 تكبير حجم الترجمة", f"en:{job.id}")])
    return kb(*rows)


async def send_part(bot, job: Job, path: Path, filename: str, caption: str, markup: Kb) -> bool:
    if path.stat().st_size > 49 * 1024 * 1024:
        await bot.send_message(job.chat_id, "الملف الناتج أكبر من 50 ميجا ولا يمكن إرساله عبر تيليجرام.")
        return False
    for attempt in range(3):
        try:
            with open(path, "rb") as f:
                await bot.send_document(job.chat_id, document=f, filename=filename,
                                        caption=caption, parse_mode=ParseMode.HTML,
                                        reply_markup=markup)
            return True
        except RetryAfter as exc:
            await asyncio.sleep(min(exc.retry_after + 1, 60))
        except TelegramError as exc:
            if attempt == 2:
                raise
            log.warning("send_document retry: %s", exc)
            await asyncio.sleep(2)
    return False


async def run_job(app: Application, job: Job) -> None:
    bot = app.bot
    uid = job.user_id
    job.state = "running"
    job.started = time.time()
    job.next_edit = 0.0
    delivered, skipped, failed_msg, outcome = 0, [], None, "done"
    out_dir = job.dir / "out"
    try:
        shutil.rmtree(out_dir, ignore_errors=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        if job.pdf is None:
            if job.ext not in {".docx", ".pptx", ".txt"}:
                raise TranslationError(T.NO_SOFFICE)
            plan = [(job.src, 0, 0)]
        else:
            plan = await asyncio.to_thread(engine.split_pdf, job.pdf, job.dir, job.limit,
                                           job.split == "first", job.max_parts)
        total = len(plan)
        vip = STORE.is_vip(uid)
        for i, (part, a, b) in enumerate(plan):
            job.ctl.begin_part(i, total)
            job.part = (i + 1, total)
            out = out_dir / f"out{i + 1}.pdf"
            try:
                if job.pdf is None:
                    await asyncio.to_thread(engine.process_text_only, part, out,
                                            job.settings, job.ctl)
                else:
                    await asyncio.to_thread(engine.translate_pdf_part, part, out,
                                            job.settings, job.ctl)
            except NoTextError:
                if total == 1:
                    raise
                skipped.append(i + 1)
                continue
            job.ctl.set(1.0, "الإرسال")
            took = time.time() - job.started
            name = (f"{job.stem}_translated.pdf" if total == 1
                    else f"{job.stem}_part{i + 1}_({a}-{b})_translated.pdf")
            left = None if vip else max(0, DAILY_LIMIT - STORE.used_today(uid))
            caption = T.done_caption(name, took, left, DAILY_LIMIT)
            if total > 1:
                caption += f"\n🧩 الجزء {i + 1} من {total}"
            if job.pdf is None:
                caption += "\n\n" + T.TEXT_ONLY_NOTE
            if await send_part(bot, job, out, name, caption, result_keyboard(job, vip)):
                delivered += 1
                if delivered == 1:
                    await bot.send_message(job.chat_id, T.notes(SUPPORT),
                                           parse_mode=ParseMode.HTML)
            out.unlink(missing_ok=True)
        if delivered == 0:
            raise NoTextError
        if skipped:
            await bot.send_message(job.chat_id, T.PARTS_SKIPPED.format(
                parts="، ".join(map(str, skipped))))
    except Cancelled:
        outcome, failed_msg = "cancelled", T.CANCELLED_JOB
    except NoTextError:
        outcome, failed_msg = "failed", T.SCANNED
    except TranslationError as exc:
        outcome, failed_msg = "failed", str(exc)
    except Exception:
        log.exception("job %s failed", job.id)
        outcome, failed_msg = "failed", T.GENERIC_ERROR
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)

    took = time.time() - job.started
    job.finished = time.time()
    if outcome == "done":
        job.state = "done"
        STORE.update_avg_sec_per_page(took, work_pages(job))
        try:
            await bot.delete_message(job.chat_id, job.status_msg_id)
        except TelegramError:
            pass
    else:
        job.state = outcome
        STORE.refund(uid, max(0, job.charge - delivered))
        await safe_edit(bot, job.chat_id, job.status_msg_id, failed_msg or T.GENERIC_ERROR)
        drop_job(job)
    STORE.log_job(job.id, uid, job.file_name, job.pages, job.parts,
                  job.settings.get("mode", ""), outcome, took)


async def worker(app: Application, wid: int) -> None:
    while True:
        job = await QUEUE.get()
        try:
            if job.state != "waiting":
                continue
            if job in WAITING:
                WAITING.remove(job)
            RUNNING[job.id] = job
            try:
                await run_job(app, job)
            finally:
                RUNNING.pop(job.id, None)
        except Exception:
            log.exception("worker %s", wid)
        finally:
            QUEUE.task_done()


async def cleanup_loop() -> None:
    while True:
        try:
            now = time.time()
            for job in list(JOBS.values()):
                if job.state in ("done",) and now - job.finished > JOB_TTL:
                    drop_job(job)
                elif job.state == "setup" and now - job.created > 1800:
                    drop_job(job)
            jobs_dir = DATA_DIR / "jobs"
            live = {str(j.dir) for j in JOBS.values()}
            if jobs_dir.is_dir():
                for d in jobs_dir.iterdir():
                    if str(d) not in live and now - d.stat().st_mtime > JOB_TTL:
                        shutil.rmtree(d, ignore_errors=True)
        except Exception:
            log.exception("cleanup")
        await asyncio.sleep(900)


# ------------------------------------------------------------- خطوات التدفق
async def go_settings(job: Job, message) -> None:
    saved = STORE.get_settings(job.user_id)
    if saved:
        await show(message, T.previous_settings(saved), kb_prev(job))
    else:
        await show(message, T.choose_mode(), kb_mode(job))


async def after_upload(job: Job, message) -> None:
    job.limit = page_limit(job.user_id)
    if job.pdf is not None and job.pages > job.limit:
        remaining = remaining_quota(job.user_id)
        parts = math.ceil(job.pages / job.limit)
        allowed = parts if remaining is None else min(parts, remaining)
        await show(message, T.too_many_pages(job.pages, job.limit, parts, allowed,
                                             STORE.is_vip(job.user_id)), kb_split(job))
    else:
        job.split = "none"
        await go_settings(job, message)


async def finalize(app: Application, job: Job, message) -> None:
    uid = job.user_id
    parts = 1
    if job.pdf is not None and job.pages > job.limit and job.split == "all":
        parts = math.ceil(job.pages / job.limit)
    remaining = remaining_quota(uid)
    if remaining is not None:
        if remaining <= 0:
            await show(message, T.daily_limit_reached(STORE.used_today(uid), DAILY_LIMIT),
                       kb([vip_button()]))
            drop_job(job)
            return
        parts = min(parts, remaining)
    job.parts, job.max_parts, job.charge = parts, parts, parts
    job.settings.setdefault("boost", 0)
    STORE.save_settings(uid, {k: job.settings[k] for k in ("mode", "size", "color") if k in job.settings})
    await enqueue(app, job, message)


def pick_color(key: str) -> str:
    if key == "random":
        return random.choice(list(T.COLORS.values()))[1]
    return T.COLORS[key][1]


# ------------------------------------------------------------------ الأوامر
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await gate(update, context):
        return
    uid, msg = update.effective_user.id, update.effective_message
    if not STORE.is_onboarded(uid):
        await reply(msg, T.howto(DAILY_LIMIT, FREE_PAGES, MAX_FILE_MB, SUPPORT))
        STORE.set_onboarded(uid)
    await reply(msg, T.welcome(DAILY_LIMIT, FREE_PAGES, MAX_FILE_MB))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await gate(update, context):
        await reply(update.effective_message, T.howto(DAILY_LIMIT, FREE_PAGES, MAX_FILE_MB, SUPPORT))


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await gate(update, context):
        return
    uid = update.effective_user.id
    until = STORE.vip_until(uid)
    days = max(1, math.ceil((until - time.time()) / 86400)) if until > time.time() else None
    await reply(update.effective_message,
                T.status_text(STORE.used_today(uid), DAILY_LIMIT, days, STORE.get_settings(uid)))


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await gate(update, context):
        return
    saved = STORE.get_settings(update.effective_user.id)
    if not saved:
        await reply(update.effective_message,
                    "⚙️ ما عندك إعدادات محفوظة بعد. تنحفظ تلقائياً بعد أول ترجمة.")
        return
    await reply(update.effective_message,
                "⚙️ <b>إعداداتك المحفوظة</b>\n\n" + T.settings_summary(saved),
                kb([btn("🗑 حذف الإعدادات المحفوظة", "set:clear")]))


async def vip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await gate(update, context):
        return
    contact = f"للاشتراك تواصل مع: {T.esc(SUPPORT)}" if SUPPORT else "تواصل مع مشرف البوت للاشتراك."
    markup = kb([vip_button()]) if SUPPORT else None
    await reply(update.effective_message, T.VIP_INFO.format(contact=contact), markup)


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid, msg = update.effective_user.id, update.effective_message
    context.user_data.pop("await_size", None)
    job = user_active_job(uid)
    if job:
        await cancel_job(context.application, job)
        return
    discard_setup_jobs(uid)
    await reply(msg, T.CANCELLED_SETUP)


# ---------------------------------------------------------------- استقبال الملف
async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await gate(update, context):
        return
    msg, uid = update.effective_message, update.effective_user.id
    doc = msg.document
    file_name = doc.file_name or "file.pdf"
    ext = Path(file_name).suffix.lower()
    if ext not in engine.SUPPORTED:
        await reply(msg, T.UNSUPPORTED)
        return
    if doc.file_size and doc.file_size > MAX_FILE_BYTES:
        await reply(msg, T.TOO_BIG.format(mb=MAX_FILE_MB))
        return
    if user_active_job(uid):
        await reply(msg, T.BUSY_USER)
        return
    remaining = remaining_quota(uid)
    if remaining is not None and remaining <= 0:
        await reply(msg, T.daily_limit_reached(STORE.used_today(uid), DAILY_LIMIT), kb([vip_button()]))
        return

    discard_setup_jobs(uid)
    context.user_data.pop("await_size", None)
    status = await reply(msg, T.DOWNLOADING)
    job_id = secrets.token_hex(4)
    job_dir = DATA_DIR / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    job = Job(id=job_id, user_id=uid, dir=job_dir, file_name=file_name, ext=ext,
              size_bytes=doc.file_size or 0, src=job_dir / f"input{ext}",
              chat_id=msg.chat_id, status_msg_id=status.message_id)
    try:
        tg_file = await doc.get_file()
        await tg_file.download_to_drive(job.src)
        job.size_bytes = job.src.stat().st_size
        job.pdf, job.pages = await asyncio.to_thread(engine.inspect_source, job.src, job_dir)
        if job.pdf is not None and not await asyncio.to_thread(engine.has_latin_text, job.pdf):
            raise NoTextError
    except NoTextError:
        await show(status, T.SCANNED)
        shutil.rmtree(job_dir, ignore_errors=True)
        return
    except TranslationError as exc:
        await show(status, str(exc))
        shutil.rmtree(job_dir, ignore_errors=True)
        return
    except BadRequest as exc:
        too_big = "too big" in str(exc).lower()
        await show(status, T.TOO_BIG.format(mb=MAX_FILE_MB) if too_big else T.BAD_FILE)
        shutil.rmtree(job_dir, ignore_errors=True)
        return
    except Exception:
        log.exception("inspect failed")
        await show(status, T.BAD_FILE)
        shutil.rmtree(job_dir, ignore_errors=True)
        return

    JOBS[job.id] = job
    await after_upload(job, status)


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await gate(update, context):
        await reply(update.effective_message, T.HINT_PHOTO)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await gate(update, context):
        return
    msg, uid = update.effective_message, update.effective_user.id
    job_id = context.user_data.get("await_size")
    job = JOBS.get(job_id) if job_id else None
    if job and job.user_id == uid and job.state == "setup":
        raw = (msg.text or "").strip().translate(DIGITS)
        if not raw.isdigit() or not (T.SIZE_MIN <= int(raw) <= T.SIZE_MAX):
            await reply(msg, T.SIZE_BAD.format(a=T.SIZE_MIN, b=T.SIZE_MAX))
            return
        context.user_data.pop("await_size", None)
        job.settings["size"] = int(raw)
        await reply(msg, T.choose_color(), kb_color(job))
        return
    await reply(msg, T.HINT_SEND_FILE)


# ------------------------------------------------------------------ الأزرار
async def cancel_job(app: Application, job: Job) -> None:
    if job.state == "waiting":
        if job in WAITING:
            WAITING.remove(job)
        job.state = "cancelled"
        STORE.refund(job.user_id, job.charge)
        await safe_edit(app.bot, job.chat_id, job.status_msg_id, T.CANCELLED_JOB)
        drop_job(job)
    elif job.state == "running":
        job.ctl.cancel()


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    data = q.data or ""
    uid = q.from_user.id
    app = context.application

    async def alert(text: str) -> None:
        try:
            await q.answer(text, show_alert=True)
        except TelegramError:
            pass

    if data == "sub:check":
        if await is_subscribed(context.bot, uid):
            await q.answer()
            await show(q.message, T.SUB_OK)
        else:
            await alert(T.SUB_FAIL)
        return
    if data == "vip:info":
        contact = f"للاشتراك تواصل مع: {SUPPORT}" if SUPPORT else "تواصل مع مشرف البوت للاشتراك."
        await alert("💎 VIP: ترجمة غير محدودة وملفات أكبر.\n" + contact)
        return
    if data == "set:clear":
        STORE.clear_settings(uid)
        await q.answer("تم حذف الإعدادات المحفوظة")
        await show(q.message, "🗑 تم حذف إعداداتك المحفوظة.")
        return

    kind, _, rest = data.partition(":")
    job_id, _, arg = rest.partition(":")
    job = JOBS.get(job_id)
    if job is None:
        await alert(T.EXPIRED)
        try:
            await q.message.edit_reply_markup(None)
        except TelegramError:
            pass
        return
    if job.user_id != uid:
        await alert(T.NOT_YOURS)
        return
    await q.answer()
    msg = q.message

    if kind == "cx":                                  # إلغاء قبل الدخول للقائمة
        if job.state == "setup":
            context.user_data.pop("await_size", None)
            drop_job(job)
            await show(msg, T.CANCELLED_SETUP)
        return
    if kind == "qc":                                  # إلغاء ترجمة في الانتظار أو التنفيذ
        await cancel_job(app, job)
        return
    if kind == "en":                                  # تكبير حجم الترجمة
        await enlarge(app, job, msg, context)
        return

    if job.state != "setup":
        return
    if kind == "sp":
        job.split = "all" if arg == "y" else "first"
        await go_settings(job, msg)
    elif kind == "ps":
        saved = STORE.get_settings(uid)
        if arg == "same" and saved:
            job.settings = dict(saved)
            await finalize(app, job, msg)
        else:
            await show(msg, T.choose_mode(), kb_mode(job))
    elif kind == "md":
        if arg not in T.MODES:
            return
        job.settings = {"mode": arg, "size": "auto", "color": "auto"}
        if arg == "smart":
            await finalize(app, job, msg)
        else:
            await show(msg, T.choose_size(), kb_size(job))
    elif kind == "sz":
        if arg == "custom":
            context.user_data["await_size"] = job.id
            await show(msg, T.SIZE_PROMPT.format(a=T.SIZE_MIN, b=T.SIZE_MAX), kb(kb_cancel(job)))
            return
        if arg == "auto":
            job.settings["size"] = "auto"
        elif arg.isdigit() and int(arg) in T.SIZES:
            job.settings["size"] = int(arg)
        else:
            return
        await show(msg, T.choose_color(), kb_color(job))
    elif kind == "cl":
        if arg != "random" and arg not in T.COLORS:
            return
        job.settings["color"] = pick_color(arg)
        await finalize(app, job, msg)


async def enlarge(app: Application, job: Job, message, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = job.user_id
    if job.state != "done" or not job.dir.is_dir():
        await message.reply_text("انتهت صلاحية الملف الأصلي، أعد إرساله لتترجمه من جديد.")
        return
    if user_active_job(uid):
        await reply(message, T.BUSY_USER)
        return
    settings = dict(job.settings)
    boost = float(settings.get("boost", 0) or 0) + 3
    base = 12.0 if settings.get("size", "auto") in (None, "auto") else float(settings["size"])
    if base + boost > T.SIZE_MAX:
        await reply(message, "وصلت لأقصى حجم مسموح للترجمة.")
        return
    settings["boost"] = boost
    new = Job(id=secrets.token_hex(4), user_id=uid, dir=job.dir, file_name=job.file_name,
              ext=job.ext, size_bytes=job.size_bytes, src=job.src, pdf=job.pdf, pages=job.pages,
              limit=job.limit, split=job.split, parts=job.parts, max_parts=job.max_parts,
              charge=0, settings=settings, shared=True)
    try:
        os.utime(job.dir)
    except OSError:
        pass
    JOBS[new.id] = new
    status = await reply(message, T.DOWNLOADING)
    await enqueue(app, new, status)


# ------------------------------------------------------------------- الإدارة
def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user and update.effective_user.id in ADMIN_IDS:
            return await func(update, context)
    return wrapper


@admin_only
async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    s = STORE.stats()
    await reply(update.effective_message,
                "📈 <b>إحصائيات البوت</b>\n\n"
                f"👥 المستخدمون: {s['users']} (جديد اليوم {s['new_today']}، نشط اليوم {s['active_today']})\n"
                f"💎 VIP فعّال: {s['vip']}\n"
                f"📄 ملفات مترجمة: {s['jobs_total']} (اليوم {s['jobs_today']})\n"
                f"📑 صفحات مترجمة: {s['pages_total']}\n"
                f"⚠️ فشل اليوم: {s['failed_today']}\n"
                f"⏳ بالانتظار: {len(waiting_list())} · قيد التنفيذ: {len(RUNNING)}\n"
                f"⏱ متوسط الثواني لكل صفحة: {STORE.get_avg_sec_per_page():.1f}")


@admin_only
async def addvip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    if len(args) != 2 or not args[0].isdigit() or not args[1].isdigit():
        await reply(update.effective_message, "الاستخدام: /addvip <معرف_المستخدم> <عدد_الأيام>")
        return
    until = STORE.add_vip(int(args[0]), int(args[1]))
    await reply(update.effective_message,
                f"✅ تم تفعيل VIP للمستخدم {args[0]} لمدة {args[1]} يوم "
                f"(حتى {time.strftime('%Y-%m-%d', time.localtime(until))}).")


@admin_only
async def delvip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit():
        await reply(update.effective_message, "الاستخدام: /delvip <معرف_المستخدم>")
        return
    STORE.del_vip(int(args[0]))
    await reply(update.effective_message, f"✅ أُلغي VIP للمستخدم {args[0]}.")


@admin_only
async def ban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit():
        await reply(update.effective_message, "الاستخدام: /ban <معرف_المستخدم>  أو  /unban <معرف_المستخدم>")
        return
    banned = update.effective_message.text.startswith("/ban")
    STORE.set_banned(int(args[0]), banned)
    await reply(update.effective_message, ("⛔ تم حظر " if banned else "✅ تم فك الحظر عن ") + args[0])


@admin_only
async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    source = msg.reply_to_message
    text = " ".join(context.args or []).strip()
    if source is None and not text:
        await reply(msg, "الاستخدام: /broadcast <النص>  أو رُدّ على رسالة بـ /broadcast")
        return
    ids = STORE.user_ids()
    await reply(msg, f"📣 بدأ الإرسال إلى {len(ids)} مستخدم...")
    ok = bad = 0
    for uid in ids:
        try:
            if source is not None:
                await context.bot.copy_message(uid, source.chat_id, source.message_id)
            else:
                await context.bot.send_message(uid, text)
            ok += 1
        except RetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
        except (Forbidden, BadRequest):
            bad += 1
        except TelegramError:
            bad += 1
        await asyncio.sleep(0.05)
    await reply(msg, f"✅ تم الإرسال: {ok} · تعذّر: {bad}")


# ------------------------------------------------------------------- التشغيل
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled error", exc_info=context.error)


async def post_init(app: Application) -> None:
    global QUEUE
    QUEUE = asyncio.Queue()
    try:
        await app.bot.set_my_commands([
            BotCommand("start", "بدء الاستخدام"),
            BotCommand("help", "طريقة الاستخدام"),
            BotCommand("status", "رصيدي اليومي وإعداداتي"),
            BotCommand("settings", "إعداداتي المحفوظة"),
            BotCommand("vip", "اشتراك VIP"),
            BotCommand("cancel", "إلغاء العملية الحالية"),
        ])
    except TelegramError as exc:
        log.warning("set_my_commands failed: %s", exc)
    tasks = [asyncio.create_task(worker(app, i)) for i in range(WORKERS)]
    tasks += [asyncio.create_task(status_loop(app)), asyncio.create_task(cleanup_loop())]
    app.bot_data["tasks"] = tasks
    log.info("bot ready: workers=%s daily=%s free_pages=%s", WORKERS, DAILY_LIMIT, FREE_PAGES)


def get_token() -> str:
    token = os.environ.get("BOT_TOKEN", "").strip()
    if token:
        return token
    try:
        token = input("Enter the bot token (from @BotFather): ").strip()
    except EOFError:
        raise SystemExit("لا توجد قيمة BOT_TOKEN. أضفها في ملف .env أو في متغيرات البيئة.")
    if not re.fullmatch(r"\d{6,}:[A-Za-z0-9_-]{30,}", token):
        raise SystemExit("القيمة المدخلة لا تشبه توكن بوت تيليجرام.")
    return token


def main() -> None:
    global STORE
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactToken())
    for noisy in ("httpx", "httpcore", "telegram.ext", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "jobs").mkdir(exist_ok=True)
    engine.init_font()
    STORE = Store(DATA_DIR / "bot.db", TIMEZONE)
    token = get_token()

    app = (ApplicationBuilder().token(token)
           .concurrent_updates(True)
           .connect_timeout(30).read_timeout(60).write_timeout(180).pool_timeout(30)
           .post_init(post_init).build())
    for name, func in (("start", start_cmd), ("help", help_cmd), ("status", status_cmd),
                       ("settings", settings_cmd), ("vip", vip_cmd), ("cancel", cancel_cmd),
                       ("stats", stats_cmd), ("addvip", addvip_cmd), ("delvip", delvip_cmd),
                       ("ban", ban_cmd), ("unban", ban_cmd), ("broadcast", broadcast_cmd)):
        app.add_handler(CommandHandler(name, func))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
