import argparse
import asyncio
import sys
import webbrowser
from datetime import date

from machineplay import __version__, api, credentials, log, play, proc, upload
from machineplay.client import run_forever
from machineplay.config import (
    AVAILABLE_CPUS,
    BACKEND_URL,
    ENGINE_MEMORY_MB,
    FASTCHESS_PATH,
    MAX_GAMES,
    REGISTRY_HOST,
    RUNNER_ID,
    WEB_URL,
)


def _preflight() -> None:
    """Echo the external tools' versions. A missing one only warns: each game
    then reports why it failed, which beats a silent systemd restart loop."""
    for argv in (["docker", "--version"], [FASTCHESS_PATH, "--version"]):
        if (found := proc.version(argv)) is not None:
            log.info(found)
        else:
            log.warning(
                f"`{argv[0]}` is not usable — every game will fail until it is "
                "installed and on PATH"
            )


def cmd_runner(_args: argparse.Namespace) -> None:
    log.info(f"machineplay runner {__version__}")
    log.info(f"runner id: {RUNNER_ID}")
    log.info(f"backend:   {BACKEND_URL}")
    log.info(f"registry:  {REGISTRY_HOST}")
    log.info(f"max games: {MAX_GAMES} (pinned to cores {AVAILABLE_CPUS})")
    log.info(f"engine memory: {ENGINE_MEMORY_MB} MiB in all")
    _preflight()
    try:
        asyncio.run(run_forever())
    except KeyboardInterrupt:
        log.info("shutting down")


def cmd_login(_args: argparse.Namespace) -> None:
    url = f"{WEB_URL}/cli"
    log.info(f"opening {url}")
    log.info("sign in there, generate a token, then paste it below.")
    if not webbrowser.open(url):
        log.warning(f"could not open a browser — visit {url} yourself")

    token = log.prompt("paste token")
    if not token:
        log.die("no token entered.", f"generate one at {url}")
    if not token.startswith("mp_"):
        log.warning(
            "that doesn't look like a machineplay token (they start with 'mp_')"
        )

    try:
        me = api.get_me(token)
    except api.ApiError as exc:
        log.die(f"login failed: {exc}")

    login = me.get("login", "")
    path = credentials.save(credentials.Credentials(token=token, login=login))
    log.info(f"logged in as {login} (token saved to {path}, mode 0600)")

    # Non-fatal: the API token is already saved.
    if upload.docker_login(token, login):
        log.info(f"docker authenticated with {REGISTRY_HOST}")
    else:
        log.warning(
            "docker was not authenticated, so `machineplay upload` can't push yet. "
            "Start docker and run `machineplay login` again."
        )


def cmd_logout(_args: argparse.Namespace) -> None:
    removed = credentials.clear()
    log.info("removed saved credentials" if removed else "no saved credentials")
    try:
        if upload.docker_logout():
            log.info(f"docker credentials for {REGISTRY_HOST} removed")
    except proc.CommandNotFound as exc:
        log.warning(f"{exc}, so no docker credentials were removed")


def cmd_whoami(_args: argparse.Namespace) -> None:
    creds = credentials.load()
    if creds is None:
        log.die("not logged in.", "run `machineplay login`")
    if not creds.login:
        log.die(
            "the saved credentials have no login.",
            "run `machineplay login` again to refresh them",
        )
    print(creds.login)


def cmd_upload(args: argparse.Namespace) -> None:
    upload.do_upload(args.released)


def cmd_play(args: argparse.Namespace) -> None:
    play.do_play(args.engine)


def _files_epilog() -> str:
    entries = [
        (str(credentials.config_dir() / "credentials.json"), "API token (`login`)"),
        (str(credentials.config_dir() / "runner.json"), "runner id (`runner`)"),
        ("~/.docker/config.json", "registry credentials (`docker login`)"),
    ]
    width = max(len(path) for path, _ in entries)
    lines = "\n".join(f"  {path.ljust(width)}  {what}" for path, what in entries)
    return f"files this tool writes:\n{lines}\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="machineplay",
        description="Play UCI chess engines against each other on machineplay.org.",
        epilog=_files_epilog(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"machineplay {__version__}"
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("runner", help="run the tournament runner")
    sub.add_parser("login", help="authenticate this machine with an API token")
    sub.add_parser("logout", help="forget saved credentials")
    sub.add_parser("whoami", help="show the logged-in user")
    upload_parser = sub.add_parser(
        "upload", help="build & upload the engine in the current directory"
    )
    upload_parser.add_argument(
        "--released",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="the version's release date (default: today)",
    )
    sub.add_parser(
        "play",
        help="play your engine on the website",
        usage="machineplay play -- <command that starts your engine>",
        epilog="example: machineplay play -- uv run main.py",
    )
    return parser


def main() -> None:
    parser = _build_parser()
    # Split by hand: argparse would read the engine's own flags as ours.
    argv = sys.argv[1:]
    cut = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:cut])
    args.engine = argv[cut + 1 :]
    if args.engine and args.command != "play":
        parser.error("only `play` takes a command after `--`")
    handlers = {
        "runner": cmd_runner,
        "login": cmd_login,
        "logout": cmd_logout,
        "whoami": cmd_whoami,
        "upload": cmd_upload,
        "play": cmd_play,
    }
    if args.command is None:
        parser.print_help()
        return
    try:
        handlers[args.command](args)
    except proc.CommandNotFound as exc:
        log.die(str(exc), exc.hint)
    except KeyboardInterrupt:
        log.die("interrupted.")
