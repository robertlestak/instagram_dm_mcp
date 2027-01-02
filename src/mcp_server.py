import fastmcp.server.http as fastmcp_http
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.server.middleware import Middleware
from mcp.server.streamable_http_manager import RequestBodyLimitMiddleware
from instagrapi import Client
from instagrapi.types import Location
from instagrapi.utils.video import read_video_metadata
from instagrapi.exceptions import (
    AccountSuspended,
    BadPassword,
    ChallengeError,
    ChallengeRequired,
    ClientLoginRequired,
    ClipConfigureError,
    ClipNotUpload,
    FeedbackRequired,
    LoginRequired,
    PhotoNotUpload,
    PleaseWaitFewMinutes,
    RateLimitError,
    SentryBlock,
    TwoFactorRequired,
)
import imageio_ffmpeg
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener
import argparse
import base64
import ipaddress
import sys
from typing import Optional, List, Dict, Any, Iterator, Tuple
import json
import os
import re
import subprocess
import tempfile
import time
from functools import partial
from contextlib import ExitStack, contextmanager, redirect_stdout
from datetime import datetime, timezone
from urllib.parse import unquote
from dotenv import load_dotenv
import requests
import logging
from pathlib import Path

from logger import configure_logging
from rate_limiter import rate_limited

# Load environment variables from .env file
load_dotenv()

# Set up logger. Without configure_logging() this logger has no handler, so
# everything it records below WARNING is discarded — including the whole
# sign-in trail.
configure_logging()
logger = logging.getLogger(__name__)

# Lets Pillow open HEIC/HEIF, the format iPhone originals come in.
register_heif_opener()

INSTRUCTIONS = """
This server is used to send messages to a user on Instagram.

If a tool reports that the server is not signed in, call instagram_auth_status and do
exactly what its next_step says. Do not assume a 2FA code is needed — the server often
holds its own, and some accounts never get one. Never ask anyone to send you a password
or a session cookie; those are configured on the server and must not pass through here.
"""

client = Client()


class AuthState:
    """Where the Instagram session stands, as the running server sees it.

    Sign-in is deliberately not a startup precondition. The server has to keep
    serving when a session is missing or expired, because the alternative —
    exiting — means a supervised container restarts and retries the login every
    few minutes, and repeated failed logins are what get accounts banned. Here
    the process stays up, reports what it needs, and waits to be given it.
    """

    def __init__(self) -> None:
        self.authenticated: bool = False
        # unconfigured | needs_login | needs_2fa | bad_totp_seed | blocked | authenticated
        self.state: str = "unconfigured"
        self.detail: str = "The server has not attempted a sign-in yet."
        self.username: Optional[str] = None
        self.password: Optional[str] = None
        self.totp_seed: Optional[str] = None
        # Credentials, all server-side only. None of these are ever accepted
        # through a tool call — see _adopt_sessionid for why that matters.
        self.sessionid: Optional[str] = None
        # Set once Instagram has rejected a code minted from the seed, so the
        # server stops offering "just try again" as the next step.
        self.totp_rejected: bool = False
        self.session_file: Optional[Path] = None
        self.session_dir: Optional[Path] = None

    @property
    def block_file(self) -> Optional[Path]:
        return self.session_dir / "login_blocked.json" if self.session_dir else None

    def set(self, state: str, detail: str) -> None:
        self.state = state
        self.detail = detail
        self.authenticated = state == "authenticated"


AUTH = AuthState()

# Tools that must stay reachable while signed out — they are how you sign in.
AUTH_TOOLS = {"instagram_auth_status", "instagram_login"}


class RequireAuth(Middleware):
    """Fail Instagram tools with an actionable message when signed out.

    Without this, every tool surfaces a different low-level instagrapi error
    when the session is missing, and the agent has no way to know that the fix
    is a sign-in rather than a retry.
    """

    async def on_call_tool(self, context, call_next):
        if context.message.name not in AUTH_TOOLS and not AUTH.authenticated:
            raise ToolError(
                f"Not signed in to Instagram ({AUTH.state}): {AUTH.detail} "
                f"Call instagram_auth_status for the next step."
            )
        return await call_next(context)


mcp = FastMCP(
   name="Instagram DMs",
   instructions=INSTRUCTIONS,
   middleware=[RequireAuth()],
)


def http_transport_options(transport: str) -> Dict[str, Any]:
    """Options for serving `transport` over HTTP, beyond host/port/path.

    streamable-http runs stateless. In stateful mode the session manager keeps a
    transport, its streams and a running task per Mcp-Session-Id until the client
    sends DELETE, and the clients this serves open a new session per call and
    never do: each one stayed in memory forever (~60 KB traced, more in RSS), which
    grew the deployed server by ~0.5 GB a day until the node ran out of memory.
    No tool keeps anything per MCP session — sign-in state is server-wide in AUTH —
    so every request can be served on its own. sse has no stateless mode.
    """
    return {"stateless_http": True} if transport == "streamable-http" else {}


class MediaSessionManager(fastmcp_http.FastMCPStreamableHTTPSessionManager):
    """fastmcp's streamable-http session manager, accepting bodies up to MAX_REQUEST_BODY_BYTES.

    The MCP SDK refuses a body over 4 MiB with a 413 before any tool runs, which is
    a 3 MB file as base64. Its manager takes a max_request_body_size, but fastmcp
    neither passes one nor has a setting for it, so the limiter is rebuilt here.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not isinstance(self.asgi_app, RequestBodyLimitMiddleware):
            raise RuntimeError(
                "The MCP SDK no longer limits request bodies through asgi_app; "
                "MediaSessionManager has to raise the limit some other way."
            )
        self.max_request_body_size = MAX_REQUEST_BODY_BYTES
        self.asgi_app = RequestBodyLimitMiddleware(self._handle_request, MAX_REQUEST_BODY_BYTES)


# fastmcp looks this name up each time it starts a streamable-http app, which is
# the only way in for mcp.run() and mcp.http_app() alike. If an upgrade renames
# it, the class statement above fails at import.
fastmcp_http.FastMCPStreamableHTTPSessionManager = MediaSessionManager


UNRECOVERABLE_LOGIN_ERRORS = (TwoFactorRequired, BadPassword, ChallengeRequired)

# Errors that prove a saved session is no longer usable, as opposed to a probe
# that merely failed to answer. Instagram returns 467 on the user-info endpoint
# for sessions that still authorize every other call, so "the probe raised" and
# "the session is dead" are genuinely different facts and only these say the
# latter. Treating the difference as one thing is what let a dead session sit
# reported as signed in until the first real tool call failed.
DEAD_SESSION_ERRORS = (
    LoginRequired,
    ClientLoginRequired,
    ChallengeRequired,
    AccountSuspended,
    SentryBlock,
)


def _is_loopback(host: str) -> bool:
    """Whether a bind address is reachable only from this machine."""
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def configure_caller_auth(transport: str, host: str) -> None:
    """Require a bearer token before exposing this server beyond loopback.

    MCP has no caller authentication of its own, and this server holds a live
    Instagram session — so anything that can reach the port can read every DM
    and send messages as the account, without needing any Instagram credential.
    A bind to 0.0.0.0 (the container default) plus an ingress route is enough to
    put that on the public internet.

    So a non-loopback bind without MCP_AUTH_TOKEN is refused rather than served.
    Failing closed is the only safe default here: the cost of a false stop is a
    puzzled operator, and the cost of a false start is a stranger with the
    account.
    """
    if transport == "stdio":
        return  # No listener; the parent process is the only caller.

    token = (os.getenv("MCP_AUTH_TOKEN") or "").strip()
    if token:
        mcp.auth = StaticTokenVerifier(
            tokens={token: {"client_id": "instagram-dm-mcp", "scopes": []}}
        )
        logger.info("Caller authentication enabled; requests need a bearer token.")
        return

    if _is_loopback(host):
        logger.warning(
            "No MCP_AUTH_TOKEN set. Serving unauthenticated on %s, which is reachable "
            "only from this machine. Set one before binding anywhere else.", host
        )
        return

    logger.error(
        f"Refusing to serve on {host} without MCP_AUTH_TOKEN. This server can read and "
        f"send DMs as the signed-in account, and nothing else would authenticate the "
        f"caller. Set MCP_AUTH_TOKEN, or bind to 127.0.0.1 and put your own "
        f"authenticated proxy in front."
    )
    print(
        f"Error: refusing to serve on {host} without MCP_AUTH_TOKEN (see the readme)",
        file=sys.stderr,
    )
    exit(1)


def _record_block(err: BaseException) -> None:
    """Remember a login failure that only a human can clear.

    Read back on the next start so a restarting container does not re-attempt
    the same doomed login on a loop.
    """
    if not AUTH.block_file:
        return
    try:
        AUTH.block_file.write_text(json.dumps({
            "username": AUTH.username,
            "error": type(err).__name__,
            "detail": str(err),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            # What the server had to work with at the time. If it gains a way to
            # produce a code later, the block no longer describes the situation.
            "had_totp_seed": bool(AUTH.totp_seed),
        }, indent=2))
    except Exception:  # noqa: BLE001
        logger.warning(f"Could not record the login block at {AUTH.block_file}")


def _read_block() -> Optional[Dict[str, Any]]:
    if not AUTH.block_file or not AUTH.block_file.exists():
        return None
    try:
        return json.loads(AUTH.block_file.read_text())
    except Exception:  # noqa: BLE001
        return {"error": "unknown", "detail": "unreadable block file"}


def _clear_block() -> None:
    if not AUTH.block_file:
        return
    try:
        AUTH.block_file.unlink()
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not clear {AUTH.block_file}: {e}")


def _save_session() -> bool:
    """Persist the session. Returns whether it actually reached disk.

    Persistence failing must never stop the server from serving: the sign-in
    itself succeeded, and the whole point of this module is that the process
    stays up and explains itself instead of exiting into a restart loop. An
    unwritable volume is exactly the case that used to kill startup here.
    """
    if not AUTH.session_file:
        return False
    try:
        client.dump_settings(AUTH.session_file)
        logger.info(f"Session saved to {AUTH.session_file}")
        return True
    except Exception as e:  # noqa: BLE001
        logger.error(
            f"Signed in, but could not save the session to {AUTH.session_file} ({e}). "
            f"Serving on the in-memory session; a restart will have to sign in again, "
            f"so make the volume writable."
        )
        return False


def _attempt_login(verification_code: str = "") -> Dict[str, Any]:
    """Log in, and translate the outcome into AuthState plus a tool-shaped dict."""
    if not AUTH.username or not AUTH.password:
        AUTH.set("unconfigured", "No username/password configured on the server.")
        return {"success": False, "state": AUTH.state, "message": AUTH.detail}

    # A TOTP seed makes 2FA fully headless: the code is derived here rather
    # than typed by a person, which is the only way an unattended restart can
    # get through 2FA on its own.
    used_generated_code = False
    if not verification_code and AUTH.totp_seed:
        try:
            verification_code = client.totp_generate_code(AUTH.totp_seed)
            used_generated_code = True
            logger.info("Generated a 2FA code from INSTAGRAM_TOTP_SEED")
        except Exception as e:  # noqa: BLE001
            # Do not fall through to a code-less login: Instagram answers that
            # with "2FA required", which reads as a rejected code and sends the
            # caller hunting for a fresh one when the seed is the actual problem.
            AUTH.set("bad_totp_seed", f"INSTAGRAM_TOTP_SEED is unusable: {e}")
            logger.error(
                f"Could not generate a code from INSTAGRAM_TOTP_SEED ({e}). Separators and "
                f"case are already normalised, so the value itself is not a base32 secret "
                f"(letters A-Z and digits 2-7). No login was attempted."
            )
            return {"success": False, "state": AUTH.state, "message": AUTH.detail}

    try:
        client.login(AUTH.username, AUTH.password, verification_code=verification_code)
    except TwoFactorRequired as e:
        _record_block(e)
        if used_generated_code:
            # The seed produced a well-formed code that Instagram rejected, so
            # the seed is wrong for this account. Retrying regenerates the same
            # wrong code — say so, or the caller loops.
            AUTH.totp_rejected = True
            AUTH.set(
                "needs_2fa",
                "Instagram rejected the code generated from INSTAGRAM_TOTP_SEED, so that "
                "seed does not belong to this account's authenticator.",
            )
            return {
                "success": False,
                "state": AUTH.state,
                "message": (
                    "The code generated from INSTAGRAM_TOTP_SEED was rejected. Calling this "
                    "again without a code will produce the same wrong code — the seed itself "
                    "needs fixing on the server, or set INSTAGRAM_SESSIONID instead. A single "
                    "code read from the user's authenticator can get in right now."
                ),
            }
        AUTH.set("needs_2fa", "Instagram wants a 2FA code for this sign-in.")
        return {
            "success": False,
            "state": AUTH.state,
            "message": (
                "Two-factor authentication required. Ask the user for the current "
                "6-digit code and call instagram_login again with verification_code set. "
                "Codes expire in about 30 seconds, so pass it promptly."
            ),
        }
    except UNRECOVERABLE_LOGIN_ERRORS as e:
        AUTH.set("blocked", f"{type(e).__name__}: {e}")
        _record_block(e)
        return {
            "success": False,
            "state": AUTH.state,
            "message": (
                f"Sign-in failed: {type(e).__name__}: {e}. This needs a person — check the "
                f"credentials, or open instagram.com and clear any pending challenge."
            ),
        }
    except Exception as e:  # noqa: BLE001
        AUTH.set("needs_login", f"{type(e).__name__}: {e}")
        return {"success": False, "state": AUTH.state, "message": f"Sign-in failed: {e}"}

    persisted = _save_session()
    _clear_block()
    AUTH.set(
        "authenticated",
        f"Signed in as @{AUTH.username}."
        + ("" if persisted else " The session could not be saved, so a restart will sign in again."),
    )
    logger.info(f"Signed in as @{AUTH.username}")
    return {"success": True, "state": AUTH.state, "message": AUTH.detail}


def _adopt_sessionid() -> bool:
    """Adopt a browser session supplied to the server as INSTAGRAM_SESSIONID.

    This is the way in for accounts whose 2FA is an approve-on-device push:
    Instagram issues no code for those, and the login API cannot wait for the
    tap, so a session established in a browser is the only thing that works.

    The value is read from the server's own environment and never crosses the
    MCP boundary. A sessionid is a bearer token for the entire account with a
    long life, so it must not pass through an agent, a tool call, or a chat
    transcript — unlike a 2FA code, it is worth stealing and reusable if it is.
    """
    if not AUTH.sessionid:
        return False

    logger.info("Adopting the session from INSTAGRAM_SESSIONID")
    try:
        client.login_by_sessionid(AUTH.sessionid)
    except Exception as e:  # noqa: BLE001
        logger.error(f"INSTAGRAM_SESSIONID was rejected ({type(e).__name__}: {e})")
        AUTH.set("needs_login", f"The configured sessionid was rejected: {type(e).__name__}.")
        return False

    # Resolve who we just became. The cookie carries the user id as its prefix,
    # which is the fallback when the user-info endpoint is unhappy.
    username = None
    try:
        username = client.account_info().username
    except Exception as e:  # noqa: BLE001
        logger.warning(f"account_info() after sessionid login failed: {e}")
        try:
            username = client.user_info_v1(int(AUTH.sessionid.split(":")[0])).username
        except Exception:  # noqa: BLE001
            username = AUTH.username

    if not username:
        AUTH.set("needs_login", "Signed in by sessionid but could not resolve the username.")
        return False

    # The sessionid may belong to a different account than the configured one,
    # so the session file follows the account actually obtained.
    AUTH.username = username
    if AUTH.session_dir:
        AUTH.session_file = AUTH.session_dir / f"{username}_session.json"
        try:
            (AUTH.session_dir / "current_user.txt").write_text(username)
        except Exception:  # noqa: BLE001
            pass

    persisted = _save_session()
    _clear_block()
    AUTH.set(
        "authenticated",
        f"Signed in as @{username} from a supplied browser session."
        + ("" if persisted else " The session could not be saved, so a restart will sign in again."),
    )
    logger.info(f"Signed in as @{username} via INSTAGRAM_SESSIONID")
    return True


def _load_session() -> bool:
    """Adopt an existing session file if it still works."""
    if not AUTH.session_file or not AUTH.session_file.exists():
        return False
    logger.info(f"Loading existing session from {AUTH.session_file}")
    try:
        client.load_settings(AUTH.session_file)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not read {AUTH.session_file}: {e}")
        return False
    try:
        info = client.account_info()
        AUTH.set("authenticated", f"Signed in as @{info.username} from a saved session.")
        logger.info(f"Session valid for @{info.username}")
        return True
    except DEAD_SESSION_ERRORS as e:
        # Instagram has said outright that this session is finished. Report the
        # failure rather than adopting it, so bootstrap_auth falls through to a
        # real sign-in. The device identifiers loaded above stay on the client,
        # so that sign-in still presents the fingerprint Instagram already
        # knows — which is what a challenge asks for on retry.
        logger.warning(f"Saved session is no longer valid ({type(e).__name__}: {e}).")
        return False
    except Exception as e:  # noqa: BLE001
        # Instagram's mobile API frequently returns 467 on the user-info
        # endpoint for browser-derived sessions that still authorize other
        # calls, so a failed probe is not proof the session is dead.
        if AUTH.sessionid:
            # ...but a supplied browser session is known-good and costs no login
            # attempt, so prefer it over a saved session that just failed. Without
            # this, setting INSTAGRAM_SESSIONID to recover from an expired session
            # would be silently ignored in favour of the expired file.
            logger.warning(
                f"account_info() probe failed ({e}); preferring the supplied "
                f"INSTAGRAM_SESSIONID over the saved session."
            )
            return False
        logger.warning(f"account_info() probe failed ({e}); trusting the loaded session.")
        AUTH.set("authenticated", "Signed in from a saved session (probe inconclusive).")
        return True


def bootstrap_auth() -> None:
    """Get as far toward a usable session as possible, without ever exiting."""
    if _load_session():
        return

    # A supplied browser session outranks a password login: it is already past
    # whatever 2FA the account uses, so it neither prompts nor risks a failed
    # login against the account.
    if _adopt_sessionid():
        return

    if not AUTH.username or not AUTH.password:
        AUTH.set(
            "unconfigured",
            "No saved session, and no username/password configured. Run auth.py, or set "
            "INSTAGRAM_USERNAME and INSTAGRAM_PASSWORD.",
        )
        logger.error(AUTH.detail)
        return

    blocked = _read_block()
    if blocked:
        # A block records that the login could not be completed with what the
        # server had at the time. A TOTP seed configured since then is a new
        # capability — it can now produce the code it was missing — so the block
        # no longer describes the situation and is worth one fresh attempt. If
        # that attempt fails too, it is re-recorded with had_totp_seed set and
        # later starts stop trying.
        if AUTH.totp_seed and not blocked.get("had_totp_seed"):
            logger.info(
                "A TOTP seed is configured now, but the recorded block predates it — "
                "clearing it and retrying the sign-in once."
            )
            _clear_block()
        else:
            AUTH.set(
                "blocked",
                f"A previous sign-in failed with {blocked.get('error')} at {blocked.get('at')} "
                f"({blocked.get('detail')}). No login was attempted.",
            )
            logger.error(
                f"{AUTH.detail} Call the instagram_login tool (with a 2FA code if needed) "
                f"or run auth.py; either clears {AUTH.block_file}."
            )
            return

    logger.info("No usable session; attempting a fresh login...")
    result = _attempt_login()
    if not result["success"]:
        logger.error(f"Startup sign-in incomplete ({AUTH.state}): {result['message']}")


@mcp.tool()
def instagram_auth_status() -> Dict[str, Any]:
    """Report whether the server is signed in to Instagram, and what it needs if not.

    Call this first whenever another tool reports that the server is not signed in.

    Returns:
        A dictionary with the current auth state and the next step to take.
    """
    # With a seed configured the server mints its own 2FA code, so the caller
    # should just trigger a login rather than going to the user for a code that
    # is neither needed nor, for push-approval accounts, ever issued.
    # Only when the seed is the deciding factor. States like blocked or
    # unconfigured are not fixed by another login attempt — advising one there
    # would drive exactly the repeated failed logins the block exists to stop.
    if AUTH.totp_seed and not AUTH.authenticated and AUTH.state not in ("blocked", "unconfigured"):
        if AUTH.state == "bad_totp_seed":
            step = (
                "INSTAGRAM_TOTP_SEED is not a usable base32 secret, so the server cannot "
                "generate a code. This is a server configuration problem that no 2FA code "
                "from the user will fix. Spacing and case are handled automatically, so the "
                "value itself is wrong — most likely a backup code or recovery phrase was "
                "copied instead of the authenticator key Instagram shows when you set up "
                "an authenticator app."
            )
        elif AUTH.totp_rejected:
            step = (
                "Instagram rejected the code the server generated, so INSTAGRAM_TOTP_SEED is "
                "not this account's authenticator seed. Do not call instagram_login without a "
                "code — it regenerates the same rejected code. Ask the user for one live code "
                "to get in now, and tell them the server's seed needs correcting (or "
                "INSTAGRAM_SESSIONID set) so restarts work unattended."
            )
        else:
            step = (
                "Call instagram_login with no verification_code. A TOTP seed is configured, "
                "so the server generates the 2FA code itself — do not ask the user for one."
            )
        return {
            "authenticated": False,
            "state": AUTH.state,
            "username": AUTH.username,
            "detail": AUTH.detail,
            "totp_seed_configured": True,
            "session_file": str(AUTH.session_file) if AUTH.session_file else None,
            "next_step": step,
        }

    next_step = {
        "authenticated": "Nothing to do.",
        "needs_2fa": (
            "Ask the user for the current 6-digit 2FA code, then call instagram_login "
            "with verification_code set. An 8-digit backup code works too. If their 2FA "
            "is an approve-on-device push, Instagram issues no code at all — tell the user "
            "the server operator needs to set INSTAGRAM_SESSIONID (or INSTAGRAM_TOTP_SEED) "
            "in the server's own configuration. Never ask anyone to paste a session cookie "
            "to you; it is a password-equivalent credential and must not pass through here."
        ),
        "needs_login": "Call instagram_login to retry the sign-in.",
        "blocked": (
            "A previous sign-in failed in a way that needs a person. If it was 2FA, ask "
            "the user for a fresh code and call instagram_login with verification_code, or "
            "tell the user to set INSTAGRAM_SESSIONID on the server when the account "
            "approves logins by push instead of by code. Otherwise the credentials or "
            "account need attention."
        ),
        "unconfigured": (
            "The server has no credentials. Set INSTAGRAM_USERNAME and "
            "INSTAGRAM_PASSWORD, or run auth.py, then restart."
        ),
    }.get(AUTH.state, "Call instagram_login.")

    return {
        "authenticated": AUTH.authenticated,
        "state": AUTH.state,
        "username": AUTH.username,
        "detail": AUTH.detail,
        "totp_seed_configured": bool(AUTH.totp_seed),
        "session_file": str(AUTH.session_file) if AUTH.session_file else None,
        "next_step": next_step,
    }


@mcp.tool()
@rate_limited("login")
def instagram_login(
    verification_code: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Sign in to Instagram, optionally completing two-factor authentication.

    Credentials are read from the server's own configuration and are never passed
    in through this tool. Only the 2FA code, which the user reads off their phone,
    comes from the caller.

    Args:
        verification_code: The current 6-digit 2FA code, if Instagram asked for one.
            These expire in about 30 seconds, so send it as soon as the user gives it.
        force: Sign in again even when the server believes it is already signed in.
            Use when tools fail with authentication errors despite a healthy status —
            a restored session is trusted without proof, so it can be silently stale.
    Returns:
        A dictionary with success status, the resulting auth state, and a message.
    """
    if AUTH.authenticated and not verification_code and not force:
        return {
            "success": True,
            "state": AUTH.state,
            "message": (
                f"Already signed in as @{AUTH.username}. If Instagram tools are failing "
                f"with authentication errors anyway, call again with force=true to "
                f"replace a session that has gone stale."
            ),
        }

    code = (verification_code or "").strip()
    if code:
        # An operator supplying a code is the human step the block was waiting
        # for, so stop refusing before trying it.
        _clear_block()

    result = _attempt_login(verification_code=code)
    logger.info(f"instagram_login via tool -> {result['state']}")
    return result


@mcp.tool()
@rate_limited("dm_send")
def send_message(message: str, username: str = "", thread_id: str = "") -> Dict[str, Any]:
    """Send an Instagram direct message, to a user by username or into an existing thread.

    Pass thread_id to post a plain message into a thread — the only way to reach a
    group chat, since a group has no username to address. Use list_chats to find the
    thread_id. Pass username instead to message one person in your one-to-one thread
    with them. Exactly one of the two is required.

    Args:
        message: The message text to send.
        username: Instagram username of the recipient, for a one-to-one message.
        thread_id: The thread to post into, for a group chat or any existing thread.
    Returns:
        A dictionary with success status and a status message.
    """
    if not message:
        return {"success": False, "message": "Message must be provided."}
    if bool(username) == bool(thread_id):
        return {"success": False, "message": "Specify username or thread_id, but not both."}
    try:
        if thread_id:
            dm = client.direct_send(message, thread_ids=[int(thread_id)])
            sent_to = "Message sent to thread."
        else:
            user_id = client.user_id_from_username(username)
            if not user_id:
                return {"success": False, "message": f"User '{username}' not found."}
            dm = client.direct_send(message, [user_id])
            sent_to = "Message sent to user."
        if dm:
            return {"success": True, "message": sent_to, "direct_message_id": getattr(dm, 'id', None)}
        else:
            return {"success": False, "message": "Failed to send message."}
    except ValueError:
        return {"success": False, "message": f"Invalid thread_id: '{thread_id}'."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("dm_send")
def reply_to_message(thread_id: str, message_id: str, message: str) -> Dict[str, Any]:
    """Send a quote reply to a specific message in an Instagram Direct Message thread.

    The reply renders in Instagram with the original message quoted above it, the same
    way a swipe-to-reply does in the app. Use list_chats to find the thread_id and
    list_messages to find the message_id you want to reply to.

    Args:
        thread_id: The thread ID containing the message being replied to.
        message_id: The ID of the message to quote.
        message: The reply text to send.
    Returns:
        A dictionary with success status and a status message.
    """
    if not thread_id or not message_id or not message:
        return {"success": False, "message": "thread_id, message_id and message must all be provided."}
    try:
        target = _find_message_in_thread(thread_id, message_id)
        if not target:
            return {
                "success": False,
                "message": f"Message '{message_id}' not found in the last 100 messages of thread '{thread_id}'.",
            }
        dm = client.direct_send(message, thread_ids=[int(thread_id)], reply_to_message=target)
        if dm:
            return {
                "success": True,
                "message": "Reply sent.",
                "direct_message_id": getattr(dm, 'id', None),
                "replied_to_message_id": message_id,
            }
        else:
            return {"success": False, "message": "Failed to send reply."}
    except Exception as e:
        return {"success": False, "message": str(e)}


# Media attachments reach the server one of three ways. A path only works when
# the caller shares the server's filesystem, which a remote client never does -
# a file it just made is on its own disk, not this container's. A url covers
# anything already hosted; base64 covers a file that only exists client-side.
MAX_MEDIA_BYTES = {"photo": 25 * 1024 * 1024, "video": 100 * 1024 * 1024}
# The largest streamable-http request body accepted: the largest media as base64
# (4 characters per 3 bytes, padded), plus room for the JSON around it.
JSON_ENVELOPE_BYTES = 4 * 1024 * 1024
MAX_REQUEST_BODY_BYTES = (max(MAX_MEDIA_BYTES.values()) + 2) // 3 * 4 + JSON_ENVELOPE_BYTES
# Characters of base64 decoded at a time; a multiple of 4, so each piece decodes alone.
BASE64_CHUNK = 1024 * 1024
MEDIA_EXTENSIONS = {"photo": {".jpg", ".jpeg", ".png", ".webp", ".heic"}, "video": {".mp4"}}

# ISO-BMFF major brands of HEIF stills. MP4 shares the container, so the brand
# is the only way to tell a HEIC photo from a video by its bytes.
HEIF_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs", b"mif1", b"msf1"}


def _sniff_extension(data: bytes) -> Optional[str]:
    """Name a file's format from its leading bytes, for sources with no filename."""
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:8] == b"ftyp":
        return ".heic" if data[8:12] in HEIF_BRANDS else ".mp4"
    return None


def _is_heif(local: Path) -> bool:
    with local.open("rb") as f:
        return _sniff_extension(f.read(12)) == ".heic"


def _heif_to_jpeg(source: Path, directory: Path) -> Path:
    """Convert a HEIC/HEIF photo to JPEG, which instagrapi and Instagram take.

    pillow-heif applies the file's own rotation while decoding, so the pixels
    come out upright and no EXIF orientation is carried over to rotate them twice.
    """
    target = directory / f"{source.stem}-converted.jpg"
    with Image.open(source) as image:
        image.convert("RGB").save(target, "JPEG", quality=95)
    return target


def _fetch_media_url(url: str, limit: int) -> bytes:
    """Download a url into memory, refusing anything over limit bytes."""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        raise ValueError("Media url must be http or https.")
    with requests.get(url, stream=True, timeout=30) as response:
        response.raise_for_status()
        chunks, size = [], 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            size += len(chunk)
            if size > limit:
                raise ValueError(f"Media at url is larger than {limit // (1024 * 1024)} MB.")
            chunks.append(chunk)
    return b"".join(chunks)


def _write_base64(data: str, target: Path) -> None:
    """Decode base64 text into target a piece at a time.

    The HTTP layer already holds a large upload several times over while the tool
    runs. Decoding it whole would add a copy of the text and one of the file.
    """
    if data.find("=", 0, -2) != -1:
        raise ValueError("Padding before the end of the base64 data.")
    with target.open("wb") as f:
        for start in range(0, len(data), BASE64_CHUNK):
            f.write(base64.b64decode(data[start:start + BASE64_CHUNK], validate=True))


@contextmanager
def _media_file(kind: str, path: str, url: str, data_base64: str, name: str = "") -> Iterator[Path]:
    """Yield a local file for exactly one of path, url or base64 data.

    name is what the caller's arguments are called in errors, if not the kind.

    url and base64 sources are written to a temporary file named with the
    extension their bytes declare, because instagrapi picks the upload format
    from the suffix. A HEIC/HEIF photo, from any source, is converted to JPEG
    first. Temporary files are removed once the send returns.
    """
    name = name or kind
    sources = [s for s in (path, url, data_base64) if s]
    if len(sources) != 1:
        raise ValueError(f"Specify exactly one of {name}_path, {name}_url or {name}_base64.")
    allowed = MEDIA_EXTENSIONS[kind]

    if path:
        local = Path(path)
        if not local.exists():
            raise ValueError(f"{name.capitalize()} file not found on the server: {path}")

    with tempfile.TemporaryDirectory(prefix="ig-mcp-") as directory:
        if not path:
            limit = MAX_MEDIA_BYTES[kind]
            download = Path(directory) / "upload"
            if url:
                download.write_bytes(_fetch_media_url(url, limit))
            else:
                if len(data_base64) // 4 * 3 - data_base64.count("=", -2) > limit:
                    raise ValueError(f"{name.capitalize()} is larger than {limit // (1024 * 1024)} MB.")
                try:
                    _write_base64(data_base64, download)
                except ValueError:
                    raise ValueError(f"{name}_base64 is not valid base64.")

            with download.open("rb") as f:
                suffix = _sniff_extension(f.read(12))
            if suffix not in allowed:
                raise ValueError(
                    f"Unsupported {name} format; expected one of {', '.join(sorted(allowed))}."
                )
            local = download.rename(download.with_suffix(suffix))
        if kind == "photo" and _is_heif(local):
            local = _heif_to_jpeg(local, Path(directory))
        yield local


def _send_media(kind: str, username: str, thread_id: str, path: str, url: str, data_base64: str) -> Dict[str, Any]:
    """Send a photo or video to one user or into a thread."""
    if bool(username) == bool(thread_id):
        return {"success": False, "message": "Specify username or thread_id, but not both."}
    send = client.direct_send_photo if kind == "photo" else client.direct_send_video
    try:
        with _media_file(kind, path, url, data_base64) as local:
            if thread_id:
                try:
                    thread_ids = [int(thread_id)]
                except ValueError:
                    return {"success": False, "message": f"Invalid thread_id: '{thread_id}'."}
                result = send(local, thread_ids=thread_ids)
                sent_to = f"{kind.capitalize()} sent to thread."
            else:
                user_id = client.user_id_from_username(username)
                if not user_id:
                    return {"success": False, "message": f"User '{username}' not found."}
                result = send(local, [user_id])
                sent_to = f"{kind.capitalize()} sent to user."
        if result:
            return {"success": True, "message": sent_to, "direct_message_id": getattr(result, 'id', None)}
        return {"success": False, "message": f"Failed to send {kind}."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("dm_send")
def send_photo_message(
    username: str = "",
    thread_id: str = "",
    photo_path: str = "",
    photo_url: str = "",
    photo_base64: str = "",
) -> Dict[str, Any]:
    """Send a photo via Instagram direct message, to a user by username or into an existing thread.

    Pass thread_id to post into a thread — the only way to reach a group chat. Use
    list_chats to find it. Pass username instead to send to one person. Exactly one of
    the two is required.

    Give the photo as exactly one of photo_path, photo_url or photo_base64. photo_path
    is read from the server's own filesystem, so a file on the caller's machine has to
    be sent as photo_base64 (or hosted and sent as photo_url). JPG, PNG, WebP and
    HEIC are accepted, up to 25 MB; HEIC is converted to JPEG before sending.

    Args:
        username: Instagram username of the recipient, for a one-to-one message.
        thread_id: The thread to post into, for a group chat or any existing thread.
        photo_path: Path to the photo on the server.
        photo_url: http(s) url the server downloads the photo from.
        photo_base64: The photo's bytes, base64-encoded.
    Returns:
        A dictionary with success status and a status message.
    """
    return _send_media("photo", username, thread_id, photo_path, photo_url, photo_base64)


@mcp.tool()
@rate_limited("dm_send")
def send_video_message(
    username: str = "",
    thread_id: str = "",
    video_path: str = "",
    video_url: str = "",
    video_base64: str = "",
) -> Dict[str, Any]:
    """Send a video via Instagram direct message, to a user by username or into an existing thread.

    Pass thread_id to post into a thread — the only way to reach a group chat. Use
    list_chats to find it. Pass username instead to send to one person. Exactly one of
    the two is required.

    Give the video as exactly one of video_path, video_url or video_base64. video_path
    is read from the server's own filesystem, so a file on the caller's machine has to
    be sent as video_base64 (or hosted and sent as video_url). Only H.264 MP4 is
    accepted, up to 100 MB.

    Args:
        username: Instagram username of the recipient, for a one-to-one message.
        thread_id: The thread to post into, for a group chat or any existing thread.
        video_path: Path to the video on the server.
        video_url: http(s) url the server downloads the video from.
        video_base64: The video's bytes, base64-encoded.
    Returns:
        A dictionary with success status and a status message.
    """
    return _send_media("video", username, thread_id, video_path, video_url, video_base64)


# Instagram's feed accepts width:height from 4:5 (portrait) to 1.91:1
# (landscape). Anything outside is refused by Instagram or silently cropped, and
# which part survives a crop is a decision for the person composing the post.
FEED_MIN_RATIO = (4, 5)
FEED_MAX_RATIO = (191, 100)
CAROUSEL_MIN_ITEMS = 2
CAROUSEL_MAX_ITEMS = 10
ORIENTATION_TAG = 0x0112


def _instagram_error(e: Exception) -> Dict[str, Any]:
    """Turn an instagrapi failure into the server's standard tool error.

    Feed uploads hit Instagram's account-protection paths more than any other
    call, and its raw exceptions say little about what to do next. These name
    the fix, and a dead session also flips AuthState so the other tools stop
    being attempted on it.
    """
    if isinstance(e, (LoginRequired, ClientLoginRequired)):
        AUTH.set("needs_login", f"Instagram ended the session: {type(e).__name__}.")
        return {
            "success": False,
            "message": (
                "Instagram session has expired. Call instagram_auth_status for the next step; "
                "nothing was published."
            ),
        }
    if isinstance(e, ChallengeError):
        return {
            "success": False,
            "message": (
                f"Instagram raised a checkpoint ({type(e).__name__}). A person has to open "
                "the Instagram app or instagram.com and clear it before retrying."
            ),
        }
    if isinstance(e, (PleaseWaitFewMinutes, RateLimitError, FeedbackRequired, SentryBlock)):
        return {
            "success": False,
            "rate_limited": True,
            "message": (
                f"Instagram is rate-limiting this account ({type(e).__name__}: {e}). "
                "Wait before trying again; retrying now makes a block more likely."
            ),
        }
    return {"success": False, "message": str(e)}


def _upright(image: Image.Image) -> Tuple[Image.Image, bool]:
    """The image as it is shown, with its EXIF rotation applied, and whether it had one."""
    rotated = image.getexif().get(ORIENTATION_TAG, 1) != 1
    return (ImageOps.exif_transpose(image) if rotated else image), rotated


def _is_upright_jpeg(source: Path, image: Image.Image, rotated: bool) -> bool:
    return image.format == "JPEG" and not rotated and source.suffix.lower() in {".jpg", ".jpeg"}


def _feed_jpeg(source: Path, target: Path, label: str) -> Path:
    """Check a photo fits the feed and return it as an upright JPEG, at target if re-encoded.

    instagrapi refuses PNG for feed posts, and an EXIF-rotated JPEG would be
    measured and shown sideways, so anything but an upright JPEG is re-encoded.
    Never crops: an out-of-range ratio is an error naming it.
    """
    with Image.open(source) as image:
        upright, rotated = _upright(image)
        width, height = upright.size
        if width * FEED_MIN_RATIO[1] < height * FEED_MIN_RATIO[0] or (
            width * FEED_MAX_RATIO[1] > height * FEED_MAX_RATIO[0]
        ):
            raise ValueError(
                f"{label} is {width}x{height}, an aspect ratio of {width / height:.2f}:1. "
                "Instagram feed posts must be between 4:5 (0.80:1) and 1.91:1; crop it "
                "before posting."
            )
        if _is_upright_jpeg(source, image, rotated):
            return source
        upright.convert("RGB").save(target, "JPEG", quality=95)
        return target


def _published(media, location: Optional[Location] = None) -> Dict[str, Any]:
    result = {
        "success": True,
        "message": "Published to the feed.",
        "media_id": str(media.id),
        "code": media.code,
        "url": f"https://www.instagram.com/p/{media.code}/",
    }
    if location is not None:
        result["location"] = {"pk": str(location.pk), "name": location.name, "lat": location.lat, "lng": location.lng}
    return result


def _location_candidate(location: Location) -> Dict[str, Any]:
    return {
        "pk": str(location.pk),
        "name": location.name,
        "address": location.address or "",
        "city": location.city or "",
        "lat": location.lat,
        "lng": location.lng,
    }


def _search_places(query: str, lat: Optional[float], lng: Optional[float]) -> List[Location]:
    # Without coordinates instagrapi's own default point is used; the query
    # still finds named places elsewhere, just ranked with less help.
    if lat is None or lng is None:
        return client.fbsearch_places(query)
    return client.fbsearch_places(query, float(lat), float(lng))


class NoLocationMatch(ValueError):
    def __init__(self, message: str, candidates: List[Dict[str, Any]]) -> None:
        super().__init__(message)
        self.candidates = candidates


def _resolve_location(location: Optional[Dict[str, Any]]) -> Optional[Location]:
    """Turn the tools' location argument into a complete instagrapi Location.

    Runs before anything is uploaded, so a post is never published without the
    location that was asked for: anything that cannot be resolved raises.
    """
    if location is None:
        return None
    if not isinstance(location, dict):
        raise ValueError('location must be an object: {"pk": ...} or {"name": ..., "lat": ..., "lng": ...}.')
    unknown = set(location) - {"pk", "name", "lat", "lng"}
    if unknown:
        raise ValueError(f"location has unsupported keys {', '.join(sorted(unknown))}.")
    pk, name = location.get("pk"), location.get("name")
    if bool(pk) == bool(name):
        raise ValueError('location needs exactly one of "pk" or "name".')
    if pk:
        if set(location) != {"pk"}:
            raise ValueError('A location "pk" is used as is; drop lat and lng.')
        return client.location_complete(client.location_info(int(pk)))
    lat, lng = location.get("lat"), location.get("lng")
    if (lat is None) != (lng is None):
        raise ValueError("location lat and lng go together; give both or neither.")
    found = _search_places(str(name), lat, lng)
    if not found:
        raise NoLocationMatch(
            f'No Instagram location matches "{name}". Nothing was published; use '
            "search_locations to find the place and pass its pk.",
            [],
        )
    wanted = str(name).strip().casefold()
    best = next((place for place in found if (place.name or "").strip().casefold() == wanted), found[0])
    return client.location_complete(best)


# Instagram's media_type for what photo_upload, clip_upload and album_upload publish.
MEDIA_TYPE_PHOTO = 1
MEDIA_TYPE_VIDEO = 2
MEDIA_TYPE_ALBUM = 8
# taken_at is Instagram's clock, the call start is ours; allow them to disagree.
PUBLISHED_CLOCK_SKEW_SECONDS = 120


def _published_anyway(started: float, media_type: int, caption: str):
    """The post a failed upload call made anyway, if the account's newest media shows one.

    instagrapi makes more requests after a post is configured, and one of
    those failing (a 404 from qe/expose, for one) raises although the post is
    live. Retrying would publish it twice, so look for it instead.
    """
    listings = [(client.user_medias, 3)]
    if media_type == MEDIA_TYPE_VIDEO:
        # A Reel kept out of the feed may only be listed among the Reels. Pinned
        # ones come first there, so look further than the newest three.
        listings = [(client.user_clips, 12), (client.user_medias, 12)]
    for listing, amount in listings:
        try:
            medias = listing(client.user_id, amount)
        except Exception:  # noqa: BLE001
            logger.warning("Could not check recent media after a failed upload", exc_info=True)
            continue
        for media in medias:
            if (
                media.media_type == media_type
                and media.taken_at.timestamp() >= started - PUBLISHED_CLOCK_SKEW_SECONDS
                and (media.caption_text or "").strip() == caption.strip()
            ):
                return media
    return None


def _upload(upload: partial, media_type: int, caption: str, location: Optional[Location]) -> Dict[str, Any]:
    started = time.time()
    try:
        if location is None:
            return _published(upload(caption))
        return _published(upload(caption, location=location), location)
    except Exception as e:  # noqa: BLE001
        media = _published_anyway(started, media_type, caption)
        if media is None:
            return _instagram_error(e)
        logger.warning("Upload raised after publishing %s: %s", media.code, e)
        result = _published(media, location)
        result["warning"] = f"Published, but Instagram returned an error afterwards: {e}"
        return result


# The slot is reserved here rather than on the tools, so a call refused for bad
# input does not spend one of the day's few publishes.
@rate_limited("feed_publish")
def _publish_photo(path: Path, caption: str, location: Optional[Location] = None) -> Dict[str, Any]:
    return _upload(partial(client.photo_upload, path), MEDIA_TYPE_PHOTO, caption, location)


@rate_limited("feed_publish")
def _publish_album(paths: List[Path], caption: str, location: Optional[Location] = None) -> Dict[str, Any]:
    return _upload(partial(client.album_upload, paths), MEDIA_TYPE_ALBUM, caption, location)


@mcp.tool()
def post_photo(
    caption: str = "",
    photo_path: str = "",
    photo_url: str = "",
    photo_base64: str = "",
    location: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Publish a single photo to this account's own Instagram feed.

    Give the photo as exactly one of photo_path, photo_url or photo_base64, with the
    same rules as send_photo_message: JPG, PNG, WebP or HEIC up to 25 MB, converted
    to JPEG before upload. Its aspect ratio must be between 4:5 (portrait) and
    1.91:1 (landscape); nothing is cropped, an image outside that is refused.

    location tags the post with a place: either {"pk": "<pk>"} from search_locations,
    used as is, or {"name": "Grace Bay"}, optionally with "lat" and "lng" to narrow
    the search. A name takes the exact (case-insensitive) match, else the top result;
    a name that matches nothing is refused with success false before anything is
    uploaded. The reply's location is the place actually tagged.

    Feed publishing is paced to protect the account: at most 1 post per 10 minutes
    and 4 per 24 hours across post_photo, post_carousel and post_reel. A call over the
    limit returns success false with retry_at, the time the next post is allowed.

    Args:
        caption: The post's caption.
        photo_path: Path to the photo on the server.
        photo_url: http(s) url the server downloads the photo from.
        photo_base64: The photo's bytes, base64-encoded.
        location: Optional place to tag, {"pk": ...} or {"name": ..., "lat": ..., "lng": ...}.
    Returns:
        A dictionary with success, media_id, code and url (https://www.instagram.com/p/<code>/),
        location ({pk, name, lat, lng}) when one was tagged, and warning when Instagram
        raised an error after the post went up.
    """
    try:
        with ExitStack() as stack:
            local = stack.enter_context(_media_file("photo", photo_path, photo_url, photo_base64))
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ig-mcp-")))
            jpeg = _feed_jpeg(local, directory / "feed.jpg", "The photo")
            place = _resolve_location(location)
            if place is None:
                return _publish_photo(jpeg, caption)
            return _publish_photo(jpeg, caption, place)
    except NoLocationMatch as e:
        return {"success": False, "message": str(e), "candidates": e.candidates}
    except Exception as e:  # noqa: BLE001
        return _instagram_error(e)


@mcp.tool()
def post_carousel(
    caption: str = "",
    items: Optional[List[Dict[str, str]]] = None,
    location: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Publish 2 to 10 photos as one carousel post on this account's own feed.

    items is the slides in order, each an object with exactly one of photo_path,
    photo_url or photo_base64, under the same rules as post_photo (JPG, PNG, WebP or
    HEIC up to 25 MB, aspect ratio between 4:5 and 1.91:1, never cropped). Every
    item is checked before anything is uploaded. Video slides are not supported.

    location tags the post with a place, as in post_photo: {"pk": ...} or
    {"name": ..., "lat": ..., "lng": ...}, refused before upload if nothing matches.

    Shares its pacing with post_photo and post_reel: at most 1 post per 10 minutes and
    4 per 24 hours. A call over the limit returns success false with retry_at.

    Args:
        caption: The post's caption.
        items: The slides, e.g. [{"photo_url": "https://..."}, {"photo_path": "/data/b.heic"}].
        location: Optional place to tag, {"pk": ...} or {"name": ..., "lat": ..., "lng": ...}.
    Returns:
        A dictionary with success, media_id, code and url (https://www.instagram.com/p/<code>/),
        location ({pk, name, lat, lng}) when one was tagged, and warning when Instagram
        raised an error after the post went up.
    """
    items = items or []
    if not CAROUSEL_MIN_ITEMS <= len(items) <= CAROUSEL_MAX_ITEMS:
        return {
            "success": False,
            "message": (
                f"A carousel needs {CAROUSEL_MIN_ITEMS} to {CAROUSEL_MAX_ITEMS} items; got "
                f"{len(items)}. Use post_photo for a single photo."
            ),
        }
    try:
        with ExitStack() as stack:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ig-mcp-")))
            paths = []
            for number, item in enumerate(items, start=1):
                if not isinstance(item, dict):
                    raise ValueError(f"Item {number} must be an object with photo_path, photo_url or photo_base64.")
                unknown = set(item) - {"photo_path", "photo_url", "photo_base64"}
                if unknown:
                    raise ValueError(
                        f"Item {number} has unsupported keys {', '.join(sorted(unknown))}; "
                        "only photos are supported."
                    )
                try:
                    local = stack.enter_context(_media_file(
                        "photo",
                        item.get("photo_path", ""),
                        item.get("photo_url", ""),
                        item.get("photo_base64", ""),
                    ))
                except ValueError as e:
                    raise ValueError(f"Item {number}: {e}") from e
                paths.append(_feed_jpeg(local, directory / f"feed-{number}.jpg", f"Item {number}"))
            place = _resolve_location(location)
            if place is None:
                return _publish_album(paths, caption)
            return _publish_album(paths, caption, place)
    except NoLocationMatch as e:
        return {"success": False, "message": str(e), "candidates": e.candidates}
    except Exception as e:  # noqa: BLE001
        return _instagram_error(e)


@mcp.tool()
@rate_limited("search")
def search_locations(
    query: str,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    count: int = 5,
) -> Dict[str, Any]:
    """Search Instagram's places, to pick the exact location to tag in post_photo, post_carousel or post_reel.

    Pass a candidate's pk as location {"pk": ...} to tag exactly that place. This is a
    read-only search and does not count against the feed publishing limit.

    Args:
        query: Place name to search for, e.g. "Carrizo Plain National Monument".
        lat: Optional latitude to search near; give it with lng.
        lng: Optional longitude to search near; give it with lat.
        count: Maximum number of candidates to return (default 5).
    Returns:
        A dictionary with success and locations, each with pk, name, address, city, lat and lng.
    """
    if not query:
        return {"success": False, "message": "Search query must be provided."}
    if (lat is None) != (lng is None):
        return {"success": False, "message": "lat and lng go together; give both or neither."}
    try:
        found = _search_places(query, lat, lng)[: max(int(count), 0)]
        locations = [_location_candidate(place) for place in found]
        return {"success": True, "locations": locations, "count": len(locations)}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "message": str(e)}


# Stories are shown full-screen at 9:16. Phone cameras mostly shoot 4:3, so a
# source of any other shape is fitted onto a black canvas of this size rather
# than refused, and never cropped. Within 1% of 9:16 counts as 9:16, so an
# odd pixel of rounding does not add a border.
STORY_SIZE = (1080, 1920)
STORY_RATIO_TOLERANCE = 0.01
STORY_MAX_VIDEO_SECONDS = 60
STORY_SOURCES = ("photo_path", "photo_url", "photo_base64", "video_path", "video_url", "video_base64")
# Fit inside the canvas, centre it on black, and leave the pixels square.
STORY_PAD_FILTER = (
    f"scale={STORY_SIZE[0]}:{STORY_SIZE[1]}:force_original_aspect_ratio=decrease,"
    f"pad={STORY_SIZE[0]}:{STORY_SIZE[1]}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
)


def _is_story_ratio(width: int, height: int) -> bool:
    return abs((width * 16) / (height * 9) - 1) <= STORY_RATIO_TOLERANCE


def _padded_note(width: int, height: int) -> str:
    return (
        f" The {width}x{height} source is not 9:16, so it was padded onto a "
        f"{STORY_SIZE[0]}x{STORY_SIZE[1]} black canvas."
    )


def _story_photo(source: Path, target: Path) -> Tuple[Path, Optional[Tuple[int, int]]]:
    """Return the photo as an upright JPEG for a story, and its size if it had to be padded."""
    with Image.open(source) as image:
        upright, rotated = _upright(image)
        width, height = upright.size
        if _is_story_ratio(width, height):
            if _is_upright_jpeg(source, image, rotated):
                return source, None
            upright.convert("RGB").save(target, "JPEG", quality=95)
            return target, None
        fitted = ImageOps.contain(upright.convert("RGB"), STORY_SIZE, Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", STORY_SIZE, (0, 0, 0))
        canvas.paste(fitted, ((STORY_SIZE[0] - fitted.width) // 2, (STORY_SIZE[1] - fitted.height) // 2))
        canvas.save(target, "JPEG", quality=95)
        return target, (width, height)


def _ffmpeg(*args: str) -> None:
    """Run the ffmpeg that ships with imageio-ffmpeg, so no system install is needed."""
    result = subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-v", "error", "-y", *args],
        capture_output=True,
        text=True,
        timeout=600,
    )
    if result.returncode != 0:
        raise ValueError(f"Could not process the video: {result.stderr.strip()[-500:]}")


def _video_info(source: Path) -> Dict[str, Any]:
    """The video's duration and its size as displayed, after any rotation flag."""
    try:
        frames = imageio_ffmpeg.read_frames(str(source))
        try:
            meta = next(frames)
        finally:
            frames.close()
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"Could not read the video; it must be an MP4. ({e})") from e
    if not meta.get("duration") or not meta.get("size"):
        raise ValueError("Could not read the video's length and size; it must be an MP4.")
    return meta


def _encode_mp4(source: Path, video_filter: str, target: Path) -> Path:
    """Re-encode a video as H.264/AAC through a filter; ffmpeg applies any rotation flag first."""
    _ffmpeg(
        "-i", str(source), "-vf", video_filter,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-movflags", "+faststart", str(target),
    )
    return target


def _middle_frame(source: Path, duration: float, target: Path) -> Path:
    _ffmpeg("-ss", f"{duration / 2:.3f}", "-i", str(source), "-frames:v", "1", "-q:v", "2", str(target))
    # ffmpeg succeeds without writing anything when there is no frame at that point.
    if not target.exists():
        raise ValueError("Could not read the video: no picture at its middle.")
    return target


def _story_video(source: Path, directory: Path) -> Tuple[Path, Path, Optional[Tuple[int, int]]]:
    """Check a video fits a story; return it, a thumbnail and its size if it had to be padded.

    The thumbnail is cut here so that instagrapi does not need MoviePy to make one.
    A rotated video is re-encoded upright even when it is already 9:16, because
    instagrapi reports the stored, unrotated size to Instagram.
    """
    if source.suffix.lower() not in MEDIA_EXTENSIONS["video"]:
        raise ValueError(f"Unsupported video format {source.suffix or '(none)'}; stories take MP4.")
    meta = _video_info(source)
    duration = meta["duration"]
    if duration > STORY_MAX_VIDEO_SECONDS:
        raise ValueError(
            f"The video is {duration:.1f} seconds long; stories take at most "
            f"{STORY_MAX_VIDEO_SECONDS} seconds. Trim it before posting."
        )
    width, height = meta["size"]
    padded = None if _is_story_ratio(width, height) else (width, height)
    if padded or tuple(meta["size"]) != tuple(meta["source_size"]):
        source = _encode_mp4(source, STORY_PAD_FILTER, directory / "story.mp4")
    thumbnail = _middle_frame(source, duration, directory / "story-thumbnail.jpg")
    return source, thumbnail, padded


# As with the feed, the slot is reserved only once the media is ready, so a
# refused source does not spend one.
@rate_limited("story_publish")
def _publish_story(kind: str, path: Path, thumbnail: Optional[Path]) -> Dict[str, Any]:
    try:
        if kind == "photo":
            story = client.photo_upload_to_story(path)
        else:
            story = client.video_upload_to_story(path, thumbnail=thumbnail)
        return {
            "success": True,
            "message": "Published to your story.",
            "media_id": str(story.id),
            "code": story.code,
        }
    except Exception as e:  # noqa: BLE001
        return _instagram_error(e)


@mcp.tool()
def post_story(
    photo_path: str = "",
    photo_url: str = "",
    photo_base64: str = "",
    video_path: str = "",
    video_url: str = "",
    video_base64: str = "",
    caption: str = "",
) -> Dict[str, Any]:
    """Publish a photo or a short video to this account's own Instagram story.

    Give the media as exactly one of photo_path, photo_url, photo_base64, video_path,
    video_url or video_base64, with the same rules as send_photo_message and
    send_video_message. Photos: JPG, PNG, WebP or HEIC up to 25 MB, converted to JPEG.
    Videos: MP4 up to 100 MB and at most 60 seconds; a longer one is refused.

    Stories are 9:16. A source of any other shape (a 4:3 phone photo, say) is fitted
    onto a black 1080x1920 canvas, never cropped, and the response says so with
    padded true.

    caption is accepted but not shown: instagrapi 2.18.14 has no text sticker for
    photo or video stories, so it is ignored rather than failing the post.

    Stories are paced separately from DMs and feed posts: at most 1 per 5 minutes and
    10 per 24 hours. A call over the limit returns success false with retry_at, the
    time the next story is allowed.

    Args:
        photo_path: Path to the photo on the server.
        photo_url: http(s) url the server downloads the photo from.
        photo_base64: The photo's bytes, base64-encoded.
        video_path: Path to the MP4 on the server.
        video_url: http(s) url the server downloads the MP4 from.
        video_base64: The MP4's bytes, base64-encoded.
        caption: Ignored; see above.
    Returns:
        A dictionary with success, media_id, code and padded.
    """
    given = [name for name, value in zip(STORY_SOURCES, (
        photo_path, photo_url, photo_base64, video_path, video_url, video_base64,
    )) if value]
    if len(given) != 1:
        return {
            "success": False,
            "message": (
                "Specify exactly one of photo_path, photo_url, photo_base64, video_path, "
                f"video_url or video_base64; got {len(given)}."
            ),
        }
    kind = "photo" if given[0].startswith("photo") else "video"
    try:
        # imageio-ffmpeg and instagrapi's video upload print progress to stdout,
        # which is the JSON-RPC channel under the stdio transport.
        with ExitStack() as stack:
            stack.enter_context(redirect_stdout(sys.stderr))
            if kind == "photo":
                local = stack.enter_context(_media_file("photo", photo_path, photo_url, photo_base64))
            else:
                local = stack.enter_context(_media_file("video", video_path, video_url, video_base64))
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ig-mcp-")))
            if kind == "photo":
                media, padded = _story_photo(local, directory / "story.jpg")
                thumbnail = None
            else:
                media, thumbnail, padded = _story_video(local, directory)
            result = _publish_story(kind, media, thumbnail)
    except Exception as e:  # noqa: BLE001
        return _instagram_error(e)
    if result.get("success"):
        result["padded"] = padded is not None
        if padded:
            result["message"] += _padded_note(*padded)
        if caption:
            result["message"] += " The caption was not shown: stories have no caption."
    return result


# What Meta documents for publishing Reels: 3 seconds to 15 minutes.
# https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media
REEL_MIN_SECONDS = 3
REEL_MAX_SECONDS = 15 * 60
# H.264 in yuv420p needs even dimensions.
REEL_UPRIGHT_FILTER = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
# How far the length in an MP4's header may be from its real one, in seconds.
REEL_LENGTH_TOLERANCE = 0.5
# The ISO-BMFF major brand of QuickTime. _sniff_extension calls it MP4, which DMs
# and stories rely on.
QUICKTIME_BRAND = b"qt  "


def _check_reel_length(duration: float) -> None:
    if not REEL_MIN_SECONDS <= duration <= REEL_MAX_SECONDS:
        raise ValueError(
            f"The video is {duration:.1f} seconds long; Reels must be between {REEL_MIN_SECONDS} "
            f"and {REEL_MAX_SECONDS} seconds (15 minutes)."
        )


def _reel_video(source: Path, directory: Path) -> Tuple[Path, float]:
    """Check a video fits Reels; return it, upright, and its duration.

    Phones store a portrait clip sideways with a rotation flag. instagrapi reports
    the stored size to Instagram, so such a clip is re-encoded upright. It also
    reports the length in the file's header, which in a fragmented MP4 is 0 or only
    the first fragment's, so such a file is rewritten as a regular one.
    """
    with source.open("rb") as f:
        header = f.read(12)
    if header[4:8] == b"ftyp" and header[8:12] == QUICKTIME_BRAND:
        raise ValueError("The video is a QuickTime file (MOV), not an MP4; Reels take MP4 video only.")
    if source.suffix.lower() not in MEDIA_EXTENSIONS["video"] or _sniff_extension(header) != ".mp4":
        raise ValueError(f"{source.name} is not an MP4; Reels take MP4 video only.")
    meta = _video_info(source)
    _check_reel_length(meta["duration"])
    if tuple(meta["size"]) != tuple(meta["source_size"]):
        source = _encode_mp4(source, REEL_UPRIGHT_FILTER, directory / "reel.mp4")
    try:
        # clip_upload measures the file with this; find out now if it can't.
        duration = read_video_metadata(source).duration
        if abs(duration - meta["duration"]) > REEL_LENGTH_TOLERANCE:
            regular = directory / "reel-regular.mp4"
            _ffmpeg("-i", str(source), "-c", "copy", "-movflags", "+faststart", str(regular))
            source, duration = regular, read_video_metadata(regular).duration
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"Could not read the video; it must be a standard MP4. ({e})") from e
    # Rounded as ffmpeg rounds the length checked above.
    _check_reel_length(round(duration, 2))
    return source, duration


def _reel_cover(source: Path, target: Path) -> Path:
    """Return a cover image as an upright JPEG, at target if re-encoded."""
    try:
        with Image.open(source) as image:
            # Decode it all now: a damaged image would otherwise only fail after
            # the video has been uploaded.
            image.load()
            upright, rotated = _upright(image)
            if _is_upright_jpeg(source, image, rotated):
                return source
            upright.convert("RGB").save(target, "JPEG", quality=95)
            return target
    except OSError as e:
        raise ValueError(f"Could not read the cover image: {e}") from e


def _reel_published(media, location: Optional[Location]) -> Dict[str, Any]:
    return {
        **_published(media, location),
        "message": "Published as a Reel.",
        "pk": str(media.pk),
        "url": f"https://www.instagram.com/reel/{media.code}/",
    }


def _request_url(e: Exception) -> str:
    """The url of the request an error came from, or "" if the error does not say."""
    for source in (getattr(e, "response", None), getattr(e, "request", None)):
        # Not a truth test: a Response with an error status is falsy.
        if source is not None and getattr(source, "url", None):
            return str(source.url)
    return ""


def _reel_upload_refusal(e: Exception) -> Optional[Exception]:
    """The error to report if the video or cover upload failed, else None.

    Nothing is public until the configure request that follows those uploads, so
    these are certain failures. instagrapi raises them as ClipNotUpload, or
    PhotoNotUpload for the cover; the ones about the account are named, so that
    _instagram_error recognises them.
    """
    if isinstance(e, ClipNotUpload) and not isinstance(e, ClipConfigureError):
        body, status = getattr(e, "error_response", None), getattr(e, "status_code", None)
    elif isinstance(e, PhotoNotUpload) and e.response is not None:
        # Unlike ClipNotUpload, it carries only the response itself.
        status = e.response.status_code
        try:
            body = e.response.json()
        except ValueError:
            body = None
    else:
        url = _request_url(e)
        return e if "/rupload_" in url or "/upload_settings/" in url else None
    message = str(body.get("message", "")) if isinstance(body, dict) else ""
    if message == "login_required":
        return LoginRequired(message)
    if message == "challenge_required":
        return ChallengeRequired(message)
    if message == "feedback_required":
        return FeedbackRequired(message)
    if status == 429 or "wait a few minutes" in message:
        return PleaseWaitFewMinutes(message or f"HTTP {status}")
    return e


def _reel_configure_refused(e: Exception) -> bool:
    """Whether Instagram answered the publishing request itself with a refusal."""
    status = getattr(getattr(e, "response", None), "status_code", None) or 0
    return "/configure_to_clips/" in _request_url(e) and 400 <= status < 500 and status != 408


# Reels spend the same budget as photos and carousels.
@rate_limited("feed_publish")
def _publish_reel(
    path: Path, caption: str, thumbnail: Path, share_to_feed: bool, location: Optional[Location]
) -> Dict[str, Any]:
    started = time.time()
    try:
        media = client.clip_upload(
            path, caption, thumbnail=thumbnail, location=location, show_preview_in_feed=share_to_feed
        )
        return _reel_published(media, location)
    except Exception as e:  # noqa: BLE001
        refusal = _reel_upload_refusal(e)
        if refusal is not None:
            return _instagram_error(refusal)
        media = _published_anyway(started, MEDIA_TYPE_VIDEO, caption)
        if media is not None:
            logger.warning("Upload raised after publishing %s: %s", media.code, e)
            result = _reel_published(media, location)
            result["warning"] = f"Published, but Instagram returned an error afterwards: {e}"
            return result
        result = _instagram_error(e)
        if _reel_configure_refused(e):
            return result
        # A new Reel can take a while to be listed, so not finding it proves nothing.
        logger.warning("Could not tell whether a Reel was published", exc_info=True)
        return {
            **result,
            "unconfirmed": True,
            "message": (
                f"Could not confirm whether the Reel was published ({type(e).__name__}: {e}). It may "
                "be live, so do not post it again until someone has checked the account's Reels in "
                "Instagram; posting again could publish it twice."
            ),
        }


@mcp.tool()
def post_reel(
    caption: str = "",
    video_path: str = "",
    video_url: str = "",
    video_base64: str = "",
    location: Optional[Dict[str, Any]] = None,
    thumbnail_path: str = "",
    thumbnail_url: str = "",
    thumbnail_base64: str = "",
    share_to_feed: bool = True,
) -> Dict[str, Any]:
    """Publish an MP4 video as a Reel on this account.

    Give the video as exactly one of video_path, video_url or video_base64, with the
    same rules as send_video_message: MP4 up to 100 MB. It must be between 3 seconds
    and 15 minutes long; Instagram does not recommend Reels over 3 minutes to people
    who do not follow the account. 9:16 fills the screen; other shapes are published
    as they are, not cropped or padded.

    The cover is optional: at most one of thumbnail_path, thumbnail_url or
    thumbnail_base64, a JPG, PNG, WebP or HEIC up to 25 MB, ideally 9:16. Without one,
    the video's middle frame is used.

    location tags the Reel with a place, as in post_photo: {"pk": ...} or
    {"name": ..., "lat": ..., "lng": ...}, refused before upload if nothing matches.

    Shares its pacing with post_photo and post_carousel: at most 1 post per 10 minutes
    and 4 per 24 hours. A call over the limit returns success false with retry_at.

    Instagram processes the video before publishing it, so the call can take a minute
    or more. If the reply has unconfirmed true, the Reel may be live although success
    is false: do not post it again before checking the account.

    Args:
        caption: The Reel's caption.
        video_path: Path to the MP4 on the server.
        video_url: http(s) url the server downloads the MP4 from.
        video_base64: The MP4's bytes, base64-encoded.
        location: Optional place to tag, {"pk": ...} or {"name": ..., "lat": ..., "lng": ...}.
        thumbnail_path: Path to the cover image on the server.
        thumbnail_url: http(s) url the server downloads the cover image from.
        thumbnail_base64: The cover image's bytes, base64-encoded.
        share_to_feed: Also show the Reel in the feed and profile grid (default true).
    Returns:
        A dictionary with success, media_id, pk, code and url
        (https://www.instagram.com/reel/<code>/), location ({pk, name, lat, lng}) when one
        was tagged, warning when Instagram raised an error after the Reel went up, and
        unconfirmed when it could not be told whether the Reel went up.
    """
    covers = (thumbnail_path, thumbnail_url, thumbnail_base64)
    if sum(map(bool, covers)) > 1:
        return {
            "success": False,
            "message": "Specify at most one of thumbnail_path, thumbnail_url or thumbnail_base64.",
        }
    try:
        # As in post_story, keep progress output off stdout, the stdio transport's channel.
        with ExitStack() as stack:
            stack.enter_context(redirect_stdout(sys.stderr))
            local = stack.enter_context(_media_file("video", video_path, video_url, video_base64))
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ig-mcp-")))
            video, duration = _reel_video(local, directory)
            if any(covers):
                cover = stack.enter_context(_media_file("photo", *covers, name="thumbnail"))
                thumbnail = _reel_cover(cover, directory / "reel-cover.jpg")
            else:
                thumbnail = _middle_frame(video, duration, directory / "reel-cover.jpg")
            place = _resolve_location(location)
            return _publish_reel(video, caption, thumbnail, share_to_feed, place)
    except NoLocationMatch as e:
        return {"success": False, "message": str(e), "candidates": e.candidates}
    except Exception as e:  # noqa: BLE001
        return _instagram_error(e)


@mcp.tool()
@rate_limited("lookup")
def list_chats(
    amount: int = 20,
    selected_filter: str = "",
    thread_message_limit: Optional[int] = None,
    full: bool = False,
    fields: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Get Instagram Direct Message threads (chats) from the user's account, with optional filters and limits.

    Args:
        amount: Number of threads to fetch (default 20).
        selected_filter: Filter for threads ("", "flagged", or "unread").
        thread_message_limit: Limit for messages per thread.
        full: If True, return the full thread object for each chat (default False).
        fields: If provided, return only these fields for each thread.
    Returns:
        A dictionary with success status and the list of threads or error message.
    """
    def thread_summary(thread):
        t = thread if isinstance(thread, dict) else thread.dict()
        users = t.get("users", [])
        user_summaries = [
            {
                "username": u.get("username"),
                "full_name": u.get("full_name"),
                "pk": u.get("pk")
            }
            for u in users
        ]
        return {
            "thread_id": t.get("id"),
            "thread_title": t.get("thread_title"),
            "users": user_summaries,
            "last_activity_at": t.get("last_activity_at"),
            "last_message": t.get("messages", [{}])[-1] if t.get("messages") else None
        }

    def filter_fields(thread, fields):
        """Select `fields`, preferring the summary's names over the raw thread.

        The summary renames as it flattens — `thread_id` is the thread's `id`
        key — so a plain `t.get(field)` answered "thread_id" with None even
        though that is the name list_chats advertises everywhere else. Look in
        the summary first, fall back to the raw thread for anything else it
        exposes, and collect names that match neither so the caller hears about
        a typo instead of receiving a null for it.
        """
        t = thread if isinstance(thread, dict) else thread.dict()
        summary = thread_summary(thread)
        selected: Dict[str, Any] = {}
        unknown: List[str] = []
        for field in fields:
            if field in summary:
                selected[field] = summary[field]
            elif field in t:
                selected[field] = t[field]
            else:
                unknown.append(field)
        return selected, unknown, set(summary) | set(t)

    try:
        # Keyword arguments, not positional: direct_threads() takes
        # (amount, selected_filter, box, thread_message_limit), so passing the
        # message limit third handed it to `box` and every call carrying one
        # failed with `Unsupported box="<limit>"`. Naming them also keeps this
        # working if instagrapi reorders the signature again.
        threads = client.direct_threads(
            amount=amount,
            selected_filter=selected_filter,
            thread_message_limit=thread_message_limit,
        )
        if full:
            return {"success": True, "threads": [t.dict() if hasattr(t, 'dict') else str(t) for t in threads]}
        elif fields:
            results = [filter_fields(t, fields) for t in threads]
            unknown = sorted({f for _, u, _ in results for f in u})
            if unknown:
                available = sorted(set().union(*(a for _, _, a in results)))
                return {
                    "success": False,
                    "message": (
                        f"Unknown field(s): {', '.join(unknown)}. "
                        f"Available fields: {', '.join(available)}."
                    ),
                }
            return {"success": True, "threads": [s for s, _, _ in results]}
        else:
            return {"success": True, "threads": [thread_summary(t) for t in threads]}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def list_messages(thread_id: str, amount: int = 20) -> Dict[str, Any]:
    """Get messages from a specific Instagram Direct Message thread by thread ID, with an optional limit.

    Args:
        thread_id: The thread ID to fetch messages from.
        amount: Number of messages to fetch (default 20).
    Returns:
        A dictionary with success status and the list of messages or error message.
    """
    if not thread_id:
        return {"success": False, "message": "Thread ID must be provided."}
    try:
        messages = client.direct_messages(thread_id, amount)
        result_msgs = []
        for m in messages:
            msg = m.dict() if hasattr(m, 'dict') else (m if isinstance(m, dict) else {})
            # Expose item_type and shared post/reel info if present
            item_type = getattr(m, 'item_type', None) or msg.get('item_type')
            shared_info = None
            shared_url = None
            shared_code = None
            if item_type in ["clip", "media_share", "reel_share", "xma_media_share", "post_share"]:
                # Try to extract code/url from known attributes
                clip = getattr(m, 'clip', None) or msg.get('clip')
                media_share = getattr(m, 'media_share', None) or msg.get('media_share')
                xma = getattr(m, 'xma_media_share', None) or msg.get('xma_media_share')
                post_share = getattr(m, 'post_share', None) or msg.get('post_share')
                # Try to get code/url from any of these
                for obj in [clip, media_share, xma, post_share]:
                    if obj:
                        shared_code = obj.get('code') or obj.get('pk')
                        shared_url = obj.get('url') or (f"https://www.instagram.com/reel/{shared_code}/" if shared_code else None)
                        shared_info = obj
                        break
            msg['item_type'] = item_type
            msg['shared_post_info'] = shared_info
            msg['shared_post_url'] = shared_url
            msg['shared_post_code'] = shared_code
            result_msgs.append(msg)
        return {"success": True, "messages": result_msgs}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("modify")
def mark_message_seen(thread_id: str, message_id: str) -> Dict[str, Any]:
    """Mark a message as seen in a direct message thread.

    Args:
        thread_id: The thread ID containing the message.
        message_id: The ID of the message to mark as seen.
    Returns:
        A dictionary with success status and a status message.
    """
    if not thread_id or not message_id:
        return {"success": False, "message": "Both thread_id and message_id must be provided."}
    
    try:
        result = client.direct_message_seen(int(thread_id), int(message_id))
        if result:
            return {"success": True, "message": "Message marked as seen."}
        else:
            return {"success": False, "message": "Failed to mark message as seen."}
    except Exception as e:
        return {"success": False, "message": str(e)}


def _reaction_context(thread_id: str, message_id: str) -> Dict[str, Any]:
    """Resolve the extra fields Instagram wants when reacting to a message.

    Reactions are accepted without these, but voice notes and disappearing media need
    target_item_type to attach correctly, so look the message up when we can and fall
    back to a bare reaction when we can't find it.
    """
    target = _find_message_in_thread(thread_id, message_id)
    if not target:
        return {}
    context: Dict[str, Any] = {"client_context": getattr(target, 'client_context', None)}
    item_type = getattr(target, 'item_type', None)
    if item_type in ("raven_media", "voice_media"):
        context["target_item_type"] = item_type
    return context


@mcp.tool()
@rate_limited("like")
def react_to_message(thread_id: str, message_id: str, emoji: str = "❤") -> Dict[str, Any]:
    """React to a message in an Instagram Direct Message thread with an emoji.

    Defaults to the heart reaction, which is what Instagram's double-tap "like" sends.

    Args:
        thread_id: The thread ID containing the message.
        message_id: The ID of the message to react to.
        emoji: The emoji to react with (default heart).
    Returns:
        A dictionary with success status and a status message.
    """
    if not thread_id or not message_id:
        return {"success": False, "message": "Both thread_id and message_id must be provided."}
    if not emoji:
        return {"success": False, "message": "Emoji must be provided."}
    try:
        result = client.direct_send_reaction(
            int(thread_id),
            int(message_id),
            emoji=emoji,
            **_reaction_context(thread_id, message_id),
        )
        if result:
            return {"success": True, "message": f"Reacted with {emoji}."}
        else:
            return {"success": False, "message": "Failed to react to message."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("like")
def remove_message_reaction(thread_id: str, message_id: str, emoji: str = "❤") -> Dict[str, Any]:
    """Remove your own emoji reaction from a message in an Instagram Direct Message thread.

    The emoji must match the reaction you sent; it defaults to the heart reaction.

    Args:
        thread_id: The thread ID containing the message.
        message_id: The ID of the message to remove your reaction from.
        emoji: The emoji reaction to remove (default heart).
    Returns:
        A dictionary with success status and a status message.
    """
    if not thread_id or not message_id:
        return {"success": False, "message": "Both thread_id and message_id must be provided."}
    if not emoji:
        return {"success": False, "message": "Emoji must be provided."}
    try:
        result = client.direct_delete_reaction(
            int(thread_id),
            int(message_id),
            emoji=emoji,
            **_reaction_context(thread_id, message_id),
        )
        if result:
            return {"success": True, "message": f"Removed {emoji} reaction."}
        else:
            return {"success": False, "message": "Failed to remove reaction."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def list_pending_chats(amount: int = 20) -> Dict[str, Any]:
    """Get Instagram Direct Message threads (chats) from the user's pending inbox.

    Args:
        amount: Number of pending threads to fetch (default 20).
    Returns:
        A dictionary with success status and the list of pending threads or error message.
    """
    try:
        threads = client.direct_pending_inbox(amount)
        return {"success": True, "threads": [t.dict() if hasattr(t, 'dict') else str(t) for t in threads]}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("search")
def search_threads(query: str) -> Dict[str, Any]:
    """Search Instagram Direct Message threads by username or keyword.

    Args:
        query: The search term (username or keyword).
    Returns:
        A dictionary with success status and the search results or error message.
    """
    if not query:
        return {"success": False, "message": "Query must be provided."}
    try:
        results = client.direct_search(query)
        return {"success": True, "results": [r.dict() if hasattr(r, 'dict') else str(r) for r in results]}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def get_thread_by_participants(user_ids: List[int]) -> Dict[str, Any]:
    """Get an Instagram Direct Message thread by participant user IDs.

    Args:
        user_ids: List of user IDs (ints).
    Returns:
        A dictionary with success status and the thread or error message.
    """
    if not user_ids or not isinstance(user_ids, list):
        return {"success": False, "message": "user_ids must be a non-empty list of user IDs."}
    try:
        thread = client.direct_thread_by_participants(user_ids)
        return {"success": True, "thread": thread.dict() if hasattr(thread, 'dict') else str(thread)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def get_thread_details(thread_id: str, amount: int = 20) -> Dict[str, Any]:
    """Get details and messages for a specific Instagram Direct Message thread by thread ID, with an optional message limit.

    Args:
        thread_id: The thread ID to fetch details for.
        amount: Number of messages to fetch (default 20).
    Returns:
        A dictionary with success status and the thread details or error message.
    """
    if not thread_id:
        return {"success": False, "message": "Thread ID must be provided."}
    try:
        thread = client.direct_thread(thread_id, amount)
        return {"success": True, "thread": thread.dict() if hasattr(thread, 'dict') else str(thread)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def get_user_id_from_username(username: str) -> Dict[str, Any]:
    """Get the Instagram user ID for a given username.

    Args:
        username: Instagram username.
    Returns:
        A dictionary with success status and the user ID or error message.
    """
    if not username:
        return {"success": False, "message": "Username must be provided."}
    try:
        user_id = client.user_id_from_username(username)
        if user_id:
            return {"success": True, "user_id": user_id}
        else:
            return {"success": False, "message": f"User '{username}' not found."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def get_username_from_user_id(user_id: str) -> Dict[str, Any]:
    """Get the Instagram username for a given user ID.

    Args:
        user_id: Instagram user ID.
    Returns:
        A dictionary with success status and the username or error message.
    """
    if not user_id:
        return {"success": False, "message": "User ID must be provided."}
    try:
        username = client.username_from_user_id(user_id)
        if username:
            return {"success": True, "username": username}
        else:
            return {"success": False, "message": f"User ID '{user_id}' not found."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def get_user_info(username: str) -> Dict[str, Any]:
    """Get detailed information about an Instagram user.

    Args:
        username: Instagram username to get information about.
    Returns:
        A dictionary with success status and user information.
    """
    if not username:
        return {"success": False, "message": "Username must be provided."}
    
    try:
        user = client.user_info_by_username(username)
        if user:
            user_data = {
                "user_id": str(user.pk),
                "username": user.username,
                "full_name": user.full_name,
                "biography": user.biography,
                "follower_count": user.follower_count,
                "following_count": user.following_count,
                "media_count": user.media_count,
                "is_private": user.is_private,
                "is_verified": user.is_verified,
                "profile_pic_url": str(user.profile_pic_url) if user.profile_pic_url else None,
                "external_url": str(user.external_url) if user.external_url else None,
                "category": user.category,
            }
            return {"success": True, "user_info": user_data}
        else:
            return {"success": False, "message": f"User '{username}' not found."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def check_user_online_status(usernames: List[str]) -> Dict[str, Any]:
    """Check the online status of Instagram users.

    Args:
        usernames: List of Instagram usernames to check status for.
    Returns:
        A dictionary with success status and users' presence information.
    """
    if not usernames or not isinstance(usernames, list):
        return {"success": False, "message": "A list of usernames must be provided."}
    
    try:
        user_ids = []
        username_to_id = {}
        
        # Get user IDs for the usernames
        for username in usernames:
            try:
                user_id = client.user_id_from_username(username)
                if user_id:
                    user_ids.append(int(user_id))
                    username_to_id[user_id] = username
            except:
                continue
        
        if not user_ids:
            return {"success": False, "message": "No valid users found."}
        
        presence_data = client.direct_users_presence(user_ids)
        
        # Convert back to usernames
        result = {}
        for user_id_str, presence in presence_data.items():
            username = username_to_id.get(user_id_str, f"user_{user_id_str}")
            result[username] = presence
        
        return {"success": True, "presence_data": result}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("search")
def search_users(query: str) -> Dict[str, Any]:
    """Search for Instagram users by name or username.

    Args:
        query: Search term (name or username).
        count: Maximum number of users to return (default 10, max 50).
    Returns:
        A dictionary with success status and search results.
    """
    if not query:
        return {"success": False, "message": "Search query must be provided."}
    
    try:
        users = client.search_users(query)
        
        user_results = []
        for user in users:
            user_data = {
                "user_id": str(user.pk),
                "username": user.username,
                "full_name": user.full_name,
                "is_private": user.is_private,
                "profile_pic_url": str(user.profile_pic_url) if user.profile_pic_url else None,
                "follower_count": getattr(user, 'follower_count', None),
            }
            user_results.append(user_data)
        
        return {"success": True, "users": user_results, "count": len(user_results)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def get_user_stories(username: str) -> Dict[str, Any]:
    """Get Instagram stories from a user.

    Args:
        username: Instagram username to get stories from.
    Returns:
        A dictionary with success status and stories information.
    """
    if not username:
        return {"success": False, "message": "Username must be provided."}
    
    try:
        user_id = client.user_id_from_username(username)
        if not user_id:
            return {"success": False, "message": f"User '{username}' not found."}
        
        stories = client.user_stories(user_id)
        
        story_results = []
        for story in stories:
            story_data = {
                "story_id": str(story.pk),
                "media_type": story.media_type,  # 1=photo, 2=video
                "taken_at": str(story.taken_at),
                "user": {
                    "username": story.user.username,
                    "full_name": story.user.full_name,
                    "user_id": str(story.user.pk)
                },
                "media_url": str(story.thumbnail_url) if story.thumbnail_url else None,
            }
            
            if story.media_type == 2 and story.video_url:
                story_data["video_url"] = str(story.video_url)
                story_data["video_duration"] = story.video_duration
            
            story_results.append(story_data)
        
        return {"success": True, "stories": story_results, "count": len(story_results)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("like")
def like_media(media_url: str, like: bool = True) -> Dict[str, Any]:
    """Like or unlike an Instagram post.

    Args:
        media_url: URL of the Instagram post.
        like: True to like, False to unlike the post.
    Returns:
        A dictionary with success status and a status message.
    """
    if not media_url:
        return {"success": False, "message": "Media URL must be provided."}
    
    try:
        media_pk = client.media_pk_from_url(media_url)
        if not media_pk:
            return {"success": False, "message": "Invalid media URL or post not found."}
        
        if like:
            result = client.media_like(media_pk)
            action = "liked"
        else:
            result = client.media_unlike(media_pk)
            action = "unliked"
        
        if result:
            return {"success": True, "message": f"Post {action} successfully."}
        else:
            return {"success": False, "message": f"Failed to {action.rstrip('d')} post."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def get_user_followers(username: str, count: int = 20) -> Dict[str, Any]:
    """Get followers of an Instagram user.

    Args:
        username: Instagram username to get followers for.
        count: Maximum number of followers to return (default 20).
    Returns:
        A dictionary with success status and followers list.
    """
    if not username:
        return {"success": False, "message": "Username must be provided."}
    
    try:
        user_id = client.user_id_from_username(username)
        if not user_id:
            return {"success": False, "message": f"User '{username}' not found."}
        
        followers = client.user_followers(user_id, amount=count)
        
        follower_results = []
        for follower_id, follower in followers.items():
            follower_data = {
                "user_id": str(follower.pk),
                "username": follower.username,
                "full_name": follower.full_name,
                "is_private": follower.is_private,
                "profile_pic_url": str(follower.profile_pic_url) if follower.profile_pic_url else None,
            }
            follower_results.append(follower_data)
        
        return {"success": True, "followers": follower_results, "count": len(follower_results)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def get_user_following(username: str, count: int = 20) -> Dict[str, Any]:
    """Get users that an Instagram user is following.

    Args:
        username: Instagram username to get following list for.
        count: Maximum number of following to return (default 20).
    Returns:
        A dictionary with success status and following list.
    """
    if not username:
        return {"success": False, "message": "Username must be provided."}
    
    try:
        user_id = client.user_id_from_username(username)
        if not user_id:
            return {"success": False, "message": f"User '{username}' not found."}
        
        following = client.user_following(user_id, amount=count)
        
        following_results = []
        for following_id, followed_user in following.items():
            following_data = {
                "user_id": str(followed_user.pk),
                "username": followed_user.username,
                "full_name": followed_user.full_name,
                "is_private": followed_user.is_private,
                "profile_pic_url": str(followed_user.profile_pic_url) if followed_user.profile_pic_url else None,
            }
            following_results.append(following_data)
        
        return {"success": True, "following": following_results, "count": len(following_results)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("lookup")
def get_user_posts(username: str, count: int = 12) -> Dict[str, Any]:
    """Get recent posts from an Instagram user.

    Args:
        username: Instagram username to get posts from.
        count: Maximum number of posts to return (default 12).
    Returns:
        A dictionary with success status and posts list.
    """
    if not username:
        return {"success": False, "message": "Username must be provided."}
    
    try:
        user_id = client.user_id_from_username(username)
        if not user_id:
            return {"success": False, "message": f"User '{username}' not found."}
        
        medias = client.user_medias(user_id, amount=count)
        
        media_results = []
        for media in medias:
            media_data = {
                "media_id": str(media.pk),
                "media_type": media.media_type,  # 1=photo, 2=video, 8=album
                "caption": media.caption_text if media.caption_text else "",
                "like_count": media.like_count,
                "comment_count": media.comment_count,
                "taken_at": str(media.taken_at),
                "media_url": str(media.thumbnail_url) if media.thumbnail_url else None,
            }
            
            if media.media_type == 2 and media.video_url:
                media_data["video_url"] = str(media.video_url)
                media_data["video_duration"] = media.video_duration
            
            media_results.append(media_data)
        
        return {"success": True, "posts": media_results, "count": len(media_results)}
    except Exception as e:
        return {"success": False, "message": str(e)}


# Downloads land in the user data dir next to the sessions, so the server does
# not depend on its working directory being writable - under Docker the cwd is
# owned by root and "./downloads" fails with EACCES.
DEFAULT_DOWNLOAD_DIR = Path.home() / ".instagram_dm_mcp" / "downloads"


def _resolve_download_directory(download_path: str) -> str:
    """Resolve the download directory, creating it, and default it when unset."""
    directory = Path(download_path).expanduser() if download_path else DEFAULT_DOWNLOAD_DIR
    directory.mkdir(parents=True, exist_ok=True)
    return str(directory)


def _direct_media_kind(media) -> str:
    """Label a direct message attachment as photo, video or voice."""
    if getattr(media, 'video_url', None):
        return "video"
    if getattr(media, 'audio_url', None):
        return "voice"
    return "photo"


def _download_single_media(media, download_path: str) -> str:
    """Download a single media item and return the file path.

    Attachments on a direct message are DirectMedia, which carries its own CDN
    urls and has no pk - it is not feed media, so photo_download/video_download
    cannot resolve it. Download those by url, and keep the pk path for the feed
    Media that the shared-post tools hand over.
    """
    media_pk = getattr(media, 'pk', None)
    media_type = getattr(media, 'media_type', None)
    if media_pk:
        if media_type == 1:  # Photo
            return str(client.photo_download(media_pk, download_path))
        elif media_type == 2:  # Video
            return str(client.video_download(media_pk, download_path))
        else:
            raise ValueError(f"Unsupported media type: {media_type}")

    # Name by the message-scoped media id so repeat downloads overwrite in place
    # rather than piling up CDN hashes.
    filename = f"direct_{getattr(media, 'id', None) or 'media'}"
    source_url = (
        getattr(media, 'video_url', None)
        or getattr(media, 'audio_url', None)
        or getattr(media, 'thumbnail_url', None)
    )
    if not source_url:
        raise ValueError(f"Message media has no downloadable url (media type: {media_type})")
    if _direct_media_kind(media) == "photo":
        return str(client.photo_download_by_url(str(source_url), filename, download_path))
    return str(client.video_download_by_url(str(source_url), filename, download_path))


def _find_message_in_thread(thread_id: str, message_id: str):
    """Find a specific message in a thread."""
    messages = client.direct_messages(thread_id, 100)
    return next((m for m in messages if str(m.id) == message_id), None)


@mcp.tool()
@rate_limited("lookup")
def list_media_messages(thread_id: str, limit: int = 100) -> Dict[str, Any]:
    """List all messages containing media in an Instagram direct message thread.
    Args:
        thread_id: The ID of the thread to check for media messages
        limit: Maximum number of messages to check (default 100, max 200)
    Returns:
        A dictionary containing success status and list of all media messages found
    """
    try:
        limit = min(limit, 200)
        messages = client.direct_messages(thread_id, limit)
        media_messages = []
        for message in messages:
            if message.media:
                media_messages.append({
                    "message_id": str(message.id),
                    "media_type": _direct_media_kind(message.media),
                    "timestamp": str(message.timestamp) if hasattr(message, 'timestamp') else None,
                    "sender_user_id": message.user_id if hasattr(message, 'user_id') else None
                })
        return {
            "success": True,
            "message": f"Found {len(media_messages)} messages with media",
            "total_messages_checked": len(messages),
            "media_messages": media_messages
        }
    except Exception as e:
        return {
            "success": False,
            "message": f"Failed to list media messages: {str(e)}"
        }

@mcp.tool()
@rate_limited("lookup")
def download_media_from_message(message_id: str, thread_id: str, download_path: str = "") -> Dict[str, Any]:
    """Download media from a specific Instagram direct message and get the local file path.
    Args:
        message_id: The ID of the message containing the media
        thread_id: The ID of the thread containing the message
        download_path: Directory to save the downloaded file (default: ~/.instagram_dm_mcp/downloads)
    Returns:
        A dictionary containing success status, a status message, and the file path if successful
    """
    try:
        download_path = _resolve_download_directory(download_path)
        target_message = _find_message_in_thread(thread_id, message_id)
        if not target_message:
            return {
                "success": False,
                "message": f"Message {message_id} not found in thread {thread_id}"
            }
        if not target_message.media:
            return {
                "success": False,
                "message": "This message does not contain media"
            }
        file_path = _download_single_media(target_message.media, download_path)
        return {
            "success": True,
            "message": "Media downloaded successfully",
            "file_path": file_path,
            "media_type": _direct_media_kind(target_message.media),
            "message_id": message_id,
            "thread_id": thread_id
        }
    except Exception as e:
        return {
            "success": False,
            "message": f"Failed to download media: {str(e)}"
        }


@mcp.tool()
@rate_limited("lookup")
def download_shared_post_from_message(message_id: str, thread_id: str, download_path: str = "") -> Dict[str, Any]:
    """Download media from a shared post/reel/clip in a DM message and get the local file path.
    Args:
        message_id: The ID of the message containing the shared post/reel/clip
        thread_id: The ID of the thread containing the message
        download_path: Directory to save the downloaded file (default: ~/.instagram_dm_mcp/downloads)
    Returns:
        A dictionary containing success status, a status message, and the file path if successful
    """
    try:
        download_path = _resolve_download_directory(download_path)
        target_message = _find_message_in_thread(thread_id, message_id)
        if not target_message:
            return {"success": False, "message": f"Message {message_id} not found in thread {thread_id}"}
        item_type = getattr(target_message, 'item_type', None)
        # Extract shared post/reel/clip URL
        shared_url = None
        shared_code = None
        shared_obj = None
        if item_type in ["clip", "media_share", "reel_share", "xma_media_share", "post_share"]:
            for attr in ['clip', 'media_share', 'xma_media_share', 'post_share']:
                obj = getattr(target_message, attr, None)
                if obj:
                    shared_code = obj.get('code') or obj.get('pk')
                    shared_url = obj.get('url') or (f"https://www.instagram.com/reel/{shared_code}/" if shared_code else None)
                    shared_obj = obj
                    break
        if not shared_url:
            return {"success": False, "message": "This message does not contain a supported shared post/reel/clip"}
        # Download using Instagrapi
        try:
            media_pk = client.media_pk_from_url(shared_url)
            media = client.media_info(media_pk)
            if media.media_type == 1:
                file_path = str(client.photo_download(media_pk, download_path))
                media_type = "photo"
            elif media.media_type == 2:
                file_path = str(client.video_download(media_pk, download_path))
                media_type = "video"
            elif media.media_type == 8:  # album
                # Download all items in album
                album_paths = client.album_download(media_pk, download_path)
                file_path = str(album_paths)
                media_type = "album"
            else:
                return {"success": False, "message": f"Unsupported media type: {media.media_type}"}
            return {
                "success": True,
                "message": "Shared post/reel/clip downloaded successfully",
                "file_path": file_path,
                "media_type": media_type,
                "shared_post_url": shared_url,
                "message_id": message_id,
                "thread_id": thread_id
            }
        except Exception as e:
            return {"success": False, "message": f"Failed to download shared post/reel/clip: {str(e)}"}
    except Exception as e:
        return {"success": False, "message": f"Failed to process message: {str(e)}"}


@mcp.tool()
@rate_limited("modify")
def delete_message(thread_id: str, message_id: str) -> Dict[str, Any]:
    """Delete a message from a direct message thread.

    Args:
        thread_id: The thread ID containing the message.
        message_id: The ID of the message to delete.
    Returns:
        A dictionary with success status and a status message.
    """
    if not thread_id or not message_id:
        return {"success": False, "message": "Both thread_id and message_id must be provided."}
    
    try:
        result = client.direct_message_delete(int(thread_id), int(message_id))
        if result:
            return {"success": True, "message": "Message deleted successfully."}
        else:
            return {"success": False, "message": "Failed to delete message."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("modify")
def hide_chat(thread_id: str, move_to_spam: bool = False) -> Dict[str, Any]:
    """Remove a direct message conversation from the inbox.

    This is what Instagram's own "Delete" on a chat does: the thread is hidden
    from your inbox, not erased for the other person, and it reappears if they
    send another message.

    Args:
        thread_id: The thread ID to remove from the inbox.
        move_to_spam: True to file it under hidden requests (spam) instead of
            simply hiding it. Defaults to False.
    Returns:
        A dictionary with success status and a status message.
    """
    if not thread_id:
        return {"success": False, "message": "thread_id must be provided."}

    try:
        thread_id_int = int(thread_id)
    except (TypeError, ValueError):
        return {"success": False, "message": f"thread_id must be numeric, got {thread_id!r}."}

    try:
        result = client.direct_thread_hide(thread_id_int, move_to_spam=move_to_spam)
        if result:
            where = "moved to hidden requests (spam)" if move_to_spam else "hidden from the inbox"
            return {
                "success": True,
                "message": f"Chat {where}. It returns to the inbox if they message again.",
                "thread_id": thread_id,
                "moved_to_spam": move_to_spam,
            }
        return {"success": False, "message": "Instagram did not confirm hiding the chat."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
@rate_limited("modify")
def mute_conversation(thread_id: str, mute: bool = True) -> Dict[str, Any]:
    """Mute or unmute a direct message conversation.

    Args:
        thread_id: The thread ID to mute/unmute.
        mute: True to mute, False to unmute the conversation.
    Returns:
        A dictionary with success status and a status message.
    """
    if not thread_id:
        return {"success": False, "message": "Thread ID must be provided."}
    
    try:
        if mute:
            result = client.direct_thread_mute(int(thread_id))
            action = "muted"
        else:
            result = client.direct_thread_unmute(int(thread_id))
            action = "unmuted"
        
        if result:
            return {"success": True, "message": f"Conversation {action} successfully."}
        else:
            return {"success": False, "message": f"Failed to {action.rstrip('d')} conversation."}
    except Exception as e:
        return {"success": False, "message": str(e)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--username", type=str, help="Instagram username (also via INSTAGRAM_USERNAME env)")
    parser.add_argument("--password", type=str, help="Instagram password (also via INSTAGRAM_PASSWORD env)")
    parser.add_argument(
        "--transport",
        type=str,
        choices=["stdio", "streamable-http", "sse"],
        default=os.getenv("MCP_TRANSPORT", "stdio"),
        help="MCP transport to serve on (also via MCP_TRANSPORT env). Default: stdio",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=os.getenv("MCP_HOST", "127.0.0.1"),
        help="Bind address for HTTP transports (also via MCP_HOST env). Default: 127.0.0.1",
    )
    # Resolved before the parser is built, so a bad value reports itself rather
    # than raising ValueError out of the default expression as a bare traceback.
    _env_port = (os.getenv("MCP_PORT") or "").strip()
    try:
        _default_port = int(_env_port) if _env_port else 8000
    except ValueError:
        print(f"Error: MCP_PORT is not a number ({_env_port!r})", file=sys.stderr)
        exit(1)

    parser.add_argument(
        "--port",
        type=int,
        default=_default_port,
        help="Bind port for HTTP transports (also via MCP_PORT env). Default: 8000",
    )
    parser.add_argument(
        "--path",
        type=str,
        default=os.getenv("MCP_PATH"),
        help="HTTP path the MCP endpoint is mounted at (also via MCP_PATH env). Default: /mcp for streamable-http, /sse for sse",
    )
    args = parser.parse_args()

    MCP_ENDPOINT = args.path or ("/sse" if args.transport == "sse" else "/mcp")

    # Resolve username: CLI arg > env var > current_user.txt written by auth.py
    # Session files live in the user data dir (per OS user, isolated from
    # any project checkout). This makes the server account-agnostic: every
    # OpenSwarm user on every machine resolves the same canonical path
    # regardless of where mcp_server.py is spawned from.
    SESSION_DIR = Path.home() / ".instagram_dm_mcp" / "sessions"
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    CURRENT_USER_FILE = SESSION_DIR / "current_user.txt"

    # One-shot migration: prior versions wrote these to the repo root. If
    # an old current_user.txt is still there and the new location is empty,
    # carry it over so existing setups keep working without a re-sign-in.
    _LEGACY_ROOT = Path(__file__).parent.parent
    _legacy_user_file = _LEGACY_ROOT / "current_user.txt"
    if _legacy_user_file.exists() and not CURRENT_USER_FILE.exists():
        try:
            CURRENT_USER_FILE.write_text(_legacy_user_file.read_text())
            logger.info(f"Migrated current_user.txt to {CURRENT_USER_FILE}")
        except Exception:
            pass

    username = args.username or os.getenv("INSTAGRAM_USERNAME")
    if not username and CURRENT_USER_FILE.exists():
        username = CURRENT_USER_FILE.read_text().strip() or None

    if username:
        SESSION_FILE = SESSION_DIR / f"{username}_session.json"
        _legacy_session = _LEGACY_ROOT / f"{username}_session.json"
        if _legacy_session.exists() and not SESSION_FILE.exists():
            try:
                SESSION_FILE.write_bytes(_legacy_session.read_bytes())
                logger.info(f"Migrated {username} session to {SESSION_FILE}")
            except Exception:
                pass
    else:
        SESSION_FILE = None
        logger.error("No username configured and no current_user.txt found.")

    AUTH.username = username
    AUTH.password = args.password or os.getenv("INSTAGRAM_PASSWORD")
    # Instagram shows the TOTP seed in spaced groups of four, and base32 accepts
    # neither spaces nor a lowercase-only reading, so a verbatim copy/paste is
    # unusable as-is. Normalise rather than make everyone notice that.
    # Strip only the separators Instagram's own display uses. Deleting every
    # non-base32 character instead would quietly turn a malformed secret (one
    # containing 0, 1, 8 or 9) into a valid-looking one that mints wrong codes
    # forever; leaving those in means it fails loudly as bad_totp_seed, which
    # is the accurate diagnosis.
    _raw_seed = os.getenv("INSTAGRAM_TOTP_SEED") or ""
    AUTH.totp_seed = re.sub(r"[\s\-_]", "", _raw_seed).upper() or None
    if _raw_seed and AUTH.totp_seed != _raw_seed.strip():
        logger.info("Normalised INSTAGRAM_TOTP_SEED (stripped separators, uppercased)")
    _raw_sessionid = os.getenv("INSTAGRAM_SESSIONID") or ""
    AUTH.sessionid = unquote(_raw_sessionid.strip().strip('"')) or None
    AUTH.session_dir = SESSION_DIR
    AUTH.session_file = SESSION_FILE

    # Decided before any Instagram work, so an unsafe exposure is refused
    # without first spending a login attempt on the account.
    configure_caller_auth(args.transport, args.host)

    # Sign-in is attempted once here and never retried on a loop: if it cannot
    # complete, the server still starts and reports what it needs through the
    # instagram_auth_status / instagram_login tools.
    bootstrap_auth()
    if AUTH.authenticated:
        logger.info(f"Successfully authenticated to Instagram ({AUTH.detail})")
    else:
        logger.warning(
            f"Starting without a usable Instagram session (state: {AUTH.state}). "
            f"Instagram tools will refuse until you sign in via the instagram_login tool."
        )

    try:
        if args.transport == "stdio":
            logger.info("Serving MCP over stdio")
            # The startup banner would go to stdout and corrupt the JSON-RPC stream.
            mcp.run(transport="stdio", show_banner=False)
        else:
            logger.info(f"Serving MCP over {args.transport} at http://{args.host}:{args.port}{MCP_ENDPOINT}")
            mcp.run(
                transport=args.transport,
                host=args.host,
                port=args.port,
                path=MCP_ENDPOINT,
                **http_transport_options(args.transport),
            )
    except Exception as e:
        logger.error(f"MCP server stopped with an error: {e}")
        print(f"Error: MCP server stopped - {e}", file=sys.stderr)
        exit(1)
