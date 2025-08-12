
import os
import re
import csv
import subprocess
from typing import List, Optional, Set
from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel

API_KEY = os.environ.get("BIC_MENTIONS_API_KEY")

class Query(BaseModel):
    client: str
    aliases: Optional[List[str]] = []  # optional; we'll merge with auto-generated

app = FastAPI(
    title="BIC Client Mentions API",
    version="1.1.0",
    description="Wrapper over the mentions crawler for bicmagazine.com with auto alias generation"
)

CORP_SUFFIXES = [
    "inc", "inc.", "llc", "l.l.c.", "co", "co.", "company",
    "ltd", "ltd.", "limited", "corp", "corp.", "corporation", "plc", "s.a.", "s.a", "sa"
]

def normalize(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())

def without_corp_suffixes(name: str) -> str:
    parts = normalize(name).split()
    if parts and parts[-1].lower().strip(",.") in CORP_SUFFIXES:
        return normalize(" ".join(parts[:-1]))
    return normalize(name)

def and_ampersand_variants(name: str) -> Set[str]:
    variants = set()
    s = normalize(name)
    variants.add(s)
    variants.add(s.replace("&", "and"))
    variants.add(re.sub(r"\band\b", "&", s, flags=re.I))
    # also swap "and" with "&" when surrounded by spaces
    variants.add(re.sub(r"\s&\s", " and ", s))
    return {normalize(v) for v in variants}

def hyphen_space_variants(name: str) -> Set[str]:
    s = normalize(name)
    variants = {s, s.replace("-", " "), s.replace(" ", "-")}
    return {normalize(v) for v in variants}

def strip_parens_commas(name: str) -> str:
    return normalize(re.sub(r"[(),]", " ", name))

def acronym_of(name: str) -> Optional[str]:
    words = [w for w in re.split(r"[\s\-_/]+", normalize(name)) if w and w[0].isalnum()]
    if len(words) >= 2:
        ac = "".join(w[0] for w in words if w[0].isalnum())
        ac = re.sub(r"[^A-Za-z0-9]", "", ac).upper()
        if 2 <= len(ac) <= 6:
            return ac
    return None

def dotted_acronym(ac: str) -> str:
    return ".".join(list(ac)) + "."

def auto_generate_aliases(client: str) -> List[str]:
    base = normalize(client)
    pool: Set[str] = set([base])

    # Remove corporate suffixes
    base_nosfx = without_corp_suffixes(base)
    pool.add(base_nosfx)

    # Parens/commas stripped
    base_clean = strip_parens_commas(base_nosfx)
    pool.add(base_clean)

    # And/& variants
    for v in list(pool):
        pool.update(and_ampersand_variants(v))

    # Hyphen/space variants
    for v in list(pool):
        pool.update(hyphen_space_variants(v))

    # Acronym variants
    ac = acronym_of(base_clean)
    if ac:
        pool.add(ac)               # HASC
        pool.add(dotted_acronym(ac))  # H.A.S.C.

    # Deduplicate/canonicalize
    out = sorted({normalize(p) for p in pool if p})
    # Exclude the original exact string from aliases (crawler treats client as separate)
    out = [a for a in out if a.lower() != base.lower()]
    return out

def run_crawler(client: str, aliases: List[str]) -> str:
    os.makedirs("out", exist_ok=True)
    cmd = ["python", "client_mentions_crawler.py", "--client", client]
    for alias in aliases or []:
        cmd += ["--alias", alias]
    proc = subprocess.run(cmd, cwd=".", capture_output=True, text=True, timeout=900)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr[-500:])

    out_dir = "out"
    files = [os.path.join(out_dir, f) for f in os.listdir(out_dir) if f.endswith(".csv")]
    if not files:
        raise FileNotFoundError("No CSV produced.")
    newest = max(files, key=os.path.getmtime)
    return newest

@app.post("/mentions")
def mentions(q: Query, x_api_key: Optional[str] = Header(None)):
    if not API_KEY:
        raise HTTPException(status_code=500, detail="Server not configured with BIC_MENTIONS_API_KEY")
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Merge provided aliases with auto-generated ones, then dedupe
    auto_aliases = auto_generate_aliases(q.client)
    merged = sorted({a.strip() for a in (q.aliases or []) + auto_aliases if a and a.strip()})

    try:
        csv_path = run_crawler(q.client, merged)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"crawler_error: {e}")

    items = []
    with open(csv_path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            items.append({
                "date": row.get("Date (YYYY-MM-DD)", ""),
                "title": row.get("Title", ""),
                "section": row.get("Section/Category", ""),
                "url": row.get("URL", ""),
                "snippet": row.get("Snippet (<=200 chars)", ""),
                "type": row.get("Type", ""),
            })
    return {"items": items, "aliases_used": merged}
