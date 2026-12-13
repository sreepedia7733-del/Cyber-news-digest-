"""Gmail notifications. CLI: python -m src.notify 'message'."""
import os
import smtplib
import sys
from email.message import EmailMessage
from pathlib import Path

def send_email(subject: str, text: str, attachments: list | None = None) -> bool:
    """Send Gmail SMTP alert. Missing configuration is non-fatal for local development."""
    username = os.environ.get("MAIL_USERNAME")
    password = os.environ.get("MAIL_PASSWORD")
    recipient = os.environ.get("MAIL_TO") or username
    if not username or not password or not recipient:
        print("[notify] Gmail not configured; set MAIL_USERNAME, MAIL_PASSWORD and optionally MAIL_TO")
        return False
    msg = EmailMessage()
    msg["From"] = f"Cyber Digest <{username}>"
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(text[:20000])
    for path in attachments or []:
        p = Path(path)
        if p.exists() and p.stat().st_size < 20_000_000:
            msg.add_attachment(p.read_bytes(), maintype="text", subtype="plain", filename=p.name)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(username, password)
            smtp.send_message(msg)
        print("[notify] Gmail email sent")
        return True
    except Exception as ex:
        # Notification failure must never mask the original pipeline result.
        print("[notify] Gmail failed:", ex)
        return False


def send(text: str, subject: str = "Cyber Digest daily report") -> None:
    send_email(subject, text)


def send_news_today(day: str, followups: list, candidates: list, dry_run: bool = False) -> bool:
    """Email the news gathered for the day, right after the collection stage (before any review)."""
    def block(i: int, s: dict) -> str:
        lines = [f"{i}. {s['title']}",
                 f"   Source: {s.get('source', '')}   Published: {s.get('published_label', '')}"]
        meta = [x for x in (s.get("category"), s.get("source_status")) if x]
        if meta:
            lines.append("   " + " | ".join(meta))
        if s.get("cves"):
            lines.append("   CVEs: " + ", ".join(s["cves"][:8]) + ("  (CISA KEV)" if s.get("kev") else ""))
        if s.get("incident_date") or s.get("updated"):
            lines.append(f"   Incident: {s.get('incident_date') or 'n/a'}   Updated: {s.get('updated') or 'n/a'}")
        lines.append("   " + s["url"])
        return "\n".join(lines)

    parts = [f"Cyber news gathered for {day}: {len(candidates)} new, {len(followups)} follow-up(s).",
             "These are collected candidates; the review and fact-check stages have not run yet."]
    if followups:
        parts.append("\nFOLLOW-UPS TO EARLIER STORIES")
        parts += [block(i, f) + f"\n   Update: {f.get('update_summary', '')}" for i, f in enumerate(followups, 1)]
    parts.append("\nNEWS TODAY")
    parts += [block(i, c) for i, c in enumerate(candidates, 1)] or ["(nothing was gathered)"]
    subject = f"News today - Cyber Digest {day}" + (" (dry run)" if dry_run else "")
    return send_email(subject, "\n".join(parts))


if __name__ == "__main__":
    message = " ".join(sys.argv[1:]) or "Cyber Digest: no message"
    send_email("ALERT: Cyber Digest workflow failed", message)
