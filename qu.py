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

@dataclasses.dataclass
class ChannelConf:
    chat_id: str
    interval_minutes: int
    enabled: bool
    last_post_ts: int
    owner_id: int

def db_connect():
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS channels (
        chat_id TEXT PRIMARY KEY, interval_minutes INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1, last_post_ts INTEGER NOT NULL DEFAULT 0,
        owner_id INTEGER NOT NULL DEFAULT 0)""")
    cols = {r[1] for r in con.execute("PRAGMA table_info(channels)")}
    if "owner_id" not in cols:
        con.execute("ALTER TABLE channels ADD COLUMN owner_id INTEGER NOT NULL DEFAULT 0")
    if LEGACY_OWNER_ID:
        con.execute("UPDATE channels SET owner_id=? WHERE owner_id=0", (LEGACY_OWNER_ID,))
    con.commit()
    return con

def db_upsert_channel(con, chat_id, actor_id, minutes):
    con.execute("""INSERT INTO channels(chat_id,interval_minutes,enabled,last_post_ts,owner_id)
        VALUES(?,?,1,0,?) ON CONFLICT(chat_id) DO UPDATE SET enabled=1""",
        (str(chat_id), minutes, actor_id))
    con.commit()

def db_get_channel(con, chat_id):
    r = con.execute("SELECT chat_id,interval_minutes,enabled,last_post_ts,owner_id FROM channels WHERE chat_id=?", (str(chat_id),)).fetchone()
    return ChannelConf(r[0],r[1],bool(r[2]),r[3],r[4]) if r else None

def db_list_channels(con) -> Iterable[ChannelConf]:
    for r in con.execute("SELECT chat_id,interval_minutes,enabled,last_post_ts,owner_id FROM channels ORDER BY chat_id").fetchall():
        yield ChannelConf(r[0],r[1],bool(r[2]),r[3],r[4])

def db_set_enabled(con, chat_id, enabled):
    cur=con.execute("UPDATE channels SET enabled=? WHERE chat_id=?",(int(enabled),str(chat_id))); con.commit(); return cur.rowcount>0

def db_set_interval(con, chat_id, minutes):
    cur=con.execute("UPDATE channels SET interval_minutes=? WHERE chat_id=?",(minutes,str(chat_id))); con.commit(); return cur.rowcount>0

def db_delete_channel(con, chat_id):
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
    if update.effective_chat and update.effective_chat.type==ChatType.PRIVATE: return True
    if update.effective_message: await update.effective_message.reply_text("ℹ️ افتح المحادثة الخاصة مع البوت لإدارة القنوات.")
    return False

async def is_admin(bot, chat_id, user_id):
    try:
        m=await bot.get_chat_member(chat_id=int(chat_id),user_id=user_id)
        return m.status in (ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.OWNER)
    except Exception as exc:
        print(f"[AUTH] chat={chat_id} user={user_id}: {exc}"); return False

async def bot_can_post(bot, chat_id):
    try:
        m=await bot.get_chat_member(chat_id=int(chat_id),user_id=bot.id)
        return m.status==ChatMemberStatus.OWNER or (m.status==ChatMemberStatus.ADMINISTRATOR and bool(getattr(m,"can_post_messages",False)))
    except Exception as exc:
        print(f"[BOT_ACCESS] chat={chat_id}: {exc}"); return False

async def authorized(update, context, chat_id):
    return await is_admin(context.bot,chat_id,uid(update)) and await bot_can_post(context.bot,chat_id)

def home_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📚 قنواتي",callback_data="home:channels"),InlineKeyboardButton("➕ إضافة قناة",callback_data="home:add")],
        [InlineKeyboardButton("⚙️ إعدادات النشر",callback_data="home:settings"),InlineKeyboardButton("ℹ️ المساعدة",callback_data="home:help")]
    ])

def channel_kb(row):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⏱ تغيير الفاصل",callback_data=f"interval:{row.chat_id}"),InlineKeyboardButton("⏯ تفعيل/إيقاف",callback_data=f"toggle:{row.chat_id}")],
        [InlineKeyboardButton("🧪 آية تجريبية",callback_data=f"test:{row.chat_id}")],
        [InlineKeyboardButton("🗑 إزالة القناة",callback_data=f"remove:{row.chat_id}")],
        [InlineKeyboardButton("⬅️ القنوات",callback_data="home:channels"),InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")]
    ])

def fmt_minutes(m):
    if m<60: return f"{m} دقيقة"
    if m%60==0 and m<1440: return f"{m//60} ساعة"
    if m%1440==0: return f"{m//1440} يوم"
    return f"{m} دقيقة"

async def show_home(update, edit=False):
    msg="🌙 مرحباً بك في آيات 🤍\n\nنشر آيات من القرآن الكريم في قنواتك تلقائياً.\nاختر من القائمة:"
    if edit: await update.callback_query.edit_message_text(msg,reply_markup=home_kb())
    else: await update.effective_message.reply_text(msg,reply_markup=home_kb())

async def visible_channels(bot,user_id):
    rows=list(db_list_channels(db_connect()))
    result=[]
    for row in rows:
        if await is_admin(bot,row.chat_id,user_id): result.append(row)
    return result

async def show_channels(query,context):
    rows=await visible_channels(context.bot,query.from_user.id)
    if not rows:
        return await query.edit_message_text("📭 لا توجد قنوات مسجلة تستطيع إدارتها.\n\nأضف البوت إلى قناتك كمشرف مع صلاحية النشر، ثم ارجع إلى هنا.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("➕ إضافة قناة",callback_data="home:add")],[InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")]]))
    kb=[]
    for r in rows:
        state="🟢" if r.enabled else "⏸"
        try: title=(await context.bot.get_chat(int(r.chat_id))).title or r.chat_id
        except Exception: title=r.chat_id
        kb.append([InlineKeyboardButton(f"{state} {title} · كل {fmt_minutes(r.interval_minutes)}",callback_data=f"channel:{r.chat_id}")])
    kb.append([InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")])
    await query.edit_message_text("📚 القنوات التي تملك صلاحية إدارتها:\nاختر قناة:",reply_markup=InlineKeyboardMarkup(kb))

async def on_start(update,context):
    if await private_only(update): await show_home(update)

async def on_button(update,context):
    q=update.callback_query
    await q.answer()
    if q.message.chat.type!=ChatType.PRIVATE: return
    data=q.data or ""
    if data=="home:main": return await show_home(update,True)
    if data=="home:channels": return await show_channels(q,context)
    if data=="home:add":
        return await q.edit_message_text(
            "➕ إضافة قناة\n\n1. أضف البوت إلى القناة كمشرف.\n2. امنحه صلاحية نشر الرسائل.\n3. سيسجل البوت القناة تلقائياً.\n\nللقناة العامة يمكنك استخدام:\n/addchannel @username 30\n\nكل مشرف حالي في القناة يستطيع إدارتها.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ رجوع",callback_data="home:main")]]))
    if data=="home:help":
        return await q.edit_message_text("ℹ️ طريقة الاستخدام\n\n• أضف البوت مشرفاً مع صلاحية النشر.\n• افتح قنواتي واختر القناة.\n• غيّر الفاصل أو أوقف النشر أو أرسل آية تجريبية.\n• جميع المشرفين الحاليين يستطيعون الإدارة.\n\nالفاصل من دقيقة إلى 7 أيام.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")]]))
    if data=="home:settings":
        return await q.edit_message_text("⚙️ إعدادات النشر العامة\nتُطبّق على كل القنوات التي تستطيع إدارتها.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("▶️ تفعيل قنواتي",callback_data="all:enable")],[InlineKeyboardButton("⏸ إيقاف قنواتي",callback_data="all:disable")],[InlineKeyboardButton("⬅️ رجوع",callback_data="home:main")]]))
    if data.startswith("all:"):
        rows=await visible_channels(context.bot,q.from_user.id)
        con=db_connect()
        for r in rows:
            if await is_admin(context.bot,r.chat_id,q.from_user.id): db_set_enabled(con,r.chat_id,data.endswith("enable"))
        return await q.edit_message_text("✅ تم تحديث حالة النشر للقنوات التي تديرها.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 الرئيسية",callback_data="home:main")]]))
    if ":" not in data: return
    action,chat_id=data.split(":",1)
    if action != "interval": context.user_data.pop("await_interval_chat",None)
    row=db_get_channel(db_connect(),chat_id)
    if not row: return await q.edit_message_text("لم تعد هذه القناة مسجلة.",reply_markup=home_kb())
    if not await is_admin(context.bot,chat_id,q.from_user.id):
        return await q.edit_message_text("⛔️ لا تملك صلاحية إدارة القناة حالياً، أو أن البوت لا يملك صلاحية النشر.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📚 قنواتي",callback_data="home:channels")]]))
    if action=="channel":
        try: title=(await context.bot.get_chat(int(chat_id))).title or chat_id
        except Exception: title=chat_id
        state="🟢 النشر مفعّل" if row.enabled else "⏸ النشر متوقف"
        return await q.edit_message_text(f"📌 {title}\n\n{state}\n⏱ الفاصل: {fmt_minutes(row.interval_minutes)}",reply_markup=channel_kb(row))
    if action=="toggle":
        db_set_enabled(db_connect(),chat_id,not row.enabled)
        return await q.edit_message_text("✅ تم تحديث حالة النشر.",reply_markup=channel_kb(db_get_channel(db_connect(),chat_id)))
    if action=="interval":
        context.user_data["await_interval_chat"]=chat_id
        return await q.edit_message_text(f"⏱ أرسل الفاصل الجديد بالدقائق للقناة {chat_id}.\nمثال: 30\nالحد: 1 إلى 10080 دقيقة.",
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
            return await q.answer("تعذر النشر. تحقق من صلاحيات البوت.",show_alert=True)
    if action=="remove":
        return await q.edit_message_text("⚠️ إزالة القناة ستوقف النشر فيها لجميع المشرفين. هل تريد المتابعة؟",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("نعم، إزالة",callback_data=f"remove_yes:{chat_id}")],[InlineKeyboardButton("إلغاء",callback_data=f"channel:{chat_id}")]]))
    if action=="remove_yes":
        db_delete_channel(db_connect(),chat_id)
        context.user_data.pop("await_interval_chat",None)
        return await q.edit_message_text("🗑 تمت إزالة القناة وإيقاف النشر.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📚 قنواتي",callback_data="home:channels")]]))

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
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📚 قنواتي",callback_data="home:channels")]]))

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
        db_upsert_channel(db_connect(),str(chat.id),uid(update),minutes)
        return await update.message.reply_text(f"✅ تمت إضافة {chat.title}.\n⏱ الفاصل: {fmt_minutes(minutes)}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📚 قنواتي",callback_data="home:channels")]]))
    except Exception as exc:
        print(f"[ADD] {exc}")
        return await update.message.reply_text("تعذر الوصول للقناة. تأكد من اسمها وأن البوت مشرف فيها.")

async def on_bot_membership(update,context):
    event=update.my_chat_member
    if not event or event.chat.type!=ChatType.CHANNEL: return
    chat,new=event.chat,event.new_chat_member
    actor=event.from_user.id if event.from_user else 0
    if new.status in (ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.OWNER):
        can_post=new.status==ChatMemberStatus.OWNER or bool(getattr(new,"can_post_messages",False))
        if can_post:
            db_upsert_channel(db_connect(),str(chat.id),actor,DEFAULT_INTERVAL)
            if actor:
                try: await context.bot.send_message(actor,f"✅ تم ربط قناة {chat.title}.\nيمكنك أنت وجميع المشرفين الحاليين إدارتها من زر قنواتي.",reply_markup=home_kb())
                except Exception as exc: print(f"[CHANNEL] notification: {exc}")
            print(f"[CHANNEL] registered {chat.id}; actor={actor}")
    elif new.status in (ChatMemberStatus.LEFT,ChatMemberStatus.BANNED):
        con=db_connect(); con.execute("UPDATE channels SET enabled=0 WHERE chat_id=?",(str(chat.id),)); con.commit()

async def legacy_notice(update,context):
    await update.message.reply_text("لإدارة القنوات استخدم الأزرار في /start.")

async def scheduler_loop(app):
    print(f"[LOOP] tick={LOOP_TICK_SECONDS}s default={DEFAULT_INTERVAL}m db={DB_PATH}")
    con=db_connect()
    while True:
        try:
            now=int(time.time())
            for row in list(db_list_channels(con)):
                if not row.enabled or (row.last_post_ts and now-row.last_post_ts<row.interval_minutes*60): continue
                msg=quran.random_ayah_text()
                if not msg: continue
                try:
                    await app.bot.send_message(chat_id=int(row.chat_id),text=msg)
                    db_touch_posted(con,row.chat_id); print(f"[POST] sent -> {row.chat_id}")
                    await asyncio.sleep(1)
                except Exception as exc:
                    print(f"[POST] error {row.chat_id}: {exc}")
                    err=str(exc).lower()
                    if any(s in err for s in ("chat not found","bot was kicked","not enough rights")):
                        con.execute("UPDATE channels SET enabled=0 WHERE chat_id=?",(row.chat_id,)); con.commit()
        except Exception as exc: print(f"[LOOP] unexpected: {exc}")
        await asyncio.sleep(LOOP_TICK_SECONDS)

def main():
    if not BOT_TOKEN: print("[CONFIG] BOT_TOKEN missing"); sys.exit(1)
    app=Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start",on_start))
    app.add_handler(CommandHandler("addchannel",cmd_addchannel))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,on_interval_text))
    for cmd in ("list","setinterval","enable","disable","removechannel","testpost","setinterval_all","enable_all","disable_all"):
        app.add_handler(CommandHandler(cmd,legacy_notice))
    app.add_handler(ChatMemberHandler(on_bot_membership,ChatMemberHandler.MY_CHAT_MEMBER))
    async def post_init(application): application.create_task(scheduler_loop(application))
    app.post_init=post_init
    print("[RUN] polling multi-admin button mode…")
    asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__=="__main__":
    try: main()
    except KeyboardInterrupt: print("[SYS] stopped by user.")