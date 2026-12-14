import os
import re
import json
import time
import hashlib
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
STATE_FILE = Path("seen_auctions.json")

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GMAIL_USER = os.environ["GMAIL_USER"]
GMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"]

client = genai.Client(api_key=GEMINI_API_KEY)

# Úřední desky Praha 1 - 9
UREDNIDESKY = [
    {"nazev": "Úřední deska Praha 1", "url": "https://www.praha1.cz/urad/uredni-deska/"},
    {"nazev": "Úřední deska Praha 2", "url": "https://edeska.praha2.cz:444/eDeska/index.html"},
    {"nazev": "Úřední deska Praha 3", "url": "https://www.praha3.cz/eDeska/eDeskaAktualni.jsp"},
    {"nazev": "Úřední deska Praha 4", "url": "https://cztedeskaext.praha4.cz/eDeska/"},
    {"nazev": "Úřední deska Praha 5", "url": "https://www.praha5.cz/uredni-deska/"},
    {"nazev": "Úřední deska Praha 6", "url": "https://www.praha6.cz/uredni-deska/uredni-deska-rozcestnik.html"},
    {"nazev": "Úřední deska Praha 7", "url": "https://www.praha7.cz/"},
    {"nazev": "Úřední deska Praha 8", "url": "https://www.praha8.cz/deska"},
    {"nazev": "Úřední deska Praha 9", "url": "https://www.praha9.cz/urad-a-samosprava/uredni-deska"},
]


# --- DATOVÉ MODELY PRO LLM EXTRAKCI ---
class AuctionItem(BaseModel):
    mestska_cast: str = Field(description="Např. Praha 1, Praha 3, Praha 6, Magistrát hl. m. Prahy")
    adresa_nebo_nazev: str = Field(description="Adresa bytu nebo přesný název oznámení na úřední desce")
    dispozice_a_plocha: str | None = Field(description="Např. 2+kk, 55 m² (pokud je uvedeno)")
    vyvolavaci_najemne: str | None = Field(description="Např. 11 800 Kč/měsíc (pokud je uvedeno)")
    uzaverka_prihlasek: str | None = Field(description="Datum a čas uzávěrky přihlášek nebo termín aukce/výběrového řízení")
    shrnuti_podminek: str = Field(description="Stručné shrnutí toho, o co jde, a klíčové podmínky v jedné větě")


class PageAnalysis(BaseModel):
    nalezeny_aktualni_pronajem_bytu_praha: bool = Field(
        description=(
            "True POUZE tehdy, pokud stránka obsahuje alespoň jednu NADCHÁZEJÍCÍ, stále otevřenou "
            "aukci, výběrové řízení nebo záměr na PRONÁJEM OBECNÍHO/MĚSTSKÉHO BYTU v Praze, "
            "u kterého ještě neuplynula lhůta pro podání přihlášek ani termín aukce."
        )
    )
    polozky: list[AuctionItem] = Field(
        default_factory=list,
        description="Seznam všech nalezených aktuálních/budoucích nabídek pronájmu bytů v Praze na této stránce."
    )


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


def make_fingerprint(source_url: str, item: AuctionItem) -> str:
    raw = f"{source_url}|{item.mestska_cast}|{item.adresa_nebo_nazev}".lower().strip()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# --- STAHOVÁNÍ STRÁNEK PŘES PLAYWRIGHT ---
def collect_pages_to_analyze(seen: set[str]) -> list[dict]:
    pages_data = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="cs-CZ",
            ignore_https_errors=True,  # Nutné kvůli nestandardnímu portu na edeska.praha2.cz:444
        )
        page = context.new_page()

        # 1. PORTÁL: Městský majetek (jednotlivé karty aukcí)
        try:
            print("Načítám Městský majetek...")
            page.goto("https://mestskymajetek.cz/vsechna-mesta", wait_until="networkidle", timeout=40000)
            page.wait_for_timeout(2000)
            hrefs = page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")
            paths = {h for h in hrefs if h and re.match(r"^/[a-z0-9-]+/\d+$", h)}

            for path in sorted(paths):
                auction_id = f"mm_{path.split('/')[-1]}"
                if auction_id in seen:
                    continue
                full_url = f"https://mestskymajetek.cz{path}"
                print(f"  Stahuji novou kartu: {full_url}")
                page.goto(full_url, wait_until="networkidle", timeout=30000)
                page.wait_for_timeout(1200)
                text = page.inner_text("main") or page.inner_text("body")
                pages_data.append({
                    "zdroj": "Městský majetek",
                    "url": full_url,
                    "direct_id": auction_id,
                    "text": text[:12000],
                })
        except Exception as e:
            print(f"Chyba u Městského majetku: {e}")

        # 2. PORTÁL: Internetové dražby (GAVLAS)
        try:
            url_id = "https://www.internetove-drazby.cz/"
            print(f"Načítám {url_id}...")
            page.goto(url_id, wait_until="domcontentloaded", timeout=40000)
            page.wait_for_timeout(2500)
            text = page.inner_text("body")
            pages_data.append({
                "zdroj": "Internetové dražby (GAVLAS)",
                "url": url_id,
                "direct_id": None,
                "text": text[:25000],
            })
        except Exception as e:
            print(f"Chyba u Internetových dražeb: {e}")

        # 3. PORTÁL: Portál aukcí
        try:
            url_pa = "https://www.portalaukci.cz/"
            print(f"Načítám {url_pa}...")
            page.goto(url_pa, wait_until="domcontentloaded", timeout=40000)
            page.wait_for_timeout(2500)
            text = page.inner_text("body")
            pages_data.append({
                "zdroj": "Portál aukcí",
                "url": url_pa,
                "direct_id": None,
                "text": text[:25000],
            })
        except Exception as e:
            print(f"Chyba u Portálu aukcí: {e}")

        # 4. ÚŘEDNÍ DESKY PRAHA 1 - 9
        for deska in UREDNIDESKY:
            try:
                print(f"Načítám {deska['nazev']} ({deska['url']})...")
                page.goto(deska["url"], wait_until="domcontentloaded", timeout=40000)
                page.wait_for_timeout(3000)
                text = page.inner_text("body")
                pages_data.append({
                    "zdroj": deska["nazev"],
                    "url": deska["url"],
                    "direct_id": None,
                    "text": text[:30000],
                })
            except Exception as e:
                print(f"Chyba u {deska['nazev']}: {e}")

        browser.close()
    return pages_data


# --- ANALÝZA POMOCÍ GEMINI ---
def analyze_page_with_gemini(source_name: str, text: str) -> PageAnalysis:
    dnes = datetime.now(ZoneInfo("Europe/Prague")).strftime("%d. %m. %Y %H:%M")

    prompt = (
        f"Dnešní přesné datum a čas je: {dnes}.\n"
        f"Zdroj dat: {source_name}.\n\n"
        "Prozkoumej text stránky (může jít o aukční portál nebo výpis z úřední desky městské části) "
        "a najdi VŠECHNY aktuálně otevřené nebo nadcházející aukce, výběrová řízení či záměry na "
        "PRONÁJEM OBECNÍHO / MĚSTSKÉHO BYTU v Praze.\n\n"
        "Přísně IGNORUJ (nezařazuj do výsledků):\n"
        "1. Aukce a řízení, u kterých už vypršel termín pro podání přihlášek nebo už proběhly (datum je starší než dnešní datum).\n"
        "2. Ukončené, uzavřené nebo zrušené aukce.\n"
        "3. Prodeje bytů/nemovitostí, pronájmy nebytových prostor, kanceláří, sklepů, garáží, parkovacích stání a pozemků.\n"
        "4. Exekuční dražby soukromých nemovitostí (soudní exekutoři).\n"
        "5. Nemovitosti mimo Prahu.\n\n"
        "Pokud na stránce žádná taková aktuální nabídka pronájmu obecního bytu v Praze není, nastav "
        "nalezeny_aktualni_pronajem_bytu_praha = False a vrať prázdný seznam polozky.\n\n"
        f"TEXT STRÁNKY:\n{text}"
    )

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=PageAnalysis,
            temperature=0.0,
        ),
    )
    return PageAnalysis.model_validate_json(response.text)


# --- ODESLÁNÍ E-MAILU PŘES GMAIL ---
def send_gmail_notification(source_name: str, source_url: str, item: AuctionItem) -> None:
    subject = f"🏠 Nová nabídka bytu ({item.mestska_cast}): {item.adresa_nebo_nazev[:60]}"

    html_body = f"""
    <html>
      <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #222;">
        <h2>Nová nadcházející aukce / záměr pronájmu bytu ({item.mestska_cast})</h2>
        <p style="color: #555; font-size: 14px;">Zdroj: <strong>{source_name}</strong></p>
        <table style="border-collapse: collapse; width: 100%; max-width: 650px;">
          <tr><td style="padding: 6px; font-weight: bold; width: 180px;">📍 Byt / Oznámení:</td><td style="padding: 6px;">{item.adresa_nebo_nazev}</td></tr>
          <tr><td style="padding: 6px; font-weight: bold;">📐 Dispozice:</td><td style="padding: 6px;">{item.dispozice_a_plocha or 'viz detail na webu'}</td></tr>
          <tr><td style="padding: 6px; font-weight: bold;">💰 Vyvolávací nájem:</td><td style="padding: 6px;">{item.vyvolavaci_najemne or 'viz detail na webu'}</td></tr>
          <tr><td style="padding: 6px; font-weight: bold;">⏰ Uzávěrka přihlášek:</td><td style="padding: 6px;">{item.uzaverka_prihlasek or 'viz detail na webu'}</td></tr>
          <tr><td style="padding: 6px; font-weight: bold;">ℹ️ Shrnutí:</td><td style="padding: 6px;">{item.shrnuti_podminek}</td></tr>
        </table>
        <p style="margin-top: 20px;">
          <a href="{source_url}" style="background-color: #1a73e8; color: white; padding: 10px 16px; text-decoration: none; border-radius: 5px;">
            Otevřít zdrojovou stránku ({source_name})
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
    pages = collect_pages_to_analyze(seen)

    for page_info in pages:
        try:
            print(f"Analyzuji pomocí AI: {page_info['zdroj']}...")
            analysis = analyze_page_with_gemini(page_info["zdroj"], page_info["text"])

            if analysis.nalezeny_aktualni_pronajem_bytu_praha and analysis.polozky:
                for item in analysis.polozky:
                    fp = make_fingerprint(page_info["url"], item)
                    if fp in seen:
                        print(f"  ⏭️ Již dříve odesláno: {item.adresa_nebo_nazev}")
                        continue

                    print(f"  ✅ NOVÁ SHODA ({item.mestska_cast}): {item.adresa_nebo_nazev}")
                    send_gmail_notification(page_info["zdroj"], page_info["url"], item)
                    seen.add(fp)
            else:
                print(f"  Žádné nové nadcházející byty ({page_info['zdroj']}).")

            # Pokud šlo o jednotlivou kartu z Městského majetku, uložíme ji jako prověřenou
            if page_info["direct_id"]:
                seen.add(page_info["direct_id"])

            save_seen(seen)
            time.sleep(2)  # Krátká pauza kvůli limitům free tieru Gemini API

        except Exception as e:
            print(f"❌ Chyba při zpracování {page_info['zdroj']}: {e}")


if __name__ == "__main__":
    main()
