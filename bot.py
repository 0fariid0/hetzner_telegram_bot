#!/usr/bin/env python3
import asyncio
import base64
import json
import logging
import os
import re
import urllib.error
import urllib.request
import time as monotonic_time
from datetime import datetime, time, timezone, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from hcloud import Client
from hcloud.servers import ServerCreatePublicNetwork
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_USER_ID = os.getenv("ALLOWED_USER_ID", os.getenv("ALLOWED_CHAT_ID", "")).strip()
LEGACY_HETZNER_TOKEN = os.getenv("HETZNER_API_TOKEN", "").strip()
LEGACY_PROJECT_NAME = os.getenv("HETZNER_PROJECT_NAME", "Main").strip() or "Main"
PROJECTS_B64 = os.getenv("HETZNER_PROJECTS_B64", "").strip()
BOT_TIMEZONE = os.getenv("BOT_TIMEZONE", "Asia/Tehran").strip() or "Asia/Tehran"
TRAFFIC_CHECK_TIME = os.getenv("TRAFFIC_CHECK_TIME", "23:30").strip() or "23:30"
TRAFFIC_ALERT_TB = (18.0, 19.0, 20.0)
CHEAP_CHECK_HOURS = float(os.getenv("CHEAP_CHECK_HOURS", "1") or 1)
STATE_FILE = Path(os.getenv("STATE_FILE", "/opt/hetzner-telegram-bot/.traffic_alert_state.json"))
AVAILABILITY_STATE_FILE = Path(os.getenv("AVAILABILITY_STATE_FILE", "/opt/hetzner-telegram-bot/.cost_optimized_state.json"))
BOT_VERSION = "16.3"
RELEASE_VERSION_FILE = Path(os.getenv("RELEASE_VERSION_FILE", "/opt/hetzner-telegram-bot/VERSION"))
HETZNER_PRICE_KIND = os.getenv("HETZNER_PRICE_KIND", "gross").strip().lower() or "gross"
PRICE_CACHE_TTL_SECONDS = int(os.getenv("PRICE_CACHE_TTL_SECONDS", "600") or 600)
AUTO_CREATE_STATE_FILE = Path(os.getenv("AUTO_CREATE_STATE_FILE", "/opt/hetzner-telegram-bot/.cost_auto_create.json"))
AUTO_CREATE_CHECK_MINUTES = int(os.getenv("AUTO_CREATE_CHECK_MINUTES", "60") or 60)
# Hetzner reports traffic as raw bytes, while the Cloud Console
# presents its traffic quota in 1024-based "TB" units (20 TB = 20 * 1024^4 bytes).
# Using 10^12 here makes a 20 TB quota appear as ~21.99 TB.
HETZNER_TB_BYTES = 1024 ** 4
MAX_TEXT = 3900

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("hetzner-bot")
# HTTPX's INFO messages include the Telegram bot token in the request URL.
logging.getLogger("httpx").setLevel(logging.WARNING)

STATUS_FA = {
    "running": "روشن",
    "off": "خاموش",
    "starting": "در حال روشن شدن",
    "stopping": "در حال خاموش شدن",
    "initializing": "در حال آماده‌سازی",
    "rebuilding": "در حال بازسازی",
    "migrating": "در حال انتقال",
    "deleting": "در حال حذف",
    "unknown": "نامشخص",
}


def load_projects() -> list[dict]:
    projects = []
    if PROJECTS_B64:
        try:
            raw = base64.b64decode(PROJECTS_B64.encode()).decode("utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [{"name": name, "token": token} for name, token in data.items()]
            for item in data:
                name = str(item.get("name", "")).strip()
                token = str(item.get("token", "")).strip()
                if name and token:
                    projects.append({"name": name, "token": token, "client": Client(token=token, timeout=30)})
        except Exception as exc:
            raise SystemExit(f"Invalid HETZNER_PROJECTS_B64: {exc}") from exc

    if not projects and LEGACY_HETZNER_TOKEN:
        projects.append({"name": LEGACY_PROJECT_NAME, "token": LEGACY_HETZNER_TOKEN, "client": Client(token=LEGACY_HETZNER_TOKEN, timeout=30)})
    return projects


PROJECTS = load_projects()


def authorized(update: Update) -> bool:
    user = update.effective_user
    return bool(user and ALLOWED_USER_ID and str(user.id) == ALLOWED_USER_ID)


def get_project(index: int) -> dict | None:
    return PROJECTS[index] if 0 <= index < len(PROJECTS) else None


def status_icon(status: str) -> str:
    if status == "running":
        return "🟢"
    if status == "off":
        return "🔴"
    return "🟡"


def server_ipv4(server) -> str | None:
    ipv4 = getattr(getattr(server, "public_net", None), "ipv4", None)
    return getattr(ipv4, "ip", None) if ipv4 else None


def server_ipv6(server) -> str | None:
    ipv6 = getattr(getattr(server, "public_net", None), "ipv6", None)
    return getattr(ipv6, "ip", None) if ipv6 else None


def server_location(server) -> str:
    location = getattr(server, "location", None) or getattr(getattr(server, "datacenter", None), "location", None)
    return getattr(location, "name", None) or "نامشخص"


def traffic_tb(server) -> float:
    return float(getattr(server, "outgoing_traffic", 0) or 0) / HETZNER_TB_BYTES


def included_tb(server) -> float | None:
    raw = getattr(server, "included_traffic", None)
    return float(raw) / HETZNER_TB_BYTES if raw else None


def traffic_line(server) -> str:
    used = traffic_tb(server)
    included = included_tb(server)
    if included:
        return f"ترافیک خروجی: <b>{used:.2f} TB</b> از <b>{included:.2f} TB</b>"
    return f"ترافیک خروجی: <b>{used:.2f} TB</b>"



def _money_to_float(value) -> float:
    """Convert Hetzner price values safely to float."""
    try:
        if value is None:
            return 0.0
        if isinstance(value, (int, float)):
            return float(value)
        for key in (_configured_price_kind(), "gross", "net", "amount", "value"):
            amount = getattr(value, key, None)
            if amount is not None:
                return float(amount)
        if isinstance(value, dict):
            for key in (_configured_price_kind(), "gross", "net", "amount", "value"):
                if value.get(key) is not None:
                    return float(value[key])
        return float(str(value))
    except Exception:
        return 0.0


def _configured_price_kind() -> str:
    return "net" if HETZNER_PRICE_KIND == "net" else "gross"


def _read_json(url: str, token: str) -> dict:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": f"hetzner-telegram-bot/{BOT_VERSION}",
        },
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


_PRICE_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_PRICING_UNSET = object()


def _fetch_project_pricing(project: dict) -> dict | None:
    """Fetch authoritative project pricing with a short cache and light retry on transient API errors."""
    token = str(project.get("token", "")).strip()
    if not token:
        return None
    project_name = str(project.get("name", ""))
    cache_key = (project_name, token)
    now = monotonic_time.monotonic()
    cached = _PRICE_CACHE.get(cache_key)
    if cached and now - cached[0] < PRICE_CACHE_TTL_SECONDS:
        return cached[1]

    last_exc = None
    for attempt in range(3):
        try:
            payload = _read_json("https://api.hetzner.cloud/v1/pricing", token)
            pricing = payload.get("pricing")
            if not isinstance(pricing, dict):
                raise ValueError("pricing object missing")
            _PRICE_CACHE[cache_key] = (monotonic_time.monotonic(), pricing)
            return pricing
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in {429, 500, 502, 503, 504} or attempt == 2:
                break
            retry_after = _money_to_float(exc.headers.get("Retry-After")) if exc.headers else 0.0
            monotonic_time.sleep(min(max(retry_after, 1.0 * (attempt + 1)), 10.0))
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            last_exc = exc
            if attempt == 2:
                break
            monotonic_time.sleep(0.5 * (attempt + 1))
        except Exception as exc:
            last_exc = exc
            break
    log.warning("Could not fetch Hetzner pricing for project %s: %s", project_name, last_exc)
    # A stale successful response is safer than losing the entire report during
    # a short Hetzner outage. It is used only after all retries fail.
    return cached[1] if cached else None


def _normalized_location(value) -> str:
    return str(value or "").lower().replace("_", "-").strip()


def _pricing_server_entry(pricing: dict, server_type) -> dict | None:
    server_type_id = getattr(server_type, "id", None)
    server_type_name = str(getattr(server_type, "name", "") or "")
    for item in pricing.get("server_types") or []:
        if not isinstance(item, dict):
            continue
        descriptor = item.get("server_type")
        descriptor = descriptor if isinstance(descriptor, dict) else item
        if server_type_id is not None and str(descriptor.get("id")) == str(server_type_id):
            return item
        if server_type_name and str(descriptor.get("name") or "") == server_type_name:
            return item
    return None


def _pricing_server_price(pricing: dict, server) -> dict | None:
    """Resolve server pricing by exact server type and Location."""
    entry = _pricing_server_entry(pricing, getattr(server, "server_type", None))
    if not entry:
        return None
    normalized = _normalized_location(server_location(server))
    candidate = next((
        price for price in (entry.get("prices") or [])
        if isinstance(price, dict) and _normalized_location(price.get("location")) == normalized
    ), None)
    if not isinstance(candidate, dict):
        return None
    currency = str(pricing.get("currency") or "EUR").upper()
    monthly_pair = candidate.get("price_monthly") or {}
    hourly_pair = candidate.get("price_hourly") or {}
    return {
        "monthly": _money_to_float(monthly_pair.get(_configured_price_kind()) if isinstance(monthly_pair, dict) else monthly_pair),
        "hourly": _money_to_float(hourly_pair.get(_configured_price_kind()) if isinstance(hourly_pair, dict) else hourly_pair),
        "currency": currency,
    }


def _pricing_ip_price(pricing: dict, ip, key: str) -> dict | None:
    """Resolve Primary/Floating IP pricing by type and location."""
    ip_type = str(getattr(ip, "type", "") or "").lower()
    location = _normalized_location(primary_ip_location(ip) if key == "primary_ips" else getattr(getattr(ip, "home_location", None), "name", None) or getattr(getattr(ip, "location", None), "name", None))
    for item in pricing.get(key) or []:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type", "") or "").lower()
        if item_type and item_type not in {ip_type, "primary_" + ip_type}:
            continue
        prices = item.get("prices") or []
        candidate = None
        if location:
            candidate = next((x for x in prices if isinstance(x, dict) and _normalized_location(x.get("location")) == location), None)
        if candidate is None and len(prices) == 1 and (not prices[0].get("location") or location in ("", "نامشخص")):
            candidate = prices[0]
        if not isinstance(candidate, dict):
            continue
        monthly = candidate.get("price_monthly") or {}
        hourly = candidate.get("price_hourly") or {}
        return {
            "monthly": _money_to_float(monthly.get(_configured_price_kind()) if isinstance(monthly, dict) else monthly),
            "hourly": _money_to_float(hourly.get(_configured_price_kind()) if isinstance(hourly, dict) else hourly),
            "currency": str(pricing.get("currency") or "EUR").upper(),
        }
    return None


def _pricing_server_monthly(pricing: dict, server) -> tuple[float, str] | None:
    price = _pricing_server_price(pricing, server)
    if not price or price["monthly"] <= 0:
        return None
    return price["monthly"], price["currency"]


def server_type_monthly_prices(location_prices: list) -> dict[str, float]:
    """Read location strings and monthly price dictionaries from the Hetzner API."""
    prices = {}
    for price in location_prices:
        if not isinstance(price, dict):
            continue
        location = _normalized_location(price.get("location"))
        monthly = price.get("price_monthly")
        if isinstance(monthly, dict):
            monthly = monthly.get(_configured_price_kind())
        amount = _money_to_float(monthly)
        if location and amount > 0:
            prices[location] = amount
    return prices


def _fallback_server_monthly_price(server, server_types=None) -> tuple[float, str] | None:
    """SDK metadata fallback for temporary pricing API failures."""
    try:
        st = getattr(server, "server_type", None)
        if server_types:
            sid = getattr(st, "id", None)
            name = getattr(st, "name", None)
            st = next((x for x in server_types if getattr(x, "id", None) == sid or getattr(x, "name", None) == name), st)
        prices = server_type_monthly_prices(getattr(st, "prices", None) or [])
        amount = prices.get(_normalized_location(server_location(server)))
        if amount is not None:
            return amount, "EUR"
    except Exception:
        log.exception("SDK price fallback failed for server %s", getattr(server, "name", "?"))
    return None


def server_monthly_price_info(project: dict, server, server_types=None, pricing=_PRICING_UNSET) -> tuple[float, str] | None:
    pricing = _fetch_project_pricing(project) if pricing is _PRICING_UNSET else pricing
    if pricing:
        result = _pricing_server_monthly(pricing, server)
        if result:
            return result
    return _fallback_server_monthly_price(server, server_types)


def _pricing_primary_ipv4_monthly(pricing: dict, ip=None) -> tuple[float, str] | None:
    """Return the monthly price of one Primary IPv4 for this project/location."""
    if ip is None:
        class _IP:
            type = "ipv4"
            location = None
        ip = _IP()
    price = _pricing_ip_price(pricing, ip, "primary_ips")
    if price and price["monthly"] > 0:
        return price["monthly"], price["currency"]
    return None


def _price_pair_to_public(price: dict | None) -> tuple[float, str] | None:
    if not price or price.get("monthly", 0) <= 0:
        return None
    return float(price["monthly"]), str(price["currency"])


def server_cost_components(project: dict, server, server_types=None, pricing=_PRICING_UNSET) -> dict:
    """Return server + its assigned Primary IPv4 monthly/hourly costs."""
    pricing = _fetch_project_pricing(project) if pricing is _PRICING_UNSET else pricing
    server_price = _pricing_server_price(pricing, server) if pricing else None
    info = _price_pair_to_public(server_price)
    if info is None:
        info = server_monthly_price_info(project, server, server_types, pricing)
        server_price = {"monthly": info[0], "hourly": 0.0, "currency": info[1]} if info else None

    result = {"server": info, "ipv4": None, "backup": None, "total": None, "hourly_total": None, "monthly_total": None}
    if pricing and server_ipv4(server):
        result["ipv4"] = _pricing_primary_ipv4_monthly(pricing, type("IPView", (), {
            "type": "ipv4", "location": getattr(server, "location", None)
        })())
        ip_price = _pricing_ip_price(pricing, type("IPView", (), {
            "type": "ipv4", "location": getattr(server, "location", None)
        })(), "primary_ips")
    else:
        ip_price = None

    if server_price:
        currency = server_price["currency"]
        monthly = server_price["monthly"]
        hourly = server_price.get("hourly", 0.0)
        if pricing and getattr(server, "backup_window", None):
            backup_data = pricing.get("server_backup") or {}
            percentage = _money_to_float(backup_data.get("percentage") if isinstance(backup_data, dict) else backup_data)
            if percentage > 0:
                backup_monthly = server_price["monthly"] * percentage / 100.0
                backup_hourly = server_price.get("hourly", 0.0) * percentage / 100.0
                result["backup"] = (backup_monthly, currency)
                monthly += backup_monthly
                hourly += backup_hourly
        if result["ipv4"] and result["ipv4"][1] == currency:
            monthly += result["ipv4"][0]
            if ip_price:
                hourly += ip_price.get("hourly", 0.0)
        result["total"] = (monthly, currency)
        result["monthly_total"] = monthly
        result["hourly_total"] = hourly
    return result


def server_monthly_price_eur(server, server_types=None, project: dict | None = None) -> float:
    """Compatibility helper returning only the numeric monthly server price."""
    info = server_monthly_price_info(project, server, server_types) if project else _fallback_server_monthly_price(server, server_types)
    return float(info[0]) if info else 0.0


def format_money(amount: float, currency: str) -> str:
    symbols = {"EUR": "€", "USD": "$", "GBP": "£"}
    currency = (currency or "EUR").upper()
    return f"{symbols.get(currency, currency + ' ')}{amount:.2f}"


def server_cost_line(project: dict, server, server_types=None, pricing=_PRICING_UNSET) -> str:
    components = server_cost_components(project, server, server_types, pricing)
    info = components["server"]
    if not info:
        return "💰 ماهانه: <b>نامشخص</b>"
    amount, currency = info
    kind_fa = "با مالیات (Gross)" if _configured_price_kind() == "gross" else "بدون مالیات (Net)"
    lines = [f"🖥 هزینه سرور: <b>{format_money(amount, currency)}</b>", f"🧾 نوع قیمت: <b>{kind_fa}</b>"]
    if components["ipv4"]:
        ip_amount, ip_currency = components["ipv4"]
        lines.insert(1, f"🌐 Primary IPv4: <b>{format_money(ip_amount, ip_currency)}</b>")
    if components["backup"]:
        backup_amount, backup_currency = components["backup"]
        lines.insert(1, f"💾 Backup: <b>{format_money(backup_amount, backup_currency)}</b>")
    if components["total"]:
        total_amount, total_currency = components["total"]
        lines.append(f"📌 هزینه ماهانه این سرور: <b>{format_money(total_amount, total_currency)}</b>")
    return "\n".join(lines)


def _month_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        next_start = start.replace(year=start.year + 1, month=1)
    else:
        next_start = start.replace(month=start.month + 1)
    return start, next_start


def _resource_cost_so_far(created_raw, monthly_cost: float, hourly_cost: float, now: datetime) -> float:
    created = created_raw if isinstance(created_raw, datetime) else now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    month_start, _ = _month_bounds(now)
    bill_start = max(created, month_start)
    if bill_start >= now:
        return 0.0
    hours = max(0.0, (now - bill_start).total_seconds() / 3600.0)
    month_start, next_month = _month_bounds(now)
    month_hours = (next_month - month_start).total_seconds() / 3600.0
    rate = hourly_cost if hourly_cost > 0 else (monthly_cost / month_hours if month_hours else 0.0)
    return min(monthly_cost, rate * hours)


def _resource_cost_to_month_end(created_raw, monthly_cost: float, hourly_cost: float, now: datetime) -> float:
    created = created_raw if isinstance(created_raw, datetime) else now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    _, next_month = _month_bounds(now)
    bill_start = max(created, now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
    if bill_start >= next_month:
        return 0.0
    hours = max(0.0, (next_month - bill_start).total_seconds() / 3600.0)
    month_hours = (_month_bounds(now)[1] - _month_bounds(now)[0]).total_seconds() / 3600.0
    rate = hourly_cost if hourly_cost > 0 else monthly_cost / month_hours
    return min(monthly_cost, rate * hours)


def server_spent_so_far(server, monthly_cost: float, now: datetime | None = None, hourly_cost: float = 0.0) -> float:
    """Estimate billed cost this month using Hetzner hourly pricing when available."""
    return _resource_cost_so_far(getattr(server, "created", None), monthly_cost, hourly_cost, now or datetime.now(timezone.utc))


def server_month_end_estimate(monthly_cost: float, now: datetime | None = None, hourly_cost: float = 0.0, created=None) -> float:
    """Estimate end-of-month cost, capped at the configured monthly price."""
    return _resource_cost_to_month_end(created, monthly_cost, hourly_cost, now or datetime.now(timezone.utc))


def _amounts(values):
    return " | ".join(format_money(v, c) for c, v in sorted(values.items())) or "۰"


def project_cost(project, now):
    """Fetch each resource family independently. Never infer a zero price from a failed request."""
    client = project["client"]
    prices = _fetch_project_pricing(project) or {}
    currency = prices.get("currency") or "EUR"
    warnings, details = [], []
    totals = [{}, {}, {}]
    start, end = _month_bounds(now)
    cache = _PRICE_CACHE.get((project["name"], project.get("token")))
    if cache and monotonic_time.monotonic() - cache[0] >= PRICE_CACHE_TTL_SECONDS > 0:
        warnings.append("تعرفه ذخیره‌شده قبلی")

    def resources(key, label):
        try:
            return getattr(client, key).get_all()
        except Exception as exc:
            log.warning("Cost fetch %s failed: %s", key, type(exc).__name__)
            warnings.append("خطای دریافت " + label)
            return []

    def add(obj, label, price):
        created = getattr(obj, "created", None)
        if isinstance(created, str):
            created = datetime.fromisoformat(created.replace("Z", "+00:00"))
        if created and created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if created and created >= end:
            return
        if not price or price["monthly"] <= 0:
            warnings.append("قیمت نامشخص " + label)
            return
        if not created:
            warnings.append("تاریخ ساخت نامشخص " + label)
        m, h, c = price["monthly"], price.get("hourly", 0), price["currency"]
        values = (m, _resource_cost_so_far(created, m, h, now),
                  _resource_cost_to_month_end(created, m, h, now))
        for group, value in zip(totals, values):
            group[c] = group.get(c, 0) + value
        details.append(f"• {escape(label)}\n   " + " / ".join(format_money(v, c) for v in values))

    servers = resources("servers", "سرورها")
    fallback = None
    for server in servers:
        price = _pricing_server_price(prices, server)
        if not price or not price["monthly"]:
            if fallback is None:
                fallback = resources("server_types", "تعرفه پلن")
            alt = _fallback_server_monthly_price(server, fallback)
            if alt:
                price = dict(monthly=alt[0], currency=currency)
                warnings.append("تعرفه جایگزین پلن")
        label = f"🖥 {server.name} · {server.server_type.name} · {server_location(server)}"
        if getattr(server, "backup_window", None):
            percentage = _money_to_float((prices.get("server_backup") or {}).get("percentage"))
            if percentage and price:
                for key in ("monthly", "hourly"):
                    price[key] = price.get(key, 0) * (1 + percentage / 100)
                label += " + بکاپ"
            else:
                warnings.append("هزینه بکاپ نامشخص")
        add(server, label, price)

    # Count each IP once, from its own creation timestamp, even after reassignment.
    for key, label in (("primary_ips", "Primary IPv4"), ("floating_ips", "Floating IP")):
        for ip in resources(key, label):
            if key == "primary_ips" and ip.type != "ipv4":
                continue
            suffix = " (آزاد)" if key == "primary_ips" and ip.assignee_id is None else ""
            add(ip, f"{label} {ip.ip}{suffix}", _pricing_ip_price(prices, ip, key))
    for volume in resources("volumes", "دیسک‌ها"):
        unit = (prices.get("volume") or {}).get("price_per_gb_month") or {}
        rate = _money_to_float(unit.get(_configured_price_kind()))
        add(volume, f"💾 {volume.name} · {volume.size} GB",
            dict(monthly=rate * volume.size, currency=currency))
    for lb in resources("load_balancers", "لودبالانسرها"):
        item = next((t for t in prices.get("load_balancer_types", [])
                     if t["id"] == lb.load_balancer_type.id), {})
        entry = next((p for p in item.get("prices", []) if p["location"] == lb.location.name), {})
        def rate_for(key):
            return _money_to_float((entry.get(key) or {}).get(_configured_price_kind()))
        add(lb, f"⚖️ {lb.name}", dict(monthly=rate_for("price_monthly"),
                                    hourly=rate_for("price_hourly"), currency=currency))
    return totals, details, list(dict.fromkeys(warnings))


async def build_cost_report(now, projects, summary=False, closing=False):
    mode = "با مالیات" if _configured_price_kind() == "gross" else "بدون مالیات"
    lines = [f"💰 <b>برآورد هزینه هتزنر | {now:%Y/%m}</b> · {mode}",
             "پایان ماه با فرض ثابت ماندن منابع" if closing else f"📆 {now:%Y/%m/%d %H:%M} · {escape(BOT_TIMEZONE)}"]
    if not summary:
        lines.append("ترتیب مبالغ هر ردیف ⬅️ تعرفه ماهانه / تا الان / پایان ماه")
    if closing and datetime.now(now.tzinfo) >= _month_bounds(now)[1]:
        lines.append("⏳ گزارش معوق بر اساس منابع قابل مشاهده هنگام بازیابی")
    grand = [{}, {}, {}]
    partial = False
    gate = asyncio.Semaphore(3)

    async def collect(project):
        async with gate:
            try:
                return await asyncio.to_thread(project_cost, project, now)
            except Exception:
                log.exception("Failed to calculate project cost")
                return [{}, {}, {}], [], ["خطای محاسبه پروژه"]

    results = await asyncio.gather(*(collect(p) for p in projects))
    for project, (totals, details, warnings) in zip(projects, results):
        lines.append("\n📁 <b>" + escape(project["name"][:150]) + "</b>")
        if not summary:
            lines.extend(details)
        if warnings:
            partial = True
            lines.append("⚠️ " + escape("، ".join(warnings)[:300]))
        if not details and warnings:
            lines.append("مبلغ نامشخص")
            continue
        if not details:
            lines.append("بدون منابع مشمول گزارش")
        for group, subtotal in zip(grand, totals):
            for c, amount in subtotal.items():
                group[c] = group.get(c, 0) + amount
        if not summary:
            lines.append("تعرفه ماهانه " + _amounts(totals[0]))
        if not closing:
            lines.append("تا الان " + _amounts(totals[1]))
        lines.append("پایان ماه <b>" + _amounts(totals[2]) + "</b>")
    lines.append("\n<b>جمع مبالغ قابل محاسبه</b>" if partial else "\n<b>جمع کل</b>")
    if grand[2] or not partial:
        if not closing:
            lines.append("تا الان " + _amounts(grand[1]))
        lines.append("پایان ماه <b>" + _amounts(grand[2]) + "</b>")
    else:
        lines.append("نامشخص")
    lines.append("ℹ️ برآورد منابع فعلی است. منابع حذف‌شده، تغییرات قبلی، اسنپ‌شات، ترافیک اضافه و اعتبار حساب لحاظ نشده‌اند.")
    return "\n".join(lines), partial


def report_pages(text):
    pages, part = [], []
    for line in text.splitlines():
        if part and len(("\n".join(part + [line])).encode("utf-16-le")) > 2 * MAX_TEXT:
            pages.append("\n".join(part))
            part = []
        part.append(line)
    return pages + ["\n".join(part)]


async def show_report(target, text, back, edit=True):
    pages = report_pages(text)
    message = target.message if edit else target
    for i, page in enumerate(pages):
        controls = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ بازگشت", callback_data=back)]]) if i == len(pages)-1 else None
        if edit and not i:
            await safe_edit(target, page, controls)
        else:
            await render_message(message, page, controls)


MONTHLY_FILE = STATE_FILE.with_name(".monthly_cost.json")
MONTHLY_LOCK = asyncio.Lock()


def read_monthly():
    try:
        state = json.loads(MONTHLY_FILE.read_text(encoding="utf-8"))
        if not isinstance(state.get("enabled"), bool):
            raise ValueError("Invalid monthly settings")
        return state
    except FileNotFoundError:
        return {"enabled": True}


def save_monthly(state):
    MONTHLY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = MONTHLY_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        os.chmod(tmp, 0o600)
        json.dump(state, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(MONTHLY_FILE)


def monthly_due(now):
    return _month_bounds(now)[1] - timedelta(minutes=5)


def reports_panel(state):
    enabled = state["enabled"]
    status = "🟢 روشن" if enabled else "🔴 خاموش"
    text = (f"📊 <b>گزارش‌ها و اعلان‌ها</b>\n\nگزارش هزینه خودکار {status}\n"
            f"آخرین روز ماه میلادی، ساعت ۲۳:۵۵ ({escape(BOT_TIMEZONE)})\n"
            f"آخرین ارسال موفق  {state.get('sent_at', 'هنوز ارسال نشده')}")
    if enabled and state.get("due"):
        text += f"\nنوبت ارسال  {state['due']}"
    if state.get("pending"):
        text += "\n⏳ در صف ارسال"
    rows = [
        [("💰 خلاصه هزینه‌ها", "cost:summary"), ("🧾 ریز هزینه‌ها", "cost:report")],
        [("📊 ترافیک پروژه‌ها", "traffic:all")],
        [("🔕 خاموش کردن گزارش ماهانه" if enabled else "🔔 روشن کردن گزارش ماهانه",
          "monthly:off" if enabled else "monthly:on")],
        [("📨 پیش‌نمایش پایان ماه", "cost:preview")],
    ]
    if state.get("archive"):
        rows.append([("🗂 آخرین گزارش ارسالی", "cost:last")])
    rows.append([("⬅️ منوی اصلی", "main")])
    return text, keyboard(rows)


async def monthly_job(context, now=None):
    now = now or datetime.now(ZoneInfo(BOT_TIMEZONE))
    async with MONTHLY_LOCK:
        state = read_monthly()
        if not state["enabled"]:
            return
        if not state.get("due"):
            state["due"] = monthly_due(now).strftime("%Y-%m-%d %H:%M")
            save_monthly(state)
        original_due = state["due"]
        due = datetime.fromisoformat(state["due"]).replace(tzinfo=now.tzinfo)
        if now < due:
            return
        if not state.get("pending"):
            # Avoid generating fictitious historical bills after extended downtime.
            previous = _month_bounds(now)[0] - timedelta(minutes=5)
            due = max(due, previous)
            key = due.strftime("%Y-%m-%d %H:%M")
        else:
            key = None
    if key:
        text, partial = await build_cost_report(due, PROJECTS, summary=True, closing=True)
    async with MONTHLY_LOCK:
        current = read_monthly()
        if not current["enabled"]:
            return
        if key:
            if current.get("due") != original_due or current.get("pending"):
                return
            if partial and current.get("attempts", 0) < 2:
                current["attempts"] = current.get("attempts", 0) + 1
                save_monthly(current)
                return
            current.update(pending=report_pages(text), index=0, due=key)
            save_monthly(current)
        while current.get("pending"):
            i = current["index"]
            try:
                await context.bot.send_message(chat_id=int(ALLOWED_USER_ID),
                                               text=current["pending"][i], parse_mode=ParseMode.HTML)
            except Exception as exc:
                log.warning("Monthly delivery failed (%s), queued for retry", type(exc).__name__)
                return
            current["index"] += 1
            if current["index"] == len(current["pending"]):
                current["archive_month"] = due.strftime("%Y-%m")
                current["archive"] = current.pop("pending")
                current["sent_at"] = datetime.now(now.tzinfo).strftime("%Y-%m-%d %H:%M")
                current["due"] = monthly_due(_month_bounds(due)[1]).strftime("%Y-%m-%d %H:%M")
                current.pop("attempts", None)
                current.pop("index", None)
            save_monthly(current)


def keyboard(rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data)
                                  for label, data in row] for row in rows])


def clip(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n\n… فهرست طولانی است و بخشی از متن کوتاه شده است."
    out = []
    used = 0
    for line in text.splitlines():
        addition = len(line) + (1 if out else 0)
        if used + addition + len(suffix) > limit:
            break
        out.append(line)
        used += addition
    return "\n".join(out) + suffix


async def compact_overview_text() -> str:
    async def one_project(project: dict) -> tuple[str, int, int, int]:
        client = project["client"]
        servers, fips, primary_ips = await asyncio.gather(
            asyncio.to_thread(client.servers.get_all),
            asyncio.to_thread(client.floating_ips.get_all),
            asyncio.to_thread(client.primary_ips.get_all),
        )
        free_primary_ipv4 = sum(
            1
            for ip in primary_ips
            if getattr(ip, "type", None) == "ipv4"
            and getattr(ip, "assignee_id", None) is None
        )
        return project["name"], len(servers), len(fips), free_primary_ipv4

    results = await asyncio.gather(
        *(one_project(project) for project in PROJECTS),
        return_exceptions=True,
    )

    lines = [f"🤖 <b>Hetzner</b>  |  📁 <b>{len(PROJECTS)} پروژه</b>"]
    for project, result in zip(PROJECTS, results):
        name = escape(project["name"])
        if isinstance(result, Exception):
            lines.append(f"• <b>{name}</b> — ⚠️ خطای آمار")
            continue

        _, server_count, fip_count, free_primary_count = result
        stats = []
        if server_count:
            stats.append(f"🖥 {server_count}")
        if fip_count:
            stats.append(f"🌐 {fip_count} FIP")
        if free_primary_count:
            stats.append(f"📦 {free_primary_count} IPv4 آزاد")

        suffix = f" — {' | '.join(stats)}" if stats else ""
        lines.append(f"• <b>{name}</b>{suffix}")

    return "\n".join(lines)


def main_keyboard() -> InlineKeyboardMarkup:
    return keyboard([
        [("📁 پروژه‌ها و سرورها", "projects")],
        [("📊 گزارش‌ها و اعلان‌ها", "reports"), ("💰 خلاصه هزینه", "cost:summary")],
        [("💸 موجودی پلن‌ها", "cheap:show"), ("🤖 ساخت خودکار", "cheap:auto")],
        [("🔄 تازه‌سازی", "main"), ("ℹ️ راهنما", "help")],
    ])


def projects_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"📁 {project['name']}", callback_data=f"project:{i}")]
        for i, project in enumerate(PROJECTS)
    ]
    rows.append([InlineKeyboardButton("⬅️ منوی اصلی", callback_data="main")])
    return InlineKeyboardMarkup(rows)


def server_text(server, project_name: str, server_types=None, project_info: dict | None = None, pricing=_PRICING_UNSET) -> str:
    ipv4 = server_ipv4(server) or "ندارد"
    ipv6 = server_ipv6(server) or "ندارد"
    status = getattr(server, "status", "unknown")
    status_fa = STATUS_FA.get(status, status)
    st = getattr(server, "server_type", None)
    server_type = getattr(st, "name", "نامشخص")
    cores = getattr(st, "cores", "?")
    memory = getattr(st, "memory", "?")
    disk = getattr(st, "disk", "?")
    project_info = project_info or {"name": project_name}
    components = server_cost_components(project_info, server, server_types, pricing)
    info = components["total"]
    hourly = float(components.get("hourly_total") or 0.0)
    estimate = "نامشخص" if not info else format_money(server_spent_so_far(server, info[0], hourly_cost=hourly), info[1])
    return (
        f"🖥 <b>{escape(server.name)}</b>\n"
        f"📁 پروژه: <b>{escape(project_name)}</b>\n\n"
        f"وضعیت: {status_icon(status)} {escape(status_fa)}\n"
        f"IPv4: <code>{escape(str(ipv4))}</code>\n"
        f"IPv6: <code>{escape(str(ipv6))}</code>\n"
        f"پلن: <code>{escape(str(server_type))}</code> — {cores} vCPU / {memory} GB RAM / {disk} GB\n"
        f"موقعیت: <code>{escape(server_location(server))}</code>\n"
        f"{server_cost_line(project_info, server, server_types, pricing)}\n"
        f"💳 برآورد مصرف تا الان: <b>{estimate}</b>\n"
        f"{traffic_line(server)}"
    )


def server_keyboard(pidx: int, server) -> InlineKeyboardMarkup:
    sid = server.id
    return keyboard([
        [("🟢 روشن", f"srv:on:{pidx}:{sid}"), ("🔴 خاموش", f"srv:off:{pidx}:{sid}")],
        [("🌐 مدیریت IP", f"srv:network:{pidx}:{sid}"), ("⚙️ تغییر پلن", f"srv:resize:{pidx}:{sid}")],
        [("🗑 حذف سرور", f"srv:askdelete:{pidx}:{sid}")],
        [("🔄 تازه‌سازی", f"srv:refresh:{pidx}:{sid}"), ("⬅️ پروژه", f"project:{pidx}")],
    ])


def network_keyboard(pidx, server):
    sid = server.id
    action = "🔁 تعویض IPv4" if server_ipv4(server) else "➕ افزودن IPv4"
    rows = [[(action, f"srv:swappip:{pidx}:{sid}")],
            [("📦 IPv4های پروژه", f"pips:{pidx}"), ("🌐 Floating IP", f"srv:fips:{pidx}:{sid}")]]
    if server_ipv4(server):
        rows.append([("🗑 حذف Primary IPv4", f"srv:askpip:{pidx}:{sid}")])
    rows.append([("⬅️ سرور", f"srv:open:{pidx}:{sid}")])
    return keyboard(rows)


def floating_text(fip, project_name: str) -> str:
    server = getattr(fip, "server", None)
    server_name = getattr(server, "name", None) or "آزاد / متصل نیست"
    home = getattr(getattr(fip, "home_location", None), "name", "نامشخص")
    name = getattr(fip, "name", None) or getattr(fip, "description", None) or f"Floating IP #{fip.id}"
    return (
        f"🌐 <b>{escape(str(name))}</b>\n"
        f"📁 پروژه: <b>{escape(project_name)}</b>\n\n"
        f"IP: <code>{escape(str(fip.ip))}</code>\n"
        f"نوع: <code>{escape(str(fip.type))}</code>\n"
        f"Home Location: <code>{escape(str(home))}</code>\n"
        f"سرور: <b>{escape(str(server_name))}</b>"
    )


def floating_commands(fip) -> tuple[str, str]:
    if getattr(fip, "type", "ipv4") == "ipv6":
        prefix = str(fip.ip)
        if "/" not in prefix:
            prefix += "/64"
        return (
            f"sudo ip -6 addr add {prefix} dev eth0",
            f"sudo ip -6 addr del {prefix} dev eth0",
        )
    ip = str(fip.ip).split("/")[0]
    return (
        f"sudo ip addr add {ip}/32 dev eth0",
        f"sudo ip addr del {ip}/32 dev eth0",
    )


def floating_keyboard(pidx: int, fip) -> InlineKeyboardMarkup:
    fid = fip.id
    rows = []
    if getattr(fip, "server", None):
        rows.append(
            [
                InlineKeyboardButton("🔁 انتقال", callback_data=f"fip:choose:{pidx}:{fid}"),
                InlineKeyboardButton("➖ جدا کردن", callback_data=f"fip:unassign:{pidx}:{fid}"),
            ]
        )
    else:
        rows.append([InlineKeyboardButton("➕ اتصال به سرور", callback_data=f"fip:choose:{pidx}:{fid}")])
    rows.extend(
        [
            [InlineKeyboardButton("📋 دستور تنظیم IP", callback_data=f"fip:cmd:{pidx}:{fid}")],
            [InlineKeyboardButton("🗑 حذف Floating IP", callback_data=f"fip:askdel:{pidx}:{fid}")],
            [InlineKeyboardButton("⬅️ برگشت به Floating IPها", callback_data=f"fips:{pidx}")],
        ]
    )
    return InlineKeyboardMarkup(rows)


async def safe_edit(query, text: str, reply_markup=None, parse_mode=ParseMode.HTML) -> None:
    try:
        await query.edit_message_text(
            clip(text),
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise


async def render_message(message, text: str, reply_markup=None) -> None:
    await message.reply_text(
        clip(text),
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup,
        disable_web_page_preview=True,
    )


async def deny(update: Update) -> None:
    if update.callback_query:
        await update.callback_query.answer()


async def show_projects(query) -> None:
    await safe_edit(query, await compact_overview_text(), projects_keyboard())


async def fetch_project_data(pidx: int):
    project = get_project(pidx)
    if not project:
        raise ValueError("پروژه پیدا نشد")
    client = project["client"]
    servers, fips = await asyncio.gather(
        asyncio.to_thread(client.servers.get_all),
        asyncio.to_thread(client.floating_ips.get_all),
    )
    return project, servers, fips



def is_cost_optimized_server_type(server_type) -> bool:
    """Match Hetzner's cost-optimized families without relying on a single category string."""
    name = str(getattr(server_type, "name", "") or "").lower()
    category = str(getattr(server_type, "category", "") or "").lower().replace("_", "-")
    if "cost" in category and ("optim" in category or "optimized" in category):
        return True
    # Current Cost-Optimized families are CX (x86) and CAX (Arm64).
    return bool(re.match(r"^(cx|cax)\d+$", name))


def server_type_location_entry(server_type, location_name: str):
    for entry in getattr(server_type, "locations", None) or []:
        loc = getattr(entry, "location", None)
        if getattr(loc, "name", None) == location_name:
            return entry
    return None


def available_server_types_in_location(server_types: list, location_name: str) -> list:
    available = []
    for st in server_types:
        entry = server_type_location_entry(st, location_name)
        if not entry or getattr(entry, "available", None) is not True:
            continue
        if getattr(entry, "deprecation", None) is not None:
            continue
        available.append(st)
    return sorted(
        available,
        key=lambda st: (
            0 if is_cost_optimized_server_type(st) else 1,
            getattr(st, "memory", 0) or 0,
            getattr(st, "cores", 0) or 0,
            str(getattr(st, "name", "")),
        ),
    )


def cost_optimized_types_in_location(server_types: list, location_name: str) -> list:
    """Return orderable Cost-Optimized types, including temporarily unavailable ones."""
    plans = []
    for st in server_types:
        if not is_cost_optimized_server_type(st):
            continue
        entry = server_type_location_entry(st, location_name)
        if not entry or getattr(entry, "deprecation", None) is not None:
            continue
        plans.append(st)
    return sorted(
        plans,
        key=lambda st: (
            getattr(st, "memory", 0) or 0,
            getattr(st, "cores", 0) or 0,
            str(getattr(st, "name", "")),
        ),
    )


_COST_MONITOR_LOCK = asyncio.Lock()
_COST_MENU_CACHE: tuple[float, dict[str, list], dict] | None = None


def cost_plan_locations(plan) -> dict[str, bool | None]:
    """Treat unknown stock separately from a confirmed lack of capacity."""
    now = datetime.now(timezone.utc)
    locations = {}
    for entry in getattr(plan, "locations", None) or []:
        location = getattr(getattr(entry, "location", None), "name", None)
        if not location:
            continue
        cutoff = getattr(getattr(entry, "deprecation", None), "unavailable_after", None)
        if cutoff and cutoff <= now:
            continue
        locations[location] = getattr(entry, "available", None)
    return locations


async def fetch_cost_optimized_types() -> tuple[dict, list]:
    last_exc = None
    for project in PROJECTS:
        try:
            types = await asyncio.to_thread(project["client"].server_types.get_all)
            plans = [st for st in types if is_cost_optimized_server_type(st) and st.name]
            plans.sort(key=lambda st: (st.name.lower().startswith("cax"), st.memory or 0, st.cores or 0, st.name))
            return project, plans
        except Exception as exc:
            last_exc = exc
            log.exception("Cost-Optimized catalog check failed for project %s", project["name"])
    raise RuntimeError("هیچ پروژه‌ای برای دریافت فهرست پلن‌ها پاسخ نداد.") from last_exc


def cost_plans_by_location(plans: list) -> dict[str, list]:
    by_location: dict[str, list] = {}
    for plan in plans:
        for location, stock in cost_plan_locations(plan).items():
            by_location.setdefault(location, []).append((plan, stock))
    return by_location


def migrate_cost_alerts(state: dict, catalog: dict[str, list]) -> bool:
    """Keep previous plan-wide selections active in every supported location."""
    if "tracked_plans" not in state or not catalog:
        return False
    old_plans = set(state.pop("tracked_plans"))
    tracked = set(state.get("tracked_pairs", []))
    tracked.update(
        f"{location}|{plan.name}"
        for location, plans in catalog.items()
        for plan, _ in plans
        if plan.name in old_plans
    )
    state["tracked_pairs"] = sorted(tracked)
    return True


async def cost_menu_data(refresh: bool = False) -> tuple[dict[str, list], dict, str]:
    global _COST_MENU_CACHE
    notice = ""
    if refresh or _COST_MENU_CACHE is None or monotonic_time.monotonic() - _COST_MENU_CACHE[0] > 60:
        try:
            project, plans = await fetch_cost_optimized_types()
            pricing = await asyncio.to_thread(_fetch_project_pricing, project) or {}
            _COST_MENU_CACHE = (monotonic_time.monotonic(), cost_plans_by_location(plans), pricing)
        except RuntimeError as exc:
            notice = str(exc)
    if _COST_MENU_CACHE is None:
        return {}, {}, notice
    checked, catalog, pricing = _COST_MENU_CACHE
    if notice or monotonic_time.monotonic() - checked > 60:
        notice = "موجودیِ آخرین بررسی نمایش داده شده است. برای اطلاعات تازه، «بررسی دوباره» را بزنید."
    return catalog, pricing, notice


async def show_cost_optimized(query, location: str | None = None, *, refresh: bool = False) -> None:
    catalog, pricing, notice = await cost_menu_data(refresh)
    async with _COST_MONITOR_LOCK:
        state = read_availability_state()
        if migrate_cost_alerts(state, catalog):
            write_availability_state(state)

    enabled = state.get("enabled", True)
    selected: dict[str, set[str]] = {}
    for pair in state.get("tracked_pairs", []):
        loc, _, name = pair.partition("|")
        selected.setdefault(loc, set()).add(name)

    status = "🟢 روشن" if enabled else "⏸ متوقف"
    lines = [
        "💸 <b>موجودی Cost-Optimized</b>",
        f"🔔 اعلان‌ها {status} · بررسی هر {CHEAP_CHECK_HOURS:g} ساعت",
    ]
    if notice:
        lines.append(f"⚠️ {escape(notice)}")
    rows = []

    if location is None:
        lines.append("لوکیشن موردنظر را برای انتخاب اعلان پلن‌ها باز کنید.")
        for loc in sorted(catalog.keys() | selected.keys()):
            plans = catalog.get(loc, [])
            available = sum(stock is True for _, stock in plans)
            count = len(selected.get(loc, ()))
            stock_label = f"{available}/{len(plans)} موجود" if plans else "وضعیت نامشخص"
            rows.append([InlineKeyboardButton(
                f"📍 {loc.upper()} · {stock_label} · 🔔 {count}",
                callback_data=f"cheap:loc:{loc}",
            )])
        if not rows and not notice:
            lines.append("هتزنر لوکیشنی برای این پلن‌ها گزارش نکرد.")
        auto_label = "🤖 سفارش فعال ساخت خودکار" if auto_create_active() else "🤖 ساخت خودکار هنگام موجود شدن"
        rows.extend([
            [
                InlineKeyboardButton("🔄 بررسی دوباره", callback_data="cheap:refresh"),
                InlineKeyboardButton(
                    "⏸ توقف اعلان‌ها" if enabled else "▶️ ادامه اعلان‌ها",
                    callback_data=f"cheap:monitor:{int(not enabled)}",
                ),
            ],
            [InlineKeyboardButton(auto_label, callback_data="cheap:auto")],
            [InlineKeyboardButton("📁 انتخاب پروژه برای ساخت", callback_data="projects")],
            [InlineKeyboardButton("⬅️ منوی اصلی", callback_data="main")],
        ])
        await safe_edit(query, "\n".join(lines), InlineKeyboardMarkup(rows))
        return

    lines.extend([
        f"📍 <b>{escape(location.upper())}</b>",
        "برای تغییر اعلان هر پلن، دکمهٔ آن را لمس کنید.",
        "قیمت ماهانهٔ همین لوکیشن بدون IPv4 است.",
    ])
    currency = str(pricing.get("currency") or "EUR").upper()
    loc_key = _normalized_location(location)
    plans = catalog.get(location, [])
    active_plans = selected.get(location, set())
    for plan, stock in plans:
        active = plan.name in active_plans
        entry = _pricing_server_entry(pricing, plan) or {}
        monthly = server_type_monthly_prices(entry.get("prices") or []).get(loc_key)
        if monthly is None:
            monthly = server_type_monthly_prices(getattr(plan, "prices", None) or []).get(loc_key)
        price = f"{monthly:.2f} {currency}/mo" if monthly is not None else "قیمت نامشخص"
        rows.append([InlineKeyboardButton(
            f"{'🟢' if active else '⚪'} {plan.name.upper()} · {plan.cores or '—'} vCPU · {plan.memory or 0:g} GB · {price}",
            callback_data=f"cheap:pair:{int(not active)}:{location}:{plan.name}",
            api_kwargs={"style": "success"} if active else None,
        )])
        stock_label = {True: "موجود", False: "ناموجود", None: "نامشخص"}.get(stock, "نامشخص")
        lines.append(f"<code>{escape(plan.name.upper())}</code> · {stock_label}")
    if not plans:
        lines.append("اطلاعات پلن‌های این لوکیشن در دسترس نیست.")
    for name in sorted(active_plans - {plan.name for plan, _ in plans}):
        rows.append([InlineKeyboardButton(
            f"🟢 {name.upper()} · حذف از اعلان‌ها",
            callback_data=f"cheap:pair:0:{location}:{name}",
            api_kwargs={"style": "success"},
        )])
    rows.append([
        InlineKeyboardButton("🔄 بررسی دوباره", callback_data=f"cheap:refresh:{location}"),
        InlineKeyboardButton("⬅️ لوکیشن‌ها", callback_data="cheap:locations"),
    ])
    await safe_edit(query, "\n".join(lines), InlineKeyboardMarkup(rows))


def auto_create_active(state: dict | None = None) -> bool:
    state = state if isinstance(state, dict) else read_auto_create_state()
    return bool(
        isinstance(state.get("request"), dict)
        and not state.get("created")
        and state.get("status", "pending") not in {"cancelled", "created"}
    )


def auto_create_status_text(state: dict) -> str:
    request = state.get("request") if isinstance(state, dict) else None
    if not isinstance(request, dict):
        return "سفارش فعالی ثبت نشده است."
    status = state.get("status", "pending")
    status_fa = {
        "pending": "🟡 منتظر موجودی",
        "creating": "🔵 در حال ساخت",
        "created": "🟢 ساخته‌شده",
        "cancelled": "⚪ لغوشده",
    }.get(status, f"🟡 {escape(str(status))}")
    try:
        project_index = int(request.get("project", -1))
    except (TypeError, ValueError):
        project_index = -1
    project = get_project(project_index)
    project_name = project["name"] if project else f"#{request.get('project', '?')}"
    lines = [
        f"وضعیت: <b>{status_fa}</b>",
        f"پروژه: <b>{escape(str(project_name))}</b>",
        f"نام: <code>{escape(str(request.get('name', '—')))}</code>",
        f"پلن: <code>{escape(str(request.get('server_type', '—')))}</code>",
        f"Location: <code>{escape(str(request.get('location', '—')))}</code>",
        f"IPv6: {'✅' if request.get('ipv6', True) else '❌'}",
        "ورود: " + (
            f"🔑 SSH Key — <code>{escape(str(request.get('ssh_key_name', '—')))}</code>"
            if request.get("auth_mode") == "ssh"
            else "🔐 رمز root خودکار"
        ),
    ]
    if state.get("last_checked_at"):
        lines.append(f"آخرین بررسی: <code>{escape(str(state['last_checked_at']))}</code>")
    if state.get("attempts"):
        lines.append(f"تلاش ساخت: <b>{int(state['attempts'])}</b>")
    if state.get("last_error"):
        lines.append(f"آخرین خطا: <code>{escape(str(state['last_error'])[:220])}</code>")
    return "\n".join(lines)


async def show_auto_create(query, notice: str | None = None) -> None:
    state = read_auto_create_state()
    text = (
        "🤖 <b>ساخت خودکار Cost-Optimized</b>\n\n"
        "این قابلیت مستقل از مانیتور موجودی است. ربات فقط پلن و Location انتخاب‌شده را "
        f"هر <b>{AUTO_CREATE_CHECK_MINUTES:g} دقیقه</b> بررسی می‌کند و پس از موجود شدن، یک بار می‌سازد.\n\n"
        + auto_create_status_text(state)
    )
    if notice:
        text = f"{escape(notice)}\n\n{text}"
    rows = []
    if auto_create_active(state):
        rows.append([InlineKeyboardButton("🛑 لغو سفارش فعال", callback_data="auto:cancel")])
        rows.append([InlineKeyboardButton("🔄 بروزرسانی وضعیت", callback_data="auto:show")])
    else:
        rows.extend(
            [InlineKeyboardButton(f"📁 {project['name']}", callback_data=f"auto:project:{i}")]
            for i, project in enumerate(PROJECTS)
        )
    rows.append([InlineKeyboardButton("⬅️ برگشت", callback_data="cheap:show")])
    await safe_edit(query, text, InlineKeyboardMarkup(rows))


async def show_auto_locations(query, context: ContextTypes.DEFAULT_TYPE, pidx: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    locations = await asyncio.to_thread(project["client"].locations.get_all)
    context.user_data["auto_create_pending"] = {"project": pidx}
    rows = [
        [InlineKeyboardButton(f"📍 {loc.name} — {loc.city}", callback_data=f"auto:loc:{pidx}:{loc.id}")]
        for loc in locations
    ]
    rows.append([InlineKeyboardButton("⬅️ برگشت", callback_data="auto:show")])
    await safe_edit(
        query,
        f"🤖 <b>ساخت خودکار — {escape(project['name'])}</b>\n\nLocation موردنظر را انتخاب کنید:",
        InlineKeyboardMarkup(rows),
    )


async def show_auto_plans(query, context: ContextTypes.DEFAULT_TYPE, pidx: int, location_id: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    location, types = await asyncio.gather(
        asyncio.to_thread(project["client"].locations.get_by_id, location_id),
        asyncio.to_thread(project["client"].server_types.get_all),
    )
    if not location:
        await query.answer("Location پیدا نشد.", show_alert=True)
        return
    plans = cost_optimized_types_in_location(types, location.name)
    pending = context.user_data.get("auto_create_pending", {})
    pending.update({"project": pidx, "location_id": location.id, "location": location.name})
    context.user_data["auto_create_pending"] = pending
    rows = []
    for st in plans:
        entry = server_type_location_entry(st, location.name)
        marker = "🟢" if getattr(entry, "available", False) else "⏳"
        rows.append([
            InlineKeyboardButton(
                f"{marker} {st.name} | {st.cores}C/{st.memory:g}G",
                callback_data=f"auto:plan:{pidx}:{st.id}",
            )
        ])
    rows.append([InlineKeyboardButton("⬅️ Locationها", callback_data=f"auto:project:{pidx}")])
    text = (
        f"📍 <b>{escape(location.name)}</b>\n\n"
        "پلن Cost-Optimized را انتخاب کنید.\n"
        "🟢 اکنون موجود است   |   ⏳ منتظر موجودی"
    )
    if not plans:
        text += "\n\n❌ هیچ پلن Cost-Optimized سازگاری برای این Location گزارش نشد."
    await safe_edit(query, text, InlineKeyboardMarkup(rows))


async def show_auto_auth(query, context: ContextTypes.DEFAULT_TYPE, pidx: int) -> None:
    pending = context.user_data.get("auto_create_pending", {})
    if int(pending.get("project", -1)) != pidx or not pending.get("name"):
        await query.answer("فرآیند ثبت سفارش منقضی شده؛ دوباره شروع کنید.", show_alert=True)
        return
    await safe_edit(
        query,
        "🤖 <b>ساخت خودکار</b>\n\n"
        f"نام: <code>{escape(pending['name'])}</code>\n"
        f"پلن: <code>{escape(str(pending.get('server_type', '—')))}</code>\n"
        f"IPv6: {'✅ فعال' if pending.get('ipv6', True) else '❌ غیرفعال'}\n\n"
        "روش ورود اولیه را انتخاب کنید:",
        InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔑 SSH Key", callback_data=f"auto:authkey:{pidx}"),
                InlineKeyboardButton("🔐 رمز root", callback_data=f"auto:authpass:{pidx}"),
            ],
            [InlineKeyboardButton("⬅️ تنظیم IPv6", callback_data=f"auto:ip:{pidx}")],
            [InlineKeyboardButton("❌ انصراف", callback_data="auto:show")],
        ]),
    )


async def show_auto_ssh_keys(query, context: ContextTypes.DEFAULT_TYPE, pidx: int) -> None:
    project = get_project(pidx)
    pending = context.user_data.get("auto_create_pending", {})
    if not project or int(pending.get("project", -1)) != pidx:
        await query.answer("فرآیند ثبت سفارش منقضی شده؛ دوباره شروع کنید.", show_alert=True)
        return
    keys = await asyncio.to_thread(project["client"].ssh_keys.get_all)
    rows = [
        [InlineKeyboardButton(f"🔑 {str(getattr(key, 'name', '') or key.id)[:40]}", callback_data=f"auto:key:{pidx}:{key.id}")]
        for key in keys
    ]
    if not keys:
        rows.append([InlineKeyboardButton("🔐 استفاده از رمز root", callback_data=f"auto:authpass:{pidx}")])
    rows.append([InlineKeyboardButton("⬅️ روش ورود", callback_data=f"auto:auth:{pidx}")])
    await safe_edit(query, "🔑 <b>SSH Key را انتخاب کنید:</b>", InlineKeyboardMarkup(rows))


async def show_auto_confirmation(query, context: ContextTypes.DEFAULT_TYPE, pidx: int) -> None:
    project = get_project(pidx)
    pending = context.user_data.get("auto_create_pending", {})
    if not project or int(pending.get("project", -1)) != pidx:
        await query.answer("فرآیند ثبت سفارش منقضی شده؛ دوباره شروع کنید.", show_alert=True)
        return
    auth = (
        f"🔑 SSH Key — <code>{escape(str(pending.get('ssh_key_name', '—')))}</code>"
        if pending.get("auth_mode") == "ssh"
        else "🔐 رمز root خودکار"
    )
    text = (
        "🤖 <b>تأیید سفارش ساخت خودکار</b>\n\n"
        f"پروژه: <b>{escape(project['name'])}</b>\n"
        f"نام: <code>{escape(str(pending.get('name', '—')))}</code>\n"
        f"پلن: <code>{escape(str(pending.get('server_type', '—')))}</code>\n"
        f"Location: <code>{escape(str(pending.get('location', '—')))}</code>\n"
        "IPv4: ✅ فعال\n"
        f"IPv6: {'✅ فعال' if pending.get('ipv6', True) else '❌ غیرفعال'}\n"
        f"ورود: {auth}\n\n"
        "پس از ثبت، سفارش مستقل از مانیتور موجودی بررسی می‌شود."
    )
    await safe_edit(
        query,
        text,
        InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ ثبت سفارش", callback_data=f"auto:save:{pidx}")],
            [InlineKeyboardButton("⬅️ روش ورود", callback_data=f"auto:auth:{pidx}")],
            [InlineKeyboardButton("❌ انصراف", callback_data="auto:show")],
        ]),
    )


def valid_server_name(name: str) -> bool:
    if not 1 <= len(name) <= 63:
        return False
    return bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name))


def latest_ubuntu_image(images: list):
    """Return Ubuntu 24.04 LTS as the default image for new servers."""
    for image in images:
        name = str(getattr(image, "name", "") or "")
        if name != "ubuntu-24.04":
            continue
        if getattr(image, "status", "available") not in (None, "available"):
            continue
        return image
    return None


def server_create_summary(project: dict, pending: dict, location, server_type, image, ipv6: bool) -> str:
    cost_tag = "💸 Cost-Optimized" if is_cost_optimized_server_type(server_type) else "☁️ Cloud"
    if pending.get("auth_mode") == "ssh":
        auth_text = f"🔑 SSH Key — <code>{escape(str(pending.get('ssh_key_name') or 'Selected key'))}</code>"
    else:
        auth_text = "🔐 رمز root خودکار Hetzner"
    return (
        f"➕ <b>تأیید ساخت سرور — {escape(project['name'])}</b>\n\n"
        f"نام: <code>{escape(pending['name'])}</code>\n"
        f"Location: <code>{escape(location.name)}</code> — {escape(str(getattr(location, 'city', '') or ''))}\n"
        f"پلن: <code>{escape(server_type.name)}</code> — {server_type.cores} vCPU / {server_type.memory:g} GB RAM / {server_type.disk} GB\n"
        f"نوع: {cost_tag}\n"
        f"معماری: <code>{escape(str(server_type.architecture))}</code>\n"
        f"سیستم‌عامل: <code>{escape(image.name)}</code>\n"
        f"IPv4: ✅ فعال\n"
        f"IPv6: {'✅ فعال' if ipv6 else '❌ غیرفعال'}\n"
        f"ورود: {auth_text}\n\n"
        "با تأیید، سرور ساخته و روشن می‌شود."
    )


async def show_create_auth_method(query, context: ContextTypes.DEFAULT_TYPE, pidx: int) -> None:
    pending = context.user_data.get("server_create", {})
    if int(pending.get("project", -1)) != pidx or not pending.get("server_type_id"):
        await query.answer("فرآیند ساخت منقضی شده؛ دوباره شروع کنید.", show_alert=True)
        return
    await safe_edit(
        query,
        "➕ <b>ساخت سرور</b>\n\n"
        f"نام: <code>{escape(pending['name'])}</code>\n"
        f"IPv6: {'✅ فعال' if pending.get('ipv6') else '❌ غیرفعال'}\n\n"
        "روش ورود اولیه به سرور را انتخاب کنید:",
        InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔑 SSH Key", callback_data=f"newsv:authkey:{pidx}"),
                    InlineKeyboardButton("🔐 رمز root", callback_data=f"newsv:authpass:{pidx}"),
                ],
                [InlineKeyboardButton("⬅️ تغییر IPv6", callback_data=f"newsv:plan:{pidx}:{pending['server_type_id']}")],
                [InlineKeyboardButton("❌ انصراف", callback_data=f"project:{pidx}")],
            ]
        ),
    )


async def show_create_ssh_keys(query, context: ContextTypes.DEFAULT_TYPE, pidx: int) -> None:
    project = get_project(pidx)
    pending = context.user_data.get("server_create", {})
    if not project or int(pending.get("project", -1)) != pidx:
        await query.answer("فرآیند ساخت منقضی شده؛ دوباره شروع کنید.", show_alert=True)
        return
    keys = await asyncio.to_thread(project["client"].ssh_keys.get_all)
    if not keys:
        await safe_edit(
            query,
            "🔑 <b>SSH Key</b>\n\n"
            "در این پروژه هیچ SSH Key ثبت نشده است.\n"
            "می‌توانید سرور را با رمز root بسازید.",
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔐 ساخت با رمز root", callback_data=f"newsv:authpass:{pidx}")],
                    [InlineKeyboardButton("⬅️ برگشت", callback_data=f"newsv:auth:{pidx}")],
                ]
            ),
        )
        return
    rows = []
    pair = []
    for key in keys:
        name = str(getattr(key, "name", "") or f"Key {key.id}")
        pair.append(InlineKeyboardButton(f"🔑 {name[:28]}", callback_data=f"newsv:key:{pidx}:{key.id}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton("⬅️ روش ورود", callback_data=f"newsv:auth:{pidx}")])
    await safe_edit(
        query,
        f"🔑 <b>SSH Key — {escape(project['name'])}</b>\n\nکلید موردنظر را انتخاب کنید:",
        InlineKeyboardMarkup(rows),
    )


async def show_create_confirmation(query, context: ContextTypes.DEFAULT_TYPE, pidx: int) -> None:
    project = get_project(pidx)
    pending = context.user_data.get("server_create", {})
    if not project or int(pending.get("project", -1)) != pidx:
        await query.answer("فرآیند ساخت منقضی شده؛ دوباره شروع کنید.", show_alert=True)
        return
    client = project["client"]
    st = await asyncio.to_thread(client.server_types.get_by_id, int(pending["server_type_id"]))
    location = await asyncio.to_thread(client.locations.get_by_id, int(pending["location_id"]))
    if not st or not location:
        await query.answer("پلن یا Location پیدا نشد.", show_alert=True)
        return
    images = await asyncio.to_thread(
        client.images.get_all,
        type=["system"],
        architecture=[st.architecture],
        include_deprecated=False,
    )
    image = latest_ubuntu_image(images)
    if not image:
        await query.answer("Ubuntu 24.04 LTS سازگار با این معماری پیدا نشد.", show_alert=True)
        return
    pending["image_id"] = image.id
    context.user_data["server_create"] = pending
    await safe_edit(
        query,
        server_create_summary(project, pending, location, st, image, bool(pending.get("ipv6", True))),
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ ساخت سرور", callback_data=f"newsv:create:{pidx}")],
                [InlineKeyboardButton("⬅️ تغییر روش ورود", callback_data=f"newsv:auth:{pidx}")],
                [InlineKeyboardButton("❌ انصراف", callback_data=f"project:{pidx}")],
            ]
        ),
    )


async def show_create_locations(query, context: ContextTypes.DEFAULT_TYPE, pidx: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    locations = await asyncio.to_thread(project["client"].locations.get_all)
    pending = context.user_data.get("server_create", {})
    if not pending.get("name"):
        await query.answer("فرآیند ساخت منقضی شده؛ دوباره شروع کنید.", show_alert=True)
        return
    rows = [
        [InlineKeyboardButton(f"📍 {loc.name} — {loc.city}", callback_data=f"newsv:loc:{pidx}:{loc.id}")]
        for loc in locations
    ]
    rows.append([InlineKeyboardButton("⬅️ انصراف", callback_data=f"project:{pidx}")])
    await safe_edit(
        query,
        f"➕ <b>ساخت سرور</b>\n\nنام: <code>{escape(pending['name'])}</code>\n\nLocation را انتخاب کنید:",
        InlineKeyboardMarkup(rows),
    )


async def show_create_plans(query, context: ContextTypes.DEFAULT_TYPE, pidx: int, location_id: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    client = project["client"]
    location, server_types = await asyncio.gather(
        asyncio.to_thread(client.locations.get_by_id, location_id),
        asyncio.to_thread(client.server_types.get_all),
    )
    if not location:
        await query.answer("Location پیدا نشد.", show_alert=True)
        return
    plans = available_server_types_in_location(server_types, location.name)
    pending = context.user_data.get("server_create", {})
    pending.update({"project": pidx, "location_id": location_id, "location_name": location.name})
    context.user_data["server_create"] = pending
    if not plans:
        await safe_edit(
            query,
            f"📍 <b>{escape(location.name)}</b>\n\n❌ در حال حاضر پلن قابل سفارشی برای این Location گزارش نشده است.",
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔄 دوباره بررسی کن", callback_data=f"newsv:loc:{pidx}:{location_id}")],
                    [InlineKeyboardButton("⬅️ Locationها", callback_data=f"newsv:locations:{pidx}")],
                ]
            ),
        )
        return
    rows = []
    buttons = []
    for st in plans:
        marker = "💸" if is_cost_optimized_server_type(st) else "☁️"
        buttons.append(
            InlineKeyboardButton(
                f"{marker} {st.name} | {st.cores}C/{st.memory:g}G",
                callback_data=f"newsv:plan:{pidx}:{st.id}",
            )
        )
    for i in range(0, len(buttons), 2):
        rows.append(buttons[i:i+2])
    rows.append([InlineKeyboardButton("⬅️ Locationها", callback_data=f"newsv:locations:{pidx}")])
    await safe_edit(
        query,
        f"📍 <b>{escape(location.name)}</b>\n\nپلن را انتخاب کنید. فقط پلن‌هایی که Hetzner همین حالا Available گزارش می‌کند نمایش داده شده‌اند:\n\n💸 = Cost-Optimized",
        InlineKeyboardMarkup(rows),
    )

def project_dashboard_text(project: dict, servers: list, fips: list) -> str:
    lines = [
        f"📁 <b>{escape(project['name'])}</b>",
        f"🖥 سرورها: <b>{len(servers)}</b>   |   🌐 Floating IP: <b>{len(fips)}</b>",
        "",
        "<b>سرورها:</b>",
    ]
    if not servers:
        lines.append("— هیچ سروری در این پروژه نیست.")
    else:
        for idx, server in enumerate(servers, 1):
            status = getattr(server, "status", "unknown")
            st = getattr(getattr(server, "server_type", None), "name", "?")
            ip = server_ipv4(server) or "بدون IPv4"
            used = traffic_tb(server)
            lines.append(
                f"{idx}. {status_icon(status)} <b>{escape(server.name)}</b> — "
                f"<code>{escape(str(st))}</code> — <code>{escape(str(ip))}</code> — {used:.2f} TB"
            )
    lines.extend(["", "از دکمه‌های زیر سرور یا بخش موردنظر را انتخاب کنید."])
    return "\n".join(lines)


def project_dashboard_keyboard(pidx: int, servers: list) -> InlineKeyboardMarkup:
    rows = []
    # Two compact server buttons per row to reduce vertical clutter.
    buttons = [InlineKeyboardButton(f"🖥 {s.name}", callback_data=f"srv:open:{pidx}:{s.id}") for s in servers]
    for i in range(0, len(buttons), 2):
        rows.append(buttons[i : i + 2])
    rows.extend(
        [
            [InlineKeyboardButton("➕ ساخت سرور", callback_data=f"newsv:start:{pidx}")],
            [
                InlineKeyboardButton("📦 Primary IPv4", callback_data=f"pips:{pidx}"),
                InlineKeyboardButton("🌐 Floating IP", callback_data=f"fips:{pidx}"),
            ],
            [InlineKeyboardButton("📊 ترافیک", callback_data=f"traffic:{pidx}"),
             InlineKeyboardButton("💰 هزینه پروژه", callback_data=f"cost:project:{pidx}")],
            [InlineKeyboardButton("🔄 تازه‌سازی", callback_data=f"project:{pidx}"),
             InlineKeyboardButton("⬅️ پروژه‌ها", callback_data="projects")],
        ]
    )
    return InlineKeyboardMarkup(rows)


async def show_project(query, pidx: int) -> None:
    project, servers, fips = await fetch_project_data(pidx)
    await safe_edit(query, project_dashboard_text(project, servers, fips), project_dashboard_keyboard(pidx, servers))


def floating_list_text(project: dict, fips: list) -> str:
    lines = [
        f"🌐 <b>Floating IP — {escape(project['name'])}</b>",
        f"تعداد: <b>{len(fips)}</b>",
        "",
    ]
    if not fips:
        lines.append("هیچ Floating IP در این پروژه وجود ندارد.")
    else:
        for idx, fip in enumerate(fips, 1):
            name = getattr(fip, "name", None) or f"IP #{fip.id}"
            server = getattr(getattr(fip, "server", None), "name", None) or "آزاد"
            lines.append(
                f"{idx}. <b>{escape(str(name))}</b> — <code>{escape(str(fip.ip))}</code> — {escape(str(server))}"
            )
    lines.append("\nبرای مدیریت، IP را از دکمه‌های زیر انتخاب کنید.")
    return "\n".join(lines)


def floating_list_keyboard(pidx: int, fips: list) -> InlineKeyboardMarkup:
    rows = []
    for fip in fips:
        name = getattr(fip, "name", None) or str(fip.ip)
        rows.append([InlineKeyboardButton(f"🌐 {name}", callback_data=f"fip:open:{pidx}:{fip.id}")])
    rows.extend(
        [
            [InlineKeyboardButton("➕ ساخت Floating IP", callback_data=f"fip:new:{pidx}")],
            [InlineKeyboardButton("🔄 بروزرسانی", callback_data=f"fips:{pidx}")],
            [InlineKeyboardButton("⬅️ برگشت به پروژه", callback_data=f"project:{pidx}")],
        ]
    )
    return InlineKeyboardMarkup(rows)


async def show_floating_list(query, pidx: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    fips = await asyncio.to_thread(project["client"].floating_ips.get_all)
    await safe_edit(query, floating_list_text(project, fips), floating_list_keyboard(pidx, fips))


async def show_server(query, pidx: int, sid: int, notice: str | None = None) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    server, server_types, pricing = await asyncio.gather(
        asyncio.to_thread(project["client"].servers.get_by_id, sid),
        asyncio.to_thread(project["client"].server_types.get_all),
        asyncio.to_thread(_fetch_project_pricing, project),
    )
    if not server:
        await query.answer("سرور پیدا نشد.", show_alert=True)
        return
    text = server_text(server, project["name"], server_types, project, pricing)
    if notice:
        text += f"\n\n{notice}"
    await safe_edit(query, text, server_keyboard(pidx, server))



def primary_ip_location(primary_ip) -> str:
    location = getattr(primary_ip, "location", None) or getattr(getattr(primary_ip, "datacenter", None), "location", None)
    return getattr(location, "name", None) or "نامشخص"


def primary_ipv4_for_server(primary_ips: list, server_id: int):
    return next(
        (
            ip
            for ip in primary_ips
            if getattr(ip, "type", None) == "ipv4"
            and getattr(ip, "assignee_id", None) == server_id
        ),
        None,
    )


def primary_ip_name(primary_ip) -> str:
    return getattr(primary_ip, "name", None) or f"Primary IP #{primary_ip.id}"


def primary_ip_list_text(project: dict, primary_ips: list, servers: list) -> str:
    ipv4s = [ip for ip in primary_ips if getattr(ip, "type", None) == "ipv4"]
    server_names = {s.id: s.name for s in servers}
    free_count = sum(1 for ip in ipv4s if getattr(ip, "assignee_id", None) is None)
    lines = [
        f"📦 <b>Primary IPv4 — {escape(project['name'])}</b>",
        f"تعداد: <b>{len(ipv4s)}</b>   |   آزاد: <b>{free_count}</b>",
        "",
    ]
    if not ipv4s:
        lines.append("هیچ Primary IPv4 در این پروژه وجود ندارد.")
    else:
        for idx, ip in enumerate(ipv4s, 1):
            assignee_id = getattr(ip, "assignee_id", None)
            if assignee_id is None:
                state = "🟢 آزاد"
            else:
                state = f"🖥 {escape(server_names.get(assignee_id, f'Server #{assignee_id}'))}"
            lines.append(
                f"{idx}. <code>{escape(str(ip.ip))}</code> — {state} — "
                f"<code>{escape(primary_ip_location(ip))}</code>"
            )
    lines.extend(
        [
            "",
            "IPهایی که بعد از تعویض از سرور جدا می‌شوند، اینجا به حالت «آزاد» باقی می‌مانند و می‌توانید حذفشان کنید.",
        ]
    )
    return "\n".join(lines)


def primary_ip_list_keyboard(pidx: int, primary_ips: list) -> InlineKeyboardMarkup:
    ipv4s = [ip for ip in primary_ips if getattr(ip, "type", None) == "ipv4"]
    rows = []
    for ip in ipv4s[:60]:
        marker = "🟢" if getattr(ip, "assignee_id", None) is None else "🔗"
        rows.append(
            [InlineKeyboardButton(f"{marker} {ip.ip}", callback_data=f"pip:open:{pidx}:{ip.id}")]
        )
    rows.extend(
        [
            [InlineKeyboardButton("🔄 بروزرسانی", callback_data=f"pips:{pidx}")],
            [InlineKeyboardButton("⬅️ برگشت به پروژه", callback_data=f"project:{pidx}")],
        ]
    )
    return InlineKeyboardMarkup(rows)


async def show_primary_ip_list(query, pidx: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    client = project["client"]
    primary_ips, servers = await asyncio.gather(
        asyncio.to_thread(client.primary_ips.get_all),
        asyncio.to_thread(client.servers.get_all),
    )
    await safe_edit(
        query,
        primary_ip_list_text(project, primary_ips, servers),
        primary_ip_list_keyboard(pidx, primary_ips),
    )


async def show_primary_ip_detail(query, pidx: int, primary_ip_id: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    client = project["client"]
    ip = await asyncio.to_thread(client.primary_ips.get_by_id, primary_ip_id)
    if not ip or getattr(ip, "type", None) != "ipv4":
        await query.answer("Primary IPv4 پیدا نشد.", show_alert=True)
        return
    assignee_id = getattr(ip, "assignee_id", None)
    server_name = "آزاد / متصل نیست"
    if assignee_id is not None:
        server = await asyncio.to_thread(client.servers.get_by_id, assignee_id)
        if server:
            server_name = server.name
    text = (
        f"📦 <b>{escape(primary_ip_name(ip))}</b>\n"
        f"📁 پروژه: <b>{escape(project['name'])}</b>\n\n"
        f"IPv4: <code>{escape(str(ip.ip))}</code>\n"
        f"Location: <code>{escape(primary_ip_location(ip))}</code>\n"
        f"وضعیت: <b>{'آزاد' if assignee_id is None else 'متصل'}</b>\n"
        f"سرور: <b>{escape(server_name)}</b>"
    )
    rows = []
    if assignee_id is None:
        rows.append(
            [InlineKeyboardButton("🗑 حذف این IPv4 آزاد", callback_data=f"pip:askdel:{pidx}:{primary_ip_id}")]
        )
    else:
        rows.append(
            [InlineKeyboardButton("🖥 مدیریت سرور", callback_data=f"srv:open:{pidx}:{assignee_id}")]
        )
    rows.extend(
        [
            [InlineKeyboardButton("🔄 بروزرسانی", callback_data=f"pip:open:{pidx}:{primary_ip_id}")],
            [InlineKeyboardButton("⬅️ Primary IPv4ها", callback_data=f"pips:{pidx}")],
        ]
    )
    await safe_edit(query, text, InlineKeyboardMarkup(rows))


async def show_primary_swap_choices(query, pidx: int, server_id: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    client = project["client"]
    server, primary_ips = await asyncio.gather(
        asyncio.to_thread(client.servers.get_by_id, server_id),
        asyncio.to_thread(client.primary_ips.get_all),
    )
    if not server:
        await query.answer("سرور پیدا نشد.", show_alert=True)
        return
    current = primary_ipv4_for_server(primary_ips, server_id)
    location_name = server_location(server)
    free_ips = [
        ip
        for ip in primary_ips
        if getattr(ip, "type", None) == "ipv4"
        and getattr(ip, "assignee_id", None) is None
        and primary_ip_location(ip) == location_name
    ]
    current_line = (
        f"<code>{escape(str(current.ip))}</code>"
        if current
        else "<b>ندارد</b>"
    )
    text = (
        f"🔁 <b>{'تعویض' if current else 'افزودن'} Primary IPv4</b>\n\n"
        f"سرور: <b>{escape(server.name)}</b>\n"
        f"IP فعلی: {current_line}\n"
        f"Location: <code>{escape(location_name)}</code>\n\n"
        "روند کاملاً خودکار است:\n"
        "1️⃣ خاموش کردن امن سرور و انتظار تا Off\n"
        "2️⃣ جدا کردن IP فعلی (اگر وجود داشته باشد)\n"
        "3️⃣ اتصال IPv4 جدید\n"
        "4️⃣ روشن کردن دوباره سرور\n\n"
        "IP قبلی حذف نمی‌شود و در بخش Primary IPv4های پروژه به‌صورت آزاد باقی می‌ماند."
    )
    rows = []
    for ip in free_ips[:35]:
        name = primary_ip_name(ip)
        rows.append(
            [
                InlineKeyboardButton(
                    f"🔁 {ip.ip} | {name}"[:60],
                    callback_data=f"pip:swap:{pidx}:{server_id}:{ip.id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                "✨ ساخت IPv4 جدید و تعویض خودکار",
                callback_data=f"pip:newswap:{pidx}:{server_id}",
            )
        ]
    )
    rows.extend(
        [
            [InlineKeyboardButton("📦 مشاهده IPv4های پروژه", callback_data=f"pips:{pidx}")],
            [InlineKeyboardButton("⬅️ برگشت به سرور", callback_data=f"srv:open:{pidx}:{server_id}")],
        ]
    )
    if free_ips:
        text += f"\n\nIPv4 آزاد سازگار: <b>{len(free_ips)}</b>"
    else:
        text += "\n\nIPv4 آزاد سازگار وجود ندارد؛ می‌توانید یک IPv4 جدید بسازید."
    await safe_edit(query, text, InlineKeyboardMarkup(rows))


async def wait_server_status(client, server_id: int, wanted: str, timeout: int = 300):
    deadline = asyncio.get_running_loop().time() + timeout
    last = None
    while asyncio.get_running_loop().time() < deadline:
        last = await asyncio.to_thread(client.servers.get_by_id, server_id)
        if last and getattr(last, "status", None) == wanted:
            return last
        await asyncio.sleep(3)
    return last


def swap_progress_text(server_name: str, old_ip: str | None, new_ip: str | None, steps: list[str]) -> str:
    return (
        "🔁 <b>تعویض خودکار Primary IPv4</b>\n\n"
        f"سرور: <b>{escape(server_name)}</b>\n"
        f"IP قبلی: <code>{escape(old_ip or 'ندارد')}</code>\n"
        f"IP جدید: <code>{escape(new_ip or 'در حال ساخت')}</code>\n\n"
        + "\n".join(steps)
        + "\n\nلطفاً تا پایان عملیات دکمه دیگری نزنید."
    )


# Each journal is written before shutdown; tokens are never written to disk.
IP_SWAP_DIR = Path(os.getenv("IP_SWAP_STATE_DIR", str(Path(__file__).resolve().parent / ".ip-swap-state")))
_IP_SWAPS_ACTIVE: set[int] = set()


def bot_host_server_id() -> int:
    """Fail closed if host identity cannot be determined (0 = explicit external host)."""
    configured = os.getenv("BOT_HOST_SERVER_ID", "").strip()
    if configured:
        value = int(configured)
        if value < 0:
            raise ValueError("BOT_HOST_SERVER_ID باید صفر یا شناسه سرور میزبان باشد")
        return value
    try:
        # Link-local metadata must never go through an HTTP proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://169.254.169.254/hetzner/v1/metadata/instance-id", timeout=3) as response:
            value = response.read(64).decode().strip()
        if value.isdigit() and int(value) > 0:
            return int(value)
    except Exception:
        log.warning("Could not identify bot host using Hetzner metadata")
    raise RuntimeError(
        "شناسه سرور میزبان ربات مشخص نشد؛ BOT_HOST_SERVER_ID را در .env تنظیم کنید. "
        "فقط اگر ربات خارج از Hetzner Cloud اجرا می‌شود، مقدار 0 بگذارید."
    )


def swap_journal_path(project, server_id):
    import hashlib
    key = hashlib.sha256(project["token"].encode()).hexdigest()[:24]
    return IP_SWAP_DIR / f"{key}-{server_id}.json"


def write_swap_journal(path, state):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    directory = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


async def swap_notice(query, text, markup=None):
    # Telegram is only a progress display; its failure must not stop the server workflow.
    try:
        await safe_edit(query, text, markup)
    except Exception:
        log.exception("Could not display Primary IPv4 swap status")


async def finish_swap_action(action, timeout=300):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        await asyncio.to_thread(action.reload)
        if action.status == "success":
            return
        if action.status == "error":
            raise RuntimeError(f"Hetzner action {action.id}: {action.error}")
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError(f"Hetzner action {action.id} is still running")
        await asyncio.sleep(2)


async def settle_swap_resource(resource):
    for action in await asyncio.to_thread(resource.get_actions, status=["running"]):
        await finish_swap_action(action)


async def require_swap_status(client, server_id, wanted, timeout=300):
    server = await wait_server_status(client, server_id, wanted, timeout)
    if not server or server.status != wanted:
        raise TimeoutError(f"سرور به وضعیت {wanted} نرسید")
    return server


async def power_on_after_swap(client, server_id):
    last_error = None
    for attempt in range(3):
        try:
            server = await asyncio.to_thread(client.servers.get_by_id, server_id)
            await settle_swap_resource(server)
            server = await asyncio.to_thread(client.servers.get_by_id, server_id)
            if server.status == "running":
                return server
            if server.status == "off":
                await finish_swap_action(await asyncio.to_thread(server.power_on))
            return await require_swap_status(client, server_id, "running", 180)
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                await asyncio.sleep(3)
    raise RuntimeError(f"روشن کردن سرور تأیید نشد: {last_error}")


async def recover_ipv4_swap(client, state):
    """Reconcile live assignments, including requests whose HTTP response was lost."""
    sid = state["server_id"]
    server = await asyncio.to_thread(client.servers.get_by_id, sid)
    if not server:
        raise RuntimeError("سرور برای بازیابی پیدا نشد")
    await settle_swap_resource(server)
    for ipid in (state.get("old_ip_id"), state.get("new_ip_id")):
        if ipid:
            resource = await asyncio.to_thread(client.primary_ips.get_by_id, ipid)
            if not resource:
                raise RuntimeError(f"Primary IP #{ipid} برای بازیابی پیدا نشد")
            await settle_swap_resource(resource)
    server = await asyncio.to_thread(client.servers.get_by_id, sid)
    if server.status == "stopping":
        server = await require_swap_status(client, sid, "off")
    if server.status == "starting":
        server = await require_swap_status(client, sid, "running")
    if server.status == "running" and state.get("shutdown_pending"):
        # An accepted ACPI request may take effect after our original timeout.
        # Do not clear its recovery record just because the VM is still running.
        server = await require_swap_status(client, sid, "off")
    ips = await asyncio.to_thread(client.primary_ips.get_all)
    current = primary_ipv4_for_server(ips, sid)
    allowed = {state.get("old_ip_id"), state.get("new_ip_id")}
    if current and current.id not in allowed:
        raise RuntimeError("IP سرور خارج از عملیات ربات تغییر کرده؛ بازیابی خودکار متوقف شد")
    if server.status == "running":
        if state.get("old_ip_id") and current is None:
            raise RuntimeError("سرور روشن است ولی IPv4 ندارد؛ بررسی دستی لازم است")
        return f"سرور روشن است؛ IPv4 فعلی: {current.ip if current else 'ندارد'}"
    if server.status != "off":
        raise RuntimeError(f"بازیابی در وضعیت {server.status} امکان‌پذیر نیست")
    # While off, prefer restoring the original IP. Never force power off for rollback.
    old_id = state.get("old_ip_id")
    if old_id:
        old = await asyncio.to_thread(client.primary_ips.get_by_id, old_id)
        if old.assignee_id not in (None, sid):
            raise RuntimeError("IP قبلی به سرور دیگری وصل شده؛ بازیابی خودکار متوقف شد")
        if current and current.id != old_id:
            await finish_swap_action(await asyncio.to_thread(current.unassign))
        old = await asyncio.to_thread(client.primary_ips.get_by_id, old_id)
        if old.assignee_id is None:
            await finish_swap_action(await asyncio.to_thread(old.assign, assignee_id=sid, assignee_type="server"))
        verified = await asyncio.to_thread(client.primary_ips.get_by_id, old_id)
        if verified.assignee_id != sid:
            raise RuntimeError("بازگشت IP قبلی تأیید نشد")
    if state["was_running"]:
        await power_on_after_swap(client, sid)
        return "IP سرور بررسی/بازیابی شد و روشن‌شدن آن تأیید شد"
    return "IP سرور بررسی/بازیابی شد؛ سرور مانند قبل از عملیات خاموش است"


async def recover_pending_ipv4_swaps(application):
    # Recovery runs before accepting new Telegram commands after a bot restart.
    for project in PROJECTS:
        prefix = swap_journal_path(project, 0).name.rsplit("-", 1)[0]
        for path in IP_SWAP_DIR.glob(f"{prefix}-*.json"):
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
                if await asyncio.to_thread(bot_host_server_id) == state["server_id"]:
                    raise RuntimeError("بازیابی خودکار روی میزبان خود ربات مجاز نیست")
                note = await recover_ipv4_swap(project["client"], state)
                path.unlink()
                text = f"بازیابی عملیات نیمه‌تمام سرور #{state['server_id']}: {note}"
            except Exception as exc:
                log.exception("Pending Primary IPv4 recovery failed: %s", path.name)
                text = f"بازیابی تعویض IP کامل نشد؛ وضعیت سرور را در Hetzner بررسی کنید: {exc}"
            try:
                await application.bot.send_message(chat_id=int(ALLOWED_USER_ID), text=text)
            except Exception:
                log.exception("Could not report pending swap recovery")


async def perform_primary_ipv4_swap(query, pidx: int, server_id: int, target_ip_id: int | None) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    if server_id in _IP_SWAPS_ACTIVE:
        await query.answer("عملیات تعویض IP این سرور در حال اجراست.", show_alert=True)
        return
    _IP_SWAPS_ACTIVE.add(server_id)
    client = project["client"]
    path = swap_journal_path(project, server_id)
    state = None
    server = new_ip = old_ip = None
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ برگشت به سرور", callback_data=f"srv:open:{pidx}:{server_id}")]])
    try:
        # A failed acknowledgement precedes all cloud mutations.
        await query.answer("در حال بررسی شرایط تعویض IP...")
        if await asyncio.to_thread(bot_host_server_id) == server_id:
            raise RuntimeError("این سرور میزبان خود ربات است؛ با خاموش شدن آن ربات هم متوقف می‌شود. برای تعویض IP، ربات را روی سرور دیگری اجرا کنید.")
        if path.exists():
            raise RuntimeError("عملیات نیمه‌تمام این سرور ثبت شده است؛ ربات را برای بازیابی مجدداً راه‌اندازی کنید و نتیجه را بررسی کنید.")
        server, ips = await asyncio.gather(
            asyncio.to_thread(client.servers.get_by_id, server_id),
            asyncio.to_thread(client.primary_ips.get_all),
        )
        if not server or server.status not in ("running", "off"):
            raise RuntimeError("سرور باید در وضعیت پایدار Running یا Off باشد")
        old_ip = primary_ipv4_for_server(ips, server_id)
        if target_ip_id is None:
            # Allocation/limit errors happen before any shutdown.
            response = await asyncio.to_thread(
                client.primary_ips.create, "ipv4",
                f"swap-{server_id}-{datetime.now().strftime('%Y%m%d-%H%M%S')}",
                location=server.location, auto_delete=False,
            )
            if getattr(response, "action", None):
                await finish_swap_action(response.action)
            target_ip_id = response.primary_ip.id
        new_ip = await asyncio.to_thread(client.primary_ips.get_by_id, target_ip_id)
        if not new_ip or new_ip.type != "ipv4" or new_ip.assignee_id is not None:
            raise RuntimeError("IPv4 مقصد وجود ندارد یا دیگر آزاد نیست")
        if primary_ip_location(new_ip) != server_location(server):
            raise RuntimeError("Location آدرس مقصد با سرور یکسان نیست")
        pending_state = {"server_id": server_id, "old_ip_id": old_ip.id if old_ip else None,
                         "new_ip_id": new_ip.id, "was_running": server.status == "running"}
        write_swap_journal(path, pending_state)
        state = pending_state
        await swap_notice(query, "⏳ IPv4 مقصد آماده است؛ در حال خاموش کردن امن سرور...")
        if server.status == "running":
            state["shutdown_pending"] = True
            write_swap_journal(path, state)
            await finish_swap_action(await asyncio.to_thread(server.shutdown))
        await require_swap_status(client, server_id, "off")
        state["shutdown_pending"] = False
        write_swap_journal(path, state)
        # Revalidate BOTH assignments before detaching the old address.
        new_ip = await asyncio.to_thread(client.primary_ips.get_by_id, new_ip.id)
        current = primary_ipv4_for_server(await asyncio.to_thread(client.primary_ips.get_all), server_id)
        if (current.id if current else None) != state["old_ip_id"] or new_ip.assignee_id is not None:
            raise RuntimeError("اتصال IPها همزمان تغییر کرده؛ تعویض متوقف شد")
        if current:
            await finish_swap_action(await asyncio.to_thread(current.unassign))
            verified = await asyncio.to_thread(client.primary_ips.get_by_id, current.id)
            if verified.assignee_id is not None:
                raise RuntimeError("جدا شدن IP قبلی تأیید نشد")
        await finish_swap_action(await asyncio.to_thread(new_ip.assign, assignee_id=server_id, assignee_type="server"))
        verified = await asyncio.to_thread(client.primary_ips.get_by_id, new_ip.id)
        if verified.assignee_id != server_id:
            raise RuntimeError("اتصال IP جدید تأیید نشد")
        await swap_notice(query, "⏳ IP جدید متصل شد؛ در حال روشن کردن سرور...")
        await power_on_after_swap(client, server_id)
        path.unlink()
        state = None
        text = (f"✅ تعویض IPv4 انجام شد و وضعیت Running تأیید شد.\n"
                f"سرور: <b>{escape(server.name)}</b>\nIP جدید: <code>{escape(str(new_ip.ip))}</code>\n"
                "Running به معنی روشن بودن ماشین است؛ وضعیت بوت Ubuntu و دسترسی SSH از این بررسی مشخص نمی‌شود.")
        if old_ip:
            text += f"\nIP قبلی حذف نشده: <code>{escape(str(old_ip.ip))}</code>"
        await swap_notice(query, text, markup)
    except Exception as exc:
        log.exception("Primary IPv4 swap failed for server %s", server_id)
        note = "هیچ دستور خاموش‌کردنی در این عملیات ارسال نشد."
        if state is not None:
            try:
                note = await recover_ipv4_swap(client, state)
                path.unlink(missing_ok=True)
            except Exception as recovery_exc:
                log.exception("Primary IPv4 recovery incomplete")
                note = f"بازیابی کامل نشد: {recovery_exc}. وضعیت سرور و اتصال IP را در Hetzner بررسی کنید؛ رکورد بازیابی برای راه‌اندازی بعدی ربات حفظ شد."
        if new_ip:
            note += f"\nIPv4 مقصد حذف نشده: {new_ip.ip}"
        await swap_notice(query, f"❌ عملیات تعویض IP کامل نشد.\n<code>{escape(str(exc))}</code>\n\n{escape(note)}", markup)
    finally:
        _IP_SWAPS_ACTIVE.discard(server_id)


async def show_project_traffic(query, pidx: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    servers = await asyncio.to_thread(project["client"].servers.get_all)
    lines = [f"📊 <b>ترافیک ماه جاری — {escape(project['name'])}</b>", ""]
    if not servers:
        lines.append("هیچ سروری پیدا نشد.")
    for server in servers:
        used = traffic_tb(server)
        included = included_tb(server)
        limit = f" / {included:.2f} TB" if included else ""
        marker = "🛑" if used >= 20 else "🚨" if used >= 19 else "⚠️" if used >= 18 else "✅"
        lines.append(f"{marker} <b>{escape(server.name)}</b>: {used:.2f}{limit}")
    await safe_edit(
        query,
        "\n".join(lines),
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔄 بروزرسانی", callback_data=f"traffic:{pidx}")],
                [InlineKeyboardButton("⬅️ برگشت به پروژه", callback_data=f"project:{pidx}")],
            ]
        ),
    )


async def show_all_traffic(query) -> None:
    lines = ["📊 <b>ترافیک ماه جاری — همه پروژه‌ها</b>", ""]
    for pidx, project in enumerate(PROJECTS):
        try:
            servers = await asyncio.to_thread(project["client"].servers.get_all)
        except Exception as exc:
            lines.append(f"📁 <b>{escape(project['name'])}</b>: ❌ {escape(str(exc))}")
            continue
        lines.append(f"📁 <b>{escape(project['name'])}</b>")
        if not servers:
            lines.append("— بدون سرور")
        for server in servers:
            used = traffic_tb(server)
            marker = "🛑" if used >= 20 else "🚨" if used >= 19 else "⚠️" if used >= 18 else "✅"
            lines.append(f"{marker} {escape(server.name)}: <b>{used:.2f} TB</b>")
        lines.append("")
    if len(report_pages("\n".join(lines))) > 1:
        await show_report(query, "\n".join(lines), "reports")
        return
    await safe_edit(
        query,
        "\n".join(lines),
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔄 بروزرسانی", callback_data="traffic:all")],
                [InlineKeyboardButton("⬅️ گزارش‌ها", callback_data="reports")],
            ]
        ),
    )


def server_type_availability(server_type, location_name: str) -> bool | None:
    """True/False when Hetzner reports availability, otherwise None."""
    info = server_type_location_entry(server_type, location_name)
    if info is None:
        return None
    value = getattr(info, "available", None)
    return value if isinstance(value, bool) else None


def available_server_types(client, server) -> list:
    """Only server types currently available for migration in the server Location."""
    current = getattr(server, "server_type", None)
    current_arch = getattr(current, "architecture", None)
    current_disk = int(getattr(server, "primary_disk_size", 0) or getattr(current, "disk", 0) or 0)
    location_name = server_location(server)
    result = []

    for st in client.server_types.get_all():
        if st.name == getattr(current, "name", None):
            continue
        if current_arch and getattr(st, "architecture", None) != current_arch:
            continue

        # Once a disk has been enlarged, Hetzner does not allow shrinking it again.
        if int(getattr(st, "disk", 0) or 0) < current_disk:
            continue

        loc_info = server_type_location_entry(st, location_name)
        if loc_info is None:
            continue
        if getattr(loc_info, "deprecation", None) is not None:
            continue

        # Important: only show types Hetzner currently reports as available
        # for this exact Location. None/unknown is intentionally hidden.
        if getattr(loc_info, "available", None) is not True:
            continue

        result.append(st)

    return sorted(
        result,
        key=lambda x: (
            getattr(x, "memory", 0),
            getattr(x, "cores", 0),
            getattr(x, "disk", 0),
            getattr(x, "name", ""),
        ),
    )


async def show_resize_options(query, pidx: int, server_id: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return

    client = project["client"]
    server = await asyncio.to_thread(client.servers.get_by_id, server_id)
    if not server:
        await query.answer("سرور پیدا نشد.", show_alert=True)
        return

    current = getattr(server, "server_type", None)
    location_name = server_location(server)
    fresh_current = None
    if current and getattr(current, "id", None):
        fresh_current = await asyncio.to_thread(client.server_types.get_by_id, current.id)
    current_for_status = fresh_current or current
    current_available = server_type_availability(current_for_status, location_name)
    if current_available is True:
        current_status = "🟢 موجود"
    elif current_available is False:
        current_status = "🔴 فعلاً ناموجود"
    else:
        current_status = "⚪ وضعیت نامشخص"

    types = await asyncio.to_thread(available_server_types, client, server)
    rows = []
    for st in types[:35]:
        label = f"{st.name} | {st.cores}C / {st.memory:g}GB / {st.disk}GB"
        rows.append([InlineKeyboardButton(label, callback_data=f"rzt:pick:{pidx}:{server_id}:{st.id}")])

    rows.append([InlineKeyboardButton("🔄 بروزرسانی موجودی", callback_data=f"srv:resize:{pidx}:{server_id}")])
    rows.append([InlineKeyboardButton("⬅️ برگشت به سرور", callback_data=f"srv:open:{pidx}:{server_id}")])

    status_note = ""
    if server.status != "off":
        status_note = "\n\n⚠️ برای <b>اعمال</b> تغییر سایز، سرور باید خاموش باشد."

    if types:
        list_note = "فقط پلن‌هایی نمایش داده شده‌اند که همین الان در Location این سرور موجود هستند."
    else:
        list_note = "در حال حاضر هیچ پلن سازگار و موجود دیگری برای این سرور گزارش نشده است."

    await safe_edit(
        query,
        f"⚙️ <b>تغییر سایز {escape(server.name)}</b>\n\n"
        f"📍 Location: <code>{escape(location_name)}</code>\n"
        f"پلن فعلی: <code>{escape(getattr(current, 'name', 'نامشخص'))}</code> — {current_status}\n\n"
        f"{list_note}{status_note}",
        InlineKeyboardMarkup(rows),
    )


async def show_server_fips(query, pidx: int, server_id: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    client = project["client"]
    server, fips = await asyncio.gather(
        asyncio.to_thread(client.servers.get_by_id, server_id),
        asyncio.to_thread(client.floating_ips.get_all),
    )
    if not server:
        await query.answer("سرور پیدا نشد.", show_alert=True)
        return
    assigned = [f for f in fips if getattr(getattr(f, "server", None), "id", None) == server_id]
    free = [f for f in fips if getattr(f, "server", None) is None]
    lines = [f"🌐 <b>Floating IPهای {escape(server.name)}</b>", ""]
    if assigned:
        lines.append("<b>متصل:</b>")
        for f in assigned:
            lines.append(f"• <code>{escape(str(f.ip))}</code> — {escape(str(f.name or f.id))}")
    else:
        lines.append("هیچ Floating IP متصل نیست.")
    if free:
        lines.extend(["", f"Floating IP آزاد در پروژه: <b>{len(free)}</b>"])
    rows = []
    for f in assigned:
        rows.append([InlineKeyboardButton(f"🌐 {f.name or f.ip}", callback_data=f"fip:open:{pidx}:{f.id}")])
    rows.extend(
        [
            [InlineKeyboardButton("🌐 مدیریت همه Floating IPها", callback_data=f"fips:{pidx}")],
            [InlineKeyboardButton("⬅️ برگشت به سرور", callback_data=f"srv:open:{pidx}:{server_id}")],
        ]
    )
    await safe_edit(query, "\n".join(lines), InlineKeyboardMarkup(rows))


async def show_fip_server_choices(query, pidx: int, fip_id: int) -> None:
    project = get_project(pidx)
    if not project:
        await query.answer("پروژه پیدا نشد.", show_alert=True)
        return
    client = project["client"]
    fip, servers = await asyncio.gather(
        asyncio.to_thread(client.floating_ips.get_by_id, fip_id),
        asyncio.to_thread(client.servers.get_all),
    )
    if not fip:
        await query.answer("Floating IP پیدا نشد.", show_alert=True)
        return
    compatible = []
    for server in servers:
        if fip.type == "ipv4" and not server_ipv4(server):
            continue
        if fip.type == "ipv6" and not server_ipv6(server):
            continue
        compatible.append(server)
    if not compatible:
        await query.answer("هیچ سرور سازگاری با این نوع IP پیدا نشد.", show_alert=True)
        return
    rows = [
        [InlineKeyboardButton(f"🖥 {s.name}", callback_data=f"fip:assign:{pidx}:{fip_id}:{s.id}")]
        for s in compatible
    ]
    rows.append([InlineKeyboardButton("⬅️ برگشت به IP", callback_data=f"fip:open:{pidx}:{fip_id}")])
    await safe_edit(
        query,
        f"🌐 Floating IP: <code>{escape(str(fip.ip))}</code>\n\nسرور مقصد را انتخاب کنید:",
        InlineKeyboardMarkup(rows),
    )


async def clear_text_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("awaiting_text", None)
    context.user_data.pop("fip_create", None)
    context.user_data.pop("server_create", None)
    context.user_data.pop("auto_create_pending", None)
    context.user_data.pop("panel_chat_id", None)
    context.user_data.pop("panel_message_id", None)


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not authorized(update):
        await deny(update)
        return
    data = query.data or ""

    # Any button press while waiting for a name means the text-entry flow was abandoned.
    if context.user_data.get("awaiting_text"):
        await clear_text_flow(context)

    try:
        if data == "main":
            await query.answer()
            await safe_edit(query, await compact_overview_text(), main_keyboard())
            return
        if data == "projects":
            await query.answer()
            await show_projects(query)
            return
        if data == "help":
            await query.answer()
            await safe_edit(
                query,
                "ℹ️ <b>راهنما</b>\n\n"
                "• /reports برای تنظیم ارسال ماهانه و /cost برای ریز هزینه‌ها\n"
                "• ابتدا پروژه را انتخاب کنید.\n"
                "• لیست سرورها داخل همان پیام پروژه نمایش داده می‌شود.\n"
                "• تمام منوها با ویرایش همان پیام باز می‌شوند و دکمه برگشت دارند.\n"
                "• Primary IPv4 را می‌توانید خودکار تعویض کنید؛ ربات سرور را خاموش، IP را جابه‌جا و دوباره روشن می‌کند.\n"
                "• IP قبلی بعد از تعویض حذف نمی‌شود و در بخش Primary IPv4های پروژه قابل مشاهده و حذف است.\n"
                "• Floating IP را می‌توانید بسازید، متصل، منتقل، جدا و حذف کنید.\n"
                "• بعد از اتصال، دستور Linux برای افزودن IP نمایش داده می‌شود.\n"
                "• Rescale فقط روی سرور خاموش انجام می‌شود.\n"
                "• ساخت و حذف سرور از داخل هر پروژه انجام می‌شود؛ برای ساخت، نام را تایپ و بقیه گزینه‌ها را با دکمه انتخاب می‌کنید.\n"
                f"• مانیتور Cost-Optimized هر {CHEAP_CHECK_HOURS:g} ساعت بررسی می‌کند و فقط برای پلن و لوکیشن انتخاب‌شده در صفحه موجودی اعلان می‌فرستد.\n"
                "• هشدار 18/19/20 TB هر شب فقط یک بار در روز ارسال می‌شود.",
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ منوی اصلی", callback_data="main")]]),
            )
            return
        if data in {"cheap:show", "cheap:refresh"}:
            await query.answer("در حال بررسی موجودی...")
            await show_cost_optimized(query, refresh=True)
            return
        if data == "cheap:locations" or data.startswith("cheap:plan:"):
            await query.answer()
            await show_cost_optimized(query)
            return
        location_action = re.fullmatch(r"cheap:(loc|refresh):([a-zA-Z0-9_-]{1,16})", data)
        if location_action:
            action, location = location_action.groups()
            await query.answer()
            await show_cost_optimized(query, location, refresh=action == "refresh")
            return
        if data == "cheap:auto":
            await query.answer()
            await show_auto_create(query)
            return
        if data == "cheap:toggle" or data in {"cheap:monitor:0", "cheap:monitor:1"}:
            async with _COST_MONITOR_LOCK:
                state = read_availability_state()
                enabled = not state.get("enabled", True) if data == "cheap:toggle" else data.endswith(":1")
                state["enabled"] = enabled
                write_availability_state(state)
            await query.answer("اعلان‌ها فعال شدند." if enabled else "اعلان‌ها متوقف شدند.")
            await show_cost_optimized(query)
            return
        if data.startswith("cheap:pair:"):
            match = re.fullmatch(r"cheap:pair:([01]):([a-zA-Z0-9_-]{1,16}):([a-zA-Z0-9_-]{1,34})", data)
            if match is None:
                await query.answer("پلن یا لوکیشن نامعتبر است.", show_alert=True)
                return
            action, location, name = match.groups()
            catalog, _, _ = await cost_menu_data()
            if action == "1" and not any(plan.name == name for plan, _ in catalog.get(location, [])):
                await query.answer("این پلن در فهرست این لوکیشن نیست.", show_alert=True)
                return
            async with _COST_MONITOR_LOCK:
                state = read_availability_state()
                migrate_cost_alerts(state, catalog)
                tracked = set(state.get("tracked_pairs", []))
                pair = f"{location}|{name}"
                if action == "1":
                    tracked.add(pair)
                else:
                    tracked.discard(pair)
                    state["notified_pairs"] = [item for item in state.get("notified_pairs", []) if item != pair]
                state["tracked_pairs"] = sorted(tracked)
                write_availability_state(state)
            await query.answer(f"{name.upper()} · {location.upper()} {'فعال شد' if action == '1' else 'غیرفعال شد'}.")
            await show_cost_optimized(query, location)
            return
        if data in {"reports", "monthly:on", "monthly:off"}:
            async with MONTHLY_LOCK:
                state = read_monthly()
                if data != "reports" and state["enabled"] != (data == "monthly:on"):
                    state["enabled"] = data == "monthly:on"
                    for field in ("pending", "index", "attempts", "due"):
                        state.pop(field, None)
                    if state["enabled"]:
                        now = datetime.now(ZoneInfo(BOT_TIMEZONE))
                        due = monthly_due(now)
                        if state.get("archive_month") == now.strftime("%Y-%m"):
                            due = monthly_due(_month_bounds(now)[1])
                        state["due"] = due.strftime("%Y-%m-%d %H:%M")
                    save_monthly(state)
            await query.answer()
            await safe_edit(query, *reports_panel(state))
            return
        if data == "cost:last":
            archive = read_monthly().get("archive")
            if not archive:
                await query.answer("گزارشی ذخیره نشده است.", show_alert=True)
                return
            await query.answer()
            await show_report(query, "\n".join(archive), "reports")
            return
        specific = re.fullmatch(r"cost:project:([0-9]+)", data)
        if specific or data in {"cost:report", "cost:summary", "cost:preview"}:
            selected, back = PROJECTS, "reports"
            if specific:
                idx = int(specific[1])
                project = get_project(idx)
                if not project:
                    await query.answer("پروژه پیدا نشد.", show_alert=True)
                    return
                selected, back = [project], f"project:{idx}"
            await query.answer("در حال دریافت هزینه‌ها…")
            report, _ = await build_cost_report(datetime.now(ZoneInfo(BOT_TIMEZONE)), selected,
                                                data in {"cost:summary", "cost:preview"}, data == "cost:preview")
            if data == "cost:preview":
                report = "🧪 پیش‌نمایش\n" + report
            await show_report(query, report, back)
            return
        if data.startswith("project:"):
            await query.answer()
            await show_project(query, int(data.split(":", 1)[1]))
            return
        if data.startswith("fips:"):
            await query.answer()
            await show_floating_list(query, int(data.split(":", 1)[1]))
            return
        if data.startswith("pips:"):
            await query.answer()
            await show_primary_ip_list(query, int(data.split(":", 1)[1]))
            return
        if data.startswith("traffic:"):
            target = data.split(":", 1)[1]
            await query.answer()
            if target == "all":
                await show_all_traffic(query)
            else:
                await show_project_traffic(query, int(target))
            return

        parts = data.split(":")
        kind = parts[0]

        if kind == "auto":
            action = parts[1]
            if action == "show":
                await query.answer()
                await show_auto_create(query)
                return
            if action == "cancel":
                state = read_auto_create_state()
                state["status"] = "cancelled"
                state["cancelled_at"] = datetime.now(timezone.utc).isoformat()
                state["created"] = False
                write_auto_create_state(state)
                await query.answer("سفارش لغو شد.")
                await show_auto_create(query, "✅ سفارش ساخت خودکار لغو شد.")
                return

            pidx = int(parts[2])
            project = get_project(pidx)
            if not project:
                await query.answer("پروژه پیدا نشد.", show_alert=True)
                return
            client = project["client"]

            if action == "project":
                await query.answer()
                await show_auto_locations(query, context, pidx)
                return
            if action == "loc":
                await query.answer("در حال دریافت پلن‌ها...")
                await show_auto_plans(query, context, pidx, int(parts[3]))
                return
            if action == "plan":
                st = await asyncio.to_thread(client.server_types.get_by_id, int(parts[3]))
                pending = context.user_data.get("auto_create_pending", {})
                if not st or int(pending.get("project", -1)) != pidx:
                    await query.answer("پلن پیدا نشد یا فرآیند منقضی شده است.", show_alert=True)
                    return
                pending.update({"server_type_id": st.id, "server_type": st.name})
                context.user_data["auto_create_pending"] = pending
                context.user_data["awaiting_text"] = "auto_server_name"
                context.user_data["panel_chat_id"] = query.message.chat_id
                context.user_data["panel_message_id"] = query.message.message_id
                await query.answer()
                await safe_edit(
                    query,
                    "🤖 <b>ساخت خودکار</b>\n\n"
                    f"پلن: <code>{escape(st.name)}</code>\n"
                    f"Location: <code>{escape(str(pending.get('location', '—')))}</code>\n\n"
                    "نام سرور را با حروف انگلیسی کوچک، عدد یا خط تیره بفرستید.\n"
                    "مثال: <code>auto-cx23</code>",
                    InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ انصراف", callback_data="auto:show")]]),
                )
                return
            pending = context.user_data.get("auto_create_pending", {})
            if int(pending.get("project", -1)) != pidx:
                await query.answer("فرآیند ثبت سفارش منقضی شده؛ دوباره شروع کنید.", show_alert=True)
                return
            if action == "ip":
                await query.answer()
                await safe_edit(
                    query,
                    "🌐 <b>تنظیم شبکه ساخت خودکار</b>\n\nIPv4 همیشه فعال است. وضعیت IPv6 را انتخاب کنید:",
                    InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton("✅ با IPv6", callback_data=f"auto:ip6on:{pidx}"),
                            InlineKeyboardButton("❌ بدون IPv6", callback_data=f"auto:ip6off:{pidx}"),
                        ],
                        [InlineKeyboardButton("⬅️ برگشت", callback_data=f"auto:auth:{pidx}")],
                    ]),
                )
                return
            if action in {"ip6on", "ip6off"}:
                pending["ipv6"] = action == "ip6on"
                context.user_data["auto_create_pending"] = pending
                await query.answer()
                await show_auto_auth(query, context, pidx)
                return
            if action == "auth":
                await query.answer()
                await show_auto_auth(query, context, pidx)
                return
            if action == "authkey":
                await query.answer("در حال دریافت کلیدها...")
                await show_auto_ssh_keys(query, context, pidx)
                return
            if action == "authpass":
                pending["auth_mode"] = "password"
                pending.pop("ssh_key_id", None)
                pending.pop("ssh_key_name", None)
                context.user_data["auto_create_pending"] = pending
                await query.answer()
                await show_auto_confirmation(query, context, pidx)
                return
            if action == "key":
                key = await asyncio.to_thread(client.ssh_keys.get_by_id, int(parts[3]))
                if not key:
                    await query.answer("SSH Key پیدا نشد.", show_alert=True)
                    return
                pending.update({
                    "auth_mode": "ssh",
                    "ssh_key_id": key.id,
                    "ssh_key_name": str(getattr(key, "name", "") or f"Key {key.id}"),
                })
                context.user_data["auto_create_pending"] = pending
                await query.answer()
                await show_auto_confirmation(query, context, pidx)
                return
            if action == "save":
                required = {"project", "location_id", "location", "server_type_id", "server_type", "name", "auth_mode"}
                if not required.issubset(pending) or pending.get("auth_mode") not in {"password", "ssh"}:
                    await query.answer("اطلاعات سفارش ناقص است؛ دوباره ثبت کنید.", show_alert=True)
                    return
                existing = await asyncio.to_thread(client.servers.get_by_name, pending["name"])
                if existing:
                    await query.answer("سروری با این نام از قبل وجود دارد.", show_alert=True)
                    return
                request = {key: pending[key] for key in required}
                request["ipv6"] = bool(pending.get("ipv6", True))
                if pending.get("auth_mode") == "ssh":
                    request["ssh_key_id"] = pending.get("ssh_key_id")
                    request["ssh_key_name"] = pending.get("ssh_key_name")
                state = {
                    "status": "pending",
                    "created": False,
                    "request": request,
                    "attempts": 0,
                    "registered_at": datetime.now(timezone.utc).isoformat(),
                }
                write_auto_create_state(state)
                context.user_data.pop("auto_create_pending", None)
                context.user_data.pop("panel_chat_id", None)
                context.user_data.pop("panel_message_id", None)
                await query.answer("سفارش ثبت شد.")
                await show_auto_create(query, "✅ سفارش ساخت خودکار ثبت شد.")
                return
            await query.answer("درخواست ساخت خودکار نامعتبر است.", show_alert=True)
            return

        if kind == "srv":
            action, pidx, sid = parts[1], int(parts[2]), int(parts[3])
            project = get_project(pidx)
            if not project:
                await query.answer("پروژه پیدا نشد.", show_alert=True)
                return
            client = project["client"]
            server = await asyncio.to_thread(client.servers.get_by_id, sid)
            if not server:
                await query.answer("سرور پیدا نشد.", show_alert=True)
                return

            if action in {"open", "refresh"}:
                await query.answer("بروزرسانی شد" if action == "refresh" else None)
                await show_server(query, pidx, sid)
            elif action == "network":
                await query.answer()
                await safe_edit(query, f"🌐 <b>مدیریت IP — {escape(server.name)}</b>\n"
                                f"IPv4 · <code>{escape(server_ipv4(server) or 'ندارد')}</code>",
                                network_keyboard(pidx, server))
            elif action == "on":
                if server.status == "running":
                    await query.answer("سرور از قبل روشن است.", show_alert=True)
                else:
                    await query.answer("در حال روشن کردن سرور...")
                    action_obj = await asyncio.to_thread(server.power_on)
                    await asyncio.to_thread(action_obj.wait_until_finished)
                    await show_server(query, pidx, sid, "✅ سرور روشن شد.")
            elif action == "off":
                if server.status == "off":
                    await query.answer("سرور از قبل خاموش است.", show_alert=True)
                else:
                    action_obj = await asyncio.to_thread(server.shutdown)
                    await query.answer("دستور خاموش شدن امن ارسال شد.", show_alert=True)
                    # Shutdown may take time; don't block the UI until the guest OS stops.
                    await show_server(query, pidx, sid, "⏳ دستور خاموش شدن امن ارسال شد.")
            elif action == "resize":
                await query.answer()
                await show_resize_options(query, pidx, sid)
            elif action == "swappip":
                await query.answer()
                await show_primary_swap_choices(query, pidx, sid)
            elif action == "askpip":
                ipv4 = server_ipv4(server)
                if not ipv4:
                    await query.answer("این سرور Primary IPv4 ندارد.", show_alert=True)
                    return
                await query.answer()
                await safe_edit(
                    query,
                    f"⚠️ <b>حذف Primary IPv4</b>\n\n"
                    f"سرور: <b>{escape(server.name)}</b>\n"
                    f"IP: <code>{escape(ipv4)}</code>\n\n"
                    "برای حذف مستقیم، سرور باید خاموش باشد. IP ابتدا Unassign و سپس از پروژه حذف می‌شود. ادامه می‌دهید؟",
                    InlineKeyboardMarkup(
                        [
                            [InlineKeyboardButton("✅ بله، حذف شود", callback_data=f"srv:delpip:{pidx}:{sid}")],
                            [InlineKeyboardButton("⬅️ انصراف", callback_data=f"srv:open:{pidx}:{sid}")],
                        ]
                    ),
                )
            elif action == "delpip":
                if server.status != "off":
                    await query.answer("برای حذف Primary IPv4 ابتدا سرور را خاموش کنید.", show_alert=True)
                    return
                primary_ips = await asyncio.to_thread(client.primary_ips.get_all)
                target = primary_ipv4_for_server(primary_ips, sid)
                if not target:
                    await query.answer("Primary IPv4 متصل پیدا نشد.", show_alert=True)
                    return
                ip_value = str(target.ip)
                await query.answer("در حال حذف Primary IPv4...")
                act = await asyncio.to_thread(target.unassign)
                await asyncio.to_thread(act.wait_until_finished)
                target = await asyncio.to_thread(client.primary_ips.get_by_id, target.id)
                await asyncio.to_thread(target.delete)
                await show_server(query, pidx, sid, f"✅ Primary IPv4 <code>{escape(ip_value)}</code> حذف شد.")
            elif action == "fips":
                await query.answer()
                await show_server_fips(query, pidx, sid)
            elif action == "askdelete":
                await query.answer()
                await safe_edit(
                    query,
                    f"⚠️ <b>حذف کامل سرور</b>\n\n"
                    f"سرور: <b>{escape(server.name)}</b>\n"
                    f"Location: <code>{escape(server_location(server))}</code>\n"
                    f"پلن: <code>{escape(server.server_type.name)}</code>\n\n"
                    "تمام اطلاعات روی دیسک این سرور برای همیشه حذف می‌شود. این عملیات قابل بازگشت نیست.\n\n"
                    "مطمئن هستید؟",
                    InlineKeyboardMarkup(
                        [
                            [InlineKeyboardButton("🗑 بله، سرور حذف شود", callback_data=f"srv:delete:{pidx}:{sid}")],
                            [InlineKeyboardButton("⬅️ انصراف", callback_data=f"srv:open:{pidx}:{sid}")],
                        ]
                    ),
                )
            elif action == "delete":
                server_name = server.name
                await query.answer("در حال حذف سرور...")
                await safe_edit(
                    query,
                    f"🗑 <b>در حال حذف سرور</b>\n\n<b>{escape(server_name)}</b>\nلطفاً صبر کنید...",
                )
                act = await asyncio.to_thread(server.delete)
                await asyncio.to_thread(act.wait_until_finished)
                project_obj, servers, fips = await fetch_project_data(pidx)
                await safe_edit(
                    query,
                    f"✅ سرور <b>{escape(server_name)}</b> حذف شد.\n\n" + project_dashboard_text(project_obj, servers, fips),
                    project_dashboard_keyboard(pidx, servers),
                )
            return

        if kind == "pip":
            action = parts[1]
            if action == "open":
                pidx, ipid = int(parts[2]), int(parts[3])
                await query.answer()
                await show_primary_ip_detail(query, pidx, ipid)
            elif action == "askdel":
                pidx, ipid = int(parts[2]), int(parts[3])
                project = get_project(pidx)
                if not project:
                    await query.answer("پروژه پیدا نشد.", show_alert=True)
                    return
                ip = await asyncio.to_thread(project["client"].primary_ips.get_by_id, ipid)
                if not ip or getattr(ip, "type", None) != "ipv4":
                    await query.answer("Primary IPv4 پیدا نشد.", show_alert=True)
                    return
                if getattr(ip, "assignee_id", None) is not None:
                    await query.answer("این IPv4 هنوز به یک سرور متصل است و قابل حذف نیست.", show_alert=True)
                    return
                await query.answer()
                await safe_edit(
                    query,
                    f"⚠️ <b>حذف Primary IPv4 آزاد</b>\n\n"
                    f"IP: <code>{escape(str(ip.ip))}</code>\n"
                    f"نام: <b>{escape(primary_ip_name(ip))}</b>\n\n"
                    "این IP از پروژه Hetzner حذف می‌شود و این کار قابل بازگشت نیست. ادامه می‌دهید؟",
                    InlineKeyboardMarkup(
                        [
                            [InlineKeyboardButton("🗑 بله، حذف شود", callback_data=f"pip:delete:{pidx}:{ipid}")],
                            [InlineKeyboardButton("⬅️ انصراف", callback_data=f"pip:open:{pidx}:{ipid}")],
                        ]
                    ),
                )
            elif action == "delete":
                pidx, ipid = int(parts[2]), int(parts[3])
                project = get_project(pidx)
                if not project:
                    await query.answer("پروژه پیدا نشد.", show_alert=True)
                    return
                client = project["client"]
                ip = await asyncio.to_thread(client.primary_ips.get_by_id, ipid)
                if not ip or getattr(ip, "type", None) != "ipv4":
                    await query.answer("Primary IPv4 پیدا نشد.", show_alert=True)
                    return
                if getattr(ip, "assignee_id", None) is not None:
                    await query.answer("ابتدا باید IP از سرور جدا شود.", show_alert=True)
                    return
                ip_value = str(ip.ip)
                await query.answer("در حال حذف IPv4...")
                await asyncio.to_thread(ip.delete)
                primary_ips, servers = await asyncio.gather(
                    asyncio.to_thread(client.primary_ips.get_all),
                    asyncio.to_thread(client.servers.get_all),
                )
                await safe_edit(
                    query,
                    f"✅ Primary IPv4 <code>{escape(ip_value)}</code> حذف شد.\n\n"
                    + primary_ip_list_text(project, primary_ips, servers),
                    primary_ip_list_keyboard(pidx, primary_ips),
                )
            elif action == "swap":
                pidx, sid, ipid = int(parts[2]), int(parts[3]), int(parts[4])
                await perform_primary_ipv4_swap(query, pidx, sid, ipid)
            elif action == "newswap":
                pidx, sid = int(parts[2]), int(parts[3])
                await perform_primary_ipv4_swap(query, pidx, sid, None)
            return

        if kind == "newsv":
            action = parts[1]
            pidx = int(parts[2])
            project = get_project(pidx)
            if not project:
                await query.answer("پروژه پیدا نشد.", show_alert=True)
                return
            client = project["client"]

            if action == "start":
                context.user_data["server_create"] = {"project": pidx}
                context.user_data["awaiting_text"] = "server_name"
                context.user_data["panel_chat_id"] = query.message.chat_id
                context.user_data["panel_message_id"] = query.message.message_id
                await query.answer()
                await safe_edit(
                    query,
                    f"➕ <b>ساخت سرور — {escape(project['name'])}</b>\n\n"
                    "اسم سرور را به‌صورت پیام بفرستید.\n"
                    "فقط حروف انگلیسی کوچک، عدد و خط تیره مجاز است.\n"
                    "مثال: <code>panel-01</code>\n\n"
                    "بعد از اسم، بقیه گزینه‌ها با دکمه شیشه‌ای انتخاب می‌شوند.",
                    InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ انصراف", callback_data=f"project:{pidx}")]]),
                )
                return

            if action == "locations":
                await query.answer()
                await show_create_locations(query, context, pidx)
                return

            if action == "loc":
                location_id = int(parts[3])
                await query.answer("در حال گرفتن پلن‌های موجود...")
                await show_create_plans(query, context, pidx, location_id)
                return

            pending = context.user_data.get("server_create", {})
            if int(pending.get("project", -1)) != pidx or not pending.get("name"):
                await query.answer("فرآیند ساخت منقضی شده؛ دوباره شروع کنید.", show_alert=True)
                return

            if action == "plan":
                stid = int(parts[3])
                st = await asyncio.to_thread(client.server_types.get_by_id, stid)
                location = await asyncio.to_thread(client.locations.get_by_id, int(pending["location_id"]))
                if not st or not location:
                    await query.answer("پلن یا Location پیدا نشد.", show_alert=True)
                    return
                entry = server_type_location_entry(st, location.name)
                if not entry or getattr(entry, "available", None) is not True:
                    await query.answer("این پلن همین حالا در این Location موجود نیست.", show_alert=True)
                    await show_create_plans(query, context, pidx, location.id)
                    return
                pending["server_type_id"] = stid
                context.user_data["server_create"] = pending
                await query.answer()
                await safe_edit(
                    query,
                    f"➕ <b>ساخت سرور</b>\n\n"
                    f"نام: <code>{escape(pending['name'])}</code>\n"
                    f"Location: <code>{escape(location.name)}</code>\n"
                    f"پلن: <code>{escape(st.name)}</code> — {st.cores} vCPU / {st.memory:g} GB\n\n"
                    "IPv6 برای این سرور فعال باشد؟\n\n"
                    "IPv4 در هر دو حالت فعال است.",
                    InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton("✅ با IPv6", callback_data=f"newsv:ip6on:{pidx}"),
                                InlineKeyboardButton("❌ بدون IPv6", callback_data=f"newsv:ip6off:{pidx}"),
                            ],
                            [InlineKeyboardButton("⬅️ پلن‌ها", callback_data=f"newsv:loc:{pidx}:{location.id}")],
                        ]
                    ),
                )
                return

            if action in {"ip6on", "ip6off"}:
                pending["ipv6"] = action == "ip6on"
                pending.pop("auth_mode", None)
                pending.pop("ssh_key_id", None)
                pending.pop("ssh_key_name", None)
                context.user_data["server_create"] = pending
                await query.answer()
                await show_create_auth_method(query, context, pidx)
                return

            if action == "auth":
                await query.answer()
                await show_create_auth_method(query, context, pidx)
                return

            if action == "authkey":
                await query.answer("در حال دریافت SSH Keyهای پروژه...")
                await show_create_ssh_keys(query, context, pidx)
                return

            if action == "authpass":
                pending["auth_mode"] = "password"
                pending.pop("ssh_key_id", None)
                pending.pop("ssh_key_name", None)
                context.user_data["server_create"] = pending
                await query.answer()
                await show_create_confirmation(query, context, pidx)
                return

            if action == "key":
                key_id = int(parts[3])
                key = await asyncio.to_thread(client.ssh_keys.get_by_id, key_id)
                if not key:
                    await query.answer("SSH Key پیدا نشد یا حذف شده است.", show_alert=True)
                    await show_create_ssh_keys(query, context, pidx)
                    return
                pending["auth_mode"] = "ssh"
                pending["ssh_key_id"] = key.id
                pending["ssh_key_name"] = str(getattr(key, "name", "") or f"Key {key.id}")
                context.user_data["server_create"] = pending
                await query.answer()
                await show_create_confirmation(query, context, pidx)
                return

            if action == "create":
                if pending.get("auth_mode") not in {"password", "ssh"}:
                    await query.answer("ابتدا روش ورود (رمز یا SSH Key) را انتخاب کنید.", show_alert=True)
                    await show_create_auth_method(query, context, pidx)
                    return
                st = await asyncio.to_thread(client.server_types.get_by_id, int(pending["server_type_id"]))
                location = await asyncio.to_thread(client.locations.get_by_id, int(pending["location_id"]))
                image = await asyncio.to_thread(client.images.get_by_id, int(pending["image_id"]))
                entry = server_type_location_entry(st, location.name) if st else None
                if not st or not location or not image:
                    await query.answer("اطلاعات ساخت ناقص است؛ دوباره شروع کنید.", show_alert=True)
                    return
                if not entry or getattr(entry, "available", None) is not True:
                    await query.answer("موجودی این پلن تمام شده؛ یک پلن دیگر انتخاب کنید.", show_alert=True)
                    await show_create_plans(query, context, pidx, location.id)
                    return
                await query.answer("در حال ساخت سرور...")
                await safe_edit(
                    query,
                    f"⏳ <b>در حال ساخت سرور</b>\n\n"
                    f"نام: <code>{escape(pending['name'])}</code>\n"
                    f"پلن: <code>{escape(st.name)}</code>\n"
                    f"Location: <code>{escape(location.name)}</code>\n\n"
                    "لطفاً صبر کنید؛ Allocation نهایی ممکن است کمی زمان ببرد.",
                )
                try:
                    create_kwargs = {
                        "name": pending["name"],
                        "server_type": st,
                        "image": image,
                        "location": location,
                        "start_after_create": True,
                        "public_net": ServerCreatePublicNetwork(
                            enable_ipv4=True,
                            enable_ipv6=bool(pending.get("ipv6", True)),
                        ),
                    }
                    if pending.get("auth_mode") == "ssh":
                        key_id = pending.get("ssh_key_id")
                        ssh_key = await asyncio.to_thread(client.ssh_keys.get_by_id, int(key_id)) if key_id else None
                        if not ssh_key:
                            await query.answer("SSH Key انتخاب‌شده دیگر موجود نیست.", show_alert=True)
                            await show_create_ssh_keys(query, context, pidx)
                            return
                        create_kwargs["ssh_keys"] = [ssh_key]
                    response = await asyncio.to_thread(client.servers.create, **create_kwargs)
                    await asyncio.to_thread(response.action.wait_until_finished)
                    for next_action in getattr(response, "next_actions", []) or []:
                        await asyncio.to_thread(next_action.wait_until_finished)
                    server = await asyncio.to_thread(client.servers.get_by_id, response.server.id)
                    if not server:
                        raise RuntimeError("سرور بعد از ساخت در API پیدا نشد")
                except Exception as exc:
                    log.exception("Server creation/allocation failed")
                    await safe_edit(
                        query,
                        f"❌ <b>ساخت سرور ناموفق بود.</b>\n\n"
                        f"Hetzner ممکن است بین Availability اولیه و Allocation نهایی ظرفیتش تمام شده باشد.\n\n"
                        f"<code>{escape(str(exc))}</code>",
                        InlineKeyboardMarkup(
                            [
                                [InlineKeyboardButton("🔄 انتخاب دوباره پلن", callback_data=f"newsv:loc:{pidx}:{location.id}")],
                                [InlineKeyboardButton("⬅️ برگشت به پروژه", callback_data=f"project:{pidx}")],
                            ]
                        ),
                    )
                    return
                root_password = getattr(response, "root_password", None)
                context.user_data.pop("server_create", None)
                context.user_data.pop("panel_chat_id", None)
                context.user_data.pop("panel_message_id", None)
                server_types, pricing = await asyncio.gather(
                    asyncio.to_thread(project["client"].server_types.get_all),
                    asyncio.to_thread(_fetch_project_pricing, project),
                )
                text = "✅ <b>سرور با موفقیت ساخته شد.</b>\n\n" + server_text(
                    server, project["name"], server_types, project, pricing
                )
                if pending.get("auth_mode") == "ssh":
                    text += f"\n\n🔑 ورود با SSH Key: <code>{escape(str(pending.get('ssh_key_name') or 'Selected key'))}</code>"
                elif root_password:
                    text += (
                        "\n\n🔐 <b>رمز root — فقط همین بار نمایش داده می‌شود:</b>\n"
                        f"<code>{escape(root_password)}</code>"
                    )
                await safe_edit(query, text, server_keyboard(pidx, server))
                return

            await query.answer("درخواست ساخت نامعتبر است.", show_alert=True)
            return

        if kind == "rzt":
            action = parts[1]
            if action == "pick":
                pidx, sid, stid = map(int, parts[2:5])
                project = get_project(pidx)
                client = project["client"]
                server = await asyncio.to_thread(client.servers.get_by_id, sid)
                st = await asyncio.to_thread(client.server_types.get_by_id, stid)
                if not server or not st:
                    await query.answer("سرور یا پلن پیدا نشد.", show_alert=True)
                    return
                await query.answer()
                current_disk = int(getattr(server, "primary_disk_size", 0) or getattr(server.server_type, "disk", 0) or 0)
                target_disk = int(getattr(st, "disk", 0) or 0)
                rows = [
                    [InlineKeyboardButton("✅ تغییر CPU/RAM — دیسک دست‌نخورده", callback_data=f"rzt:go0:{pidx}:{sid}:{stid}")],
                ]
                if target_disk > current_disk:
                    rows.append(
                        [InlineKeyboardButton(f"💽 ارتقای دیسک به {target_disk} GB", callback_data=f"rzt:go1:{pidx}:{sid}:{stid}")]
                    )
                rows.append([InlineKeyboardButton("⬅️ برگشت", callback_data=f"srv:resize:{pidx}:{sid}")])

                disk_text = (
                    f"دیسک فعلی: <b>{current_disk} GB</b> → دیسک پلن جدید: <b>{target_disk} GB</b>\n\n"
                    "⚠️ <b>هشدار دیسک:</b> اگر ارتقای دیسک را انتخاب کنید، افزایش فضای دیسک دائمی است؛ "
                    "بعداً نمی‌توان Disk را کوچک کرد و ممکن است امکان برگشت به بعضی پلن‌های کوچک‌تر را از دست بدهید."
                    if target_disk > current_disk
                    else f"دیسک فعلی: <b>{current_disk} GB</b> — برای این تغییر نیازی به ارتقای دیسک نیست."
                )

                await safe_edit(
                    query,
                    f"⚙️ <b>تأیید تغییر سایز</b>\n\n"
                    f"سرور: <b>{escape(server.name)}</b>\n"
                    f"از <code>{escape(server.server_type.name)}</code> به <code>{escape(st.name)}</code>\n"
                    f"منابع جدید: {st.cores} vCPU / {st.memory:g} GB RAM / {target_disk} GB\n\n"
                    f"{disk_text}",
                    InlineKeyboardMarkup(rows),
                )
            elif action in {"go0", "go1"}:
                pidx, sid, stid = map(int, parts[2:5])
                project = get_project(pidx)
                client = project["client"]
                server = await asyncio.to_thread(client.servers.get_by_id, sid)
                st = await asyncio.to_thread(client.server_types.get_by_id, stid)
                if not server or not st:
                    await query.answer("سرور یا پلن پیدا نشد.", show_alert=True)
                    return
                if server_type_availability(st, server_location(server)) is not True:
                    await query.answer("این پلن دیگر در Location سرور موجود نیست. لیست را بروزرسانی کنید.", show_alert=True)
                    return
                if server.status != "off":
                    await query.answer("برای اعمال تغییر سایز، ابتدا سرور را خاموش کنید.", show_alert=True)
                    return
                upgrade_disk = action == "go1"
                await query.answer("در حال تغییر سایز...")
                act = await asyncio.to_thread(server.change_type, st, upgrade_disk)
                await asyncio.to_thread(act.wait_until_finished)
                await show_server(query, pidx, sid, f"✅ پلن به <code>{escape(st.name)}</code> تغییر کرد.")
            return

        if kind == "fip":
            action = parts[1]
            pidx = int(parts[2])
            project = get_project(pidx)
            if not project:
                await query.answer("پروژه پیدا نشد.", show_alert=True)
                return
            client = project["client"]

            if action == "new":
                await query.answer()
                await safe_edit(
                    query,
                    f"🌐 <b>ساخت Floating IP — {escape(project['name'])}</b>\n\nنوع IP را انتخاب کنید:",
                    InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton("IPv4", callback_data=f"fip:type4:{pidx}"),
                                InlineKeyboardButton("IPv6", callback_data=f"fip:type6:{pidx}"),
                            ],
                            [InlineKeyboardButton("⬅️ برگشت", callback_data=f"fips:{pidx}")],
                        ]
                    ),
                )
                return

            if action in {"type4", "type6"}:
                ip_type = "ipv4" if action == "type4" else "ipv6"
                locations = await asyncio.to_thread(client.locations.get_all)
                context.user_data["fip_create"] = {"project": pidx, "type": ip_type}
                rows = [
                    [InlineKeyboardButton(f"📍 {loc.name} — {loc.city}", callback_data=f"fip:loc:{pidx}:{loc.id}")]
                    for loc in locations
                ]
                rows.append([InlineKeyboardButton("⬅️ برگشت", callback_data=f"fip:new:{pidx}")])
                await query.answer()
                await safe_edit(
                    query,
                    f"📍 <b>Home Location</b>\n\nنوع: <code>{ip_type}</code>\nموقعیت را انتخاب کنید:",
                    InlineKeyboardMarkup(rows),
                )
                return

            if action == "loc":
                loc_id = int(parts[3])
                pending = context.user_data.get("fip_create", {})
                pending.update({"project": pidx, "location": loc_id})
                context.user_data["fip_create"] = pending
                context.user_data["awaiting_text"] = "fip_name"
                context.user_data["panel_chat_id"] = query.message.chat_id
                context.user_data["panel_message_id"] = query.message.message_id
                await query.answer()
                await safe_edit(
                    query,
                    "✏️ <b>نام Floating IP</b>\n\n"
                    "نام دلخواه را به‌صورت پیام بفرستید.\n"
                    "مثال: <code>panel-prod</code>\n\n"
                    "بعد از دریافت نام، پیام شما پاک می‌شود و همین پنل بروزرسانی خواهد شد.",
                    InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ انصراف", callback_data=f"fips:{pidx}")]]),
                )
                return

            fid = int(parts[3]) if len(parts) > 3 else None
            fip = await asyncio.to_thread(client.floating_ips.get_by_id, fid) if fid else None
            if fid and not fip:
                await query.answer("Floating IP پیدا نشد.", show_alert=True)
                return

            if action == "open":
                await query.answer()
                await safe_edit(query, floating_text(fip, project["name"]), floating_keyboard(pidx, fip))
            elif action == "choose":
                await query.answer()
                await show_fip_server_choices(query, pidx, fid)
            elif action == "assign":
                sid = int(parts[4])
                server = await asyncio.to_thread(client.servers.get_by_id, sid)
                if not server:
                    await query.answer("سرور پیدا نشد.", show_alert=True)
                    return
                if fip.type == "ipv4" and not server_ipv4(server):
                    await query.answer("این سرور Primary IPv4 ندارد.", show_alert=True)
                    return
                if fip.type == "ipv6" and not server_ipv6(server):
                    await query.answer("این سرور Primary IPv6 ندارد.", show_alert=True)
                    return
                current_server = getattr(fip, "server", None)
                if current_server and getattr(current_server, "id", None) == sid:
                    await query.answer("این IP از قبل روی همین سرور است.", show_alert=True)
                    return
                await query.answer("در حال اتصال Floating IP...")
                if current_server:
                    old_name = getattr(current_server, "name", "سرور قبلی")
                    unassign_act = await asyncio.to_thread(fip.unassign)
                    await asyncio.to_thread(unassign_act.wait_until_finished)
                    fip = await asyncio.to_thread(client.floating_ips.get_by_id, fid)
                else:
                    old_name = None
                act = await asyncio.to_thread(fip.assign, server)
                await asyncio.to_thread(act.wait_until_finished)
                fip = await asyncio.to_thread(client.floating_ips.get_by_id, fid)
                add_cmd, _ = floating_commands(fip)
                notice = "✅ <b>اتصال در Hetzner انجام شد.</b>"
                if old_name:
                    notice = f"✅ IP از <b>{escape(str(old_name))}</b> به <b>{escape(server.name)}</b> منتقل شد."
                await safe_edit(
                    query,
                    floating_text(fip, project["name"])
                    + f"\n\n{notice}\n"
                    + "دستور اضافه‌کردن داخل Linux:\n"
                    + f"<pre>{escape(add_cmd)}</pre>\n"
                    + "⚠️ این دستور موقت است؛ برای ماندگاری بعد از reboot تنظیم Persistent لازم است.",
                    floating_keyboard(pidx, fip),
                )
            elif action == "unassign":
                old_server = getattr(getattr(fip, "server", None), "name", "سرور قبلی")
                _, del_cmd = floating_commands(fip)
                await query.answer("در حال جدا کردن Floating IP...")
                act = await asyncio.to_thread(fip.unassign)
                await asyncio.to_thread(act.wait_until_finished)
                fip = await asyncio.to_thread(client.floating_ips.get_by_id, fid)
                await safe_edit(
                    query,
                    floating_text(fip, project["name"])
                    + f"\n\n✅ از <b>{escape(str(old_server))}</b> جدا شد.\n"
                    + "در صورت نیاز روی سرور قبلی نیز حذف کنید:\n"
                    + f"<pre>{escape(del_cmd)}</pre>",
                    floating_keyboard(pidx, fip),
                )
            elif action == "cmd":
                add_cmd, del_cmd = floating_commands(fip)
                await query.answer()
                await safe_edit(
                    query,
                    floating_text(fip, project["name"])
                    + "\n\n📋 <b>اضافه کردن موقت:</b>\n"
                    + f"<pre>{escape(add_cmd)}</pre>\n"
                    + "📋 <b>حذف موقت:</b>\n"
                    + f"<pre>{escape(del_cmd)}</pre>\n"
                    + "⚠️ برای ماندگاری بعد از reboot باید تنظیم Persistent سیستم‌عامل انجام شود.",
                    floating_keyboard(pidx, fip),
                )
            elif action == "askdel":
                await query.answer()
                assigned = getattr(fip, "server", None)
                assigned_text = (
                    f"\nاین IP اکنون به <b>{escape(assigned.name)}</b> متصل است و قبل از حذف Unassign می‌شود."
                    if assigned
                    else ""
                )
                await safe_edit(
                    query,
                    f"⚠️ <b>حذف Floating IP</b>\n\n"
                    f"IP: <code>{escape(str(fip.ip))}</code>{assigned_text}\n\nادامه می‌دهید؟",
                    InlineKeyboardMarkup(
                        [
                            [InlineKeyboardButton("✅ بله، حذف شود", callback_data=f"fip:delete:{pidx}:{fid}")],
                            [InlineKeyboardButton("⬅️ انصراف", callback_data=f"fip:open:{pidx}:{fid}")],
                        ]
                    ),
                )
            elif action == "delete":
                ip_value = str(fip.ip)
                await query.answer("در حال حذف Floating IP...")
                if getattr(fip, "server", None):
                    act = await asyncio.to_thread(fip.unassign)
                    await asyncio.to_thread(act.wait_until_finished)
                    fip = await asyncio.to_thread(client.floating_ips.get_by_id, fid)
                await asyncio.to_thread(fip.delete)
                fips = await asyncio.to_thread(client.floating_ips.get_all)
                await safe_edit(
                    query,
                    f"✅ Floating IP <code>{escape(ip_value)}</code> حذف شد.\n\n" + floating_list_text(project, fips),
                    floating_list_keyboard(pidx, fips),
                )
            return

        await query.answer("درخواست نامعتبر است.", show_alert=True)
    except Exception as exc:
        log.exception("Callback failed: %s", data)
        text = str(exc)
        if len(text) > 180:
            text = text[:177] + "..."
        try:
            await query.answer(f"خطا: {text}", show_alert=True)
        except Exception:
            pass


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    awaiting = context.user_data.get("awaiting_text")
    if awaiting not in {"fip_name", "server_name", "auto_server_name"}:
        return
    message = update.effective_message
    name = (message.text or "").strip()

    if awaiting == "auto_server_name":
        pending = context.user_data.get("auto_create_pending", {})
        pidx = int(pending.get("project", -1))
        project = get_project(pidx)
        chat_id = context.user_data.get("panel_chat_id")
        message_id = context.user_data.get("panel_message_id")
        normalized = name.lower()
        try:
            await message.delete()
        except Exception:
            pass
        if not project or not valid_server_name(normalized):
            if chat_id and message_id:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=(
                        "❌ نام معتبر نیست. فقط حروف انگلیسی کوچک، عدد و خط تیره مجاز است؛ "
                        "نام نباید با خط تیره شروع یا تمام شود.\n\nنام را دوباره بفرستید."
                    ),
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ انصراف", callback_data="auto:show")]]),
                )
            return
        try:
            existing = await asyncio.to_thread(project["client"].servers.get_by_name, normalized)
            if existing:
                if chat_id and message_id:
                    await context.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        text=f"❌ سروری با نام <code>{escape(normalized)}</code> وجود دارد. نام دیگری بفرستید.",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ انصراف", callback_data="auto:show")]]),
                    )
                return
            pending.update({"name": normalized, "ipv6": True})
            context.user_data["auto_create_pending"] = pending
            context.user_data.pop("awaiting_text", None)
            if chat_id and message_id:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=(
                        "🌐 <b>تنظیم شبکه ساخت خودکار</b>\n\n"
                        f"نام: <code>{escape(normalized)}</code>\n"
                        "IPv4 همیشه فعال است. وضعیت IPv6 را انتخاب کنید:"
                    ),
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("✅ با IPv6", callback_data=f"auto:ip6on:{pidx}"),
                        InlineKeyboardButton("❌ بدون IPv6", callback_data=f"auto:ip6off:{pidx}"),
                    ]]),
                )
            return
        except Exception as exc:
            log.exception("Auto-create name flow failed")
            if chat_id and message_id:
                try:
                    await context.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        text=f"❌ خطا در ثبت نام سرور:\n<code>{escape(str(exc))}</code>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ برگشت", callback_data="auto:show")]]),
                    )
                except Exception:
                    pass
            await clear_text_flow(context)
            return

    if awaiting == "server_name":
        pending = context.user_data.get("server_create", {})
        pidx = int(pending.get("project", -1))
        project = get_project(pidx)
        chat_id = context.user_data.get("panel_chat_id")
        message_id = context.user_data.get("panel_message_id")
        normalized = name.lower()
        try:
            await message.delete()
        except Exception:
            pass
        if not project or not valid_server_name(normalized):
            if chat_id and message_id and project:
                try:
                    await context.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        text=(
                            "❌ نام سرور معتبر نیست.\n\n"
                            "فقط حروف انگلیسی کوچک، عدد و خط تیره مجاز است؛ نام نباید با خط تیره شروع یا تمام شود.\n"
                            "مثال: <code>panel-01</code>\n\n"
                            "نام را دوباره بفرستید."
                        ),
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ انصراف", callback_data=f"project:{pidx}")]]),
                    )
                except Exception:
                    pass
            return
        try:
            existing = await asyncio.to_thread(project["client"].servers.get_by_name, normalized)
            if existing:
                if chat_id and message_id:
                    await context.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        text=f"❌ سروری با نام <code>{escape(normalized)}</code> از قبل وجود دارد.\n\nنام دیگری بفرستید.",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ انصراف", callback_data=f"project:{pidx}")]]),
                    )
                return
            pending["name"] = normalized
            context.user_data["server_create"] = pending
            context.user_data.pop("awaiting_text", None)
            locations = await asyncio.to_thread(project["client"].locations.get_all)
            rows = [
                [InlineKeyboardButton(f"📍 {loc.name} — {loc.city}", callback_data=f"newsv:loc:{pidx}:{loc.id}")]
                for loc in locations
            ]
            rows.append([InlineKeyboardButton("⬅️ انصراف", callback_data=f"project:{pidx}")])
            if chat_id and message_id:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=f"➕ <b>ساخت سرور</b>\n\nنام: <code>{escape(normalized)}</code>\n\nLocation را انتخاب کنید:",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(rows),
                )
            return
        except Exception as exc:
            log.exception("Server create name flow failed")
            if chat_id and message_id:
                try:
                    await context.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        text=f"❌ خطا در آماده‌سازی ساخت سرور:\n<code>{escape(str(exc))}</code>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ برگشت", callback_data=f"project:{pidx}")]]),
                    )
                except Exception:
                    pass
            await clear_text_flow(context)
            return

    pending = context.user_data.get("fip_create", {})
    if not name or len(name) > 64:
        chat_id = context.user_data.get("panel_chat_id")
        message_id = context.user_data.get("panel_message_id")
        pidx = int(pending.get("project", -1))
        try:
            await message.delete()
        except Exception:
            pass
        if chat_id and message_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text="❌ نام باید بین 1 تا 64 کاراکتر باشد.\n\n✏️ نام Floating IP را دوباره بفرستید.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ انصراف", callback_data=f"fips:{pidx}")]]),
                )
            except Exception:
                pass
        return
    pidx = int(pending.get("project", -1))
    project = get_project(pidx)
    if not project:
        await clear_text_flow(context)
        return
    client = project["client"]
    chat_id = context.user_data.get("panel_chat_id")
    message_id = context.user_data.get("panel_message_id")
    try:
        existing = await asyncio.to_thread(client.floating_ips.get_by_name, name)
        if existing:
            raise ValueError("این نام قبلاً در پروژه استفاده شده است.")
        location = await asyncio.to_thread(client.locations.get_by_id, int(pending["location"]))
        response = await asyncio.to_thread(
            client.floating_ips.create,
            type=pending["type"],
            home_location=location,
            name=name,
            description=f"Managed by Telegram bot - {name}",
        )
        fip = response.floating_ip
        if getattr(response, "action", None):
            await asyncio.to_thread(response.action.wait_until_finished)
            fip = await asyncio.to_thread(client.floating_ips.get_by_id, fip.id)
        try:
            await message.delete()
        except Exception:
            pass
        if chat_id and message_id:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text="✅ Floating IP ساخته شد.\n\n" + floating_text(fip, project["name"]),
                parse_mode=ParseMode.HTML,
                reply_markup=floating_keyboard(pidx, fip),
                disable_web_page_preview=True,
            )
        else:
            await render_message(message, "✅ Floating IP ساخته شد.\n\n" + floating_text(fip, project["name"]), floating_keyboard(pidx, fip))
    except Exception as exc:
        log.exception("Floating IP create failed")
        try:
            await message.delete()
        except Exception:
            pass
        error_text = f"❌ ساخت Floating IP ناموفق بود:\n<code>{escape(str(exc))}</code>"
        if chat_id and message_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=error_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Floating IPها", callback_data=f"fips:{pidx}")]]),
                )
            except Exception:
                pass
    finally:
        await clear_text_flow(context)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    await clear_text_flow(context)
    await render_message(update.effective_message, await compact_overview_text(), main_keyboard())


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    await render_message(
        update.effective_message,
        "ℹ️ <b>راهنما</b>\n\n"
        "برای هزینه‌ها /cost و برای تنظیم ارسال ماهانه /reports را بزنید.\n"
        "از /start وارد پنل شوید. تمام صفحات بعدی در همان پیام باز می‌شوند.\n"
        "برای هر پروژه، سرورها در متن و دکمه انتخاب هر سرور زیر همان پیام هستند.",
        InlineKeyboardMarkup([[InlineKeyboardButton("📁 انتخاب پروژه", callback_data="projects")]]),
    )


async def cmd_servers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    await render_message(update.effective_message, "📁 پروژه را انتخاب کنید:", projects_keyboard())


async def cmd_floating(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    await render_message(update.effective_message, "📁 پروژه را برای Floating IP انتخاب کنید:", projects_keyboard())


async def cmd_traffic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    await render_message(
        update.effective_message,
        "📊 گزارش ترافیک را از پنل باز کنید:",
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📊 همه پروژه‌ها", callback_data="traffic:all")],
                [InlineKeyboardButton("📁 انتخاب پروژه", callback_data="projects")],
            ]
        ),
    )



async def cmd_cost(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    report, _ = await build_cost_report(datetime.now(ZoneInfo(BOT_TIMEZONE)), PROJECTS)
    await show_report(update.effective_message, report, "reports", edit=False)


async def cmd_reports(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    await clear_text_flow(context)
    await render_message(update.effective_message, *reports_panel(read_monthly()))


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    await update.effective_message.reply_text(
        f"شناسه عددی مجاز:\n<code>{update.effective_user.id}</code>", parse_mode=ParseMode.HTML
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    chat_id = context.user_data.get("panel_chat_id")
    message_id = context.user_data.get("panel_message_id")
    pending = context.user_data.get("fip_create", {})
    pidx = int(pending.get("project", -1)) if pending else -1
    await clear_text_flow(context)
    try:
        await update.effective_message.delete()
    except Exception:
        pass
    if chat_id and message_id and get_project(pidx):
        project = get_project(pidx)
        fips = await asyncio.to_thread(project["client"].floating_ips.get_all)
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=floating_list_text(project, fips),
                parse_mode=ParseMode.HTML,
                reply_markup=floating_list_keyboard(pidx, fips),
            )
            return
        except Exception:
            pass
    await render_message(update.effective_message, "✅ عملیات جاری لغو شد.", main_keyboard())


def read_alert_state() -> dict:
    try:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        log.exception("Could not read traffic alert state")
    return {}


def write_alert_state(state: dict) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception:
        log.exception("Could not write traffic alert state")


def reached_threshold(used_tb: float) -> int | None:
    reached = None
    for threshold in TRAFFIC_ALERT_TB:
        if used_tb >= threshold:
            reached = int(threshold)
    return reached


def threshold_icon(threshold: int) -> str:
    if threshold >= 20:
        return "🛑"
    if threshold >= 19:
        return "🚨"
    return "⚠️"


async def traffic_alert_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if not ALLOWED_USER_ID:
        return
    tz = ZoneInfo(BOT_TIMEZONE)
    today = datetime.now(tz).date().isoformat()
    state = read_alert_state()
    if state.get("last_alert_date") == today:
        return

    warnings = []
    for project in PROJECTS:
        try:
            servers = await asyncio.to_thread(project["client"].servers.get_all)
        except Exception:
            log.exception("Traffic check failed for project %s", project["name"])
            continue
        for server in servers:
            used = traffic_tb(server)
            threshold = reached_threshold(used)
            if threshold is None:
                continue
            included = included_tb(server)
            remaining = max(20.0 - used, 0.0)
            warnings.append(
                "\n".join(
                    [
                        f"{threshold_icon(threshold)} <b>{escape(server.name)}</b>",
                        f"📁 پروژه: {escape(project['name'])}",
                        f"مصرف خروجی: <b>{used:.2f} TB</b>",
                        f"آستانه ردشده: <b>{threshold} TB</b>",
                        (f"سقف گزارش‌شده Hetzner: <b>{included:.2f} TB</b>" if included else "سقف مدنظر: <b>20 TB</b>"),
                        f"تا 20 TB: <b>{remaining:.2f} TB</b>",
                    ]
                )
            )

    if warnings:
        text = (
            "⚠️ <b>هشدار ترافیک Hetzner</b>\n"
            "بررسی شبانه انجام شد. سرورهای زیر به محدوده هشدار رسیده‌اند:\n\n"
            + "\n\n──────────\n\n".join(warnings)
        )
        for page in report_pages(text):
            await context.bot.send_message(chat_id=int(ALLOWED_USER_ID), text=page, parse_mode=ParseMode.HTML)
        state["last_alert_date"] = today
        write_alert_state(state)




def read_auto_create_state() -> dict:
    try:
        if AUTO_CREATE_STATE_FILE.exists():
            state = json.loads(AUTO_CREATE_STATE_FILE.read_text(encoding="utf-8"))
            return state if isinstance(state, dict) else {}
    except Exception:
        log.exception("Could not read auto create state")
    return {}


def write_auto_create_state(state: dict) -> None:
    try:
        AUTO_CREATE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = AUTO_CREATE_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(AUTO_CREATE_STATE_FILE)
    except Exception:
        log.exception("Could not write auto create state")
        raise


async def auto_create_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Independent Cost-Optimized reservation watcher. It does not depend on availability monitor."""
    if not ALLOWED_USER_ID:
        return
    state = read_auto_create_state()
    request = state.get("request")
    if not isinstance(request, dict) or state.get("status") == "cancelled":
        return
    now_text = datetime.now(timezone.utc).isoformat()
    if state.get("created") or state.get("status") == "created":
        if state.get("notified"):
            return
        try:
            project = get_project(int(request["project"]))
            if not project:
                return
            server = None
            if state.get("server_id") is not None:
                server = await asyncio.to_thread(project["client"].servers.get_by_id, int(state["server_id"]))
            if not server:
                server = await asyncio.to_thread(project["client"].servers.get_by_name, request["name"])
            if not server:
                return
            await context.bot.send_message(
                chat_id=int(ALLOWED_USER_ID),
                text=(
                    "✅ <b>ساخت خودکار قبلاً تکمیل شده است.</b>\n\n"
                    f"🖥 <b>{escape(server.name)}</b>\n"
                    f"💸 پلن: <code>{escape(str(request.get('server_type', '—')))}</code>\n"
                    f"📍 <code>{escape(str(request.get('location', '—')))}</code>"
                ),
                parse_mode=ParseMode.HTML,
            )
            state["notified"] = True
            state.pop("notification_error", None)
            write_auto_create_state(state)
        except Exception as exc:
            state["notification_error"] = str(exc)[:500]
            write_auto_create_state(state)
            log.exception("Auto create completion notification failed")
        return
    try:
        project = get_project(int(request["project"]))
        if not project:
            raise ValueError("پروژه سفارش دیگر در تنظیمات وجود ندارد")
        client = project["client"]
        existing = await asyncio.to_thread(client.servers.get_by_name, request["name"])
        if existing:
            state.update({
                "status": "created",
                "created": True,
                "server_id": existing.id,
                "created_at": state.get("created_at") or now_text,
                "last_checked_at": now_text,
                "last_error": None,
            })
            write_auto_create_state(state)
            if not state.get("notified"):
                await context.bot.send_message(
                    chat_id=int(ALLOWED_USER_ID),
                    text=(
                        "✅ <b>سفارش ساخت خودکار تکمیل است.</b>\n\n"
                        f"🖥 <b>{escape(existing.name)}</b>\n"
                        f"💸 پلن: <code>{escape(str(getattr(existing.server_type, 'name', request.get('server_type', '—'))))}</code>\n"
                        f"📍 <code>{escape(server_location(existing))}</code>"
                    ),
                    parse_mode=ParseMode.HTML,
                )
                state["notified"] = True
                write_auto_create_state(state)
            return

        types = await asyncio.to_thread(project["client"].server_types.get_all)
        st = next(
            (
                x for x in types
                if getattr(x, "id", None) == request.get("server_type_id")
                or getattr(x, "name", None) == request.get("server_type")
            ),
            None,
        )
        if not st:
            raise ValueError("پلن انتخاب‌شده دیگر در API وجود ندارد")
        loc = None
        if request.get("location_id") is not None:
            loc = await asyncio.to_thread(client.locations.get_by_id, int(request["location_id"]))
        if not loc:
            loc = await asyncio.to_thread(client.locations.get_by_name, request["location"])
        if not loc:
            raise ValueError("Location انتخاب‌شده دیگر در API وجود ندارد")
        entry = server_type_location_entry(st, loc.name)
        state["last_checked_at"] = now_text
        if not entry or getattr(entry, "deprecation", None) is not None:
            raise ValueError("پلن انتخاب‌شده دیگر در این Location قابل سفارش نیست")
        if getattr(entry, "available", None) is not True:
            state["status"] = "pending"
            write_auto_create_state(state)
            return

        images = await asyncio.to_thread(
            client.images.get_all,
            type=["system"],
            architecture=[st.architecture],
            include_deprecated=False,
        )
        image = latest_ubuntu_image(images)
        if not image:
            raise ValueError("Ubuntu 24.04 سازگار با معماری پلن پیدا نشد")

        create_kwargs = {
            "name": request["name"],
            "server_type": st,
            "image": image,
            "location": loc,
            "start_after_create": True,
            "public_net": ServerCreatePublicNetwork(
                enable_ipv4=True,
                enable_ipv6=bool(request.get("ipv6", True)),
            ),
        }
        if request.get("auth_mode") == "ssh":
            key_id = request.get("ssh_key_id")
            ssh_key = await asyncio.to_thread(client.ssh_keys.get_by_id, int(key_id)) if key_id else None
            if not ssh_key:
                raise ValueError("SSH Key انتخاب‌شده حذف شده یا در دسترس نیست")
            create_kwargs["ssh_keys"] = [ssh_key]

        state["status"] = "creating"
        state["attempts"] = int(state.get("attempts", 0)) + 1
        state["last_error"] = None
        write_auto_create_state(state)
        result = await asyncio.to_thread(client.servers.create, **create_kwargs)
        await asyncio.to_thread(result.action.wait_until_finished)
        for next_action in getattr(result, "next_actions", []) or []:
            await asyncio.to_thread(next_action.wait_until_finished)
        server = await asyncio.to_thread(client.servers.get_by_id, result.server.id)
        if not server:
            raise RuntimeError("سرور پس از ساخت در API پیدا نشد")
        state.update({
            "created": True,
            "status": "created",
            "server_id": server.id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_error": None,
        })
        write_auto_create_state(state)
        auth_line = (
            f"🔑 SSH Key: <code>{escape(str(request.get('ssh_key_name', '—')))}</code>"
            if request.get("auth_mode") == "ssh"
            else "🔐 ورود با رمز root خودکار"
        )
        root_password = getattr(result, "root_password", None)
        if root_password:
            auth_line += f"\n🔐 <b>رمز root — فقط همین بار:</b>\n<code>{escape(root_password)}</code>"
        await context.bot.send_message(
            chat_id=int(ALLOWED_USER_ID),
            text=(f"✅ <b>ساخت خودکار انجام شد</b>\n\n🖥 <b>{escape(server.name)}</b>\n"
                  f"💸 پلن: <code>{escape(st.name)}</code>\n📍 <code>{escape(loc.name)}</code>\n"
                  f"IPv4: <code>{escape(str(server_ipv4(server) or 'ندارد'))}</code>\n"
                  f"IPv6: <code>{escape(str(server_ipv6(server) or 'ندارد'))}</code>\n{auth_line}"),
            parse_mode=ParseMode.HTML)
        state["notified"] = True
        write_auto_create_state(state)
    except Exception as exc:
        log.exception("Auto create failed")
        state["status"] = "created" if state.get("created") else "pending"
        state["last_checked_at"] = now_text
        if state.get("created"):
            state["notification_error"] = str(exc)[:500]
        else:
            state["last_error"] = str(exc)[:500]
        write_auto_create_state(state)


def read_availability_state() -> dict:
    try:
        state = json.loads(AVAILABILITY_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("Expected an availability state object")
        return state
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.exception("Could not read Cost-Optimized availability state")
        raise


def write_availability_state(state: dict) -> None:
    AVAILABILITY_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = AVAILABILITY_STATE_FILE.with_name(f"{AVAILABILITY_STATE_FILE.name}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(AVAILABILITY_STATE_FILE)


async def cost_optimized_availability_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    state = read_availability_state()
    if not ALLOWED_USER_ID or not state.get("enabled", True):
        return
    if not (state.get("tracked_pairs") or state.get("tracked_plans")):
        return
    try:
        _, plans = await fetch_cost_optimized_types()
    except RuntimeError:
        log.exception("Cost-Optimized availability job failed")
        return

    async with _COST_MONITOR_LOCK:
        # Read again after the API request so a plan disabled meanwhile cannot trigger an alert.
        state = read_availability_state()
        if not state.get("enabled", True):
            return
        catalog = cost_plans_by_location(plans)
        if migrate_cost_alerts(state, catalog):
            write_availability_state(state)
        tracked = set(state.get("tracked_pairs", []))
        if not tracked:
            return
        previous = set(state.get("notified_pairs", []))
        notified = previous.copy()
        new_stock = []
        for location, entries in sorted(catalog.items()):
            for plan, available in entries:
                pair = f"{location}|{plan.name}"
                if pair not in tracked:
                    continue
                if available is False:
                    notified.discard(pair)
                elif available is True and pair not in previous:
                    line = (
                        f"📍 <code>{escape(location)}</code> · "
                        f"<b>{escape(plan.name.upper())}</b> · {plan.cores or '—'} vCPU / {plan.memory or 0:g} GB"
                    )
                    new_stock.append((pair, line))

        if notified != previous:
            state["notified_pairs"] = sorted(notified)
            write_availability_state(state)

        # Keep each message within the Telegram length limit and persist only successful batches.
        for start in range(0, len(new_stock), 25):
            batch = new_stock[start:start + 25]
            await context.bot.send_message(
                chat_id=int(ALLOWED_USER_ID),
                text="🔔 <b>موجودی جدید Cost-Optimized</b>\n\n" + "\n".join(line for _, line in batch),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💸 موجودی Cost-Optimized", callback_data="cheap:show")]]),
            )
            notified.update(pair for pair, _ in batch)
            state["notified_pairs"] = sorted(notified)
            write_availability_state(state)


def parse_job_time() -> time:
    try:
        hour, minute = [int(x) for x in TRAFFIC_CHECK_TIME.split(":", 1)]
        return time(hour=hour, minute=minute, tzinfo=ZoneInfo(BOT_TIMEZONE))
    except Exception as exc:
        raise SystemExit(f"Invalid TRAFFIC_CHECK_TIME/BOT_TIMEZONE: {exc}") from exc


def installed_release_version() -> str:
    try:
        return RELEASE_VERSION_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return BOT_VERSION


def validate_config() -> None:
    missing = []
    if not TELEGRAM_TOKEN:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not ALLOWED_USER_ID or not ALLOWED_USER_ID.isdigit():
        missing.append("ALLOWED_USER_ID (numeric)")
    if not PROJECTS:
        missing.append("HETZNER_PROJECTS_B64 or HETZNER_API_TOKEN")
    if CHEAP_CHECK_HOURS <= 0:
        missing.append("CHEAP_CHECK_HOURS (> 0)")
    if AUTO_CREATE_CHECK_MINUTES <= 0:
        missing.append("AUTO_CREATE_CHECK_MINUTES (> 0)")
    if PRICE_CACHE_TTL_SECONDS < 0:
        missing.append("PRICE_CACHE_TTL_SECONDS (>= 0)")
    if missing:
        raise SystemExit("Missing/invalid configuration: " + ", ".join(missing))
    installed = installed_release_version()
    if installed != BOT_VERSION:
        log.warning("Release file version %s does not match bot version %s", installed, BOT_VERSION)


if __name__ == "__main__":
    validate_config()
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).post_init(recover_pending_ipv4_swaps).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("servers", cmd_servers))
    app.add_handler(CommandHandler("traffic", cmd_traffic))
    app.add_handler(CommandHandler("reports", cmd_reports))
    app.add_handler(CommandHandler("cost", cmd_cost))
    app.add_handler(CommandHandler("floating", cmd_floating))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    app.job_queue.run_repeating(monthly_job, interval=60, first=5, name="monthly-project-cost",
                                job_kwargs={"max_instances": 1, "coalesce": True})
    app.job_queue.run_daily(traffic_alert_job, time=parse_job_time(), name="nightly-traffic-alert")
    app.job_queue.run_repeating(
        cost_optimized_availability_job,
        interval=CHEAP_CHECK_HOURS * 3600,
        first=30,
        name="cost-optimized-availability",
    )
    app.job_queue.run_repeating(
        auto_create_job,
        interval=AUTO_CREATE_CHECK_MINUTES * 60,
        first=60,
        name="cost-auto-create",
    )
    print(f"Hetzner Telegram Bot v{BOT_VERSION} is running with {len(PROJECTS)} project(s)...")
    app.run_polling(drop_pending_updates=True)
