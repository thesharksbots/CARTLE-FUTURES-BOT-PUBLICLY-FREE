import os
import re
import math
import asyncio
import logging
import functools

import discord
from discord.ext import commands
from binance.client import Client
from binance.enums import *

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, "cartlefuturebot.env")


def load_env(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


load_env(ENV_FILE)

REQUIRED = ["BINANCE_API_KEY", "BINANCE_API_SECRET", "DISCORD_TOKEN",
            "SIGNAL_CHANNEL_IDS", "DASHBOARD_CHANNEL_ID"]
missing = [k for k in REQUIRED if not os.environ.get(k)]
if missing:
    raise SystemExit(f"Missing config: {', '.join(missing)} (see cartlefuturebot.env.example)")

BINANCE_API_KEY = os.environ["BINANCE_API_KEY"]
BINANCE_API_SECRET = os.environ["BINANCE_API_SECRET"]
DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
CHANNEL_IDS = [int(x) for x in os.environ["SIGNAL_CHANNEL_IDS"].replace(" ", "").split(",") if x]
DASHBOARD_CHANNEL_ID = int(os.environ["DASHBOARD_CHANNEL_ID"])

LEVERAGE = int(os.environ.get("LEVERAGE", 10))
USDT_AMOUNT = float(os.environ.get("USDT_AMOUNT", 5))
TP_LEVEL = int(os.environ.get("TP_LEVEL", 1))
DEFAULT_TP_PERCENT = float(os.environ.get("DEFAULT_TP_PERCENT", 3.9))

LOG_DIR = os.environ.get("LOG_DIR", os.path.join(BASE_DIR, "logs"))
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(os.path.join(LOG_DIR, "cartlefuturebot.log")),
              logging.StreamHandler()],
)
log = logging.getLogger("cartel")

client = Client(BINANCE_API_KEY, BINANCE_API_SECRET, testnet=False)

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

tracked_trades = {}  # symbol -> {"entry", "tp_order_id", "tp_pct"}
pending = set()
dashboard_message = None
tasks_started = False
symbol_info = {}


async def run_sync(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, functools.partial(fn, *args, **kwargs))


def get_symbol_info(symbol):
    if not symbol_info:
        try:
            for s in client.futures_exchange_info()["symbols"]:
                symbol_info[s["symbol"]] = s
        except Exception as e:
            log.error(f"exchange info: {e}")
            return None
    return symbol_info.get(symbol)


def round_step(symbol, value, filter_type, key):
    info = get_symbol_info(symbol)
    if not info:
        return value
    for f in info["filters"]:
        if f["filterType"] == filter_type:
            step = float(f[key])
            precision = max(0, int(round(-math.log10(step))))
            value = math.floor(value / step + 1e-9) * step
            return f"{value:.{precision}f}"
    return value


def fmt_qty(symbol, qty):
    return round_step(symbol, qty, "LOT_SIZE", "stepSize")


def fmt_price(symbol, price):
    return round_step(symbol, price, "PRICE_FILTER", "tickSize")


async def get_position(symbol):
    for p in await run_sync(client.futures_position_information, symbol=symbol):
        if p["symbol"] == symbol:
            return float(p["positionAmt"]), float(p["entryPrice"])
    return 0.0, 0.0


async def place_tp(symbol, entry, tp_pct):
    price = entry * (1 + tp_pct / 100)
    order = await run_sync(
        client.futures_create_order,
        symbol=symbol, side=SIDE_SELL, type="TAKE_PROFIT_MARKET",
        stopPrice=fmt_price(symbol, price), closePosition=True, workingType="MARK_PRICE",
    )
    log.info(f"{symbol} TP {price} (+{tp_pct}%)")
    return order.get("orderId")


async def close_now(symbol):
    try:
        amt, _ = await get_position(symbol)
        if amt > 0:
            await run_sync(client.futures_create_order, symbol=symbol, side=SIDE_SELL,
                           type=ORDER_TYPE_MARKET, quantity=fmt_qty(symbol, amt), reduceOnly=True)
        await run_sync(client.futures_cancel_all_open_orders, symbol=symbol)
        log.warning(f"{symbol} closed (no SL)")
    except Exception as e:
        log.critical(f"{symbol} could not close position, check manually: {e}")


async def update_dashboard():
    global dashboard_message
    try:
        balance = 0.0
        for a in await run_sync(client.futures_account_balance):
            if a["asset"] == "USDT":
                balance = float(a["balance"])
                break

        rows = []
        for p in await run_sync(client.futures_position_information):
            amt = float(p["positionAmt"])
            if amt:
                side = "LONG" if amt > 0 else "SHORT"
                rows.append(f"{side} {p['symbol'].replace('USDT', '')} @ {float(p['entryPrice'])}")

        trades = "\n".join(rows) if rows else "No active positions"
        if len(trades) > 1000:
            trades = trades[:1000] + "\n..."

        embed = discord.Embed(color=0x2b2d31)
        embed.set_author(name="CARTEL FUTURE BOT",
                         icon_url="https://i.ibb.co/Q73ky2Rd/SHARKS-AUTO-SUPPORT-AND-RESISTANCE-BOT-6.jpg")
        embed.add_field(name="Balance", value=f"**```{balance:,.2f} USDT```**", inline=False)
        embed.add_field(name="Settings",
                        value=f"**```USDT: {USDT_AMOUNT} | Lev: {LEVERAGE}x | TP: Target {TP_LEVEL} | SL: Signal```**",
                        inline=False)
        embed.add_field(name="Active Trades", value=f"**```{trades}```**", inline=False)
        embed.set_footer(text="Auto-updating every 15s")

        channel = bot.get_channel(DASHBOARD_CHANNEL_ID)
        if not channel:
            return
        if dashboard_message is None:
            dashboard_message = await channel.send(embed=embed)
        else:
            try:
                await dashboard_message.edit(embed=embed)
            except discord.NotFound:
                dashboard_message = await channel.send(embed=embed)
    except Exception as e:
        log.error(f"dashboard: {e}")


async def dashboard_loop():
    await bot.wait_until_ready()
    while not bot.is_closed():
        await update_dashboard()
        await asyncio.sleep(15)


async def monitor_trades():
    while True:
        try:
            if tracked_trades:
                positions = await run_sync(client.futures_position_information)
                open_pos = {p["symbol"]: p for p in positions if float(p["positionAmt"]) != 0}

                for symbol in list(tracked_trades):
                    trade = tracked_trades[symbol]

                    if symbol not in open_pos:
                        try:
                            await run_sync(client.futures_cancel_all_open_orders, symbol=symbol)
                            log.info(f"{symbol} closed, open orders cancelled")
                        except Exception as e:
                            log.error(f"{symbol} cancel orders: {e}")
                        tracked_trades.pop(symbol, None)
                        continue

                    # DCA filled -> avg entry moved, so move TP with it
                    entry = float(open_pos[symbol]["entryPrice"])
                    if entry > 0 and abs(entry - trade["entry"]) / trade["entry"] > 0.0005:
                        log.info(f"{symbol} entry {trade['entry']} -> {entry}, moving TP")
                        try:
                            if trade["tp_order_id"]:
                                await run_sync(client.futures_cancel_order, symbol=symbol,
                                               orderId=trade["tp_order_id"])
                            trade["tp_order_id"] = await place_tp(symbol, entry, trade["tp_pct"])
                        except Exception as e:
                            log.error(f"{symbol} TP update: {e}")
                        trade["entry"] = entry

            await asyncio.sleep(5)
        except Exception as e:
            log.error(f"monitor: {e}")
            await asyncio.sleep(10)


async def open_trade(symbol, sl, tp_pct, dca1=None, dca2=None):
    if symbol in tracked_trades or symbol in pending:
        log.warning(f"{symbol} already open, skipping")
        return
    pending.add(symbol)
    try:
        if not await run_sync(get_symbol_info, symbol):
            log.warning(f"{symbol} not on Binance Futures")
            return

        price = float((await run_sync(client.futures_symbol_ticker, symbol=symbol))["price"])
        if sl >= price:
            log.warning(f"{symbol} SL {sl} is above price {price}, skipping")
            return

        try:
            await run_sync(client.futures_change_margin_type, symbol=symbol, marginType="CROSS")
        except Exception:
            pass
        try:
            await run_sync(client.futures_change_leverage, symbol=symbol, leverage=LEVERAGE)
        except Exception as e:
            log.warning(f"{symbol} leverage: {e}")

        qty = fmt_qty(symbol, USDT_AMOUNT * LEVERAGE / price)
        if float(qty) <= 0:
            log.warning(f"{symbol} qty too small")
            return
        await run_sync(client.futures_create_order, symbol=symbol, side=SIDE_BUY,
                       type=ORDER_TYPE_MARKET, quantity=qty)
        log.info(f"{symbol} bought {qty}")

        entry = 0.0
        for _ in range(5):
            await asyncio.sleep(0.5)
            amt, entry = await get_position(symbol)
            if amt > 0 and entry > 0:
                break
        entry = entry or price

        try:
            await run_sync(
                client.futures_create_order,
                symbol=symbol, side=SIDE_SELL, type="STOP_MARKET",
                stopPrice=fmt_price(symbol, sl), closePosition=True, workingType="MARK_PRICE",
            )
            log.info(f"{symbol} SL {sl}")
        except Exception as e:
            log.error(f"{symbol} SL failed: {e}")
            await close_now(symbol)
            return

        tp_id = None
        try:
            tp_id = await place_tp(symbol, entry, tp_pct)
        except Exception as e:
            log.error(f"{symbol} TP failed: {e}")

        tracked_trades[symbol] = {"entry": entry, "tp_order_id": tp_id, "tp_pct": tp_pct}

        for limit in (dca1, dca2):
            if not limit:
                continue
            if not sl < limit < entry:
                log.info(f"{symbol} DCA {limit} out of range, skipped")
                continue
            try:
                await run_sync(
                    client.futures_create_order,
                    symbol=symbol, side=SIDE_BUY, type=ORDER_TYPE_LIMIT,
                    quantity=fmt_qty(symbol, USDT_AMOUNT * LEVERAGE / limit),
                    price=fmt_price(symbol, limit), timeInForce=TIME_IN_FORCE_GTC,
                )
                log.info(f"{symbol} DCA limit {limit}")
            except Exception as e:
                log.error(f"{symbol} DCA {limit}: {e}")

        await update_dashboard()
    except Exception as e:
        log.error(f"{symbol} order error: {e}")
    finally:
        pending.discard(symbol)


LABEL_RE = re.compile(r"^[^a-z0-9]*(first buying|second buying|cmp|sl)\s*:\s*(.*)$")
COIN_RE = re.compile(r"buying\s*\$\s*([a-z0-9/]+)")
NUM_RE = re.compile(r"\d+(?:\.\d+)?")
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)(?:\s*[-–—]\s*\d+(?:\.\d+)?)?\s*%")  # "10%" or "3-5%" -> low end


def numbers(text):
    return [float(n) for n in NUM_RE.findall(text.replace(",", ""))]


def parse_signal(content):
    symbol = cmp = sl = dca1 = dca2 = None
    targets = []
    in_targets = False

    for raw in content.splitlines():
        line = raw.strip().lower()
        if not line:
            continue

        if "target" in line:
            in_targets = True
            targets += [float(x) for x in PCT_RE.findall(line)]
            continue
        if in_targets:
            pcts = PCT_RE.findall(line)
            if pcts:
                targets += [float(x) for x in pcts]
                continue
            in_targets = False

        m = LABEL_RE.match(line)
        if m:
            label, nums = m.group(1), numbers(m.group(2))
            if not nums:
                continue
            if label == "first buying":
                dca1 = min(nums[:2])
            elif label == "second buying":
                dca2 = nums[0]
            elif label == "cmp":
                cmp = nums[0]
            elif label == "sl":
                sl = nums[0]
            continue

        c = COIN_RE.search(line)
        if c and not symbol:
            coin = c.group(1).upper().replace("/", "")
            symbol = coin if coin.endswith("USDT") else coin + "USDT"

    if not (symbol and cmp and sl):
        return None

    tp_pct = targets[min(TP_LEVEL, len(targets)) - 1] if targets else DEFAULT_TP_PERCENT
    return {"symbol": symbol, "cmp": cmp, "sl": sl, "dca1": dca1, "dca2": dca2,
            "targets": targets, "tp_pct": tp_pct}


@bot.event
async def on_ready():
    global tasks_started
    log.info(f"logged in as {bot.user}")
    if tasks_started:
        return
    tasks_started = True
    bot.loop.create_task(monitor_trades())
    bot.loop.create_task(dashboard_loop())


@bot.event
async def on_message(message):
    if message.channel.id not in CHANNEL_IDS or message.author.id == bot.user.id:
        return

    text = message.content.lower()
    if "buying $" in text and "first buying" in text and "cmp" in text and "sl" in text:
        try:
            sig = parse_signal(message.content)
            if sig:
                log.info(f"signal {sig['symbol']} cmp={sig['cmp']} sl={sig['sl']} "
                         f"dca={sig['dca1']},{sig['dca2']} targets={sig['targets']} tp={sig['tp_pct']}%")
                await open_trade(sig["symbol"], sig["sl"], sig["tp_pct"], sig["dca1"], sig["dca2"])
            else:
                log.warning("signal missing coin/cmp/sl")
        except Exception as e:
            log.error(f"parse error: {e}\n{message.content[:500]}")

    await bot.process_commands(message)


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
