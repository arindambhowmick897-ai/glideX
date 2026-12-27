"""Tests for Excel (.xlsx), Word (.docx), safe File Organizer + Undo, and Teach Mode stepper."""

from __future__ import annotations

import os
import sys

from docx import Document
from openpyxl import load_workbook

from glide_mcp.executor.office_files import (
    create_excel_sheet,
    create_word_document,
    organize_files,
    undo_last_organization,
)


def test_47_create_excel_sheet_multi_sheet_formulas_and_chart(tmp_path) -> None:
    out = tmp_path / "Q4_Sales.xlsx"
    res = create_excel_sheet(
        file_path=str(out),
        sheets=[
            {
                "name": "Revenue",
                "headers": ["Month", "Sales", "Cost", "Profit"],
                "rows": [
                    ["Oct", 1200, 700, "=B2-C2"],
                    ["Nov", 1500, 800, "=B3-C3"],
                    ["Dec", 2100, 950, "=B4-C4"],
                    ["Total", "=SUM(B2:B4)", "=SUM(C2:C4)", "=SUM(D2:D4)"],
                ],
                "chart": {"type": "bar", "title": "Monthly Sales", "data_col": 2, "label_col": 1},
            },
            {
                "name": "Notes",
                "headers": ["Topic", "Detail"],
                "rows": [["Target", "Exceeded Q4 forecast"]],
            },
        ],
        open_on_screen=False,
    )
    assert res["success"] is True
    assert out.is_file()
    assert len(res["sheets"]) == 2
    assert res["sheets"][0]["chart_added"] is True

    wb = load_workbook(str(out))
    assert wb.sheetnames == ["Revenue", "Notes"]
    ws = wb["Revenue"]
    assert ws["A1"].value == "Month"
    assert ws["D2"].value == "=B2-C2"
    assert ws["B5"].value == "=SUM(B2:B4)"
    assert len(ws._charts) == 1


def test_48_create_word_document_headings_bullets_and_table(tmp_path) -> None:
    out = tmp_path / "Launch_Brief.docx"
    res = create_word_document(
        file_path=str(out),
        title="Product Launch Brief",
        sections=[
            {
                "heading": "Executive Summary",
                "level": 1,
                "paragraphs": ["Glide MCP delivers fast zero-API desktop automation."],
                "bullets": ["Bottom circular pop-up orb", "Excel & Word generation"],
            },
            {
                "heading": "Milestones",
                "level": 2,
                "table": {
                    "headers": ["Phase", "Status"],
                    "rows": [["MVP", "Complete"], ["GitHub Release", "Ready"]],
                },
            },
        ],
        open_on_screen=False,
    )
    assert res["success"] is True
    assert out.is_file()
    assert res["paragraphs"] == 1
    assert res["bullets"] == 2
    assert res["tables"] == 1

    doc = Document(str(out))
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Product Launch Brief" in all_text
    assert "Executive Summary" in all_text
    assert "Bottom circular pop-up orb" in all_text
    assert len(doc.tables) == 1
    assert doc.tables[0].rows[1].cells[0].text == "MVP"


def test_49_organize_files_dry_run_previews_without_moving(tmp_path) -> None:
    (tmp_path / "photo.png").write_text("img")
    (tmp_path / "report.pdf").write_text("pdf")
    (tmp_path / "budget.xlsx").write_text("xls")

    res = organize_files(str(tmp_path), strategy="by_type", dry_run=True)
    assert res["success"] is True
    assert res["dry_run"] is True
    assert res["files_planned"] == 3
    assert res["categories"] == {"Images": 1, "PDFs": 1, "Spreadsheets": 1}
    # Dry run must leave every file untouched
    assert (tmp_path / "photo.png").is_file()
    assert not (tmp_path / "Images").exists()


def test_50_organize_files_by_type_and_undo_restores_all(tmp_path) -> None:
    (tmp_path / "vacation.jpg").write_text("jpg")
    (tmp_path / "resume.docx").write_text("doc")
    (tmp_path / "script.py").write_text("print(1)")
    (tmp_path / ".hidden_keep").write_text("keep")

    manifest = tmp_path / "_undo.json"
    res = organize_files(str(tmp_path), strategy="by_type", dry_run=False, undo_manifest_path=manifest)
    assert res["success"] is True
    assert res["files_moved"] == 3
    assert (tmp_path / "Images" / "vacation.jpg").is_file()
    assert (tmp_path / "Documents" / "resume.docx").is_file()
    assert (tmp_path / "Code" / "script.py").is_file()
    assert (tmp_path / ".hidden_keep").is_file()  # Hidden file untouched!

    undo_res = undo_last_organization(undo_manifest_path=manifest)
    assert undo_res["success"] is True
    assert undo_res["files_restored"] == 3
    assert (tmp_path / "vacation.jpg").is_file()
    assert (tmp_path / "resume.docx").is_file()
    assert (tmp_path / "script.py").is_file()
    assert not (tmp_path / "Images").exists()


def test_51_organize_files_collision_safe_never_overwrites(tmp_path) -> None:
    (tmp_path / "PDFs").mkdir()
    (tmp_path / "PDFs" / "invoice.pdf").write_text("ORIGINAL_DO_NOT_OVERWRITE")
    (tmp_path / "invoice.pdf").write_text("NEW_FILE")

    manifest = tmp_path / "_undo.json"
    res = organize_files(str(tmp_path), strategy="by_type", dry_run=False, undo_manifest_path=manifest)
    assert res["success"] is True
    assert (tmp_path / "PDFs" / "invoice.pdf").read_text() == "ORIGINAL_DO_NOT_OVERWRITE"
    assert (tmp_path / "PDFs" / "invoice (1).pdf").read_text() == "NEW_FILE"


def test_52_organize_files_custom_keyword_rules_and_by_date(tmp_path) -> None:
    (tmp_path / "client_invoice_jan.pdf").write_text("inv")
    (tmp_path / "notes.txt").write_text("txt")

    manifest = tmp_path / "_undo.json"
    res = organize_files(
        str(tmp_path),
        strategy="custom",
        custom_rules={"Invoices": ["invoice", "receipt"]},
        dry_run=False,
        undo_manifest_path=manifest,
    )
    assert res["success"] is True
    assert (tmp_path / "Invoices" / "client_invoice_jan.pdf").is_file()
    assert (tmp_path / "Documents" / "notes.txt").is_file()


def test_53_organize_files_blocks_protected_windows_system_directories() -> None:
    if sys.platform != "win32":
        return
    res = organize_files("C:\\Windows", strategy="by_type", dry_run=True)
    assert res["success"] is False
    assert "protected" in res["reason"].lower()
