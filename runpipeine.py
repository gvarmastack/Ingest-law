import os
import json
import subprocess
from pathlib import Path

from pdf_parser import IndianLawParser
from structure_parsing import extract_statute_structure


def run_pipeline(pdf_path):

    pdf_path = Path(pdf_path)

    law_name = pdf_path.stem.replace(" ", "_")

    base_dir = Path(law_name)
    batches_dir = base_dir / "batches"
    responses_dir = base_dir / "manus_responses"
    output_dir = base_dir / "output"

    base_dir.mkdir(exist_ok=True)
    batches_dir.mkdir(exist_ok=True)
    responses_dir.mkdir(exist_ok=True)
    output_dir.mkdir(exist_ok=True)

    print("STEP 1 — PDF parsing")

    parser = IndianLawParser(str(pdf_path))
    cleaned_text = parser.run()

    text_file = base_dir / "cleaned_text.txt"

    with open(text_file, "w", encoding="utf-8") as f:
        f.write(cleaned_text)


    print("STEP 2 — Structure parsing")

    statute_structure = extract_statute_structure(cleaned_text)

    structure_file = base_dir / "statute_structure.json"

    with open(structure_file, "w", encoding="utf-8") as f:
        json.dump(statute_structure, f, indent=2, ensure_ascii=False)


    print("STEP 3 — Batching")

    subprocess.run([
        "python",
        "batching.py",
        "--input", str(structure_file),
        "--output-dir", str(batches_dir)
    ])


    print("STEP 4 — Manus extraction")

    subprocess.run([
        "python",
        "extractor.py",
        "--batches-dir", str(batches_dir),
        "--structure", str(structure_file),
        "--prompt", "prompt.txt",
        "--output-dir", str(output_dir)
    ])


    print("\nPIPELINE COMPLETE")
    print("Output folder:", base_dir)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("pdf")

    args = parser.parse_args()

    run_pipeline(args.pdf)