"""Supervisor that drives each document through the pipeline:

intake -> classify -> (archive noise) -> split entities -> [extract -> transform -> validate]* -> dedupe -> entry -> approval routing

Agentic behaviour:
* routes on the classifier's decision (noise is archived without creating a job);
* splits multi-entity filings into separate tracks;
* self-corrects: validation failures are fed back to the extraction agent (up to MAX_RETRIES);
* escalates to a human only on low confidence, unresolved errors, conflicts or implausible values;
* learns from analyst corrections (aliases + few-shot examples) - see main.review().
"""
import hashlib
import queue
import threading
import time
import traceback

from . import agents, config, store

STAGES = ["intake", "classify", "split", "extract", "transform", "validate", "dedupe", "entry", "route"]

_q = queue.Queue()


def enqueue(doc_id):
    if not config.SERVERLESS:  # serverless: the row stays 'queued' until /api/process-next claims it
        _q.put(doc_id)


def safe_process(doc_id):
    try:
        process(doc_id)
    except Exception as e:
        store.update("documents", doc_id, status="done", decision="failed", stage="route",
                     reasons=[f"pipeline error: {e}"], finished_at=time.time())
        store.log_event(doc_id, "route", "error", time.time(), str(e), {"trace": traceback.format_exc()[-1500:]})


def process_next():
    """Serverless mode: process one queued document inside the current request."""
    doc_id = store.claim_next()
    if doc_id:
        safe_process(doc_id)
    return doc_id


def _worker():
    while True:
        doc_id = _q.get()
        try:
            safe_process(doc_id)
        finally:
            _q.task_done()


def start_worker():
    threading.Thread(target=_worker, daemon=True).start()


def _stage(doc_id, name):
    store.update("documents", doc_id, stage=name)
    if config.DEMO_DELAY:
        time.sleep(config.DEMO_DELAY)
    return time.time()


def process(doc_id):
    doc = store.one("SELECT * FROM documents WHERE id = ?", (doc_id,))
    store.update("documents", doc_id, status="processing")
    reasons = []

    # ---- intake
    t = _stage(doc_id, "intake")
    text = doc["text"]
    method = "inline"
    if not text and doc["path"]:
        text, method = agents.parse_file(doc["path"], doc["filename"])
    h = hashlib.sha256(text.strip().encode()).hexdigest()[:16]
    store.update("documents", doc_id, text=text, content_hash=h)
    dup = store.one("SELECT id FROM documents WHERE content_hash = ? AND id < ? AND decision != 'failed'", (h, doc_id))
    if dup:
        store.log_event(doc_id, "intake", "skip", t, f"identical to document #{dup['id']}; no job created")
        return _finish(doc_id, "duplicate", [f"exact duplicate of #{dup['id']}"])
    if not text.strip():
        store.log_event(doc_id, "intake", "error", t, f"no text could be read ({method})")
        return _finish(doc_id, "needs_review", [f"unreadable document ({method})"])
    store.log_event(doc_id, "intake", "ok", t, f"parsed via {method}, {len(text):,} chars", {"hash": h})

    # ---- classify
    t = _stage(doc_id, "classify")
    c = agents.classify(text)
    store.update("documents", doc_id, doc_type=c["doc_type"], relevant=int(c["relevant"]),
                 priority=c["priority"], class_conf=c["confidence"])
    status = "ok" if c["confidence"] >= config.CLASSIFY_REVIEW_CONF else "warn"
    store.log_event(doc_id, "classify", status, t,
                    f"{c['doc_type']} | relevant={c['relevant']} | priority {c['priority']} | conf {c['confidence']:.2f} | {c.get('engine')}",
                    c)
    if not c["relevant"] and c["confidence"] >= 0.7:
        return _finish(doc_id, "archived", [f"non-processable {c['doc_type']} auto-archived (conf {c['confidence']:.2f})"])
    if c["confidence"] < config.CLASSIFY_REVIEW_CONF:
        reasons.append(f"uncertain classification ({c['confidence']:.2f})")

    # ---- split
    t = _stage(doc_id, "split")
    sp = agents.split_entities(text, c.get("entities"))
    ents = sp["entities"]
    store.update("documents", doc_id, entities=ents)
    store.log_event(doc_id, "split", "ok" if ents else "warn", t,
                    f"{len(ents)} entity track(s): {', '.join(ents) or 'none'}", sp)
    if not ents:
        return _finish(doc_id, "needs_review", reasons + ["no reporting entity identified"])

    total_retries = 0
    staged = []  # (entity, std, errors, warnings)
    for ent in ents:
        feedback = None
        for attempt in range(config.MAX_RETRIES + 1):
            # ---- extract
            t = _stage(doc_id, "extract")
            ex = agents.extract(text, ent, feedback, attempt)
            store.log_event(doc_id, "extract", "ok" if ex["records"] else "warn", t,
                            f"[{ent}] attempt {attempt + 1}: {len(ex['records'])} data point(s) via {ex.get('engine')}",
                            {"entity": ent, "attempt": attempt + 1, "feedback": feedback, "raw": ex["records"],
                             "notes": ex.get("notes")})
            # ---- transform
            t = _stage(doc_id, "transform")
            stds, tnotes = [], []
            for r in ex["records"]:
                std, n = agents.transform(r)
                stds.append(std)
                tnotes += n
            store.log_event(doc_id, "transform", "ok", t, f"[{ent}] normalised {len(stds)} record(s)",
                            {"conversions": tnotes})
            # ---- validate
            t = _stage(doc_id, "validate")
            results = [(std, *agents.validate(std, text, ent)) for std in stds]
            fixable = [e for _, errs, _ in results for e in errs if e.get("fixable")]
            n_err = sum(len(e) for _, e, _ in results)
            n_warn = sum(len(w) for _, _, w in results)
            if fixable and attempt < config.MAX_RETRIES:
                feedback = sorted(set(agents.feedback_text(fixable)))
                total_retries += 1
                store.log_event(doc_id, "validate", "retry", t,
                                f"[{ent}] {len(fixable)} fixable issue(s) -> sending back to extractor",
                                {"feedback": feedback})
                continue
            store.log_event(doc_id, "validate", "ok" if n_err == 0 and n_warn == 0 else "warn", t,
                            f"[{ent}] {len(results)} record(s), {n_err} error(s), {n_warn} warning(s)"
                            + (f" after {attempt} self-correction(s)" if attempt else ""),
                            {"issues": [{"record": s["raw_metric"], "errors": e, "warnings": w} for s, e, w in results]})
            staged += [(ent, s, e, w) for s, e, w in results]
            break
        if not any(st[0] == ent for st in staged):  # not escalated by itself: often a holder/parent named in passing
            store.log_event(doc_id, "extract", "warn", time.time(), f"[{ent}] no figures of its own")

    store.update("documents", doc_id, retries=total_retries)

    # ---- dedupe + entry
    t = _stage(doc_id, "dedupe")
    dedupe_log, rows = [], []
    for ent, std, errs, warns in staged:
        verdict, existing = ("new", None) if errs else agents.dedupe(ent, std)
        if verdict == "duplicate":
            dedupe_log.append(f"{ent} {std['metric']} {std['period']} already in system (#{existing['id']})")
        elif verdict == "conflict":
            warns = warns + [{"code": "conflict",
                              "msg": f"conflicts with record #{existing['id']} = {existing['value']:,.4g} from doc #{existing['doc_id']}"}]
        rows.append((ent, std, errs, warns, verdict))
    store.log_event(doc_id, "dedupe", "ok", t,
                    f"{sum(r[4] == 'duplicate' for r in rows)} duplicate(s), {sum(r[4] == 'conflict' for r in rows)} conflict(s)",
                    {"details": dedupe_log})

    t = _stage(doc_id, "entry")
    issues_total = 0
    for ent, std, errs, warns, verdict in rows:
        clean = not errs and not warns
        issues_total += 0 if clean else 1
        status = "duplicate" if verdict == "duplicate" else "staged"
        store.insert("records", doc_id=doc_id, entity=ent, metric=std["metric"] or std["raw_metric"],
                     commodity=std["commodity"], period=std["period"], value=std["value"], unit=std["unit"],
                     raw_value=std["raw_value"], raw_unit=std["raw_unit"], raw_metric=std["raw_metric"],
                     raw_period=std["raw_period"], source_quote=std["source_quote"], confidence=std["confidence"],
                     status=status, issues={"errors": errs, "warnings": warns}, created_at=time.time())
    store.log_event(doc_id, "entry", "ok", t, f"{len(rows)} record(s) written to staging")

    # ---- approval routing
    if issues_total:
        codes = sorted({i["code"] for _, _, e, w, _ in rows for i in e + w})
        reasons.append(f"{issues_total} record(s) need attention: {', '.join(codes)}")
    if not rows:
        reasons.append("relevant document but nothing extracted")
    if len(ents) >= 3 and reasons:
        reasons.append("complex multi-entity filing")
    decision = "needs_review" if reasons else "auto_approved"
    if decision == "auto_approved":
        store.ex("UPDATE records SET status = 'published' WHERE doc_id = ? AND status = 'staged'", (doc_id,))
    return _finish(doc_id, decision, reasons)


def _finish(doc_id, decision, reasons):
    t = time.time()
    store.update("documents", doc_id, status="done", stage="route", decision=decision, reasons=reasons,
                 finished_at=time.time())
    msg = {"auto_approved": "straight-through: published to system of record",
           "archived": "archived, no analyst job created",
           "duplicate": "dropped as duplicate",
           "needs_review": "escalated to human review queue"}.get(decision, decision)
    store.log_event(doc_id, "route", "escalate" if decision == "needs_review" else "ok", t,
                    msg + (f" ({'; '.join(reasons)})" if reasons else ""))
