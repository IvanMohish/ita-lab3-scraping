"""
ЛР3. UI-скрапінг динамічних вебзастосунків (SPA) без API.
Варіант 10: каталог побутової техніки — холодильники (Rozetka, bt.rozetka.com.ua).
Обов'язкові поля: Назва товару, Клас енергоефективності, Гарантія, Поточна ціна.
Артефакт: appliances.csv

Архітектура (див. звіт):
  1. Headless Chromium + блокування важких ресурсів (route.abort для image/media/font).
  2. Network Interception: слухач page.on("response") перехоплює JSON внутрішнього API
     каталогу  common-api.rozetka.com.ua/v1/api/pages/catalog/category  (назва, ціна, клас енергоспоживання),
     який сайт викликає під час довантаження товарів кнопкою «Показати ще».
  3. Пагінація: клік по «Показати ще» через локатор Playwright (Auto-waiting / Actionability checks).
  4. Гарантія є лише в характеристиках товару. Їх віддає внутрішній API
     product-api.rozetka.com.ua/v4/goods/get-characteristic ; скрипт викликає його з контексту сторінки
     (як це робить фронтенд), а той самий слухач перехоплює відповіді.
     Якщо API недоступне — запасний шлях: сторінка товару + семантичний локатор <dt>Гарантія</dt><dd>…</dd>.
  5. Очищення, усунення дублікатів (pandas) і запис CSV (utf-8-sig для Excel).

Автор: Могіш Іван Васильович, ІСТ-41.
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import pandas as pd
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Response, Route, sync_playwright
from playwright.sync_api import TimeoutError  # системний виняток: тайм-аут мережі / очікування

# ---------------------------------------------------------------------------
# Налаштування
# ---------------------------------------------------------------------------
START_URL = "https://bt.rozetka.com.ua/ua/refrigerators/c80125/"
CATALOG_API_PATTERN = "common-api.rozetka.com.ua/v1/api/pages/catalog/category"   # патерн з DevTools
CATALOG_API_PATH = "/v1/api/pages/catalog/category"   # точний шлях: не плутати з .../category/filters
CHAR_API_PATTERN = "product-api.rozetka.com.ua/v4/goods/get-characteristic"        # патерн з DevTools
CHAR_API_URL = ("https://product-api.rozetka.com.ua/v4/goods/get-characteristic"
                "?front-type=xl&country=UA&lang=ua&goodsId={goods_id}")
CATALOG_API_URL = ("https://common-api.rozetka.com.ua/v1/api/pages/catalog/category"
                   "?country=UA&lang=ua&filterOptionsLazy=true&platform=desktop&url={page_url}")
TARGET_CSV = "appliances.csv"

# Фіксований перелік стовпців CSV (табл. 3.1, варіант 10) + службові id і посилання
CSV_COLUMNS = ["id", "Назва товару", "Клас енергоефективності", "Гарантія", "Поточна ціна, грн", "Посилання"]

ENERGY_TITLES = ("Клас енергоспоживання", "Клас енергоефективності")
WARRANTY_TITLES = ("Гарантія",)
BLOCKED_TYPES = ("image", "media", "font")   # CSS не блокуємо: Playwright потрібні стилі для Actionability checks

log = logging.getLogger("scraper")

# ---------------------------------------------------------------------------
# Сховища зібраних даних (заповнюються слухачем мережевих відповідей)
# ---------------------------------------------------------------------------
catalog_items: dict[int, dict] = {}     # id -> дані картки з API каталогу
characteristics: dict[int, dict] = {}   # id -> {"energy": ..., "warranty": ...} з API характеристик
stats = {"blocked": 0, "catalog_responses": 0, "char_responses": 0, "json_errors": 0}
seen_api_urls: list[str] = []           # діагностика: усі відповіді внутрішніх API Rozetka


# ---------------------------------------------------------------------------
# Крок 3. Оптимізація ресурсів: блокування важкого статичного трафіку (Route Abort)
# ---------------------------------------------------------------------------
def route_filter(route: Route) -> None:
    """Перериває запити зображень, медіа та шрифтів; решту (HTML, JS, CSS, JSON) пропускає."""
    if route.request.resource_type in BLOCKED_TYPES:
        stats["blocked"] += 1
        route.abort()
    else:
        route.continue_()


# ---------------------------------------------------------------------------
# Допоміжні функції розбору JSON
# ---------------------------------------------------------------------------
def _tile_description_value(tile: dict, titles: tuple[str, ...]) -> str | None:
    """У плитці каталогу короткі характеристики лежать у списку description: [{title, items:[{title}]}]."""
    for block in tile.get("description") or []:
        if block.get("title") in titles:
            items = block.get("items") or []
            if items:
                return ", ".join(str(i.get("title", "")).strip() for i in items if i.get("title"))
    return None


def _characteristic_value(groups: list, titles: tuple[str, ...], name: str | None = None) -> str | None:
    """API характеристик: data = [ {groupTitle, options: [ {title, name, values:[{title}]} ]} ]."""
    for group in groups or []:
        for opt in group.get("options") or []:
            if opt.get("title") in titles or (name and opt.get("name") == name):
                vals = [str(v.get("title", "")).strip() for v in opt.get("values") or [] if v.get("title")]
                if vals:
                    return ", ".join(vals)
    return None


# ---------------------------------------------------------------------------
# Крок 4. Асинхронне перехоплення API-відповідей (Network Interception)
# ---------------------------------------------------------------------------
def is_catalog_api(url: str) -> bool:
    """Відповідь саме зі списком товарів (а не, наприклад, .../catalog/category/filters для фільтрів)."""
    parsed = urlparse(url)
    return parsed.netloc == "common-api.rozetka.com.ua" and parsed.path.rstrip("/") == CATALOG_API_PATH


def clean_url(href: str | None) -> str | None:
    """Прибирає з посилання фрагмент (#primacyToken=... у рекламованих товарів) — це службовий трекінг."""
    return href.split("#", 1)[0] if href else href


def handle_network_response(response: Response) -> None:
    url = response.url
    if "rozetka.com.ua" in url and "api" in url and "analytics" not in url:
        seen_api_urls.append(f"{response.status} {response.request.resource_type} {url[:200]}")
    is_catalog = is_catalog_api(url)
    is_char = CHAR_API_PATTERN in url
    if not (is_catalog or is_char) or response.status != 200:
        return
    if "application/json" not in response.headers.get("content-type", ""):
        return
    try:
        payload = response.json()
    except Exception as err:  # тіло може бути недоступне, якщо сторінку вже закрито
        stats["json_errors"] += 1
        log.warning("[-] Помилка парсингу JSON (%s): %s", url[:80], err)
        return

    if is_catalog:
        tiles = ((payload.get("data") or {}).get("goods") or {}).get("tiles") or []
        new = 0
        for tile in tiles:
            goods_id = tile.get("id")
            if not goods_id or goods_id in catalog_items:
                continue
            catalog_items[goods_id] = {
                "id": goods_id,
                "title": (tile.get("title") or {}).get("text"),
                "price": ((tile.get("price") or {}).get("current") or {}).get("value"),
                "energy": _tile_description_value(tile, ENERGY_TITLES),
                "href": tile.get("href"),
            }
            new += 1
        stats["catalog_responses"] += 1
        if not tiles:   # діагностика: зберігаємо порожню відповідь для аналізу (м'яке блокування / інший формат)
            dump = Path(f"debug_catalog_{stats['catalog_responses']}.json")
            dump.write_text(json.dumps({"url": url, "payload": payload}, ensure_ascii=False, indent=1)[:200_000],
                            encoding="utf-8")
            log.warning("    порожня відповідь каталогу збережена у %s", dump)
        log.info("[+] Перехоплено відповідь API каталогу: %d плиток, нових товарів: %d (усього %d)",
                 len(tiles), new, len(catalog_items))

    elif is_char:
        goods_id = int(parse_qs(urlparse(url).query).get("goodsId", ["0"])[0])
        groups = payload.get("data") or []
        characteristics[goods_id] = {
            "energy": _characteristic_value(groups, ENERGY_TITLES),
            "warranty": _characteristic_value(groups, WARRANTY_TITLES, name="guarantee"),
        }
        stats["char_responses"] += 1


# ---------------------------------------------------------------------------
# Навігація з обробкою системних винятків (тайм-аутів)
# ---------------------------------------------------------------------------
def safe_goto(page, url: str, attempts: int = 3) -> bool:
    """page.goto з очікуванням domcontentloaded і повторними спробами при TimeoutError."""
    for attempt in range(1, attempts + 1):
        try:
            log.info("[*] Відкриваємо: %s (спроба %d/%d)", url, attempt, attempts)
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            return True
        except TimeoutError:
            log.error("[!] TimeoutError: сторінка не завантажилась за 60 с")
        except PlaywrightError as err:
            log.error("[!] Мережева помилка браузера: %s", str(err).splitlines()[0])
        page.wait_for_timeout(3000 * attempt)
    return False


def smooth_scroll(page, steps: int = 6, dy: int = 900, pause_ms: int = 1200) -> None:
    """Крок 7. Поступовий скрол — тригер lazy loading карток."""
    for _ in range(steps):
        page.evaluate(f"window.scrollBy(0, {dy})")
        page.wait_for_timeout(pause_ms)


def click_show_more(page) -> bool:
    """Крок 8. Клік по «Показати ще» з Auto-waiting та очікуванням відповіді API каталогу."""
    # Кнопку шукаємо саме в пагінаторі каталогу: на сторінці є ще прихована «Показати ще» у фільтрах.
    # (у фільтрі брендів теж є «Показати ще», що викликає .../catalog/category/filters — її не чіпаємо).
    button = page.locator("rz-paginator").get_by_role("button", name=re.compile(r"Показати ще")).first
    try:
        page.keyboard.press("Escape")                      # закрити можливі спливні вікна / банери
        _scroll_until_in_view(page, button)
        button.wait_for(state="visible", timeout=15_000)  # явна перевірка видимості (Auto-waiting)
        url_before = page.url
        # expect_response гарантує, що ми дочекались саме фонової JSON-відповіді, а не довільної паузи
        with page.expect_response(lambda r: is_catalog_api(r.url), timeout=30_000):
            button.click(timeout=20_000)   # Actionability checks: attached, visible, stable, enabled
        log.info("    URL після кліку: %s", page.url if page.url != url_before else "(не змінився)")
        smooth_scroll(page, steps=3, pause_ms=800)
        return True
    except TimeoutError as err:
        log.warning("[!] Кнопку «Показати ще» не знайдено або API не відповіло (TimeoutError)")
        for line in str(err).splitlines()[:8]:            # журнал дій Playwright: на якому кроці застрягли
            log.warning("    | %s", line[:160])
        _dump_debug(page)
        return False


def fetch_catalog_page(page, page_no: int) -> bool:
    """Резерв для пагінації: якщо UI не відреагував на клік, викликаємо те саме внутрішнє API каталогу
    з контексту сторінки (як це робить фронтенд); відповідь перехоплює handle_network_response."""
    pages = ",".join(str(i) for i in range(1, page_no + 1))       # формат сайту: page=1,2/
    page_url = f"{START_URL}page={pages}/"
    url = CATALOG_API_URL.format(page_url=quote(page_url, safe=""))
    try:
        with page.expect_response(lambda r: is_catalog_api(r.url), timeout=30_000) as info:
            page.evaluate("url => fetch(url, {credentials: 'include'}).then(r => r.status)", url)
        log.info("    резервний виклик API каталогу (сторінки %s): HTTP %d", pages, info.value.status)
        return info.value.status == 200
    except (TimeoutError, PlaywrightError) as err:
        log.warning("[!] Резервний виклик API каталогу не вдався: %s", str(err).splitlines()[0])
        return False


def _scroll_until_in_view(page, button, max_steps: int = 40) -> None:
    """Прокручує сторінку коліщатком, поки кнопка не опиниться у видимій області.
    Каталог довантажує картки під час скролу, тож кнопка «тікає» вниз — чекаємо, доки вона зупиниться."""
    vh = page.viewport_size["height"]
    last_y = None
    for _ in range(max_steps):
        box = button.bounding_box()
        if box and 0 <= box["y"] <= vh - box["height"]:
            if last_y is not None and abs(box["y"] - last_y) < 2:   # позиція стабільна
                return
            last_y = box["y"]
            page.wait_for_timeout(500)
            continue
        page.mouse.wheel(0, 1200 if not box or box["y"] > vh else -600)
        page.wait_for_timeout(600)
        last_y = None
    log.warning("    кнопка не стабілізувалась у видимій області за %d кроків", max_steps)


def _dump_debug(page) -> None:
    """Діагностика збою пагінації: скриншот і список перехоплених API-відповідей."""
    try:
        count = page.locator("rz-paginator button").count()
        texts = page.locator("rz-paginator button").all_inner_texts()
        log.warning("    кнопок у rz-paginator: %d %s; поточний URL: %s", count, [t.strip()[:20] for t in texts], page.url)
        page.screenshot(path="debug_show_more.png")
        Path("debug_requests.txt").write_text("\n".join(seen_api_urls), encoding="utf-8")
        log.warning("    збережено debug_show_more.png і debug_requests.txt (%d API-відповідей)", len(seen_api_urls))
    except PlaywrightError as err:
        log.warning("    діагностику не збережено: %s", str(err).splitlines()[0])


def fetch_characteristics(page, goods_id: int) -> None:
    """Викликає внутрішнє API характеристик із контексту сторінки; відповідь ловить handle_network_response."""
    url = CHAR_API_URL.format(goods_id=goods_id)
    try:
        with page.expect_response(lambda r: CHAR_API_PATTERN in r.url and f"goodsId={goods_id}" in r.url,
                                  timeout=20_000):
            page.evaluate("url => fetch(url, {credentials: 'include'}).then(r => r.status)", url)
    except (TimeoutError, PlaywrightError) as err:
        log.warning("[!] API характеристик для %s не відповіло: %s", goods_id, str(err).splitlines()[0])


def warranty_from_product_page(page, href: str) -> dict:
    """Запасний шлях: семантично стійкий локатор <dt>Гарантія</dt> -> сусідній <dd>."""
    result = {"energy": None, "warranty": None}
    if not href or not safe_goto(page, href.rstrip("/") + "/characteristics/", attempts=2):
        return result
    for key, titles in (("warranty", WARRANTY_TITLES), ("energy", ENERGY_TITLES)):
        for title in titles:
            term = page.locator("dt").filter(has_text=re.compile(rf"^\s*{title}\s*$")).first
            try:
                value = term.locator("xpath=following-sibling::dd[1]").inner_text(timeout=8_000)
                result[key] = " ".join(value.split())
                break
            except TimeoutError:
                continue
    return result


# ---------------------------------------------------------------------------
# Основний конвеєр
# ---------------------------------------------------------------------------
def run(pages: int, max_products: int, headless: bool, out_csv: Path) -> int:
    with sync_playwright() as p:
        # Крок 5. Контекст браузера (за методичкою): реалістичні viewport і User-Agent
        browser = p.chromium.launch(headless=headless,
                                    args=["--disable-blink-features=AutomationControlled"])
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="uk-UA",
            service_workers="block",   # запити SW оминають page.route/response — блокуємо їх
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        )
        page = context.new_page()
        page.route("**/*", route_filter)                 # блокування важких ресурсів
        page.on("response", handle_network_response)     # перехоплення JSON

        # Крок 6. Навігація без networkidle (domcontentloaded) + обробка TimeoutError
        if not safe_goto(page, START_URL):
            log.critical("[x] Не вдалося відкрити каталог після всіх спроб — завершення")
            browser.close()
            return 2
        page.wait_for_timeout(3000)
        title = page.title()
        log.info("[*] Заголовок сторінки: %s", title)
        if "Just a moment" in title or "Attention Required" in title:
            log.critical("[x] Сайт показав сторінку перевірки (антибот). Запустіть скрипт з --headed.")
            browser.close()
            return 3

        smooth_scroll(page)

        # Пагінація: кожен клік «Показати ще» викликає фоновий запит API каталогу
        ui_ok = True
        for i in range(1, pages + 1):
            if ui_ok:
                log.info("[*] Клік «Показати ще» #%d ...", i)
                ui_ok = click_show_more(page)
            if not ui_ok:
                # UI не викликав фоновий запит (сайт не обробив клік) — звертаємось до API напряму
                if not fetch_catalog_page(page, i + 1):
                    break
            if len(catalog_items) >= max_products:
                break

        if not catalog_items:
            log.critical("[x] Не перехоплено жодної відповіді API каталогу")
            browser.close()
            return 4

        # Гарантія: внутрішнє API характеристик для кожного товару
        ids = list(catalog_items)[:max_products]
        log.info("[*] Отримуємо характеристики (гарантію) для %d товарів ...", len(ids))
        for n, goods_id in enumerate(ids, 1):
            fetch_characteristics(page, goods_id)
            if n % 10 == 0:
                log.info("    ... %d/%d (перехоплено відповідей характеристик: %d)", n, len(ids), stats["char_responses"])
            page.wait_for_timeout(random.randint(300, 700))   # ввічлива пауза між запитами

        # Запасний шлях для товарів без гарантії в API
        missing = [i for i in ids if not (characteristics.get(i) or {}).get("warranty")]
        if missing:
            log.info("[*] Запасний шлях (локатори на сторінці товару) для %d товарів", min(len(missing), 10))
            for goods_id in missing[:10]:
                characteristics.setdefault(goods_id, {}).update(
                    {k: v for k, v in warranty_from_product_page(page, catalog_items[goods_id]["href"]).items() if v})

        browser.close()

    # Крок 9. Мапінг, очищення, усунення дублікатів, експорт CSV
    rows = []
    for goods_id in ids:
        item = catalog_items[goods_id]
        ch = characteristics.get(goods_id, {})
        rows.append({
            "id": goods_id,
            "Назва товару": item["title"],
            "Клас енергоефективності": item["energy"] or ch.get("energy"),
            "Гарантія": ch.get("warranty"),
            "Поточна ціна, грн": item["price"],
            "Посилання": clean_url(item["href"]),
        })
    df = pd.DataFrame(rows, columns=CSV_COLUMNS)
    df["Назва товару"] = df["Назва товару"].astype("string").str.strip()
    df = df.dropna(subset=["Назва товару"]).drop_duplicates(subset=["id"])
    df["Поточна ціна, грн"] = pd.to_numeric(df["Поточна ціна, грн"], errors="coerce").astype("Int64")
    df.to_csv(out_csv, index=False, encoding="utf-8-sig")

    log.info("")
    log.info("[✓] Заблоковано важких ресурсів (image/media/font): %d", stats["blocked"])
    log.info("[✓] Перехоплено відповідей API каталогу: %d, характеристик: %d", stats["catalog_responses"], stats["char_responses"])
    log.info("[✓] Заповненість: клас енергоефективності %d/%d, гарантія %d/%d, ціна %d/%d",
             df["Клас енергоефективності"].notna().sum(), len(df), df["Гарантія"].notna().sum(), len(df),
             df["Поточна ціна, грн"].notna().sum(), len(df))
    log.info("[✓] Успішно зібрано унікальних записів: %d", len(df))
    log.info("[✓] Артефакт збережено у файл: %s", out_csv.resolve())
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="Скрапер каталогу холодильників Rozetka (ЛР3, варіант 10)")
    ap.add_argument("--pages", type=int, default=1, help="скільки разів натиснути «Показати ще» (за замовч. 1)")
    ap.add_argument("--max-products", type=int, default=40, help="максимум товарів у CSV (за замовч. 40)")
    ap.add_argument("--headed", action="store_true", help="запустити браузер з вікном (не headless)")
    ap.add_argument("--out", default=TARGET_CSV, help="шлях до CSV")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler("scraper.log", encoding="utf-8")])
    t0 = time.time()
    code = run(args.pages, args.max_products, headless=not args.headed, out_csv=Path(args.out))
    log.info("[*] Час виконання: %.1f с, код завершення: %d", time.time() - t0, code)
    sys.exit(code)


if __name__ == "__main__":
    main()
