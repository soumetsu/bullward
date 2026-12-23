"""Prompt 87 LIVE access: a live read or write needs a signed-in session on a password-protected profile."""
import pytest

from backend import auth, database
from backend.workspace import DEFAULT_PROFILE_ID, initialize_workspace


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "live.sqlite3"
    database.migrate_database(path)
    initialize_workspace(path)
    return path


def account(db, login):
    return auth.create_account(db, auth.SignUp(display_name="Owner", login=login, password="Rudder!Lake7"))


def test_no_session_and_unknown_tokens_are_refused(db):
    for token in (None, "", "not-a-session"):
        with pytest.raises(auth.AuthError) as refused:
            auth.require_live_session(db, token)
        assert refused.value.status == 401


def test_a_session_on_a_passwordless_profile_is_refused(db):
    """require_profile_write lets passwordless profiles through; LIVE never does."""
    assert not auth.profile_has_credentials(db, DEFAULT_PROFILE_ID)
    token, _ = auth.create_session(db, DEFAULT_PROFILE_ID)
    assert auth.require_profile_write(db, DEFAULT_PROFILE_ID, None) is None
    with pytest.raises(auth.AuthError) as refused:
        auth.require_live_session(db, token)
    assert refused.value.status == 401


def test_the_owner_passes_and_another_profile_is_refused(db):
    owner, other = account(db, "owner@example.test"), account(db, "other@example.test")
    token, _ = auth.create_session(db, owner["id"])
    assert auth.require_live_session(db, token)["id"] == owner["id"]
    assert auth.require_live_session(db, token, owner["id"])["id"] == owner["id"]
    with pytest.raises(auth.AuthError) as refused:
        auth.require_live_session(db, token, other["id"])
    assert refused.value.status == 403


def test_a_signed_out_session_is_refused(db):
    owner = account(db, "owner@example.test")
    token, _ = auth.create_session(db, owner["id"])
    auth.sign_out(db, token)
    with pytest.raises(auth.AuthError):
        auth.require_live_session(db, token)
