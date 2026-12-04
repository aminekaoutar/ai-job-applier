#!/usr/bin/env bash
# Runs inside the `test` compose service: the Python tests, then LaTeX smoke compiles and the PDF
# text-layer check (the offline parts of CI).
set -euo pipefail
cd /workspace

echo "== Python tests =="
python3 -m unittest discover -s tests -t .

echo "== LaTeX: CV (lualatex) =="
build=$(mktemp -d)
cp -r cv cover_letters "$build/"
(cd "$build/cv" && lualatex -interaction=nonstopmode -halt-on-error main_example.tex >/dev/null)
echo "== LaTeX: cover letter (xelatex) =="
(cd "$build/cover_letters" && xelatex -interaction=nonstopmode -halt-on-error cover_example.tex >/dev/null)

echo "== PDF text layer =="
python3 tools/verify_pdf.py "$build/cv/main_example.pdf" --min-chars 100
python3 tools/verify_pdf.py "$build/cover_letters/cover_example.pdf" --min-chars 100

echo "All checks passed."
