"""Standard IMAP/SMTP operations shared by mailbox tools and the companion."""
from __future__ import annotations

import imaplib
import base64
import decimal
import hashlib
import json
import os
import re
import smtplib
import ssl
import time
from contextlib import contextmanager
from email.policy import SMTP

import httpx

from .mime import build_message, conversation_root, mailbox_addresses, parse_message


_LIST_HEADER = re.compile(rb'^\(([^)]*)\) (?:NIL|"(\\[\\"]|[^\\"])") ', re.I)
_PAGE_PREFIX = "imap-page:"
_PAGE_FIELDS = {"scope", "folder", "uidvalidity", "criteria", "top", "below"}
_SEARCH_NOTE = ("Newest UID first: the order this folder stored the messages, not necessarily their date. "
                "An empty result is not proof that a message never arrived: server-side search can miss matches.")
_CURRENT_IDENTITY = "A current UID and UIDVALIDITY from search/read are required"
_UIDVALIDITY_CODE = re.compile(rb"\[(uidvalidity)(?= |\])", re.IGNORECASE)
_STATUS_WORD = re.compile(rb"\* (?P<type>(?i:OK|NO|BAD|PREAUTH|BYE))(?= |\r|$)")
_ANNOUNCED_VALIDITY = re.compile(rb"\* +(?i:OK|NO|BAD) +\[ *uidvalidity(?= |\]) *(?P<value>[^\]]*)", re.IGNORECASE)


class _IMAPResponseCodes:
    def _match(self, regex, data):
        # RFC 3501 spells status words and response codes without regard to case, but imaplib reads
        # only the uppercase forms: a mixed-case status line is filed under a meaningless type and
        # its response code is never read. Normalize just these names in status text, never literals.
        if regex is imaplib.Untagged_response and (announced := _ANNOUNCED_VALIDITY.match(data)):
            # Keep the code from the line itself: the library loses it from a mixed-case status
            # line and from a line that ends in a literal.
            if getattr(self, "_announced_validity", None) is None:
                self._announced_validity = []
            self._announced_validity.append(announced["value"])
        if regex is imaplib.Untagged_response and (word := _STATUS_WORD.match(data)) and word['type'] != word['type'].upper():
            data = b"* " + word['type'].upper() + data[word.end('type'):]
        if regex is imaplib.Response_code and (code := _UIDVALIDITY_CODE.match(data)) and code[1] != b"UIDVALIDITY":
            data = b"[UIDVALIDITY" + data[code.end():]
        return super()._match(regex, data)


class _IMAP4(_IMAPResponseCodes, imaplib.IMAP4):
    pass


class _IMAP4_SSL(_IMAPResponseCodes, imaplib.IMAP4_SSL):
    pass


_IMAP_UINT32_MAX = 0xFFFFFFFF  # RFC 3501: UID and UIDVALIDITY are 32-bit unsigned numbers


def normalize_imap_identity(uid, uidvalidity):
    """Accept exact positive 32-bit integers from JSON, never truncate, round or widen an identifier."""
    def positive_integer(value):
        if isinstance(value, decimal.Decimal):
            # A decimal read from a link keeps every written digit: 4.0000000000000001 is not 4.
            try:
                if not (value == value.to_integral_value() and 0 < value <= _IMAP_UINT32_MAX):
                    raise ValueError(_CURRENT_IDENTITY)
            except decimal.InvalidOperation:
                raise ValueError(_CURRENT_IDENTITY) from None
            return int(value)
        if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= _IMAP_UINT32_MAX:
            return int(value)
        if isinstance(value, float) and 0 < value <= _IMAP_UINT32_MAX and value.is_integer():
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"[0-9]+", value) and 0 < int(value) <= _IMAP_UINT32_MAX:
            return int(value)
        raise ValueError(_CURRENT_IDENTITY)

    return positive_integer(uid), positive_integer(uidvalidity)


_STAGE_REMEDIES = {
    "connect": "Check the host, port and security mode, and that the server (or Proton Bridge) is running and reachable.",
    "tls": "Check the security mode (SSL or STARTTLS) and the CA certificate or SHA-256 pin; for Proton Bridge use its certificate.",
    "auth": "Check the username and the app or Bridge password (not the account's website password), then save the connection.",
}


@contextmanager
def _stage(name):
    """Tag the first failing connection step; the tag never carries server text or credentials."""
    try:
        yield
    except Exception as exc:
        if not hasattr(exc, "mail_stage"):
            try:
                exc.mail_stage = name
            except AttributeError:
                pass
        raise


class MailConnectionError(RuntimeError):
    """A redacted connection diagnostic: protocol, stage, typed code and remedy only."""

    def __init__(self, protocol, exc):
        stage = getattr(exc, "mail_stage", "connect")
        if isinstance(exc, (ssl.SSLError, ssl.CertificateError)):
            stage = "tls"
        code = type(exc).__name__
        # IMAP and SMTP replies can echo the login; keep only a bracketed response code atom such as
        # [AUTHENTICATIONFAILED], or the numeric SMTP reply code.
        if isinstance(exc, imaplib.IMAP4.error) and (atom := re.search(r"\[([A-Z][A-Z0-9-]{1,40})\]", str(exc))):
            code += ":" + atom[1]
        if isinstance(exc, smtplib.SMTPResponseException):
            code += f":{int(exc.smtp_code)}"
        self.diagnostic = {"code": "connection_failed", "protocol": protocol, "stage": f"{protocol}_{stage}",
                           "error_type": code, "remedy": _STAGE_REMEDIES.get(stage, _STAGE_REMEDIES["connect"])}
        super().__init__(f"{protocol.upper()} {stage} failed ({code}). {self.diagnostic['remedy']}")


class MailClient:
    def __init__(self, settings=None):
        self.settings = settings if settings is not None else os.environ
        self._token = ""
        self._expires = 0.0

    def _get(self, key, default=""):
        return str(self.settings.get(key) or default)

    def _access_token(self):
        if self._token and time.time() < self._expires:
            return self._token
        refresh = self._get("EMAIL_OAUTH_REFRESH_TOKEN")
        if refresh:
            # Existing credentials only: this never starts an interactive login.
            response = httpx.post("https://oauth2.googleapis.com/token", data={
                "grant_type": "refresh_token", "refresh_token": refresh,
                "client_id": self._get("EMAIL_OAUTH_CLIENT_ID"),
                "client_secret": self._get("EMAIL_OAUTH_CLIENT_SECRET"),
            }, timeout=30)
            if response.status_code != 200:
                raise RuntimeError(f"OAuth token refresh failed (HTTP {response.status_code})")
            payload = response.json()
            self._token = str(payload.get("access_token") or "")
            self._expires = time.time() + max(0, int(payload.get("expires_in", 3600)) - 60)
        else:
            self._token = self._get("EMAIL_OAUTH_ACCESS_TOKEN")
        if not self._token:
            raise RuntimeError("OAuth access token or refresh credentials are required")
        return self._token

    def _auth(self, client, *, smtp=False):
        user = self._get("EMAIL_SMTP_USER", self._get("EMAIL_USER")) if smtp else self._get("EMAIL_USER")
        if not user:
            raise RuntimeError("EMAIL_USER is required")
        if self._get("EMAIL_AUTH_MODE", "password") == "oauth2":
            value = f"user={user}\x01auth=Bearer {self._access_token()}\x01\x01"
            if smtp:
                client.auth("XOAUTH2", lambda challenge=None: value if challenge is None else "")
            else:
                client.authenticate("XOAUTH2", lambda challenge: b"" if challenge else value.encode())
        else:
            password = self._get("EMAIL_SMTP_PASSWORD", self._get("EMAIL_PASSWORD")) if smtp else self._get("EMAIL_PASSWORD")
            if not password:
                raise RuntimeError("EMAIL_PASSWORD is required for password authentication")
            client.login(user, password)

    @staticmethod
    def _ok(result, operation):
        status, data = result
        if status != "OK":
            raise RuntimeError(f"IMAP {operation} failed ({status})")
        return data

    @contextmanager
    def imap(self, folder=None, *, readonly=True):
        host = self._get("EMAIL_IMAP_HOST")
        if not host:
            raise RuntimeError("EMAIL_IMAP_HOST is required")
        security = self._get("EMAIL_IMAP_SECURITY", "ssl")
        if security not in {"ssl", "starttls"}:
            raise ValueError("EMAIL_IMAP_SECURITY must be ssl or starttls")
        port = int(self._get("EMAIL_IMAP_PORT", 993 if security == "ssl" else 143))
        with _stage("tls"):
            context = self._tls_context()
        with _stage("connect"):
            box = (_IMAP4_SSL(host, port, ssl_context=context, timeout=30) if security == "ssl"
                   else _IMAP4(host, port, timeout=30))
        try:
            with _stage("tls"):
                if security == "starttls":
                    self._ok(box.starttls(ssl_context=context), "starttls")
                self._verify_tls(box)
            with _stage("auth"):
                self._auth(box)
            if folder is not None:
                self._ok(box.select(self.folder_name(folder), readonly=readonly), "select")
            yield box
        finally:
            try:
                box.logout()
            except (OSError, imaplib.IMAP4.error):
                pass

    @staticmethod
    def quote(value):
        value = str(value)
        if "\r" in value or "\n" in value or "\0" in value:
            raise ValueError("IMAP values cannot contain line breaks or NUL")
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'

    def _tls_context(self):
        fingerprint = self._get("EMAIL_TLS_FINGERPRINT").replace(":", "").lower()
        if fingerprint:
            if not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
                raise ValueError("TLS fingerprint must be the certificate's SHA-256 (64 hexadecimal characters)")
            # Bridge's private self-signed certificate is trusted by its exact
            # digest, checked before any password/token reaches the connection.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            return context
        certificate = self._get("EMAIL_TLS_CA")
        return ssl.create_default_context(cadata=certificate) if "-----BEGIN CERTIFICATE-----" in certificate else ssl.create_default_context(cafile=certificate or None)

    def _verify_tls(self, client):
        fingerprint = self._get("EMAIL_TLS_FINGERPRINT").replace(":", "").lower()
        if fingerprint and hashlib.sha256(client.sock.getpeercert(binary_form=True)).hexdigest() != fingerprint:
            raise ssl.SSLCertVerificationError("The server certificate does not match the configured SHA-256 fingerprint")

    @classmethod
    def folder_name(cls, value):
        """IMAP4 modified UTF-7; ASCII ampersands have their own escape."""
        out, chunk = [], []
        def flush():
            if chunk:
                encoded = base64.b64encode("".join(chunk).encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
                out.append("&" + encoded + "-")
                chunk.clear()
        for char in str(value):
            if " " <= char <= "~":
                flush()
                out.append("&-" if char == "&" else char)
            else:
                chunk.append(char)
        flush()
        return cls.quote("".join(out))

    @staticmethod
    def decode_folder(value):
        def decode(match):
            raw = match.group(1)
            if not raw:
                return "&"
            raw = raw.replace(",", "/")
            return base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-16-be")
        return re.sub(r"&([A-Za-z0-9+,]*)-", decode, str(value))

    @staticmethod
    def metadata(box):
        def integer(name):
            _, values = box.response(name)
            # A server may announce a newer value during SELECT; the last one names the folder now.
            latest = next((value for value in reversed(values or ()) if value), None)
            if latest is None:
                raise RuntimeError(f"IMAP server omitted {name}")
            return int(latest)
        values = integer("UIDVALIDITY"), integer("UIDNEXT")
        # The codes announced during SELECT named the folder; a later command checks what it announces itself.
        if getattr(box, "_announced_validity", None) is not None:
            box._announced_validity.clear()
        return values

    def uids(self, box, criteria):
        if any(not value.isascii() for value in criteria):
            result = self._search_utf8(box, criteria)
        else:
            result = box.uid("SEARCH", None, *criteria)
        data = self._ok(result, "search")
        return sorted(int(x) for x in (data[0] or b"").split())

    @staticmethod
    def _search_utf8(box, criteria):
        """Issue UTF-8 SEARCH literals, including more than one Unicode operand.

        imaplib's public literal property supports only one final literal. Use
        its existing tagged-response parser for the multi-literal wire exchange.
        Each synchronization wait retains the connection's ordinary timeout.
        """
        tag = box._new_tag()
        box.untagged_responses.pop("SEARCH", None)
        pending = tag + b" UID SEARCH CHARSET UTF-8"
        for token in criteria:
            if token.isascii():
                pending += b" " + token.encode("ascii")
                continue
            value = token
            if value.startswith('"') and value.endswith('"'):
                value = re.sub(r'\\([\\"])', r'\1', value[1:-1])
            literal = value.encode("utf-8")
            box.send(pending + b" {" + str(len(literal)).encode() + b"}\r\n")
            while box._get_response() is not None:
                if box.tagged_commands[tag] is not None:
                    return box._untagged_response(*box._command_complete("UID", tag), "SEARCH")
            pending = literal
        box.send(pending + b"\r\n")
        return box._untagged_response(*box._command_complete("UID", tag), "SEARCH")

    def fetch(self, box, folder, uid, validity, *, include_attachment_data=False, headers_only=False):
        body = "BODY.PEEK[HEADER]" if headers_only else "BODY.PEEK[]"
        data = self._ok(box.uid("FETCH", str(int(uid)), f"({body} INTERNALDATE FLAGS)"), "fetch")
        self._check_validity(box, validity)
        part = next((p for p in data if isinstance(p, tuple) and isinstance(p[1], bytes)), None)
        if part is None:
            raise RuntimeError(f"IMAP UID {uid} disappeared before it could be read")
        message = parse_message(part[1], folder=folder, uid=uid, include_attachment_data=include_attachment_data,
                                missing_id="" if headers_only else None)
        metadata = b" ".join(p[0] if isinstance(p, tuple) else p for p in data if isinstance(p, (bytes, tuple)))
        date = imaplib.Internaldate2tuple(metadata)
        if date is None:
            raise RuntimeError("IMAP FETCH omitted INTERNALDATE")
        message.update(uidvalidity=validity, internal_date=time.mktime(date),
                       flags=re.findall(rb"FLAGS \(([^)]*)\)", metadata)[0].decode().split()
                       if b"FLAGS (" in metadata else [])
        if headers_only:
            message.pop("body", None)
            message.pop("_raw_source", None)
        return message

    @staticmethod
    def _criteria_digest(criteria):
        return hashlib.sha256(json.dumps(criteria).encode("ascii")).hexdigest()

    def _page_position(self, token, *, scope, folder, digest):
        """Check a continuation before any IMAP command; UIDVALIDITY is compared after SELECT."""
        try:
            text = str(token)
            if not text.startswith(_PAGE_PREFIX):
                raise ValueError
            encoded = text[len(_PAGE_PREFIX):]
            value = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            if (set(value) != _PAGE_FIELDS or not all(isinstance(value[key], str) for key in ("scope", "folder", "criteria"))
                    or not all(type(value[key]) is int for key in ("uidvalidity", "top", "below"))
                    or value["uidvalidity"] < 1 or not 1 < value["below"] <= value["top"]):
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("Use the next_page_token from the previous email_search page unchanged") from None
        if value["scope"] != scope:
            raise ValueError("This page_token belongs to another account; continue with that account_id or search again without page_token")
        if value["folder"] != self._canonical_folder(str(folder)):
            raise ValueError(f"This page_token continues folder {value['folder']!r}; repeat that folder and the same criteria, "
                             "or search again without page_token")
        if value["criteria"] != digest:
            raise ValueError("This page_token belongs to different criteria; repeat the first page's exact criteria, "
                             "or search again without page_token")
        return value

    def search(self, *, folder="INBOX", criteria=None, limit=50, page_token="", scope=""):
        """One page of matching headers, newest UID first, and its continuation.

        UID order is the order this folder stored the messages, not their date. A
        continuation names the same scope (the service passes the account), folder,
        criteria and UIDVALIDITY. It keeps the first page's highest matching UID, so
        mail arriving between pages neither repeats nor shifts them; a new search sees it.
        """
        criteria = criteria or ["ALL"]
        if not isinstance(criteria, list) or not all(isinstance(c, str) and not any(x in c for x in "\r\n\0") for c in criteria):
            raise ValueError("criteria must be an array of IMAP search tokens without line breaks")
        count = max(1, min(200, int(limit)))
        digest = self._criteria_digest(criteria)
        position = self._page_position(page_token, scope=scope, folder=folder, digest=digest) if page_token else None
        with self.imap(folder) as box:
            validity, _ = self.metadata(box)
            if position and position["uidvalidity"] != validity:
                raise ValueError(f"Folder {folder!r} reports UIDVALIDITY {validity}, but this page_token was issued under "
                                 f"{position['uidvalidity']}, so its UIDs no longer apply; search again without page_token")
            uids = self.uids(box, criteria)
            top = position["top"] if position else (uids[-1] if uids else 0)
            matches = [uid for uid in uids if uid <= top]
            remaining = [uid for uid in matches if uid < position["below"]] if position else matches
            chosen = remaining[-count:]
            messages = [self.fetch(box, folder, uid, validity, headers_only=True) for uid in reversed(chosen)]
        for message in messages:
            message.pop("body", None)
        more = len(remaining) > len(chosen)
        token = ""
        if more:
            fields = {"scope": scope, "folder": self._canonical_folder(str(folder)), "uidvalidity": validity,
                      "criteria": digest, "top": top, "below": chosen[0]}
            token = _PAGE_PREFIX + base64.urlsafe_b64encode(
                json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
        return {"folder": folder, "uidvalidity": validity, "total": len(matches), "returned": len(messages),
                "has_more": more, "next_page_token": token, "order": "uid_desc", "search_note": _SEARCH_NOTE,
                "messages": messages}

    def find_message(self, message_id, *, folder="INBOX"):
        """Read all substring-search candidates; only the full intake identity establishes a match."""
        from .mime import canonical_message_id, unique_reply_source
        token = canonical_message_id(message_id)
        matches, page = [], ''
        while True:
            found = self.search(folder=folder, criteria=["HEADER", "Message-ID", self.quote(token)], limit=50,
                                **({'page_token': page} if page else {}))
            for row in found['messages']:
                matches.append(self.read(uid=row['uid'], uidvalidity=row['uidvalidity'], folder=folder))
            page = found.get('next_page_token')
            if not page:
                return unique_reply_source(matches, token)

    @staticmethod
    def _check_validity(box, validity):
        # SELECT metadata was consumed already. Check every new code from this
        # FETCH before using its data, so a changed folder cannot label another message.
        _, updates = box.response("UIDVALIDITY")
        for value in [*(getattr(box, "_announced_validity", None) or ()), *(updates or ())]:
            if value is None:
                continue
            # The library reads the code up to the last "]" of its line. The leading number is the code only
            # when "]" or the end of the value follows it; a damaged value like "7x" stops the operation.
            code = re.match(r"\s*(\d+)(?=\]|$)", value.decode("ascii", "replace") if isinstance(value, bytes) else str(value))
            if code is None or int(code[0]) != validity:
                raise ValueError(_CURRENT_IDENTITY)

    def identity_root(self, box, folder, uid, uidvalidity):
        """The selected message's RFC conversation exactly as intake derives it from the full source.

        The whole header section is parsed first, preserving malformed lines and parser boundaries. Only
        when they give no identity (absent or damaged Message-ID and no reply headers) is the full source read, as
        intake hashes it."""
        def peek(section):
            data = self._ok(box.uid("FETCH", str(uid), f"({section})"), "fetch")
            # SELECT metadata was consumed already. Check every new code from
            # this FETCH before looking up more data or preparing a write.
            self._check_validity(box, uidvalidity)
            part = next((p for p in data if isinstance(p, tuple) and isinstance(p[1], bytes)), None)
            if part is None:
                raise RuntimeError(f"IMAP UID {uid} disappeared before its conversation could be read")
            return part[1]
        headers = parse_message(peek("BODY.PEEK[HEADER]"),
                                folder=folder, uid=uid, missing_id="")
        if check := getattr(self, 'retained_source_check', None):
            # The fresh projection tells a cached old projection from the real chain; checked before any change.
            check({**headers, 'uidvalidity': uidvalidity})
        root = conversation_root(references=headers["references"], in_reply_to=headers["in_reply_to"],
                                 message_id=headers["message_id"])
        if root:
            return root
        full = parse_message(peek("BODY.PEEK[]"), folder=folder, uid=uid)
        return conversation_root(references=full["references"], in_reply_to=full["in_reply_to"],
                                 message_id=full["message_id"])

    def read(self, *, uid, uidvalidity, folder="INBOX", include_attachment_data=False):
        """Peek only: a read-only session and BODY.PEEK leave every flag unchanged."""
        uid, uidvalidity = normalize_imap_identity(uid, uidvalidity)
        with self.imap(folder, readonly=True) as box:
            validity, _ = self.metadata(box)
            if validity != uidvalidity:
                raise ValueError(f"Folder {folder!r} reports UIDVALIDITY {validity}, but this request names {uidvalidity}; "
                                 "nothing was read. Use the uid, uidvalidity and folder of one email_search result, "
                                 "or its message_ref, and search this folder again if needed.")
            return self.fetch(box, folder, uid, validity, include_attachment_data=include_attachment_data)

    def mark_read(self, *, uid, uidvalidity, folder="INBOX", prepare_targets=None):
        """Add \\Seen to one message: the explicit write that read() never performs."""
        return self.mailbox(action="flags", folder=folder, uid=uid, uidvalidity=uidvalidity,
                            flags=["\\Seen"], prepare_targets=prepare_targets)

    @staticmethod
    def _canonical_folder(name):
        # INBOX is the only IMAP name with protocol-defined case insensitivity.
        return "INBOX" if name.isascii() and name.upper() == "INBOX" else name

    @staticmethod
    def _list_entries(rows, operation, *, strict=True):
        """Parse imaplib LIST data: ``(match, raw name, line)`` per mailbox.

        A literal name arrives as ``(header ending in {n}, name bytes)`` followed by a separate trailer item:
        ``b""``, or extended LIST data starting with a space or ``)``. ``line`` is the entry rewritten with a
        quoted name, the same form an ordinary quoted response line has.
        """
        literal_tail = False
        for row in rows or ():
            if row is None or (literal_tail and row == b""):  # imaplib: no matches, or a literal's empty trailer.
                literal_tail = False
                continue
            header = row[0] if isinstance(row, tuple) else row
            if not isinstance(header, bytes):
                raise RuntimeError(f"IMAP LIST returned malformed {operation} data")
            if literal_tail and header.startswith((b" ", b")")):  # Extended LIST data after a literal.
                literal_tail = isinstance(row, tuple)
                continue
            literal_tail = isinstance(row, tuple)
            match = _LIST_HEADER.match(header)
            if not match and not strict:
                yield None, b"", header  # Listing shows an unparsed line as before rather than failing.
                continue
            if not match:
                raise RuntimeError(f"IMAP LIST returned malformed {operation} metadata")
            token = header[match.end():]
            if token.startswith(b'"') and (value := re.match(rb'^"((?:\\[\\"]|[^"\\])*)"(?: |$)', token)):
                raw = re.sub(rb'\\([\\"])', rb'\1', value[1])
            elif literal_tail and isinstance(row[1], bytes) and token == b"{%d}" % len(row[1]):
                raw = row[1]
            elif token and not token.startswith((b'"', b"{")):
                raw = token.partition(b" ")[0]
            else:
                raw = b""
            if not raw:
                raise RuntimeError(f"IMAP LIST returned a missing or malformed {operation} name")
            if literal_tail:
                quoted = raw.replace(b"\\", b"\\\\").replace(b'"', b'\\"')
                line = header[:match.end()] + b'"' + quoted + b'"'
            else:
                line = header
            yield match, raw, line

    def _listed_parent(self, box, parent, delimiter):
        wildcard = "*" in parent or "%" in parent
        matches = {}
        for match, raw, _line in self._list_entries(self._ok(box.list('""', self.folder_name(parent)), "parent lookup"), "parent"):
            actual = self.decode_folder(raw.decode("ascii"))
            # LIST "" <literal without wildcards> names the mailbox as SELECT would.
            # Compare decoded names: * and % stay literal, and a case variant
            # must have been returned by the server. Never fold modified UTF-7 bytes.
            if wildcard and actual.casefold() != parent.casefold():
                continue
            if match[2] != delimiter:
                raise RuntimeError("IMAP LIST returned inconsistent hierarchy delimiters")
            exists = b"\\nonexistent" not in match[1].lower().split()  # \Noselect alone can be a real node.
            if actual in matches and matches[actual] != exists:
                raise RuntimeError("IMAP LIST returned conflicting parent metadata")
            matches[actual] = exists
        if wildcard and parent in matches:
            return parent, matches[parent]
        if len(matches) > 1:
            raise RuntimeError("IMAP LIST returned ambiguous parent names; use the exact listed spelling")
        return next(iter(matches.items()), (None, False))

    def _create_names(self, box, destination):
        # LIST <reference> "" asks for this namespace's delimiter, even when
        # the new mailbox does not exist (RFC 3501 section 6.3.8).
        rows = self._ok(box.list(self.folder_name(destination), '""'), "hierarchy lookup")
        for row in rows:
            header = row[0] if isinstance(row, tuple) else row
            match = _LIST_HEADER.match(header or b"")
            if match:
                if match[2] is None:
                    return []
                delimiter = match[2][-1:].decode("ascii")
                # CREATE may end in the delimiter when requesting a mailbox
                # that can have children. The created name excludes that suffix.
                name = destination.removesuffix(delimiter)
                names = [name] if name else []
                addressed = name
                aliases = set()
                parent = name.rpartition(delimiter)[0]
                # CREATE can materialize missing parents. Stop at the first
                # existing parent: nothing above it is being changed.
                while parent:
                    addressed = addressed.rpartition(delimiter)[0]
                    if addressed:
                        aliases.add(addressed)
                    names.append(parent)
                    actual, exists = self._listed_parent(box, parent, match[2])
                    if actual and actual != parent:
                        # Host checks the originally addressed names AND the
                        # provider's spellings. CREATE keeps its original argument.
                        aliases.update(names)
                        names = [actual + n[len(parent):] for n in names]
                        parent = actual
                    if exists:
                        break
                    parent = parent.rpartition(delimiter)[0]
                return [self._canonical_folder(n) for n in (*names, *aliases)]
        raise RuntimeError("IMAP LIST omitted the hierarchy delimiter for the new folder")

    def mailbox(self, *, action="list", folder="INBOX", uid=None, uidvalidity=None,
                destination="", flags=None, remove_flags=False, prepare_targets=None):
        addressed = action in {"copy", "move", "create"}
        if addressed and not destination:
            raise ValueError("A destination folder is required")
        destination = self._canonical_folder(destination) if addressed else ""
        if action not in {"list", "create"}:
            uid, uidvalidity = normalize_imap_identity(uid, uidvalidity)
            folder = self._canonical_folder(folder)

        def prepare(names, root=None):
            targets = {"destination": destination} if addressed else {}
            additional = sorted(set(names) - {destination})
            if additional:
                targets["folder_names"] = additional
            if root is not None:
                # The selected message's conversation, as a target and as the Host's separate thread argument.
                targets["message_conversation_id"] = targets["message_thread_id"] = root
            return prepare_targets(targets)

        with self.imap(None if action in {"list", "create"} else folder,
                       readonly=action not in {"move", "flags"}) as box:
            if action == "list":
                rows = self._list_entries(self._ok(box.list(), "list"), "folder", strict=False)
                return {"folders": [self.decode_folder(line.decode("utf-8", errors="replace")) for _m, _r, line in rows]}
            if action == "create":
                if prepare_targets and (needed := prepare(self._create_names(box, destination))):
                    return needed
                self._ok(box.create(self.folder_name(destination)), "create")
                return {"ok": True}
            # imaplib.response() consumes the selection replies; reuse this validity through dispatch.
            validity, _ = self.metadata(box)
            if validity != uidvalidity:
                raise ValueError(_CURRENT_IDENTITY)
            if prepare_targets and action in {"copy", "move", "flags"}:
                if needed := prepare([] if action == "copy" else [folder], self.identity_root(box, folder, uid, validity)):
                    return needed
            if action in {"copy", "move"}:
                if action == "move" and not any(
                    (cap.decode("ascii", errors="ignore") if isinstance(cap, bytes) else str(cap)).upper() == "MOVE"
                    for cap in box.capabilities
                ):
                    raise RuntimeError("Server does not support atomic UID MOVE; use copy and flags explicitly")
                self._ok(box.uid(action.upper(), str(uid), self.folder_name(destination)), action)
            elif action == "flags":
                flags = flags or []
                if not flags or any(not re.fullmatch(r"\\?[A-Za-z0-9_-]+", f) for f in flags):
                    raise ValueError("flags must contain IMAP flag atoms")
                self._ok(box.uid("STORE", str(uid), "-FLAGS.SILENT" if remove_flags else "+FLAGS.SILENT", "(" + " ".join(flags) + ")"), "store")
            else:
                raise ValueError("Supported actions: list, create, copy, move, flags")
            return {"ok": True, "uid": uid, "uidvalidity": validity}

    def draft(self, *, to, subject, body="", folder="Drafts", reply_to_message_id="", references=None,
              cc=(), bcc=(), html_body="", body_type="plain", attachments=(), sender=""):
        recipients, cc, bcc = mailbox_addresses(to), mailbox_addresses(cc), mailbox_addresses(bcc)
        message = build_message(sender=sender or self._get("EMAIL_USER"), recipients=recipients,
                                subject=subject, body=body, in_reply_to=reply_to_message_id,
                                references=references or [], cc=list(cc or ()), bcc=list(bcc or ()),
                                html_body=html_body, body_type=body_type, attachments=attachments,
                                include_bcc_header=True)
        with self.imap() as box:
            data = self._ok(box.append(self.folder_name(folder), "(\\Draft)",
                                      imaplib.Time2Internaldate(time.time()), message.as_bytes(policy=SMTP)), "append draft")
        return {"ok": True, "message_id": str(message["Message-ID"]), "folder": folder,
                "receipt": [x.decode(errors="replace") for x in data if x]}

    @contextmanager
    def smtp(self):
        host = self._get("EMAIL_SMTP_HOST")
        if not host:
            raise RuntimeError("EMAIL_SMTP_HOST is required")
        port = int(self._get("EMAIL_SMTP_PORT", 587))
        security = self._get("EMAIL_SMTP_SECURITY", "ssl" if port == 465 else "starttls")
        if security not in {"ssl", "starttls"}:
            raise ValueError("EMAIL_SMTP_SECURITY must be ssl or starttls")
        with _stage("tls"):
            context = self._tls_context()
        with _stage("connect"):
            client = smtplib.SMTP_SSL(host, port, context=context, timeout=30) if security == "ssl" else smtplib.SMTP(host, port, timeout=30)
        try:
            with _stage("connect"):
                client.ehlo()
            with _stage("tls"):
                if security == "starttls":
                    client.starttls(context=context)
                    client.ehlo()
                self._verify_tls(client)
            with _stage("auth"):
                self._auth(client, smtp=True)
            yield client
        finally:
            # A failed QUIT after accepted DATA must not turn success into retry.
            client.close()

    def message(self, item):
        # To as queued; only an item that keeps no To, Cc or Bcc apart names every recipient in To. A mail with only Cc or
        # Bcc recipients has none in To.
        groups = [list(getattr(item, name, ()) or ()) for name in ("to", "cc", "bcc")]
        recipients = groups[0] if any(groups) else list(item.recipients)
        return build_message(sender=item.reporting.get("sender") or self._get("EMAIL_DEFAULT_SENDER", self._get("EMAIL_USER")), recipients=recipients,
                             subject=item.subject, body=item.body, in_reply_to=item.in_reply_to,
                             references=item.references, message_id=item.message_id,
                             cc=list(getattr(item, "cc", ()) or ()), bcc=list(getattr(item, "bcc", ()) or ()),
                             html_body=getattr(item, "html_body", ""), body_type=getattr(item, "body_type", "plain"),
                             attachments=list(getattr(item, "attachments", ()) or ()))

    @contextmanager
    def delivery(self):
        with self.smtp() as session:
            yield session

    def transmit(self, session, message, recipients, *, has_bcc=False, reporting=None):
        refused = session.send_message(message, to_addrs=recipients) if has_bcc else session.send_message(message)
        return refused, {}

    def test_connection(self):
        for protocol, connect in (("imap", self.imap), ("smtp", self.smtp)):
            try:
                with connect():
                    pass
            except (OSError, imaplib.IMAP4.error, smtplib.SMTPException, ValueError, RuntimeError, httpx.HTTPError) as exc:
                raise MailConnectionError(protocol, exc) from None
        return {"ok": True, "imap": "authenticated", "smtp": "authenticated"}
