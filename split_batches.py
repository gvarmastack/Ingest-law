"""
split_batches.py
================
Splits oversized BATCH JSON files into smaller sub-batches so Manus
can handle them without truncating the response.

Splitting strategy (applied in order):
  1. Section batch with multiple sections  → split by section count
  2. Section batch where a SINGLE section exceeds the limit
                                           → split by subsection groups
                                             within that section
  3. Section batch where even one subsection exceeds the limit
                                           → split by clause groups
                                             within that subsection
  4. Schedule batch                        → split by parts / subsections

Usage:
    python split_batches.py \\
        --batches-dir CompaniesAct\\batches \\
        --manifest    CompaniesAct\\batches\\batch_manifest.json \\
        --split BATCH_002 BATCH_002_A BATCH_032

After running, re-run manus_extraction.py --only with the new batch IDs printed.
"""

import json
import argparse
from pathlib import Path
from copy import deepcopy


MAX_TOKENS_PER_BATCH = 3500   # hard ceiling — never send more than this as input


# ─────────────────────────────────────────────────────────────────────────────
# TOKEN ESTIMATOR
# ─────────────────────────────────────────────────────────────────────────────

def estimate_tokens(obj) -> int:
    """Rough token estimate: characters / 4."""
    return len(json.dumps(obj, ensure_ascii=False)) // 4


def _num_to_letter(n: int) -> str:
    """
    Convert 0-based counter to spreadsheet-style column label.
    0→A, 1→B, …, 25→Z, 26→AA, 27→AB, …
    Safe for any number of sub-batches.
    """
    result = ""
    n += 1  # make 1-based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(65 + rem) + result
    return result


# ─────────────────────────────────────────────────────────────────────────────
# GENERIC GREEDY GROUPER
# ─────────────────────────────────────────────────────────────────────────────

def greedy_groups(items: list, limit: int) -> list[list]:
    """
    Pack items into groups greedily so each group's total token estimate
    stays at or below `limit`.  Each item is placed in the current group
    if it fits; otherwise a new group is started.
    An item that is LARGER than `limit` on its own is placed alone — the
    caller must handle it separately if further splitting is needed.
    """
    groups: list[list] = []
    current: list = []
    current_tok = 0

    for item in items:
        tok = estimate_tokens(item)
        if current and current_tok + tok > limit:
            groups.append(current)
            current = [item]
            current_tok = tok
        else:
            current.append(item)
            current_tok += tok

    if current:
        groups.append(current)

    return groups


# ─────────────────────────────────────────────────────────────────────────────
# WRITE ONE SUB-BATCH FILE
# ─────────────────────────────────────────────────────────────────────────────

def write_sub_batch(
    base_data: dict,
    new_id: str,
    sections: list,
    batches_dir: Path,
    sub_index: int,
) -> str:
    """
    Write a sub-batch JSON file and return its batch ID.
    `sections` is the list of section objects for this sub-batch.
    """
    new_data = deepcopy(base_data)
    new_data["BATCH_ID"]          = new_id
    new_data["BATCH_NO"]          = f"{base_data.get('BATCH_NO', 0)}.{sub_index + 1}"
    new_data["SECTIONS_IN_BATCH"] = [
        s.get("section_no", s.get("schedule_no", "?")) for s in sections
    ]
    new_data["sections"]          = sections
    new_data["ESTIMATED_TOKENS"]  = estimate_tokens(new_data)

    out_path = batches_dir / f"{new_id}.json"
    out_path.write_text(
        json.dumps(new_data, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(
        f"  → {new_id}: sections {new_data['SECTIONS_IN_BATCH']}"
        f"  (~{new_data['ESTIMATED_TOKENS']:,} tokens)"
    )
    return new_id


# ─────────────────────────────────────────────────────────────────────────────
# LEVEL 3: SPLIT ONE SUBSECTION BY CLAUSE GROUPS
# ─────────────────────────────────────────────────────────────────────────────

def split_subsection_by_clauses(subsection: dict, limit: int) -> list[dict]:
    """
    Given a single subsection dict that is too large, return a list of
    subsection dicts each holding a clause-group that fits within `limit`.
    The subsection-level fields (subsection_no, text) are copied into every
    chunk; only clauses[] is sliced.
    """
    clauses = subsection.get("clauses", [])
    if not clauses:
        # Nothing to split further — return as-is (caller will warn)
        return [subsection]

    groups = greedy_groups(clauses, limit)
    result = []
    for i, group in enumerate(groups):
        chunk = deepcopy(subsection)
        chunk["clauses"]       = group
        chunk["_chunk_index"]  = i          # informational only
        chunk["_chunk_total"]  = len(groups)
        result.append(chunk)
    return result


# ─────────────────────────────────────────────────────────────────────────────
# LEVEL 2: SPLIT ONE OVERSIZED SECTION BY SUBSECTION GROUPS
# ─────────────────────────────────────────────────────────────────────────────

def split_section_by_subsections(
    section: dict,
    batch_id: str,
    base_data: dict,
    batches_dir: Path,
    sub_letter_start: int,
    limit: int,
) -> tuple[list[str], int]:
    """
    Split a single section that is too large by grouping its subsections.
    Returns (list_of_new_batch_ids, next_letter_index).

    Each sub-batch contains ONE section object, but with a slice of the
    original section's subsections[].

    If a single subsection is still too large, it is further split by clauses.
    """
    section_no   = section.get("section_no", "?")
    subsections  = section.get("subsections", [])

    if not subsections:
        # Section has no subsections[] — only a top-level text field.
        # Cannot split further. Emit as a single batch and warn.
        new_id   = f"{batch_id}_{_num_to_letter(sub_letter_start)}"
        new_ids  = [write_sub_batch(base_data, new_id, [section], batches_dir, sub_letter_start)]
        tok = estimate_tokens(section)
        if tok > limit:
            print(
                f"    ⚠ WARNING: Section {section_no} has no subsections[] and is"
                f" {tok:,} tokens — cannot split further. Sending as-is."
            )
        return new_ids, sub_letter_start + 1

    # Check if any individual subsection is itself over the limit
    expanded_subsections: list = []
    for ss in subsections:
        ss_tok = estimate_tokens(ss)
        if ss_tok > limit:
            ss_no = ss.get("subsection_no", "?")
            print(
                f"    ↳ Subsection ({ss_no}) of Sec {section_no} is {ss_tok:,} tokens"
                f" > {limit} — splitting by clauses"
            )
            clause_chunks = split_subsection_by_clauses(ss, limit)
            expanded_subsections.extend(clause_chunks)
        else:
            expanded_subsections.append(ss)

    # Now group expanded subsections into batches
    groups  = greedy_groups(expanded_subsections, limit)
    new_ids = []

    for i, ss_group in enumerate(groups):
        letter  = _num_to_letter(sub_letter_start + i)
        new_id  = f"{batch_id}_{letter}"
        # Build a section object containing only this slice of subsections
        partial_section             = deepcopy(section)
        partial_section["subsections"] = ss_group
        # Tag so the assembly engine knows this is a partial section
        partial_section["_partial"]    = True
        partial_section["_part_index"] = i
        partial_section["_part_total"] = len(groups)

        new_ids.append(
            write_sub_batch(base_data, new_id, [partial_section], batches_dir, i)
        )

    return new_ids, sub_letter_start + len(groups)


# ─────────────────────────────────────────────────────────────────────────────
# LEVEL 1: SPLIT A SECTION BATCH (multiple sections or one oversized section)
# ─────────────────────────────────────────────────────────────────────────────

def split_section_batch(
    batch_data: dict, batch_id: str, batches_dir: Path
) -> list[str]:
    """
    Main entry point for section batches.

    Pass A — try to group sections so each group fits within MAX_TOKENS_PER_BATCH.
    Pass B — for any group that is STILL over the limit (because a single section
             is too large), split that section by subsections.
    """
    sections = batch_data.get("sections", [])
    if not sections:
        print(f"  [{batch_id}] No sections[] found — nothing to split")
        return []

    # ── Pass A: group sections greedily ──────────────────────────────────────
    section_groups = greedy_groups(sections, MAX_TOKENS_PER_BATCH)

    new_ids:       list[str] = []
    letter_cursor: int       = 0   # tracks A, B, C … across all sub-batches

    for group in section_groups:
        group_tok = estimate_tokens(group)

        # Does this group fit? (it will unless a SINGLE section exceeds the limit)
        if group_tok <= MAX_TOKENS_PER_BATCH:
            letter  = _num_to_letter(letter_cursor)
            new_id  = f"{batch_id}_{letter}"
            new_ids.append(
                write_sub_batch(batch_data, new_id, group, batches_dir, letter_cursor)
            )
            letter_cursor += 1

        else:
            # The group is over the limit — must be a single oversized section
            if len(group) == 1:
                sec = group[0]
                sec_no  = sec.get("section_no", "?")
                sec_tok = estimate_tokens(sec)
                print(
                    f"  ↳ Section {sec_no} alone is {sec_tok:,} tokens"
                    f" > {MAX_TOKENS_PER_BATCH} — splitting by subsections"
                )
                sub_ids, letter_cursor = split_section_by_subsections(
                    sec, batch_id, batch_data, batches_dir, letter_cursor,
                    MAX_TOKENS_PER_BATCH
                )
                new_ids.extend(sub_ids)
            else:
                # Shouldn't happen with greedy grouping, but handle defensively:
                # recursively split the group in half
                mid     = len(group) // 2
                for half in [group[:mid], group[mid:]]:
                    letter  = _num_to_letter(letter_cursor)
                    new_id  = f"{batch_id}_{letter}"
                    new_ids.append(
                        write_sub_batch(batch_data, new_id, half, batches_dir, letter_cursor)
                    )
                    letter_cursor += 1

    return new_ids


# ─────────────────────────────────────────────────────────────────────────────
# SCHEDULE BATCH SPLITTER (unchanged logic, cleaner code)
# ─────────────────────────────────────────────────────────────────────────────

def _split_raw_by_table_markers(raw: str) -> list[str]:
    """
    Split raw_content on TABLE –A / TABLE -B / TABLE — C style headers.
    The dash can be –, -, or — (en-dash, hyphen, em-dash).
    Prepends any leading preamble text to the first real table chunk.
    Returns list of non-empty text chunks.
    """
    import re
    pattern = re.compile(r'(?=TABLE\s*[–\-—]\s*[A-Z])')
    parts   = pattern.split(raw)
    return [p.strip() for p in parts if p.strip()]


def _split_raw_by_paragraphs(raw: str, max_chars: int) -> list[str]:
    """
    Last-resort character splitter. Splits at double-newline paragraph
    boundaries; falls back to single newline, then hard cut.
    """
    if len(raw) <= max_chars:
        return [raw]
    chunks: list[str] = []
    remaining = raw
    while len(remaining) > max_chars:
        window    = remaining[:max_chars]
        split_pos = window.rfind("\n\n")
        if split_pos < max_chars // 3:
            split_pos = window.rfind("\n")
        if split_pos < max_chars // 3:
            split_pos = max_chars - 1
        chunks.append(remaining[:split_pos + 1].rstrip())
        remaining = remaining[split_pos + 1:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _write_sch_sub_batch(
    batch_data: dict,
    batch_id: str,
    new_id: str,
    new_sch: dict,
    batches_dir: Path,
    label: str,
) -> str:
    """Write one schedule sub-batch file, print progress, return batch_id."""
    new_data = deepcopy(batch_data)
    new_data["BATCH_ID"]           = new_id
    new_data["schedules"]          = [new_sch]
    new_data["SCHEDULES_IN_BATCH"] = [new_sch.get("schedule_no", "?")]
    new_data["ESTIMATED_TOKENS"]   = estimate_tokens(new_data)
    (batches_dir / f"{new_id}.json").write_text(
        json.dumps(new_data, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"  → {new_id}: {label}  (~{new_data['ESTIMATED_TOKENS']:,} tokens)")
    return new_id


def split_schedule_batch(
    batch_data: dict, batch_id: str, batches_dir: Path
) -> list[str]:
    """
    Split a schedule batch using four strategies in priority order:

      STRATEGY 1 — parts[] or subsections[]
        Original logic. Works for any schedule that already has structured parts.

      STRATEGY 2 — items[]
        New. Batch files like BATCH_133–138 store Schedule I content as
        items[] (item_no, text, sub_items). Greedy-groups items into chunks
        that each fit within MAX_TOKENS_PER_BATCH. Best quality — fully
        structured, no text cutting.

      STRATEGY 3 — TABLE –X markers in raw_content
        New. raw_content contains headers like "TABLE –A", "TABLE -F" etc.
        Splits on those boundaries. Used when items[] is absent but raw_content
        has identifiable table sections.

      STRATEGY 4 — raw_content paragraph chunks
        Last resort. Splits the raw text blob at paragraph (\n\n) boundaries.
        Used when there are no parts, items, or table markers.
    """
    schedules     = batch_data.get("schedules", [batch_data])
    new_ids: list[str] = []
    letter_cursor = 0

    for sch in schedules:
        sch_no  = sch.get("schedule_no") or batch_data.get("SCHEDULE_NO", "?")
        tok     = estimate_tokens(sch)

        # ── Already fits — emit as-is ─────────────────────────────────────────
        if tok <= MAX_TOKENS_PER_BATCH:
            new_id = f"{batch_id}_{_num_to_letter(letter_cursor)}"
            new_ids.append(_write_sch_sub_batch(
                batch_data, batch_id, new_id, deepcopy(sch), batches_dir,
                f"Schedule {sch_no} (fits as-is)"
            ))
            letter_cursor += 1
            continue

        # ── STRATEGY 1: parts[] or subsections[] ─────────────────────────────
        content = sch.get("parts", []) or sch.get("subsections", [])
        if content:
            key    = "parts" if sch.get("parts") else "subsections"
            groups = greedy_groups(content, MAX_TOKENS_PER_BATCH)
            for i, group in enumerate(groups):
                new_id  = f"{batch_id}_{_num_to_letter(letter_cursor)}"
                new_sch = deepcopy(sch)
                new_sch[key] = group
                new_ids.append(_write_sch_sub_batch(
                    batch_data, batch_id, new_id, new_sch, batches_dir,
                    f"Schedule {sch_no} {key} group {i+1}/{len(groups)}"
                ))
                letter_cursor += 1
            continue

        # ── STRATEGY 2: items[] ───────────────────────────────────────────────
        items = sch.get("items", [])
        if items:
            # Exact grouping: build the actual sub-batch for each candidate
            # group and measure it directly — avoids overhead estimation errors
            # when batch_data has large top-level fields outside schedules[].
            groups: list[list] = []
            current: list = []

            for item in items:
                candidate = current + [item]
                # Build the real sub-batch to measure its true token count.
                # Zero raw_content AND tables[] — both are large and redundant
                # when items[] carries the structured content.
                test_sch = deepcopy(sch)
                test_sch["items"]       = candidate
                test_sch["raw_content"] = ""
                test_sch["tables"]      = []
                test_batch = deepcopy(batch_data)
                test_batch["schedules"] = [test_sch]
                if current and estimate_tokens(test_batch) > MAX_TOKENS_PER_BATCH:
                    groups.append(current)
                    current = [item]
                else:
                    current = candidate

            if current:
                groups.append(current)

            for i, group in enumerate(groups):
                new_id  = f"{batch_id}_{_num_to_letter(letter_cursor)}"
                new_sch = deepcopy(sch)
                new_sch["items"]       = group
                new_sch["raw_content"] = ""
                new_sch["tables"]      = []
                first_no = group[0].get("item_no", "?")
                last_no  = group[-1].get("item_no", "?")
                new_ids.append(_write_sch_sub_batch(
                    batch_data, batch_id, new_id, new_sch, batches_dir,
                    f"Schedule {sch_no} items {first_no}–{last_no} ({i+1}/{len(groups)})"
                ))
                letter_cursor += 1
            continue

        # ── STRATEGY 3: TABLE –X markers in raw_content ──────────────────────
        raw = sch.get("raw_content", "")
        if raw:
            table_chunks = _split_raw_by_table_markers(raw)

            if len(table_chunks) > 1:
                # Greedy-group the table chunks so oversized ones get merged
                # with neighbours or further split
                groups = greedy_groups(
                    [{"_raw_chunk": c} for c in table_chunks],
                    MAX_TOKENS_PER_BATCH
                )
                for i, group in enumerate(groups):
                    combined = "\n\n".join(g["_raw_chunk"] for g in group)
                    # If a single table chunk is still oversized, paragraph-split it
                    if estimate_tokens({"raw_content": combined}) > MAX_TOKENS_PER_BATCH:
                        max_chars  = MAX_TOKENS_PER_BATCH * 4
                        sub_chunks = _split_raw_by_paragraphs(combined, max_chars)
                        for ci, sub in enumerate(sub_chunks, 1):
                            new_id  = f"{batch_id}_{_num_to_letter(letter_cursor)}"
                            new_sch = deepcopy(sch)
                            new_sch["raw_content"] = sub
                            new_sch["items"]       = []
                            label = (f"Schedule {sch_no} TABLE chunk "
                                     f"{i+1}.{ci}/{len(groups)}")
                            new_ids.append(_write_sch_sub_batch(
                                batch_data, batch_id, new_id, new_sch,
                                batches_dir, label
                            ))
                            letter_cursor += 1
                    else:
                        new_id  = f"{batch_id}_{_num_to_letter(letter_cursor)}"
                        new_sch = deepcopy(sch)
                        new_sch["raw_content"] = combined
                        new_sch["items"]       = []
                        new_ids.append(_write_sch_sub_batch(
                            batch_data, batch_id, new_id, new_sch, batches_dir,
                            f"Schedule {sch_no} TABLE group {i+1}/{len(groups)}"
                        ))
                        letter_cursor += 1
                continue

            # ── STRATEGY 4: paragraph chunks (last resort) ───────────────────
            max_chars  = MAX_TOKENS_PER_BATCH * 4
            para_chunks = _split_raw_by_paragraphs(raw, max_chars)
            print(
                f"  ↳ Schedule {sch_no}: no items/tables — splitting raw_content"
                f" into {len(para_chunks)} paragraph chunks"
            )
            for i, chunk in enumerate(para_chunks):
                new_id  = f"{batch_id}_{_num_to_letter(letter_cursor)}"
                new_sch = deepcopy(sch)
                new_sch["raw_content"] = chunk
                new_sch["items"]       = []
                new_ids.append(_write_sch_sub_batch(
                    batch_data, batch_id, new_id, new_sch, batches_dir,
                    f"Schedule {sch_no} raw chunk {i+1}/{len(para_chunks)}"
                ))
                letter_cursor += 1
            continue

        print(f"  ⚠ WARNING: Schedule {sch_no} has no splittable content — skipping")

    return new_ids


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def update_manifest(
    manifest: dict,
    original_bid: str,
    new_ids: list[str],
    batches_dir: Path,
    original_batch_type: str,
) -> None:
    """
    Replace the original batch entry in manifest["batches"] with one entry
    per sub-batch, preserving position in the list.

    Each new entry mirrors the fields manus_extraction.py reads:
      batch_id        — sub-batch ID (e.g. "BATCH_133_A")
      sections        — list of section_no / schedule_no strings from the
                        sub-batch file (used only for warning display)
      batch_type      — inherited from original entry
      estimated_tokens — read from the written sub-batch file
    """
    # Build new manifest entries by reading the sub-batch files we just wrote
    new_entries = []
    for new_id in new_ids:
        sub_file = batches_dir / f"{new_id}.json"
        if not sub_file.exists():
            # write_sub_batch warned already; skip gracefully
            continue
        sub_data = json.loads(sub_file.read_text(encoding="utf-8"))

        # Collect the item identifiers for this sub-batch
        # Sections batch  → SECTIONS_IN_BATCH
        # Schedule batch  → SCHEDULES_IN_BATCH (fall back to schedule_no inside schedules[])
        if original_batch_type == "schedule" or "schedules" in sub_data:
            item_ids = sub_data.get("SCHEDULES_IN_BATCH") or [
                s.get("schedule_no", "?")
                for s in sub_data.get("schedules", [])
            ]
            b_type = "schedule"
        else:
            item_ids = sub_data.get("SECTIONS_IN_BATCH", [])
            b_type   = "section"

        new_entries.append({
            "batch_id":         new_id,
            "sections":         item_ids,   # field name kept as "sections" to match extractor
            "batch_type":       b_type,
            "estimated_tokens": sub_data.get("ESTIMATED_TOKENS",
                                             estimate_tokens(sub_data)),
        })

    if not new_entries:
        return

    # Find the position of the original entry and replace it in-place
    batches = manifest["batches"]
    idx = next(
        (i for i, b in enumerate(batches) if b["batch_id"] == original_bid),
        None,
    )
    if idx is not None:
        batches[idx : idx + 1] = new_entries   # splice: remove 1, insert N
    else:
        # Original wasn't in manifest (already removed or never added) — append
        batches.extend(new_entries)

    manifest["total_batches"] = len(batches)


def main():
    parser = argparse.ArgumentParser(
        description="Split oversized batch files into sub-batches."
    )
    parser.add_argument("--batches-dir", type=Path, default=Path("batches"))
    parser.add_argument(
        "--manifest", type=Path, default=Path("batches/batch_manifest.json")
    )
    parser.add_argument(
        "--split",
        nargs="+",
        metavar="BATCH_ID",
        required=True,
        help="One or more batch IDs to split (e.g. BATCH_002 BATCH_002_A BATCH_032)",
    )
    args = parser.parse_args()

    manifest  = json.loads(args.manifest.read_text(encoding="utf-8"))
    batch_map = {b["batch_id"]: b for b in manifest["batches"]}

    all_new_ids: list[str] = []

    for bid in args.split:
        batch_file = args.batches_dir / f"{bid}.json"
        if not batch_file.exists():
            print(f"\n[{bid}] ✗  File not found: {batch_file}")
            continue

        batch_data = json.loads(batch_file.read_text(encoding="utf-8"))
        meta       = batch_map.get(bid, {})
        batch_type = meta.get("batch_type", "section")
        tokens     = meta.get("estimated_tokens", estimate_tokens(batch_data))

        print(f"\n[{bid}]  type={batch_type}  |  tokens={tokens:,}  |  limit={MAX_TOKENS_PER_BATCH:,}")

        if batch_type == "schedule" or "schedules" in batch_data:
            new_ids = split_schedule_batch(batch_data, bid, args.batches_dir)
        else:
            new_ids = split_section_batch(batch_data, bid, args.batches_dir)

        # ── Update manifest: replace original entry with sub-batch entries ──
        if new_ids:
            update_manifest(manifest, bid, new_ids, args.batches_dir, batch_type)
            print(f"  ✓ Manifest updated: {bid} → {new_ids}")

        all_new_ids.extend(new_ids)

    # ── Save manifest once after all splits are done ─────────────────────────
    if all_new_ids:
        args.manifest.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"\n  ✓ Manifest saved: {args.manifest}  "
              f"({manifest['total_batches']} total batches)")

        print(f"\n{'='*60}")
        print(f"Created {len(all_new_ids)} new sub-batches.")
        print(f"\nNow run:")
        print(
            f"  python manus_extraction.py --prompt <prompt>"
            f" --structure <structure> --only {' '.join(all_new_ids)}"
        )
        print(f"\nThen run --assemble-only to rebuild final output.")
    else:
        print("\nNo sub-batches were created — check batch IDs and paths above.")


if __name__ == "__main__":
    main()