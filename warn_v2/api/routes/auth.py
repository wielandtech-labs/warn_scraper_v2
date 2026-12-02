"""Auth endpoints: cookie-session login plus self-signup and password reset.

Self-signup is gated behind SIGNUP_ENABLED=1 so this code can ship dark and be
switched on via chart values once the frontend pages exist.
"""
from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from warn_v2 import auth
from warn_v2.api.deps import get_current_user, get_db
from warn_v2.api.pages import page as _page
from warn_v2.api.ratelimit import SlidingWindowLimiter, guard_mail_endpoint, may_mail, throttle
from warn_v2.api.seo import site_base_url
from warn_v2.db.models import User, UserSession
from warn_v2.notifications.email import EmailNotConfigured, send_email
from warn_v2.notifications.templates import message_rows, render_shell

router = APIRouter(prefix="/auth", tags=["auth"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Login. Three limits, checked in this order:
# - per client IP: a backstop against one client trying many accounts;
# - per (address, client IP): the tight one. It stops password guessing (and
#   argon2 CPU burn) from one client without letting a stranger lock the owner
#   out: the owner's own client has its own count (w_homelab#1817);
# - per address across all clients: a ceiling on guessing spread over many
#   clients. Only attempts the per-client limit let through count towards it,
#   so one client cannot use it up.
LOGIN_PAIR_LIMIT = int(os.getenv("RATE_LOGIN_EMAIL_IP_PER_15MIN", "5"))
LOGIN_EMAIL_LIMIT = int(os.getenv("RATE_LOGIN_EMAIL_PER_15MIN", "50"))
LOGIN_IP_LIMIT = int(os.getenv("RATE_LOGIN_IP_PER_MIN", "60"))
_login_pair_limiter = SlidingWindowLimiter(window=900)
_login_email_limiter = SlidingWindowLimiter(window=900)
_login_ip_limiter = SlidingWindowLimiter(window=60)


def _signup_enabled() -> bool:
    return os.getenv("SIGNUP_ENABLED", "0") == "1"


def _guard_email_endpoint(request: Request) -> None:
    if not _signup_enabled():
        raise HTTPException(status_code=503, detail="Signup is not enabled")
    # Signup and forgot-password send email on anonymous input. The per-IP
    # limit is a backstop. Signup mails an address at most once (a second
    # signup finds the account); may_mail() caps reset mail per address.
    guard_mail_endpoint(request, "auth")


class LoginIn(BaseModel):
    # Plain str, not EmailStr — EmailStr would pull in the email-validator dep
    # for no gain on admin-provisioned accounts. Length bounds cap the only
    # body-accepting endpoint (argon2 hashes the full password otherwise).
    email: str = Field(max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class MeOut(BaseModel):
    email: str
    role: str


def _cookie_secure() -> bool:
    # Secure by default (prod is HTTPS; browsers trust localhost in dev).
    # AUTH_COOKIE_SECURE=0 is a plain-HTTP escape hatch only.
    return os.getenv("AUTH_COOKIE_SECURE", "1") != "0"


@router.post("/login")
def login(
    body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)
) -> MeOut:
    # Before authenticate(), so a throttled attempt costs no argon2 hash. A
    # successful login clears the counts, so only failures add up.
    email = body.email.strip().lower()
    ip = request.client.host if request.client else "unknown"
    pair = f"{email}|{ip}"
    throttle(_login_ip_limiter, ip, LOGIN_IP_LIMIT)
    throttle(_login_pair_limiter, pair, LOGIN_PAIR_LIMIT)
    throttle(_login_email_limiter, email, LOGIN_EMAIL_LIMIT)
    result = auth.authenticate(db, body.email, body.password)
    if result is not None:
        _login_pair_limiter.reset(pair)
        _login_email_limiter.reset(email)
    if result is None:
        # Same message for unknown email and wrong password — no enumeration.
        raise HTTPException(status_code=401, detail="Invalid email or password")
    user, token = result
    db.commit()  # get_db never commits; persist the session row explicitly
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        max_age=int(auth.SESSION_TTL.total_seconds()),
        path="/",
        httponly=True,
        secure=_cookie_secure(),
        samesite="lax",
    )
    return MeOut(email=user.email, role=user.role)


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)) -> dict[str, str]:
    token = request.cookies.get(auth.COOKIE_NAME)
    if token:
        auth.end_session(db, token)
        db.commit()
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"status": "ok"}


@router.get("/me")
def me(user: User | None = Depends(get_current_user)) -> MeOut:
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return MeOut(email=user.email, role=user.role)


# ---------------------------------------------------------------------------
# Self-signup + email verification + password reset (SIGNUP_ENABLED=1)
# ---------------------------------------------------------------------------

class SignupIn(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(min_length=auth.MIN_PASSWORD_LEN, max_length=1024)


class EmailIn(BaseModel):
    email: str = Field(max_length=320)


class ResetIn(BaseModel):
    token: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=auth.MIN_PASSWORD_LEN, max_length=1024)


_PENDING_MSG = "If that address is new, a verification email is on its way."
_RESET_MSG = "If that address has an account, a reset email is on its way."


def send_link_email(
    to: str, subject: str, intro: str, url: str, cta: str, *, title: str | None = None
) -> None:
    """Single-action account email. ``title`` is the in-body heading (defaults
    to the subject); keep it short so it doesn't just repeat the subject line."""
    base = site_base_url()
    html_body = render_shell(
        preheader=intro,
        content=message_rows(
            kicker_text="Your account",
            title=escape(title or subject),
            lead=escape(intro),
            url=url,
            cta=cta,
        ),
        footer="If you didn't request this, ignore this message.",
        base=base,
    )
    send_email(
        to,
        subject,
        f"{intro}\n\n{url}\n\nIf you didn't request this, ignore this message.",
        html_body,
    )


@router.post("/signup")
def signup(body: SignupIn, request: Request, db: Session = Depends(get_db)) -> dict[str, str]:
    _guard_email_endpoint(request)
    email = body.email.strip().lower()
    if not _EMAIL_RE.match(email):
        raise HTTPException(status_code=422, detail="Invalid email address")

    # Existing address: return the same 200 without sending — no enumeration.
    if db.scalar(select(User).where(User.email == email)) is not None:
        return {"status": "pending", "message": _PENDING_MSG}

    user = User(email=email, password_hash=auth.hash_password(body.password), role="free")
    db.add(user)
    db.flush()
    token = auth.issue_token(db, user, "verify")
    try:
        send_link_email(
            email,
            "Verify your WARN Index account",
            "Confirm your email to activate your WARN Index API account:",
            f"{site_base_url()}/api/auth/verify?token={token}",
            "Verify email",
            title="Verify your email",
        )
    except EmailNotConfigured as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Email not configured") from exc
    db.commit()
    return {"status": "pending", "message": _PENDING_MSG}


@router.get("/verify")
def verify_email(token: str = Query(...), db: Session = Depends(get_db)) -> HTMLResponse:
    user = auth.consume_token(db, token, "verify")
    if user is None:
        db.commit()  # consume_token may have deleted an expired row
        return _page("Link not valid", "This verification link is invalid or has expired.")
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
    db.commit()
    return _page(
        "Email verified",
        "Your account is active — you can now sign in and create API keys.",
    )


@router.post("/forgot")
def forgot_password(
    body: EmailIn, request: Request, db: Session = Depends(get_db)
) -> dict[str, str]:
    _guard_email_endpoint(request)
    email = body.email.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not may_mail(email, "reset"):
        return {"status": "pending", "message": _RESET_MSG}  # no enumeration

    token = auth.issue_token(db, user, "reset")
    try:
        send_link_email(
            email,
            "Reset your WARN Index password",
            "Use the link below to choose a new WARN Index password (valid for 1 hour):",
            f"{site_base_url()}/api/auth/reset-page?token={token}",
            "Reset password",
            title="Choose a new password",
        )
    except EmailNotConfigured as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Email not configured") from exc
    db.commit()
    return {"status": "pending", "message": _RESET_MSG}


@router.get("/reset-page")
def reset_page(token: str = Query(...), invite: bool = Query(False)) -> HTMLResponse:
    """Self-contained password form for the emailed reset (or invite) link.

    Works without the SPA: an inline script POSTs JSON to /api/auth/reset.
    The token isn't validated here — the POST is the single point of truth.
    """
    form = f"""
<form id="f" style="margin:1rem 0">
  <input type="hidden" id="token" value="{escape(token)}">
  <label>New password (min {auth.MIN_PASSWORD_LEN} characters)<br>
    <input type="password" id="pw" minlength="{auth.MIN_PASSWORD_LEN}" required
           style="width:100%;padding:.5rem;margin:.5rem 0"></label>
  <button type="submit" style="padding:.5rem 1rem">Set new password</button>
  <p id="msg"></p>
</form>
<script>
document.getElementById('f').addEventListener('submit', async (e) => {{
  e.preventDefault();
  const msg = document.getElementById('msg');
  const resp = await fetch('/api/auth/reset', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{
      token: document.getElementById('token').value,
      password: document.getElementById('pw').value,
    }}),
  }});
  msg.textContent = resp.ok
    ? 'Password updated - you can sign in now.'
    : (await resp.json()).detail || 'Something went wrong.';
}});
</script>"""
    if invite:
        return _page("Set your password", "Choose a password for your new account.", form)
    return _page("Reset your password", "Choose a new password for your account.", form)


@router.post("/reset")
def reset_password(body: ResetIn, db: Session = Depends(get_db)) -> dict[str, str]:
    # Invite links (`warn-v2 invite-user`) set the first password the same way.
    user = auth.consume_token(db, body.token, "reset") or auth.consume_token(
        db, body.token, "invite"
    )
    if user is None:
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid or expired reset link")
    user.password_hash = auth.hash_password(body.password)
    # A reset proves control of the mailbox — treat the email as verified and
    # revoke every outstanding session (compromise response, mirrors the CLI).
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
    db.execute(delete(UserSession).where(UserSession.user_id == user.id))
    db.commit()
    return {"status": "ok"}
