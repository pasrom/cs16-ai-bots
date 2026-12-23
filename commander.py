#!/usr/bin/env python3
"""Run a bot match in which each team is led by its own LLM captain.

Reads AI_EVENT json lines from the game output and answers through rcon on
localhost. When the LLM fails or the request budget is used up, the bots decide
on their own.
"""
import argparse
import json
import random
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

PROMPTS = {"T": """You are the captain of the terrorist team in Counter-Strike 1.6.
At the start of every round you give your whole team one plan.
site: the bomb site you really want to take.
tactic:
- rush: full speed, no stops, hits before the defence is set up
- slow: walk quietly after leaving the spawn, takes much longer
- fake: head for the other site first, then turn to your site after a few seconds
- default: no special pace
buy: "buy" or "save". Saving means no purchases at all, only pistols. It pays off when most
of the team cannot afford a rifle (about 2500 plus armour) and would be able to next round.
In the first round everyone has 800, buy there.
Learn from earlier rounds: repeat what works, drop what fails. Alternating sites every round is
predictable, so attacking the same site twice in a row is often right. Use the dice roll to
break ties instead of defaulting to a switch.
Answer with exactly one line of JSON and nothing else:
{"site": "<one of the offered sites>", "tactic": "rush|slow|fake|default", "buy": "buy|save", "reason": "<at most 12 words>"}""",
"CT": """You are the captain of the counter-terrorist team in Counter-Strike 1.6.
At the start of every round you spread your bots over the bomb sites. They camp at their site
and only leave it once the bomb is planted.
defenders: number of bots per site, together exactly your number of bots.
buy: "buy" or "save". Saving means no purchases at all, only pistols. It pays off when most
of the team cannot afford a rifle (about 3000 plus armour) and would be able to next round.
In the first round everyone has 800, buy there.
Look for patterns in the attacks of earlier rounds and stack the site you expect, but an empty
site is a gift to the enemy. Use the dice roll to break ties and to stay unpredictable.
Answer with exactly one line of JSON and nothing else:
{"defenders": {"<site>": <number>, "<site>": <number>}, "buy": "buy|save", "reason": "<at most 12 words>"}"""}
PACE = {"default": 0, "fake": 0, "rush": 1, "slow": 2}
BUY = {"buy": 1, "save": 2, "own": 3}
FAKE_SECONDS = 9  # time spent running towards the wrong site


def label_sites(event):
    """Map site number (1-based) to its letter, or to the number itself."""
    known = SITE_LABELS.get(event["map"], {})
    labels = {}
    for number, (x, y, _z) in enumerate(event["sites"], 1):
        near = [k for k, (kx, ky) in known.items() if abs(kx - x) + abs(ky - y) < 300]
        labels[number] = near[0] if near else str(number)
    return labels


def ask_claude(system, prompt, model, timeout):
    """Return the parsed answer. Runs without tools, settings or MCP servers."""
    with tempfile.TemporaryDirectory() as empty:
        done = subprocess.run(
            ["claude", "-p", prompt, "--model", model, "--tools", "", "--setting-sources", "",
             "--strict-mcp-config", "--no-session-persistence",
             "--system-prompt", system, "--output-format", "json"],
            cwd=empty, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    reply = json.loads(done.stdout)
    if reply.get("is_error"):
        raise ValueError(str(reply.get("result"))[:200])
    return json.loads(re.search(r"\{.*\}", reply["result"], re.S)[0])


class Commander:
    def __init__(self, args):
        self.args = args
        self.freezetime = args.freezetime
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

    def prompt(self, event, team):
        own = [b for b in event["bots"] if b["team"] == team]
        lines = [f"Map: {event['map']}. Sites: {', '.join(self.labels.values())}.",
                 f"Score: terrorists {self.score['T']}, counter-terrorists {self.score['CT']}.",
                 f"Your bots: {len(own)}, money: {', '.join(str(b['money']) for b in own)}.",
                 f"Enemy bots: {len(event['bots']) - len(own)}. Dice roll: {random.randint(1, 100)}.",
                 "Earlier rounds, oldest first:"]
        for r in self.history[-8:]:
            # each captain knows the own plan and only what could be seen of the enemy
            plan = r[team] or "no order"
            seen = f", enemy attacked {r['attacked'] or 'neither site'}" if team == "CT" else ""
            lines.append(f"- {plan}{seen}, bomb {'planted' if r['planted'] else 'not planted'}, "
                         f"{r['winner']} won ({r['how']})")
        if not self.history:
            lines.append("- none")
        return "\n".join(lines)

    def decide(self, team, event, round_number):
        started = time.monotonic()
        try:
            answer = self.args.force.get(team) or ask_claude(
                PROMPTS[team], self.prompt(event, team), self.args.model, self.args.timeout)
            buy = str(answer["buy"]).lower()
            purchase = BUY[buy]
            if team == "T":
                site = next(n for n, label in self.labels.items() if label == str(answer["site"]).strip().upper())
                tactic = str(answer["tactic"]).lower()
                pace = PACE[tactic]
                plan = f"{tactic} {self.labels[site]}, {buy}"
            else:
                bots = sum(b["team"] == "CT" for b in event["bots"])
                first = min(max(int(answer["defenders"][self.labels[1]]), 0), bots)
                plan = f"{first} on {self.labels[1]} and {bots - first} on {self.labels[2]}, {buy}"
        except Exception as error:  # any failure means: the bots decide
            self.say(f"{team} no order, {type(error).__name__}: {str(error)[:120]}")
            self.rcon(f"yb_ai_buy_{team.lower()} {BUY['own']}")
            return
        faking = False
        with self.lock:
            if self.round != round_number or self.current is None:
                print(f"round {round_number}: {team} answer came too late", flush=True)
                return
            self.current[team] = plan
            self.rcon(f"yb_ai_buy_{team.lower()} {purchase}")
            if team == "T":
                self.rcon(f"yb_ai_pace_t {pace}")
                faking = tactic == "fake" and len(self.labels) > 1
                self.set_order(site % len(self.labels) + 1 if faking else site)
            else:
                self.rcon(f"yb_ai_hold_ct {first}")
        self.say(f"{team} ORDER {plan}, after {time.monotonic() - started:.1f}s: {answer.get('reason', '')}")
        if faking:
            time.sleep(max(0, self.freezetime - (time.monotonic() - started)) + FAKE_SECONDS)
            with self.lock:
                if self.round == round_number and self.current and not self.current["planted"]:
                    self.set_order(site)
                    self.say(f"T fake over, turning to {self.labels[site]}")

    def on_round_start(self, event):
        if not event["sites"]:
            return
        with self.lock:
            self.round += 1
            self.labels = label_sites(event)
            self.current = {"T": "", "CT": "", "attacked": "", "planted": False}
            self.set_order(0)
            self.rcon("yb_ai_pace_t 0")
            self.rcon("yb_ai_hold_ct -1")
            for team in ("T", "CT"):
                led = self.args.ai in (team, "both") and any(b["team"] == team for b in event["bots"])
                if team == "CT" and len(self.labels) != 2:
                    led = False
                if led and self.args.max_requests and self.requests >= self.args.max_requests:
                    self.say("request budget used up, bots decide")
                    led = False
                if not led:
                    self.rcon(f"yb_ai_buy_{team.lower()} {BUY['own']}")
                    continue
                self.requests += team not in self.args.force
                threading.Thread(target=self.decide, args=(team, event, self.round), daemon=True).start()

    def on_line(self, line):
        if "AI_EVENT {" in line:
            event = json.loads(line.split("AI_EVENT ", 1)[1])
            kind = event["event"]
            if kind == "round_start":
                self.on_round_start(event)
            elif kind == "loadout":
                self.say(f"{event['team']} loadout: {event['primaries']} of {event['alive']} with primary weapon, money left {event['money']}")
            elif kind == "defence":
                near = ", ".join(f"{n} near {self.labels[i]}" for i, n in enumerate(event["near"], 1) if i in self.labels)
                self.say(f"CT defence at 20s: {near}, {event['alive']} alive")
            elif self.current:
                if kind == "bomb_planted" or not self.current["attacked"]:
                    self.current["attacked"] = self.labels[event["site"]]
                self.current["planted"] |= kind == "bomb_planted"
                hit = "no order" if not self.order else "ok" if event["site"] == self.order else "OTHER SITE"
                after = f" at {event['time']}s" if "time" in event else ""
                carrier = " with bomb" if event.get("c4") else ""
                self.say(f"{kind} {self.labels[event['site']]}{carrier}{after}: {hit}")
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
                    "+yb_quota", "9", "+yb_difficulty", str(a.difficulty), "+mp_freezetime", str(self.freezetime)]
        else:
            mode = ["-dedicated", "-nowriteconfig", "+yb_quota", "10",
                    "+mp_freezetime", str(self.freezetime), "+mp_roundtime", "1.5"]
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
    ap.add_argument("--freezetime", type=int, default=6, help="seconds before a round goes live")
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--timeout", type=float, default=20, help="seconds to wait for an answer")
    ap.add_argument("--max-requests", type=int, default=0, help="LLM requests per run, 0 is unlimited")
    ap.add_argument("--ai", choices=["both", "T", "CT", "none"], default="both", help="teams led by an LLM")
    ap.add_argument("--force", type=json.loads, metavar="JSON", default={},
                    help='fixed plans instead of the LLM, e.g. \'{"T":{"site":"B","tactic":"slow","buy":"buy"},'
                         '"CT":{"defenders":{"A":1,"B":4},"buy":"save"}}\'')
    Commander(ap.parse_args()).run()


if __name__ == "__main__":
    main()
