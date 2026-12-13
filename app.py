import io
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

import docx
import pdfplumber
import requests
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from flask import Flask, jsonify, render_template, request, send_file
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer

from dotenv import load_dotenv

load_dotenv(override=True)

# ---------------------------------------------------------------------------
# App configuration & safe logging (never log resume or JD text)
# ---------------------------------------------------------------------------
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB max upload

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("resumefit")

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt"}
MIN_JD_CHARS = 100
MIN_RESUME_CHARS = 150
MAX_TEXT_CHARS = 30000
GEMINI_TIMEOUT_SEC = (15, 120)


def get_gemini_config() -> Tuple[str, str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    if not api_key:
        raise ValueError(
            "Server configuration error: GEMINI_API_KEY is not set. "
            "Please add your Gemini API key as an environment variable."
        )
    return api_key, model


# ---------------------------------------------------------------------------
# File parsing (in-memory only)
# ---------------------------------------------------------------------------
def extract_resume_from_upload(file_storage) -> Tuple[str, bool]:
    """
    Returns (extracted_text, has_docx_tables).
    Raises ValueError with plain-English message on invalid or unreadable files.
    """
    filename = (file_storage.filename or "").strip()
    ext = os.path.splitext(filename.lower())[1]
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(
            f"Unsupported file type '{ext or 'unknown'}'. Please upload a PDF, DOCX, or TXT file."
        )

    raw_bytes = file_storage.read()
    if not raw_bytes:
        raise ValueError("The uploaded file appears to be empty.")
    if len(raw_bytes) > app.config["MAX_CONTENT_LENGTH"]:
        raise ValueError("File exceeds the 5 MB size limit.")

    if ext == ".txt":
        for encoding in ("utf-8", "utf-8-sig", "latin-1"):
            try:
                text = raw_bytes.decode(encoding)
                return text.strip(), False
            except UnicodeDecodeError:
                continue
        raise ValueError("Could not decode the TXT file. Please save it as UTF-8 or paste the text.")

    if ext == ".docx":
        try:
            document = docx.Document(io.BytesIO(raw_bytes))
        except Exception:
            raise ValueError("Could not read the DOCX file. It may be corrupted or password-protected.")

        has_tables = len(document.tables) > 0
        lines: List[str] = []
        for para in document.paragraphs:
            if para.text.strip():
                lines.append(para.text.strip())
        # Still extract table cell text so analysis works even if tables exist
        for table in document.tables:
            for row in table.rows:
                row_cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if row_cells:
                    lines.append(" | ".join(row_cells))

        text = "\n".join(lines).strip()
        if len(text) < 40:
            raise ValueError("Almost no readable text was found in this DOCX file. Try pasting your resume text.")
        return text, has_tables

    if ext == ".pdf":
        try:
            pages_text: List[str] = []
            with pdfplumber.open(io.BytesIO(raw_bytes)) as pdf:
                for page in pdf.pages:
                    page_str = page.extract_text() or ""
                    if page_str.strip():
                        pages_text.append(page_str.strip())
            text = "\n".join(pages_text).strip()
        except Exception:
            raise ValueError("Could not read the PDF file. It may be encrypted or damaged.")

        if len(text) < 60:
            raise ValueError(
                "This PDF returned almost no text — it looks like a scanned image. "
                "Please upload a text-based PDF/DOCX or paste your resume text directly."
            )
        return text, False

    raise ValueError("Unsupported file format.")


def validate_inputs(jd_text: str, resume_text: str) -> None:
    if len(jd_text.strip()) < MIN_JD_CHARS:
        raise ValueError(
            f"Job description is too short (minimum {MIN_JD_CHARS} characters). "
            "Please paste the full job description for an accurate analysis."
        )
    if len(resume_text.strip()) < MIN_RESUME_CHARS:
        raise ValueError(
            f"Resume text is too short (minimum {MIN_RESUME_CHARS} characters). "
            "Please paste your full resume or upload a valid file."
        )
    if len(jd_text) > MAX_TEXT_CHARS:
        raise ValueError(f"Job description exceeds the {MAX_TEXT_CHARS:,} character limit.")
    if len(resume_text) > MAX_TEXT_CHARS:
        raise ValueError(f"Resume text exceeds the {MAX_TEXT_CHARS:,} character limit.")


# ---------------------------------------------------------------------------
# Gemini REST client with JSON cleanup + single retry
# ---------------------------------------------------------------------------
def _parse_json_lenient(raw_text: str) -> Dict[str, Any]:
    cleaned = raw_text.strip()
    # Strip markdown code fences if present
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    cleaned = cleaned.strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # Attempt to locate outermost JSON object
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise


def call_gemini_json(
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.2,
    thinking_level: str = "low",
) -> Dict[str, Any]:
    api_key, model = get_gemini_config()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    gen_config: Dict[str, Any] = {
        "responseMimeType": "application/json",
    }

    if model.startswith(("gemini-3", "gemini-4")):
        gen_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
    else:
        gen_config["temperature"] = temperature

    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": gen_config,
    }

    last_error: Optional[Exception] = None
    for attempt in range(2):  # Initial call + 1 retry
        try:
            resp = requests.post(
                url,
                headers=headers,
                json=payload,
                timeout=GEMINI_TIMEOUT_SEC,
            )
            if resp.status_code == 400:
                raise ValueError(f"AI request rejected (HTTP 400): {resp.text[:250]}")
            if resp.status_code in (401, 403):
                raise ValueError("Gemini API authentication failed. Please verify GEMINI_API_KEY.")
            if resp.status_code == 429:
                raise RuntimeError("Gemini API rate limit reached. Please wait a moment and try again.")
            if resp.status_code >= 500:
                raise RuntimeError(f"Gemini API temporary server error (HTTP {resp.status_code}).")
            resp.raise_for_status()

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Gemini returned no response candidates.")
            parts = candidates[0].get("content", {}).get("parts") or []
            if not parts or "text" not in parts[0]:
                raise RuntimeError("Gemini returned an empty response.")

            return _parse_json_lenient(parts[0]["text"])
        except ValueError:
            raise
        except Exception as exc:
            last_error = exc
            logger.warning("Gemini API attempt %d failed: %s", attempt + 1, type(exc).__name__)
            if attempt == 0:
                time.sleep(1.5)

    raise RuntimeError(
        f"Could not complete AI analysis after retrying: {last_error}"
    )


# ---------------------------------------------------------------------------
# Deterministic Scoring: A. Keyword Match & B. Format & Structure
# ---------------------------------------------------------------------------
def _term_in_text(term: str, text: str) -> bool:
    """
    Case-insensitive, whole-token match that safely supports symbols like
    C++, C#, .NET, Node.js, and multi-word terms like 'Ind AS'.
    """
    clean_term = (term or "").strip()
    if not clean_term:
        return False
    pattern = r"(?<![A-Za-z0-9_])" + re.escape(clean_term) + r"(?![A-Za-z0-9_])"
    return re.search(pattern, text, flags=re.IGNORECASE) is not None


def score_keywords(
    resume_text: str,
    must_have: List[Dict[str, Any]],
    nice_to_have: List[Dict[str, Any]],
) -> Dict[str, Any]:
    matched: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []
    earned_weight = 0
    total_weight = 0

    def evaluate_group(items: List[Dict[str, Any]], required: bool, weight: int) -> None:
        nonlocal earned_weight, total_weight
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            kw = str(item.get("keyword", "")).strip()
            if not kw or kw.lower() in seen:
                continue
            seen.add(kw.lower())

            synonyms = [str(s).strip() for s in (item.get("synonyms") or []) if str(s).strip()]
            candidates = [kw] + synonyms
            total_weight += weight

            matched_via = None
            for cand in candidates:
                if _term_in_text(cand, resume_text):
                    matched_via = cand
                    break

            if matched_via:
                earned_weight += weight
                matched.append({
                    "keyword": kw,
                    "required": required,
                    "matched_via": matched_via,
                })
            else:
                missing.append({
                    "keyword": kw,
                    "required": required,
                    "synonyms": synonyms,
                })

    evaluate_group(must_have, required=True, weight=2)
    evaluate_group(nice_to_have, required=False, weight=1)

    score = round((earned_weight / total_weight) * 100) if total_weight > 0 else 0
    return {
        "score": score,
        "earned_weight": earned_weight,
        "total_weight": total_weight,
        "matched": matched,
        "missing": missing,
    }


def score_format_and_structure(resume_text: str, has_docx_tables: bool = False) -> Dict[str, Any]:
    checks_passed = 0
    issues: List[Dict[str, Any]] = []

    # 1. Email present (15)
    has_email = bool(re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", resume_text))
    if has_email:
        checks_passed += 15
    else:
        issues.append({
            "check": "Email address",
            "points_lost": 15,
            "fix": "Add a professional email address in plain text at the top of the resume body.",
        })

    # 2. Phone present (10)
    has_phone = bool(re.search(r"(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?)?\d{3,5}[\s.-]?\d{4,5}", resume_text))
    if has_phone:
        checks_passed += 10
    else:
        issues.append({
            "check": "Phone number",
            "points_lost": 10,
            "fix": "Include a reachable phone number in standard format (e.g., +1 555-234-5678).",
        })

    # 3. LinkedIn URL present (5)
    has_linkedin = bool(re.search(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[\w-]+|linkedin\.com", resume_text, re.I))
    if has_linkedin:
        checks_passed += 5
    else:
        issues.append({
            "check": "LinkedIn URL",
            "points_lost": 5,
            "fix": "Add your LinkedIn profile URL (e.g., linkedin.com/in/yourname) in the contact line.",
        })

    # 4. Standard headings: Education (15), Experience/Internships (15), Skills (15)
    heading_patterns = [
        (
            "Education heading",
            r"(?im)^\s*(?:education|academic background|academics)\b",
            15,
            "Add a clear, standalone 'Education' section heading.",
        ),
        (
            "Experience heading",
            r"(?im)^\s*(?:work\s+experience|professional\s+experience|experience|internships?|employment\s+history)\b",
            15,
            "Add a standard 'Experience' or 'Internships' section heading so ATS parsers map your roles.",
        ),
        (
            "Skills heading",
            r"(?im)^\s*(?:technical\s+skills|core\s+skills|key\s+skills|skills|competencies)\b",
            15,
            "Add a dedicated 'Skills' section listing your tools, technologies, and domain skills.",
        ),
    ]
    for label, pattern, pts, fix_msg in heading_patterns:
        if re.search(pattern, resume_text):
            checks_passed += pts
        else:
            issues.append({"check": label, "points_lost": pts, "fix": fix_msg})

    # 5. At least 6 quantified lines (numbers, %, currency) (10)
    lines = [ln.strip() for ln in resume_text.splitlines() if ln.strip()]
    quant_pattern = re.compile(
        r"(?:\$|₹|€|£|\bUSD\b|\bINR\b|\bEUR\b)\s?\d|"
        r"\d+(?:\.\d+)?\s?%|"
        r"\b\d+(?:,\d{3})+(?:\.\d+)?\b|"
        r"\b\d+(?:\.\d+)?\s?(?:k|m|b|x|million|billion|thousand|crore|lakh|hours?|days?|weeks?|months?|users?|clients?|projects?|teams?|members?|engineers?|customers?)\b",
        re.IGNORECASE,
    )
    # Exclude lines that look like pure date ranges or contact headers
    date_only_re = re.compile(r"^(?:19|20)\d{2}\s*[-–]\s*(?:(?:19|20)\d{2}|present|current)$", re.I)
    quantified_lines = 0
    for ln in lines:
        if date_only_re.match(ln) or "@" in ln or "linkedin.com" in ln.lower():
            continue
        if quant_pattern.search(ln):
            quantified_lines += 1

    if quantified_lines >= 6:
        checks_passed += 10
    else:
        issues.append({
            "check": f"Quantified impact ({quantified_lines}/6 lines found)",
            "points_lost": 10,
            "fix": "Add measurable results (percentages, revenue/cost saved, team size, volume, time saved) to at least 6 bullet points.",
        })

    # 6. Length 300-900 words (10)
    words = re.findall(r"\b\w+\b", resume_text)
    word_count = len(words)
    if 300 <= word_count <= 900:
        checks_passed += 10
    elif word_count < 300:
        issues.append({
            "check": f"Resume length ({word_count} words)",
            "points_lost": 10,
            "fix": "Your resume is under 300 words. Expand your role descriptions and project impact to reach 350–800 words.",
        })
    else:
        issues.append({
            "check": f"Resume length ({word_count} words)",
            "points_lost": 10,
            "fix": "Your resume exceeds 900 words. Tighten older or less relevant bullets so recruiters can scan it quickly.",
        })

    # 7. No tables in DOCX (5)
    if not has_docx_tables:
        checks_passed += 5
    else:
        issues.append({
            "check": "Tables detected in DOCX",
            "points_lost": 5,
            "fix": "Remove tables from your DOCX layout. Many ATS parsers scramble multi-column tables; use a single-column flow.",
        })

    return {
        "score": checks_passed,
        "word_count": word_count,
        "quantified_lines": quantified_lines,
        "issues": issues,
    }


def compute_final_score(keyword_score: int, format_score: int, role_fit_score: int) -> Tuple[int, str, str]:
    final = round(0.45 * keyword_score + 0.20 * format_score + 0.35 * role_fit_score)
    final = max(0, min(100, final))
    if final >= 80:
        return final, "High", "Strong chance of clearing ATS filters and reaching a recruiter."
    if final >= 65:
        return final, "Moderate", "Competitive, but closing keyword and impact gaps will raise shortlist odds."
    if final >= 45:
        return final, "Low to moderate", "Likely to be filtered out unless tailored more closely to the role."
    return final, "Low", "High risk of automatic rejection due to major keyword, structure, or role-fit gaps."


# ---------------------------------------------------------------------------
# Gemini Analysis & Generation Pipelines
# ---------------------------------------------------------------------------
def run_full_analysis(jd_text: str, resume_text: str, has_docx_tables: bool = False) -> Dict[str, Any]:
    system_prompt = (
        "You are a senior technical recruiter and ATS specialist. "
        "Your job is to extract structured ATS keywords from a Job Description and evaluate a candidate's resume honestly. "
        "NEVER suggest inventing experience, tools, metrics, degrees, or employers. "
        "Return strictly valid JSON matching the requested schema."
    )
    user_prompt = f"""Analyze the Job Description (JD) and Resume below.

Return a JSON object with EXACTLY these keys:
{{
  "must_have": [
    {{"keyword": "exact skill/tool/cert/title phrase from JD", "synonyms": ["common variant or acronym"]}}
  ],
  "nice_to_have": [
    {{"keyword": "preferred skill/tool/domain term", "synonyms": ["variant"]}}
  ],
  "semantic_fit": 0,
  "fit_reasoning": "2-3 concise sentences explaining seniority, domain, and experience alignment like a recruiter.",
  "strengths": ["specific strength backed by resume"],
  "gaps": ["real experience, domain, or seniority gap — NOT just missing buzzwords"],
  "suggestions": [
    {{"section": "Summary|Experience|Projects|Skills|Education", "issue": "specific weakness or unquantified bullet", "fix": "truthful, actionable fix without inventing facts"}}
  ]
}}

Rules:
- must_have: 8 to 20 items covering hard skills, tools, certifications, domain terms, and exact job-title phrases from the JD.
- nice_to_have: 4 to 12 items covering preferred/bonus skills from the JD.
- semantic_fit: integer from 0 to 100 based on relevance of experience, education, projects, seniority match, and domain match.
- strengths: 3 to 5 items.
- gaps: 2 to 5 real gaps (or empty list if none).
- suggestions: 4 to 7 concrete, section-level improvements (highlight weak or unquantified bullets).

=== JOB DESCRIPTION ===
{jd_text}

=== RESUME ===
{resume_text}
"""
    ai_data = call_gemini_json(system_prompt, user_prompt, temperature=0.15)

    must_have = ai_data.get("must_have") or []
    nice_to_have = ai_data.get("nice_to_have") or []

    kw_result = score_keywords(resume_text, must_have, nice_to_have)
    fmt_result = score_format_and_structure(resume_text, has_docx_tables=has_docx_tables)

    try:
        role_fit_score = max(0, min(100, int(round(float(ai_data.get("semantic_fit", 50))))))
    except (TypeError, ValueError):
        role_fit_score = 50

    final_score, band, band_desc = compute_final_score(
        kw_result["score"], fmt_result["score"], role_fit_score
    )

    return {
        "final_score": final_score,
        "band": band,
        "band_description": band_desc,
        "subscores": {
            "keyword_match": kw_result["score"],
            "format_structure": fmt_result["score"],
            "role_fit": role_fit_score,
        },
        "keywords": {
            "must_have_raw": must_have,
            "nice_to_have_raw": nice_to_have,
            "matched": kw_result["matched"],
            "missing": kw_result["missing"],
        },
        "format": fmt_result,
        "role_fit": {
            "score": role_fit_score,
            "reasoning": str(ai_data.get("fit_reasoning", "")).strip(),
            "strengths": [str(x) for x in (ai_data.get("strengths") or [])],
            "gaps": [str(x) for x in (ai_data.get("gaps") or [])],
            "suggestions": [
                {
                    "section": str(s.get("section", "General")),
                    "issue": str(s.get("issue", "")),
                    "fix": str(s.get("fix", "")),
                }
                for s in (ai_data.get("suggestions") or [])
                if isinstance(s, dict)
            ],
        },
    }


def generate_tailored_resume_json(
    jd_text: str,
    resume_text: str,
    extra_facts: str,
    analysis: Dict[str, Any],
) -> Dict[str, Any]:
    missing_req = [m["keyword"] for m in analysis["keywords"]["missing"] if m.get("required")]
    missing_nice = [m["keyword"] for m in analysis["keywords"]["missing"] if not m.get("required")]
    format_fixes = [i["fix"] for i in analysis["format"]["issues"]]

    system_prompt = """You are an expert ATS resume writer. Rewrite the candidate's resume specifically for the target Job Description while strictly obeying EVERY HARD RULE below:

HARD RULES (NON-NEGOTIABLE):
1. ZERO FABRICATION: Use ONLY facts present in the Original Resume or the Candidate's Extra Facts. NEVER invent employers, job titles, degrees, dates, metrics, tools, certifications, or projects.
2. TRUTHFUL KEYWORD INTEGRATION: Add a JD keyword ONLY where the candidate's real experience or extra facts genuinely support it. If a missing JD keyword is NOT supported by the candidate's facts, DO NOT add it to the resume — place it in "needs_confirmation" so the candidate can confirm and add it later.
3. EXACT JD WORDING & ACRONYMS: Mirror the JD's exact terminology for skills/tools where truthful. Write important acronyms in both full and short form at least once, e.g., "Discounted Cash Flow (DCF)".
4. ORDER & BULLETS: Reorder sections and bullets so the most relevant experience for this JD comes first. Start every bullet with a strong action verb, follow "action + task + result", and preserve EVERY number/metric from the original resume and extra facts.
5. ATS-SAFE STRUCTURE: Standard headings only (Summary, Education, Experience, Projects, Skills, Certifications). Single-column plain content only. Contact details go in the body JSON fields, never headers/footers.
6. CONCISE ONE-PAGE TARGET (early-career): Write a 2-3 line Summary tailored to the target role. Maximum 4 bullets per role/project. Keep consistent date format (e.g., "Sep 2024 - Present" or "May 2023 - Aug 2023").
7. WEAVE EXTRA FACTS: Integrate any candidate-supplied "Extra Facts" naturally into the most appropriate section in ATS-friendly wording.

Return strictly valid JSON with no markdown fences."""

    user_prompt = f"""Build the tailored resume JSON using ONLY the facts below.

Required JSON schema:
{{
  "name": "Candidate Full Name",
  "contact": {{
    "email": "",
    "phone": "",
    "location": "",
    "linkedin": ""
  }},
  "summary": "2-3 sentence role-tailored summary grounded strictly in candidate facts.",
  "education": [
    {{
      "institution": "",
      "degree": "",
      "dates": "",
      "details": ""
    }}
  ],
  "experience": [
    {{
      "title": "",
      "company": "",
      "location": "",
      "dates": "",
      "bullets": ["Action verb + task + result"]
    }}
  ],
  "projects": [
    {{
      "name": "",
      "tech": "",
      "dates": "",
      "bullets": ["Action verb + task + result"]
    }}
  ],
  "skills": {{
    "Category Name": ["Skill 1", "Skill 2"]
  }},
  "certifications": ["Certification Name — Issuer (Year)"],
  "changes": [
    "Clear description of what was changed/reordered/woven in and why"
  ],
  "needs_confirmation": [
    "Missing JD skill/tool not proven in resume (ask candidate if they have it)"
  ]
}}

=== JOB DESCRIPTION ===
{jd_text}

=== ORIGINAL RESUME ===
{resume_text}

=== CANDIDATE EXTRA FACTS (TRUTHFUL ADDITIONS TO WEAVE IN) ===
{extra_facts.strip() or "None provided."}

=== MISSING REQUIRED KEYWORDS ===
{", ".join(missing_req) or "None"}

=== MISSING NICE-TO-HAVE KEYWORDS ===
{", ".join(missing_nice) or "None"}

=== FORMAT ISSUES TO RESOLVE ===
{"; ".join(format_fixes) or "None"}
"""
    return call_gemini_json(system_prompt, user_prompt, temperature=0.2)


def generate_cover_letter(jd_text: str, resume_text: str, extra_facts: str) -> Dict[str, Any]:
    system_prompt = (
        "You are an expert career coach and recruiter. Write a concise, compelling, ATS-friendly cover letter "
        "(250–350 words, 3–4 short paragraphs) tailored to the Job Description. "
        "HARD RULE: Use ONLY facts present in the resume or extra facts. NEVER invent companies, metrics, degrees, "
        "tools, or achievements. Return valid JSON."
    )
    user_prompt = f"""Return JSON with this exact schema:
{{
  "subject": "Application for <Role Title> — <Candidate Name>",
  "salutation": "Dear Hiring Manager,",
  "paragraphs": ["Opening paragraph", "Body paragraph 1", "Body paragraph 2", "Closing paragraph"],
  "sign_off": "Sincerely,\\n<Candidate Name>"
}}

=== JOB DESCRIPTION ===
{jd_text}

=== RESUME ===
{resume_text}

=== EXTRA FACTS ===
{extra_facts.strip() or "None provided."}
"""
    return call_gemini_json(system_prompt, user_prompt, temperature=0.3)


# ---------------------------------------------------------------------------
# Renderers: Plain Text, DOCX (10.5pt Calibri, 0.7" margins), PDF (ReportLab)
# ---------------------------------------------------------------------------
def resume_json_to_plain_text(data: Dict[str, Any]) -> str:
    lines: List[str] = []
    name = str(data.get("name") or "").strip()
    if name:
        lines.append(name.upper())

    contact = data.get("contact") or {}
    contact_parts = [
        str(contact.get(k) or "").strip()
        for k in ("location", "phone", "email", "linkedin")
        if str(contact.get(k) or "").strip()
    ]
    if contact_parts:
        lines.append(" | ".join(contact_parts))
    lines.append("")

    summary = str(data.get("summary") or "").strip()
    if summary:
        lines.append("SUMMARY")
        lines.append(summary)
        lines.append("")

    experience = data.get("experience") or []
    if experience:
        lines.append("EXPERIENCE")
        for role in experience:
            if not isinstance(role, dict):
                continue
            header_left = " — ".join(
                p for p in [str(role.get("title") or "").strip(), str(role.get("company") or "").strip()] if p
            )
            header_right = " | ".join(
                p for p in [str(role.get("location") or "").strip(), str(role.get("dates") or "").strip()] if p
            )
            lines.append(f"{header_left} ({header_right})" if header_right else header_left)
            for b in (role.get("bullets") or [])[:4]:
                if str(b).strip():
                    lines.append(f"- {str(b).strip()}")
            lines.append("")

    projects = data.get("projects") or []
    if projects:
        lines.append("PROJECTS")
        for proj in projects:
            if not isinstance(proj, dict):
                continue
            title_parts = [str(proj.get("name") or "").strip()]
            if str(proj.get("tech") or "").strip():
                title_parts.append(f"[{str(proj.get('tech')).strip()}]")
            if str(proj.get("dates") or "").strip():
                title_parts.append(f"({str(proj.get('dates')).strip()})")
            lines.append(" ".join(p for p in title_parts if p))
            for b in (proj.get("bullets") or [])[:4]:
                if str(b).strip():
                    lines.append(f"- {str(b).strip()}")
            lines.append("")

    education = data.get("education") or []
    if education:
        lines.append("EDUCATION")
        for edu in education:
            if not isinstance(edu, dict):
                continue
            deg = str(edu.get("degree") or "").strip()
            inst = str(edu.get("institution") or "").strip()
            dates = str(edu.get("dates") or "").strip()
            details = str(edu.get("details") or "").strip()
            top = " — ".join(p for p in (deg, inst) if p)
            if dates:
                top = f"{top} ({dates})"
            lines.append(top)
            if details:
                lines.append(details)
        lines.append("")

    skills = data.get("skills") or {}
    if isinstance(skills, dict) and skills:
        lines.append("SKILLS")
        for cat, items in skills.items():
            if isinstance(items, list) and items:
                clean_items = [str(i).strip() for i in items if str(i).strip()]
                if clean_items:
                    lines.append(f"{cat}: {', '.join(clean_items)}")
        lines.append("")

    certs = [str(c).strip() for c in (data.get("certifications") or []) if str(c).strip()]
    if certs:
        lines.append("CERTIFICATIONS")
        for c in certs:
            lines.append(f"- {c}")
        lines.append("")

    return "\n".join(lines).strip()


def _add_bottom_border(paragraph) -> None:
    pPr = paragraph._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "2")
    bottom.set(qn("w:color"), "2B3A55")
    pBdr.append(bottom)
    pPr.append(pBdr)


def build_docx_bytes(data: Dict[str, Any]) -> io.BytesIO:
    """
    Single-column, ATS-safe DOCX: 10.5 pt Calibri, 0.7" margins,
    no tables, no headers/footers, contact details in body.
    """
    doc = docx.Document()
    for section in doc.sections:
        section.top_margin = Inches(0.7)
        section.bottom_margin = Inches(0.7)
        section.left_margin = Inches(0.7)
        section.right_margin = Inches(0.7)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10.5)
    normal_style.font.color.rgb = RGBColor(0x1F, 0x29, 0x37)

    def add_section_heading(title: str) -> None:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(8)
        p.paragraph_format.space_after = Pt(3)
        p.paragraph_format.keep_with_next = True
        run = p.add_run(title.upper())
        run.bold = True
        run.font.name = "Calibri"
        run.font.size = Pt(11)
        run.font.color.rgb = RGBColor(0x1E, 0x3A, 0x5F)
        _add_bottom_border(p)

    # Name & Contact in body
    name_p = doc.add_paragraph()
    name_p.alignment = WD_ALIGN_PARAGRAPH.LEFT
    name_p.paragraph_format.space_before = Pt(0)
    name_p.paragraph_format.space_after = Pt(2)
    name_run = name_p.add_run(str(data.get("name") or "Candidate").strip())
    name_run.bold = True
    name_run.font.name = "Calibri"
    name_run.font.size = Pt(15)
    name_run.font.color.rgb = RGBColor(0x11, 0x18, 0x27)

    contact = data.get("contact") or {}
    contact_parts = [
        str(contact.get(k) or "").strip()
        for k in ("location", "phone", "email", "linkedin")
        if str(contact.get(k) or "").strip()
    ]
    if contact_parts:
        cp = doc.add_paragraph()
        cp.paragraph_format.space_before = Pt(0)
        cp.paragraph_format.space_after = Pt(6)
        crun = cp.add_run(" | ".join(contact_parts))
        crun.font.name = "Calibri"
        crun.font.size = Pt(9.5)
        crun.font.color.rgb = RGBColor(0x4B, 0x55, 0x63)

    # Summary
    summary = str(data.get("summary") or "").strip()
    if summary:
        add_section_heading("Summary")
        p = doc.add_paragraph(summary)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(4)

    # Experience
    experience = data.get("experience") or []
    if experience:
        add_section_heading("Experience")
        for role in experience:
            if not isinstance(role, dict):
                continue
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.space_after = Pt(1)
            p.paragraph_format.keep_with_next = True

            title = str(role.get("title") or "").strip()
            company = str(role.get("company") or "").strip()
            loc = str(role.get("location") or "").strip()
            dates = str(role.get("dates") or "").strip()

            r_title = p.add_run(title)
            r_title.bold = True
            if company:
                p.add_run(f" — {company}")
            meta = " | ".join(x for x in (loc, dates) if x)
            if meta:
                r_meta = p.add_run(f"   ({meta})")
                r_meta.italic = True
                r_meta.font.size = Pt(9.5)
                r_meta.font.color.rgb = RGBColor(0x4B, 0x55, 0x63)

            for bullet in (role.get("bullets") or [])[:4]:
                btxt = str(bullet).strip()
                if btxt:
                    bp = doc.add_paragraph(btxt, style="List Bullet")
                    bp.paragraph_format.space_before = Pt(0)
                    bp.paragraph_format.space_after = Pt(1.5)

    # Projects
    projects = data.get("projects") or []
    if projects:
        add_section_heading("Projects")
        for proj in projects:
            if not isinstance(proj, dict):
                continue
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.space_after = Pt(1)
            p.paragraph_format.keep_with_next = True

            r_name = p.add_run(str(proj.get("name") or "").strip())
            r_name.bold = True
            tech = str(proj.get("tech") or "").strip()
            dates = str(proj.get("dates") or "").strip()
            if tech:
                p.add_run(f" | {tech}")
            if dates:
                r_dates = p.add_run(f"   ({dates})")
                r_dates.italic = True
                r_dates.font.size = Pt(9.5)
                r_dates.font.color.rgb = RGBColor(0x4B, 0x55, 0x63)

            for bullet in (proj.get("bullets") or [])[:4]:
                btxt = str(bullet).strip()
                if btxt:
                    bp = doc.add_paragraph(btxt, style="List Bullet")
                    bp.paragraph_format.space_before = Pt(0)
                    bp.paragraph_format.space_after = Pt(1.5)

    # Education
    education = data.get("education") or []
    if education:
        add_section_heading("Education")
        for edu in education:
            if not isinstance(edu, dict):
                continue
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(3)
            p.paragraph_format.space_after = Pt(1)
            r_deg = p.add_run(str(edu.get("degree") or "").strip())
            r_deg.bold = True
            inst = str(edu.get("institution") or "").strip()
            dates = str(edu.get("dates") or "").strip()
            if inst:
                p.add_run(f" — {inst}")
            if dates:
                r_d = p.add_run(f"   ({dates})")
                r_d.italic = True
                r_d.font.size = Pt(9.5)
                r_d.font.color.rgb = RGBColor(0x4B, 0x55, 0x63)
            details = str(edu.get("details") or "").strip()
            if details:
                dp = doc.add_paragraph(details)
                dp.paragraph_format.space_before = Pt(0)
                dp.paragraph_format.space_after = Pt(2)

    # Skills
    skills = data.get("skills") or {}
    if isinstance(skills, dict) and skills:
        add_section_heading("Skills")
        for cat, items in skills.items():
            if isinstance(items, list) and items:
                clean_items = [str(i).strip() for i in items if str(i).strip()]
                if clean_items:
                    p = doc.add_paragraph()
                    p.paragraph_format.space_before = Pt(1)
                    p.paragraph_format.space_after = Pt(1.5)
                    rc = p.add_run(f"{cat}: ")
                    rc.bold = True
                    p.add_run(", ".join(clean_items))

    # Certifications
    certs = [str(c).strip() for c in (data.get("certifications") or []) if str(c).strip()]
    if certs:
        add_section_heading("Certifications")
        for c in certs:
            bp = doc.add_paragraph(c, style="List Bullet")
            bp.paragraph_format.space_before = Pt(0)
            bp.paragraph_format.space_after = Pt(1.5)

    buffer = io.BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    return buffer


def build_pdf_bytes(data: Dict[str, Any]) -> io.BytesIO:
    """
    Single-column, ATS-friendly PDF using ReportLab with 0.7" margins.
    """
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=0.7 * inch,
        rightMargin=0.7 * inch,
        topMargin=0.7 * inch,
        bottomMargin=0.7 * inch,
    )

    base = getSampleStyleSheet()
    name_style = ParagraphStyle(
        "NameStyle",
        parent=base["Normal"],
        fontName="Helvetica-Bold",
        fontSize=15,
        leading=18,
        textColor=colors.HexColor("#111827"),
        spaceAfter=2,
    )
    contact_style = ParagraphStyle(
        "ContactStyle",
        parent=base["Normal"],
        fontName="Helvetica",
        fontSize=9.5,
        leading=12,
        textColor=colors.HexColor("#4B5563"),
        spaceAfter=6,
    )
    heading_style = ParagraphStyle(
        "HeadingStyle",
        parent=base["Normal"],
        fontName="Helvetica-Bold",
        fontSize=10.5,
        leading=13,
        textColor=colors.HexColor("#1E3A5F"),
        spaceBefore=8,
        spaceAfter=2,
    )
    body_style = ParagraphStyle(
        "BodyStyle",
        parent=base["Normal"],
        fontName="Helvetica",
        fontSize=10,
        leading=13.5,
        textColor=colors.HexColor("#1F2937"),
        spaceAfter=3,
    )
    bullet_style = ParagraphStyle(
        "BulletStyle",
        parent=body_style,
        leftIndent=14,
        firstLineIndent=-8,
        spaceAfter=2,
    )

    story = []

    def add_heading(title: str) -> None:
        story.append(Paragraph(xml_escape(title.upper()), heading_style))
        story.append(HRFlowable(width="100%", thickness=0.7, color=colors.HexColor("#2B3A55"), spaceAfter=4))

    story.append(Paragraph(xml_escape(str(data.get("name") or "Candidate").strip()), name_style))

    contact = data.get("contact") or {}
    contact_parts = [
        str(contact.get(k) or "").strip()
        for k in ("location", "phone", "email", "linkedin")
        if str(contact.get(k) or "").strip()
    ]
    if contact_parts:
        story.append(Paragraph(xml_escape(" | ".join(contact_parts)), contact_style))

    summary = str(data.get("summary") or "").strip()
    if summary:
        add_heading("Summary")
        story.append(Paragraph(xml_escape(summary), body_style))

    experience = data.get("experience") or []
    if experience:
        add_heading("Experience")
        for role in experience:
            if not isinstance(role, dict):
                continue
            title = xml_escape(str(role.get("title") or "").strip())
            company = xml_escape(str(role.get("company") or "").strip())
            loc = xml_escape(str(role.get("location") or "").strip())
            dates = xml_escape(str(role.get("dates") or "").strip())
            meta = " | ".join(x for x in (loc, dates) if x)
            line = f"<b>{title}</b>"
            if company:
                line += f" — {company}"
            if meta:
                line += f" <i>({meta})</i>"
            story.append(Paragraph(line, body_style))
            for b in (role.get("bullets") or [])[:4]:
                if str(b).strip():
                    story.append(Paragraph(f"• {xml_escape(str(b).strip())}", bullet_style))
            story.append(Spacer(1, 3))

    projects = data.get("projects") or []
    if projects:
        add_heading("Projects")
        for proj in projects:
            if not isinstance(proj, dict):
                continue
            pname = xml_escape(str(proj.get("name") or "").strip())
            tech = xml_escape(str(proj.get("tech") or "").strip())
            dates = xml_escape(str(proj.get("dates") or "").strip())
            line = f"<b>{pname}</b>"
            if tech:
                line += f" | {tech}"
            if dates:
                line += f" <i>({dates})</i>"
            story.append(Paragraph(line, body_style))
            for b in (proj.get("bullets") or [])[:4]:
                if str(b).strip():
                    story.append(Paragraph(f"• {xml_escape(str(b).strip())}", bullet_style))
            story.append(Spacer(1, 3))

    education = data.get("education") or []
    if education:
        add_heading("Education")
        for edu in education:
            if not isinstance(edu, dict):
                continue
            deg = xml_escape(str(edu.get("degree") or "").strip())
            inst = xml_escape(str(edu.get("institution") or "").strip())
            dates = xml_escape(str(edu.get("dates") or "").strip())
            line = f"<b>{deg}</b>"
            if inst:
                line += f" — {inst}"
            if dates:
                line += f" <i>({dates})</i>"
            story.append(Paragraph(line, body_style))
            details = str(edu.get("details") or "").strip()
            if details:
                story.append(Paragraph(xml_escape(details), body_style))

    skills = data.get("skills") or {}
    if isinstance(skills, dict) and skills:
        add_heading("Skills")
        for cat, items in skills.items():
            if isinstance(items, list) and items:
                clean_items = [str(i).strip() for i in items if str(i).strip()]
                if clean_items:
                    line = f"<b>{xml_escape(str(cat))}:</b> {xml_escape(', '.join(clean_items))}"
                    story.append(Paragraph(line, body_style))

    certs = [str(c).strip() for c in (data.get("certifications") or []) if str(c).strip()]
    if certs:
        add_heading("Certifications")
        for c in certs:
            story.append(Paragraph(f"• {xml_escape(c)}", bullet_style))

    doc.build(story)
    buffer.seek(0)
    return buffer


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.errorhandler(413)
def handle_file_too_large(_err):
    return jsonify({"error": "Uploaded file is too large. Maximum allowed size is 5 MB."}), 413


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "model": os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")})


@app.route("/api/analyze", methods=["POST"])
def api_analyze():
    try:
        jd_text = (request.form.get("jd_text") or "").strip()
        resume_text = (request.form.get("resume_text") or "").strip()
        has_docx_tables = False

        uploaded = request.files.get("resume_file")
        if uploaded and uploaded.filename:
            resume_text, has_docx_tables = extract_resume_from_upload(uploaded)

        validate_inputs(jd_text, resume_text)
        result = run_full_analysis(jd_text, resume_text, has_docx_tables=has_docx_tables)
        result["extracted_resume_text"] = resume_text
        return jsonify(result)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception:
        logger.exception("Unexpected error in /api/analyze")
        return jsonify({"error": "An unexpected error occurred while analyzing your resume."}), 500


@app.route("/api/tailor", methods=["POST"])
def api_tailor():
    try:
        payload = request.get_json(silent=True) or {}
        jd_text = str(payload.get("jd_text") or "").strip()
        resume_text = str(payload.get("resume_text") or "").strip()
        extra_facts = str(payload.get("extra_facts") or "").strip()
        analysis = payload.get("analysis")

        validate_inputs(jd_text, resume_text)
        if len(extra_facts) > 10000:
            raise ValueError("Extra facts exceed the 10,000 character limit.")
        if not isinstance(analysis, dict) or "keywords" not in analysis:
            raise ValueError("Please run 'Check my resume' before generating a tailored resume.")

        tailored_json = generate_tailored_resume_json(jd_text, resume_text, extra_facts, analysis)
        plain_text = resume_json_to_plain_text(tailored_json)

        # Deterministic re-scoring on the tailored text (guaranteed no tables)
        new_kw = score_keywords(
            plain_text,
            analysis["keywords"].get("must_have_raw") or [],
            analysis["keywords"].get("nice_to_have_raw") or [],
        )
        new_fmt = score_format_and_structure(plain_text, has_docx_tables=False)
        role_fit_score = analysis["subscores"]["role_fit"]
        new_final, new_band, new_band_desc = compute_final_score(
            new_kw["score"], new_fmt["score"], role_fit_score
        )

        return jsonify({
            "resume_json": tailored_json,
            "plain_text": plain_text,
            "changes": [str(c) for c in (tailored_json.get("changes") or [])],
            "needs_confirmation": [str(n) for n in (tailored_json.get("needs_confirmation") or [])],
            "original_score": {
                "final_score": analysis["final_score"],
                "band": analysis["band"],
                "subscores": analysis["subscores"],
            },
            "new_score": {
                "final_score": new_final,
                "band": new_band,
                "band_description": new_band_desc,
                "subscores": {
                    "keyword_match": new_kw["score"],
                    "format_structure": new_fmt["score"],
                    "role_fit": role_fit_score,
                },
                "matched_keywords": new_kw["matched"],
                "missing_keywords": new_kw["missing"],
                "format_issues": new_fmt["issues"],
            },
        })
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception:
        logger.exception("Unexpected error in /api/tailor")
        return jsonify({"error": "An unexpected error occurred while building the tailored resume."}), 500


@app.route("/api/export/<fmt>", methods=["POST"])
def api_export(fmt: str):
    try:
        payload = request.get_json(silent=True) or {}
        resume_json = payload.get("resume_json")
        if not isinstance(resume_json, dict):
            return jsonify({"error": "Missing resume data for export."}), 400

        safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(resume_json.get("name") or "Tailored_Resume")).strip("_")
        if not safe_name:
            safe_name = "Tailored_Resume"

        if fmt == "docx":
            buf = build_docx_bytes(resume_json)
            return send_file(
                buf,
                mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                as_attachment=True,
                download_name=f"{safe_name}_ResumeFit.docx",
            )
        if fmt == "pdf":
            buf = build_pdf_bytes(resume_json)
            return send_file(
                buf,
                mimetype="application/pdf",
                as_attachment=True,
                download_name=f"{safe_name}_ResumeFit.pdf",
            )
        return jsonify({"error": "Unsupported export format. Use 'docx' or 'pdf'."}), 400
    except Exception:
        logger.exception("Unexpected error in /api/export/%s", fmt)
        return jsonify({"error": "Could not generate the download file."}), 500


@app.route("/api/compare", methods=["POST"])
def api_compare():
    """Multi-JD mode: score one resume against up to 3 JDs and rank them."""
    try:
        resume_text = (request.form.get("resume_text") or "").strip()
        has_docx_tables = False
        uploaded = request.files.get("resume_file")
        if uploaded and uploaded.filename:
            resume_text, has_docx_tables = extract_resume_from_upload(uploaded)

        if len(resume_text) < MIN_RESUME_CHARS:
            raise ValueError(f"Resume text is too short (minimum {MIN_RESUME_CHARS} characters).")
        if len(resume_text) > MAX_TEXT_CHARS:
            raise ValueError(f"Resume exceeds the {MAX_TEXT_CHARS:,} character limit.")

        jds: List[Tuple[str, str]] = []
        for idx in (1, 2, 3):
            label = (request.form.get(f"jd_label_{idx}") or f"Role #{idx}").strip()
            text = (request.form.get(f"jd_text_{idx}") or "").strip()
            if text:
                if len(text) < MIN_JD_CHARS:
                    raise ValueError(f"{label} is too short (minimum {MIN_JD_CHARS} characters).")
                if len(text) > MAX_TEXT_CHARS:
                    raise ValueError(f"{label} exceeds the {MAX_TEXT_CHARS:,} character limit.")
                jds.append((label, text))

        if len(jds) < 2:
            raise ValueError("Please provide at least 2 job descriptions (up to 3) to compare.")

        def analyze_one(item: Tuple[str, str]) -> Dict[str, Any]:
            label, text = item
            res = run_full_analysis(text, resume_text, has_docx_tables=has_docx_tables)
            missing_req = [m["keyword"] for m in res["keywords"]["missing"] if m.get("required")]
            return {
                "label": label,
                "final_score": res["final_score"],
                "band": res["band"],
                "subscores": res["subscores"],
                "reasoning": res["role_fit"]["reasoning"],
                "missing_required": missing_req[:8],
            }

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(analyze_one, jds))

        results.sort(key=lambda r: r["final_score"], reverse=True)
        return jsonify({"rankings": results})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception:
        logger.exception("Unexpected error in /api/compare")
        return jsonify({"error": "An unexpected error occurred while comparing job descriptions."}), 500


@app.route("/api/cover-letter", methods=["POST"])
def api_cover_letter():
    try:
        payload = request.get_json(silent=True) or {}
        jd_text = str(payload.get("jd_text") or "").strip()
        resume_text = str(payload.get("resume_text") or "").strip()
        extra_facts = str(payload.get("extra_facts") or "").strip()

        validate_inputs(jd_text, resume_text)
        if len(extra_facts) > 10000:
            raise ValueError("Extra facts exceed the 10,000 character limit.")

        letter_data = generate_cover_letter(jd_text, resume_text, extra_facts)
        return jsonify(letter_data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception:
        logger.exception("Unexpected error in /api/cover-letter")
        return jsonify({"error": "Could not generate the cover letter."}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)