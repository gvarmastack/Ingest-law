"""
compliance_to_excel.py
======================
Converts final_compliance_enriched.json to a professional Excel workbook.

Features:
  - Sheet 1: COMPLIANCE REGISTER — all activities with clickable dependency links
  - Sheet 2: DEPENDENCY CHAINS — upstream/downstream chain viewer
  - Sheet 3: RULES ENRICHMENT — form, procedure, signatories detail
  - Sheet 4: SUMMARY DASHBOARD — coverage stats and counts

Clickable Dependencies:
  - activity_id cells are hyperlinked — clicking opens the dependency viewer
  - depends_on and enables cells contain hyperlinks to referenced activities
  - Uses internal Excel hyperlinks (#'Sheet'!Cell format)

Column Order (most important first):
  activity_id | section | chapter | obligated_party | compliance_type |
  urgency | deadline | form_no | depends_on | enables | title |
  obligation_text | rules_enriched | source | ...

Usage:
  python compliance_to_excel.py
      --input  output/final_compliance_enriched.json
      --output output/compliance_register.xlsx
"""

import json
import argparse
from pathlib import Path
from openpyxl import Workbook
from openpyxl.styles import (
    Font, PatternFill, Alignment, Border, Side, GradientFill
)
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.formatting.rule import ColorScaleRule, CellIsRule, FormulaRule
from openpyxl.styles.differential import DifferentialStyle


# ─────────────────────────────────────────────────────────────────────────────
# COLORS & STYLES
# ─────────────────────────────────────────────────────────────────────────────

C = {
    "navy":       "1B3A6B",
    "header_bg":  "1B3A6B",
    "header_fg":  "FFFFFF",
    "sub_header": "2E5FA3",
    "alt_row":    "F0F4FB",
    "white":      "FFFFFF",
    "border":     "C5D0E6",

    # Urgency
    "high":       "FFC7CE",   # red
    "high_fg":    "9C0006",
    "medium":     "FFEB9C",   # yellow
    "medium_fg":  "9C5700",
    "low":        "C6EFCE",   # green
    "low_fg":     "276221",
    "critical":   "F4CCCC",   # dark red
    "critical_fg":"6B0000",

    # Compliance type
    "periodic":   "DAE8FC",
    "event":      "D5E8D4",
    "one_time":   "E1D5E7",
    "ongoing":    "FFF2CC",

    # Enrichment
    "enriched":   "D5E8D4",
    "not_enriched":"FFE6CC",

    # Source
    "act_src":    "EAF0FB",
    "rules_src":  "E8F4E8",

    # Section header
    "sec_header": "E8EEFA",
    "sec_no":     "3D5A99",

    # Link color
    "link":       "1155CC",
}

def header_style(ws, cell, text, size=11):
    cell.value = text
    cell.font  = Font(bold=True, color=C["header_fg"], size=size, name="Arial")
    cell.fill  = PatternFill("solid", fgColor=C["header_bg"])
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

def sub_header_style(ws, cell, text):
    cell.value = text
    cell.font  = Font(bold=True, color=C["header_fg"], size=10, name="Arial")
    cell.fill  = PatternFill("solid", fgColor=C["sub_header"])
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

def thin_border():
    s = Side(style="thin", color=C["border"])
    return Border(left=s, right=s, top=s, bottom=s)

def apply_border(cell):
    cell.border = thin_border()

def wrap_cell(cell, value, bold=False, size=9, color="000000", bg=None, link=None):
    cell.value     = str(value) if value is not None else ""
    cell.font      = Font(name="Arial", size=size, bold=bold, color=color,
                          underline="single" if link else None)
    cell.alignment = Alignment(wrap_text=True, vertical="top")
    if bg:
        cell.fill  = PatternFill("solid", fgColor=bg)
    if link:
        cell.hyperlink = link
    apply_border(cell)


# ─────────────────────────────────────────────────────────────────────────────
# DATA LOADER
# ─────────────────────────────────────────────────────────────────────────────

def load_data(input_file):
    with open(input_file, encoding="utf-8") as f:
        data = json.load(f)

    activities = []
    for sec in data.get("sections", []):
        sno   = sec.get("section_no", "")
        stitle= sec.get("title", "")
        chno  = sec.get("chapter_no", "")
        chtitle= sec.get("chapter_title", "")

        for act in sec.get("compliance_activities", []):
            # Extract enrichment
            re_list = act.get("rules_enrichment", [])
            re      = re_list[0] if re_list else {}
            fr      = act.get("form_reference") or {}
            if isinstance(fr, str):
                fr = {"form_no": fr}

            form_no   = re.get("form_no") or (fr.get("form_no") if isinstance(fr, dict) else None)
            if form_no in ("as_prescribed", "null", None, ""):
                form_no = "—"

            activities.append({
                "activity_id":      act.get("activity_id", ""),
                "activity_title":   act.get("activity_title") or act.get("action_type", "")[:80],
                "section_no":       sno,
                "section_title":    stitle[:60] if stitle else "",
                "chapter_no":       chno,
                "chapter_title":    chtitle[:50] if chtitle else "",
                "obligated_party":  act.get("obligated_party", ""),
                "compliance_type":  act.get("compliance_type", ""),
                "frequency":        act.get("frequency", ""),
                "urgency_level":    act.get("urgency_level", ""),
                "deadline_days":    act.get("deadline_days"),
                "deadline_text":    act.get("deadline_text") or "",
                "form_no":          form_no,
                "filing_mode":      re.get("filing_mode") or (fr.get("filing_mode") if isinstance(fr, dict) else ""),
                "authority":        act.get("authority") or "",
                "depends_on":       ", ".join(act.get("depends_on", [])),
                "enables":          ", ".join(act.get("enables", [])),
                "upstream_chain":   " → ".join(act.get("full_upstream_chain", [])),
                "downstream_chain": " → ".join(act.get("full_downstream_chain", [])),
                "chain_depth":      act.get("chain_depth", 0),
                "obligation_text":  (act.get("obligation_text") or "")[:300],
                "plain_language":   act.get("plain_language_summary") or "",
                "specific_actions": "\n".join(act.get("specific_actions", [])),
                "rule_no":          re.get("rule_no") or "",
                "rule_document":    (re.get("document") or "")[:60],
                "procedure_steps":  "\n".join(re.get("procedure_steps", [])),
                "signatories":      ", ".join(re.get("signatories", [])),
                "fee_amount":       re.get("fee_amount") or "",
                "applicable_to":    (act.get("applicable_to") or re.get("applicable_to_override") or ""),
                "exceptions":       "\n".join(act.get("exceptions", [])),
                "jurisdiction":     act.get("jurisdiction") or "central",
                "source":           act.get("source") or "act",
                "rules_enriched":   act.get("data_completeness", {}).get("rules_enriched", False),
                "ss_enriched":      act.get("data_completeness", {}).get("ss_enriched", False),
            })

    # Build activity_id → row index map for hyperlinks
    id_to_row = {a["activity_id"]: i + 3 for i, a in enumerate(activities)}  # +3 for header rows

    return data, activities, id_to_row


# ─────────────────────────────────────────────────────────────────────────────
# SHEET 1: COMPLIANCE REGISTER
# ─────────────────────────────────────────────────────────────────────────────

COLUMNS = [
    # (header, field_key, width)
    ("Activity ID",        "activity_id",      16),
    ("Section",            "section_no",        8),
    ("Chapter",            "chapter_no",        8),
    ("Obligated Party",    "obligated_party",  16),
    ("Compliance Type",    "compliance_type",  14),
    ("Urgency",            "urgency_level",    10),
    ("Deadline (Days)",    "deadline_days",    12),
    ("Form No.",           "form_no",          12),
    ("Depends On",         "depends_on",       22),
    ("Enables",            "enables",          22),
    ("Activity Title",     "activity_title",   40),
    ("Deadline Text",      "deadline_text",    20),
    ("Filing Mode",        "filing_mode",      12),
    ("Authority",          "authority",        14),
    ("Frequency",          "frequency",        12),
    ("Rule No.",           "rule_no",          10),
    ("Rule Document",      "rule_document",    30),
    ("Signatories",        "signatories",      20),
    ("Fee Amount",         "fee_amount",       12),
    ("Applicable To",      "applicable_to",    25),
    ("Jurisdiction",       "jurisdiction",     12),
    ("Source",             "source",           10),
    ("Rules Enriched",     "rules_enriched",   12),
    ("Section Title",      "section_title",    35),
    ("Chapter Title",      "chapter_title",    35),
    ("Obligation Text",    "obligation_text",  45),
    ("Plain Language",     "plain_language",   45),
    ("Procedure Steps",    "procedure_steps",  40),
    ("Specific Actions",   "specific_actions", 40),
    ("Upstream Chain",     "upstream_chain",   45),
    ("Downstream Chain",   "downstream_chain", 45),
]


def build_register_sheet(wb, activities, id_to_row):
    ws = wb.active
    ws.title = "Compliance Register"
    ws.freeze_panes = "C3"  # Freeze first 2 columns and header rows

    # Row 1 — Title
    ws.merge_cells("A1:AE1")
    title = ws["A1"]
    title.value = "COMPANIES ACT 2013 — COMPLIANCE REGISTER"
    title.font  = Font(bold=True, size=14, color=C["header_fg"], name="Arial")
    title.fill  = PatternFill("solid", fgColor=C["navy"])
    title.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30

    # Row 2 — Column headers
    for col_idx, (header, field, width) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=2, column=col_idx)
        header_style(ws, cell, header, size=9)
        ws.column_dimensions[get_column_letter(col_idx)].width = width
    ws.row_dimensions[2].height = 35

    # Data rows
    urgency_colors = {
        "critical": (C["critical"], C["critical_fg"]),
        "high":     (C["high"],     C["high_fg"]),
        "medium":   (C["medium"],   C["medium_fg"]),
        "low":      (C["low"],      C["low_fg"]),
    }
    type_colors = {
        "periodic":    C["periodic"],
        "event_based": C["event"],
        "one_time":    C["one_time"],
        "ongoing":     C["ongoing"],
    }

    prev_section = None

    for row_idx, act in enumerate(activities, start=3):
        row_bg = C["alt_row"] if row_idx % 2 == 0 else C["white"]

        # Section divider
        if act["section_no"] != prev_section:
            prev_section = act["section_no"]

        ws.row_dimensions[row_idx].height = 45

        for col_idx, (header, field, width) in enumerate(COLUMNS, start=1):
            cell  = ws.cell(row=row_idx, column=col_idx)
            value = act[field]
            bg    = row_bg
            fg    = "000000"
            link  = None
            bold  = False

            # ── Activity ID column — hyperlink to Dependency sheet ───────────
            if field == "activity_id":
                bg   = C["sec_no"] if row_idx % 2 == 0 else "2A4A85"
                fg   = C["header_fg"]
                bold = True
                # Link to dependency chains sheet
                link = f"#'Dependency Chains'!A{id_to_row.get(value, 1)}"

            # ── Urgency coloring ─────────────────────────────────────────────
            elif field == "urgency_level" and value in urgency_colors:
                bg, fg = urgency_colors[value]

            # ── Compliance type coloring ─────────────────────────────────────
            elif field == "compliance_type" and value in type_colors:
                bg = type_colors[value]

            # ── depends_on — link each ID ────────────────────────────────────
            elif field == "depends_on" and value:
                ids = [v.strip() for v in value.split(",") if v.strip()]
                linked_parts = []
                for dep_id in ids:
                    target_row = id_to_row.get(dep_id)
                    if target_row:
                        linked_parts.append(dep_id)
                    else:
                        linked_parts.append(dep_id)
                value = ", ".join(linked_parts)
                fg   = C["link"]
                bold = False

            # ── enables — link each ID ───────────────────────────────────────
            elif field == "enables" and value:
                fg = C["link"]

            # ── Rules enriched status ────────────────────────────────────────
            elif field == "rules_enriched":
                if value is True:
                    value = "✓ YES"
                    bg    = C["enriched"]
                    fg    = "276221"
                    bold  = True
                else:
                    value = "✗ NO"
                    bg    = C["not_enriched"]
                    fg    = "9C5700"

            # ── Source ───────────────────────────────────────────────────────
            elif field == "source":
                bg = C["rules_src"] if value == "rules" else C["act_src"]

            # ── Deadline days ────────────────────────────────────────────────
            elif field == "deadline_days":
                if value is not None:
                    bold = True
                    fg   = C["high_fg"]

            # ── Form no ─────────────────────────────────────────────────────
            elif field == "form_no" and value and value != "—":
                bold = True
                fg   = C["sec_no"]

            # Display boolean as text
            if isinstance(value, bool):
                value = "Yes" if value else "No"

            wrap_cell(cell, value, bold=bold, size=9,
                     color=fg, bg=bg, link=link)

    # Auto filter
    ws.auto_filter.ref = f"A2:{get_column_letter(len(COLUMNS))}2"

    return ws


# ─────────────────────────────────────────────────────────────────────────────
# SHEET 2: DEPENDENCY CHAINS
# ─────────────────────────────────────────────────────────────────────────────

def build_dependency_sheet(wb, activities, id_to_row):
    ws = wb.create_sheet("Dependency Chains")
    ws.freeze_panes = "A3"

    # Title
    ws.merge_cells("A1:H1")
    t = ws["A1"]
    t.value = "COMPLIANCE DEPENDENCY CHAINS — Click Activity ID to trace full chain"
    t.font  = Font(bold=True, size=13, color=C["header_fg"], name="Arial")
    t.fill  = PatternFill("solid", fgColor=C["navy"])
    t.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28

    # Headers
    dep_cols = [
        ("Activity ID",      16),
        ("Title",            50),
        ("Section",           9),
        ("Depends On",       35),
        ("Enables",          35),
        ("Upstream Chain\n(All Prerequisites)", 55),
        ("Downstream Chain\n(All Unlocks)",     55),
        ("Chain Depth",      12),
    ]
    for ci, (h, w) in enumerate(dep_cols, 1):
        cell = ws.cell(row=2, column=ci)
        header_style(ws, cell, h, size=9)
        ws.column_dimensions[get_column_letter(ci)].width = w
    ws.row_dimensions[2].height = 38

    for ri, act in enumerate(activities, start=3):
        ws.row_dimensions[ri].height = 50
        bg = C["alt_row"] if ri % 2 == 0 else C["white"]

        # Activity ID — hyperlink back to register
        reg_row = id_to_row.get(act["activity_id"], 3)
        cell = ws.cell(row=ri, column=1)
        wrap_cell(cell, act["activity_id"], bold=True,
                 color=C["header_fg"], bg=C["sec_no"],
                 link=f"#'Compliance Register'!A{reg_row}")

        # Title
        cell = ws.cell(row=ri, column=2)
        wrap_cell(cell, act["activity_title"], size=9, bg=bg)

        # Section
        cell = ws.cell(row=ri, column=3)
        wrap_cell(cell, act["section_no"], bold=True,
                 color=C["sec_no"], bg=bg)

        # Depends on — with hyperlinks to dependency sheet rows
        deps = [d.strip() for d in act["depends_on"].split(",") if d.strip()]
        cell = ws.cell(row=ri, column=4)
        if deps:
            # Link to first dependency (Excel only supports one hyperlink per cell)
            first_dep_row = id_to_row.get(deps[0], 3)
            wrap_cell(cell, act["depends_on"], color=C["link"],
                     bg=bg, link=f"#'Dependency Chains'!A{first_dep_row}")
        else:
            wrap_cell(cell, "—", bg=bg)

        # Enables — link to first enabled
        enables = [e.strip() for e in act["enables"].split(",") if e.strip()]
        cell = ws.cell(row=ri, column=5)
        if enables:
            first_en_row = id_to_row.get(enables[0], 3)
            wrap_cell(cell, act["enables"], color=C["link"],
                     bg=bg, link=f"#'Dependency Chains'!A{first_en_row}")
        else:
            wrap_cell(cell, "—", bg=bg)

        # Upstream chain
        cell = ws.cell(row=ri, column=6)
        wrap_cell(cell, act["upstream_chain"] or "—", size=8, bg=bg)

        # Downstream chain
        cell = ws.cell(row=ri, column=7)
        wrap_cell(cell, act["downstream_chain"] or "—", size=8, bg=bg)

        # Chain depth
        cell = ws.cell(row=ri, column=8)
        depth = act["chain_depth"]
        dep_bg = C["high"] if depth > 15 else C["medium"] if depth > 8 else C["low"]
        wrap_cell(cell, depth, bold=True,
                 color=C["high_fg"] if depth > 15 else "000000",
                 bg=dep_bg)

    ws.auto_filter.ref = "A2:H2"
    return ws


# ─────────────────────────────────────────────────────────────────────────────
# SHEET 3: RULES ENRICHMENT
# ─────────────────────────────────────────────────────────────────────────────

def build_enrichment_sheet(wb, activities, id_to_row):
    ws = wb.create_sheet("Rules Enrichment")
    ws.freeze_panes = "A3"

    ws.merge_cells("A1:J1")
    t = ws["A1"]
    t.value = "RULES ENRICHMENT DETAIL — Form, Procedure, Signatories"
    t.font  = Font(bold=True, size=13, color=C["header_fg"], name="Arial")
    t.fill  = PatternFill("solid", fgColor=C["navy"])
    t.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28

    enr_cols = [
        ("Activity ID",     14),
        ("Section",          8),
        ("Form No.",        14),
        ("Filing Mode",     13),
        ("Rule No.",        10),
        ("Rule Document",   38),
        ("Deadline (Days)", 13),
        ("Signatories",     25),
        ("Fee Amount",      12),
        ("Procedure Steps", 55),
    ]
    for ci, (h, w) in enumerate(enr_cols, 1):
        cell = ws.cell(row=2, column=ci)
        header_style(ws, cell, h, size=9)
        ws.column_dimensions[get_column_letter(ci)].width = w
    ws.row_dimensions[2].height = 30

    enriched_only = [a for a in activities if a["rules_enriched"] is True]
    not_enriched  = [a for a in activities if a["rules_enriched"] is not True]

    ri = 3
    # Enriched section
    for act in enriched_only:
        ws.row_dimensions[ri].height = 55
        bg = C["enriched"]

        reg_row = id_to_row.get(act["activity_id"], 3)
        cell = ws.cell(row=ri, column=1)
        wrap_cell(cell, act["activity_id"], bold=True,
                 color=C["header_fg"], bg=C["sec_no"],
                 link=f"#'Compliance Register'!A{reg_row}")

        vals = [act["section_no"], act["form_no"], act["filing_mode"],
                act["rule_no"], act["rule_document"], act["deadline_days"],
                act["signatories"], act["fee_amount"], act["procedure_steps"]]

        for ci, v in enumerate(vals, 2):
            cell = ws.cell(row=ri, column=ci)
            bold = ci in (3, 4)  # form_no and rule_no bold
            fg   = C["sec_no"] if ci == 3 else "000000"
            wrap_cell(cell, v if v is not None else "—",
                     bold=bold, color=fg, size=9, bg=bg)
        ri += 1

    # Not enriched section
    ws.merge_cells(f"A{ri}:J{ri}")
    cell = ws.cell(row=ri, column=1)
    cell.value = "▼  ACTIVITIES NOT YET ENRICHED FROM RULES  ▼"
    cell.font  = Font(bold=True, size=10, color=C["medium_fg"], name="Arial")
    cell.fill  = PatternFill("solid", fgColor=C["medium"])
    cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[ri].height = 20
    ri += 1

    for act in not_enriched:
        ws.row_dimensions[ri].height = 30
        bg = C["not_enriched"]
        reg_row = id_to_row.get(act["activity_id"], 3)
        cell = ws.cell(row=ri, column=1)
        wrap_cell(cell, act["activity_id"], bold=True,
                 color=C["high_fg"], bg=bg,
                 link=f"#'Compliance Register'!A{reg_row}")

        vals = [act["section_no"], act["form_no"], "", "", "", "", "", "", ""]
        for ci, v in enumerate(vals, 2):
            cell = ws.cell(row=ri, column=ci)
            wrap_cell(cell, v or "—", size=9, bg=bg)
        ri += 1

    return ws


# ─────────────────────────────────────────────────────────────────────────────
# SHEET 4: SUMMARY DASHBOARD
# ─────────────────────────────────────────────────────────────────────────────

def build_summary_sheet(wb, activities, data):
    ws = wb.create_sheet("Summary Dashboard")

    ws.merge_cells("A1:F1")
    t = ws["A1"]
    t.value = "COMPANIES ACT 2013 — COMPLIANCE REGISTER SUMMARY"
    t.font  = Font(bold=True, size=14, color=C["header_fg"], name="Arial")
    t.fill  = PatternFill("solid", fgColor=C["navy"])
    t.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 32

    def stat_row(ws, row, label, value, pct=None):
        lc = ws.cell(row=row, column=1)
        lc.value = label
        lc.font  = Font(name="Arial", size=10, bold=True)
        lc.alignment = Alignment(vertical="center")
        apply_border(lc)

        vc = ws.cell(row=row, column=2)
        vc.value = value
        vc.font  = Font(name="Arial", size=12, bold=True, color=C["sec_no"])
        vc.alignment = Alignment(horizontal="center", vertical="center")
        apply_border(vc)

        if pct is not None:
            pc = ws.cell(row=row, column=3)
            pc.value = pct
            pc.font  = Font(name="Arial", size=10, color="555555")
            pc.alignment = Alignment(horizontal="center")
            apply_border(pc)

        ws.row_dimensions[row].height = 22

    total      = len(activities)
    enriched   = sum(1 for a in activities if a["rules_enriched"] is True)
    has_form   = sum(1 for a in activities if a["form_no"] and a["form_no"] != "—")
    has_dead   = sum(1 for a in activities if a["deadline_days"])
    from_act   = sum(1 for a in activities if a["source"] == "act")
    from_rules = sum(1 for a in activities if a["source"] == "rules")
    chained    = sum(1 for a in activities if a["upstream_chain"] or a["downstream_chain"])

    pct = lambda n: f"{n/total*100:.1f}%" if total else "0%"

    row = 3
    ws.merge_cells(f"A{row}:C{row}")
    ws.cell(row=row, column=1).value = "OVERALL STATISTICS"
    ws.cell(row=row, column=1).font  = Font(bold=True, size=11,
                                             color=C["header_fg"], name="Arial")
    ws.cell(row=row, column=1).fill  = PatternFill("solid", fgColor=C["sub_header"])
    ws.cell(row=row, column=1).alignment = Alignment(horizontal="center")
    ws.row_dimensions[row].height = 20
    row += 1

    stats = [
        ("Total Compliance Activities", total, None),
        ("From Act Extraction",         from_act,   pct(from_act)),
        ("From Rules Only",             from_rules, pct(from_rules)),
        ("Rules Enriched",              enriched,   pct(enriched)),
        ("Have Real Form Number",       has_form,   pct(has_form)),
        ("Have Deadline (days)",        has_dead,   pct(has_dead)),
        ("In Dependency Chain",         chained,    pct(chained)),
    ]
    for label, val, pct_val in stats:
        stat_row(ws, row, label, val, pct_val)
        row += 1

    row += 1

    # By obligated party
    ws.merge_cells(f"A{row}:C{row}")
    ws.cell(row=row, column=1).value = "BY OBLIGATED PARTY"
    ws.cell(row=row, column=1).font  = Font(bold=True, size=11,
                                             color=C["header_fg"], name="Arial")
    ws.cell(row=row, column=1).fill  = PatternFill("solid", fgColor=C["sub_header"])
    ws.cell(row=row, column=1).alignment = Alignment(horizontal="center")
    ws.row_dimensions[row].height = 20
    row += 1

    from collections import Counter
    party_counts = Counter(a["obligated_party"] for a in activities)
    for party, count in party_counts.most_common():
        stat_row(ws, row, party.replace("_", " ").title(), count, pct(count))
        row += 1

    row += 1

    # By compliance type
    ws.merge_cells(f"A{row}:C{row}")
    ws.cell(row=row, column=1).value = "BY COMPLIANCE TYPE"
    ws.cell(row=row, column=1).font  = Font(bold=True, size=11,
                                             color=C["header_fg"], name="Arial")
    ws.cell(row=row, column=1).fill  = PatternFill("solid", fgColor=C["sub_header"])
    ws.cell(row=row, column=1).alignment = Alignment(horizontal="center")
    ws.row_dimensions[row].height = 20
    row += 1

    type_counts = Counter(a["compliance_type"] for a in activities)
    for ctype, count in type_counts.most_common():
        stat_row(ws, row, ctype.replace("_", " ").title(), count, pct(count))
        row += 1

    # Column widths
    ws.column_dimensions["A"].width = 32
    ws.column_dimensions["B"].width = 12
    ws.column_dimensions["C"].width = 12

    return ws


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(
        description="Convert compliance JSON to Excel workbook"
    )
    p.add_argument("--input",  type=Path,
                   default=Path("output/final_compliance_enriched.json"),
                   help="Input JSON file")
    p.add_argument("--output", type=Path,
                   default=Path("output/compliance_register.xlsx"),
                   help="Output Excel file")
    args = p.parse_args()

    print("=" * 60)
    print("COMPLIANCE JSON → EXCEL")
    print("=" * 60)

    print(f"Loading: {args.input}")
    data, activities, id_to_row = load_data(args.input)
    print(f"Activities loaded: {len(activities)}")

    wb = Workbook()

    print("Building Sheet 1: Compliance Register...")
    build_register_sheet(wb, activities, id_to_row)

    print("Building Sheet 2: Dependency Chains...")
    build_dependency_sheet(wb, activities, id_to_row)

    print("Building Sheet 3: Rules Enrichment...")
    build_enrichment_sheet(wb, activities, id_to_row)

    print("Building Sheet 4: Summary Dashboard...")
    build_summary_sheet(wb, activities, data)

    # Set tab colors
    wb["Compliance Register"].sheet_properties.tabColor   = "1B3A6B"
    wb["Dependency Chains"].sheet_properties.tabColor     = "2E5FA3"
    wb["Rules Enrichment"].sheet_properties.tabColor      = "276221"
    wb["Summary Dashboard"].sheet_properties.tabColor     = "C55A11"

    args.output.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(args.output))

    print()
    print("=" * 60)
    print(f"Saved: {args.output}")
    print()
    print("SHEETS:")
    print("  Sheet 1 — Compliance Register (all activities, sortable/filterable)")
    print("  Sheet 2 — Dependency Chains (click activity ID to trace chain)")
    print("  Sheet 3 — Rules Enrichment (forms, procedures, signatories)")
    print("  Sheet 4 — Summary Dashboard (coverage stats)")
    print()
    print("CLICKABLE LINKS:")
    print("  • Activity ID in Register → jumps to Dependency Chains sheet")
    print("  • Activity ID in Dependency sheet → jumps back to Register")
    print("  • Depends On cell → jumps to that activity in Dependency sheet")
    print("  • Enables cell → jumps to that activity in Dependency sheet")
    print("=" * 60)


if __name__ == "__main__":
    main()