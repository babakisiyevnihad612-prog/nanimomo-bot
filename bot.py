"""
Nanimomo trade alert bot.

Checks the public positions of a Binance copy-trading lead trader and sends a
Telegram message when a position is opened, closed, flipped, added to or cut.
No Binance login or API key is needed: the positions are public.

Settings come from environment variables (GitHub Secrets / workflow env):
  TELEGRAM_TOKEN    token from @BotFather            (required, secret)
  TELEGRAM_CHAT_ID  your chat id; leave empty and the bot finds it after you
                    send /start to your bot
  PORTFOLIO_ID      lead trader to watch (default: nanimomo)
  MY_BALANCE        your account size in USD, for the size suggestion
"""

import html
import json
import os
import sys
import time
import urllib.parse
import urllib.request

PORTFOLIO_ID = os.environ.get("PORTFOLIO_ID") or "4454786744718636032"
TRADER_NAME = os.environ.get("TRADER_NAME") or "nanimomo"
MY_BALANCE = float(os.environ.get("MY_BALANCE") or "11.79")
TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
STATE_FILE = os.environ.get("STATE_FILE") or "state.json"
CHANGE_THRESHOLD = 0.10  # report size changes bigger than 10%

BINANCE = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "clienttype": "web",
    "Accept": "application/json",
}


def http_json(url, data=None, headers=None, timeout=20):
    body = None
    h = dict(headers or {})
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# ---------- Binance ----------

def fetch_positions():
    """Return ({symbol: position}, leader_balance) or raise."""
    q = urllib.parse.urlencode({"portfolioId": PORTFOLIO_ID})
    pos = http_json(f"{BINANCE}/lead-data/positions?{q}", headers=HEADERS)
    if pos.get("code") != "000000" or not isinstance(pos.get("data"), list):
        raise RuntimeError(f"positions: unexpected answer {str(pos)[:200]}")
    det = http_json(f"{BINANCE}/lead-portfolio/detail?{q}", headers=HEADERS)
    data = det.get("data") or {}
    if data.get("positionShow") is False:
        raise RuntimeError("the trader has made positions private")
    balance = float(data.get("marginBalance") or 0)
    out = {}
    for p in pos["data"]:
        amt = float(p.get("positionAmount") or 0)
        if amt == 0:
            continue
        key = p["symbol"] + ("" if p.get("positionSide") in (None, "", "BOTH") else ":" + p["positionSide"])
        out[key] = {
            "symbol": p["symbol"],
            "amount": amt,
            "entry": float(p.get("entryPrice") or 0),
            "mark": float(p.get("markPrice") or 0),
            "notional": abs(float(p.get("notionalValue") or 0)),
            "leverage": p.get("leverage"),
            "upnl": float(p.get("unrealizedProfit") or 0),
        }
    return out, balance


# ---------- Telegram ----------

def tg(method, params):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    return http_json(url, data=params)


def find_chat_id():
    try:
        me = tg("getMe", {})
        print("Telegram bot:", "@" + str(me.get("result", {}).get("username")))
        tg("deleteWebhook", {"drop_pending_updates": False})
        r = tg("getUpdates", {"limit": 50, "timeout": 0})
        print("Updates waiting:", len(r.get("result", [])))
        for u in reversed(r.get("result", [])):
            msg = u.get("message") or u.get("channel_post") or {}
            if msg.get("chat", {}).get("id"):
                return str(msg["chat"]["id"])
    except Exception as e:  # noqa: BLE001
        print("getUpdates failed:", e)
    return ""


def send(text, chat_id):
    if not TOKEN or not chat_id:
        print("[would send]\n" + text)
        return
    tg("sendMessage", {"chat_id": chat_id, "text": text,
                       "parse_mode": "HTML", "disable_web_page_preview": True})


# ---------- formatting ----------

def fmt_price(x):
    if x >= 1000:
        return f"{x:,.2f}"
    if x >= 1:
        return f"{x:,.3f}".rstrip("0").rstrip(".")
    return f"{x:.6f}".rstrip("0")


def coin(sym):
    return sym[:-4] if sym.endswith("USDT") else sym


def side(amount):
    return "LONG" if amount > 0 else "SHORT"


def suggestion(p, leader_balance):
    """Same exposure as the trader, scaled to MY_BALANCE."""
    if leader_balance <= 0 or p["mark"] <= 0:
        return ""
    exposure = p["notional"] / leader_balance          # e.g. 0.68 = 0.68x account
    my_notional = exposure * MY_BALANCE
    my_qty = my_notional / p["mark"]
    return (f"\nHis exposure: {exposure:.2f}x of his account\n"
            f"Same on your ${MY_BALANCE:,.2f}: ≈ {my_qty:.6f} {coin(p['symbol'])} "
            f"(${my_notional:,.2f})")


def link():
    return f"https://www.binance.com/en/copy-trading/lead-details/{PORTFOLIO_ID}"


def diff(old, new, balance):
    msgs = []
    for k, p in new.items():
        o = old.get(k)
        c = coin(p["symbol"])
        if o is None:
            msgs.append(f"🟢 <b>{TRADER_NAME} OPENED {side(p['amount'])} {c}</b>\n"
                        f"Entry: {fmt_price(p['entry'])}  ·  {p['leverage']}x"
                        + suggestion(p, balance))
        elif (o["amount"] > 0) != (p["amount"] > 0):
            msgs.append(f"🔄 <b>{TRADER_NAME} FLIPPED {c} to {side(p['amount'])}</b>\n"
                        f"New entry: {fmt_price(p['entry'])}" + suggestion(p, balance))
        else:
            ratio = abs(p["amount"]) / abs(o["amount"]) if o["amount"] else 1
            if ratio >= 1 + CHANGE_THRESHOLD:
                msgs.append(f"➕ <b>{TRADER_NAME} ADDED to {side(p['amount'])} {c}</b> "
                            f"(+{(ratio - 1) * 100:.0f}% size)\n"
                            f"Avg entry now: {fmt_price(p['entry'])}  ·  price {fmt_price(p['mark'])}"
                            + suggestion(p, balance))
            elif ratio <= 1 - CHANGE_THRESHOLD:
                msgs.append(f"➖ <b>{TRADER_NAME} CUT {side(p['amount'])} {c}</b> "
                            f"(−{(1 - ratio) * 100:.0f}% size)\n"
                            f"Price: {fmt_price(p['mark'])}  ·  entry {fmt_price(p['entry'])}")
    for k, o in old.items():
        if k not in new:
            c = coin(o["symbol"])
            last = o.get("mark") or 0
            move = ((last / o["entry"] - 1) * (1 if o["amount"] > 0 else -1) * 100) if o["entry"] else 0
            msgs.append(f"🔴 <b>{TRADER_NAME} CLOSED {side(o['amount'])} {c}</b>\n"
                        f"Entry {fmt_price(o['entry'])} → last seen {fmt_price(last)} "
                        f"({move:+.1f}% price move)")
    return msgs


def summary(positions, balance):
    if not positions:
        return "No open positions right now."
    lines = []
    for p in positions.values():
        exp = p["notional"] / balance if balance else 0
        lines.append(f"• {side(p['amount'])} {coin(p['symbol'])} @ {fmt_price(p['entry'])} "
                     f"(now {fmt_price(p['mark'])}, {exp:.2f}x)")
    return "\n".join(lines)


# ---------- main ----------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(s):
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)


def main():
    state = load_state()
    chat_id = CHAT_ID or state.get("chat_id") or (find_chat_id() if TOKEN else "")
    if TOKEN and not chat_id:
        print("No chat id yet: open your bot in Telegram and send /start, then run again.")
        sys.exit(1)
    state["chat_id"] = chat_id

    try:
        positions, balance = fetch_positions()
    except Exception as e:  # noqa: BLE001
        print("Fetch failed:", e)
        if not state.get("error"):
            send(f"⚠️ Bot can't read {TRADER_NAME}'s positions right now:\n<code>{html.escape(str(e)[:300])}</code>\n"
                 f"I'll keep trying and tell you when it works again.", chat_id)
        state["error"] = str(e)[:300]
        save_state(state)
        return

    first_run = "positions" not in state
    if state.get("error"):
        send("✅ Bot is reading positions again.", chat_id)
        state.pop("error", None)

    if first_run:
        send(f"🤖 <b>Watching {TRADER_NAME}</b>\nHis account: ${balance:,.0f}\n"
             f"{summary(positions, balance)}\n\n"
             f"I'll message you when he opens, closes, adds to or cuts a trade.\n{link()}", chat_id)
    else:
        for m in diff(state["positions"], positions, balance):
            send(m + f"\n{link()}", chat_id)
            time.sleep(1)

    state["positions"] = positions
    state["balance"] = balance
    state["checked"] = int(time.time())
    save_state(state)
    print(f"OK: {len(positions)} open positions, balance {balance:,.0f}")


if __name__ == "__main__":
    main()
