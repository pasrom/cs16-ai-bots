#!/usr/bin/env python3
"""Run a bot match in which an LLM picks the terrorists' bomb site each round.

Reads AI_EVENT json lines from the game output and answers through rcon on
localhost. When the LLM fails or the request budget is used up, the bots decide
on their own.
"""
import argparse
import json
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RESULTS = {
    "Terrorists_Win": ("T", "CTs eliminated"),
    "Target_Bombed": ("T", "bomb exploded"),
    "CTs_Win": ("CT", "terrorists eliminated"),
    "Bomb_Defused": ("CT", "bomb defused"),
    "Target_Saved": ("CT", "time ran out"),
}
# Bomb site letters by approximate position, the map data has no letters.
SITE_LABELS = {"de_dust2": {"A": (1151, 2463), "B": (-1537, 2687)}}

SYSTEM_PROMPT = """You are the captain of the terrorist team in Counter-Strike 1.6.
At the start of every round you choose the one bomb site your whole team attacks.
Use the results of earlier rounds and avoid being predictable.
Answer with exactly one line of JSON and nothing else:
{"site": "<one of the offered sites>", "reason": "<at most 12 words>"}"""


def label_sites(event):
    """Map site number (1-based) to its letter, or to the number itself."""
    known = SITE_LABELS.get(event["map"], {})
    labels = {}
    for number, (x, y, _z) in enumerate(event["sites"], 1):
        near = [k for k, (kx, ky) in known.items() if abs(kx - x) + abs(ky - y) < 300]
        labels[number] = near[0] if near else str(number)
    return labels


def ask_claude(prompt, model, timeout):
    """Return the parsed answer. Runs without tools, settings or MCP servers."""
    with tempfile.TemporaryDirectory() as empty:
        done = subprocess.run(
            ["claude", "-p", prompt, "--model", model, "--tools", "", "--setting-sources", "",
             "--strict-mcp-config", "--no-session-persistence",
             "--system-prompt", SYSTEM_PROMPT, "--output-format", "json"],
            cwd=empty, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    reply = json.loads(done.stdout)
    if reply.get("is_error"):
        raise ValueError(str(reply.get("result"))[:200])
    return json.loads(re.search(r"\{.*\}", reply["result"], re.S)[0])


class Commander:
    def __init__(self, args):
        self.args = args
        self.password = secrets.token_hex(12)
        self.lock = threading.Lock()
        self.round = 0
        self.order = 0
        self.labels = {}
        self.history = []  # finished rounds
        self.current = None  # round being played
        self.requests = 0
        self.score = {"T": 0, "CT": 0}

    def say(self, text):
        print(f"round {self.round}: {text}", flush=True)

    def rcon(self, command):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"\xff\xff\xff\xff" + f"rcon {self.password} {command}\n".encode(),
                        ("127.0.0.1", self.args.port))

    def set_order(self, site):
        self.order = site
        self.rcon(f"yb_ai_site_t {site}")

    def prompt(self, event):
        team = [b for b in event["bots"] if b["team"] == "T"]
        enemies = sum(b["team"] == "CT" for b in event["bots"])
        lines = [f"Map: {event['map']}. Sites: {', '.join(self.labels.values())}.",
                 f"Score: terrorists {self.score['T']}, counter-terrorists {self.score['CT']}.",
                 f"Your bots: {len(team)}, money: {', '.join(str(b['money']) for b in team)}.",
                 f"Enemy bots: {enemies}.", "Earlier rounds, oldest first:"]
        lines += [f"- attacked {r['site']}, bomb {'planted' if r['planted'] else 'not planted'}, "
                  f"{r['winner']} won ({r['how']})" for r in self.history[-8:]] or ["- none"]
        return "\n".join(lines)

    def decide(self, event, round_number):
        started = time.monotonic()
        try:
            answer = ask_claude(self.prompt(event), self.args.model, self.args.timeout)
            site = next(n for n, label in self.labels.items() if label == str(answer["site"]).strip().upper())
        except Exception as error:  # any failure means: the bots decide
            self.say(f"no order, {type(error).__name__}: {str(error)[:120]}")
            return
        with self.lock:
            if self.round != round_number or self.current is None:
                print(f"round {round_number}: answer came too late", flush=True)
                return
            self.current["site"] = self.labels[site]
            self.set_order(site)
        self.say(f"ORDER {self.labels[site]} after {time.monotonic() - started:.1f}s: {answer.get('reason', '')}")

    def on_round_start(self, event):
        if not event["sites"]:
            return
        with self.lock:
            self.round += 1
            self.labels = label_sites(event)
            self.current = {"site": "no order", "planted": False}
            self.set_order(0)
            if self.args.max_requests and self.requests >= self.args.max_requests:
                self.say("request budget used up, bots decide")
                return
            if not any(b["team"] == "T" for b in event["bots"]):
                return
            self.requests += 1
        threading.Thread(target=self.decide, args=(event, self.round), daemon=True).start()

    def on_line(self, line):
        if "AI_EVENT {" in line:
            event = json.loads(line.split("AI_EVENT ", 1)[1])
            kind = event["event"]
            if kind == "round_start":
                self.on_round_start(event)
            elif self.current:
                self.current["planted"] |= kind == "bomb_planted"
                hit = "no order" if not self.order else "ok" if event["site"] == self.order else "OTHER SITE"
                carrier = " with bomb" if event.get("c4") else ""
                self.say(f"{kind} {self.labels[event['site']]}{carrier}: {hit}")
            return
        won = re.search(r'triggered "(%s)"' % "|".join(RESULTS), line)
        if won and self.current:
            with self.lock:
                winner, how = RESULTS[won[1]]
                self.score[winner] += 1
                self.history.append({**self.current, "winner": winner, "how": how})
                self.current = None
            self.say(f"RESULT {winner} won, {how} (T {self.score['T']} : {self.score['CT']} CT)")

    def command_line(self):
        a = self.args
        common = ["./xash3d", "-game", "cstrike", "-dll", "dlls/yapb_arm64.dylib", "-dev", "1",
                  "-ip", "127.0.0.1", "-noip6", "-port", str(a.port),
                  "+sv_lan", "1", "+maxplayers", "12", "+rcon_password", self.password,
                  "+log", "on", "+mp_logecho", "1", "+yb_join_after_player", "0",
                  "+yb_quota_mode", "normal", "+yb_ai_events", "1", "+mp_show_damage", "1"]
        if a.play:
            mode = ["-windowed", "-width", "1600", "-height", "900", "-console",
                    "+yb_quota", "9", "+yb_difficulty", str(a.difficulty), "+mp_freezetime", "4"]
        else:
            mode = ["-dedicated", "-nowriteconfig", "+yb_quota", "10",
                    "+mp_freezetime", "0", "+mp_roundtime", "1.5"]
        return common + mode + ["+map", a.map]

    def run(self):
        game = subprocess.Popen(self.command_line(), cwd=ROOT / ("play" if self.args.play else "run"),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", bufsize=1)
        if self.args.seconds:
            for delay, action in ((self.args.seconds, lambda: self.rcon("quit")), (self.args.seconds + 15, game.kill)):
                timer = threading.Timer(delay, action)
                timer.daemon = True
                timer.start()
        for line in game.stdout:
            self.on_line(line)
        print(f"game exit code {game.wait()}, requests {self.requests}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--map", default="de_dust2")
    ap.add_argument("--port", type=int, default=27100)
    ap.add_argument("--play", action="store_true", help="open the game window and join the match")
    ap.add_argument("--difficulty", type=int, default=1, help="bot skill 0-4, with --play")
    ap.add_argument("--seconds", type=float, default=0, help="stop after this time, 0 runs until quit")
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--timeout", type=float, default=20, help="seconds to wait for an answer")
    ap.add_argument("--max-requests", type=int, default=0, help="LLM requests per run, 0 is unlimited")
    Commander(ap.parse_args()).run()


if __name__ == "__main__":
    main()
