# PolyTranslate — ثبت ریسک‌های امنیتی (فاز ۹)

این سند وضعیت ریسک‌های S-1 تا S-14 گزارش فاز ۰ را پس از فاز ۹ ثبت می‌کند. برای هر ریسک کنترل
پیاده‌شده، شاهد قابل‌تکرار (تست یا فایل) و ریسک باقی‌مانده آمده است. هر ریسکی که وضعیت آن «باز» یا
«پذیرفته» است، باید پیش از Production با امضای مالک محصول پذیرفته یا رفع شود (SRS بخش ۱۴).

تاریخ بررسی: 2026-11-28 · شاخه: `main` · وضعیت: پیش‌نویس، در انتظار تأیید مالک محصول

## ۱. نتیجهٔ ممیزی

| بررسی | روش | نتیجه |
|---|---|---|
| آسیب‌پذیری وابستگی‌ها | `pip-audit` روی ۱۱۸ وابستگی production از `uv.lock` | هیچ آسیب‌پذیری شناخته‌شده‌ای نیست |
| secret در تاریخچهٔ Git | مقدار واقعی هر ۴ فایل `secrets/` + الگوی Bot Token و کلید خصوصی در `git log -p --all` | ۰ مورد |
| secret در فایل‌های tracked | همان جست‌وجو روی `git ls-files` | ۰ مورد |
| secret در image‌ها | همان جست‌وجو روی filesystem کامل `polytranslate:local` و `polytranslate-backup:local` | ۰ مورد |
| secret در log‌ها | همان جست‌وجو روی `docker compose logs` | ۰ مورد |
| پورت عمومی | هیچ کلید `ports:` در `compose*.yaml` نیست؛ تست `test_no_service_publishes_ports` | تأیید شد |
| نقش دیتابیس سرویس‌ها | ورود `polytranslate_runtime`: بدون superuser، بدون BYPASSRLS، NOINHERIT | تأیید شد (تست یکپارچه) |

خروجی جست‌وجوی secret فقط تعداد بود؛ هیچ مقدار secretی چاپ یا ذخیره نشد و فایل‌های موقت پاک شدند.

## ۲. ثبت ریسک

شدت: بحرانی / بالا / متوسط. وضعیت: **کنترل‌شده** · **پذیرفته** (ریسک باقی‌مانده نیاز به امضا دارد) · **باز**.

| # | ریسک | شدت | کنترل پیاده‌شده | شاهد | ریسک باقی‌مانده | وضعیت |
|---|---|---|---|---|---|---|
| S-1 | سرقت نشست از DB یا backup | بحرانی | AES-256-GCM با AAD؛ key ring بیرون از DB؛ backup فقط dump رمزشده با کلید عمومی age است و کلید خصوصی روی سرور نیست | `tests/unit/test_crypto.py`، `test_session_storage_and_key_rotation`، `docker/backup/backup.sh` | دسترسی root به سرور در حال اجرا | کنترل‌شده |
| S-2 | نشت یا گم‌شدن کلید | بحرانی | key ring نسخه‌دار و `add-session-key`؛ backup جداگانهٔ `secrets/` در runbook | `secrets/README.md`، ADR-0008 | backup کلید وابسته به اجرای دستی اپراتور است | پذیرفته |
| S-3 | ورود کد، 2FA یا شماره به log | بالا | redaction در structlog؛ سطح log کتابخانه‌ها حداقل INFO؛ پیام کد کاربر حذف می‌شود؛ SCRAM verifier در خطای migrate نشت نمی‌کند | `core/logging.py`، تست‌های redaction، اسکن log (۰ مورد) | — | کنترل‌شده |
| S-4 | IDOR یا نشت بین tenantها | بالا | RLS اجباری، FK ترکیبی، نقش runtime بدون BYPASSRLS | `test_tenant_cannot_read_or_reference_other_tenant`، `test_no_scope_sees_nothing`، `test_runtime_login_has_no_rights_of_its_own`، `tests/unit/test_rls.py` | — | کنترل‌شده |
| S-5 | مسدود شدن حساب تلگرام کاربر | بالا | حساب فقط خواندنی، رعایت FloodWait، بدون join خودکار | `bot/account.py`، `delivery/ratelimit.py` | تصمیم تلگرام خارج از کنترل ماست | پذیرفته |
| S-6 | API ID/Hash مشترک | متوسط | پایش از طریق هشدارها؛ امکان غیرفعال‌کردن کاربر | `monitoring.py` | ابطال کلید توسط تلگرام همهٔ کاربران را متوقف می‌کند | پذیرفته |
| S-7 | Prompt injection | متوسط | خروجی فقط متن است؛ هیچ ابزار یا فرمانی از خروجی مدل اجرا نمی‌شود | `translation/` | ترجمهٔ نادرست یا دست‌کاری‌شده | پذیرفته |
| S-8 | ارسال محتوای خصوصی به provider ثالث | متوسط (حقوقی) | پیش‌فرض `self_hosted_only`؛ provider ثالث فقط برای محتوای عمومی و محافظت‌نشده یا با رضایت صریح | `translation/store.py`، `db/models.py` | سیاست حریم خصوصی هنوز تحویل نشده (پیش‌نیاز ۱۱) | باز |
| S-9 | سوءاستفادهٔ مدیر | متوسط | مدیر به نشست رمزگشایی‌شده دسترسی ندارد؛ `audit_logs` فقط INSERT و trigger ضد تغییر | `test_audit_log_is_append_only`، `db/rls.py` | مالک DB (نقش owner) می‌تواند trigger را حذف کند | پذیرفته |
| S-10 | در معرض قرار گرفتن DB یا Redis | بالا | بدون پورت عمومی؛ شبکهٔ `data` داخلی؛ AUTH در Redis؛ نقش runtime محدود | `tests/unit/test_deploy_files.py` | فایروال VPS باید هنگام نصب بررسی شود (port scan در runbook) | کنترل‌شده |
| S-11 | DoS اقتصادی | بالا | سقف روزانه/ماهانه (تعداد و دلار) برای هر کاربر؛ cache ترجمه؛ رزرو اتمی سهمیه | `translation/quota.py`، `translation/store.py` (`reserve_quota`)، migration `0006`؛ آزمون‌های `test_quota_reservation_is_atomic` و `test_parallel_jobs_cannot_overspend_the_limit` | رزرو اتمی سهمیه پیاده شد: پیش از فراخوانی موتور، هزینهٔ تخمینی زیر قفل ردیف `users` همان کاربر بررسی و به‌صورت ردیف `reserved` ثبت می‌شود، پس از ترجمه با هزینهٔ واقعی جایگزین و در خطا آزاد می‌شود؛ رزرو رهاشده پس از ۱۵ دقیقه دیگر شمرده نمی‌شود. رد شدن ترجمه به دلیل سهمیه، هشدار `quota_blocked` را برای مدیران می‌فرستد. **باقی‌مانده: سقف سراسری هزینه و kill switch هنوز پیاده نشده است.** | بخشی کاهش یافت |
| S-12 | پر شدن دیسک با رسانه | متوسط | سقف ۵۰MB برای هر فایل، TTL، janitor | `test_media_janitor.py`، `media/storage.py` | هشدار مستقیم فضای دیسک وجود ندارد | پذیرفته |
| S-13 | زنجیرهٔ تأمین وابستگی‌ها | متوسط | `uv.lock` با `--locked`؛ `pip-audit` بدون یافته؛ image non-root؛ نصب مجدد اجباری پکیج پروژه در build | `test_container_runs_as_non_root`، `test_image_always_reinstalls_the_project` | hash وابستگی‌ها در export بررسی نمی‌شود | کنترل‌شده |
| S-14 | باقی‌ماندن دادهٔ حذف‌شده در backup | متوسط | نگهداری backup به‌طور پیش‌فرض ۱۴ روز (`PT_BACKUP_KEEP_DAYS`)؛ پس از آن حذف خودکار | `docker/backup/backup.sh` | تا ۱۴ روز دادهٔ حذف‌شده در backup می‌ماند؛ باید در سیاست حریم خصوصی اعلام شود | پذیرفته |

## ۳. یافته‌های جدید فاز ۹

| # | یافته | اقدام |
|---|---|---|
| F-1 | image قدیمی: کش uv نسخهٔ قدیمی پکیج پروژه را در build نصب می‌کرد (کد جدید در image نبود) | `--reinstall-package polytranslate` در `Dockerfile` و تست رگرسیون |
| F-2 | سرویس‌ها با نقش owner (superuser) به DB وصل می‌شدند | ورود جداگانهٔ `polytranslate_runtime` که `migrate` می‌سازد؛ owner فقط برای migrate و backup |
| F-3 | خطای ساخت نقش runtime می‌توانست SCRAM verifier را در traceback نشان دهد | SQL در سطح driver اجرا می‌شود و خطا بدون متن دستور گزارش می‌شود |

## ۴. مواردی که پیش از Production تصمیم مالک محصول لازم دارند

1. **S-11:** رزرو اتمی سهمیه انجام شد (فاز ۹). باقی‌مانده: سقف سراسری هزینه با kill switch، یا پذیرش مکتوب ریسک (پیشنهاد: پیاده‌سازی پیش از فعال‌کردن provider پولی).
2. **S-8 / S-14:** تحویل سیاست حریم خصوصی و شرایط استفاده، شامل مدت نگهداری backup.
3. امضای ریسک‌های «پذیرفته» بالا.
