#!/usr/bin/env python3
"""Generate Argon2id APP_PASSWORD_HASH and DATA_ENCRYPTION_PASSWORD in .env (chmod 0600)."""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sys
from pathlib import Path

# Allow running directly via `python3 scripts/init_secrets.py` from repo root.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.auth import hash_password  # noqa: E402


def _read_existing_env(env_path: Path) -> tuple[list[str], dict[str, str]]:
    if not env_path.exists():
        return [], {}
    lines = env_path.read_text(encoding="utf-8").splitlines()
    parsed: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        parsed[key.strip()] = value.strip()
    return lines, parsed


def _upsert_env_lines(lines: list[str], updates: dict[str, str]) -> list[str]:
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={remaining.pop(key)}")
                continue
        new_lines.append(line)

    for key, value in remaining.items():
        new_lines.append(f"{key}={value}")
    return new_lines


def _write_env_secure(env_path: Path, lines: list[str]) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(lines).rstrip("\n") + "\n"
    fd = os.open(str(env_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    finally:
        os.chmod(env_path, 0o600)


def _obtain_password(args: argparse.Namespace) -> str:
    if args.password_env:
        pw = os.environ.get(args.password_env, "")
        if not pw:
            print(
                f"Error: Environment variable '{args.password_env}' is empty or unset.",
                file=sys.stderr,
            )
            sys.exit(1)
        if len(pw) < 8:
            print(
                "Error: Dashboard password must be at least 8 characters long.",
                file=sys.stderr,
            )
            sys.exit(1)
        return pw

    if args.non_interactive:
        print(
            "Error: --non-interactive requires --password-env <ENV_VAR_NAME>.",
            file=sys.stderr,
        )
        sys.exit(1)

    while True:
        pw = getpass.getpass("Enter dashboard login password (min 12 chars recommended): ")
        if len(pw) < 8:
            print("Password must be at least 8 characters. Please try again.", file=sys.stderr)
            continue
        confirm = getpass.getpass("Confirm dashboard login password: ")
        if pw != confirm:
            print("Passwords do not match. Please try again.", file=sys.stderr)
            continue
        return pw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Initialize APP_PASSWORD_HASH (Argon2id) and DATA_ENCRYPTION_PASSWORD "
            "in a chmod-0600 .env file without printing secrets."
        )
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to the .env file to create or update (default: .env).",
    )
    parser.add_argument(
        "--password-env",
        default=None,
        help="Name of an environment variable containing the plaintext dashboard password.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Disable interactive password prompts (requires --password-env).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate DATA_ENCRYPTION_PASSWORD even if one already exists in .env.",
    )
    args = parser.parse_args(argv)

    env_path = Path(args.env_file)
    existing_lines, existing_map = _read_existing_env(env_path)

    plain_password = _obtain_password(args)
    password_hash = hash_password(plain_password)

    updates: dict[str, str] = {"APP_PASSWORD_HASH": password_hash}
    generated_enc = False
    if args.force or not existing_map.get("DATA_ENCRYPTION_PASSWORD"):
        updates["DATA_ENCRYPTION_PASSWORD"] = secrets.token_urlsafe(32)
        generated_enc = True

    # Ensure sensible non-secret defaults exist if initializing a brand-new .env
    if not existing_lines:
        updates.setdefault("PUBLIC_ORIGIN", "https://swa.example.com")
        updates.setdefault("VAPID_SUBJECT", "mailto:you@example.com")
        updates.setdefault("COOKIE_SECURE", "true")
        updates.setdefault("RETENTION_DAYS", "7")
        updates.setdefault("ALLOW_DEBUG_SCREENSHOTS", "false")

    updated_lines = _upsert_env_lines(existing_lines, updates)
    _write_env_secure(env_path, updated_lines)

    print(f"Secrets written to {env_path} (permissions set to 0600).")
    print("  - APP_PASSWORD_HASH: updated (Argon2id)")
    if generated_enc:
        print("  - DATA_ENCRYPTION_PASSWORD: generated (256-bit random)")
    else:
        print("  - DATA_ENCRYPTION_PASSWORD: preserved existing value (use --force to rotate)")
    print()
    print("Next steps:")
    print("  1. Provision Cloudflare Tunnel (writes CLOUDFLARE_TUNNEL_TOKEN to .env):")
    print("       python3 scripts/setup_cloudflare.py")
    print("  2. Start the hardened Docker stack:")
    print("       docker compose up -d --build")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
