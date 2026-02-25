TARGET_ADDRESS     = "Улица Пушкина дом Колотушкина"
THRESHOLD_USD      = 100_000        # порог в USD (notional = размер × цена)

TELEGRAM_BOT_TOKEN = ""
TELEGRAM_CHAT_ID   = ""      

POLL_INTERVAL      = 15               # секунды
NETWORK            = "mainnet"       


import asyncio
import logging
import sys
from datetime import datetime, timezone

import aiohttp

# Два разных хоста у Lighter:
# - основной API (аккаунты)
BASE_URL     = "https://mainnet.zklighter.elliot.ai"
# - Explorer API (история трейдов / логов)
EXPLORER_URL = "https://explorer.elliot.ai"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("bot")


async def fetch(session, url, params=None):
    async with session.get(url, params=params) as r:
        text = await r.text()
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status} {url}\n{text[:400]}")
        import json
        return json.loads(text)


async def resolve_index(session, address):
    """GET /api/v1/accountsByL1Address → sub_accounts[0].index"""
    data = await fetch(session, f"{BASE_URL}/api/v1/accountsByL1Address",
                       {"l1_address": address})
    subs = data.get("sub_accounts", [])
    if subs:
        return int(subs[0]["index"])
    raise RuntimeError(
        f"Адрес не найден на Lighter ({address}).\n"
        f"Ответ: {str(data)[:300]}"
    )


async def fetch_logs(session, address, limit=30):
    """
    Explorer API: GET https://explorer.elliot.ai/api/accounts/{address}/logs
    Возвращает сырые записи логов — фильтруем только трейды.
    Принимает как L1-адрес, так и account_index.
    """
    data = await fetch(session, f"{EXPLORER_URL}/api/accounts/{address}/logs",
                       {"limit": limit})
    # ответ может быть списком или {"logs": [...]} или {"data": [...]}
    if isinstance(data, list):
        return data
    return data.get("logs") or data.get("data") or []


def parse_trade_log(entry: dict) -> dict | None:
    """
    Из записи лога извлекаем трейд.
    Тип записи: TradeWithFunding или обычный Trade.
    """
    pubdata = entry.get("pubdata", {})
    trade   = (
        pubdata.get("trade_pubdata_with_funding")
        or pubdata.get("trade_pubdata")
    )
    if not trade:
        return None

    price = float(trade.get("price", 0) or 0)
    size  = float(trade.get("size",  0) or 0)

    return {
        "tx_hash":      entry.get("hash", ""),
        "market_index": trade.get("market_index", "?"),
        "price":        price,
        "size":         size,
        "notional":     price * size,
        "created_at":   entry.get("time", ""),
    }

async def tg_send(session, text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        async with session.post(url, json={
            "chat_id":                  TELEGRAM_CHAT_ID,
            "text":                     text,
            "parse_mode":               "HTML",
            "disable_web_page_preview": True,
        }) as r:
            if r.status != 200:
                log.error(f"Telegram {r.status}: {await r.text()}")
            else:
                log.info("✅ Telegram: уведомление отправлено")
    except Exception as e:
        log.error(f"Ошибка Telegram: {e}")


def make_message(t: dict) -> str:
    ts = t.get("created_at", "")
    try:
        dt     = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        ts_str = dt.strftime("%d.%m.%Y %H:%M:%S UTC")
    except Exception:
        ts_str = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M:%S UTC")

    addr_s = f"{TARGET_ADDRESS[:6]}...{TARGET_ADDRESS[-6:]}"

    return (
        f"🔔 <b>Крупный трейд</b>  (порог ${THRESHOLD_USD:,.0f})\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📈 <b>Рынок:</b> Market-{t['market_index']}\n"
        f"📊 <b>Объём:</b> {t['size']:,.4f} × ${t['price']:,.4f} "
        f"= <b>${t['notional']:,.2f}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👛 <code>{addr_s}</code>\n"
        f"🕐 {ts_str}"
    )

async def run():
    log.info(f"Адрес   : {TARGET_ADDRESS}")
    log.info(f"Порог   : ${THRESHOLD_USD:,.0f}")
    log.info(f"Интервал: {POLL_INTERVAL}s")

    seen = set()

    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20),
        headers={"Accept": "application/json"},
    ) as session:

        # Проверяем что адрес существует
        log.info("Проверяю адрес...")
        try:
            acc_idx = await resolve_index(session, TARGET_ADDRESS)
            log.info(f"account_index = {acc_idx} ✅")
        except RuntimeError as e:
            log.error(str(e))
            sys.exit(1)

        # Первый запрос — только запоминаем хэши, не шлём уведомления
        log.info("Загружаю последние трейды (начальный снимок)...")
        try:
            raw_logs = await fetch_logs(session, TARGET_ADDRESS)
            for entry in raw_logs:
                t = parse_trade_log(entry)
                if t:
                    seen.add(t["tx_hash"])
            log.info(f"Снимок: {len(seen)} трейдов в памяти. Жду новых...")
        except Exception as e:
            log.warning(f"Начальный запрос не удался: {e}")
            log.info("Продолжаю без снимка — первые трейды могут задублироваться.")

        # Основной цикл
        while True:
            await asyncio.sleep(POLL_INTERVAL)
            try:
                raw_logs = await fetch_logs(session, TARGET_ADDRESS)
            except Exception as e:
                log.warning(f"Ошибка запроса: {e}")
                continue

            for entry in raw_logs:
                t = parse_trade_log(entry)
                if not t:
                    continue
                if t["tx_hash"] in seen:
                    continue

                seen.add(t["tx_hash"])
                log.info(
                    f"Новый трейд: Market-{t['market_index']}  "
                    f"${t['notional']:,.2f}  "
                    f"{'→ УВЕДОМЛЕНИЕ' if t['notional'] >= THRESHOLD_USD else '(ниже порога)'}"
                )

                if t["notional"] >= THRESHOLD_USD:
                    await tg_send(session, make_message(t))


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        log.info("Остановлен.")
