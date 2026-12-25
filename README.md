# cs16-ai-bots

Counter-Strike 1.6 bots with an external AI making the tactical decisions.
YaPB handles movement, aiming and shooting.

Everything runs natively on Apple Silicon: Xash3D FWGS (engine),
ReGameDLL_CS (game rules) and YaPB (bots).

## Setup

Sources live in `third_party/`, build output in `build/`, the playable tree in
`run/`. None of them is versioned.

1. Clone https://github.com/FWGS/cs16-client recursively into
   `third_party/cs16-client` and check out `95d69f01dfb117605fe0d5e002f592247bf0875f`
   (YaPB submodule: `9cb17cce58ef1b10fdfb5bf5daa5ef27de837f0b`).
2. Inside `third_party/cs16-client/3rdparty/yapb`, apply from `patches/` with
   `git apply`, in this order: `yapb-macos-min-version.patch`,
   `yapb-macos-exit-crash.patch`, `yapb-ai-commander.patch`.
   Then apply `regamedll-play-options.patch` inside
   `third_party/cs16-client/3rdparty/ReGameDLL_CS`.
3. Unpack `xash3d-fwgs-apple-arm64.tar.xz` from the `continuous` release of
   https://github.com/FWGS/xash3d-fwgs into `run/`.
4. Build and install:

       cmake -S third_party/cs16-client -B build/cs16-client -G Ninja \
         -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=$PWD/run
       cmake --build build/cs16-client -j6
       cmake --install build/cs16-client

5. Copy `valve` and `cstrike` from Valve's HLDS package (SteamCMD app 90, mod
   `cstrike`, anonymous login) into `run/` without overwriting existing files.
   The game content belongs to Valve and must not be committed.

## Run a bot match

    cd run
    ./xash3d -dedicated -game cstrike -dll dlls/yapb_arm64.dylib \
      -ip 127.0.0.1 -noip6 -nowriteconfig +sv_lan 1 +maxplayers 12 \
      +log on +mp_logecho 1 +yb_quota 10 +yb_quota_mode normal \
      +yb_join_after_player 0 +map de_dust2

## Tactical orders

`yapb-ai-commander.patch` adds console variables to YaPB:

- `yb_ai_events 1` prints `AI_EVENT {json}` lines on the server console:
  `round_start`, `snapshot`, `loadout`, `defence`, `contact`, `kill`, `site_entered`,
  `bomb_planted`, `retake` and `situation`. `yb_ai_query 1` asks for a `snapshot`.
- `yb_ai_site_t N` sends the terrorists to bomb site N as numbered in
  `round_start`, `0` lets the bots decide. It can change mid-round.
- `yb_ai_decoy_t N` sends N terrorists without the bomb to the other site.
- `yb_ai_pace_t`: 0 normal, 1 rush, 2 walk quietly.
- `yb_ai_hold_ct N`: N counter-terrorists defend site 1, the others site 2,
  `-1` lets the bots decide.
- `yb_ai_rotate_ct N`: all living counter-terrorists but one move to site N.
- `yb_ai_buy_t`, `yb_ai_buy_ct`: 0 wait for an order (at most 2.5 seconds), 1 buy,
  2 save, 3 own judgement.
  An ordered purchase includes armor.
- `yb_ai_hearing 1` (default) also reports attackers that counter-terrorists only
  hear, `yb_silent_walk 1` (default) makes walking players silent for the bots.
- `yb_ai_retake`: what the counter-terrorists do after the bomb was planted. 0 every
  bot searches alone, 1 all know the site, 2 they also wait for each other
  `yb_ai_retake_range` (1300) units before the bomb and go in together, 3 (default)
  one of them is also chosen to defuse while the others cover. Between unguided
  bots on de_dust2 it raised their share of won rounds from 27.6 % to 35.2 %
  (74 matches each). On de_inferno and de_train (40 matches each) the gain was
  only visible after a plant: +5.4 points averaged over both maps, 95 % interval
  +0.8 to +10.4.
- `yb_ai_arm`: on maps with weapons on the ground, bots of these teams (0 none, 1
  terrorists, 2 counter-terrorists, 3 both, default) first take the closest free
  primary weapon. The event `armed` counts them 3 seconds into the round.
- `yb_ai_stance`: bots of these teams (0 none, default, 1 terrorists, 2
  counter-terrorists, 3 both) report a `situation` when they see or hear an enemy.
  `yb_ai_stance_set "bot:number:stance ..."` answers it with 1 hold, 2 push or
  3 retreat. An answer to an outdated question is ignored.
- `yb_ai_plan_t`, `yb_ai_plan_ct`: text shown to the humans of that team.

All orders are reset at every round start, the switches for sounds and the retake are not.

`commander.py` starts a match and gives each team a captain: `llm` (the `claude`
CLI, default model `claude-haiku-5-5`), `policy` (a learned strategy), `random` or
`none`. The next round is planned as soon as the previous one is over, so the
orders are there when the round starts. A captain never sees the current plan of
the enemy. Orders go through rcon on localhost. Without a plan the bots decide.

    python3 commander.py --play --port 27015       # join the match
    python3 commander.py --play --port 27015 --team-size 6 --difficulty 4
    python3 commander.py --seconds 100             # bots only, no window
    python3 commander.py --seconds 100 --ct none   # only the terrorists are led

## Live decisions of single bots

The captain is too slow for a fight. `--stance-team t|ct|both` lets a small local
model, [Jeff](https://github.com/firelex/jeff), decide for every bot with an enemy
in sight or hearing whether it holds, pushes or retreats. YaPB still moves and
aims. A decision takes about 27 ms on an M3 Max, 10 bots at once 0.2 s, known
situations are answered from memory. `--stance rule` and `--stance hold` replace
the model with a fixed rule or with holding all the time.

Without these options the counter-terrorists always hold, because that worked best.
`--stance-team none` turns it off. Share of rounds won by the counter-terrorists,
unguided bots, 95 % intervals over whole matches:

| Map | Matches per variant | Off | Jeff | Always hold |
|---|---|---|---|---|
| de_dust2 | about 105 | 34.2 % | 42.2 % (+3.4 to +13.0) | 45.9 % (+7.1 to +16.4) |
| de_inferno | 55 | 33.7 % | not tested | 40.9 % (+2.2 to +12.8) |
| de_train | 55 | 34.3 % | not tested | 35.9 % (-4.6 to +7.6) |

The gain of Jeff is not shown to exceed that of holding. For the terrorists Jeff
made no measurable difference (51 matches).

    uv venv --python 3.13 build/jeff/venv
    uv pip install --python build/jeff/venv mlx-lm==0.31.3 huggingface_hub
    build/jeff/venv/bin/hf download mstrasser/Jeff-Qwen3.5-0.8B --local-dir build/jeff/model/jeff-0.8b
    python3 commander.py --play --port 27015 --stance-team both

`commander.py` starts and stops `jeff.py`, `--jeff SOCKET` uses a running one.

## Learning

`learn.py` lets the bots play against themselves on many servers, faster than real
time, and computes the mixed strategy the enemy can exploit least. It learns which
team plans win, not aiming or movement. Raw results are in `build/learn/`, the
strategy is written to `policy.json`.

    python3 learn.py train --hours 4
    python3 learn.py eval --hours 1                # learned against unguided bots
    python3 learn.py eval --llm --hours 0.5 --servers 12
    python3 learn.py compare --arms old="--buy-ct own" team="--buy-ct 2900" --hours 1
    python3 learn.py report

`compare` plays variants of `commander.py` options against each other. `--buy-t` and
`--buy-ct` set a purchase rule: `own` (default), `buy`, or the money most bots of the
team need before all of them buy.

`--play` starts a server and a game window that joins it, because the server console
shows the orders of both teams. It uses a copy of `run/` in `play/`, so rebuilding
does not touch a running game: `cp -Rc run play`.

## Other maps

`--map NAME` picks the map. Captains only plan for maps with two bomb sites, on
others the bots play without a plan, live decisions still work. A community map
such as `awp_map` goes to `cstrike/maps` in `run/` and `play/`. YaPB offers node
graphs for many maps at `https://yapb.jeefo.net/graph/NAME.graph`, they belong in
`cstrike/addons/yapb/data/graph`. On `aim_`, `fy_` and `awp_` maps a
round goes live at once, `--freezetime SECONDS` changes that.

## Damage numbers

`mp_show_damage 1` shows damage next to the crosshair: received in red with a
minus sign, dealt in blue. `commander.py` turns it on.

## Walking through teammates

`mp_team_noblock 1` lets living players of one team walk through each other, so
nobody gets stuck in a doorway. Enemies still block and bullets hit as before.
Standing on a teammate to climb is not possible then. `commander.py` turns it on,
`--set mp_team_noblock 0 --set yb_has_team_semiclip 0` turns it off.

## License

MIT, see `LICENSE`. The patches contain lines of the projects they change: YaPB
(Unlicense) and ReGameDLL_CS (MIT). Counter-Strike and its content belong to
Valve, this project is not affiliated with them.
