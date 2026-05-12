import imaplib
import email
from email.header import decode_header
from email.utils import parseaddr

from bs4 import BeautifulSoup
import re
from dateutil import parser as dateparser
from urllib.parse import quote_plus

import firebase_admin
from firebase_admin import credentials, firestore

# --- Firebase Admin + Firestore ---
cred = credentials.Certificate("serviceAccountKey.json")
firebase_admin.initialize_app(cred)
db = firestore.client()

# --- IMAP (Gmail / Workspace) ---
IMAP_HOST = "imap.gmail.com"
IMAP_USER = "STASpraydaynotification@junyi-lu.com"
IMAP_PASS = "cgot rkml bzii axzw"   # app password


def decode_str(value):
    if not value:
        return ""
    decoded, charset = decode_header(value)[0]
    if isinstance(decoded, bytes):
        return decoded.decode(charset or "utf-8", errors="ignore")
    return decoded


def extract_html_and_text(msg):
    raw_html = ""
    raw_text = ""

    if msg.is_multipart():
        # prefer HTML, fall back to text/plain
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/html":
                charset = part.get_content_charset() or "utf-8"
                raw_html = part.get_payload(decode=True).decode(charset, errors="ignore")
                raw_text = BeautifulSoup(raw_html, "html.parser").get_text(" ", strip=True)
                break
            elif ctype == "text/plain" and not raw_text:
                charset = part.get_content_charset() or "utf-8"
                raw_text = part.get_payload(decode=True).decode(charset, errors="ignore")
    else:
        charset = msg.get_content_charset() or "utf-8"
        payload = msg.get_payload(decode=True)
        if msg.get_content_type() == "text/html":
            raw_html = payload.decode(charset, errors="ignore")
            raw_text = BeautifulSoup(raw_html, "html.parser").get_text(" ", strip=True)
        else:
            raw_text = payload.decode(charset, errors="ignore")

    if not raw_text and raw_html:
        raw_text = BeautifulSoup(raw_html, "html.parser").get_text(" ", strip=True)

    return raw_html, raw_text


def parse_fields(subject, raw_html, raw_text, raw_date, from_header, to_):
    source = raw_html or raw_text

    ai_re = re.search(r"Active Ingredients?:\s*([^<\n\r]+)", source, re.IGNORECASE)
    product_re = re.search(r"Product Name:\s*([^<\n\r]+)", source, re.IGNORECASE)
    method_re = re.search(r"Application Method:\s*([^<\n\r]+)", source, re.IGNORECASE)
    addr_re = re.search(r"near\s+([0-9]+\s+[A-Za-z0-9\.\- ]+?)(?:\.\s|\,|$)", source, re.IGNORECASE)
    date_re = re.search(r"(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM)?)", source, re.IGNORECASE)
    map_re = re.search(r'https?://spraydays\.cdpr\.ca\.gov/Map/GetMap\?[^\"]+', source)

    active_ingredient = ai_re.group(1).strip() if ai_re else ""
    product_name = product_re.group(1).strip() if product_re else ""
    application_method = method_re.group(1).strip() if method_re else ""
    address = addr_re.group(1).strip() if addr_re else ""

    intended_start = ""
    date_str = None
    if date_re:
        date_str = date_re.group(1)
    else:
        m = re.search(r"-\s*(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM)?)", subject)
        if m:
            date_str = m.group(1)
    if date_str:
        try:
            dt = dateparser.parse(date_str)
            intended_start = dt.isoformat()
        except Exception:
            intended_start = date_str

    map_url = map_re.group(0) if map_re else ""
    if not map_url and address:
        q = quote_plus(address)
        map_url = f"https://spraydays.cdpr.ca.gov/Map/GetMap?address={q}&lang=en-US"

    doc = {
        "active_ingredient": active_ingredient,
        "address": address,
        "application_method": application_method,
        "from": from_header,
        "intended_start": intended_start,
        "map_url": map_url,
        "product_name": product_name,
        "raw_date": raw_date,
        "raw_html": raw_html,
        "raw_text": raw_text,
        "subject": subject,
        "to": to_,
        # Timestamp for this stored record. Firestore sets it on the server.
        "last_update_timestamp": firestore.SERVER_TIMESTAMP,
    }
    return doc


def update_global_last_update():
    """
    Keeps one metadata doc you can read from the website for the
    top-right 'last updated' display.
    """
    db.collection("metadata").document("spray_status").set(
        {
            "last_update_timestamp": firestore.SERVER_TIMESTAMP,
            "source": "email_ingest",
        },
        merge=True,
    )


def main():
    mail = imaplib.IMAP4_SSL(IMAP_HOST)
    mail.login(IMAP_USER, IMAP_PASS)
    mail.select("INBOX")

    status, data = mail.search(None, "UNSEEN")
    print("IMAP search status:", status, "data:", data)
    if status != "OK":
        mail.logout()
        return

    processed_count = 0

    for num in data[0].split():
        print("Processing message UID:", num)
        status, msg_data = mail.fetch(num, "(RFC822)")
        if status != "OK":
            print("Fetch failed for", num, "status:", status)
            continue

        msg = email.message_from_bytes(msg_data[0][1])

        subject = decode_str(msg.get("Subject"))
        from_header = decode_str(msg.get("From"))
        name, from_addr = parseaddr(from_header)
        from_addr_lower = from_addr.lower()

        print("Got email from:", from_addr_lower, "subject:", subject)

        # FILTER: only exact address donotreply-spraydays@cdpr.ca.gov
        if from_addr_lower != "donotreply-spraydays@cdpr.ca.gov":
            print("Skipping (sender does not match).")
            mail.store(num, "+FLAGS", "\\Seen")
            continue

        to_ = decode_str(msg.get("To"))
        date_ = decode_str(msg.get("Date"))

        raw_html, raw_text = extract_html_and_text(msg)
        doc = parse_fields(subject, raw_html, raw_text, date_, from_header, to_)

        print("Writing to Firestore...")
        db.collection("emails").add(doc)
        processed_count += 1
        print("Write done.")

        mail.store(num, "+FLAGS", "\\Seen")

    if processed_count > 0:
        update_global_last_update()
        print(f"Updated metadata timestamp after {processed_count} new email(s).")
    else:
        print("No new matching emails processed; metadata timestamp not changed.")

    mail.logout()


if __name__ == "__main__":
    main()
