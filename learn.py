#!/usr/bin/env python3
"""Learn which plans win, by letting the bots play against themselves.

Many dedicated servers run at the same time. Both captains draw their plans from
a policy file. After every generation the win rate of each plan pair is estimated
from all recorded rounds, and a mixed strategy is computed that the other side
cannot exploit (fictitious play on the estimated matrix). A share of uniform
exploration keeps every pair measured.

    learn.py train --hours 4 --servers 16
    learn.py eval  --hours 1 --servers 16
    learn.py eval --llm --hours 0.5 --servers 12
    learn.py compare --arms old="--buy-ct own" team="--buy-ct 2900" --hours 1
    learn.py report
"""
import argparse
import itertools
import json
import os
import random
import re
import shlex
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "build" / "learn"
POLICY = ROOT / "policy.json"
EXPLORE = 0.35
MIN_FPS = 60  # frames per game second, below that the machine was too busy
PRIOR = 4  # pseudo rounds pulling a rarely played pair to its row and column average

PLANS = {
    "T": [{"site": s, "tactic": t, "buy": "own"} for s in (1, 2) for t in ("default", "rush", "slow", "fake")],
    "CT": [{"first": n, "rotate": r, "buy": "own"} for n in range(6) for r in (True, False)],
}


def key(team, plan):
    return (plan["site"], plan["tactic"]) if team == "T" else (plan["first"], plan.get("rotate", True))


KEYS = {team: [key(team, p) for p in plans] for team, plans in PLANS.items()}


def rows(name):
    path = OUT / name
    if not path.exists():
        return []
    good = []
    for line in path.read_text().splitlines():
        try:
            good.append(json.loads(line))
        except json.JSONDecodeError:
            pass  # a server was stopped while writing
    return good


def usable(r):
    """Full teams, and a machine that kept up. Rounds over before 20 s carry no frame rate."""
    return r["bots"] == {"T": 5, "CT": 5} and (r["fps"] >= MIN_FPS or not r["near"])


def matrix(data):
    """Estimated chance that the terrorists win, smoothed, plus the round counts."""
    wins, count = defaultdict(float), defaultdict(int)
    for r in data:
        if r["plan"]["T"] and r["plan"]["CT"] and usable(r):
            cell = key("T", r["plan"]["T"]), key("CT", r["plan"]["CT"])
            wins[cell] += r["winner"] == "T"
            count[cell] += 1
    total = sum(count.values())
    mean = sum(wins.values()) / total if total else 0.5

    def average(index, k):
        n = sum(c for cell, c in count.items() if cell[index] == k)
        return (sum(w for cell, w in wins.items() if cell[index] == k) + 10 * mean) / (n + 10)

    t_avg = {k: average(0, k) for k in KEYS["T"]}
    ct_avg = {k: average(1, k) for k in KEYS["CT"]}
    value = {}
    for t, ct in itertools.product(KEYS["T"], KEYS["CT"]):
        guess = min(max(t_avg[t] + ct_avg[ct] - mean, 0.02), 0.98)
        value[t, ct] = (wins[t, ct] + PRIOR * guess) / (count[t, ct] + PRIOR)
    return value, count, mean


def solve(value, steps=20000):
    """Fictitious play on the zero-sum game, returns both mixtures and the game value."""
    t_sum, ct_sum = dict.fromkeys(KEYS["T"], 0.0), dict.fromkeys(KEYS["CT"], 0.0)
    t_n, ct_n = dict.fromkeys(KEYS["T"], 0), dict.fromkeys(KEYS["CT"], 0)
    t = KEYS["T"][0]
    for _ in range(steps):
        t_n[t] += 1
        for ct in ct_sum:
            ct_sum[ct] += value[t, ct]
        ct = min(ct_sum, key=ct_sum.get)
        ct_n[ct] += 1
        for k in t_sum:
            t_sum[k] += value[k, ct]
        t = max(t_sum, key=t_sum.get)
    mix_t = {k: n / steps for k, n in t_n.items()}
    mix_ct = {k: n / steps for k, n in ct_n.items()}
    return mix_t, mix_ct, sum(mix_t[a] * mix_ct[b] * v for (a, b), v in value.items())


def write_policy(path, mix_t, mix_ct, explore):
    policy = {}
    for team, mix in (("T", mix_t), ("CT", mix_ct)):
        policy[team] = [{"plan": p, "weight": round((1 - explore) * mix[k] + explore / len(KEYS[team]), 4)}
                        for p, k in zip(PLANS[team], KEYS[team])]
        policy[team] = [o for o in policy[team] if o["weight"] >= 0.01]
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(policy, indent=1) + "\n")
    os.replace(temporary, path)


def free_servers(limit):
    """Wait until the machine has room, then return how many matches it can take."""
    while True:
        out = subprocess.run(["top", "-l", "2", "-n", "0", "-s", "5"], capture_output=True, text=True).stdout
        idle = float(re.findall(r"([\d.]+)% idle", out)[-1])
        for needed, share in ((50, 1), (30, 0.5), (15, 0.25)):
            if idle >= needed:
                servers = max(int(limit * share), 1)
                print(time.strftime("%H:%M"), f"{idle:.0f} % of the CPU is idle, {servers} matches", flush=True)
                return servers
        print(time.strftime("%H:%M"), f"{idle:.0f} % of the CPU is idle, waiting", flush=True)
        time.sleep(120)


def play(jobs, seconds, record, base_port, speed):
    """Run one match per job at the same time. A job is (map, captain T, captain CT, policy, tag, more options)."""
    running = []
    for i, (map_name, t, ct, policy, tag, *options) in enumerate(jobs):
        cmd = ["nice", "-n", "19", sys.executable, str(ROOT / "commander.py"), "--quiet", "--port", str(base_port + i),
               "--map", map_name, "--t", t, "--ct", ct, "--seconds", str(seconds), "--record", str(OUT / record),
               "--tag", tag, "--speed", str(speed)] + (["--policy", str(policy)] if policy else []) + options
        log = open(OUT / "servers.log", "a")
        running.append(subprocess.Popen(cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL))
        time.sleep(0.3)  # spread the start-up load
    return [p.wait() for p in running]


def show(value, count, mean, mix_t, mix_ct, game):
    print(f"rounds {sum(count.values())}, terrorists won {mean:.1%}, value of the learned game {game:.1%}")
    for team, mix, index in (("T", mix_t, 0), ("CT", mix_ct, 1)):
        for k, share in sorted(mix.items(), key=lambda x: -x[1]):
            n = sum(c for cell, c in count.items() if cell[index] == k)
            other = mix_ct if index == 0 else mix_t
            worth = sum(w * value[(k, o) if index == 0 else (o, k)] for o, w in other.items())
            print(f"  {team:2} {str(k):18} share {share:5.1%}  T wins {worth:5.1%} against the learned enemy, {n} rounds")


def train(args):
    end = time.time() + args.hours * 3600
    working = OUT / "explore-policy.json"
    generation = 0
    run = int(end)
    while time.time() + args.seconds < end + 60:
        servers = free_servers(args.servers)
        value, count, mean = matrix(rows("train.jsonl"))
        mix_t, mix_ct, game = solve(value)
        write_policy(working, mix_t, mix_ct, 1.0 if sum(count.values()) < 300 else EXPLORE)
        codes = play([(args.map, "policy", "policy", working, f"{run}-g{generation}")] * servers,
                     args.seconds, "train.jsonl", args.port, args.speed)
        failed = sum(c != 0 for c in codes)
        generation += 1
        data = rows("train.jsonl")
        new = [r for r in data if r["tag"] == f"{run}-g{generation - 1}"]
        print(f"new rounds {len(new)}, too slow or incomplete {sum(not usable(r) for r in new)}")
        if len(new) < servers:
            sys.exit("hardly any rounds were played, see build/learn/servers.log")
        value, count, mean = matrix(data)
        mix_t, mix_ct, game = solve(value)
        write_policy(POLICY, mix_t, mix_ct, 0.0)
        print(time.strftime("%H:%M"), f"generation {generation}, failed servers {failed}", flush=True)
        show(value, count, mean, mix_t, mix_ct, game)
        sys.stdout.flush()
        if failed > servers // 2:
            sys.exit("too many servers failed, see build/learn/servers.log")


def interval(matches):
    """Terrorist win rate with a 95 % interval, resampling whole matches."""
    rate = lambda ms: sum(w for w, _ in ms) / max(sum(n for _, n in ms), 1)
    samples = sorted(rate(random.choices(matches, k=len(matches))) for _ in range(2000))
    return rate(matches), samples[50], samples[1949]


def evaluate(args):
    # the LLM answers in real time, so its matches cannot run faster
    pairs = [("none", "none"), ("llm", "none"), ("none", "llm")] if args.llm else [
        ("none", "none"), ("policy", "none"), ("none", "policy"), ("policy", "policy")]
    speed = 1 if args.llm else args.speed
    end = time.time() + args.hours * 3600
    batch = 0
    while time.time() + args.seconds < end + 60:
        servers = free_servers(args.servers)
        jobs = [(args.map, t, ct, POLICY, f"{int(end)}-b{batch}-{i}") for i, (t, ct) in
                zip(range(servers), itertools.cycle(pairs[batch % len(pairs):] + pairs[:batch % len(pairs)]))]
        codes = play(jobs, args.seconds, "eval.jsonl", args.port, speed)
        batch += 1
        print(time.strftime("%H:%M"), f"batch {batch}, failed servers {sum(c != 0 for c in codes)}", flush=True)
    report(args)


def compare(args):
    """Play variants of the options of commander.py against each other, the first one is the reference."""
    arms = dict(arm.split("=", 1) for arm in args.arms)
    names = list(arms)
    end = time.time() + args.hours * 3600
    batch = 0
    while time.time() + args.seconds < end + 60:
        servers = free_servers(args.servers)
        order = names[batch % len(names):] + names[:batch % len(names)]
        jobs = [(args.map, args.t, args.ct, args.policy, f"{int(end)}|{names.index(name)}|{name}|b{batch}-{i}", *shlex.split(arms[name]))
                for i, name in zip(range(servers), itertools.cycle(order))]
        codes = play(jobs, args.seconds, "compare.jsonl", args.port, args.speed)
        batch += 1
        print(time.strftime("%H:%M"), f"batch {batch}, failed servers {sum(c != 0 for c in codes)}", flush=True)
    report_compare()


def report_compare():
    runs = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0, 0])))
    for r in rows("compare.jsonl"):
        if usable(r):
            start, number, name, _ = r["tag"].split("|")
            cell = runs[start, r["map"], r["sources"]["T"], r["sources"]["CT"]][int(number), name][r["tag"]]
            cell[0] += r["winner"] == "T"
            cell[1] += 1
    rate = lambda ms: sum(w for w, _ in ms) / max(sum(n for _, n in ms), 1)
    for (start, map_name, t, ct), groups in sorted(runs.items()):
        print(f"comparison {start} on {map_name}, T {t} against CT {ct}")
        reference = None
        for (_, name), tags in sorted(groups.items()):
            matches = list(tags.values())
            reference = reference or matches
            steps = sorted(rate(random.choices(matches, k=len(matches))) - rate(random.choices(reference, k=len(reference))) for _ in range(4000))
            print(f"  {name:12} terrorists win {rate(matches):.1%}, {rate(matches) - rate(reference):+.1%} "
                  f"(95 % interval {steps[100]:+.1%} to {steps[3899]:+.1%}), {sum(n for _, n in matches)} rounds in {len(matches)} matches")


def report(_args):
    data = rows("train.jsonl")
    if data:
        value, count, mean = matrix(data)
        show(value, count, mean, *solve(value))
    # every evaluation run stands alone: other policy, map or speed
    runs = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0, 0])))
    for r in rows("eval.jsonl"):
        if usable(r):
            run = r["tag"].split("-")[0], r["map"], r["speed"]
            cell = runs[run][r["sources"]["T"], r["sources"]["CT"]][r["tag"]]
            cell[0] += r["winner"] == "T"
            cell[1] += 1
    for (start, map_name, speed), groups in sorted(runs.items()):
        print(f"evaluation {start} on {map_name}, speed {speed}")
        for (t, ct), tags in sorted(groups.items()):
            rate, low, high = interval([tuple(c) for c in tags.values()])
            print(f"  T {t:7} against CT {ct:7}: terrorists win {rate:.1%} (95 % interval {low:.1%} to {high:.1%}), "
                  f"{sum(n for _, n in tags.values())} rounds in {len(tags)} matches")
    report_compare()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["train", "eval", "compare", "report"])
    ap.add_argument("--hours", type=float, default=1)
    ap.add_argument("--servers", type=int, default=16)
    ap.add_argument("--seconds", type=int, default=300, help="length of one match")
    ap.add_argument("--map", default="de_dust2")
    ap.add_argument("--port", type=int, default=28000)
    ap.add_argument("--speed", type=int, default=4, help="game seconds per real second")
    ap.add_argument("--llm", action="store_true", help="eval: LLM captains against unguided bots, in real time")
    ap.add_argument("--arms", nargs="+", metavar="NAME=OPTIONS", help="compare: variants, options as for commander.py")
    ap.add_argument("--t", default="none", help="compare: captain of the terrorists")
    ap.add_argument("--ct", default="none", help="compare: captain of the counter-terrorists")
    ap.add_argument("--policy", type=lambda p: Path(p).resolve(), help="compare: policy file")
    args = ap.parse_args()
    if args.mode == "compare" and not all("=" in arm for arm in args.arms or [""]):
        ap.error("compare needs --arms NAME=OPTIONS ...")
    OUT.mkdir(parents=True, exist_ok=True)
    {"train": train, "eval": evaluate, "compare": compare, "report": report}[args.mode](args)


if __name__ == "__main__":
    main()
