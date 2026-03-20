"""
rule_structure.py  v7.0
=======================
Parses Indian Companies Act Rules (plain text) into clean, pipeline-ready JSON.

ROLE IN PIPELINE
  Phase 2 — Rules Extraction.
  This script is a STRUCTURAL PARSER only. It converts raw Rules text into a
  clean, navigable JSON hierarchy that Manus AI reads in Phase 2 (extraction)
  and Phase 3 (mapping to Act activities).

  Compliance intelligence — obligation classification, activity identification,
  obligated party, compliance type, frequency — is entirely the job of Manus AI
  in Phases 2 and 3. This script does NOT extract compliance activities.

WHAT THIS SCRIPT PRODUCES
  For each rule: a complete structural hierarchy (chapters → rules → sub-rules
  → clauses → sub-clauses → provisos) plus a compliance_data block containing
  lightweight signals that help Manus navigate and enrich the rule:

    act_section_refs    — which Act sections this Rule operationalises
                          (the critical bridge used in Phase 3 mapping)
    deadlines           — deadline amounts/units tagged to their sub-rule
    form_references     — form numbers cited (e.g. Form MGT-7, Form-A)
    annexure_references — which annexures are referenced inline
    fee_schedule        — fee amounts with payer context
    compliance_signals  — raw "shall" obligation lines (for Manus context)
    penalties           — penalty lines (for Manus context)
    provisos            — "Provided that..." strings

  Annexures are fully parsed into a structured top-level annexures[] block:
    Annexure-I   → code_of_conduct      (30 CoC obligations with sections)
    Annexure-II  → forms                (Forms A-E: purpose, fields, attachments, fee, filer)
    Annexure-III → governance_and_bye_laws (parts + compliance requirements)
    Annexure-IV  → qualification_matrix (per asset class qualification data)
    Annexure-V   → fee_schedule         (Table-I / Table-II structured fee rows)

DIFFERENCE FROM ACT PARSER (structure_parsing.py)
  Acts use:   "123. Title—"
  Rules use:  "4. Title."  /  "4. Title.-"  /  "4. [Title].─"
  Sub-rule (1) may appear on the SAME LINE as the rule header or the next line.

OUTPUT SCHEMA
  {
    document:  {document_name, source_file, gsr_number, notification_date,
                amended, authorising_sections},
    stats:     {chapters, rules, sub_rules, compliance_signals, deadlines,
                penalties, schedules, annexures, forms_extracted, code_of_conduct_items},
    chapters:  [
      {
        chapter_no, chapter_title,
        rules: [
          {
            rule_no, rule_title, chapter_no, chapter_title,
            subsections: [
              {subsection_no, text,
               clauses: [{clause_no, text,
                          sub_clauses: [{sub_clause_no, text}]}]}
            ],
            provisos: [...],
            compliance_data: {
              act_section_refs,    ← CRITICAL: bridge to Act activities in Phase 3
              deadlines,           ← [{sub_rule_no, deadline_text, amount, unit, basis}]
              form_references,     ← ["Form-A", "MGT-7", ...]
              annexure_references, ← ["Annexure-I", "Annexure-V", ...]
              fee_schedule,        ← [{amount_text, payer, purpose, table_ref?}]
              compliance_signals,  ← raw "shall" lines for Manus context
              penalties,           ← "shall be punishable/suspended/..." lines
              provisos,            ← "Provided that..." strings
            }
          }
        ]
      }
    ],
    schedules: [...],
    annexures: [...]
  }

Usage:
    python rule_structure.py input.txt output.json
    python rule_structure.py --folder ./rules_txt --output_folder ./output
"""

import re
import json
import os
import argparse
from pathlib import Path
from typing import List, Dict, Optional, Tuple


# ─────────────────────────────────────────────────────────────────────────────
# GARBAGE STRIPPING  (printer watermarks, footnotes)
# ─────────────────────────────────────────────────────────────────────────────

def _strip_garbage(text: str) -> str:
    """Remove printer watermarks and amendment footnotes."""
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    # Printer watermarks
    text = re.sub(r'(?m)^Print For:.*$', '', text)
    text = re.sub(r'(?m)^IBC Laws\s*$', '', text)
    text = re.sub(r'(?m)^www\.\S+\s*$', '', text)
    text = re.sub(r'Printed:\s+\d{2}\.\d{2}\.\d{4}', '', text)
    # Amendment footnotes at end: "1. Substituted by..." "2. Inserted by..."
    text = re.sub(r'(?m)^\d+\.\s+(?:Substituted|Inserted|Omitted|Numbered|Subs\.)\s+by\b.*$', '', text)
    text = re.sub(r'(?m)^\d+\.\s+Last\s+amendment\s+on\b.*$', '', text)
    # Collapse excess blank lines
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text


# ─────────────────────────────────────────────────────────────────────────────
# POSITION-BASED HELPERS  (copied from structure_parsing.py)
# ─────────────────────────────────────────────────────────────────────────────

def _is_real_subsection(text: str, match_start: int, max_seen_no: int = 0) -> bool:
    """
    A sub-rule marker (1), (2)... is real only at the start of a line.
    Also applies monotonic sequence check to reject inline cross-references
    like "sub-rules (1) to (5)" which would produce a false (1) match.
    Directly from structure_parsing.py.
    """
    preceding = text.rfind('\n', 0, match_start)
    between = text[:match_start] if preceding == -1 else text[preceding + 1:match_start]
    if between.strip() != '':
        return False
    if max_seen_no:
        m = re.search(r'\((\d+)\)', text[match_start:match_start + 6])
        if m:
            try:
                if int(m.group(1)) < max_seen_no:
                    return False
            except ValueError:
                pass
    return True


def _is_real_clause(text: str, match_start: int) -> bool:
    """
    A clause marker (a), (b)... is real only at the start of a line.
    Directly from structure_parsing.py.
    """
    preceding = text.rfind('\n', 0, match_start)
    between = text[:match_start] if preceding == -1 else text[preceding + 1:match_start]
    return between.strip() == ''


def _parse_clauses(text_block: str) -> Tuple[str, List[Dict]]:
    """
    Parse lettered clauses (a)(b)(c)... and roman sub-clauses (i)(ii)...
    Returns (intro_text, clauses_list).
    Directly from structure_parsing.py — not changed.
    """
    clause_pattern = re.compile(r'\(([a-z]{1,2})\)')
    raw_clause_matches = list(clause_pattern.finditer(text_block))
    real_clause_matches = [
        m for m in raw_clause_matches
        if _is_real_clause(text_block, m.start())
    ]

    if not real_clause_matches:
        return text_block, []

    intro_text = text_block[:real_clause_matches[0].start()].strip()
    clauses = []

    for k, clause_match in enumerate(real_clause_matches):
        clause_no = clause_match.group(1)
        clause_start = clause_match.end()
        clause_end = (
            real_clause_matches[k + 1].start()
            if k + 1 < len(real_clause_matches)
            else len(text_block)
        )
        clause_text = text_block[clause_start:clause_end].strip()

        # Sub-clauses (i)(ii)(iii)...
        sub_clause_pattern = re.compile(r'\(([ivxlc]+)\)')
        raw_sc = list(sub_clause_pattern.finditer(clause_text))
        real_sc = [m for m in raw_sc if _is_real_clause(clause_text, m.start())]

        if real_sc:
            sc_intro = clause_text[:real_sc[0].start()].strip()
            sub_clauses = []
            for p, sc_match in enumerate(real_sc):
                sc_start = sc_match.end()
                sc_end = (
                    real_sc[p + 1].start()
                    if p + 1 < len(real_sc)
                    else len(clause_text)
                )
                sub_clauses.append({
                    "sub_clause_no": sc_match.group(1),
                    "text":          clause_text[sc_start:sc_end].strip()
                })
            clauses.append({
                "clause_no":   clause_no,
                "text":        sc_intro,
                "sub_clauses": sub_clauses
            })
        else:
            clauses.append({
                "clause_no": clause_no,
                "text":      clause_text
            })

    return intro_text, clauses


def _parse_subsections(body: str) -> List[Dict]:
    """
    Parse sub-rules (1)(2)(3)... from a rule body.
    Identical logic to structure_parsing.py's subsection parsing.

    If no sub-rules found: attempts clause-level parsing on the body directly
    (handles rules like Rule 3 / Rule 5 that have clauses but no sub-rule numbers).
    """
    sub_pattern = re.compile(r'\((\d+)\)')
    raw_matches = list(sub_pattern.finditer(body))

    real_matches = []
    max_no = 0
    for m in raw_matches:
        cand_m = re.match(r'\((\d+)\)', body[m.start():m.start() + 6])
        cand_no = int(cand_m.group(1)) if cand_m else 0
        if _is_real_subsection(body, m.start(), max_seen_no=max_no):
            if cand_no <= max_no and max_no > 0:
                continue   # regression = inline reference, skip
            real_matches.append(m)
            max_no = max(max_no, cand_no)

    # ── Has sub-rules ─────────────────────────────────────────────────────────
    if real_matches:
        subsections = []
        for j, sub_match in enumerate(real_matches):
            sub_no = sub_match.group(1)
            sub_start = sub_match.end()
            sub_end = (
                real_matches[j + 1].start()
                if j + 1 < len(real_matches)
                else len(body)
            )
            sub_text = body[sub_start:sub_end].strip()
            intro_text, clauses = _parse_clauses(sub_text)

            entry: Dict = {
                "subsection_no": sub_no,
                "text":          intro_text if clauses else sub_text,
            }
            if clauses:
                entry["clauses"] = clauses
            subsections.append(entry)
        return subsections

    # ── No sub-rules — try clause parsing at top level ────────────────────────
    # (mirrors the structure_parsing.py fix for Section 2 / Definitions)
    intro_text, clauses = _parse_clauses(body)
    if clauses:
        entry: Dict = {
            "subsection_no": None,
            "text":          intro_text,
        }
        if clauses:
            entry["clauses"] = clauses
        return [entry]

    # Plain text — no sub-rules, no clauses
    return [{
        "subsection_no": None,
        "text":          body,
    }]


# ─────────────────────────────────────────────────────────────────────────────
# RULE HEADER PATTERN
# ─────────────────────────────────────────────────────────────────────────────
#
# Matches:  "1. [Short title].─"
#           "2. Definitions."
#           "4. Long Title.- (1) body on same line"
#           "6. Application for certificate of registration."
#
# Title ends at the first period that is followed by:
#   - a dash/separator character (.-  .—  .–  .─  .‐)
#   - OR end of line / whitespace (plain period ending)
#
# The match CONSUMES the rule number + period + title + period + optional dash.
# Body = everything from match.end() stripped.
# Because body is stripped, (1) at the start IS at position 0 = "line start"
# for _is_real_subsection.

RULE_HDR = re.compile(
    r'(?m)^(\d{1,3}[A-Z]?)\.'
    r'[ \t]+'
    r'((?:\[[^\]]+\]|[^\n.\u2014\u2013])+(?:\n(?!\()(?:[^\n.\u2014\u2013])+)?)'
    r'\.'
    r'[ \t]*[\u2014\u2013\u2500\-\u2010]*'
)


def _is_real_rule(text: str, match_start: int) -> bool:
    """Rule header must start at the very beginning of a line."""
    preceding = text.rfind('\n', 0, match_start)
    between = text[:match_start] if preceding == -1 else text[preceding + 1:match_start]
    return between.strip() == ''


# ─────────────────────────────────────────────────────────────────────────────
# CHAPTER DETECTION
# ─────────────────────────────────────────────────────────────────────────────

def _parse_chapters(text: str) -> List[Dict]:
    """
    Detect chapters. Pattern: "Chapter I\nTitle".
    Title may span TWO lines (e.g. Chapter IV in Registered Valuers Rules:
    "Cancellation or Suspension of Certificate of Registration or\nRecognition")
    — mirrors the two-line title fix in structure_parsing.py.
    Body start is advanced past all title lines to the first rule header.
    Returns list of {chapter_no, chapter_title, start, end}.
    If no chapters, returns one synthetic entry covering all text.
    """
    pat = re.compile(r'(?m)^Chapter\s+([IVXivxLCDM]+)\s*\n', re.I)
    matches = list(pat.finditer(text))
    if not matches:
        return [{"chapter_no": "", "chapter_title": "", "start": 0, "end": len(text)}]

    _rule_first = re.compile(r'\d{1,3}[A-Z]?\.')

    def _chapter_body_start(match_end: int, chapter_end: int) -> tuple:
        """
        Walk forward from match_end collecting title lines until we hit
        a rule header or a blank line. Returns (title, body_start).
        """
        title_lines = []
        pos = match_end
        while pos < chapter_end:
            nl = text.find('\n', pos)
            nl = nl if nl != -1 else chapter_end
            line = text[pos:nl].strip()
            if not line:
                pos = nl + 1
                break
            if _rule_first.match(line):
                break
            title_lines.append(line)
            pos = nl + 1
        return ' '.join(title_lines), pos

    chapters = []
    for i, m in enumerate(matches):
        ch_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        title, body_start = _chapter_body_start(m.end(), ch_end)
        chapters.append({
            "chapter_no":    m.group(1).upper(),
            "chapter_title": title,
            "start":         body_start,
            "end":           ch_end,
        })
    return chapters



# ─────────────────────────────────────────────────────────────────────────────
# ANNEXURE SEPARATION  (Rules-specific — not present in Acts)
# ─────────────────────────────────────────────────────────────────────────────
# Rules documents (e.g. Registered Valuers) contain ANNEXURE-I, ANNEXURE-II
# sections after the main rules body. These contain forms, code of conduct,
# and bye-laws whose numbered items (1. Name, 6. PAN No...) would match
# the rule header pattern and create fake rules.
# Solution: detect the FIRST all-caps ANNEXURE heading and split body from annexures.

RE_ANNEXURE_HDG = re.compile(r'(?m)^\[?ANNEXURE[\s\-–—]*([IVX]+|\d+)\]?\s*$')


def _separate_annexures(text: str):
    """
    Split text into (rules_body, annexures_text).
    Handles heading variants: ANNEXURE-I, ANNEXURE – III, [ANNEXURE-V
    Inline references like "in Form-A of Annexure-II along with" are NOT headings.
    """
    m = RE_ANNEXURE_HDG.search(text)
    if not m:
        return text, ""
    line_start = text.rfind('\n', 0, m.start()) + 1
    return text[:line_start], text[line_start:]


def _parse_annexures(annexures_text: str) -> List[Dict]:
    """
    Parse the annexures section into structured data.
    Handles:
      ANNEXURE-I   → Code of Conduct (numbered obligations)
      ANNEXURE-II  → Forms A, B, C, D, E (with form fields)
      ANNEXURE-III → Governance structure + Model Bye-Laws
      ANNEXURE-IV  → Qualification matrix per asset class
      ANNEXURE-V   → Fee tables (Table-I and Table-II)
    """
    if not annexures_text.strip():
        return []

    # Split into individual annexure blocks — matches all heading variants
    split_pat = re.compile(r'(?m)^\[?ANNEXURE[\s\-–—]*([IVX]+|\d+)\]?\s*$')
    matches = list(split_pat.finditer(annexures_text))
    if not matches:
        return [{"annexure_id": "UNKNOWN", "raw_content": annexures_text.strip()}]

    annexures = []
    for i, m in enumerate(matches):
        ann_id = f"Annexure-{m.group(1).upper()}"
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(annexures_text)
        content = annexures_text[start:end].strip()

        # Title line (first non-blank line after heading)
        title = ""
        see_ref = ""
        content_lines = content.splitlines()
        for ln in content_lines[:6]:
            s = ln.strip()
            if not s:
                continue
            if re.match(r'^\(See|^\[See', s, re.I):
                see_ref = s
                continue
            if not title and len(s) > 5:
                title = s
                break

        entry: Dict = {
            "annexure_id": ann_id,
            "see_ref":     see_ref,
            "title":       title,
        }

        ann_upper = ann_id.upper()
        ann_roman = m.group(1).upper()   # just the roman/number part e.g. "I", "II", "III"

        if ann_roman == "I":
            # Annexure-I: Code of Conduct
            entry["type"] = "code_of_conduct"
            entry["obligations"] = _parse_code_of_conduct(content)

        elif ann_roman == "II":
            # Annexure-II: Forms A–E
            entry["type"] = "forms"
            entry["forms"] = _parse_annexure_forms(content)

        elif ann_roman == "III":
            # Annexure-III: Governance Structure + Model Bye-Laws for RVOs
            entry["type"] = "governance_and_bye_laws"
            entry["parts"] = _parse_annexure_parts(content)
            entry["compliance_requirements"] = _extract_governance_obligations(content)

        elif ann_roman == "IV":
            # Annexure-IV: Qualification matrix
            entry["type"] = "qualification_matrix"
            entry["asset_class_qualifications"] = _parse_qualification_matrix(content)

        elif ann_roman == "V":
            # Annexure-V: Fee tables
            entry["type"] = "fee_schedule"
            entry["fee_tables"] = _parse_fee_tables(content)

        else:
            entry["type"] = "other"
            entry["raw_content"] = content

        annexures.append(entry)

    return annexures


def _parse_code_of_conduct(text: str) -> List[Dict]:
    """Parse numbered CoC obligations into structured list."""
    obligations = []
    # Numbered items: "1. A valuer shall..."  or bare paragraphs with headings
    item_pat = re.compile(r'(?m)^(\d+)\.\s+(.+?)(?=\n\d+\.|\Z)', re.DOTALL)
    heading_pat = re.compile(
        r'^(Integrity|Independence|Professional Competence|Confidentiality'
        r'|Information Management|Gifts|Remuneration|Occupation)',
        re.I | re.M
    )
    # Collect section headings
    headings = {m.start(): m.group(1) for m in heading_pat.finditer(text)}

    for m in item_pat.finditer(text):
        num = m.group(1)
        body = re.sub(r'\s+', ' ', m.group(2)).strip()
        # Determine section heading (closest heading before this item)
        section = "General"
        for pos, hd in sorted(headings.items()):
            if pos <= m.start():
                section = hd
        obligations.append({
            "item_no":    num,
            "section":    section,
            "obligation": body[:300],
            "compliance_type": "ongoing" if re.search(r'\bshall\b', body, re.I) else "informational",
        })
    return obligations


def _parse_annexure_forms(text: str) -> List[Dict]:
    """Parse Forms A–E from Annexure-II content."""
    forms = []
    # Match FORM-A, FORM-B, FORM-C etc. (all-caps as they appear in the text)
    form_pat = re.compile(r'(?m)^FORM[\s\-]*([A-E])\s*$')
    matches = list(form_pat.finditer(text))
    for i, m in enumerate(matches):
        form_id = f"Form-{m.group(1).upper()}"
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        fcontent = text[start:end].strip()

        # Extract see_ref (first line like "(See sub-rule (1) of rule 6)")
        see_m = re.match(r'^\(See[^\)]+\)', fcontent)
        see_ref = see_m.group(0) if see_m else ""

        # Extract sections (A. PERSONAL DETAILS, B. EDUCATION...)
        sections = _parse_form_sections(fcontent)

        # Extract required attachments from F. ATTACHMENTS section
        attachments = _parse_form_attachments(fcontent)

        forms.append({
            "form_id":     form_id,
            "see_ref":     see_ref,
            "purpose":     _infer_form_purpose(form_id, fcontent),
            "sections":    sections,
            "attachments": attachments,
            "filing_fee":  _infer_form_fee(form_id),
            "filer":       _infer_form_filer(form_id),
        })
    return forms


def _infer_form_purpose(form_id: str, text: str) -> str:
    key = form_id.upper().replace("FORM-", "Form-")
    purposes = {
        "Form-A": "Application for registration as valuer — Individual",
        "Form-B": "Application for registration as valuer — Partnership Entity / Company",
        "Form-C": "Certificate of Registration as Valuer (issued by Authority)",
        "Form-D": "Application for recognition as Registered Valuers Organisation",
        "Form-E": "Certificate of Recognition as Registered Valuers Organisation (issued by Authority)",
    }
    return purposes.get(key, f"Form {form_id} — purpose undetermined")


def _infer_form_fee(form_id: str) -> Optional[str]:
    key = form_id.upper().replace("FORM-", "Form-")
    fees = {
        "Form-A": "Rs. 5,000 (non-refundable) — [Rule 6(1)]",
        "Form-B": "Rs. 10,000 (non-refundable) — [Rule 6(2)]",
        "Form-C": None,   # Certificate issued by Authority, no applicant fee
        "Form-D": "Rs. 1,00,000 (non-refundable) — [Rule 13(1)]",
        "Form-E": None,
    }
    return fees.get(key)


def _infer_form_filer(form_id: str) -> str:
    key = form_id.upper().replace("FORM-", "Form-")
    filers = {
        "Form-A": "individual_valuer_applicant",
        "Form-B": "entity_valuer_applicant",
        "Form-C": "authority",
        "Form-D": "rvo_applicant",
        "Form-E": "authority",
    }
    return filers.get(key, "applicant")


def _parse_form_sections(text: str) -> List[Dict]:
    """Parse lettered sections (A. PERSONAL DETAILS, B. EDUCATION...) from a form."""
    sections = []
    sec_pat = re.compile(r'(?m)^([A-Z])\.\s+([A-Z][A-Z ,/&]+)$')
    matches = list(sec_pat.finditer(text))
    for i, m in enumerate(matches):
        sec_id = m.group(1)
        sec_title = m.group(2).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        sec_content = text[start:end].strip()
        # Extract numbered fields within the section
        fields = []
        field_pat = re.compile(r'(?m)^(\d+)\.\s+(.+)$')
        for fm in field_pat.finditer(sec_content):
            fields.append({
                "field_no":   fm.group(1),
                "field_name": fm.group(2).strip()[:80],
            })
        sections.append({
            "section_id":    sec_id,
            "section_title": sec_title,
            "fields":        fields,
        })
    return sections


def _parse_form_attachments(text: str) -> List[str]:
    """Extract list of required attachments from form F. ATTACHMENTS section."""
    attachments = []
    # Find attachments section
    att_m = re.search(r'F\.\s+ATTACHMENTS\s*\n(.*?)(?:\n[A-Z]\.|$)', text, re.DOTALL | re.I)
    if not att_m:
        att_m = re.search(r'ATTACHMENTS\s*\n(.*?)(?:\n[A-Z]\.|$)', text, re.DOTALL | re.I)
    if att_m:
        block = att_m.group(1)
        for m in re.finditer(r'(?m)^\d+\.\s+(.+)$', block):
            attachments.append(m.group(1).strip()[:120])
    return attachments


def _parse_annexure_parts(text: str) -> List[Dict]:
    """Parse Part I, Part II etc from Annexure-III."""
    parts = []
    part_pat = re.compile(r'(?m)^Part\s+([IVX]+)\s*$', re.I)
    matches = list(part_pat.finditer(text))
    for i, m in enumerate(matches):
        part_id = m.group(1).upper()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        content = text[start:end].strip()
        # Title
        title_lines = []
        for ln in content.splitlines()[:3]:
            s = ln.strip()
            if s and re.match(r'^[A-Z0-9\s,\-\.]+$', s):
                title_lines.append(s)
            else:
                break
        parts.append({
            "part_id":    part_id,
            "title":      " ".join(title_lines).strip(),
            "raw_content": content[:500],
        })
    return parts


def _extract_governance_obligations(text: str) -> List[Dict]:
    """
    Extract bye-law obligations from Annexure-III (RVO governance structure).
    These are the structural compliance requirements embedded in the governance
    bye-laws — useful for Manus context, not pre-classified compliance activities.
    """
    obligations = []
    byelaw_pat = re.compile(r'(?m)^(\d+)\.\s+(.+?)(?=\n\d+\.|\Z)', re.DOTALL)
    for m in byelaw_pat.finditer(text):
        body = re.sub(r'\s+', ' ', m.group(2)).strip()
        if not re.search(r'\bshall\b', body, re.I):
            continue
        obligations.append({
            "bye_law_no": m.group(1),
            "obligation": body[:250],
        })
    return obligations[:30]  # cap at 30 to avoid bloat


def _parse_qualification_matrix(text: str) -> List[Dict]:
    """
    Parse Annexure-IV qualification matrix by asset class.
    Produces deduplicated list of asset classes with their qualification
    requirements and minimum experience years.
    """
    # Canonical asset class names in order of appearance
    AC_CANONICAL = {
        "plant and machinery":             "Plant and Machinery",
        "land and building":               "Land and Building",
        "securities or financial assets":  "Securities or Financial Assets",
        "any other asset class":           "Any Other Asset Class",
    }
    ac_pat = re.compile(
        r'(Plant\s+and\s+Machinery|Land\s+and\s+Building'
        r'|Securities\s+or\s+Financial\s+Assets'
        r'|Any\s+other\s+asset\s+class)',
        re.I
    )

    # Split text into paragraphs for qualification blocks
    blocks: Dict[str, List[str]] = {}
    current_ac: Optional[str] = None
    for line in text.splitlines():
        ac_m = ac_pat.match(line.strip())
        if ac_m:
            key = AC_CANONICAL.get(ac_m.group(1).lower().strip(),
                                   ac_m.group(1).strip())
            if key not in blocks:
                blocks[key] = []
                current_ac = key
            continue
        if current_ac and line.strip():
            blocks[current_ac].append(line.strip())

    result = []
    for ac_name, lines in blocks.items():
        combined = " ".join(lines)
        # Extract experience years
        exp_years: List[str] = re.findall(r'(\w+)\s+years?', combined, re.I)
        # Extract qualification bullets
        qual_items = []
        for bullet_m in re.finditer(r'\((?:i+|[ivx]+)\)\s+([^()]+)', combined):
            q_text = re.sub(r'\s+', ' ', bullet_m.group(1)).strip()
            if len(q_text) > 10:
                exp_m = re.search(r'(\w+)\s+years?', q_text, re.I)
                qual_items.append({
                    "qualification_text":    q_text[:200],
                    "min_experience_years":  exp_m.group(1) if exp_m else None,
                })

        # Fallback: whole block as single entry
        if not qual_items:
            combined_clean = re.sub(r'\s+', ' ', combined).strip()
            if combined_clean:
                exp_m = re.search(r'(\w+)\s+years?', combined_clean, re.I)
                qual_items.append({
                    "qualification_text":    combined_clean[:200],
                    "min_experience_years":  exp_m.group(1) if exp_m else None,
                })

        result.append({
            "asset_class":              ac_name,
            "qualifications":           qual_items,
            "experience_years_mentioned": list(dict.fromkeys(
                y for y in exp_years if y.lower() not in ("experience", "year")
            )),
        })
    return result


def _infer_fee_table_subject(table_id: str, text: str) -> str:
    """Table-I is always for registered valuers; Table-II is always for RVOs."""
    tid = table_id.upper()
    if tid == "TABLE-I":
        return "registered_valuer"
    if tid == "TABLE-II":
        return "registered_valuers_organisation"
    tl = text.lower()
    if "registered valuer" in tl and "organisation" not in tl:
        return "registered_valuer"
    if "organisation" in tl or "rvo" in tl:
        return "registered_valuers_organisation"
    return table_id


def _parse_fee_tables(text: str) -> List[Dict]:
    """
    Parse Table-I and Table-II from Annexure-V.

    TABLE-I  → fees for registered valuer detail changes
               Two columns: Individual fee | Entity fee
    TABLE-II → fees for RVO changes
               Single fee column
    """
    tables = []
    table_pat = re.compile(r'TABLE[\s\-–—]*([IVX]+)\b', re.I)
    matches = list(table_pat.finditer(text))

    for i, m in enumerate(matches):
        table_id = f"Table-{m.group(1).upper()}"
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        block = text[start:end].strip()

        # Title: first bracketed string of reasonable length
        title = ""
        title_m = re.search(r'\[([^\]]{10,150})\]', block[:500])
        if title_m:
            title = re.sub(r'\s+', ' ', title_m.group(1)).strip()

        applies_to = _infer_fee_table_subject(table_id, block)

        # Detect two-column layout (Individual | Entity)
        two_col = bool(re.search(
            r'Individual\s*[\n\r]*\s*\(i\)\s*.*\(ii\)|Individual\s+Entity',
            block, re.I | re.DOTALL
        ))

        rows = []
        for line in block.splitlines():
            line = line.strip()
            if not line:
                continue
            # Skip header / footer lines
            if re.match(
                r'^(?:Sl\.?\s*No\.?|Particulars|Individual|Entity'
                r'|\(1\)|\(2\)|\(3\)|\*\s*plus|plus\s+Goods)',
                line, re.I
            ):
                continue

            # Primary match: "N. Description text    amount1 [amount2]"
            row_m = re.match(
                r'^(\d+)\.\s+'                        # sl_no
                r'(.+?)\s{2,}'                        # description up to spacing gap
                r'((?:Nil|[\d,]+)(?:\s*/[-\s]?)?'    # first amount
                r'(?:\s+(?:Nil|[\d,]+)(?:\s*/[-\s]?)?)?)\s*$',  # optional second
                line
            )
            if row_m:
                desc_raw = row_m.group(2)
                raw_amt  = row_m.group(3).strip()
                amounts  = re.findall(r'Nil|[\d,]+', raw_amt)

                # Check if fees are EMBEDDED inside the description text
                # e.g. "Transfer of membership of Registered Valuers 500/- 1,000/-"
                embedded = re.findall(r'Nil|[\d,]+(?=\s*/)', desc_raw)
                if two_col and embedded and len(embedded) >= 2 and not amounts:
                    amounts = embedded
                    # Clean the description by stripping trailing fee text
                    desc_clean = re.sub(r'\s+(?:Nil|[\d,]+(?:\s*/[-\s]?)?)+\s*$', '', desc_raw)
                else:
                    desc_clean = desc_raw
                    # Also try: description embeds both fees at its end
                    if two_col and len(amounts) < 2:
                        tail_fees = re.findall(r'(?:Nil|[\d,]+)\s*/?-?', desc_raw[-30:])
                        if len(tail_fees) >= 2:
                            amounts = [re.sub(r'[^0-9a-zA-Z,]', '', f) or 'Nil'
                                       for f in tail_fees[:2]]
                            desc_clean = re.sub(
                                r'\s+(?:Nil|[\d,]+\s*/?-?\s*){1,3}\s*$', '', desc_raw
                            )

                desc = re.sub(r'\s+', ' ', desc_clean).strip()
                row: Dict = {
                    "sl_no":       row_m.group(1),
                    "description": desc[:100],
                }
                if two_col and len(amounts) >= 2:
                    row["fee_individual"] = "Nil" if amounts[0] == "Nil" else f"Rs. {amounts[0]}"
                    row["fee_entity"]     = "Nil" if amounts[1] == "Nil" else f"Rs. {amounts[1]}"
                elif amounts:
                    row["fee_amount"] = "Nil" if amounts[0] == "Nil" else f"Rs. {amounts[0]}"
                rows.append(row)
                continue

            # Fallback: numbered line containing any fee amount
            if re.match(r'^\d+\.', line):
                # Try to extract embedded fees at end of line
                fee_matches = re.findall(r'(Nil|[\d,]+)\s*/?-', line)
                num_m = re.match(r'^(\d+)\.', line)
                if fee_matches:
                    # Strip fees from description
                    desc = re.sub(r'\s+(?:Nil|[\d,]+\s*/?-?\s*){1,3}\s*$', '', line)
                    desc = re.sub(r'\s+', ' ', desc).strip()
                    row = {
                        "sl_no":       num_m.group(1) if num_m else "?",
                        "description": desc[:100],
                    }
                    if two_col and len(fee_matches) >= 2:
                        row["fee_individual"] = "Nil" if fee_matches[0] == "Nil" else f"Rs. {fee_matches[0]}"
                        row["fee_entity"]     = "Nil" if fee_matches[1] == "Nil" else f"Rs. {fee_matches[1]}"
                    else:
                        row["fee_amount"] = "Nil" if fee_matches[0] == "Nil" else f"Rs. {fee_matches[0]}"
                    rows.append(row)

        tables.append({
            "table_id":   table_id,
            "title":      title,
            "applies_to": applies_to,
            "two_column": two_col,
            "fee_rows":   rows,
        })
    return tables


# ─────────────────────────────────────────────────────────────────────────────
# SCHEDULE DETECTION & PARSING  (from structure_parsing.py)
# ─────────────────────────────────────────────────────────────────────────────

_ORDINAL_WORDS = (
    'FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|SEVENTH|EIGHTH|NINTH|TENTH|'
    'ELEVENTH|TWELFTH'
)


def _detect_schedule_style(text: str) -> str:
    if re.search(r'(?m)^SCHEDULE\s+[IVX]+\s*\n[\(\[]See', text):
        return 'roman'
    if re.search(r'(?m)^THE\s+(?:' + _ORDINAL_WORDS + r')\s+SCHEDULE\s*\n[\(\[]See', text):
        return 'ordinal'
    # Rules-specific: "FIRST SCHEDULE\n(See..." without "THE"
    if re.search(r'(?m)^(?:' + _ORDINAL_WORDS + r')\s+SCHEDULE\s*\n', text):
        return 'ordinal_bare'
    return 'none'


def _schedule_split_pattern(style: str):
    if style == 'roman':
        return re.compile(r'(?m)^SCHEDULE\s+([IVX]+)\s*$')
    elif style == 'ordinal_bare':
        return re.compile(r'(?m)^(' + _ORDINAL_WORDS + r')\s+SCHEDULE\s*$')
    else:
        return re.compile(r'(?m)^THE\s+(' + _ORDINAL_WORDS + r')\s+SCHEDULE\s*$')


def _schedule_separator_pattern(style: str):
    if style == 'roman':
        return re.compile(r'(?m)^SCHEDULE\s+[IVX]+\s*\n[\(\[]See')
    elif style == 'ordinal_bare':
        return re.compile(r'(?m)^(?:' + _ORDINAL_WORDS + r')\s+SCHEDULE\s*\n')
    else:
        return re.compile(r'(?m)^THE\s+(?:' + _ORDINAL_WORDS + r')\s+SCHEDULE\s*\n[\(\[]See')


def _parse_schedule_items(content: str) -> List[Dict]:
    """Parse numbered items from schedule content. From structure_parsing.py."""
    pat_a = re.compile(r'(?m)^\((\d+)\)\s+')
    matches_a = [m for m in pat_a.finditer(content) if _is_real_clause(content, m.start())]
    pat_b = re.compile(r'(?m)^(\d+)\.\s+')
    matches_b = [m for m in pat_b.finditer(content)]
    matches = matches_a if len(matches_a) >= len(matches_b) else matches_b

    items = []
    for idx, m in enumerate(matches):
        item_no = m.group(1)
        start   = m.end()
        end     = matches[idx + 1].start() if idx + 1 < len(matches) else len(content)
        item_text = content[start:end].strip()
        _, sub_items = _parse_clauses(item_text)
        entry: Dict = {"item_no": item_no, "text": item_text}
        if sub_items:
            entry["sub_items"] = sub_items
        items.append(entry)
    return items


def _parse_schedules(text: str) -> Tuple[str, List[Dict]]:
    """
    Separate schedules from body text and parse them.
    Returns (body_text, schedules_list).
    From structure_parsing.py — adapted for Rules schedule naming.
    """
    style = _detect_schedule_style(text)
    if style == 'none':
        return text, []

    sep_pat = _schedule_separator_pattern(style)
    m = sep_pat.search(text)
    if not m:
        return text, []

    line_start = text.rfind('\n', 0, m.start()) + 1
    schedules_text = text[line_start:]
    body_text      = text[:line_start]

    split_pat = _schedule_split_pattern(style)
    sched_matches = list(split_pat.finditer(schedules_text))

    schedules = []
    for i, match in enumerate(sched_matches):
        sched_no  = match.group(1)
        start     = match.end()
        end       = sched_matches[i + 1].start() if i + 1 < len(sched_matches) else len(schedules_text)
        content   = schedules_text[start:end].strip()

        # see_ref
        see_m   = re.match(r'^[\(\[](See [^\n]+?)[\)\]](?=\s*\n)', content)
        see_ref = f"({see_m.group(1)})" if see_m else ""
        if see_m:
            content = content[see_m.end():].lstrip('\n')

        # title
        title_lines = []
        for line in content.splitlines():
            s = line.strip()
            if not s:
                break
            if re.match(r'^(?:PART|TABLE)\b', s, re.I):
                break
            if re.match(r'^\d+\.?\s', s):
                break
            if re.match(r'^[A-Z][A-Z0-9 ,\-&\'/\.]+$', s):
                title_lines.append(s)
                if len(title_lines) == 2:
                    break
            else:
                break
        title = " ".join(title_lines).strip()

        # Parts
        parts = []
        part_pat = re.compile(r"(?m)^PART\s+([A-Z]{1,4})\s*$")
        part_matches = list(part_pat.finditer(content))
        for j, pm in enumerate(part_matches):
            p_start = pm.end()
            p_end = part_matches[j + 1].start() if j + 1 < len(part_matches) else len(content)
            parts.append({"part": pm.group(1), "content": content[p_start:p_end].strip()})

        # Tables
        tables = []
        table_pat = re.compile(r'(?m)^[ \t]*TABLE\s*[–\-]?\s*([A-Z])\b')
        table_matches = list(table_pat.finditer(content))
        for j, tm in enumerate(table_matches):
            t_start = tm.end()
            t_end = table_matches[j + 1].start() if j + 1 < len(table_matches) else len(content)
            tables.append({"table_id": tm.group(1).upper(), "content": content[t_start:t_end].strip()})

        # Forms
        forms = []
        form_pat = re.compile(r'(?m)^[ \t]*FORM\s+(?:No\.?\s*)?([A-Z]{1,4}[\-][A-Z0-9]{1,4})\b', re.I)
        form_matches = list(form_pat.finditer(content))
        for j, fm in enumerate(form_matches):
            f_start = fm.end()
            f_end = form_matches[j + 1].start() if j + 1 < len(form_matches) else len(content)
            forms.append({"form_no": fm.group(1).upper(), "content": content[f_start:f_end].strip()})

        items = _parse_schedule_items(content)

        entry: Dict = {
            "schedule_no":    sched_no,
            "see_ref":        see_ref,
            "schedule_title": title,
            "parts":          parts,
            "tables":         tables,
            "forms":          forms,
            "items":          items,
            "raw_content":    content,
        }
        schedules.append(entry)

    return body_text, schedules


# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
# COMPLIANCE DATA EXTRACTION  (lightweight signals — structural parser only)
#
# PURPOSE IN PIPELINE:
#   These fields are navigation aids for Manus AI in Phases 2 and 3.
#   act_section_refs is the critical bridge: Phase 3 uses it to identify
#   which Act compliance activities are candidates for mapping to this Rule.
#   Everything else gives Manus context without pre-empting its judgement.
#
# DELIBERATELY NOT EXTRACTED HERE:
#   compliance_activities, obligated_party, compliance_type, frequency,
#   event_type — all of these are Manus AI's job in Phases 2 and 3.
# ─────────────────────────────────────────────────────────────────────────────

RE_DEADLINE = re.compile(r'within\s+([\[\w\s\-]+?)\s*(days?|months?|years?)', re.I)

# Form references: Form-A/B/C, Form MGT-7, e-Form DIR-12
RE_FORM_REF = re.compile(
    r'(?:e-Form|eForm)\s+([A-Z][\w\-]+)'
    r'|(?:Form|FORM)[\s\-]+([A-Z]{1,6}(?:[\-][A-Z0-9]{1,6})?)',
    re.I
)

# Fee amounts (plain rupee values — context for Manus)
RE_FEE = re.compile(
    r'(?:fees?|rupees?)\s+(?:of\s+)?'
    r'((?:five|ten|fifteen|twenty(?:[-\s]five)?|fifty|one\s+(?:hundred|lakh)|'
    r'five\s+thousand|ten\s+thousand)[\s\w]*rupees?|\d[\d,]*)',
    re.I
)
RE_FEE_TABLE = re.compile(
    r'(?:fee|fees)\s+as\s+per\s+(?:the\s+)?'
    r'(Table[\s\-]+[IVX]+\s+(?:in|of)\s+Annexure[\s\-]+[IVX\d]+)',
    re.I
)

RE_PENALTY = re.compile(
    r'\bshall\s+be\s+(?:punishable|liable|cancelled|removed|deregistered|suspended)\b',
    re.I
)
RE_ACT_SEC = re.compile(
    r'(?i)section(?:s)?\s+([\d,\s\andA-Z]+?)(?=\s+of\s+the|\s+read\s+with|\s+or\b|[,;.()])',
)
RE_GSR  = re.compile(r'G\.S\.R\.?\s*[\d\w\.]+')
RE_DATE = re.compile(r'New Delhi,?\s*the\s+(\d+\w*\s+\w+,?\s*\d{4})', re.I)

# Annexure inline references
RE_ANNEXURE_REF = re.compile(r'Annexure[\s\-\u2013\u2014\u2500]*([IVX]+|\d+)', re.I)

# Filter non-obligation "shall" lines from compliance_signals
FALSE_SIGNALS = re.compile(
    r'\b(?:shall\s+come\s+into\s+force|shall\s+mean\b|shall\s+include\b'
    r'|shall\s+apply\s+to\b|shall\s+be\s+construed|shall\s+be\s+deemed'
    r'|shall\s+have\s+the\s+meaning|shall\s+stand\s+repealed'
    r'|shall\s+be\s+called)\b',
    re.I
)


def _infer_fee_payer(ctx: str) -> str:
    """Infer who pays a fee from surrounding context — used for fee_schedule field."""
    c = ctx.lower()
    if re.search(r'registered\s+valuer\s+shall\s+intimate|registered\s+valuer.*change', c):
        return "registered_valuer"
    if re.search(r'individual\s+(?:eligible|applying|valuer)', c):
        return "individual_valuer_applicant"
    if re.search(r'partnership\s+entity\s+or\s+company|entity\s+(?:eligible|applying)', c):
        return "entity_valuer_applicant"
    if re.search(r'registered\s+valuers\s+organisation\s+shall\s+intimate|rvo.*change', c):
        return "registered_valuers_organisation"
    if re.search(r'complaint\s+(?:may|filed)\b', c):
        return "complainant"
    if re.search(r'organisation\s+(?:may|shall)\s+make\s+an\s+application', c):
        return "rvo_applicant"
    return "applicant"


def _infer_fee_purpose(ctx: str) -> str:
    """Infer the purpose of a fee from surrounding context — used for fee_schedule field."""
    c = ctx.lower()
    if re.search(r'registration\s+as\s+a\s+valuer', c):
        return "valuer_registration"
    if re.search(r'certificate\s+of\s+recognition|recognition\s+as\s+a\s+registered', c):
        return "rvo_recognition"
    if re.search(r'complaint', c):
        return "complaint_filing"
    if re.search(r'change\s+in\s+(?:personal|details|composition)', c):
        return "details_change_intimation"
    if re.search(r'transfer\s+of\s+membership', c):
        return "membership_transfer"
    return "application_fee"


def _act_sections(text: str) -> List[str]:
    secs = []
    for m in RE_ACT_SEC.finditer(text):
        secs.extend(re.findall(r'\d+[A-Z]?', m.group(1)))
    return list(dict.fromkeys(secs))


def _extract_compliance_data(subsections: List[Dict], full_text: str) -> Dict:
    """
    Extract lightweight compliance signals from rule text.
    These are navigation aids for Manus AI — NOT compliance activity definitions.

    act_section_refs is the most critical field: it is the bridge that Phase 3
    uses to identify which Act compliance activities this Rule maps to.
    """
    lines = full_text.split('\n')

    # ── Deadlines: tagged to sub-rule for precise Manus context ──────────────
    seen_dt: set = set()
    deadlines = []
    for sr in subsections:
        sr_no = sr.get('subsection_no') or ''
        parts = [sr.get('text', '')] + [c.get('text', '') for c in sr.get('clauses', [])]
        for part in parts:
            for m in RE_DEADLINE.finditer(part):
                dt = m.group(0).strip()
                if dt in seen_dt:
                    continue
                seen_dt.add(dt)
                after = part[m.end():].strip().lstrip(',').strip()
                deadlines.append({
                    "sub_rule_no":   sr_no,
                    "deadline_text": dt,
                    "amount":        m.group(1).strip().strip('[]'),
                    "unit":          m.group(2).lower().rstrip('s'),
                    "basis":         after[:80],
                })

    # ── Form references ───────────────────────────────────────────────────────
    form_refs = []
    for m in RE_FORM_REF.finditer(full_text):
        ref = (m.group(1) or m.group(2) or '').strip().upper()
        if ref and ref not in form_refs:
            form_refs.append(ref)

    # ── Annexure references (inline citations) ────────────────────────────────
    annexure_refs = list(dict.fromkeys(
        f"Annexure-{m.group(1).upper()}"
        for m in RE_ANNEXURE_REF.finditer(full_text)
    ))

    # ── Fee schedule (amounts + context for Manus) ────────────────────────────
    fee_schedule = []
    seen_fees: set = set()
    for m in RE_FEE.finditer(full_text):
        raw = m.group(1).strip()
        if not raw or raw in seen_fees:
            continue
        seen_fees.add(raw)
        ctx = full_text[max(0, m.start() - 120):m.end() + 60]
        fee_schedule.append({
            "amount_text": raw,
            "payer":       _infer_fee_payer(ctx),
            "purpose":     _infer_fee_purpose(ctx),
        })
    for m in RE_FEE_TABLE.finditer(full_text):
        ref = m.group(1).strip()
        ctx = full_text[max(0, m.start() - 120):m.end() + 60]
        fee_schedule.append({
            "amount_text": f"as per {ref}",
            "payer":       _infer_fee_payer(ctx),
            "purpose":     _infer_fee_purpose(ctx),
            "table_ref":   ref,
        })

    # ── Act section references (CRITICAL — Phase 3 mapping bridge) ───────────
    act_secs = _act_sections(full_text)

    # ── Compliance signals (real "shall" obligation lines for Manus) ──────────
    signals = [
        l.strip() for l in lines
        if re.search(r'\bshall\b', l, re.I)
        and not FALSE_SIGNALS.search(l)
        and not RE_PENALTY.search(l)
        and len(l.strip()) > 20
    ]

    # ── Penalties ─────────────────────────────────────────────────────────────
    penalties = [
        l.strip() for l in lines
        if RE_PENALTY.search(l) and len(l.strip()) > 20
    ]

    # ── Provisos ──────────────────────────────────────────────────────────────
    prov_pat = re.compile(
        r'Provided(?:\s+further|\s+also)?\s+that\b.+?(?=\nProvided\s|\n\n|\Z)',
        re.I | re.DOTALL
    )
    provisos = [re.sub(r'\s+', ' ', p).strip() for p in prov_pat.findall(full_text)]

    # ── Assemble (only non-empty fields) ─────────────────────────────────────
    result: Dict = {}
    if act_secs:      result["act_section_refs"]    = act_secs
    if deadlines:     result["deadlines"]           = deadlines
    if form_refs:     result["form_references"]     = form_refs
    if annexure_refs: result["annexure_references"] = annexure_refs
    if fee_schedule:  result["fee_schedule"]        = fee_schedule
    if signals:       result["compliance_signals"]  = signals
    if penalties:     result["penalties"]           = penalties
    if provisos:      result["provisos"]            = provisos
    return result



# ─────────────────────────────────────────────────────────────────────────────
# DOCUMENT METADATA
# ─────────────────────────────────────────────────────────────────────────────

def _doc_meta(text: str, filename: str) -> Dict:
    name = ""
    for line in text.splitlines()[:20]:
        s = line.strip()
        if s and re.search(r'Companies.*Rules', s, re.I) and len(s) > 15:
            name = s
            break
        elif (s and len(s) > 20
              and not s.upper().startswith(('MINISTRY', 'NOTIFICATION', 'G.S.R'))):
            name = name or s

    gsr_m  = RE_GSR.search(text[:600])
    date_m = RE_DATE.search(text[:600])

    return {
        "document_name":        name,
        "source_file":          filename,
        "gsr_number":           gsr_m.group(0).strip() if gsr_m else None,
        "notification_date":    date_m.group(1).strip() if date_m else None,
        "amended":              bool(re.search(r'amended', text[:1000], re.I)),
        "authorising_sections": _act_sections(text[:800]),
    }


# ─────────────────────────────────────────────────────────────────────────────
# MAIN PARSER
# ─────────────────────────────────────────────────────────────────────────────

def parse_rules_document(raw: str, filename: str) -> Dict:

    # ── Step 0: Clean ─────────────────────────────────────────────────────────
    text = _strip_garbage(raw)

    # ── Step 1a: Separate + parse annexures (Rules-specific) ──────────────────
    # Must happen BEFORE schedule detection and rule parsing to prevent
    # form field items (1. Name:, 6. PAN No:...) from being parsed as fake rules.
    text, _annexures_text = _separate_annexures(text)
    annexures = _parse_annexures(_annexures_text)

    # ── Step 1b: Separate schedules ───────────────────────────────────────────
    text, schedules = _parse_schedules(text)

    # ── Step 2: Metadata ──────────────────────────────────────────────────────
    meta = _doc_meta(text, filename)

    # ── Step 3: Chapters ──────────────────────────────────────────────────────
    chapters_raw = _parse_chapters(text)

    chapter_out: List[Dict] = []
    all_rules:   List[Dict] = []

    for ch in chapters_raw:
        ch_text = text[ch["start"]:ch["end"]]
        ch_rules: List[Dict] = []

        # ── Step 4: Find rule headers ─────────────────────────────────────────
        rule_matches = [
            m for m in RULE_HDR.finditer(ch_text)
            if _is_real_rule(ch_text, m.start())
        ]

        for i, m in enumerate(rule_matches):
            rule_no    = m.group(1)
            rule_title = re.sub(r'\s+', ' ', m.group(2)).strip().strip('[]').strip()

            # Body: from end of header to start of next rule
            body_start = m.end()
            body_end   = (rule_matches[i + 1].start()
                          if i + 1 < len(rule_matches)
                          else len(ch_text))
            body = ch_text[body_start:body_end].strip()

            # ── Step 5: Parse sub-rules and clauses ───────────────────────────
            subsections = _parse_subsections(body)

            # ── Step 6: Provisos at rule level ────────────────────────────────
            prov_pat = re.compile(
                r'Provided(?:\s+further|\s+also)?\s+that\b.+?(?=\nProvided\s|\n\n|\Z)',
                re.I | re.DOTALL
            )
            rule_provisos = [
                re.sub(r'\s+', ' ', p).strip()
                for p in prov_pat.findall(body)
            ]

            # ── Step 7: Full text (for compliance extraction) ─────────────────
            full_text = body

            # ── Step 8: Compliance data ───────────────────────────────────────
            comp = _extract_compliance_data(subsections, full_text)

            # ── Build rule object ─────────────────────────────────────────────
            rule: Dict = {
                "rule_no":       rule_no,
                "rule_title":    rule_title,
                "chapter_no":    ch["chapter_no"],
                "chapter_title": ch["chapter_title"],
                "subsections":   subsections,
            }
            if rule_provisos:
                rule["provisos"] = rule_provisos
            if comp:
                rule["compliance_data"] = comp

            ch_rules.append(rule)
            all_rules.append(rule)

        chapter_out.append({
            "chapter_no":    ch["chapter_no"],
            "chapter_title": ch["chapter_title"],
            "rules":         ch_rules,
        })

    # ── Stats ──────────────────────────────────────────────────────────────────
    n_sr      = sum(len(r["subsections"]) for r in all_rules)
    n_signals = sum(len(r.get("compliance_data", {}).get("compliance_signals", []))
                    for r in all_rules)
    n_dead    = sum(len(r.get("compliance_data", {}).get("deadlines", []))
                    for r in all_rules)
    n_pen     = sum(len(r.get("compliance_data", {}).get("penalties", []))
                    for r in all_rules)
    n_annexures = len(annexures)
    n_forms   = sum(
        len(a.get("forms", [])) for a in annexures if a.get("type") == "forms"
    )
    n_coc     = sum(
        len(a.get("obligations", [])) for a in annexures if a.get("type") == "code_of_conduct"
    )

    return {
        "document":  meta,
        "stats": {
            "chapters":              len(chapter_out),
            "rules":                 len(all_rules),
            "sub_rules":             n_sr,
            "compliance_signals":    n_signals,
            "deadlines":             n_dead,
            "penalties":             n_pen,
            "schedules":             len(schedules),
            "annexures":             n_annexures,
            "forms_extracted":       n_forms,
            "code_of_conduct_items": n_coc,
        },
        "chapters":  chapter_out,
        "schedules": schedules,
        "annexures": annexures,
    }


# ─────────────────────────────────────────────────────────────────────────────
# FILE I/O
# ─────────────────────────────────────────────────────────────────────────────

def process_file(in_path: str, out_path: str):
    with open(in_path, encoding="utf-8", errors="replace") as f:
        raw = f.read()
    result = parse_rules_document(raw, os.path.basename(in_path))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    s = result["stats"]
    print(f"  {Path(out_path).name}")
    print(f"  Chapters:{s['chapters']}  Rules:{s['rules']}  Sub-rules:{s['sub_rules']}")
    print(f"  Signals:{s['compliance_signals']}  Deadlines:{s['deadlines']}"
          f"  Penalties:{s['penalties']}")
    print(f"  Annexures:{s['annexures']}  Forms:{s['forms_extracted']}"
          f"  CoC-items:{s['code_of_conduct_items']}  Schedules:{s['schedules']}")


def process_folder(input_folder: str, output_folder: str):
    Path(output_folder).mkdir(parents=True, exist_ok=True)
    for fname in sorted(f for f in os.listdir(input_folder) if f.endswith(".txt")):
        out = str(Path(output_folder) / (Path(fname).stem + ".json"))
        process_file(os.path.join(input_folder, fname), out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description="Parse Companies Act Rules text into compliance-ready JSON."
    )
    ap.add_argument("input",           nargs="?", help="Input .txt file")
    ap.add_argument("output",          nargs="?", help="Output .json file")
    ap.add_argument("--folder",        help="Input folder of .txt files")
    ap.add_argument("--output_folder", help="Output folder for JSON files")
    args = ap.parse_args()

    if args.folder:
        process_folder(args.folder, args.output_folder or "output")
    elif args.input:
        out = args.output or (Path(args.input).stem + ".json")
        process_file(args.input, out)
    else:
        print("Usage: python rule_structure.py input.txt output.json")
        print("       python rule_structure.py --folder ./txt --output_folder ./json")