#!/usr/bin/env python3
"""Run a bot match and give the terrorists a bomb site order every round.

Reads AI_EVENT json lines from the server output and answers with console
commands. The policy is a placeholder (alternating sites); an LLM call can
replace choose_site().
"""
import argparse
import json
import re
import subprocess
import threading
import time
from pathlib import Path

RUN_DIR = Path(__file__).resolve().parent / "run"

# Bomb site letters by approximate position, the map data has no letters.
SITE_LABELS = {"de_dust2": {"A": (1151, 2463), "B": (-1537, 2687)}}


def label_sites(event):
    """Map site number (1-based) to its letter, or to the number itself."""
    labels = {}
    for number, (x, y, _z) in enumerate(event["sites"], 1):
        known = SITE_LABELS.get(event["map"], {})
        near = [k for k, (kx, ky) in known.items() if abs(kx - x) + abs(ky - y) < 300]
        labels[number] = near[0] if near else str(number)
    return labels


def choose_site(event, round_number):
    """Placeholder policy: alternate between the sites."""
    return round_number % len(event["sites"]) + 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--map", default="de_dust2")
    ap.add_argument("--port", type=int, default=27100)
    ap.add_argument("--seconds", type=float, default=75)
    ap.add_argument("--switch-after", type=float, default=0,
                    help="change to the next site this many seconds into the round")
    args = ap.parse_args()

    server = subprocess.Popen(
        ["./xash3d", "-dedicated", "-game", "cstrike", "-dll", "dlls/yapb_arm64.dylib",
         "-ip", "127.0.0.1", "-noip6", "-port", str(args.port), "-nowriteconfig",
         "+sv_lan", "1", "+maxplayers", "12", "+log", "on", "+mp_logecho", "1",
         "+mp_freezetime", "0", "+mp_roundtime", "1.5", "+yb_quota", "10",
         "+yb_quota_mode", "normal", "+yb_join_after_player", "0",
         "+yb_ai_events", "1", "+map", args.map],
        cwd=RUN_DIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1)

    lock = threading.Lock()
    state = {"round": 0, "order": 0, "labels": {}}

    def send(command):
        with lock:
            try:
                server.stdin.write(command + "\n")
                server.stdin.flush()
            except (BrokenPipeError, ValueError):
                pass  # server is already gone

    def order(site, why):
        state["order"] = site
        send(f"yb_ai_site_t {site}")
        print(f"round {state['round']}: order {state['labels'][site]} ({why})", flush=True)

    def switch(round_number, count):
        if state["round"] == round_number:
            order(state["order"] % count + 1, "switch")

    stopper = threading.Timer(args.seconds, send, ["quit"])
    killer = threading.Timer(args.seconds + 15, server.kill)
    timers = [stopper, killer]
    for t in timers:
        t.daemon = True
        t.start()

    for line in server.stdout:
        win = re.search(r'triggered "(CTs_Win|Terrorists_Win|Target_Bombed|Bomb_Defused|Target_Saved)"', line)
        if win:
            print(f"round {state['round']}: result {win[1]}", flush=True)
        if "AI_EVENT " not in line:
            continue
        event = json.loads(line.split("AI_EVENT ", 1)[1])
        if event["event"] == "round_start":
            if not event["sites"]:
                continue
            state["round"] += 1
            state["labels"] = label_sites(event)
            order(choose_site(event, state["round"]), "round start")
            if args.switch_after:
                t = threading.Timer(args.switch_after, switch, [state["round"], len(event["sites"])])
                t.daemon = True
                t.start()
        else:
            hit = "ok" if event["site"] == state["order"] else "OTHER SITE"
            carrier = " with bomb" if event.get("c4") else ""
            print(f"round {state['round']}: {event['event']} {state['labels'][event['site']]}{carrier}: {hit}", flush=True)

    print(f"server exit code {server.wait()}", flush=True)


if __name__ == "__main__":
    main()
