"""
mapping_single_pass_builder.py
==============================
STEP 1 + 2 + 3 — Pure Python, no Manus.

For each rule in each structured rules JSON:
  1. Extract ALL section numbers from the rule
     (authorising sections + inline body references)
  2. Pull compliance activities from ALL those sections
  3. Build a combined batch file ready for Manus

Output: one JSON batch file per rule in --output_dir

Usage:
  python mapping_single_pass_builder.py \
      --rules_folder  structured_rules/ \
      --act_file      output/final_compliance_20260319_073216.json \
      --output_dir    mapping_batches_v2/
"""

import re
import os
import json
import argparse
from pathlib import Path


# ─────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────

MAX_CANDIDATES   = 15    # cap to stay within token budget
MAX_FULL_TEXT    = 2000  # chars of rule text to include
CHARS_PER_TOKEN  = 4


# ─────────────────────────────────────────────────────────
# STEP 1 — BUILD SECTION INDEX FROM ACT FILE
# ─────────────────────────────────────────────────────────

def build_section_index(act_file: Path) -> dict:
    """
    Returns { "92": [activity, ...], "134": [...], ... }
    Only sections that have at least one compliance_activity.
    """
    print(f"Loading act file: {act_file}")
    with open(act_file, encoding="utf-8") as f:
        act_data = json.load(f)

    index = {}
    for sec in act_data.get("sections", []):
        sno  = str(sec.get("section_no", "")).strip()
        acts = sec.get("compliance_activities", [])
        if sno and acts:
            index[sno] = acts

    print(f"Section index built: {len(index)} sections with activities")
    return index


# ─────────────────────────────────────────────────────────
# STEP 2 — EXTRACT ALL SECTION REFERENCES FROM RULE TEXT
# ─────────────────────────────────────────────────────────

def extract_section_refs(rule: dict, authorising_sections: list) -> list:
    """
    Extracts every Act section number mentioned anywhere in the rule.

    Sources checked:
      - Document-level authorising_sections (from preamble)
      - Every subsection text
      - Every clause text inside subsections
      - Every proviso

    Returns sorted unique list of section number strings.
    """
    refs = set()

    # Source 1: authorising sections
    for s in authorising_sections:
        s = str(s).strip()
        if s:
            refs.add(s)

    # Source 2: collect all rule body text
    full_text = ""
    for ss in rule.get("subsections", []):
        full_text += ss.get("text", "") + " "
        for cl in ss.get("clauses", []):
            full_text += cl.get("text", "") + " "
    for prov in rule.get("provisos", []):
        if isinstance(prov, str):
            full_text += prov + " "
        elif isinstance(prov, dict):
            full_text += prov.get("text", "") + " "

    # Pattern A: "sub-section (X) of section NNN"
    for m in re.finditer(
        r'sub-section[s]?\s*\([^)]+\)\s*of\s*section\s+(\d+[A-Z]?)',
        full_text, re.IGNORECASE
    ):
        refs.add(m.group(1).strip())

    # Pattern B: "section NNN" or "sections NNN, MMM and PPP"
    for m in re.finditer(
        r'\bsections?\s+(\d+[A-Z]?)(?:\s*(?:,|and)\s*(\d+[A-Z]?))*',
        full_text, re.IGNORECASE
    ):
        for grp in m.groups():
            if grp:
                refs.add(grp.strip())

    # Filter: valid Companies Act section numbers only (1–470)
    valid = []
    for ref in refs:
        try:
            n = int(re.sub(r'[^0-9]', '', ref))
            if 1 <= n <= 470:
                valid.append(ref.strip())
        except (ValueError, TypeError):
            pass

    return sorted(set(valid), key=lambda x: int(x) if x.isdigit() else 999)


# ─────────────────────────────────────────────────────────
# STEP 3 — PULL CANDIDATES + BUILD BATCH
# ─────────────────────────────────────────────────────────

def activity_for_batch(act: dict) -> dict:
    """
    Compact activity representation for batch input.
    Enough for Manus to identify AND understand context for enrichment.
    """
    return {
        "activity_id":     act.get("activity_id"),
        "action_type":     (act.get("action_type") or "")[:200],
        "obligated_party": act.get("obligated_party", ""),
        "applicable_to":   (act.get("applicable_to") or "")[:120],
        "compliance_type": act.get("compliance_type", ""),
        "deadline_text":   act.get("deadline_text"),
        "deadline_days":   act.get("deadline_days"),
        "form_reference":  act.get("form_reference"),
        "obligation_text": (act.get("obligation_text") or "")[:250],
        "depends_on":      act.get("depends_on", []),
        "enables":         act.get("enables", []),
    }


def flatten_rule_text(rule: dict) -> str:
    """
    Flatten all subsections + clauses into readable text block.
    """
    lines = []
    for ss in rule.get("subsections", []):
        text = ss.get("text", "").strip()
        if text:
            lines.append(f"({ss.get('subsection_no','')}) {text}")
        for cl in ss.get("clauses", []):
            cl_text = cl.get("text", "").strip()
            if cl_text:
                lines.append(f"    ({cl.get('clause_no','')}) {cl_text}")
    for prov in rule.get("provisos", []):
        prov_text = prov if isinstance(prov, str) else prov.get("text", "")
        if prov_text.strip():
            lines.append(f"    Proviso: {prov_text.strip()}")
    return "\n".join(lines)


def build_batch(rule: dict, doc_meta: dict,
                section_index: dict, doc_id: str) -> dict | None:
    """
    Builds one combined batch for a rule.
    Returns None if rule should be skipped.
    """
    rule_no    = rule.get("rule_no", "?")
    rule_title = rule.get("rule_title", "").lower().strip()

    # Skip commencement and definition rules — no compliance obligation
    SKIP_TITLES = {
        "short title", "commencement",
        "short title and commencement",
        "short title, commencement and application",
        "definitions", "interpretation", "preliminary"
    }
    if rule_title.rstrip(".") in SKIP_TITLES:
        return None

    # Check has at least one 'shall' — otherwise no obligation
    full_text = flatten_rule_text(rule)
    if "shall" not in full_text.lower():
        return None

    # Get authorising sections from document
    auth_secs = doc_meta.get("authorising_sections", [])

    # STEP 2: Extract all section refs
    sections = extract_section_refs(rule, auth_secs)

    # STEP 3: Pull candidates from all referenced sections
    candidates = []
    for sec in sections:
        for act in section_index.get(sec, []):
            candidates.append(activity_for_batch(act))

    # Deduplicate by activity_id
    seen    = set()
    unique  = []
    for c in candidates:
        aid = c.get("activity_id")
        if aid and aid not in seen:
            seen.add(aid)
            unique.append(c)

    # Cap at MAX_CANDIDATES
    if len(unique) > MAX_CANDIDATES:
        unique = unique[:MAX_CANDIDATES]

    # Compile compliance_data
    cd = rule.get("compliance_data", {})
    provisos = []
    for prov in rule.get("provisos", []):
        pt = prov if isinstance(prov, str) else prov.get("text", "")
        if pt.strip():
            provisos.append(pt.strip())

    batch = {
        "batch_id":          f"{doc_id}_R{rule_no}",
        "rule_no":           rule_no,
        "document":          doc_meta.get("document_name", ""),
        "sections_searched": sections,
        "total_candidates":  len(unique),

        "rule": {
            "rule_no":             rule_no,
            "rule_title":          rule.get("rule_title"),
            "chapter_no":          rule.get("chapter_no"),
            "chapter_title":       rule.get("chapter_title"),
            "document_name":       doc_meta.get("document_name", ""),
            "authorising_sections": auth_secs,
            "full_text":           full_text[:MAX_FULL_TEXT],
            "compliance_signals":  cd.get("compliance_signals", []),
            "deadlines":           cd.get("deadlines", []),
            "form_references":     cd.get("form_references", []),
            "fee_schedule":        cd.get("fee_schedule", []),
            "provisos":            provisos,
        },

        "candidate_activities": unique,
    }

    # Token check — trim if needed
    tokens = len(json.dumps(batch, ensure_ascii=False)) // CHARS_PER_TOKEN
    if tokens > 3000:
        batch["rule"]["full_text"] = batch["rule"]["full_text"][:800]
        tokens = len(json.dumps(batch, ensure_ascii=False)) // CHARS_PER_TOKEN

    batch["estimated_tokens"] = tokens
    return batch


def process_rules_file(rules_file: Path, section_index: dict,
                       output_dir: Path) -> dict:
    """
    Process one structured rules JSON file.
    Writes one batch file per rule.
    """
    with open(rules_file, encoding="utf-8") as f:
        rule_data = json.load(f)

    doc_meta = rule_data.get("document", {})
    doc_id   = rules_file.stem[:40].replace("-", "_")

    # Collect all rules from all chapters
    all_rules = []
    for ch in rule_data.get("chapters", []):
        for r in ch.get("rules", []):
            all_rules.append(r)

    print(f"\n{rules_file.name}")
    print(f"  Auth sections : {doc_meta.get('authorising_sections')}")
    print(f"  Total rules   : {len(all_rules)}")

    written  = 0
    skipped  = 0
    no_cands = 0

    for rule in all_rules:
        rule_no = rule.get("rule_no", "?")
        batch   = build_batch(rule, doc_meta, section_index, doc_id)

        if batch is None:
            skipped += 1
            continue

        if batch["total_candidates"] == 0:
            no_cands += 1
            # Still write it — Manus will flag as new_activity

        out_path = output_dir / f"BATCH_{doc_id}_R{rule_no}.json"
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(batch, f, indent=2, ensure_ascii=False)
        written += 1

    print(f"  Written       : {written}")
    print(f"  Skipped       : {skipped}  (commencement/definitions)")
    print(f"  No candidates : {no_cands} (section not yet in act file)")

    return {
        "file":          rules_file.name,
        "document":      doc_meta.get("document_name", ""),
        "written":       written,
        "skipped":       skipped,
        "no_candidates": no_cands,
    }


# ─────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(
        description="Build single-pass mapping batches (identification + enrichment combined)"
    )
    p.add_argument("--rules_file",   type=Path,
                   help="Single structured rules JSON file")
    p.add_argument("--rules_folder", type=Path,
                   help="Folder of structured rules JSON files")
    p.add_argument("--act_file",     type=Path, required=True,
                   help="act compliance JSON (final_compliance_...json)")
    p.add_argument("--output_dir",   type=Path, default=Path("mapping_batches_v2"),
                   help="Where to write batch files (default: mapping_batches_v2/)")
    args = p.parse_args()

    # Build section index
    section_index = build_section_index(args.act_file)

    # Collect rules files
    if args.rules_file:
        rules_files = [args.rules_file]
    elif args.rules_folder:
        rules_files = sorted(args.rules_folder.glob("*.json"))
    else:
        p.error("Provide --rules_file or --rules_folder")
        return

    args.output_dir.mkdir(parents=True, exist_ok=True)

    # Process each file
    summaries = []
    for rf in rules_files:
        try:
            s = process_rules_file(rf, section_index, args.output_dir)
            summaries.append(s)
        except Exception as e:
            print(f"  ERROR {rf.name}: {e}")

    # Print overall summary
    total_written  = sum(s["written"]       for s in summaries)
    total_skipped  = sum(s["skipped"]       for s in summaries)
    total_no_cands = sum(s["no_candidates"] for s in summaries)

    print()
    print("=" * 60)
    print(f"FILES PROCESSED  : {len(summaries)}")
    print(f"BATCHES WRITTEN  : {total_written}")
    print(f"RULES SKIPPED    : {total_skipped}")
    print(f"NO CANDIDATES    : {total_no_cands}")
    print(f"OUTPUT FOLDER    : {args.output_dir}")
    print("=" * 60)

    # Write manifest
    manifest = {
        "total_batches":   total_written,
        "total_skipped":   total_skipped,
        "total_no_cands":  total_no_cands,
        "files":           summaries,
        "batch_files":     [f.name for f in sorted(args.output_dir.glob("BATCH_*.json"))],
    }
    with open(args.output_dir / "manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    print(f"Manifest written : {args.output_dir}/manifest.json")


if __name__ == "__main__":
    main()