import json
import os
import re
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


def dismiss_modals(page):
    for sel in [".modal__close", "button.modal__close", ".m-attention__close", "button[aria-label='Close']"]:
        btn = page.locator(sel).first
        if btn.count() > 0 and btn.is_visible():
            try:
                btn.click(timeout=1500)
                page.wait_for_timeout(300)
            except Exception:
                pass


def select_autocomplete(page, input_selector: str, value: str, exact_match: bool = False) -> bool:
    inp = page.locator(input_selector).first
    if inp.count() == 0:
        return False
    for _ in range(15):
        if not inp.is_disabled():
            break
        page.wait_for_timeout(500)
    if inp.is_disabled():
        return False

    inp.click()
    inp.fill("")
    inp.type(value, delay=50)

    container = inp.locator("xpath=..")
    list_items = container.locator(".autocomplete-item, [id$='autocomplete-list'] > div, .autocomplete-list div")
    target = value.strip().lower()

    for _ in range(16):
        page.wait_for_timeout(500)
        count = list_items.count()
        for i in range(min(count, 60)):
            item = list_items.nth(i)
            try:
                if not item.is_visible():
                    continue
                txt = (item.inner_text() or "").strip()
                if not txt:
                    continue
                low = txt.lower()
                if (exact_match and low == target) or (not exact_match and target in low):
                    item.click()
                    page.wait_for_timeout(1200)
                    return True
            except Exception:
                continue

    return False


def extract_status_box(page, fallback_time: str):
    raw = ""
    candidates = [
        "#showCurOutage.active",
        "#showCurOutage",
        ".m-attention.active",
        "div:has-text('Р”Р°С‚Р° РѕРЅРѕРІР»РµРЅРЅСЏ С–РЅС„РѕСЂРјР°С†С–С—')",
    ]
    for sel in candidates:
        loc = page.locator(sel)
        for i in range(min(loc.count(), 10)):
            el = loc.nth(i)
            try:
                if not el.is_visible():
                    continue
                txt = (el.inner_text() or "").strip()
                if txt and ("Р”Р°С‚Р° РѕРЅРѕРІР»РµРЅРЅСЏ С–РЅС„РѕСЂРјР°С†С–С—" in txt or "РІС–РґСЃСѓС‚РЅСЏ РµР»РµРєС‚СЂРѕРµРЅРµСЂРіС–СЏ" in txt or "РІС–РґСЃСѓС‚РЅС” СЃРІС–С‚Р»Рѕ" in txt):
                    if len(txt) < 1200:
                        raw = txt
                        break
            except Exception:
                continue
        if raw:
            break

    if not raw:
        return "РЎС‚Р°С‚СѓСЃ РЅРµРґРѕСЃС‚СѓРїРµРЅ", fallback_time

    status_updated = fallback_time
    lines = []
    for line in raw.splitlines():
        clean = line.strip()
        if not clean:
            continue
        m = re.search(r"Р”Р°С‚Р° РѕРЅРѕРІР»РµРЅРЅСЏ С–РЅС„РѕСЂРјР°С†С–С—\s*[вЂ”вЂ“-]\s*(.+)", clean)
        if m:
            status_updated = m.group(1).strip()
            continue
        lines.append(clean)

    html_text = "<br>".join(lines) if lines else raw
    return html_text, status_updated


def clean_date_label(raw: str) -> str:
    txt = (raw or "").strip()
    txt = re.sub(r"^(РЅР°\s+СЃСЊРѕРіРѕРґРЅС–|РЅР°\s+Р·Р°РІС‚СЂР°)\s*", "", txt, flags=re.IGNORECASE)
    return txt.strip()


def clean_schedule_updated(raw: str, fallback: str) -> str:
    m = re.search(r"\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}", raw or "")
    return m.group(0) if m else fallback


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
            res.append(f"{fmt(start)}вЂ“{fmt(i)}")
            start = None
    return ", ".join(res) if res else "РѕС‚РєР»СЋС‡РµРЅРёР№ РЅРµС‚"


def maybe_notify_telegram(new_data, old_data):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    lines = [f"РћР±РЅРѕРІР»РµРЅРёРµ РіСЂР°С„РёРєРѕРІ Р”РўР­Рљ ({new_data['generated_at']})"]
    changed = False
    for k, item in new_data["addresses"].items():
        old_item = (old_data or {}).get("addresses", {}).get(k, {})
        if item.get("today") != old_item.get("today") or item.get("tomorrow") != old_item.get("tomorrow"):
            changed = True
        if item.get("not_in_shutdowns"):
            today_str = "РѕС‚РєР»СЋС‡РµРЅРёР№ РЅРµС‚ (Р°РґСЂРµСЃ РѕС‚СЃСѓС‚СЃС‚РІСѓРµС‚ РІ СЃРїРёСЃРєРµ РѕС‚РєР»СЋС‡РµРЅРёР№)"
            tom_str = "РѕС‚РєР»СЋС‡РµРЅРёР№ РЅРµС‚"
        else:
            today_str = format_intervals(item["today"]) if item.get("today") else "РЅРµС‚ РґР°РЅРЅС‹С…"
            tom_str = format_intervals(item["tomorrow"]) if item.get("tomorrow") else "РµС‰Рµ РЅРµС‚"
        lines.append(f"\n{item['label']}\nРЎРµРіРѕРґРЅСЏ ({item['today_date']}): {today_str}\nР—Р°РІС‚СЂР° ({item['tomorrow_date']}): {tom_str}")
    if not changed and old_data:
        return
    body = json.dumps({"chat_id": chat_id, "text": "\n".join(lines)}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=15)


def make_no_outage_entry(addr, kyiv_now, today_date="", tomorrow_date=""):
    return {
        "label": addr["label"],
        "full_address": f"{addr['city']}, {addr['street']}, {addr['house']}",
        "not_in_shutdowns": True,
        "status_text": "РђРґСЂРµСЃР° РІС–РґСЃСѓС‚РЅСЏ Сѓ СЃРїРёСЃРєСѓ РІС–РґРєР»СЋС‡РµРЅСЊ РЅР° СЃР°Р№С‚С– Р”РўР•Рљ вЂ” РЅР° РґР°РЅРёР№ РјРѕРјРµРЅС‚ РІС–РґРєР»СЋС‡РµРЅСЊ РЅРµРјР°С” (СЃРІС–С‚Р»Рѕ С”).",
        "status_updated": kyiv_now,
        "schedule_updated": kyiv_now,
        "today_date": today_date,
        "tomorrow_date": tomorrow_date,
        "today": ["on"] * 24,
        "tomorrow": None,
        "tomorrow_note": "Р’С–РґРєР»СЋС‡РµРЅСЊ РЅРµ Р·Р°РїР»Р°РЅРѕРІР°РЅРѕ.",
    }


def main():
    addresses = json.loads(ADDRESSES_FILE.read_text(encoding="utf-8"))
    old_data = json.loads(OUT_FILE.read_text(encoding="utf-8")) if OUT_FILE.exists() else None
    old_addrs = (old_data or {}).get("addresses", {})
    kyiv_now = datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y %H:%M")
    result = {"generated_at": kyiv_now, "addresses": {}}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(locale="uk-UA")

        for addr in addresses:
            aid = addr["id"]
            try:
                print(f"Checking: {aid} ({addr['city']}, {addr['street']}, {addr['house']})")
                page.goto(URL, wait_until="networkidle", timeout=60000)
                page.wait_for_timeout(1200)
                dismiss_modals(page)

                ok_city = select_autocomplete(page, "#city", addr["city"], exact_match=False)
                if not ok_city:
                    print("  -> City load timeout, keeping previous data")
                    result["addresses"][aid] = old_addrs.get(aid) or make_no_outage_entry(addr, kyiv_now)
                    continue

                ok_street = select_autocomplete(page, "#street", addr["street"], exact_match=False)
                if not ok_street:
                    print("  -> Street load timeout, keeping previous data")
                    result["addresses"][aid] = old_addrs.get(aid) or make_no_outage_entry(addr, kyiv_now)
                    continue

                ok_house = select_autocomplete(page, "#house_num", addr["house"], exact_match=True)
                if not ok_house:
                    print("  -> House not in DTEK shutdown list")
                    result["addresses"][aid] = make_no_outage_entry(addr, kyiv_now)
                    continue

                page.wait_for_timeout(2000)
                status_text, status_updated = extract_status_box(page, kyiv_now)

                upd_el = page.locator(".discon-fact-info-text, .update").first
                raw_upd = upd_el.inner_text().strip() if upd_el.count() else ""
                sched_upd = clean_schedule_updated(raw_upd, kyiv_now)

                tabs = page.locator(".dates .date")
                today_date = clean_date_label(tabs.nth(0).inner_text()) if tabs.count() > 0 else ""
                tomorrow_date = clean_date_label(tabs.nth(1).inner_text()) if tabs.count() > 1 else ""

                if tabs.count() > 0:
                    tabs.nth(0).click()
                    page.wait_for_timeout(600)
                today_slots = parse_table(page)

                if not today_slots:
                    print("  -> No schedule table rendered")
                    result["addresses"][aid] = make_no_outage_entry(addr, kyiv_now, today_date, tomorrow_date)
                    continue

                tomorrow_slots = None
                if tabs.count() > 1:
                    tabs.nth(1).click()
                    page.wait_for_timeout(600)
                    tomorrow_slots = parse_table(page)

                print(f"  -> Parsed OK: today={format_intervals(today_slots)} | status={status_updated}")
                result["addresses"][aid] = {
                    "label": addr["label"],
                    "full_address": f"{addr['city']}, {addr['street']}, {addr['house']}",
                    "not_in_shutdowns": False,
                    "status_text": status_text,
                    "status_updated": status_updated,
                    "schedule_updated": sched_upd,
                    "today_date": today_date,
                    "tomorrow_date": tomorrow_date,
                    "today": today_slots,
                    "tomorrow": tomorrow_slots,
                    "tomorrow_note": "Р†РЅС„РѕСЂРјР°С†С–СЏ РІС–Рґ РќР•Рљ В«РЈРєСЂРµРЅРµСЂРіРѕВ» РїСЂРѕ РѕР±РјРµР¶РµРЅРЅСЏ РЅР° РЅР°СЃС‚СѓРїРЅРёР№ РґРµРЅСЊ С‰Рµ РЅРµ РЅР°РґС…РѕРґРёР»Р°.",
                }
            except Exception as exc:
                print(f"  -> Error for {aid}: {exc}, keeping previous data")
                result["addresses"][aid] = old_addrs.get(aid) or make_no_outage_entry(addr, kyiv_now)

        browser.close()

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    maybe_notify_telegram(result, old_data)


if __name__ == "__main__":
    main()
