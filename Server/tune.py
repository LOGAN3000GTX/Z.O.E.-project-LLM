#!/usr/bin/env python3
"""
Speed tuner for ACE-AI on Raspberry Pi 5.

Asks real test questions (tuning/questions.json), measures how long every answer takes,
checks the answers are still correct, and finds the fastest settings that meet the target
(default: whole answer in <= 10 s).

  python3 tune.py                   quick: test the llama-server that is already running, 3 presets
  python3 tune.py --sweep           full: start llama-server for every model in ~/models x threads
  python3 tune.py --sweep --apply   ...and save the winner to tuning.env
                                    (start_server.sh and ace_agent.py read it automatically)
  python3 tune.py --backend claude  measure the Claude backend for comparison

Results: tuning/results.md (table for your report) and tuning/results.json (all answers).
Stop the always-on service before --sweep, so two models don't fight for RAM/CPU:
  sudo systemctl stop ace-llm
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ace_agent as A  # noqa: E402

PRESETS = {
    # name:      notes per question, notes word budget, max answer tokens
    "balanced": {"top_k": 3, "max_note_words": 220, "max_tokens": 200},
    "fast":     {"top_k": 2, "max_note_words": 140, "max_tokens": 120},
    "fastest":  {"top_k": 1, "max_note_words": 90, "max_tokens": 80},
}


def throttled() -> str:
    if not shutil.which("vcgencmd"):
        return "n/a"
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5).stdout
        temp = subprocess.run(["vcgencmd", "measure_temp"], capture_output=True, text=True, timeout=5).stdout
        return f"{out.strip()} {temp.strip()}"
    except Exception:
        return "n/a"


def run_questions(agent: A.AceAgent, questions: list[dict], repeats: int) -> list[dict]:
    rows = []
    for _ in range(repeats):
        for item in questions:
            answer = "".join(agent.ask_stream(item["q"], use_history=False)).strip()
            last = dict(agent.last)
            expect = item.get("expect") or []
            ok = any(k.lower() in answer.lower() for k in expect) if expect else True
            rows.append({
                "q": item["q"], "answer": answer, "ok": ok, "route": last.get("route"),
                "ttft_ms": last.get("ttft_ms", 0), "total_ms": last.get("total_ms", 0),
                "tokens_per_s": last.get("tokens_per_s"), "prompt_tokens": last.get("prompt_tokens"),
            })
            mark = "ok " if ok else "BAD"
            print(f"   {mark} {last.get('total_ms', 0) / 1000:5.1f}s  {item['q'][:48]:<48} -> {answer[:60]}")
    return rows


def summarize(rows: list[dict], target_s: float) -> dict:
    totals = [r["total_ms"] / 1000 for r in rows]
    llm = [r for r in rows if r["route"] == "llm"]
    ttfts = [r["ttft_ms"] / 1000 for r in llm] or [0.0]
    speeds = [r["tokens_per_s"] for r in llm if r.get("tokens_per_s")] or [0.0]
    return {
        "median_ttft_s": round(statistics.median(ttfts), 2),
        "median_total_s": round(statistics.median(totals), 2),
        "max_total_s": round(max(totals), 2),
        "tokens_per_s": round(statistics.median(speeds), 1),
        "correct": f"{sum(r['ok'] for r in rows)}/{len(rows)}",
        "correct_ratio": sum(r["ok"] for r in rows) / len(rows),
        "meets_target": max(totals) <= target_s,
    }


def make_agent(client, preset: dict, backend: str) -> A.AceAgent:
    if backend == "claude":
        return A.AceAgent(client=client, cache_path=None, strict=False,
                          system_prompt=A.CLAUDE_SYSTEM_PROMPT, kb_mode="full", **preset)
    return A.AceAgent(client=client, cache_path=None, strict=True, **preset)


def start_llama(bin_path: str, model: Path, threads: int, port: int, ctx: int, log_path: Path):
    args = [bin_path, "-m", str(model), "--host", "127.0.0.1", "--port", str(port),
            "-t", str(threads), "-c", str(ctx), "-np", "1",
            "--cache-reuse", "256", "--reasoning-budget", "0", "--jinja"]
    log = open(log_path, "ab")
    proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)
    client = A.LlamaClient(f"http://127.0.0.1:{port}")
    end = time.time() + 300
    while time.time() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"llama-server exited (code {proc.returncode}); see {log_path}")
        if client.healthy():
            return proc, client
        time.sleep(1)
    proc.terminate()
    raise RuntimeError(f"llama-server did not become ready in 300 s; see {log_path}")


def stop(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()


def pick_best(cases: list[dict]) -> dict | None:
    if not cases:
        return None
    ok = [c for c in cases if c["summary"]["meets_target"]]
    pool = ok or cases
    # most correct first; then fastest worst-case answer
    return sorted(pool, key=lambda c: (-c["summary"]["correct_ratio"], c["summary"]["max_total_s"]))[0]


def write_report(cases, best, target_s, path_md: Path, path_json: Path, note: str):
    lines = [
        f"# ACE-AI speed test - {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"Target: whole answer in <= {target_s:g} s. {note}",
        "",
        "| model | threads | preset | first word (median) | answer (median) | answer (max) | tok/s | correct | target |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for c in cases:
        s = c["summary"]
        star = " **(best)**" if c is best else ""
        lines.append(
            f"| {c['model']} | {c['threads']} | {c['preset']}{star} | {s['median_ttft_s']} s | "
            f"{s['median_total_s']} s | {s['max_total_s']} s | {s['tokens_per_s']} | {s['correct']} | "
            f"{'yes' if s['meets_target'] else 'NO'} |")
    lines += ["", f"Throttling / temperature after test: `{throttled()}` (0x0 = never throttled)", ""]
    path_md.write_text("\n".join(lines), encoding="utf-8")
    path_json.write_text(json.dumps(cases, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n" + "\n".join(lines))


def apply(best: dict, sweep: bool):
    keys = {
        "ACE_TOP_K": best["settings"]["top_k"],
        "ACE_MAX_NOTE_WORDS": best["settings"]["max_note_words"],
        "ACE_MAX_TOKENS": best["settings"]["max_tokens"],
    }
    if sweep:
        keys = {"MODEL_PATH": best["model_path"], "THREADS": best["threads"], **keys}
    body = [f"# written by tune.py {datetime.now():%Y-%m-%d %H:%M}: "
            f"{best['model']} / {best['threads']} threads / preset {best['preset']}"]
    body += [f"{k}={v}" for k, v in keys.items()]
    (HERE / "tuning.env").write_text("\n".join(body) + "\n", encoding="utf-8")
    print(f"\nSaved to {HERE / 'tuning.env'}:")
    print("\n".join(body))
    if sweep:
        print("Restart the server to use it:  sudo systemctl restart ace-llm   (or ./start_server.sh)")


def main():
    ap = argparse.ArgumentParser(description="Find the fastest ACE-AI settings on this Pi")
    ap.add_argument("--target", type=float, default=10.0, help="max seconds for a whole answer")
    ap.add_argument("--backend", choices=["llama", "claude"], default="llama")
    ap.add_argument("--server", default="http://127.0.0.1:8080", help="running llama-server (quick mode)")
    ap.add_argument("--sweep", action="store_true", help="start llama-server for each model / thread count")
    ap.add_argument("--models-dir", default=str(Path.home() / "models"))
    ap.add_argument("--threads", default="4", help="comma list for --sweep, e.g. 3,4")
    ap.add_argument("--presets", default="balanced,fast,fastest")
    ap.add_argument("--llama-bin", default=str(Path.home() / "llama.cpp" / "build" / "bin" / "llama-server"))
    ap.add_argument("--port", type=int, default=8099, help="port used by --sweep servers")
    ap.add_argument("--ctx", type=int, default=2048)
    ap.add_argument("--repeats", type=int, default=1, help="ask every question N times")
    ap.add_argument("--questions", default=str(HERE / "tuning" / "questions.json"))
    ap.add_argument("--apply", action="store_true", help="save the best settings to tuning.env")
    a = ap.parse_args()

    A.load_env_file(Path.home() / ".config" / "ace-ai" / "env", HERE / ".env")
    questions = json.loads(Path(a.questions).read_text(encoding="utf-8"))
    presets = [p.strip() for p in a.presets.split(",") if p.strip()]
    out_dir = HERE / "tuning"
    out_dir.mkdir(exist_ok=True)
    cases: list[dict] = []

    def run_case(client, model_label, model_path, threads, preset_name):
        print(f"\n== {model_label} | threads {threads} | preset {preset_name}")
        agent = make_agent(client, PRESETS[preset_name], a.backend)
        agent.warmup()
        rows = run_questions(agent, questions, a.repeats)
        cases.append({"model": model_label, "model_path": model_path, "threads": threads,
                      "preset": preset_name, "settings": PRESETS[preset_name],
                      "summary": summarize(rows, a.target), "rows": rows})

    if a.backend == "claude":
        client = A.ClaudeClient(model=os.environ.get("ACE_CLAUDE_MODEL", "claude-haiku-5-5"))
        client.wait_until_ready(30)
        run_case(client, client.model, "", "-", "balanced")
        note = "Backend: Claude API (time includes your internet connection)."
    elif not a.sweep:
        client = A.LlamaClient(a.server)
        if not client.wait_until_ready(30):
            sys.exit(f"No llama-server at {a.server}. Start ./start_server.sh, or use --sweep.")
        for p in presets:
            run_case(client, client.model_name(), "", "(running)", p)
        note = "Quick mode: the already-running llama-server, only agent settings changed."
    else:
        models = sorted({m.resolve() for m in Path(a.models_dir).glob("*.gguf")})
        if not models:
            sys.exit(f"No .gguf models in {a.models_dir}. Run ./setup.sh first.")
        if A.LlamaClient("http://127.0.0.1:8080").healthy():
            print("[warning] another llama-server is running on :8080 - results will be slower. "
                  "Stop it: sudo systemctl stop ace-llm")
        log_path = out_dir / "llama-server.log"
        for model in models:
            for threads in [int(t) for t in a.threads.split(",")]:
                proc = None
                try:
                    proc, client = start_llama(a.llama_bin, model, threads, a.port, a.ctx, log_path)
                    for p in presets:
                        run_case(client, model.name, str(model), threads, p)
                except RuntimeError as e:
                    print(f"[skip] {model.name} / {threads} threads: {e}")
                finally:
                    stop(proc)
        note = "Full sweep: every model and thread count was started fresh."

    best = pick_best(cases)
    write_report(cases, best, a.target, out_dir / "results.md", out_dir / "results.json", note)
    if not best:
        return
    s = best["summary"]
    if s["meets_target"]:
        print(f"\nBEST: {best['model']} / {best['threads']} threads / preset '{best['preset']}' -> "
              f"answers in {s['median_total_s']} s (max {s['max_total_s']} s), correct {s['correct']}")
    else:
        print(f"\nTarget {a.target:g} s NOT met. Closest: {best['model']} / preset '{best['preset']}' "
              f"(max {s['max_total_s']} s). Try a smaller model, fewer notes, shorter answers, better cooling.")
    if a.apply and a.backend == "llama":
        apply(best, a.sweep)
    elif a.backend == "llama":
        print("Run again with --apply to save these settings.")


if __name__ == "__main__":
    main()
