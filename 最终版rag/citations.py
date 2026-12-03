"""Citation normalisation for a generated answer.

The prompt asks the model to mark its claims with [1][2]. What comes back is a mix of indices
that exist, indices that do not (the model counting from the whole conversation, or from a
remembered list), indices repeated three times, and claims with no index at all. Only the first
two are mechanically fixable, and only the second is mechanically countable - which is why the
number this module produces is "citation validity", not "faithfulness": it says every marker
points at a real chunk, not that the chunk supports the sentence.

Two operations, both off unless the caller asks for them:

  * drop markers that point at no document
  * renumber the remaining ones by first appearance, so the answer reads [1][2][3] even when
    the model cited [7] first, and append the source list those numbers refer to

Nothing is invented: a dropped marker leaves the sentence exactly as the model wrote it, minus
a pointer to evidence that was never there.

Switch: RAG_CITATION_V2=1
"""

from __future__ import annotations

import re
from typing import Dict, List, Tuple

_MARKER = re.compile(r"\[(\d{1,2})\]")


def parse_markers(answer: str) -> List[int]:
    return [int(match.group(1)) for match in _MARKER.finditer(answer or "")]


def normalize(answer: str, docs: List) -> Tuple[str, Dict[str, object]]:
    """(answer_with_valid_citations_and_source_list, stats)."""
    markers = parse_markers(answer)
    total = len(markers)
    invalid = [n for n in markers if n < 1 or n > len(docs)]

    order: List[int] = []
    for n in markers:
        if 1 <= n <= len(docs) and n not in order:
            order.append(n)
    remap = {old: new for new, old in enumerate(order, start=1)}

    def rewrite(match: re.Match) -> str:
        old = int(match.group(1))
        if old not in remap:
            return ""  # drop a pointer to a chunk that is not in the context
        return f"[{remap[old]}]"

    body = _MARKER.sub(rewrite, answer or "")
    # Removing a marker can leave " 。" or a doubled space behind.
    body = re.sub(r"[ \t]+([，。；、])", r"\1", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()

    lines = []
    for old in order:
        doc = docs[old - 1]
        source = doc.metadata.get("source_file") or doc.metadata.get("file_name") or "未知来源"
        page = doc.metadata.get("page_index")
        page_text = f" 第{page}页" if page not in (None, "", -1) else ""
        lines.append(f"[{remap[old]}] {source}{page_text}")
    if lines:
        body = body + "\n\n引用来源:\n" + "\n".join(lines)

    used = len(order)
    stats = {
        "markers": total,
        "invalid_markers": len(invalid),
        "distinct_sources": used,
        # Validity is over the markers the model wrote: dropped ones count against it, which is
        # the point - the metric measures the model, not the post-processor.
        "citation_validity": (1.0 - len(invalid) / total) if total else 0.0,
        "has_citation": bool(used),
    }
    return body, stats


def cited_documents(answer: str, docs: List) -> List:
    """The documents a normalised answer actually points at."""
    return [docs[n - 1] for n in sorted(set(parse_markers(answer))) if 1 <= n <= len(docs)]
