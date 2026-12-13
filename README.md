# ResumeFit ATS

ResumeFit ATS is a stateless Flask web application that scores resumes against Job Descriptions using a transparent hybrid model (**45% deterministic Keyword Match + 20% deterministic Format & Structure + 35% Gemini Role Fit**), surfaces concrete fixes, and generates strictly truthful, single-column ATS-ready resumes (`.docx` and `.pdf`).

## Features

- **Deterministic + AI ATS Scoring (0–100)** with shortlist likelihood bands (`High`, `Moderate`, `Low to moderate`, `Low`).
- **File & Text Input**: Upload text-based `.pdf`, `.docx`, or `.txt` (up to 5 MB) or paste text directly. Detects scanned image PDFs and DOCX tables.
- **No-Invention Resume Tailoring**: Rewrites and reorders your resume for the JD using only your original resume + optional "Extra facts". Unverified JD keywords are placed in a `Needs Confirmation` list rather than fabricated.
- **Instant Re-Scoring & Exports**: Compares Original vs. New ATS score side by side, with `.docx` (10.5 pt Calibri, 0.7" margins), `.pdf`, and plain-text copy.
- **Extras**: Multi-JD Ranker (compare 1 resume against up to 3 JDs) and a no-invention Cover Letter generator.
- **Privacy-First**: No accounts, no database, no file persistence, and no logging of resume content.

## Environment Variables

| Variable         | Required | Default            | Description                          |
| ---------------- | -------- | ------------------ | ------------------------------------ |
| `GEMINI_API_KEY` | Yes      | —                  | Your Google AI Studio Gemini API key |
| `GEMINI_MODEL`   | No       | `gemini-3.5-flash` | Gemini model ID used for REST calls  |
| `PORT`           | No       | `5000`             | Port to bind locally or on Render    |

## Local Setup & Run (Python 3.11)

```bash
python3.11 -m venv .venv
source .venv/bin/activate        # On Windows: .venv\Scripts\activate
pip install -r requirements.txt

export GEMINI_API_KEY="your-api-key-here"
export GEMINI_MODEL="gemini-2.5-flash"

python app.py
```
