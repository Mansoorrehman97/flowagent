"""Runtime configuration (all overridable with environment variables)."""
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Load KEY=VALUE lines from a local .env (gitignored) without overriding real env vars.
_ENV = os.path.join(_ROOT, ".env")
if os.path.exists(_ENV):
    for _line in open(_ENV, encoding="utf-8-sig"):
        _k, _, _v = _line.strip().partition("=")
        if _k and not _k.startswith("#") and _v:
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

# Tried in order; each model has its own free-tier daily quota, so exhausting one moves to the next.
GEMINI_MODELS = [m.strip() for m in os.getenv(
    "GEMINI_MODELS", "gemini-3.5-flash,gemini-3.5-flash-lite,gemini-2.5-flash,gemini-2.5-flash-lite,gemini-3.1-flash-lite"
).split(",") if m.strip()]
GEMINI_MODEL = GEMINI_MODELS[0]
_HAS_CREDS = bool(
    os.getenv("GEMINI_API_KEY")
    or os.getenv("GOOGLE_API_KEY")
    or os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").lower() in ("1", "true")
)
# FLOWAGENT_MOCK=1 forces the offline heuristic agents (no API calls).
USE_LLM = _HAS_CREDS and os.getenv("FLOWAGENT_MOCK", "0") != "1"

# On Vercel the filesystem is read-only except /tmp, and there is no long-lived worker:
# the dashboard drives processing through POST /api/process-next instead.
SERVERLESS = bool(os.getenv("VERCEL")) or os.getenv("FLOWAGENT_SERVERLESS") == "1"
_DATA = "/tmp" if SERVERLESS else os.path.join(_ROOT, "data")
DB_PATH = os.getenv("DB_PATH", os.path.join(_DATA, "flowagent.db"))
UPLOAD_DIR = os.getenv("UPLOAD_DIR", os.path.join(_DATA, "uploads"))

AUTO_APPROVE_CONF = float(os.getenv("AUTO_APPROVE_CONF", "0.80"))  # min record confidence for straight-through
CLASSIFY_REVIEW_CONF = float(os.getenv("CLASSIFY_REVIEW_CONF", "0.60"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "2"))  # self-correction loops per entity
IMPLAUSIBLE_RATIO = float(os.getenv("IMPLAUSIBLE_RATIO", "3.0"))  # x change vs prior period

FX_TO_USD = {
    "USD": 1.0,
    "AUD": float(os.getenv("FX_AUD", "0.66")),
    "CAD": float(os.getenv("FX_CAD", "0.73")),
}
MANUAL_MIN_PER_DOC = float(os.getenv("MANUAL_MIN_PER_DOC", "18"))  # analyst baseline for time-saved metric
REVIEW_MIN_PER_DOC = float(os.getenv("REVIEW_MIN_PER_DOC", "4"))
DEMO_DELAY = float(os.getenv("DEMO_DELAY", "0.25" if not (USE_LLM or SERVERLESS) else "0"))  # makes the live pipeline visible
