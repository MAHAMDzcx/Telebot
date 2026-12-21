"""محرك الترجمة: استخراج النص، الترجمة عبر جوجل، وبناء ملف PDF مترجم.

لا يعتمد هذا الملف على تيليجرام إطلاقاً، فيمكن اختباره وحده.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import arabic_reshaper
import requests  # يأتي مع deep-translator
from deep_translator import GoogleTranslator
from docx import Document as DocxDocument
from pptx import Presentation
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

try:
    import pymupdf as fitz
except ImportError:  # الإصدارات القديمة
    import fitz

try:
    from bidi.algorithm import get_display
except ImportError:  # إصدارات python-bidi الأحدث
    from bidi import get_display

log = logging.getLogger("engine")

BASE_DIR = Path(__file__).resolve().parent
FONT_PATH = os.environ.get("FONT_PATH") or str(BASE_DIR / "fonts" / "Amiri-Regular.ttf")
FONT_NAME = "ArabicMain"

SUPPORTED = {".pdf", ".docx", ".doc", ".pptx", ".ppt", ".odt", ".odp", ".rtf", ".txt"}
MAX_CHARS = 200_000                 # حد النسخة النصية
MAX_UNIQUE_WORDS = 3000
MAX_PAGES = 150                     # لكل جزء مترجم
MAX_TOTAL_PAGES = int(os.environ.get("MAX_TOTAL_PAGES", "250"))
MIN_INTERVAL = float(os.environ.get("MIN_INTERVAL", "1.0"))   # ثواني بين طلبات المترجمات البطيئة
FALLBACK_MAX_CHARS = 2000           # البديل (MyMemory) بطيء وحصته صغيرة: للنصوص القصيرة فقط
BATCH_CHARS = 4500                  # حد جوجل 5000 حرف للطلب
BATCH_MAX_ITEMS = 40                # دفعات أصغر = تقدم أدق
MAX_PAGE_HEIGHT = 14000             # نقطة PDF بعد إضافة الفراغات
CHUNK_CHARS = 4000
LINE_H = 1.25
IMAGE_EDGE = 14.0                   # قطع يقع أقرب من هذا لحافة صورة يُرفع فوقها
LATIN = re.compile(r"[A-Za-z]")
_soffice_lock = threading.Lock()


class NoTextError(Exception):
    """الملف ما فيه نص إنجليزي قابل للاستخراج."""


class TranslationError(Exception):
    """خطأ يُعرض للمستخدم كما هو."""


class Cancelled(Exception):
    """المستخدم ألغى الترجمة."""


# ------------------------------------------------------------ التحكم والتقدم
class Ctl:
    """يربط خيط المعالجة بالبوت: إلغاء + نسبة التقدم + اسم المرحلة."""

    def __init__(self) -> None:
        self.cancel_event = threading.Event()
        self.abort_event = threading.Event()
        self.error: Exception | None = None
        self.offset = 0.0
        self.scale = 1.0
        self._f = 0.0
        self.label = ""
        self._lock = threading.Lock()

    @property
    def fraction(self) -> float:
        return max(0.0, min(1.0, self.offset + self.scale * self._f))

    def begin_part(self, index: int, total: int) -> None:
        self.offset = index / total
        self.scale = 1.0 / total
        self._f = 0.0

    def set(self, fraction: float, label: str | None = None) -> None:
        with self._lock:
            self._f = max(self._f, min(1.0, fraction))
            if label:
                self.label = label

    def cancel(self) -> None:
        self.cancel_event.set()

    def check(self) -> None:
        if self.cancel_event.is_set() or self.abort_event.is_set():
            raise Cancelled


# ------------------------------------------------------------------ استخراج
def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def extract_paragraphs(src: Path) -> list[str]:
    ext = src.suffix.lower()
    paras: list[str] = []
    if ext == ".pdf":
        with fitz.open(src) as pdf:
            for page in pdf:
                for block in page.get_text("blocks"):
                    if block[6] != 0:  # تجاهل الصور
                        continue
                    text = re.sub(r"-\n(?=[a-z])", "", block[4])
                    paras.append(_clean(text))
    elif ext == ".docx":
        paras = [_clean(p.text) for p in DocxDocument(src).paragraphs]
    elif ext == ".pptx":
        for slide in Presentation(src).slides:
            for shape_ in slide.shapes:
                if shape_.has_text_frame:
                    for p in shape_.text_frame.paragraphs:
                        paras.append(_clean("".join(r.text for r in p.runs)))
    elif ext == ".txt":
        raw = src.read_bytes().decode("utf-8", errors="replace")
        paras = [_clean(x) for x in re.split(r"\n\s*\n", raw)]
    paras = [p for p in paras if p]
    if sum(len(p) for p in paras) > MAX_CHARS:
        raise TranslationError("الملف كبير جداً (أكثر من 200,000 حرف).")
    return paras


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


# ------------------------------------------------------------------ الترجمة
# عدة مترجمات بالتتابع: إذا تعطل واحد (حجب/حد طلبات) ننتقل للتالي تلقائياً.
#   bing      مترجم Edge المجاني (يقبل مصفوفة نصوص فتبقى الأسطر متطابقة)
#   gtx       بوابة جوجل الثانية translate.googleapis.com
#   google    مكتبة deep-translator (الأكثر تعرضاً للحجب على السيرفرات)
#   mymemory  بديل أخير للنصوص القصيرة فقط
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0")
BACKEND_ORDER = [x.strip() for x in
                 os.environ.get("TRANSLATORS", "bing,gtx,google,mymemory").split(",") if x.strip()]
INTERVALS = {"bing": 0.25, "gtx": 0.7}        # غيرها تستخدم MIN_INTERVAL
DEAD_SECONDS = 90                              # مدة تجنب مترجم فشل
TRANSLATE_WORKERS = int(os.environ.get("TRANSLATE_WORKERS", "2"))
_slot_lock = threading.Lock()
_cache_lock = threading.Lock()
_slots: dict[str, float] = {}
_dead: dict[str, float] = {}
_last_ok = ""
_cache: dict[str, str] = {}
_bing_lock = threading.Lock()
_bing_state = {"token": "", "exp": 0.0}


class BackendError(Exception):
    pass


def _throttle(name: str) -> None:
    interval = INTERVALS.get(name, MIN_INTERVAL)
    with _slot_lock:
        now = time.monotonic()
        slot = max(now, _slots.get(name, 0.0))
        _slots[name] = slot + interval
    delay = slot - now
    if delay > 0:
        time.sleep(delay)


def _joined(fn, lines: list[str]) -> list[str]:
    """مترجم يقبل نصاً واحداً: نجمع الأسطر بـ \n ونقسمها، وعند عدم التطابق ننصّف."""
    if len(lines) == 1:
        return [fn(lines[0])]
    parts = fn("\n".join(lines)).split("\n")
    if len(parts) == len(lines):
        return parts
    mid = len(lines) // 2
    return _joined(fn, lines[:mid]) + _joined(fn, lines[mid:])


def _bing_token(force: bool = False) -> str:
    with _bing_lock:
        if force or not _bing_state["token"] or time.time() > _bing_state["exp"]:
            r = requests.get("https://edge.microsoft.com/translate/auth",
                             headers={"User-Agent": UA}, timeout=15)
            r.raise_for_status()
            token = r.text.strip()
            if len(token) < 50:
                raise BackendError("bing: bad token")
            _bing_state.update(token=token, exp=time.time() + 480)
        return _bing_state["token"]


def _via_bing(lines: list[str]) -> list[str]:
    for attempt in (0, 1):
        token = _bing_token(force=attempt == 1)
        r = requests.post("https://api.cognitive.microsofttranslator.com/translate",
                          params={"api-version": "3.0", "from": "en", "to": "ar"},
                          headers={"Authorization": f"Bearer {token}", "User-Agent": UA,
                                   "Content-Type": "application/json; charset=UTF-8"},
                          json=[{"Text": t} for t in lines], timeout=30)
        if r.status_code == 401 and attempt == 0:
            continue
        r.raise_for_status()
        out = [item["translations"][0]["text"] for item in r.json()]
        if len(out) != len(lines):
            raise BackendError("bing: count mismatch")
        return out
    raise BackendError("bing: unauthorized")


def _gtx_once(text: str) -> str:
    r = requests.post("https://translate.googleapis.com/translate_a/single",
                      params={"client": "gtx", "sl": "en", "tl": "ar", "dt": "t"},
                      data={"q": text}, headers={"User-Agent": UA}, timeout=20)
    r.raise_for_status()
    data = r.json()
    return "".join(seg[0] for seg in data[0] if seg and seg[0])


def _google_once(text: str) -> str:
    return GoogleTranslator(source="en", target="ar").translate(text) or ""


def _mymemory_chunks(text: str, max_bytes: int = 450) -> list[str]:
    """MyMemory يقبل نحو 500 بايت للطلب؛ نترك هامش أمان."""
    chunks: list[str] = []
    current: list[str] = []
    for word in text.split():
        if len(word.encode("utf-8")) > max_bytes:
            word = word[:100]
        candidate = " ".join(current + [word])
        if current and len(candidate.encode("utf-8")) > max_bytes:
            chunks.append(" ".join(current))
            current = [word]
        else:
            current.append(word)
    if current:
        chunks.append(" ".join(current))
    return chunks


def _translate_mymemory_text(text: str, ctl: Ctl) -> str:
    """يحافظ على الأسطر (سطر لكل وحدة)."""
    out_lines: list[str] = []
    for line in text.split("\n"):
        pieces = []
        for segment in _mymemory_chunks(line):
            ctl.check()
            _throttle("mymemory")
            resp = requests.get("https://api.mymemory.translated.net/get",
                                params={"q": segment, "langpair": "en|ar"}, timeout=20)
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("quotaFinished") or payload.get("responseStatus") != 200:
                raise BackendError("mymemory: quota finished or rejected")
            result = (payload.get("responseData") or {}).get("translatedText", "").strip()
            if not result:
                raise BackendError("mymemory: empty result")
            pieces.append(result)
        out_lines.append(" ".join(pieces))
    return "\n".join(out_lines)


def _run_backend(name: str, lines: list[str], ctl: Ctl) -> list[str]:
    if name == "bing":
        return _via_bing(lines)
    if name == "gtx":
        return _joined(_gtx_once, lines)
    if name == "google":
        return _joined(_google_once, lines)
    if name == "mymemory":
        if sum(len(x) for x in lines) > FALLBACK_MAX_CHARS:
            raise BackendError("mymemory: text too long")
        return _joined(lambda t: _translate_mymemory_text(t, ctl), lines)
    raise BackendError(f"unknown translator {name}")


def _translate_lines(lines: list[str], ctl: Ctl) -> list[str]:
    global _last_ok
    for _ in range(5):                        # جولات انتظار إذا تعطلت كل المترجمات
        now = time.monotonic()
        for name in BACKEND_ORDER:
            if _dead.get(name, 0.0) > now:
                continue
            ctl.check()
            _throttle(name)
            ctl.check()
            try:
                out = _run_backend(name, lines, ctl)
            except Cancelled:
                raise
            except Exception as exc:
                _dead[name] = time.monotonic() + DEAD_SECONDS
                log.warning("translator %s failed: %s", name, str(exc)[:160])
                continue
            if name != _last_ok:
                log.info("translator in use: %s", name)
                _last_ok = name
            return out
        wait = min([_dead.get(n, 0.0) for n in BACKEND_ORDER] or [0.0]) - time.monotonic()
        ctl.set(0.0, "المترجمات مشغولة، انتظار قصير")
        for _ in range(int(max(1.0, min(wait, 20.0)))):
            ctl.check()
            time.sleep(1)
    raise TranslationError("تعذر الوصول لأي مترجم من هذا السيرفر الآن. جرّب بعد قليل.")


def _startup_selftest() -> None:
    """يطبع في الكونسول أي مترجم يعمل من هذا السيرفر."""
    for name in BACKEND_ORDER:
        t0 = time.time()
        try:
            out = _run_backend(name, ["Hello world"], Ctl())
            log.info("selftest %s: OK %.1fs -> %s", name, time.time() - t0, out[0][:30])
        except Exception as exc:
            log.warning("selftest %s: FAIL %s", name, str(exc)[:200])


def _pack_batches(items: list[str]) -> list[list[str]]:
    batches: list[list[str]] = []
    cur: list[str] = []
    size = 0
    for it in items:
        n = len(it) + 1
        if cur and (size + n > BATCH_CHARS or len(cur) >= BATCH_MAX_ITEMS):
            batches.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += n
    if cur:
        batches.append(cur)
    return batches


def _translate_batch(batch: list[str], ctl: Ctl) -> None:
    sent = [re.sub(r"\s+", " ", b) for b in batch]
    results = _translate_lines(sent, ctl)
    with _cache_lock:
        for key, val in zip(batch, results):
            _cache[key] = val.strip()


def translate_many(items: list[str], ctl: Ctl, workers: int | None = None,
                   span: tuple[float, float] = (0.0, 0.8)) -> dict[str, str]:
    workers = workers or TRANSLATE_WORKERS
    uniq = list(dict.fromkeys(items))
    with _cache_lock:
        if len(_cache) > 50_000:
            _cache.clear()
        todo = [x for x in uniq if x not in _cache]
    batches = _pack_batches(todo)
    ctl.set(span[0] + 0.01, "الترجمة")
    if batches:
        total = len(todo)
        state = {"done": 0}
        lock = threading.Lock()

        def run(batch: list[str]) -> None:
            ctl.check()
            try:
                _translate_batch(batch, ctl)
            except Cancelled:
                raise
            except Exception as exc:
                with lock:
                    if ctl.error is None:
                        ctl.error = exc
                ctl.abort_event.set()
                raise
            with lock:
                state["done"] += len(batch)
                ctl.set(span[0] + (span[1] - span[0]) * state["done"] / total, "الترجمة")

        try:
            with ThreadPoolExecutor(workers) as ex:
                list(ex.map(run, batches))
        except Exception:
            if ctl.error is not None:
                raise ctl.error
            raise
    ctl.set(span[1], "الترجمة")
    with _cache_lock:
        return {x: _cache[x] for x in uniq}


def _pack_chunks(text: str) -> list[str]:
    chunks, cur = [], ""
    pieces: list[str] = []
    for s in split_sentences(text):
        while len(s) > CHUNK_CHARS:          # جملة طويلة جداً
            pieces.append(s[:CHUNK_CHARS])
            s = s[CHUNK_CHARS:]
        pieces.append(s)
    for s in pieces:
        if cur and len(cur) + len(s) + 1 > CHUNK_CHARS:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks


def translate_paragraphs_full(paras: list[str], ctl: Ctl,
                              span: tuple[float, float] = (0.0, 0.8)) -> list[str]:
    plan = [_pack_chunks(p) for p in paras]
    flat = [c for chunks in plan for c in chunks]
    table = translate_many(flat, ctl, span=span)
    return [" ".join(table[c] for c in chunks) for chunks in plan]


# ------------------------------------- نسخة نصية (إعادة بناء المستند بدون تخطيط)
class PdfWriter:
    MARGIN = 50

    def __init__(self, path: Path, size: float, color):
        self.c = canvas.Canvas(str(path), pagesize=A4)
        self.w, self.h = A4
        self.size = size
        self.color = color
        self.y = self.h - self.MARGIN

    def _line_height(self, size):
        return size * 1.6

    def _ensure(self, size):
        if self.y - self._line_height(size) < self.MARGIN:
            self.c.showPage()
            self.y = self.h - self.MARGIN

    @staticmethod
    def _display(line: str) -> str:
        return get_display(arabic_reshaper.reshape(line))

    def _wrap(self, text: str, size: float) -> list[str]:
        max_w = self.w - 2 * self.MARGIN
        lines, cur = [], ""
        for word in text.split():
            cand = f"{cur} {word}".strip()
            if cur and pdfmetrics.stringWidth(arabic_reshaper.reshape(cand), FONT_NAME, size) > max_w:
                lines.append(cur)
                cur = word
            else:
                cur = cand
        if cur:
            lines.append(cur)
        return lines

    def rtl(self, text: str):
        for line in self._wrap(text, self.size):
            self._ensure(self.size)
            self.y -= self._line_height(self.size)
            self.c.setFont(FONT_NAME, self.size)
            self.c.setFillColor(self.color)
            self.c.drawRightString(self.w - self.MARGIN, self.y, self._display(line))

    def ltr(self, text: str, size: float, color):
        for line in self._wrap(text, size):
            self._ensure(size)
            self.y -= self._line_height(size)
            self.c.setFont(FONT_NAME, size)
            self.c.setFillColor(color)
            self.c.drawString(self.MARGIN, self.y, line)

    def word_row(self, en: str, ar: str):
        self._ensure(self.size)
        self.y -= self._line_height(self.size)
        self.c.setFont(FONT_NAME, self.size)
        self.c.setFillColor(HexColor("#4b5563"))
        self.c.drawString(self.MARGIN, self.y, en)
        self.c.setFillColor(self.color)
        self.c.drawRightString(self.w - self.MARGIN, self.y, self._display(ar))

    def gap(self, pts: float = 8):
        self.y -= pts

    def save(self):
        self.c.save()


def style_of(s: dict) -> tuple[str, object, float, object]:
    """يحوّل إعدادات المستخدم إلى (نمط المحرك، الحجم، الزيادة، اللون)."""
    mode = {"smart": "full", "line": "sentence", "word": "word",
            "paragraph": "paragraph"}.get(s.get("mode", "smart"), "full")
    return mode, s.get("size", "auto"), float(s.get("boost", 0) or 0), s.get("color", "auto")


def process_text_only(src: Path, out_pdf: Path, s: dict, ctl: Ctl) -> None:
    mode, size_opt, boost, color_opt = style_of(s)
    base = 12.0 if size_opt in (None, "auto") else float(size_opt)
    size = max(6.0, min(72.0, base + boost))
    color = HexColor("#000000" if color_opt in (None, "auto") else color_opt)

    ctl.set(0.02, "استخراج النص")
    paras = extract_paragraphs(src)
    if not paras:
        raise NoTextError
    w = PdfWriter(out_pdf, size, color)

    if mode == "full":
        for ar in translate_paragraphs_full(paras, ctl, span=(0.0, 0.95)):
            w.rtl(ar)
            w.gap(10)

    elif mode == "paragraph":
        en_size = max(9.0, size - 2)
        for en, ar in zip(paras, translate_paragraphs_full(paras, ctl, span=(0.0, 0.95))):
            w.ltr(en, en_size, HexColor("#374151"))
            w.rtl(ar)
            w.gap(10)

    elif mode == "sentence":
        per_para = [split_sentences(p) for p in paras]
        table = translate_many([x for group in per_para for x in group], ctl, span=(0.0, 0.95))
        en_size = max(9.0, size - 4)
        for group in per_para:
            for sent in group:
                w.ltr(sent, en_size, HexColor("#6b7280"))
                w.rtl(table[sent])
                w.gap(6)
            w.gap(8)

    elif mode == "word":
        seen: dict[str, None] = {}
        for p in paras:
            for m in re.finditer(r"[A-Za-z][A-Za-z'\-]*", p):
                if translatable_word(m.group(0)):
                    seen.setdefault(m.group(0).lower(), None)
        words = list(seen)[:MAX_UNIQUE_WORDS]
        table = translate_many(words, ctl, span=(0.0, 0.95))
        for word in words:
            w.word_row(word, table[word])
    ctl.set(0.98, "بناء الملف")
    w.save()


# ---------------------------- ترجمة بين الأسطر: العربي فوق الإنجليزي الأصلي
def shape(text: str) -> str:
    return get_display(arabic_reshaper.reshape(text))


def hex_rgb(h: str) -> tuple[float, float, float]:
    return tuple(int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))


def core_word(w: str) -> str:
    return re.sub(r"^[^A-Za-z]+|[^A-Za-z]+$", "", w).lower()


SKIP_WORDS = {"the", "a", "an", "eq", "fig", "atm", "psi", "dyn", "torr", "hg", "pa",
              "mm", "cm", "kg", "ft", "tl", "ph"}


def translatable_word(raw: str) -> bool:
    """يستبعد ما لا ينفع ترجمته كلمة بكلمة: الرموز والمتغيرات (P, fM, P2)، المختصرات
    (FM, ATM, H.W.)، الوحدات، والأدوات (the, a) التي تُترجم إلى "ال" وحدها."""
    core = re.sub(r"^[^A-Za-z]+|[^A-Za-z]+$", "", raw)
    if len(core) < 2 or core.lower() in SKIP_WORDS:
        return False
    if not re.fullmatch(r"[A-Za-z][A-Za-z'’\-]*", core):      # أرقام/نقاط/رموز داخل الكلمة
        return False
    if core.isupper():                                          # مختصر مثل FM, ATM
        return False
    if any(c.isupper() for c in core[1:]):                      # متغير مثل fM, pH
        return False
    return True


def to_pdf(src: Path, workdir: Path) -> Path | None:
    exe = os.environ.get("SOFFICE_PATH") or shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        return None
    workdir.mkdir(parents=True, exist_ok=True)
    with _soffice_lock:  # ليبر أوفيس ما يحب التشغيل المتوازي
        try:
            subprocess.run([exe, "--headless", "--convert-to", "pdf",
                            "--outdir", str(workdir), str(src)],
                           check=True, timeout=180, capture_output=True)
        except (subprocess.SubprocessError, OSError):
            return None
    pdf = workdir / f"{src.stem}.pdf"
    return pdf if pdf.is_file() else None


def wrap_logical(font, text: str, width: float, size: float) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        cand = f"{cur} {word}".strip()
        if cur and font.text_length(shape(cand), size) > width:
            lines.append(cur)
            cur = word
        else:
            cur = cand
    if cur:
        lines.append(cur)
    return lines


def bg_color(pix, x: float, y: float) -> tuple[float, float, float]:
    xi = min(max(int(x), 0), pix.width - 1)
    yi = min(max(int(y), 0), pix.height - 1)
    r, g, b = tuple(pix.pixel(xi, yi))[:3]
    return (r / 255, g / 255, b / 255)


def page_line_rects(page) -> list:
    rects = []
    for b in page.get_text("dict")["blocks"]:
        if b.get("type") == 0:
            for ln in b["lines"]:
                rects.append(fitz.Rect(ln["bbox"]))
    return rects


def page_font_size(page, default: float = 11.0) -> float:
    """حجم الترجمة التلقائي: نحو 80% من الحجم الشائع للنص الإنجليزي في الصفحة."""
    sizes: list[float] = []
    try:
        for b in page.get_text("dict")["blocks"]:
            if b.get("type") == 0:
                for ln in b["lines"]:
                    for sp in ln["spans"]:
                        n = len(sp["text"].strip())
                        if n:
                            sizes.extend([sp["size"]] * min(n, 50))
    except Exception:
        return default
    if not sizes:
        return default
    sizes.sort()
    return max(7.0, min(16.0, sizes[len(sizes) // 2] * 0.8))


def auto_page_color(pix) -> tuple[float, float, float]:
    """لون تلقائي يتباين مع خلفية الصفحة: أزرق على الفاتح وأصفر على الداكن."""
    total, count = 0.0, 0
    try:
        for i in range(1, 20):
            for j in range(1, 20):
                r, g, b = tuple(pix.pixel(pix.width * i // 20, pix.height * j // 20))[:3]
                total += 0.299 * r + 0.587 * g + 0.114 * b
                count += 1
    except Exception:
        return hex_rgb("#1a56db")
    return hex_rgb("#ffd166") if count and total / count < 110 else hex_rgb("#1a56db")


def safe_cut(y: float, line_rects: list, image_rects: list | tuple = ()) -> float:
    """قطع أفقي قبل y مباشرة بدون المرور وسط أي سطر نص، وبدون قطع صورة قرب حافتها العليا."""
    cut = y - 0.5
    for _ in range(20):
        moved = False
        hit = [r for r in line_rects if r.y0 + 0.5 < cut < r.y1 - 0.5]
        if hit:
            cut = min(r.y0 for r in hit) - 0.5
            moved = True
        for im in image_rects:
            if im.y0 + 0.5 < cut < im.y0 + IMAGE_EDGE and im.width > 8:
                cut = im.y0 - 0.5
                moved = True
        if not moved:
            break
    return max(cut, 0.0)


def draw_placement(page, font, gap_rect, pl, color, occupied=None) -> None:
    if pl["kind"] == "block":
        size, rect = pl["size"], pl["rect"]
        for i, line in enumerate(pl["lines"]):
            txt = shape(line)
            w = font.text_length(txt, size)
            x = max(rect.x1 - w, 2.0)
            base = gap_rect.y0 + size * 0.95 + i * size * LINE_H
            page.insert_text((x, base), txt, fontname="ar", fontsize=size, color=color)
    else:
        rect, size = pl["rect"], pl["size"]
        txt = shape(pl["text"])
        w = font.text_length(txt, size)
        if w > rect.width and w > 0:
            size = max(6.0, size * rect.width / w)
            w = font.text_length(txt, size)
        x = max(rect.x0 + (rect.width - w) / 2, 1.0)
        if occupied is not None:                  # لا نكتب كلمة فوق كلمة أخرى
            if any(x < b + 1 and x + w > a - 1 for a, b in occupied):
                return
            occupied.append((x, x + w))
        page.insert_text((x, gap_rect.y0 + size), txt,
                         fontname="ar", fontsize=size, color=color)


def interlinear_pdf(src: Path, out_pdf: Path, s: dict, ctl: Ctl) -> None:
    """الترجمة العربية تُكتب في فراغ جديد فوق كل وحدة إنجليزية،
    والمحتوى الأصلي يُنسخ بدون أي تعديل."""
    mode, size_opt, boost, color_opt = style_of(s)
    auto_size = size_opt in (None, "auto")
    base_size = 12.0 if auto_size else float(size_opt)
    auto_color = color_opt in (None, "auto")
    base_color = hex_rgb("#1a56db" if auto_color else color_opt)

    font = fitz.Font(fontfile=FONT_PATH)
    doc = fitz.open(src)
    out = fitz.open()
    try:
        if doc.page_count > MAX_PAGES:
            raise TranslationError(f"الملف أكثر من {MAX_PAGES} صفحة.")

        ctl.set(0.01, "استخراج النص")
        plan = []
        for page in doc:
            ctl.check()
            if page.rotation:            # الصفحات المدوّرة تُنسخ كما هي
                plan.append([])
                continue
            if mode == "word":
                items = [(fitz.Rect(w[:4]), w[4], (w[5], w[6]))
                         for w in page.get_text("words")]
            else:
                items = [(fitz.Rect(b[:4]),
                          _clean(re.sub(r"-\n(?=[a-z])", "", b[4])), None)
                         for b in page.get_text("blocks") if b[6] == 0]
            plan.append([(r, t, k) for r, t, k in items if LATIN.search(t)])
        if not any(plan):
            raise NoTextError

        flat = [t for page_items in plan for _, t, _ in page_items]
        if mode == "word":
            keys = list(dict.fromkeys(core_word(t) for t in flat if translatable_word(t)))
            table = translate_many([k for k in keys[:MAX_UNIQUE_WORDS] if k], ctl)
            translated = [[table[c]] if translatable_word(t) and (c := core_word(t)) in table
                          else None for t in flat]
        elif mode == "sentence":
            sents = [split_sentences(t) for t in flat]
            table = translate_many([x for g in sents for x in g], ctl)
            translated = [[table[x] for x in g] for g in sents]
        else:
            translated = [[x] for x in translate_paragraphs_full(flat, ctl)]
        it = iter(translated)

        for pno, page in enumerate(doc):
            ctl.check()
            ctl.set(0.8 + 0.2 * pno / max(1, doc.page_count), "بناء الملف")
            items = plan[pno]
            if not items:
                out.insert_pdf(doc, from_page=pno, to_page=pno)
                continue

            W, H = page.rect.width, page.rect.height
            pix = page.get_pixmap(alpha=False)
            size = (page_font_size(page) if auto_size else base_size) + boost
            size = max(4.0, min(size, 90.0))
            color = auto_page_color(pix) if auto_color else base_color
            line_rects = page_line_rects(page)
            try:
                image_rects = [fitz.Rect(i["bbox"]) for i in page.get_image_info()
                               if i.get("bbox")]
            except Exception:
                image_rects = []
            raw = []                                   # (cut, height, placement)
            row_top: dict = {}
            word_pl = []

            for rect, _, key in items:
                units = next(it)
                if units is None:
                    continue
                if mode == "word":
                    row_top[key] = min(row_top.get(key, rect.y0), rect.y0)
                    word_pl.append((key, {"kind": "word", "rect": rect,
                                          "text": units[0], "size": size}))
                else:
                    lines = [ln for u in units
                             for ln in wrap_logical(font, u, max(rect.width, 20), size)]
                    h = len(lines) * size * LINE_H + 2
                    raw.append((safe_cut(rect.y0, line_rects, image_rects), h,
                                {"kind": "block", "rect": rect,
                                 "lines": lines, "size": size}))
            for key, pl in word_pl:
                raw.append((safe_cut(row_top[key], line_rects, image_rects), size * 1.35, pl))

            if not raw:
                out.insert_pdf(doc, from_page=pno, to_page=pno)
                continue

            raw.sort(key=lambda x: x[0])
            gaps: list[dict] = []
            for cut, h, pl in raw:
                if gaps and cut - gaps[-1]["cut"] < 3:
                    gaps[-1]["h"] = max(gaps[-1]["h"], h)
                    gaps[-1]["pl"].append(pl)
                else:
                    gaps.append({"cut": cut, "h": h, "pl": [pl]})

            new_h = H + sum(g["h"] for g in gaps)
            if new_h > MAX_PAGE_HEIGHT:
                raise TranslationError(
                    f"الصفحة {pno + 1} صارت طويلة جداً بعد إضافة الترجمة، جرب حجم خط أصغر.")
            new = out.new_page(width=W, height=new_h)
            new.insert_font(fontname="ar", fontfile=FONT_PATH)

            bounds = [0.0] + [g["cut"] for g in gaps] + [H]
            dest_y = 0.0
            drawn: list = []
            for k in range(len(bounds) - 1):
                if k >= 1:
                    g = gaps[k - 1]
                    gap_rect = fitz.Rect(0, dest_y, W, dest_y + g["h"])
                    new.draw_rect(gap_rect, color=None,
                                  fill=bg_color(pix, 2, bounds[k] - 1))
                    drawn.append((gap_rect, g))
                    dest_y += g["h"]
                clip = fitz.Rect(0, bounds[k], W, bounds[k + 1])
                if clip.height > 0.1:
                    new.show_pdf_page(fitz.Rect(0, dest_y, W, dest_y + clip.height),
                                      doc, pno, clip=clip)
                    dest_y += clip.height

            # الصور التي مرّ بها فراغ من العمق (نص بجانبها): نرسمها كاملة بدون تقطيع،
            # ويبقى تحتها فراغ أبيض بمقدار الفراغات
            try:
                for im in image_rects:
                    if (im.width < 8 or im.height < 8 or im.width > 0.9 * W
                            or im.width * im.height > 0.4 * W * H):
                        continue
                    inside = [g for g in gaps
                              if im.y0 + IMAGE_EDGE <= g["cut"] <= im.y1 - IMAGE_EDGE]
                    if not inside:
                        continue
                    top = im.y0 + sum(g["h"] for g in gaps if g["cut"] <= im.y0 + 1)
                    full_bottom = im.y1 + sum(g["h"] for g in gaps if g["cut"] < im.y1 - 1)
                    new.draw_rect(fitz.Rect(im.x0, top, im.x1, full_bottom), color=None,
                                  fill=bg_color(pix, max(im.x0 - 3, 1), max(im.y0 - 1, 1)))
                    new.show_pdf_page(fitz.Rect(im.x0, top, im.x1, top + im.height),
                                      doc, pno, clip=im)
            except Exception:
                log.warning("image repair skipped on page %s", pno + 1, exc_info=True)

            # الترجمة العربية آخراً حتى لا يغطيها شيء
            for gap_rect, g in drawn:
                occupied: list = []
                for pl in sorted(g["pl"], key=lambda p: -p["rect"].width):
                    draw_placement(new, font, gap_rect, pl, color, occupied)

        ctl.set(0.99, "حفظ الملف")
        out.save(out_pdf, garbage=4, deflate=True)
    finally:
        out.close()
        doc.close()


# ----------------------------------------------------- فحص الملف وتقسيمه
def init_font() -> None:
    if not Path(FONT_PATH).is_file():
        raise SystemExit(f"الخط العربي غير موجود في {FONT_PATH}")
    pdfmetrics.registerFont(TTFont(FONT_NAME, FONT_PATH))
    # تشخيص: اختبار المترجمات في الخلفية وطباعة النتيجة في الكونسول
    threading.Thread(target=_startup_selftest, daemon=True).start()


def inspect_source(src: Path, workdir: Path) -> tuple[Path | None, int]:
    """يرجع (مسار PDF، عدد الصفحات). إذا ما قدرنا نحوّل الصيغة لـ PDF
    (لا يوجد LibreOffice) يرجع (None, 0) وتُستخدم النسخة النصية."""
    work = src
    if src.suffix.lower() != ".pdf":
        work = to_pdf(src, workdir / "conv")
        if work is None:
            return None, 0
    with fitz.open(work) as d:
        if d.needs_pass:
            raise TranslationError("الملف محمي بكلمة سر، أزل الحماية وأعد الإرسال.")
        n = d.page_count
    if n == 0:
        raise NoTextError
    if n > MAX_TOTAL_PAGES:
        raise TranslationError(f"الملف أكثر من {MAX_TOTAL_PAGES} صفحة، وهذا أقصى حد مسموح.")
    return work, n


def has_latin_text(pdf: Path, sample_pages: int = 12) -> bool:
    """فحص سريع: هل في نص إنجليزي قابل للاستخراج؟ (يكشف الملفات الممسوحة ضوئياً)"""
    with fitz.open(pdf) as d:
        step = max(1, d.page_count // sample_pages)
        for i in range(0, d.page_count, step):
            if LATIN.search(d[i].get_text("text")):
                return True
    return False


def split_pdf(pdf: Path, workdir: Path, chunk: int, first_only: bool = False,
              max_parts: int | None = None) -> list[tuple[Path, int, int]]:
    """يقسم الملف إلى أجزاء. يرجع [(المسار، أول صفحة، آخر صفحة)] بترقيم يبدأ من 1."""
    with fitz.open(pdf) as d:
        n = d.page_count
        if n <= chunk:
            return [(pdf, 1, n)]
        ranges = [(a, min(a + chunk, n) - 1) for a in range(0, n, chunk)]
        if first_only:
            ranges = ranges[:1]
        if max_parts is not None:
            ranges = ranges[:max(1, max_parts)]
        parts = []
        for i, (a, b) in enumerate(ranges, 1):
            part = fitz.open()
            part.insert_pdf(d, from_page=a, to_page=b)
            path = workdir / f"part{i}.pdf"
            part.save(path)
            part.close()
            parts.append((path, a + 1, b + 1))
    return parts


def translate_pdf_part(part: Path, out_pdf: Path, s: dict, ctl: Ctl) -> None:
    """نقطة الدخول لترجمة ملف PDF حسب النمط المختار."""
    if s.get("mode") == "paragraph":
        process_text_only(part, out_pdf, s, ctl)
    else:
        interlinear_pdf(part, out_pdf, s, ctl)
