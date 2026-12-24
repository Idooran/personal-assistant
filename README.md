# עוזר אישי בוואטסאפ (Personal AI Assistant)

עוזר אישי פרטי שרץ 24/7 על שרת קטן משלך ומדבר איתך (ועם המשפחה) ישירות בוואטסאפ — עם זיכרון ארוך-טווח לכל קבוצה, טעינה דינאמית של כלים (MCP), תמלול הודעות קוליות, משימות מתוזמנות ומעקב עלות API יומי.

> **למי שלא רוצה להתעסק בטרמינל לבד:**
> פתחו את **Claude Code**, **Cursor** או **Antigravity** בתיקיית הריפו הזה, והדביקו את הפרומפט מ-[`prompts/01-interactive-setup-prompt.md`](prompts/01-interactive-setup-prompt.md).
> ה-AI ישאל אתכם מה מעניין אתכם מתוך התפריט, יעזור לבחור מודל וליצור API Key, ילווה את סריקת ה-QR של וואטסאפ ויתקין **רק** את מה שבחרתם.

---

## מה אפשר לחבר לעוזר? (מודולרי — בוחרים רק מה שצריך)

| תחום | מה הבוט יודע לעשות | איפה הקוד / ה-MCP |
|---|---|---|
| **ליבת הבוט בוואטסאפ** | צ׳אט בקבוצות פרטיות, זיכרון קבוע לכל קבוצה, תמלול קולי (Gemini Flash / Whisper), תזכורות ומשימות cron, התראת חריגת עלות API (`$10`/`$20`) | כלול כאן (`bot/`, `scripts/`) |
| **גשר וואטסאפ (WhatsApp Bridge)** | חיבור WhatsApp Web מקומי (Go `whatsmeow` מתוקן + MCP) | [`urh/whatsapp-mcp`](https://github.com/urh/whatsapp-mcp) |
| **משימות, מיילים ויומן** | Notion (כולל תזכורת שבועית ו-snooze), Gmail, Google Calendar | חבילות npm ציבוריות (`@notionhq/notion-mcp-server`, `@gongrzhe/server-gmail-autoauth-mcp`, `@cocal/google-calendar-mcp`) |
| **שופרסל** | חיפוש מוצרים, עריכת הזמנה קיימת וביצוע הזמנה (רק אחרי אישור מפורש) | [`urh/shufersal-mcp`](https://github.com/urh/shufersal-mcp) |
| **וולט (Wolt)** | השוואת סלים וביצוע הזמנה (בלי סיסמת גוגל — session token בלבד) | [`urh/wolt-mcp`](https://github.com/urh/wolt-mcp) |
| **מכבי שירותי בריאות** | קביעת תורים, בדיקות מעבדה וחידוש מרשמים | [`urh/maccabi-health`](https://github.com/urh/maccabi-health) |
| **אונטופו (מסעדות)** | חיפוש והזמנת מקומות במסעדות בארץ | [`erezd/ontopo-mcp`](https://github.com/erezd/ontopo-mcp) |
| **AliExpress ו-iHerb** | חיפוש מוצרים (משלוח לישראל בשקלים) והוספה לעגלה | כלול כאן (`bot/aliexpress_mcp.py`, `bot/iherb_mcp.py`) |
| **ערן אורגני** | חיפוש, עגלה ומשלוח תוצרת. התשלום בכרטיס ששמור בחשבון, ורק אחרי אישור של הסכום המדויק | כלול כאן (`bot/eran_organic/`, [`guide/eran-organic.md`](guide/eran-organic.md)) |
| **תמונות מהגן** | מאתר אוטומטית את הילד/ה בקבוצת הגן (Vision דו-שלבי + למידה מ-"לא"), מוודא עם ההורים ומעביר לאלבום המשפחתי | כלול כאן (`bot/gan_photos.py`) |
| **אופציונלי: אשראי והשקעות** | סקרייפר כרטיסי אשראי ישראליים (Max/Amex/Isracard), מיטב ומסלקה | כלול `finance/` + [`urh/ordernet-mcp`](https://github.com/urh/ordernet-mcp) + [`urh/swiftness-mcp`](https://github.com/urh/swiftness-mcp) *(דשבורד הפרישה האופציונלי יושב בנפרד ב-[`urh/prisha`](https://github.com/urh/prisha))* |

---

## מבנה הריפו

| נתיב | תפקיד |
|---|---|
| `prompts/01-interactive-setup-prompt.md` | **פרומפט ההקמה האינטראקטיבי** (מתאים גם ללא-מתכנתים) |
| `prompts/02-feature-modules.md` | פרומפטים עצמאיים להוספת פיצ׳ר בודד לבוט קיים |
| `AGENTS.md` | מדריך הקמה טכני מלא ל-AI / למפתח |
| `bot/` | קוד העוזר (תומך ב-Gemini/Antigravity SDK, Claude Code ו-Cursor, עם `mcp_gateway` לטעינה דינאמית ו-`cost_tracker`) |
| `scripts/` | סקריפטים מתוזמנים ב-`$0` עלות (דוח עלות יומי, תזכורת משימות Notion, קול) |
| `skills/` | הנחיות עבודה לפי תחום שנטענות רק כשצריך (חוסך טוקנים) |
| `finance/` | אופציונלי: סקרייפר מבודד לכרטיסי אשראי ישראליים |
| `systemd/` | קבצי שירות Linux עם graceful shutdown (`KillMode=mixed`) |
| `guide/` | מדריכי עומק לשרת ענן, וואטסאפ, חיבורי כסף, ו-relay ל-Grok Bot (`guide/grok-relay.md`) |

---

## בחירת מודל ועלויות

הבוט תומך במנועים (`BOT_AGENT_CLI` ב-`bot/.env.example`):
- **`claude` (Claude Code)** — ההקמה הכי פשוטה (אין צורך ב-GCP Billing).
- **`antigravity` (Google Gemini API)** — עברית טבעית ומעולה, כולל אפשרות לקרדיט חודשי מ-Google One (דורש חיבור GCP Billing והגדרת Spend Cap של `$10-$20`).
- **`cursor-agent`** — למי שכבר עובד עם Cursor.
- **`relay`** — העברת וואטסאפ ל-Grok Bot בלי קריאות AI (`$0`). קבוצה ייעודית יכולה להעביר כל הודעה; קבוצה משותפת מעבירה רק כשקוראים לעוזר בשם. ראו [`guide/grok-relay.md`](guide/grok-relay.md).

כל תשובה בווטסאפ מציגה בתחתית את העלות המדויקת שלה (`💸 $0.0xx`), ובשעה 21:00 רצה בדיקת תקציב שקטה שמתריעה ומציעה ייעול **רק** אם הקצב או השימוש המצטבר מתקרבים/עוברים את התקרה (`$10`/`$20`).

## אבטחה ופרטיות
- שום מפתח API, סיסמה, JID או קובץ דאטה לא נכנסים ל-Git (ראו `.gitignore`).
- כל הסיסמאות והטוקנים נשמרים בקובץ מקומי בשרת (`chmod 600`) מחוץ לריפו.
- פעולות שמשלמות כסף או שולחות הודעות/מיילים לאחרים דורשות אישור מפורש בצ׳אט.
