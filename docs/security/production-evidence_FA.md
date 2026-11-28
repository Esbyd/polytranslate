# PolyTranslate — جدول شواهد معیارهای تکمیل Production (SRS بخش ۱۴)

تاریخ: 2026-11-28 · شاخه: `main` · وضعیت: پیشنویس، در انتظار تأیید مالک محصول

هر ردیف یک معیار بخش ۱۴ SRS است، با شاهد قابلتکرار و وضعیت. «باز» یعنی پیش از Production
اقدام یا پذیرش مکتوب مالک محصول لازم است.

| # | معیار SRS §۱۴ | شاهد | وضعیت |
|---|---|---|---|
| 1 | همهٔ نیازمندیهای Must-have با تست قابلتکرار پوشش داده شده باشند | تستهای واحد (`tests/unit/`) و یکپارچه (`tests/integration/`)؛ هر تست شناسهٔ FR/NFR/DEC را در docstring دارد | **جزئی:** smoke زندهٔ ارسال با Bot واقعی (فاز ۶) هنوز با `BOT_TOKEN` و گروه آزمون اجرا نشده |
| 2 | مهاجرت دیتابیس از صفر روی محیط تمیز موفق باشد | `test_migration_down_and_up`؛ اجرای `migrate` در project جدا با volume خالی: `0001`→`0005`، ۲۱ جدول (`docs/runbooks/operations_FA.md` §۸) | انجام شد |
| 3 | هیچ secret یا نشست خامی در مخزن، image یا log نباشد | جستوجوی مقدار واقعی secretها و الگوی Bot Token/کلید خصوصی در تاریخچهٔ Git، فایلهای tracked، هر دو image و logها: ۰ مورد؛ نشستها فقط AES-256-GCM (`test_crypto.py`) | انجام شد |
| 4 | کنترل مالکیت بین کاربران با تست منفی اثبات شده باشد | `test_tenant_cannot_read_or_reference_other_tenant`، `test_no_scope_sees_nothing`، `test_runtime_login_has_no_rights_of_its_own` و بخشهای RLS تستهای ترجمه، تحویل، رسانه و end-to-end | انجام شد |
| 5 | جریان کامل پیام از منبع تا Topic مقصد با متن و رسانه آزمایش شده باشد | `test_end_to_end_text_and_media_flow` (DB، outbox و volume رسانهٔ واقعی؛ فقط تلگرام fake)؛ `test_delivery_worker_with_database` برای Topic در گروه Forum | **جزئی:** با تلگرام واقعی (حساب Telethon و Bot) اجرا نشده |
| 6 | رفتار retry، idempotency و خطای تحویل مستند و تست شده باشد | `test_outbox_relay_retries_requeues_and_dead_letters`؛ بخشهای at-least-once تستهای ترجمه و تحویل؛ `test_delivery_worker.py`، `test_receiver.py`؛ آزمونهای قطع Redis، بازیابی outbox و restart worker (`operations_FA.md` §۸)؛ ADR-0003 | انجام شد |
| 7 | پشتیبانگیری و بازیابی واقعی انجام شده باشد | backup رمزشده با `age`، `verify` با کلید درست (revision `0005`، ۲۱ جدول)، رد کلید اشتباه، restore به DB جدید و رد بازنویسی (`docs/runbooks/backup-restore_FA.md` §۶) | انجام شد (dev) |
| 8 | راهنمای نصب، تنظیم، بهروزرسانی، عیبیابی و rollback تحویل شده باشد | `docs/runbooks/operations_FA.md`، `docs/runbooks/backup-restore_FA.md`، `secrets/README.md`، ADRها | انجام شد |
| 9 | هیچ خطای بحرانی یا آسیبپذیری بحرانی/بالا بدون پذیرش ریسک مستند نماند | `pip-audit`: ۰ آسیبپذیری؛ `docs/security/risk-register_FA.md` | **باز:** رزرو اتمی سهمیه انجام شد (S-11)، اما سقف سراسری هزینه/kill switch و ریسک‌های «پذیرفته» امضای مالک محصول می‌خواهند |

## اقدامهای لازم پیش از Production

1. اجرای smoke زنده با Bot و حساب تلگرام آزمون (ردیف ۱ و ۵).
2. تصمیم دربارهٔ S-11 و امضای ریسکهای پذیرفته (ردیف ۹، risk register بخش ۴).
3. تکرار آزمون backup/restore روی سرور Production پس از نصب (ردیف ۷).
4. تعیین OD-07 (بار هدف) و OD-08 (SLA، RPO و RTO)؛ RPO فعلی برابر فاصلهٔ backup روزانه است.
