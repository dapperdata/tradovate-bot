import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
import uvicorn


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return

    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


dotenv_path = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path)

from bot import TradovateBot


app = FastAPI()
bot: TradovateBot | None = None
trade_state = {
    "active": False,
    "entry_price": None,
    "support_level": None,
    "highest_price": None,
    "trailing_stop": None,
    "direction": None,  # "long" or "short"
    "monitoring_task": None,
}


@app.on_event("startup")
async def startup_event():
    global bot
    logging.info("Starting Tradovate bot and browser...")
    bot = TradovateBot(profile_dir="profile", headless=False)
    # Start bot in background to not block server startup
    asyncio.create_task(bot.start())
    logging.info("Bot startup initiated; server ready.")


@app.on_event("shutdown")
async def shutdown_event():
    global bot
    if trade_state["monitoring_task"]:
        trade_state["monitoring_task"].cancel()
    if bot:
        await bot.close()


async def monitor_trailing_stop():
    """Monitor price and trigger Close All when stop loss is hit."""
    global bot
    trail_distance = 15  # pips
    check_interval = 15  # seconds
    
    logging.info("Started monitoring trailing stop loss (trail: %d pips, check every %d sec)", trail_distance, check_interval)
    
    while trade_state["active"] and bot and bot.page:
        try:
            current_price = await bot.get_current_price()
            
            if current_price is None:
                logging.warning("Could not get current price; will retry")
                await asyncio.sleep(check_interval)
                continue
            
            logging.info("Current price: %.2f | Entry: %.2f | Highest: %.2f | Trailing Stop: %.2f",
                        current_price, trade_state["entry_price"], trade_state["highest_price"], trade_state["trailing_stop"])
            
            # Update highest price if this is a new high (for long trades)
            if trade_state["direction"] == "long" and current_price > trade_state["highest_price"]:
                trade_state["highest_price"] = current_price
                trade_state["trailing_stop"] = current_price - trail_distance
                logging.info("New high! Updated trailing stop to: %.2f", trade_state["trailing_stop"])
            
            # Update lowest price if this is a new low (for short trades)
            if trade_state["direction"] == "short" and current_price < trade_state["highest_price"]:
                trade_state["highest_price"] = current_price
                trade_state["trailing_stop"] = current_price + trail_distance
                logging.info("New low! Updated trailing stop to: %.2f", trade_state["trailing_stop"])
            
            # Check stop loss hit
            stop_hit = False
            if trade_state["direction"] == "long" and current_price <= trade_state["trailing_stop"]:
                stop_hit = True
                logging.warning("STOP LOSS HIT on Long trade! Price (%.2f) <= Trailing Stop (%.2f)", 
                              current_price, trade_state["trailing_stop"])
            elif trade_state["direction"] == "short" and current_price >= trade_state["trailing_stop"]:
                stop_hit = True
                logging.warning("STOP LOSS HIT on Short trade! Price (%.2f) >= Trailing Stop (%.2f)", 
                              current_price, trade_state["trailing_stop"])
            
            if stop_hit:
                logging.info("Triggering Close All due to trailing stop loss")
                ok = await bot.click_close_all()
                if ok:
                    logging.info("Close All executed successfully")
                else:
                    logging.error("Close All failed; price may still be open")
                trade_state["active"] = False
                break
            
            await asyncio.sleep(check_interval)
        
        except asyncio.CancelledError:
            logging.info("Monitoring task cancelled")
            break
        except Exception as e:
            logging.exception("Error in trailing stop monitoring: %s", e)
            await asyncio.sleep(check_interval)
    
    logging.info("Trailing stop monitoring ended")
    trade_state["active"] = False


@app.post("/webhook")
async def webhook(request: Request) -> Any:
    global bot
    if not bot or not bot.page:
        raise HTTPException(status_code=500, detail="Bot not ready")

    # Try to parse as JSON, fallback to plain text
    try:
        payload = await request.json()
    except Exception:
        # If not JSON, treat the body as plain text message
        body = await request.body()
        payload = {"message": body.decode("utf-8", errors="ignore").strip()}

    # support flexible payload keys used by TradingView or custom alerts
    action = payload.get("action") or payload.get("side") or payload.get("type") or payload.get("order")

    # If no explicit action, try to parse common message/text fields for 'buy' or 'sell'
    if not action:
        msg = None
        for key in ("message", "text", "body", "alert_message"):
            v = payload.get(key)
            if isinstance(v, str) and v.strip():
                msg = v
                break
        # Fallback: join any string values in payload
        if not msg:
            parts = [str(v) for v in payload.values() if isinstance(v, str)]
            msg = " ".join(parts) if parts else None

        if isinstance(msg, str):
            if re.search(r"\blong\b", msg, re.I):
                action = "buy"
            elif re.search(r"\bshort\b", msg, re.I):
                action = "sell"
            elif re.search(r"\bstop\b", msg, re.I):
                action = "close all"

    if not action:
        raise HTTPException(status_code=400, detail="Missing 'action' in webhook payload or no buy/sell found in message")
    action = str(action).strip().lower()
    
    # Handle entry signals (buy/sell) with stop loss setup
    if action in ("buy", "b", "long"):
        # Get support level from payload
        support_level = payload.get("support_level") or payload.get("support")
        try:
            support_level = float(support_level) if support_level else None
        except (ValueError, TypeError):
            support_level = None
        
        if not support_level:
            logging.warning("No support level provided; continuing without stop loss monitoring")
        
        # Get current price as entry price
        entry_price = await bot.get_current_price()
        if entry_price is None:
            logging.warning("Could not get entry price")
            entry_price = 0
        
        # Cancel any existing monitoring task
        if trade_state["monitoring_task"]:
            trade_state["monitoring_task"].cancel()
            await asyncio.sleep(0.1)
        
        # Set up trade state for long trade
        initial_stop = support_level - 10 if support_level else entry_price - 10
        trade_state.update({
            "active": True,
            "entry_price": entry_price,
            "support_level": support_level,
            "highest_price": entry_price,
            "trailing_stop": initial_stop,
            "direction": "long",
            "monitoring_task": None,
        })
        
        logging.info("Long entry: Entry=%.2f Support=%.2f Initial Stop=%.2f", entry_price, support_level or 0, initial_stop)
        
        ok = await bot.click_buy()
        
        # Start monitoring task for trailing stop
        if support_level and ok:
            trade_state["monitoring_task"] = asyncio.create_task(monitor_trailing_stop())
        
        return {"status": "ok" if ok else "failed", "entry_price": entry_price, "support_level": support_level}
    
    elif action in ("sell", "s", "short"):
        # Get resistance level from payload (for short trades)
        resistance_level = payload.get("resistance_level") or payload.get("resistance")
        try:
            resistance_level = float(resistance_level) if resistance_level else None
        except (ValueError, TypeError):
            resistance_level = None
        
        if not resistance_level:
            logging.warning("No resistance level provided; continuing without stop loss monitoring")
        
        # Get current price as entry price
        entry_price = await bot.get_current_price()
        if entry_price is None:
            logging.warning("Could not get entry price")
            entry_price = 0
        
        # Cancel any existing monitoring task
        if trade_state["monitoring_task"]:
            trade_state["monitoring_task"].cancel()
            await asyncio.sleep(0.1)
        
        # Set up trade state for short trade
        initial_stop = resistance_level + 10 if resistance_level else entry_price + 10
        trade_state.update({
            "active": True,
            "entry_price": entry_price,
            "support_level": resistance_level,  # store resistance as support_level for simplicity
            "highest_price": entry_price,  # for shorts, tracks lowest price
            "trailing_stop": initial_stop,
            "direction": "short",
            "monitoring_task": None,
        })
        
        logging.info("Short entry: Entry=%.2f Resistance=%.2f Initial Stop=%.2f", entry_price, resistance_level or 0, initial_stop)
        
        ok = await bot.click_sell()
        
        # Start monitoring task for trailing stop
        if resistance_level and ok:
            trade_state["monitoring_task"] = asyncio.create_task(monitor_trailing_stop())
        
        return {"status": "ok" if ok else "failed", "entry_price": entry_price, "resistance_level": resistance_level}
    
    elif action in ("close all", "close_all", "closeall", "exit", "exit at mkt", "exit_at_mkt"):
        # Cancel monitoring task
        if trade_state["monitoring_task"]:
            trade_state["monitoring_task"].cancel()
        
        trade_state["active"] = False
        ok = await bot.click_close_all()
        return {"status": "ok" if ok else "failed"}
    
    else:
        raise HTTPException(status_code=400, detail=f"Unknown action '{action}'")


@app.get("/price")
async def get_price() -> Any:
    """Debug endpoint to test current price extraction."""
    global bot
    if not bot or not bot.page:
        raise HTTPException(status_code=500, detail="Bot not ready")
    
    bid, ask = await bot.get_bid_ask()
    price = await bot.get_current_price()
    return {"bid": bid, "ask": ask, "current_price": price}


@app.get("/trade-state")
async def get_trade_state() -> Any:
    """Get current trade state."""
    return {
        "active": trade_state["active"],
        "entry_price": trade_state["entry_price"],
        "support_level": trade_state["support_level"],
        "highest_price": trade_state["highest_price"],
        "trailing_stop": trade_state["trailing_stop"],
        "direction": trade_state["direction"],
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    uvicorn.run("server:app", host="0.0.0.0", port=8000)
