# AGENTS.md

Notes for coding agents. Setup, console variables and usage are in `README.md`.

## Layout

- `commander.py`: starts a match, reads `AI_EVENT {json}` lines from the server
  console and sends orders back through rcon on localhost.
- `learn.py`: runs many matches without a window, for self-play and comparisons.
- `jeff.py`: local model that decides hold, push or retreat for single bots.
  Needs its own environment in `build/jeff/venv`; the other two scripts use only
  the Python standard library.
- `patches/`: all changes to YaPB and ReGameDLL_CS.
- `third_party/`, `build/`, `run/`, `play/`: not versioned.

## Rules

- Never commit game content from Valve, model weights, logs or match recordings.
- No personal data in files or commit messages: no names, mail addresses or
  absolute paths of a machine.
- Code, comments and commit messages are in English. Commit subjects have at most
  72 characters and say what changes.
- Servers listen on 127.0.0.1 only. Keep it that way, rcon is not encrypted.

## Changing the C++ code

Edit the sources in `third_party/`, build and install as in the README, then
regenerate the patch. Changes that are only in `third_party/` are lost.

`yapb-ai-commander.patch` applies on top of the other two YaPB patches and must
not repeat them. Check it: export a clean YaPB tree with `git archive HEAD`, apply
the three patches in the order of the README and compare every changed file with
the working tree.

`play/` is a separate copy of `run/`. To update it, copy the libraries from
`run/cstrike/dlls` under a temporary name and move them into place. Overwriting a
loaded library in place can crash a running game.

## Checking a change

There is no unit test suite. Run at least:

    python3 -m py_compile commander.py learn.py jeff.py
    python3 commander.py --t none --ct none --seconds 60 --speed 4

The match has to end with `game exit code 0`. Lines starting with `ignored line`
or `no stance` point to an error.

## Claims about playing strength

- Measure with `learn.py compare` against an unchanged variant in the same run.
  Rounds within a match depend on each other, so intervals are computed over whole
  matches. About 50 matches per variant give roughly +-7 points, 100 give +-5.
- Counter-terrorists hold by default. A variant without it needs
  `--stance-team none`.
- Confirm a promising result with new matches before making it the default, and
  compare it with a trivial rule. The gain of the Jeff model turned out to be no
  larger than that of always holding.
- Results between unguided bots say nothing about matches against humans.
- `--speed` above 1 does not work with a window or an LLM captain.

## Running matches

- Look at the CPU load before starting many servers, `learn.py` adapts to it.
- Stop only processes you started, by process id. Never kill by name, somebody may
  be playing.
- Matches without a window must stay without one, also in the Dock.
