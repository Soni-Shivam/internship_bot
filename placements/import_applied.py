#!/usr/bin/env python3
"""Turn the saved "applications" page of the placement portal
(campus.placements.iitb.ac.in/applicant/application, Save Page As...) into
state/applied.json, the list of jobs you signed. The bot uses it to flag posts
about companies you applied to and to calendar their tests.

    python import_applied.py ~/Downloads/jpbs_sign.html
"""
import json
import sys

from bs4 import BeautifulSoup

import config


def main(path: str) -> None:
    soup = BeautifulSoup(open(path, encoding="utf-8").read(), "html.parser")
    jobs = []
    for tr in soup.find_all("tr"):
        c = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(c) >= 5 and c[0]:
            jobs.append({"company": c[0], "code": c[1], "title": c[2], "signed": c[3], "pipeline": c[4]})
    if not jobs:
        sys.exit("No job rows found; save the page after the table has loaded.")
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    (config.STATE_DIR / "applied.json").write_text(json.dumps(jobs, indent=1, ensure_ascii=False))
    print(f"Saved {len(jobs)} applications from {len({j['company'] for j in jobs})} companies.")


if __name__ == "__main__":
    main(sys.argv[1])
