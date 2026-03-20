"""
batch_rules.py
==============
Generates RULE_BATCH_NNN.json files from parsed rules JSONs.
Run this BEFORE phase3_mapper.py.

WHAT IT DOES
  Reads all parsed rules JSONs (from rule_structure_v7.py) and
  act_compliance_corrected.json (from Phase 1), then:

  1. Iterates every rule across all 15 rules documents
  2. Builds the candidate activity pool for each rule:
       - rule.act_section_refs → direct candidates
       - document.authorising_sections → fallback candidates
       - batch_manifest.json → sibling section context
  3. Packs rules into RULE_BATCH_NNN.json files (N rules each)
  4. Writes rule_batch_manifest.json

WHY
  The mapper gets a self-contained batch file — it doesn't need to
  re-read parsed JSONs, re-compute candidates, or load the activities file.
  Everything is pre-packed.  Same pattern as Act extraction (BATCH_NNN.json).

BATCH FILE STRUCTURE  (RULE_BATCH_NNN.json)
  {
    "BATCH_ID":           "RULE_BATCH_001",
    "BATCH_NO":           1,
    "TOTAL_BATCHES":      25,
    "document_name":      "Companies (Registered Valuers...) Rules, 2017",
    "doc_stem":           "registered_valuers_v7",
    "authorising_sections": ["247", "458"],
    "rule_count":         10,
    "rules": [
      {
        "rule_no":        "6",
        "rule_title":     "Application for certificate of registration",
        "chapter_no":     "II",
        "chapter_title":  "...",
        "subsections":    [...],
        "provisos":       [...],
        "compliance_data": {...},
        "_candidates": [          ← pre-computed, compact activity objects
          {
            "activity_id", "activity_title", "obligation_text",
            "plain_language_summary", "obligated_party", "compliance_type",
            "frequency", "depends_on", "enables", "form_reference",
            "section_no", "_broken"    ← True if activity has broken links
          }
        ],
        "_sibling_ids":   [...],  ← IDs of co-batched section activities
        "_sections_used": [...],  ← which Act sections define the pool
        "_pool_source":   "rule_refs" | "doc_refs" | "none"
      }
    ]
  }

MANIFEST FILE  (rule_batch_manifest.json)
  {
    "generated_at":    "...",
    "total_rules":     312,
    "total_batches":   32,
    "rules_per_batch": 10,
    "source_documents": [...],
    "batches": [
      {
        "batch_id":    "RULE_BATCH_001",
        "batch_no":    1,
        "doc_stem":    "registered_valuers_v7",
        "rule_count":  10,
        "rules":       ["1","2","3",...],
        "standalone_count": 2,
        "has_candidates_count": 8
      }
    ]
  }

USAGE
  python batch_rules.py \\
      --rules-folder ./parsed/ \\
      --activities   companies_final.json \\
      --manifest     batch_manifest.json \\
      --out-dir      ./rule_batches/ \\
      --batch-size   10

  # Single rules document
  python batch_rules.py \\
      --rules      ./parsed/registered_valuers_v7.json \\
      --activities companies_final.json \\
      --out-dir    ./rule_batches/
"""

import os
import re
import sys
import json
import argparse
import logging
from pathlib import Path
from typing import Dict, List, Tuple, Optional
from datetime import datetime, timezone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("batch_rules")

DEFAULT_BATCH_SIZE = 10
DEFAULT_OUT_DIR    = "rule_batches"


# ─────────────────────────────────────────────────────────────────────────────
# LOAD ACTIVITIES + BUILD INDEXES
# ─────────────────────────────────────────────────────────────────────────────

def load_activities(
    activities_path: str,
) -> Tuple[Dict[str, List[Dict]], Dict[str, Dict], set]:
    """
    Load act_compliance_corrected.json and build:
      activities_by_section : section_no → [activity, ...]
      activities_by_id      : activity_id → activity
      broken_activity_ids   : set of activity IDs with known broken links
    """
    log.info(f"Loading activities: {activities_path}")
    with open(activities_path, encoding="utf-8") as f:
        data = json.load(f)

    by_section: Dict[str, List[Dict]] = {}
    by_id:      Dict[str, Dict]       = {}

    for sec in data.get("sections", []):
        sec_no = sec.get("section_no", "")
        for act in sec.get("compliance_activities", []):
            act = dict(act)             # don't mutate original
            act["section_no"] = sec_no
            by_section.setdefault(sec_no, []).append(act)
            if act.get("activity_id"):
                by_id[act["activity_id"]] = act

    # Broken link IDs from validation report
    validation = data.get("extraction_meta", {}).get("validation", {})
    broken: set = set()
    for bl in validation.get("broken_depends_on", []):
        broken.add(bl.get("activity", ""))
    for bl in validation.get("broken_enables", []):
        broken.add(bl.get("activity", ""))
    broken.discard("")

    log.info(
        f"  Activities: {len(by_id)} across {len(by_section)} sections "
        f"| broken links: {len(broken)}"
    )
    return by_section, by_id, broken


# ─────────────────────────────────────────────────────────────────────────────
# LOAD BATCH MANIFEST → section ↔ batch maps
# ─────────────────────────────────────────────────────────────────────────────

def load_manifest(
    manifest_path: Optional[str],
) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
    """
    Returns (section_to_batch, batch_to_sections).
    Both empty dicts if no manifest supplied.
    """
    if not manifest_path:
        log.info("No --manifest supplied — sibling context disabled")
        return {}, {}

    log.info(f"Loading manifest: {manifest_path}")
    with open(manifest_path, encoding="utf-8") as f:
        m = json.load(f)

    s2b: Dict[str, str]       = {}
    b2s: Dict[str, List[str]] = {}
    for b in m.get("batches", []):
        bid  = b["batch_id"]
        secs = b.get("sections", [])
        b2s[bid] = secs
        for s in secs:
            s2b[s] = bid

    log.info(f"  Manifest: {len(s2b)} sections → {len(b2s)} batches")
    return s2b, b2s


# ─────────────────────────────────────────────────────────────────────────────
# CANDIDATE BUILDER  (same logic as phase3_mapper.py)
# ─────────────────────────────────────────────────────────────────────────────

def _compact_activity(act: Dict, broken: set) -> Dict:
    """
    Compact activity representation for the batch file.
    Only fields needed for identification + enrichment context.
    """
    aid = act.get("activity_id", "")
    return {
        "activity_id":            aid,
        "activity_title":         act.get("activity_title", ""),
        "obligation_text":        (act.get("obligation_text") or "")[:200],
        "plain_language_summary": str(act.get("plain_language_summary") or "")[:150],
        "specific_actions":       act.get("specific_actions", [])[:3],
        "obligated_party":        act.get("obligated_party", ""),
        "compliance_type":        act.get("compliance_type", ""),
        "frequency":              act.get("frequency", ""),
        "event_type":             act.get("event_type", ""),
        "depends_on":             act.get("depends_on", []),
        "enables":                act.get("enables", []),
        "form_reference":         act.get("form_reference"),
        "section_no":             act.get("section_no", ""),
        "_broken":                aid in broken,   # flag for mapper prompt
    }


# ─────────────────────────────────────────────────────────────────────────────
# NON-OPERATIVE RULE DETECTION
# Rules matching these patterns are never sent to Manus — they contain no
# compliance obligations and will always produce false positives or standalone.
# Python detects them with 100% accuracy before any API call is made.
# ─────────────────────────────────────────────────────────────────────────────

_NON_OPERATIVE_PATTERNS = [
    r"^short\s+title",
    r"^short\s+title\s+and\s+commencement",
    r"^short\s+title,\s+commencement",
    r"commencement\s+and\s+application",
    r"^definitions?$",
    r"^definitions?\s+and\s+interpretation",
    r"^interpretation$",
    r"^repeal",
    r"^savings?",
    r"^repeal\s+and\s+saving",
]
_NON_OPERATIVE_RE = re.compile(
    "|".join(_NON_OPERATIVE_PATTERNS), re.I
)

# Sections that are only rule-making power grants — not operative sections.
# Activities from these sections are irrelevant as match candidates.
_RULE_MAKING_POWER_SECTIONS = {"23", "458", "469", "470", "462", "463", "464"}

# Regex to extract section citations directly from rule body text
_RE_SEC_IN_TEXT = re.compile(
    r"section(?:s)?\s+([\d,\sndA-Z]+?)(?=\s+of\s+the|\s+read\s+with|\s+or|[,;.()])",
    re.I
)


def _is_non_operative(rule: Dict) -> bool:
    """True if this rule is definitional / commencement / repeal — skip entirely."""
    title = rule.get("rule_title", "").strip()
    return bool(_NON_OPERATIVE_RE.search(title))


def _extract_sections_from_text(rule: Dict) -> List[str]:
    """
    Scan the full rule body text for Act section citations.
    Used as tertiary fallback when rule_refs and doc_refs yield no useful candidates.
    Filters out rule-making power sections (469, 458, 23, etc.).
    """
    # Collect all text in rule
    parts = []
    for sr in rule.get("subsections", []):
        parts.append(sr.get("text", "") or "")
        for cl in sr.get("clauses", []):
            parts.append(cl.get("text", "") or "")
            for sc in cl.get("sub_clauses", []):
                parts.append(sc.get("text", "") or "")
    for prov in rule.get("provisos", []):
        parts.append(prov or "")
    full_text = " ".join(parts)

    secs: List[str] = []
    for m in _RE_SEC_IN_TEXT.finditer(full_text):
        for s in re.findall(r"\d+[A-Z]?", m.group(1)):
            if s not in secs and s not in _RULE_MAKING_POWER_SECTIONS:
                secs.append(s)
    return secs


def build_rule_candidates(
    rule: Dict,
    doc_auth_sections: List[str],
    by_section: Dict[str, List[Dict]],
    s2b: Dict[str, str],
    b2s: Dict[str, List[str]],
    broken: set,
) -> Tuple[List[Dict], List[str], List[str], str]:
    """
    Returns (candidates, sibling_ids, sections_used, pool_source).

    pool_source values:
      "skip"       — non-operative rule (short title / definitions / repeal)
                     → mapper will skip this rule entirely, zero Manus calls
      "rule_refs"  — candidates from rule.act_section_refs (most precise)
      "text_scan"  — candidates from section citations found in rule body text
                     (tertiary: catches what parser missed in act_section_refs)
      "doc_refs"   — candidates from document.authorising_sections,
                     filtered to exclude rule-making power sections
      "none"       — no useful candidates found → standalone
    """
    # ── Guard: non-operative rules are never mapped ───────────────────────────
    if _is_non_operative(rule):
        return [], [], [], "skip"

    def _get_candidates(sections: List[str]) -> List[Dict]:
        seen: set = set()
        result: List[Dict] = []
        for sec in sections:
            for act in by_section.get(sec, []):
                aid = act.get("activity_id", "")
                if aid and aid not in seen:
                    seen.add(aid)
                    result.append(_compact_activity(act, broken))
        return result

    def _get_siblings(sections: List[str]) -> List[str]:
        sibling_secs: set = set()
        for s in sections:
            batch = s2b.get(s)
            if batch:
                for sib in b2s.get(batch, []):
                    if sib not in sections:
                        sibling_secs.add(sib)
        result: List[str] = []
        seen: set = set()
        for s in sibling_secs:
            for act in by_section.get(s, []):
                aid = act.get("activity_id", "")
                if aid and aid not in seen:
                    seen.add(aid)
                    result.append(aid)
        return result

    # ── Priority 1: rule-level act_section_refs ───────────────────────────────
    rule_refs = rule.get("compliance_data", {}).get("act_section_refs", [])
    if rule_refs:
        cands = _get_candidates(rule_refs)
        if cands:
            return cands, _get_siblings(rule_refs), rule_refs, "rule_refs"

    # ── Priority 2: scan rule body text for section citations ─────────────────
    text_refs = _extract_sections_from_text(rule)
    if text_refs:
        cands = _get_candidates(text_refs)
        if cands:
            return cands, _get_siblings(text_refs), text_refs, "text_scan"

    # ── Priority 3: document.authorising_sections, filtered ───────────────────
    # Remove rule-making power sections — activities from those sections
    # (e.g. "Lay rules before Parliament") are never valid match candidates
    useful_auth = [s for s in doc_auth_sections
                   if s not in _RULE_MAKING_POWER_SECTIONS]
    if useful_auth:
        cands = _get_candidates(useful_auth)
        if cands:
            return cands, _get_siblings(useful_auth), useful_auth, "doc_refs"

    # ── No useful candidates → standalone ─────────────────────────────────────
    return [], [], [], "none"


# ─────────────────────────────────────────────────────────────────────────────
# FLATTEN ALL RULES FROM ALL DOCUMENTS
# ─────────────────────────────────────────────────────────────────────────────

def load_all_rules(
    rule_files: List[str],
    by_section: Dict[str, List[Dict]],
    s2b: Dict[str, str],
    b2s: Dict[str, List[str]],
    broken: set,
) -> List[Dict]:
    """
    Load all rules from all parsed rule JSONs.
    Each rule gets its doc context and pre-computed candidates injected.
    Returns a flat list of enriched rule dicts.
    """
    all_rules: List[Dict] = []

    for rule_file in rule_files:
        log.info(f"  Loading rules from: {Path(rule_file).name}")
        with open(rule_file, encoding="utf-8") as f:
            doc = json.load(f)

        doc_meta   = doc.get("document", {})
        doc_stem   = Path(rule_file).stem
        doc_name   = doc_meta.get("document_name", doc_stem)
        doc_auth   = doc_meta.get("authorising_sections", [])
        chapters   = doc.get("chapters", [])

        rule_count = 0
        for ch in chapters:
            for r in ch.get("rules", []):
                # Inject doc context
                r = dict(r)
                r["_doc_stem"]       = doc_stem
                r["_doc_name"]       = doc_name
                r["_doc_auth"]       = doc_auth
                r.setdefault("chapter_no",    ch.get("chapter_no", ""))
                r.setdefault("chapter_title", ch.get("chapter_title", ""))

                # Pre-compute candidates
                cands, sib_ids, secs_used, pool_src = build_rule_candidates(
                    r, doc_auth, by_section, s2b, b2s, broken
                )
                r["_candidates"]    = cands
                r["_sibling_ids"]   = sib_ids
                r["_sections_used"] = secs_used
                r["_pool_source"]   = pool_src

                all_rules.append(r)
                rule_count += 1

        skip_count = sum(1 for r in all_rules[-rule_count:] if r.get("_pool_source") == "skip")
        log.info(f"    {rule_count} rules from {doc_name[:50]} ({skip_count} non-operative, skipped)")

    return all_rules


# ─────────────────────────────────────────────────────────────────────────────
# PACK RULES INTO BATCHES
# ─────────────────────────────────────────────────────────────────────────────

def pack_batches(all_rules: List[Dict], batch_size: int) -> List[List[Dict]]:
    """
    Split all rules into batches of `batch_size`.
    Rules from the same document stay together where possible,
    but batches never span more than one document
    (keeps doc context clean per batch).
    """
    # Group by doc_stem first
    by_doc: Dict[str, List[Dict]] = {}
    for r in all_rules:
        doc_stem = r.get("_doc_stem", "unknown")
        by_doc.setdefault(doc_stem, []).append(r)

    batches: List[List[Dict]] = []
    for doc_stem, rules in by_doc.items():
        # Chunk this doc's rules into batch_size groups
        for i in range(0, len(rules), batch_size):
            batches.append(rules[i:i + batch_size])

    return batches


# ─────────────────────────────────────────────────────────────────────────────
# WRITE BATCH FILES
# ─────────────────────────────────────────────────────────────────────────────

def write_batches(
    batches: List[List[Dict]],
    out_dir: Path,
) -> List[Dict]:
    """
    Write each batch to RULE_BATCH_NNN.json.
    Returns manifest batch entries.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_batches: List[Dict] = []
    total = len(batches)

    for i, batch_rules in enumerate(batches, 1):
        batch_id = f"RULE_BATCH_{i:03d}"

        # All rules in a batch share the same doc (by design of pack_batches)
        first      = batch_rules[0]
        doc_stem   = first.get("_doc_stem", "")
        doc_name   = first.get("_doc_name", "")
        doc_auth   = first.get("_doc_auth", [])

        # Build the batch object
        batch = {
            "BATCH_ID":            batch_id,
            "BATCH_NO":            i,
            "TOTAL_BATCHES":       total,
            "document_name":       doc_name,
            "doc_stem":            doc_stem,
            "authorising_sections": doc_auth,
            "rule_count":          len(batch_rules),
            "rules": [
                # Strip internal _doc_* keys — not needed in batch file
                {k: v for k, v in r.items()
                 if not k.startswith("_doc_")}
                for r in batch_rules
            ],
        }

        path = out_dir / f"{batch_id}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(batch, f, indent=2, ensure_ascii=False)

        # Manifest entry
        standalone_count = sum(
            1 for r in batch_rules if r.get("_pool_source") == "none"
        )
        has_candidates = sum(
            1 for r in batch_rules if r.get("_candidates")
        )
        manifest_batches.append({
            "batch_id":            batch_id,
            "batch_no":            i,
            "doc_stem":            doc_stem,
            "document_name":       doc_name[:60],
            "rule_count":          len(batch_rules),
            "rules":               [r.get("rule_no","?") for r in batch_rules],
            "standalone_count":    standalone_count,
            "has_candidates_count": has_candidates,
            "file":                str(path),
        })

        log.info(
            f"  {batch_id}: {len(batch_rules)} rules "
            f"({has_candidates} with candidates, {standalone_count} standalone) "
            f"→ {path.name}"
        )

    return manifest_batches


# ─────────────────────────────────────────────────────────────────────────────
# WRITE MANIFEST
# ─────────────────────────────────────────────────────────────────────────────

def write_manifest(
    manifest_batches: List[Dict],
    source_files:     List[str],
    total_rules:      int,
    batch_size:       int,
    out_dir:          Path,
) -> str:
    manifest = {
        "generated_at":   datetime.now(timezone.utc).isoformat(),
        "pipeline_phase": "Phase 3 — Rules Batching",
        "total_rules":    total_rules,
        "total_batches":  len(manifest_batches),
        "rules_per_batch": batch_size,
        "source_documents": [Path(f).stem for f in source_files],
        "batches":        manifest_batches,
    }
    path = out_dir / "rule_batch_manifest.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    return str(path)


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description="Generate RULE_BATCH_NNN.json files for phase3_mapper.py."
    )

    # Input: rules
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--rules",
                     help="Single parsed rules JSON (rule_structure_v7.py output)")
    grp.add_argument("--rules-folder",
                     help="Folder of parsed rules JSONs")

    # Input: activities
    ap.add_argument("--activities", required=True,
                    help="companies_final.json / act_compliance_corrected.json")

    # Input: optional manifest
    ap.add_argument("--manifest", default=None,
                    help="batch_manifest.json — enables sibling section context")

    # Output
    ap.add_argument("--out-dir", default=DEFAULT_OUT_DIR,
                    help=f"Output directory (default: {DEFAULT_OUT_DIR})")
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                    help=f"Rules per batch (default: {DEFAULT_BATCH_SIZE})")
    ap.add_argument("--verbose", action="store_true")

    args = ap.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # ── Collect rule files ────────────────────────────────────────────────────
    if args.rules:
        rule_files = [args.rules]
    else:
        folder = args.rules_folder
        if not os.path.isdir(folder):
            log.error(f"Folder not found: {folder}"); sys.exit(1)
        rule_files = sorted(
            os.path.join(folder, f)
            for f in os.listdir(folder)
            if f.endswith(".json")
        )
        if not rule_files:
            log.error(f"No .json files in {folder}"); sys.exit(1)

    log.info(f"Rule files: {len(rule_files)}")

    # ── Load activities and manifest ──────────────────────────────────────────
    by_section, by_id, broken = load_activities(args.activities)
    s2b, b2s                  = load_manifest(args.manifest)

    # ── Load and annotate all rules ───────────────────────────────────────────
    log.info(f"\nLoading and annotating rules...")
    all_rules = load_all_rules(rule_files, by_section, s2b, b2s, broken)
    log.info(f"Total rules: {len(all_rules)}")

    # Summary
    standalone   = sum(1 for r in all_rules if r["_pool_source"] == "none")
    with_cands   = sum(1 for r in all_rules if r["_candidates"])
    doc_fallback = sum(1 for r in all_rules if r["_pool_source"] == "doc_refs")
    rule_direct  = sum(1 for r in all_rules if r["_pool_source"] == "rule_refs")
    log.info(
        f"  rule_refs: {rule_direct} | doc_refs: {doc_fallback} | "
        f"standalone: {standalone} | with candidates: {with_cands}"
    )

    # ── Pack into batches ─────────────────────────────────────────────────────
    log.info(f"\nPacking into batches of {args.batch_size}...")
    batches = pack_batches(all_rules, args.batch_size)
    log.info(f"Batches to write: {len(batches)}")

    # ── Write batch files ─────────────────────────────────────────────────────
    out_dir = Path(args.out_dir)
    log.info(f"\nWriting batch files → {out_dir}/")
    manifest_batches = write_batches(batches, out_dir)

    # ── Write manifest ────────────────────────────────────────────────────────
    manifest_path = write_manifest(
        manifest_batches=manifest_batches,
        source_files=rule_files,
        total_rules=len(all_rules),
        batch_size=args.batch_size,
        out_dir=out_dir,
    )

    # ── Summary ───────────────────────────────────────────────────────────────
    print()
    print("╔══════════════════════════════════════════════════════╗")
    print("║           RULE BATCHING SUMMARY                      ║")
    print("╠══════════════════════════════════════════════════════╣")
    print(f"║  Source documents    : {len(rule_files):<5}                        ║")
    print(f"║  Total rules         : {len(all_rules):<5}                        ║")
    print(f"║  Rules with candidates: {with_cands:<4}                        ║")
    print(f"║  Standalone rules    : {standalone:<5}                        ║")
    print(f"║  Batches created     : {len(batches):<5}                        ║")
    print(f"║  Rules per batch     : {args.batch_size:<5}                        ║")
    print("╠══════════════════════════════════════════════════════╣")
    print(f"║  Output  → {str(out_dir):<44}║")
    print(f"║  Manifest → {Path(manifest_path).name:<43}║")
    print("╚══════════════════════════════════════════════════════╝")
    print()
    print("Next step:")
    print(f"  python phase3_mapper.py \\")
    print(f"      --batches-dir {args.out_dir} \\")
    print(f"      --activities  {args.activities}")


if __name__ == "__main__":
    main()