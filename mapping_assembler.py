"""
mapping_assembler.py
====================
STEP 1 of final assembly.

Reads all Manus mapping responses from mapping_responses/ and:

  For "confirmed" responses:
    - Finds matched activity in act_compliance.json
    - Merges enrichment (form, deadline, procedure, signatories etc.)
    - Adds rules_reference and data_completeness flags

  For "new_activity" responses:
    - Assigns clean IDs: 247_RU_1, 247_RU_2 etc.
    - Resolves text rule references to activity IDs
    - Adds as new activities under their section

  For "no_match" responses:
    - Logs them (no changes to activities)

  Handles BOTH old response format (depends_on as text)
  AND new response format (depends_on_rules as list)

Usage:
  python mapping_assembler.py
      --act_file      output/final_compliance_20260319_073216.json
      --responses_dir mapping_responses/
      --output_file   output/act_compliance_enriched.json
"""

import os
import re
import json
import argparse
from pathlib import Path
from collections import defaultdict


# ─────────────────────────────────────────────────────────────────────────────
# LOAD AND INDEX ACT DATA
# ─────────────────────────────────────────────────────────────────────────────

def load_act_data(act_file: Path) -> tuple:
    """
    Load act compliance JSON.
    Returns (act_data dict, activity_index {activity_id: activity},
             section_index {section_no: section})
    """
    with open(act_file, encoding="utf-8") as f:
        act_data = json.load(f)

    activity_index = {}
    section_index  = {}

    for sec in act_data.get("sections", []):
        sno = sec.get("section_no", "")
        section_index[sno] = sec
        for act in sec.get("compliance_activities", []):
            activity_index[act["activity_id"]] = act

    print(f"Act loaded: {len(section_index)} sections, "
          f"{len(activity_index)} activities")
    return act_data, activity_index, section_index


# ─────────────────────────────────────────────────────────────────────────────
# LOAD RESPONSES
# ─────────────────────────────────────────────────────────────────────────────

def load_responses(responses_dir: Path) -> list:
    """
    Load all Manus response JSON files.
    Skips _raw and _block files.
    """
    responses = []
    skipped   = 0

    for f in sorted(responses_dir.glob("*.json")):
        if any(x in f.stem for x in ("_raw", "_block")):
            skipped += 1
            continue
        try:
            with open(f, encoding="utf-8") as fp:
                r = json.load(fp)
            if isinstance(r, dict) and "result" in r:
                responses.append(r)
            else:
                skipped += 1
        except Exception as e:
            print(f"  WARNING: Could not load {f.name}: {e}")
            skipped += 1

    print(f"Responses loaded: {len(responses)} valid, {skipped} skipped")
    return responses


# ─────────────────────────────────────────────────────────────────────────────
# BUILD RULE-TO-ACTIVITY LOOKUP
# (needed for dependency resolution)
# ─────────────────────────────────────────────────────────────────────────────

def build_rule_lookup(responses: list) -> dict:
    """
    Build a lookup: (doc_prefix, rule_no) -> activity_id
    For new_activities that have been assigned IDs.
    Built after ID assignment in process_new_activities().
    """
    lookup = {}
    for r in responses:
        if r.get("result") == "new_activity":
            na = r.get("new_activity", {})
            aid = na.get("activity_id")
            if aid and aid != "null":
                doc = r.get("document", "")[:30]
                rule_no = str(r.get("rule_no", ""))
                lookup[(doc, rule_no)] = aid
                lookup[rule_no] = aid  # also by rule_no alone
    return lookup


# ─────────────────────────────────────────────────────────────────────────────
# EXTRACT RULE NUMBER REFERENCES FROM TEXT
# ─────────────────────────────────────────────────────────────────────────────

def extract_rule_nos(deps: list) -> list:
    """
    Extract rule numbers from dependency references.
    Handles both formats:
      Old: ["Rule 4", "Rule 5", "Eligibility under Rule 3"]
      New: ["rule_3", "rule_4"]
    Returns list of rule number strings: ["3", "4", "5"]
    """
    rule_nos = []
    for dep in deps:
        dep_str = str(dep)
        # New format: rule_4, rule_7A
        if dep_str.startswith("rule_"):
            rule_nos.append(dep_str.replace("rule_", ""))
        else:
            # Old format: "Rule 4", "Rule 7A", "under Rule 6"
            matches = re.findall(r'[Rr]ule\s+(\w+)', dep_str)
            rule_nos.extend(matches)
    return rule_nos


# ─────────────────────────────────────────────────────────────────────────────
# PROCESS CONFIRMED MAPPINGS
# ─────────────────────────────────────────────────────────────────────────────

def apply_enrichment(activity: dict, enrichment: dict,
                     rule_no: str, document: str,
                     confidence: str) -> dict:
    """
    Merge enrichment from a Rules response into an Act activity.
    Only overwrites null/empty fields — never overwrites existing data.
    """
    # Resolve form_reference
    if enrichment.get("form_no") and enrichment["form_no"] != "null":
        if not activity.get("form_reference") or \
           (isinstance(activity.get("form_reference"), dict) and
            activity["form_reference"].get("form_no") == "as_prescribed"):
            activity["form_reference"] = {
                "form_no":     enrichment["form_no"],
                "filing_mode": enrichment.get("filing_mode"),
            }

    # Deadline — only fill if act has none
    if enrichment.get("deadline_days") and not activity.get("deadline_days"):
        activity["deadline_days"]   = enrichment["deadline_days"]
        activity["deadline_text"]   = enrichment.get("deadline_text",
                                                      activity.get("deadline_text"))
        activity["deadline_source"] = "Rules"
        activity["deadline_basis"]  = enrichment.get("deadline_basis")

    # Add rules enrichment block
    if "rules_enrichment" not in activity:
        activity["rules_enrichment"] = []

    activity["rules_enrichment"].append({
        "rule_no":            rule_no,
        "document":           document,
        "confidence":         confidence,
        "form_no":            enrichment.get("form_no"),
        "filing_mode":        enrichment.get("filing_mode"),
        "deadline_days":      enrichment.get("deadline_days"),
        "deadline_text":      enrichment.get("deadline_text"),
        "deadline_basis":     enrichment.get("deadline_basis"),
        "deadline_source":    enrichment.get("deadline_source", "Rules"),
        "signatories":        enrichment.get("signatories", []),
        "attachments":        enrichment.get("attachments", []),
        "procedure_steps":    enrichment.get("procedure_steps", []),
        "fee_amount":         enrichment.get("fee_amount"),
        "fee_payer":          enrichment.get("fee_payer"),
        "applicable_to_override": enrichment.get("applicable_to_override"),
        "exemptions":         enrichment.get("exemptions", []),
        "dependencies_revealed": enrichment.get("dependencies_revealed", []),
        "creates_variant":    enrichment.get("creates_variant", False),
    })

    # Add rules_reference
    if "rules_reference" not in activity:
        activity["rules_reference"] = []
    activity["rules_reference"].append({
        "rule_no":  rule_no,
        "document": document,
    })

    # data_completeness
    if "data_completeness" not in activity:
        activity["data_completeness"] = {}
    activity["data_completeness"]["rules_enriched"] = True
    activity["data_completeness"]["act_extracted"]  = True

    return activity


def process_confirmed(responses: list, activity_index: dict) -> dict:
    """
    Apply enrichment from all confirmed responses.
    Returns stats dict.
    """
    stats = {"total": 0, "enriched": 0, "not_found": 0, "skipped_low": 0}

    for r in responses:
        if r.get("result") != "confirmed":
            continue

        rule_no  = str(r.get("rule_no", ""))
        document = r.get("document", "")

        for mapping in r.get("maps_to", []):
            stats["total"] += 1
            aid        = mapping.get("activity_id")
            confidence = mapping.get("confidence", "medium")
            enrichment = mapping.get("enrichment", {})

            # Skip low confidence — flag for review instead
            if confidence == "low":
                stats["skipped_low"] += 1
                continue

            activity = activity_index.get(aid)
            if not activity:
                stats["not_found"] += 1
                print(f"  WARNING: Activity {aid} not found "
                      f"(rule {rule_no})")
                continue

            apply_enrichment(activity, enrichment, rule_no,
                             document, confidence)
            stats["enriched"] += 1

    return stats


# ─────────────────────────────────────────────────────────────────────────────
# PROCESS NEW ACTIVITIES
# ─────────────────────────────────────────────────────────────────────────────

def assign_activity_ids(responses: list) -> dict:
    """
    Assign clean IDs to all new_activity responses.
    Format: {section_no}_RU_{sequence}
    e.g. 247_RU_1, 247_RU_2, 23_RU_1

    Returns: {(doc_prefix, rule_no): new_activity_id}
    """
    # Count per section to assign sequences
    section_counters = defaultdict(int)
    rule_to_aid      = {}

    # Sort responses to assign IDs consistently (by document + rule_no)
    new_act_responses = [
        r for r in responses if r.get("result") == "new_activity"
        and r.get("new_activity")
    ]
    new_act_responses.sort(key=lambda x: (
        x.get("document", ""),
        str(x.get("rule_no", ""))
    ))

    for r in new_act_responses:
        na = r.get("new_activity", {})
        # Guard: Manus sometimes returns new_activity as a list or string
        if not isinstance(na, dict):
            na = {}
        rule_no  = str(r.get("rule_no", ""))
        doc      = r.get("document", "")
        auth_sec = na.get("authorising_section", "0")

        # Clean auth_sec
        auth_sec = str(auth_sec).strip()
        if not auth_sec or auth_sec == "None":
            auth_sec = "0"

        section_counters[auth_sec] += 1
        new_id = f"{auth_sec}_RU_{section_counters[auth_sec]}"

        # Store the ID back into the response
        na["activity_id"] = new_id
        key = (doc[:30], rule_no)
        rule_to_aid[key]  = new_id
        rule_to_aid[rule_no] = new_id  # also by rule_no alone

    print(f"New activity IDs assigned: {len(rule_to_aid)//2} activities")
    return rule_to_aid


def resolve_dependencies(deps: list, rule_to_aid: dict,
                          activity_index: dict) -> list:
    """
    Convert text rule references to actual activity IDs.
    e.g. ["Rule 4", "rule_3"] → ["247_RU_1", "247_RU_2"]
    """
    resolved = []
    rule_nos  = extract_rule_nos(deps)
    for rno in rule_nos:
        aid = rule_to_aid.get(rno)
        if aid and aid in activity_index:
            resolved.append(aid)
        elif aid:
            resolved.append(aid)  # will be in index after all new acts added
    return resolved


def process_new_activities(responses: list, section_index: dict,
                            activity_index: dict,
                            rule_to_aid: dict) -> dict:
    """
    Add all new_activity objects to their sections.
    Returns stats dict.
    """
    stats = {"total": 0, "added": 0, "no_section": 0}

    for r in responses:
        if r.get("result") != "new_activity":
            continue

        na = r.get("new_activity")
        if not na:
            continue
        # Guard: skip if not a proper dict
        if not isinstance(na, dict):
            print(f"  WARNING: new_activity is {type(na).__name__} "
                  f"for rule {r.get('rule_no')} — skipping")
            continue

        stats["total"] += 1

        auth_sec = str(na.get("authorising_section", "")).strip()
        aid      = na.get("activity_id")

        if not aid or aid in ("null", "None", None):
            print(f"  WARNING: No activity_id for rule {r.get('rule_no')}")
            continue

        # Get or create depends_on/enables as actual IDs
        # Handle both old format (text refs) and new format (rule_ refs)
        raw_deps    = na.get("depends_on_rules",
                             na.get("depends_on", []))
        raw_enables = na.get("enables_rules",
                             na.get("enables", []))

        depends_on = resolve_dependencies(raw_deps,    rule_to_aid, activity_index)
        enables    = resolve_dependencies(raw_enables, rule_to_aid, activity_index)

        # Build clean activity object matching Act activity schema
        clean_activity = {
            "activity_id":        aid,
            "activity_title":     na.get("activity_title", ""),
            "action_type":        na.get("action_type", ""),
            "compliance_type":    na.get("compliance_type", "event_based"),
            "obligated_party":    na.get("obligated_party", ""),
            "applicable_to":      na.get("applicable_to", ""),
            "deadline_text":      na.get("deadline_text"),
            "deadline_days":      na.get("deadline_days"),
            "deadline_source":    "Rules",
            "frequency":          na.get("frequency", na.get("compliance_type")),
            "schedule_anchor":    na.get("schedule_anchor"),
            "authority":          na.get("authority"),
            "form_reference":     na.get("form_reference"),
            "events":             na.get("events"),
            "event_type":         na.get("event_type", "unscheduled"),
            "depends_on":         depends_on,
            "enables":            enables,
            "urgency_level":      na.get("urgency_level", "medium"),
            "exceptions":         na.get("exceptions", []),
            "obligation_text":    na.get("obligation_text", ""),
            "plain_language_summary": na.get("plain_language_summary", ""),
            "specific_actions":   na.get("specific_actions", []),
            "dependency_explanation": na.get("dependency_explanation", ""),
            "source":             "rules",
            "source_rule":        str(na.get("source_rule", r.get("rule_no", ""))),
            "source_document":    na.get("source_document", r.get("document", "")),
            "authorising_section": auth_sec,
            "jurisdiction":       r.get("jurisdiction", na.get("jurisdiction", "central")),
            "state_name":         r.get("state_name", na.get("state_name")),
            "data_completeness": {
                "act_extracted":  False,
                "rules_enriched": True,
            }
        }

        # Add to section
        if auth_sec in section_index:
            section_index[auth_sec].setdefault(
                "compliance_activities", []
            ).append(clean_activity)
        else:
            # Section not yet extracted — create minimal section entry
            section_index[auth_sec] = {
                "section_no":           auth_sec,
                "title":                f"Section {auth_sec}",
                "chapter_no":           None,
                "chapter_title":        None,
                "compliance_activities": [clean_activity],
                "note": "Section not yet extracted from Act — activities from Rules only"
            }
            stats["no_section"] += 1

        # Add to activity_index for dependency resolution
        activity_index[aid] = clean_activity
        stats["added"] += 1

    return stats


# ─────────────────────────────────────────────────────────────────────────────
# COLLECT NO-MATCH LOG
# ─────────────────────────────────────────────────────────────────────────────

def collect_no_match_log(responses: list) -> list:
    log = []
    for r in responses:
        if r.get("result") == "no_match":
            log.append({
                "batch_id":        r.get("batch_id"),
                "rule_no":         r.get("rule_no"),
                "document":        r.get("document"),
                "no_match_reason": r.get("no_match_reason"),
            })
    return log


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(
        description="Assemble mapping responses into enriched act compliance JSON"
    )
    p.add_argument("--act_file",      type=Path, required=True,
                   help="act_compliance_corrected.json")
    p.add_argument("--responses_dir", type=Path, required=True,
                   help="Folder of Manus mapping response JSON files")
    p.add_argument("--output_file",   type=Path,
                   default=Path("output/act_compliance_enriched.json"),
                   help="Output file path")
    args = p.parse_args()

    args.output_file.parent.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    print("MAPPING ASSEMBLER")
    print("=" * 60)

    # Load data
    act_data, activity_index, section_index = load_act_data(args.act_file)
    responses = load_responses(args.responses_dir)

    # Count by result type
    by_result = {}
    for r in responses:
        key = r.get("result", "unknown")
        by_result[key] = by_result.get(key, 0) + 1
    print(f"Response types: {by_result}")
    print()

    # Step 1: Assign IDs to new activities
    print("Step 1: Assigning IDs to new activities...")
    rule_to_aid = assign_activity_ids(responses)

    # Step 2: Process confirmed (enrich existing activities)
    print("Step 2: Applying enrichment to confirmed activities...")
    confirmed_stats = process_confirmed(responses, activity_index)
    print(f"  Total mappings: {confirmed_stats['total']}")
    print(f"  Enriched:       {confirmed_stats['enriched']}")
    print(f"  Not found:      {confirmed_stats['not_found']}")
    print(f"  Skipped (low):  {confirmed_stats['skipped_low']}")

    # Step 3: Process new activities
    print("Step 3: Adding new Rules-only activities...")
    new_stats = process_new_activities(
        responses, section_index, activity_index, rule_to_aid
    )
    print(f"  Total:          {new_stats['total']}")
    print(f"  Added:          {new_stats['added']}")
    print(f"  New sections:   {new_stats['no_section']}")

    # Step 4: Collect no-match log
    no_match_log = collect_no_match_log(responses)
    print(f"Step 4: No-match rules: {len(no_match_log)}")

    # Save output
    act_data["mapping_assembly"] = {
        "confirmed_enriched":  confirmed_stats["enriched"],
        "new_activities_added": new_stats["added"],
        "no_match_rules":      len(no_match_log),
        "no_match_log":        no_match_log,
    }

    with open(args.output_file, "w", encoding="utf-8") as f:
        json.dump(act_data, f, indent=2, ensure_ascii=False)

    print()
    print("=" * 60)
    print(f"Output saved: {args.output_file}")
    total_acts = sum(
        len(sec.get("compliance_activities", []))
        for sec in act_data.get("sections", [])
    )
    print(f"Total activities in output: {total_acts}")
    print("=" * 60)


if __name__ == "__main__":
    main()