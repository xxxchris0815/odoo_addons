# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""ZEN.COM Account API client for transfer DRAFTS (Odoo-independent).

Only draft endpoints are exposed for writing: this client deliberately has no
method that calls POST /payments/v1.0 (which would send money immediately).
Authentication (Bearer API key + mTLS client certificate) is reused from
account_statement_import_online_zen.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from typing import Any, Callable
from urllib.parse import urlencode, urljoin

ZEN_DEFAULT_API_BASE = "https://api-services.zen.com"
ZEN_TEST_API_BASE = "https://api-services.zen-test.com"

ACCOUNTS_PATH = "accounts/v1.0"
PRECALC_PATH = "payments/v1.0/precalculation"
DRAFTS_PATH = "payments/v1.0/drafts"
PAYMENT_PATH = "payments/v1.0"

EXTERNAL_ID_RE = re.compile(r"^[a-zA-Z0-9?&:\-/=.,#]{1,128}$")
TITLE_ALLOWED_RE = re.compile(r"[^\w\s/\-?:().,'\"+\"]", re.UNICODE)
IBAN_RE = re.compile(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$")
BIC_RE = re.compile(r"^[A-Z]{4}[A-Z]{2}[A-Z0-9]{2}([A-Z0-9]{3})?$")

SEPA_COUNTRIES = {
    "AD", "AT", "BE", "BG", "CH", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR",
    "GB", "GI", "GR", "HR", "HU", "IE", "IS", "IT", "LI", "LT", "LU", "LV", "MC",
    "MT", "NL", "NO", "PL", "PT", "RO", "SE", "SI", "SK", "SM", "VA",
}
PURPOSE_CODE_COUNTRIES = {"AE", "BH", "CN"}


class ZenPaymentError(RuntimeError):
    """ZEN API returned an error or an unexpected payload."""

    def __init__(self, message: str, status_code: int | None = None, code: str | None = None):
        self.status_code = status_code
        self.code = code
        super().__init__(message)


class ZenPaymentConfigError(ZenPaymentError):
    """Provider credentials / certificate missing."""


def _normalize_api_key(api_key: str) -> str:
    key = (api_key or "").strip()
    if key.lower().startswith("bearer "):
        return key[7:].strip()
    return key


def normalize_account(value: str | None) -> str:
    return re.sub(r"\s+", "", value or "").upper()


def looks_like_iban(value: str | None) -> bool:
    return bool(IBAN_RE.match(normalize_account(value)))


def iban_is_valid(value: str | None) -> bool:
    iban = normalize_account(value)
    if not IBAN_RE.match(iban):
        return False
    rearranged = iban[4:] + iban[:4]
    digits = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(digits) % 97 == 1


def iban_country(value: str | None) -> str:
    acc = normalize_account(value)
    return acc[:2] if looks_like_iban(acc) else ""


def bic_is_valid(value: str | None) -> bool:
    return bool(BIC_RE.match((value or "").replace(" ", "").upper()))


def sanitize_title(value: str | None, fallback: str = "Rechnung") -> str:
    """Keep only characters ZEN allows in title (max 140)."""
    text = unicodedata.normalize("NFC", (value or "").strip())
    text = TITLE_ALLOWED_RE.sub(" ", text).replace("_", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return (text or fallback)[:140]


def split_person_name(name: str | None) -> tuple[str, str]:
    parts = (name or "").strip().split()
    if len(parts) >= 2:
        return " ".join(parts[:-1])[:70], parts[-1][:70]
    if len(parts) == 1:
        return parts[0][:70], ""
    return "", ""


def _error_code(payload: Any) -> tuple[str | None, str]:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            return err.get("code"), str(err.get("message") or "")
        if payload.get("code"):
            return str(payload.get("code")), str(payload.get("message") or "")
    if isinstance(payload, str):
        text = payload.strip()
        if "<html" in text.lower() or "cloudflare" in text.lower():
            return "HTTP_BLOCKED", "Antwort ist eine HTML-Fehlerseite (z. B. Cloudflare) statt JSON"
        return None, text[:300]
    return None, ""


def unwrap_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        rows: list[dict[str, Any]] = []
        for item in payload:
            if isinstance(item, dict) and isinstance(item.get("data"), list):
                rows.extend(r for r in item["data"] if isinstance(r, dict))
            elif isinstance(item, dict):
                rows.append(item)
        return rows
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
    return []


def unwrap_object(payload: Any) -> dict[str, Any]:
    """Payment details may be one object (docs) or a one-item list (live)."""
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                if isinstance(item.get("data"), dict):
                    return item["data"]
                if isinstance(item.get("data"), list) and item["data"]:
                    return item["data"][0]
                return item
        return {}
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            return data
        return payload
    return {}


def fee_total(option: dict[str, Any]) -> float:
    total = 0.0
    for fee in option.get("fees") or []:
        try:
            total += abs(float((fee.get("amount") or {}).get("value") or 0))
        except (TypeError, ValueError):
            continue
    return round(total, 2)


def choose_default_option(options: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Cheapest option within limits; SEPA wins ties."""
    usable = [
        o for o in options
        if not ((o.get("singleTransactionLimit") or {}).get("limitExceeded"))
    ] or list(options)
    if not usable:
        return None
    return sorted(
        usable,
        key=lambda o: (fee_total(o), 0 if (o.get("channel") or "").upper() == "SEPA" else 1),
    )[0]


def requests_mtls(method, url, headers, tls=None, json_body=None, timeout=30):
    """HTTP request with the ZEN mTLS client certificate."""
    import requests
    from requests.adapters import HTTPAdapter

    try:
        from odoo.addons.account_statement_import_online_zen.lib.zen_transactions import (
            build_ssl_context,
        )
    except ImportError as err:  # pragma: no cover
        raise ZenPaymentConfigError("ZEN-Basismodul nicht gefunden") from err

    if tls is None:
        raise ZenPaymentConfigError(
            "ZEN.COM API benoetigt mTLS: Client-Zertifikat und Schluessel am Provider hinterlegen."
        )
    context, temps = build_ssl_context(tls)

    class _MTLSAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
            kwargs["ssl_context"] = context
            return super().init_poolmanager(connections, maxsize, block, **kwargs)

        def proxy_manager_for(self, proxy, **kwargs):
            kwargs["ssl_context"] = context
            return super().proxy_manager_for(proxy, **kwargs)

    session = requests.Session()
    session.mount("https://", _MTLSAdapter())
    try:
        response = session.request(method, url, headers=headers, json=json_body, timeout=timeout)
        if response.status_code == 204 or not response.content:
            payload: Any = {}
        else:
            try:
                payload = response.json()
            except ValueError:
                payload = response.text
        return response.status_code, payload
    finally:
        session.close()
        for path in temps:
            try:
                os.unlink(path)
            except OSError:
                pass


class ZenPaymentsClient:
    """Draft-only ZEN Account API client.

    http_request(method, url, headers, tls, json_body) -> (status, payload)
    is injectable so tests never touch the network.
    """

    def __init__(self, api_key, *, api_base=None, tls=None, http_request=None):
        if not api_key:
            raise ZenPaymentConfigError("ZEN.COM API key fehlt")
        self.api_key = _normalize_api_key(api_key)
        self.api_base = (api_base or ZEN_DEFAULT_API_BASE).rstrip("/") + "/"
        self.tls = tls
        self._http = http_request or requests_mtls

    def _headers(self):
        return {"Authorization": "Bearer " + self.api_key, "Accept": "application/json"}

    def _url(self, path, params=None):
        url = urljoin(self.api_base, path.lstrip("/"))
        if params:
            filtered = {k: v for k, v in params.items() if v not in (None, "")}
            if filtered:
                url = url + "?" + urlencode(filtered)
        return url

    def _call(self, method, path, params=None, body=None, ok=(200, 201, 204)):
        url = self._url(path, params)
        headers = self._headers()
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            status, payload = self._http(method, url, headers, self.tls, body)
        except ZenPaymentError:
            raise
        except Exception as err:  # network / TLS errors
            raise ZenPaymentError(
                "ZEN.COM nicht erreichbar: %s: %s" % (type(err).__name__, err)
            ) from err
        if status not in ok:
            code, message = _error_code(payload)
            raise ZenPaymentError(
                "ZEN.COM API Fehler %s%s%s" % (
                    status,
                    " " + code if code else "",
                    ": " + message if message else "",
                ),
                status_code=status,
                code=code,
            )
        return status, payload

    def list_accounts(self):
        _s, payload = self._call("GET", ACCOUNTS_PATH)
        return unwrap_list(payload)

    def precalculate(self, *, amount, currency, account_number, receiver_type, bic=None):
        _s, payload = self._call(
            "GET",
            PRECALC_PATH,
            {
                "amount": "%.2f" % amount,
                "currency": currency,
                "accountNumber": normalize_account(account_number),
                "receiverType": receiver_type,
                "bic": (bic or "").replace(" ", "").upper() or None,
            },
        )
        return unwrap_object(payload)

    def get_draft(self, draft_id):
        """Return the draft, or None if it is no longer a draft."""
        try:
            _s, payload = self._call("GET", "%s/%s/drafts" % (PAYMENT_PATH, draft_id))
        except ZenPaymentError as err:
            if err.status_code in (400, 404) and err.code in (
                "PAYMENT_DRAFT_NOT_FOUND", "PAYMENT_NOT_FOUND", None,
            ):
                return None
            raise
        return unwrap_object(payload)

    def list_drafts(self, **filters):
        _s, payload = self._call("GET", DRAFTS_PATH, filters or None)
        return unwrap_list(payload)

    def get_payment(self, payment_id):
        """Return the transfer, or None if no transfer with this id exists."""
        try:
            _s, payload = self._call("GET", "%s/%s" % (PAYMENT_PATH, payment_id))
        except ZenPaymentError as err:
            if err.status_code in (400, 404) and err.code in ("PAYMENT_NOT_FOUND", None):
                return None
            raise
        return unwrap_object(payload)

    def list_history(self, account_id, date_from, date_to):
        rows = []
        last = None
        for _ in range(50):
            _s, payload = self._call(
                "GET",
                PAYMENT_PATH,
                {
                    "accountId": account_id,
                    "bookedAtFrom": date_from,
                    "bookedAtTo": date_to,
                    "limit": 100,
                    "lastEntryId": last,
                },
            )
            page = payload
            if isinstance(payload, list):
                page = next((p for p in payload if isinstance(p, dict) and "data" in p), None)
                if page is None:
                    rows.extend(r for r in payload if isinstance(r, dict))
                    break
            data = (page or {}).get("data") or []
            rows.extend(r for r in data if isinstance(r, dict))
            meta = (page or {}).get("meta") or {}
            if not meta.get("hasNext") or not meta.get("lastEntryId"):
                break
            last = meta.get("lastEntryId")
        return rows

    def create_draft(self, body):
        ext = body.get("externalId") or ""
        if not EXTERNAL_ID_RE.match(ext):
            raise ZenPaymentError("Ungueltige externalId: %r" % ext)
        _s, payload = self._call("POST", DRAFTS_PATH, body=body, ok=(200, 201))
        data = unwrap_object(payload)
        if not data.get("paymentId"):
            raise ZenPaymentError("ZEN-Antwort ohne paymentId: " + json.dumps(data)[:200])
        return data

    def delete_draft(self, draft_id):
        self._call("DELETE", "%s/%s/drafts" % (PAYMENT_PATH, draft_id), ok=(200, 204))
        return True
