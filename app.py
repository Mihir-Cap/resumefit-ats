import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Tuple

from flask import Flask, jsonify, render_template, request, send_file

from ai_client import DECISION_MODEL, get_model_chain
from exporter import (
    MAX_TEXT_CHARS,
    MAX_UPLOAD_BYTES,
    MIN_JD_CHARS,
    MIN_RESUME_CHARS,
    build_docx_bytes,
    build_pdf_bytes,
    extract_resume_from_upload,
    resume_json_to_plain_text,
    validate_inputs,
)
from pipeline import (
    generate_cover_letter,
    generate_tailored_resume_json,
    run_full_analysis,
)
from scoring import (
    compute_final_score,
    score_format_and_structure,
    score_keywords_weighted,
    split_resume_sections,
)

# ---------------------------------------------------------------------------
# App configuration & safe logging (never log resume or JD text)
# ---------------------------------------------------------------------------
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("resumefit")


@app.errorhandler(413)
def handle_file_too_large(_err):
    return jsonify({"error": "Uploaded file is too large. Maximum allowed size is 5 MB."}), 413


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "analyze_models": get_model_chain("analyze"),
        "tailor_models": get_model_chain("tailor"),
        "decision_model": DECISION_MODEL,
    })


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
        model_used = tailored_json.pop("_model_used", "")
        plain_text = resume_json_to_plain_text(tailored_json)

        # Deterministic re-scoring on the tailored resume with the weighted keyword engine
        new_sections = split_resume_sections(plain_text)
        new_kw = score_keywords_weighted(
            jd_text,
            plain_text,
            new_sections,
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
            "model_used": model_used,
            "changes": [str(c) for c in (tailored_json.get("changes") or [])],
            "needs_confirmation": [str(n) for n in (tailored_json.get("needs_confirmation") or [])],
            "original_score": {
                "final_score": analysis["final_score"],
                "keyword_score": analysis["subscores"]["keyword_match"],
                "band": analysis["band"],
                "subscores": analysis["subscores"],
            },
            "new_score": {
                "final_score": new_final,
                "keyword_score": new_kw["score"],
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
                "keyword_score": res["keyword_score"],
                "target_score": res["target_roadmap"]["target_score"],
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