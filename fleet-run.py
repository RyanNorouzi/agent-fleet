#!/usr/bin/env python3
"""Headless, durable Claude Fleet run: split a goal into N tasks and run N agents
in parallel, each streaming to its own file. Survives reboots/closed windows.

Usage:  python fleet-run.py "<goal>" [N] [repo]
"""
import sys, os, json, subprocess, threading, datetime, uuid, importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("cf", str(HERE / "claude-fleet.py"))
cf = importlib.util.module_from_spec(spec); sys.modules["cf"] = cf; spec.loader.exec_module(cf)

GOAL = sys.argv[1] if len(sys.argv) > 1 else "Summarise this project and suggest the next improvement."
N = int(sys.argv[2]) if len(sys.argv) > 2 else 4
REPO = sys.argv[3] if len(sys.argv) > 3 else os.getcwd()


def clean_env(model: str = "") -> dict:
    env = cf.child_env(model)
    for k in list(env):
        if k.startswith("CLAUDE_CODE") or k in ("CLAUDECODE", "CLAUDE_PID"):
            env.pop(k, None)
    return env


run_dir = HERE / "fleet-runs" / (datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S") + "-research")
run_dir.mkdir(parents=True, exist_ok=True)
print("RUN_DIR " + str(run_dir), flush=True)
status = open(run_dir / "_status.txt", "a", encoding="utf-8")
def L(*a):
    s = " ".join(str(x) for x in a)
    print(s, flush=True); status.write(s + "\n"); status.flush()

L(f"started {datetime.datetime.now():%Y-%m-%d %H:%M:%S}")
L(f"goal: {GOAL}")

# ---- split ----
split_prompt = (
    f"You are the orchestrator of a {N}-agent Claude Code fleet. Each agent runs ALONE, in "
    f"parallel, with NO shared memory and sees only its own instruction.\n\n"
    f"USER GOAL:\n<<<\n{GOAL}\n>>>\n\n"
    f"Break the goal into {N} distinct, non-overlapping subtasks that together fully accomplish "
    f"it (use fewer only if it genuinely cannot be divided that far). Each subtask MUST be a "
    f"complete standalone instruction that names its specific focus, carries enough context to "
    f"act on without seeing the others, states what NOT to cover (the other agents' areas), and "
    f"ends with 'Report your findings concisely.'\n\n"
    f"Output ONLY a JSON array of strings. No markdown, no commentary.\n"
    f'Example: ["Research ... . Report your findings concisely.", "..."]'
)
tasks = []
try:
    res = subprocess.run([cf.claude_exe(), "-p", split_prompt, "--output-format", "json",
                          "--dangerously-skip-permissions"],
                         cwd=REPO, env=clean_env(), capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=300)
    raw = cf._result_text(json.loads(res.stdout or "null"))
    s, e = raw.find("["), raw.rfind("]")
    if s != -1 and e != -1:
        tasks = [str(t) for t in json.loads(raw[s:e + 1]) if str(t).strip()]
except Exception as ex:
    L(f"split failed: {ex}")
if not tasks:
    tasks = [GOAL]
tasks = tasks[:N]
L(f"split into {len(tasks)} task(s)")
(run_dir / "run.md").write_text(
    f"# Fleet research — {datetime.datetime.now():%Y-%m-%d %H:%M}\n\n## Goal\n{GOAL}\n\n## Plan\n"
    + "\n".join(f"{i}. {t}" for i, t in enumerate(tasks, 1)) + "\n", encoding="utf-8")


def run_agent(i: int, task: str) -> None:
    out = open(run_dir / f"agent{i}.md", "a", encoding="utf-8")
    out.write(f"# agent {i} · {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n\n**Task:** {task}\n\n")
    out.flush()
    args = [cf.claude_exe(), "-p", task, "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", "--dangerously-skip-permissions",
            "--session-id", str(uuid.uuid4())]
    try:
        proc = subprocess.Popen(args, cwd=REPO, env=clean_env(), text=True, bufsize=1,
                                encoding="utf-8", errors="replace",
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as ex:
        out.write(f"\n_failed to start: {ex}_\n"); out.close(); L(f"agent {i} spawn error"); return
    got = False
    for line in proc.stdout:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("type")
        if t == "stream_event":
            ev = o.get("event", {})
            if ev.get("type") == "content_block_delta":
                d = ev.get("delta", {})
                if d.get("type") == "text_delta" and d.get("text"):
                    out.write(d["text"]); out.flush(); got = True
            elif ev.get("type") == "content_block_start":
                cb = ev.get("content_block", {})
                if cb.get("type") == "tool_use" and cb.get("name"):
                    out.write(f"\n\n`⚙ {cb['name']}`\n\n"); out.flush()
        elif t == "assistant" and not got:
            for b in o.get("message", {}).get("content", []):
                if b.get("type") == "text" and b.get("text"):
                    out.write(b["text"]); out.flush()
        elif t == "result":
            out.write("\n\n---\n\n## Result\n\n" + (o.get("result") or "") + "\n")
            out.close(); L(f"agent {i} DONE"); return
    out.write("\n\n---\n_(ended without a result — may have been interrupted)_\n")
    out.close(); L(f"agent {i} ended (no result)")


threads = [threading.Thread(target=run_agent, args=(i + 1, t)) for i, t in enumerate(tasks)]
for th in threads:
    th.start()
for th in threads:
    th.join()
L(f"ALL DONE -> {run_dir}")
