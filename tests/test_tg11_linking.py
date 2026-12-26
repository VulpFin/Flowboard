"""An existing account is linked by email only when both sides verified it."""
import pytest
from sqlalchemy import select

from app.models.user import IdentityLink
from app.services import auth as auth_service


def _sign_in(db, **over):
    claims = dict(provider="tg11", issuer="https://accounts.example.test", subject="sub-link-1",
                  email="owner@example.com", email_verified=True)
    return auth_service.get_or_create_user_for_identity(db, **{**claims, **over})


@pytest.mark.parametrize("local, tg11", [(False, True), (True, False), (False, False)])
def test_an_unverified_side_refuses_to_link(db, local, tg11):
    auth_service.create_user(db, email="owner@example.com", username="owner",
                             password="correct-horse-battery", email_verified=local)
    with pytest.raises(auth_service.AuthError):
        _sign_in(db, email_verified=tg11)
    assert db.scalar(select(IdentityLink).where(IdentityLink.subject == "sub-link-1")) is None


def test_both_sides_verified_links_the_account(db):
    user = auth_service.create_user(db, email="owner@example.com", username="owner",
                                    password="correct-horse-battery", email_verified=True)
    assert _sign_in(db) == (user, False)
    db.flush()
    # once linked, the subject alone decides
    user.email_verified_at = None
    assert _sign_in(db, email="renamed@example.com") == (user, False)
