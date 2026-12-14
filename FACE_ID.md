# Face ID davomat tizimi

Hikvision yuz tanish qurilmalari → Telegram bot → PostgreSQL → Web panel → CRM.
4 ta filial, har biri alohida hisoblanadi.

> Bu faylda parol, token va maxfiy kalitlar yo'q. Ular `telegram_bot/.env` va `web/.env.web` da turadi (faqat egasi o'qiy oladi). Bu fayllarni hech kimga yubormang va zip ga qo'shmang.

---

## 1. Umumiy sxema

```
 Samarqand (192.0.2.151) ──┐  LAN, HTTP push
 Urgut ofis (192.0.2.30) ─┤  → 192.0.2.34:8095
                              │
 Pastdarg'om ─────────────────┤  Internet, HTTPS push
 Ko'chmas Mulk ───────────────┘  → https://davomat.asr21call-ai.uz/hik/<kalit>
                                     (Cloudflare tunnel → 127.0.0.1:8095)
                                        │
                              ┌─────────▼──────────┐
                              │  davomat-bot        │  Flask webhook + Telegram bot
                              │  telegram_bot/main.py│  bildirishnoma (rasm, ism, vaqt)
                              └─────────┬──────────┘
                                        │ attendance (xom hodisa)
                              ┌─────────▼──────────┐
                              │ PostgreSQL (docker) │  konteyner: davomat-db
                              │ baza: face_id_terminal
                              └─────────┬──────────┘
                                        │ har daqiqa: daily_attendance yig'iladi
                              ┌─────────▼──────────┐
                              │  davomat-web        │  FastAPI, 127.0.0.1:2020
                              │  web/app + frontend │  https://davomat.asr21call-ai.uz
                              └─────────┬──────────┘
                                        │ har daqiqa: birinchi kirish
                                        ▼
                                CRM (21crm) /accounts/attandance/
```

| Servis | Vazifasi | Tekshirish |
|---|---|---|
| `davomat-bot` | Qurilma hodisalarini qabul qiladi, Telegramga yuboradi | `systemctl status davomat-bot` |
| `davomat-web` | Web panel, API, kunlik yig'ish, CRM sinxroni | `systemctl status davomat-web` |
| `davomat-db` (docker) | PostgreSQL baza | `sudo docker ps \| grep davomat-db` |
| `cloudflared` | `davomat.asr21call-ai.uz` domeni | `systemctl status cloudflared` |

---

## 2. Filiallar va qurilmalar

| Filial | Prefiks | Ulanish | Qurilma manzili |
|---|---|---|---|
| Samarqand | yo'q (`5`, `12` ...) | LAN | 192.0.2.151 |
| Urgut ofis | `U-` | LAN | 192.0.2.30 |
| Pastdarg'om | `P-` | Domen orqali | `/hik/<kalit>` |
| Ko'chmas Mulk | `KM-` | Domen orqali | `/hik/<kalit>` (qurilma 192.0.2.105, o'z tarmog'ida) |

**Prefiks nima uchun kerak:** har bir qurilmada xodim ID lari 1, 2, 3 ... dan boshlanadi. Bazada ular aralashib ketmasligi uchun filial prefiksi qo'shiladi: Urgutdagi 5-xodim `U-5`, Pastdarg'omdagi 5-xodim `P-5`.

Sozlama `telegram_bot/.env` da:
- `HIKVISION_DEVICES=IP=Filial[:prefiks],...` — LAN qurilmalari (qurilma IP si bo'yicha aniqlanadi).
- `HIKVISION_REMOTE=kalit=Filial:prefiks,...` — domen orqali ulanadiganlar (URL dagi maxfiy kalit bo'yicha aniqlanadi).

Ro'yxatda yo'q IP dan kelgan hodisa qabul qilinmaydi, bot logida `Noma'lum qurilma` deb yoziladi.

### Qurilmani sozlash (Hikvision veb-interfeysi)

1. **Vaqt:** Configuration → System → Time → NTP yoki "Sync with computer time". Mintaqa: UTC+05:00 Toshkent. Qurilma vaqti xato bo'lsa, bot farqni avtomatik to'g'rilaydi (`device_clock` jadvali), lekin qurilmada ham to'g'ri qo'ygan ma'qul.
2. **Hodisa yuborish:** Configuration → Network → Advanced → HTTP Listening (yoki Alarm Server):
   - LAN filial: IP `192.0.2.34`, port `8095`, URL `/`, protokol HTTP.
   - Masofaviy filial: domen `davomat.asr21call-ai.uz`, port `443`, URL `/hik/<kalit>`, protokol HTTPS. Kalitni administratordan so'rang, u `.env` da turadi.
3. **Hodisa turi:** Event → Access Control → kirish hodisalari (yuz tanish) "Notify Surveillance Center" yoqilgan bo'lsin.
4. **Tekshirish:** qurilma oldidan o'ting. 1–2 soniyada Telegram guruhiga rasm, ism va vaqt kelishi kerak. Botda `/holat` qurilmadan oxirgi hodisa qachon kelganini ko'rsatadi.

---

## 3. Xodimlar

- **Xodim faqat Hikvision qurilmasi yoki iVMS-4200 orqali qo'shiladi.** Bot va web'da "qo'shish" yo'q, faqat tahrirlash bor.
- Qurilmada yangi odam birinchi marta o'tganda u bazaga avtomatik yoziladi (`AUTO_ADD_BRANCHES=*`, ya'ni barcha filiallarda). Ish boshlanishi standart qiymat bilan qo'yiladi (`DEFAULT_START`), adminlarga xabar boradi.
- Qurilmada ID qayta ishlatilsa (eski xodim o'chirilib, uning raqami yangi odamga berilsa) va eski xodim nofaol bo'lsa, yozuv yangi ism bilan qayta tiklanadi.
- Bot va web'da tahrirlanadi: ism, ish boshlanish va tugash vaqti, bo'lim, lavozim, faol yoki nofaol holat, CRM ID.

---

## 4. Davomat qanday hisoblanadi

- **Keldi** — kundagi birinchi kirish.
- **Ketdi** — kundagi oxirgi chiqish.
- **Kechikish** = birinchi kirish − ish boshlanish vaqti (`GRACE_MINUTES` daqiqa imtiyoz bilan, hozir 0). Hisobotda soat:daqiqa (`h:mm`) ko'rinishida chiqadi.
- **Avto ketish:** xodim "Ketdim" qilmasdan ketsa, kun tugagach uning belgilangan ketish vaqti (`work_end`) yoziladi. Hisobotda "(avto)" belgisi bilan ko'rinadi.
- **Holatlar:** `present` (vaqtida), `late` (kechikdi), `absent` (kelmadi), `leave` (sababli), `weekend` (dam olish), `holiday` (bayram), "Kutilmoqda" (ish vaqti hali boshlanmagan).
- **Dam olish kuni:** `WEEKEND_DAYS=6` (yakshanba).
- **Qo'lda tuzatish:** web → Davomat → "Tuzatish kiritish". Xom hodisalar o'zgarmaydi, tuzatish `attendance_adjustments` jadvaliga yoziladi.
- **Kim hisoblaydi:** `daily_attendance` jadvaliga faqat web servis yozadi (`web/app/services/aggregator.py`). U har daqiqada o'zgarish bor-yo'qligini tekshiradi, har kecha 00:30 da oxirgi 7 kunni qayta hisoblaydi. Xodim tahrirlansa (`config_version` oshadi), oxirgi 31 kun qayta hisoblanadi.
- **Saqlash muddati:** xom hodisalar 180 kun saqlanadi (`RETENTION_DAYS`).

---

## 5. Telegram bot

**Menyu:**
- 📅 Bugungi hisobot
- 📊 Haftalik hisobot
- 📥 Excel hisobot
- 👥 Xodimlar
- 🗂 Davomatni boshqarish (admin)
- ⚙️ Admin panel (superadmin)
- 🔔 Bildirishnomalar
- 🌐 Web panel

**Buyruqlar:**
- `/start` — menyuni ochadi.
- `/holat` — qurilmalar holati: oxirgi hodisa vaqti, soat farqi.
- `/sinx` — qurilma bilan sinxronlash. Hozir ishlamaydi, 9-bo'limga qarang.
- `/yangi` — qurilmadan kelgan, lekin bazada yo'q ID lar.

**Avtomatik ishlar:**
- har bir o'tish rasm bilan Telegramga yuboriladi;
- ish boshlangach adminlarga kelmagan va kechikkanlar ro'yxati boradi;
- har kuni 03:00 da eski yozuvlar tozalanadi.

Har kim bildirishnomalarni o'zi sozlaydi: qaysi filial va qaysi turdagi xabarlar kelsin.

**Excel hisobot ustunlari:** Ishga kelish vaqti | Ishga kelgan vaqti | Kechikkan vaqti (soat:daq) | Ishdan ketish vaqti | Ishdan ketgan vaqti | Erta ketgan vaqti | Ishlagan vaqti | Holat. Yig'ma varaqda kelgan, kelmagan va kechikkan kunlar soni hamda jami kechikish ham bor.

---

## 6. Web panel

- **Manzil:** https://davomat.asr21call-ai.uz
- **Kirish:** botdagi "🌐 Web panel" tugmasi orqali. Telegram ichida (Mini App) yoki brauzerda; brauzer havolasi 5 daqiqa amal qiladi. Kompyuterdan kirilganda panel brauzerda ochiladi.
- **Rollar:** Telegram ID bo'yicha tekshiriladi.

| Rol | Nima qila oladi |
|---|---|
| superadmin | Barcha 4 filial, adminlarni boshqarish, sozlamalar |
| admin | Faqat o'ziga biriktirilgan filiallar; tahrirlash va tuzatish |
| viewer | Faqat ko'rish |

**Sahifalar:**
- Bosh sahifa (statistika)
- Davomat (kunlik jadval va tuzatish)
- Xodimlar
- Hisobotlar (Excel)
- Adminlar
- Sozlamalar
- Audit

---

## 7. CRM integratsiyasi

- **Ishlash tartibi:** har daqiqada bugun kelgan xodimning birinchi kirishi CRM ga yuboriladi (`POST /accounts/attandance/check-in/`). Kechikish va jarimani CRM o'zi hisoblaydi.
- **Bog'lanish:** xodim CRM ga web → Xodimlar → tahrirlash → "CRM foydalanuvchi ID si" orqali bog'lanadi. ID siz xodim CRM ga yuborilmaydi.
- **Vaqt tuzatilsa:** CRM ga `set-arrival` ketadi. Oxirgi 31 kun ichida, faqat CRM ga oldin yuborilgan kunlar uchun.
- **Sababli kechikish:** web'da tuzatishda holat "Vaqtida keldi" yoki "Sababli" qilinib, sabab yozilsa, CRM ga `excuse` ketadi va jarima o'chadi.
- **Holat belgisi:** Xodimlar sahifasida ism yonida chiqadi. `CRM 15 ✓` — bugun yuborildi, `CRM 15 !` — xato bo'ldi (sababi belgi ustiga sichqoncha olib borilganda ko'rinadi).
- **Xato bo'lsa:** qayta urinadi, kutish oralig'i oshib boradi (2, 4, 8 … daqiqa), eng ko'pi 8 marta. CRM 403 qaytarsa (ruxsat yo'q), butun sinxron 10 daqiqaga to'xtaydi va sahifada qizil ogohlantirish chiqadi.
- **Hisob:** `web/.env.web` dagi `CRM_ATT_BASE_URL`, `CRM_ATT_USERNAME` va `CRM_ATT_PASSWORD`. Hisob CRM da admin yoki director guruhida bo'lishi kerak.
- **Yuborilmaydi:** ketish vaqti, chunki CRM API da bunday manzil yo'q. Kechikish imtiyozi (grace) ham API da yo'q, u CRM tomonida sozlanadi.
- **Kod:** `web/app/services/crm_sync.py`, `web/app/api/crm.py`. Holat `crm_checkins` jadvalida saqlanadi.

---

## 8. Ma'lumotlar bazasi

**Ulanish (serverda):**
```bash
sudo docker exec -it davomat-db psql -U davomat face_id_terminal
```
pgAdmin orqali ham ulanish mumkin: host `127.0.0.1`, port `5432`, baza `face_id_terminal`, foydalanuvchi `davomat`. Parol `.env` da.

| Jadval | Nima saqlanadi |
|---|---|
| `attendance` | Xom hodisalar (qurilmadan kelgan har bir o'tish) |
| `employees` | Xodimlar: ish vaqti, faol yoki nofaol, `crm_user_id` |
| `daily_attendance` | Kunlik natija: keldi, ketdi, kechikish, holat, `auto_out` |
| `attendance_adjustments` | Qo'lda kiritilgan tuzatishlar |
| `admins`, `admin_branches` | Web va bot foydalanuvchilari, ularning filiallari |
| `branches` | Filiallar va prefikslar |
| `device_clock` | Qurilma soati va server soati orasidagi farq |
| `crm_checkins` | CRM ga yuborish holati |
| `app_settings`, `calendar_days`, `config_version`, `audit_log` | Sozlamalar, bayramlar, versiya, o'zgarishlar tarixi |

**Namuna so'rov** (Ko'chmas Mulk, bugun):
```sql
SELECT e.emp_no, e.name, d.first_in, d.last_out, d.late_minutes, d.status
FROM daily_attendance d JOIN employees e USING (emp_no)
WHERE e.emp_no LIKE 'KM-%' AND d.day = current_date
ORDER BY d.first_in;
```

---

## 9. Muammo bo'lsa

| Belgi | Nima qilish kerak |
|---|---|
| Telegramga o'tish kelmayapti | `systemctl status davomat-bot`; `journalctl -u davomat-bot -n 50`; qurilmada HTTP Listening manzilini tekshiring |
| Masofaviy filialdan kelmayapti | `systemctl status cloudflared`; qurilmada URL `/hik/<kalit>`, port 443, HTTPS ekanini tekshiring |
| Vaqt xato | Botda `/holat` → soat farqi; qurilmada NTP ni yoqing |
| Yangi xodim bazada yo'q | U qurilmadan kamida bir marta o'tishi kerak; `AUTO_ADD_BRANCHES` ni tekshiring |
| Web'da raqamlar yangilanmayapti | `systemctl status davomat-web`; `journalctl -u davomat-web -n 50` |
| CRM ga ketmayapti | Xodimlar sahifasidagi qizil ogohlantirish yoki `!` belgisi; `journalctl -u davomat-web \| grep crm` |

**Qayta ishga tushirish:**
```bash
sudo systemctl restart davomat-bot
sudo systemctl restart davomat-web
```

**Ma'lum cheklov:** qurilmalardan xodimlar ro'yxatini tortib olish (ISAPI, `/sinx`) hozir ishlamaydi. Qurilmalar 80-portni (HTTP) yopgan, HTTPS sertifikat tekshiruvini o'chirishga ruxsat berilmagan. Hodisalar qabul qilishga bu ta'sir qilmaydi.

---

## 10. Fayllar

```
face_id_terminal/
├── telegram_bot/main.py      # bot + qurilma webhooki (port 8095)
├── telegram_bot/.env         # MAXFIY: bot tokeni, DB, qurilma parollari, masofaviy kalitlar
├── web/app/                  # FastAPI: api/, services/ (aggregator, reports, crm_sync), jobs/scheduler.py
├── web/.env.web              # MAXFIY: web va CRM sozlamalari
├── frontend/src/             # React panel (build: web/dist)
├── schema.sql                # baza sxemasi
└── FACE_ID.md                # shu fayl
```

**Frontendni qayta yig'ish:**
```bash
cd frontend
node node_modules/vite/bin/vite.js build
sudo systemctl restart davomat-web
```
