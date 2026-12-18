#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import asyncio, dataclasses, os, random, sqlite3, sys, time
from typing import Iterable, Optional
import requests
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus, ChatType
from telegram.ext import Application, ChatMemberHandler, CommandHandler, ContextTypes, CallbackQueryHandler, MessageHandler, filters

load_dotenv()
API_URL = "https://api.alquran.cloud/v1/ayah/"
TOTAL_AYAT = 6236
DB_PATH = os.environ.get("DB_PATH", "quran_bot.db")
DEFAULT_INTERVAL = max(1, int(os.environ.get("DEFAULT_INTERVAL", "30")))
LOOP_TICK_SECONDS = max(10, int(os.environ.get("LOOP_TICK_SECONDS", "30")))
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
LEGACY_OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
ACCESS_ERROR_MARKERS = (
    "chat not found", "bot was kicked", "bot is not a member",
    "bot is not an administrator", "need administrator rights",
    "not enough rights", "have no rights", "can't send messages",
    "cannot send messages", "chat_write_forbidden",
    "forbidden: bot was blocked", "bot was blocked by the user",
)

@dataclasses.dataclass
class ChannelConf:
    chat_id: str
    interval_minutes: int
    enabled: bool
    last_post_ts: int
    owner_id: int
    title: str
    chat_type: str
    access_state: str
    access_reason: str
    last_admin_sync: int

def db_connect():
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS channels (
        chat_id TEXT PRIMARY KEY, interval_minutes INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1, last_post_ts INTEGER NOT NULL DEFAULT 0,
        owner_id INTEGER NOT NULL DEFAULT 0, title TEXT NOT NULL DEFAULT '',
        chat_type TEXT NOT NULL DEFAULT '', access_state TEXT NOT NULL DEFAULT 'active',
        access_reason TEXT NOT NULL DEFAULT '', last_admin_sync INTEGER NOT NULL DEFAULT 0)""")
    con.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
        user_id INTEGER PRIMARY KEY, interval_minutes INTEGER NOT NULL DEFAULT 30,
        enabled INTEGER NOT NULL DEFAULT 1, last_post_ts INTEGER NOT NULL DEFAULT 0)""")
    cols = {r[1] for r in con.execute("PRAGMA table_info(channels)")}
    if "owner_id" not in cols:
        con.execute("ALTER TABLE channels ADD COLUMN owner_id INTEGER NOT NULL DEFAULT 0")
    migrations = {
        "title": "ALTER TABLE channels ADD COLUMN title TEXT NOT NULL DEFAULT ''",
        "chat_type": "ALTER TABLE channels ADD COLUMN chat_type TEXT NOT NULL DEFAULT ''",
        "access_state": "ALTER TABLE channels ADD COLUMN access_state TEXT NOT NULL DEFAULT 'active'",
        "access_reason": "ALTER TABLE channels ADD COLUMN access_reason TEXT NOT NULL DEFAULT ''",
        "last_admin_sync": "ALTER TABLE channels ADD COLUMN last_admin_sync INTEGER NOT NULL DEFAULT 0",
    }
    for name, statement in migrations.items():
        if name not in cols:
            con.execute(statement)
    con.execute("""CREATE TABLE IF NOT EXISTS destination_admins (
        chat_id TEXT NOT NULL, user_id INTEGER NOT NULL, first_name TEXT NOT NULL DEFAULT '',
        username TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(chat_id,user_id))""")
    if LEGACY_OWNER_ID:
        con.execute("UPDATE channels SET owner_id=? WHERE owner_id=0", (LEGACY_OWNER_ID,))
    con.commit()
    return con

def db_upsert_channel(con, chat_id, actor_id, minutes, title="", chat_type=""):
    con.execute("""INSERT INTO channels(chat_id,interval_minutes,enabled,last_post_ts,owner_id,title,chat_type)
        VALUES(?,?,1,0,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
        title=CASE WHEN excluded.title!='' THEN excluded.title ELSE channels.title END,
        chat_type=CASE WHEN excluded.chat_type!='' THEN excluded.chat_type ELSE channels.chat_type END""",
        (str(chat_id), minutes, actor_id, title or str(chat_id), chat_type))
    con.commit()

def _channel_from_row(r):
    return ChannelConf(r[0],r[1],bool(r[2]),r[3],r[4],r[5],r[6],r[7],r[8],r[9])

def db_get_channel(con, chat_id):
    r = con.execute("SELECT chat_id,interval_minutes,enabled,last_post_ts,owner_id,title,chat_type,access_state,access_reason,last_admin_sync FROM channels WHERE chat_id=?", (str(chat_id),)).fetchone()
    return _channel_from_row(r) if r else None

def db_list_channels(con) -> Iterable[ChannelConf]:
    for r in con.execute("SELECT chat_id,interval_minutes,enabled,last_post_ts,owner_id,title,chat_type,access_state,access_reason,last_admin_sync FROM channels ORDER BY chat_id").fetchall():
        yield _channel_from_row(r)

def db_set_access_state(con, chat_id, state, reason=""):
    row = con.execute("SELECT access_state FROM channels WHERE chat_id=?", (str(chat_id),)).fetchone()
    if not row: return False
    changed = (row[0] == "active") != (state == "active")
    con.execute("UPDATE channels SET access_state=?,access_reason=? WHERE chat_id=?", (state, reason or "", str(chat_id)))
    con.commit()
    return changed

def db_is_known_admin(con, chat_id, user_id):
    if not user_id: return False
    cached = con.execute("SELECT COUNT(*) FROM destination_admins WHERE chat_id=?", (str(chat_id),)).fetchone()[0]
    if cached:
        return con.execute("SELECT 1 FROM destination_admins WHERE chat_id=? AND user_id=?", (str(chat_id), user_id)).fetchone() is not None
    row = con.execute("SELECT 1 FROM channels WHERE chat_id=? AND owner_id=?", (str(chat_id), user_id)).fetchone()
    return row is not None

def db_add_destination_admin(con, chat_id, user):
    con.execute("""INSERT INTO destination_admins(chat_id,user_id,first_name,username,updated_at)
        VALUES(?,?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET
        first_name=excluded.first_name,username=excluded.username,updated_at=excluded.updated_at""",
        (str(chat_id), user.id, user.first_name or "", user.username or "", int(time.time())))
    con.commit()

def db_remove_destination_admin(con, chat_id, user_id):
    con.execute("DELETE FROM destination_admins WHERE chat_id=? AND user_id=?", (str(chat_id), user_id)); con.commit()

def db_list_destination_admins(con, chat_id):
    rows = con.execute("SELECT user_id FROM destination_admins WHERE chat_id=?", (str(chat_id),)).fetchall()
    if rows: return {int(r[0]) for r in rows}
    owner = con.execute("SELECT owner_id FROM channels WHERE chat_id=?", (str(chat_id),)).fetchone()
    return {int(owner[0])} if owner and owner[0] else set()

def db_touch_admin_sync(con, chat_id):
    con.execute("UPDATE channels SET last_admin_sync=? WHERE chat_id=?", (int(time.time()), str(chat_id))); con.commit()

def db_set_enabled(con, chat_id, enabled):
    cur=con.execute("UPDATE channels SET enabled=? WHERE chat_id=?",(int(enabled),str(chat_id))); con.commit(); return cur.rowcount>0

def db_set_interval(con, chat_id, minutes):
    cur=con.execute("UPDATE channels SET interval_minutes=? WHERE chat_id=?",(minutes,str(chat_id))); con.commit(); return cur.rowcount>0

def db_delete_channel(con, chat_id):
    con.execute("DELETE FROM destination_admins WHERE chat_id=?", (str(chat_id),))
    cur=con.execute("DELETE FROM channels WHERE chat_id=?",(str(chat_id),)); con.commit(); return cur.rowcount>0

def db_touch_posted(con, chat_id):
    con.execute("UPDATE channels SET last_post_ts=? WHERE chat_id=?",(int(time.time()),str(chat_id))); con.commit()

class QuranProvider:
    def __init__(self, timeout=10.0, retries=3, backoff=1.5):
        self.timeout,self.retries,self.backoff=timeout,retries,backoff
    def random_ayah_text(self) -> Optional[str]:
        idx=random.randint(1,TOTAL_AYAT)
        for attempt in range(1,self.retries+1):
            try:
                response=requests.get(API_URL+str(idx),timeout=self.timeout)
                if response.status_code==200:
                    d=response.json().get("data",{})
                    verse=d.get("text","").strip()
                    surah=d.get("surah",{}).get("name","").strip()
                    number=d.get("numberInSurah",0)
                    if verse: return f"{verse}\n\n({surah} • آية {number})\n\n— #قرآن #Quran"
            except Exception as exc: print(f"[HTTP] attempt {attempt} error: {exc}")
            if attempt<self.retries: time.sleep(self.backoff*attempt)
        return None

quran=QuranProvider()

def uid(update): return update.effective_user.id if update.effective_user else 0

async def private_only(update):
    return bool(update.effective_chat and update.effective_chat.type==ChatType.PRIVATE)

async def is_admin(bot, chat_id, user_id):
    try:
        m=await bot.get_chat_member(chat_id=int(chat_id),user_id=user_id)
        return m.status in (ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.OWNER)
    except Exception as exc:
        print(f"[AUTH] chat={chat_id} user={user_id}: {exc}"); return False

async def bot_can_post(bot, chat_id):
    try:
        chat=await bot.get_chat(int(chat_id))
        m=await bot.get_chat_member(chat_id=int(chat_id),user_id=bot.id)
        if chat.type==ChatType.CHANNEL:
            return m.status==ChatMemberStatus.OWNER or (m.status==ChatMemberStatus.ADMINISTRATOR and bool(getattr(m,"can_post_messages",False)))
        return m.status in (ChatMemberStatus.OWNER,ChatMemberStatus.ADMINISTRATOR) and bool(getattr(m,"can_send_messages",True))
    except Exception as exc:
        print(f"[BOT_ACCESS] chat={chat_id}: {exc}"); return False

async def authorized(update, context, chat_id):
    return await is_admin(context.bot,chat_id,uid(update)) and await bot_can_post(context.bot,chat_id)

def home_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📚 وجهاتي",callback_data="home:channels"),InlineKeyboardButton("➕ إضافة وجهة",callback_data="home:add")],
        [InlineKeyboardButton("⚙️ إعدادات النشر",callback_data="home:settings"),InlineKeyboardButton("ℹ️ المساعدة",callback_data="home:help")],
        [InlineKeyboardButton("🤍 استقبال الآيات في الخاص",callback_data="personal:home")]
    ])

def channel_kb(row):
    rows=[]
    if row.access_state == "active":
        rows.extend([
            [InlineKeyboardButton("⏱ تغيير الفاصل",callback_data=f"interval:{row.chat_id}"),InlineKeyboardButton("⏯ تفعيل/إيقاف",callback_data=f"toggle:{row.chat_id}")],
            [InlineKeyboardButton("🧪 آية تجريبية",callback_data=f"test:{row.chat_id}")],
        ])
    rows.extend([[InlineKeyboardButton("🗑 إزالة الوجهة",callback_data=f"remove:{row.chat_id}")],
                 [InlineKeyboardButton("⬅️ وجهاتي",callback_data="home:channels"),InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")]])
    return InlineKeyboardMarkup(rows)

def fmt_minutes(m):
    if m<60: return f"{m} دقيقة"
    if m%60==0 and m<1440: return f"{m//60} ساعة"
    if m%1440==0: return f"{m//1440} يوم"
    return f"{m} دقيقة"

async def show_home(update, edit=False):
    msg="🌙 مرحباً بك في آيات 🤍\n\nنشر آيات القرآن تلقائياً في القنوات والمجموعات، أو استقبالها في محادثتك الخاصة.\nاختر من القائمة:"
    if edit: await update.callback_query.edit_message_text(msg,reply_markup=home_kb())
    else: await update.effective_message.reply_text(msg,reply_markup=home_kb())

async def visible_channels(bot,user_id):
    con=db_connect()
    rows=list(db_list_channels(con))
    result=[]
    for row in rows:
        if db_is_known_admin(con,row.chat_id,user_id) or await is_admin(bot,row.chat_id,user_id): result.append(row)
    return result

async def show_channels(query,context):
    rows=await visible_channels(context.bot,query.from_user.id)
    if not rows:
        return await query.edit_message_text("📭 لا توجد وجهات مسجلة تستطيع إدارتها.\n\nأضف البوت إلى قناة أو مجموعة كمشرف مع صلاحية الإرسال، ثم ارجع إلى هنا.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("➕ إضافة وجهة",callback_data="home:add")],[InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")]]))
    kb=[]
    for r in rows:
        if r.access_state != "active": state="⚠️"
        else: state="🟢" if r.enabled else "⏸"
        title=r.title or r.chat_id
        if r.access_state == "active":
            try: title=(await context.bot.get_chat(int(r.chat_id))).title or title
            except Exception: pass
        status=" · الوصول مفقود" if r.access_state != "active" else ""
        kb.append([InlineKeyboardButton(f"{state} {title} · كل {fmt_minutes(r.interval_minutes)}{status}",callback_data=f"channel:{r.chat_id}")])
    kb.append([InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")])
    await query.edit_message_text("📚 وجهات النشر التي تستطيع إدارتها:\nاختر وجهة:",reply_markup=InlineKeyboardMarkup(kb))

async def on_start(update,context):
    if update.effective_chat and update.effective_chat.type==ChatType.PRIVATE: await show_home(update)

async def on_button(update,context):
    q=update.callback_query
    await q.answer()
    if q.message.chat.type!=ChatType.PRIVATE: return
    data=q.data or ""
    if data=="home:main": return await show_home(update,True)
    if data=="home:channels": return await show_channels(q,context)
    if data=="home:add":
        return await q.edit_message_text(
            "➕ ربط وجهة نشر\n\n• أضف البوت إلى القناة أو المجموعة كمشرف مع صلاحية إرسال الرسائل.\n• سيُسجّل البوت الوجهة تلقائياً عند منحه الصلاحية.\n• الإدارة والإعدادات تتم من الخاص عبر «وجهاتي».\n\nللقنوات العامة يمكنك أيضاً استخدام:\n/addchannel @username 30",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ رجوع",callback_data="home:main")]]))
    if data=="home:help":
        return await q.edit_message_text("ℹ️ طريقة الاستخدام\n\n• أضف البوت مشرفاً إلى قناة أو مجموعة مع صلاحية الإرسال.\n• ستُربط تلقائياً، ثم أدرها من «قنواتي» في الخاص.\n• جميع المشرفين الحاليين يستطيعون إدارة وجهة النشر.\n• يمكنك أيضاً تفعيل استقبال الآيات في الخاص.\n\nالفاصل من دقيقة إلى 7 أيام.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")]]))
    if data=="home:settings":
        return await q.edit_message_text("⚙️ إعدادات وجهات النشر\nتُطبّق على كل وجهات النشر التي تستطيع إدارتها.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("▶️ تفعيل وجهاتي",callback_data="all:enable")],[InlineKeyboardButton("⏸ إيقاف وجهاتي",callback_data="all:disable")],[InlineKeyboardButton("⬅️ رجوع",callback_data="home:main")]]))
    if data=="personal:home":
        con=db_connect()
        row=con.execute("SELECT interval_minutes,enabled FROM subscriptions WHERE user_id=?",(q.from_user.id,)).fetchone()
        if row:
            status="🟢 الاستقبال مفعّل" if row[1] else "⏸ الاستقبال متوقف"
            msg=f"🤍 استقبال الآيات في الخاص\n\n{status}\n⏱ الفاصل: {fmt_minutes(row[0])}"
            kb=[[InlineKeyboardButton("⏱ تغيير الفاصل",callback_data="personal:interval")],
                [InlineKeyboardButton("⏸ إيقاف الاستقبال" if row[1] else "▶️ تشغيل الاستقبال",callback_data="personal:toggle")],
                [InlineKeyboardButton("⬅️ الرئيسية",callback_data="home:main")]]
        else:
            msg="🤍 استقبال الآيات في الخاص\n\nفعّل الاشتراك لتصلك آية قرآنية تلقائياً في هذه المحادثة."
            kb=[[InlineKeyboardButton("▶️ ابدأ استقبال الآيات",callback_data="personal:start")],
                [InlineKeyboardButton("⬅️ الرئيسية",callback_data="home:main")]]
        return await q.edit_message_text(msg,reply_markup=InlineKeyboardMarkup(kb))
    if data=="personal:start":
        con=db_connect()
        con.execute("INSERT INTO subscriptions(user_id,interval_minutes,enabled,last_post_ts) VALUES(?,?,1,0) ON CONFLICT(user_id) DO UPDATE SET enabled=1",(q.from_user.id,DEFAULT_INTERVAL))
        con.commit()
        return await q.edit_message_text("✅ تم تفعيل استقبال الآيات في الخاص.\nستصلك أول آية في موعد دورة النشر القادمة.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ إعدادات الاستقبال",callback_data="personal:home")]]))
    if data=="personal:toggle":
        con=db_connect()
        row=con.execute("SELECT enabled FROM subscriptions WHERE user_id=?",(q.from_user.id,)).fetchone()
        if row: con.execute("UPDATE subscriptions SET enabled=? WHERE user_id=?",(0 if row[0] else 1,q.from_user.id)); con.commit()
        return await q.edit_message_text("تم تحديث حالة استقبال الآيات.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🤍 إعدادات الاستقبال",callback_data="personal:home")]]))
    if data=="personal:interval":
        opts=[1,5,15,30,60,180,360,720,1440]
        kb=[[InlineKeyboardButton(fmt_minutes(m),callback_data=f"personal:iv:{m}")] for m in opts]
        kb.append([InlineKeyboardButton("⬅️ رجوع",callback_data="personal:home")])
        return await q.edit_message_text("⏱ اختر الفاصل بين الآيات:",reply_markup=InlineKeyboardMarkup(kb))
    if data.startswith("personal:iv:"):
        try: minutes=int(data.rsplit(":",1)[1])
        except ValueError: return
        if not 1<=minutes<=10080: return
        con=db_connect()
        con.execute("UPDATE subscriptions SET interval_minutes=? WHERE user_id=?",(minutes,q.from_user.id)); con.commit()
        return await q.edit_message_text(f"✅ تم ضبط الفاصل على {fmt_minutes(minutes)}.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🤍 إعدادات الاستقبال",callback_data="personal:home")]]))
    if data.startswith("all:"):
        rows=await visible_channels(context.bot,q.from_user.id)
        con=db_connect()
        for r in rows:
            if await is_admin(context.bot,r.chat_id,q.from_user.id): db_set_enabled(con,r.chat_id,data.endswith("enable"))
        return await q.edit_message_text("✅ تم تحديث حالة النشر لوجهاتك.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")]]))
    if ":" not in data: return
    action,chat_id=data.split(":",1)
    if action != "interval": context.user_data.pop("await_interval_chat",None)
    con=db_connect()
    row=db_get_channel(con,chat_id)
    if not row: return await q.edit_message_text("لم تعد هذه الوجهة مسجلة.",reply_markup=home_kb())
    if not (db_is_known_admin(con,chat_id,q.from_user.id) or await is_admin(context.bot,chat_id,q.from_user.id)):
        return await q.edit_message_text("⛔️ لا تملك صلاحية إدارة هذه الوجهة.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📚 وجهاتي",callback_data="home:channels")]]))
    if action=="channel":
        title=row.title or chat_id
        if row.access_state == "active":
            try: title=(await context.bot.get_chat(int(chat_id))).title or title
            except Exception: pass
            state="🟢 النشر مفعّل" if row.enabled else "⏸ النشر متوقف"
            access="🟢 البوت يملك صلاحية الوصول والنشر"
        else:
            state="⚠️ النشر معلّق مؤقتاً"
            access="⚠️ " + (row.access_reason or "فقد البوت صلاحية الوصول أو الإرسال")
        msg=f"📌 {title}\n\n{state}\n{access}\n⏱ الفاصل المحفوظ: {fmt_minutes(row.interval_minutes)}"
        if row.access_state != "active": msg += "\n\nإعدادات الوجهة محفوظة. ستعود للعمل بعد إعادة إضافة البوت ومنحه صلاحية النشر."
        return await q.edit_message_text(msg,reply_markup=channel_kb(row))
    if row.access_state != "active" and action not in ("remove","remove_yes"):
        return await q.answer("الوصول إلى هذه الوجهة غير متاح حالياً. أعد صلاحيات البوت أولاً.",show_alert=True)
    if not await is_admin(context.bot,chat_id,q.from_user.id) and action not in ("remove","remove_yes"):
        return await q.answer("تعذر التحقق من صلاحياتك في هذه الوجهة حالياً.",show_alert=True)
    if action=="toggle":
        db_set_enabled(db_connect(),chat_id,not row.enabled)
        return await q.edit_message_text("✅ تم تحديث حالة النشر.",reply_markup=channel_kb(db_get_channel(db_connect(),chat_id)))
    if action=="interval":
        context.user_data["await_interval_chat"]=chat_id
        return await q.edit_message_text(f"⏱ أرسل الفاصل الجديد بالدقائق لهذه الوجهة {chat_id}.\nمثال: 30\nالحد: 1 إلى 10080 دقيقة.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("إلغاء",callback_data=f"channel:{chat_id}")]]))
    if action=="test":
        if not await bot_can_post(context.bot,chat_id):
            return await q.answer("البوت لا يملك صلاحية النشر في هذه القناة.",show_alert=True)
        msg=quran.random_ayah_text()
        if not msg: return await q.answer("تعذر جلب آية الآن.",show_alert=True)
        try:
            await context.bot.send_message(chat_id=int(chat_id),text=msg)
            return await q.answer("تم إرسال آية تجريبية.",show_alert=True)
        except Exception as exc:
            print(f"[TEST] {chat_id}: {exc}")
            return await q.answer("تعذر الإرسال. تحقق من صلاحيات البوت.",show_alert=True)
    if action=="remove":
        return await q.edit_message_text("⚠️ إزالة وجهة النشر ستوقف النشر فيها لجميع المشرفين. هل تريد المتابعة؟",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("نعم، إزالة",callback_data=f"remove_yes:{chat_id}")],[InlineKeyboardButton("إلغاء",callback_data=f"channel:{chat_id}")]]))
    if action=="remove_yes":
        db_delete_channel(db_connect(),chat_id)
        context.user_data.pop("await_interval_chat",None)
        return await q.edit_message_text("🗑 تمت إزالة الوجهة وإيقاف النشر.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📚 وجهاتي",callback_data="home:channels")]]))

async def on_interval_text(update,context):
    if not await private_only(update): return
    chat_id=context.user_data.get("await_interval_chat")
    if not chat_id: return
    try: minutes=int((update.message.text or "").strip())
    except ValueError: return await update.message.reply_text("أرسل رقماً صحيحاً بالدقائق.")
    if not 1<=minutes<=10080: return await update.message.reply_text("الفاصل يجب أن يكون بين 1 و10080 دقيقة.")
    if not await is_admin(context.bot,chat_id,uid(update)):
        context.user_data.pop("await_interval_chat",None)
        return await update.message.reply_text("⛔️ لم تعد تملك صلاحية إدارة القناة أو أن البوت لا يستطيع النشر.")
    db_set_interval(db_connect(),chat_id,minutes)
    context.user_data.pop("await_interval_chat",None)
    await update.message.reply_text(f"✅ تم ضبط الفاصل على {fmt_minutes(minutes)}.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📚 وجهاتي",callback_data="home:channels")]]))

async def cmd_addchannel(update,context):
    if not await private_only(update): return
    if not context.args: return await update.message.reply_text("الاستخدام: /addchannel @channel [minutes]")
    try: minutes=int(context.args[1]) if len(context.args)>1 else DEFAULT_INTERVAL
    except ValueError: minutes=0
    if not 1<=minutes<=10080: return await update.message.reply_text("الفاصل يجب أن يكون بين دقيقة و7 أيام.")
    try:
        chat=await context.bot.get_chat(context.args[0])
        if chat.type!=ChatType.CHANNEL: return await update.message.reply_text("هذا المعرّف لا يعود إلى قناة.")
        if not await is_admin(context.bot,str(chat.id),uid(update)): return await update.message.reply_text("يجب أن تكون مشرفاً في القناة.")
        if not await bot_can_post(context.bot,str(chat.id)): return await update.message.reply_text("أضف البوت مشرفاً مع صلاحية نشر الرسائل أولاً.")
        con=db_connect()
        db_upsert_channel(con,str(chat.id),uid(update),minutes,chat.title,chat.type)
        await refresh_destination_admins(context.bot,str(chat.id))
        db_set_access_state(con,str(chat.id),"active","")
        return await update.message.reply_text(f"✅ تمت إضافة {chat.title}.\n⏱ الفاصل: {fmt_minutes(minutes)}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📚 وجهاتي",callback_data="home:channels")]]))
    except Exception as exc:
        print(f"[ADD] {exc}")
        return await update.message.reply_text("تعذر الوصول للقناة. تأكد من اسمها وأن البوت مشرف فيها.")

async def refresh_destination_admins(bot, chat_id):
    """Cache human admins while the bot can still inspect the destination."""
    try:
        admins=await bot.get_chat_administrators(chat_id=int(chat_id))
        chat=await bot.get_chat(int(chat_id))
        con=db_connect()
        con.execute("UPDATE channels SET title=?,chat_type=? WHERE chat_id=?",
                    (chat.title or str(chat_id),chat.type,str(chat_id)))
        con.execute("DELETE FROM destination_admins WHERE chat_id=?",(str(chat_id),))
        for member in admins:
            user=member.user
            if not user.is_bot:
                db_add_destination_admin(con,chat_id,user)
        db_touch_admin_sync(con,chat_id)
        return True
    except Exception as exc:
        print(f"[ADMIN_SYNC] {chat_id}: {type(exc).__name__}: {exc}")
        try: db_touch_admin_sync(db_connect(),chat_id)
        except Exception: pass
        return str(exc)

async def notify_access_change(bot, chat_id, state, reason=""):
    con=db_connect()
    row=db_get_channel(con,chat_id)
    if not row: return
    recipients=db_list_destination_admins(con,chat_id)
    title=row.title or chat_id
    if state == "active":
        message=(f"✅ استُعيد الوصول إلى وجهة النشر\n\n{title}\n\n"
                 "عاد البوت بصلاحية النشر. إعدادات الوجهة محفوظة، ويمكن استئناف النشر وفق حالته السابقة.")
    else:
        label="تم إخراج البوت من الوجهة" if state == "removed" else "فقد البوت صلاحية النشر أو الإدارة"
        message=(f"⚠️ تنبيه بشأن وجهة النشر\n\n{title}\n\n{label}.\n"
                 f"التفاصيل: {reason or 'تعذر الوصول أو الإرسال'}\n\n"
                 "تم تعليق النشر مؤقتاً مع الاحتفاظ بالوجهة وإعداداتها. أعد إضافة البوت ومنحه صلاحية النشر لاستعادة الخدمة.")
    sent=0
    for user_id in sorted(recipients):
        try:
            await bot.send_message(chat_id=user_id,text=message)
            sent+=1
        except Exception as exc:
            print(f"[ACCESS_NOTICE] chat={chat_id} admin={user_id}: {type(exc).__name__}")
    print(f"[ACCESS_NOTICE] state={state} chat={chat_id} delivered={sent}/{len(recipients)}")

async def on_bot_membership(update,context):
    event=update.my_chat_member
    if not event or event.chat.type not in (ChatType.CHANNEL,ChatType.GROUP,ChatType.SUPERGROUP): return
    chat,new=event.chat,event.new_chat_member
    actor=event.from_user.id if event.from_user else 0
    con=db_connect()
    existing=db_get_channel(con,str(chat.id))
    title=chat.title or str(chat.id)
    if new.status in (ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.OWNER):
        can_post=(new.status==ChatMemberStatus.OWNER or chat.type!=ChatType.CHANNEL
                  or bool(getattr(new,"can_post_messages",False)))
        db_upsert_channel(con,str(chat.id),actor,DEFAULT_INTERVAL,title,chat.type)
        await refresh_destination_admins(context.bot,str(chat.id))
        if can_post:
            db_set_access_state(con,str(chat.id),"active","")
            if existing and existing.access_state != "active":
                await notify_access_change(context.bot,str(chat.id),"active")
            elif not existing and actor:
                try: await context.bot.send_message(actor,f"✅ تم ربط وجهة النشر {title}.\nيمكنك أنت وجميع المشرفين الحاليين إدارتها من زر وجهاتي.",reply_markup=home_kb())
                except Exception as exc: print(f"[CHANNEL] notification: {type(exc).__name__}")
        else:
            changed=db_set_access_state(con,str(chat.id),"no_permission","البوت مشرف لكنه لا يملك صلاحية نشر الرسائل")
            if changed: await notify_access_change(context.bot,str(chat.id),"no_permission","البوت مشرف لكنه لا يملك صلاحية نشر الرسائل")
        print(f"[DESTINATION] registered {chat.id} ({chat.type}); actor={actor}; can_post={can_post}")
        return
    if not existing: return
    if new.status in (ChatMemberStatus.LEFT,ChatMemberStatus.BANNED):
        state="removed"; reason="أُزيل البوت أو حُظر من الوجهة"
    else:
        state="no_permission"; reason="تغيّرت رتبة البوت أو سُحبت منه صلاحية الإرسال"
    changed=db_set_access_state(con,str(chat.id),state,reason)
    if changed: await notify_access_change(context.bot,str(chat.id),state,reason)
    print(f"[DESTINATION] access={state} chat={chat.id}; actor={actor}")

async def on_chat_member(update,context):
    event=update.chat_member
    if not event or event.chat.type not in (ChatType.CHANNEL,ChatType.GROUP,ChatType.SUPERGROUP): return
    con=db_connect()
    if not db_get_channel(con,str(event.chat.id)): return
    member=event.new_chat_member
    if member.user.is_bot: return
    if member.status in (ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.OWNER):
        db_add_destination_admin(con,event.chat.id,member.user)
    elif event.old_chat_member.status in (ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.OWNER):
        db_remove_destination_admin(con,event.chat.id,member.user.id)

async def legacy_notice(update,context):
    if update.effective_chat and update.effective_chat.type==ChatType.PRIVATE:
        await update.message.reply_text("لإدارة وجهات النشر استخدم الأزرار في /start.")

async def scheduler_loop(app):
    print(f"[LOOP] tick={LOOP_TICK_SECONDS}s default={DEFAULT_INTERVAL}m db={DB_PATH}")
    con=db_connect()
    while True:
        try:
            now=int(time.time())
            for row in list(db_list_channels(con)):
                if row.access_state == "active" and now-row.last_admin_sync >= 21600:
                    sync_result=await refresh_destination_admins(app.bot,row.chat_id)
                    if sync_result is not True and any(marker in str(sync_result).lower() for marker in ACCESS_ERROR_MARKERS):
                        reason="تعذر التحقق من صلاحيات الوجهة: " + str(sync_result)[:240]
                        changed=db_set_access_state(con,row.chat_id,"no_permission",reason)
                        if changed: await notify_access_change(app.bot,row.chat_id,"no_permission",reason)
                        continue
                if not row.enabled or row.access_state != "active" or (row.last_post_ts and now-row.last_post_ts<row.interval_minutes*60): continue
                msg=quran.random_ayah_text()
                if not msg: continue
                try:
                    await app.bot.send_message(chat_id=int(row.chat_id),text=msg)
                    db_touch_posted(con,row.chat_id); print(f"[POST] sent -> {row.chat_id}")
                    await asyncio.sleep(1)
                except Exception as exc:
                    print(f"[POST] error {row.chat_id}: {exc}")
                    err=str(exc).lower()
                    if any(marker in err for marker in ACCESS_ERROR_MARKERS):
                        reason="تعذر الإرسال: " + str(exc)[:240]
                        changed=db_set_access_state(con,row.chat_id,"no_permission",reason)
                        if changed: await notify_access_change(app.bot,row.chat_id,"no_permission",reason)
            subs=con.execute("SELECT user_id,interval_minutes,last_post_ts FROM subscriptions WHERE enabled=1").fetchall()
            for user_id,minutes,last_ts in subs:
                if last_ts and now-last_ts<minutes*60: continue
                msg=quran.random_ayah_text()
                if not msg: continue
                try:
                    await app.bot.send_message(chat_id=int(user_id),text=msg)
                    con.execute("UPDATE subscriptions SET last_post_ts=? WHERE user_id=?",(int(time.time()),user_id)); con.commit()
                    print(f"[DM] sent -> {user_id}")
                    await asyncio.sleep(1)
                except Exception as exc:
                    err=str(exc).lower()
                    print(f"[DM] delivery error for {user_id}: {type(exc).__name__}")
                    if "blocked" in err or "chat not found" in err:
                        con.execute("UPDATE subscriptions SET enabled=0 WHERE user_id=?",(user_id,)); con.commit()
        except Exception as exc: print(f"[LOOP] unexpected: {exc}")
        await asyncio.sleep(LOOP_TICK_SECONDS)

async def start_scheduler(application):
    application.bot_data["scheduler_task"] = asyncio.create_task(
        scheduler_loop(application), name="quran-scheduler"
    )

async def stop_scheduler(application):
    task = application.bot_data.pop("scheduler_task", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

def main():
    if not BOT_TOKEN: print("[CONFIG] BOT_TOKEN missing"); sys.exit(1)
    app=Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start",on_start))
    app.add_handler(CommandHandler("addchannel",cmd_addchannel))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,on_interval_text))
    for cmd in ("list","setinterval","enable","disable","removechannel","testpost","setinterval_all","enable_all","disable_all"):
        app.add_handler(CommandHandler(cmd,legacy_notice))
    app.add_handler(ChatMemberHandler(on_bot_membership,ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(on_chat_member,ChatMemberHandler.CHAT_MEMBER))
    app.post_init=start_scheduler
    app.post_shutdown=stop_scheduler
    print("[RUN] polling multi-admin button mode…")
    asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__=="__main__":
    try: main()
    except KeyboardInterrupt: print("[SYS] stopped by user.")