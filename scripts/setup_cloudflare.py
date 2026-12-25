#!/usr/bin/env python3
"""Idempotently provision Cloudflare Tunnel, ingress rules, DNS CNAME, and .env token.

Reads CLOUDFLARE_API_TOKEN from the environment and NEVER prints any API or tunnel tokens.
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

CF_API_BASE = "https://api.cloudflare.com/client/v4"
DEFAULT_ZONE = "example.com"
DEFAULT_HOSTNAME = "swa.example.com"
DEFAULT_TUNNEL_NAME = "swa"
DEFAULT_SERVICE = "http://app:8000"


class CloudflareAPIError(RuntimeError):
    """Raised when the Cloudflare API returns a non-success response."""


def _cf_request(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> Any:
    url = f"{CF_API_BASE}{path}"
    resp = client.request(method, url, params=params, json=json_body)
    try:
        payload = resp.json()
    except Exception as exc:
        raise CloudflareAPIError(
            f"Cloudflare API {method} {path} returned HTTP {resp.status_code} (non-JSON body)"
        ) from exc

    if resp.status_code >= 400 or not payload.get("success", False):
        errors = payload.get("errors") or []
        summary = "; ".join(
            f"[{e.get('code', '?')}] {e.get('message', 'unknown error')}" for e in errors
        ) or f"HTTP {resp.status_code}"
        raise CloudflareAPIError(f"Cloudflare API {method} {path} failed: {summary}")

    return payload.get("result")


def find_zone_and_account(client: httpx.Client, zone_name: str) -> tuple[str, str]:
    zones = _cf_request(client, "GET", "/zones", params={"name": zone_name})
    if not zones:
        raise CloudflareAPIError(f"Zone '{zone_name}' not found in Cloudflare account.")
    zone = zones[0]
    zone_id = zone["id"]
    account_id = zone["account"]["id"]
    return zone_id, account_id


def get_or_create_tunnel(
    client: httpx.Client,
    account_id: str,
    tunnel_name: str,
) -> tuple[str, bool]:
    """Return (tunnel_id, created)."""
    tunnels = _cf_request(
        client,
        "GET",
        f"/accounts/{account_id}/cfd_tunnel",
        params={"name": tunnel_name, "is_deleted": "false"},
    )
    if tunnels:
        # Pick the first non-deleted tunnel matching exact name
        for t in tunnels:
            if t.get("name") == tunnel_name and not t.get("deleted_at"):
                return t["id"], False

    created = _cf_request(
        client,
        "POST",
        f"/accounts/{account_id}/cfd_tunnel",
        json_body={
            "name": tunnel_name,
            "config_src": "cloudflare",
        },
    )
    return created["id"], True


def configure_tunnel_ingress(
    client: httpx.Client,
    account_id: str,
    tunnel_id: str,
    hostname: str,
    service: str,
) -> dict[str, Any]:
    config_payload = {
        "config": {
            "ingress": [
                {
                    "hostname": hostname,
                    "service": service,
                },
                {
                    "service": "http_status:404",
                },
            ]
        }
    }
    return _cf_request(
        client,
        "PUT",
        f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations",
        json_body=config_payload,
    )


def upsert_dns_cname(
    client: httpx.Client,
    zone_id: str,
    hostname: str,
    tunnel_id: str,
) -> tuple[str, str]:
    """Create or update proxied CNAME hostname -> <tunnel_id>.cfargotunnel.com.

    Returns (record_id, action) where action is 'created', 'updated', or 'unchanged'.
    """
    target = f"{tunnel_id}.cfargotunnel.com"
    records = _cf_request(
        client,
        "GET",
        f"/zones/{zone_id}/dns_records",
        params={"name": hostname},
    )

    existing_cname = None
    for rec in records or []:
        if rec.get("name") == hostname and rec.get("type") == "CNAME":
            existing_cname = rec
            break
        if rec.get("name") == hostname and rec.get("type") in {"A", "AAAA"}:
            raise CloudflareAPIError(
                f"Conflicting {rec.get('type')} DNS record exists for {hostname} (id={rec.get('id')}). "
                "Remove it before provisioning the tunnel CNAME."
            )

    body = {
        "type": "CNAME",
        "name": hostname,
        "content": target,
        "proxied": True,
        "ttl": 1,
    }

    if existing_cname:
        if (
            existing_cname.get("content") == target
            and bool(existing_cname.get("proxied")) is True
        ):
            return existing_cname["id"], "unchanged"
        updated = _cf_request(
            client,
            "PATCH",
            f"/zones/{zone_id}/dns_records/{existing_cname['id']}",
            json_body=body,
        )
        return updated["id"], "updated"

    created = _cf_request(
        client,
        "POST",
        f"/zones/{zone_id}/dns_records",
        json_body=body,
    )
    return created["id"], "created"


def fetch_tunnel_token(client: httpx.Client, account_id: str, tunnel_id: str) -> str:
    token = _cf_request(
        client,
        "GET",
        f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/token",
    )
    if not isinstance(token, str) or not token.strip():
        raise CloudflareAPIError("Cloudflare returned an empty tunnel token.")
    return token.strip()


def update_env_file(env_path: Path, key: str, value: str) -> None:
    """Safely upsert KEY=value in .env with mode 0600, preserving all other lines."""
    env_path = env_path.resolve()
    env_path.parent.mkdir(parents=True, exist_ok=True)

    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    new_lines: list[str] = []
    replaced = False
    prefix = f"{key}="
    for line in lines:
        if line.startswith(prefix):
            if not replaced:
                new_lines.append(f"{key}={value}")
                replaced = True
        else:
            new_lines.append(line)

    if not replaced:
        new_lines.append(f"{key}={value}")

    content = "\n".join(new_lines) + "\n"

    # Atomic write with 0600 permissions so token is never world-readable
    fd, tmp_name = tempfile.mkstemp(prefix=".env.tmp.", dir=str(env_path.parent))
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, env_path)
        os.chmod(env_path, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def verify_provisioned_state(
    client: httpx.Client,
    account_id: str,
    zone_id: str,
    tunnel_id: str,
    hostname: str,
) -> dict[str, Any]:
    tunnel = _cf_request(client, "GET", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}")
    cfg = _cf_request(
        client, "GET", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations"
    )
    dns = _cf_request(
        client,
        "GET",
        f"/zones/{zone_id}/dns_records",
        params={"name": hostname, "type": "CNAME"},
    )
    return {
        "tunnel_status": tunnel.get("status"),
        "remote_config": tunnel.get("remote_config"),
        "ingress": (cfg or {}).get("config", {}).get("ingress", []),
        "dns_records": [
            {
                "id": r.get("id"),
                "name": r.get("name"),
                "type": r.get("type"),
                "content": r.get("content"),
                "proxied": r.get("proxied"),
            }
            for r in (dns or [])
        ],
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Idempotently provision Cloudflare Tunnel and DNS for Southwest Auto Check-In."
    )
    parser.add_argument("--zone", default=DEFAULT_ZONE, help=f"Cloudflare zone (default: {DEFAULT_ZONE})")
    parser.add_argument(
        "--hostname", default=DEFAULT_HOSTNAME, help=f"Public hostname (default: {DEFAULT_HOSTNAME})"
    )
    parser.add_argument(
        "--tunnel-name",
        default=DEFAULT_TUNNEL_NAME,
        help=f"Cloudflare Tunnel name (default: {DEFAULT_TUNNEL_NAME})",
    )
    parser.add_argument(
        "--service",
        default=DEFAULT_SERVICE,
        help=f"Origin service URL inside Docker network (default: {DEFAULT_SERVICE})",
    )
    parser.add_argument(
        "--account-id",
        default="",
        help="Optional Cloudflare account ID override (auto-discovered from zone if omitted)",
    )
    parser.add_argument(
        "--env-file",
        default=str(repo_root / ".env"),
        help="Path to .env file to update with CLOUDFLARE_TUNNEL_TOKEN (default: <repo>/.env)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    api_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not api_token:
        print(
            "ERROR: CLOUDFLARE_API_TOKEN environment variable is not set.",
            file=sys.stderr,
        )
        return 1

    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }

    try:
        with httpx.Client(headers=headers, timeout=30.0) as client:
            zone_id, discovered_account_id = find_zone_and_account(client, args.zone)
            account_id = args.account_id.strip() or discovered_account_id
            print(f"Zone: {args.zone} (id={zone_id}, account={account_id})")

            tunnel_id, created = get_or_create_tunnel(client, account_id, args.tunnel_name)
            state_label = "created" if created else "reused existing"
            print(f"Tunnel: {args.tunnel_name} (id={tunnel_id}, {state_label})")

            configure_tunnel_ingress(
                client, account_id, tunnel_id, args.hostname, args.service
            )
            print(
                f"Ingress: {args.hostname} -> {args.service} (catch-all -> http_status:404)"
            )

            record_id, dns_action = upsert_dns_cname(
                client, zone_id, args.hostname, tunnel_id
            )
            print(
                f"DNS CNAME: {args.hostname} -> {tunnel_id}.cfargotunnel.com "
                f"(proxied=True, id={record_id}, {dns_action})"
            )

            tunnel_token = fetch_tunnel_token(client, account_id, tunnel_id)
            env_path = Path(args.env_file)
            update_env_file(env_path, "CLOUDFLARE_TUNNEL_TOKEN", tunnel_token)
            mode = oct(stat.S_IMODE(env_path.stat().st_mode))
            print(
                f"Updated {env_path} with CLOUDFLARE_TUNNEL_TOKEN=[REDACTED] (mode={mode})"
            )

            verified = verify_provisioned_state(
                client, account_id, zone_id, tunnel_id, args.hostname
            )
            ingress_summary = ", ".join(
                f"{rule.get('hostname', '*')} -> {rule.get('service')}"
                for rule in verified["ingress"]
            )
            dns_summary = ", ".join(
                f"{r['type']} {r['name']} -> {r['content']} (proxied={r['proxied']})"
                for r in verified["dns_records"]
            )
            print(
                f"Verified: tunnel_status={verified['tunnel_status']}, "
                f"remote_config={verified['remote_config']}"
            )
            print(f"Verified ingress: {ingress_summary}")
            print(f"Verified DNS: {dns_summary}")
    except CloudflareAPIError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"ERROR: Network failure communicating with Cloudflare API: {type(exc).__name__}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
