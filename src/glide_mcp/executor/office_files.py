"""Complex desktop productivity tools: Excel (.xlsx), Word (.docx), and safe File Organizer.

100% local, zero external APIs, CPU-only:
- Excel (`create_excel_sheet`): multi-sheet workbooks, styled headers, auto-fit columns,
  real Excel formulas (=SUM, =AVERAGE, etc.), and optional embedded charts.
- Word (`create_word_document`): structured headings, paragraphs, bullet lists, and tables.
- File Organizer (`organize_files` + `undo_last_organization`): groups by type, date, or
  custom keyword rules with dry-run preview, collision-safe renaming, system-folder guards,
  and full 1-step undo!
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

# Folders that must NEVER be bulk-rearranged
PROTECTED_SYSTEM_DIRS: tuple[str, ...] = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
    "c:\\system volume information",
)

FILE_TYPE_CATEGORIES: dict[str, set[str]] = {
    "Documents": {".doc", ".docx", ".txt", ".rtf", ".odt", ".md", ".pages"},
    "Spreadsheets": {".xls", ".xlsx", ".csv", ".ods", ".tsv"},
    "Presentations": {".ppt", ".pptx", ".odp", ".key"},
    "PDFs": {".pdf"},
    "Images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico", ".heic"},
    "Videos": {".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv"},
    "Audio": {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac"},
    "Archives": {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2"},
    "Code": {".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css", ".json", ".yaml", ".yml", ".sql", ".ps1", ".sh"},
    "Installers": {".exe", ".msi", ".msix", ".dmg", ".deb"},
}

_UNDO_MANIFEST_PATH = Path(os.path.expanduser("~")) / ".glidex" / "last_organize_undo.json"


def _open_file_on_screen(path: Path) -> bool:
    """Open a created document/sheet visibly in its default Windows app."""
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True
    except Exception:
        pass
    return False


def create_excel_sheet(
    file_path: str,
    sheets: list[dict[str, Any]],
    open_on_screen: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Create a styled multi-sheet Excel (.xlsx) workbook with formulas and optional charts.

    Protected system directories are blocked, and existing files are never silently
    overwritten unless `overwrite=True` (auto-numbers collisions cleanly by default).
    """
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    out_path = Path(file_path).expanduser().resolve()
    if out_path.suffix.lower() != ".xlsx":
        out_path = out_path.with_suffix(".xlsx")
    if _is_protected_directory(out_path.parent):
        return {
            "success": False,
            "reason": f"Blocked: cannot write Excel file into protected system directory '{out_path.parent}'.",
        }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not overwrite and out_path.exists():
        out_path = _collision_safe_target(out_path.parent, out_path.name)

    wb = Workbook()
    # Remove default blank sheet once we populate real sheets
    default_ws = wb.active

    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=11, color="111827")

    created_sheets: list[dict[str, Any]] = []
    if not sheets:
        sheets = [{"name": "Sheet1", "headers": [], "rows": []}]

    for idx, spec in enumerate(sheets):
        title = str(spec.get("name") or f"Sheet{idx + 1}")[:31]
        ws = default_ws if idx == 0 else wb.create_sheet(title=title)
        ws.title = title

        headers = spec.get("headers") or []
        rows = spec.get("rows") or []

        row_cursor = 1
        if headers:
            for col_i, h in enumerate(headers, start=1):
                cell = ws.cell(row=row_cursor, column=col_i, value=h)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            ws.freeze_panes = "A2"
            row_cursor += 1

        for r in rows:
            for col_i, val in enumerate(r, start=1):
                cell = ws.cell(row=row_cursor, column=col_i, value=val)
                cell.font = body_font
            row_cursor += 1

        # Auto-fit column widths cleanly
        for col in ws.columns:
            col_letter = get_column_letter(col[0].column)
            max_len = 10
            for cell in col:
                text = str(cell.value or "")
                if text.startswith("="):
                    max_len = max(max_len, 14)
                else:
                    max_len = max(max_len, min(48, len(text) + 3))
            ws.column_dimensions[col_letter].width = max_len

        # Optional embedded chart
        chart_spec = spec.get("chart")
        chart_added = False
        if isinstance(chart_spec, dict) and rows:
            ctype = str(chart_spec.get("type", "bar")).lower()
            chart = LineChart() if ctype == "line" else PieChart() if ctype == "pie" else BarChart()
            chart.title = str(chart_spec.get("title") or f"{title} Chart")
            data_col = int(chart_spec.get("data_col") or 2)
            label_col = int(chart_spec.get("label_col") or 1)
            min_row = 1 if headers else 1
            max_row = row_cursor - 1
            data_ref = Reference(ws, min_col=data_col, min_row=min_row, max_row=max_row)
            cats_ref = Reference(ws, min_col=label_col, min_row=2 if headers else 1, max_row=max_row)
            chart.add_data(data_ref, titles_from_data=bool(headers))
            chart.set_categories(cats_ref)
            anchor_col = get_column_letter(max(len(headers), len(rows[0]) if rows else 1) + 2)
            ws.add_chart(chart, f"{anchor_col}2")
            chart_added = True

        created_sheets.append(
            {
                "name": ws.title,
                "rows_written": len(rows),
                "columns": len(headers) or (len(rows[0]) if rows else 0),
                "chart_added": chart_added,
            }
        )

    wb.save(str(out_path))
    opened = _open_file_on_screen(out_path) if open_on_screen else False

    return {
        "success": True,
        "file_path": str(out_path),
        "sheets": created_sheets,
        "opened_on_screen": opened,
    }


def create_word_document(
    file_path: str,
    title: str = "",
    sections: list[dict[str, Any]] | None = None,
    open_on_screen: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Create a cleanly formatted Word (.docx) document.

    Protected system directories are blocked, and existing files are auto-numbered
    unless `overwrite=True`.
    """
    from docx import Document

    out_path = Path(file_path).expanduser().resolve()
    if out_path.suffix.lower() != ".docx":
        out_path = out_path.with_suffix(".docx")
    if _is_protected_directory(out_path.parent):
        return {
            "success": False,
            "reason": f"Blocked: cannot write Word document into protected system directory '{out_path.parent}'.",
        }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not overwrite and out_path.exists():
        out_path = _collision_safe_target(out_path.parent, out_path.name)

    doc = Document()
    if title:
        doc.add_heading(title, level=0)

    para_count = 0
    bullet_count = 0
    table_count = 0

    for sec in sections or []:
        heading = str(sec.get("heading") or "").strip()
        if heading:
            level = max(1, min(3, int(sec.get("level") or 1)))
            doc.add_heading(heading, level=level)

        for p in sec.get("paragraphs") or []:
            doc.add_paragraph(str(p))
            para_count += 1

        for b in sec.get("bullets") or []:
            doc.add_paragraph(str(b), style="List Bullet")
            bullet_count += 1

        tbl_spec = sec.get("table")
        if isinstance(tbl_spec, dict):
            headers = tbl_spec.get("headers") or []
            rows = tbl_spec.get("rows") or []
            cols = len(headers) or (len(rows[0]) if rows else 0)
            if cols > 0:
                table = doc.add_table(rows=0, cols=cols)
                table.style = "Table Grid"
                if headers:
                    hdr_cells = table.add_row().cells
                    for i, h in enumerate(headers[:cols]):
                        hdr_cells[i].text = str(h)
                        for run in hdr_cells[i].paragraphs[0].runs:
                            run.bold = True
                for r in rows:
                    row_cells = table.add_row().cells
                    for i, val in enumerate(r[:cols]):
                        row_cells[i].text = str(val)
                table_count += 1

    doc.save(str(out_path))
    opened = _open_file_on_screen(out_path) if open_on_screen else False

    return {
        "success": True,
        "file_path": str(out_path),
        "title": title,
        "paragraphs": para_count,
        "bullets": bullet_count,
        "tables": table_count,
        "opened_on_screen": opened,
    }


def _is_protected_directory(path: Path) -> bool:
    norm = str(path.resolve()).lower().rstrip("\\/")
    if len(norm) <= 3:  # Root drive like C:\
        return True
    for p in PROTECTED_SYSTEM_DIRS:
        if norm == p or norm.startswith(p + "\\"):
            return True
    return False


def _categorize_file(
    entry: Path,
    strategy: str,
    custom_rules: dict[str, list[str]] | None,
) -> str:
    name_lower = entry.name.lower()

    # Check custom keyword rules first if provided
    if custom_rules:
        for folder_name, keywords in custom_rules.items():
            if any(str(kw).lower() in name_lower for kw in keywords):
                return folder_name

    if strategy == "by_date":
        mtime = datetime.datetime.fromtimestamp(entry.stat().st_mtime)
        return mtime.strftime("%Y-%m")

    ext = entry.suffix.lower()
    for category, exts in FILE_TYPE_CATEGORIES.items():
        if ext in exts:
            return category
    return "Other"


def _collision_safe_target(target_dir: Path, filename: str) -> Path:
    candidate = target_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    counter = 1
    while True:
        alt = target_dir / f"{stem} ({counter}){suffix}"
        if not alt.exists():
            return alt
        counter += 1


def organize_files(
    folder_path: str,
    strategy: str = "by_type",
    custom_rules: dict[str, list[str]] | None = None,
    dry_run: bool = False,
    undo_manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Safely organize top-level files in a folder by type, date, or custom keyword rules.

    Safety guarantees:
    - Refuses root drives and Windows system directories.
    - Skips hidden/system files (desktop.ini, dotfiles) and subdirectories.
    - Never overwrites existing files (auto-numbers collisions).
    - Records an Undo manifest so `undo_last_file_organization()` can revert all moves.
    """
    target = Path(folder_path).expanduser().resolve()
    if not target.exists() or not target.is_dir():
        return {"success": False, "reason": f"Folder does not exist: {target}"}
    if _is_protected_directory(target):
        return {
            "success": False,
            "reason": f"Blocked: '{target}' is a protected system/root directory.",
        }

    strat = strategy.strip().lower()
    if strat not in ("by_type", "by_date", "custom"):
        return {"success": False, "reason": f"Unsupported strategy '{strategy}'. Use by_type, by_date, or custom."}

    planned_moves: list[dict[str, str]] = []
    category_counts: dict[str, int] = {}

    for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.name.startswith(".") or entry.name.lower() in ("desktop.ini", "thumbs.db"):
            continue

        cat = _categorize_file(entry, strat, custom_rules)
        dest_dir = target / cat
        dest_path = _collision_safe_target(dest_dir, entry.name)
        planned_moves.append({"src": str(entry), "dst": str(dest_path), "category": cat})
        category_counts[cat] = category_counts.get(cat, 0) + 1

    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "folder": str(target),
            "files_planned": len(planned_moves),
            "categories": category_counts,
            "moves_preview": planned_moves[:30],
        }

    executed_moves: list[dict[str, str]] = []
    for item in planned_moves:
        src = Path(item["src"])
        dst = Path(item["dst"])
        dst.parent.mkdir(parents=True, exist_ok=True)
        # Re-check collision immediately before moving
        safe_dst = _collision_safe_target(dst.parent, dst.name)
        shutil.move(str(src), str(safe_dst))
        executed_moves.append({"src": str(src), "dst": str(safe_dst), "category": item["category"]})

    manifest = undo_manifest_path or _UNDO_MANIFEST_PATH
    if executed_moves:
        manifest.parent.mkdir(parents=True, exist_ok=True)
        history: list[dict[str, Any]] = []
        if manifest.is_file():
            try:
                existing = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and isinstance(existing.get("history"), list):
                    history = existing["history"]
                elif isinstance(existing, dict) and isinstance(existing.get("moves"), list):
                    history = [existing]
            except Exception:
                history = []
        history.append(
            {
                "folder": str(target),
                "timestamp": datetime.datetime.now().isoformat(),
                "moves": executed_moves,
            }
        )
        # Keep the last 5 file organization runs in the undo stack
        history = history[-5:]
        manifest.write_text(json.dumps({"history": history}, indent=2), encoding="utf-8")

    return {
        "success": True,
        "dry_run": False,
        "folder": str(target),
        "files_moved": len(executed_moves),
        "categories": category_counts,
        "undo_available": bool(executed_moves),
    }


def undo_last_organization(undo_manifest_path: Path | None = None) -> dict[str, Any]:
    """Revert the most recent `organize_files` operation (supports a 5-run undo stack)."""
    manifest = undo_manifest_path or _UNDO_MANIFEST_PATH
    if not manifest.is_file():
        return {"success": False, "reason": "No previous file organization found to undo."}

    raw = json.loads(manifest.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("history"), list):
        history = raw["history"]
    elif isinstance(raw, dict) and isinstance(raw.get("moves"), list):
        history = [raw]
    else:
        history = []

    if not history:
        return {"success": False, "reason": "No previous file organization found to undo."}

    data = history.pop()
    moves = data.get("moves") or []
    restored = 0
    touched_dirs: set[Path] = set()

    for item in reversed(moves):
        src = Path(item["src"])
        dst = Path(item["dst"])
        if dst.is_file():
            touched_dirs.add(dst.parent)
            src.parent.mkdir(parents=True, exist_ok=True)
            safe_restore = _collision_safe_target(src.parent, src.name)
            shutil.move(str(dst), str(safe_restore))
            restored += 1

    for d in touched_dirs:
        try:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        except Exception:
            pass

    if history:
        manifest.write_text(json.dumps({"history": history}, indent=2), encoding="utf-8")
    else:
        try:
            manifest.unlink()
        except Exception:
            pass

    return {
        "success": True,
        "files_restored": restored,
        "folder": data.get("folder", ""),
        "remaining_undos": len(history),
    }
