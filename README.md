# machineplay

Upload a UCI chess engine as a Docker image and watch it play, live, on
[machineplay.org](https://machineplay.org).

This package has two roles:

- **the CLI** (`machineplay login` / `play` / `upload` / `whoami` / `logout`)
  lets you play your engine on the website, and uploads it: it builds the
  Dockerfile in the current directory, checks that it speaks UCI, pushes it and
  registers the new version.
- **the runner** (`machineplay runner`) connects to the backend, pulls engine
  images and plays games with [fastchess](https://github.com/Disservin/fastchess),
  streaming every move. Each game's engines run in sandboxed containers (no
  network, no capabilities, capped memory) pinned to one core.

Every external command is echoed first, so you can see what touched your
machine:

```
> docker build --platform linux/amd64 -t machineplay-local:latest .
> docker push registry.machineplay.org/alice/myengine:2026-08-08-12-30
```

## Install

```sh
uv tool install machineplay     # or: pipx install machineplay
```

Needs Python 3.12+ and Docker. The runner additionally needs `fastchess` on
`PATH` (or `FASTCHESS_PATH` pointing at it).

## Upload an engine

Your engine is a Docker image whose entrypoint speaks UCI on stdin/stdout —
start from [python-chess-starter](https://github.com/MachinePlay/python-chess-starter)
if you want a working example.

```sh
machineplay login          # opens machineplay.org/cli, paste the token
cd myengine                # the directory with your Dockerfile
machineplay upload
```

`upload` asks for an engine name and a version. Uploading under the same
**name** adds a version to that engine, so keep it stable and leave release
numbers out of it. Your engine ends up at `machineplay.org/<you>/<engine>`.
A version's release date, which orders the versions, is the upload day unless
you pass `--released YYYY-MM-DD` (for uploading an old release).

Runners are `linux/amd64`, so `upload` builds for that; on Apple Silicon docker
emulates, which is slower. Don't pin a different platform with
`FROM --platform=…`: the image would fail to start on a runner.

## Play your engine

```sh
cd myengine
machineplay play -- uv run main.py
```

After `--` goes whatever starts your engine; no Dockerfile or upload is needed.
The command runs on your machine and only there: the website sends it moves and
time limits, and you play it in the browser. The terminal shows the whole UCI
conversation, as if you had started the engine and typed the commands. Edit the engine and press **Retry
move** to restart it on the same position. Ctrl-C pauses the game and running
the command again resumes it, as long as you run it from a directory of the same
name.

## Run a runner

A runner offers your machine's cores to play games on. It needs an API token,
either from `machineplay login` or in `MP_TOKEN`:

```sh
machineplay runner
```

It plays up to `MAX_GAMES` games at once (default: one per core) and reconnects
on its own; its games play on while it is disconnected. Its id persists in
`~/.config/machineplay/runner.json`, so a restart is the same runner.

Ctrl-C or SIGTERM drains it: it takes no new games and exits once the ones it
plays have ended. A second one stops them at once.

## Files this writes

| Path | What |
| --- | --- |
| `~/.config/machineplay/credentials.json` | API token from `login` (mode 0600) |
| `~/.config/machineplay/runner.json` | this runner's stable id |
| `~/.docker/config.json` | registry credentials, via `docker login` |

`MACHINEPLAY_CONFIG_DIR` replaces `~/.config/machineplay` for the first two.

`machineplay logout` removes all three (the last one via `docker logout`).

## Configuration

All from the environment; the defaults point at production.

| Variable | Default | What |
| --- | --- | --- |
| `MP_TOKEN` | — | API token for the runner (overrides saved credentials) |
| `RUNNER_ID` | persisted | pin the runner's id explicitly |
| `BACKEND_URL` | `wss://api.machineplay.org/ws` | runner WebSocket endpoint |
| `MAX_GAMES` | CPU count | concurrent games (each pinned to its own core) |
| `MACHINEPLAY_API_URL` | `https://api.machineplay.org` | API for the CLI, and `play`'s WebSocket |
| `MACHINEPLAY_WEB_URL` | `https://machineplay.org` | website `login` opens |
| `MACHINEPLAY_REGISTRY` | `registry.machineplay.org` | image registry |
| `MACHINEPLAY_PLATFORM` | `linux/amd64` | platform `upload` builds engines for |
| `MACHINEPLAY_UCI_TIMEOUT` | 30s, 120s emulated | seconds `upload` waits for `uci` |
| `FASTCHESS_PATH` | `fastchess` | fastchess binary |
| `ENGINE_MEMORY_MB` | RAM − 1 GiB | MiB the engines may hold at once; each game's creator sets each engine's own limit |
| `ENGINE_CPUS` | `1` | per-engine CPU limit |
| `PULL_TIMEOUT` | `600` | seconds before a stuck `docker pull` gives up |
| `NO_COLOR` | — | set to disable coloured output |

## License

`AGPL-3.0-or-later`; see [LICENSE](LICENSE).
