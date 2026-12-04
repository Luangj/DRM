"""Builds the public site (site/ -> _site/) with the values from site/details.txt.

    python scripts/build_site.py          # exit 0 either way; prints READY or what is missing
    python scripts/build_site.py --strict # exit 1 unless every detail is filled in

Writes ready=true/false to $GITHUB_OUTPUT when run in GitHub Actions.
"""
import html
import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC, OUT = ROOT / "site", ROOT / "_site"
PLACEHOLDER = re.compile(r"\[\[([A-Z ]+?)(?:,[^\]]*)?\]\]")
LEGAL_PAGES = {"terms.html", "privacy.html", "dpa.html"}
OPTIONAL = {"FORM KEY"}  # may be left blank; the page has a fallback


def for_mode(text: str, early: bool) -> str:
    """Keep <!-- early -->...<!-- /early --> blocks only in early-access mode, <!-- full -->...<!-- /full --> only
    once the business details are in."""
    drop, keep = ("full", "early") if early else ("early", "full")
    text = re.sub(rf"<!-- {drop} -->.*?<!-- /{drop} -->", "", text, flags=re.S)
    return re.sub(rf"<!-- /?{keep} -->", "", text)


def details() -> dict[str, str]:
    out = {}
    for line in (SRC / "details.txt").read_text(encoding="utf-8-sig").splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip().upper()] = v.strip()
    return out


def build() -> list[str]:
    vals = details()
    early = vals.get("MODE", "").lower().replace("-", " ") == "early access"
    missing = set()

    def fill(m):
        key = m.group(1).strip()
        if not vals.get(key):
            if key in OPTIONAL:
                return ""
            missing.add(key)
            return m.group(0)
        return html.escape(vals[key])

    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir()
    for f in SRC.iterdir():
        if f.name.startswith("_"):  # drafts and option sheets are never published
            continue
        if f.suffix == ".html":
            if early and f.name in LEGAL_PAGES:  # not published until the business details are filled in
                continue
            text = for_mode(f.read_text(encoding="utf-8"), early)
            (OUT / f.name).write_text(PLACEHOLDER.sub(fill, text), encoding="utf-8")
        elif f.suffix in (".css", ".js", ".svg", ".mp4", ".webm", ".jpg", ".png"):
            shutil.copy(f, OUT / f.name)
    email = vals.get("CONTACT EMAIL", "")
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        missing.add("CONTACT EMAIL (not a valid email address)")
    return sorted(missing)


if __name__ == "__main__":
    missing = build()
    if gh := os.environ.get("GITHUB_OUTPUT"):
        with open(gh, "a") as f:
            f.write(f"ready={'false' if missing else 'true'}\n")
    if missing:
        print("NOT READY - fill these in site/details.txt: " + ", ".join(missing))
        sys.exit(1 if "--strict" in sys.argv else 0)
    print(f"READY - site built in {OUT}")
