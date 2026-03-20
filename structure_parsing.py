import re
import json


# ============================================================
# HELPER: Strip amendment / footer footnote blocks
# ============================================================

def strip_footnote_blocks(text):
    """
    Remove footnote / amendment blocks that appear inside the body text.

    Handles two patterns:
        (a)  digit. ordinal-date—vide Notification ...
             e.g. "1. 21st day of November, 2025—vide Notification No. S.O. 5320(E)..."
        (b)  digit. ordinal-date - S. section_no, ...
             e.g. "1. 1st April 2014 – S. 2(2), ..."
        (c)  bare ordinal-date starting a line (continuation footnotes)
             e.g. "1st April, 2014 –"

    FIX vs original: Added pattern (a) to catch "vide Notification" style
    gazette footnotes that the original missed. These were creating ghost
    sections in the JSON (e.g. a ghost Section 1 for the commencement date).
    """

    ORDINAL = r'(?:[0-9]+(?:st|nd|rd|th))'
    MONTH = (r'(?:January|February|March|April|May|June|July|August|'
             r'September|October|November|December)')

    # Pattern (a): "1. 21st day of November, 2025—vide Notification..."
    # FIX: new pattern to catch gazette commencement footnotes
    pat_gazette = re.compile(
        r'(?m)^[ \t]*[0-9]+\.[ \t]+' + ORDINAL + r'\s+day\s+of\s+' + MONTH
        + r'[,\s]+\d{4}[—–]vide\s+Notification[^\n]*(?:\n[^\n]+)*?(?=\n\s*\n|\Z)',
        re.DOTALL
    )

    # Pattern (b): footnote number + ordinal date (original)
    # e.g. "1. 1st April 2014 –"
    pat_a = re.compile(
        r'^[ \t]*[0-9]+\.\s+' + ORDINAL + r'\s+' + MONTH,
        re.MULTILINE
    )

    # Pattern (c): bare ordinal date starting a line (original)
    # e.g. "1st April, 2014 –"
    pat_b = re.compile(
        r'^[ \t]*' + ORDINAL + r'\s+' + MONTH + r'[,\s]',
        re.MULTILINE
    )

    starts = []

    # Collect gazette footnote regions first (highest priority)
    gazette_regions = []
    for m in pat_gazette.finditer(text):
        gazette_regions.append((m.start(), m.end()))
        starts.append(m.start())

    for m in pat_a.finditer(text):
        if not any(abs(m.start() - s) < 5 for s in starts):
            starts.append(m.start())
    for m in pat_b.finditer(text):
        if not any(abs(m.start() - s) < 5 for s in starts):
            starts.append(m.start())
    starts.sort()

    if not starts:
        return text

    regions_to_delete = list(gazette_regions)

    for start in starts:
        if any(start >= r[0] and start < r[1] for r in gazette_regions):
            continue  # already covered by gazette region
        end_match = re.search(r'\n[ \t]*\n', text[start:])
        if end_match:
            end = start + end_match.end()
        else:
            end = len(text)
        regions_to_delete.append((start, end))

    # Merge overlapping regions, then delete from right to left
    merged = []
    for region in sorted(regions_to_delete):
        if merged and region[0] <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], region[1]))
        else:
            merged.append(list(region))

    result = text
    for start, end in reversed(merged):
        result = result[:start] + result[end:]

    return result


# ============================================================
# HELPER: Normalise line endings (CRLF → LF)
# ============================================================

def normalise_line_endings(text):
    """Convert \\r\\n and bare \\r to \\n so all regex anchors work uniformly."""
    return text.replace('\r\n', '\n').replace('\r', '\n')


# ============================================================
# HELPER: Determine if a \\(\\d+\\) match is a real subsection
#         header or merely an inline cross-reference.
# ============================================================

def _is_real_subsection(text, match_start, max_seen_no=None):
    """
    A subsection marker like (1), (2) is *real* only when it appears at the
    very start of a line (allowing only horizontal whitespace before it).

    FIX vs original: Added monotonic sequence check.
    If the subsection number is lower than the highest subsection number
    already seen in this section, it is almost certainly an inline
    cross-reference (e.g. "(1) to (19)" inside body text), not a real header.
    This fixes the Section 86 subsection-20 corruption where "(1)" inside
    "sub-sections (1) to (19)" was misidentified as a new subsection.
    """
    preceding = text.rfind('\n', 0, match_start)
    if preceding == -1:
        between = text[:match_start]
    else:
        between = text[preceding + 1: match_start]

    if between.strip() != '':
        return False  # not at line start

    # FIX: monotonic check — reject if this number is less than max seen
    if max_seen_no is not None:
        try:
            m = re.search(r'\((\d+)\)', text[match_start:match_start + 6])
            if m and int(m.group(1)) < max_seen_no:
                return False
        except (ValueError, AttributeError):
            pass

    return True


# ============================================================
# HELPER: Same logic for clause markers (a), (b), (c) …
# ============================================================

def _is_real_clause(text, match_start):
    """
    A clause marker (a), (b) … is real only at the start of a line.
    """
    preceding = text.rfind('\n', 0, match_start)
    if preceding == -1:
        between = text[:match_start]
    else:
        between = text[preceding + 1: match_start]
    return between.strip() == ''


# ============================================================
# HELPER: Parse clauses (and sub-clauses) from a text block
#         Works for both subsection bodies AND top-level section
#         bodies that have no numbered subsections (e.g. Section 2
#         Definitions which goes straight to (a), (b), (c)…).
# ============================================================

def _parse_clauses(text_block):
    """
    Returns (intro_text, clauses_list).
    intro_text  = text before the first clause marker.
    clauses_list = list of clause dicts with sub_clauses parsed.

    FIX vs original: This function is now called for top-level section bodies
    too (not only subsection bodies), fixing the Section 2 definitions
    not being clause-parsed.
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

        # Parse sub-clauses (i), (ii), (iii) …
        sub_clause_pattern = re.compile(r'\(([ivxlc]+)\)')
        raw_sc = list(sub_clause_pattern.finditer(clause_text))
        real_sc = [
            m for m in raw_sc
            if _is_real_clause(clause_text, m.start())
        ]

        sub_clauses = []
        if real_sc:
            sc_intro = clause_text[:real_sc[0].start()].strip()
            for p, sc_match in enumerate(real_sc):
                sc_start = sc_match.end()
                sc_end = (
                    real_sc[p + 1].start()
                    if p + 1 < len(real_sc)
                    else len(clause_text)
                )
                sub_clauses.append({
                    "sub_clause_no": sc_match.group(1),
                    "text": clause_text[sc_start:sc_end].strip()
                })
            clauses.append({
                "clause_no": clause_no,
                "text": sc_intro,
                "sub_clauses": sub_clauses
            })
        else:
            clauses.append({
                "clause_no": clause_no,
                "text": clause_text,
                "sub_clauses": []
            })

    return intro_text, clauses


# ============================================================
# HELPER: Detect schedule naming convention used in this statute
# ============================================================

_ORDINAL_WORDS = (
    'FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|SEVENTH|EIGHTH|NINTH|TENTH|'
    'ELEVENTH|TWELFTH'
)


def _detect_schedule_style(text):
    if re.search(r'(?m)^SCHEDULE\s+[IVX]+\s*\n[\(\[]See', text):
        return 'roman'
    if re.search(
        r'(?m)^THE\s+(?:' + _ORDINAL_WORDS + r')\s+SCHEDULE\s*\n[\(\[]See',
        text
    ):
        return 'ordinal'
    return 'none'


def _schedule_separator_pattern(style):
    if style == 'roman':
        return re.compile(r'(?m)^SCHEDULE\s+[IVX]+\s*\n[\(\[]See')
    else:
        return re.compile(
            r'(?m)^THE\s+(?:' + _ORDINAL_WORDS + r')\s+SCHEDULE\s*\n[\(\[]See'
        )


def _schedule_split_pattern(style):
    if style == 'roman':
        return re.compile(r'(?m)^SCHEDULE\s+([IVX]+)\s*$')
    else:
        return re.compile(
            r'(?m)^THE\s+(' + _ORDINAL_WORDS + r')\s+SCHEDULE\s*$'
        )


# ============================================================
# HELPER: Parse numbered items from a schedule content block
# e.g. "(1) To interfere..." / "1. Wages..." style items
# ============================================================

def _parse_schedule_items(content):
    """
    FIX: New function — schedules were previously left as raw_content blobs.
    This parses the numbered items within a schedule into a structured list,
    enabling the LLM to process individual items rather than one giant string.

    Handles two numbering styles:
        Style A: (1), (2), (3)… — used in Second Schedule (Unfair Labour Practices)
        Style B: 1., 2., 3.…   — used in First and Third Schedules
    """
    items = []

    # Try Style A: parenthesised numbers at line start
    pat_a = re.compile(r'(?m)^\((\d+)\)\s+')
    matches_a = [m for m in pat_a.finditer(content) if _is_real_clause(content, m.start())]

    # Try Style B: "1. text" at line start
    pat_b = re.compile(r'(?m)^(\d+)\.\s+')
    matches_b = [m for m in pat_b.finditer(content)]

    # Use whichever style has more matches
    matches = matches_a if len(matches_a) >= len(matches_b) else matches_b

    if not matches:
        return items

    for idx, m in enumerate(matches):
        item_no = m.group(1)
        item_start = m.end()
        item_end = (
            matches[idx + 1].start()
            if idx + 1 < len(matches)
            else len(content)
        )
        item_text = content[item_start:item_end].strip()

        # Parse sub-items (a), (b)... within each item
        _, sub_items = _parse_clauses(item_text)

        items.append({
            "item_no": item_no,
            "text": item_text if not sub_items else item_text[:item_text.find('(')].strip() if '(' in item_text else item_text,
            "sub_items": sub_items
        })

    return items


# ============================================================
# MAIN EXTRACTOR
# ============================================================

def extract_statute_structure(text):

    statute = {
        "chapters": [],
        "sections": [],
        "schedules": []
    }

    # ----------------------------------------------------------
    # STEP 0 – Normalise line endings
    # ----------------------------------------------------------
    text = normalise_line_endings(text)

    # ----------------------------------------------------------
    # STEP 1 – Strip page-level footnote / amendment blocks
    # (includes gazette commencement footnotes — FIX)
    # ----------------------------------------------------------
    text = strip_footnote_blocks(text)

    # ----------------------------------------------------------
    # STEP 2 – Detect schedule naming style, then separate
    #          schedules from body text
    # ----------------------------------------------------------
    schedule_style = _detect_schedule_style(text)

    schedules_text = ""
    if schedule_style != 'none':
        sep_pat = _schedule_separator_pattern(schedule_style)
        schedule_start_match = sep_pat.search(text)
        if schedule_start_match:
            line_start = text.rfind('\n', 0, schedule_start_match.start()) + 1
            schedules_text = text[line_start:]
            text = text[:line_start]

    # ----------------------------------------------------------
    # STEP 3 – Strip table-of-contents block
    # ----------------------------------------------------------
    preamble_pat = re.compile(r'ACT NO\.\s*\d+\s+OF\s+\d+')
    preamble_matches = list(preamble_pat.finditer(text))
    if len(preamble_matches) >= 2:
        text = text[preamble_matches[1].start():]
    elif preamble_matches:
        text = text[preamble_matches[0].start():]

    # ----------------------------------------------------------
    # STEP 4 – Parse Chapters
    # ----------------------------------------------------------
    chapter_pattern = re.compile(
        r'(?m)^CHAPTER\s+([IVXLCDM]+)\s*\n([A-Z][A-Z ,\-&]+)',
    )

    chapter_matches = list(chapter_pattern.finditer(text))
    chapters = []

    for i, match in enumerate(chapter_matches):
        start = match.end()
        end = chapter_matches[i + 1].start() if i + 1 < len(chapter_matches) else len(text)
        chapters.append({
            "chapter_no": match.group(1),
            "chapter_title": match.group(2).strip(),
            "start": start,
            "end": end
        })

    statute["chapters"] = [
        {"chapter_no": c["chapter_no"], "chapter_title": c["chapter_title"]}
        for c in chapters
    ]

    # ----------------------------------------------------------
    # STEP 5 – Parse Sections within each Chapter
    #
    # FIX vs original: section_pattern now allows titles to span
    # TWO lines before the em-dash/en-dash. The original pattern
    # used (.*?) which stops at the first newline, causing 5 sections
    # with long multi-line titles (38, 49, 50, 90, 91) to be silently
    # dropped because their dash appeared on the continuation line.
    #
    # New pattern: (?:[^\n—–]+\n?){1,2}? allows up to one mid-title
    # newline, then requires the dash immediately after.
    # ----------------------------------------------------------

    # FIX: updated pattern to handle multi-line section titles
    section_pattern = re.compile(
        r'(?m)^\n?(\d+[A-Z]?)\.[ \t]+((?:[^\n—–]+\n?){1,2}?)[—–]'
    )

    for chapter in chapters:
        chapter_text = text[chapter["start"]:chapter["end"]]

        section_matches = list(section_pattern.finditer(chapter_text))

        for i, match in enumerate(section_matches):
            section_no = match.group(1)
            # Normalise multi-line titles: collapse the internal newline
            title = re.sub(r'\s+', ' ', match.group(2)).strip()

            body_start = match.end()
            body_end = (
                section_matches[i + 1].start()
                if i + 1 < len(section_matches)
                else len(chapter_text)
            )
            section_body = chapter_text[body_start:body_end].strip()

            # --------------------------------------------------
            # Parse Subsections
            # Only treat (N) as a subsection header when it
            # appears at the START of a line (not mid-sentence).
            #
            # FIX vs original: Pass max_seen_no to _is_real_subsection
            # to reject numbering regressions (e.g. "(1)" inside
            # "sub-sections (1) to (19)" in Section 86(20)).
            # --------------------------------------------------
            subsection_pattern = re.compile(r'\((\d+)\)')
            raw_sub_matches = list(subsection_pattern.finditer(section_body))

            real_sub_matches = []
            max_sub_no = 0
            for m in raw_sub_matches:
                candidate_no_match = re.match(r'\((\d+)\)', section_body[m.start():m.start()+6])
                candidate_no = int(candidate_no_match.group(1)) if candidate_no_match else 0
                if _is_real_subsection(section_body, m.start(), max_seen_no=max_sub_no):
                    # Extra guard: must be next in sequence (allow +1 only)
                    # This handles the regression case in Sec 86 where (1) appears after (19)
                    if candidate_no <= max_sub_no and max_sub_no > 0:
                        continue  # regression — skip it
                    real_sub_matches.append(m)
                    max_sub_no = max(max_sub_no, candidate_no)

            subsections = []

            if real_sub_matches:
                for j, sub_match in enumerate(real_sub_matches):
                    sub_no = sub_match.group(1)
                    sub_start = sub_match.end()
                    sub_end = (
                        real_sub_matches[j + 1].start()
                        if j + 1 < len(real_sub_matches)
                        else len(section_body)
                    )
                    sub_text = section_body[sub_start:sub_end].strip()

                    # Parse clauses inside subsection
                    intro_text, clauses = _parse_clauses(sub_text)

                    if clauses:
                        subsections.append({
                            "subsection_no": sub_no,
                            "text": intro_text,
                            "clauses": clauses
                        })
                    else:
                        subsections.append({
                            "subsection_no": sub_no,
                            "text": sub_text,
                            "clauses": []
                        })
            else:
                # FIX vs original: Single-block section — still attempt
                # clause parsing at the top level. The original code just
                # dumped the entire text as one blob, which meant Section 2
                # (Definitions) with its (a),(b),(c)... clauses was never
                # structured. Now we parse clauses even when no subsections exist.
                intro_text, clauses = _parse_clauses(section_body)
                subsections.append({
                    "subsection_no": None,
                    "text": intro_text if clauses else section_body,
                    "clauses": clauses
                })

            # Provisos — improved regex to capture multi-sentence provisos
            provisos = re.findall(
                r'Provided(?:\s+further)?\s+that\b.+?(?=\nProvided\s|\n\n|\Z)',
                section_body,
                re.IGNORECASE | re.DOTALL
            )
            # Clean up whitespace in provisos
            provisos = [re.sub(r'\s+', ' ', p).strip() for p in provisos]

            statute["sections"].append({
                "chapter_no": chapter["chapter_no"],
                "chapter_title": chapter["chapter_title"],
                "section_no": section_no,
                "title": title,
                "subsections": subsections,
                "provisos": provisos
            })

    # ----------------------------------------------------------
    # STEP 5b – Post-parse deduplication
    #
    # FIX vs original: Remove ghost sections created when a gazette
    # footnote (e.g. "1. 21st day of November, 2025—vide Notification...")
    # survives strip_footnote_blocks and gets parsed as a section.
    # Keep only the entry whose title matches a real section title
    # (contains letters, not just a date/number).
    # ----------------------------------------------------------
    seen_section_nos = {}
    deduped_sections = []
    for sec in statute["sections"]:
        sno = sec["section_no"]
        if sno not in seen_section_nos:
            seen_section_nos[sno] = len(deduped_sections)
            deduped_sections.append(sec)
        else:
            # Keep the one with the more meaningful title
            existing_idx = seen_section_nos[sno]
            existing_title = deduped_sections[existing_idx]["title"]
            new_title = sec["title"]
            # A real title has alphabetic words; a ghost has dates/ordinals only
            def is_real_title(t):
                return bool(re.search(r'[A-Za-z]{4,}', t)) and not re.match(
                    r'^\d+(?:st|nd|rd|th)\s+day', t, re.IGNORECASE
                )
            if is_real_title(new_title) and not is_real_title(existing_title):
                deduped_sections[existing_idx] = sec
            # else keep existing
    statute["sections"] = deduped_sections

    # ----------------------------------------------------------
    # STEP 6 – Parse Schedules
    # ----------------------------------------------------------

    if schedules_text:

        split_pat = _schedule_split_pattern(schedule_style)
        schedule_matches = list(split_pat.finditer(schedules_text))

        for i, match in enumerate(schedule_matches):
            sched_num = match.group(1)
            start = match.end()
            end = (
                schedule_matches[i + 1].start()
                if i + 1 < len(schedule_matches)
                else len(schedules_text)
            )
            sched_content = schedules_text[start:end].strip()

            # see_ref
            see_ref_match = re.match(
                r'^[\(\[](See [^\n]+?)[\)\]](?=\s*\n)',
                sched_content
            )
            see_ref = ("(" + see_ref_match.group(1) + ")"
                       if see_ref_match else "")

            # schedule title
            after_see_ref = sched_content
            if see_ref_match:
                after_see_ref = sched_content[see_ref_match.end():].lstrip("\n")

            title_lines = []
            for line in after_see_ref.splitlines():
                stripped = line.strip()
                if not stripped:
                    break
                if re.match(r'^(?:PART|TABLE)\b', stripped, re.IGNORECASE):
                    break
                if re.match(r'^\d+\.?\s', stripped):
                    break
                if re.match(r'^[A-Z][A-Z0-9 ,\-&\'/\.]+$', stripped):
                    title_lines.append(stripped)
                    if len(title_lines) == 2:
                        break
                else:
                    break
            sched_title = " ".join(title_lines).strip()

            # PARTS
            parts = []
            part_pattern = re.compile(
                r"(?m)^PART\s+[\'\\u2018\\u2019\\u201c\\u201d\\u2018\\u201a]?"
                r"([A-Z]{1,4})"
                r"[\'\\u2018\\u2019\\u201c\\u201d\\u2018\\u201a]?\s*$"
            )
            part_matches = list(part_pattern.finditer(sched_content))
            if part_matches:
                for j, pm in enumerate(part_matches):
                    p_start = pm.end()
                    p_end = (
                        part_matches[j + 1].start()
                        if j + 1 < len(part_matches)
                        else len(sched_content)
                    )
                    parts.append({
                        "part": pm.group(1),
                        "content": sched_content[p_start:p_end].strip()
                    })

            # TABLES
            tables = []
            table_pattern = re.compile(r'(?m)^[ \t]*TABLE\s*[–\-]?\s*([A-Z])\b')
            table_matches = list(table_pattern.finditer(sched_content))
            for j, tm in enumerate(table_matches):
                t_start = tm.end()
                t_end = (
                    table_matches[j + 1].start()
                    if j + 1 < len(table_matches)
                    else len(sched_content)
                )
                tables.append({
                    "table_id": tm.group(1).upper(),
                    "content": sched_content[t_start:t_end].strip()
                })

            # FORMS
            forms = []
            form_pattern = re.compile(
                r'(?m)^[ \t]*FORM\s+(?:No\.?\s*)?([A-Z]{1,4}[\-][A-Z0-9]{1,4})\b',
                re.IGNORECASE
            )
            form_matches = list(form_pattern.finditer(sched_content))
            for j, fm in enumerate(form_matches):
                f_start = fm.end()
                f_end = (
                    form_matches[j + 1].start()
                    if j + 1 < len(form_matches)
                    else len(sched_content)
                )
                forms.append({
                    "form_no": fm.group(1).upper(),
                    "content": sched_content[f_start:f_end].strip()
                })

            # FIX vs original: Parse schedule items into structured list.
            # Previously schedules were only stored as raw_content blobs,
            # forcing the LLM to re-parse unstructured text. Now each
            # numbered item is a structured entry with its own sub_items.
            items = _parse_schedule_items(sched_content)

            statute["schedules"].append({
                "schedule_no": sched_num,
                "see_ref": see_ref,
                "schedule_title": sched_title,
                "parts": parts,
                "tables": tables,
                "forms": forms,
                "items": items,               # FIX: structured items list
                "raw_content": sched_content  # kept for backward compatibility
            })

    return statute


# ============================================================
# RUN
# ============================================================

if __name__ == "__main__":
    import sys
    from collections import defaultdict

    input_file  = sys.argv[1] if len(sys.argv) > 1 else "Law_cleaned_TheIndustrialRelationsCode_pdf.txt"
    output_file = sys.argv[2] if len(sys.argv) > 2 else "TheIndustrialRelationsCode_structured.json"

    with open(input_file, "r", encoding="utf-8") as f:
        raw_text = f.read()

    statute_data = extract_statute_structure(raw_text)

    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(statute_data, f, indent=2, ensure_ascii=False)

    print("Extraction completed")
    print(f"  Chapters  : {len(statute_data['chapters'])}")
    print(f"  Sections  : {len(statute_data['sections'])}")
    print(f"  Schedules : {len(statute_data['schedules'])}")
    for s in statute_data["schedules"]:
        print(f"    Schedule {s['schedule_no']!r:12} | {s['schedule_title'][:50]} | items: {len(s['items'])} | see_ref: {s['see_ref']}")

    # Sanity — check for previously-missing sections
    section_nos = {s["section_no"] for s in statute_data["sections"]}
    critical = ['38', '49', '50', '90', '91']
    for c in critical:
        status = "✓ FOUND" if c in section_nos else "✗ MISSING"
        print(f"    Section {c}: {status}")

    # Check for ghost duplicates
    from collections import Counter
    dupes = {k: v for k, v in Counter(s["section_no"] for s in statute_data["sections"]).items() if v > 1}
    if dupes:
        print(f"  ⚠ Duplicate section_nos still present: {dupes}")
    else:
        print("  ✓ No duplicate section_nos")

    # Per-chapter section count
    chap_count = defaultdict(int)
    for s in statute_data["sections"]:
        chap_count[s["chapter_no"]] += 1
    for c in statute_data["chapters"]:
        print(f"    Chapter {c['chapter_no']:>4} | {c['chapter_title'][:50]:<50} | {chap_count[c['chapter_no']]} sections")