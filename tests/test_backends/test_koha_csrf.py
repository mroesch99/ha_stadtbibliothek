"""Koha >= 24.05 rejects any POST without the session's CSRF token.

Sb Neumarkt moved to Koha 25.11 on 2026-11-30. From then on every login the
backend sent -- a bare POST of ``userid``/``password`` -- was answered with
Koha's own 403 error page. The current OPAC wants an anonymous session first
(the GET that sets CGISESSID), the token that session was issued, a ``cud-``
op, and renamed credential fields; renewal likewise wants ``op=cud-renew`` and
names the checkout (``issue``), not the item.

Remseck still runs 22.11, so everything here must leave the old form alone.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from custom_components.stadtbibliothek.backends import create_backend
from custom_components.stadtbibliothek.backends.base import AuthenticationError, LibraryType
from custom_components.stadtbibliothek.backends.remseck import RemseckBackend

FIXTURES = Path(__file__).parent / "fixtures"
NEUMARKT = "https://sb-neumarkt.lmscloud.net"
REMSECK = "https://mt-remseck.lmscloud.net"
USER_PL = "/cgi-bin/koha/opac-user.pl"
RENEW_PL = "/cgi-bin/koha/opac-renew.pl"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode(), keep_blank_values=True)


@respx.mock
async def test_login_on_current_koha_posts_the_form_it_was_served():
    """The live 25.11 login page, recorded: token, login_op, login_* fields."""
    page = respx.get(f"{NEUMARKT}{USER_PL}").mock(
        return_value=httpx.Response(200, html=_read("recorded/neumarkt_logged_out.html"))
    )
    post = respx.post(f"{NEUMARKT}{USER_PL}").mock(
        return_value=httpx.Response(200, html=_read("koha2511_checkouts.html"))
    )

    backend = await create_backend(LibraryType.KOHA.value)
    try:
        await backend.login("card", "01.01.2000")
    finally:
        await backend.close()

    assert page.called and post.called
    # The token belongs to the session the GET opened, so the GET comes first.
    assert [c.request.method for c in respx.calls] == ["GET", "POST"]
    assert _form(post.calls.last.request) == {
        "csrf_token": ["RECORDED-CSRF-TOKEN"],
        "login_op": ["cud-login"],
        "koha_login_context": ["opac"],
        "login_userid": ["card"],
        "login_password": ["01.01.2000"],
    }


@respx.mock
async def test_login_on_current_koha_reuses_the_session_cookie():
    """Koha checks the token against the session; a fresh cookie jar fails it."""
    respx.get(f"{NEUMARKT}{USER_PL}").mock(
        return_value=httpx.Response(
            200,
            html=_read("recorded/neumarkt_logged_out.html"),
            headers={"Set-Cookie": "CGISESSID=anon123; path=/; secure; HttpOnly"},
        )
    )
    post = respx.post(f"{NEUMARKT}{USER_PL}").mock(
        return_value=httpx.Response(200, html=_read("koha2511_checkouts.html"))
    )

    backend = await create_backend(LibraryType.KOHA.value)
    try:
        await backend.login("card", "pin")
    finally:
        await backend.close()

    assert "CGISESSID=anon123" in post.calls.last.request.headers.get("cookie", "")


@respx.mock
async def test_wrong_credentials_on_current_koha_raise_authentication_error():
    """A refused 25.11 login answers with the login form again, not a 403."""
    respx.get(f"{NEUMARKT}{USER_PL}").mock(
        return_value=httpx.Response(200, html=_read("recorded/neumarkt_logged_out.html"))
    )
    respx.post(f"{NEUMARKT}{USER_PL}").mock(
        return_value=httpx.Response(200, html=_read("recorded/neumarkt_logged_out.html"))
    )

    backend = await create_backend(LibraryType.KOHA.value)
    try:
        with pytest.raises(AuthenticationError):
            await backend.login("card", "wrong")
    finally:
        await backend.close()


@respx.mock
async def test_login_on_koha_22_11_keeps_the_legacy_form():
    """Remseck's recorded 22.11 page: no token, fields still userid/password."""
    respx.get(f"{REMSECK}{USER_PL}").mock(
        return_value=httpx.Response(200, html=_read("recorded/remseck_logged_out.html"))
    )
    post = respx.post(f"{REMSECK}{USER_PL}").mock(
        return_value=httpx.Response(200, html=_read("remseck_checkouts.html"))
    )

    backend = RemseckBackend()
    try:
        await backend.login("12345", "01.01.1990")
    finally:
        await backend.close()

    assert _form(post.calls.last.request) == {
        "koha_login_context": ["opac"],
        "userid": ["12345"],
        "password": ["01.01.1990"],
    }


@respx.mock
async def test_current_koha_loans_are_keyed_by_checkout_and_renewable():
    """25.11 offers ``issue`` checkboxes; a renewable row must stay renewable."""
    respx.get(f"{NEUMARKT}{USER_PL}").mock(return_value=httpx.Response(200, html=_read("koha2511_checkouts.html")))

    backend = await create_backend(LibraryType.KOHA.value)
    try:
        loans = await backend.get_loans()
    finally:
        await backend.close()

    renewable = [loan for loan in loans if loan.can_be_renewed]
    assert [loan.item_id for loan in renewable] == ["7700001"]


@respx.mock
async def test_renew_on_current_koha_posts_op_token_and_issue():
    respx.get(f"{NEUMARKT}{USER_PL}").mock(return_value=httpx.Response(200, html=_read("koha2511_checkouts.html")))
    renew = respx.post(f"{NEUMARKT}{RENEW_PL}").mock(
        return_value=httpx.Response(302, headers={"location": f"{NEUMARKT}{USER_PL}?renew_error=&renewed=500001"})
    )
    respx.get(f"{NEUMARKT}{USER_PL}?renew_error=&renewed=500001").mock(
        return_value=httpx.Response(200, html=_read("koha2511_checkouts.html"))
    )

    backend = await create_backend(LibraryType.KOHA.value)
    try:
        await backend.get_loans()
        ok = await backend.renew_loan("7700001")
    finally:
        await backend.close()

    # opac-renew.pl redirects with the *itemnumbers* it renewed, which the
    # 25.11 page never shows us; one checkout in, one renewal out is success.
    assert ok is True
    assert _form(renew.calls.last.request) == {
        "csrf_token": ["CHECKOUTS-CSRF-TOKEN"],
        "op": ["cud-renew"],
        "borrowernumber": ["99001234"],
        "from": ["opac_user"],
        "issue": ["7700001"],
    }


@respx.mock
async def test_refused_renewal_on_current_koha_reports_failure():
    respx.get(f"{NEUMARKT}{USER_PL}").mock(return_value=httpx.Response(200, html=_read("koha2511_checkouts.html")))
    respx.post(f"{NEUMARKT}{RENEW_PL}").mock(
        return_value=httpx.Response(302, headers={"location": f"{NEUMARKT}{USER_PL}?renew_error=too_many%7C&renewed="})
    )
    respx.get(f"{NEUMARKT}{USER_PL}?renew_error=too_many%7C&renewed=").mock(
        return_value=httpx.Response(200, html=_read("koha2511_checkouts.html"))
    )

    backend = await create_backend(LibraryType.KOHA.value)
    try:
        await backend.get_loans()
        ok = await backend.renew_loan("7700001")
    finally:
        await backend.close()

    assert ok is False


@respx.mock
async def test_a_koha_403_is_not_mistaken_for_a_rate_limit():
    """Koha has no firewall in front; its 403 is its own error page (a refused
    CSRF check, say). Calling that a rate limit sent the diagnosis the wrong way."""
    respx.get(f"{NEUMARKT}{USER_PL}").mock(
        return_value=httpx.Response(
            403, html="<!DOCTYPE html> <!-- TEMPLATE FILE: errorpage.tt --> <html><head><title>Fehler</title>"
        )
    )

    backend = await create_backend(LibraryType.KOHA.value)
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await backend.get_loans()
    finally:
        await backend.close()
