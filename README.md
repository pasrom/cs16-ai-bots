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
2. Apply every file in `patches/` inside `third_party/cs16-client/3rdparty/yapb`
   with `git apply`.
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
