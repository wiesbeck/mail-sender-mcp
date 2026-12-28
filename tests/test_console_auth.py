import ssl

import pytest

import console_auth
from console_auth import AuthError, ConsoleAuth, ensure_certificate

PASSWORD = "correct horse battery"


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000.0
    monkeypatch.setattr(console_auth.time, "monotonic", lambda: Clock.now)
    return Clock


@pytest.fixture
def auth(tmp_path):
    lines = []
    item = ConsoleAuth(tmp_path, announce=lines.append)
    item.lines = lines
    return item


def _set_up(auth):
    auth.ensure_setup_code()
    return auth.set_up(auth.lines[-1].rsplit(" ", 1)[1], PASSWORD)


def test_setup_needs_the_code_from_the_log_and_works_once(auth):
    auth.ensure_setup_code()
    auth.ensure_setup_code()
    assert len(auth.lines) == 1
    with pytest.raises(AuthError):
        auth.set_up("WRONG", PASSWORD)
    code = auth.lines[0].rsplit(" ", 1)[1]
    with pytest.raises(AuthError):
        auth.set_up(code, "short")
    assert not auth.configured
    token, _ = auth.set_up(code.lower(), PASSWORD)
    assert auth.session(token)
    with pytest.raises(AuthError):
        auth.set_up(code, "another long password")
    assert PASSWORD not in auth.path.read_text() and auth.path.stat().st_mode & 0o777 == 0o600


def test_setup_without_a_generated_code_is_refused(auth):
    with pytest.raises(AuthError):
        auth.set_up("", PASSWORD)


def test_repeated_failures_block_even_the_right_password(auth, clock):
    _set_up(auth)
    for _ in range(5):
        with pytest.raises(AuthError, match="stimmt nicht"):
            auth.log_in("wrong password!")
    with pytest.raises(AuthError, match="warten"):
        auth.log_in(PASSWORD)
    clock.now += 11
    assert auth.log_in(PASSWORD)


def test_sessions_expire_when_idle_and_after_the_maximum(auth, clock):
    token, _ = _set_up(auth)
    clock.now += 29 * 60
    assert auth.session(token, extend=False)
    clock.now += 2 * 60
    assert auth.session(token) is None
    token, _ = auth.log_in(PASSWORD)
    for _ in range(26):
        clock.now += 29 * 60
        alive = auth.session(token)
    assert alive is None


def test_password_change_and_reset_end_other_sessions(auth):
    old, _ = _set_up(auth)
    with pytest.raises(AuthError):
        auth.change_password("wrong password!", "another long password")
    new, _ = auth.change_password(PASSWORD, "another long password")
    assert auth.session(old) is None and auth.session(new)
    auth.log_out(new)
    assert auth.session(new) is None
    token, _ = auth.log_in("another long password")
    auth.forget_password()
    assert auth.session(token) is None and not auth.configured


def test_certificate_is_reused_and_replaced_when_damaged(tmp_path):
    cert, key, fingerprint = ensure_certificate(tmp_path)
    ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(cert, key)
    assert key.stat().st_mode & 0o777 == 0o600
    assert ensure_certificate(tmp_path)[2] == fingerprint
    cert.write_text("damaged")
    assert ensure_certificate(tmp_path)[2] != fingerprint
