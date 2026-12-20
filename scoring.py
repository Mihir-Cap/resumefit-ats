import re
from typing import Any, Dict, List, Optional, Tuple

SECTION_HEADING_MAP = [
    ("summary", re.compile(r"^\s*(?:professional\s+summary|executive\s+summary|summary|profile|objective|about\s+me)\b[:\s-]*$", re.I)),
    ("experience", re.compile(r"^\s*(?:work\s+experience|professional\s+experience|experience|internships?|employment\s+history|career\s+history)\b[:\s-]*$", re.I)),
    ("projects", re.compile(r"^\s*(?:key\s+projects|academic\s+projects|personal\s+projects|projects)\b[:\s-]*$", re.I)),
    ("skills", re.compile(r"^\s*(?:technical\s+skills|core\s+skills|key\s+skills|skills|competencies|tools\s*(?:&|and)\s*technologies)\b[:\s-]*$", re.I)),
    ("education", re.compile(r"^\s*(?:education|academic\s+background|academics|qualifications)\b[:\s-]*$", re.I)),
    ("certifications", re.compile(r"^\s*(?:certifications?|licenses?|awards?|achievements?)\b[:\s-]*$", re.I)),
]

QUANT_RE = re.compile(
    r"(?:\$|₹|€|£|\bUSD\b|\bINR\b|\bEUR\b)\s?\d|"
    r"\d+(?:\.\d+)?\s?%|"
    r"\b\d+(?:,\d{3})+(?:\.\d+)?\b|"
    r"\b\d+(?:\.\d+)?\s?(?:k|m|b|x|million|billion|thousand|crore|lakh|hours?|days?|weeks?|months?|users?|clients?|projects?|teams?|members?|engineers?|customers?)\b",
    re.IGNORECASE,
)


def split_resume_sections(resume_text: str) -> Dict[str, str]:
    """Splits resume plain text into standard buckets for evidence-depth & section audits."""
    buckets: Dict[str, List[str]] = {
        "header": [],
        "summary": [],
        "experience": [],
        "projects": [],
        "skills": [],
        "education": [],
        "certifications": [],
    }
    current = "header"
    for raw_line in resume_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matched_section = None
        if len(line) <= 45:
            for key, pattern in SECTION_HEADING_MAP:
                if pattern.match(line):
                    matched_section = key
                    break
        if matched_section:
            current = matched_section
            continue
        buckets[current].append(line)

    return {k: "\n".join(v).strip() for k, v in buckets.items()}


def _term_pattern(term: str) -> Optional[re.Pattern]:
    clean = (term or "").strip()
    if not clean:
        return None
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(clean) + r"(?![A-Za-z0-9_])", re.IGNORECASE)


def _count_term_occurrences(candidates: List[str], text: str) -> int:
    total = 0
    for cand in candidates:
        pat = _term_pattern(cand)
        if pat:
            total += len(pat.findall(text))
    return total


def _find_matching_lines(candidates: List[str], section_text: str) -> List[str]:
    if not section_text:
        return []
    hits: List[str] = []
    for line in section_text.splitlines():
        for cand in candidates:
            pat = _term_pattern(cand)
            if pat and pat.search(line):
                hits.append(line.strip())
                break
    return hits


def score_keywords_weighted(
    jd_text: str,
    resume_text: str,
    sections: Dict[str, str],
    must_have: List[Dict[str, Any]],
    nice_to_have: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Deterministic weighted keyword engine:
    - Weights each JD keyword by tier (must_have=3, core=2, nice_to_have=1) x JD prominence.
    - Normalizes total possible points to 45.0 (the exact Keyword bucket of the 100-pt ATS score).
    - Grades matched keywords as Strong (100% credit), Moderate (75%), or Weak (45% — Skills-only)
      so anti-stuffing upgrade opportunities carry exact point lifts.
    """
    jd_lines = [ln.strip() for ln in jd_text.splitlines() if ln.strip()]
    jd_title_block = "\n".join(jd_lines[:3])

    raw_items: List[Dict[str, Any]] = []
    seen = set()

    def collect(items: List[Dict[str, Any]], default_tier: str) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            kw = str(item.get("keyword") or "").strip()
            if not kw or kw.lower() in seen:
                continue
            seen.add(kw.lower())

            synonyms = [str(s).strip() for s in (item.get("synonyms") or []) if str(s).strip()]
            tier = str(item.get("tier") or default_tier).strip().lower()
            if tier not in ("must_have", "core", "nice_to_have"):
                tier = default_tier

            base_weight = 3.0 if tier == "must_have" else (2.0 if tier == "core" else 1.0)
            candidates = [kw] + synonyms

            # JD prominence multiplier
            in_title = _count_term_occurrences(candidates, jd_title_block) > 0
            jd_freq = _count_term_occurrences(candidates, jd_text)
            if in_title:
                prominence = 1.4
            elif jd_freq >= 3:
                prominence = 1.25
            elif jd_freq == 2:
                prominence = 1.1
            else:
                prominence = 1.0

            raw_items.append({
                "keyword": kw,
                "synonyms": synonyms,
                "tier": tier,
                "required": tier in ("must_have", "core"),
                "category": str(item.get("category") or "skill").strip(),
                "raw_weight": base_weight * prominence,
                "jd_mentions": max(1, jd_freq),
            })

    collect(must_have, "must_have")
    collect(nice_to_have, "nice_to_have")

    total_raw_weight = sum(x["raw_weight"] for x in raw_items)
    if total_raw_weight <= 0:
        return {
            "score": 0,
            "earned_pts": 0.0,
            "max_pts": 45.0,
            "matched": [],
            "missing": [],
            "upgrade_opportunities": [],
            "top_opportunities": [],
        }

    # Check whether the resume actually had recognizable section headings
    has_structured_sections = any(
        bool(sections.get(k)) for k in ("experience", "projects", "skills", "education")
    )

    matched: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []
    upgrade_opportunities: List[Dict[str, Any]] = []
    earned_pts_total = 0.0

    for item in raw_items:
        max_pts = round((item["raw_weight"] / total_raw_weight) * 45.0, 2)
        if item["tier"] == "must_have" or max_pts >= 3.0:
            strength_tier = "High"
        elif item["tier"] == "core" or max_pts >= 1.8:
            strength_tier = "Medium"
        else:
            strength_tier = "Low"

        candidates = [item["keyword"]] + item["synonyms"]
        matched_via = None
        for cand in candidates:
            pat = _term_pattern(cand)
            if pat and pat.search(resume_text):
                matched_via = cand
                break

        if matched_via:
            # Determine evidence depth across resume sections
            exp_hits = _find_matching_lines(candidates, sections.get("experience", ""))
            proj_hits = _find_matching_lines(candidates, sections.get("projects", ""))
            sum_hits = _find_matching_lines(candidates, sections.get("summary", ""))
            edu_hits = _find_matching_lines(candidates, sections.get("education", ""))
            cert_hits = _find_matching_lines(candidates, sections.get("certifications", ""))
            skill_hits = _find_matching_lines(candidates, sections.get("skills", ""))

            proven_lines = exp_hits + proj_hits
            has_quant_proof = any(QUANT_RE.search(ln) for ln in proven_lines)

            if proven_lines and (has_quant_proof or len(proven_lines) >= 2):
                evidence = "Strong"
                credit_ratio = 1.0
                where = "Experience / Projects (Proven)"
            elif proven_lines:
                evidence = "Strong" if len(proven_lines[0]) >= 65 else "Moderate"
                credit_ratio = 1.0 if evidence == "Strong" else 0.78
                where = "Experience / Projects"
            elif sum_hits or cert_hits or edu_hits:
                evidence = "Moderate"
                credit_ratio = 0.72
                where = "Summary / Education"
            elif skill_hits:
                evidence = "Weak"
                credit_ratio = 0.45
                where = "Skills list only"
            elif not has_structured_sections:
                evidence = "Moderate"
                credit_ratio = 0.80
                where = "Resume body"
            else:
                evidence = "Moderate"
                credit_ratio = 0.75
                where = "Resume body"

            earned = round(max_pts * credit_ratio, 2)
            upgrade_lift = round(max(0.0, max_pts - earned), 1)
            earned_pts_total += earned

            entry = {
                "keyword": item["keyword"],
                "required": item["required"],
                "tier": item["tier"],
                "strength_tier": strength_tier,
                "matched_via": matched_via,
                "evidence": evidence,
                "where": where,
                "max_pts": round(max_pts, 1),
                "earned_pts": round(earned, 1),
                "upgrade_lift": upgrade_lift,
            }
            matched.append(entry)

            if upgrade_lift >= 0.4:
                upgrade_opportunities.append({
                    "keyword": item["keyword"],
                    "action": "upgrade",
                    "strength_tier": strength_tier,
                    "current_evidence": evidence,
                    "where": where,
                    "point_lift": upgrade_lift,
                    "tip": f"Currently in {where}. Prove '{item['keyword']}' inside an Experience or Project bullet with a measurable outcome for +{upgrade_lift} pts.",
                })
        else:
            point_lift = round(max_pts, 1)
            missing.append({
                "keyword": item["keyword"],
                "required": item["required"],
                "tier": item["tier"],
                "strength_tier": strength_tier,
                "synonyms": item["synonyms"],
                "max_pts": point_lift,
                "point_lift": point_lift,
                "jd_mentions": item["jd_mentions"],
            })

    matched.sort(key=lambda x: x["max_pts"], reverse=True)
    missing.sort(key=lambda x: (x["point_lift"], x["required"]), reverse=True)
    upgrade_opportunities.sort(key=lambda x: x["point_lift"], reverse=True)

    # Combined top point-gain opportunities (missing + weak upgrades)
    top_opportunities: List[Dict[str, Any]] = []
    for m in missing:
        top_opportunities.append({
            "keyword": m["keyword"],
            "action": "add",
            "required": m["required"],
            "strength_tier": m["strength_tier"],
            "point_lift": m["point_lift"],
            "tip": f"Missing {'required' if m['required'] else 'preferred'} JD keyword (+{m['point_lift']} pts if backed by real experience).",
        })
    top_opportunities.extend(upgrade_opportunities)
    top_opportunities.sort(key=lambda x: x["point_lift"], reverse=True)

    keyword_score = max(0, min(100, round((earned_pts_total / 45.0) * 100)))
    return {
        "score": keyword_score,
        "earned_pts": round(earned_pts_total, 1),
        "max_pts": 45.0,
        "matched": matched,
        "missing": missing,
        "upgrade_opportunities": upgrade_opportunities,
        "top_opportunities": top_opportunities[:10],
    }


def score_format_and_structure(resume_text: str, has_docx_tables: bool = False) -> Dict[str, Any]:
    checks_passed = 0
    issues: List[Dict[str, Any]] = []

    if re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", resume_text):
        checks_passed += 15
    else:
        issues.append({
            "check": "Email address",
            "points_lost": 15,
            "fix": "Add a professional email address in plain text at the top of the resume body.",
        })

    if re.search(r"(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?)?\d{3,5}[\s.-]?\d{4,5}", resume_text):
        checks_passed += 10
    else:
        issues.append({
            "check": "Phone number",
            "points_lost": 10,
            "fix": "Include a reachable phone number in standard format (e.g., +91 98765 43210).",
        })

    if re.search(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[\w-]+|linkedin\.com", resume_text, re.I):
        checks_passed += 5
    else:
        issues.append({
            "check": "LinkedIn URL",
            "points_lost": 5,
            "fix": "Add your LinkedIn profile URL (e.g., linkedin.com/in/yourname) in the contact line.",
        })

    heading_patterns = [
        ("Education heading", r"(?im)^\s*(?:education|academic background|academics)\b", 15,
         "Add a clear, standalone 'Education' section heading."),
        ("Experience heading", r"(?im)^\s*(?:work\s+experience|professional\s+experience|experience|internships?|employment\s+history)\b", 15,
         "Add a standard 'Experience' or 'Internships' section heading so ATS parsers map your roles."),
        ("Skills heading", r"(?im)^\s*(?:technical\s+skills|core\s+skills|key\s+skills|skills|competencies)\b", 15,
         "Add a dedicated 'Skills' section listing your tools, technologies, and domain skills."),
    ]
    for label, pattern, pts, fix_msg in heading_patterns:
        if re.search(pattern, resume_text):
            checks_passed += pts
        else:
            issues.append({"check": label, "points_lost": pts, "fix": fix_msg})

    lines = [ln.strip() for ln in resume_text.splitlines() if ln.strip()]
    date_only_re = re.compile(r"^(?:19|20)\d{2}\s*[-–]\s*(?:(?:19|20)\d{2}|present|current)$", re.I)
    quantified_lines = 0
    for ln in lines:
        if date_only_re.match(ln) or "@" in ln or "linkedin.com" in ln.lower():
            continue
        if QUANT_RE.search(ln):
            quantified_lines += 1

    if quantified_lines >= 6:
        checks_passed += 10
    else:
        issues.append({
            "check": f"Quantified impact ({quantified_lines}/6 lines found)",
            "points_lost": 10,
            "fix": "Add measurable results (percentages, revenue/cost saved, team size, volume, time saved) to at least 6 bullets.",
        })

    word_count = len(re.findall(r"\b\w+\b", resume_text))
    if 300 <= word_count <= 900:
        checks_passed += 10
    elif word_count < 300:
        issues.append({
            "check": f"Resume length ({word_count} words)",
            "points_lost": 10,
            "fix": "Your resume is under 300 words. Expand your role descriptions and project impact to 350–800 words.",
        })
    else:
        issues.append({
            "check": f"Resume length ({word_count} words)",
            "points_lost": 10,
            "fix": "Your resume exceeds 900 words. Tighten older or less relevant bullets so recruiters can scan it fast.",
        })

    if not has_docx_tables:
        checks_passed += 5
    else:
        issues.append({
            "check": "Tables detected in DOCX",
            "points_lost": 5,
            "fix": "Remove tables from your DOCX layout. Many ATS parsers scramble multi-column tables; use single-column text.",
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
        return final, "Moderate", "Competitive, but closing keyword and section gaps will raise shortlist odds."
    if final >= 45:
        return final, "Low to moderate", "Likely to be filtered out unless tailored more closely to the role."
    return final, "Low", "High risk of automatic rejection due to major keyword, structure, or role-fit gaps."


def compute_section_improvements(
    sections: Dict[str, str],
    fmt_result: Dict[str, Any],
    kw_result: Dict[str, Any],
    rubric_scores: Dict[str, int],
) -> List[Dict[str, Any]]:
    """
    Produces section-wise current %, target %, % improvement needed, and priority level.
    """
    specs = [
        ("experience", "Work Experience", 85, "High Impact"),
        ("skills", "Skills & Tools", 85, "High Impact"),
        ("format", "ATS Format & Structure", 90, "Quick Win"),
        ("projects", "Projects", 80, "Medium Impact"),
        ("summary", "Professional Summary", 80, "Quick Win"),
        ("education", "Education", 80, "Baseline"),
    ]

    results: List[Dict[str, Any]] = []
    for key, label, target_pct, priority in specs:
        if key == "format":
            current_pct = int(fmt_result["score"])
            present = True
        elif key == "skills":
            present = bool(sections.get("skills"))
            # Blend rubric skill alignment (50%) + deterministic keyword match (50%)
            base_rubric = int(rubric_scores.get("skills", kw_result["score"]))
            current_pct = round(0.5 * base_rubric + 0.5 * kw_result["score"])
            if not present:
                current_pct = min(current_pct, 40)
        else:
            present = bool(sections.get(key))
            current_pct = int(rubric_scores.get(key, 50 if present else 20))
            if not present and key in ("summary", "projects"):
                current_pct = min(current_pct, 30)

        current_pct = max(0, min(100, current_pct))
        improvement_needed = max(0, target_pct - current_pct)

        if improvement_needed == 0:
            status = "On Target"
        elif improvement_needed <= 15:
            status = "Needs Polish"
        elif improvement_needed <= 35:
            status = "Needs Work"
        else:
            status = "Major Gap"

        results.append({
            "key": key,
            "section": label,
            "present": present,
            "current_pct": current_pct,
            "target_pct": target_pct,
            "improvement_needed_pct": improvement_needed,
            "status": status,
            "priority": "Strong" if improvement_needed == 0 else priority,
        })

    # Sort highest improvement needed first, keeping High Impact above low impact on ties
    priority_rank = {"High Impact": 0, "Quick Win": 1, "Medium Impact": 2, "Baseline": 3, "Strong": 4}
    results.sort(key=lambda r: (-r["improvement_needed_pct"], priority_rank.get(r["priority"], 3)))
    return results


def build_target_roadmap(
    strength_score: int,
    keyword_score: int,
    fmt_result: Dict[str, Any],
    kw_result: Dict[str, Any],
    role_fit_score: int,
    section_improvements: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Builds a mathematically consistent Target Score & Summary of Target roadmap.
    Separates immediate truthful gains (format + upgrading weak skills + bullet polish)
    from missing JD keywords requiring confirmation.
    """
    target_score = 85 if strength_score < 85 else min(95, max(92, strength_score + 4))
    gap_to_target = max(0, target_score - strength_score)

    top_missing = kw_result.get("missing", [])[:4]
    top_missing_pts = round(sum(m["point_lift"] for m in top_missing), 1)

    weak_upgrades = kw_result.get("upgrade_opportunities", [])[:4]
    weak_upgrade_pts = round(sum(u["point_lift"] for u in weak_upgrades), 1)

    format_lift_pts = round(max(0, 100 - fmt_result["score"]) * 0.20, 1)
    section_fit_lift_pts = round(max(0, 85 - role_fit_score) * 0.35, 1)

    # Truthful score achievable right now without claiming unverified missing skills
    achievable_now = min(98, round(strength_score + weak_upgrade_pts + format_lift_pts + min(section_fit_lift_pts, 7.0)))
    # Projected score if candidate also legitimately possesses top missing skills
    projected_with_keywords = min(99, round(achievable_now + top_missing_pts))

    actions: List[Dict[str, Any]] = []
    if top_missing:
        names = ", ".join(m["keyword"] for m in top_missing[:3])
        actions.append({
            "category": "High-Strength Keywords",
            "potential_pts": top_missing_pts,
            "detail": f"Confirm & weave top missing JD skills ({names}) where truthfully applicable.",
        })
    if weak_upgrades:
        names = ", ".join(u["keyword"] for u in weak_upgrades[:3])
        actions.append({
            "category": "Upgrade Weak Skills",
            "potential_pts": weak_upgrade_pts,
            "detail": f"Move skills listed only in Skills ({names}) into Experience/Project bullets with metrics.",
        })
    if format_lift_pts > 0:
        actions.append({
            "category": "ATS Format Fixes",
            "potential_pts": format_lift_pts,
            "detail": f"Resolve {len(fmt_result['issues'])} structural check(s) for instant deterministic points.",
        })
    if section_fit_lift_pts > 0:
        weakest = [s for s in section_improvements if s["improvement_needed_pct"] > 0 and s["key"] != "format"][:2]
        sec_names = " & ".join(f"{s['section']} (+{s['improvement_needed_pct']}%)" for s in weakest) or "Work Experience"
        actions.append({
            "category": "Section Impact & Alignment",
            "potential_pts": section_fit_lift_pts,
            "detail": f"Strengthen {sec_names} using action + task + measurable result bullets.",
        })

    # Concise, mathematically exact Summary of Target
    if gap_to_target == 0:
        summary_text = (
            f"Your Resume Strength Score ({strength_score}/100) already clears the shortlist benchmark. "
            f"Keyword coverage is {keyword_score}%; focus on selective polish to push toward {target_score}/100."
        )
    else:
        top_section = next((s for s in section_improvements if s["improvement_needed_pct"] > 0), None)
        sec_note = (
            f"Biggest section gap is {top_section['section']} (needs +{top_section['improvement_needed_pct']}%). "
            if top_section else ""
        )
        summary_text = (
            f"You are {gap_to_target} pts away from the {target_score}/100 shortlist target "
            f"(Current Strength: {strength_score}/100, Keyword Score: {keyword_score}%). "
            f"{sec_note}"
            f"You can reach ~{achievable_now}/100 immediately via format fixes (+{format_lift_pts} pts), "
            f"upgrading skills-only keywords (+{weak_upgrade_pts} pts), and stronger bullet impact — "
            f"plus up to +{top_missing_pts} pts from top missing JD keywords if you truly have them."
        )

    return {
        "current_strength_score": strength_score,
        "current_keyword_score": keyword_score,
        "target_score": target_score,
        "gap_to_target": gap_to_target,
        "achievable_now": achievable_now,
        "projected_with_keywords": projected_with_keywords,
        "summary": summary_text,
        "breakdown": {
            "missing_keywords_pts": top_missing_pts,
            "weak_upgrades_pts": weak_upgrade_pts,
            "format_fixes_pts": format_lift_pts,
            "section_impact_pts": section_fit_lift_pts,
        },
        "action_plan": actions,
    }