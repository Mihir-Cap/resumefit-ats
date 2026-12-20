from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

from ai_client import DECISION_MODEL, call_decisions_api, call_text_model_json
from scoring import (
    build_target_roadmap,
    compute_final_score,
    compute_section_improvements,
    score_format_and_structure,
    score_keywords_weighted,
    split_resume_sections,
)

FIVE_LEVEL_RUBRIC = [
    "Missing, irrelevant, or severely weak for this role.",
    "Present but generic, sparse, or weakly aligned with the JD.",
    "Moderately relevant with partial alignment and limited metrics.",
    "Strong alignment with relevant tools/domain and clear accomplishments.",
    "Exceptional match tailored to the role with concrete quantified impact.",
]


def _build_decision_questions() -> Dict[str, Dict[str, Any]]:
    return {
        "sec_summary": {
            "type": "score",
            "instructions": "Rate how well the candidate's Summary/Profile aligns with this target Job Description.",
            "criteria": FIVE_LEVEL_RUBRIC,
        },
        "sec_experience": {
            "type": "score",
            "instructions": "Rate the relevance, depth, and quantified impact of the candidate's Work Experience/Internships for this JD.",
            "criteria": FIVE_LEVEL_RUBRIC,
        },
        "sec_projects": {
            "type": "score",
            "instructions": "Rate how strongly the candidate's Projects demonstrate skills and domain work required by this JD.",
            "criteria": FIVE_LEVEL_RUBRIC,
        },
        "sec_skills": {
            "type": "score",
            "instructions": "Rate how completely the candidate's Skills section matches the technical and domain tools in this JD.",
            "criteria": FIVE_LEVEL_RUBRIC,
        },
        "sec_education": {
            "type": "score",
            "instructions": "Rate how well the candidate's Education and credentials fit the JD requirements.",
            "criteria": FIVE_LEVEL_RUBRIC,
        },
        "fit_seniority": {
            "type": "score",
            "instructions": "Rate the seniority and experience-level match between the candidate and this JD.",
            "criteria": FIVE_LEVEL_RUBRIC,
        },
        "fit_domain": {
            "type": "score",
            "instructions": "Rate the industry and functional domain alignment between the candidate and this JD.",
            "criteria": FIVE_LEVEL_RUBRIC,
        },
        "fit_impact": {
            "type": "score",
            "instructions": "Rate the candidate's overall track record of measurable, high-signal achievements relevant to this JD.",
            "criteria": FIVE_LEVEL_RUBRIC,
        },
    }


def _decision_to_pct(answers: Optional[Dict[str, Any]], key: str, fallback: int) -> int:
    if not answers or key not in answers:
        return fallback
    ans = answers.get(key)
    if isinstance(ans, dict) and "score" in ans:
        try:
            # 0..4 continuous calibrated score -> 0..100%
            return max(0, min(100, int(round(float(ans["score"]) * 25.0))))
        except (TypeError, ValueError):
            pass
    return fallback


def run_full_analysis(jd_text: str, resume_text: str, has_docx_tables: bool = False) -> Dict[str, Any]:
    system_prompt = (
        "You are a senior technical recruiter and ATS specialist. "
        "Extract structured ATS keywords from the Job Description and evaluate the candidate's resume honestly. "
        "NEVER suggest inventing experience, tools, metrics, degrees, or employers. "
        "Return strictly valid JSON matching the requested schema."
    )
    user_prompt = f"""Analyze the Job Description (JD) and Resume below.

Return a JSON object with EXACTLY these keys:
{{
  "must_have": [
    {{"keyword": "exact skill/tool/cert/title phrase from JD", "tier": "must_have|core", "category": "hard_skill|tool|domain|cert", "synonyms": ["common variant or acronym"]}}
  ],
  "nice_to_have": [
    {{"keyword": "preferred skill/tool/domain term", "tier": "nice_to_have", "category": "hard_skill|tool|domain|cert", "synonyms": ["variant"]}}
  ],
  "semantic_fit": 0,
  "section_scores": {{
    "summary": 0,
    "experience": 0,
    "projects": 0,
    "skills": 0,
    "education": 0
  }},
  "fit_reasoning": "2-3 concise sentences explaining seniority, domain, and experience alignment like a recruiter.",
  "strengths": ["specific strength backed by resume"],
  "gaps": ["real experience, domain, or seniority gap — NOT just missing buzzwords"],
  "suggestions": [
    {{"section": "Summary|Experience|Projects|Skills|Education", "issue": "specific weakness or unquantified bullet", "fix": "truthful, actionable fix without inventing facts"}}
  ]
}}

Rules:
- must_have: 8 to 18 items covering hard skills, tools, certifications, domain terms, and exact job-title phrases from the JD. Use tier="must_have" for mandatory requirements and tier="core" for core day-to-day responsibilities.
- nice_to_have: 4 to 10 preferred/bonus items from the JD.
- semantic_fit & section_scores: integers from 0 to 100.
- strengths: 3 to 5 items.
- gaps: 2 to 5 real gaps (or empty list if none).
- suggestions: 4 to 7 concrete section-level improvements.

=== JOB DESCRIPTION ===
{jd_text}

=== RESUME ===
{resume_text}
"""

    decision_input = f"=== JOB DESCRIPTION ===\n{jd_text}\n\n=== CANDIDATE RESUME ===\n{resume_text}"
    decision_questions = _build_decision_questions()

    # Run Flash-Lite extraction and Gemini Decision 1 rubric calibration concurrently
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_text = pool.submit(
            call_text_model_json,
            system_prompt,
            user_prompt,
            "analyze",
            "minimal",
        )
        fut_dec = pool.submit(call_decisions_api, decision_input, decision_questions)
        ai_data, text_model_used = fut_text.result()
        decision_answers = fut_dec.result()

    must_have = ai_data.get("must_have") or []
    nice_to_have = ai_data.get("nice_to_have") or []
    sections = split_resume_sections(resume_text)

    kw_result = score_keywords_weighted(jd_text, resume_text, sections, must_have, nice_to_have)
    fmt_result = score_format_and_structure(resume_text, has_docx_tables=has_docx_tables)

    # Blend/calibrate section scores using Gemini Decision 1 when available
    raw_sec = ai_data.get("section_scores") or {}

    def safe_int(val: Any, default: int = 55) -> int:
        try:
            return max(0, min(100, int(round(float(val)))))
        except (TypeError, ValueError):
            return default

    fallback_fit = safe_int(ai_data.get("semantic_fit"), 55)
    rubric_scores = {
        "summary": _decision_to_pct(decision_answers, "sec_summary", safe_int(raw_sec.get("summary"), 50)),
        "experience": _decision_to_pct(decision_answers, "sec_experience", safe_int(raw_sec.get("experience"), fallback_fit)),
        "projects": _decision_to_pct(decision_answers, "sec_projects", safe_int(raw_sec.get("projects"), 50)),
        "skills": _decision_to_pct(decision_answers, "sec_skills", safe_int(raw_sec.get("skills"), kw_result["score"])),
        "education": _decision_to_pct(decision_answers, "sec_education", safe_int(raw_sec.get("education"), 70)),
    }

    if decision_answers:
        d_sen = _decision_to_pct(decision_answers, "fit_seniority", fallback_fit)
        d_dom = _decision_to_pct(decision_answers, "fit_domain", fallback_fit)
        d_imp = _decision_to_pct(decision_answers, "fit_impact", fallback_fit)
        d_exp = rubric_scores["experience"]
        decision_fit = round(0.35 * d_exp + 0.25 * d_dom + 0.20 * d_sen + 0.20 * d_imp)
        # Calibrated blend: 70% Decision 1 + 30% text recruiter score
        role_fit_score = round(0.70 * decision_fit + 0.30 * fallback_fit)
    else:
        role_fit_score = fallback_fit

    strength_score, band, band_desc = compute_final_score(
        kw_result["score"], fmt_result["score"], role_fit_score
    )

    section_improvements = compute_section_improvements(
        sections, fmt_result, kw_result, rubric_scores
    )
    target_roadmap = build_target_roadmap(
        strength_score=strength_score,
        keyword_score=kw_result["score"],
        fmt_result=fmt_result,
        kw_result=kw_result,
        role_fit_score=role_fit_score,
        section_improvements=section_improvements,
    )

    return {
        # Backward-compatible keys
        "final_score": strength_score,
        "strength_score": strength_score,
        "keyword_score": kw_result["score"],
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
            "earned_pts": kw_result["earned_pts"],
            "max_pts": kw_result["max_pts"],
            "matched": kw_result["matched"],
            "missing": kw_result["missing"],
            "upgrade_opportunities": kw_result["upgrade_opportunities"],
            "top_opportunities": kw_result["top_opportunities"],
        },
        "format": fmt_result,
        "section_improvements": section_improvements,
        "target_roadmap": target_roadmap,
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
        "models_used": {
            "text": text_model_used,
            "rubric": DECISION_MODEL if decision_answers else text_model_used,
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
    weak_skills = [u["keyword"] for u in (analysis["keywords"].get("upgrade_opportunities") or [])]
    format_fixes = [i["fix"] for i in analysis["format"]["issues"]]

    system_prompt = """You are an expert ATS resume writer. Rewrite the candidate's resume specifically for the target Job Description while strictly obeying EVERY HARD RULE below:

HARD RULES (NON-NEGOTIABLE):
1. ZERO FABRICATION: Use ONLY facts present in the Original Resume or the Candidate's Extra Facts. NEVER invent employers, job titles, degrees, dates, metrics, tools, certifications, or projects.
2. TRUTHFUL KEYWORD INTEGRATION: Add a JD keyword ONLY where the candidate's real experience or extra facts genuinely support it. If a missing JD keyword is NOT supported by the candidate's facts, DO NOT add it to the resume — place it in "needs_confirmation" so the candidate can confirm and add it later.
3. UPGRADE WEAK SKILLS: Where the candidate truthfully used a listed skill in a role or project, weave it naturally into an Experience or Project bullet instead of leaving it only in the Skills section.
4. EXACT JD WORDING & ACRONYMS: Mirror the JD's exact terminology for skills/tools where truthful. Write important acronyms in both full and short form at least once, e.g., "Discounted Cash Flow (DCF)".
5. ORDER & BULLETS: Reorder sections and bullets so the most relevant experience for this JD comes first. Start every bullet with a strong action verb, follow "action + task + result", and preserve EVERY number/metric from the original resume and extra facts.
6. ATS-SAFE STRUCTURE: Standard headings only (Summary, Education, Experience, Projects, Skills, Certifications). Single-column plain content only. Contact details go in the body JSON fields, never headers/footers.
7. CONCISE ONE-PAGE TARGET (early-career): Write a 2-3 line Summary tailored to the target role. Maximum 4 bullets per role/project. Keep consistent date format (e.g., "Sep 2024 - Present" or "May 2023 - Aug 2023").
8. WEAVE EXTRA FACTS: Integrate any candidate-supplied "Extra Facts" naturally into the most appropriate section in ATS-friendly wording.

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

=== SKILLS CURRENTLY LISTED ONLY IN SKILLS SECTION (PROVE IN BULLETS IF TRUTHFUL) ===
{", ".join(weak_skills) or "None"}

=== FORMAT ISSUES TO RESOLVE ===
{"; ".join(format_fixes) or "None"}
"""
    tailored_data, model_used = call_text_model_json(
        system_prompt,
        user_prompt,
        task="tailor",
        thinking_level="low",
    )
    tailored_data["_model_used"] = model_used
    return tailored_data


def generate_cover_letter(jd_text: str, resume_text: str, extra_facts: str) -> Dict[str, Any]:
    system_prompt = (
        "You are an expert career coach and recruiter. Write a concise, compelling, ATS-friendly cover letter "
        "(250–350 words, 3–4 short paragraphs) tailored to the Job Description. "
        "HARD RULE: Use ONLY facts present in the resume or extra facts. NEVER invent companies, metrics, degrees, "
        "tools, or achievements. Return strictly valid JSON."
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
    letter_data, _model = call_text_model_json(
        system_prompt,
        user_prompt,
        task="cover_letter",
        thinking_level="minimal",
    )
    return letter_data