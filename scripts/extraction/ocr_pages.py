"""Image-only / scanned PDF page detection and selective OCR fallback."""
from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

MIN_EMBEDDED_TEXT_CHARS = 25
MIN_OCR_CONFIDENCE = 0.6
DEFAULT_RENDER_SCALE = 2.0
MAX_OCR_RENDER_PIXELS = 25_000_000
MAX_AUDIT_BYTES = 50 * 1024 * 1024
MAX_AUDIT_PAGES = 300
OcrBackend = Callable[[Path, int], tuple[str, float]]


@dataclass(frozen=True)
class PageTextAudit:
    page_number: int
    char_count: int
    image_count: int
    ocr_required: bool
    ocr_applied: bool
    ocr_confidence: float | None
    extracted_text: str
    engine: str


def count_non_whitespace_chars(text: str) -> int:
    return len("".join(str(text or "").split()))


def detect_image_only_pages(
    pdf_path: Path, min_chars: int = MIN_EMBEDDED_TEXT_CHARS, max_bytes: int = MAX_AUDIT_BYTES, max_pages: int = MAX_AUDIT_PAGES
) -> list[PageTextAudit]:
    """Inspect PDF pages within byte/page bounds and flag near-zero embedded text pages."""
    if pdf_path.stat().st_size > max_bytes:
        raise ValueError(f"PDF exceeds MAX_AUDIT_BYTES ({max_bytes})")
    try:
        import pdfplumber
        with pdfplumber.open(str(pdf_path)) as pdf:
            if len(pdf.pages) <= max_pages:
                return [PageTextAudit(i + 1, c, len(p.images or []), c < min_chars, False, None, t, "pdfplumber") for i, p in enumerate(pdf.pages) for t in (p.extract_text() or "",) for c in (count_non_whitespace_chars(t),)]
    except Exception:
        from pypdf import PdfReader
        pages = PdfReader(str(pdf_path)).pages
        if len(pages) <= max_pages:
            return [PageTextAudit(i + 1, c, len(p.images) if hasattr(p, "images") else 0, c < min_chars, False, None, t, "pypdf") for i, p in enumerate(pages) for t in (p.extract_text() or "",) for c in (count_non_whitespace_chars(t),)]
    raise ValueError(f"PDF exceeds MAX_AUDIT_PAGES ({max_pages})")


def _safe_render_scale(w: float, h: float, scale: float = DEFAULT_RENDER_SCALE, max_px: int = MAX_OCR_RENDER_PIXELS) -> float:
    if w <= 0 or h <= 0 or scale <= 0 or max_px <= 0:
        return 0.0
    return float((max_px / (w * h)) ** 0.5) if w * h * scale * scale > max_px else scale


def _default_tesseract_backend(pdf_path: Path, page_number: int) -> tuple[str, float]:
    import pypdfium2 as pdfium
    import pytesseract
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        page = doc[page_number - 1]
        try:
            w, h = page.get_size()
            scale = _safe_render_scale(w, h)
            if scale <= 0 or w * scale < 1 or h * scale < 1:
                return "", 0.0
            pil_img = page.render(scale=scale).to_pil()
        finally:
            page.close()
    finally:
        doc.close()
    try:
        data = pytesseract.image_to_data(pil_img, output_type=pytesseract.Output.DICT, timeout=15)
    finally:
        pil_img.close()
    words = [w for w in data.get("text", []) if str(w).strip()]
    confs = [float(c) for c in data.get("conf", []) if float(c) >= 0]
    return " ".join(words), round((sum(confs) / len(confs) / 100.0) if confs else 0.0, 4)


def _has_tesseract() -> bool:
    try:
        import pypdfium2  # noqa: F401
        import pytesseract
        cmd = str(getattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract") or "tesseract")
        if shutil.which(cmd) is None and not Path(cmd).is_file():
            return False
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def run_selective_ocr(
    pdf_path: Path, audits: list[PageTextAudit], backend: OcrBackend | None = None, min_confidence: float = MIN_OCR_CONFIDENCE
) -> list[PageTextAudit]:
    """Run OCR strictly on pages flagged ocr_required; fail closed if unavailable."""
    active: OcrBackend | None = backend or (_default_tesseract_backend if _has_tesseract() else None)
    engine = "custom_ocr" if backend is not None else ("pytesseract" if active is not None else "unavailable")
    out: list[PageTextAudit] = []
    for a in audits:
        if not a.ocr_required:
            out.append(a)
        elif active is None:
            out.append(replace(a, ocr_applied=False, ocr_confidence=None, engine="unavailable"))
        else:
            try:
                text, conf = active(pdf_path, a.page_number)
            except (OSError, RuntimeError):
                if active is not _default_tesseract_backend:
                    raise
                out.append(replace(a, ocr_applied=False, ocr_confidence=None, engine="unavailable"))
                continue
            out.append(replace(a, ocr_applied=True, ocr_confidence=round(float(conf), 4), extracted_text=text if conf >= min_confidence else a.extracted_text, engine=engine))
    return out


def summarize_ocr_flags(audits: list[PageTextAudit], min_confidence: float = MIN_OCR_CONFIDENCE) -> list[str]:
    req = [str(a.page_number) for a in audits if a.ocr_required]
    low = [str(a.page_number) for a in audits if a.ocr_applied and a.ocr_confidence is not None and a.ocr_confidence < min_confidence]
    return ([f"OCR_REQUIRED_PAGES:{','.join(req)}"] if req else []) + ([f"OCR_LOW_CONFIDENCE_PAGES:{','.join(low)}"] if low else [])
