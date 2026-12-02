# ЛР3. UI-скрапінг динамічних вебзастосунків (SPA) без API

**Дисципліна:** Інтелектуальні технології автоматизації
**Виконав:** Могіш Іван Васильович, група ІСТ-41
**Варіант 10:** каталог побутової техніки (холодильники). Поля: назва товару, клас енергоефективності, гарантія, поточна ціна → `appliances.csv`

Джерело: розділ «Холодильники» Rozetka (`bt.rozetka.com.ua/ua/refrigerators/c80125/`).

## Як працює
1. Chromium (Playwright) блокує завантаження зображень, медіа й шрифтів (`page.route` → `route.abort`).
2. Клік «Показати ще» в пагінаторі (Auto-waiting) → сайт робить фоновий запит
   `common-api.rozetka.com.ua/v1/api/pages/catalog/category`; слухач `page.on("response")` перехоплює JSON (назва, ціна, клас енергоспоживання).
3. Для кожного товару — внутрішнє API характеристик `product-api.rozetka.com.ua/v4/goods/get-characteristic` (гарантія); запасний шлях — локатор `<dt>Гарантія</dt> → <dd>` на сторінці товару.
4. pandas: очищення, дублікати, запис CSV (utf-8-sig).

## Запуск (Windows PowerShell)
```
python -m venv venv
.\venv\Scripts\python -m pip install -r requirements.txt
.\venv\Scripts\python -m playwright install chromium
.\venv\Scripts\python scraper.py --headed
```
Параметри: `--pages N` (кліків «Показати ще»), `--max-products N` (за замовч. 40), `--headed` (з вікном), `--out файл.csv`.
У headless-режимі Rozetka блокує запити до своїх API (`Failed to fetch`), тому фінальний збір виконано з `--headed`.

Тести: `.\venv\Scripts\python -m pytest -q tests` (юніт-тести розбору JSON + офлайн-тести конвеєра з макетом сайту).

## Структура
| Шлях | Що це |
|---|---|
| `scraper.py` | скрапер |
| `appliances.csv` | результат: 40 холодильників |
| `logs/scraper.log` | журнал усіх запусків під час налагодження та фінального |
| `bpmn/scraper_pipeline.bpmn` | BPMN 2.0 схема конвеєра (Camunda Modeler) |
| `docs/screenshots/` | DevTools, термінал, CSV |
| `report/` | звіт DOCX і PDF |
| `tests/` | тести pytest |

Примітка: посилання в `appliances.csv` очищено від службового фрагмента `#primacyToken=…` функцією `clean_url()` зі `scraper.py` (виправлення внесено після фінального запуску; на інші стовпці не впливає).
