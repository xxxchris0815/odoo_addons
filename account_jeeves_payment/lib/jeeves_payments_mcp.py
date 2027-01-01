# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Odoo-independent Jeeves Payments MCP client and helpers.

Connects to https://mcp-prod.jeev.es/mcp using MCP Streamable HTTP
(JSON or SSE responses) with Bearer authentication.

Strict tool allowlist: only beneficiary, funding/product account, quote,
payment, receipt, proof, and policy read tools are permitted. Approval
tools (approve_* / decline_*) and card tools are intentionally excluded.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable

JEEVES_MCP_URL = "https://mcp-prod.jeev.es/mcp"
MCP_PROTOCOL_VERSION = "2025-03-26"
USER_AGENT = "odoo-jeeves-payment/1.0"

READ_TOOLS = frozenset({
    "get_current_user",
    "list_funding_accounts",
    "list_product_accounts",
    "list_beneficiaries",
    "get_beneficiary",
    "list_beneficiary_schemas",
    "get_payment",
    "list_payments",
    "list_policies",
    "get_proof_of_payment",
})

WRITE_TOOLS = frozenset({
    "create_beneficiary",
    "create_payment_method",
    "create_quote",
    "create_payment",
    "cancel_payment",
    "file_upload",
    "upload_payment_receipt",
})

ALLOWED_TOOLS = READ_TOOLS | WRITE_TOOLS

ALPHA2_TO_ALPHA3 = {
    "AD": "AND", "AE": "ARE", "AL": "ALB", "AM": "ARM", "AR": "ARG",
    "AT": "AUT", "AU": "AUS", "AZ": "AZE", "BA": "BIH", "BE": "BEL",
    "BG": "BGR", "BH": "BHR", "BR": "BRA", "CA": "CAN", "CH": "CHE",
    "CL": "CHL", "CN": "CHN", "CO": "COL", "CR": "CRI", "CY": "CYP",
    "CZ": "CZE", "DE": "DEU", "DK": "DNK", "DO": "DOM", "EC": "ECU",
    "EE": "EST", "EG": "EGY", "ES": "ESP", "FI": "FIN", "FR": "FRA",
    "GB": "GBR", "GE": "GEO", "GI": "GIB", "GR": "GRC", "HK": "HKG",
    "HR": "HRV", "HU": "HUN", "ID": "IDN", "IE": "IRL", "IL": "ISR",
    "IN": "IND", "IS": "ISL", "IT": "ITA", "JP": "JPN", "KR": "KOR",
    "LI": "LIE", "LT": "LTU", "LU": "LUX", "LV": "LVA", "MC": "MCO",
    "MD": "MDA", "ME": "MNE", "MK": "MKD", "MT": "MLT", "MX": "MEX",
    "MY": "MYS", "NL": "NLD", "NO": "NOR", "NZ": "NZL", "PA": "PAN",
    "PE": "PER", "PH": "PHL", "PL": "POL", "PT": "PRT", "QA": "QAT",
    "RO": "ROU", "RS": "SRB", "SA": "SAU", "SE": "SWE", "SG": "SGP",
    "SI": "SVN", "SK": "SVK", "SM": "SMR", "TH": "THA", "TR": "TUR",
    "TW": "TWN", "UA": "UKR", "US": "USA", "UY": "URY", "VN": "VNM",
    "ZA": "ZAF",
}

SEPA_COUNTRIES = frozenset({
    "AD", "AT", "BE", "BG", "CH", "CY", "CZ", "DE", "DK", "EE",
    "ES", "FI", "FR", "GB", "GI", "GR", "HR", "HU", "IE", "IS",
    "IT", "LI", "LT", "LU", "LV", "MC", "MT", "NL", "NO", "PL",
    "PT", "RO", "SE", "SI", "SK", "SM", "VA",
})


class JeevesPaymentMCPError(RuntimeError):
    """Raised when the Jeeves MCP server returns an HTTP, JSON-RPC, or tool error."""


def normalize_iban(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^A-Za-z0-9]", "", str(value)).upper()


def iban_last4(value: str | None) -> str:
    digits = re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()
    return digits[-4:] if len(digits) >= 4 else ""


def iban_country(value: str | None) -> str:
    norm = normalize_iban(value)
    if len(norm) >= 2 and norm[:2].isalpha():
        return norm[:2]
    return ""


def normalize_name(value: str | None) -> str:
    if not value:
        return ""
    text = re.sub(r"[^\w\s]", " ", str(value).lower(), flags=re.UNICODE)
    return " ".join(text.split())


def beneficiary_display_name(ben: dict[str, Any]) -> str:
    name = (ben.get("name") or "").strip()
    if name:
        return name
    parts = [
        (ben.get("firstName") or "").strip(),
        (ben.get("lastName") or "").strip(),
    ]
    return " ".join(p for p in parts if p)


def format_phone_for_jeeves(phone: str | None) -> str:
    r"""Format phone to match Jeeves regex ^\+\d{1,4} [0-9()\s-]+$."""
    raw = (phone or "").strip()
    if not raw:
        return ""
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    if not raw.startswith("+"):
        return raw
    if re.match(r"^\+\d{1,4} [0-9()\s-]+$", raw):
        return raw
    digits_all = re.sub(r"\D", "", raw)
    if len(digits_all) < 5:
        return raw
    if digits_all.startswith("1"):
        cc_len = 1
    elif digits_all[:2] in {
        "20", "27", "30", "31", "32", "33", "34", "36", "39", "40", "41",
        "43", "44", "45", "46", "47", "48", "49", "51", "52", "53", "54",
        "55", "56", "57", "58", "60", "61", "62", "63", "64", "65", "66",
        "81", "82", "84", "86", "90", "91", "92", "93", "94", "95", "98",
    }:
        cc_len = 2
    else:
        cc_len = 3
    return f"+{digits_all[:cc_len]} {digits_all[cc_len:]}"


def country_alpha2_to_alpha3(code: str | None) -> str:
    if not code:
        return ""
    c = code.strip().upper()
    if len(c) == 3:
        return c
    return ALPHA2_TO_ALPHA3.get(c, "")


def find_matching_payment_method(
    beneficiary: dict[str, Any], iban: str | None
) -> dict[str, Any] | None:
    """Return the beneficiary paymentMethod whose masked/full accountNumber matches iban."""
    target_last4 = iban_last4(iban)
    if not target_last4:
        return None
    for pm in beneficiary.get("paymentMethods") or []:
        acct = pm.get("accountNumber") or ""
        if iban_last4(acct) == target_last4:
            return pm
    return None


def match_beneficiary(
    beneficiaries: list[dict[str, Any]],
    *,
    iban: str | None = None,
    name: str | None = None,
    bank_country: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    """Match an Odoo partner against Jeeves beneficiaries.

    Returns (beneficiary, matched_payment_method, match_kind) where
    match_kind is "iban", "name", or "none".
    """
    norm_iban = normalize_iban(iban)
    target_last4 = iban_last4(norm_iban)
    target_country = (bank_country or iban_country(norm_iban) or "").upper()
    target_name = normalize_name(name)

    if target_last4:
        iban_candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for ben in beneficiaries:
            pm = find_matching_payment_method(ben, norm_iban)
            if not pm:
                continue
            ben_country = (ben.get("bankCountry") or "").upper()
            if target_country and ben_country and ben_country != target_country:
                continue
            iban_candidates.append((ben, pm))
        if len(iban_candidates) == 1:
            return iban_candidates[0][0], iban_candidates[0][1], "iban"
        if len(iban_candidates) > 1:
            if target_name:
                for ben, pm in iban_candidates:
                    if normalize_name(beneficiary_display_name(ben)) == target_name:
                        return ben, pm, "iban"
            return iban_candidates[0][0], iban_candidates[0][1], "iban"

    if target_name:
        for ben in beneficiaries:
            if normalize_name(beneficiary_display_name(ben)) == target_name:
                pm = find_matching_payment_method(ben, norm_iban) if target_last4 else None
                if not pm and ben.get("paymentMethods"):
                    pm = ben["paymentMethods"][0]
                return ben, pm, "name"

    return None, None, "none"


def validate_against_schema(
    pm_schema: dict[str, Any],
    banking_info: dict[str, Any],
    contact_info: dict[str, Any],
) -> list[str]:
    """Validate bankingInformation and contactInformation against a Jeeves schema."""
    errors: list[str] = []

    def _check_section(field_defs, values, labels):
        for fdef in field_defs or []:
            fname = fdef.get("fieldName") or ""
            if not fname:
                continue
            required = bool(fdef.get("required"))
            val = values.get(fname)
            val_str = "" if val is None else str(val).strip()
            label = labels.get(fname, fdef.get("description") or fname)
            if required and not val_str:
                errors.append(f"{label} ({fname}) fehlt")
                continue
            if not val_str:
                continue
            allowed = fdef.get("allowedValues")
            if allowed and val_str not in allowed:
                errors.append(f"{label} ({fname}): Wert {val_str!r} nicht zulaessig")
                continue
            pattern = fdef.get("pattern")
            if pattern:
                try:
                    if not re.match(pattern, val_str):
                        errors.append(f"{label} ({fname}): ungueltiges Format ({val_str!r})")
                except re.error:
                    pass

    banking_labels = {
        "accountName": "Kontoinhaber",
        "iban": "IBAN",
        "bic": "BIC/SWIFT",
        "swiftCode": "BIC/SWIFT",
        "accountNumber": "Kontonummer",
        "routingNumber": "Routing-Nummer",
    }
    contact_labels = {
        "streetAddress": "Strasse (mind. 5 Zeichen)",
        "countryCode": "Land (ISO-3, z. B. DEU)",
        "state": "Bundesland/Staat",
        "city": "Stadt",
        "postcode": "Postleitzahl",
        "phoneNumber": "Telefonnummer (Format +49 ...)",
        "emailAddress": "E-Mail-Adresse",
    }
    _check_section(pm_schema.get("fields") or [], banking_info, banking_labels)
    _check_section(pm_schema.get("contactFields") or [], contact_info, contact_labels)
    return errors


def build_multipart_form_data(
    fields: dict[str, str],
    file_field_name: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "application/pdf",
) -> tuple[bytes, str]:
    """Encode a multipart/form-data body with all fields first and the file last."""
    boundary = f"----OdooJeevesBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for k, v in (fields or {}).items():
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
        )
    safe_name = filename.replace('"', "")
    parts.append(f"--{boundary}\r\n".encode("utf-8"))
    parts.append(
        (
            f'Content-Disposition: form-data; name="{file_field_name}"; '
            f'filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def default_http_request(
    url: str,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: int = 30,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(
        url, data=body, headers=headers or {}, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read()
    except urllib.error.HTTPError as err:
        resp_headers = {k.lower(): v for k, v in (err.headers or {}).items()}
        return err.code, resp_headers, err.read()
    except urllib.error.URLError as err:
        raise JeevesPaymentMCPError(f"Jeeves MCP network error: {err}") from err


def _parse_mcp_response(content_type: str, raw: bytes) -> dict[str, Any]:
    text = raw.decode("utf-8", errors="replace")
    if "text/event-stream" in (content_type or "").lower():
        last_obj = None
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    last_obj = json.loads(payload)
        if last_obj is None:
            raise JeevesPaymentMCPError("Empty SSE response from Jeeves MCP")
        return last_obj
    try:
        return json.loads(text)
    except json.JSONDecodeError as err:
        raise JeevesPaymentMCPError(
            f"Invalid JSON from Jeeves MCP: {text[:300]}"
        ) from err


class JeevesPaymentsMCPClient:
    """Streamable-HTTP client for Jeeves Payments MCP tools."""

    def __init__(
        self,
        api_key: str,
        *,
        mcp_url: str = JEEVES_MCP_URL,
        http_request: Callable[..., tuple[int, dict[str, str], bytes]] = default_http_request,
        timeout: int = 30,
    ):
        if not api_key:
            raise JeevesPaymentMCPError("Jeeves MCP API key is missing")
        self._api_key = api_key
        self._mcp_url = mcp_url or JEEVES_MCP_URL
        self._http_request = http_request
        self._timeout = timeout
        self._session_id: str | None = None
        self._req_id = 0
        self._initialized = False

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._req_id += 1
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._req_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": USER_AGENT,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        status, resp_headers, raw = self._http_request(
            self._mcp_url,
            method="POST",
            headers=headers,
            body=json.dumps(payload).encode("utf-8"),
            timeout=self._timeout,
        )
        sid = resp_headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        if status >= 400:
            snippet = raw.decode("utf-8", errors="replace")[:400]
            raise JeevesPaymentMCPError(f"Jeeves MCP HTTP {status}: {snippet}")
        parsed = _parse_mcp_response(resp_headers.get("content-type", ""), raw)
        if "error" in parsed and parsed["error"]:
            err = parsed["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise JeevesPaymentMCPError(f"Jeeves MCP error: {msg}")
        return parsed

    def ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "odoo-jeeves-payment", "version": "1.0.0"},
            },
        )
        self._initialized = True

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        if name not in ALLOWED_TOOLS:
            raise JeevesPaymentMCPError(f"Tool {name!r} is not allowed")
        self.ensure_initialized()
        resp = self._rpc(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
        )
        result = resp.get("result") or {}
        if result.get("isError"):
            content = result.get("content") or []
            msg = " ".join(
                c.get("text", "") for c in content if isinstance(c, dict)
            )
            raise JeevesPaymentMCPError(msg or f"Jeeves tool {name!r} failed")
        content = result.get("content") or []
        texts = [
            c.get("text", "")
            for c in content
            if isinstance(c, dict) and c.get("type") == "text"
        ]
        if len(texts) == 1:
            try:
                return json.loads(texts[0])
            except json.JSONDecodeError:
                return texts[0]
        return texts or result

    def get_current_user(self) -> dict[str, Any]:
        return self.call_tool("get_current_user")

    def list_funding_accounts(self) -> list[dict[str, Any]]:
        res = self.call_tool("list_funding_accounts")
        if isinstance(res, dict):
            return res.get("data") or []
        return res if isinstance(res, list) else []

    def list_product_accounts(self) -> list[dict[str, Any]]:
        res = self.call_tool("list_product_accounts")
        return res if isinstance(res, list) else []

    def list_beneficiaries(
        self, *, search: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        all_items: list[dict[str, Any]] = []
        page = 1
        while page <= 20:
            args: dict[str, Any] = {"page": page, "limit": limit}
            if search:
                args["search"] = search
            res = self.call_tool("list_beneficiaries", args)
            data = res.get("data") or [] if isinstance(res, dict) else []
            all_items.extend(data)
            total = res.get("count", len(all_items)) if isinstance(res, dict) else len(all_items)
            if not data or len(all_items) >= total:
                break
            page += 1
        return all_items

    def get_beneficiary(self, beneficiary_id: str) -> dict[str, Any]:
        return self.call_tool("get_beneficiary", {"beneficiaryId": beneficiary_id})

    def list_beneficiary_schemas(
        self,
        *,
        source_currency: str,
        product_account_type: str,
        destination_country: str,
        destination_currency: str,
        entity_type: str,
        payment_method: str | None = None,
    ) -> list[dict[str, Any]]:
        args: dict[str, Any] = {
            "sourceCurrency": source_currency,
            "productAccountType": product_account_type,
            "destinationCountry": destination_country,
            "destinationCurrency": destination_currency,
            "entityType": entity_type,
        }
        if payment_method:
            args["paymentMethod"] = payment_method
        res = self.call_tool("list_beneficiary_schemas", args)
        if isinstance(res, dict):
            return res.get("paymentMethods") or []
        return res if isinstance(res, list) else []

    def list_policies(self, reference_type: str) -> dict[str, Any]:
        return self.call_tool("list_policies", {"referenceType": reference_type})

    def get_payment(self, payment_id: str) -> dict[str, Any]:
        return self.call_tool("get_payment", {"paymentId": payment_id})

    def create_beneficiary(
        self,
        *,
        entity_type: str,
        bank_country: str,
        bank_currency: str,
        name: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "entityType": entity_type,
            "bankCountry": bank_country,
            "bankCurrency": bank_currency,
        }
        if entity_type == "business":
            args["name"] = name or ""
        else:
            args["firstName"] = first_name or ""
            args["lastName"] = last_name or ""
        return self.call_tool("create_beneficiary", args)

    def create_payment_method(
        self,
        *,
        beneficiary_id: str,
        payment_method: str,
        banking_information: dict[str, Any],
        contact_information: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "beneficiaryId": beneficiary_id,
            "paymentMethod": payment_method,
            "bankingInformation": banking_information,
        }
        if contact_information:
            args["contactInformation"] = contact_information
        return self.call_tool("create_payment_method", args)

    def create_quote(
        self,
        *,
        amount: str,
        source_currency: str,
        destination_currency: str,
        product_account_type: str = "self-funded",
    ) -> dict[str, Any]:
        return self.call_tool(
            "create_quote",
            {
                "amount": amount,
                "sourceCurrency": source_currency,
                "destinationCurrency": destination_currency,
                "productAccountType": product_account_type,
            },
        )

    def create_payment(
        self,
        *,
        product_account_id: str,
        beneficiary_id: str,
        beneficiary_payment_method_id: str,
        purpose_code: str,
        reference: str,
        amount: str | None = None,
        quote_id: str | None = None,
        on_quote_expiry: str | None = None,
        scheduled_date: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "productAccountId": product_account_id,
            "beneficiaryId": beneficiary_id,
            "beneficiaryPaymentMethodId": beneficiary_payment_method_id,
            "purposeCode": purpose_code,
            "reference": reference[:140],
        }
        if quote_id:
            args["quoteId"] = quote_id
            if on_quote_expiry:
                args["onQuoteExpiry"] = on_quote_expiry
        elif amount:
            args["amount"] = amount
        if scheduled_date:
            args["scheduledDate"] = scheduled_date
            if amount:
                args["amount"] = amount
        return self.call_tool("create_payment", args)

    def cancel_payment(self, payment_id: str) -> dict[str, Any]:
        return self.call_tool("cancel_payment", {"paymentId": payment_id})

    def upload_receipt_bytes(
        self,
        *,
        payment_id: str,
        filename: str,
        file_bytes: bytes,
        content_type: str = "application/pdf",
    ) -> dict[str, Any]:
        session = self.call_tool("file_upload", {"filename": filename})
        upload_id = session.get("uploadId")
        upload_url = session.get("uploadUrl") or session.get("url")
        fields = session.get("fields") or session.get("formFields") or {}
        if not upload_id or not upload_url:
            raise JeevesPaymentMCPError(
                f"Invalid file_upload response from Jeeves: {session}"
            )
        body, ct = build_multipart_form_data(
            fields, "file", filename, file_bytes, content_type=content_type
        )
        status, _, raw = self._http_request(
            upload_url,
            method="POST",
            headers={"Content-Type": ct, "User-Agent": USER_AGENT},
            body=body,
            timeout=60,
        )
        if status >= 400:
            snippet = raw.decode("utf-8", errors="replace")[:300]
            raise JeevesPaymentMCPError(
                f"Jeeves receipt file upload HTTP {status}: {snippet}"
            )
        return self.call_tool(
            "upload_payment_receipt",
            {"paymentId": payment_id, "uploadId": upload_id},
        )
