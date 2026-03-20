import json
import re
import os
import argparse
from collections import Counter, defaultdict
from pathlib import Path

import pdfplumber


class IndianLawParser:
    SECTION_HEADER_RE = re.compile(
        r"(?m)^\s*\[?(\d+[A-Z]{0,3})\]?\.\s+([^\n]{3,240}?)\s*(?:\.\s*[—-]|[—-])\s*"
    )

    SECTION_HEADER_FALLBACK_RE = re.compile(
        r"(?m)^\s*\[?(\d+[A-Z]{0,3})\]?\.\s+([^\n]{3,240}?)\.\s*(?=\(\d+\))"
    )

    SCHEDULE_HEADING_RE = re.compile(
        r"(?mi)^\s*(?:THE\s+)?("
        r"FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|SEVENTH|EIGHTH|NINTH|TENTH|"
        r"ELEVENTH|TWELFTH|THIRTEENTH|FOURTEENTH|FIFTEENTH|SIXTEENTH|"
        r"SEVENTEENTH|EIGHTEENTH|NINETEENTH|TWENTIETH"
        r")\s+SCHEDULE\b"
        r"|^\s*SCHEDULE\s+([IVXLCDM]+|\d+)\b"
    )

    STOP_TRAILING_RE = re.compile(
        r"(?mi)^\s*(STATEMENT OF OBJECTS AND REASONS|NOTES ON CLAUSES|MEMORANDUM REGARDING DELEGATED LEGISLATION)\b"
    )

    TOC_RE = re.compile(
        r"(?is)ARRANGEMENT OF SECTIONS.*?(?=^\s*1\.\s+|^\s*CHAPTER\s+I\b)"
    )

    def __init__(self, pdf_path, output_folder=None):
        self.pdf_path = pdf_path
        self.output_folder = output_folder or "."
        self.raw_pages = []
        self.raw_text = ""
        self.cleaned_text = ""
        self.main_text = ""
        self.trailing_text = ""
        self.sections = {}
        self.schedules = {}

        # Output base name from PDF
        self.base_name = os.path.splitext(os.path.basename(pdf_path))[0]

    def extract_text(self):
        pages = []
        with pdfplumber.open(self.pdf_path) as pdf:
            for page in pdf.pages:
                txt = page.extract_text(x_tolerance=2, y_tolerance=2) or ""
                pages.append(txt)

        self.raw_pages = pages
        self.raw_text = "\n\n".join(pages)
        return self.raw_text

    def _detect_common_page_artifacts(self, pages):
        first_lines = []
        last_lines = []

        for p in pages:
            lines = [ln.strip() for ln in p.splitlines() if ln.strip()]
            if not lines:
                continue
            first_lines.append(lines[0])
            last_lines.append(lines[-1])

        def frequent(lines, min_ratio=0.35):
            if not lines:
                return set()
            c = Counter(lines)
            threshold = max(2, int(len(lines) * min_ratio))
            return {k for k, v in c.items() if v >= threshold}

        return frequent(first_lines), frequent(last_lines)

    def remove_headers_footers_pagewise(self, pages):
        top_repeat, bottom_repeat = self._detect_common_page_artifacts(pages)
        cleaned_pages = []

        for p in pages:
            lines = p.splitlines()
            stripped = [ln.strip() for ln in lines]

            if stripped and stripped[0] in top_repeat:
                lines = lines[1:]
                stripped = stripped[1:]

            if stripped and stripped[-1] in bottom_repeat:
                lines = lines[:-1]

            cleaned_pages.append("\n".join(lines))

        return cleaned_pages

    @staticmethod
    def remove_page_numbers(text):
        out = []
        for line in text.splitlines():
            if re.fullmatch(r"\s*\d{1,4}\s*", line):
                continue
            out.append(line)
        return "\n".join(out)

    @staticmethod
    def fix_hyphen_breaks(text):
        return re.sub(r"(\w+)-\n(\w+)", r"\1\2", text)

    @staticmethod
    def strip_inline_footnote_digits(text):
        text = re.sub(r"([A-Za-z])\d+([A-Za-z])", r"\1 \2", text)
        text = re.sub(r"\b\d+\[", "[", text)
        return text

    @staticmethod
    def normalize_unicode(text):
        text = text.replace(""", '"').replace(""", '"').replace("'", "'")
        text = text.replace("\u00a0", " ")
        return text

    def remove_toc(self, text):
        return re.sub(self.TOC_RE, "", text)

    def clean_text(self):
        if not self.raw_pages:
            self.extract_text()

        pages = self.remove_headers_footers_pagewise(self.raw_pages)
        text = "\n\n".join(pages)
        text = self.normalize_unicode(text)
        text = self.remove_page_numbers(text)
        text = self.fix_hyphen_breaks(text)
        text = self.strip_inline_footnote_digits(text)
        text = self.remove_toc(text)

        text = re.sub(r"\n{3,}", "\n\n", text).strip()

        self.cleaned_text = text
        return text

    def split_main_vs_trailing(self):
        txt = self.cleaned_text
        sched_match = self.SCHEDULE_HEADING_RE.search(txt)

        if sched_match:
            cut = sched_match.start()
            self.main_text = txt[:cut].strip()
            self.trailing_text = txt[cut:].strip()
        else:
            self.main_text = txt
            self.trailing_text = ""

    def _find_section_headers(self, text):
        matches = list(self.SECTION_HEADER_RE.finditer(text))

        if len(matches) < 20:
            fb = list(self.SECTION_HEADER_FALLBACK_RE.finditer(text))
            seen = {m.start() for m in matches}
            for m in fb:
                if m.start() not in seen:
                    matches.append(m)
            matches.sort(key=lambda m: m.start())

        return matches

    def extract_sections(self):
        if not self.main_text:
            self.split_main_vs_trailing()

        matches = self._find_section_headers(self.main_text)

        sections = {}
        dup_count = defaultdict(int)

        for i, m in enumerate(matches):
            sec_no = m.group(1).strip()
            title = re.sub(r"\s+", " ", m.group(2)).strip()

            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(self.main_text)
            body = self.main_text[start:end].strip()

            key = sec_no
            if key in sections:
                dup_count[sec_no] += 1
                key = f"{sec_no}__dup{dup_count[sec_no]}"

            sections[key] = {
                "section_no": sec_no,
                "title": title,
                "text": body
            }

        self.sections = sections
        return sections

    def run(self):
        print(f"  Processing: {os.path.basename(self.pdf_path)}")
        self.extract_text()
        self.clean_text()

        # Ensure output folder exists
        os.makedirs(self.output_folder, exist_ok=True)

        txt_file = os.path.join(self.output_folder, f"{self.base_name}.txt")

        with open(txt_file, "w", encoding="utf-8") as f:
            f.write(self.cleaned_text)

        print(f"    ✓ Saved: {txt_file}")

        return self.cleaned_text


def process_single_file(pdf_path, output_folder):
    """Process a single PDF file."""
    if not os.path.isfile(pdf_path):
        print(f"Error: File not found: {pdf_path}")
        return False
    
    try:
        parser = IndianLawParser(pdf_path, output_folder)
        parser.run()
        return True
    except Exception as e:
        print(f"  ✗ Error processing {pdf_path}: {e}")
        return False


def process_folder(input_folder, output_folder):
    """Process all PDF files in a folder."""
    if not os.path.isdir(input_folder):
        print(f"Error: Folder not found: {input_folder}")
        return False
    
    pdf_files = list(Path(input_folder).glob("*.pdf"))
    
    if not pdf_files:
        print(f"No PDF files found in {input_folder}")
        return False
    
    print(f"Found {len(pdf_files)} PDF file(s) to process\n")
    
    success_count = 0
    fail_count = 0
    
    for pdf_file in sorted(pdf_files):
        if process_single_file(str(pdf_file), output_folder):
            success_count += 1
        else:
            fail_count += 1
    
    print(f"\n{'='*60}")
    print(f"Batch processing complete:")
    print(f"  ✓ Processed: {success_count}")
    print(f"  ✗ Failed: {fail_count}")
    print(f"  Output folder: {output_folder}")
    print(f"{'='*60}")
    
    return fail_count == 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Extract cleaned text from Indian law PDF(s)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Single file
  python pdf_parser.py Companies_Act.pdf

  # Folder (process all PDFs)
  python pdf_parser.py ./pdf_files --output-folder ./cleaned_text

  # Current folder, default output
  python pdf_parser.py .
        """
    )
    
    parser.add_argument(
        "input",
        help="Path to a PDF file or folder containing PDFs"
    )
    parser.add_argument(
        "--output-folder",
        default=".",
        help="Folder to save cleaned text files (default: current folder)"
    )

    args = parser.parse_args()

    input_path = args.input

    if os.path.isfile(input_path):
        print(f"Processing single file: {input_path}\n")
        process_single_file(input_path, args.output_folder)
    elif os.path.isdir(input_path):
        print(f"Processing folder: {input_path}")
        print(f"Output folder: {args.output_folder}\n")
        process_folder(input_path, args.output_folder)
    else:
        print(f"Error: {input_path} is neither a file nor a folder")