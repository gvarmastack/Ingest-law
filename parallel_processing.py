"""
parallel_processing.py
======================
Runs rules_extractor.py in parallel across multiple worker processes.
Each worker handles a subset of PASS1_*.json mapping batch files.

WORKFLOW
  Step 1:  batch_rules.py / mapping_batch_builder.py
               → mapping_batches/PASS1/PASS1_*.json

  Step 2:  parallel_processing.py
               → spawns N workers, each running rules_extractor.py
               → each worker: --mode mapping_pass1 --only BATCH_A BATCH_B ...

  Step 3:  mapping_responses/PASS1/{batch_id}.json    (one per rule)

USAGE
  # Run all batches across 4 parallel workers
  python parallel_processing.py \\
      --mapping-batches-dir   ./mapping_batches \\
      --mapping-responses-dir ./mapping_responses \\
      --prompt                mapping_prompt_pass1.txt \\
      --workers               4

  # Priority documents only (top 10 rules docs)
  python parallel_processing.py \\
      --mapping-batches-dir   ./mapping_batches \\
      --mapping-responses-dir ./mapping_responses \\
      --prompt                mapping_prompt_pass1.txt \\
      --workers               4 \\
      --priority-only

  # Resume interrupted run
  python parallel_processing.py \\
      --mapping-batches-dir   ./mapping_batches \\
      --mapping-responses-dir ./mapping_responses \\
      --prompt                mapping_prompt_pass1.txt \\
      --workers               4 \\
      --resume

HOW PARALLELISM WORKS
  1. Discovers all PASS1_*.json files in mapping_batches/PASS1/
  2. Splits them into N roughly equal chunks
  3. Launches N subprocesses of rules_extractor.py, each with
     --mode mapping_pass1 --only <subset_of_batch_ids>
  4. Monitors until all workers complete
  5. Each worker writes independently to mapping_responses/PASS1/
"""

import os
import sys
import json
import time
import argparse
import subprocess
from pathlib import Path
from math import ceil


# ─────────────────────────────────────────────────────────────────────────────
# PRIORITY DOCUMENT KEYWORDS
# Top 10 most important rules documents — cover 80%+ of compliance activities
# ─────────────────────────────────────────────────────────────────────────────

PRIORITY_KEYWORDS = [
    "management_and_administrat",
    "accounts_rules",
    "audit_and_auditors",
    "appointment_and_qualificat",
    "meetings_of_board",
    "share_capital_and_debentur",
    "incorporation_rules",
    "appointment_and_remunerati",
    "registration_of_charges",
    "acceptance_of_deposits",
    "registered_valuers",
]


# ─────────────────────────────────────────────────────────────────────────────
# BATCH FILE DISCOVERY
# ─────────────────────────────────────────────────────────────────────────────

def get_batch_files(
    batches_dir:   Path,
    responses_dir: Path,
    priority_only: bool,
    resume:        bool,
) -> list:
    """
    Returns sorted list of PASS1_*.json batch files to process.
    priority_only : only batches whose filename contains a priority keyword
    resume        : skip batches that already have a response file
    """
    pass1_dir = batches_dir / "PASS1"

    if not pass1_dir.exists():
        print(f"ERROR: {pass1_dir} not found.")
        print("Run batch_rules.py or mapping_batch_builder.py first.")
        sys.exit(1)

    all_batches = sorted(pass1_dir.glob("*.json"))
    if not all_batches:
        print(f"ERROR: No .json files in {pass1_dir}")
        sys.exit(1)

    if priority_only:
        filtered = [
            b for b in all_batches
            if any(kw in b.stem.lower() for kw in PRIORITY_KEYWORDS)
        ]
        print(f"Priority filter: {len(filtered)} / {len(all_batches)} batches selected")
        all_batches = filtered

    if resume:
        done_dir = responses_dir / "PASS1"
        if done_dir.exists():
            done = {
                f.stem for f in done_dir.glob("*.json")
                if not f.stem.endswith("_raw")
            }
            before = len(all_batches)
            all_batches = [b for b in all_batches if b.stem not in done]
            print(f"Resume: skipping {before - len(all_batches)} completed, "
                  f"{len(all_batches)} remaining")

    return all_batches


# ─────────────────────────────────────────────────────────────────────────────
# WORKER MANAGEMENT
# ─────────────────────────────────────────────────────────────────────────────

def split_into_chunks(items: list, n_chunks: int) -> list:
    """Split a list into n_chunks roughly equal parts."""
    if not items:
        return []
    size = ceil(len(items) / n_chunks)
    return [items[i:i + size] for i in range(0, len(items), size)]


def run_worker(
    worker_id:             int,
    batch_ids:             list,
    script:                str,
    prompt:                str,
    mapping_batches_dir:   Path,
    mapping_responses_dir: Path,
    model:                 str,
    delay:                 float,
) -> tuple:
    """
    Launch one rules_extractor.py subprocess with --only pointing to
    its assigned batch IDs.
    """
    cmd = [
        sys.executable, script,
        "--mode",                  "mapping_pass1",
        "--model",                 model,
        "--prompt",                str(Path(prompt).resolve()),
        "--mapping-batches-dir",   str(mapping_batches_dir.resolve()),
        "--mapping-responses-dir", str(mapping_responses_dir.resolve()),
        "--delay",                 str(delay),
        "--only",                  *batch_ids,
    ]

    log_path = Path(f"worker_{worker_id}.log")
    log_file = open(log_path, "w", encoding="utf-8")

    print(f"  Worker {worker_id}: {len(batch_ids)} batches → {log_path}")

    proc = subprocess.Popen(
        cmd,
        stdout=log_file,
        stderr=log_file,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    return proc, log_file


def monitor_workers(
    procs:         list,
    total_batches: int,
    responses_dir: Path,
) -> None:
    """Monitor all workers until completion, printing live progress."""
    start     = time.time()
    pass1_dir = responses_dir / "PASS1"
    print()
    print("All workers started. Monitoring progress...")
    print("Detailed output: worker_1.log, worker_2.log, ...")
    print()

    while True:
        alive   = [p for p, _ in procs if p.poll() is None]
        elapsed = int(time.time() - start)

        done = 0
        if pass1_dir.exists():
            done = len([
                f for f in pass1_dir.glob("*.json")
                if not f.stem.endswith("_raw")
            ])

        rate    = done / elapsed * 60 if elapsed > 0 else 0
        eta_min = int((total_batches - done) / rate) if rate > 0 else 0

        print(
            f"\r  Workers: {len(alive)} active  |  "
            f"Done: {done}/{total_batches}  |  "
            f"Elapsed: {elapsed//60}m {elapsed%60}s  |  "
            f"ETA: ~{eta_min}m     ",
            end="", flush=True,
        )

        if not alive:
            print()
            break

        time.sleep(15)


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description="Run rules_extractor.py in parallel for Phase 3 mapping."
    )
    ap.add_argument(
        "--mapping-batches-dir",   type=Path, default=Path("mapping_batches"),
        help="Parent folder containing PASS1/ batch files (default: ./mapping_batches)",
    )
    ap.add_argument(
        "--mapping-responses-dir", type=Path, default=Path("mapping_responses"),
        help="Parent folder for PASS1/ responses (default: ./mapping_responses)",
    )
    ap.add_argument(
        "--prompt",  type=str, default="mapping_prompt_pass1.txt",
        help="Path to Pass 1 prompt file (default: mapping_prompt_pass1.txt)",
    )
    ap.add_argument(
        "--script",  type=str, default="rules_extractor.py",
        help="Path to rules_extractor.py (default: rules_extractor.py)",
    )
    ap.add_argument(
        "--workers", type=int, default=4,
        help="Number of parallel workers (default: 4)",
    )
    ap.add_argument(
        "--model",   type=str, default="manus-1.6",
        help="Manus agent profile (default: manus-1.6)",
    )
    ap.add_argument(
        "--delay",   type=float, default=0.5,
        help="Seconds between API calls per worker (default: 0.5)",
    )
    ap.add_argument(
        "--priority-only", action="store_true",
        help="Process only top priority documents (default: all documents)",
    )
    ap.add_argument(
        "--resume",  action="store_true",
        help="Skip batches that already have a response file",
    )
    args = ap.parse_args()

    # ── Validate script and prompt ─────────────────────────────────────────────
    if not Path(args.script).exists():
        print(f"ERROR: {args.script} not found.")
        print("Make sure rules_extractor.py is in the same folder.")
        sys.exit(1)

    if not Path(args.prompt).exists():
        print(f"ERROR: Prompt file not found: {args.prompt}")
        sys.exit(1)

    # ── Header ────────────────────────────────────────────────────────────────
    print("=" * 60)
    print("PARALLEL MAPPING RUNNER")
    print("=" * 60)
    print(f"Script      : {args.script}")
    print(f"Prompt      : {args.prompt}")
    print(f"Batches     : {args.mapping_batches_dir / 'PASS1'}")
    print(f"Responses   : {args.mapping_responses_dir / 'PASS1'}")
    print(f"Workers     : {args.workers}")
    print(f"Delay/worker: {args.delay}s")
    print(f"Mode        : {'PRIORITY only' if args.priority_only else 'ALL documents'}")
    print(f"Resume      : {args.resume}")
    print()

    # ── Discover batches ──────────────────────────────────────────────────────
    batch_files = get_batch_files(
        batches_dir=args.mapping_batches_dir,
        responses_dir=args.mapping_responses_dir,
        priority_only=args.priority_only,
        resume=args.resume,
    )

    if not batch_files:
        print("No batches to process.")
        sys.exit(0)

    total    = len(batch_files)
    est_mins = int(total * 25 / args.workers / 60)
    print(f"Total batches: {total}")
    print(f"Est. time    : ~{est_mins} min with {args.workers} workers")
    print()

    # ── Split into chunks ─────────────────────────────────────────────────────
    chunks = [c for c in split_into_chunks(batch_files, args.workers) if c]
    print(f"Splitting {total} batches into {len(chunks)} worker chunks:")
    for i, chunk in enumerate(chunks):
        stems = [b.stem for b in chunk]
        print(f"  Worker {i+1}: {len(stems)} batches  "
              f"({stems[0]} … {stems[-1]})")
    print()

    # ── Prepare response directory ────────────────────────────────────────────
    (args.mapping_responses_dir / "PASS1").mkdir(parents=True, exist_ok=True)

    # ── Launch workers ────────────────────────────────────────────────────────
    print("Launching workers...")
    procs = []
    for i, chunk in enumerate(chunks):
        proc, log_file = run_worker(
            worker_id=i + 1,
            batch_ids=[b.stem for b in chunk],
            script=args.script,
            prompt=args.prompt,
            mapping_batches_dir=args.mapping_batches_dir,
            mapping_responses_dir=args.mapping_responses_dir,
            model=args.model,
            delay=args.delay,
        )
        procs.append((proc, log_file))
        time.sleep(2)

    # ── Monitor ───────────────────────────────────────────────────────────────
    monitor_workers(procs, total, args.mapping_responses_dir)

    # ── Cleanup ───────────────────────────────────────────────────────────────
    for _, log_file in procs:
        log_file.close()

    # ── Summary ───────────────────────────────────────────────────────────────
    pass1_dir = args.mapping_responses_dir / "PASS1"
    done = 0
    if pass1_dir.exists():
        done = len([f for f in pass1_dir.glob("*.json")
                    if not f.stem.endswith("_raw")])

    exitcodes     = [p.returncode for p, _ in procs]
    failed_workers = [i + 1 for i, c in enumerate(exitcodes) if c != 0]

    print("=" * 60)
    print("RUN COMPLETE")
    print("=" * 60)
    print(f"  Total batches  : {total}")
    print(f"  Completed      : {done}")
    print(f"  Failed/missing : {total - done}")
    print(f"  Worker exits   : {exitcodes}")

    if failed_workers:
        print(f"  Failed workers : {failed_workers}")
        print("  Check worker_N.log for errors")
        print("  Re-run with --resume to retry failed batches")
    else:
        print("  All batches completed successfully!")

    print()
    print("Next step:")
    print("  Assemble results or run mapping_batch_builder.py --pass2")


if __name__ == "__main__":
    main()