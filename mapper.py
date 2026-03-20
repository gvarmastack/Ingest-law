"""
phase3_mapper.py
================
Phase 3 — Map Rules to Act Activities using Manus AI.

WORKFLOW
  Step 1:  batch_rules.py     →  rule_batches/RULE_BATCH_NNN.json
  Step 2:  phase3_mapper.py   →  phase3/phase3_mappings.json
                                  phase3/phase3_enrichments.json

INPUT
  --batches-dir  ./rule_batches/    RULE_BATCH_NNN.json files (from batch_rules.py)
  --activities   companies_final.json   (596 activities from Phase 1)

  Candidates and sibling context are pre-computed inside each batch file.
  This script reads them directly — no re-computation needed.

OUTPUT
  phase3_mappings.json      rule → matched_activity_ids  (Call 1)
  phase3_enrichments.json   activity_id → enrichment     (Call 2)

USAGE
  export MANUS_API_KEY=your-key

  python phase3_mapper.py \\
      --batches-dir ./rule_batches/ \\
      --activities  companies_final.json \\
      --out-dir     ./phase3/

  # Resume (default: on)
  python phase3_mapper.py --batches-dir ./rule_batches/ --activities companies_final.json

  # Re-run specific failed rules
  python phase3_mapper.py --batches-dir ./rule_batches/ --activities companies_final.json \\
      --only-rules  "registered_valuers_v7::6" \\
      --only-enrich "247_CA_1"

  # Dry run
  python phase3_mapper.py --batches-dir ./rule_batches/ --activities companies_final.json --dry-run
"""

import os, sys, re, json, time, logging, argparse
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any
from datetime import datetime, timezone

try:
    import requests
except ImportError:
    print("pip install requests"); sys.exit(1)


# ─────────────────────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────────────────────

MANUS_API_BASE         = "https://api.manus.ai/v1"
DEFAULT_PROFILE        = "manus-1.6"
REQUEST_TIMEOUT        = 300
POLL_INTERVAL          = 15
MAX_POLL_WAIT          = 1800
MAX_RETRIES            = 3
RETRY_BASE_SEC         = 2
DEFAULT_INTER_CALL_SEC = 1.0


# ─────────────────────────────────────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("phase3_mapper")


# ─────────────────────────────────────────────────────────────────────────────
# AUTH
# ─────────────────────────────────────────────────────────────────────────────

def get_api_key() -> str:
    key = os.getenv("MANUS_API_KEY")
    if not key:
        log.error("MANUS_API_KEY not set. export MANUS_API_KEY=your-key")
        sys.exit(1)
    return key

def _headers(api_key: str) -> dict:
    return {"API_KEY": api_key, "Content-Type": "application/json"}


# ─────────────────────────────────────────────────────────────────────────────
# STEP 1 — BUILD CANDIDATE POOL
# Pure Python. Zero API calls.
# ─────────────────────────────────────────────────────────────────────────────

def build_candidates(
    rule: Dict,
    doc_authorising_sections: List[str],
    activities_by_section: Dict[str, List[Dict]],
    section_to_batch: Dict[str, str],
    batch_to_sections: Dict[str, List[str]],
) -> Tuple[List[Dict], List[str], str, List[Dict]]:
    """
    Return (primary_candidates, sections_used, pool_source, sibling_candidates).

    primary_candidates : activities directly tied to this rule via section refs.
    sibling_candidates : activities from sections that were co-batched with the
                         primary sections during Phase 1 extraction.
                         Manus originally read these together, so they are the
                         highest-probability dependency candidates.
    pool_source:
      "rule_refs" — used rule.act_section_refs
      "doc_refs"  — used document.authorising_sections (fallback)
      "none"      — no candidates → standalone rule
    """
    def _siblings(sections: List[str]) -> List[Dict]:
        sibling_secs: set = set()
        for s in sections:
            batch = section_to_batch.get(s)
            if batch:
                for sib in batch_to_sections.get(batch, []):
                    if sib not in sections:
                        sibling_secs.add(sib)
        result, seen = [], set()
        for s in sibling_secs:
            for a in activities_by_section.get(s, []):
                aid = a.get("activity_id", "")
                if aid and aid not in seen:
                    seen.add(aid); result.append(a)
        return result

    rule_refs = rule.get("compliance_data", {}).get("act_section_refs", [])
    if rule_refs:
        candidates = []
        for sec in rule_refs:
            candidates.extend(activities_by_section.get(sec, []))
        if candidates:
            return candidates, rule_refs, "rule_refs", _siblings(rule_refs)

    if doc_authorising_sections:
        candidates = []
        for sec in doc_authorising_sections:
            candidates.extend(activities_by_section.get(sec, []))
        if candidates:
            return candidates, doc_authorising_sections, "doc_refs", \
                   _siblings(doc_authorising_sections)

    return [], [], "none", []


def format_candidates_for_prompt(
    candidates: List[Dict],
    broken_activity_ids: set,
) -> str:
    """
    Format candidate activities as a compact numbered list for Manus.
    Includes:
      - activity_title (rich, self-describing)
      - plain_language_summary (helps Manus understand the obligation)
      - existing depends_on / enables (shows current dependency state)
      - ★ BROKEN marker on activities with known broken links (Manus fixes these)
    Stays under ~2500 tokens for a typical candidate pool of 3-8 activities.
    """
    lines = []
    for i, act in enumerate(candidates, 1):
        aid     = act.get("activity_id", "?")
        title   = act.get("activity_title", "")
        party   = act.get("obligated_party", "")
        ctype   = act.get("compliance_type", "")
        summary = str(act.get("plain_language_summary", ""))[:120]
        deps    = act.get("depends_on", [])
        enab    = act.get("enables", [])
        broken  = "  ★ HAS BROKEN LINKS — verify dependencies" \
                  if aid in broken_activity_ids else ""
        entry = (
            f"{i}. [{aid}]{broken}\n"
            f"   Title   : {title}\n"
            f"   Party   : {party} | Type: {ctype}\n"
            f"   Summary : {summary}"
        )
        if deps:
            entry += f"\n   depends_on : {deps}"
        if enab:
            entry += f"\n   enables    : {enab}"
        lines.append(entry)
    return "\n\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# RULE TEXT RECONSTRUCTION
# (same as in rules_extractor — reconstructs readable statutory text)
# ─────────────────────────────────────────────────────────────────────────────

def reconstruct_rule_text(rule: Dict) -> str:
    lines = []
    lines.append(f"Rule {rule['rule_no']}. {rule.get('rule_title','').strip()}")
    lines.append("")

    for sr in rule.get("subsections", []):
        sr_no   = sr.get("subsection_no")
        sr_text = (sr.get("text") or "").strip()
        prefix  = f"({sr_no}) " if sr_no else ""
        if sr_text:
            lines.append(f"{prefix}{sr_text}")
        for cl in sr.get("clauses", []):
            cl_text = (cl.get("text") or "").strip()
            cl_no   = cl.get("clause_no", "")
            sub_cls = cl.get("sub_clauses", [])
            if sub_cls:
                lines.append(f"    ({cl_no}) {cl_text}")
                for sc in sub_cls:
                    lines.append(
                        f"        ({sc.get('sub_clause_no','')}) "
                        f"{(sc.get('text') or '').strip()}"
                    )
            else:
                lines.append(f"    ({cl_no}) {cl_text}")
        lines.append("")

    for prov in rule.get("provisos", []):
        lines.append(f"    {prov.strip()}")
        lines.append("")

    # Attach parser signals as context
    cd = rule.get("compliance_data", {})
    if cd.get("act_section_refs"):
        lines.append(f"[Act sections referenced: {', '.join(cd['act_section_refs'])}]")
    if cd.get("deadlines"):
        lines.append("[Deadlines detected by parser:]")
        for dl in cd["deadlines"]:
            lines.append(
                f"  Sub-rule ({dl.get('sub_rule_no','?')}): "
                f"{dl.get('deadline_text','')} — {dl.get('basis','')[:60]}"
            )
    if cd.get("form_references"):
        lines.append(f"[Forms referenced: {', '.join(cd['form_references'])}]")

    return "\n".join(lines).strip()


# ─────────────────────────────────────────────────────────────────────────────
# PROMPTS
# ─────────────────────────────────────────────────────────────────────────────

IDENTIFICATION_PROMPT = """You are a senior legal compliance expert specialising in Indian corporate law.

You are given ONE RULE from the Companies Act 2013 Rules, and a numbered list of CANDIDATE COMPLIANCE ACTIVITIES from the Companies Act 2013.

YOUR TASK: Identify which candidate activities this rule operationalises, elaborates, or provides procedure for.

MATCHING LOGIC:
- A rule MATCHES an activity if it prescribes the HOW, WHEN, or FORM for that activity
- A rule about "application for registration" matches an activity about "getting registered"
- A rule about "conditions of registration" matches an activity about "maintaining registration"
- A rule may match MORE THAN ONE activity (e.g. procedure applies to individual AND entity)
- A rule may match ZERO activities if it is purely procedural with no corresponding Act obligation

STRICT RULES:
1. DO NOT hallucinate — only match if there is clear textual connection
2. Return activity IDs EXACTLY as shown in the candidate list (e.g. "247_CA_1")
3. If no activity matches, set matched_activity_ids to [] and set standalone to true
4. Output ONLY valid JSON — no prose, no markdown

OUTPUT FORMAT:
{
  "rule_no": "",
  "matched_activity_ids": [],
  "standalone": false,
  "standalone_reason": "",
  "confidence": "high | medium | low",
  "matching_rationale": "one sentence explaining the match"
}"""


ENRICHMENT_PROMPT = """You are a senior legal compliance expert specialising in Indian corporate law.

You are given ONE RULE from the Companies Act 2013 Rules and ONE COMPLIANCE ACTIVITY from the Companies Act 2013 that this rule operationalises.

YOUR TASK: Extract the operational details this rule adds to the compliance activity.

EXTRACT THESE FIELDS:
- form_no              : exact form number prescribed (e.g. "Form MGT-7", "Form-A") or null
- filing_mode          : how to file ("MCA21 portal", "physical", "email to authority", "no filing") or null
- deadline_days        : integer number of days, or null
- deadline_anchor      : what the deadline is measured from (e.g. "from AGM date") or null
- signatories          : list of who must sign (e.g. ["Company Secretary", "Director"])
- attachments          : list of documents to attach
- procedure_steps      : list of numbered steps to comply (max 6, concise)
- fee_amount           : fee amount in rupees or null
- fee_payable_to       : who receives the fee or null
- applicable_company_types : list from [public_company, private_company, listed_company, one_person_company, small_company, foreign_company] or [] for all
- exemptions           : list of explicit exemptions stated in rule text
- new_dependencies     : list of {from_activity_id, to_activity_id, relationship, trigger_phrase}
                         ONLY include if the rule text EXPLICITLY states one obligation must precede another

STRICT RULES:
1. DO NOT hallucinate — only extract what is explicitly in the rule text
2. Leave null for fields not mentioned in the rule
3. new_dependencies only for EXPLICIT "shall not...unless" or "after...shall" cross-references
4. Output ONLY valid JSON — no prose, no markdown

OUTPUT FORMAT:
{
  "activity_id": "",
  "form_no": null,
  "filing_mode": null,
  "deadline_days": null,
  "deadline_anchor": null,
  "signatories": [],
  "attachments": [],
  "procedure_steps": [],
  "fee_amount": null,
  "fee_payable_to": null,
  "applicable_company_types": [],
  "exemptions": [],
  "new_dependencies": [],
  "enrichment_notes": ""
}"""


def build_identification_message(
    rule: Dict,
    rule_text: str,
    candidates: List[Dict],
    sections_used: List[str],
    pool_source: str,
    sibling_candidates: List[Dict],
    broken_activity_ids: set,
) -> str:
    """
    Build the Call 1 identification prompt.

    Sends:
      1. The rule text (what the rule says)
      2. Primary candidates (activities from directly referenced sections)
      3. Sibling context (activities from co-batched sections — dependency hints)
    """
    candidates_text = format_candidates_for_prompt(candidates, broken_activity_ids)

    msg = (
        f"═══════════════════════════════════════════\n"
        f"RULE: Rule {rule['rule_no']} — {rule.get('rule_title','')}\n"
        f"Candidate pool: Section(s) {sections_used} ({pool_source})\n"
        f"═══════════════════════════════════════════\n\n"
        f"RULE TEXT:\n{rule_text}\n\n"
        f"═══════════════════════════════════════════\n"
        f"CANDIDATE ACTIVITIES ({len(candidates)} total):\n\n"
        f"{candidates_text}\n\n"
    )

    if sibling_candidates:
        sib_ids = [a.get("activity_id","") for a in sibling_candidates]
        msg += (
            f"═══════════════════════════════════════════\n"
            f"CO-BATCHED SECTION ACTIVITIES ({len(sibling_candidates)}) — "
            f"dependency context only, do NOT match these:\n"
            f"{', '.join(sib_ids)}\n\n"
        )

    msg += "Return ONLY the JSON object. Start with { end with }."
    return msg


def build_enrichment_message(rule: Dict, rule_text: str,
                              activity: Dict) -> str:
    """
    Build the Call 2 enrichment prompt.

    Sends the full activity object including plain_language_summary,
    specific_actions, existing depends_on/enables — giving Manus full
    context to write precise procedure_steps and identify new_dependencies.
    """
    act_text = json.dumps({
        "activity_id":            activity.get("activity_id"),
        "activity_title":         activity.get("activity_title",""),
        "obligation_text":        activity.get("obligation_text",""),
        "plain_language_summary": activity.get("plain_language_summary",""),
        "specific_actions":       activity.get("specific_actions",[]),
        "obligated_party":        activity.get("obligated_party",""),
        "compliance_type":        activity.get("compliance_type",""),
        "frequency":              activity.get("frequency",""),
        "event_type":             activity.get("event_type",""),
        "section_no":             activity.get("section_no",""),
        "depends_on":             activity.get("depends_on",[]),
        "enables":                activity.get("enables",[]),
        "form_reference":         activity.get("form_reference"),
    }, indent=2, ensure_ascii=False)

    return (
        f"═══════════════════════════════════════════\n"
        f"RULE: Rule {rule['rule_no']} — {rule.get('rule_title','')}\n"
        f"ACTIVITY: {activity.get('activity_id','')} — {activity.get('activity_title','')}\n"
        f"═══════════════════════════════════════════\n\n"
        f"RULE TEXT:\n{rule_text}\n\n"
        f"═══════════════════════════════════════════\n"
        f"COMPLIANCE ACTIVITY TO ENRICH:\n{act_text}\n\n"
        f"Return ONLY the JSON object. Start with {{ end with }}."
    )


# ─────────────────────────────────────────────────────────────────────────────
# MANUS API — CREATE TASK + POLL + EXTRACT
# ─────────────────────────────────────────────────────────────────────────────

def _create_task(prompt: str, system: str, profile: str,
                 api_key: str, label: str) -> Optional[str]:
    payload = {
        "prompt":         f"{system}\n\n{prompt}",
        "agentProfile":   profile,
        "taskMode":       "chat",
        "hideInTaskList": False,
    }
    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.post(
                f"{MANUS_API_BASE}/tasks",
                headers=_headers(api_key),
                json=payload,
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data    = resp.json()
            task_id = data.get("task_id")
            if not task_id:
                log.error(f"  [{label}] No task_id in response")
                return None
            task_url = data.get("task_url", f"https://manus.im/app/{task_id}")
            log.info(f"  [{label}] Task: {task_id} → {task_url}")
            return task_id

        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else "?"
            last_error = f"HTTP {status}"
            if e.response is not None and 400 <= e.response.status_code < 500:
                log.error(f"  [{label}] Client error: {last_error}")
                return None

        except (requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            last_error = str(e)

        except Exception as e:
            log.error(f"  [{label}] Unexpected: {e}")
            return None

        wait = RETRY_BASE_SEC * (2 ** (attempt - 1))
        log.warning(f"  [{label}] Attempt {attempt} failed ({last_error}) — retry in {wait}s")
        time.sleep(wait)

    log.error(f"  [{label}] All retries failed")
    return None


def _poll(task_id: str, api_key: str, label: str) -> Optional[list]:
    headers = {"API_KEY": api_key}
    start   = time.time()
    count   = 0
    DONE    = {"completed","succeeded","success","finished","done"}
    FAILED  = {"failed","error","cancelled","aborted","incomplete"}

    while time.time() - start < MAX_POLL_WAIT:
        try:
            count += 1
            resp = requests.get(
                f"{MANUS_API_BASE}/tasks/{task_id}",
                headers=headers, timeout=30,
            )
            if resp.status_code == 404:
                if count % 4 == 0:
                    log.info(f"  [{label}] Initialising... {int(time.time()-start)}s")
                time.sleep(POLL_INTERVAL)
                continue
            resp.raise_for_status()
            data   = resp.json()
            status = str(data.get("status","unknown")).lower()
            if status in DONE:
                log.info(
                    f"  [{label}] ✓ Done in {int(time.time()-start)}s "
                    f"| credits={data.get('credit_usage','?')}"
                )
                return data.get("output", [])
            elif status in FAILED:
                log.error(f"  [{label}] ✗ Failed: {data.get('error',status)}")
                return None
            else:
                if count % 4 == 0:
                    log.info(f"  [{label}] {status}... {int(time.time()-start)}s")
            time.sleep(POLL_INTERVAL)
        except Exception as e:
            log.warning(f"  [{label}] Poll error: {e}")
            time.sleep(POLL_INTERVAL)

    log.error(f"  [{label}] Timeout after {MAX_POLL_WAIT}s")
    return None


def _extract_json(output: list, label: str, debug_dir: Path) -> Optional[dict]:
    """Collect text blocks, save for debug, try all JSON extraction strategies."""
    texts = []
    for item in (output or []):
        if not isinstance(item, dict) or item.get("role") == "user":
            continue
        for block in (item.get("content") or []):
            if isinstance(block, dict):
                t = block.get("text","").strip()
                if t:
                    texts.append(t)

    if not texts:
        log.error(f"  [{label}] No text blocks in output")
        return None

    safe = re.sub(r"[^\w\-]","_", label)
    debug_dir.mkdir(parents=True, exist_ok=True)
    for i, t in enumerate(texts):
        (debug_dir / f"{safe}_block_{i+1}.txt").write_text(t, encoding="utf-8")

    def _try(text: str) -> Optional[dict]:
        # 1. Direct
        try:
            r = json.loads(text)
            if isinstance(r, dict): return r
        except: pass
        # 2. Markdown fences
        for pat in [r"```json\s*(.*?)\s*```", r"```\s*(.*?)\s*```"]:
            for m in re.findall(pat, text, re.DOTALL):
                try:
                    r = json.loads(m.strip())
                    if isinstance(r, dict): return r
                except: pass
        # 3. Brace extraction
        s, e = text.find("{"), text.rfind("}")
        if s != -1 and e > s:
            c = text[s:e+1]
            try:
                r = json.loads(c)
                if isinstance(r, dict): return r
            except: pass
            c = re.sub(r",\s*}","}", re.sub(r",\s*]","]", c))
            try:
                r = json.loads(c)
                if isinstance(r, dict): return r
            except: pass
        return None

    for text in reversed(texts):  # last block = final answer
        r = _try(text)
        if r:
            return r

    log.error(f"  [{label}] No valid JSON in {len(texts)} blocks → {debug_dir}/{safe}_block_*.txt")
    return None


def call_manus(
    system_prompt: str,
    user_message:  str,
    label:         str,
    api_key:       str,
    profile:       str,
    debug_dir:     Path,
) -> Optional[dict]:
    """Full lifecycle: create → poll → extract JSON."""
    task_id = _create_task(user_message, system_prompt, profile,
                           api_key, label)
    if not task_id:
        return None

    safe = re.sub(r"[^\w\-]","_", label)
    (debug_dir / f"{safe}_task_id.txt").write_text(task_id)

    output = _poll(task_id, api_key, label)
    if not output:
        return None

    (debug_dir / f"{safe}_raw.json").write_text(
        json.dumps({"task_id": task_id, "output": output},
                   indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    return _extract_json(output, label, debug_dir)


# ─────────────────────────────────────────────────────────────────────────────
# CHECKPOINT
# ─────────────────────────────────────────────────────────────────────────────

class Checkpoint:
    def __init__(self, path: str):
        self.path  = path
        self._data: Dict[str, Any] = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self._data = json.load(f)
                log.info(f"Checkpoint: {path} ({len(self._data)} entries)")
            except Exception as e:
                log.warning(f"Cannot load checkpoint: {e}")

    def _save(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception as e:
            log.error(f"Checkpoint save failed: {e}")

    def has(self, key: str) -> bool:
        return key in self._data

    def get(self, key: str) -> Optional[Any]:
        return self._data.get(key)

    def set(self, key: str, value: Any):
        self._data[key] = value
        self._save()


# ─────────────────────────────────────────────────────────────────────────────
# SCHEMA VALIDATION
# ─────────────────────────────────────────────────────────────────────────────

def _validate_identification(data: Any, rule_no: str) -> Tuple[Dict, List[str]]:
    warnings = []
    if not isinstance(data, dict):
        warnings.append(f"Root not dict")
        data = {}
    result = {
        "rule_no":             str(data.get("rule_no", rule_no)),
        "matched_activity_ids": data.get("matched_activity_ids", []),
        "standalone":          bool(data.get("standalone", False)),
        "standalone_reason":   str(data.get("standalone_reason", "")),
        "confidence":          str(data.get("confidence", "medium")),
        "matching_rationale":  str(data.get("matching_rationale", "")),
    }
    if not isinstance(result["matched_activity_ids"], list):
        warnings.append("matched_activity_ids not a list")
        result["matched_activity_ids"] = []
    return result, warnings


def _validate_enrichment(data: Any, activity_id: str) -> Tuple[Dict, List[str]]:
    warnings = []
    if not isinstance(data, dict):
        warnings.append("Root not dict")
        data = {}

    def _int_or_none(v):
        try: return int(v) if v is not None else None
        except: return None

    def _list(v):
        return v if isinstance(v, list) else []

    result = {
        "activity_id":            str(data.get("activity_id", activity_id)),
        "form_no":                data.get("form_no"),
        "filing_mode":            data.get("filing_mode"),
        "deadline_days":          _int_or_none(data.get("deadline_days")),
        "deadline_anchor":        data.get("deadline_anchor"),
        "signatories":            _list(data.get("signatories")),
        "attachments":            _list(data.get("attachments")),
        "procedure_steps":        _list(data.get("procedure_steps")),
        "fee_amount":             data.get("fee_amount"),
        "fee_payable_to":         data.get("fee_payable_to"),
        "applicable_company_types": _list(data.get("applicable_company_types")),
        "exemptions":             _list(data.get("exemptions")),
        "new_dependencies":       _list(data.get("new_dependencies")),
        "enrichment_notes":       str(data.get("enrichment_notes", "")),
    }
    return result, warnings


# ─────────────────────────────────────────────────────────────────────────────
# MAIN PROCESSING LOGIC
# ─────────────────────────────────────────────────────────────────────────────


def process_all_batches(
    batch_files:         List[str],
    activities_by_id:    Dict[str, Dict],
    broken_activity_ids: set,
    api_key:             Optional[str],
    profile:             str,
    out_dir:             Path,
    id_checkpoint:       Checkpoint,
    enrich_checkpoint:   Checkpoint,
    only_rules:          Optional[set],
    only_enrich:         Optional[set],
    inter_call_sec:      float,
    dry_run:             bool,
) -> Tuple[List[Dict], List[Dict]]:
    """
    Process all RULE_BATCH_NNN.json files produced by batch_rules.py.
    Candidates and sibling context are already embedded in each batch file.
    Returns (all_mappings, all_enrichments).
    """
    debug_dir = out_dir / "manus_debug"
    all_mappings:    List[Dict] = []
    all_enrichments: List[Dict] = []

    for batch_file in batch_files:
        log.info(f"\n{chr(9472)*60}")
        log.info(f"Batch: {Path(batch_file).name}")

        with open(batch_file, encoding="utf-8") as f:
            batch = json.load(f)

        batch_id = batch.get("BATCH_ID", Path(batch_file).stem)
        doc_stem = batch.get("doc_stem", "unknown")
        doc_name = batch.get("document_name", doc_stem)
        rules    = batch.get("rules", [])
        batch_no = batch.get("BATCH_NO", "?")
        total_b  = batch.get("TOTAL_BATCHES", "?")

        log.info(f"  [{batch_no}/{total_b}] {doc_name[:55]} | {len(rules)} rules")

        for idx, rule in enumerate(rules, 1):
            rule_no   = rule.get("rule_no", f"?{idx}")
            rule_key  = f"{doc_stem}::{rule_no}"
            rule_text = reconstruct_rule_text(rule)

            if only_rules and rule_key not in only_rules:
                continue

            # Candidates pre-computed by batch_rules.py
            candidates        = rule.get("_candidates", [])
            sibling_ids       = rule.get("_sibling_ids", [])
            sections_used     = rule.get("_sections_used", [])
            pool_source       = rule.get("_pool_source", "none")
            sibling_cands     = [{"activity_id": sid} for sid in sibling_ids]

            log.info(
                f"\n  [{idx}/{len(rules)}] Rule {rule_no}: "
                f"{rule.get('rule_title','')[:50]}"
            )
            log.info(
                f"    Pool: {len(candidates)} candidates from "
                f"{sections_used} ({pool_source}) | {len(sibling_ids)} siblings"
            )

            # ── Non-operative rule: skip with zero API calls ──────────────────
            if pool_source == "skip":
                log.info("    → Non-operative (short title/definitions/repeal) — skipped")
                all_mappings.append({
                    "rule_key":             rule_key,
                    "rule_no":              rule_no,
                    "rule_title":           rule.get("rule_title", ""),
                    "source_document":      doc_stem,
                    "batch_id":             batch_id,
                    "matched_activity_ids": [],
                    "standalone":           True,
                    "standalone_reason":    "Non-operative rule (short title/definitions/repeal)",
                    "confidence":           "n/a",
                    "matching_rationale":   "",
                    "pool_source":          pool_source,
                    "sections_used":        sections_used,
                    "call1_status":         "skipped_non_operative",
                })
                continue

            # ── Standalone: no relevant candidates ───────────────────────────
            if pool_source == "none":
                log.info("    → Standalone (no relevant Act section candidates)")
                all_mappings.append({
                    "rule_key":             rule_key,
                    "rule_no":              rule_no,
                    "rule_title":           rule.get("rule_title", ""),
                    "source_document":      doc_stem,
                    "batch_id":             batch_id,
                    "matched_activity_ids": [],
                    "standalone":           True,
                    "standalone_reason":    "No relevant Act section candidates found",
                    "confidence":           "n/a",
                    "matching_rationale":   "",
                    "pool_source":          pool_source,
                    "sections_used":        sections_used,
                    "call1_status":         "skipped_no_candidates",
                })
                continue

            # ── CALL 1 — Identification ───────────────────────────────────────
            id_result = None

            if id_checkpoint.has(rule_key):
                id_result = id_checkpoint.get(rule_key)
                log.info(f"    Call 1 [CACHED]: "
                         f"matched={id_result.get('matched_activity_ids', [])}")
            else:
                user_msg = build_identification_message(
                    rule, rule_text, candidates, sections_used, pool_source,
                    sibling_cands, broken_activity_ids,
                )

                if dry_run:
                    print(f"\n{'='*60}")
                    print(f"DRY RUN — CALL 1 | {rule_key}")
                    print(f"  Batch     : {batch_id}")
                    cand_ids = [c.get('activity_id') for c in candidates]
                    print(f"  Candidates: {cand_ids}")
                    print(f"  Siblings  : {sibling_ids[:5]}")
                    print(f"  Prompt    : {len(user_msg)} chars")
                    all_mappings.append({
                        "rule_key": rule_key, "rule_no": rule_no,
                        "source_document": doc_stem, "call1_status": "dry_run",
                    })
                    continue

                raw = call_manus(
                    system_prompt=IDENTIFICATION_PROMPT,
                    user_message=user_msg,
                    label=f"ID_{rule_key}",
                    api_key=api_key,
                    profile=profile,
                    debug_dir=debug_dir,
                )
                if raw is None:
                    log.warning("    ✗ Call 1 FAILED")
                    all_mappings.append({
                        "rule_key": rule_key, "rule_no": rule_no,
                        "rule_title": rule.get("rule_title", ""),
                        "source_document": doc_stem,
                        "matched_activity_ids": [],
                        "call1_status": "failed",
                    })
                    continue

                id_result, warnings = _validate_identification(raw, rule_no)
                if warnings:
                    log.debug(f"    ID validation: {warnings}")
                id_checkpoint.set(rule_key, id_result)
                log.info(
                    f"    ✓ Call 1: {id_result.get('matched_activity_ids', [])} "
                    f"[{id_result.get('confidence', '?')}]"
                )

                if inter_call_sec > 0:
                    time.sleep(inter_call_sec)

            # Record mapping
            all_mappings.append({
                "rule_key":             rule_key,
                "rule_no":              rule_no,
                "rule_title":           rule.get("rule_title", ""),
                "source_document":      doc_stem,
                "batch_id":             batch_id,
                "pool_source":          pool_source,
                "sections_used":        sections_used,
                "candidate_count":      len(candidates),
                "matched_activity_ids": id_result.get("matched_activity_ids", []),
                "standalone":           id_result.get("standalone", False),
                "standalone_reason":    id_result.get("standalone_reason", ""),
                "confidence":           id_result.get("confidence", ""),
                "matching_rationale":   id_result.get("matching_rationale", ""),
                "call1_status":         "success",
            })

            # ── CALL 2 — Enrichment (one per matched activity) ────────────────
            for activity_id in id_result.get("matched_activity_ids", []):
                if only_enrich and activity_id not in only_enrich:
                    continue

                enrich_key = f"{rule_key}::{activity_id}"

                if enrich_checkpoint.has(enrich_key):
                    all_enrichments.append(enrich_checkpoint.get(enrich_key))
                    log.info(f"    Enrich {activity_id} [CACHED]")
                    continue

                activity = activities_by_id.get(activity_id)
                if not activity:
                    log.warning(f"    {activity_id} not in activities file — skip")
                    continue

                log.info(f"    → Call 2 (Enrich): {activity_id}")
                user_msg = build_enrichment_message(rule, rule_text, activity)

                if dry_run:
                    print(f"  DRY RUN — CALL 2 | {rule_key} → {activity_id}")
                    continue

                raw = call_manus(
                    system_prompt=ENRICHMENT_PROMPT,
                    user_message=user_msg,
                    label=f"ENRICH_{rule_key}_{activity_id}",
                    api_key=api_key,
                    profile=profile,
                    debug_dir=debug_dir,
                )
                if raw is None:
                    enrichment = {
                        "activity_id": activity_id,
                        "rule_key":    rule_key,
                        "batch_id":    batch_id,
                        "call2_status": "failed",
                    }
                else:
                    enrichment, warnings = _validate_enrichment(raw, activity_id)
                    if warnings:
                        log.debug(f"    Enrich validation: {warnings}")
                    enrichment["rule_key"]     = rule_key
                    enrichment["batch_id"]     = batch_id
                    enrichment["call2_status"] = "success"
                    log.info(
                        f"    ✓ {activity_id}: "
                        f"form={enrichment.get('form_no')} "
                        f"deadline={enrichment.get('deadline_days')} "
                        f"steps={len(enrichment.get('procedure_steps', []))}"
                    )

                enrich_checkpoint.set(enrich_key, enrichment)
                all_enrichments.append(enrichment)

                if inter_call_sec > 0:
                    time.sleep(inter_call_sec)

    return all_mappings, all_enrichments


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description=(
            "Phase 3: Map Rules to Act Activities using Manus AI. "
            "Run batch_rules.py first to generate RULE_BATCH_NNN.json files."
        )
    )
    ap.add_argument("--batches-dir",  required=True,
                    help="Directory of RULE_BATCH_NNN.json files (from batch_rules.py)")
    ap.add_argument("--activities",   required=True,
                    help="companies_final.json / act_compliance_corrected.json")
    ap.add_argument("--out-dir",      default="phase3",
                    help="Output directory (default: phase3/)")
    ap.add_argument("--model",        default=DEFAULT_PROFILE,
                    help=f"Manus agent profile (default: {DEFAULT_PROFILE})")
    ap.add_argument("--delay",        type=float, default=DEFAULT_INTER_CALL_SEC,
                    help="Seconds between API calls")
    ap.add_argument("--no-resume",    action="store_true",
                    help="Ignore checkpoints — reprocess everything")
    ap.add_argument("--only-rules",   nargs="+", metavar="DOC::RULE_NO",
                    help='Re-run specific rules: "registered_valuers_v7::6"')
    ap.add_argument("--only-enrich",  nargs="+", metavar="ACTIVITY_ID",
                    help="Re-enrich specific activity IDs")
    ap.add_argument("--dry-run",      action="store_true")
    ap.add_argument("--verbose",      action="store_true")
    args = ap.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # ── Load activities (only for enrichment — candidates are in batch files) ──
    log.info(f"Loading activities: {args.activities}")
    with open(args.activities, encoding="utf-8") as f:
        acts_data = json.load(f)

    activities_by_id: Dict[str, Dict] = {}
    for sec in acts_data.get("sections", []):
        sec_no = sec.get("section_no", "")
        for act in sec.get("compliance_activities", []):
            act = dict(act)
            act["section_no"] = sec_no
            if act.get("activity_id"):
                activities_by_id[act["activity_id"]] = act

    log.info(f"  Activities indexed: {len(activities_by_id)}")

    # Broken link IDs — flagged in identification prompt
    validation = acts_data.get("extraction_meta", {}).get("validation", {})
    broken_activity_ids: set = set()
    for bl in validation.get("broken_depends_on", []):
        broken_activity_ids.add(bl.get("activity", ""))
    for bl in validation.get("broken_enables", []):
        broken_activity_ids.add(bl.get("activity", ""))
    broken_activity_ids.discard("")
    if broken_activity_ids:
        log.info(f"  Broken activities flagged: {len(broken_activity_ids)}")

    # ── Collect batch files ───────────────────────────────────────────────────
    batches_dir = args.batches_dir
    if not os.path.isdir(batches_dir):
        log.error(f"Batches directory not found: {batches_dir}")
        log.error("Run batch_rules.py first to generate RULE_BATCH_NNN.json files.")
        sys.exit(1)

    batch_files = sorted(
        os.path.join(batches_dir, f)
        for f in os.listdir(batches_dir)
        if f.startswith("RULE_BATCH_") and f.endswith(".json")
    )
    if not batch_files:
        log.error(f"No RULE_BATCH_*.json files in {batches_dir}")
        log.error("Run: python batch_rules.py --rules-folder ./parsed/ --activities companies_final.json")
        sys.exit(1)

    log.info(f"Batch files found: {len(batch_files)}")

    # ── API key ───────────────────────────────────────────────────────────────
    api_key = None
    if not args.dry_run:
        api_key = get_api_key()
        log.info(f"Manus API ready. Profile: {args.model}")

    # ── Output dir + checkpoints ─────────────────────────────────────────────
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    resume    = not args.no_resume
    id_cp     = Checkpoint(str(out_dir / "checkpoint_id.json"))
    enrich_cp = Checkpoint(str(out_dir / "checkpoint_enrich.json"))
    if not resume:
        id_cp._data.clear()
        enrich_cp._data.clear()
        log.info("Checkpoints cleared (--no-resume)")

    # ── Run ───────────────────────────────────────────────────────────────────
    start = time.time()
    mappings, enrichments = process_all_batches(
        batch_files=batch_files,
        activities_by_id=activities_by_id,
        broken_activity_ids=broken_activity_ids,
        api_key=api_key,
        profile=args.model,
        out_dir=out_dir,
        id_checkpoint=id_cp,
        enrich_checkpoint=enrich_cp,
        only_rules=set(args.only_rules)   if args.only_rules   else None,
        only_enrich=set(args.only_enrich) if args.only_enrich  else None,
        inter_call_sec=args.delay,
        dry_run=args.dry_run,
    )
    elapsed = time.time() - start

    if args.dry_run:
        log.info(f"\nDry run complete — no output written.")
        return

    # ── Write outputs ─────────────────────────────────────────────────────────
    mappings_path    = out_dir / "phase3_mappings.json"
    enrichments_path = out_dir / "phase3_enrichments.json"

    mappings_out = {
        "meta": {
            "pipeline_phase":       "Phase 3 — Identification",
            "generated_at":         datetime.now(timezone.utc).isoformat(),
            "total_rules":          len(mappings),
            "rules_with_matches":   sum(1 for m in mappings
                                        if m.get("matched_activity_ids")),
            "rules_standalone":     sum(1 for m in mappings
                                        if m.get("standalone") and
                                        m.get("call1_status") != "skipped_non_operative"),
            "rules_non_operative":  sum(1 for m in mappings
                                        if m.get("call1_status") == "skipped_non_operative"),
            "rules_failed":         sum(1 for m in mappings
                                        if m.get("call1_status") == "failed"),
        },
        "mappings": mappings,
    }
    enrichments_out = {
        "meta": {
            "pipeline_phase":     "Phase 3 — Enrichment",
            "generated_at":       datetime.now(timezone.utc).isoformat(),
            "total_enrichments":  len(enrichments),
            "enrichments_success": sum(1 for e in enrichments
                                       if e.get("call2_status") == "success"),
            "enrichments_failed": sum(1 for e in enrichments
                                      if e.get("call2_status") == "failed"),
        },
        "enrichments": enrichments,
    }

    with open(mappings_path, "w", encoding="utf-8") as f:
        json.dump(mappings_out, f, indent=2, ensure_ascii=False)
    with open(enrichments_path, "w", encoding="utf-8") as f:
        json.dump(enrichments_out, f, indent=2, ensure_ascii=False)

    # ── Summary ───────────────────────────────────────────────────────────────
    m = mappings_out["meta"]
    e = enrichments_out["meta"]
    print()
    print("\u2554" + "\u2550"*54 + "\u2557")
    print("\u2551         PHASE 3 \u2014 MAPPING SUMMARY                  \u2551")
    print("\u2560" + "\u2550"*54 + "\u2563")
    print(f"\u2551  Batch files processed : {len(batch_files):<5}                        \u2551")
    print(f"\u2551  Total rules           : {m['total_rules']:<5}                        \u2551")
    print(f"\u2551  Rules with matches    : {m['rules_with_matches']:<5}                        \u2551")
    print(f"\u2551  Standalone rules      : {m['rules_standalone']:<5}                        \u2551")
    print(f"\u2551  Non-operative skipped : {m['rules_non_operative']:<5}                        \u2551")
    print(f"\u2551  Rules failed (C1)     : {m['rules_failed']:<5}                        \u2551")
    print(f"\u2551  Enrichments done      : {e['total_enrichments']:<5}                        \u2551")
    print(f"\u2551  Enrichments success   : {e['enrichments_success']:<5}                        \u2551")
    print(f"\u2551  Elapsed               : {elapsed:<7.1f}s                      \u2551")
    print("\u2560" + "\u2550"*54 + "\u2563")
    print(f"\u2551  Mappings   \u2192 {str(mappings_path):<41}\u2551")
    print(f"\u2551  Enrichments \u2192 {str(enrichments_path):<40}\u2551")
    print("\u255a" + "\u2550"*54 + "\u255d")


if __name__ == "__main__":
    main()