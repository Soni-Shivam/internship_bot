"""Find the user in shortlist text (HTML tables flattened to lines, PDF text,
spreadsheet rows). Deterministic on purpose: this decides "am I shortlisted?",
so no LLM is involved and every verdict carries evidence."""

import difflib
import re
from dataclasses import dataclass, field

ROLL_RE = re.compile(r"\b\d{2}[A-Za-z]\d{4,5}\b")
WAIT_RE = re.compile(r"wait\s*-?\s*list", re.I)
MAIN_RE = re.compile(r"(main|short)\s*-?\s*list|selected|final\s+list", re.I)


@dataclass
class Hit:
    section: str          # shortlisted | waitlisted | listed
    how: str              # roll+name | roll | name
    line: str
    source: str = ""

    @property
    def confirmed(self) -> bool:
        return "roll" in self.how


@dataclass
class ScanResult:
    hits: list = field(default_factory=list)
    entries: int = 0      # distinct roll numbers seen: proof the list was really read

    @property
    def found(self) -> bool:
        return bool(self.hits)


def _tokens(s: str) -> list:
    return re.sub(r"[^a-z0-9 ]", " ", s.lower()).split()


def name_in_line(name: str, line: str) -> bool:
    """All name tokens present in the line; tolerates single-typo spellings."""
    want = _tokens(name)
    have = _tokens(line)
    if not want or not have:
        return False
    for w in want:
        if not any(h == w or (len(w) > 4 and difflib.SequenceMatcher(None, w, h).ratio() >= 0.88)
                   for h in have):
            return False
    return True


def scan(lines, roll: str, name: str, source: str = "") -> ScanResult:
    res = ScanResult()
    seen_rolls = set()
    section = "listed"
    roll_l = roll.lower()
    roll_pat = re.compile(rf"(?<![0-9a-z]){re.escape(roll_l)}(?![0-9a-z])", re.I)
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        seen_rolls.update(r.upper() for r in ROLL_RE.findall(line))
        # Section headers look like "Wait List" / "Main List" / "Interview Shortlist:".
        # Only treat short lines without a roll number as headers.
        if len(line) < 60 and not ROLL_RE.search(line):
            if WAIT_RE.search(line):
                section = "waitlisted"
                continue
            if MAIN_RE.search(line):
                section = "shortlisted"
                continue
        by_roll = bool(roll_pat.search(line))
        by_name = name_in_line(name, line)
        if by_roll or by_name:
            how = "roll+name" if by_roll and by_name else ("roll" if by_roll else "name")
            res.hits.append(Hit(section, how, line[:200], source))
    res.entries = len(seen_rolls)
    return res
