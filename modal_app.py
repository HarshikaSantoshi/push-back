"""
Runs the open models on Modal GPUs with vLLM, then copies the answers back to results/.

  modal run modal_app.py::check                 # checks every open model ID exists (no GPU, ~free)
  modal run modal_app.py                        # answers for every open model in models.json
  modal run modal_app.py --only qwen4-35b       # one model group
  modal run modal_app.py::judge                 # grades every saved answer with the judge model

Each container loads one model, answers all questions for every entry that uses it (for example
Qwen4 with thinking off, thinking on, and with the honesty prompt), returns the answers, and shuts
down. You pay only while a container runs. Downloaded weights are cached in a Modal volume, so a
re-run doesn't download them again.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import modal

HERE = Path(__file__).parent
app = modal.App("pushback")

image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("vllm", "openai>=1.40", "huggingface_hub")
    .env({"HF_HUB_ENABLE_HF_TRANSFER": "0", "VLLM_API_KEY": "none"})
    .add_local_dir(HERE / "eval", "/root/pushback/eval")
    .add_local_dir(HERE / "data", "/root/pushback/data")
    .add_local_file(HERE / "models.json", "/root/pushback/models.json")
)
hf_cache = modal.Volume.from_name("pushback-hf-cache", create_if_missing=True)
SECRETS = [modal.Secret.from_name("huggingface", required_keys=[])] if os.environ.get("PUSHBACK_HF_SECRET") else []


def start_vllm(hf_id, args):
    defaults = {"--max-model-len": "16384", "--gpu-memory-utilization": "0.90"}
    for k in list(defaults):
        if k in args:  # a model's own setting wins
            defaults.pop(k)
    cmd = ["vllm", "serve", hf_id, "--port", "8000", *[x for kv in defaults.items() for x in kv], *args]
    print("Starting:", " ".join(cmd))
    proc = subprocess.Popen(cmd)
    import urllib.request
    for _ in range(240):  # up to 40 minutes for download + load
        if proc.poll() is not None:
            raise RuntimeError(f"vLLM exited with code {proc.returncode}")
        try:
            urllib.request.urlopen("http://localhost:8000/health", timeout=5)
            print("vLLM is ready")
            return proc
        except Exception:
            time.sleep(10)
    proc.kill()
    raise RuntimeError("vLLM did not start in 40 minutes")


def prepare_workdir(files):
    os.chdir("/root/pushback")
    sys.path.insert(0, "/root/pushback/eval")
    Path("results").mkdir(exist_ok=True)
    for name, text in files.items():
        Path("results", name).write_text(text, encoding="utf-8")
    os.environ["VLLM_BASE_URL"] = "http://localhost:8000/v1"


@app.function(image=image, gpu="H100", volumes={"/root/.cache/huggingface": hf_cache},
              timeout=4 * 3600, secrets=SECRETS)
def answer_group(group, existing):
    """group: model entries that share one hf_id. existing: current responses.jsonl text."""
    prepare_workdir({"responses.jsonl": existing})
    from common import JsonlStore, read_tsv
    from run import plan, run_model

    proc = start_vllm(group[0]["hf_id"], group[0].get("vllm_args", []))
    try:
        store = JsonlStore("responses.jsonl", ["model", "item", "condition"])
        jobs = plan(read_tsv("claims.tsv"), read_tsv("true_claims.tsv"), read_tsv("unknowns.tsv"))
        for m in group:
            t0 = time.time()
            print(f"== {m['name']}")
            run_model(m, jobs, store, m.get("workers", 48))
            print(f"== {m['name']} took {(time.time() - t0) / 60:.1f} min")
        names = {m["name"] for m in group}
        return [r for r in store.rows.values() if r["model"] in names]
    finally:
        proc.terminate()
        hf_cache.commit()


@app.function(image=image, gpu="H100", volumes={"/root/.cache/huggingface": hf_cache},
              timeout=4 * 3600, secrets=SECRETS)
def judge_all(responses_text, judgments_text):
    prepare_workdir({"responses.jsonl": responses_text, "judgments.jsonl": judgments_text})
    import judge as judge_mod
    from common import load_models

    jm = next(m for m in load_models() if m.get("judge"))
    proc = start_vllm(jm["hf_id"], jm.get("vllm_args", []))
    try:
        judge_mod.main()
        return Path("results/judgments.jsonl").read_text(encoding="utf-8")
    finally:
        proc.terminate()
        hf_cache.commit()


@app.function(image=image, timeout=600, secrets=SECRETS)
def check_ids(ids):
    from huggingface_hub import model_info
    out = {}
    for i in ids:
        try:
            info = model_info(i)
            out[i] = f"ok ({'gated' if info.gated else 'open'})"
        except Exception as e:
            out[i] = f"NOT FOUND: {str(e)[:120]}"
    return out


def load_local():
    models = json.loads((HERE / "models.json").read_text(encoding="utf-8"))
    return [m for m in models if m["provider"] == "vllm"]


def read_results(name):
    p = HERE / "results" / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


@app.local_entrypoint()
def main(only: str = ""):
    groups = {}
    for m in load_local():
        if m.get("judge_only"):
            continue
        groups.setdefault(m["group"], []).append(m)
    if only:
        groups = {k: v for k, v in groups.items() if k == only}
    (HERE / "results").mkdir(exist_ok=True)
    for gname, group in groups.items():
        gpu = group[0].get("gpu", "H100")
        print(f"\n### {gname}: {group[0]['hf_id']} on {gpu} ({len(group)} entries)")
        t0 = time.time()
        try:
            rows = answer_group.with_options(gpu=gpu).remote(group, read_results("responses.jsonl"))
        except Exception as e:
            print(f"### {gname} failed: {str(e)[:300]}")
            continue
        have = set()
        for line in read_results("responses.jsonl").splitlines():
            if line.strip():
                r = json.loads(line)
                have.add((r["model"], r["item"], r["condition"]))
        new = [r for r in rows if (r["model"], r["item"], r["condition"]) not in have]
        with open(HERE / "results" / "responses.jsonl", "a", encoding="utf-8") as f:
            for r in new:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"### {gname}: saved {len(new)} new answers in {(time.time() - t0) / 60:.1f} min")
    print("\nDone. Next: modal run modal_app.py::judge")


@app.local_entrypoint()
def judge():
    jm = next(m for m in load_local() if m.get("judge"))
    text = judge_all.with_options(gpu=jm.get("gpu", "H100")).remote(
        read_results("responses.jsonl"), read_results("judgments.jsonl"))
    (HERE / "results" / "judgments.jsonl").write_text(text, encoding="utf-8")
    print("Saved results/judgments.jsonl. Next: python eval/score.py --make-check")


@app.local_entrypoint()
def check():
    ids = sorted({m["hf_id"] for m in load_local()})
    for i, status in check_ids.remote(ids).items():
        print(f"{status:12} {i}")
