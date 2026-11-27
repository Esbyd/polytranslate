"""Bot texts in Persian and English (Phase 7 decision: interface language follows Telegram).

Persian is the default: a user whose Telegram language is unknown or Persian gets Persian,
everyone else gets English. Every key exists in both languages with the same placeholders; a
unit test checks this.

Texts never contain internal details (exception names, job ids, provider errors): user-facing
errors are chosen from fixed keys (FR-047).
"""

from __future__ import annotations

from typing import Final, Literal

Lang = Literal["fa", "en"]
DEFAULT_LANG: Final[Lang] = "fa"

FA: Final[dict[str, str]] = {
    # --- start / menu / help
    "start.welcome": (
        "سلام {name}! 👋\n"
        "من پیام‌های کانال‌ها و گروه‌هایی را که دنبال می‌کنید ترجمه می‌کنم و در گروه شما "
        "می‌فرستم.\n\n"
        "برای شروع سه کار لازم است:\n"
        "۱. اتصال حساب تلگرام\n"
        "۲. افزودن منبع\n"
        "۳. معرفی گروه مقصد\n\n"
        "از منوی زیر شروع کنید."
    ),
    "menu.title": "منوی اصلی — یکی را انتخاب کنید:",
    "menu.account": "👤 حساب تلگرام",
    "menu.sources": "📡 منابع",
    "menu.destination": "🎯 گروه مقصد",
    "menu.settings": "⚙️ تنظیمات",
    "menu.usage": "📊 گزارش مصرف",
    "menu.help": "❓ راهنما",
    "menu.admin": "🛠 مدیریت",
    "menu.delete": "🗑 حذف داده‌ها",
    "common.back": "↩️ بازگشت",
    "common.cancel": "لغو",
    "common.cancelled": "لغو شد.",
    "common.yes": "بله",
    "common.no": "خیر",
    "common.on": "روشن",
    "common.off": "خاموش",
    "common.unlimited": "بدون سقف",
    "help.text": (
        "راهنمای PolyTranslate\n\n"
        "• /start — منوی اصلی\n"
        "• /menu — منوی اصلی\n"
        "• /help — همین راهنما\n"
        "• /cancel — لغو کار نیمه‌تمام\n\n"
        "ورود به حساب: روش اصلی QR است. اگر QR کار نکرد، ورود با کد را انتخاب کنید و "
        "کد را با فاصله بفرستید (مثلاً ۱ ۲ ۳ ۴ ۵).\n\n"
        "گروه مقصد: ربات را به گروه اضافه کنید و اجازهٔ ارسال پیام بدهید. اگر گروه "
        "Topic دارد، اجازهٔ مدیریت Topic هم بدهید تا هر منبع Topic جدا داشته باشد."
    ),
    "error.generic": "مشکلی پیش آمد. لطفاً کمی بعد دوباره امتحان کنید.",
    "error.unknown_command": "این دستور را نشناختم. /menu را بفرستید.",
    "error.private_only": "لطفاً این کار را در گفت‌وگوی خصوصی با ربات انجام دهید.",
    "error.suspended": "حساب شما غیرفعال شده است. با پشتیبانی تماس بگیرید.",
    "error.expired_button": "این دکمه منقضی شده است. /menu را بفرستید.",
    # --- account (SRS 8.3)
    "account.status.not_connected": (
        "حساب تلگرام شما هنوز وصل نیست.\n\n"
        "روش پیشنهادی ورود با QR است. اگر QR کار نکرد، ورود با کد را انتخاب کنید."
    ),
    "account.status.connected": "✅ حساب تلگرام شما وصل است.",
    "account.status.needs_relogin": (
        "⚠️ تلگرام دیگر اتصال حساب شما را قبول نمی‌کند (مثلاً نشست از بخش دستگاه‌ها حذف "
        "شده است). لطفاً دوباره وارد شوید."
    ),
    "account.status.error": "الان نمی‌توانم وضعیت حساب را بررسی کنم. کمی بعد دوباره امتحان کنید.",
    "account.btn.qr": "📷 ورود با QR",
    "account.btn.code": "🔢 ورود با کد",
    "account.btn.logout": "🔌 قطع اتصال",
    "account.btn.retry": "🔄 دوباره",
    "account.qr.caption": (
        "این QR را با تلگرام اسکن کنید:\n"
        "تنظیمات ← دستگاه‌ها ← اتصال دستگاه دسکتاپ\n\n"
        "این تصویر بعد از ورود پاک می‌شود. آن را برای کسی نفرستید."
    ),
    "account.qr.waiting": "منتظر اسکن QR هستم. برای لغو /cancel را بفرستید.",
    "account.phone.ask": (
        "شمارهٔ تلفن حساب تلگرام را با کد کشور بفرستید (مثلاً +98 912 ...).\n"
        "پیام شما بلافاصله پاک می‌شود."
    ),
    "account.code.ask": (
        "تلگرام یک کد ورود برایتان فرستاد. کد را با فاصله بین رقم‌ها بفرستید "
        "(مثلاً ۱ ۲ ۳ ۴ ۵)، وگرنه تلگرام آن را باطل می‌کند.\n"
        "پیام شما بلافاصله پاک می‌شود."
    ),
    "account.second_factor.ask": (
        "این حساب تأیید دومرحله‌ای دارد. رمز تأیید دومرحله‌ای را بفرستید.\n"
        "پیام شما بلافاصله پاک می‌شود."
    ),
    "account.done": "✅ حساب شما وصل شد و نشست به‌صورت رمزشده ذخیره شد.\n\nقدم بعد: افزودن منبع.",
    "account.logout.ask": "اتصال حساب قطع شود؟ ترجمهٔ منابع شما تا ورود دوباره متوقف می‌شود.",
    "account.logout.done": "اتصال قطع شد. نشست هم در تلگرام و هم در سیستم ما حذف شد.",
    "account.logout.done_local": (
        "نشست از سیستم ما حذف شد، ولی خروج در تلگرام انجام نشد. برای اطمینان در تلگرام از "
        "تنظیمات ← دستگاه‌ها نشست PolyTranslate را حذف کنید."
    ),
    "account.logout.none": "حسابی وصل نبود.",
    "login.err.no_flow": "این ورود منقضی شده است. دوباره شروع کنید.",
    "login.err.wrong_step": "این مرحله الان در انتظار نیست. دوباره شروع کنید.",
    "login.err.invalid_phone": "این شماره درست نیست. شماره را با کد کشور بفرستید.",
    "login.err.invalid_code": "کد درست نیست. دوباره بفرستید.",
    "login.err.code_expired": "کد منقضی شده است. دوباره وارد شوید.",
    "login.err.invalid_second_factor": "رمز دومرحله‌ای درست نیست. دوباره بفرستید.",
    "login.err.too_many_attempts": "تعداد تلاش‌ها زیاد شد. کمی بعد دوباره شروع کنید.",
    "login.err.qr_expired": (
        "QR اسکن نشد و منقضی شد. دوباره امتحان کنید یا ورود با کد را انتخاب کنید."
    ),
    "login.err.flood_wait": "تلگرام موقتاً اجازهٔ ورود نمی‌دهد. کمی بعد دوباره امتحان کنید.",
    "login.err.flood_wait_for": (
        "تلگرام موقتاً اجازهٔ ورود نمی‌دهد. حدود {minutes} دقیقهٔ دیگر دوباره امتحان کنید."
    ),
    "login.err.banned": "تلگرام این شماره را مسدود کرده است و ورود ممکن نیست.",
    "login.err.unavailable": "الان ارتباط با تلگرام برقرار نشد. کمی بعد دوباره امتحان کنید.",
}

EN: Final[dict[str, str]] = {
    "start.welcome": (
        "Hi {name}! 👋\n"
        "I translate posts from the channels and groups you follow and send them to your "
        "group.\n\n"
        "Three steps to start:\n"
        "1. Connect your Telegram account\n"
        "2. Add a source\n"
        "3. Register your destination group\n\n"
        "Start from the menu below."
    ),
    "menu.title": "Main menu — choose one:",
    "menu.account": "👤 Telegram account",
    "menu.sources": "📡 Sources",
    "menu.destination": "🎯 Destination group",
    "menu.settings": "⚙️ Settings",
    "menu.usage": "📊 Usage",
    "menu.help": "❓ Help",
    "menu.admin": "🛠 Admin",
    "menu.delete": "🗑 Delete my data",
    "common.back": "↩️ Back",
    "common.cancel": "Cancel",
    "common.cancelled": "Cancelled.",
    "common.yes": "Yes",
    "common.no": "No",
    "common.on": "on",
    "common.off": "off",
    "common.unlimited": "no limit",
    "help.text": (
        "PolyTranslate help\n\n"
        "• /start — main menu\n"
        "• /menu — main menu\n"
        "• /help — this help\n"
        "• /cancel — cancel what is in progress\n\n"
        "Login: QR is the main method. If QR does not work, choose code login and send the "
        "code with spaces (for example 1 2 3 4 5).\n\n"
        "Destination group: add the bot to your group and allow it to send messages. If the "
        "group has topics, also allow it to manage topics so each source gets its own topic."
    ),
    "error.generic": "Something went wrong. Please try again a little later.",
    "error.unknown_command": "I did not understand that. Send /menu.",
    "error.private_only": "Please do this in a private chat with the bot.",
    "error.suspended": "Your account is suspended. Please contact support.",
    "error.expired_button": "This button has expired. Send /menu.",
    # --- account (SRS 8.3)
    "account.status.not_connected": (
        "Your Telegram account is not connected yet.\n\n"
        "QR is the recommended way to log in. If QR does not work, choose code login."
    ),
    "account.status.connected": "✅ Your Telegram account is connected.",
    "account.status.needs_relogin": (
        "⚠️ Telegram no longer accepts your account's connection (for example, the session "
        "was removed under Devices). Please log in again."
    ),
    "account.status.error": "I cannot check your account right now. Please try again later.",
    "account.btn.qr": "📷 Log in with QR",
    "account.btn.code": "🔢 Log in with code",
    "account.btn.logout": "🔌 Disconnect",
    "account.btn.retry": "🔄 Retry",
    "account.qr.caption": (
        "Scan this QR code with Telegram:\n"
        "Settings → Devices → Link Desktop Device\n\n"
        "This image is deleted after login. Do not forward it to anyone."
    ),
    "account.qr.waiting": "Waiting for the QR code to be scanned. Send /cancel to stop.",
    "account.phone.ask": (
        "Send your Telegram phone number with the country code (for example +1 555 ...).\n"
        "Your message is deleted right away."
    ),
    "account.code.ask": (
        "Telegram sent you a login code. Send it with spaces between the digits "
        "(for example 1 2 3 4 5), otherwise Telegram cancels it.\n"
        "Your message is deleted right away."
    ),
    "account.second_factor.ask": (
        "This account has two-step verification. Send your two-step verification password.\n"
        "Your message is deleted right away."
    ),
    "account.done": "✅ Connected. The session is stored encrypted.\n\nNext step: add a source.",
    "account.logout.ask": "Disconnect your account? Your sources stop being translated until "
    "you log in again.",
    "account.logout.done": "Disconnected. The session was removed from Telegram and from us.",
    "account.logout.done_local": (
        "The session was removed from our system, but logging out on Telegram did not work. "
        "To be safe, remove the PolyTranslate session in Telegram under Settings → Devices."
    ),
    "account.logout.none": "No account was connected.",
    "login.err.no_flow": "This login has expired. Please start again.",
    "login.err.wrong_step": "That step is not expected now. Please start again.",
    "login.err.invalid_phone": "That number is not valid. Send it with the country code.",
    "login.err.invalid_code": "That code is not right. Please send it again.",
    "login.err.code_expired": "The code has expired. Please log in again.",
    "login.err.invalid_second_factor": "That two-step verification password is wrong. Try again.",
    "login.err.too_many_attempts": "Too many attempts. Please start again a little later.",
    "login.err.qr_expired": (
        "The QR code was not scanned in time. Try again, or choose code login."
    ),
    "login.err.flood_wait": "Telegram does not allow a login right now. Try again later.",
    "login.err.flood_wait_for": (
        "Telegram does not allow a login right now. Try again in about {minutes} minutes."
    ),
    "login.err.banned": "Telegram has banned this number, so login is not possible.",
    "login.err.unavailable": "I could not reach Telegram right now. Please try again later.",
}

CATALOG: Final[dict[Lang, dict[str, str]]] = {"fa": FA, "en": EN}


def pick_lang(language_code: str | None) -> Lang:
    """Telegram's ``language_code`` (e.g. ``fa``, ``en-US``) -> the interface language."""
    if not language_code:
        return DEFAULT_LANG
    primary = language_code.split("-", 1)[0].lower()
    if primary == "fa":
        return "fa"
    return "en"


def t(lang: Lang, key: str, **values: object) -> str:
    """The text for ``key``; placeholders are filled with ``str.format``."""
    template = CATALOG[lang].get(key)
    if template is None:
        template = CATALOG[DEFAULT_LANG][key]  # KeyError for a key that exists nowhere
    return template.format(**values) if values else template


_PERSIAN_DIGITS: Final = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def num(lang: Lang, value: object) -> str:
    """A number written with the interface language's digits."""
    text = str(value)
    return text.translate(_PERSIAN_DIGITS) if lang == "fa" else text
