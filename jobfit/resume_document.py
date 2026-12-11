"""Preserve master formatting and add document semantics."""
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

HEADINGS = {
    "Professional Summary", "Technical Skills", "Certification:",
    "Professional Development | OpenShift Home Lab", "Professional Experience", "Education",
}
DECORATIVE = "{http://schemas.microsoft.com/office/drawing/2017/decorative}decorative"


def apply_copy_edits(paragraphs, edits):
    from .resume_tailor import TailoringError

    for edit in edits:
        run = paragraphs[edit["paragraph"]].runs[edit["run"]]
        if run.text != edit["run_before"]:
            raise TailoringError("Copy-edit run changed in the verified master")
        run.text = edit["run_after"]


def prepare_document(doc, moves, edits, keep_with_next):
    paragraphs = doc.paragraphs
    apply_copy_edits(paragraphs, edits)
    for index in keep_with_next:
        paragraphs[index].paragraph_format.keep_with_next = True
    for move in moves:
        for source in move["sources"]:
            paragraphs[move["anchor"]]._p.addprevious(paragraphs[source]._p)
    for paragraph in paragraphs:
        if paragraph.text.strip() in HEADINGS:
            properties = paragraph._p.get_or_add_pPr()
            outline = properties.find(qn("w:outlineLvl"))
            if outline is None:
                outline = OxmlElement("w:outlineLvl")
                properties.insert_element_before(outline, "w:rPr", "w:sectPr", "w:pPrChange")
            outline.set(qn("w:val"), "0")
    defaults = doc.styles.element.find(qn("w:docDefaults"))
    language = defaults.find(f".//{qn('w:lang')}") if defaults is not None else None
    doc.core_properties.language = language.get(qn("w:val"), "en-US") if language is not None else "en-US"
    doc.core_properties.title = "Resume"
    doc.core_properties.subject = "JobFit draft for review"


def inspect_document(doc, candidate):
    paragraphs = doc.paragraphs
    body_text = "\n".join(paragraph.text for paragraph in paragraphs)
    headings = [paragraph for paragraph in paragraphs if paragraph.text.strip() in HEADINGS]

    return {
        "ats": {
            "single_column": all(int(cols.get(qn("w:num"), "1")) == 1 and not len(cols)
                                 for section in doc.sections
                                 for cols in section._sectPr.xpath("./w:cols")),
            "no_tables_or_text_boxes": not bool(doc.element.xpath(".//w:tbl | .//w:txbxContent")),
            "contact_in_body": all(candidate[key] in body_text for key in ("name", "email", "phone")),
            "standard_sections": {"Professional Summary", "Technical Skills", "Professional Experience",
                                  "Education"} <= {paragraph.text.strip() for paragraph in headings},
            "no_replacement_characters": "\ufffd" not in body_text,
        },
        "accessibility": {
            "document_title_and_language": bool(doc.core_properties.title and doc.core_properties.language),
            "semantic_section_headings": bool(headings) and all(
                paragraph._p.xpath("./w:pPr/w:outlineLvl[@w:val='0']") for paragraph in headings),
            "images_described_or_decorative": all(
                bool(properties.get("descr", "").strip()) or
                any(element.get("val") == "1" for element in properties.iter(DECORATIVE))
                for properties in doc.element.xpath(".//wp:docPr")),
        },
    }


def document_markdown(doc):
    lines = ["# Resume draft for review", ""]
    for paragraph in doc.paragraphs:
        value = paragraph.text.strip()
        if not value:
            continue
        if value in HEADINGS:
            lines.extend(("", f"## {value}", ""))
        else:
            prefix = "- " if paragraph._p.xpath("./w:pPr/w:numPr") else ""
            lines.append(prefix + value.replace("\t", " ").replace("\n", "  \n"))
    return "\n".join(lines) + "\n"
