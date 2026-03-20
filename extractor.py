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
POLL_INTERVAL    = 15
MAX_POLL_WAIT    = 1800

# ─────────────────────────────────────────────────────────────────────────────
# STATUTE CONFIG  (replaces the old hardcoded KNOWN_CHAINS)
# ─────────────────────────────────────────────────────────────────────────────
# KNOWN_CHAINS is now loaded at runtime from --statute-config <file>.json
# That file is produced by the chain-extraction prompt (Claude Legal pre-step).
# The Companies Act 2013 values below are the FALLBACK used when no
# --statute-config is supplied, so existing runs continue to work unchanged.

KNOWN_CHAINS_FALLBACK = {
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
        "sections": ["154", "152", "184", "170", "134"],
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

OBLIGATED_PARTY_ROLES_FALLBACK = [
    "company", "board", "director", "auditor", "company_secretary",
    "liquidator", "promoter", "key_managerial_personnel", "other",
]

STATUTE_SCHEDULES_FALLBACK: list = []   # Companies Act schedules not pre-listed

# Runtime-populated after load_statute_config() runs in main()
KNOWN_CHAINS: dict = {}
OBLIGATED_PARTY_ROLES: list = []
STATUTE_SCHEDULES: list = []


def load_statute_config(config_path: Optional[Path]) -> None:
    """
    Load statute-specific config from the JSON file produced by the
    chain-extraction prompt (Claude Legal pre-processing step).

    Expected file structure:
    {
      "law_name":              "THE INCOME TAX ACT, 1961",
      "obligated_party_roles": ["assessee", "employer", "deductor", ...],
      "known_chains": {
        "CHAIN_1": {
          "name": "TDS Filing Cycle",
          "sections": ["192", "200", "201", "206"],
          "type": "linear",
          "break_impact": "TDS credit disallowed to deductee if deductor defaults"
        }
      },
      "statute_schedules": [
        {"schedule_no": "IV", "title": "...",
         "compliance_bearing": true, "linked_section": "149"}
      ]
    }

    Populates module-level KNOWN_CHAINS, OBLIGATED_PARTY_ROLES, STATUTE_SCHEDULES.
    Falls back to Companies Act 2013 values if config_path is None.
    """
    global KNOWN_CHAINS, OBLIGATED_PARTY_ROLES, STATUTE_SCHEDULES

    if config_path is None:
        logger.info("No --statute-config supplied — using Companies Act 2013 fallback values")
        KNOWN_CHAINS          = KNOWN_CHAINS_FALLBACK
        OBLIGATED_PARTY_ROLES = OBLIGATED_PARTY_ROLES_FALLBACK
        STATUTE_SCHEDULES     = STATUTE_SCHEDULES_FALLBACK
        return

    if not config_path.exists():
        logger.error(f"Statute config not found: {config_path}")
        logger.error(
            "Generate it first by running the chain-extraction prompt "
            "(chain_extraction_prompt.txt) against the statute PDF in Claude Legal."
        )
        sys.exit(1)

    with open(config_path, encoding="utf-8") as f:
        cfg = json.load(f)

    KNOWN_CHAINS          = cfg.get("known_chains", {})
    OBLIGATED_PARTY_ROLES = cfg.get("obligated_party_roles", ["regulated_entity", "other"])
    STATUTE_SCHEDULES     = cfg.get("statute_schedules", [])

    logger.info(
        f"Statute config loaded from {config_path.name}: "
        f"{len(KNOWN_CHAINS)} chains, "
        f"{len(OBLIGATED_PARTY_ROLES)} roles, "
        f"{len(STATUTE_SCHEDULES)} schedules"
    )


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
    return content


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
    Injects statute-specific envelope fields (OBLIGATED_PARTY_ROLES,
    KNOWN_CHAINS, STATUTE_SCHEDULES) before embedding the batch JSON.

    Returns task_id on success, None on failure.
    """
    batch_id    = batch_data.get("BATCH_ID", "UNKNOWN")
    section_nos = batch_data.get("SECTIONS_IN_BATCH", [])

    # ── Inject per-statute fields into the batch envelope ────────────────────
    # These were hardcoded in prompt v4. Now they are loaded from
    # --statute-config and injected here so the prompt stays statute-agnostic.
    #
    # KNOWN_CHAINS is serialised to a compact list for the envelope:
    #   [{"chain_id": "CHAIN_1", "chain_name": "...", "sections": [...]}, ...]
    chains_for_envelope = [
        {
            "chain_id":   cid,
            "chain_name": meta.get("name", cid),
            "sections":   meta.get("sections", []),
        }
        for cid, meta in KNOWN_CHAINS.items()
    ]

    enriched = dict(batch_data)
    enriched["OBLIGATED_PARTY_ROLES"] = OBLIGATED_PARTY_ROLES
    enriched["KNOWN_CHAINS"]          = chains_for_envelope
    enriched["STATUTE_SCHEDULES"]     = STATUTE_SCHEDULES

    # Build the full prompt: system instructions + enriched batch data
    full_prompt = (
        f"{system_prompt}\n\n"
        "═══════════════════════════════════════════\n"
        f"INPUT BATCH: {batch_id}\n"
        "═══════════════════════════════════════════\n"
        f"You are processing sections: {', '.join(section_nos)}\n\n"
        "The structured JSON batch data is provided below. "
        "Apply PASS 2 ONLY. Return ONLY a single raw valid JSON object "
        "matching the output schema in Section 13 of the prompt. "
        "No prose, no markdown, no explanation — just {{ and }}.\n\n"
        "BATCH JSON:\n"
        + json.dumps(enriched, ensure_ascii=False, indent=2)
    )

    payload = {
        "prompt":         full_prompt,
        "agentProfile":   agent_profile,
        "taskMode":       "chat",
        "hideInTaskList": False,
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
    logger.info(f"  Est tokens: {batch_data.get('ESTIMATED_TOKENS', '?'):,}")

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
            batch_type = batch_meta.get("batch_type", "sections")
            if batch_type == "schedule":
                label = (f"schedule {batch_meta.get('schedule_no','?')} "
                         f"{batch_meta.get('schedule_label','')}")
            else:
                label = f"sections {batch_meta.get('sections',[])[:4]} ..."
            logger.warning(f"  Missing response for {bid} — {label}")

    found = set(responses.keys())
    missing = expected - found
    if missing:
        logger.warning(f"  {len(missing)} batch(es) without responses "
                       f"will have empty compliance fields")
    else:
        logger.info(f"  All {len(responses)} batch responses loaded")

    return responses


def build_compliance_index(responses: dict[str, dict]) -> dict[str, dict]:
    """
    Flatten all Manus responses into a single dict:
        section_no → compliance fields dict

    compliance fields dict contains:
        compliance_activities, compliance_chains,
        scheduled_events, unscheduled_events, penalties
    """
    index: dict[str, dict] = {}

    COMPLIANCE_FIELDS = [
        "compliance_activities",
        "compliance_chains",
        "scheduled_events",
        "unscheduled_events",
        "penalties",
    ]

    # Schedule names Manus may use as section_no when it misplaces schedule data
    SCHEDULE_WORDS = {
        "FIRST", "SECOND", "THIRD", "FOURTH", "FIFTH", "SIXTH",
        "SEVENTH", "EIGHTH", "NINTH", "TENTH",
        "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X",
        "XI", "XII", "XIII", "XIV",
    }

    def _is_schedule_id(val: str) -> bool:
        """True if val looks like a schedule identifier, not a section number."""
        v = val.strip().upper()
        return v in SCHEDULE_WORDS or v.startswith("SCH_")

    for bid, response in responses.items():
        # Index section compliance
        for sec in response.get("sections", []):
            sec_no = sec.get("section_no")
            if not sec_no:
                continue

            # Manus sometimes returns schedule data inside sections[] with
            # section_no set to a schedule name (e.g. "SECOND", "IV").
            # Detect and reroute these to the SCH_ namespace.
            if _is_schedule_id(str(sec_no)):
                key = f"SCH_{str(sec_no).strip().upper()}"
                logger.warning(
                    f"  [{bid}] schedule data found in sections[] "
                    f"with section_no='{sec_no}' — rerouted to '{key}'"
                )
                if key in index:
                    for field in COMPLIANCE_FIELDS:
                        index[key][field] = (
                            index[key].get(field, []) + sec.get(field, [])
                        )
                else:
                    index[key] = {
                        field: sec.get(field, []) for field in COMPLIANCE_FIELDS
                    }
                continue

            if sec_no in index:
                logger.warning(f"  Duplicate section {sec_no} in {bid} — "
                               f"last write wins")
            index[sec_no] = {
                field: sec.get(field, []) for field in COMPLIANCE_FIELDS
            }

        # Index schedule compliance (keyed as "SCH_<roman>")
        for sch in response.get("schedules", []):
            sch_no = sch.get("schedule_no")
            if not sch_no:
                continue
            key = f"SCH_{sch_no}"
            if key in index:
                # Merge: extend lists rather than overwrite (handles split batches)
                for field in COMPLIANCE_FIELDS:
                    index[key][field] = index[key].get(field, []) + sch.get(field, [])
            else:
                index[key] = {
                    field: sch.get(field, []) for field in COMPLIANCE_FIELDS
                }

    logger.info(f"  Compliance index built: {len(index)} sections/schedules enriched")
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


def merge_schedules_and_compliance(
    statute_structure: dict,
    compliance_index: dict[str, dict],
) -> list[dict]:
    """
    Mirror of merge_structure_and_compliance(), but for schedules.

    The compliance_index keys for schedules are "SCH_<schedule_no>"
    (e.g. "SCH_FIRST", "SCH_I", "SCH_IV").
    statute_structure["schedules"] contains the raw structural data from
    structure_parsing.py — no compliance fields.

    This function merges the two so the final output schedules[] contains
    both structural fields (see_ref, schedule_title, parts, raw_content …)
    AND compliance fields (compliance_activities, penalties, etc.)

    Without this function the compliance Manus extracted for schedules is
    silently discarded — it exists in compliance_index but never reaches
    the final JSON because assemble_final_output wrote:
        "schedules": statute_structure.get("schedules", [])
    which is the raw structural data only.
    """
    EMPTY_COMPLIANCE = {
        "compliance_activities": [],
        "compliance_chains":     [],
        "scheduled_events":      [],
        "unscheduled_events":    [],
        "penalties":             [],
    }

    merged_schedules = []
    enriched = 0
    empty    = 0

    for schedule in statute_structure.get("schedules", []):
        sch_no = schedule.get("schedule_no")   # e.g. "FIRST", "I", "IV"
        key    = f"SCH_{sch_no}" if sch_no else None

        compliance = compliance_index.get(key, {}) if key else {}

        merged = dict(schedule)   # copy all structural fields verbatim
        if compliance:
            merged.update(compliance)
            enriched += 1
        else:
            merged.update(EMPTY_COMPLIANCE)
            empty += 1

        merged_schedules.append(merged)

    logger.info(f"  Schedule merge: {enriched} schedules enriched, "
                f"{empty} with empty compliance")
    return merged_schedules


# ─────────────────────────────────────────────────────────────────────────────
# COMPLIANCE CHAIN ASSEMBLY  (Python builds compliance_chains_index)
# ─────────────────────────────────────────────────────────────────────────────

def assemble_compliance_chains_index(
    merged_sections: list[dict],
    merged_schedules: list[dict] | None = None,
) -> list[dict]:
    """
    Python assembles the top-level compliance_chains_index[] from per-section
    AND per-schedule chain fragments that Manus placed in compliance_chains[].

    Algorithm:
    1. Collect every compliance_chains[] entry from every section + schedule
    2. Group by chain_id
    3. Sort each group by step_no
    4. Fill in chain metadata from KNOWN_CHAINS
    5. Return compliance_chains_index[]

    This is entirely Python — Manus AI only provides the raw per-section
    fragments; Python assembles and orders them.
    """
    # Collect all chain fragments: chain_id → list of step objects
    chain_fragments: dict[str, list] = defaultdict(list)

    # Scan sections
    for section in merged_sections:
        sec_no = section.get("section_no")
        for chain_entry in section.get("compliance_chains", []):
            chain_id = chain_entry.get("chain_id")
            if not chain_id:
                continue
            fragment = dict(chain_entry)
            fragment["section_no"] = sec_no
            chain_fragments[chain_id].append(fragment)

    # Scan schedules (previously missed — schedules can also anchor chain steps)
    for schedule in (merged_schedules or []):
        sch_no = schedule.get("schedule_no")
        ref    = f"SCH_{sch_no}" if sch_no else None
        for chain_entry in schedule.get("compliance_chains", []):
            chain_id = chain_entry.get("chain_id")
            if not chain_id:
                continue
            fragment = dict(chain_entry)
            fragment["section_no"] = ref   # use "SCH_FIRST" etc. as the ref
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
    merged_schedules: list[dict],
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
      schedules:              [ ... ]   ← merged structure + compliance  ← FIX
      definitions:            [ ... ]   ← from statute_structure (if present)
    }
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Law metadata from manifest / structure
    law_name = manifest.get("law_name") or statute_structure.get("law_name", "")
    law_year = manifest.get("law_year") or statute_structure.get("law_year")

    # Count schedule compliance acts for meta
    total_sch_acts = sum(
        len(s.get("compliance_activities", []))
        for s in merged_schedules
    )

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
            "total_batches":              manifest.get("total_batches"),
            "total_sections":             manifest.get("total_sections"),
            "sections_enriched":          len([
                s for s in merged_sections
                if s.get("compliance_activities")
            ]),
            "schedules_enriched":         len([
                s for s in merged_schedules
                if s.get("compliance_activities")
            ]),
            "total_compliance_acts":      sum(
                len(s.get("compliance_activities", []))
                for s in merged_sections
            ),
            "total_schedule_compliance_acts": total_sch_acts,
            "total_penalties":            sum(
                len(s.get("penalties", []))
                for s in merged_sections
            ) + sum(
                len(s.get("penalties", []))
                for s in merged_schedules
            ),
            "total_chains":               len(chains_index),
            "validation":                 validation_report,
            "assembled_at":               now,
        },

        # ── Top-level chain index assembled by Python ──────────────────────
        "compliance_chains_index": chains_index,

        # ── All sections: structure + compliance merged ────────────────────
        "sections": merged_sections,

        # ── Schedules: structure + compliance merged  ──────────────────────
        # Previously this was statute_structure.get("schedules", []) which
        # wrote raw structural data only — compliance fields were silently lost.
        "schedules": merged_schedules,

        # ── Definitions from statute_structure ────────────────────────────
        "definitions": statute_structure.get("definitions", []),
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
  # Full run for Companies Act 2013 (no statute-config needed — uses built-in)
  python manus_batch_extractor.py

  # Full run for any other statute — supply statute config first
  python manus_batch_extractor.py --statute-config labour_codes_config.json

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
        "--statute-config", type=Path, default=None,
        metavar="PATH",
        help=(
            "Path to statute-specific config JSON produced by the "
            "chain-extraction prompt. Provides obligated_party_roles, "
            "known_chains, and statute_schedules for this statute. "
            "If omitted, falls back to built-in Companies Act 2013 values."
        ),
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

    return p.parse_args()


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    args  = parse_args()
    global logger
    logger = setup_logging(args.verbose)
    start  = time.time()

    sep = "═" * 60
    logger.info(sep)
    logger.info("Manus Batch Compliance Extractor")
    logger.info(sep)

    # ── Load statute-specific config (chains, roles, schedules) ─────────────
    # Must happen before any batch is sent to Manus, because create_task()
    # injects these values into every batch envelope.
    load_statute_config(args.statute_config)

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

    batch_files = sorted(args.batches_dir.glob("BATCH_*.json"))
    # Exclude manifest and report files
    batch_files = [f for f in batch_files if re.match(r"BATCH_\d+\.json", f.name)]

    if args.only:
        # Normalise: accept full paths, bare IDs, or filenames — extract stem
        only_set = {Path(x).stem for x in args.only}
        batch_files = [f for f in batch_files if f.stem in only_set]
        logger.info(f"  --only: processing {len(batch_files)} batch(es)")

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

    # ── Merge schedules (previously missing — compliance was silently dropped)
    merged_schedules = merge_schedules_and_compliance(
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
    # Python now collects ALL of these fragments across ALL sections AND
    # schedules, groups them by chain_id, sorts by step_no, and builds the
    # complete compliance_chains_index[] with full step sequences.
    # ─────────────────────────────────────────────────────────────────────────
    logger.info("Step 5/5  Assemble compliance chains index...")
    chains_index = assemble_compliance_chains_index(merged_sections, merged_schedules)

    # Step 2f: Build final output object
    final_data = assemble_final_output(
        statute_structure = statute_structure,
        merged_sections   = merged_sections,
        merged_schedules  = merged_schedules,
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