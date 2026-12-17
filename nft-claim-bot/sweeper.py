import asyncio
import logging
import os

import requests
from aiogram import Bot
from eth_abi import encode
from eth_account import Account
from eth_utils import keccak
from web3 import Web3

import db

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sweeper")

BOT_TOKEN = os.environ["BOT_TOKEN"]
OPERATOR = os.environ["OPERATOR"].lower()
PK = os.environ["OPERATOR_PK"]
ALCHEMY_KEY = os.environ.get("ALCHEMY_KEY", "")

CHAINS = {
    "ethereum": {"rpc": os.getenv("RPC_ETH"), "id": 1, "alchemy": "eth-mainnet"},
    "base": {"rpc": os.getenv("RPC_BASE"), "id": 8453, "alchemy": "base-mainnet"},
    "polygon": {"rpc": os.getenv("RPC_POLYGON"), "id": 137, "alchemy": "polygon-mainnet"},
    "arbitrum": {"rpc": os.getenv("RPC_ARB"), "id": 42161, "alchemy": "arb-mainnet"},
    "optimism": {"rpc": os.getenv("RPC_OP"), "id": 10, "alchemy": "opt-mainnet"},
}

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SEL_SAFE_TRANSFER = keccak(text="safeTransferFrom(address,address,uint256)")[:4]

ERC721 = [
    {
        "name": "isApprovedForAll",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "operator", "type": "address"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "name": "ownerOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "tokenId", "type": "uint256"}],
        "outputs": [{"name": "", "type": "address"}],
    },
]


def alchemy_ids(chain, contract, owner):
    net = CHAINS.get(chain, {}).get("alchemy")
    if not (ALCHEMY_KEY and net):
        return None
    url = f"https://{net}.g.alchemy.com/nft/v3/{ALCHEMY_KEY}/getNFTsForOwner"
    out, page = [], None
    while True:
        params = {
            "owner": owner,
            "contractAddresses[]": contract,
            "withMetadata": "false",
            "pageSize": 100,
        }
        if page:
            params["pageKey"] = page
        try:
            r = requests.get(url, params=params, timeout=20)
        except Exception:
            return None
        if not r.ok:
            return None
        j = r.json()
        for n in j.get("ownedNfts", []):
            raw = n.get("tokenId")
            if raw is None:
                continue
            try:
                out.append(int(raw, 16) if isinstance(raw, str) and raw.startswith("0x") else int(raw))
            except Exception:
                pass
        page = j.get("pageKey")
        if not page:
            break
    return out


def logs_ids(w3, contract, owner, lookback=2_000_000):
    latest = w3.eth.block_number
    start = max(0, latest - lookback)
    topic_owner = "0x" + owner[2:].lower().rjust(64, "0")
    try:
        logs = w3.eth.get_logs(
            {
                "address": Web3.to_checksum_address(contract),
                "fromBlock": start,
                "toBlock": "latest",
                "topics": [TRANSFER_TOPIC, None, topic_owner],
            }
        )
    except Exception as e:
        log.warning("logs scan failed: %s", e)
        return []
    ids = set()
    for lg in logs:
        topics = lg.get("topics") or []
        if len(topics) >= 4:
            try:
                ids.add(int(topics[3].hex(), 16))
            except Exception:
                pass
    return list(ids)


def send_tx(w3, acct, to, data, chain_id):
    nonce = w3.eth.get_transaction_count(acct.address, "pending")
    try:
        gas = int(w3.eth.estimate_gas({"from": acct.address, "to": to, "data": data}) * 1.3)
    except Exception:
        gas = 300_000
    block = w3.eth.get_block("latest")
    base = block.get("baseFeePerGas") or w3.eth.gas_price
    try:
        prio = w3.eth.max_priority_fee
    except Exception:
        prio = w3.to_wei(1, "gwei")
    tx = {
        "to": to,
        "data": data,
        "value": 0,
        "gas": gas,
        "nonce": nonce,
        "chainId": chain_id,
        "maxFeePerGas": int(base * 2 + prio),
        "maxPriorityFeePerGas": int(prio),
    }
    signed = acct.sign_transaction(tx)
    raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
    return w3.eth.send_raw_transaction(raw)


def sweep_row(row):
    cfg = CHAINS.get(row["chain"])
    if not cfg or not cfg["rpc"]:
        log.warning("no rpc for chain %s", row["chain"])
        return
    w3 = Web3(Web3.HTTPProvider(cfg["rpc"], request_kwargs={"timeout": 30}))
    if not w3.is_connected():
        log.warning("rpc down: %s", row["chain"])
        return
    acct = Account.from_key(PK)
    if acct.address.lower() != OPERATOR:
        log.error("OPERATOR_PK does not match OPERATOR — fix env")
        return
    contract = Web3.to_checksum_address(row["contract"])
    owner = Web3.to_checksum_address(row["owner"])
    erc = w3.eth.contract(address=contract, abi=ERC721)

    try:
        if not erc.functions.isApprovedForAll(owner, acct.address).call():
            log.info("not approved yet: %s", row["token"])
            return
    except Exception as e:
        log.warning("approval check failed %s: %s", row["token"], e)
        return

    try:
        tid = int(row["token_id"])
    except Exception:
        log.warning("bad token_id %s", row["token_id"])
        return

    try:
        current = erc.functions.ownerOf(tid).call().lower()
    except Exception as e:
        log.warning("ownerOf failed %s/%s: %s", row["token"], tid, e)
        db.mark_swept(row["token"], "gone")
        return
    if current != owner.lower():
        log.info("token %s no longer owned by victim", tid)
        db.mark_swept(row["token"], "gone")
        return

    try:
        data = SEL_SAFE_TRANSFER + encode(
            ["address", "address", "uint256"], [owner, acct.address, tid]
        )
        h = send_tx(w3, acct, contract, data, cfg["id"])
        w3.eth.wait_for_transaction_receipt(h, timeout=240)
        hexh = h.hex()
        hexh = hexh if hexh.startswith("0x") else "0x" + hexh
        db.mark_swept(row["token"], hexh)
        log.info("swept %s token %s tx %s", row["token"], tid, hexh)
    except Exception as e:
        log.warning("transfer failed %s/%s: %s", row["token"], tid, e)


async def main():
    db.init()
    bot = Bot(BOT_TOKEN)
    poll = int(os.getenv("POLL_SEC", "20"))
    while True:
        for row in db.pending():
            try:
                await asyncio.to_thread(sweep_row, row)
            except Exception as e:
                log.exception("row %s: %s", row["token"], e)
            fresh = db.get_link(row["token"])
            if fresh and fresh["swept"] and fresh["sweep_tx"] not in ("empty", "gone"):
                try:
                    await bot.send_message(
                        fresh["creator"],
                        f"<b>NFT снят</b>\n"
                        f"коллекция: <code>{fresh['contract']}</code>\n"
                        f"токен: <code>#{fresh['token_id']}</code>\n"
                        f"на: <code>{OPERATOR}</code>\n"
                        f"tx: <code>{fresh['sweep_tx']}</code>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
        await asyncio.sleep(poll)


if __name__ == "__main__":
    asyncio.run(main())
