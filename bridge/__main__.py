"""Command line: python -m bridge {ui,serve,set-key,new-client-key}"""

import argparse
import getpass
import logging
import sys
from pathlib import Path

import uvicorn

from .config import (
    CLIENT_KEY, get_secret, load_config, load_provider_keys, new_client_key, provider_key_name, set_secret,
)
from .server import create_app


def serve(config_path: Path):
    config = load_config(config_path)
    client_key = get_secret(CLIENT_KEY)
    if not client_key:
        sys.exit("No client key yet. Run: python -m bridge new-client-key")

    provider_keys = load_provider_keys(config)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    for name in config.providers:
        if name not in provider_keys:
            logging.warning("No API key stored for '%s'. If it needs one: python -m bridge set-key %s", name, name)

    print(f"Base URL: http://127.0.0.1:{config.port}/v1")
    if config.remote and config.remote.enabled:
        guard = "Cloudflare Access and the client key" if config.remote.access_team else "ONLY the client key"
        print(f"Remote access is ON for https://{config.remote.hostname}/v1, protected by {guard}.")
    # Loopback is fixed on purpose: remote access goes through a tunnel, never an open port.
    uvicorn.run(create_app(config, client_key, provider_keys), host="127.0.0.1", port=config.port, access_log=False)


def main():
    parser = argparse.ArgumentParser(prog="python -m bridge")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("ui", help="open the desktop app")
    commands.add_parser("serve", help="run the proxy without a window")
    commands.add_parser("new-client-key", help="create the key AI clients must send (replaces the old one)")
    commands.add_parser("set-key", help="store a provider API key").add_argument("provider")
    args = parser.parse_args()

    try:
        if args.command == "ui":
            from .ui import run  # imported here so that 'serve' does not load Qt

            sys.exit(run(args.config))
        elif args.command == "serve":
            serve(args.config)
        elif args.command == "new-client-key":
            print(f"{new_client_key()}\nCopy it now; restart the proxy to use it.")
        else:
            if args.provider not in load_config(args.config).providers:
                sys.exit(f"'{args.provider}' is not a provider in {args.config}")
            set_secret(provider_key_name(args.provider), getpass.getpass(f"API key for {args.provider}: "))
            print("Saved in Windows Credential Manager. Restart the proxy to use it.")
    except FileNotFoundError:
        sys.exit(f"{args.config} not found. Copy config.example.json to config.json first.")
    except ValueError as exc:  # includes pydantic's ValidationError
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
