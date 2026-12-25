#!/usr/bin/env python3
"""Run a bot match in which each team is led by a captain.

A captain is an LLM, a learned policy file or a fixed plan. It plans the next
round as soon as the previous one is over, so the orders are ready when the round
starts. Events are read from the game output, orders go through rcon on localhost.
Without a plan the bots decide on their own.
"""
import argparse
import json
import os
import random
import re
import secrets
import socket
import subprocess
import sys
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
WIN_MONEY = {"CTs eliminated": 3250, "bomb exploded": 3500, "terrorists eliminated": 3250,
             "bomb defused": 3250, "time ran out": 3250}
# Bomb site letters by approximate position, the map data has no letters.
SITE_LABELS = {"de_dust2": {"A": (1151, 2463), "B": (-1537, 2687)}}

ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Anchored to the line start, chat lines carry the player name there.
EVENT = re.compile(r"^\[\d\d:\d\d:\d\d\] AI_EVENT (\{.*\})\s*$")
RESULT = re.compile(r'^\[\d\d:\d\d:\d\d\] [\d/]+ - [\d:]+: Team "\w+" triggered "(%s)"' % "|".join(RESULTS))
RESTART = re.compile(r'^\[\d\d:\d\d:\d\d\] [\d/]+ - [\d:]+: World triggered "(Game_Commencing|Restart_Round_|Round_Draw)')

PROMPTS = {"T": """You are the captain of the terrorist team in Counter-Strike 1.6.
You plan the next round for your whole team.
site: the bomb site you really want to take.
tactic:
- rush: full speed, no stops, hits before the defence is set up
- slow: walk quietly after leaving the spawn, takes much longer
- fake: two bots show up at the other site to draw the defence away, the rest walks quietly to your site
- default: no special pace
buy: "buy" or "save". Saving means no purchases at all, only pistols. It pays off when most
of the team cannot afford a rifle (about 2500 plus armour) and would be able to a round later.
Learn from the statistics and the earlier rounds: repeat what works, drop what fails. Switching the
site every round is as predictable as never switching. Only state reasons the data supports.
Answer with exactly one line of JSON and nothing else:
{"site": "<one of the offered sites>", "tactic": "rush|slow|fake|default", "buy": "buy|save", "reason": "<at most 12 words>"}""",
"CT": """You are the captain of the counter-terrorist team in Counter-Strike 1.6.
You plan the next round: how your bots are spread over the bomb sites at the start.
Once two attackers are seen or heard near a site, all but one bot move there on their own.
defenders: number of bots per site, together exactly your number of bots.
buy: "buy" or "save". Saving means no purchases at all, only pistols. It pays off when most
of the team cannot afford a rifle (about 3000 plus armour) and would be able to a round later.
Learn from the statistics and the earlier rounds. Look for patterns in the attacks, but an empty
site is a gift to the enemy. Only state reasons the data supports.
Answer with exactly one line of JSON and nothing else:
{"defenders": {"<site>": <number>, "<site>": <number>}, "buy": "buy|save", "reason": "<at most 12 words>"}"""}
PACE = {"default": 0, "fake": 0, "rush": 1, "slow": 2}
BUY = {"buy": 1, "save": 2, "own": 3}
DECOYS = 2
READY_SHARE = 0.8  # part of the team that has to be equipped before it buys together
FAKE_SECONDS = 40  # the decoys join the attack at the latest this long after the round went live
ROTATE_CONTACTS = 2  # attackers seen or heard near a site before the defence moves there
CONTACT_WINDOW = 12  # game seconds in which they have to be seen
STANCES = {"none": 0, "t": 1, "ct": 2, "both": 3}
DECOY_SECONDS = 5  # game seconds a decoy makes noise at the other site before the fake ends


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


def buy_order(rule, team, players):
    """Purchase order for a whole team, from the money the bots have at the start of the round.

    own: each bot decides, buy: always spend, a number: spend only if most bots
    own a primary weapon or have at least that much money, otherwise all save.
    """
    if not rule.isdigit():
        return rule
    bots = [p for p in players if p["team"] == team and not p["human"]]
    ready = sum(p["primary"] or p["money"] >= int(rule) for p in bots)
    # nobody can save up in the first round, its money only pays for armor
    return "buy" if ready >= READY_SHARE * len(bots) or all(p["money"] <= 800 for p in bots) else "save"


def buy_rule(text):
    if text not in ("own", "buy") and not text.isdigit():
        raise argparse.ArgumentTypeError("own, buy or an amount of money")
    return text


def random_plan(team):
    """Opening plan, also the exploration step of the learner. Sites are 1-based numbers."""
    if team == "T":
        return {"site": random.choice([1, 2]), "tactic": random.choice(list(PACE)), "buy": "buy"}
    return {"first": random.choice([2, 3]), "buy": "buy"}


def parse_answer(team, answer, labels, bots):
    """Turn an LLM answer into a plan, raise on anything unusable."""
    by_label = {label.upper(): number for number, label in labels.items()}
    buy = str(answer["buy"]).strip().lower()
    BUY[buy]
    if team == "T":
        tactic = str(answer["tactic"]).strip().lower()
        PACE[tactic]
        return {"site": by_label[str(answer["site"]).strip().upper()], "tactic": tactic, "buy": buy}
    counts = {by_label[str(k).strip().upper()]: int(v) for k, v in answer["defenders"].items()}
    first = counts[1] if 1 in counts else bots - counts[2]
    return {"first": min(max(first, 0), bots), "buy": buy}


def rule_stance(health, weapon, enemies, mates, distance, seen, reloading):
    """The same decision as a fixed rule, to see what the model adds."""
    if health == 0 or reloading or enemies > mates + 1:
        return 3
    return 1 if weapon == 3 or not seen and mates == 0 else 2


class Stances:
    """Answers the reported situations of single bots without holding up the other events."""

    def __init__(self, source, path, send):
        self.source, self.path, self.send = source, path, send
        self.lock = threading.Condition()
        self.open = {}  # bot -> its latest question
        self.reset()
        threading.Thread(target=self.work, daemon=True).start()

    def reset(self):
        self.counts = [0, 0, 0, 0]
        self.delays = []

    def ask(self, bots):
        with self.lock:
            for bot, number, *situation in bots:
                self.open[bot] = number, situation, time.monotonic()
            self.lock.notify()

    def work(self):
        stream = None
        while True:
            with self.lock:
                while not self.open:
                    self.lock.wait()
                asked, self.open = self.open, {}
            situations = [s for _, s, _ in asked.values()]
            if self.source == "rule":
                stances = [rule_stance(*s) for s in situations]
            elif self.source == "hold":
                stances = [1] * len(situations)
            else:
                try:
                    if stream is None:
                        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        sock.settimeout(5)
                        sock.connect(self.path)
                        stream = sock.makefile("rw")
                    stream.write(json.dumps(situations) + "\n")
                    stream.flush()
                    stances = json.loads(stream.readline())
                except (OSError, ValueError) as error:
                    print(f"no stance, {type(error).__name__}: {error}", flush=True)
                    stream = None
                    time.sleep(1)
                    continue
            self.send('yb_ai_stance_set "%s"' % " ".join(f"{bot}:{asked[bot][0]}:{stance}" for bot, stance in zip(asked, stances)))
            now = time.monotonic()
            for (_, _, since), stance in zip(asked.values(), stances):
                self.counts[stance] += 1
                self.delays.append(now - since)
            time.sleep(0.015)  # the server reads the variable once per frame


class Commander:
    def __init__(self, args):
        self.args = args
        self.password = secrets.token_hex(12)
        self.lock = threading.RLock()
        self.sources = {"T": args.t, "CT": args.ct}
        self.rules = {"T": args.buy_t, "CT": args.buy_ct}
        self.policy = json.loads(Path(args.policy).read_text()) if args.policy else {}
        self.requests = 0
        self.closing = False
        self.configured = False
        self.client = None
        self.stances = Stances(args.stance, args.jeff, self.rcon) if STANCES[args.stance_team] else None
        self.reset_match("")

    def reset_match(self, map_name):
        self.map = map_name
        self.match = object()  # late answers and timers of an earlier match do not count
        self.thinking = set()  # teams whose LLM answer is still on its way
        self.round = 0
        self.labels = {}
        self.history = []
        self.current = None  # round being played
        self.pending = {}  # plans for the next round, team -> plan or None while the LLM thinks
        self.score = {"T": 0, "CT": 0}
        self.losses = {"T": 0, "CT": 0}

    def played(self):
        """Game seconds since the start of the round, freeze time included."""
        return (time.monotonic() - self.current["started"]) * self.args.speed

    def say(self, text):
        if not self.args.quiet:
            print(f"round {self.round}: {text}", flush=True)

    def rcon(self, command):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"\xff\xff\xff\xff" + f"rcon {self.password} {command}\n".encode(),
                        ("127.0.0.1", self.args.port))

    def describe(self, team, plan, bots):
        if plan is None:
            return "no order"
        if team == "T":
            return f"{plan['tactic']} {self.labels[plan['site']]}, {plan['buy']}"
        return f"{plan['first']} on {self.labels[1]} and {bots - plan['first']} on {self.labels[2]}, {plan['buy']}"

    def prompt(self, team, players):
        last = self.history[-1]
        won = last["winner"] == team
        def money(p):
            # surviving terrorists get nothing when the time runs out, a plant pays even in defeat
            extra = 800 if team == "T" and last["how"] == "bomb defused" else 0
            lost = team == "T" and last["how"] == "time ran out" and p["alive"]
            return min(p["money"] + (0 if lost else income + extra), 16000)

        income = WIN_MONEY[last["how"]] if won else min(1400 + 500 * (self.losses[team] - 1), 3400)
        own = [p for p in players if p["team"] == team]
        bots = [p for p in own if not p["human"]]
        enemies = len(players) - len(own)
        lines = [f"Map: {self.map}. Sites: {', '.join(self.labels.values())}.",
                 f"Score: terrorists {self.score['T']}, counter-terrorists {self.score['CT']}.",
                 f"Your bots: {len(bots)}" + (f", plus {len(own) - len(bots)} human who moves freely" if len(own) > len(bots) else "") + ".",
                 f"Expected money per bot next round: {', '.join(str(money(p)) for p in bots)}.",
                 f"Your bots that keep a primary weapon: {sum(p['primary'] for p in bots)}. Enemies: {enemies}.",
                 "Statistics per site:"]
        for label in self.labels.values():
            hits = [r for r in self.history if (r["reached"] if team == "T" else r["attacked"]) == label]
            wins = sum(r["winner"] == team for r in hits)
            lines.append(f"- {label}: {'bomb brought there' if team == 'T' else 'attacked'} {len(hits)} times, you won {wins}")
        lines.append("Earlier rounds, oldest first:")
        for r in self.history[-8:]:
            # each captain knows the own plan and only what could be seen of the enemy
            seen = f", enemy seen attacking {r['attacked'] or 'neither site'}" if team == "CT" else (
                f", bomb carrier reached {r['reached'] or 'no site'}")
            lines.append(f"- {r['text'][team]}{seen}, bomb {'planted' if r['planted'] else 'not planted'}, "
                         f"{r['winner']} won ({r['how']}), survivors T {r['alive']['T']} CT {r['alive']['CT']}")
        return "\n".join(lines)

    def make_plan(self, team, round_number, players):
        """Fill self.pending for the coming round. Blocks while an LLM is asked."""
        source = self.sources[team]
        bots = sum(p["team"] == team and not p["human"] for p in players)
        started = time.monotonic()
        match = self.match
        reason = ""
        try:
            if source == "llm" and self.history:
                with self.lock:
                    text = self.prompt(team, players)
                answer = ask_claude(PROMPTS[team], text, self.args.model, self.args.timeout)
                plan = parse_answer(team, answer, self.labels, bots)
                reason = f" after {time.monotonic() - started:.1f}s: {answer.get('reason', '')}"
            elif source == "policy" and self.policy:
                options = self.policy[team]
                plan = dict(random.choices([o["plan"] for o in options], [o["weight"] for o in options])[0])
            else:
                plan = random_plan(team)
        except Exception as error:  # any failure means: the bots decide
            self.say(f"{team} no plan, {type(error).__name__}: {str(error)[:120]}")
            with self.lock:
                self.thinking.discard(team)
                if self.match is match and self.current and self.current["plan"][team] is None:
                    self.buy_by_rule(team)
            return
        with self.lock:
            self.thinking.discard(team)
            if self.round > round_number or self.match is not match or (self.round == round_number and not self.current):
                print(f"{team} plan for round {round_number} came too late", flush=True)
                return
            self.pending[team] = plan
            self.say(f"{team} PLAN for round {round_number}: {self.describe(team, plan, bots)}{reason}")
            if self.round == round_number and self.current:
                self.apply(team, late=True)

    def buy_by_rule(self, team):
        order = buy_order(self.rules[team], team, self.current["players"])
        self.current["bought"][team] = order
        self.rcon(f"yb_ai_buy_{team.lower()} {BUY[order]}")

    def apply(self, team, late=False):
        """Send the pending plan of a team to the game. Call with the lock held."""
        plan = self.pending.pop(team, None)
        if plan is None or self.current["plan"][team] is not None:
            return
        bots = self.current["bots"][team]
        if team == "CT":
            plan["first"] = min(plan["first"], bots)  # the team may have changed since
        if late and self.played() > 2:
            plan["buy"] = "own"  # the bots have already bought on their own
        self.current["plan"][team] = plan
        self.current["text"][team] = self.describe(team, plan, bots)
        side = team.lower()
        if plan["buy"] == "own":
            self.buy_by_rule(team)
        else:
            self.current["bought"][team] = plan["buy"]
            self.rcon(f"yb_ai_buy_{side} {BUY[plan['buy']]}")
        if team == "T":
            self.current["target"] = self.labels[plan["site"]]
            if plan["tactic"] == "fake":
                self.rcon(f"yb_ai_decoy_t {DECOYS}")
                timer = threading.Timer((self.args.freezetime + FAKE_SECONDS) / self.args.speed, self.end_fake, [self.round, self.match])
                timer.daemon = True
                timer.start()
            self.rcon(f"yb_ai_pace_t {2 if plan['tactic'] == 'fake' else PACE[plan['tactic']]}")
            self.rcon(f"yb_ai_site_t {plan['site']}")
        else:
            self.rcon(f"yb_ai_hold_ct {plan['first']}")
        self.rcon(f'yb_ai_plan_{side} "Plan: {self.current["text"][team]}"')

    def end_fake(self, round_number, match):
        with self.lock:
            if self.round == round_number and self.match is match and self.current and not self.current["fake_over"]:
                self.current["fake_over"] = True
                self.rcon("yb_ai_decoy_t 0")
                self.rcon("yb_ai_pace_t 1")
                self.say("T decoys join the attack")

    def rotate(self, site):
        """Move the defence to an attacked site, one bot stays behind."""
        plan = self.current["plan"]["CT"]
        if plan is None or not plan.get("rotate", True) or self.current["focus"] == site:
            return
        self.current["focus"] = site
        self.current["rotations"].append([round(self.played()) - self.args.freezetime, self.labels[site]])
        self.rcon(f"yb_ai_rotate_ct {site}")
        self.say(f"CT rotate to {self.labels[site]}")

    def on_round_start(self, event):
        with self.lock:
            if event["map"] != self.map:
                self.reset_match(event["map"])
            self.round += 1
            self.labels = label_sites(event)
            players = event["players"]
            bots = {t: sum(p["team"] == t and not p["human"] for p in players) for t in ("T", "CT")}
            self.current = {"plan": {"T": None, "CT": None}, "text": {"T": "no order", "CT": "no order"},
                            "bots": bots, "attacked": "", "target": "", "reached": "", "planted": False, "contacts": {},
                            "focus": 0, "near": None, "fps": 0, "detail": [], "fake_over": False, "rifles": {}, "armed": {}, "players": players, "bought": {}, "rotations": [], "kills": [], "retake": None, "started": time.monotonic()}
            for team in ("T", "CT"):
                led = self.sources[team] != "none" and len(self.labels) == 2 and bots[team]
                if not led:
                    self.buy_by_rule(team)
                elif self.pending.get(team):
                    self.apply(team)
                elif self.sources[team] != "llm" or not self.history:
                    self.make_plan(team, self.round, players)
                elif team not in self.thinking:
                    self.buy_by_rule(team)  # no answer is coming

    def on_snapshot(self, event):
        """Round is over: note the survivors and plan the next round."""
        with self.lock:
            if self.current or not self.history or event["map"] != self.map:
                return
            players = event["players"]
            last = self.history[-1]
            last["alive"] = {t: sum(p["team"] == t and p["alive"] for p in players) for t in ("T", "CT")}
            self.record(last)
            if self.closing:
                self.rcon("quit")
                return
            for team in ("T", "CT"):
                if self.sources[team] == "none" or len(self.labels) != 2 or not last["bots"][team]:
                    continue
                if self.sources[team] == "llm":
                    if self.args.max_requests and self.requests >= self.args.max_requests:
                        self.say("request budget used up, bots decide")
                        continue
                    self.requests += 1
                self.thinking.add(team)
                threading.Thread(target=self.make_plan, args=(team, self.round + 1, players), daemon=True).start()

    def record(self, r):
        stances = None
        if self.stances:
            delays = sorted(self.stances.delays) or [0]
            stances = [self.args.stance, self.args.stance_team, self.stances.counts[1:],
                       round(delays[len(delays) // 2] * 1000), round(delays[int(len(delays) * 0.95)] * 1000)]
            self.stances.reset()
            self.say("stances hold %d, push %d, retreat %d" % tuple(stances[2]) + f", answered after {stances[3]} ms, 95 % within {stances[4]} ms")
        if self.args.record:
            row = {"map": self.map, "round": self.round, "sources": self.sources, "plan": r["plan"],
                   "winner": r["winner"], "how": r["how"], "planted": r["planted"], "attacked": r["attacked"], "near": r["near"], "fps": r["fps"], "detail": r["detail"],
                   "target": r["target"], "reached": r["reached"], "alive": r["alive"], "bots": r["bots"], "rifles": r["rifles"], "armed": r["armed"],
                   "rules": self.rules, "bought": r["bought"], "rotations": r["rotations"], "kills": r["kills"], "retake": r["retake"], "stances": stances, "set": self.args.set,
                   "money": {t: [p["money"] for p in r["players"] if p["team"] == t] for t in ("T", "CT")},
                   "seconds": r["seconds"], "speed": self.args.speed, "tag": self.args.tag}
            with open(self.args.record, "a") as out:
                out.write(json.dumps(row) + "\n")

    def on_event(self, event):
        kind = event["event"]
        if kind == "round_start":
            if not self.configured:
                self.configured = True
                for name, value in self.args.set:  # text values given at the start are lost when the plugin loads
                    self.rcon(f'{name} "{value}"')
            self.on_round_start(event)
        elif kind == "snapshot":
            self.on_snapshot(event)
        elif kind == "situation":
            if self.stances:
                self.stances.ask(event["bots"])
        elif self.current and kind == "kill":
            self.current["kills"].append(event)
        elif self.current and kind == "retake":
            self.current["retake"] = [event["reason"], event["alive"], event["left"], event["bots"]]
            self.say(f"CT retake starts ({event['reason']}): {event['alive']} alive, {event['left']}s left on the bomb")
        elif self.current and kind == "loadout":
            self.current["rifles"][event["team"]] = event["primaries"]
            self.say(f"{event['team']} loadout: {event['primaries']} of {event['alive']} with primary weapon, money left {event['money']}")
        elif self.current and kind == "armed":
            self.current["armed"][event["team"]] = [event["primaries"], event["alive"]]
            self.say(f"{event['team']} after 3s: {event['primaries']} of {event['alive']} with primary weapon")
        elif self.current and kind == "defence":
            self.current["near"] = event["near"]
            self.current["fps"] = event["fps"]
            self.current["detail"] = event["bots"]
            near = ", ".join(f"{n} near {self.labels[i]}" for i, n in enumerate(event["near"], 1) if i in self.labels)
            self.say(f"CT defence at 20s: {near}, {event['alive']} alive")
        elif self.current and kind == "contact":
            with self.lock:
                seen = self.current["contacts"].setdefault(event["site"], {})
                seen[event["enemy"]] = event["time"]
                if sum(event["time"] - t <= CONTACT_WINDOW for t in seen.values()) >= ROTATE_CONTACTS:
                    if not self.current["planted"]:
                        self.current["attacked"] = self.labels[event["site"]]
                    self.rotate(event["site"])
        elif self.current and kind in ("site_entered", "bomb_planted"):
            if kind == "bomb_planted":
                self.current["planted"] = True
                self.current["attacked"] = self.labels[event["site"]]
            if kind == "bomb_planted" or event["c4"]:
                self.current["reached"] = self.labels[event["site"]]
            plan = self.current["plan"]["T"]
            if plan and plan["tactic"] == "fake" and event["site"] != plan["site"] and not event.get("c4"):
                timer = threading.Timer(DECOY_SECONDS / self.args.speed, self.end_fake, [self.round, self.match])
                timer.daemon = True
                timer.start()
            after = f" at {event['time']}s" if "time" in event else ""
            self.say(f"{kind} {self.labels[event['site']]}{' with bomb' if event.get('c4') else ''}{after}")

    def on_line(self, line):
        line = ANSI.sub("", line).lstrip()
        event = EVENT.match(line)
        if event:
            self.on_event(json.loads(event[1]))
            return
        restart = RESTART.match(line)
        if restart:
            with self.lock:
                if restart[1] == "Round_Draw":
                    self.current = None  # nobody won, there is nothing to learn from it
                else:
                    self.reset_match("")
            return
        won = RESULT.match(line)
        if won and self.current:
            with self.lock:
                winner, how = RESULTS[won[1]]
                loser = "CT" if winner == "T" else "T"
                self.score[winner] += 1
                self.losses[winner] = 0
                self.losses[loser] += 1
                self.history.append({**self.current, "winner": winner, "how": how, "alive": {"T": 0, "CT": 0},
                                     "seconds": round(self.played())})
                self.current = None
                self.pending = {}
                self.rcon("yb_ai_query 1")
            self.say(f"RESULT {winner} won, {how} (T {self.score['T']} : {self.score['CT']} CT)")

    def close(self):
        """Stop after the current round, cutting it off would drop long rounds more often."""
        self.closing = True

    def command_line(self):
        a = self.args
        common = ["./xash3d", "-game", "cstrike", "-dll", "dlls/yapb_arm64.dylib", "-dev", "1",
                  "-ip", "127.0.0.1", "-noip6", "-port", str(a.port),
                  "+sv_lan", "1", "+maxplayers", str(max(12, 2 * a.team_size + 2)), "+rcon_password", self.password,
                  "+log", "on", "+mp_logecho", "1", "+yb_join_after_player", "0",
                  "+yb_quota_mode", "normal", "+yb_ai_events", "1", "+mp_show_damage", "1",
                  "+mp_team_noblock", "1", "+yb_has_team_semiclip", "1",
                  "+yb_difficulty", str(a.difficulty), "+mp_freezetime", str(a.freezetime)]
        common += ["+yb_ai_stance", str(STANCES[a.stance_team])]
        # bots do not count as players, without them the server would run at 20 frames per second
        common += [x for name, value in a.set for x in (f"+{name}", value)]
        common += ["-dedicated", "-nowriteconfig", "+sv_hibernate_when_empty", "0"]
        if a.play:
            mode = ["+yb_quota", str(2 * a.team_size - 1)]
        else:
            mode = ["+yb_quota", str(2 * a.team_size), "+mp_roundtime", "2",
                    "-sys_ticrate", str(100 * a.speed), "+sys_timescale", str(a.speed)]
        return common + mode + ["+map", a.map]

    def join(self):
        """Open the game window. The server is a separate process, its console shows the enemy's orders."""
        with self.lock:
            if self.client is None:
                self.client = subprocess.Popen(
                    ["./xash3d", "-game", "cstrike", "-windowed", "-width", "1600", "-height", "900",
                     "+connect", f"127.0.0.1:{self.args.port}"],
                    cwd=ROOT / "play", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                threading.Thread(target=self.leave, daemon=True).start()

    def leave(self):
        self.client.wait()
        self.rcon("quit")

    def run(self):
        # without a window there is no reason for an icon in the Dock
        hidden = {"SDL_VIDEODRIVER": "dummy", "SDL_MAC_BACKGROUND_APP": "1"}
        game = subprocess.Popen(self.command_line(), env={**os.environ, **hidden}, cwd=ROOT / ("play" if self.args.play else "run"),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", bufsize=1)
        try:
            if self.args.seconds:
                # mp_timelimit would change the map in the middle of a measurement
                threading.Timer(10, self.rcon, ["mp_timelimit 0"]).start()
                for delay, action in ((self.args.seconds, self.close), (self.args.seconds + 240 / self.args.speed, game.kill)):
                    timer = threading.Timer(delay, action)
                    timer.daemon = True
                    timer.start()
            if self.args.play:
                threading.Timer(4, self.join).start()  # the map has to be loaded
            for line in game.stdout:
                try:
                    self.on_line(line)
                except Exception as error:  # one bad line must not end the match
                    print(f"ignored line, {type(error).__name__}: {error}: {line.strip()[:160]}", flush=True)
            print(f"game exit code {game.wait()}, requests {self.requests}", flush=True)
        finally:
            if game.poll() is None:
                game.terminate()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--map", default="de_dust2")
    ap.add_argument("--port", type=int, default=27100)
    ap.add_argument("--play", action="store_true", help="open the game window and join the match")
    ap.add_argument("--difficulty", type=int, default=2, help="bot skill 0-4")
    ap.add_argument("--team-size", type=int, choices=range(1, 13), default=5, metavar="N", help="players per team, you included")
    ap.add_argument("--seconds", type=float, default=0, help="stop after this time, 0 runs until quit")
    ap.add_argument("--speed", type=int, default=1, help="game seconds per real second, the tick rate grows with it")
    ap.add_argument("--freezetime", type=int,
                    help="seconds before a round goes live, default 5, and 0 on aim, fy and awp maps")
    sources = ["llm", "policy", "random", "none"]
    ap.add_argument("--t", choices=sources, default="llm", help="captain of the terrorists")
    ap.add_argument("--ct", choices=sources, default="llm", help="captain of the counter-terrorists")
    for side in ("t", "ct"):
        ap.add_argument(f"--buy-{side}", type=buy_rule, default="own", metavar="RULE",
                        help="purchases without an order of the captain: own, buy, or the money most bots need before the team buys")
    ap.add_argument("--stance-team", choices=STANCES,
                    help="teams whose bots are told to hold, push or retreat when they meet an enemy, default ct")
    ap.add_argument("--stance", choices=["jeff", "rule", "hold"],
                    help="who decides that: the local model of jeff.py, a fixed rule, or always hold; "
                         "default hold, or jeff if only --stance-team is given")
    ap.add_argument("--jeff", metavar="SOCKET", help="socket of a running jeff.py, without it one is started for this match")
    ap.add_argument("--policy", help="json file with weighted plans per team, for the captain 'policy'")
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--timeout", type=float, default=20, help="seconds to wait for an answer")
    ap.add_argument("--max-requests", type=int, default=0, help="LLM requests per run, 0 is unlimited")
    ap.add_argument("--record", help="append one json line per round to this file")
    ap.add_argument("--tag", default="", help="label written to the record")
    ap.add_argument("--set", nargs=2, action="append", default=[], metavar=("CVAR", "VALUE"), help="console variable for the server, for comparisons")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.freezetime is None:
        args.freezetime = 0 if args.map.startswith(("aim_", "fy_", "awp_")) else 5
    args.stance = args.stance or ("jeff" if args.stance_team else "hold")
    args.stance_team = args.stance_team or "ct"
    if args.speed != 1 and (args.play or "llm" in (args.t, args.ct)):
        ap.error("--speed is only for matches without a window and without an LLM")
    if args.stance_team == "none" or args.stance != "jeff" or args.jeff:
        Commander(args).run()
        return
    args.jeff = str(ROOT / "build" / f"jeff-{args.port}.sock")
    model = subprocess.Popen([str(ROOT / "build/jeff/venv/bin/python"), str(ROOT / "jeff.py"), "--socket", args.jeff],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
    try:
        if model.stdout.readline().strip() != "ready":
            sys.exit("jeff.py did not start")
        Commander(args).run()
    finally:
        model.terminate()
        model.wait()


if __name__ == "__main__":
    main()
