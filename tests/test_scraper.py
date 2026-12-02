"""Тести scraper.py.

1) Юніт-тести розбору JSON на фрагментах реальних відповідей API Rozetka (структура зафіксована в DevTools).
2) Офлайн-інтеграційний тест усього конвеєра в справжньому Chromium: запити до bt.rozetka.com.ua,
   common-api та product-api перехоплюються page.route і обслуговуються макетом з тією ж структурою
   HTML/JSON. Перевіряються: блокування зображень, клік «Показати ще» в пагінаторі (а не прихована
   кнопка фільтрів), перехоплення JSON, виклик API характеристик, запасний локатор dt/dd, CSV.
"""
import contextlib
import json
import os
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scraper  # noqa: E402

TILE = {
    "href": "https://bt.rozetka.com.ua/ua/grunhelm-bp132392/p433686470/",
    "title": {"text": "Холодильник Grunhelm BRH-S151E57W (BP132392)"},
    "id": 433686470,
    "price": {"current": {"value": 13499, "color": "red"}, "old": {"value": 14099}},
    "description": [
        {"title": "Тип холодильника", "items": [{"title": "Двокамерний"}]},
        {"title": "Клас енергоспоживання", "items": [{"title": "E (А+)"}]},
    ],
}
CHAR_GROUPS = [
    {"groupTitle": "Основні характеристики", "options": [
        {"title": "Клас енергоспоживання", "name": "36619", "values": [{"title": "E (А+)"}]}]},
    {"groupTitle": "Додатково", "options": [
        {"title": "Гарантія", "name": "guarantee",
         "values": [{"title": "36 місяців офіційної гарантії від виробника, 10 років на компресор"}]}]},
]


def test_tile_energy():
    assert scraper._tile_description_value(TILE, scraper.ENERGY_TITLES) == "E (А+)"
    assert scraper._tile_description_value({"description": []}, scraper.ENERGY_TITLES) is None


def test_is_catalog_api():
    assert scraper.is_catalog_api("https://common-api.rozetka.com.ua/v1/api/pages/catalog/category?country=UA&url=x")
    assert not scraper.is_catalog_api(
        "https://common-api.rozetka.com.ua/v1/api/pages/catalog/category/filters?country=UA&id=80125&optionId=producer")


def test_clean_url():
    assert scraper.clean_url("https://bt.rozetka.com.ua/ua/x/p1/#primacyToken=eyJ.abc") == "https://bt.rozetka.com.ua/ua/x/p1/"
    assert scraper.clean_url(None) is None


def test_characteristics_warranty_and_energy():
    assert scraper._characteristic_value(CHAR_GROUPS, scraper.WARRANTY_TITLES, name="guarantee").startswith("36 місяців")
    assert scraper._characteristic_value(CHAR_GROUPS, scraper.ENERGY_TITLES) == "E (А+)"
    assert scraper._characteristic_value([], scraper.WARRANTY_TITLES) is None


# ---------------------------------------------------------------- інтеграційний тест
N_PAGE1, N_PAGE2 = 30, 30
NO_API_WARRANTY_ID = 1005      # для цього товару API характеристик «падає» -> має спрацювати запасний локатор


def make_tiles(start, n):
    out = []
    for i in range(start, start + n):
        out.append({"id": i, "href": f"https://bt.rozetka.com.ua/ua/fridge/p{i}/",
                    "title": {"text": f"Холодильник Тест-{i}"}, "price": {"current": {"value": 10000 + i}},
                    "description": ([{"title": "Клас енергоспоживання", "items": [{"title": "A++"}]}]
                                    if i % 4 else [])})          # кожен 4-й без класу в плитці
    return out


CATALOG_HTML = """<!doctype html><html><head><title>Холодильники | ROZETKA</title>
<style>.hidden{display:none}</style></head><body>
<aside><div class="pb-4"><button class="show-more hidden">Показати ще</button></div>
<div class="brands"><button class="show-more" id="brands-more">Показати ще</button></div></aside>
<img src="https://content1.rozetka.com.ua/goods/images/preview/1.jpg">
<main id="tiles"></main><div style="height:4000px"></div>
<rz-paginator><div class="show-more-wrap"><button class="show-more" id="more"><span>Показати ще</span></button></div></rz-paginator>
<script>
document.getElementById('more').addEventListener('click', async () => {
  const u = 'https://common-api.rozetka.com.ua/v1/api/pages/catalog/category?country=UA&lang=ua&url=' +
            encodeURIComponent('https://bt.rozetka.com.ua/ua/refrigerators/c80125/page=1,2/');
  const r = await fetch(u); const j = await r.json();
  document.getElementById('tiles').textContent = j.data.goods.tiles.length + ' tiles';
});
document.getElementById('brands-more').addEventListener('click', () => fetch(
  'https://common-api.rozetka.com.ua/v1/api/pages/catalog/category/filters?country=UA&lang=ua&id=80125&optionId=producer'));
</script></body></html>"""

PRODUCT_HTML = """<!doctype html><html><head><title>Товар</title></head><body>
<dl><div class="item"><dt class="label"><span>Клас енергоспоживання</span></dt><dd class="value"><span>A++</span></dd></div>
<div class="item"><dt class="label"><span>Гарантія</span></dt><dd class="value"><ul><li><span>24 місяці</span></li></ul></dd></div></dl>
</body></html>"""


def mock_route(route):
    req = route.request
    url = req.url
    if req.resource_type in scraper.BLOCKED_TYPES:            # та сама логіка, що й у route_filter
        scraper.stats["blocked"] += 1
        return route.abort()
    cors = {"access-control-allow-origin": "https://bt.rozetka.com.ua", "access-control-allow-credentials": "true"}
    if "/v1/api/pages/catalog/category/filters" in url:     # фільтр брендів: товарів немає
        return route.fulfill(status=200, headers={**cors, "content-type": "application/json"},
                             body=json.dumps({"data": {"option": {"option_name": "producer"}}}))
    if "common-api.rozetka.com.ua/v1/api/pages/catalog/category" in url:
        tiles = make_tiles(1000, N_PAGE1 + N_PAGE2) + make_tiles(1000, 3)   # 3 дублікати
        return route.fulfill(status=200, headers={**cors, "content-type": "application/json"},
                             body=json.dumps({"data": {"goods": {"tiles": tiles}}}))
    if "product-api.rozetka.com.ua/v4/goods/get-characteristic" in url:
        gid = int(url.split("goodsId=")[1])
        if gid == NO_API_WARRANTY_ID:
            return route.fulfill(status=500, headers=cors, body="err")
        groups = [{"options": [{"title": "Клас енергоспоживання", "values": [{"title": "A+"}]},
                               {"title": "Гарантія", "name": "guarantee", "values": [{"title": "12 місяців"}]}]}]
        return route.fulfill(status=200, headers={**cors, "content-type": "application/json"},
                             body=json.dumps({"data": groups, "success": True}))
    if url.startswith("https://bt.rozetka.com.ua/ua/refrigerators/"):
        return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=CATALOG_HTML)
    if url.startswith("https://bt.rozetka.com.ua/ua/fridge/"):
        return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=PRODUCT_HTML)
    return route.abort()


CHROME = "/usr/bin/google-chrome"


@pytest.mark.skipif(not os.path.exists(CHROME), reason="немає системного Chrome")
def test_pipeline_offline(tmp_path, monkeypatch):
    real_sp = scraper.sync_playwright

    @contextlib.contextmanager
    def patched_sp():
        with real_sp() as p:
            orig_launch = p.chromium.launch
            p.chromium.launch = lambda **kw: orig_launch(executable_path=CHROME, **kw)
            yield p

    monkeypatch.setattr(scraper, "sync_playwright", patched_sp)
    monkeypatch.setattr(scraper, "route_filter", mock_route)
    for d in (scraper.catalog_items, scraper.characteristics):
        d.clear()
    for k in scraper.stats:
        scraper.stats[k] = 0
    scraper.seen_api_urls.clear()
    out = tmp_path / "appliances.csv"
    code = scraper.run(pages=1, max_products=40, headless=True, out_csv=out)
    assert code == 0
    df = pd.read_csv(out, encoding="utf-8-sig")
    assert list(df.columns) == scraper.CSV_COLUMNS
    assert len(df) == 40 and df["id"].is_unique
    assert df["Поточна ціна, грн"].notna().all()
    assert df["Клас енергоефективності"].notna().all()           # з плитки або з API характеристик
    assert (df.loc[df["id"] % 4 == 0, "Клас енергоефективності"] == "A+").all()   # добрано з API
    row = df[df["id"] == NO_API_WARRANTY_ID].iloc[0]
    assert row["Гарантія"] == "24 місяці"                         # запасний локатор dt/dd
    assert (df.loc[df["id"] != NO_API_WARRANTY_ID, "Гарантія"] == "12 місяців").all()
    assert scraper.stats["blocked"] >= 1                          # зображення заблоковано
    assert scraper.stats["catalog_responses"] == 1
    with open(out, "rb") as f:
        assert f.read(3) == b"\xef\xbb\xbf"                        # BOM для Excel


@pytest.mark.skipif(not os.path.exists(CHROME), reason="немає системного Chrome")
def test_pipeline_fallback_when_click_ignored(tmp_path, monkeypatch):
    """Сайт не реагує на клік (як у headless-сесії) -> резервний виклик API каталогу."""
    global CATALOG_HTML
    dead_html = CATALOG_HTML.replace("document.getElementById('more').addEventListener", "void 0 && document.getElementById('more').addEventListener")
    monkeypatch.setitem(globals(), "CATALOG_HTML", dead_html)
    test_pipeline_offline(tmp_path, monkeypatch)
