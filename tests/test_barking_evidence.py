"""The Barking evidence extractor must reject an unpinned source."""

from pathlib import Path

import pytest
from audits.extract_barking_cited_pages import main


def test_rejects_pdf_with_wrong_digest(tmp_path: Path) -> None:
    source = tmp_path / "untrusted.pdf"
    source.write_bytes(b"not the pinned source")
    with pytest.raises(ValueError, match="SHA-256"):
        main(source)
