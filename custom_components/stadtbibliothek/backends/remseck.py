from __future__ import annotations

import re
from datetime import date
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup, Tag

from .base import (
    AuthenticationError,
    FeeItem,
    LibraryBackend,
    LibraryType,
    LoanItem,
    ParseError,
)


# ISBN-13s are the only EANs in the Bookland prefixes.
_ISBN13_PATTERN = re.compile(r"^97[89]\d{10}$")


class RemseckBackend(LibraryBackend):
    """Backend for Mediathek Remseck (Koha/LMSCloud OPAC)."""

    library_type = LibraryType.REMSECK
    BASE_URL = "https://mt-remseck.lmscloud.net"
    #: Signs of a logged-in session, in the masthead that every OPAC page
    #: shares. Any one of them is enough: which are present varies by Koha
    #: version, and #useraccount in particular wraps only some of the tabs --
    #: on a current install it is on the fees page but not on the checkouts
    #: page, so relying on it alone made a working session look expired.
    ACCOUNT_MARKERS = ("#logout", ".loggedinusername", "#loggedinuser-menu", "#useraccount")
    #: Koha renders this graphic when it has no jacket for a record.
    NO_COVER_MARKER = "no-image"
    supports_details = True

    #: Koha/LMSCloud has no firewall of note, but a poll with detail pages is
    #: a dozen quick requests; a light pause keeps it a polite crawl.
    REQUEST_MIN_INTERVAL = 0.2

    #: With no firewall in front, a 403 here is Koha's own error page -- since
    #: 24.05 most often a POST its CSRF check refused. That is a bug to see,
    #: not a rate limit to wait out, so only 429 is classified as one.
    RATE_LIMIT_STATUSES = (429,)

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        base_url: str | None = None,
    ) -> None:
        super().__init__(client, base_url=base_url)
        self._borrowernumber: str | None = None
        #: Hidden fields of the account page's renew form: borrowernumber and,
        #: on Koha >= 24.05, the session's csrf_token.
        self._renew_fields: dict[str, str] = {}
        #: Loans the OPAC renews by checkout (``issue``, Koha 25.11) rather
        #: than by item (22.11). Keyed by the id get_loans() reported.
        self._issue_ids: set[str] = set()

    async def login(self, username: str, password: str) -> None:
        url = f"{self.base_url}/cgi-bin/koha/opac-user.pl"
        # Koha >= 24.05 refuses a POST without the CSRF token of the session
        # it belongs to (403), and that session only exists after a GET. The
        # form then also names its fields differently (login_userid,
        # login_op=cud-login), so post back whatever form we were served.
        page = await self._get(url)
        data = _login_form_data(BeautifulSoup(page.text, "lxml"), username, password)
        resp = await self._post(url, data=data)

        soup = BeautifulSoup(resp.text, "lxml")
        # If the login form is still present, authentication failed
        if soup.find("form", id="auth"):
            raise AuthenticationError("Login failed: invalid credentials")

    async def get_loans(self) -> list[LoanItem]:
        resp = await self._get(f"{self.base_url}/cgi-bin/koha/opac-user.pl")

        soup = BeautifulSoup(resp.text, "lxml")

        # Keep the renewal form's hidden fields (borrowernumber, and the CSRF
        # token on Koha >= 24.05) for renew_loan().
        renew_form = soup.find("form", id="renewselected")
        if renew_form and isinstance(renew_form, Tag):
            self._renew_fields = _hidden_fields(renew_form)
            if self._renew_fields.get("borrowernumber"):
                self._borrowernumber = self._renew_fields["borrowernumber"]
            token = _attr(soup.select_one('meta[name="csrf-token"]'), "content")
            if token and "csrf_token" not in self._renew_fields:
                self._renew_fields["csrf_token"] = token

        self._require_logged_in(soup)

        table = soup.find("table", id="checkoutst")
        if not table or not isinstance(table, Tag):
            # Account page without a checkout table: nothing is borrowed.
            return []

        rows = table.select("tbody tr")
        self._issue_ids = {issue for issue in map(_extract_issue_id, rows) if issue}
        return [self._parse_loan_row(row) for row in rows]

    async def get_fees(self) -> list[FeeItem]:
        resp = await self._get(f"{self.base_url}/cgi-bin/koha/opac-account.pl")

        soup = BeautifulSoup(resp.text, "lxml")
        self._require_logged_in(soup)

        table = soup.find("table", id="finestable")
        if not table or not isinstance(table, Tag):
            # Account page without a fees table: no outstanding fees.
            return []

        fees: list[FeeItem] = []
        for row in table.select("tbody tr"):
            fees.append(self._parse_fee_row(row))
        return fees

    def _require_logged_in(self, soup: BeautifulSoup) -> None:
        """Fail loudly when the page is not a logged-in account page.

        Returning an empty list here would be indistinguishable from an
        account with nothing on it, which is how a scraper silently erases a
        borrowing history.
        """
        if any(soup.select_one(marker) for marker in self.ACCOUNT_MARKERS):
            return
        raise ParseError("Not a logged-in account page; the session may have expired")

    async def renew_loan(self, item_id: str) -> bool:
        if not self._borrowernumber:
            # Need to fetch loans first to obtain borrowernumber
            await self.get_loans()
        if not self._borrowernumber:
            return False

        by_issue = item_id in self._issue_ids
        data = {
            "borrowernumber": self._borrowernumber,
            "from": "opac_user",
            **{name: value for name, value in self._renew_fields.items() if name not in ("item", "issue")},
            "issue" if by_issue else "item": item_id,
        }
        if "csrf_token" in data:
            # Koha >= 24.05: opac-renew.pl dies unless op is cud-renew.
            data.setdefault("op", "cud-renew")

        resp = await self._post(f"{self.base_url}/cgi-bin/koha/opac-renew.pl", check=False, data=data)
        if resp.status_code != 200:
            return False
        # The server redirects to opac-user.pl?renewed=<itemnumbers, ':'-joined>.
        renewed = [part for part in resp.url.params.get("renewed", "").split(":") if part]
        if by_issue:
            # Asked by checkout, answered by itemnumber -- which the current
            # page never shows. One checkout in, one renewal out is success.
            return len(renewed) == 1
        return item_id in renewed

    async def renew_all(self, days_remaining_threshold: int = 14) -> int:
        loans = await self.get_loans()
        renewed = 0
        for loan in loans:
            if loan.can_be_renewed and loan.days_remaining <= days_remaining_threshold:
                if await self.renew_loan(loan.item_id):
                    renewed += 1
        return renewed

    async def fetch_details(self, loan: LoanItem) -> LoanItem:
        """Fill in ISBN and a better cover from the catalogue detail page."""
        if not loan.detail_url:
            return loan

        resp = await self._get(loan.detail_url)
        soup = BeautifulSoup(resp.text, "lxml")

        isbn = _first_text(soup, 'span[property="isbn"]')
        if isbn is None:
            # Non-book media carry a product GTIN here, not a book number.
            ean = _first_text(soup, 'span[property="ean"]')
            if ean and _ISBN13_PATTERN.match(ean):
                isbn = ean
        if isbn:
            loan.isbn = isbn

        cover = self._absolute(_attr(soup.select_one("div.bookcover div.cover-image img"), "src"))
        if cover and self.NO_COVER_MARKER not in cover:
            loan.cover_url = cover

        return loan

    def _absolute(self, url: str | None) -> str | None:
        """Resolve an OPAC-relative URL against the configured base URL."""
        if not url:
            return None
        return urljoin(f"{self.base_url}/", url)

    def _parse_loan_row(self, row: Tag) -> LoanItem:
        title_tag = row.select_one("td.title a.title")
        title = _title_text(title_tag)

        author = _cell_text(row, "td.author")
        # The id opac-renew.pl takes: the itemnumber up to 22.11, the checkout
        # (issue_id) on 25.11.
        renew_id = _extract_itemnumber(row) or _extract_issue_id(row)
        item_id = renew_id or _extract_biblionumber(title_tag)
        media_type = _cell_text(row, "td.itype")
        call_number = _cell_text(row, "td.call_no")
        library_branch = _cell_text(row, "td.branch")

        due_date = _parse_data_order_date(row, "td.date_due")
        checkout_date = _parse_data_order_date(row, "td.checkout_date")

        detail_url = self._absolute(_attr(title_tag, "href"))
        cover_url = self._absolute(_attr(row.select_one("td.jacketcell img"), "src"))
        if cover_url and self.NO_COVER_MARKER in cover_url:
            cover_url = None

        times_renewed, max_renewals = _parse_renewals(row)
        no_renewal_before = _parse_no_renewal_before(row)
        renewals_disabled = _is_renewals_disabled(row)

        # Koha renders the renew control (checkbox/link carrying the
        # itemnumber or issue_id) only for a loan it would accept a renewal for, and
        # opac-renew.pl takes nothing else. Without it the row is not
        # renewable *now*, whatever the counters say -- e.g. a "no renewal
        # before" date that has passed since the page was rendered.
        can_be_renewed = (
            bool(renew_id)
            and times_renewed < max_renewals
            and not renewals_disabled
            and (no_renewal_before is None or date.today() >= no_renewal_before)
        )

        return LoanItem(
            title=title,
            item_id=item_id,
            due_date=due_date or date.today(),
            checkout_date=checkout_date,
            author=author or None,
            media_type=media_type or None,
            library_branch=library_branch or None,
            call_number=call_number or None,
            can_be_renewed=can_be_renewed,
            times_renewed=times_renewed,
            max_renewals=max_renewals,
            renew_not_before=no_renewal_before,
            cover_url=cover_url,
            detail_url=detail_url,
        )

    @staticmethod
    def _parse_fee_row(row: Tag) -> FeeItem:
        cells = row.find_all("td")
        if len(cells) < 6:
            return FeeItem(description="", amount=0.0)

        created_str = cells[0].get_text(strip=True)
        description = cells[3].get_text(strip=True)
        amount_str = cells[5].get_text(strip=True)

        return FeeItem(
            description=description,
            amount=_parse_german_decimal(amount_str),
            date=_parse_german_date(created_str),
        )


class KohaBackend(RemseckBackend):
    """Any Koha/LMSCloud OPAC, addressed by ``base_url``.

    Remseck's parser reads stock Koha markup, so the only thing another
    library needs is its own host. The default is the Stadtbibliothek
    Neumarkt, the library this type was added for.
    """

    library_type = LibraryType.KOHA
    BASE_URL = "https://sb-neumarkt.lmscloud.net"


def _extract_itemnumber(row: Tag) -> str:
    """Extract itemnumber from the renew checkbox or link in the renew cell.

    The Koha OPAC uses itemnumber (not barcode/biblionumber) for renewal.
    It appears as: <input type="checkbox" name="item" value="678885"/>
    or: <a href="...opac-renew.pl?...item=678885...">
    """
    checkbox = row.select_one('td.renew input[name="item"]')
    if checkbox and isinstance(checkbox, Tag):
        val = checkbox.get("value")
        if isinstance(val, str):
            return val
    # Fallback: extract from renewal link
    link = row.select_one("td.renew a[href*='opac-renew.pl']")
    if link and isinstance(link, Tag):
        href = link.get("href", "")
        if isinstance(href, str):
            m = re.search(r"item=(\d+)", href)
            if m:
                return m.group(1)
    return ""


def _extract_issue_id(row: Tag) -> str:
    """Extract the checkout id Koha 25.11 renews by.

    It appears as: <input type="checkbox" name="issue" value="7700001" />
    or: <a class="submit-form-link" data-issue="7700001" data-op="cud-renew">
    """
    checkbox = row.select_one('td.renew input[name="issue"]')
    value = _attr(checkbox, "value")
    if value:
        return value
    return _attr(row.select_one("td.renew a[data-issue]"), "data-issue") or ""


def _hidden_fields(form: Tag) -> dict[str, str]:
    """The named hidden inputs of a form, as the browser would submit them."""
    fields: dict[str, str] = {}
    for tag in form.select('input[type="hidden"][name]'):
        name = _attr(tag, "name")
        if name:
            fields[name] = _attr(tag, "value") or ""
    return fields


def _login_form_data(soup: BeautifulSoup, username: str, password: str) -> dict[str, str]:
    """Fill in the OPAC login form we were served.

    Koha 22.11 names the fields ``userid``/``password``; 25.11 renamed them
    ``login_userid``/``login_password`` and added ``login_op=cud-login`` and a
    ``csrf_token`` tied to the session. Taking the names and hidden fields from
    the page keeps both working. Without a form (a page we do not recognise)
    fall back to the names Koha has always accepted.
    """
    data = {"koha_login_context": "opac"}
    form = soup.find("form", id="auth")
    if not isinstance(form, Tag):
        return {**data, "userid": username, "password": password}
    data.update(_hidden_fields(form))
    user_field = _attr(form.select_one("#userid") or form.select_one('input[name$="userid"]'), "name")
    password_field = _attr(form.select_one('input[type="password"]'), "name")
    data[user_field or "userid"] = username
    data[password_field or "password"] = password
    return data


def _extract_biblionumber(title_tag: Tag | None) -> str:
    """Extract biblionumber from the title link href (e.g. biblionumber=12345)."""
    if not title_tag:
        return ""
    href = title_tag.get("href", "")
    if isinstance(href, str):
        m = re.search(r"biblionumber=(\d+)", href)
        if m:
            return m.group(1)
    return ""


def _title_text(title_tag: Tag | None) -> str:
    """Read the title out of the loan row's catalogue link.

    Koha puts the title and its subtitle in sibling spans with no separator
    between them, so taking the link's text whole runs the two together:
    "So geht Technik!" and "Warum Toaster toasten" arrive as one word. Join
    them the way Koha's own detail page does, and fall back to the plain text
    for installations that render no spans at all.
    """
    if title_tag is None:
        return ""
    parts = [
        span.get_text(strip=True)
        for span in title_tag.select("span.biblio-title, span.subtitle, span.part_name, span.part_number")
    ]
    parts = [part for part in parts if part]
    if parts:
        return " : ".join(parts)
    return title_tag.get_text(strip=True)


def _attr(tag: Tag | None, name: str) -> str | None:
    if tag is None:
        return None
    value = tag.get(name)
    return value if isinstance(value, str) else None


def _first_text(soup: BeautifulSoup, selector: str) -> str | None:
    tag = soup.select_one(selector)
    if tag is None:
        return None
    text = tag.get_text(strip=True)
    return text or None


def _cell_text(row: Tag, selector: str) -> str:
    cell = row.select_one(selector)
    if not cell:
        return ""
    # Remove tdlabel spans before extracting text (Koha adds hidden labels)
    for label in cell.select("span.tdlabel"):
        label.decompose()
    return cell.get_text(strip=True)


def _parse_data_order_date(row: Tag, selector: str) -> date | None:
    cell = row.select_one(selector)
    if not cell:
        return None
    data_order = cell.get("data-order")
    if data_order and isinstance(data_order, str):
        try:
            # data-order may contain datetime "2026-04-25 23:59:00"; take date part only
            date_str = data_order.split()[0]
            return date.fromisoformat(date_str)
        except (ValueError, IndexError):
            pass
    # Fallback: parse German date from text
    return _parse_german_date(cell.get_text(strip=True))


def _parse_german_date(text: str) -> date | None:
    """Parse DD.MM.YYYY format."""
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", text)
    if m:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    return None


def _parse_german_decimal(text: str) -> float:
    """Parse German decimal format (comma as separator)."""
    cleaned = text.replace(".", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _parse_renewals(row: Tag) -> tuple[int, int]:
    """Extract (times_renewed, max_renewals) from renewal cell.

    Real format: "( X von Y Verlängerungen verbleiben )" where X = remaining, Y = total.
    """
    renew_cell = row.select_one("td.renew")
    if not renew_cell:
        return 0, 0
    text = renew_cell.get_text()
    m = re.search(r"(\d+)\s+von\s+(\d+)\s+Verlängerungen\s+verbleiben", text)
    if m:
        remaining = int(m.group(1))
        total = int(m.group(2))
        return total - remaining, total
    # Legacy fallback: "Verlängerungen: X von Y" or "X von Y"
    m = re.search(r"(\d+)\s+von\s+(\d+)", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    return 0, 0


def _parse_no_renewal_before(row: Tag) -> date | None:
    """Extract the earliest renewal date from 'Keine Verlängerung vor DD.MM.YYYY HH:MM'."""
    span = row.select_one("span.no-renewal-before")
    if not span:
        return None
    text = span.get_text(strip=True)
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", text)
    if m:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    return None


def _is_renewals_disabled(row: Tag) -> bool:
    """Check if renewals are explicitly disabled via 'Keine Verlängerung möglich'."""
    span = row.select_one("span.renewals-disabled")
    return span is not None
