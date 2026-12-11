"""Small local retrieval index over the supplied Comprehensive Rules PDF."""
from pathlib import Path
import re

class RulesIndex:
    def __init__(self, pdf_path):
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise RuntimeError("Install pypdf to index the Comprehensive Rules PDF") from exc
        pages = PdfReader(str(pdf_path)).pages
        self.text = "\n".join((p.extract_text() or "") for p in pages)
        self.sections = re.split(r"(?=\n?\d{3}(?:\.\d+[a-z]?)?\.?)", self.text)

    def search(self, query, limit=8):
        terms = set(re.findall(r"[a-z0-9]+", query.lower()))
        scored = []
        for section in self.sections:
            words = set(re.findall(r"[a-z0-9]+", section.lower()))
            score = len(terms & words)
            if score: scored.append((score, section.strip()))
        return [text[:5000] for _, text in sorted(scored, reverse=True)[:limit]]

