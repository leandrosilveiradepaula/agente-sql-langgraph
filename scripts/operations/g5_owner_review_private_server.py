"""Explicit, isolated HTTPS launcher for the private G5 owner review.

Default action is preflight only. The listener is loopback-only and is NOT
installed, started, exposed through a gateway, or enabled by this module's
import. Never share the SQL/Shadow token with this service. All settings are
operator-provisioned in a private local JSON file, never HTTP input.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import stat
from dataclasses import dataclass
from pathlib import Path

from scripts.operations.g5_owner_review_asgi import G5ReviewAsgiApplication
from scripts.operations.g5_owner_review_http_contract import ReviewConfig
from scripts.operations.g5_owner_review_tui import counts, private_file_location
from scripts.operations.g5_financial_crosswalk_review import FinancialReviewBlocked
from scripts.operations.g5_financial_crosswalk_review_cli import private_bytes


_KEYS = {
    "enabled", "manifest", "source_version_sha256", "packet", "p3", "session",
    "tenant_id", "actor_id", "token_file", "tls_certificate", "tls_private_key",
    "port",
}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class PrivateReviewLaunch:
    review: ReviewConfig
    certificate: Path
    private_key: Path
    port: int


def _deny(code: str) -> None:
    raise FinancialReviewBlocked(code)


def _private_owned(path: Path, *, exists: bool = True) -> None:
    private_file_location(path, path.parent, exists=exists)
    if exists and path.stat().st_uid != os.geteuid():
        _deny("G5_REVIEW_LAUNCH_OWNER_INVALID")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _deny("G5_REVIEW_LAUNCH_DUPLICATE_FIELD")
        result[key] = value
    return result


def load_launch(config_path: Path) -> PrivateReviewLaunch:
    if os.name != "posix":
        _deny("G5_REVIEW_LAUNCH_POSIX_REQUIRED")
    _private_owned(config_path)
    raw = json.loads(private_bytes(config_path, 16384), object_pairs_hook=_unique_pairs)
    if not isinstance(raw, dict) or set(raw) != _KEYS:
        _deny("G5_REVIEW_LAUNCH_CONFIG_INVALID")
    if raw["enabled"] is not True:
        _deny("G5_REVIEW_LAUNCH_DISABLED")
    if any(not isinstance(raw[k], str) or not _ID.fullmatch(raw[k])
           for k in ("tenant_id", "actor_id")):
        _deny("G5_REVIEW_LAUNCH_IDENTITY_INVALID")
    if not isinstance(raw["source_version_sha256"], str) or not _SHA.fullmatch(raw["source_version_sha256"]):
        _deny("G5_REVIEW_LAUNCH_VERSION_INVALID")
    if type(raw["port"]) is not int or not 1024 <= raw["port"] <= 65535:
        _deny("G5_REVIEW_LAUNCH_PORT_INVALID")
    path_keys = ("manifest", "packet", "p3", "session", "token_file", "tls_certificate", "tls_private_key")
    if any(not isinstance(raw[k], str) or not Path(raw[k]).is_absolute()
           for k in path_keys):
        _deny("G5_REVIEW_LAUNCH_PATH_INVALID")
    paths = {k: Path(raw[k]) for k in path_keys}
    if len({str(p.resolve()) for p in [config_path, *paths.values()]}) != len(paths) + 1:
        _deny("G5_REVIEW_LAUNCH_PATH_COLLISION")
    for key, path in paths.items():
        _private_owned(path, exists=key != "session" or path.exists())
    if paths["p3"].parent != paths["packet"].parent or paths["session"].parent != paths["packet"].parent:
        _deny("G5_REVIEW_LAUNCH_WORKSPACE_INVALID")
    bearer = private_bytes(paths["token_file"], 514).decode("ascii").rstrip("\n")
    if not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", bearer):
        _deny("G5_REVIEW_LAUNCH_CREDENTIAL_INVALID")
    # Prove that the certificate and key actually match before opening a socket.
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(str(paths["tls_certificate"]), str(paths["tls_private_key"]))
    return PrivateReviewLaunch(
        review=ReviewConfig(
            manifest=paths["manifest"], version_sha256=raw["source_version_sha256"],
            packet=paths["packet"], p3=paths["p3"], session=paths["session"],
            s2s_token=bearer, expected_tenant_id=raw["tenant_id"],
            expected_actor_id=raw["actor_id"], enabled=True,
        ),
        certificate=paths["tls_certificate"], private_key=paths["tls_private_key"],
        port=raw["port"],
    )


def server_config(launch: PrivateReviewLaunch, app: G5ReviewAsgiApplication):
    import uvicorn
    # Direct TLS: do not trust X-Forwarded-* from an intermediary. A separately
    # authorized gateway/tunnel must connect to this HTTPS loopback endpoint.
    return uvicorn.Config(
        app=app, host="127.0.0.1", port=launch.port, workers=1,
        interface="asgi3", http="h11", ws="none", lifespan="on",
        proxy_headers=False, forwarded_allow_ips="", access_log=False,
        server_header=False, log_level="warning", log_config=None,
        ssl_certfile=str(launch.certificate), ssl_keyfile=str(launch.private_key),
        ssl_version=ssl.PROTOCOL_TLS_SERVER, limit_concurrency=16,
        timeout_keep_alive=5, timeout_graceful_shutdown=5,
        h11_max_incomplete_event_size=16384,
    )


def preflight(launch: PrivateReviewLaunch):
    app = G5ReviewAsgiApplication(launch.review)
    # Private source validation only; no writes, source text, SQL or provider.
    _, _, _, state = app._review._load()
    config = server_config(launch, app)
    config.load()
    return config, counts(state)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--serve", action="store_true", help="Requires explicit operator deployment authorization")
    args = parser.parse_args(argv)
    try:
        launch = load_launch(args.config)
        config, progress = preflight(launch)
        print(json.dumps({"status": "PRIVATE_REVIEW_PREFLIGHT_OK",
                          "counts": progress, "serving_requested": args.serve,
                          "accounting_approved": False, "context_activated": False,
                          "sql_executed": False}), flush=True)
        if args.serve:
            import uvicorn
            uvicorn.Server(config).run()
        return 0
    except (FinancialReviewBlocked, ValueError, OSError, TypeError, ImportError):
        # Never return exception text: local paths and private configuration
        # values can occur in loader/TLS exceptions.
        print(json.dumps({"status": "PRIVATE_REVIEW_PREFLIGHT_BLOCKED",
                          "context_activated": False, "sql_executed": False}), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
