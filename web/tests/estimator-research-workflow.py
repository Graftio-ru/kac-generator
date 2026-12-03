"""Run deployed UI files against controlled responses; no real network is allowed."""
import __future__
import ast
from contextlib import contextmanager
import hashlib
import json
import mimetypes
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Literal
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, expect
from pydantic import BaseModel, Field, field_validator

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = os.environ.get("KAC_BROWSER_EVIDENCE")
ORIGIN = "http://localhost:7781"
PARSE = "a123456789ab"
RESEARCH = "b123456789ab"
SOURCE_HASH = "b" * 64
ZIP_CONTENT = b"controlled ZIP fixture"
ZIP_HASH = hashlib.sha256(ZIP_CONTENT).hexdigest()


def load_native_request_schema():
    """Load exact declarative Pydantic models without starting the engine or reading settings."""
    module = ModuleType("estimator_browser_request_schema")
    module.__package__ = "engine"
    sys.modules[module.__name__] = module
    namespace = module.__dict__
    namespace.update(BaseModel=BaseModel, Field=Field, field_validator=field_validator, Literal=Literal)
    declarations = {"schemas.py": {"OfferIn", "PositionIn"}, "app.py": {"ResearchCreateRequest"}}
    for filename, required_names in declarations.items():
        path = ROOT.parent / "engine" / filename
        parsed = ast.parse(path.read_text())
        models = [node for node in parsed.body if isinstance(node, ast.ClassDef) and node.name in required_names]
        assert {node.name for node in models} == required_names
        body = ast.Module(body=models, type_ignores=[])
        exec(compile(body, path, "exec", flags=__future__.annotations.compiler_flag), namespace)
    return namespace["ResearchCreateRequest"]


NATIVE_REQUEST_SCHEMA = load_native_request_schema()


def fixture_positions():
    """Model the real input cardinality and a nonascending source sequence."""
    numbers = list(range(1, 96))
    numbers.insert(87, 96)
    return [dict(number=n, name=f"Комплект для прокладки силовой линии № {n} с длинным наименованием, креплением, защитой и специальной оболочкой",
                 full_name=f"Комплект для прокладки силовой линии № {n}", type_mark=f"DEMO-{n}", unit="м", qty=10+n,
                 is_unique=n > 86, needs_review=False, discipline="ЭМ", source_index=0,
                 source_evidence={"source_hash": SOURCE_HASH}, offers=[])
            for n in numbers]


class Fixture:
    """Capture writes and simulate realistic parse, inventory, and report replies."""

    def __init__(self):
        """Track the original submission separately from subsequent polling."""
        self.positions = fixture_positions()
        self.requests = []
        self.research_submissions = []
        self.parse_status = "queued"
        self.research_status = "running"
        self.lost_ack = False
        self.partial = False
        self.expose_zip = True
        self.submitted = False

    def serve(self, route):
        """Suppress any host outside the local fixture and serve the exact source files."""
        request = route.request
        url = urlparse(request.url)
        path, method = url.path, request.method
        if not request.url.startswith(ORIGIN + "/"):
            return route.abort()
        self.requests.append((method, path))
        if path == "/runtime-config.js":
            return route.fulfill(content_type="text/javascript", body="window.KAC_RUNTIME={mode:'server',executionMode:'remote'}")
        if path == "/health":
            return route.fulfill(json={"ok": True})
        if path == "/parse" and method == "POST":
            assert request.headers.get("idempotency-key")
            return route.fulfill(status=202, json={"job_id": PARSE})
        if path == f"/jobs/{PARSE}":
            if self.parse_status != "done":
                return route.fulfill(json={"job_id": PARSE, "status": "running", "dispatch_state": self.parse_status})
            return route.fulfill(json={"job_id": PARSE, "status": "done",
                "source_documents": [{"kind":"spec","index":0,"sha256":SOURCE_HASH,"url":f"/runner-inputs/{PARSE}/{SOURCE_HASH}"}],
                "result":{"positions":self.positions, "research_job_id":None, "source_outcomes":[
                    {"filename":"Спецификация.pdf","status":"done","code":"","document_notes":[{"version":"native-document-notes-v1",
                        "producer":"native_table_positions","code":"native_unnumbered_number_text", "original_cell":"number",
                        "scope":"document","severity":"warning","text":"Синтетический штамп вне перечня.","page":1,"table":0,"row":5}]}]}})
        if path == "/research" and method == "POST":
            key = request.headers.get("idempotency-key")
            assert key
            native = NATIVE_REQUEST_SCHEMA.model_validate_json(request.post_data)
            assert native.acquisition_mode == "catalogue_read"
            self.research_submissions.append((request.post_data, key))
            assert len(native.positions) == 96
            assert [item.number for item in native.positions] == [item["number"] for item in self.positions]
            assert native.positions[22].source_evidence["source_hash"] == SOURCE_HASH
            self.submitted = True
            return route.fulfill(status=200, json={} if self.lost_ack else {"job_id": RESEARCH})
        if path == f"/research/{RESEARCH}":
            return route.fulfill(json=self.native_research())
        if path.startswith("/runner-results/"):
            assert path == f"/runner-results/{RESEARCH}/{ZIP_HASH}"
            return route.fulfill(content_type="application/zip", body=ZIP_CONTENT)
        relative = "index.html" if path == "/" else path.lstrip("/")
        file = ROOT / relative
        if ROOT in file.parents and file.is_file():
            return route.fulfill(path=file, content_type=mimetypes.guess_type(file)[0])
        return route.fulfill(status=404, body="fixture: no route")

    def native_research(self):
        """Return one raw candidate, one selected price, and terminal manifest variants."""
        def offer(amount):
            return {"price_with_vat":amount,"url":f"https://supplier.test/card-{amount}", "org_name":"Демопоставщик",
                    "inn":"7707083893","price_unit":"м","region_status":"confirmed","normalized_price_unit":"м"}
        rows = [dict(p, status="complete", revision=3, offers=[], candidates=[]) for p in self.positions]
        rows[1]["candidates"] = [dict(offer(110), price_with_vat=0, listed_price_with_vat=110, unit_review_required=True)]
        rows[10]["offers"] = [offer(107)]
        status = self.research_status
        if status == "running":
            rows = rows[:18] + [None] * 78
        if self.partial:
            rows = rows[:18] + [None] * 78
            status = "cancelled"
        downloads = []
        if status != "running" and self.expose_zip:
            downloads = [{"name":"supplier-research-package.zip","url":f"/runner-results/{RESEARCH}/{ZIP_HASH}",
                          "sha256":ZIP_HASH,"bytes":len(ZIP_CONTENT),"content_type":"application/zip"}]
        return dict(job_id=RESEARCH, status=status, dispatch_state="claimed" if status == "running" else status,
                    rows=rows, completed=18 if status != "done" else 96, total=96,
                    finalization_reason="research_time_reserved" if self.partial else "",
                    partial=self.partial, downloads=downloads)


@contextmanager
def testing_page(browser, fixture):
    """Use a fresh browser session with only the fake local origin."""
    context = browser.new_context(viewport={"width":1440,"height":960})
    context.route("**/*", fixture.serve)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        yield page
        assert not errors, errors
    finally:
        context.close()


def start_parse(page):
    """Click the real file workflow controls and wait for accepted queue progress."""
    page.goto(ORIGIN)
    page.locator("#specInput").set_input_files({"name":"Спецификация.pdf","mimeType":"application/pdf","buffer":b"synthetic"})
    page.locator("#objectName").fill("Демонстрационный объект")
    page.locator("#parseBtn").click()
    expect(page.locator("#parseActivityStatus")).to_contain_text("в очереди")


def photo(page, label):
    """Capture exact Chromium candidate in the current controlled state."""
    if OUTPUT:
        directory = Path(OUTPUT)
        directory.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=directory / f"{label}.png", full_page=True)


with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
    fixture = Fixture()
    with testing_page(browser, fixture) as page:
        start_parse(page)
        expect(page.locator("#startCard")).to_be_hidden()
        photo(page, "progress")
        fixture.parse_status = "running"
        expect(page.locator("#parseActivityStatus")).to_contain_text("Распознаём позиции")
        photo(page, "recognition")
        fixture.parse_status = "done"
        expect(page.locator("#startResearchBtn")).to_be_enabled()
        expect(page.locator("#searchActivityStatus")).to_contain_text("ещё не запускался")
        expect(page.locator("#researchReviewReportBtn")).to_be_hidden()
        expect(page.locator("#positionRange")).to_have_text("1–10 из 96")
        expect(page.locator("#sourceDocumentNotes")).to_be_visible()
        assert not page.locator("#sourceDocumentNotes").evaluate("(item) => item.open")
        assert ("POST", "/research") not in fixture.requests
        photo(page, "ready")
        page.reload()
        expect(page.locator("#startResearchBtn")).to_be_enabled()
        assert fixture.requests.count(("POST", "/parse")) == 1
        assert fixture.requests.count(("POST", "/research")) == 0
        # The click handler's synchronous interlock applies even on a double activation.
        page.locator("#startResearchBtn").evaluate("(button) => { button.click(); button.click(); }")
        expect(page.locator("#searchActivityStatus")).to_contain_text("18 из 96")
        expect(page.locator("#researchReviewReportBtn")).to_be_hidden()
        assert fixture.requests.count(("POST", "/research")) == 1
        photo(page, "search")
        expect(page.locator("#totalFoundPrices")).to_have_text("2")
        expect(page.locator("#totalSelectedPrices")).to_have_text("1")
        expect(page.locator("#totalUnselectedPrices")).to_have_text("1")
        fixture.research_status = "done"
        expect(page.locator("#searchActivityTitle")).to_have_text("Поиск цен завершён")
        expect(page.locator("#researchReviewReportBtn")).to_be_enabled()
        assert page.locator(".workflow-review-footer").evaluate("(item) => getComputedStyle(item).position") != "sticky"
        rows = page.locator("#positionPicker tr").evaluate_all("(rows) => rows.map(row => ({bottom:row.getBoundingClientRect().bottom, top:row.getBoundingClientRect().top, end:row.children[1].getBoundingClientRect().bottom}))")
        assert all(row["end"] <= row["bottom"] and row["bottom"] <= next_row["top"] for row, next_row in zip(rows, rows[1:]))
        photo(page, "review")
        page.locator("#positionNext").click()
        expect(page.locator("#positionRange")).to_have_text("11–20 из 96")
        expect(page.locator("#positionDetailTitle")).to_contain_text("№ 11")
        page.locator("#positionQuery").fill("нет такой позиции")
        expect(page.locator("#positionRange")).to_have_text("0 позиций")
        expect(page.locator("#positionDetailTitle")).to_have_count(0)
        page.locator("#positionQuery").fill("96")
        expect(page.locator("#positionRange")).to_have_text("1–1 из 1")
        expect(page.locator("#positionPicker tr")).to_contain_text("DEMO-96")
        page.locator("#positionQuery").fill("")
        page.get_by_role("button", name="С найденной ценой 2").click()
        expect(page.locator("#positionRange")).to_have_text("1–2 из 2")
        page.get_by_role("button", name="С выбранной ценой 1").click()
        expect(page.locator("#positionRange")).to_have_text("1–1 из 1")
        page.get_by_role("button", name="Открыть позицию №11", exact=True).click()
        expect(page.locator("#positionDetailTitle")).to_be_focused()
        expect(page.locator("#positionDetailDialog")).to_be_visible()
        expect(page.locator("#positionDetailDialog")).not_to_contain_text("цен нет")
        expect(page.locator('#positionDetailDialog input[data-f="price_with_vat"]')).to_have_value("107")
        photo(page, "detail")
        page.keyboard.press("Escape")
        expect(page.locator("#positionDetailDialog")).to_be_hidden()
        expect(page.get_by_role("button", name="Открыть позицию №11", exact=True)).to_be_focused()
        acknowledged_key = "estimator-research-last-command"
        acknowledged = page.evaluate("(key) => JSON.parse(localStorage.getItem(key))", acknowledged_key)
        assert (acknowledged["body"], acknowledged["key"]) == fixture.research_submissions[0]
        assert acknowledged["job_id"] == RESEARCH
        # Simulate the command saved by a browser before the routing update.
        acknowledged["body"] = acknowledged["body"].replace('"catalogue_read"', '"missing_data"')
        page.evaluate("([key, value]) => localStorage.setItem(key, value)",
                      [acknowledged_key, json.dumps(acknowledged)])
        poll_count = fixture.requests.count(("GET", f"/research/{RESEARCH}"))
        page.reload()
        expect(page.locator("#researchReviewReportBtn")).to_be_enabled()
        expect(page.locator("#sourceDocumentNotes")).to_be_visible()
        assert fixture.requests.count(("GET", f"/research/{RESEARCH}")) > poll_count
        assert page.evaluate("(key) => JSON.parse(localStorage.getItem(key))", acknowledged_key) == acknowledged
        assert fixture.requests.count(("POST", "/research")) == 1
        with page.expect_download() as downloaded:
            page.locator("#researchReviewReportBtn").click()
        assert downloaded.value.suggested_filename == "supplier-research-package.zip"
        with page.expect_download() as downloaded_draft:
            page.locator("#saveDraftBtn").click()
        draft = json.loads(downloaded_draft.value.path().read_bytes())
        assert draft["source_documents"][0]["sha256"] == SOURCE_HASH
        page.locator('[data-stage-target="start"]').click()
        page.locator("#draftInput").set_input_files({
            "name":"draft.json", "mimeType":"application/json", "buffer":json.dumps(draft).encode()
        })
        expect(page.locator("#researchReviewReportBtn")).to_be_enabled()
        assert fixture.requests.count(("POST", "/research")) == 1
        fixture.partial = True
        page.reload()
        expect(page.locator("#searchActivityTitle")).to_have_text("Поиск цен прерван")
        expect(page.locator("#searchActivityStatus")).to_contain_text("Истекло время поиска")
        expect(page.get_by_role("button", name="Скачать частичный отчёт ZIP")).to_be_enabled()
        expect(page.get_by_role("button", name="В работе 0")).to_be_visible()
        photo(page, "interrupted")
        fixture.expose_zip = False
        page.reload()
        expect(page.locator("#searchActivityStatus")).to_contain_text("ZIP не опубликован")
        expect(page.locator("#researchReviewReportBtn")).to_be_hidden()
        photo(page, "nozip")
        page.set_viewport_size({"width":390,"height":844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(page.locator("#positionQuery")).to_be_visible()
        expect(page.locator("#positionNext")).to_be_enabled()
        photo(page, "390-nozip")
    print("PASS 96 rows, catalogue_read schema and one POST, legacy acknowledged GET restore, report, filter, pagination, focus")
    fixture = Fixture()
    fixture.lost_ack = True
    with testing_page(browser, fixture) as page:
        start_parse(page)
        fixture.parse_status = "done"
        page.locator("#startResearchBtn").click()
        expect(page.locator("#searchActivityTitle")).to_have_text("Отправка поиска не подтверждена")
        pending_key = "estimator-research-pending-submission"
        pending = page.evaluate("(key) => JSON.parse(localStorage.getItem(key))", pending_key)
        assert (pending["body"], pending["key"]) == fixture.research_submissions[0]
        page.reload()
        expect(page.locator("#searchActivityTitle")).to_have_text("Отправка поиска не подтверждена")
        expect(page.locator("#startResearchBtn")).to_be_hidden()
        assert page.evaluate("(key) => JSON.parse(localStorage.getItem(key))", pending_key) == pending
        pending["body"] = pending["body"].replace('"catalogue_read"', '"missing_data"')
        page.evaluate("([key, value]) => localStorage.setItem(key, value)", [pending_key, json.dumps(pending)])
        page.reload()
        expect(page.locator("#searchActivityTitle")).to_have_text("Отправка поиска не подтверждена")
        expect(page.locator("#startResearchBtn")).to_be_hidden()
        assert page.evaluate("(key) => JSON.parse(localStorage.getItem(key))", pending_key) == pending
        assert fixture.requests.count(("POST", "/research")) == 1
        assert fixture.requests.count(("GET", f"/research/{RESEARCH}")) == 0
        photo(page, "unknown")
    print("PASS current and legacy unknown ACK preserve body/key and never repost on reload")

    fixture = Fixture()
    fixture.positions[0]["qty"] = 0
    with testing_page(browser, fixture) as page:
        start_parse(page)
        fixture.parse_status = "done"
        expect(page.locator("#searchActivityStatus")).to_contain_text("Укажите количество у позиции №1")
        expect(page.locator("#startResearchBtn")).to_be_disabled()
        page.locator("#focusResearchBlocker").click()
        field = page.locator('#posList [data-f="qty"]')
        expect(field).to_be_focused()
        field.fill("11")
        fixture.positions[0]["qty"] = 11
        expect(page.locator("#startResearchBtn")).to_be_enabled()
        page.keyboard.press("Escape")
        page.locator("#startResearchBtn").click()
        expect(page.locator("#searchActivityStatus")).to_contain_text("18 из 96")
        page.get_by_role("button", name="Открыть позицию №1", exact=True).click()
        page.locator('#posList .rmpos').click()
        expect(page.locator("#positionDetailDialog")).to_be_hidden()
        fixture.research_status = "done"
        expect(page.locator("#searchActivityTitle")).to_have_text("Поиск цен завершён")
        page.locator("#positionQuery").fill("11")
        expect(page.locator("#positionPicker tr")).to_contain_text("DEMO-11")
        expect(page.locator("#positionPicker tr td").nth(4)).to_have_text("1")
        assert fixture.requests.count(("POST", "/research")) == 1
    print("PASS actionable incomplete-row gate and preserved original index after position removal")
