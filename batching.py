"""
batch_builder.py
================
Builds clean, optimally-sized batch JSON files directly from the parsed
statute structure JSON (statute_structure.json).

This REPLACES both batch_sections.py and split_batches.py.
Run it once — it produces all batches correctly sized from the start.

WHAT IT DOES
────────────
  1. Reads statute_structure.json (sections[] + schedules[])
  2. Measures each section's token size individually
  3. Groups sections greedily into batches that fit within TOKEN_LIMIT
  4. For any single section that ALONE exceeds TOKEN_LIMIT (only Section 2
     in the Companies Act), splits it into sub-batches by subsection groups
  5. For schedules, groups schedule parts/subsections into separate batches
  6. Writes each batch as BATCH_NNN.json in the output directory
  7. Writes a fresh batch_manifest.json

USAGE
─────
    # Basic — reads statute_structure.json in current dir
    python batch_builder.py --structure statute_structure.json --out-dir batches

    # Custom token limit (default: 4000)
    python batch_builder.py --structure statute_structure.json --out-dir batches --limit 4000

    # Dry run — shows what batches would be created without writing files
    python batch_builder.py --structure statute_structure.json --dry-run

OUTPUT
──────
    batches/
        BATCH_001.json
        BATCH_002.json
        ...
        BATCH_NNN.json
        batch_manifest.json

BATCH JSON FORMAT (matches what manus_extraction.py expects)
─────────────────────────────────────────────────────────────
    {
        "BATCH_ID":            "BATCH_005",
        "BATCH_NO":            5,
        "TOTAL_BATCHES":       92,          ← filled after all batches known
        "SECTIONS_IN_BATCH":   ["30","31","32","33","34"],
        "LAW_NAME":            "THE COMPANIES ACT, 2013",
        "LAW_YEAR":            2013,
        "SECTION_RANGE_GLOBAL":"1 to 470",
        "ESTIMATED_TOKENS":    3821,
        "sections": [ ... ]                 ← section objects from structure
    }

For schedule batches:
    {
        "BATCH_ID":            "BATCH_087",
        "BATCH_NO":            87,
        "TOTAL_BATCHES":       92,
        "SCHEDULES_IN_BATCH":  ["IV"],
        "LAW_NAME":            "THE COMPANIES ACT, 2013",
        ...
        "schedules": [ ... ]
    }

For partial-section batches (Section 2 split by subsections):
    {
        "BATCH_ID":            "BATCH_002A",
        "SECTIONS_IN_BATCH":   ["2"],
        "SECTION_2_PART":      "1 of 4",    ← signals to assembly engine
        "sections": [
            {
                "section_no":  "2",
                "_partial":    true,
                "_part":       1,
                "_total_parts":4,
                "subsections": [ ... ]      ← slice of subsections
            }
        ]
    }
"""

import json
import argparse
import sys
from pathlib import Path
from copy import deepcopy
from datetime import datetime, timezone


# ─────────────────────────────────────────────────────────────────────────────
# CONFIGURATION
# ─────────────────────────────────────────────────────────────────────────────

DEFAULT_TOKEN_LIMIT = 4000   # max input tokens per batch (prompt uses ~4k separately)
TOKEN_CHARS         = 4      # chars per token (conservative estimate)


# ─────────────────────────────────────────────────────────────────────────────
# TOKEN ESTIMATION
# ─────────────────────────────────────────────────────────────────────────────

def tok(obj) -> int:
    """Estimate tokens: JSON-serialise and divide char count by 4."""
    return len(json.dumps(obj, ensure_ascii=False, separators=(',', ':'))) // TOKEN_CHARS


# ─────────────────────────────────────────────────────────────────────────────
# GREEDY BIN-PACKING
# ─────────────────────────────────────────────────────────────────────────────

def pack(items: list, limit: int, key=None) -> list[list]:
    """
    Greedy first-fit bin-packing.
    `key` is an optional function to extract the item to measure (default: item itself).
    Items larger than `limit` are placed alone in their own bin.
    Returns a list of bins (each bin is a list of items).
    """
    measure = key if key else lambda x: x
    bins: list[list] = []
    bin_tok: list[int] = []

    for item in items:
        item_tok = tok(measure(item))
        placed = False
        for i, (b, bt) in enumerate(zip(bins, bin_tok)):
            if bt + item_tok <= limit:
                b.append(item)
                bin_tok[i] += item_tok
                placed = True
                break
        if not placed:
            bins.append([item])
            bin_tok.append(item_tok)

    return bins


# ─────────────────────────────────────────────────────────────────────────────
# SPLIT ONE OVERSIZED SECTION BY SUBSECTION GROUPS
# ─────────────────────────────────────────────────────────────────────────────

def split_section_by_subsections(section: dict, limit: int) -> list[dict]:
    """
    Given a section whose total token size exceeds `limit`, split it into
    multiple partial-section dicts, each containing a subsection slice that
    fits within `limit`.

    Returns a list of partial section dicts. Each has:
        _partial: true
        _part: 1-based part number
        _total_parts: total number of parts (filled after all parts known)
        subsections: the slice for this part
    All other fields (section_no, chapter_no, title, text, provisos) are
    preserved in every part so the extraction engine has full context.
    """
    subsections = section.get("subsections", [])

    if not subsections:
        # No subsections to split on — return as-is (will be oversized, unavoidable)
        return [section]

    # Pack subsections into groups
    groups = pack(subsections, limit)

    parts = []
    for i, group in enumerate(groups):
        partial = deepcopy(section)
        partial["subsections"]   = group
        partial["_partial"]      = True
        partial["_part"]         = i + 1
        partial["_total_parts"]  = len(groups)   # will be updated after loop
        parts.append(partial)

    # Now we know the total — fix the field
    for p in parts:
        p["_total_parts"] = len(parts)

    return parts


# ─────────────────────────────────────────────────────────────────────────────
# BUILD ENVELOPE (fields that wrap the sections[] payload)
# ─────────────────────────────────────────────────────────────────────────────

def make_envelope(meta: dict) -> dict:
    """
    Build the batch envelope fields. Sections/schedules payload is added
    by the caller after this returns.
    """
    return {
        "BATCH_ID":             meta["batch_id"],
        "BATCH_NO":             meta["batch_no"],
        "TOTAL_BATCHES":        0,              # filled in final pass
        "LAW_NAME":             meta["law_name"],
        "LAW_YEAR":             meta["law_year"],
        "SECTION_RANGE_GLOBAL": meta["section_range"],
    }


# ─────────────────────────────────────────────────────────────────────────────
# MAIN BUILDER
# ─────────────────────────────────────────────────────────────────────────────

def build_batches(
    structure_path: Path,
    out_dir: Path,
    limit: int,
    dry_run: bool,
) -> list[dict]:
    """
    Read the statute structure, create all batch dicts, optionally write them.
    Returns the list of manifest records.
    """
    print(f"Reading structure: {structure_path}")
    structure = json.loads(structure_path.read_text(encoding="utf-8"))

    law_name  = structure.get("law_name",  "THE COMPANIES ACT, 2013")
    law_year  = structure.get("law_year",  2013)
    sections  = structure.get("sections",  [])
    schedules = structure.get("schedules", [])

    # Derive global section range
    sec_nos = [s.get("section_no", "") for s in sections]
    sec_range = f"{sec_nos[0]} to {sec_nos[-1]}" if sec_nos else "unknown"

    meta_base = {
        "law_name":      law_name,
        "law_year":      law_year,
        "section_range": sec_range,
    }

    print(f"Sections: {len(sections)} | Schedules: {len(schedules)} | Token limit: {limit}")
    print()

    batches: list[dict]    = []   # final batch dicts (to write)
    manifest: list[dict]   = []   # manifest records
    batch_no: int          = 0

    # ── PHASE 1: SECTIONS ────────────────────────────────────────────────────

    # Measure each section
    sec_sizes = [(s, tok(s)) for s in sections]

    # Separate oversized sections (larger than limit on their own)
    normal:    list = []   # (section, size) pairs that fit
    oversized: list = []   # (section, size) pairs that don't

    for s, size in sec_sizes:
        if size > limit:
            oversized.append((s, size))
        else:
            normal.append((s, size))

    oversized_nos = {s.get("section_no") for s, _ in oversized}

    if oversized:
        print(f"Oversized sections (will be split by subsections):")
        for s, size in oversized:
            print(f"  Section {s.get('section_no')}: {size:,} tokens")
        print()

    # ── Build batches for normal sections ───────────────────────────────────
    # Pack by actual section objects; measure with tok()
    bins = pack([s for s, _ in normal], limit)

    for bin_sections in bins:
        batch_no += 1
        batch_id  = f"BATCH_{batch_no:03d}"
        sec_nos_in_batch = [s.get("section_no", "?") for s in bin_sections]
        estimated = tok(bin_sections)

        env = make_envelope({**meta_base, "batch_id": batch_id, "batch_no": batch_no})
        env["SECTIONS_IN_BATCH"] = sec_nos_in_batch
        env["ESTIMATED_TOKENS"]  = estimated
        env["sections"]          = bin_sections

        batches.append(env)
        manifest.append({
            "batch_id":        batch_id,
            "batch_no":        batch_no,
            "batch_type":      "section",
            "file":            f"batches/{batch_id}.json",
            "section_count":   len(bin_sections),
            "sections":        sec_nos_in_batch,
            "estimated_tokens": estimated,
            "utilisation_pct": round(estimated / limit * 100, 1),
            "is_partial":      False,
        })

    # ── Build batches for oversized sections (split by subsections) ──────────
    for section, size in oversized:
        sec_no = section.get("section_no", "?")
        parts  = split_section_by_subsections(section, limit)
        print(f"  Section {sec_no} ({size:,} tok) → {len(parts)} sub-batches:")

        for part in parts:
            batch_no += 1
            part_n    = part.get("_part", 1)
            part_tot  = part.get("_total_parts", 1)
            batch_id  = f"BATCH_{batch_no:03d}"
            estimated = tok([part])

            env = make_envelope({**meta_base, "batch_id": batch_id, "batch_no": batch_no})
            env["SECTIONS_IN_BATCH"]  = [sec_no]
            env["ESTIMATED_TOKENS"]   = estimated
            env["sections"]           = [part]
            if part_tot > 1:
                env["SECTION_PART"] = f"{part_n} of {part_tot}"

            batches.append(env)
            manifest.append({
                "batch_id":        batch_id,
                "batch_no":        batch_no,
                "batch_type":      "section",
                "file":            f"batches/{batch_id}.json",
                "section_count":   1,
                "sections":        [sec_no],
                "estimated_tokens": estimated,
                "utilisation_pct": round(estimated / limit * 100, 1),
                "is_partial":      True,
                "part":            f"{part_n} of {part_tot}",
            })
            ss_count = len(part.get("subsections", []))
            print(f"    {batch_id}: {sec_no} part {part_n}/{part_tot} ({ss_count} subsections, ~{estimated:,} tok)")

    # ── PHASE 2: SCHEDULES ────────────────────────────────────────────────────

    if schedules:
        print(f"\nSchedules: {len(schedules)}")

    for schedule in schedules:
        sch_no    = schedule.get("schedule_no", "?")
        sch_title = schedule.get("title", "")
        sch_size  = tok(schedule)

        # A schedule has parts[] or subsections[] — use whichever exists
        parts_key = "parts" if schedule.get("parts") else "subsections"
        content   = schedule.get(parts_key, [])

        if sch_size <= limit:
            # Whole schedule fits in one batch
            batch_no += 1
            batch_id  = f"BATCH_{batch_no:03d}"
            estimated = sch_size

            env = make_envelope({**meta_base, "batch_id": batch_id, "batch_no": batch_no})
            env["SCHEDULES_IN_BATCH"] = [sch_no]
            env["ESTIMATED_TOKENS"]   = estimated
            env["schedules"]          = [schedule]

            batches.append(env)
            manifest.append({
                "batch_id":        batch_id,
                "batch_no":        batch_no,
                "batch_type":      "schedule",
                "file":            f"batches/{batch_id}.json",
                "schedule_count":  1,
                "schedules":       [sch_no],
                "estimated_tokens": estimated,
                "utilisation_pct": round(estimated / limit * 100, 1),
                "is_partial":      False,
            })
            print(f"  Schedule {sch_no}: {estimated:,} tok → {batch_id} (fits whole)")

        elif not content:
            # Schedule has no splittable sub-structure — emit oversized with warning
            batch_no += 1
            batch_id  = f"BATCH_{batch_no:03d}"
            estimated = sch_size

            env = make_envelope({**meta_base, "batch_id": batch_id, "batch_no": batch_no})
            env["SCHEDULES_IN_BATCH"] = [sch_no]
            env["ESTIMATED_TOKENS"]   = estimated
            env["schedules"]          = [schedule]

            batches.append(env)
            manifest.append({
                "batch_id":        batch_id,
                "batch_no":        batch_no,
                "batch_type":      "schedule",
                "file":            f"batches/{batch_id}.json",
                "schedule_count":  1,
                "schedules":       [sch_no],
                "estimated_tokens": estimated,
                "utilisation_pct": round(estimated / limit * 100, 1),
                "is_partial":      False,
                "warning":         "oversized, no splittable sub-structure",
            })
            print(f"  ⚠ Schedule {sch_no}: {estimated:,} tok → {batch_id} (oversized, no sub-structure to split)")

        else:
            # Pack content items (parts or subsections) into groups
            groups = pack(content, limit)
            print(f"  Schedule {sch_no} ({sch_size:,} tok) → {len(groups)} sub-batches:")

            for i, group in enumerate(groups):
                batch_no  += 1
                batch_id   = f"BATCH_{batch_no:03d}"
                part_n     = i + 1
                part_tot   = len(groups)

                # Build a partial schedule object
                partial_sch             = deepcopy(schedule)
                partial_sch[parts_key]  = group
                if part_tot > 1:
                    partial_sch["_partial"]      = True
                    partial_sch["_part"]         = part_n
                    partial_sch["_total_parts"]  = part_tot

                estimated = tok(partial_sch)

                env = make_envelope({**meta_base, "batch_id": batch_id, "batch_no": batch_no})
                env["SCHEDULES_IN_BATCH"] = [sch_no]
                env["ESTIMATED_TOKENS"]   = estimated
                env["schedules"]          = [partial_sch]
                if part_tot > 1:
                    env["SCHEDULE_PART"] = f"{part_n} of {part_tot}"

                batches.append(env)
                manifest.append({
                    "batch_id":        batch_id,
                    "batch_no":        batch_no,
                    "batch_type":      "schedule",
                    "file":            f"batches/{batch_id}.json",
                    "schedule_count":  1,
                    "schedules":       [sch_no],
                    "estimated_tokens": estimated,
                    "utilisation_pct": round(estimated / limit * 100, 1),
                    "is_partial":      part_tot > 1,
                    "part":            f"{part_n} of {part_tot}" if part_tot > 1 else None,
                })
                n_items = len(group)
                print(f"    {batch_id}: Schedule {sch_no} part {part_n}/{part_tot} ({n_items} {parts_key}, ~{estimated:,} tok)")

    # ── FINAL PASS: fill TOTAL_BATCHES and write files ───────────────────────
    total = len(batches)
    for b in batches:
        b["TOTAL_BATCHES"] = total
    for m in manifest:
        m["total_batches"] = total

    # ── STATS ────────────────────────────────────────────────────────────────
    over = [m for m in manifest if m["estimated_tokens"] > limit]
    print()
    print("=" * 60)
    print(f"TOTAL BATCHES : {total}")
    print(f"OVER LIMIT    : {len(over)}"
          + (f" ← WARNING" if over else " ✓"))
    print(f"TOKEN LIMIT   : {limit:,}")
    sizes = [m["estimated_tokens"] for m in manifest]
    print(f"TOKEN RANGE   : {min(sizes):,} – {max(sizes):,}")
    print(f"AVG TOKENS    : {sum(sizes)//len(sizes):,}")
    if over:
        print("Over-limit batches:")
        for m in over:
            print(f"  {m['batch_id']}: {m['estimated_tokens']:,} tok"
                  + f" ({m.get('warning', 'no sub-structure')})")
    print("=" * 60)

    if dry_run:
        print("\n[DRY RUN] No files written.")
        return manifest

    # ── WRITE FILES ───────────────────────────────────────────────────────────
    out_dir.mkdir(parents=True, exist_ok=True)

    for batch in batches:
        bid  = batch["BATCH_ID"]
        path = out_dir / f"{bid}.json"
        path.write_text(
            json.dumps(batch, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    manifest_obj = {
        "generated_at":          datetime.now(timezone.utc).isoformat(),
        "law_name":              law_name,
        "law_year":              law_year,
        "total_sections":        len(sections),
        "total_schedules":       len(schedules),
        "total_batches":         total,
        "token_limit_per_batch": limit,
        "global_section_range":  sec_range,
        "average_tokens":        sum(sizes) // len(sizes),
        "batches":               manifest,
    }
    manifest_path = out_dir / "batch_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest_obj, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    print(f"\nWritten to: {out_dir.resolve()}/")
    print(f"  {total} batch files  +  batch_manifest.json")
    print(f"\nNext step:")
    print(f"  python manus_extraction.py --prompt <prompt> --structure <structure> --batches-dir {out_dir}")

    return manifest


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(
        description="Build clean batch JSON files from statute_structure.json"
    )
    p.add_argument(
        "--structure",
        type=Path,
        required=True,
        help="Path to statute_structure.json",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=Path("batches"),
        help="Output directory for batch files (default: batches/)",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_TOKEN_LIMIT,
        help=f"Max input tokens per batch (default: {DEFAULT_TOKEN_LIMIT})",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be created without writing any files",
    )
    args = p.parse_args()

    if not args.structure.exists():
        print(f"ERROR: Structure file not found: {args.structure}")
        sys.exit(1)

    build_batches(
        structure_path=args.structure,
        out_dir=args.out_dir,
        limit=args.limit,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()