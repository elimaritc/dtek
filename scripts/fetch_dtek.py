import json
import os
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright

URL = "https://www.dtek-dnem.com.ua/ua/shutdowns"
ROOT = Path(__file__).resolve().parent.parent
ADDRESSES_FILE = ROOT / "addresses.json"
OUT_FILE = ROOT / "data" / "schedule.json"


def classify_cell(cls: str) -> str:
    cls = (cls or "").lower()
    if "cell-scheduled" in cls and "maybe" not in cls:
        return "off"
    if "cell-first-half" in cls:
        return "first30"
    if "cell-second-half" in cls:
        return "second30"
    return "on"


def parse_table(page):
    rows = page.locator(".discon-fact-table.active table tbody tr")
    if rows.count() == 0:
        return None
    cells = rows.first.locator("td")
    if cells.count() < 24:
        return None
    start_idx = cells.count() - 24
    return [classify_cell(cells.nth(start_idx + i).get_attribute("class")) for i in range(24)]


def select_autocomplete(page, input_selector: str, value: str):
    inp = page.locator(input_selector)
    inp.click()
    inp.fill("")
    inp.type(value, delay=40)
    page.wait_for_timeout(1200)
    option = page.locator(f"{input_selector} + div .autocomplete-item, .autocomplete-list div").filter(has_text=value).first
    if option.count() > 0:
        option.click()
    else:
        inp.press("ArrowDown")
        inp.press("Enter")
    page.wait_for_timeout(1200)


def format_intervals(slots):
    halfs = []
    for s in slots:
        halfs.extend([0, 0] if s == "on" else [1, 1] if s == "off" else [1, 0] if s == "first30" else [0, 1])
    res, start = [], None
    fmt = lambda idx: f"{idx // 2:02d}:{'30' if idx % 2 else '00'}"
    for i in range(49):
        if i < 48 and halfs[i] == 1 and start is None:
            start = i
        if (i == 48 or halfs[i] == 0) and start is not None:
            res.append(f"{fmt(start)}–{fmt(i)}")
            start = None
    return ", ".join(res) if res else "отключений нет"


def maybe_notify_telegram(new_data, old_data):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    lines = [f"⚡ Обновление графиков ДТЭК ({new_data['generated_at']})"]
    changed = False
    for k, item in new_data["addresses"].items():
        old_item = (old_data or {}).get("addresses", {}).get(k, {})
        if item.get("today") != old_item.get("today") or item.get("tomorrow") != old_item.get("tomorrow"):
            changed = True
        today_str = format_intervals(item["today"]) if item.get("today") else "нет данных"
        tom_str = format_intervals(item["tomorrow"]) if item.get("tomorrow") else "еще нет"
        lines.append(f"\n🏠 {item['label']}\nСегодня ({item['today_date']}): {today_str}\nЗавтра ({item['tomorrow_date']}): {tom_str}")
    if not changed and old_data:
        return
    body = json.dumps({"chat_id": chat_id, "text": "\n".join(lines)}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=15)


def main():
    addresses = json.loads(ADDRESSES_FILE.read_text(encoding="utf-8"))
    old_data = json.loads(OUT_FILE.read_text(encoding="utf-8")) if OUT_FILE.exists() else None
    kyiv_now = datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y %H:%M")
    result = {"generated_at": kyiv_now, "addresses": {}}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(locale="uk-UA")
        page.goto(URL, wait_until="networkidle", timeout=60000)

        for addr in addresses:
            select_autocomplete(page, "#city", addr["city"])
            select_autocomplete(page, "#street", addr["street"])
            select_autocomplete(page, "#house_num", addr["house"])
            page.wait_for_timeout(1500)

            status_el = page.locator("#showCurOutage, .m-attention").first
            status_text = status_el.inner_text().strip() if status_el.count() else ""
            upd_el = page.locator(".discon-fact-info-text, .update").first
            sched_upd = upd_el.inner_text().strip() if upd_el.count() else kyiv_now

            tabs = page.locator(".dates .date")
            today_date = tabs.nth(0).inner_text().strip() if tabs.count() > 0 else ""
            tomorrow_date = tabs.nth(1).inner_text().strip() if tabs.count() > 1 else ""

            if tabs.count() > 0:
                tabs.nth(0).click()
                page.wait_for_timeout(500)
            today_slots = parse_table(page)

            tomorrow_slots = None
            tomorrow_note = "Інформація від НЕК «Укренерго» про обмеження на наступний день ще не надходила."
            if tabs.count() > 1:
                tabs.nth(1).click()
                page.wait_for_timeout(500)
                tomorrow_slots = parse_table(page)

            result["addresses"][addr["id"]] = {
                "label": addr["label"],
                "full_address": f"{addr['city']}, {addr['street']}, {addr['house']}",
                "status_text": status_text,
                "status_updated": kyiv_now,
                "schedule_updated": sched_upd,
                "today_date": today_date,
                "tomorrow_date": tomorrow_date,
                "today": today_slots,
                "tomorrow": tomorrow_slots,
                "tomorrow_note": tomorrow_note,
            }
        browser.close()

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    maybe_notify_telegram(result, old_data)


if __name__ == "__main__":
    main()
