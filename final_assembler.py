"""
final_assembler.py
==================
STEP 3 of final assembly — the last script.

Reads act_compliance_chained.json and produces the final
clean output file ready for the compliance register.

What it does:
  - Applies final schema structure
  - Adds version_no, is_current, effective_from fields
  - Sets data_completeness flags on every activity
  - Produces final_compliance_enriched.json
  - Produces summary_report.json (coverage stats)

Usage:
  python final_assembler.py
      --chained_file  output/act_compliance_chained.json
      --output_file   output/final_compliance_enriched.json
"""

import json
import argparse
from pathlib import Path
from datetime import datetime


# ─────────────────────────────────────────────────────────────────────────────
# FINALISE EACH ACTIVITY
# ─────────────────────────────────────────────────────────────────────────────

def finalise_activity(act: dict) -> dict:
    """
    Apply final schema fields to every activity.
    Adds versioning, completeness flags, plain_language if missing.
    """
    # data_completeness — ensure all flags are set
    dc = act.setdefault("data_completeness", {})
    dc.setdefault("act_extracted",  True)
    dc.setdefault("rules_enriched", False)
    dc.setdefault("chain_built",    False)
    dc.setdefault("ss_enriched",    False)   # Secretarial Standards (Phase 6)
    dc.setdefault("reg_enriched",   False)   # Regulations (Phase 7)

    # Versioning
    act.setdefault("version_no",        1)
    act.setdefault("is_current",        True)
    act.setdefault("effective_from",    None)
    act.setdefault("effective_to",      None)
    act.setdefault("amendment_history", [])

    # Source
    source = act.get("source", "act")
    act["source"] = source

    # Chain fields — default if chain_builder not run
    act.setdefault("full_upstream_chain",   [])
    act.setdefault("full_downstream_chain", [])
    act.setdefault("chain_depth",           0)
    act.setdefault("dependency_status",     "unknown")

    # rules_enrichment — default empty
    act.setdefault("rules_enrichment", [])
    act.setdefault("rules_reference",  [])

    # plain_language_summary — from rules enrichment if missing
    if not act.get("plain_language_summary"):
        act["plain_language_summary"] = None

    return act


# ─────────────────────────────────────────────────────────────────────────────
# COMPUTE COVERAGE STATS
# ─────────────────────────────────────────────────────────────────────────────

def compute_stats(act_data: dict) -> dict:
    """
    Compute coverage statistics for the summary report.
    """
    total          = 0
    rules_enriched = 0
    chain_built    = 0
    has_form       = 0
    has_deadline   = 0
    has_procedure  = 0
    rules_only     = 0
    by_section     = {}
    by_party       = {}
    by_jurisdiction = {"central": 0, "state": 0, "unknown": 0}

    for sec in act_data.get("sections", []):
        acts = sec.get("compliance_activities", [])
        sno  = sec.get("section_no", "?")
        if acts:
            by_section[sno] = len(acts)

        for act in acts:
            total += 1
            dc = act.get("data_completeness", {})

            if dc.get("rules_enriched"):
                rules_enriched += 1
            if dc.get("chain_built"):
                chain_built += 1

            # Form coverage
            fr = act.get("form_reference")
            if fr and isinstance(fr, dict) and fr.get("form_no") \
               and fr["form_no"] != "as_prescribed":
                has_form += 1

            # Deadline coverage
            if act.get("deadline_days"):
                has_deadline += 1

            # Procedure coverage
            re_list = act.get("rules_enrichment", [])
            for re in re_list:
                if re.get("procedure_steps"):
                    has_procedure += 1
                    break

            # Rules-only activities
            if act.get("source") == "rules":
                rules_only += 1

            # By party
            party = act.get("obligated_party", "unknown")
            by_party[party] = by_party.get(party, 0) + 1

            # Jurisdiction
            jur = act.get("jurisdiction", "unknown")
            by_jurisdiction[jur] = by_jurisdiction.get(jur, 0) + 1

    pct = lambda n: f"{n/total*100:.1f}%" if total > 0 else "0%"

    return {
        "total_activities":      total,
        "from_act":              total - rules_only,
        "from_rules_only":       rules_only,
        "rules_enriched":        rules_enriched,
        "rules_enriched_pct":    pct(rules_enriched),
        "chain_built":           chain_built,
        "chain_built_pct":       pct(chain_built),
        "has_form_number":       has_form,
        "has_form_pct":          pct(has_form),
        "has_deadline_days":     has_deadline,
        "has_deadline_pct":      pct(has_deadline),
        "has_procedure_steps":   has_procedure,
        "has_procedure_pct":     pct(has_procedure),
        "by_obligated_party":    dict(sorted(by_party.items(),
                                             key=lambda x: -x[1])),
        "by_jurisdiction":       by_jurisdiction,
        "sections_with_activities": len(by_section),
        "generated_at":          datetime.now().isoformat(),
    }


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(
        description="Final assembly — produces the compliance register output"
    )
    p.add_argument("--chained_file", type=Path, required=True,
                   help="act_compliance_chained.json (from chain_builder.py)")
    p.add_argument("--output_file",  type=Path,
                   default=Path("output/final_compliance_enriched.json"),
                   help="Final output file")
    p.add_argument("--report_file",  type=Path,
                   default=Path("output/summary_report.json"),
                   help="Coverage summary report")
    args = p.parse_args()

    args.output_file.parent.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    print("FINAL ASSEMBLER")
    print("=" * 60)

    with open(args.chained_file, encoding="utf-8") as f:
        act_data = json.load(f)

    # Finalise every activity
    total = 0
    for sec in act_data.get("sections", []):
        for i, act in enumerate(sec.get("compliance_activities", [])):
            sec["compliance_activities"][i] = finalise_activity(act)
            total += 1

    print(f"Activities finalised: {total}")

    # Compute stats
    stats = compute_stats(act_data)
    print()
    print("COVERAGE SUMMARY:")
    print(f"  Total activities:    {stats['total_activities']}")
    print(f"  From Act:            {stats['from_act']}")
    print(f"  From Rules only:     {stats['from_rules_only']}")
    print(f"  Rules enriched:      {stats['rules_enriched']} ({stats['rules_enriched_pct']})")
    print(f"  Chain built:         {stats['chain_built']} ({stats['chain_built_pct']})")
    print(f"  Has form number:     {stats['has_form_number']} ({stats['has_form_pct']})")
    print(f"  Has deadline days:   {stats['has_deadline_days']} ({stats['has_deadline_pct']})")
    print(f"  Has procedure steps: {stats['has_procedure_steps']} ({stats['has_procedure_pct']})")
    print()
    print("  By obligated party:")
    for party, count in list(stats["by_obligated_party"].items())[:8]:
        print(f"    {party:30s}: {count}")
    print()
    print("  By jurisdiction:")
    for jur, count in stats["by_jurisdiction"].items():
        print(f"    {jur:10s}: {count}")

    # Add metadata to output
    act_data["assembly_meta"] = {
        "assembled_at":      datetime.now().isoformat(),
        "version":           "1.0",
        "pipeline_stages":   [
            "act_extraction",
            "rules_extraction",
            "mapping",
            "chain_building",
            "final_assembly"
        ],
        "coverage_stats":    stats,
    }

    # Save final output
    with open(args.output_file, "w", encoding="utf-8") as f:
        json.dump(act_data, f, indent=2, ensure_ascii=False)
    print(f"\nFinal output saved: {args.output_file}")

    # Save summary report
    with open(args.report_file, "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=2, ensure_ascii=False)
    print(f"Summary report:      {args.report_file}")
    print("=" * 60)
    print()
    print("NEXT STEPS:")
    print("  Phase 6: python ss_enrichment.py")
    print("           (Secretarial Standards SS-1 and SS-2)")
    print("  Phase 7: python regulation_parser.py")
    print("           (SEBI LODR — only if covering listed companies)")
    print("  Phase 8: python amendment_processor.py")
    print("           (run whenever MCA issues a notification)")


if __name__ == "__main__":
    main()