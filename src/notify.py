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
            if p.suffix == ".xlsx":
                msg.add_attachment(p.read_bytes(), maintype="application",
                                   subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename=p.name)
            else:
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


if __name__ == "__main__":
    message = " ".join(sys.argv[1:]) or "Cyber Digest: no message"
    send_email("ALERT: Cyber Digest workflow failed", message)
