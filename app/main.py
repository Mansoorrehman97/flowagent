"""FastAPI app: ingestion endpoints (upload, Pub/Sub push, CSV import), review queue, stats, dashboard."""
import base64
import csv
import io
import json
import os
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from . import agents, config, llm, orchestrator, store

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"

app = FastAPI(title="FlowAgent - PS-13 document workflow automation")


def seed_history():
    for r in json.loads((SAMPLES / "history_seed.json").read_text()):
        store.insert("records", doc_id=0, status="history", confidence=1.0, created_at=time.time(),
                     source_quote="seeded prior-period value", issues={}, **r)


def _init():
    os.makedirs(config.UPLOAD_DIR, exist_ok=True)
    if not store.one("SELECT id FROM records WHERE status = 'history'"):
        seed_history()
    llm.seed_cache(SAMPLES / "llm_cache.json")


_init()  # at import, so it also runs on serverless platforms that skip ASGI lifespan events


@app.on_event("startup")
def _startup():
    if config.SERVERLESS:
        return
    # resume anything left mid-flight by a restart
    for d in store.q("SELECT id FROM documents WHERE status != 'done' ORDER BY priority DESC, id"):
        orchestrator.enqueue(d["id"])
    orchestrator.start_worker()


@app.post("/api/process-next")
def process_next():
    """Serverless mode: the dashboard calls this in a loop; each call processes one document."""
    doc_id = orchestrator.process_next() if config.SERVERLESS else None
    left = store.one("SELECT COUNT(*) AS n FROM documents WHERE status = 'queued'")["n"]
    return {"processed": doc_id, "queued": left}


def _new_doc(filename, source, path=None, text=None, **labels):
    doc_id = store.insert("documents", filename=filename, source=source, path=path, text=text or "",
                          received_at=time.time(), **labels)
    orchestrator.enqueue(doc_id)
    return doc_id


# ---------------------------------------------------------------- ingestion

@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...)):
    ids = []
    for f in files:
        dest = Path(config.UPLOAD_DIR) / f"{uuid.uuid4().hex[:8]}_{Path(f.filename).name}"
        dest.write_bytes(await f.read())
        # parse now so the text lives in the shared database (another serverless instance may process it)
        text, method = agents.parse_file(str(dest), f.filename)
        dest.unlink(missing_ok=True)
        ids.append(_new_doc(f.filename, f"upload ({method})", text=text))
    return {"queued": ids}


@app.post("/api/samples")
def load_samples(batch: str = "main"):
    folder = SAMPLES / "later" if batch == "later" else SAMPLES
    ids = [_new_doc(p.name, "sample", path=str(p)) for p in sorted(folder.glob("*.txt"))]
    return {"queued": ids}


@app.post("/api/import-csv")
async def import_csv(file: UploadFile = File(...), limit: int = 50):
    """Load a hackathon dataset (e.g. ps01_documents_metadata.csv / ps07_ingestion_queue.csv).
    Each row becomes a document; text-like columns form the body, label-like columns are kept
    as ground truth so /api/stats can report classification accuracy."""
    rows = list(csv.DictReader(io.StringIO((await file.read()).decode("utf-8-sig"))))[:limit]
    if not rows:
        raise HTTPException(400, "empty csv")
    cols = list(rows[0].keys())
    lc = {c: c.lower() for c in cols}
    type_col = next((c for c in cols if lc[c] in ("doc_type", "document_type", "type")), None)
    rel_col = next((c for c in cols if "relevan" in lc[c]), None)
    text_cols = [c for c in cols if any(k in lc[c] for k in ("text", "snippet", "content", "title", "summary", "body"))]
    if not text_cols:  # fall back to the longest column
        text_cols = [max(cols, key=lambda c: sum(len(r[c] or "") for r in rows))]
    ids = []
    for i, r in enumerate(rows):
        body = "\n".join(f"{r[c]}" for c in text_cols if r.get(c))
        rel = r.get(rel_col, "") if rel_col else ""
        ids.append(_new_doc(r.get("filename") or r.get("doc_id") or f"{file.filename}#{i + 1}", "csv", text=body,
                            label_type=r.get(type_col) if type_col else None,
                            label_relevant=(1 if str(rel).lower() in ("1", "true", "yes", "relevant") else 0) if rel_col else None))
    return {"queued": len(ids), "text_columns": text_cols, "type_label": type_col, "relevance_label": rel_col}


@app.post("/pubsub/push")
async def pubsub_push(req: Request):
    """Pub/Sub push subscription target. Accepts GCS object-finalize notifications
    ({"bucket","name"}) or a direct {"filename","text"} payload."""
    env = await req.json()
    data = json.loads(base64.b64decode(env["message"]["data"]).decode())
    if "bucket" in data:
        from google.cloud import storage  # pip install google-cloud-storage on Cloud Run
        blob = storage.Client().bucket(data["bucket"]).blob(data["name"])
        dest = Path(config.UPLOAD_DIR) / f"{uuid.uuid4().hex[:8]}_{Path(data['name']).name}"
        blob.download_to_filename(dest)
        return {"queued": _new_doc(data["name"], f"gs://{data['bucket']}", path=str(dest))}
    return {"queued": _new_doc(data.get("filename", "pubsub-message"), "pubsub", text=data["text"])}


# ---------------------------------------------------------------- read

@app.get("/api/documents")
def documents():
    return store.q(
        "SELECT id, filename, source, status, stage, doc_type, relevant, priority, class_conf, entities, decision, "
        "reasons, retries, human_touched, received_at, finished_at FROM documents ORDER BY id DESC"
    )


@app.get("/api/documents/{doc_id}")
def document(doc_id: int):
    d = store.one("SELECT * FROM documents WHERE id = ?", (doc_id,))
    if not d:
        raise HTTPException(404)
    d["events"] = store.q("SELECT * FROM events WHERE doc_id = ? ORDER BY id", (doc_id,))
    d["records"] = store.q("SELECT * FROM records WHERE doc_id = ? ORDER BY id", (doc_id,))
    return d


@app.get("/api/records")
def records(format: str = "json"):
    rows = store.q("SELECT id, doc_id, entity, metric, commodity, period, value, unit, raw_value, raw_unit, "
                   "confidence, status FROM records WHERE status IN ('published','approved') ORDER BY entity, metric, period")
    if format == "csv":
        out = io.StringIO()
        if rows:
            w = csv.DictWriter(out, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        return PlainTextResponse(out.getvalue(), media_type="text/csv")
    return rows


@app.get("/api/stats")
def stats():
    docs = store.q("SELECT * FROM documents")
    done = [d for d in docs if d["status"] == "done"]
    by = lambda k: sum(1 for d in done if d["decision"] == k)
    automated = by("auto_approved") + by("archived") + by("duplicate")
    reviewed = sum(1 for d in done if d["human_touched"])
    stage_ms = store.q("SELECT stage, AVG(ms) AS avg_ms, COUNT(*) AS n FROM events GROUP BY stage")
    # agent processing time per doc (sum of stage timings), excluding queue wait and human review
    proc = {r["doc_id"]: r["ms"] for r in store.q("SELECT doc_id, SUM(ms) AS ms FROM events WHERE stage != 'review' GROUP BY doc_id")}
    times = [proc[d["id"]] / 1000 for d in done if d["id"] in proc]
    span = (max(d["finished_at"] for d in done) - min(d["received_at"] for d in done)) if done else 0
    retry_docs = [d for d in done if d["retries"]]
    labelled = [d for d in done if d["label_type"]]
    rel_labelled = [d for d in done if d["label_relevant"] is not None and d["relevant"] is not None]
    saved_min = automated * config.MANUAL_MIN_PER_DOC + (len(done) - automated) * (config.MANUAL_MIN_PER_DOC - config.REVIEW_MIN_PER_DOC)
    return {
        "mode": f"gemini ({llm.last_model or config.GEMINI_MODEL})" if config.USE_LLM else "offline heuristics",
        "models": llm.status() if config.USE_LLM else {},
        "serverless": config.SERVERLESS,
        "storage": store.backend(),
        "total": len(docs), "done": len(done),
        "in_flight": sum(1 for d in docs if d["status"] != "done"),
        "stages_live": {s: sum(1 for d in docs if d["status"] == "processing" and d["stage"] == s) for s in orchestrator.STAGES},
        "decisions": {k: by(k) for k in ("auto_approved", "archived", "duplicate", "needs_review", "approved", "rejected", "failed")},
        "automation_rate": round(automated / len(done), 3) if done else None,
        "noise_filtered": by("archived"),
        "review_queue": by("needs_review"),
        "human_reviewed": reviewed,
        "self_corrected_docs": len(retry_docs),
        "self_correction_success": sum(1 for d in retry_docs if d["decision"] == "auto_approved"),
        "avg_seconds_per_doc": round(sum(times) / len(times), 2) if times else None,
        "throughput_per_hour": round(len(done) / span * 3600) if span > 0 else None,
        "time_saved_hours": round(saved_min / 60, 1),
        "records": {r["status"]: r["n"] for r in store.q("SELECT status, COUNT(*) AS n FROM records GROUP BY status")},
        "learned_aliases": store.aliases(),
        "feedback_items": store.one("SELECT COUNT(*) AS n FROM feedback")["n"],
        "stage_latency_ms": {r["stage"]: round(r["avg_ms"], 1) for r in stage_ms},
        "classification_accuracy": round(sum(d["doc_type"] == d["label_type"] for d in labelled) / len(labelled), 3) if labelled else None,
        "relevance_accuracy": round(sum(d["relevant"] == d["label_relevant"] for d in rel_labelled) / len(rel_labelled), 3) if rel_labelled else None,
    }


# ---------------------------------------------------------------- human in the loop

class RecordFix(BaseModel):
    id: int
    metric: str | None = None
    commodity: str | None = None
    period: str | None = None
    value: float | None = None
    unit: str | None = None
    reject: bool = False


class Review(BaseModel):
    action: str  # approve | reject
    doc_type: str | None = None
    relevant: bool | None = None
    records: list[RecordFix] = []
    note: str | None = None


@app.post("/api/documents/{doc_id}/review")
def review(doc_id: int, body: Review):
    d = store.one("SELECT * FROM documents WHERE id = ?", (doc_id,))
    if not d:
        raise HTTPException(404)
    t = time.time()
    learned = []
    # classification correction -> few-shot example for the classifier
    if body.doc_type and body.doc_type != d["doc_type"] or (body.relevant is not None and int(body.relevant) != d["relevant"]):
        payload = {"excerpt": d["text"][:600], "doc_type": body.doc_type or d["doc_type"],
                   "relevant": body.relevant if body.relevant is not None else bool(d["relevant"])}
        store.insert("feedback", kind="doc_type", payload=payload, created_at=t)
        store.update("documents", doc_id, doc_type=payload["doc_type"], relevant=int(payload["relevant"]))
        learned.append(f"classifier example: {payload['doc_type']}")
    # field corrections -> aliases (terminology) + extraction feedback
    for fix in body.records:
        rec = store.one("SELECT * FROM records WHERE id = ? AND doc_id = ?", (fix.id, doc_id))
        if not rec:
            continue
        changes = {k: v for k, v in fix.model_dump(exclude={"id", "reject"}).items() if v not in (None, "")}
        if fix.metric and fix.metric in agents.METRICS and rec["raw_metric"] and agents.map_metric(rec["raw_metric"]) != fix.metric:
            store.upsert("aliases", "raw", raw=rec["raw_metric"].lower(), standard=fix.metric, created_at=t)
            learned.append(f'alias "{rec["raw_metric"]}" -> {fix.metric}')
        if changes:
            store.insert("feedback", kind="field",
                         payload={"record": rec["id"], "before": {k: rec[k] for k in changes}, "after": changes}, created_at=t)
        changes["status"] = "rejected" if fix.reject or body.action == "reject" else "approved"
        store.update("records", rec["id"], **changes)
    # remaining staged records follow the document decision
    new_status = "rejected" if body.action == "reject" else "approved"
    store.ex("UPDATE records SET status = ? WHERE doc_id = ? AND status = 'staged'", (new_status, doc_id))
    store.update("documents", doc_id, decision=new_status, human_touched=1)
    store.log_event(doc_id, "review", "ok", t,
                    f"analyst {new_status}" + (f"; learned: {'; '.join(learned)}" if learned else "")
                    + (f"; note: {body.note}" if body.note else ""), {"learned": learned})
    return {"decision": new_status, "learned": learned}


@app.post("/api/reprocess/{doc_id}")
def reprocess(doc_id: int):
    store.ex("DELETE FROM records WHERE doc_id = ?", (doc_id,))
    store.ex("DELETE FROM events WHERE doc_id = ?", (doc_id,))
    store.update("documents", doc_id, status="queued", stage="queued", decision=None, reasons=[], retries=0)
    orchestrator.enqueue(doc_id)
    return {"queued": doc_id}


@app.post("/api/reset")
def reset():
    store.reset()
    seed_history()
    return {"ok": True}


@app.get("/api/health")
def health():
    return {"ok": True, "mode": "gemini" if config.USE_LLM else "mock", "models": llm.status() if config.USE_LLM else {}}


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")
