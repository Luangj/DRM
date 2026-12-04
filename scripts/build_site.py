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


def details() -> dict[str, str]:
    out = {}
    for line in (SRC / "details.txt").read_text(encoding="utf-8-sig").splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip().upper()] = v.strip()
    return out


def build() -> list[str]:
    vals = details()
    missing = set()

    def fill(m):
        key = m.group(1).strip()
        if not vals.get(key):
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
            (OUT / f.name).write_text(PLACEHOLDER.sub(fill, f.read_text(encoding="utf-8")), encoding="utf-8")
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
