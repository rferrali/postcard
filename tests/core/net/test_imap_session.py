import imaplib
import ssl

import pytest

from postcard.core.net.auth import MECHANISM_XOAUTH2, Credential
from postcard.core.net.imap_session import (
    HEADER_FIELDS,
    FetchedHeader,
    ImapError,
    ImapSession,
)


class FakeImap:
    def __init__(
        self,
        search_reply=("OK", [b"4 9 20"]),
        fetch_reply=None,
        status_reply=None,
        select_reply=("OK", [b"5"]),
        response_replies=None,
    ):
        self.calls = []
        self.welcome = b"fake imap"
        self._search_reply = search_reply
        self._fetch_reply = fetch_reply
        self._status_reply = status_reply
        self._select_reply = select_reply
        # Keyed by response code, as imaplib's response() is. Popped on read,
        # because the real one clears what it hands back.
        self._response_replies = dict(response_replies or {})

    def uid(self, *args):
        self.calls.append(args)
        # UID FETCH and UID SEARCH come through the same method on imaplib.
        if args and args[0].upper() == "FETCH" and self._fetch_reply is not None:
            return self._fetch_reply
        return self._search_reply

    def select(self, mailbox, readonly=True):
        self.calls.append(("SELECT", mailbox, readonly))
        return self._select_reply

    def response(self, code):
        self.calls.append(("RESPONSE", code))
        return code, self._response_replies.pop(code, [None])

    def fetch(self, *args):
        self.calls.append(args)
        return self._fetch_reply

    def status(self, *args):
        self.calls.append(args)
        return self._status_reply

    def authenticate(self, mechanism, authobject):
        self.calls.append(("AUTHENTICATE", mechanism, authobject(b"")))

    def login(self, user, password):
        self.calls.append(("LOGIN", user, password))

    def starttls(self, ssl_context=None):
        self.calls.append(("STARTTLS", ssl_context))


def connect(monkeypatch, imap: FakeImap) -> ImapSession:
    monkeypatch.setattr(
        "postcard.core.net.imap_session.imaplib.IMAP4_SSL",
        lambda *args, **kwargs: imap,
    )
    session = ImapSession("imap.example.com", 993)
    session.connect()
    return session


def test_a_connection_that_answers_noop_is_alive(monkeypatch):
    imap = FakeImap()
    imap.noop = lambda: ("OK", [b""])

    assert connect(monkeypatch, imap).is_alive() is True


def _raising(error: Exception):
    def noop():
        raise error

    return noop


@pytest.mark.parametrize(
    "noop",
    [
        lambda: ("NO", [b"try again later"]),
        lambda: ("BAD", [b"unknown command"]),
        _raising(OSError("connection reset")),
        _raising(imaplib.IMAP4.abort("socket error: EOF")),
    ],
)
def test_a_connection_that_does_not_answer_a_noop_is_not_alive(monkeypatch, noop):
    imap = FakeImap()
    imap.noop = noop

    assert connect(monkeypatch, imap).is_alive() is False


def test_search_uids_uses_uid_search_all_and_returns_the_uids(monkeypatch):
    imap = FakeImap()
    session = connect(monkeypatch, imap)

    assert session.search_uids() == {"4", "9", "20"}
    assert imap.calls == [("SEARCH", "ALL")]


# --- search failure messages ------------------------------------------------
# Each of these used to raise the same "malformed data" text, which said
# nothing about which of the four checks had tripped.


def test_a_non_ok_status_says_the_search_failed(monkeypatch):
    session = connect(monkeypatch, FakeImap(search_reply=("NO", [b"nope"])))
    with pytest.raises(ImapError, match="search failed"):
        session.search_uids()


def test_a_non_list_payload_names_the_type_it_got(monkeypatch):
    session = connect(monkeypatch, FakeImap(search_reply=("OK", "4 9")))
    with pytest.raises(ImapError, match="search returned str, not a list"):
        session.search_uids()


def test_a_non_bytes_item_is_reported_as_such(monkeypatch):
    session = connect(monkeypatch, FakeImap(search_reply=("OK", [b"4", 9])))
    with pytest.raises(ImapError, match="non-bytes item"):
        session.search_uids()


def test_non_numeric_uids_are_listed(monkeypatch):
    session = connect(monkeypatch, FakeImap(search_reply=("OK", [b"4 bogus"])))
    with pytest.raises(ImapError, match=r"non-numeric UIDs: \['bogus'\]"):
        session.search_uids()


# --- unseen_count -----------------------------------------------------------


def test_unseen_count_asks_for_status_and_reads_the_number(monkeypatch):
    imap = FakeImap(status_reply=("OK", [b'"[Gmail]/All Mail" (UNSEEN 12)']))
    session = connect(monkeypatch, imap)

    assert session.unseen_count("[Gmail]/All Mail") == 12
    # Quoted, so the space stays inside one token and the server doesn't say BAD.
    assert imap.calls == [('"[Gmail]/All Mail"', "(UNSEEN)")]


def test_a_refused_status_names_the_mailbox(monkeypatch):
    session = connect(monkeypatch, FakeImap(status_reply=("NO", [b"unavailable"])))
    with pytest.raises(ImapError, match="could not read the status of Junk"):
        session.unseen_count("Junk")


def test_a_status_reply_without_an_unseen_field_is_an_error(monkeypatch):
    session = connect(monkeypatch, FakeImap(status_reply=("OK", [b'"X" (MESSAGES 9)'])))
    with pytest.raises(ImapError, match="no UNSEEN"):
        session.unseen_count("X")


def test_an_empty_status_reply_is_an_error(monkeypatch):
    session = connect(monkeypatch, FakeImap(status_reply=("OK", [None])))
    with pytest.raises(ImapError, match="no UNSEEN"):
        session.unseen_count("X")


# --- fetch_recent_headers ---------------------------------------------------

HEADER_BYTES = (
    b"Date: Thu, 16 Jul 2026 10:00:00 +0000\r\n"
    b"From: Ada Lovelace <ada@example.com>\r\n"
    b"To: Me <me@example.com>\r\n"
    b"Subject: Lunch\r\n"
    b"Message-ID: <a@example.com>\r\n"
    b"\r\n"
)


def test_fetch_recent_headers_returns_typed_rows(monkeypatch):
    # Arrange: one message, seen but not flagged, plus the stray ")" line
    # imaplib appends as plain bytes rather than a tuple.
    reply = (
        "OK",
        [(b"1 (UID 42 FLAGS (\\Seen) BODY[HEADER.FIELDS ...]", HEADER_BYTES), b")"],
    )
    session = connect(monkeypatch, FakeImap(fetch_reply=reply))

    # Act
    (header,) = session.fetch_recent_headers(exists=1, limit=50)

    # Assert: raw wire values, not display-ready ones -- the date is still the
    # original RFC 5322 string and the address is unparsed.
    assert isinstance(header, FetchedHeader)
    assert header.uid == "42"
    assert header.from_header == "Ada Lovelace <ada@example.com>"
    assert header.subject == "Lunch"
    assert header.date == "Thu, 16 Jul 2026 10:00:00 +0000"
    assert header.seen is True
    assert header.flagged is False


def test_a_missing_header_reads_back_as_empty(monkeypatch):
    reply = ("OK", [(b"1 (UID 7 FLAGS ()", b"Subject: Hi\r\n\r\n")])
    session = connect(monkeypatch, FakeImap(fetch_reply=reply))

    (header,) = session.fetch_recent_headers(exists=1, limit=50)

    assert header.cc_header == ""
    assert header.in_reply_to == ""
    assert header.references == ""
    assert header.seen is False


def test_an_empty_mailbox_is_not_fetched_at_all(monkeypatch):
    imap = FakeImap()
    session = connect(monkeypatch, imap)

    assert session.fetch_recent_headers(exists=0, limit=50) == []
    assert imap.calls == []


def test_paging_past_the_oldest_message_returns_nothing(monkeypatch):
    imap = FakeImap()
    session = connect(monkeypatch, imap)

    assert session.fetch_recent_headers(exists=10, limit=50, offset=10) == []
    assert imap.calls == []


# --- append -----------------------------------------------------------------


class AppendingImap(FakeImap):
    def __init__(self, reply=("OK", [b"[APPENDUID 1 7] APPEND completed"])):
        super().__init__()
        self._reply = reply
        self.capabilities = ("IMAP4REV1", "X-GM-EXT-1")

    def append(self, *args):
        self.calls.append(args)
        return self._reply


def test_append_quotes_the_mailbox_and_stores_the_copy_as_read(monkeypatch):
    # A Sent mailbox with a space in its name arrives as two tokens unless it
    # is quoted, and the server answers BAD.
    imap = AppendingImap()
    session = connect(monkeypatch, imap)

    session.append("[Gmail]/Sent Mail", b"raw")

    assert imap.calls == [('"[Gmail]/Sent Mail"', "\\Seen", None, b"raw")]


def test_append_raises_when_the_server_refuses(monkeypatch):
    session = connect(monkeypatch, AppendingImap(reply=("NO", [b"[TRYCREATE]"])))

    with pytest.raises(ImapError, match="could not append to Sent"):
        session.append("Sent", b"raw")


def test_has_capability_is_case_insensitive(monkeypatch):
    session = connect(monkeypatch, AppendingImap())

    assert session.has_capability("x-gm-ext-1")
    assert not session.has_capability("X-SOMETHING-ELSE")


def test_xoauth2_hands_imaplib_the_raw_sasl_response(monkeypatch):
    # imaplib base64-encodes the callback's return itself, so it has to get the
    # bytes unencoded.
    imap = FakeImap()
    session = connect(monkeypatch, imap)

    session.sign_in(Credential("me@example.com", "token", MECHANISM_XOAUTH2))

    assert imap.calls == [
        ("AUTHENTICATE", "XOAUTH2", b"user=me@example.com\x01auth=Bearer token\x01\x01")
    ]


def test_a_password_account_still_uses_plain_login(monkeypatch):
    imap = FakeImap()
    session = connect(monkeypatch, imap)

    session.sign_in(Credential("me@example.com", "hunter2"))

    assert imap.calls == [("LOGIN", "me@example.com", "hunter2")]


def test_an_unknown_mechanism_fails_rather_than_staying_unauthenticated(monkeypatch):
    imap = FakeImap()
    session = connect(monkeypatch, imap)

    with pytest.raises(ImapError, match="unsupported mechanism none"):
        session.sign_in(Credential("me@example.com", "", "none"))

    assert imap.calls == []


# --- TLS -------------------------------------------------------------------
# imaplib defaults to ssl._create_stdlib_context(): check_hostname off,
# verify_mode CERT_NONE. Left alone, every sync accepts any certificate and
# hands the password to whoever is on the path.


def _assert_verifies(context: ssl.SSLContext) -> None:
    assert context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_connect_gives_imap4_ssl_a_verifying_context(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "postcard.core.net.imap_session.imaplib.IMAP4_SSL",
        lambda *args, **kwargs: captured.update(kwargs) or FakeImap(),
    )

    ImapSession("imap.example.com", 993).connect()

    _assert_verifies(captured["ssl_context"])


def test_connect_gives_starttls_a_verifying_context(monkeypatch):
    imap = FakeImap()
    monkeypatch.setattr(
        "postcard.core.net.imap_session.imaplib.IMAP4",
        lambda *args, **kwargs: imap,
    )

    ImapSession("imap.example.com", 143, "starttls").connect()

    assert imap.calls[0][0] == "STARTTLS"
    _assert_verifies(imap.calls[0][1])


# --- select and UIDVALIDITY -------------------------------------------------


def test_select_reports_how_much_the_mailbox_holds(monkeypatch):
    imap = FakeImap(select_reply=("OK", [b"1234"]))

    assert connect(monkeypatch, imap).select("INBOX").exists == 1234


def test_select_reports_the_mailbox_uid_validity(monkeypatch):
    imap = FakeImap(response_replies={"UIDVALIDITY": [b"998877"]})

    assert connect(monkeypatch, imap).select("INBOX").uid_validity == "998877"


def test_select_defaults_to_read_only_so_mail_is_never_marked_seen(monkeypatch):
    imap = FakeImap()

    connect(monkeypatch, imap).select("INBOX")

    assert ("SELECT", '"INBOX"', True) in imap.calls


def test_selecting_writable_is_explicit(monkeypatch):
    imap = FakeImap()

    connect(monkeypatch, imap).select("INBOX", is_readonly=False)

    assert ("SELECT", '"INBOX"', False) in imap.calls


def test_a_mailbox_that_will_not_open_is_an_error(monkeypatch):
    imap = FakeImap(select_reply=("NO", [b"no such mailbox"]))

    with pytest.raises(ImapError, match="could not open Nope"):
        connect(monkeypatch, imap).select("Nope")


def test_an_empty_mailbox_selects_as_zero(monkeypatch):
    imap = FakeImap(select_reply=("OK", [b""]))

    assert connect(monkeypatch, imap).select("INBOX").exists == 0


@pytest.mark.parametrize(
    "reply",
    [
        [None],  # the server never sent the response code
        [b"not-a-number"],  # or sent something we cannot read
        [b""],
    ],
)
def test_an_unreadable_uid_validity_reads_as_unknown_not_as_changed(monkeypatch, reply):
    # "" has to mean "don't know": throwing a folder's mail away needs positive
    # evidence that the mailbox changed, never a failure to parse the reply.
    imap = FakeImap(response_replies={"UIDVALIDITY": reply})

    assert connect(monkeypatch, imap).select("INBOX").uid_validity == ""


# --- search_uids ------------------------------------------------------------


def test_search_uids_defaults_to_the_whole_inventory(monkeypatch):
    imap = FakeImap()

    connect(monkeypatch, imap).search_uids()

    assert ("SEARCH", "ALL") in imap.calls


@pytest.mark.parametrize("criterion", ["UNSEEN", "FLAGGED"])
def test_search_uids_passes_a_flag_criterion_through(monkeypatch, criterion):
    imap = FakeImap()

    assert connect(monkeypatch, imap).search_uids(criterion) == {"4", "9", "20"}
    assert ("SEARCH", criterion) in imap.calls


# --- fetch_headers_for_uids -------------------------------------------------


def test_fetch_headers_for_uids_asks_for_exactly_those_uids(monkeypatch):
    reply = ("OK", [(b"1 (UID 42 FLAGS (\\Seen)", HEADER_BYTES), b")"])
    imap = FakeImap(fetch_reply=reply)

    (header,) = connect(monkeypatch, imap).fetch_headers_for_uids(["42", "40", "7"])

    assert ("FETCH", "42,40,7", HEADER_FIELDS) in imap.calls
    assert header.uid == "42"
    assert header.subject == "Lunch"
    assert header.seen is True


def test_fetching_no_uids_does_not_go_to_the_server(monkeypatch):
    # An empty UID set is not an empty command but a malformed one.
    imap = FakeImap()

    assert connect(monkeypatch, imap).fetch_headers_for_uids([]) == []
    assert imap.calls == []


def test_a_failed_uid_fetch_is_an_error(monkeypatch):
    imap = FakeImap(fetch_reply=("NO", [b"server said no"]))

    with pytest.raises(ImapError, match="fetch failed"):
        connect(monkeypatch, imap).fetch_headers_for_uids(["1"])


def test_both_fetches_ask_for_the_same_header_fields(monkeypatch):
    # The threader and the list read these; a fetch that quietly asked for
    # fewer would store rows that can never be threaded.
    reply = ("OK", [(b"1 (UID 1 FLAGS ()", HEADER_BYTES)])
    imap = FakeImap(fetch_reply=reply)
    session = connect(monkeypatch, imap)

    session.fetch_recent_headers(exists=1, limit=50)
    session.fetch_headers_for_uids(["1"])

    asked = [call[-1] for call in imap.calls if call[0] in ("1:1", "FETCH")]
    assert asked == [HEADER_FIELDS, HEADER_FIELDS]
