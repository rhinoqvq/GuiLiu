"""One merchant, one key: bank notices spell the same merchant with order or store numbers, "PENDING", "/NFC" and
"*REF" codes (Nintendo CD1716147009, Nintendo CD1696872177, ...). The key keeps only the merchant words, so those
spellings share the ShopName row a reused memory answer is promoted to. The Agent keeps the same function
(ABK_agent/merchant_names.py) for its memory lookup; change both together."""
import re


def merchant_key(raw):
    text = str(raw or "").upper().replace("PENDING", " ").replace("/NFC", " ")
    text = re.sub(r"\*\s*[A-Z0-9]*\d[A-Z0-9]*", " ", text)       # *J8R9YUT432
    text = re.sub(r"\b[A-Z]{0,3}\d{6,}\b", " ", text)            # CD1716147009, 6402604054102
    text = re.sub(r"\b([A-Z]{4,})\d{6,}\b", r"\1", text)         # AEON6402604054102 -> AEON
    text = re.sub(r"[^\w]+", " ", text)                          # punctuation; letters, digits, kana and kanji stay
    return " ".join(text.split())
