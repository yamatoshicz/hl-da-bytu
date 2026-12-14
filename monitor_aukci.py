import os
import re
import json
import time
import smtplib
from datetime import datetime
from zoneinfo import ZoneInfo
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from pathlib import Path
from pydantic import BaseModel, Field
from playwright.sync_api import sync_playwright
from google import genai
from google.genai import types

# --- KONFIGURACE ---
BASE_URL = "https://mestskymajetek.cz"
LIST_URL = f"{BASE_URL}/vsechna-mesta"
STATE_FILE = Path("seen_auctions.json")

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GMAIL_USER = os.environ["GMAIL_USER"]
GMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"]

client = genai.Client(api_key=GEMINI_API_KEY)


# --- DATOVÝ MODEL PRO LLM EXTRAKCI ---
class AuctionAnalysis(BaseModel):
    je_aktualni_pronajem_bytu_praha: bool = Field(
        description=(
            "True POUZE tehdy, pokud: 1) jde o pronájem bytu v Praze, "
            "2) aukce není ukončená/proběhlá, a 3) termín pro podání přihlášek nebo konání aukce "
            "je v budoucnosti (po dnešním datu). Pokud je uzávěrka přihlášek v minulosti, vrať False."
        )
    )
    mestska_cast: str | None = Field(description="Např. Praha 2, Praha 5, Magistrát hl. m. Prahy")
    adresa: str | None = Field(description="Ulice a číslo popisné/orientační")
    dispozice_a_plocha: str | None = Field(description="Např. 2+kk, 55 m²")
    vyvolavaci_najemne: str | None = Field(description="Např. 11 800 Kč/měsíc + poplatky")
    uzaverka_prihlasek: str | None = Field(description="Datum a čas uzávěrky přihlášek a termín aukce")
    shrnuti_podminek: str | None = Field(description="Klíčové podmínky (kauce, bezdlužnost, prohlídky) v jedné větě")


# --- SPRÁVA STAVU (DEDUPLIKACE) ---
def load_seen() -> set[str]:
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    return set()


def save_seen(seen_ids: set[str]) -> None:
    STATE_FILE.write_text(
        json.dumps(sorted(seen_ids), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# --- SCRAPING PŘES PLAYWRIGHT ---
def fetch_auction_links_and_texts() -> list[dict]:
    seen = load_seen()
    results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(locale="cs-CZ")
        page = context.new_page()

        print(f"Načítám {LIST_URL}...")
        page.goto(LIST_URL, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(2000)

        hrefs = page.eval_on_selector_all(
            "a[href]",
            "els => els.map(e => e.getAttribute('href'))"
        )

        auction_paths = set()
        for href in hrefs:
            if not href:
                continue
            if re.match(r"^/[a-z0-9-]+/\d+$", href):
                auction_paths.add(href)

        print(f"Nalezeno {len(auction_paths)} odkazů na aukce.")

        for path in sorted(auction_paths):
            auction_id = path.split("/")[-1]
            if auction_id in seen:
                continue

            full_url = f"{BASE_URL}{path}"
            print(f"Stahuji novou aukci: {full_url}")
            try:
                detail_page = context.new_page()
                detail_page.goto(full_url, wait_until="networkidle", timeout=30000)
                detail_page.wait_for_timeout(1500)
                body_text = detail_page.inner_text("main") or detail_page.inner_text("body")
                detail_page.close()

                results.append({
                    "id": auction_id,
                    "url": full_url,
                    "text": body_text[:12000],
                })
            except Exception as e:
                print(f"Chyba při stahování {full_url}: {e}")

        browser.close()
    return results


# --- ANALÝZA POMOCÍ GEMINI ---
def analyze_with_gemini(text: str) -> AuctionAnalysis:
    dnes = datetime.now(ZoneInfo("Europe/Prague")).strftime("%d. %m. %Y %H:%M")

    prompt = (
        f"Dnešní přesné datum a čas je: {dnes}.\n\n"
        "Analyzuj následující text z aukčního portálu Městský majetek. "
        "Rozhodni, zda jde o NADCHÁZEJÍCÍ, stále otevřenou aukci na PRONÁJEM BYTU v Praze.\n"
        "Přísná pravidla pro zamítnutí (vrať je_aktualni_pronajem_bytu_praha = False):\n"
        "1. Termín uzávěrky přihlášek nebo konání aukce už uplynul (je starší než dnešní datum).\n"
        "2. U aukce je uvedeno, že je ukončená, uzavřená, proběhla nebo zrušená.\n"
        "3. Nejde o pronájem bytu (např. prodej nemovitosti, nebytový prostor, garáž, pozemek).\n"
        "4. Nemovitost není v Praze.\n\n"
        f"TEXT STRÁNKY:\n{text}"
    )

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=AuctionAnalysis,
            temperature=0.0,
        ),
    )
    return AuctionAnalysis.model_validate_json(response.text)


# --- ODESLÁNÍ E-MAILU PŘES GMAIL ---
def send_gmail_notification(item: dict, data: AuctionAnalysis) -> None:
    subject = f"🏠 Nová aukce bytu: {data.mestska_cast or 'Praha'} – {data.dispozice_a_plocha or 'byt'}"

    html_body = f"""
    <html>
      <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #222;">
        <h2>Nová nadcházející aukce městského bytu ({data.mestska_cast or 'Praha'})</h2>
        <table style="border-collapse: collapse; width: 100%; max-width: 600px;">
          <tr><td style="padding: 6px; font-weight: bold;">📍 Adresa:</td><td style="padding: 6px;">{data.adresa or 'neuvedeno'}</td></tr>
          <tr><td style="padding: 6px; font-weight: bold;">📐 Dispozice:</td><td style="padding: 6px;">{data.dispozice_a_plocha or 'neuvedeno'}</td></tr>
          <tr><td style="padding: 6px; font-weight: bold;">💰 Vyvolávací nájem:</td><td style="padding: 6px;">{data.vyvolavaci_najemne or 'neuvedeno'}</td></tr>
          <tr><td style="padding: 6px; font-weight: bold;">⏰ Uzávěrka přihlášek:</td><td style="padding: 6px;">{data.uzaverka_prihlasek or 'viz odkaz'}</td></tr>
          <tr><td style="padding: 6px; font-weight: bold;">ℹ️ Podmínky:</td><td style="padding: 6px;">{data.shrnuti_podminek or '-'}</td></tr>
        </table>
        <p style="margin-top: 20px;">
          <a href="{item['url']}" style="background-color: #1a73e8; color: white; padding: 10px 16px; text-decoration: none; border-radius: 5px;">
            Otevřít detail aukce
          </a>
        </p>
      </body>
    </html>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = GMAIL_USER
    msg["To"] = GMAIL_USER
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        server.send_message(msg)


# --- HLAVNÍ BĚH ---
def main():
    seen = load_seen()
    new_items = fetch_auction_links_and_texts()

    if not new_items:
        print("Žádné nové aukce k prověření.")
        return

    for item in new_items:
        try:
            analysis = analyze_with_gemini(item["text"])
            if analysis.je_aktualni_pronajem_bytu_praha:
                print(f"✅ Shoda (nadcházející byt v Praze)! Odesílám e-mail: {item['url']}")
                send_gmail_notification(item, analysis)
            else:
                print(f"⏭️ Přeskakuji (ukončená aukce nebo jiný typ): {item['url']}")

            seen.add(item["id"])
            save_seen(seen)
            time.sleep(1)

        except Exception as e:
            print(f"❌ Chyba při zpracování {item['url']}: {e}")


if __name__ == "__main__":
    main()
