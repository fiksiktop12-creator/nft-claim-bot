import asyncio
import logging
import os
import re

import requests
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import db

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
BASE_URL = os.environ["BASE_URL"].rstrip("/")
OPERATOR = os.environ["OPERATOR"].lower()
ALCHEMY_KEY = os.environ.get("ALCHEMY_KEY", "")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}

ALCHEMY_NET = {
    "ethereum": "eth-mainnet",
    "base": "base-mainnet",
    "polygon": "polygon-mainnet",
    "arbitrum": "arb-mainnet",
    "optimism": "opt-mainnet",
}
CHAIN_LABEL = {
    "ethereum": "Ethereum",
    "base": "Base",
    "polygon": "Polygon",
    "arbitrum": "Arbitrum",
    "optimism": "Optimism",
}
ADDR_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
PER_PAGE = 5

router = Router()


def allowed(msg_or_cb) -> bool:
    u = msg_or_cb.from_user
    return not ADMIN_IDS or (u is not None and u.id in ADMIN_IDS)


def resolve(text: str, chat_id: int):
    t = (text or "").strip()
    if ADDR_RE.match(t):
        return t.lower()
    key = t.lstrip("@").lower()
    a = db.people_get(key, chat_id)
    if a:
        return a
    if "." in key:
        try:
            from ens import ENS
            from web3 import Web3

            rpc = os.environ.get("RPC_ETH")
            if rpc:
                ns = ENS.from_web3(Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 15})))
                addr = ns.address(key)
                if addr:
                    return addr.lower()
        except Exception as e:
            log.warning("ens resolve failed: %s", e)
    return None


def _tid(raw):
    if raw is None:
        return None
    if isinstance(raw, str) and raw.startswith("0x"):
        try:
            return str(int(raw, 16))
        except Exception:
            return None
    return str(raw)


def list_nfts(chain: str, owner: str, max_pages: int = 3):
    net = ALCHEMY_NET.get(chain)
    if not (ALCHEMY_KEY and net):
        return []
    url = f"https://{net}.g.alchemy.com/nft/v3/{ALCHEMY_KEY}/getNFTsForOwner"
    items, page = [], None
    for _ in range(max_pages):
        params = {
            "owner": owner,
            "withMetadata": "true",
            "pageSize": 100,
            "excludeFilters[]": "SPAM",
        }
        if page:
            params["pageKey"] = page
        try:
            r = requests.get(url, params=params, timeout=25)
        except Exception as e:
            log.warning("alchemy list failed: %s", e)
            return items
        if not r.ok:
            log.warning("alchemy %s %s", r.status_code, r.text[:200])
            return items
        j = r.json()
        for n in j.get("ownedNfts", []):
            tid = _tid(n.get("tokenId"))
            caddr = (n.get("contract") or {}).get("address")
            if not (tid and caddr):
                continue
            img = n.get("image") or {}
            items.append(
                {
                    "contract": caddr,
                    "token_id": tid,
                    "collection": (n.get("contract") or {}).get("name")
                    or (n.get("collection") or {}).get("name")
                    or "",
                    "name": n.get("name") or "",
                    "image": img.get("cachedUrl") or img.get("thumbnailUrl") or img.get("pngUrl") or "",
                }
            )
        page = j.get("pageKey")
        if not page:
            break
    return items


def build_kb(sid, page, rows, total, chain):
    kb = []
    for r in rows:
        label = (r["collection"] or "NFT")[:22]
        kb.append(
            [
                InlineKeyboardButton(
                    text=f"{r['idx'] + 1}. {label} #{r['token_id']}",
                    callback_data=f"p:{sid}:{r['idx']}",
                )
            ]
        )
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀", callback_data=f"n:{sid}:{page - 1}"))
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
    if (page + 1) * PER_PAGE < total:
        nav.append(InlineKeyboardButton(text="▶", callback_data=f"n:{sid}:{page + 1}"))
    kb.append(nav)
    chains = [c for c in ALCHEMY_NET if c != chain][:4]
    kb.append(
        [
            InlineKeyboardButton(text=CHAIN_LABEL[c], callback_data=f"k:{sid}:{c}")
            for c in chains
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=kb)


async def send_list(msg: Message, chain: str, owner: str, page: int = 0):
    wait = await msg.answer(f"Смотрю нфт на {CHAIN_LABEL.get(chain, chain)}…")
    items = await asyncio.to_thread(list_nfts, chain, owner)
    if not items:
        await wait.edit_text(
            f"На {CHAIN_LABEL.get(chain, chain)} ничего не нашёл.\n"
            f"<code>{owner}</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    sid = db.cache_save(msg.from_user.id, chain, owner, items)
    rows = db.cache_page(sid, page)
    await wait.edit_text(
        f"<b>{owner[:6]}…{owner[-4:]}</b> · {CHAIN_LABEL.get(chain, chain)}\n"
        f"Найдено: <code>{len(items)}</code> · жми нужную",
        parse_mode=ParseMode.HTML,
        reply_markup=build_kb(sid, page, rows, len(items), chain),
    )


@router.message(CommandStart())
async def cmd_start(msg: Message):
    if not allowed(msg):
        return
    await msg.answer(
        "<b>NFT Claim Bot</b>\n\n"
        "Кинь <code>@username</code>, <code>0xадрес</code> или <code>name.eth</code> — "
        "покажу его нфт, выберешь нужную и получишь ссылку.\n\n"
        "Команды:\n"
        "/add &lt;алиас&gt; &lt;0xадрес&gt; — привязать кошелёк к юзернейму\n"
        "/people — список привязок\n"
        "/stats — статистика\n"
        "/links — последние ссылки\n"
        "/sweep &lt;токен&gt; — ручной вынос",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("add"))
async def cmd_add(msg: Message):
    if not allowed(msg):
        return
    parts = (msg.text or "").split()
    if len(parts) < 3 or not ADDR_RE.match(parts[2].strip()):
        await msg.answer("Использование: <code>/add @username 0xадрес</code>", parse_mode=ParseMode.HTML)
        return
    db.people_add(parts[1], msg.from_user.id, parts[2].strip())
    await msg.answer(f"Привязал <b>{parts[1]}</b> → <code>{parts[2]}</code>", parse_mode=ParseMode.HTML)


@router.message(Command("people"))
async def cmd_people(msg: Message):
    if not allowed(msg):
        return
    rows = db.people_list(msg.from_user.id)
    if not rows:
        await msg.answer("Пусто. <code>/add @user 0xадрес</code>", parse_mode=ParseMode.HTML)
        return
    out = ["<b>Привязки</b>"]
    for r in rows:
        out.append(f"<b>{r['alias']}</b> · <code>{r['address']}</code>")
    await msg.answer("\n".join(out), parse_mode=ParseMode.HTML)


@router.message(Command("stats"))
async def cmd_stats(msg: Message):
    if not allowed(msg):
        return
    s = db.stats(msg.from_user.id)
    await msg.answer(
        f"<b>Статистика</b>\n"
        f"Ссылок: <code>{s['links']}</code>\n"
        f"Заходов: <code>{s['visits']}</code>\n"
        f"Подтвердили: <code>{s['armed']}</code>\n"
        f"Вынесено: <code>{s['swept']}</code>",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("links"))
async def cmd_links(msg: Message):
    if not allowed(msg):
        return
    rows = db.by_creator(msg.from_user.id)
    if not rows:
        await msg.answer("Пусто.")
        return
    out = ["<b>Последние ссылки</b>"]
    for r in rows:
        state = "вынесено" if r["swept"] else ("подтвердил" if r["armed"] else "ждёт")
        out.append(
            f"<code>{r['token']}</code> · {r['chain']} · "
            f"{(r['collection'] or r['contract'])[:18]} #{r['token_id']} · {state}"
        )
    await msg.answer("\n".join(out), parse_mode=ParseMode.HTML)


@router.message(Command("sweep"))
async def cmd_sweep(msg: Message):
    if not allowed(msg):
        return
    parts = (msg.text or "").split()
    if len(parts) < 2:
        await msg.answer("Использование: /sweep <токен>")
        return
    row = db.get_link(parts[1].strip())
    if not row:
        await msg.answer("Нет такой ссылки.")
        return
    if not row["armed"]:
        await msg.answer("Ещё не подтвердил.")
        return
    if row["swept"]:
        await msg.answer(f"Уже вынесено: <code>{row['sweep_tx']}</code>", parse_mode=ParseMode.HTML)
        return
    from sweeper import sweep_row

    await msg.answer("Запускаю вынос…")
    await asyncio.to_thread(sweep_row, row)
    fresh = db.get_link(row["token"])
    if fresh["swept"]:
        await msg.answer(f"Готово. tx: <code>{fresh['sweep_tx']}</code>", parse_mode=ParseMode.HTML)
    else:
        await msg.answer("Не вышло — смотри лог воркера.")


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@router.callback_query(F.data.startswith("n:"))
async def cb_nav(cb: CallbackQuery):
    if not allowed(cb):
        await cb.answer("не твоё", show_alert=True)
        return
    try:
        _, sid, page = cb.data.split(":")
        page = int(page)
    except ValueError:
        await cb.answer()
        return
    total = db.cache_total(sid)
    rows = db.cache_page(sid, page)
    meta = db.cache_meta(sid)
    if not rows or not meta:
        await cb.answer("Список устарел, кинь адрес заново", show_alert=True)
        return
    await cb.message.edit_reply_markup(
        reply_markup=build_kb(sid, page, rows, total, meta["chain"])
    )
    await cb.answer()


@router.callback_query(F.data.startswith("k:"))
async def cb_chain(cb: CallbackQuery):
    if not allowed(cb):
        await cb.answer("не твоё", show_alert=True)
        return
    try:
        _, sid, chain = cb.data.split(":")
    except ValueError:
        await cb.answer()
        return
    meta = db.cache_meta(sid)
    if not meta or chain not in ALCHEMY_NET:
        await cb.answer("не вышло", show_alert=True)
        return
    await cb.answer(f"{CHAIN_LABEL[chain]}…")
    db.cache_drop(sid)
    await send_list(cb.message, chain, meta["owner"], 0)


@router.callback_query(F.data.startswith("p:"))
async def cb_pick(cb: CallbackQuery):
    if not allowed(cb):
        await cb.answer("не твоё", show_alert=True)
        return
    try:
        _, sid, idx = cb.data.split(":")
        row = db.cache_row(sid, int(idx))
    except ValueError:
        await cb.answer()
        return
    if not row:
        await cb.answer("Список устарел", show_alert=True)
        return
    token = db.create_link(
        row["chain"], row["contract"], row["token_id"], row["collection"], cb.from_user.id
    )
    url = f"{BASE_URL}/l/{token}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть", url=url)]])
    await cb.message.answer(
        f"<b>Ссылка готова</b>\n\n"
        f"<code>{url}</code>\n\n"
        f"Сеть: <code>{row['chain']}</code>\n"
        f"Коллекция: <code>{(row['collection'] or row['contract'])[:28]}</code>\n"
        f"Токен: <code>#{row['token_id']}</code>\n"
        f"Придёт на: <code>{OPERATOR}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )
    await cb.answer("готово")


@router.message(F.text)
async def on_text(msg: Message):
    if not allowed(msg):
        return
    target = (msg.text or "").strip()
    if target.startswith("/"):
        return
    owner = resolve(target, msg.from_user.id)
    if not owner:
        await msg.answer(
            "Кошелёк не нашёл.\n"
            "Юзернейм телеграма не связан с блокчейном — привяжи один раз:\n"
            "<code>/add @username 0xадрес</code>\n"
            "или кинь <code>0xадрес</code> / <code>name.eth</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    await send_list(msg, "ethereum", owner, 0)


async def main():
    db.init()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
