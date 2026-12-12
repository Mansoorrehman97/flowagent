"""Specialist agents for each pipeline stage.

Each LLM-backed agent has an offline heuristic twin so the whole pipeline runs
without credentials (FLOWAGENT_MOCK=1) and degrades gracefully if an API call fails.
Deterministic stages (transform, validate, dedupe) are exposed as tools the
orchestrator calls; they are intentionally *not* LLM calls so results are auditable.
"""
import io
import json
import re

from . import config, store

# ---------------------------------------------------------------- vocab

DOC_TYPES = [
    "annual_report", "quarterly_report", "press_release", "technical_report",
    "ownership_notice", "regulatory_filing",
    "board_resolution", "administrative_notice", "meeting_calendar", "other",
]
NOISE_TYPES = {"board_resolution", "administrative_notice", "meeting_calendar", "other"}
METRICS = ["production", "sales", "revenue", "ore_reserves", "mineral_resources", "ownership_pct"]

BUILTIN_ALIASES = {
    "production": "production", "produced": "production", "output": "production",
    "payable production": "production", "mined": "production",
    "sales": "sales", "sold": "sales", "shipments": "sales", "shipped": "sales",
    "revenue": "revenue", "sales revenue": "revenue", "turnover": "revenue",
    "ore reserve": "ore_reserves", "ore reserves": "ore_reserves", "reserves": "ore_reserves",
    "mineral resource": "mineral_resources", "mineral resources": "mineral_resources",
    "resources": "mineral_resources",
    "interest": "ownership_pct", "stake": "ownership_pct", "voting power": "ownership_pct",
    "holding": "ownership_pct", "ownership": "ownership_pct", "relevant interest": "ownership_pct",
}
COMMODITIES = ["nickel", "lithium", "spodumene", "gold", "silver", "copper", "cobalt",
               "zircon", "ilmenite", "rutile", "mineral sands", "heavy mineral", "zinc", "iron ore"]
OZ_COMMODITIES = {"gold", "silver"}

MASS_UNITS = {"t": 1, "tonne": 1, "tonnes": 1, "kt": 1e3, "mt": 1e6, "lb": 0.000453592,
              "lbs": 0.000453592, "mlb": 453.592, "klb": 0.453592}
OZ_UNITS = {"oz": 1, "ounces": 1, "koz": 1e3, "moz": 1e6}
SCALE_WORDS = {"million": 1, "m": 1, "mn": 1, "billion": 1e3, "bn": 1e3, "b": 1e3, "thousand": 1e-3, "k": 1e-3}

ENTITY_RE = re.compile(
    r"\b((?:[A-Z][A-Za-z&]+\s){0,3}[A-Z][A-Za-z&]+\s(?:Ltd|Limited|Inc|Corp|Corporation|plc|Pty Ltd|Holdings|Resources Ltd|Mining Ltd))\b"
)
PERIOD_RE = re.compile(
    r"\b(Q[1-4]\s?(?:FY)?\s?20\d\d|H[12]\s?(?:FY)?\s?20\d\d|FY\s?20\d\d|"
    r"(?:March|June|September|December)\s20\d\d\squarter|"
    r"(?:year|financial year) ended \d{1,2} \w+ 20\d\d)\b",
    re.I,
)
NUM_UNIT_RE = re.compile(
    r"(US\$|A\$|C\$|\$)?\s?(\d[\d,]*(?:\.\d+)?)\s?(%|kt|Mt|tonnes|tonne|t|koz|Moz|oz|ounces|Mlb|klb|lbs|lb|million|billion|bn|m)?(?![A-Za-z])(?:\s(?:of\s)?(?:tonnes|t)\b)?",
)


def _has_creds():
    return config.USE_LLM


# ---------------------------------------------------------------- intake

def parse_file(path, filename):
    """Return (text, method). Scanned PDFs/images go through Gemini OCR."""
    low = filename.lower()
    data = open(path, "rb").read()
    if low.endswith((".txt", ".md", ".csv", ".html", ".htm")):
        text = data.decode("utf-8", errors="replace")
        if low.endswith((".html", ".htm")):
            text = re.sub(r"<[^>]+>", " ", text)
        return text, "text"
    if low.endswith(".docx"):
        import docx
        d = docx.Document(io.BytesIO(data))
        parts = [p.text for p in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts), "docx"
    if low.endswith(".pdf"):
        from pypdf import PdfReader
        text = "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)
        if len(text.strip()) > 80:
            return text, "pdf-text"
        if _has_creds():
            from . import llm
            return llm.transcribe(data, "application/pdf"), "pdf-ocr-gemini"
        return text, "pdf-text (scanned: OCR needs Gemini)"
    if low.endswith((".png", ".jpg", ".jpeg", ".webp")):
        if _has_creds():
            from . import llm
            mime = "image/png" if low.endswith(".png") else "image/webp" if low.endswith(".webp") else "image/jpeg"
            return llm.transcribe(data, mime), "image-ocr-gemini"
        return "", "image (OCR needs Gemini)"
    return data.decode("utf-8", errors="replace"), "raw"


# ---------------------------------------------------------------- classify

def _feedback_examples(kind, n=6):
    rows = store.q("SELECT payload FROM feedback WHERE kind = ? ORDER BY id DESC LIMIT ?", (kind, n))
    return [r["payload"] for r in rows]


def classify(text):
    if _has_creds():
        try:
            return _classify_llm(text) | {"engine": f"gemini ({llm_model()})"}
        except Exception as e:
            out = _classify_mock(text)
            out["reasoning"] = f"LLM error, heuristic fallback ({e}). " + out["reasoning"]
            return out | {"engine": "heuristic-fallback"}
    return _classify_mock(text) | {"engine": "heuristic"}


def _classify_llm(text):
    shots = "\n".join(
        f'- Excerpt: "{e["excerpt"][:300]}" -> {e["doc_type"]} (relevant={e["relevant"]})'
        for e in _feedback_examples("doc_type")
    )
    prompt = f"""You are the intake classifier for a commodities data team that processes company filings.
Classify the document. Types: {DOC_TYPES}.
"relevant" = it contains processable quantitative data (production, sales, revenue, reserves/resources, ownership changes).
Board resolutions, meeting calendars, address changes and similar admin notices are NOT relevant.
priority 1-5: 5 = market-moving (ownership change, guidance revision, large production change), 1 = routine.
Analyst corrections to learn from (most recent first):
{shots or "- none yet"}
Also list "entities": every company in the filing that has its OWN reportable figures (full legal name as written; [] if none).
Return JSON: {{"doc_type": str, "relevant": bool, "priority": int, "confidence": float 0-1, "entities": [str], "reasoning": str (one sentence)}}
DOCUMENT:
{text[:12000]}"""
    out = generate_json_safe(prompt)
    if out.get("doc_type") not in DOC_TYPES:
        out["doc_type"] = "other"
    return {
        "doc_type": out["doc_type"],
        "relevant": bool(out.get("relevant")),
        "priority": int(out.get("priority", 2)),
        "confidence": float(out.get("confidence", 0.5)),
        "reasoning": out.get("reasoning", ""),
        "entities": [e for e in out.get("entities") or [] if isinstance(e, str) and e.strip()],
        "model": llm_model(),
    }


def llm_model():
    from . import llm
    return llm.last_model


_CLASS_KW = [
    ("ownership_notice", ["substantial holder", "change in interest", "voting power", "relevant interest"], 3),
    ("board_resolution", ["board resolved", "resolution of the board", "it was resolved", "resolved that"], 3),
    ("meeting_calendar", ["annual general meeting will be held", "corporate calendar", "key dates"], 3),
    ("administrative_notice", ["change of registered office", "company secretary", "change of address", "share registry"], 3),
    ("technical_report", ["ore reserve", "mineral resource", "jorc", "ni 43-101", "competent person"], 2),
    ("annual_report", ["annual report", "for the financial year", "year ended"], 2),
    ("quarterly_report", ["quarterly", "quarter", "operations update"], 1),
    ("press_release", ["announces", "media release", "press release"], 1),
]


def _classify_mock(text):
    low = text.lower()
    scores = {t: sum(low.count(k) for k in kws) * w for t, kws, w in _CLASS_KW}
    best = max(scores, key=scores.get)
    total = sum(scores.values())
    if scores[best] == 0:
        best = "other"
    conf = 0.55 if total == 0 else min(0.97, 0.5 + 0.5 * scores[best] / total)
    has_data = bool(re.search(r"\d[\d,.]*\s?(kt|mt|tonnes|koz|moz|oz|%|million|billion)", low))
    relevant = best not in NOISE_TYPES and has_data
    priority = 5 if best == "ownership_notice" else 4 if "guidance" in low else 3 if best in ("quarterly_report", "annual_report") else 2
    return {
        "doc_type": best, "relevant": relevant, "priority": priority, "confidence": round(conf, 2),
        "reasoning": f"Keyword evidence favours {best}; quantitative data {'found' if has_data else 'absent'}.",
    }


# ---------------------------------------------------------------- split entities

def split_entities(text, known=None):
    if known is not None and _has_creds():
        return {"entities": known, "reasoning": "entities identified by the intake classifier (same Gemini call)",
                "engine": "gemini"}
    if _has_creds():
        try:
            out = generate_json_safe(
                "List every company/entity in this filing that has its OWN reportable quantitative data "
                "(production, sales, revenue, reserves, ownership). Use the full legal name as written. "
                'Return JSON: {"entities": [str], "reasoning": str}\nDOCUMENT:\n' + text[:12000]
            )
            ents = [e for e in out.get("entities", []) if isinstance(e, str) and e.strip()]
            return {"entities": ents, "reasoning": out.get("reasoning", ""), "engine": "gemini"}
        except Exception as e:
            res = _split_mock(text)
            res["reasoning"] = f"LLM error, heuristic fallback ({e}). " + res["reasoning"]
            return res
    return _split_mock(text)


def _sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.;])\s+|\n+", text) if s.strip()]


def _entity_index(text):
    names = []
    for m in ENTITY_RE.finditer(text):
        n = m.group(1).strip()
        n = re.sub(r"^(The|and|of|by|from|between|where|with)\s+", "", n)
        if n not in names and not n.lower().startswith(("the board", "board")):
            names.append(n)
    return names


def _short(name):
    return name.split()[0]


def _split_mock(text):
    names = _entity_index(text)
    with_data = []
    for n in names:
        for s in _sentences(text):
            if (n in s or re.search(rf"\b{re.escape(_short(n))}\b", s)) and NUM_UNIT_RE.search(s) and _metric_word(s):
                with_data.append(n)
                break
    ents = with_data or names[:1]
    return {"entities": ents, "reasoning": f"Found {len(names)} named entities, {len(ents)} with their own data.",
            "engine": "heuristic"}


# ---------------------------------------------------------------- extract

def _metric_word(sentence):
    low = sentence.lower()
    known = sorted(list(BUILTIN_ALIASES) + list(store.aliases()) + ["recovered", "throughput", "milled", "pmc"],
                   key=len, reverse=True)
    best = None  # earliest mention wins; longer phrase wins at the same position
    for k in known:
        m = re.search(rf"\b{re.escape(k)}\b", low)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), k)
    return best[1] if best else None


def extract(text, entity, feedback=None, attempt=0):
    if _has_creds():
        try:
            return _extract_llm(text, entity, feedback) | {"engine": f"gemini ({llm_model()})"}
        except Exception as e:
            out = _extract_mock(text, entity, feedback, attempt)
            out["notes"] = f"LLM error, heuristic fallback ({e})"
            return out | {"engine": "heuristic-fallback"}
    return _extract_mock(text, entity, feedback, attempt) | {"engine": "heuristic"}


def _extract_llm(text, entity, feedback):
    if not feedback:
        allrecs = _extract_all_llm(text)
        mine = [r for r in allrecs["records"] if _same_entity(r.get("entity"), entity)]
        return {"records": mine, "notes": (allrecs.get("notes") or "") + f" (shared doc-level call via {llm_model()})"}
    return _extract_one_llm(text, entity, feedback)


def _same_entity(a, b):
    a, b = _norm(a), _norm(b)
    return bool(a) and (a == b or a in b or b in a or a.split()[0] == b.split()[0])


def _extract_all_llm(text):
    learned = store.aliases()
    alias_hint = ", ".join(f'"{k}" means {v}' for k, v in learned.items()) or "none"
    prompt = f"""You are the extraction agent for a commodities data team.
Extract every reportable data point in the document, for every company that reports its own figures.
Standard metrics: {METRICS}. If a figure does not fit, put the raw term from the text as metric.
Learned terminology from analysts: {alias_hint}.
Rules:
- entity: the company the figure belongs to, full legal name as written.
- Do NOT convert units or currencies; report value and unit exactly as written (e.g. "21.4", "kt"; "1,250", "A$ million").
- currency: USD, AUD, CAD or null.
- period: as written (e.g. "Q3 2026", "FY2026", "September 2026 quarter"). If the sentence lacks it, take the reporting period from the document header and lower confidence.
- source_quote: copy the supporting sentence VERBATIM from the document.
- For footnoted values, apply the footnote's qualification in "notes" on the record.
- Never invent values. Prior-period comparatives ("up from X") are not separate records.
- Skip unit prices, grades, costs, margins and operational percentages (e.g. "A$1,660/t", "4.1% heavy mineral", "92% availability"); they qualify other figures.
- Ownership notices: entity = the company whose shares are held (the issuer); put the holder's name in notes.
Return JSON: {{"records": [{{"entity": str, "metric": str, "commodity": str|null, "value": str, "unit": str|null, "currency": str|null,
"period": str|null, "source_quote": str, "confidence": float, "notes": str|null}}], "notes": str}}
DOCUMENT:
{text[:15000]}"""
    out = generate_json_safe(prompt)
    return {"records": out.get("records") or [], "notes": out.get("notes") or ""}


def _extract_one_llm(text, entity, feedback):
    learned = store.aliases()
    alias_hint = ", ".join(f'"{k}" means {v}' for k, v in learned.items()) or "none"
    fb = ""
    if feedback:
        fb = "\nYOUR PREVIOUS ATTEMPT FAILED VALIDATION. Fix exactly these problems:\n" + "\n".join(f"- {f}" for f in feedback)
    prompt = f"""You are the extraction agent for a commodities data team.
Extract every reportable data point that belongs to the entity "{entity}" ONLY (ignore other companies' figures).
Standard metrics: {METRICS}. If a figure does not fit, put the raw term from the text as metric.
Learned terminology from analysts: {alias_hint}.
Rules:
- Do NOT convert units or currencies; report value and unit exactly as written (e.g. "21.4", "kt"; "1,250", "A$ million").
- currency: USD, AUD, CAD or null.
- period: as written (e.g. "Q3 2026", "FY2026", "September 2026 quarter"). If the sentence lacks it, take the reporting period from the document header and lower confidence.
- source_quote: copy the supporting sentence VERBATIM from the document.
- For footnoted values, apply the footnote's qualification in "notes" on the record.
- Never invent values. Prior-period comparatives ("up from X") are not separate records.
- Skip unit prices, grades, costs, margins and operational percentages (e.g. "A$1,660/t", "4.1% heavy mineral", "92% availability"); they qualify other figures.
- Ownership notices: entity = the company whose shares are held (the issuer); put the holder's name in notes.{fb}
Return JSON: {{"records": [{{"metric": str, "commodity": str|null, "value": str, "unit": str|null, "currency": str|null,
"period": str|null, "source_quote": str, "confidence": float, "notes": str|null}}], "notes": str}}
DOCUMENT:
{text[:15000]}"""
    out = generate_json_safe(prompt)
    return {"records": out.get("records") or [], "notes": out.get("notes") or ""}


def _doc_period(text):
    m = PERIOD_RE.search(text[:400])
    return m.group(1) if m else None


def _extract_mock(text, entity, feedback, attempt):
    names = _entity_index(text)
    others = [n for n in names if n != entity]
    current = None
    recs = []
    fb = " ".join(feedback or []).lower()
    for s in _sentences(text):
        if entity in s or re.search(rf"\b{re.escape(_short(entity))}\b", s):
            current = entity
        elif any(o in s or re.search(rf"\b{re.escape(_short(o))}\b", s) for o in others):
            current = "other"
        if current != entity and not (len(names) <= 1 and current is None):
            continue
        metric = _metric_word(s)
        if not metric:
            continue
        # first number after the metric keyword
        idx = s.lower().find(metric)
        m = None
        for cand in NUM_UNIT_RE.finditer(s, idx):
            if cand.group(3) and not re.fullmatch(r"20\d\d", cand.group(2)):
                m = cand
                break
        if not m:
            continue
        cur_sym, val, unit = m.group(1), m.group(2), m.group(3)
        tail = s[m.end(3) if m.group(3) else m.end():m.end() + 12].lower()
        if unit in ("million", "billion", "bn", "m") and "tonnes" in tail:
            unit = f"{unit} tonnes"
        currency = {"US$": "USD", "A$": "AUD", "C$": "CAD", "$": "USD"}.get(cur_sym)
        bare = s
        for n in names:  # "Aurora Gold Corp" must not make every figure gold
            bare = bare.replace(n, " ")
        commodity = None
        if BUILTIN_ALIASES.get(metric) not in ("revenue", "ownership_pct"):
            hits = [(m.start(), c) for c in COMMODITIES for m in [re.search(rf"\b{c}\b", bare.lower())] if m]
            commodity = min(hits)[1] if hits else None
        pm = PERIOD_RE.search(s)
        period = pm.group(1) if pm else None
        conf = 0.9
        if not period and ("period" in fb or attempt > 0):
            period = _doc_period(text)  # self-correction: fall back to the header period
            conf = 0.82
        if not period:
            conf = 0.6
        if "up from" in s.lower() or "compared with" in s.lower():
            conf -= 0.02
        recs.append({"metric": metric, "commodity": commodity, "value": val, "unit": unit,
                     "currency": currency, "period": period, "source_quote": s, "confidence": round(conf, 2)})
    return {"records": recs, "notes": f"{len(recs)} candidate data points"}


# ---------------------------------------------------------------- transform (tool)

def normalize_period(raw):
    if not raw:
        return None
    r = raw.strip()
    months = {"march": "Q1", "june": "Q2", "september": "Q3", "december": "Q4"}
    m = re.match(r"(?i)(march|june|september|december)\s(20\d\d)\squarter", r)
    if m:
        return f"{m.group(2)}{months[m.group(1).lower()]}"
    m = re.match(r"(?i)Q([1-4])\s?(FY)?\s?(20\d\d)", r)
    if m:
        return f"{'FY' if m.group(2) else ''}{m.group(3)}Q{m.group(1)}"
    m = re.match(r"(?i)H([12])\s?(FY)?\s?(20\d\d)", r)
    if m:
        return f"{'FY' if m.group(2) else ''}{m.group(3)}H{m.group(1)}"
    m = re.match(r"(?i)FY\s?(20\d\d)", r)
    if m:
        return f"FY{m.group(1)}"
    m = re.search(r"(?i)ended \d{1,2} (\w+) (20\d\d)", r)
    if m:
        return f"FY{m.group(2)}"
    m = re.fullmatch(r"(20\d\d)", r)
    if m:
        return f"FY{m.group(1)}"
    return None


def map_metric(raw):
    if not raw:
        return None
    low = raw.lower().strip()
    if low in METRICS:
        return low
    table = {**BUILTIN_ALIASES, **store.aliases()}
    if low in table:
        return table[low]
    for k in sorted(table, key=len, reverse=True):
        if re.search(rf"\b{re.escape(k)}\b", low):
            return table[k]
    return None


def transform(rec):
    """Normalise one raw record to the standard schema. Returns (std_record, notes)."""
    notes = []
    raw_value = str(rec.get("value", "")).strip()
    raw_unit = (rec.get("unit") or "").strip()
    commodity = (rec.get("commodity") or "").lower() or None
    metric = map_metric(rec.get("metric"))
    if commodity:  # canonicalise "spodumene concentrate", "zircon-bearing sands" ...
        hits = [(commodity.find(c), c) for c in COMMODITIES if re.search(rf"\b{c}\b", commodity)]
        commodity = min(hits)[1] if hits else commodity
    if metric in ("revenue", "ownership_pct"):
        commodity = None
    try:
        value = float(re.sub(r"[^\d.\-]", "", raw_value))
    except ValueError:
        value = None

    unit_l = raw_unit.lower().replace("us$", "").replace("a$", "").replace("c$", "").replace("$", "").strip()
    currency = (rec.get("currency") or "").upper() or None
    if "a$" in raw_unit.lower():
        currency = "AUD"
    elif "c$" in raw_unit.lower():
        currency = "CAD"
    std_unit = None

    if value is not None:
        if metric == "ownership_pct" or unit_l == "%":
            std_unit = "%"
        elif metric == "revenue" or currency:
            scale = SCALE_WORDS.get(unit_l.split()[0] if unit_l else "", 1e-6)
            fx = config.FX_TO_USD.get(currency or "USD")
            if fx is None:
                std_unit = None
                notes.append(f"no FX rate for {currency}")
            else:
                value = value * scale * fx
                std_unit = "USD_m"
                if currency and currency != "USD":
                    notes.append(f"converted {currency}->USD @ {fx}")
        else:
            parts = unit_l.split()
            mult = 1.0
            if parts and parts[0] in SCALE_WORDS and len(parts) > 1:  # "1.2 million tonnes"
                mult = {"million": 1e6, "m": 1e6, "billion": 1e9, "bn": 1e9, "thousand": 1e3, "k": 1e3}[parts[0]]
                parts = parts[1:]
            u = parts[0] if parts else ""
            if commodity in OZ_COMMODITIES and u in OZ_UNITS:
                value, std_unit = value * mult * OZ_UNITS[u], "oz"
            elif u in MASS_UNITS:
                value, std_unit = value * mult * MASS_UNITS[u], "t"
                if commodity in OZ_COMMODITIES:
                    notes.append("precious metal reported in mass units")
            elif u in OZ_UNITS:
                value, std_unit = value * mult * OZ_UNITS[u], "oz"
        if std_unit and raw_unit and std_unit not in ("%",) and raw_unit.lower() not in ("t", "oz", "tonnes"):
            notes.append(f"{raw_value} {raw_unit} -> {value:,.4g} {std_unit}")

    std = {
        "metric": metric,
        "raw_metric": rec.get("metric"),
        "commodity": commodity,
        "value": round(value, 6) if value is not None else None,
        "unit": std_unit,
        "raw_value": raw_value,
        "raw_unit": raw_unit or None,
        "period": normalize_period(rec.get("period")),
        "raw_period": rec.get("period"),
        "source_quote": rec.get("source_quote", ""),
        "confidence": float(rec.get("confidence") or 0.5),
    }
    return std, notes


# ---------------------------------------------------------------- validate (tool)

def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def grounded(quote, text):
    q, t = _norm(quote), _norm(text)
    if not q:
        return False
    if q in t:
        return True
    toks = q.split()
    return sum(1 for w in toks if w in t) / max(1, len(toks)) >= 0.85


def validate(std, text, entity):
    """Business rules. Returns (errors, warnings). Errors tagged fixable are retried by the extractor."""
    errors, warnings = [], []
    if not std["metric"]:
        errors.append({"code": "unknown_metric", "fixable": True,
                       "msg": f'metric "{std["raw_metric"]}" does not map to a standard field {METRICS}: '
                              'map it to one only if the text clearly means it, otherwise omit the record'})
    if std["value"] is None:
        errors.append({"code": "bad_value", "fixable": True, "msg": f'value "{std["raw_value"]}" is not numeric'})
    elif std["value"] <= 0:
        errors.append({"code": "non_positive", "fixable": False, "msg": "value must be > 0"})
    if std["value"] is not None and not std["unit"]:
        errors.append({"code": "unknown_unit", "fixable": True, "msg": f'unit "{std["raw_unit"]}" not recognised'})
    if not std["period"]:
        errors.append({"code": "missing_period", "fixable": True,
                       "msg": f'reporting period missing or unparseable ("{std["raw_period"]}")'})
    if std["metric"] == "ownership_pct" and std["value"] and std["value"] > 100:
        errors.append({"code": "pct_over_100", "fixable": True, "msg": "ownership above 100%"})
    if std["metric"] in ("production", "sales", "ore_reserves", "mineral_resources") and not std["commodity"]:
        warnings.append({"code": "commodity_missing", "msg": "commodity not identified"})
    if not grounded(std["source_quote"], text):
        errors.append({"code": "ungrounded", "fixable": True,
                       "msg": "source_quote not found in the document (possible hallucination)"})
    if std["confidence"] < config.AUTO_APPROVE_CONF:
        warnings.append({"code": "low_confidence", "msg": f"confidence {std['confidence']:.2f}"})

    # cross-record consistency vs history in the system of record
    if std["metric"] and std["value"] and std["period"]:
        kind = _period_kind(std["period"])
        prev = next((r for r in store.q(
            "SELECT value, period FROM records WHERE entity = ? AND metric = ? AND COALESCE(commodity,'') = ? "
            "AND status IN ('published','history','approved') ORDER BY period DESC",
            (entity, std["metric"], std["commodity"] or ""),
        ) if _period_kind(r["period"]) == kind and r["period"] < std["period"]), None)
        if prev and prev["value"]:
            ratio = std["value"] / prev["value"]
            if ratio > config.IMPLAUSIBLE_RATIO or ratio < 1 / config.IMPLAUSIBLE_RATIO:
                warnings.append({"code": "implausible_change",
                                 "msg": f"{ratio:.1f}x vs {prev['period']} ({prev['value']:,.4g}); check units/period"})
    return errors, warnings


def _period_kind(p):
    p = p or ""
    return "Q" if "Q" in p else "H" if "H" in p else "FY"


def dedupe(entity, std):
    """Returns ('new'|'duplicate'|'conflict', existing_row)."""
    row = store.one(
        "SELECT id, value, doc_id FROM records WHERE entity = ? AND metric = ? AND COALESCE(commodity,'') = ? "
        "AND period = ? AND status NOT IN ('rejected','duplicate') ORDER BY id LIMIT 1",
        (entity, std["metric"], std["commodity"] or "", std["period"]),
    )
    if not row:
        return "new", None
    if row["value"] and abs(row["value"] - (std["value"] or 0)) / row["value"] < 0.005:
        return "duplicate", row
    return "conflict", row


def generate_json_safe(prompt):
    from . import llm
    return llm.generate_json(prompt)


def feedback_text(errors):
    return [e["msg"] for e in errors if e.get("fixable")]


def to_json(x):
    return json.dumps(x, default=str)
