"""كل رسائل البوت وأزرارها في مكان واحد (HTML parse mode)."""
from __future__ import annotations

import html

MODES = {
    "smart": "الترجمة الذكية",
    "line": "الترجمة سطراً بسطر",
    "word": "الترجمة كلمة بكلمة",
    "paragraph": "الترجمة فقرة بفقرة",
}
MODE_BUTTONS = {
    "smart": "الترجمة الذكية (مجاني)",
    "line": "الترجمة سطراً بسطر (مجاني)",
    "word": "الترجمة كلمة بكلمة (مجاني)",
    "paragraph": "الترجمة فقرة بفقرة (مجاني)",
}
SIZES = [8, 10, 12, 14, 16, 20, 24, 32]
SIZE_MIN, SIZE_MAX = 3, 72

# اسم اللون -> (hex, رمز). "random" يُحسم عند الاختيار، "auto" للترجمة الذكية فقط
COLORS = {
    "red": ("أحمر", "#c81e1e", "🔴"),
    "blue": ("أزرق", "#1a56db", "🔵"),
    "orange": ("برتقالي", "#ea580c", "🟠"),
    "green": ("أخضر", "#057a55", "🟢"),
    "gray": ("رمادي", "#4b5563", "⚪"),
    "purple": ("بنفسجي", "#7c3aed", "🟣"),
    "black": ("أسود", "#000000", "⚫"),
}


def esc(s: object) -> str:
    return html.escape(str(s), quote=False)


def fmt_dur(sec: float) -> str:
    sec = max(0, int(round(sec)))
    if sec < 60:
        return f"{sec} ثانية"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m} دقيقة" + (f" و{s} ثانية" if s else "")
    h, m = divmod(m, 60)
    return f"{h} ساعة" + (f" و{m} دقيقة" if m else "")


def fmt_mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} ميجابايت"


def bar(fraction: float, width: int = 10) -> str:
    done = int(round(max(0.0, min(1.0, fraction)) * width))
    return "▓" * done + "░" * (width - done)


def color_name(hex_or_auto: str) -> str:
    if hex_or_auto in (None, "auto"):
        return "تلقائي"
    for name, hx, _ in COLORS.values():
        if hx == hex_or_auto:
            return name
    return hex_or_auto


def size_name(s: dict) -> str:
    size = s.get("size", "auto")
    base = "تلقائي" if size in (None, "auto") else str(size)
    boost = s.get("boost") or 0
    return base + (f" (+{boost:g})" if boost else "")


def settings_summary(s: dict) -> str:
    return (f"• النمط: {MODES.get(s.get('mode'), 'الترجمة الذكية')}\n"
            f"• المحرك: الترجمة عبر جوجل\n"
            f"• حجم الخط: {size_name(s)}\n"
            f"• اللون: {color_name(s.get('color', 'auto'))}")


# ------------------------------------------------------------------ الترحيب
def howto(daily: int, pages: int, mb: int, support: str) -> str:
    return (
        "📖 <b>طريقة الاستخدام</b>\n\n"
        f"1️⃣ أرسل ملف PDF أو وورد أو باوربوينت (حتى {mb} ميجابايت).\n"
        "2️⃣ انتظر اكتمال الترجمة (قد تستغرق بضع دقائق).\n"
        "3️⃣ استلم الملف المترجم.\n\n"
        f"📊 الحد المجاني: {daily} ملفات يومياً، حتى {pages} صفحة لكل ملف.\n\n"
        "💎 للحصول على ترجمة غير محدودة اضغط /vip."
        + (f"\n🛟 للدعم: {esc(support)}" if support else "")
    )


def welcome(daily: int, pages: int, mb: int) -> str:
    return (
        "👋 <b>أهلاً بك في بوت الترجمة!</b>\n\n"
        f"📄 يمكنك ترجمة <b>{daily}</b> ملفات يومياً، حتى <b>{pages}</b> صفحة لكل ملف.\n\n"
        f"📥 الرفع المجاني: ملف PDF (الحد الأقصى يصل إلى {mb} ميجابايت).\n\n"
        "✨ ترجمة سعيدة!"
    )


SUB_REQUIRED = ("🔒 <b>الاشتراك مطلوب</b>\n\nللاستفادة من البوت اشترك أولاً في القناة، "
                "ثم اضغط «تحققت من الاشتراك».")
SUB_OK = "✅ تم التحقق من اشتراكك بنجاح.\n\n📎 يمكنك الآن إرسال ملف PDF للترجمة."
SUB_FAIL = "لم أجدك مشتركاً بعد، اشترك ثم أعد المحاولة."

HINT_SEND_FILE = "📎 أرسل لي ملفاً للترجمة (PDF أو وورد أو باوربوينت)، أو اضغط /help لمعرفة الطريقة."
HINT_PHOTO = "🖼 أرسل المحاضرة كـ <b>ملف</b> (مستند) وليس كصورة. والبوت لا يترجم الصور."
UNSUPPORTED = "⚠️ الصيغ المدعومة: PDF, DOCX, DOC, PPTX, PPT, ODT, ODP, RTF, TXT."
BANNED = "⛔ تم إيقاف حسابك عن استخدام البوت."
BUSY_USER = ("⏳ لديك ملف قيد الترجمة حالياً. انتظر حتى ينتهي، أو ألغِه من رسالة الحالة، "
             "ثم أرسل الملف التالي.")
EXPIRED = "انتهت صلاحية هذا الطلب، أعد إرسال الملف."
NOT_YOURS = "هذا الطلب ليس لك."
CANCELLED_SETUP = "❎ تم الإلغاء. أرسل ملفاً جديداً متى ما حبيت."
CANCELLED_JOB = "❎ تم إلغاء الترجمة، وأُعيد الملف إلى رصيدك اليومي."
DOWNLOADING = "⏳ جاري استلام الملف وفحصه..."
SCANNED = ("🔍 ما لقيت نصاً إنجليزياً قابلاً للاستخراج في الملف.\n"
           "إذا كان PDF ممسوحاً ضوئياً (صور) فهو يحتاج OCR وهذا غير مدعوم حالياً.")
TOO_BIG = "📦 الملف أكبر من {mb} ميجابايت، وهذا حد تيليجرام للبوتات."
GENERIC_ERROR = "😔 صار خطأ أثناء المعالجة. تأكد أن الملف سليم وجرب مرة ثانية."
BAD_FILE = "😔 ما قدرت أفتح الملف. تأكد أنه سليم وغير تالف وجرب مرة ثانية."
NO_SOFFICE = "تحويل هذي الصيغة يحتاج LibreOffice وهو غير متوفر. أرسل الملف بصيغة PDF."
TEXT_ONLY_NOTE = "ℹ️ هذي نسخة نصية بدون التنسيق الأصلي لأن LibreOffice غير متوفر."
SIZE_PROMPT = "✏️ اكتب الآن رقم حجم الخط (من {a} إلى {b}):"
SIZE_BAD = "الرقم لازم يكون بين {a} و{b}. اكتب رقماً صحيحاً:"
PARTS_SKIPPED = "ℹ️ تم تخطي الأجزاء التي ليس فيها نص إنجليزي: {parts}."


def daily_limit_reached(used: int, daily: int) -> str:
    return (f"⛔ <b>انتهى رصيدك اليومي</b>\n\nاستخدمت {used} من {daily} ملفات اليوم، "
            "ويتجدد الرصيد تلقائياً مع بداية اليوم الجديد.\n\n"
            "💎 للترجمة غير المحدودة اشترك في VIP.")


def too_many_pages(pages: int, limit: int, parts: int, allowed_parts: int, vip: bool) -> str:
    who = "الحد" if vip else "الحد المجاني"
    txt = (f"📑 ملفك يحتوي على <b>{pages}</b> صفحة، و{who} هو <b>{limit}</b> صفحة لكل ملف.\n\n"
           "❓ هل تريد تقسيم الملف تلقائياً؟\n"
           f"سأترجم كل {limit} صفحة وأرسلها لك كملف مستقل (عدد الأجزاء: {parts})، "
           "وكل جزء يُحسب ملفاً من رصيدك اليومي.\n")
    if allowed_parts < parts:
        txt += (f"\n⚠️ رصيدك اليومي المتبقي يكفي <b>{allowed_parts}</b> فقط، "
                f"فسيتم ترجمة أول {allowed_parts} من الأجزاء.\n")
    txt += f"\nإذا اخترت «لا» ستتم ترجمة أول {limit} صفحة فقط."
    return txt


def previous_settings(s: dict) -> str:
    return ("🍀 <b>إعداداتك السابقة للترجمة</b>\n\n" + settings_summary(s)
            + "\n\n❓ هل تريد الترجمة بنفس هذه الإعدادات؟")


def choose_mode() -> str:
    return (
        "🎛 <b>اختر نمط الترجمة</b>\n\n"
        "• <b>الترجمة الذكية:</b> يختار البوت اللون، والحجم يتكيف تلقائياً مع المسافة بين الأسطر.\n"
        "• <b>سطراً بسطر:</b> حجم ولون ثابتان تحت كل سطر.\n"
        "• <b>كلمة بكلمة:</b> الترجمة تظهر فوق كل كلمة بحجم ولون ثابتين.\n"
        "• <b>فقرة بفقرة:</b> إعادة بناء المستند مع الترجمة العربية تحت كل فقرة."
    )


def choose_size() -> str:
    return (
        "🔠 <b>اختر حجم الخط</b>\n\n"
        f"النطاق المسموح: {SIZE_MIN}–{SIZE_MAX}\n"
        "للمستندات الكثيفة يُفضَّل حجم بين 8 و14 حتى لا تتداخل الترجمات.\n\n"
        "أو اضغط «حجم مخصص» واكتب رقماً ضمن النطاق."
    )


def choose_color() -> str:
    return "🎨 <b>اختر لون الترجمة</b>"


# -------------------------------------------------------------- قائمة الانتظار
def queued(name: str, size: int, pos: int, total: int, ahead: int,
           eta_start: float, eta_end: float) -> str:
    txt = (f"✅ <b>تم استلام ملفك بنجاح</b>\n\n"
           f"📄 اسم الملف: {esc(name)}\n"
           f"📦 الحجم: {fmt_mb(size)}\n"
           f"🔢 موقعك في قائمة الانتظار: {pos} من {total}\n")
    if ahead > 0:
        txt += f"👥 يوجد {ahead} {'ملف' if ahead == 1 else 'ملفات'} أمامك\n"
    txt += (f"⏳ الوقت المتوقع للبدء: {fmt_dur(eta_start)}\n"
            f"🏁 الوقت المتوقع للانتهاء: {fmt_dur(eta_end)}\n\n"
            "🔄 سنقوم بتحديث هذه الرسالة أثناء المعالجة.")
    return txt


def running(name: str, fraction: float, label: str, elapsed: float, remaining: float | None,
            part: tuple[int, int] | None) -> str:
    pct = int(fraction * 100)
    txt = f"⚙️ <b>جاري الترجمة...</b>\n\n📄 {esc(name)}\n"
    if part and part[1] > 1:
        txt += f"🧩 الجزء {part[0]} من {part[1]}\n"
    txt += f"📊 {bar(fraction)} {pct}%\n"
    if label:
        txt += f"🔖 المرحلة: {esc(label)}\n"
    txt += f"⏱ المنقضي: {fmt_dur(elapsed)}\n"
    if remaining is not None:
        txt += f"⏳ المتبقي تقريباً: {fmt_dur(remaining)}\n"
    txt += "\n🔔 سنُرسل لك الملف فور الانتهاء."
    return txt


def sending(name: str) -> str:
    return f"📤 <b>جاري إرسال الملف المترجم...</b>\n\n📄 {esc(name)}"


def done_caption(name: str, took: float, left: int | None, daily: int) -> str:
    txt = (f"🎉 <b>تمت الترجمة بنجاح!</b>\n\n"
           f"📄 اسم الملف: {esc(name)}\n"
           f"⏱ الوقت المستغرق: {fmt_dur(took)}\n\n")
    if left is None:
        txt += "💎 اشتراكك VIP: ترجمة غير محدودة."
    else:
        txt += f"🌟 تبقى لك {left} من {daily} ملفات اليوم."
    return txt


def notes(support: str) -> str:
    txt = ("📝 <b>ملاحظات مهمة:</b>\n"
           "1- البوت ما يترجم الصور الموجودة داخل المحاضرات.\n"
           "2- إذا الترجمة طلعت صغيرة أو ما عجبتك، جرّب نمط ترجمة ثاني "
           "(مثلاً من «فقرة بفقرة» إلى «الترجمة الذكية»، والعكس صحيح)، "
           "أو اضغط «تكبير حجم الترجمة».\n")
    if support:
        txt += f"3- إذا واجهتك أي أخطاء، أرسل سكرين شوت هنا: {esc(support)} حتى أشوف المشكلة وأحلّها ❤️"
    else:
        txt += "3- إذا واجهتك أي أخطاء، أعد المحاولة بنمط مختلف."
    return txt


def status_text(used: int, daily: int, vip_left_days: int | None, s: dict | None) -> str:
    txt = "📊 <b>حالتك</b>\n\n"
    if vip_left_days is not None:
        txt += f"💎 اشتراك VIP فعّال (متبقي نحو {vip_left_days} يوم).\n"
    else:
        txt += f"📁 استخدمت اليوم {used} من {daily} ملفات.\n"
    if s:
        txt += "\n⚙️ <b>آخر إعداداتك:</b>\n" + settings_summary(s)
    return txt


VIP_INFO = ("💎 <b>اشتراك VIP</b>\n\nترجمة غير محدودة، وملفات أكبر، وأولوية في قائمة الانتظار.\n"
            "{contact}")
