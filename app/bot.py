"""Telegram handlers, background jobs (scan, deliver, heartbeat, prune) and app wiring."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from datetime import datetime, time as dtime, timedelta, timezone
from functools import wraps
from zoneinfo import ZoneInfo

from telegram import BotCommand, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, TelegramError, TimedOut
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler,
                          TypeHandler, filters)

from . import ai as ai_mod
from . import apply_profile as ap
from . import db, referral, signin, storage, ui
from . import world as world_mod
from . import linkedin_watch
from .apply_sites import SITES, login_sites
from .config import settings
from .timefmt import local_time
from .filters import (MAX_KEYWORDS, queries_for, MAX_LOCATIONS, POSTED, SENIOR_WORDS, Filters, location_label,
                      normalize_location, parse_applicants, parse_list,
                      parse_quiet_hours, parse_threshold, parse_years)
from .resume import ResumeError, build_profile, extract_text, find_name
from .scanner import Scanner, ai_allowed, in_cooldown, reevaluate_user, resting_until, user_context

log = logging.getLogger(__name__)
e = html.escape
SCAN_JOB, DELIVER_JOB = "scan-cycle", "deliver"
HEARTBEAT = settings.data_dir / "heartbeat"


# =============== sending (every bot message is tracked so Clear chat can delete it) ===============

async def send(bot, chat_id: int, text: str, kind: str = "ui", **kw):
    kw.setdefault("parse_mode", ParseMode.HTML)
    kw.setdefault("disable_web_page_preview", True)
    msg = await bot.send_message(chat_id, text, **kw)
    db.track_message(chat_id, msg.message_id, kind)
    return msg


async def reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str, **kw):
    return await send(ctx.bot, update.effective_chat.id, text, **kw)


async def track_incoming(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    m = update.effective_message
    if m and update.effective_chat and update.effective_chat.type == "private" and not update.callback_query:
        db.track_message(update.effective_chat.id, m.message_id, "user")


# =============== access control ===============

def _is_admin_id(uid: int) -> bool:
    return uid in settings.admin_ids


def register(update: Update) -> tuple:
    """Create/refresh the user row. Returns (row, is_new)."""
    tg = update.effective_user
    existing = db.get_user(tg.id)
    row = db.upsert_user(tg.id, update.effective_chat.id, tg.first_name or "", tg.username or "")
    if existing is None:
        if not row["filters"]:
            db.update_user(tg.id, filters=Filters().to_json())
        first_admin = not settings.admin_ids and not db.admins()
        if _is_admin_id(tg.id) or first_admin:
            db.update_user(tg.id, status="active", is_admin=1)
        elif settings.access_mode == "open" and db.count_users("active") < settings.max_users:
            db.update_user(tg.id, status="active")
        row = db.get_user(tg.id)
    elif _is_admin_id(tg.id) and not row["is_admin"]:
        db.update_user(tg.id, status="active", is_admin=1)
        row = db.get_user(tg.id)
    return row, existing is None


def active_only(fn):
    @wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user or not update.effective_chat or update.effective_chat.type != "private":
            return
        user, _ = register(update)
        if user["status"] != "active":
            msg = ("⏳ Your access request is waiting for the admin's approval." if user["status"] == "pending"
                   else "🚫 Access to this bot was removed.")
            if update.callback_query:
                await update.callback_query.answer(msg, show_alert=True)
            else:
                await reply(update, ctx, msg)
            return
        return await fn(update, ctx, user)
    return wrapper


def admin_only(fn):
    @wraps(fn)
    @active_only
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user):
        if not user["is_admin"]:
            return await reply(update, ctx, "Admins only.")
        return await fn(update, ctx, user)
    return wrapper


def load(user_id: int) -> tuple[Filters, object]:
    return user_context(db.get_user(user_id))


def save_filters(user_id: int, f: Filters) -> int:
    db.update_user(user_id, filters=f.to_json())
    return reevaluate_user(user_id)


# =============== /start, help, approvals ===============

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type != "private":
        return
    user, is_new = register(update)
    name = update.effective_user.first_name
    if user["status"] == "blocked":
        await reply(update, ctx, "🚫 Access to this bot was removed.")
        return
    if user["status"] == "pending":
        await reply(update, ctx, f"👋 Hi {e(name or '')}! Your access request was sent to the admin. "
                                 "You'll get a message here as soon as you're approved.")
        if is_new:
            await notify_admins_new_user(ctx, user)
        return
    await reply(update, ctx, ui.onboarding(name) + ("\n\n👑 You are the admin of this bot." if user["is_admin"]
                                                    and is_new else ""), reply_markup=ui.MAIN_KB)
    if not json.loads(user["resume"] or "null"):
        await reply(update, ctx, "📎 Send your resume as a file now (PDF, DOCX or TXT).", reply_markup=ui.TOUR_KB)


async def notify_admins_new_user(ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    who = f"{e(user['first_name'] or '')} (@{e(user['username'])})" if user["username"] else e(user["first_name"] or "")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve", callback_data=f"a:approve:{user['id']}"),
                                InlineKeyboardButton("🚫 Block", callback_data=f"a:block:{user['id']}")]])
    for a in db.admins():
        try:
            await send(ctx.bot, a["chat_id"], f"🆕 Access request from {who}\nID: <code>{user['id']}</code>",
                       reply_markup=kb)
        except TelegramError as err:
            log.warning("admin notify failed: %s", err)


async def set_access(ctx: ContextTypes.DEFAULT_TYPE, target: int, status: str) -> str:
    u = db.get_user(target)
    if not u:
        return f"No user {target}."
    if u["is_admin"] and status == "blocked":
        return "Can't block an admin."
    db.update_user(target, status=status)
    try:
        if status == "active":
            await send(ctx.bot, u["chat_id"], "🎉 You're approved! " + ui.onboarding(u["first_name"]),
                       reply_markup=ui.MAIN_KB)
            await send(ctx.bot, u["chat_id"], "📎 Send your resume as a file now (PDF, DOCX or TXT).",
                       reply_markup=ui.TOUR_KB)
    except TelegramError:
        pass
    return f"{'✅ Approved' if status == 'active' else '🚫 Blocked'} {e(u['first_name'] or '')} ({target})."


@admin_only
async def on_admin_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    _, action, target = q.data.split(":")
    msg = await set_access(ctx, int(target), "active" if action == "approve" else "blocked")
    await q.answer()
    await q.edit_message_text(msg, parse_mode=ParseMode.HTML)


@admin_only
async def cmd_approve(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    if not ctx.args or not ctx.args[0].isdigit():
        return await reply(update, ctx, "Usage: /approve <user id>")
    await reply(update, ctx, await set_access(ctx, int(ctx.args[0]), "active"))


@admin_only
async def cmd_block(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    if not ctx.args or not ctx.args[0].isdigit():
        return await reply(update, ctx, "Usage: /block <user id>")
    await reply(update, ctx, await set_access(ctx, int(ctx.args[0]), "blocked"))


@admin_only
async def cmd_users(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    s = db.global_stats()
    lines = [f"<b>👥 Users</b> — {s['users']} active, {s['pending_users']} waiting · {s['jobs']} jobs stored · "
             f"{s['sent_today']} alerts today"]
    icon = {"active": "🟢", "pending": "⏳", "blocked": "🚫"}
    for u in db.users():
        f, p = user_context(u)
        lines.append(f"{icon.get(u['status'], '?')} <code>{u['id']}</code> {e(u['first_name'] or '')}"
                     + (f" @{e(u['username'])}" if u["username"] else "") + (" 👑" if u["is_admin"] else "")
                     + (" ⏸" if u["paused"] else "") + (" 🤖" if ai_allowed(u) else "")
                     + f" · {len(f.keywords)} kw · resume {'✅' if p else '—'}")
    await reply(update, ctx, "\n".join(lines))


def set_ai_access(target: int, allowed: bool) -> str:
    u = db.get_user(target)
    if not u:
        return f"No user {target}."
    db.update_user(target, ai_allowed=1 if allowed else 0)
    if not allowed and u["is_admin"]:
        return f"{e(u['first_name'] or '')} is an admin: admins always use the Claude judge."
    return (f"🤖 Claude judge {'allowed' if allowed else 'turned off'} for {e(u['first_name'] or '')} ({target}).")


def worker_line(health: dict) -> str:
    login = {"host": "✅ this server's Claude login", "token": "✅ token", "api_key": "✅ API key"}.get(
        health.get("auth_source", ""), "✅" if health.get("auth") else "❌ missing")
    return (f" · model {e(health.get('model', ''))} · login {login}"
            f" · {health.get('used_last_hour', 0)}/{health.get('budget', 0)} calls this hour")


@admin_only
async def cmd_ai(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    """/ai · /ai allow <id> · /ai block <id>"""
    args = ctx.args or []
    if len(args) == 2 and args[0] in ("allow", "block") and args[1].isdigit():
        return await reply(update, ctx, set_ai_access(int(args[1]), args[0] == "allow"))
    st = ai_mod.status()
    if not st["enabled"]:
        return await reply(update, ctx, "🤖 Claude judge is <b>off</b> on this server (no AI_URL). "
                                        "Run <code>jobhunter ai login</code> on the server, then rebuild.")
    health = await ai_mod.AIClient().health() if settings.ai_url else None
    who = [u for u in db.users("active") if ai_allowed(u)]
    lines = ["<b>🤖 Claude judge</b>",
             f"Worker: {'✅ reachable' if health else '⚠️ not reachable'}" + (worker_line(health) if health else ""),
             f"State: {ui.AI_STATES.get(st['state'], st['state'])}" + (f" — {e(st['error'])}" if st["error"] else ""),
             f"Jobs judged in the last 24 h: {db.ai_calls_since(24)}",
             "Users with AI: " + (", ".join(f"{e(u['first_name'] or '')} <code>{u['id']}</code>" for u in who) or "—"),
             "", "<i>/ai allow &lt;id&gt; · /ai block &lt;id&gt; — it uses your Claude plan, so allow only people you "
                 "trust.</i>"]
    await reply(update, ctx, "\n".join(lines))


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(update, ctx, ui.HELP, reply_markup=ui.TOUR_KB)


async def cmd_intro(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Guided tour. Open to everyone (even users still waiting for approval)."""
    await reply(update, ctx, ui.intro_text(0), reply_markup=ui.intro_kb(0))


async def on_intro_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    arg = q.data.split(":", 1)[1]
    await q.answer()
    if arg == "done":
        user = db.get_user(update.effective_user.id)
        has_resume = bool(user and json.loads(user["resume"] or "null"))
        text = ("✅ You're all set — tap <b>⚙️ Filters</b> to fine-tune, or <b>🔍 Find jobs now</b>." if has_resume
                else "📎 <b>Send your resume as a file</b> (PDF, DOCX or TXT) to start getting matched jobs.")
        return await q.edit_message_text(text, parse_mode=ParseMode.HTML)
    page = int(arg) if arg.isdigit() else 0
    try:
        await q.edit_message_text(ui.intro_text(page), parse_mode=ParseMode.HTML, reply_markup=ui.intro_kb(page))
    except BadRequest as err:   # tapped the page counter: "message is not modified"
        if "not modified" not in str(err):
            raise


# =============== resume ===============

@active_only
async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    doc = update.message.document
    name = doc.file_name or "resume"
    if doc.file_size and doc.file_size > settings.max_resume_mb * 1024 * 1024:
        return await reply(update, ctx, f"That file is too big (max {settings.max_resume_mb:g} MB).")
    status = await reply(update, ctx, "📄 Reading your resume…")
    try:
        data = bytes(await (await doc.get_file()).download_as_bytearray())
        text = extract_text(data, name)
    except ResumeError as err:
        return await status.edit_text(f"⚠️ {e(str(err))}")
    except TelegramError as err:
        return await status.edit_text(f"⚠️ Couldn't download the file: {e(str(err))}")
    await store_resume(update, ctx, user["id"], name, data, text, status)


async def store_resume(update, ctx, uid: int, name: str, data: bytes, text: str, status_msg) -> None:
    profile = build_profile(text, name)
    storage.save_resume(uid, name, data, text, profile.to_dict())
    f, _ = load(uid)
    first_keywords = not f.keywords
    if first_keywords:
        f.keywords = profile.suggested_keywords[:MAX_KEYWORDS]
    if profile.years is not None and profile.years >= 4 and f.exclude_words == SENIOR_WORDS:
        f.exclude_words = ["principal", "director", "vp", "head"]   # experienced: allow senior roles
    db.update_user(uid, resume=json.dumps(profile.to_dict()), filters=f.to_json())
    reevaluate_user(uid)
    await status_msg.delete()
    db.forget_messages(update.effective_chat.id, [status_msg.message_id])
    await reply(update, ctx, ui.resume_text(profile, f)
                + ("\n\n✅ I set your keywords from your resume. Change them any time." if first_keywords else ""),
                reply_markup=ui.resume_kb(True))


@active_only
async def cmd_resume(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    f, p = load(user["id"])
    if not p:
        return await reply(update, ctx, "📎 No resume yet. Send it as a file (PDF, DOCX or TXT).")
    await reply(update, ctx, ui.resume_text(p, f), reply_markup=ui.resume_kb(True))


@active_only
async def on_resume_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    f, p = load(user["id"])
    if q.data == "r:usekw":
        if not p:
            return await q.answer("Send your resume first.", show_alert=True)
        f.keywords = p.suggested_keywords[:MAX_KEYWORDS]
        save_filters(user["id"], f)
        await q.answer("Keywords updated ✅")
        await q.edit_message_text(ui.resume_text(p, f), parse_mode=ParseMode.HTML, reply_markup=ui.resume_kb(True))
    elif q.data == "r:delete":
        storage.delete_user(user["id"])
        db.update_user(user["id"], resume=None)
        reevaluate_user(user["id"])
        await q.answer("Resume deleted")
        await q.edit_message_text("🗑 Resume deleted. Jobs will still come for your keywords, without a match %.")


# =============== filters ===============

@active_only
async def cmd_filters(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    f, p = load(user["id"])
    await reply(update, ctx, ui.filters_text(f, p.years if p else None), reply_markup=ui.filters_kb(f))


async def _edit(q, text: str, kb) -> None:
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest as err:   # "message is not modified"
        if "not modified" not in str(err):
            raise


def merge_keywords(f: Filters, new: list[str]) -> list[str]:
    """Append new titles (case-insensitive dedupe, up to MAX_KEYWORDS). Returns the ones added."""
    added = []
    for k in new:
        if len(f.keywords) >= MAX_KEYWORDS:
            break
        if k.lower() not in {x.lower() for x in f.keywords}:
            f.keywords.append(k)
            added.append(k)
    return added


async def _show_menu(q, f: Filters, p) -> None:
    try:
        await q.edit_message_text(ui.filters_text(f, p.years if p else None), parse_mode=ParseMode.HTML,
                                  reply_markup=ui.filters_kb(f))
    except BadRequest as err:   # "message is not modified"
        if "not modified" not in str(err):
            raise


@active_only
async def on_filter_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    uid = user["id"]
    f, p = load(uid)
    parts = q.data.split(":")
    key, arg = parts[1], (parts[2] if len(parts) > 2 else None)
    ctx.user_data.pop("awaiting", None)

    if key == "menu":
        await q.answer()
        return await _show_menu(q, f, p)
    if key in ("kw", "kwrm", "kwsug"):
        note = ""
        if key == "kwrm" and arg is not None and arg.isdigit() and int(arg) < len(f.keywords):
            removed = f.keywords.pop(int(arg))
            save_filters(uid, f)
            note = f"Removed {removed}"
        elif key == "kwsug" and p:
            added = merge_keywords(f, p.suggested_keywords)
            save_filters(uid, f)
            note = f"Added {len(added)}" + (" (list is full)" if len(f.keywords) >= MAX_KEYWORDS else "")
        await q.answer(note)
        return await _edit(q, ui.keywords_text(f, p), ui.keywords_kb(f, p))
    if key == "kwset":
        key = "kw"
    if key in ui.MULTI:
        attr, table, title = ui.MULTI[key]
        sel = list(getattr(f, attr))
        if arg == "any":
            sel = []
        elif arg in table:
            sel = [c for c in sel if c != arg] if arg in sel else sel + [arg]
        if arg is not None:
            setattr(f, attr, sel)
            save_filters(uid, f)
        await q.answer()
        return await q.edit_message_text(f"<b>{title}</b>\nTap to toggle. None selected = any.",
                                         parse_mode=ParseMode.HTML, reply_markup=ui.multi_kb(key, table, sel))
    if key == "posted":
        if arg in POSTED:
            f.posted = arg
            save_filters(uid, f)
            await q.answer(f"Date posted: {POSTED[arg]}")
            return await _show_menu(q, f, p)
        await q.answer()
        return await q.edit_message_text("<b>🕒 Date posted</b>", parse_mode=ParseMode.HTML,
                                         reply_markup=ui.posted_kb(f.posted))
    if key == "thr":
        if arg == "custom":
            ctx.user_data["awaiting"] = "thr"
            await q.answer()
            return await q.edit_message_text(ui.PROMPTS["thr"], parse_mode=ParseMode.HTML,
                                             reply_markup=ui.CANCEL_KB)
        if arg is not None and arg.isdigit():
            f.min_score = int(arg)
            n = save_filters(uid, f)
            await q.answer(f"Threshold {f.min_score}% · {n} jobs waiting to send")
            return await _show_menu(q, f, p)
        await q.answer()
        return await q.edit_message_text("<b>🎯 Match threshold</b>\nOnly jobs with match ≥ this are sent.",
                                         parse_mode=ParseMode.HTML, reply_markup=ui.threshold_kb(f.min_score))
    if key == "maxy":
        if arg is not None:
            f.max_years = None if arg == "auto" else (-1 if arg == "any" else float(arg))
            save_filters(uid, f)
            await q.answer("Saved")
            return await _show_menu(q, f, p)
        await q.answer()
        return await q.edit_message_text(
            "<b>🧮 Max years a job may ask for</b>\nAuto = your experience + 2.", parse_mode=ParseMode.HTML,
            reply_markup=ui.maxyears_kb(f.max_years))
    if key == "daily":
        f.daily_report = not f.daily_report
        save_filters(uid, f)
        await q.answer(f"Daily report: {'ON' if f.daily_report else 'off'}")
        return await _show_menu(q, f, p)
    if key == "ai":
        f.ai_judge = not f.ai_judge
        save_filters(uid, f)
        note = f"Claude judge: {'ON' if f.ai_judge else 'off'}"
        if f.ai_judge and not ai_allowed(user):
            note += " — waiting for the admin to allow AI for you"
        await q.answer(note, show_alert=f.ai_judge and not ai_allowed(user))
        return await _show_menu(q, f, p)
    if key == "ea":
        f.easy_apply = not f.easy_apply
        save_filters(uid, f)
        await q.answer(f"Easy Apply only: {'ON' if f.easy_apply else 'off'}")
        return await _show_menu(q, f, p)
    if key == "reset":
        keep = f.keywords
        f = Filters(keywords=keep)
        save_filters(uid, f)
        await q.answer("Filters reset (keywords kept)")
        return await _show_menu(q, f, p)
    if key == "done":
        await q.answer("Saved ✅")
        n = len(db.deliveries(uid, ("pending",)))
        return await q.edit_message_text(
            "✅ <b>Filters saved.</b>\n\n" + e(ui.summary(f, p.years if p else None)) +
            (f"\n\n📬 {n} matching jobs are on their way." if n else
             "\n\nNew searches run in the next cycle (every few minutes)."),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Find jobs now", callback_data="s:scan")]]))
    if key in ui.PROMPTS:
        ctx.user_data["awaiting"] = key
        await q.answer()
        return await q.edit_message_text(ui.PROMPTS[key], parse_mode=ParseMode.HTML, reply_markup=ui.CANCEL_KB)
    await q.answer()


def apply_text_setting(f: Filters, key: str, text: str) -> str:
    """Update f from what the user typed. Returns a confirmation. Raises ValueError with a friendly message."""
    t = text.strip()
    if key == "kw":
        kws = parse_list(t, MAX_KEYWORDS)
        if not kws:
            raise ValueError("Send at least one job title.")
        f.keywords = kws
        return f"🔎 Job titles: {', '.join(kws)}"
    if key == "kwadd":
        new = parse_list(t, 20)
        if not new:
            raise ValueError("Send at least one job title, e.g. ML Engineer")
        if len(f.keywords) >= MAX_KEYWORDS:
            raise ValueError(f"You already have {MAX_KEYWORDS} titles (the max). Remove one first with /titles.")
        added = merge_keywords(f, new)
        skipped = [k for k in new if k not in added]
        msg = f"➕ Added: {', '.join(added) or 'nothing new'}"
        return msg + (f" · skipped (already there or list full): {', '.join(skipped)}" if skipped else "")
    if key == "loc":
        locs = list(dict.fromkeys(normalize_location(x) for x in parse_list(t, MAX_LOCATIONS)))
        if not locs:
            raise ValueError("Send at least one location.")
        f.locations = locs
        return f"📍 Locations: {', '.join(location_label(x) for x in locs)}"
    if key == "excl":
        f.exclude_words = [] if t.lower() == "none" else [w.lower() for w in parse_list(t, 30, 30)]
        return f"🚫 Skipping titles with: {', '.join(f.exclude_words) or 'nothing'}"
    if key == "comp":
        f.exclude_companies = [] if t.lower() == "none" else parse_list(t, 50, 60)
        return f"🏢 Skipping companies: {', '.join(f.exclude_companies) or 'none'}"
    if key == "apps":
        f.max_applicants = parse_applicants(t)
        return f"👥 Max applicants: {f.max_applicants or 'any'}"
    if key == "quiet":
        f.quiet_start, f.quiet_end = parse_quiet_hours(t)
        return "🌙 Quiet hours off" if f.quiet_start is None else f"🌙 Quiet {f.quiet_start}:00–{f.quiet_end}:00"
    if key == "myy":
        f.my_years = None if t.lower() == "auto" else parse_years(t)
        return f"👤 Experience: {'from resume' if f.my_years is None else f'{f.my_years:g} yrs'}"
    if key == "thr":
        f.min_score = parse_threshold(t)
        return f"🎯 Threshold: {f.min_score}%"
    raise ValueError("Unknown setting")


@active_only
async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    key = ctx.user_data.get("awaiting")
    if not key:
        question = question_for_reply(user["id"], update.message)
        if question is not None:
            return await answer_question(update, ctx, user, question, update.message.text)
        return await reply(update, ctx, "Use the menu below 👇, or send me your resume as a file.",
                           reply_markup=ui.MAIN_KB)
    f, p = load(user["id"])
    try:
        msg = apply_text_setting(f, key, update.message.text)
    except ValueError as err:
        return await reply(update, ctx, f"⚠️ {e(str(err))}", reply_markup=ui.CANCEL_KB)
    ctx.user_data.pop("awaiting", None)
    save_filters(user["id"], f)
    if key in ("kw", "kwadd"):
        return await reply(update, ctx, f"✅ {e(msg)}\n\n" + ui.keywords_text(f, p), reply_markup=ui.keywords_kb(f, p))
    await reply(update, ctx, f"✅ {e(msg)}\n\n" + ui.filters_text(f, p.years if p else None),
                reply_markup=ui.filters_kb(f))


def _quick_setting(key: str, usage: str):
    @active_only
    async def handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
        text = " ".join(ctx.args or [])
        if not text:
            ctx.user_data["awaiting"] = key
            return await reply(update, ctx, ui.PROMPTS[key], reply_markup=ui.CANCEL_KB)
        f, _ = load(user["id"])
        try:
            msg = apply_text_setting(f, key, text)
        except ValueError as err:
            return await reply(update, ctx, f"⚠️ {e(str(err))}\nUsage: {usage}")
        n = save_filters(user["id"], f)
        await reply(update, ctx, f"✅ {e(msg)}" + (f"\n📬 {n} matching jobs waiting to send." if n else ""))
    return handler


# =============== jobs: buttons, saved, insights, status ===============

@active_only
async def on_job_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    _, status, job_id = q.data.split(":", 2)
    if status not in ui.JOB_STATES or not db.set_status(user["id"], job_id, status):
        return await q.answer()
    row = db.get_delivery(user["id"], job_id)
    await q.answer({"applied": "Marked applied ✅", "saved": "Saved ⭐", "hidden": "Hidden",
                    "sent": "Undone"}[status])
    state = ui.JOB_STATES[status]
    await q.edit_message_text(ui.job_text(row, state), parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                              reply_markup=ui.job_kb(row, state))


@active_only
async def on_referral_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    job_id = q.data.split(":", 1)[1]
    row = db.get_delivery(user["id"], job_id)
    if not row:
        return await q.answer("That job is no longer available.", show_alert=True)
    await q.answer("Writing your referral messages…")
    f, p = load(user["id"])
    name = (p.name if p and p.name else "") or _name_from_saved_resume(user["id"]) or (user["first_name"] or "")
    years = f.years(p.years if p else None) if (p or f.my_years is not None) else None
    matched = json.loads(row["details"] or "{}").get("match", {}).get("matched", [])
    ref = referral.build(row["title"], row["company"], job_id, row["url"], matched, p, name, years,
                         fallback_role=f.keywords[0] if f.keywords else "")
    kb = ui.referral_kb(ref, referral.clean_company(row["company"]))
    note = ""
    text = storage.resume_text(user["id"])
    if ai_allowed(user) and text:   # Claude writes them straight away; the templates are the fallback
        busy = ctx.user_data.setdefault("referring", set())
        if job_id in busy:
            return
        busy.add(job_id)
        msg = await reply(update, ctx, f"🤖 Claude is writing your referral messages for <b>{e(row['title'])}</b>… "
                                       "(about 20–40 s)")
        client = ai_mod.AIClient()
        try:
            ai_ref = await client.referral(ai_mod.referral_payload(row, text, "", name, years))
        finally:
            await client.close()
            busy.discard(job_id)
        try:
            await msg.delete()
        except TelegramError:
            pass
        if ai_ref:
            return await reply(update, ctx, ui.ai_referral_text(ai_ref, row["title"], row["company"]), reply_markup=kb)
        log.info("referral by Claude failed for %s: %s", user["id"], client.last_error)
        note = f"⚠️ <i>{e(ui.ai_error_text(client.last_error))}, so here are the standard messages.</i>\n\n"
    await reply(update, ctx, note + ui.referral_text(ref, row["title"], row["company"]), reply_markup=kb)


@active_only
async def on_prepare_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    """✍️ Prepare application: Claude writes a cover note + screening answers for this job (cached)."""
    q = update.callback_query
    job_id = q.data.split(":", 1)[1]
    row = db.get_delivery(user["id"], job_id)
    if not row:
        return await q.answer("That job is no longer available.", show_alert=True)
    if not ai_allowed(user):
        return await q.answer("✍️ Prepare uses Claude, which the admin hasn't turned on for you yet. "
                              "Use 🤝 Referral message meanwhile.", show_alert=True)
    if not storage.resume_text(user["id"]):
        return await q.answer("Send your resume first (as a file), so Claude can write in your words.",
                              show_alert=True)
    prof = ap.ApplyProfile.from_dict(storage.load_apply_profile(user["id"]))
    missing = prof.missing() if prof else ["the whole 📝 Application form"]
    kit = db.get_prepared(user["id"], job_id)
    if not kit:
        busy = ctx.user_data.setdefault("preparing", set())
        if job_id in busy:
            return await q.answer("Already writing this one…")
        busy.add(job_id)
        await q.answer("Claude is writing your application…")
        msg = await reply(update, ctx, f"✍️ Claude is writing your application for <b>{e(row['title'])}</b>… "
                                       "(about 30–60 s)")
        client = ai_mod.AIClient()
        try:
            kit = await client.prepare(ai_mod.prepare_payload(row, storage.resume_text(user["id"]),
                                                              prof.for_claude() if prof else {},
                                                              storage.load_answers(user["id"])))
        finally:
            await client.close()
            busy.discard(job_id)
        if not kit:
            log.info("prepare failed for %s: %s", user["id"], client.last_error)
            return await msg.edit_text(f"⚠️ {e(ui.ai_error_text(client.last_error))}. Try again in a few "
                                       "minutes, or use 🤝 Referral message.", parse_mode=ParseMode.HTML)
        db.put_prepared(user["id"], job_id, kit)
        try:
            await msg.delete()
        except TelegramError:
            pass
    else:
        await q.answer()
    for text in ui.prep_messages(kit, row["title"], row["company"], missing):
        await reply(update, ctx, text)
    if not prof:
        await reply(update, ctx, "💡 Fill the 📝 Application form once and the answers use your real notice period, "
                                 "CTC and details.", reply_markup=ui.MAIN_KB)
    for question in kit.get("unknown") or []:   # what this job's form will ask that we don't know yet
        db.add_question(user["id"], job_id, question)
    await ask_questions(ctx.bot, user, row["title"])


# =============== 🔐 remote sign-in to job sites (login container + public link) ===============

SIGNIN_POLL_S = 5


@active_only
async def cmd_signin(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    if not ai_allowed(user):
        return await reply(update, ctx, "🔐 Site sign-in is for auto-apply, which uses Claude: ask the admin to turn "
                                        "Claude on for you first.")
    if not signin.SigninClient().enabled:
        return await reply(update, ctx, ui.signin_off_text(bool(user["is_admin"])))
    await reply(update, ctx, ui.signin_text(storage.session_status(user["id"])),
                reply_markup=ui.signin_kb(login_sites(), storage.session_status(user["id"])))


@active_only
async def on_signin_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    site = q.data.split(":", 1)[1]
    if site not in login_sites() or not ai_allowed(user):
        return await q.answer("Not available.", show_alert=True)
    client = signin.SigninClient()
    try:
        url = await client.create(user["id"], site) if client.enabled else None
    finally:
        await client.close()
    if not url:
        return await q.answer("The sign-in service isn't reachable right now. Try again in a minute.", show_alert=True)
    await q.answer()
    label = SITES[site]["label"]
    await reply(update, ctx, ui.signin_link_text(label), reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"🔐 Open {label} login (10 min)", url=url)]]))
    name = f"signin-{user['id']}-{site}"
    for old in ctx.job_queue.get_jobs_by_name(name):
        old.schedule_removal()
    ctx.job_queue.run_repeating(signin_poll, interval=SIGNIN_POLL_S, first=SIGNIN_POLL_S, name=name,
                                data={"uid": user["id"], "chat": user["chat_id"], "site": site,
                                      "token": signin.token_of(url), "until": time.time() + 11 * 60})


async def signin_poll(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Wait for the user to tap Save in the remote browser, then store that site's cookies."""
    d = ctx.job.data
    client = signin.SigninClient()
    try:
        st = await client.status(d["token"])
    finally:
        await client.close()
    label = SITES[d["site"]]["label"]
    status, text = st.get("status"), ""
    if status == "collected" and st.get("cookies"):
        storage.save_session(d["uid"], d["site"], st["cookies"])
        log.info("user %s signed in to %s (%d cookies)", d["uid"], d["site"], len(st["cookies"]))
        text = f"✅ <b>Signed in to {e(label)}.</b> Auto-apply can use it now. Sign out any time: /signin"
    elif status in ("expired", "failed", "unknown") or time.time() > d["until"]:
        text = f"⌛ The {e(label)} sign-in link expired without saving. Get a new one: /signin"
    elif status == "error" and time.time() > d["until"]:
        text = "⚠️ The sign-in service stopped answering. Try again: /signin"
    if text:
        ctx.job.schedule_removal()
        await send(ctx.bot, d["chat"], text)


@active_only
async def on_signout_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    site = q.data.split(":", 1)[1]
    if site in login_sites() and storage.delete_session(user["id"], site):
        await q.answer(f"Signed out of {SITES[site]['label']}")
    else:
        await q.answer("Not signed in")
    st = storage.session_status(user["id"])
    await q.edit_message_text(ui.signin_text(st), parse_mode=ParseMode.HTML, reply_markup=ui.signin_kb(login_sites(), st))


# =============== the answer bank: Claude asks, you answer once ===============

MAX_OPEN_ASKS = 3


async def ask_questions(bot, user, job_title: str = "") -> int:
    """Send waiting questions (a few at a time) as messages you reply to. Returns how many were sent."""
    asked = len(db.questions(user["id"], ("asked",)))
    sent = 0
    for q in db.questions(user["id"], ("open",))[:max(0, MAX_OPEN_ASKS - asked)]:
        msg = await send(bot, user["chat_id"], ui.question_text(q["question"], job_title),
                         reply_markup=ForceReply(input_field_placeholder="Your answer (or: skip)"))
        db.question_asked(q["id"], msg.message_id)
        sent += 1
    return sent


async def answer_question(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user, q, text: str) -> None:
    answer = " ".join((text or "").split())[:300]
    if answer.lower() in ("skip", "-", "/skip", "pass"):
        db.close_question(q["id"], None)
        await reply(update, ctx, "⏭ Skipped. I'll write “[to confirm]” where a form asks it.", reply_markup=ui.MAIN_KB)
    else:
        db.close_question(q["id"], answer)
        storage.save_answer(user["id"], q["question"], answer)
        await reply(update, ctx, f"✅ Saved: <i>{e(q['question'])}</i> → <b>{e(answer)}</b>\n"
                                 "I'll use it for every form that asks this. See all: /answers", reply_markup=ui.MAIN_KB)
    await ask_questions(ctx.bot, user)


def question_for_reply(user_id: int, message) -> object | None:
    """The question this text answers: the one replied to, else (one question waiting) that one."""
    to = getattr(message, "reply_to_message", None)
    if to is not None:
        return db.question_by_message(user_id, to.message_id)
    waiting = db.questions(user_id, ("asked",))
    return waiting[0] if len(waiting) == 1 else None


@active_only
async def cmd_answers(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    items = storage.load_answers(user["id"])
    await reply(update, ctx, ui.answers_text(items, len(db.questions(user["id"], ("open", "asked")))),
                reply_markup=ui.answers_kb(items))
    await ask_questions(ctx.bot, user)


@active_only
async def on_answer_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    _, action, idx = q.data.split(":", 2)
    if action == "del" and idx.isdigit() and storage.delete_answer(user["id"], int(idx)):
        await q.answer("Deleted")
    else:
        await q.answer("Already gone")
    items = storage.load_answers(user["id"])
    await q.edit_message_text(ui.answers_text(items, 0), parse_mode=ParseMode.HTML, reply_markup=ui.answers_kb(items))


def _name_from_saved_resume(user_id: int) -> str:
    """Resumes uploaded before names were parsed: read it from the saved text."""
    path = storage.user_dir(user_id) / "resume.txt.extracted"
    try:
        return find_name(path.read_text()[:2000]) if path.exists() else ""
    except OSError:
        return ""


@active_only
async def cmd_saved(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    out = []
    for status, title in (("saved", "⭐ Saved"), ("applied", "✅ Applied")):
        rows = db.deliveries(user["id"], (status,), limit=25)
        if rows:
            out.append(f"<b>{title}</b>")
            out += [f"• <a href=\"{e(r['url'])}\">{e(r['title'])}</a> — {e(r['company'])}"
                    + (f" ({r['score']}%)" if r["score"] is not None else "") for r in rows]
    await reply(update, ctx, "\n".join(out) or "Nothing saved yet. Tap ⭐ Save or ✅ Applied on a job.")


@active_only
async def cmd_insights(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    rows = db.deliveries(user["id"], ("pending",) + db.SHOWN, since_hours=24 * 30)
    await reply(update, ctx, ui.insights_text(rows))


@active_only
async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    f, p = load(user["id"])
    s = db.user_stats(user["id"])
    nxt = next(iter(ctx.application.job_queue.get_jobs_by_name(SCAN_JOB)), None)
    cooldown = in_cooldown()
    lines = [
        f"<b>📊 Status</b> — {'⏸ paused' if user['paused'] else '▶️ active'}",
        f"🔁 Scans every {settings.scan_every_minutes:g} min"
        + (f" · next at {local_time(nxt.next_t)}" if nxt and nxt.next_t else ""),
        f"🕘 Last scan: {e(db.get_meta('last_cycle_at', 'never'))} — {e(db.get_meta('last_cycle', '-'))}",
    ]
    if cooldown:
        lines.append(f"😴 LinkedIn resting until {local_time(cooldown)} after repeated rate limits (fresh start then)"
                     if resting_until() else f"🐢 LinkedIn rate limit: waiting until {local_time(cooldown)}")
    lines += [
        "",
        f"📬 Sent today: {s.get('sent_today', 0)} · total {sum(s.get(k, 0) for k in db.SHOWN)}",
        f"✅ Applied {s.get('applied', 0)} · ⭐ Saved {s.get('saved', 0)} · 🙈 Hidden {s.get('hidden', 0)}",
        f"⏳ Queued {s.get('pending', 0)} · 🔄 Being checked {s.get('waiting', 0) + s.get('ai_wait', 0)} · "
        f"🚫 Filtered out {s.get('rejected', 0)}",
        f"📄 Resume: {'✅ ' + e(p.file_name) if p else '— (send it as a file)'}",
        f"🔎 {len(f.keywords)} keywords × {len(f.locations)} locations = "
        f"{len(queries_for(f))} LinkedIn searches per check",
    ]
    await reply(update, ctx, "\n".join(lines))


@active_only
async def cmd_pause(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    paused = 0 if user["paused"] else 1
    db.update_user(user["id"], paused=paused)
    await reply(update, ctx, "⏸ Alerts paused. Tap ⏯ again to resume." if paused else
                "▶️ Alerts resumed — new jobs will arrive within a few minutes.")


@active_only
async def cmd_deleteme(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    if ctx.args and ctx.args[0].lower() == "confirm":
        await clear_chat(ctx.bot, update.effective_chat.id, keep_jobs=False)
        storage.delete_user(user["id"])
        db.delete_user(user["id"])
        return await ctx.bot.send_message(update.effective_chat.id,
                                          "🗑 All your data (resume, filters, job history) is deleted. "
                                          "Send /start to begin again.")
    await reply(update, ctx, "⚠️ This deletes your resume, filters and job history.\n"
                             "Send <code>/deleteme confirm</code> to continue.")


# =============== 📝 application form (Telegram Mini App) ===============

def form_data(user_id: int) -> tuple[dict, bool]:
    """(answers to pre-fill the form with, already saved?)"""
    signed_in = {k: v["saved"] or "yes" for k, v in storage.session_status(user_id).items()}
    u = db.get_user(user_id)
    # display only ("Saving to your bot account: …"); what gets saved is decided by Telegram's sender ID
    extra = {"signed_in": signed_in, "account": {"id": user_id, "name": (u["first_name"] if u else "") or ""}}
    saved = ap.ApplyProfile.from_dict(storage.load_apply_profile(user_id))
    if saved:
        return saved.to_dict() | extra, True
    _, prof = load(user_id)
    text = storage.resume_text(user_id)
    guess = ap.guess_from_resume(text, (prof.name if prof else "") or find_name(text), prof.years if prof else None)
    return guess.to_dict() | extra, False


@active_only
async def cmd_form(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    data, saved = form_data(user["id"])
    await reply(update, ctx, ui.form_intro_text(saved), reply_markup=ui.form_kb(ui.form_url(settings.form_url, data)))


@active_only
async def on_web_app_data(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    raw = update.effective_message.web_app_data.data or ""
    if len(raw.encode()) > ap.MAX_FORM_BYTES:
        return await reply(update, ctx, "⚠️ That form was too large. Shorten your answers and save again.",
                           reply_markup=ui.MAIN_KB)
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    prof, errors = ap.from_form(data)
    if errors:
        fresh = form_data(user["id"])[0]
        url = ui.form_url(settings.form_url, (data | {k: fresh[k] for k in ("signed_in", "account")})
                          if isinstance(data, dict) else form_data(user["id"])[0])
        return await reply(update, ctx, "⚠️ <b>Not saved</b>, please fix:\n" + "\n".join(f"• {e(x)}" for x in errors),
                           reply_markup=ui.form_kb(url))
    storage.save_apply_profile(user["id"], prof.to_dict())
    login = [k for k in prof.active_sites() if SITES[k]["kind"] == "login"]
    log.info("user %s saved the application form (%d auto-apply sites)", user["id"], len(prof.active_sites()))
    await reply(update, ctx, ui.apply_profile_text(prof, login, storage.session_status(user["id"])),
                reply_markup=ui.MAIN_KB)


async def on_back_to_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(update, ctx, "Menu 👇", reply_markup=ui.MAIN_KB)


# =============== clear chat ===============

async def clear_chat(bot, chat_id: int, keep_jobs: bool) -> int:
    ids = db.tracked_messages(chat_id, keep_kinds=("job",) if keep_jobs else ())
    deleted = 0
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        try:
            await bot.delete_messages(chat_id, chunk)
            deleted += len(chunk)
        except TelegramError as err:
            log.info("delete_messages: %s", err)
        db.forget_messages(chat_id, chunk)
    return deleted


@active_only
async def cmd_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    await reply(update, ctx, "🧹 <b>Clear this chat?</b>\nTelegram lets bots delete messages from the last 48 h.",
                reply_markup=ui.CLEAR_KB)


@active_only
async def on_clear_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    await q.answer()
    if q.data == "c:cancel":
        db.forget_messages(q.message.chat_id, [q.message.message_id])
        return await q.message.delete()
    n = await clear_chat(ctx.bot, q.message.chat_id, keep_jobs=q.data == "c:keepjobs")
    await send(ctx.bot, q.message.chat_id, f"✨ Chat cleared ({n} messages).", reply_markup=ui.MAIN_KB)


# =============== scanning & delivery ===============

def _lock(app: Application) -> asyncio.Lock:
    return app.bot_data.setdefault("scan_lock", asyncio.Lock())


async def run_cycle(app: Application, only_user: int | None = None):
    async with _lock(app):
        res = await Scanner().run(only_user=only_user)
        if only_user is None:
            db.set_meta("last_cycle_at", local_time(db.iso()))
            db.set_meta("last_cycle", res.summary())
            db.record_cycle(res)
    if "rate limit" in (res.error or "") and watcher_on() and not linkedin_watch.recently_ran():
        app.create_task(run_linkedin_watch(app, "rate limit just now"))   # 🩺 Claude looks at it right away
    await deliver_all(app)
    return res


# =============== 🩺 LinkedIn watcher (Claude keeps the LinkedIn scanner healthy) ===============

def watcher_on() -> bool:
    return bool(settings.ai_url) and settings.linkedin_watch_minutes > 0


async def run_linkedin_watch(app: Application, trigger: str = "scheduled") -> dict | None:
    lock = app.bot_data.setdefault("watch_lock", asyncio.Lock())
    if lock.locked():
        return None
    async with lock:
        try:
            out = await linkedin_watch.check(trigger)
        except Exception:
            log.exception("LinkedIn watcher crashed")
            return None
    if out and out["decision"]["notify"]:
        d = out["decision"]
        text = (f"🩺 <b>LinkedIn watcher</b> (Claude)\n<b>{e(out['done'][:1].upper() + out['done'][1:])}</b>"
                + (f"\n{e(d['reason'])}" if d["reason"] else ""))
        for a in db.admins():
            try:
                await send(app.bot, a["chat_id"], text, kind="system")
            except TelegramError as err:
                log.warning("watcher message to admin %s failed: %s", a["id"], err)
    return out


async def linkedin_watch_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await run_linkedin_watch(ctx.application)


async def scheduled_cycle(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if _lock(ctx.application).locked():
        return
    try:
        await run_cycle(ctx.application)
    except Exception:
        log.exception("scan cycle crashed")


@active_only
async def cmd_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    if update.callback_query:
        await update.callback_query.answer()
    f, _ = load(user["id"])
    if not f.keywords:
        return await reply(update, ctx, "Set some keywords first: send your resume or tap ⚙️ Filters → 🔎 Keywords.")
    last = user["last_manual_scan"]
    if last and (db.now() - datetime.fromisoformat(last + "+00:00")).total_seconds() < settings.manual_scan_cooldown_s:
        return await reply(update, ctx, "⏱ You just scanned. Automatic scans run every "
                                        f"{settings.scan_every_minutes:g} min, so new jobs will still come.")
    if _lock(ctx.application).locked():
        return await reply(update, ctx, "🔄 A scan is already running — new jobs will arrive in a moment.")
    db.update_user(user["id"], last_manual_scan=db.iso())
    msg = await reply(update, ctx, f"🔍 Running {len(queries_for(f))} LinkedIn searches… "
                                   "(requests are spaced out to avoid being blocked, ~1–3 min)")
    res = await run_cycle(ctx.application, only_user=user["id"])
    s = db.user_stats(user["id"])
    await msg.edit_text(f"✅ Done: {e(res.summary())}\n⏳ {s.get('pending', 0)} still queued", parse_mode=ParseMode.HTML)


def _send_lock(app: Application) -> asyncio.Lock:
    return app.bot_data.setdefault("send_lock", asyncio.Lock())


async def deliver_all(app: Application) -> int:
    """Send pending jobs. Runs every minute, even while a scan is still going, so matches arrive as soon as
    they're scored. Its own lock stops two deliveries sending the same job twice."""
    async with _send_lock(app):
        return await _deliver(app)


async def _deliver(app: Application) -> int:
    total = 0
    hour = datetime.now(ZoneInfo(settings.timezone)).hour
    for u in db.users("active"):
        if u["paused"]:
            continue
        f, _ = user_context(u)
        if f.in_quiet_hours(hour):
            continue
        for row in db.deliveries(u["id"], ("pending",), limit=settings.max_per_cycle):
            try:
                msg = await send(app.bot, u["chat_id"], ui.job_text(row), kind="job", reply_markup=ui.job_kb(row))
            except Forbidden:
                log.info("user %s blocked the bot: pausing", u["id"])
                db.update_user(u["id"], paused=1)
                break
            except TelegramError as err:
                log.warning("send to %s failed: %s", u["id"], err)
                break
            db.mark_sent(u["id"], row["job_id"], msg.message_id)
            total += 1
            await asyncio.sleep(0.4)
    return total


async def deliver_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _send_lock(ctx.application).locked():
        await deliver_all(ctx.application)


# =============== "is it working?", watchdog, daily report ===============

def _minutes_since(ts: str | None) -> float | None:
    if not ts:
        return None
    t = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return (db.now() - t).total_seconds() / 60


def _uptime_min(app) -> float:
    return (time.time() - app.bot_data.setdefault("started_at", time.time())) / 60


def _fmt_uptime(minutes: float) -> str:
    if minutes < 60:
        return f"{int(minutes)} min"
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f} h"
    return f"{minutes / 1440:.1f} days"


def local_midnight_utc() -> datetime:
    tz = ZoneInfo(settings.timezone)
    return datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def health_state(app) -> dict:
    last = db.last_cycle()
    age = _minutes_since(last["ts"]) if last else None
    cooldown = in_cooldown()
    verdict = ui.health_verdict(age, last["error"] if last else "", cooldown, settings.scan_every_minutes,
                                _uptime_min(app))
    return {"verdict": verdict, "last": dict(last) if last else None, "last_age": age, "cooldown": cooldown,
            "error": last["error"] if last else ""}


@active_only
async def cmd_alive(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    if update.callback_query:
        await update.callback_query.answer()
    app = ctx.application
    f, p = load(user["id"])
    h = health_state(app)
    nxt = next(iter(app.job_queue.get_jobs_by_name(SCAN_JOB)), None)
    next_in = ((nxt.next_t - datetime.now(timezone.utc)).total_seconds() / 60) if nxt and nxt.next_t else None
    text, kb = ui.alive_text({
        **h, "next_in": next_in, "interval": settings.scan_every_minutes,
        "today": db.user_window(user["id"], local_midnight_utc()), "uptime_h": _fmt_uptime(_uptime_min(app)),
        "paused": bool(user["paused"]), "keywords": f.keywords,
        "locations": [location_label(x) for x in f.locations], "posted": POSTED.get(f.posted, f.posted),
        "easy_apply": f.easy_apply, "has_resume": p is not None,
        "ai": ai_mod.status() if ai_allowed(user) and f.ai_judge else None,
    })
    await reply(update, ctx, text, reply_markup=kb)


@active_only
async def on_alive_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    if q.data == "alive:resume":
        db.update_user(user["id"], paused=0)
        await q.answer("Alerts resumed ▶️")
        await q.edit_message_text("▶️ <b>Alerts resumed</b> — I'm hunting for you again.", parse_mode=ParseMode.HTML)
    else:
        await q.answer()


def watchdog_problem(app) -> str:
    """'' when healthy, else a short description of what's wrong."""
    h = health_state(app)
    if h["cooldown"]:
        if resting_until():
            return (f"LinkedIn kept rate-limiting ({db.get_meta('rest_reason') or 'repeatedly'}), so LinkedIn scanning "
                    f"is resting until {local_time(h['cooldown'])}: no LinkedIn requests at all, so its limit clears "
                    "completely, then a fresh start. 🌍 /world jobs keep coming meanwhile.")
        return f"LinkedIn rate-limited the scanner; paused until {local_time(h['cooldown'])}"
    limit = max(15.0, 4 * settings.scan_every_minutes)
    if h["last_age"] is None:
        return "" if _uptime_min(app) <= limit else f"no scan has run since the bot started {_uptime_min(app):.0f} min ago"
    if h["last_age"] > limit:
        return f"no scan for {h['last_age']:.0f} min (last error: {h['error'] or 'none'})"
    recent = [c for c in _recent_cycles(3)]
    if len(recent) == 3 and all(c["error"] for c in recent):
        return f"the last 3 scans failed: {recent[0]['error']}"
    a = ai_mod.status()
    down = _minutes_since(a["failing_since"]) if a["enabled"] and a["state"] == "offline" else None
    if down is not None and down >= 30:
        return f"the Claude judge has been offline for {down:.0f} min ({a['error']}); alerts use the keyword match"
    return ""


def _recent_cycles(n: int):
    with db.conn() as c:
        return c.execute("SELECT * FROM cycles ORDER BY ts DESC LIMIT ?", (n,)).fetchall()


async def watchdog_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await run_watchdog(ctx.application)


async def run_watchdog(app) -> str:
    problem = watchdog_problem(app)
    was_open = db.get_meta("alert_open") == "1"
    if problem and not was_open:
        msg = f"🔴 <b>Job Hunter problem</b>\n{e(problem)}\n\nI'll keep retrying and tell you when it's fixed."
        db.set_meta("alert_open", "1")
    elif not problem and was_open:
        msg = "✅ <b>Job Hunter is back to normal</b> — scanning again."
        db.set_meta("alert_open", "0")
    else:
        return ""
    log.warning("watchdog: %s", problem or "recovered")
    for a in db.admins():
        try:
            await send(app.bot, a["chat_id"], msg)
        except TelegramError as err:
            log.warning("watchdog notify failed: %s", err)
    return msg


async def daily_report_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await send_daily_reports(ctx.application)


async def send_daily_reports(app) -> int:
    cycles = db.cycles_since(24)
    start = db.now() - timedelta(hours=24)
    sent = 0
    for u in db.users("active"):
        f, _ = user_context(u)
        if u["paused"] or not f.daily_report:
            continue
        text = ui.daily_report_text(u["first_name"] or "", db.user_window(u["id"], start), cycles,
                                    settings.scan_every_minutes)
        try:
            await send(app.bot, u["chat_id"], text)
            sent += 1
        except Forbidden:
            db.update_user(u["id"], paused=1)
        except TelegramError as err:
            log.warning("daily report to %s failed: %s", u["id"], err)
        await asyncio.sleep(0.3)
    return sent


async def heartbeat(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    HEARTBEAT.parent.mkdir(parents=True, exist_ok=True)
    HEARTBEAT.touch()


async def prune_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    db.prune()


def clean_old_logs(logs_dir=None, hours: float | None = None) -> list[str]:
    """Delete rotated log files older than LOG_RETENTION_HOURS (the live bot.log is rotated hourly)."""
    logs_dir = logs_dir or settings.data_dir / "logs"
    hours = settings.log_retention_hours if hours is None else hours
    if not logs_dir.exists():
        return []
    cutoff = time.time() - hours * 3600
    removed = []
    for f in logs_dir.iterdir():
        if f.is_file() and f.name != "bot.log" and f.stat().st_mtime < cutoff:
            f.unlink()
            removed.append(f.name)
    return removed


async def log_cleanup_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    removed = clean_old_logs()
    if removed:
        log.info("removed %d old log files", len(removed))


async def ack_unknown(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()   # stale button from an old message


@active_only
async def cmd_titles(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    f, p = load(user["id"])
    await reply(update, ctx, ui.keywords_text(f, p), reply_markup=ui.keywords_kb(f, p))


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(ctx.error, (NetworkError, TimedOut)):   # internet blip: one line, no traceback
        log.warning("network problem talking to Telegram: %s", ctx.error)
        return
    log.error("handler error", exc_info=ctx.error)


# =============== 🌍 Worldwide (separate from the LinkedIn scanner; app/world.py) ===============

WORLD_JOB = "world-scan"


def _world_lock(app: Application) -> asyncio.Lock:
    return app.bot_data.setdefault("world_lock", asyncio.Lock())


def _world_screen(user) -> tuple[str, object]:
    f, _ = load(user["id"])
    missing = None
    if user["is_admin"]:
        missing = [f"{k}:{t}" for k, t, _ in world_mod.boards() if db.get_meta(f"world_missing:{k}:{t}")]
    text = ui.world_text(f, db.world_stats(user["id"]), db.get_meta("world_last_cycle"),
                         db.get_meta("world_last_summary"), missing)
    return text, ui.world_kb(f)


def _save_world(user_id: int, f: Filters) -> None:
    """World settings only: saved without re-scoring the LinkedIn queue (that feature is left untouched)."""
    db.update_user(user_id, filters=f.to_json())


@active_only
async def cmd_world(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    text, kb = _world_screen(user)
    await reply(update, ctx, text, reply_markup=kb)


@active_only
async def on_world_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    q = update.callback_query
    parts = (q.data or "").split(":")
    kind = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    if kind in ("h", "u") and arg.isdigit():          # 🙈 Not for me / ↩️ Undo on an alert
        row = db.world_get_by_rowid(int(arg))
        if not row:
            return await q.answer("That job is gone.")
        hidden = kind == "h"
        db.world_mark(user["id"], row["uid"], "hidden" if hidden else "sent")
        await q.answer("Hidden" if hidden else "Back")
        try:
            await q.edit_message_reply_markup(ui.world_job_kb(row, hidden=hidden))
        except TelegramError:
            pass
        return
    f, _ = load(user["id"])
    note = ""
    if kind == "t":
        f.world_scan = not f.world_scan
        if f.world_scan:
            db.set_meta(f"world_since:{user['id']}", db.iso())
            note = "🌍 On: the first worldwide jobs arrive within the next check (about 30 min)."
        else:
            note = "🌍 Off. Your LinkedIn alerts are not affected."
    elif kind == "r" and arg in world_mod.ROLES:
        roles = [r for r in f.world_roles if r != arg] if arg in f.world_roles else f.world_roles + [arg]
        if not roles:
            return await q.answer("Keep at least one role.", show_alert=True)
        f.world_roles = [r for r in world_mod.ROLES if r in roles]
    elif kind == "w" and arg in world_mod.WHERE:
        f.world_where = arg
    else:
        return await q.answer()
    _save_world(user["id"], f)
    await q.answer(note[:190] if note else "Saved")
    text, kb = _world_screen(db.get_user(user["id"]))
    await _edit(q, text, kb)
    if kind == "t" and f.world_scan and not _world_lock(ctx.application).locked():
        ctx.application.create_task(world_cycle_now(ctx.application))


async def world_cycle_now(app: Application) -> None:
    if _world_lock(app).locked():
        return
    async with _world_lock(app):
        try:
            await world_mod.WorldScanner().run()
        except Exception:
            log.exception("world cycle crashed")
    await world_deliver(app)


async def world_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await world_cycle_now(ctx.application)


async def world_deliver(app: Application) -> int:
    """Send queued worldwide jobs (own queue, shares only the send lock with the LinkedIn alerts)."""
    total = 0
    hour = datetime.now(ZoneInfo(settings.timezone)).hour
    async with _send_lock(app):
        for u, f in world_mod.world_users():
            if f.in_quiet_hours(hour):
                continue
            for row in db.world_pending(u["id"], world_mod.SEND_PER_CYCLE):
                try:
                    msg = await send(app.bot, u["chat_id"], ui.world_job_text(row), kind="job",
                                     reply_markup=ui.world_job_kb(row))
                except Forbidden:
                    break
                except TelegramError as err:
                    log.warning("world send to %s failed: %s", u["id"], err)
                    break
                db.world_mark(u["id"], row["uid"], "sent", msg.message_id)
                total += 1
                await asyncio.sleep(0.4)
    return total


# =============== wiring ===============

COMMANDS = [
    ("alive", "🟢 Is it working? Am I being hunted for?"),
    ("form", "📝 Application form (fill once, choose auto-apply sites)"),
    ("answers", "🗂 Saved answers to job-form questions"),
    ("signin", "🔐 Sign in to Naukri / Indeed / Wellfound / GFG"),
    ("world", "🌍 Worldwide AI / backend jobs, 0–2 years"),
    ("scan", "🔍 Search LinkedIn now"), ("filters", "⚙️ All filters"), ("resume", "📄 Your resume"),
    ("titles", "🔎 Add / remove job titles"), ("addtitle", "➕ Add job titles"), ("location", "📍 Set locations"), ("threshold", "🎯 Min match %"),
    ("years", "👤 Your years of experience"), ("saved", "⭐ Saved & applied jobs"),
    ("insights", "💡 Skills you're missing"), ("status", "📊 Stats"), ("pause", "⏯ Pause / resume alerts"),
    ("clear", "🧹 Clear chat"), ("intro", "📖 Guided tour of all features"), ("help", "❓ Commands"),
    ("deleteme", "🗑 Delete all my data"),
]


async def post_init(app: Application) -> None:
    try:
        await app.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])
        await app.bot.set_my_short_description("New LinkedIn jobs matched to your resume, the moment they're posted.")
        await app.bot.set_my_description(
            "🎯 Job Hunter watches LinkedIn for new jobs and sends the ones that fit your resume, with a match %.\n\n"
            "Send your resume, set keywords, location, experience and a match threshold — that's it.")
    except TelegramError as err:
        log.warning("couldn't set bot profile: %s", err)
    jq = app.job_queue
    jq.run_repeating(scheduled_cycle, interval=timedelta(minutes=settings.scan_every_minutes), first=15,
                     name=SCAN_JOB, job_kwargs={"misfire_grace_time": 60, "coalesce": True, "max_instances": 1})
    jq.run_repeating(deliver_job, interval=60, first=30, name=DELIVER_JOB)
    jq.run_repeating(heartbeat, interval=30, first=0, name="heartbeat")
    jq.run_repeating(prune_job, interval=timedelta(hours=6), first=600, name="prune")
    jq.run_repeating(log_cleanup_job, interval=timedelta(hours=1), first=60, name="log-cleanup")
    jq.run_repeating(watchdog_job, interval=timedelta(minutes=5), first=300, name="watchdog")
    if watcher_on():
        jq.run_repeating(linkedin_watch_job, interval=timedelta(minutes=settings.linkedin_watch_minutes), first=240,
                         name="linkedin-watch", job_kwargs={"misfire_grace_time": 120, "coalesce": True,
                                                            "max_instances": 1})
    jq.run_repeating(world_job, interval=timedelta(minutes=settings.world_every_minutes), first=120, name=WORLD_JOB,
                     job_kwargs={"misfire_grace_time": 120, "coalesce": True, "max_instances": 1})
    jq.run_daily(daily_report_job, time=dtime(9, 0, tzinfo=ZoneInfo(settings.timezone)), name="daily-report")
    app.bot_data["started_at"] = time.time()
    log.info("Job Hunter started: scanning every %s min", settings.scan_every_minutes)


def build() -> Application:
    app = Application.builder().token(settings.bot_token).post_init(post_init).concurrent_updates(True).build()
    private = filters.ChatType.PRIVATE
    app.add_handler(TypeHandler(Update, track_incoming), group=-1)
    app.add_handler(CommandHandler("start", cmd_start, filters=private))
    app.add_handler(CommandHandler("help", cmd_help, filters=private))
    app.add_handler(CommandHandler(["alive", "working", "check"], cmd_alive, filters=private))
    app.add_handler(CommandHandler(["intro", "tour", "guide"], cmd_intro, filters=private))
    app.add_handler(CommandHandler("scan", cmd_scan, filters=private, block=False))
    app.add_handler(CommandHandler("filters", cmd_filters, filters=private))
    app.add_handler(CommandHandler(["resume", "cv"], cmd_resume, filters=private))
    app.add_handler(CommandHandler("keywords", _quick_setting("kw", "/keywords AI Engineer, GenAI Engineer"),
                                   filters=private))
    app.add_handler(CommandHandler(["titles", "keywords_menu"], cmd_titles, filters=private))
    app.add_handler(CommandHandler(["addtitle", "addtitles", "add"],
                                   _quick_setting("kwadd", "/addtitle ML Engineer, Python Developer"), filters=private))
    app.add_handler(CommandHandler("location", _quick_setting("loc", "/location India, Remote"), filters=private))
    app.add_handler(CommandHandler("threshold", _quick_setting("thr", "/threshold 20"), filters=private))
    app.add_handler(CommandHandler("years", _quick_setting("myy", "/years 2.5"), filters=private))
    app.add_handler(CommandHandler(["saved", "applied"], cmd_saved, filters=private))
    app.add_handler(CommandHandler("insights", cmd_insights, filters=private))
    app.add_handler(CommandHandler("status", cmd_status, filters=private))
    app.add_handler(CommandHandler("pause", cmd_pause, filters=private))
    app.add_handler(CommandHandler("clear", cmd_clear, filters=private))
    app.add_handler(CommandHandler("deleteme", cmd_deleteme, filters=private))
    app.add_handler(CommandHandler("users", cmd_users, filters=private))
    app.add_handler(CommandHandler("approve", cmd_approve, filters=private))
    app.add_handler(CommandHandler("block", cmd_block, filters=private))
    app.add_handler(CommandHandler("ai", cmd_ai, filters=private))
    app.add_handler(CommandHandler(["form", "apply_form", "details"], cmd_form, filters=private))
    app.add_handler(MessageHandler(private & filters.StatusUpdate.WEB_APP_DATA, on_web_app_data))
    app.add_handler(MessageHandler(private & filters.Text([ui.BTN_BACK]), on_back_to_menu))

    buttons = {ui.BTN_SCAN: cmd_scan, ui.BTN_FILTERS: cmd_filters, ui.BTN_RESUME: cmd_resume,
               ui.BTN_STATUS: cmd_status, ui.BTN_SAVED: cmd_saved, ui.BTN_INSIGHTS: cmd_insights,
               ui.BTN_PAUSE: cmd_pause, ui.BTN_CLEAR: cmd_clear, ui.BTN_HELP: cmd_help, ui.BTN_ALIVE: cmd_alive,
               ui.BTN_FORM: cmd_form}
    for label, fn in buttons.items():
        app.add_handler(MessageHandler(private & filters.Text([label]), fn, block=label != ui.BTN_SCAN))

    app.add_handler(MessageHandler(private & filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_filter_button, pattern=r"^f:"))
    app.add_handler(CallbackQueryHandler(on_job_button, pattern=r"^j:"))
    app.add_handler(CallbackQueryHandler(on_referral_button, pattern=r"^ref:"))
    app.add_handler(CallbackQueryHandler(on_prepare_button, pattern=r"^prep:", block=False))
    app.add_handler(CallbackQueryHandler(on_answer_button, pattern=r"^ans:"))
    app.add_handler(CommandHandler(["world", "worldwide", "global"], cmd_world, filters=private))
    app.add_handler(CallbackQueryHandler(on_world_button, pattern=r"^w:"))
    app.add_handler(CommandHandler(["signin", "connect", "login"], cmd_signin, filters=private))
    app.add_handler(CallbackQueryHandler(on_signin_button, pattern=r"^si:"))
    app.add_handler(CallbackQueryHandler(on_signout_button, pattern=r"^so:"))
    app.add_handler(CommandHandler("answers", cmd_answers, filters=private))
    app.add_handler(CallbackQueryHandler(on_resume_button, pattern=r"^r:"))
    app.add_handler(CallbackQueryHandler(on_clear_button, pattern=r"^c:"))
    app.add_handler(CallbackQueryHandler(on_admin_button, pattern=r"^a:"))
    app.add_handler(CallbackQueryHandler(on_intro_button, pattern=r"^i:"))
    app.add_handler(CallbackQueryHandler(on_alive_button, pattern=r"^alive:"))
    app.add_handler(CallbackQueryHandler(cmd_scan, pattern=r"^s:scan$", block=False))
    app.add_handler(CallbackQueryHandler(ack_unknown))
    app.add_error_handler(on_error)
    return app
