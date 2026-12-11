"""Central settings. Change numbers here, not deep inside the code.

The model name is only set here / in .env (PRD 9.2) so it is easy to swap.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

# Reads the local .env file if it exists. On Streamlit Cloud the values
# come from st.secrets instead (wired up in a later milestone).
load_dotenv()

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
RUNS_DIR = DATA_DIR / "runs"
CACHE_DIR = DATA_DIR / "cache"
DEMO_DIR = DATA_DIR / "demo"
PROMPTS_DIR = BASE_DIR / "prompts"
EVAL_DIR = BASE_DIR / "eval"

# --- Model / API ---
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
LLM_TEMPERATURE = 0
LLM_CONCURRENCY = 2  # batches run at the same time (free-tier rate limits)
LLM_THINKING_LEVEL = os.getenv("GEMINI_THINKING_LEVEL", "LOW")  # MINIMAL/LOW/MEDIUM/HIGH; empty = model default

# --- Prompt versions (files live in prompts/) ---
PROMPT_VERSIONS = {"tag": "v4", "themes": "v1", "insights": "v1"}

# --- Fetching (PRD 6.2) ---
COUNTRY = "in"
LANG = "en"
REVIEW_COUNT_OPTIONS = [20, 100, 300, 500, 1000]  # 20 = cheap test run (about 1 Gemini call)
DEFAULT_REVIEW_COUNT = 300
DATE_WINDOW_OPTIONS = {"Last 30 days": 30, "Last 90 days": 90, "All fetched": None}
DEFAULT_DATE_WINDOW = "Last 90 days"

# --- Cleaning (PRD 6.3) ---
MIN_WORDS = 4

# --- Tagging (PRD 6.4) ---
# 100 reviews per Gemini call: a 300-review run is 3 calls instead of 12 (saves free-tier quota).
# ~90 output tokens per review, so 100 = ~9k tokens, far below the model's 65k output limit.
# If the M5 eval shows quality drops with big batches, lower this and re-run the eval.
TAG_BATCH_SIZE = 100
# Guard 1 first repairs near-miss quotes in code (free). Asking Gemini again costs an extra call
# per batch, so it is off by default; the code fallback sentence is used instead.
QUOTE_RETRY_WITH_LLM = False

# --- Themes (PRD 6.5) ---
MIN_THEMES = 6
MAX_THEMES = 10
THEMES_MAX_LABELS = 300  # above this, labels are pre-grouped in Python before the LLM call
OTHER_THEME_NAME = "Other issues"

# Who owns each fix layer (PRD v1.1, 17.4). Chosen by code, never by the model.
FIX_OWNERS = {
    "product": "Product / Design / Engineering",
    "operational": "Operations",
    "pricing_policy": "Pricing / Business",
    "support": "Support / CX",
}

# --- Ranking (PRD 6.6, simplified in v1.1 17.11) ---
# priority = share of complaints x (avg severity / 3) x 100  ->  "how common x how bad", 0-100 points.
# No tuning weights: the classic frequency x severity idea used in risk matrices and UX severity ratings.
MIN_ACTIONABLE_WARNING = 30  # below this, show "too few detailed reviews"

# --- Readable names for the UI (the stored values above never change) ---
STAGE_LABELS = {
    "onboarding_signup": "Onboarding & sign-up",
    "login_account": "Login & account",
    "search_discovery": "Search & discovery",
    "listing_product_page": "Product / listing page",
    "cart_checkout_payment": "Checkout & payment",
    "delivery_fulfilment": "Delivery & fulfilment",
    "post_order_returns_refunds": "After purchase (returns, refunds, paperwork)",
    "customer_support": "Customer support",
    "trust_safety_fraud": "Trust & safety",
    "pricing_fees_offers": "Pricing, fees & offers",
    "app_performance_bugs": "App performance & bugs",
    "ads_notifications": "Calls, ads & notifications",
    "other": "Other",
}
ISSUE_TYPE_LABELS = {
    "product": "Product (the app)",
    "operational": "Operations",
    "pricing_policy": "Pricing & policy",
    "support": "Customer support",
}

# --- Limits (PRD 6.9) ---
MAX_LIVE_RUNS_PER_DAY = 5

# --- Fixed journey stages (PRD 6.4). Phase 2 depends on these exact values. ---
JOURNEY_STAGES = [
    "onboarding_signup",
    "login_account",
    "search_discovery",
    "listing_product_page",
    "cart_checkout_payment",
    "delivery_fulfilment",
    "post_order_returns_refunds",
    "customer_support",
    "trust_safety_fraud",
    "pricing_fees_offers",
    "app_performance_bugs",
    "ads_notifications",
    "other",
]

# --- Who can fix the root cause of a complaint (PRD v1.1, 17.4) ---
# Tagged per review by the LLM; a theme's fix layer is the majority, counted by code.
ISSUE_TYPES = ["product", "operational", "pricing_policy", "support"]

# --- Demo apps (PRD 6.1). Package ids are verified in M1 before being relied on. ---
DEMO_APPS = {
    "OLX India": "com.olx.southasia",
    "Zepto": "com.zeptoconsumerapp",
    "Swiggy": "in.swiggy.android",
    "CRED": "com.dreamplug.androidapp",
}
