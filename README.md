# FlowAgent: end-to-end workflow automation agent (PS-13)

BuilderSpace 2026 / DevFest Islamabad. Problem statement PS-13 from S&P Global. Built by **Team Wyrd**.

**Live demo:** https://ps13-flowagent.vercel.app (click **Run sample batch**)  
**Demo video (2:47, captioned):** [video/FlowAgent-Demo-Video.mp4](video/FlowAgent-Demo-Video.mp4) · subtitles: [.srt](video/FlowAgent-Demo-Video.srt)
**Stack:** Python · FastAPI · Gemini (google-genai, AI Studio or Vertex AI) · Neon Postgres / SQLite · vanilla-JS dashboard · Vercel / Cloud Run

FlowAgent takes in company filings (annual and quarterly reports, press releases, technical reports, ownership notices). It runs them through
**intake → classify → split entities → extract → transform → validate → dedupe → system entry → approval routing**,
and keeps an audit trail of every step. A filing only goes to a human when the agent can't settle a problem on its own.

## Submission checklist (BuilderSpace 2026)

| Requirement | Where |
|---|---|
| Working product + live URL | https://ps13-flowagent.vercel.app |
| GitHub repo with complete source | this repository |
| Google Stitch design | [docs/stitch/](docs/stitch/README.md) (screenshots) · [Stitch project](https://stitch.google.com/projects/2884804994647840230) |
| Google AI Studio evidence | [docs/evidence/](docs/evidence/README.md): AI Studio API keys, 229 Gemini requests, usage per model · [Google technologies](#google-technologies-used) |
| 2–3 min demo video | [video/FlowAgent-Demo-Video.mp4](video/FlowAgent-Demo-Video.mp4) (2:47) |
| LinkedIn announcement | _add LinkedIn post URL_ |
| Technical documentation | this README: overview, [stack](#technology-stack), [architecture](#architecture), [setup](#run-locally) |
| Team details + contributions | [Team](#team) |

## Technology stack

| Layer | Technology |
|---|---|
| AI agents | **Google Gemini** via the `google-genai` SDK (key from **Google AI Studio**, or **Vertex AI** on Google Cloud): classification, entity detection, grounded extraction, OCR of scanned PDFs/images |
| Backend | Python 3.12, FastAPI, Uvicorn |
| Database | Neon Postgres (hosted), SQLite (local); tables for documents, audit events, records, feedback, aliases, LLM cache |
| Parsing | pypdf, python-docx, Gemini vision OCR |
| Frontend | Single-page dashboard (HTML/CSS/vanilla JS), keyboard and screen-reader accessible |
| Hosting | Vercel serverless (live); Dockerfile for **Google Cloud Run** with Pub/Sub push intake |

## Architecture

```mermaid
flowchart LR
  U[Analyst dashboard] -->|upload / CSV / samples| API[FastAPI]
  GCS[GCS bucket → Pub/Sub push] --> API
  API --> Q[(Postgres queue<br/>FOR UPDATE SKIP LOCKED)]
  Q --> S{Supervisor}
  S --> I[Intake + OCR] --> C[Classify<br/>Gemini] --> SP[Split entities<br/>Gemini] --> X[Extract + source quotes<br/>Gemini]
  X --> T[Transform<br/>units · FX · periods] --> V[Validate<br/>rules · history · grounding]
  V -- feedback, retry --> X
  V --> D[Dedupe] --> E[System of record] --> R{Route}
  R -->|confident| OK[Auto-approved]
  R -->|noise| AR[Archived]
  R -->|low confidence / implausible| HR[Human review]
  HR -->|corrections| L[(Aliases + few-shot<br/>learning)] --> C
  S -.-> A[(Audit trail)]
```

## Google technologies used

- **Gemini API (Google AI Studio):** the app's API key was created in Google AI Studio, and prompts and JSON schemas were tested there. Gemini does the reasoning steps: classification and entity detection in one call, grounded extraction (every value must quote the source), self-correction retries driven by validator feedback, and OCR of scanned documents. Code: `app/llm.py`, `app/agents.py`.
- **Model fallback across Gemini models:** `gemini-3.5-flash` → `gemini-3.5-flash-lite` → `gemini-2.5-flash` → …, with a response cache so the free tier lasts. The live audit trail shows which model handled each step.
- **Vertex AI / Google Cloud Run:** set `GOOGLE_GENAI_USE_VERTEXAI=true` to run the same code on Vertex AI. The Dockerfile deploys to Cloud Run, and `/pubsub/push` accepts GCS → Pub/Sub event-driven intake.
- **Production path:** Pub/Sub per stage, Cloud Workflows, Firestore + BigQuery, Document AI (see below).
- Evidence screenshots (AI Studio key/project, Stitch design, Antigravity session if used) go in `docs/evidence/`.

## Team

**Team Wyrd**

| # | Member |
|---|---|
| 1 | Mansoor Rehman |
| 2 | Munsif Ali Misri |
| 3 | Shuja Hussain |
| 4 | Salman Khan |

**Contributions:** the team worked together on every part of FlowAgent: problem analysis, agent pipeline and Gemini integration, backend and database, dashboard UI/UX, Google Stitch design, deployment, documentation and the demo video. There were no fixed roles; all four members contributed across the whole project.

## Why it's agentic (not one LLM call)

| Behaviour | Where |
|---|---|
| **Routes on its own decisions.** Noise (board minutes, AGM calendars) is archived before any job is created. | `orchestrator.process` → classify |
| **Multi-entity splitting.** A group annual report becomes one processing track per subsidiary. | `agents.split_entities` |
| **Self-correction loop.** Validator errors (missing period, unknown unit, unmapped metric, *quote not found in source = hallucination*) are sent back to the extraction agent as feedback, up to `MAX_RETRIES` times. | `orchestrator` extract/validate loop |
| **Uses deterministic tools** for unit/FX conversion, period normalisation, business rules, history checks and dedupe, so numbers can be audited. | `agents.transform / validate / dedupe` |
| **Escalates only when needed.** It escalates on low confidence, unresolved errors, conflicts with the system of record, or implausible changes against the prior period. | approval routing |
| **Learns from analysts.** A corrected metric becomes an alias, and a corrected type becomes a few-shot example in the classifier prompt. | `main.review` |

## Run locally

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env      # then put your AI Studio key after GEMINI_API_KEY= (optional)
.venv\Scripts\python -m uvicorn app.main:app --port 8080
```
Open http://localhost:8080 and click **Run sample batch**.

Without a key, every agent falls back to an offline heuristic twin, so the demo still works on bad Wi-Fi. If a Gemini call fails mid-run, that step also falls back and the audit trail notes it.

## Demo script (3 min)

1. **Run sample batch.** You get 12 synthetic mining filings. Watch the live pipeline.
2. Point at the **2 archived** documents (board resolution, AGM calendar). No analyst job was created for them.
3. Open **#8 Meridian annual report**. It was split into 2 entity tracks, with copper and cobalt published separately.
4. Open **#9 Aurora**. The period was missing from the sentence, so the validator sent feedback (↻) and the extractor fixed it from the header. It was auto-approved.
5. Open **#2 Redstone**. A$186m was converted to USD_m (see the conversion line in the audit trail). **#10** is a re-lodged copy of #1, and its records were caught as duplicates.
6. Open **#11 Ridgeback**. 121 kt is about 10x the prior quarter, so it was escalated as implausible (a likely typo for 12.1).
7. Open **#12 Westfield**. *With Gemini:* the extractor first returned the company jargon "PMC", the validator rejected it as a non-standard metric, and the retry resolved it to production (↻ in the audit trail). *Offline mode / learning demo:* "PMC" (company jargon) doesn't map to a standard metric. Set the metric to `production` and **Approve**. The agent learns the alias.
8. Click **Send next quarter's filing**. Westfield Q4 uses "PMC" again, and this time it goes straight through.
9. **Export system of record** (CSV). Then show the KPIs: automation rate, self-corrections, time saved.

## Gemini free-tier quota

The free tier allows only about **20 requests per model per day**. FlowAgent makes about 2 calls per filing: classify + entities in one call, and all entities extracted in one call, with extra calls only for self-correction retries. The app also:
- **caches every response** (the `llm_cache` table, which survives **Reset**), so rehearsing the demo on the same files costs no quota;
- **moves to the next model** in `GEMINI_MODELS` when one model's daily quota runs out (each model has its own quota);
- **falls back to the offline agents** if every model is exhausted. The audit trail says so.

For heavier use, a paid AI Studio key or Vertex AI (see the Cloud Run section) removes the free-tier limits.

## The organisers' datasets

**Import dataset CSV** accepts `ps01_documents_metadata.csv` / `ps07_ingestion_queue.csv`. Text-like columns become the document body. `doc_type`/`relevance` columns are kept as ground truth, and `/api/stats` reports classifier accuracy against them. Map their label names to `agents.DOC_TYPES` if they differ.

## Hosted on Vercel

Live at **https://ps13-flowagent.vercel.app**. Vercel's FastAPI preset serves `app/main.py` directly (no `vercel.json` needed), and every push to `main` redeploys it. Vercel functions have no background worker, so in serverless mode the dashboard drives the queue: it calls `POST /api/process-next`, and each call processes one document within the request. `GEMINI_API_KEY` is set as a Secret in the Vercel project's Environment Variables (Production). Without it, the hosted app runs the offline agents.

**Storage:** a Neon Postgres database (Vercel Marketplace, free plan) provides `DATABASE_URL`, and `app/store.py` uses it automatically, so every serverless instance shares one state. The queue hands out each document once (`FOR UPDATE SKIP LOCKED`). Without `DATABASE_URL`, the app falls back to SQLite (local runs, single containers).

- `samples/llm_cache.json` ships the Gemini responses for the sample filings, and they are loaded into the shared cache. With a key set, the sample demo costs no quota.
- Uploads are parsed at upload time, so no instance depends on another instance's `/tmp`.
- Local dev against Neon: `npx vercel env pull` writes `.env.local` (gitignored).

## Deploy to Cloud Run (Vertex AI Gemini, no API key in the container)

```powershell
gcloud services enable run.googleapis.com aiplatform.googleapis.com cloudbuild.googleapis.com
gcloud run deploy flowagent --source . --region us-central1 --allow-unauthenticated `
  --set-env-vars GOOGLE_GENAI_USE_VERTEXAI=true,GOOGLE_CLOUD_PROJECT=<project>,GOOGLE_CLOUD_LOCATION=us-central1 `
  --min-instances 1 --max-instances 1
```
`--max-instances 1` keeps state in the container's SQLite. To scale out, set `DATABASE_URL` to a Postgres database instead. Event-driven intake: a GCS bucket notification goes to a Pub/Sub topic, which pushes to `https://<url>/pubsub/push`.

## Production path (for the scalability question)

| MVP | Production |
|---|---|
| In-process queue | Pub/Sub topic per stage, Cloud Run workers that autoscale |
| Supervisor loop | Cloud Workflows (or ADK / LangGraph) with the same stage contracts |
| Neon Postgres / SQLite | Firestore (document state + audit), BigQuery (system of record + analytics) |
| pypdf / Gemini OCR | Document AI Layout Parser for scanned tables, Gemini for reasoning |
| Alias table + few-shot | Same, plus periodic eval set and Vertex AI fine-tuning of the classifier |

## Layout

```
app/agents.py        stage agents (Gemini + heuristic twins) and deterministic tools
app/orchestrator.py  supervisor: routing, self-correction loop, escalation, audit events
app/main.py          FastAPI: upload, Pub/Sub push, CSV import, review/feedback, stats
app/store.py         persistence: Postgres when DATABASE_URL is set (Neon), else SQLite
static/index.html    dashboard
samples/             12 synthetic filings, history seed, bundled Gemini cache (+ later/ for the learning demo)
.env.example         template for your local GEMINI_API_KEY (.env and .env.local are gitignored)
```
