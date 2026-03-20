"""
mapping_corrector.py
====================
Automated fix for mapping quality issues.

Fixes THREE problems:

  PROBLEM 1 — Multi-form rules mapped to only one activity
    Rule 11 has MGT-7 (all companies) + MGT-8 (listed companies)
    Manus mapped only to 92_CA_2 (MGT-8), missed 92_CA_4 (MGT-7)
    Fix: use KNOWN_FORM_MAPPINGS to find the correct activity per form
         and auto-apply enrichment

  PROBLEM 2 — Wrong mappings
    Rule mapped to wrong activity (e.g. Rule 14 -> 94_CA_2 not 92_CA_4)
    Fix: validate using KNOWN_FORM_MAPPINGS — if enrichment has form X
         but mapped activity is not the known activity for form X,
         move enrichment to the correct activity

  PROBLEM 3 — as_prescribed not resolved
    Many activities still have form_reference: as_prescribed
    Fix: use KNOWN_FORM_MAPPINGS to fill these in directly

Usage:
  python mapping_corrector.py
      --enriched_file  output/final_compliance_enriched.json
      --batches_dir    mapping_batches/
      --responses_dir  mapping_responses/
      --output_file    output/final_compliance_enriched.json
"""

import re
import os
import json
import argparse
from pathlib import Path
from copy import deepcopy


# ─────────────────────────────────────────────────────────────────────────────
# KNOWN FORM → ACTIVITY MAPPINGS
# Ground truth: which MCA form belongs to which compliance activity
# ─────────────────────────────────────────────────────────────────────────────

KNOWN_FORM_MAPPINGS = {
    # Annual Return
    "MGT-7":    {"section": "92",  "activity_id": "92_CA_4",  "description": "File annual return with Registrar"},
    "MGT-7A":   {"section": "92",  "activity_id": "92_CA_4",  "description": "File annual return (OPC/small company)"},
    "MGT-8":    {"section": "92",  "activity_id": "92_CA_2",  "description": "PCS certification of annual return"},
    "MGT-14":   {"section": "117", "activity_id": "117_CA_1", "description": "File resolutions/agreements with Registrar"},
    "MGT-15":   {"section": "121", "activity_id": "121_CA_1", "description": "Report on AGM"},

    # Financial Statements
    "AOC-4":     {"section": "137", "activity_id": "137_CA_1", "description": "File financial statements"},
    "AOC-4 CFS": {"section": "137", "activity_id": "137_CA_1", "description": "File consolidated financial statements"},
    "AOC-4 NBFC":{"section": "137", "activity_id": "137_CA_1", "description": "File financial statements — NBFC"},
    "AOC-2":     {"section": "134", "activity_id": "134_CA_2", "description": "Disclosure of related party transactions"},

    # Audit
    "ADT-1":    {"section": "139", "activity_id": "139_CA_1", "description": "Inform Registrar of auditor appointment"},
    "ADT-2":    {"section": "140", "activity_id": "140_CA_1", "description": "Application for removal of auditor"},
    "ADT-3":    {"section": "140", "activity_id": "140_CA_2", "description": "Notice of resignation by auditor"},
    "CRA-2":    {"section": "148", "activity_id": "148_CA_3", "description": "Inform appointment of cost auditor"},
    "CRA-4":    {"section": "148", "activity_id": "148_CA_4", "description": "File cost audit report"},

    # Directors
    "DIR-3":    {"section": "153", "activity_id": "153_CA_1", "description": "Application for DIN"},
    "DIR-6":    {"section": "154", "activity_id": "154_CA_1", "description": "Intimation of change in particulars"},
    "DIR-8":    {"section": "164", "activity_id": "164_CA_2", "description": "Disclosure of non-disqualification"},
    "DIR-9":    {"section": "164", "activity_id": "164_CA_3", "description": "Report of disqualification"},
    "DIR-11":   {"section": "168", "activity_id": "168_CA_1", "description": "Notice of resignation by director"},
    "DIR-12":   {"section": "170", "activity_id": "170_CA_1", "description": "Return of directors/KMP"},
    "MBP-1":    {"section": "184", "activity_id": "184_CA_1", "description": "Disclosure of interest by director"},

    # KMP / Managerial
    "MR-1":     {"section": "196", "activity_id": "196_CA_1", "description": "Return of appointment of MD/WTD/Manager"},
    "MR-2":     {"section": "196", "activity_id": "196_CA_2", "description": "Application for Central Govt approval"},

    # Share Capital
    "PAS-3":    {"section": "75",  "activity_id": "75_CA_1",  "description": "Return of allotment"},
    "PAS-6":    {"section": "29",  "activity_id": "29_CA_1",  "description": "Reconciliation of share capital audit"},
    "SH-7":     {"section": "64",  "activity_id": "64_CA_1",  "description": "Notice of alteration of share capital"},
    "SH-8":     {"section": "68",  "activity_id": "68_CA_1",  "description": "Letter of offer for buy-back"},
    "SH-11":    {"section": "68",  "activity_id": "68_CA_2",  "description": "Return in respect of buy-back"},

    # Charges
    "CHG-1":    {"section": "77",  "activity_id": "77_CA_1",  "description": "Application for registration of charge"},
    "CHG-4":    {"section": "82",  "activity_id": "82_CA_1",  "description": "Memorandum of satisfaction of charge"},
    "CHG-9":    {"section": "77",  "activity_id": "77_CA_2",  "description": "Application for registration of debenture charge"},

    # Incorporation
    "INC-22":   {"section": "12",  "activity_id": "12_CA_1",  "description": "Notice of situation of registered office"},
    "INC-28":   {"section": "13",  "activity_id": "13_CA_1",  "description": "Notice of special resolution — alteration"},
    "INC-22A":  {"section": "12",  "activity_id": "12_CA_2",  "description": "Active company tagging"},

    # CSR
    "CSR-2":    {"section": "135", "activity_id": "135_CA_1", "description": "Report on CSR"},

    # Deposits
    "DPT-3":    {"section": "73",  "activity_id": "73_CA_2",  "description": "File return of deposits with Registrar"},

    # Foreign Companies
    "FC-1":     {"section": "380", "activity_id": "380_CA_1", "description": "Documents of foreign company"},
    "FC-3":     {"section": "381", "activity_id": "381_CA_1", "description": "Annual accounts of foreign company"},
    "FC-4":     {"section": "384", "activity_id": "384_CA_1", "description": "Annual return of foreign company"},

    # Winding Up / Liquidation
    "GNL-2":    {"section": "92",  "activity_id": "92_CA_4",  "description": "Supplementary annual return"},

    # Annual return — preparation activity also gets MGT-7
    "MGT-7A":   {"section": "92",  "activity_id": "92_CA_1",  "description": "Prepare annual return (OPC/small)"},

    # Financial statements chain
    "AOC-4 XBRL":{"section": "137","activity_id": "137_CA_1", "description": "File XBRL financial statements"},
    "AOC-1":    {"section": "129", "activity_id": "129_CA_2", "description": "Statement of subsidiaries"},

    # Directors chain
    "DIR-6":    {"section": "154", "activity_id": "154_CA_1", "description": "Intimation of change in DIN particulars"},
    "DIR-9":    {"section": "164", "activity_id": "164_CA_3", "description": "Report of director disqualification"},
    "DIR-11":   {"section": "168", "activity_id": "168_CA_1", "description": "Notice of director resignation"},

    # Share capital
    "SH-8":     {"section": "68",  "activity_id": "68_CA_1",  "description": "Letter of offer for buy-back"},
    "SH-11":    {"section": "68",  "activity_id": "68_CA_2",  "description": "Return in respect of buy-back"},
    "PAS-6":    {"section": "29",  "activity_id": "29_CA_1",  "description": "Reconciliation of share capital audit"},

    # CSR
    "CSR-2":    {"section": "135", "activity_id": "135_CA_2", "description": "Form for CSR report"},

    # Resolutions and AGM
    "MGT-15":   {"section": "121", "activity_id": "121_CA_1", "description": "Report on AGM"},

    # Registered office
    "INC-22A":  {"section": "12",  "activity_id": "12_CA_2",  "description": "Active company tagging"},

    # KMP and managerial
    "MR-2":     {"section": "196", "activity_id": "196_CA_2", "description": "Application for Central Govt approval for MD"},

    # Charges
    "CHG-9":    {"section": "77",  "activity_id": "77_CA_2",  "description": "Registration of debenture charge"},

    # Winding up
    "WIN-1":    {"section": "270", "activity_id": "270_CA_1", "description": "Application for voluntary winding up"},
}


# ─────────────────────────────────────────────────────────────────────────────
# EXTRACT FORM REFERENCES FROM RULE TEXT
# ─────────────────────────────────────────────────────────────────────────────

def extract_forms_from_text(text: str) -> list:
    """
    Extract all MCA form references from rule text.
    Handles: Form MGT-7, Form No. MGT.8, e-Form LEAP-1, Form-A etc.
    """
    forms = []

    # Pattern: Form MGT-7, Form No. MGT.8, Form No MGT-14
    for m in re.finditer(
        r'\bForm[s]?\s+(?:No\.?\s+)?([A-Z]{2,4}[-\.]?\d+[A-Z]?(?:\s+CFS|NBFC)?)',
        text, re.IGNORECASE
    ):
        f = m.group(1).upper().strip()
        f = f.replace('.', '-')  # normalise MGT.8 → MGT-8
        forms.append(f)

    # Pattern: e-Form LEAP-1
    for m in re.finditer(r'e-Form\s+([A-Z]{2,6}-?\d+[A-Z]?)', text, re.IGNORECASE):
        forms.append(m.group(1).upper())

    # Pattern: Form-A, Form-B (Rules forms)
    for m in re.finditer(r'\bForm[-–]\s*([A-Z]{1,3})\b', text):
        forms.append(f"Form-{m.group(1)}")

    return list(dict.fromkeys(forms))  # deduplicate preserving order


# ─────────────────────────────────────────────────────────────────────────────
# BUILD ACTIVITY INDEX
# ─────────────────────────────────────────────────────────────────────────────

def build_activity_index(act_data: dict) -> dict:
    """Returns {activity_id: activity_dict}"""
    index = {}
    for sec in act_data.get("sections", []):
        for act in sec.get("compliance_activities", []):
            aid = act.get("activity_id")
            if aid:
                index[aid] = act
    return index


# ─────────────────────────────────────────────────────────────────────────────
# APPLY ENRICHMENT TO ACTIVITY
# ─────────────────────────────────────────────────────────────────────────────

def apply_enrichment_to_activity(activity: dict, enrichment_block: dict,
                                  form_no: str, rule_no: str,
                                  document: str, source: str) -> bool:
    """
    Apply enrichment to an activity.
    Returns True if enrichment was applied, False if already enriched.
    """
    # Check if already enriched with this form
    for existing in activity.get("rules_enrichment", []):
        if existing.get("form_no") == form_no:
            return False  # already have this form

    # Update form_reference if still as_prescribed or null
    fr = activity.get("form_reference")
    if not fr or (isinstance(fr, dict) and
                  fr.get("form_no") in ("as_prescribed", None)):
        activity["form_reference"] = {
            "form_no":     form_no,
            "filing_mode": enrichment_block.get("filing_mode", "electronic"),
        }

    # Add enrichment block
    new_enrichment = {
        "rule_no":           rule_no,
        "document":          document,
        "confidence":        "high",
        "form_no":           form_no,
        "filing_mode":       enrichment_block.get("filing_mode"),
        "deadline_days":     enrichment_block.get("deadline_days"),
        "deadline_text":     enrichment_block.get("deadline_text"),
        "deadline_basis":    enrichment_block.get("deadline_basis"),
        "deadline_source":   "Rules",
        "signatories":       enrichment_block.get("signatories", []),
        "attachments":       enrichment_block.get("attachments", []),
        "procedure_steps":   enrichment_block.get("procedure_steps", []),
        "fee_amount":        enrichment_block.get("fee_amount"),
        "fee_payer":         enrichment_block.get("fee_payer"),
        "applicable_to_override": enrichment_block.get("applicable_to_override"),
        "exemptions":        enrichment_block.get("exemptions", []),
        "dependencies_revealed": enrichment_block.get("dependencies_revealed", []),
        "creates_variant":   enrichment_block.get("creates_variant", False),
        "_source":           source,
    }

    activity.setdefault("rules_enrichment", []).append(new_enrichment)
    activity.setdefault("rules_reference", []).append({
        "rule_no": rule_no, "document": document
    })
    activity.setdefault("data_completeness", {})["rules_enriched"] = True
    return True


# ─────────────────────────────────────────────────────────────────────────────
# FIX 1 — APPLY KNOWN FORM MAPPINGS
# ─────────────────────────────────────────────────────────────────────────────

def fix_known_form_mappings(act_data: dict, batches_dir: Path,
                             responses_dir: Path) -> dict:
    """
    Scan all batch+response pairs.
    For each rule that has form_references[], check KNOWN_FORM_MAPPINGS.
    Apply enrichment to the correct activity even if Manus missed it.
    """
    activity_index = build_activity_index(act_data)
    stats = {"fixed": 0, "already_correct": 0, "form_not_in_known": 0}
    log   = []

    # Pair batch files with response files
    batch_files = sorted(batches_dir.glob("BATCH_*.json"))
    print(f"  Scanning {len(batch_files)} batch files...")

    for batch_file in batch_files:
        resp_file = responses_dir / batch_file.name
        if not resp_file.exists():
            continue

        with open(batch_file,  encoding="utf-8") as f:
            batch = json.load(f)
        with open(resp_file,   encoding="utf-8") as f:
            resp  = json.load(f)

        if resp.get("result") != "confirmed":
            continue

        rule_no  = str(batch.get("rule_no",  resp.get("rule_no", "?")))
        document = batch.get("document", resp.get("document", ""))
        rule_text = batch.get("rule", {}).get("full_text", "")
        form_refs  = batch.get("rule", {}).get("form_references", [])

        # Also extract from rule text
        text_forms = extract_forms_from_text(rule_text)
        all_forms  = list(dict.fromkeys(form_refs + text_forms))

        for form in all_forms:
            # Normalise form name
            form_key = form.upper().replace(" ", "-").replace(".", "-")
            # Try exact match first, then prefix match
            mapping = KNOWN_FORM_MAPPINGS.get(form_key)
            if not mapping:
                # Try without suffix (MGT-7A → MGT-7)
                base = re.sub(r'[A-Z]$', '', form_key)
                mapping = KNOWN_FORM_MAPPINGS.get(base)
            if not mapping:
                stats["form_not_in_known"] += 1
                continue

            target_id = mapping["activity_id"]
            activity  = activity_index.get(target_id)
            if not activity:
                continue

            # Get enrichment from the Manus response (first maps_to)
            enrichment = {}
            for mt in resp.get("maps_to", []):
                if mt.get("enrichment"):
                    enrichment = mt["enrichment"].copy()
                    break

            # Override form_no with the specific form we matched
            enrichment["form_no"] = form

            applied = apply_enrichment_to_activity(
                activity, enrichment, form,
                rule_no, document,
                f"auto_form_mapping:{batch_file.stem}"
            )

            if applied:
                stats["fixed"] += 1
                log.append({
                    "batch": batch_file.stem,
                    "rule":  rule_no,
                    "form":  form,
                    "target_activity": target_id,
                    "action": "enrichment_applied",
                })
                print(f"  FIXED: Rule {rule_no} form={form} → {target_id}")
            else:
                stats["already_correct"] += 1

    print(f"  Fixed: {stats['fixed']}  Already correct: {stats['already_correct']}  "
          f"Forms not in known list: {stats['form_not_in_known']}")
    return log


# ─────────────────────────────────────────────────────────────────────────────
# FIX 2 — RESOLVE as_prescribed USING KNOWN FORMS
# ─────────────────────────────────────────────────────────────────────────────

def fix_as_prescribed(act_data: dict) -> dict:
    """
    For activities with form_reference: as_prescribed,
    check if KNOWN_FORM_MAPPINGS has an entry for this activity.
    If yes, set the real form number.
    """
    # Build reverse lookup: activity_id -> form_no
    activity_to_form = {}
    for form_no, mapping in KNOWN_FORM_MAPPINGS.items():
        aid = mapping["activity_id"]
        if aid not in activity_to_form:
            activity_to_form[aid] = form_no

    stats = {"fixed": 0, "not_in_known": 0}
    log   = []

    for sec in act_data.get("sections", []):
        for act in sec.get("compliance_activities", []):
            aid = act.get("activity_id")
            fr  = act.get("form_reference")

            # Only fix as_prescribed — don't touch null or already resolved
            if not (isinstance(fr, dict) and
                    fr.get("form_no") == "as_prescribed"):
                continue

            form_no = activity_to_form.get(aid)
            if not form_no:
                stats["not_in_known"] += 1
                continue

            act["form_reference"] = {
                "form_no":     form_no,
                "filing_mode": "electronic",
            }
            act.setdefault("data_completeness", {})["form_resolved"] = True
            stats["fixed"] += 1
            log.append({"activity_id": aid, "form_no": form_no,
                         "action": "as_prescribed_resolved"})
            print(f"  RESOLVED: {aid} → {form_no}")

    print(f"  Resolved: {stats['fixed']}  Not in known list: {stats['not_in_known']}")
    return log


# ─────────────────────────────────────────────────────────────────────────────
# FIX 3 — VALIDATE AND FLAG SUSPICIOUS MAPPINGS
# ─────────────────────────────────────────────────────────────────────────────

def validate_mappings(act_data: dict, responses_dir: Path) -> list:
    """
    Validate all confirmed mappings.
    Flag cases where:
      - Enrichment has a known form but it belongs to a different activity
      - Mapped activity has no relationship to the rule's sections
    """
    activity_index = build_activity_index(act_data)

    # Reverse lookup: form_no -> expected activity_id
    form_to_expected = {f: m["activity_id"]
                        for f, m in KNOWN_FORM_MAPPINGS.items()}

    suspicious = []

    for resp_file in sorted(responses_dir.glob("*.json")):
        if any(x in resp_file.stem for x in ("_raw","_block","new_activities")):
            continue
        with open(resp_file, encoding="utf-8") as f:
            resp = json.load(f)

        if resp.get("result") != "confirmed":
            continue

        rule_no = str(resp.get("rule_no", "?"))
        doc     = resp.get("document", "")[:50]

        for mt in resp.get("maps_to", []):
            mapped_id  = mt.get("activity_id", "")
            enrichment = mt.get("enrichment", {})
            form_no    = enrichment.get("form_no")

            if not form_no or form_no in ("as_prescribed", "null", None):
                continue

            # Check if this form belongs to a different activity
            form_key  = str(form_no).upper().replace(" ","-").replace(".","-")
            expected  = form_to_expected.get(form_key)
            if expected and expected != mapped_id:
                suspicious.append({
                    "batch":          resp_file.stem,
                    "rule_no":        rule_no,
                    "document":       doc,
                    "mapped_to":      mapped_id,
                    "form_no":        form_no,
                    "correct_target": expected,
                    "issue": f"Form {form_no} belongs to {expected} not {mapped_id}",
                })

    if suspicious:
        print(f"  Suspicious mappings: {len(suspicious)}")
        for s in suspicious[:10]:
            print(f"    Rule {s['rule_no']}: form={s['form_no']} "
                  f"mapped={s['mapped_to']} should_be={s['correct_target']}")
    else:
        print("  No suspicious mappings found")

    return suspicious


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(
        description="Auto-correct mapping quality issues"
    )
    p.add_argument("--enriched_file", type=Path, required=True,
                   help="act_compliance_enriched.json or final_compliance_enriched.json")
    p.add_argument("--batches_dir",   type=Path, required=True,
                   help="Folder containing BATCH_*.json files")
    p.add_argument("--responses_dir", type=Path, required=True,
                   help="Folder containing Manus response files")
    p.add_argument("--output_file",   type=Path,
                   help="Output file (default: overwrites input)")
    p.add_argument("--safe-only", action="store_true",
                   help="Only run Fix 2 (resolve as_prescribed) and Fix 3 (validate). "
                        "Skip Fix 1 (auto-apply enrichment from batch files). "
                        "Safest option for first run.")
    args = p.parse_args()

    output_file = args.output_file or args.enriched_file

    print("=" * 60)
    print("MAPPING CORRECTOR")
    print("=" * 60)

    with open(args.enriched_file, encoding="utf-8") as f:
        act_data = json.load(f)

    total_before = sum(
        1 for sec in act_data.get("sections", [])
        for act in sec.get("compliance_activities", [])
        if act.get("data_completeness", {}).get("rules_enriched")
    )
    print(f"Activities enriched before: {total_before}")
    print()

    # Fix 1: Apply known form mappings from batch+response files
    if args.safe_only:
        print("FIX 1 — Skipped (--safe-only mode)")
        fix1_log = []
        print()
    else:
        print("FIX 1 — Applying known form mappings...")
        fix1_log = fix_known_form_mappings(
            act_data, args.batches_dir, args.responses_dir
        )
        print()

    # Fix 2: Resolve as_prescribed using known forms
    print("FIX 2 — Resolving as_prescribed forms...")
    fix2_log = fix_as_prescribed(act_data)
    print()

    # Fix 3: Validate and flag suspicious mappings
    print("FIX 3 — Validating confirmed mappings...")
    suspicious = validate_mappings(act_data, args.responses_dir)
    print()

    # Stats after fixes
    total_after = sum(
        1 for sec in act_data.get("sections", [])
        for act in sec.get("compliance_activities", [])
        if act.get("data_completeness", {}).get("rules_enriched")
    )

    forms_resolved = sum(
        1 for sec in act_data.get("sections", [])
        for act in sec.get("compliance_activities", [])
        if isinstance(act.get("form_reference"), dict)
        and act["form_reference"].get("form_no") not in
            ("as_prescribed", None)
    )

    print("=" * 60)
    print("RESULTS")
    print("=" * 60)
    print(f"Activities enriched:  {total_before} → {total_after} "
          f"(+{total_after - total_before})")
    print(f"Forms resolved:       {forms_resolved}")
    print(f"Form fixes applied:   {len(fix1_log)}")
    print(f"as_prescribed fixed:  {len(fix2_log)}")
    print(f"Suspicious mappings:  {len(suspicious)} (review manually)")
    print()

    # Save correction log
    log_path = output_file.parent / "correction_log.json"
    with open(log_path, "w", encoding="utf-8") as f:
        json.dump({
            "form_fixes":    fix1_log,
            "form_resolved": fix2_log,
            "suspicious":    suspicious,
        }, f, indent=2, ensure_ascii=False)
    print(f"Correction log: {log_path}")

    # Save output
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(act_data, f, indent=2, ensure_ascii=False)
    print(f"Output saved:   {output_file}")
    print("=" * 60)


if __name__ == "__main__":
    main()