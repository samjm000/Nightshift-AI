"""Send a coding brief on stdin to a local LM Studio native chat endpoint."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlsplit


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_suffix(".json"))
    args = parser.parse_args()

    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        base = urlsplit(config["base_url"])
        address = ipaddress.ip_address(base.hostname)
        if (base.scheme not in {"http", "https"} or base.username is not None
                or base.path not in {"", "/"} or base.query or base.fragment
                or not (address.is_private or address.is_loopback)):
            raise ValueError("Use a private or loopback LM Studio base URL.")
        prompt = sys.stdin.read().strip()
        if not prompt:
            raise ValueError("Pass a coding brief on standard input.")

        payload = json.dumps({
            "model": config["model"],
            "reasoning": config["reasoning"],
            "max_output_tokens": config["max_output_tokens"],
            "store": False,
            "input": prompt,
        })
        windows_curl = shutil.which("curl.exe") if os.environ.get("WSL_DISTRO_NAME") else None
        result = subprocess.run(
            [windows_curl or "curl", "--silent", "--show-error", "--fail", "--noproxy", "*",
             "--connect-timeout", "8", "--max-time", str(config["timeout_seconds"]),
             "--header", "Content-Type: application/json", "--data-binary", "@-",
             f"{config['base_url'].rstrip('/')}/api/v1/chat"],
            input=payload,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            check=True,
        )
        response = json.loads(result.stdout)
        messages = [item["content"] for item in response["output"] if item["type"] == "message"]
        if not any(message.strip() for message in messages):
            raise ValueError("LM Studio returned no answer.")
        print("\n".join(messages))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"Local coder: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
