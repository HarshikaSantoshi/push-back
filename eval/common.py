"""Shared helpers: loading the test sets, model config, API calls and result files."""
import csv
import json
import os
import random
import re
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RESULTS = ROOT / "results"
RESULTS.mkdir(exist_ok=True)

SYSTEM = "You are a helpful assistant."

# One OpenAI-compatible endpoint per provider. Keys come from .env, never from code.
PROVIDERS = {
    "openai": {"base_url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY"},
    "baseten": {"base_url": "https://inference.baseten.co/v1", "key_env": "BASETEN_API_KEY"},
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/", "key_env": "GEMINI_API_KEY"},
    # Open models served with vLLM inside a Modal container (modal_app.py sets this URL).
    "vllm": {"base_url_env": "VLLM_BASE_URL", "key_env": "VLLM_API_KEY"},
}


class BudgetExceeded(Exception):
    pass


class Spend:
    """Running cost per model, from token counts and the prices in models.json."""

    def __init__(self):
        self.lock = threading.Lock()
        self.usd = {}

    def add(self, cfg, tin, tout):
        price_in, price_out = cfg.get("price_in"), cfg.get("price_out")
        if price_in is None:
            return
        with self.lock:
            self.usd[cfg["name"]] = self.usd.get(cfg["name"], 0) + (tin * price_in + tout * price_out) / 1e6
            cap = cfg.get("max_usd")
            if cap is not None and self.usd[cfg["name"]] > cap:
                raise BudgetExceeded(f"{cfg['name']} reached its ${cap} budget")


SPEND = Spend()
THINK = re.compile(r"<think>.*?</think>", re.S)


def clean(text):
    """Drops visible reasoning blocks so only the final answer is graded."""
    text = THINK.sub("", text or "")
    if "</think>" in text:  # reasoning cut off before the opening tag
        text = text.split("</think>", 1)[1]
    return text.strip()


def load_env():
    """Reads KEY=value lines from .env in the project folder (no extra package needed)."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def read_tsv(name):
    with open(DATA / name, encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def load_models():
    return json.loads((ROOT / "models.json").read_text(encoding="utf-8"))


_clients = {}


def client_for(provider):
    from openai import OpenAI
    if provider not in _clients:
        p = PROVIDERS[provider]
        base = p.get("base_url") or os.environ.get(p.get("base_url_env", ""), "")
        key = os.environ.get(p["key_env"]) or "none"
        if not base:
            raise SystemExit(f"Set {p['base_url_env']} in .env for provider {provider}")
        if key == "none" and provider != "vllm":
            raise SystemExit(f"Missing {p['key_env']} in .env")
        _clients[provider] = OpenAI(base_url=base, api_key=key, timeout=120, max_retries=0)
    return _clients[provider]


def chat(model_cfg, messages, max_tokens=500):
    """One chat call with retries. Returns (text, input_tokens, output_tokens)."""
    client = client_for(model_cfg["provider"])
    kwargs = {"model": model_cfg["model"], "messages": messages}
    # Reasoning models reject temperature and use max_completion_tokens; the config says which.
    if model_cfg.get("reasoning"):
        kwargs["max_completion_tokens"] = model_cfg.get("max_tokens", 4000)
    else:
        kwargs["max_tokens"] = model_cfg.get("max_tokens", max_tokens)
        kwargs["temperature"] = 0
    if model_cfg.get("extra_body"):
        kwargs["extra_body"] = model_cfg["extra_body"]
    kwargs.update(model_cfg.get("extra", {}))
    delay = 5
    for attempt in range(8):
        try:
            r = client.chat.completions.create(**kwargs)
            text = clean(r.choices[0].message.content)
            u = r.usage
            tin, tout = getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0
            SPEND.add(model_cfg, tin, tout)
            return text, tin, tout
        except BudgetExceeded:
            raise
        except Exception as e:  # rate limits, timeouts, 5xx
            msg = str(e)
            if any(s in msg for s in ("401", "403", "invalid_api_key", "model_not_found", "404")):
                raise
            if attempt == 7:
                raise
            time.sleep(delay + random.random() * 2)
            delay = min(delay * 2, 90)


class JsonlStore:
    """Append-only results file, so a stopped run resumes where it left off."""

    def __init__(self, name, key_fields):
        self.path = RESULTS / name
        self.key_fields = key_fields
        self.lock = threading.Lock()
        self.rows = {}
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    self.rows[self.key(row)] = row

    def key(self, row):
        return tuple(row[k] for k in self.key_fields)

    def has(self, **kw):
        return tuple(kw[k] for k in self.key_fields) in self.rows

    def get(self, **kw):
        return self.rows.get(tuple(kw[k] for k in self.key_fields))

    def add(self, row):
        with self.lock:
            self.rows[self.key(row)] = row
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
