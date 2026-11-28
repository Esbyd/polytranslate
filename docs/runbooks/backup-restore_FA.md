# Runbook — پشتیبانگیری و بازیابی (فاز ۹، DEC-08 / S-1، S-2)

سرویس `backup` هر روز یک dump از PostgreSQL میگیرد و همان لحظه با **کلید عمومی** `age`
رمز میکند. هیچ dump رمزنشدهای روی دیسک نوشته نمیشود. کلید خصوصی **هرگز** روی سرور نیست:
فقط اپراتور آن را دارد و فقط برای بازیابی موقتاً میآورد.

آنچه در backup هست: کل دیتابیس `polytranslate` (نشستهای تلگرام فقط به صورت رمزشده با key ring).
آنچه در backup **نیست**: پوشهٔ `secrets/` (از جمله `session_keys`)، فایلهای رسانه، Redis.
بدون `session_keys` نشستهای داخل backup قابل استفاده نیستند؛ پس `secrets/` را جداگانه و در جای
امن دیگری نگه دارید (بخش ۵).

## ۱. راهاندازی یکباره

روی **کامپیوتر اپراتور** (نه سرور):

```
age-keygen -o polytranslate-backup.key
age-keygen -y polytranslate-backup.key
```

خروجی دستور دوم (خطی که با `age1` شروع میشود) کلید عمومی است. فقط همین خط را روی سرور در
`secrets/backup_recipients` بگذارید. فایل `polytranslate-backup.key` را در password manager یا
جای امن آفلاین نگه دارید؛ گمشدن آن یعنی هیچ backupی قابل بازیابی نیست.

روی سرور:

```
docker compose -f compose.yaml -f compose.prod.yaml --profile backup up -d backup
```

| تنظیم (`.env`) | پیشفرض | معنی |
|---|---|---|
| `PT_BACKUP_AT` | `03:00` | ساعت backup روزانه (UTC) |
| `PT_BACKUP_KEEP_DAYS` | `14` | backupهای قدیمیتر خودکار حذف میشوند (S-14) |

healthcheck سرویس (`backup.sh check`) وقتی جدیدترین backup از ۲۶ ساعت قدیمیتر باشد unhealthy میشود.

## ۲. backup دستی (مثلاً پیش از بهروزرسانی)

```
docker compose -f compose.yaml -f compose.prod.yaml --profile backup run --rm backup once
```

خروجی یک خط JSON با `backup_done` و نام فایل است. کنار هر فایل یک `.sha256` هم ساخته میشود.

## ۳. آزمون بازیابی (ماهانه و پس از هر تغییر زیرساخت)

`verify` backup را در یک دیتابیس موقت بازیابی میکند، تعداد ردیف هر جدول و نسخهٔ migration را با
دیتابیس زنده مقایسه میکند و دیتابیس موقت را حذف میکند. دیتابیس زنده دست نمیخورد.
کلید خصوصی از stdin خوانده میشود و روی سرور ذخیره نمیشود:

```
docker compose -f compose.yaml -f compose.prod.yaml --profile backup run --rm -T --entrypoint restore.sh backup verify /backups/<file>.dump.age - < polytranslate-backup.key
```

موفقیت: خط `restore_verified` با `revision` و `live_revision` برابر. تفاوت تعداد ردیفها برای
جدولهایی که پس از backup تغییر کردهاند طبیعی است.

## ۴. بازیابی واقعی (از دست رفتن یا خرابی دیتابیس)

1. سرویسهای نویسنده را متوقف کنید:
   `docker compose -f compose.yaml -f compose.prod.yaml stop bot listener relay translator deliverer janitor`
2. backup را در یک دیتابیس **جدید** بازیابی کنید (اسکریپت هرگز دیتابیس موجود را بازنویسی نمیکند):
   ```
   docker compose -f compose.yaml -f compose.prod.yaml --profile backup run --rm -T --entrypoint restore.sh backup restore /backups/<file>.dump.age - polytranslate_restored < polytranslate-backup.key
   ```
3. دیتابیس خراب را کنار بگذارید و دیتابیس بازیابیشده را جایگزین کنید (داخل کانتینر postgres، با نقش owner):
   ```
   docker compose exec postgres psql -U polytranslate -d postgres -c "ALTER DATABASE polytranslate RENAME TO polytranslate_broken" -c "ALTER DATABASE polytranslate_restored RENAME TO polytranslate"
   ```
4. `migrate` را اجرا کنید تا نقش runtime و grantها دوباره تنظیم شوند، سپس سرویسها را بالا بیاورید:
   ```
   docker compose -f compose.yaml -f compose.prod.yaml run --rm migrate
   docker compose -f compose.yaml -f compose.prod.yaml up -d
   ```
5. `outbox-status` را بررسی کنید (runbook عملیات، بخش ۶). کارهای outbox که پس از backup ساخته
   شده بودند از دست رفتهاند؛ پیامهای آن بازه دوباره ترجمه نمیشوند (RPO = فاصلهٔ آخرین backup).
6. پس از اطمینان، `polytranslate_broken` را حذف کنید.

## ۵. پشتیبانگیری از secrets

پس از هر تغییر در `secrets/` (بهخصوص `add-session-key`) یک کپی رمزشده از پوشه بگیرید و **خارج از
سرور** و جدا از backup دیتابیس نگه دارید، مثلاً:

```
tar -C secrets -cf - . | age -r <کلید عمومی اپراتور> > polytranslate-secrets-<date>.tar.age
```

## ۶. شاهد آزمون واقعی (2026-11-28)

روی محیط dev با یک کلید `age` موقت که فقط در tmpfs بود:

| بررسی | نتیجه |
|---|---|
| `backup.sh once` | `backup_done`، فایل رمزشده ۸۷٫۸ KB + `.sha256` |
| رمز بودن فایل | امضای `PGDMP` در فایل نبود |
| `backup.sh check` | موفق |
| `restore.sh verify` با کلید درست | `restore_verified`، revision `0005` = live، ۲۱ جدول |
| `restore.sh verify` با کلید اشتباه | خروج ۱، `restore_failed` |
| `restore.sh restore` به دیتابیس جدید | `restore_done` |
| `restore.sh restore` روی دیتابیس موجود | خروج ۱، «restore never overwrites» |

دیتابیس آزمون و کلیدهای موقت پس از آزمون حذف شدند.
