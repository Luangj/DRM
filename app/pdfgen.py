"""Generate the PDFs that get attached to a dispute (one PDF per Stripe file slot)."""
from __future__ import annotations

import io
import os
import secrets
import time
from xml.sax.saxutils import escape as esc  # data is text, never ReportLab markup

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .engine import Packet, d_time

styles = getSampleStyleSheet()


def _doc(buf, title: str):
    # invariant=1: same content -> byte-identical PDF, so unchanged files are never rewritten
    return SimpleDocTemplate(buf, pagesize=A4, title=title, invariant=1,
                             leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm)


def write_atomic(path: str, data: bytes) -> None:
    """Never let a reader (a download, a Stripe upload) see a half-written file.
    Skips the write when the file already has these exact bytes."""
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return
    except FileNotFoundError:
        pass
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    for attempt in range(20):
        try:
            os.replace(tmp, path)  # atomic on Linux; Windows refuses while a reader has the file open
            return
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
    os.remove(tmp)
    raise PermissionError(f"Could not replace {path}: file stays in use.")


def _table(rows, widths, header=True):
    t = Table(rows, colWidths=widths, repeatRows=1 if header else 0)
    st = [("FONTSIZE", (0, 0), (-1, -1), 8.5), ("VALIGN", (0, 0), (-1, -1), "TOP"),
          ("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey)]
    if header:
        st += [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EEF1F6")),
               ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold")]
    t.setStyle(TableStyle(st))
    return t


def service_record(p: Packet, merchant: str, path: str) -> str:
    buf = io.BytesIO()
    doc = _doc(buf, "Account and service record")
    S = [Paragraph("Account and service record", styles["Title"]),
         Paragraph(f"Dispute {esc(p.dispute_id)} · reason: {esc(p.reason)} · prepared for {esc(merchant)}. "
                   "All times UTC. Built from the merchant's own system logs and Stripe's records.",
                   styles["Normal"]), Spacer(1, 8 * mm),
         Paragraph("Timeline", styles["Heading2"])]
    rows = [["Time (UTC)", "Event", "Source"]]
    for e in p.timeline:
        tag = " — DISPUTED" if e.disputed else (" — not disputed" if e.not_disputed else "")
        rows.append([d_time(e.at), Paragraph(esc(e.text) + tag, styles["BodyText"]),
                     "Stripe" if e.source == "stripe" else "Merchant logs"])
    S.append(_table(rows, [34 * mm, 105 * mm, 30 * mm]))
    S += [Spacer(1, 8 * mm), Paragraph("All payments from this customer", styles["Heading2"])]
    rows = [["Date (UTC)", "Amount", "For", "Card", "Status"]]
    rows += [[r["date"], r["amount"], Paragraph(esc(r["for"]), styles["BodyText"]), r["card"], r["status"]]
             for r in p.payments]
    S.append(_table(rows, [32 * mm, 22 * mm, 50 * mm, 40 * mm, 25 * mm]))
    doc.build(S)
    write_atomic(path, buf.getvalue())
    return path


def policy_pdf(title: str, text: str, version: str, path: str) -> str:
    buf = io.BytesIO()
    doc = _doc(buf, title)
    doc.build([Paragraph(esc(title), styles["Title"]),
               Paragraph(f"Terms of Service, version in force from {esc(version)}.", styles["Normal"]),
               Spacer(1, 6 * mm), Paragraph(esc(text), styles["BodyText"])])
    write_atomic(path, buf.getvalue())
    return path


def build_files(p: Packet, merchant: str, version: str, out_dir: str) -> dict[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    files = {"service_documentation": service_record(p, merchant, os.path.join(out_dir, f"{p.dispute_id}_service_record.pdf"))}
    if "cancellation_policy" in p.policy_texts:
        files["cancellation_policy"] = policy_pdf("Cancellation policy", p.policy_texts["cancellation_policy"], version,
                                                  os.path.join(out_dir, f"{p.dispute_id}_cancellation_policy.pdf"))
    if "refund_policy" in p.policy_texts:
        files["refund_policy"] = policy_pdf("Refund policy", p.policy_texts["refund_policy"], version,
                                            os.path.join(out_dir, f"{p.dispute_id}_refund_policy.pdf"))
    p.files = files
    return files
