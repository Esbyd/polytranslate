# Runbook — نصب، تنظیم، بهروزرسانی، عیبیابی و rollback (فاز ۹)

در همهٔ دستورها `DC` یعنی:

```
docker compose -f compose.yaml -f compose.prod.yaml
```

پشتیبانگیری و بازیابی در [`backup-restore_FA.md`](backup-restore_FA.md) آمده است.

## ۱. معماری اجرایی

| سرویس | کار | تعداد |
|---|---|---|
| `postgres`، `redis` | داده و صف؛ فقط روی شبکهٔ داخلی `data`، **بدون پورت عمومی** | ۱ |
| `migrate` | اجرای migrationها و ساخت نقش `polytranslate_runtime`؛ سپس خارج میشود | یکباره |
| `listener` | حسابهای Telethon کاربران؛ دریافت پیام و دانلود رسانه | ۱ |
| `relay` | انتشار کارهای `job_outbox` در Redis | ۱ |
| `translator` | ترجمه | ۱ یا بیشتر |
| `deliverer` | ارسال با Bot API | **دقیقاً ۱ برای هر Bot Token** (rate limit درون پردازه است) |
| `bot` | ربات گفتگو و هشدار به مدیران | ۱ |
| `janitor` | حذف رسانهٔ منقضی و دادهٔ قدیمی | ۱ |
| `backup` | backup رمزشدهٔ روزانه (profile `backup`) | ۱ |

`listener` و `deliverer` volume رسانه را مشترک دارند. هر سرویس بلندمدت هر ۱۰ ثانیه heartbeat
مینویسد؛ healthcheck آن (`polytranslate healthcheck <name>`) اگر heartbeat از ۶۰ ثانیه قدیمیتر
باشد unhealthy میشود و event loop گیرکرده پردازه را میبندد تا `restart: unless-stopped` آن را
بالا بیاورد. قطع Redis باعث restart نمیشود: سرویسها با backoff (۱ تا ۳۰ ثانیه) منتظر میمانند.

## ۲. نصب

پیشنیاز: Linux VPS با Docker Engine و Compose v2، فایروالی که فقط SSH را باز میگذارد (S-10)،
و حداقل چند GB فضای آزاد برای image، دیتابیس، رسانهٔ موقت و backup.

1. کد را در نسخهٔ مشخص بگیرید (`git checkout <tag>`).
2. `.env` را از `.env.example` بسازید و پر کنید (بخش ۳). `.env` هرگز commit یا در چت/تیکت کپی نشود.
3. secretها را بسازید (فایلهای موجود هرگز بازنویسی نمیشوند):
   ```
   uv run polytranslate gen-secrets
   ```
   سپس `secrets/backup_recipients` را با کلید عمومی `age` اپراتور بسازید (runbook backup، بخش ۱).
4. image را بسازید و migration را اجرا کنید:
   ```
   PT_IMAGE_TAG=<version> DC build
   PT_IMAGE_TAG=<version> DC run --rm migrate
   PT_IMAGE_TAG=<version> DC run --rm app-check
   ```
   `app-check` باید `doctor_ok` بدهد.
5. همهٔ سرویسها را بالا بیاورید:
   ```
   PT_IMAGE_TAG=<version> DC --profile backup up -d
   DC ps
   ```
   همه باید `healthy` شوند (حداکثر حدود ۲ دقیقه).
6. حسابهای تلگرام کاربران از طریق ربات گفتگو متصل میشوند (ADR-0010). نشستها با key ring
   `secrets/session_keys` رمز میشوند.
7. یک backup دستی و یک `verify` انجام دهید (runbook backup، بخشهای ۲ و ۳).

## ۳. تنظیم

| متغیر | توضیح |
|---|---|
| `ENVIRONMENT=prod` | secretهای قوی، سطح log حداقل INFO و log به صورت JSON اجباری میشود |
| `TELEGRAM_API_ID`، `TELEGRAM_API_HASH` | از my.telegram.org؛ هر دو با هم |
| `BOT_TOKEN` | از @BotFather؛ برای dev و prod ربات جدا |
| `ADMIN_IDS` | شناسهٔ عددی مدیران؛ هشدارها برای آنها ارسال میشود |
| `MONITOR_EVERY_S` | فاصلهٔ بررسی سلامت (پیشفرض ۶۰) |
| `ALERT_COOLDOWN_S` | فاصلهٔ تکرار یک هشدار پابرجا (پیشفرض ۳۶۰۰) |
| `ALERT_BACKLOG_S` | هشدار وقتی قدیمیترین کار due بیش از این منتظر مانده (پیشفرض ۳۰۰) |
| `PT_BACKUP_AT`، `PT_BACKUP_KEEP_DAYS` | ساعت و مدت نگهداری backup |

بررسی تنظیمات بدون نمایش secret:

```
DC run --rm --no-deps relay config-check
```

## ۴. بهروزرسانی

1. یادداشتهای نسخه را بخوانید؛ آیا migration جدید دارد؟
2. backup دستی بگیرید (runbook backup، بخش ۲) و نام فایل را یادداشت کنید.
3. image جدید را بسازید، migration را اجرا کنید و سرویسها را جایگزین کنید:
   ```
   git fetch --tags && git checkout <new-tag>
   PT_IMAGE_TAG=<new> DC build
   PT_IMAGE_TAG=<new> DC run --rm migrate
   PT_IMAGE_TAG=<new> DC --profile backup up -d
   ```
4. `DC ps` (همه healthy) و `outbox-status` (بخش ۶) را بررسی کنید.

کارهای در جریان از دست نمیروند: outbox تراکنشی است و کار `dispatched` سرویسی که متوقف شده پس از
مهلت دوباره در صف قرار میگیرد (آزمون §۸، ردیفهای «restart» و «outbox»).

## ۵. Rollback

**بدون تغییر schema** (نسخهٔ جدید migration نداشت):

```
git checkout <old-tag>
PT_IMAGE_TAG=<old> DC --profile backup up -d
```

**با تغییر schema:** ابتدا migration را به revision نسخهٔ قبلی برگردانید، سپس image قدیمی را اجرا کنید:

```
PT_IMAGE_TAG=<new> DC run --rm migrate migrate downgrade <old-revision>
git checkout <old-tag>
PT_IMAGE_TAG=<old> DC --profile backup up -d
```

revision فعلی: `DC run --rm migrate migrate current`. اگر downgrade ممکن نبود یا داده خراب شد،
backup گرفتهشده پیش از بهروزرسانی را بازیابی کنید (runbook backup، بخش ۴).

## ۶. پایش

```
DC run --rm --no-deps relay outbox-status
DC run --rm --no-deps relay outbox-status --check
```

خروجی JSON شامل تعداد کارهای outbox بر اساس وضعیت، عمر قدیمیترین کار در انتظار، کارهای گیرکرده،
خطاهای اخیر و هشدارهای پابرجاست. `--check` وقتی هشداری پابرجاست با کد ۱ خارج میشود (برای cron یا
پایش بیرونی). ربات همین بررسی را هر `MONITOR_EVERY_S` انجام میدهد و به `ADMIN_IDS` پیام میدهد.

| هشدار | معنی | اقدام اول |
|---|---|---|
| `database_unreachable` | ربات به PostgreSQL وصل نمیشود | `DC ps postgres`، `DC logs postgres`، فضای دیسک |
| `outbox_backlog` | کارهای due بیش از `ALERT_BACKLOG_S` منتظرند | `relay` و `redis` را بررسی کنید |
| `outbox_stalled` | کارهای dispatched دوباره در صف قرار نمیگیرند | `relay` را بررسی و در صورت نیاز restart کنید |
| `jobs_failed` | کارهایی اخیراً dead-letter شدهاند | log `translator`/`deliverer` و `last_error_code` |
| `deliveries_failed` | تحویلهایی بهطور قطعی ناموفق شدهاند | دسترسی ربات در گروه مقصد، حذف ربات، Topicها |
| `listener_unserved` | کاربر فعال بدون listener زنده | `DC ps listener`، log آن، اعتبار نشست کاربر |
| `quota_blocked` | ترجمهٔ کاربرانی که در پنجرهٔ اخیر به سقف سهمیه رسیده‌اند رد شده (`skipped/quota_*`) | سقفهای `QUOTA_*` و override کاربر، رویدادهای `quota_blocked` و `quota_warn` در log مترجم، هزینهٔ provider |

## ۷. عیبیابی

| نشانه | بررسی |
|---|---|
| سرویس `unhealthy` | `DC logs --tail 100 <service>`؛ `DC exec <service> polytranslate healthcheck <service>` |
| `migrate` شکست میخورد | `DC logs migrate`؛ اتصال postgres و `secrets/postgres_pw`؛ advisory lock (یک migrate همزمان) |
| `bot_not_configured` در log | `BOT_TOKEN` یا `ADMIN_IDS` در `.env` خالی یا نامعتبر است |
| `broker_unavailable` در log | Redis در دسترس نیست؛ سرویس خودش منتظر میماند. `DC ps redis` |
| ترجمه انجام نمیشود | `outbox-status`؛ log `translator`؛ سهمیهٔ کاربر (`quota_daily_count` و مشابه) |
| ارسال انجام نمیشود | log `deliverer`؛ ربات در گروه مقصد admin است؟ FloodWait؟ فقط یک `deliverer` برای هر token |
| رسانه ارسال نمیشود | اندازه بالای سقف یا محتوای protected (`skipped`)؛ فضای volume رسانه؛ log `janitor` |
| دیسک پر | `docker system df`؛ backupهای قدیمی، logها (prod: ۵ × ۱۰MB برای هر سرویس)؛ prune فقط با تأیید |

logها secret ندارند (redaction در structlog)؛ با این حال پیش از ارسال log به شخص ثالث آن را بازبینی کنید.

## ۸. شاهد آزمونهای مقاومت (2026-11-28، محیط dev)

| آزمون | روش | نتیجه |
|---|---|---|
| قطع Redis | توقف Redis به مدت ۴۰ ثانیه | `translator` و `relay` منتظر ماندند (`broker_unavailable`)، ۰ restart؛ پس از بازگشت دوباره روی صف `brpop` |
| بازیابی outbox | ساخت کار در زمان قطع Redis | کار `pending` ماند و پس از بازگشت Redis پردازش شد |
| restart worker | `kill` (SIGKILL) روی `translator` و ساخت کار | کار `dispatched` ماند؛ پس از start در حدود ۱۰ ثانیه `done` با ۱ attempt |
| migration از صفر | project جدا با volume خالی | `0001`→`0005` موفق، ۲۱ جدول؛ project آزمون کامل حذف شد |
| جریان کامل متن و رسانه | `test_end_to_end_text_and_media_flow` روی DB واقعی | متن و عکس با caption ترجمهشده ارسال شد؛ همهٔ کارهای outbox `done` |
