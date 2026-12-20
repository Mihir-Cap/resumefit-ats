import io
import os
import re
from typing import Any, Dict, List, Tuple
from xml.sax.saxutils import escape as xml_escape

import docx
import pdfplumber
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MIN_JD_CHARS = 100
MIN_RESUME_CHARS = 150
MAX_TEXT_CHARS = 30000


def extract_resume_from_upload(file_storage) -> Tuple[str, bool]:
    """
    Extracts plain text from an uploaded PDF, DOCX, or TXT file in memory.
    Returns (extracted_text, has_docx_tables).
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
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError("File exceeds the 5 MB size limit.")

    if ext == ".txt":
        for encoding in ("utf-8", "utf-8-sig", "latin-1"):
            try:
                return raw_bytes.decode(encoding).strip(), False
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
    """Single-column, ATS-safe DOCX: 10.5 pt Calibri, 0.7" margins, no tables."""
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

    summary = str(data.get("summary") or "").strip()
    if summary:
        add_section_heading("Summary")
        p = doc.add_paragraph(summary)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(4)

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
    """Single-column, ATS-friendly PDF using ReportLab with 0.7" margins."""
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