"""
manus_batch_extractor.py
========================
Processes pre-built JSON batch files (from batch_sections.py) through
Manus AI to extract compliance intelligence, then assembles all results
into a single final JSON.

ARCHITECTURE
────────────
                    batch_sections.py
                          │
                          ▼
                  batches/BATCH_001.json
                  batches/BATCH_002.json   ← JSON batch files (input)
                  batches/BATCH_NNN.json
                  batches/batch_manifest.json
                          │
                          ▼
              manus_batch_extractor.py  ←─ YOU ARE HERE
                          │
              ┌───────────┼───────────┐
              ▼           ▼           ▼
         Send each batch to Manus AI API
         (POST /v1/tasks, poll, extract JSON)
              │
              ▼
       manus_responses/BATCH_001_response.json   ← raw Manus output per batch
       manus_responses/BATCH_002_response.json
              │
              ▼  [Python Assembly — NOT Manus AI]
       ┌──────────────────────────────────────┐
       │  1. Merge structure + compliance      │
       │  2. Validate cross-batch depends_on   │
       │  3. Build compliance_chains_index     │
       │  4. Link dangling chain fragments     │
       └──────────────────────────────────────┘
              │
              ▼
       output/final_compliance_YYYYMMDD.json   ← assembled final output

WHO DOES WHAT
─────────────
  Manus AI  → extracts compliance_activities, compliance_chains (per-section),
               scheduled_events, unscheduled_events, penalties
               from each batch JSON

  Python    → EVERYTHING ELSE:
               • sends batches to Manus and collects responses
               • retries failed batches
               • merges Manus compliance fields INTO statute_structure.json
               • validates all depends_on / enables IDs exist globally
               • assembles compliance_chains_index[] from per-section fragments
               • links cross-batch chain steps into ordered sequences
               • writes the final assembled JSON

USAGE
─────
    # Set API key first
    set MANUS_API_KEY=your-key                  (Windows CMD)
    $env:MANUS_API_KEY="your-key"               (PowerShell)
    export MANUS_API_KEY="your-key"             (Mac/Linux)

    # Run all batches
    python manus_batch_extractor.py \\
        --batches-dir ./batches \\
        --structure   ./statute_structure.json \\
        --prompt      ./prompt.txt \\
        --output-dir  ./output

    # Resume from a partial run (skips already-completed batches)
    python manus_batch_extractor.py --resume

    # Run only specific batches (useful for re-running failures)
    python manus_batch_extractor.py --only BATCH_002 BATCH_015

    # Assemble only (if all responses already exist)
    python manus_batch_extractor.py --assemble-only
"""

import os
import sys
import json
import time
import logging
import argparse
import re
import base64
from collections import defaultdict
from pathlib import Path
from typing import Optional, Dict, Any, List
from datetime import datetime, timezone

try:
    import requests
except ImportError:
    print("Install requests: pip install requests")
    sys.exit(1)

try:
    from tenacity import (retry, stop_after_attempt,
                          wait_exponential, retry_if_exception_type)
except ImportError:
    def retry(*a, **k):
        def d(f): return f
        return d
    def stop_after_attempt(*a): return None
    def wait_exponential(*a, **k): return None
    def retry_if_exception_type(*a): return None


# ─────────────────────────────────────────────────────────────────────────────
# CONFIGURATION
# ─────────────────────────────────────────────────────────────────────────────

MANUS_API_BASE   = "https://api.manus.ai/v1"
DEFAULT_PROFILE  = "manus-1.6"
REQUEST_TIMEOUT  = 300
MAX_RETRIES      = 3
RETRY_MIN_WAIT   = 2
RETRY_MAX_WAIT   = 10
POLL_INTERVAL    = 5   # was 15 — chat mode tasks complete in 15-60s
MAX_POLL_WAIT    = 1800

# Known compliance chains from prompt v4 (section_no → chain membership)
# Used during chain assembly to validate and name chain fragments
KNOWN_CHAINS = {
    "CHAIN_1": {
        "name": "Company Lifecycle",
        "sections": ["7", "12", "173", "139", "10A"],
        "type": "linear",
        "break_impact": (
            "Certificate of incorporation invalid if Sec 7 not complied; "
            "registered office, first board meeting, and auditor appointment cascade"
        ),
    },
    "CHAIN_2": {
        "name": "Annual Compliance Cycle",
        "sections": ["128", "143", "134", "136", "96", "137", "92"],
        "type": "linear",
        "break_impact": (
            "AGM invalid if FS not sent to members; "
            "AOC-4 and MGT-7 have no valid date anchor if AGM is invalid"
        ),
    },
    "CHAIN_3": {
        "name": "Charge Lifecycle",
        "sections": ["77", "85", "82"],
        "type": "linear",
        "break_impact": "Charge void against liquidator and creditors if Sec 77 not complied",
    },
    "CHAIN_4": {
        "name": "Share Allotment",
        "sections": ["62", "42", "39", "56", "88"],
        "type": "linear",
        "break_impact": "Allotment void if return not filed; register not updated",
    },
    "CHAIN_5": {
        "name": "Fraud Reporting",
        "sections": ["143", "212"],
        "type": "linear",
        "break_impact": "Auditor criminal liability if fraud not reported to CG",
    },
    "CHAIN_6": {
        "name": "Director Appointment",
        "sections": ["153", "152", "184", "170", "134"],
        "type": "linear",
        "break_impact": "Director acts void if DIN not obtained; disclosure not made",
    },
    "CHAIN_7": {
        "name": "Voluntary Winding Up",
        "sections": ["304", "305", "310", "312", "313", "315", "316", "318"],
        "type": "linear",
        "break_impact": "Liquidation invalid if declaration of solvency not filed",
    },
    "CHAIN_8": {
        "name": "Merger/Amalgamation NCLT",
        "sections": ["230", "232"],
        "type": "linear",
        "break_impact": "Order void if NCLT not notified; scheme not filed with RoC",
    },
    "CHAIN_9": {
        "name": "Sick Company Revival",
        "sections": ["253", "255", "257", "258", "261", "262"],
        "type": "linear",
        "break_impact": "Revival scheme lapses if NCLT application not filed in time",
    },
}


# ─────────────────────────────────────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────────────────────────────────────

def setup_logging(verbose: bool = False) -> logging.Logger:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    return logging.getLogger("manus_batch")

logger = setup_logging()


# ─────────────────────────────────────────────────────────────────────────────
# AUTH
# ─────────────────────────────────────────────────────────────────────────────

def get_api_key() -> str:
    api_key = os.getenv("MANUS_API_KEY")
    if not api_key:
        logger.error("MANUS_API_KEY environment variable not set.")
        logger.error("  Windows CMD  : set MANUS_API_KEY=your-key")
        logger.error("  PowerShell   : $env:MANUS_API_KEY='your-key'")
        logger.error("  Mac / Linux  : export MANUS_API_KEY=your-key")
        sys.exit(1)
    return api_key

def auth_headers(api_key: str) -> dict:
    return {"API_KEY": api_key, "Content-Type": "application/json"}


# ─────────────────────────────────────────────────────────────────────────────
# PROMPT LOADER
# ─────────────────────────────────────────────────────────────────────────────

def load_prompt(filepath: Path) -> str:
    if not filepath.is_file():
        logger.error(f"Prompt file not found: {filepath.absolute()}")
        sys.exit(1)
    content = filepath.read_text(encoding="utf-8").strip()
    if not content:
        logger.warning("Prompt file is empty.")
    # Collapse runs of ═══ / ─── separator lines to a single blank line.
    # This reduces prompt token count without changing any instructions.
    content = re.sub(r'[═─━]{10,}', '', content)
    content = re.sub(r'\n{3,}', '\n\n', content)
    return content.strip()


# ─────────────────────────────────────────────────────────────────────────────
# MANUS API — TASK CREATION
# ─────────────────────────────────────────────────────────────────────────────

@retry(
    stop=stop_after_attempt(MAX_RETRIES),
    wait=wait_exponential(multiplier=1, min=RETRY_MIN_WAIT, max=RETRY_MAX_WAIT),
    retry=retry_if_exception_type(
        (ConnectionError, TimeoutError, requests.exceptions.RequestException)
    ),
)
def create_task(
    batch_data: dict,
    system_prompt: str,
    agent_profile: str,
    api_key: str,
) -> Optional[str]:
    """
    Send one JSON batch to Manus AI as a task.
    The batch JSON is embedded directly in the prompt text — no file upload
    needed because batch files are already compact JSON (not PDFs).

    Returns task_id on success, None on failure.
    """
    batch_id = batch_data.get("BATCH_ID", "UNKNOWN")
    section_nos = batch_data.get("SECTIONS_IN_BATCH", [])

    # Build the full prompt: system instructions + batch data embedded as JSON
    full_prompt = (
        f"{system_prompt}\n\n"
        "═══════════════════════════════════════════\n"
        f"INPUT BATCH: {batch_id}\n"
        "═══════════════════════════════════════════\n"
        f"You are processing sections: {', '.join(section_nos)}\n\n"
        "The structured JSON batch data is provided below. "
        "Apply PASS 2 ONLY. Return ONLY a single raw valid JSON object "
        "matching the output schema in Section 15 of the prompt. "
        "No prose, no markdown, no explanation — just {{ and }}.\n\n"
        "BATCH JSON:\n"
        + json.dumps(batch_data, ensure_ascii=False, separators=(',', ':'))
    )

    # "chat" mode: direct LLM call, no browser/VM. Much faster and cheaper.
    payload = {
        "prompt":           full_prompt,
        "agentProfile":     agent_profile,
        "taskMode":         "chat",
        "hideInTaskList":   False,
    }

    logger.info(f"  Creating Manus task for {batch_id} "
                f"({len(section_nos)} sections)...")

    resp = requests.post(
        f"{MANUS_API_BASE}/tasks",
        headers=auth_headers(api_key),
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()

    task_id = data.get("task_id")
    if not task_id:
        logger.error(f"  No task_id in response: {list(data.keys())}")
        return None

    task_url = data.get("task_url", f"https://manus.im/app/{task_id}")
    logger.info(f"  Task created: {task_id}  →  {task_url}")
    return task_id


# ─────────────────────────────────────────────────────────────────────────────
# MANUS API — POLLING
# ─────────────────────────────────────────────────────────────────────────────


def create_mapping_task(batch_data, system_prompt, agent_profile, api_key):
    """
    Send one mapping batch to Manus AI.
    Uses the same MANUS_API_BASE, auth_headers, REQUEST_TIMEOUT as create_task.
    """
    batch_id = batch_data.get("batch_id", "UNKNOWN")
    rule_no  = batch_data.get("rule_no", "?")
    n_cands  = batch_data.get("total_candidates", 0)

    # Use compact JSON (no indentation) to reduce prompt size by ~35%.
    # The batch data is machine-generated — Manus reads it fine without indent.
    batch_json = json.dumps(batch_data, ensure_ascii=False,
                            separators=(',', ':'))
    full_prompt = (
        f"{system_prompt}\n\n"
        f"BATCH:{batch_id} RULE:{rule_no} CANDIDATES:{n_cands}\n"
        "Return ONLY a raw JSON object. No prose. No markdown.\n\n"
        "BATCH DATA:\n"
        + batch_json
    )

    # "chat" mode routes directly to the LLM — no browser/VM/sandbox.
    # This mapping task is pure text analysis: chat mode is both faster
    # (15-60s vs 3-10 min) and cheaper than "agent" mode.
    payload = {
        "prompt":         full_prompt,
        "agentProfile":   agent_profile,
        "taskMode":       "chat",
        "hideInTaskList": False,
    }

    est_tokens = len(full_prompt) // 4
    logger.info(f"  Creating task: {batch_id} "
                f"(rule {rule_no}, {n_cands} candidates, ~{est_tokens:,} tokens)")

    resp = requests.post(
        f"{MANUS_API_BASE}/tasks",
        headers=auth_headers(api_key),
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()

    task_id = data.get("task_id")
    if not task_id:
        logger.error(f"  [{batch_id}] No task_id in response: {list(data.keys())}")
        return None

    task_url = data.get("task_url", f"https://manus.im/app/{task_id}")
    logger.info(f"  [{batch_id}] Task: {task_id}  ->  {task_url}")
    return task_id


def poll_task(task_id: str, api_key: str, batch_id: str) -> Optional[list]:
    """
    Poll GET /v1/tasks/{task_id} until terminal status.
    Returns the output[] list on success, None on failure/timeout.
    """
    headers = {"API_KEY": api_key}
    start = time.time()
    count = 0

    DONE   = {"completed", "succeeded", "success", "finished", "done"}
    FAILED = {"failed", "error", "cancelled", "aborted", "incomplete"}

    while time.time() - start < MAX_POLL_WAIT:
        try:
            count += 1
            resp = requests.get(
                f"{MANUS_API_BASE}/tasks/{task_id}",
                headers=headers,
                timeout=30,
            )

            if resp.status_code == 404:
                if count % 4 == 0:
                    logger.info(f"  [{batch_id}] Initialising... "
                                f"({int(time.time()-start)}s)")
                time.sleep(POLL_INTERVAL)
                continue

            resp.raise_for_status()
            data   = resp.json()
            status = str(data.get("status", "unknown")).lower()

            if status in DONE:
                elapsed = int(time.time() - start)
                credits = data.get("credit_usage", "N/A")
                logger.info(f"  [{batch_id}] ✓ Completed in {elapsed}s "
                            f"| Credits: {credits}")
                return data.get("output", [])

            elif status in FAILED:
                err = data.get("error") or data.get("incomplete_details") or status
                logger.error(f"  [{batch_id}] ✗ Failed: {err}")
                return None

            else:
                if count % 4 == 0:
                    logger.info(f"  [{batch_id}] {status} ... "
                                f"{int(time.time()-start)}s")

            time.sleep(POLL_INTERVAL)

        except Exception as e:
            logger.warning(f"  [{batch_id}] Poll error: {e} — retrying")
            time.sleep(POLL_INTERVAL)

    logger.error(f"  [{batch_id}] Timeout after {MAX_POLL_WAIT}s")
    return None


# ─────────────────────────────────────────────────────────────────────────────
# JSON EXTRACTION FROM MANUS OUTPUT
# ─────────────────────────────────────────────────────────────────────────────

def collect_assistant_texts(output: list) -> list[str]:
    """
    Collect all text blocks from Manus output.
    Scans ALL roles (assistant, tool, system) and ALL block types
    (output_text, text, message) to handle both chat and agent mode responses.
    """
    texts = []
    if not isinstance(output, list):
        return texts
    for item in output:
        if not isinstance(item, dict):
            continue
        # Skip user messages (they are our own input)
        if item.get("role") == "user":
            continue
        for block in item.get("content") or []:
            if not isinstance(block, dict):
                continue
            # Accept any text-carrying block type
            text = block.get("text", "").strip()
            if text:
                texts.append(text)
    return texts


def try_parse_json(text: str) -> Optional[dict]:
    if not text or not text.strip():
        return None
    # 1. Direct parse
    try:
        r = json.loads(text)
        if isinstance(r, dict):
            return r
    except (json.JSONDecodeError, ValueError):
        pass
    # 2. Markdown fences
    for pat in [r"```json\s*(.*?)\s*```", r"```\s*(.*?)\s*```"]:
        for m in re.findall(pat, text, re.DOTALL):
            try:
                r = json.loads(m.strip())
                if isinstance(r, dict):
                    return r
            except (json.JSONDecodeError, ValueError):
                continue
    # 3. Brace extraction
    s, e = text.find("{"), text.rfind("}")
    if s != -1 and e > s:
        candidate = text[s:e+1]
        try:
            r = json.loads(candidate)
            if isinstance(r, dict):
                return r
        except (json.JSONDecodeError, ValueError):
            pass
        # 4. Trailing comma repair
        repaired = re.sub(r",\s*}", "}", candidate)
        repaired = re.sub(r",\s*]", "]", repaired)
        try:
            r = json.loads(repaired)
            if isinstance(r, dict):
                return r
        except (json.JSONDecodeError, ValueError):
            pass
    return None


def extract_json_from_output(output: list, responses_dir: Path,
                              batch_id: str) -> Optional[dict]:
    texts = collect_assistant_texts(output)
    if not texts:
        logger.error(f"  [{batch_id}] No assistant blocks found in output")
        return None

    # Save every block for debugging
    responses_dir.mkdir(parents=True, exist_ok=True)
    for i, text in enumerate(texts):
        debug_path = responses_dir / f"{batch_id}_block_{i+1}.txt"
        debug_path.write_text(text, encoding="utf-8")

    # Try LAST → FIRST (last block = final answer)
    for i, text in enumerate(reversed(texts)):
        result = try_parse_json(text)
        if result:
            logger.debug(f"  [{batch_id}] JSON found in block "
                         f"{len(texts)-i}/{len(texts)}")
            return result

    logger.error(f"  [{batch_id}] No valid JSON in any of "
                 f"{len(texts)} block(s)")
    logger.error(f"  → Check {responses_dir}/{batch_id}_block_*.txt")
    return None


# ─────────────────────────────────────────────────────────────────────────────
# PROCESS ONE BATCH  (create task → poll → extract JSON → save)
# ─────────────────────────────────────────────────────────────────────────────

def process_batch(
    batch_file: Path,
    system_prompt: str,
    agent_profile: str,
    api_key: str,
    responses_dir: Path,
) -> Optional[dict]:
    """
    Full lifecycle for one batch:
      1. Load batch JSON from disk
      2. Send to Manus AI
      3. Poll until done
      4. Extract JSON from response
      5. Save raw response + extracted JSON
      6. Return the extracted compliance dict
    """
    batch_id = batch_file.stem  # e.g. "BATCH_011"
    logger.info(f"\n{'─'*60}")
    logger.info(f"Processing: {batch_id}")

    # Load batch
    with open(batch_file, encoding="utf-8") as f:
        batch_data = json.load(f)

    section_nos = batch_data.get("SECTIONS_IN_BATCH", [])
    logger.info(f"  Sections  : {', '.join(section_nos[:8])}"
                f"{'...' if len(section_nos) > 8 else ''}")
    est = batch_data.get('ESTIMATED_TOKENS', '?')
    logger.info(f"  Est tokens: {est:,}" if isinstance(est, int) else f"  Est tokens: {est}")

    # Create task
    task_id = create_task(batch_data, system_prompt, agent_profile, api_key)
    if not task_id:
        logger.error(f"  [{batch_id}] Task creation failed")
        return None

    # Save task_id for recovery
    (responses_dir / f"{batch_id}_task_id.txt").write_text(task_id)

    # Poll
    output_list = poll_task(task_id, api_key, batch_id)
    if not output_list:
        return None

    # Save raw response
    raw_path = responses_dir / f"{batch_id}_raw.json"
    raw_path.write_text(
        json.dumps({"task_id": task_id, "output": output_list},
                   indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # Extract compliance JSON
    result = extract_json_from_output(output_list, responses_dir, batch_id)
    if not result:
        return None

    # Validate it has the sections we expect
    returned_sections = {
        s.get("section_no") for s in result.get("sections", [])
    }
    missing = set(section_nos) - returned_sections
    if missing:
        logger.warning(f"  [{batch_id}] Manus did not return "
                       f"{len(missing)} section(s): {sorted(missing)}")

    # Save extracted response
    resp_path = responses_dir / f"{batch_id}_response.json"
    resp_path.write_text(
        json.dumps(result, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.info(f"  [{batch_id}] ✓ Saved: {resp_path.name}")

    return result


# ─────────────────────────────────────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════════════
#  ASSEMBLY ENGINE  —  100% Python, zero Manus AI
# ══════════════════════════════════════════════════════════════════════════════
# ─────────────────────────────────────────────────────────────────────────────

def load_all_responses(responses_dir: Path,
                       manifest: dict) -> dict[str, dict]:
    """
    Load every BATCH_XXX_response.json from the responses directory.
    Returns a dict keyed by batch_id → response dict.
    Warns about any missing batches.
    """
    responses = {}
    expected = {b["batch_id"] for b in manifest["batches"]}

    for batch_meta in manifest["batches"]:
        bid  = batch_meta["batch_id"]
        path = responses_dir / f"{bid}_response.json"
        if path.exists():
            with open(path, encoding="utf-8") as f:
                responses[bid] = json.load(f)
        else:
            items = batch_meta.get('sections') or batch_meta.get('schedules') or []
            logger.warning(f"  Missing response for {bid} — "
                           f"sections/schedules {items[:4]} ...")

    found = set(responses.keys())
    missing = expected - found
    if missing:
        logger.warning(f"  {len(missing)} batch(es) without responses "
                       f"will have empty compliance fields")
    else:
        logger.info(f"  All {len(responses)} batch responses loaded")

    return responses


def _canonical_batch_id(bid: str) -> str:
    """Strip sub-batch letter suffix: BATCH_002_A → BATCH_002"""
    import re
    return re.sub(r"_[A-Z]+$", "", bid)


def build_compliance_index(responses: dict[str, dict]) -> dict[str, dict]:
    """
    Flatten all Manus responses into a single dict:
        section_no → compliance fields dict

    MERGE RULE: When BATCH_002 is split into BATCH_002_A/B, both return the
    same section_no. Their compliance fields are MERGED (lists appended) not
    overwritten. Detected by comparing canonical batch IDs (stripping _A/_B).
    Genuine duplicates from different parent batches: warn, last write wins.
    """
    index: dict[str, dict] = {}
    index_source: dict[str, str] = {}

    COMPLIANCE_FIELDS = [
        "compliance_activities",
        "compliance_chains",
        "scheduled_events",
        "unscheduled_events",
        "penalties",
    ]

    for bid, response in responses.items():
        canonical = _canonical_batch_id(bid)

        for sec in response.get("sections", []):
            sec_no = sec.get("section_no")
            if not sec_no:
                continue

            incoming = {field: sec.get(field, []) for field in COMPLIANCE_FIELDS}

            if sec_no not in index:
                index[sec_no]        = incoming
                index_source[sec_no] = canonical

            elif index_source[sec_no] == canonical:
                for field in COMPLIANCE_FIELDS:
                    existing = index[sec_no][field]
                    id_field = (
                        "activity_id" if "activit" in field else
                        "penalty_id"  if "penalt"  in field else
                        "event_id"
                    )
                    existing_ids = {
                        item.get(id_field) for item in existing
                        if isinstance(item, dict) and item.get(id_field)
                    }
                    for item in incoming[field]:
                        if not isinstance(item, dict):
                            continue
                        item_id = item.get(id_field)
                        if item_id and item_id in existing_ids:
                            continue
                        existing.append(item)
                        if item_id:
                            existing_ids.add(item_id)
                logger.debug(f"  Merged sub-batch {bid} into section {sec_no}")

            else:
                logger.warning(
                    f"  Duplicate section {sec_no}: already from "
                    f"{index_source[sec_no]}, now seen in {bid} — last write wins"
                )
                index[sec_no]        = incoming
                index_source[sec_no] = canonical

    logger.info(f"  Compliance index built: {len(index)} sections enriched")
    return index


def merge_structure_and_compliance(
    statute_structure: dict,
    compliance_index: dict[str, dict],
) -> list[dict]:
    """
    Python does the merge.

    For every section in statute_structure['sections']:
      1. Copy all structural fields (section_no, chapter_no, title,
         subsections, provisos, etc.) verbatim
      2. Inject the 5 compliance fields from compliance_index
      3. If no compliance data exists for that section, inject empty arrays

    Returns the merged sections list.
    """
    EMPTY_COMPLIANCE = {
        "compliance_activities": [],
        "compliance_chains":     [],
        "scheduled_events":      [],
        "unscheduled_events":    [],
        "penalties":             [],
    }

    merged_sections = []
    enriched = 0
    empty    = 0

    for section in statute_structure.get("sections", []):
        sec_no = section.get("section_no")
        compliance = compliance_index.get(sec_no, {})

        merged = dict(section)   # copy all structural fields
        if compliance:
            merged.update(compliance)
            enriched += 1
        else:
            merged.update(EMPTY_COMPLIANCE)
            empty += 1

        merged_sections.append(merged)

    logger.info(f"  Merge: {enriched} sections enriched, "
                f"{empty} with empty compliance (no Manus response)")
    return merged_sections


# ─────────────────────────────────────────────────────────────────────────────
# COMPLIANCE CHAIN ASSEMBLY  (Python builds compliance_chains_index)
# ─────────────────────────────────────────────────────────────────────────────

def assemble_compliance_chains_index(merged_sections: list[dict]) -> list[dict]:
    """
    Python assembles the top-level compliance_chains_index[] from per-section
    chain fragments that Manus placed in compliance_chains[].

    Algorithm:
    1. Collect every compliance_chains[] entry from every section
    2. Group by chain_id
    3. Sort each group by step_no
    4. Fill in chain metadata from KNOWN_CHAINS
    5. Return compliance_chains_index[]

    This is entirely Python — Manus AI only provides the raw per-section
    fragments; Python assembles and orders them.
    """
    # Collect all chain fragments: chain_id → list of step objects
    chain_fragments: dict[str, list] = defaultdict(list)

    for section in merged_sections:
        sec_no = section.get("section_no")
        for chain_entry in section.get("compliance_chains", []):
            chain_id = chain_entry.get("chain_id")
            if not chain_id:
                continue
            # Enrich the fragment with the section_no (may not be in it)
            fragment = dict(chain_entry)
            fragment["section_no"] = sec_no
            chain_fragments[chain_id].append(fragment)

    if not chain_fragments:
        logger.warning("  No chain fragments found across all sections")
        return []

    chains_index = []

    for chain_id, fragments in sorted(chain_fragments.items()):
        # Sort fragments by step_no
        fragments_sorted = sorted(fragments, key=lambda x: x.get("step_no", 999))

        # Build ordered steps list
        steps = []
        for frag in fragments_sorted:
            steps.append({
                "step_no":     frag.get("step_no"),
                "section_no":  frag.get("section_no"),
                "activity_id": frag.get("activity_id"),
                "description": _describe_chain_step(
                    frag.get("activity_id", ""),
                    frag.get("section_no", ""),
                    merged_sections,
                ),
                "is_chain_start": frag.get("is_chain_start", False),
                "is_chain_end":   frag.get("is_chain_end", False),
                "cross_batch":    frag.get("cross_batch", False),
            })

        # Get known chain metadata (or build generic)
        known = KNOWN_CHAINS.get(chain_id, {})
        chain_name = (
            known.get("name")
            or fragments_sorted[0].get("chain_name")
            or chain_id
        )
        chain_type   = known.get("type", "linear")
        break_impact = known.get(
            "break_impact",
            f"Breaking this chain interrupts {chain_name} compliance sequence"
        )

        chains_index.append({
            "chain_id":     chain_id,
            "chain_name":   chain_name,
            "total_steps":  len(steps),
            "steps":        steps,
            "chain_type":   chain_type,
            "break_impact": break_impact,
        })

        logger.info(f"  Chain {chain_id} ({chain_name}): "
                    f"{len(steps)} step(s) assembled")

    logger.info(f"  compliance_chains_index: {len(chains_index)} chain(s) built")
    return chains_index


def _describe_chain_step(activity_id: str, section_no: str,
                          merged_sections: list[dict]) -> str:
    """
    Look up the action_type for an activity_id from merged sections.
    Returns the action_type string, or a fallback description.
    """
    for section in merged_sections:
        if section.get("section_no") != section_no:
            continue
        for act in section.get("compliance_activities", []):
            if act.get("activity_id") == activity_id:
                return act.get("action_type", activity_id)
    return activity_id


# ─────────────────────────────────────────────────────────────────────────────
# CROSS-BATCH DEPENDENCY VALIDATION  (Python validates links)
# ─────────────────────────────────────────────────────────────────────────────

def validate_cross_batch_links(merged_sections: list[dict]) -> dict:
    """
    Python validates every depends_on and enables reference globally.

    Collects all activity_ids that exist → checks every depends_on / enables
    reference points to a real activity_id.

    Returns a validation report dict.
    """
    # Build global set of all activity_ids
    all_activity_ids: set[str] = set()
    for section in merged_sections:
        for act in section.get("compliance_activities", []):
            aid = act.get("activity_id")
            if aid:
                all_activity_ids.add(aid)

    broken_depends_on: list[dict] = []
    broken_enables:    list[dict] = []
    total_links = 0

    for section in merged_sections:
        sec_no = section.get("section_no")
        for act in section.get("compliance_activities", []):
            aid = act.get("activity_id")

            for dep in act.get("depends_on", []):
                total_links += 1
                if dep not in all_activity_ids:
                    broken_depends_on.append({
                        "section":     sec_no,
                        "activity":    aid,
                        "broken_link": dep,
                        "field":       "depends_on",
                    })

            for ena in act.get("enables", []):
                total_links += 1
                if ena not in all_activity_ids:
                    broken_enables.append({
                        "section":     sec_no,
                        "activity":    aid,
                        "broken_link": ena,
                        "field":       "enables",
                    })

    all_broken = broken_depends_on + broken_enables
    report = {
        "total_activity_ids":   len(all_activity_ids),
        "total_links_checked":  total_links,
        "broken_links":         len(all_broken),
        "broken_depends_on":    broken_depends_on,
        "broken_enables":       broken_enables,
        "status":               "PASS" if not all_broken else "WARNINGS",
    }

    if all_broken:
        logger.warning(f"  Cross-batch links: {len(all_broken)} broken reference(s)")
        for item in all_broken[:10]:   # show first 10
            logger.warning(f"    {item['activity']} → {item['field']}: "
                           f"'{item['broken_link']}' not found")
        if len(all_broken) > 10:
            logger.warning(f"    ... and {len(all_broken)-10} more")
    else:
        logger.info(f"  Cross-batch links: all {total_links} references valid ✓")

    return report


# ─────────────────────────────────────────────────────────────────────────────
# FINAL ASSEMBLY
# ─────────────────────────────────────────────────────────────────────────────

def assemble_final_output(
    statute_structure: dict,
    merged_sections: list[dict],
    chains_index: list[dict],
    validation_report: dict,
    manifest: dict,
) -> dict:
    """
    Build the complete final JSON output.

    Structure:
    {
      law:                    { name, year, jurisdiction, ... }
      law_version:            { version_no, effective_at, ... }
      extraction_meta:        { batches processed, timestamps, validation }
      compliance_chains_index: [ ... ]   ← assembled by Python
      sections:               [ ... ]   ← merged structure + compliance
      definitions:            [ ... ]   ← from statute_structure (if present)
      schedules:              [ ... ]   ← from statute_structure
    }
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Law metadata from manifest / structure
    law_name = manifest.get("law_name") or statute_structure.get("law_name", "")
    law_year = manifest.get("law_year") or statute_structure.get("law_year")

    return {
        "law": {
            "name":              law_name,
            "year":              law_year,
            "jurisdiction":      "India",
            "jurisdiction_type": "central",
            "amendments":        statute_structure.get("amendments", []),
        },

        "law_version": {
            "version_no":    "1.0",
            "effective_at":  f"{law_year}-01-01" if law_year else None,
            "description":   "Assembled from batched Manus AI extraction",
            "assembled_at":  now,
        },

        "extraction_meta": {
            "total_batches":          manifest.get("total_batches"),
            "total_sections":         manifest.get("total_sections"),
            "sections_enriched":      len([
                s for s in merged_sections
                if s.get("compliance_activities")
            ]),
            "total_compliance_acts":  sum(
                len(s.get("compliance_activities", []))
                for s in merged_sections
            ),
            "total_penalties":        sum(
                len(s.get("penalties", []))
                for s in merged_sections
            ),
            "total_chains":           len(chains_index),
            "validation":             validation_report,
            "assembled_at":           now,
        },

        # ── Top-level chain index assembled by Python ──────────────────────
        "compliance_chains_index": chains_index,

        # ── All sections: structure + compliance merged ────────────────────
        "sections": merged_sections,

        # ── Definitions from statute_structure ────────────────────────────
        "definitions": statute_structure.get("definitions", []),

        # ── Schedules from statute_structure ──────────────────────────────
        "schedules": statute_structure.get("schedules", []),
    }


# ─────────────────────────────────────────────────────────────────────────────
# SAVE OUTPUT
# ─────────────────────────────────────────────────────────────────────────────

def save_final_output(data: dict, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    ts   = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = output_dir / f"final_compliance_{ts}.json"
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.info(f"✓ Final output saved: {path.absolute()}")
    return path


def save_validation_report(report: dict, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "validation_report.json"
    path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


# ─────────────────────────────────────────────────────────────────────────────
# PROGRESS TRACKER  (resume support)
# ─────────────────────────────────────────────────────────────────────────────

def load_progress(responses_dir: Path) -> set[str]:
    """
    Returns set of batch_ids that already have a _response.json saved.
    Used by --resume to skip completed batches.
    """
    completed = set()
    for path in responses_dir.glob("BATCH_*_response.json"):
        # Extract batch_id from filename: BATCH_011_response.json → BATCH_011
        bid = path.stem.replace("_response", "")
        completed.add(bid)
    return completed


# ─────────────────────────────────────────────────────────────────────────────
# PRINT SUMMARY
# ─────────────────────────────────────────────────────────────────────────────

def print_summary(final_data: dict, elapsed: float):
    meta = final_data.get("extraction_meta", {})
    val  = meta.get("validation", {})
    sep  = "═" * 60

    logger.info(sep)
    logger.info("EXTRACTION + ASSEMBLY COMPLETE")
    logger.info(sep)
    logger.info(f"  Total time          : {elapsed:.1f}s")
    logger.info(f"  Sections total      : {meta.get('total_sections', '?')}")
    logger.info(f"  Sections enriched   : {meta.get('sections_enriched', '?')}")
    logger.info(f"  Compliance acts     : {meta.get('total_compliance_acts', '?')}")
    logger.info(f"  Penalties           : {meta.get('total_penalties', '?')}")
    logger.info(f"  Compliance chains   : {meta.get('total_chains', '?')}")
    logger.info(f"  Cross-batch links   : {val.get('total_links_checked', '?')} checked")
    logger.info(f"  Broken links        : {val.get('broken_links', '?')}")
    logger.info(f"  Validation status   : {val.get('status', '?')}")
    logger.info(sep)


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Process statute JSON batches through Manus AI "
            "and assemble the final compliance output."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Full run — send all batches, assemble, validate
  python manus_batch_extractor.py

  # Resume after interruption — skip already-completed batches
  python manus_batch_extractor.py --resume

  # Re-run specific failed batches only
  python manus_batch_extractor.py --only BATCH_002 BATCH_015

  # Skip Manus API — just assemble existing responses
  python manus_batch_extractor.py --assemble-only

  # Use faster/cheaper model
  python manus_batch_extractor.py --model manus-1.6-lite
        """,
    )

    p.add_argument(
        "--batches-dir",  type=Path, default=Path("batches"),
        help="Directory containing BATCH_NNN.json files (default: ./batches)",
    )
    p.add_argument(
        "--structure", type=Path, default=Path("statute_structure.json"),
        help="Path to statute_structure.json (default: ./statute_structure.json)",
    )
    p.add_argument(
        "--prompt", type=Path, default=Path("prompt.txt"),
        help="Path to prompt v4 text file (default: ./prompt.txt)",
    )
    p.add_argument(
        "--responses-dir", type=Path, default=Path("manus_responses"),
        help="Where to save raw Manus responses (default: ./manus_responses)",
    )
    p.add_argument(
        "--output-dir", type=Path, default=Path("output"),
        help="Where to save final assembled output (default: ./output)",
    )
    p.add_argument(
        "--model", type=str, default=DEFAULT_PROFILE,
        choices=["manus-1.6", "manus-1.6-lite", "manus-1.6-max"],
        help=f"Manus agent profile (default: {DEFAULT_PROFILE})",
    )
    p.add_argument(
        "--resume", action="store_true",
        help="Skip batches that already have a saved response",
    )
    p.add_argument(
        "--only", nargs="+", metavar="BATCH_ID",
        help="Process only these batch IDs (e.g. --only BATCH_002 BATCH_015)",
    )
    p.add_argument(
        "--assemble-only", action="store_true",
        help="Skip Manus API — assemble from existing responses only",
    )
    p.add_argument(
        "--verbose", "-v", action="store_true",
        help="Enable debug logging",
    )
    p.add_argument(
        "--delay", type=float, default=2.0,
        help="Seconds to wait between batch submissions (default: 2.0)",
    )
    p.add_argument(
        "--mode", type=str, default="act",
        choices=["act", "mapping_single"],
        help="act = Companies Act extraction (default) | mapping_single = single-pass rule mapping",
    )
    p.add_argument(
        "--mapping-batches-dir", type=Path, default=Path("mapping_batches_v2"),
        help="Folder with mapping batch files (default: mapping_batches_v2/)",
    )
    p.add_argument(
        "--mapping-responses-dir", type=Path, default=Path("mapping_responses"),
        help="Where to save mapping responses (default: mapping_responses/)",
    )

    return p.parse_args()


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────



# ─────────────────────────────────────────────────────────────────────────────
# NEW ACTIVITY POST-PROCESSOR
# ─────────────────────────────────────────────────────────────────────────────

# Required fields every compliance activity must have
_REQUIRED_ACTIVITY_FIELDS = [
    "activity_title", "action_type", "compliance_type", "obligated_party",
    "applicable_to", "deadline_text", "deadline_days", "frequency",
    "schedule_anchor", "authority", "form_reference", "events", "event_type",
    "depends_on", "enables", "urgency_level", "exceptions", "obligation_text",
    "plain_language_summary", "specific_actions", "dependency_explanation",
    "source", "source_rule", "source_document", "authorising_section",
]

# Counters keyed by authorising_section to generate unique IDs
_new_activity_counters: dict = {}


def _generate_activity_id(new_act: dict, batch_data: dict) -> str:
    """
    Generate a unique activity_id for a new activity from Rules.
    Format: RULE_{authorising_section}_{DOC_ABBREV}_{N}
    Example: RULE_247_RV_1
    """
    auth_sec = (
        new_act.get("authorising_section")
        or batch_data.get("authorising_section", "")
        or "0"
    )
    # Build a short document abbreviation from the doc stem
    doc_stem = batch_data.get("doc_stem", batch_data.get("document", ""))
    # Take first letters of significant words
    words = [w for w in doc_stem.replace("_", " ").split()
             if w.lower() not in {"the", "companies", "and", "of", "rules", "act"}]
    abbrev = "".join(w[0].upper() for w in words[:3]) or "RUL"

    key = f"{auth_sec}_{abbrev}"
    _new_activity_counters[key] = _new_activity_counters.get(key, 0) + 1
    return f"RULE_{auth_sec}_{abbrev}_{_new_activity_counters[key]}"


def _fill_defaults(new_act: dict) -> dict:
    """Fill any missing required fields with safe defaults."""
    defaults = {
        "action_type":            new_act.get("obligation_text", "")[:100],
        "compliance_type":        "event_based",
        "obligated_party":        "other",
        "applicable_to":          "",
        "deadline_text":          None,
        "deadline_days":          None,
        "frequency":              "one_time",
        "schedule_anchor":        None,
        "authority":              None,
        "form_reference":         None,
        "events":                 None,
        "event_type":             "none",
        "depends_on":             [],
        "enables":                [],
        "urgency_level":          "medium",
        "exceptions":             [],
        "obligation_text":        "",
        "plain_language_summary": "",
        "specific_actions":       [],
        "dependency_explanation": "",
        "source":                 "rules",
        "source_rule":            "",
        "source_document":        "",
        "authorising_section":    "",
    }
    for field, default in defaults.items():
        if field not in new_act or new_act[field] is None:
            if field not in new_act:
                new_act[field] = default
    return new_act


def post_process_result(result: dict, batch_data: dict) -> dict:
    """
    Post-process a Manus mapping result:

    1. If result=new_activity and new_activity is null/string/missing:
       Repair — convert new_activity_note to stub structured object.

    2. If result=new_activity and new_activity is a proper dict:
       - Auto-generate activity_id
       - Fill missing required fields with defaults
       - Validate all required fields are present
       - Stamp source metadata

    3. If result=no_match but rule clearly has SHALL obligations:
       Log a warning (human review needed — prompt should catch this).

    Returns the repaired result dict.
    """
    result_type = result.get("result", "")
    rule_no     = str(result.get("rule_no", batch_data.get("rule_no", "?")))
    doc         = result.get("document", batch_data.get("document", ""))

    if result_type != "new_activity":
        return result

    new_act = result.get("new_activity")

    # ── Case: new_activity is None or a string (old prompt behaviour) ──────────
    if new_act is None or isinstance(new_act, str):
        note = (
            result.get("new_activity_note")
            or (new_act if isinstance(new_act, str) else "")
            or "New compliance obligation from Rules."
        )
        logger.warning(
            f"  new_activity is {type(new_act).__name__} — "
            f"converting note to stub activity"
        )
        new_act = {
            "activity_title":         f"[STUB — REVIEW] Rule {rule_no} obligation",
            "action_type":            note[:200],
            "obligation_text":        note,
            "plain_language_summary": note,
            "specific_actions":       [
                f"1. Review Rule {rule_no} of {doc} for exact obligations."
            ],
            "dependency_explanation": "REQUIRES: Review required. ENABLES: Unknown.",
            "source":                 "rules",
            "source_rule":            rule_no,
            "source_document":        doc,
            "authorising_section":    (
                batch_data.get("authorising_section", "")
                or batch_data.get("sections_used", [""])[0]
                if batch_data.get("sections_used") else ""
            ),
        }

    if not isinstance(new_act, dict):
        logger.error(f"  new_activity is unexpected type {type(new_act)} — skipping")
        return result

    # ── Stamp source metadata ──────────────────────────────────────────────────
    new_act.setdefault("source",           "rules")
    new_act.setdefault("source_rule",      rule_no)
    new_act.setdefault("source_document",  doc)
    if not new_act.get("authorising_section"):
        secs = batch_data.get("sections_used", [])
        new_act["authorising_section"] = secs[0] if secs else ""

    # ── Fill missing fields with defaults ─────────────────────────────────────
    new_act = _fill_defaults(new_act)

    # ── Generate activity_id ───────────────────────────────────────────────────
    if not new_act.get("activity_id"):
        new_act["activity_id"] = _generate_activity_id(new_act, batch_data)

    # ── Validate all required fields present ──────────────────────────────────
    missing = [f for f in _REQUIRED_ACTIVITY_FIELDS if f not in new_act]
    if missing:
        logger.warning(f"  new_activity missing fields: {missing} — filled with defaults")

    result["new_activity"] = new_act
    # Keep note for backward compat
    result["new_activity_note"] = new_act.get("plain_language_summary", "")

    logger.info(
        f"  new_activity: id={new_act.get('activity_id')} "
        f"type={new_act.get('compliance_type')} "
        f"party={new_act.get('obligated_party')}"
    )
    return result


def save_new_activities(results: list, responses_dir) -> None:
    """
    Collect ALL new_activity objects and save to new_activities.json.

    Sources (both are used):
      1. results[] — from the current run (in-memory)
      2. All response files on disk — captures previous --resume runs
         so new_activities.json is always COMPLETE, not just current run.
    """
    from pathlib import Path
    responses_dir = Path(responses_dir)
    seen_batch_ids = set()
    new_acts = []

    def _extract_act(r, batch_id):
        """Safely extract new_activity dict from a response."""
        na = r.get("new_activity")
        if na is None:
            return None
        if isinstance(na, dict):
            act = na.copy()
        elif isinstance(na, str):
            # Manus returned a string instead of object — make stub
            act = {
                "activity_title": f"[STUB] Rule {r.get('rule_no','?')} obligation",
                "obligation_text": na[:500],
                "source": "rules",
                "source_rule": str(r.get("rule_no", "")),
                "source_document": r.get("document", ""),
            }
        else:
            logger.warning(f"  new_activity unexpected type {type(na)} for {batch_id}")
            return None
        act["_batch_id"] = batch_id
        return act

    # Source 1: in-memory results from current run
    for r in results:
        if not r or r.get("result") != "new_activity":
            continue
        batch_id = r.get("batch_id", "")
        if batch_id in seen_batch_ids:
            continue
        act = _extract_act(r, batch_id)
        if act:
            new_acts.append(act)
            seen_batch_ids.add(batch_id)

    # Source 2: ALL response files on disk (captures previous --resume runs)
    if responses_dir.exists():
        for f in sorted(responses_dir.glob("*.json")):
            if f.stem.endswith("_raw") or f.stem.endswith("_block"):
                continue
            if f.name == "new_activities.json":
                continue
            batch_id = f.stem
            if batch_id in seen_batch_ids:
                continue
            try:
                with open(f, encoding="utf-8") as fp:
                    r = json.load(fp)
                if r.get("result") == "new_activity":
                    act = _extract_act(r, batch_id)
                    if act:
                        new_acts.append(act)
                        seen_batch_ids.add(batch_id)
            except Exception as e:
                logger.warning(f"  Could not read {f.name}: {e}")

    if not new_acts:
        logger.info("  No new_activity results found")
        return

    out_path = responses_dir / "new_activities.json"
    out_path.write_text(
        json.dumps({"total": len(new_acts), "activities": new_acts},
                   indent=2, ensure_ascii=False),
        encoding="utf-8"
    )
    logger.info(f"  Saved {len(new_acts)} new activities -> {out_path.name}")


def process_mapping_batch(batch_file, system_prompt, agent_profile,
                          api_key, responses_dir):
    """
    Full lifecycle for one mapping batch:
    Load -> Send to Manus -> Poll -> Extract JSON -> Validate -> Save
    """
    batch_id = batch_file.stem
    logger.info(f"\n{'─'*60}")
    logger.info(f"Mapping: {batch_id}")

    with open(batch_file, encoding="utf-8") as f:
        batch_data = json.load(f)

    logger.info(f"  Rule:{batch_data.get('rule_no','?')}  "
                f"Title:{str(batch_data.get('rule',{}).get('rule_title',''))[:40]}  "
                f"Candidates:{batch_data.get('total_candidates',0)}  "
                f"Tokens:~{batch_data.get('estimated_tokens',0)}")

    # Send to Manus
    task_id = create_mapping_task(batch_data, system_prompt, agent_profile, api_key)
    if not task_id:
        return None

    # Poll until done
    output = poll_task(task_id, api_key, batch_id)
    if not output:
        return None

    # Save raw response
    responses_dir.mkdir(parents=True, exist_ok=True)
    raw_path = responses_dir / f"{batch_id}_raw.json"
    raw_path.write_text(
        json.dumps({"task_id": task_id, "output": output}, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    # Extract JSON from response
    result = extract_json_from_output(output, responses_dir, batch_id)
    if not result:
        logger.error(f"  [{batch_id}] Could not extract JSON from response")
        return None

    # Validate key fields
    if "result" not in result:
        logger.warning(f"  [{batch_id}] Response missing 'result' field")
    if result.get("result") == "confirmed" and not result.get("maps_to"):
        logger.warning(f"  [{batch_id}] result=confirmed but maps_to is empty")

    # Post-process: structure new_activity, generate IDs, fill defaults
    result = post_process_result(result, batch_data)

    # Save extracted result
    out_path = responses_dir / f"{batch_id}.json"
    out_path.write_text(
        json.dumps(result, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )
    logger.info(f"  [{batch_id}] result={result.get('result','?')}  "
                f"mapped={len(result.get('maps_to',[]))}  saved->{out_path.name}")
    return result


def run_single_pass_mode(args, system_prompt, api_key):
    """
    Run single-pass mapping — identification + enrichment in one Manus call per rule.
    Reads from --mapping-batches-dir (default: mapping_batches_v2/)
    Saves to --mapping-responses-dir (default: mapping_responses/)
    """
    batches_dir   = args.mapping_batches_dir
    responses_dir = args.mapping_responses_dir

    if not batches_dir.exists():
        logger.error(f"Batches folder not found: {batches_dir}")
        logger.error("Run mapping_single_pass_builder.py first")
        return

    # Collect all batch files
    batch_files = sorted(batches_dir.glob("BATCH_*.json"))

    # --only filter
    if args.only:
        only_set    = set(args.only)
        batch_files = [f for f in batch_files if f.stem in only_set]
        logger.info(f"--only: {len(batch_files)} batch(es) selected")

    if not batch_files:
        logger.error(f"No BATCH_*.json files found in {batches_dir}")
        return

    # --resume: skip already completed
    completed = set()
    if args.resume and responses_dir.exists():
        completed = {
            f.stem for f in responses_dir.glob("*.json")
            if not f.stem.endswith("_raw") and not f.stem.endswith("_block")
        }
        logger.info(f"Resume: {len(completed)} already done, skipping")

    logger.info("=" * 60)
    logger.info(f"Mode: mapping_single | Batches: {len(batch_files)} | "
                f"Already done: {len(completed)}")
    logger.info("=" * 60)

    processed, failed, all_results = 0, [], []

    for bf in batch_files:
        if args.resume and bf.stem in completed:
            logger.info(f"  Skip {bf.stem}")
            continue

        if getattr(args, "assemble_only", False):
            continue

        result = process_mapping_batch(
            batch_file    = bf,
            system_prompt = system_prompt,
            agent_profile = args.model,
            api_key       = api_key,
            responses_dir = responses_dir,
        )

        if result is None:
            logger.error(f"  FAILED: {bf.stem}")
            failed.append(bf.stem)
        else:
            processed += 1
        all_results.append(result)

        time.sleep(args.delay)

    # Save all new activities to a single file
    save_new_activities(all_results, responses_dir)

    # Summary
    new_act_count = sum(1 for r in all_results if r and r.get("result") == "new_activity")
    confirmed_count = sum(1 for r in all_results if r and r.get("result") == "confirmed")
    logger.info("=" * 60)
    logger.info(f"Mapping complete")
    logger.info(f"  Processed   : {processed}")
    logger.info(f"  Confirmed   : {confirmed_count}")
    logger.info(f"  New activity: {new_act_count}")
    logger.info(f"  Failed      : {len(failed)}")
    if failed:
        logger.warning(f"  Failed IDs: {failed}")
        logger.info("  Tip: re-run with --resume to retry failed batches")


def main():
    args  = parse_args()
    global logger
    logger = setup_logging(args.verbose)
    start  = time.time()

    sep = "═" * 60
    logger.info(sep)
    logger.info("Manus Batch Compliance Extractor")
    logger.info(sep)

    # ── Route to mapping mode BEFORE manifest check ─────────────────────────
    if args.mode == "mapping_single":
        api_key       = get_api_key()
        system_prompt = load_prompt(args.prompt)
        run_single_pass_mode(args, system_prompt, api_key)
        return

    # ── Load manifest ────────────────────────────────────────────────────────
    manifest_path = args.batches_dir / "batch_manifest.json"
    if not manifest_path.exists():
        logger.error(f"Manifest not found: {manifest_path}")
        logger.error("Run batch_sections.py first to create batches/")
        sys.exit(1)
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)

    total_batches = manifest["total_batches"]
    logger.info(f"Law         : {manifest.get('law_name', '?')}")
    logger.info(f"Batches     : {total_batches}")
    logger.info(f"Sections    : {manifest['total_sections']}")
    logger.info(f"Mode        : "
                f"{'assemble-only' if args.assemble_only else 'full'}"
                f"{' (resume)' if args.resume else ''}")

    # ── Load statute structure ───────────────────────────────────────────────
    if not args.structure.exists():
        logger.error(f"statute_structure.json not found: {args.structure}")
        sys.exit(1)
    with open(args.structure, encoding="utf-8") as f:
        statute_structure = json.load(f)
    logger.info(f"Structure   : {len(statute_structure.get('sections',[]))} sections loaded")

    # ── Determine which batches to process ──────────────────────────────────
    args.responses_dir.mkdir(parents=True, exist_ok=True)
    completed_batches = load_progress(args.responses_dir)

    if args.only:
        # --only: resolve each ID directly from disk — works for both
        # original batches (BATCH_002) and sub-batches (BATCH_002_A, BATCH_002_AA)
        batch_files = []
        for bid in args.only:
            bf = args.batches_dir / f"{bid}.json"
            if bf.exists():
                batch_files.append(bf)
            else:
                logger.warning(f"  --only: {bid}.json not found in {args.batches_dir}")
        batch_files = sorted(batch_files)
        logger.info(f"  --only: processing {len(batch_files)} batch(es)")
    else:
        # Full run: match BATCH_<digits>[_<letters>].json
        # Covers: BATCH_002.json, BATCH_002_A.json, BATCH_002_AA.json etc.
        # Excludes: batch_manifest.json, validation_report.json
        batch_files = sorted(args.batches_dir.glob("BATCH_*.json"))
        batch_files = [
            f for f in batch_files
            if re.match(r"BATCH_\d+(_[A-Z]+)?\.json", f.name)
        ]

    # ── PHASE 1: Send batches to Manus AI ───────────────────────────────────
    if not args.assemble_only:
        api_key       = get_api_key()
        system_prompt = load_prompt(args.prompt)

        failed_batches = []
        processed = 0

        for batch_file in batch_files:
            bid = batch_file.stem

            # Resume: skip if already done
            if args.resume and bid in completed_batches:
                logger.info(f"  Skipping {bid} (already completed)")
                continue

            result = process_batch(
                batch_file    = batch_file,
                system_prompt = system_prompt,
                agent_profile = args.model,
                api_key       = api_key,
                responses_dir = args.responses_dir,
            )

            if result is None:
                logger.error(f"  ✗ {bid} FAILED")
                failed_batches.append(bid)
            else:
                completed_batches.add(bid)
                processed += 1

            # Brief pause between submissions to respect rate limits
            if args.delay > 0:
                time.sleep(args.delay)

        # Summary of API phase
        logger.info(f"\n{'─'*60}")
        logger.info(f"API Phase complete: {processed} succeeded, "
                    f"{len(failed_batches)} failed")
        if failed_batches:
            logger.warning(f"Failed batches: {failed_batches}")
            logger.warning(f"Re-run with: --only {' '.join(failed_batches)}")

    # ── PHASE 2: ASSEMBLY (100% Python) ─────────────────────────────────────
    logger.info(f"\n{'═'*60}")
    logger.info("ASSEMBLY PHASE  —  Python only, no Manus API")
    logger.info(f"{'═'*60}")

    # Step 2a: Load all responses
    logger.info("Step 1/5  Load all Manus responses...")
    responses = load_all_responses(args.responses_dir, manifest)

    # Step 2b: Build compliance index (section_no → compliance fields)
    logger.info("Step 2/5  Build compliance index...")
    compliance_index = build_compliance_index(responses)

    # Step 2c: Merge structure + compliance
    # ─────────────────────────────────────────────────────────────────────────
    # THIS IS WHERE MERGING HAPPENS.
    # statute_structure.json (sections with subsections/clauses/provisos)
    #   + compliance_index (compliance_activities/events/penalties from Manus)
    # → merged_sections (complete sections with both structure AND compliance)
    # ─────────────────────────────────────────────────────────────────────────
    logger.info("Step 3/5  Merge structure + compliance...")
    merged_sections = merge_structure_and_compliance(
        statute_structure, compliance_index
    )

    # Step 2d: Validate cross-batch depends_on / enables links
    # ─────────────────────────────────────────────────────────────────────────
    # Python validates every dependency ID exists globally.
    # Manus wrote IDs like "96_CA_1" in section 92's depends_on even though
    # section 96 is in a different batch.  Python now checks all of these.
    # ─────────────────────────────────────────────────────────────────────────
    logger.info("Step 4/5  Validate cross-batch dependency links...")
    validation_report = validate_cross_batch_links(merged_sections)
    save_validation_report(validation_report, args.output_dir)

    # Step 2e: Assemble compliance_chains_index from per-section fragments
    # ─────────────────────────────────────────────────────────────────────────
    # Manus wrote small compliance_chains[] entries per section like:
    #   { chain_id: "CHAIN_2", step_no: 5, activity_id: "96_CA_1", ... }
    # Python now collects ALL of these fragments across ALL sections,
    # groups them by chain_id, sorts by step_no, and builds the complete
    # compliance_chains_index[] with full step sequences and descriptions.
    # ─────────────────────────────────────────────────────────────────────────
    logger.info("Step 5/5  Assemble compliance chains index...")
    chains_index = assemble_compliance_chains_index(merged_sections)

    # Step 2f: Build final output object
    final_data = assemble_final_output(
        statute_structure = statute_structure,
        merged_sections   = merged_sections,
        chains_index      = chains_index,
        validation_report = validation_report,
        manifest          = manifest,
    )

    # Save
    output_path = save_final_output(final_data, args.output_dir)

    # Print summary
    print_summary(final_data, time.time() - start)
    logger.info(f"Output: {output_path}")

    # Exit with error code if validation failed
    if validation_report["broken_links"] > 0:
        logger.warning("Finished with broken cross-batch links. "
                       "See output/validation_report.json")
        sys.exit(2)  # non-zero but not a crash

    sys.exit(0)


if __name__ == "__main__":
    main()