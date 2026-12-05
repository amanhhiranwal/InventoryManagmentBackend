"""E-way bills for tax invoices at or above Rs 50,000.

Two ways to get one, chosen on the server by EWB_PROVIDER:

  MANUAL (default)  Accounts generate it on ewaybillgst.gov.in and type the
                    number, date and validity in here.
  NIC               Generated from here through the official NIC e-way bill
                    API (free; register an API user on the portal under
                    Registration > For GSP / API). Credentials live only in
                    the server's environment, never in the database:
                      EWB_BASE_URL       e.g. https://einv-apisandbox.nic.in (sandbox)
                      EWB_AUTH_PATH      default /ewaybillapi/v1.03/auth
                      EWB_GEN_PATH       default /ewaybillapi/v1.03/ewayapi
                      EWB_CLIENT_ID, EWB_CLIENT_SECRET
                      EWB_GSTIN, EWB_USERNAME, EWB_PASSWORD
                      EWB_PUBLIC_KEY     NIC's public key, PEM text

NIC's scheme: the password and a random app key are encrypted with NIC's
public key (RSA) to log in; the session key that comes back is decrypted
with the app key (AES-256-ECB), and the e-way bill request and answer are
encrypted with that session key.
"""

import base64
import json
import os
import re
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.tax_invoice import TaxInvoice

#: 1 Road, 2 Rail, 3 Air, 4 Ship - the codes NIC uses.
TRANSPORT_MODES = {"1": "Road", "2": "Rail", "3": "Air", "4": "Ship"}
GSTIN = re.compile(r"^[0-9]{2}[0-9A-Z]{13}$")
VEHICLE = re.compile(r"^[A-Z0-9]{4,15}$")


def provider() -> str:
    return (os.environ.get("EWB_PROVIDER") or "MANUAL").strip().upper()


def settings() -> dict:
    """What the screen needs to know: whether it can generate from here."""

    live = provider() == "NIC" and all(
        os.environ.get(k) for k in ("EWB_BASE_URL", "EWB_CLIENT_ID", "EWB_CLIENT_SECRET", "EWB_GSTIN",
                                    "EWB_USERNAME", "EWB_PASSWORD", "EWB_PUBLIC_KEY")
    )
    return {"provider": provider(), "can_generate": live, "transport_modes": TRANSPORT_MODES}


# ----------------------------------------------------------------------
# The request: NIC's GENEWAYBILL payload, from the invoice
# ----------------------------------------------------------------------
def _pin(*texts) -> int | None:
    for text in texts:
        found = re.search(r"\b([1-9][0-9]{5})\b", str(text or ""))
        if found:
            return int(found.group(1))
    return None


def _code(gstin: str | None, fallback) -> int | None:
    if gstin and GSTIN.match(gstin):
        return int(gstin[:2])
    try:
        return int(str(fallback)) if fallback not in (None, "") else None
    except ValueError:
        return None


def transport_from(payload: dict) -> dict:
    """The transport details Accounts enter, checked as NIC checks them."""

    mode = str(payload.get("transport_mode") or "1")
    if mode not in TRANSPORT_MODES:
        raise HTTPException(status_code=400, detail="Choose how the goods travel: road, rail, air or ship.")
    try:
        distance = int(payload.get("distance_km") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="The distance must be a whole number of kilometres.")
    if not 0 <= distance <= 4000:
        raise HTTPException(status_code=400, detail="The distance must be between 0 and 4000 km (0 lets the portal work it out).")
    vehicle = re.sub(r"\s+", "", str(payload.get("vehicle_number") or "")).upper()
    transporter_id = str(payload.get("transporter_id") or "").strip().upper()
    doc_no = str(payload.get("transport_doc_no") or "").strip()
    doc_date = str(payload.get("transport_doc_date") or "").strip()
    if transporter_id and not GSTIN.match(transporter_id):
        raise HTTPException(status_code=400, detail="The transporter ID is a 15-character GSTIN or TRANSIN.")
    if mode == "1" and not vehicle and not transporter_id:
        raise HTTPException(status_code=400, detail="By road, enter the vehicle number or the transporter ID.")
    if vehicle and not VEHICLE.match(vehicle):
        raise HTTPException(status_code=400, detail="The vehicle number is letters and digits only, like UP14JT1003.")
    if mode != "1" and not (doc_no and doc_date):
        raise HTTPException(status_code=400, detail="By rail, air or ship, enter the transport document number and date.")
    if doc_date:
        try:
            datetime.strptime(doc_date[:10], "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="The transport document date is not a date.")
    return {
        "transport_mode": mode, "distance_km": distance, "vehicle_number": vehicle,
        "transporter_id": transporter_id, "transporter_name": str(payload.get("transporter_name") or "").strip()[:100],
        "transport_doc_no": doc_no[:15], "transport_doc_date": doc_date[:10],
    }


def build_payload(invoice: TaxInvoice, transport: dict, profile: dict) -> dict:
    """NIC's GENEWAYBILL request for this invoice. Refused (400) with what
    is missing when the invoice cannot make a valid one."""

    data = invoice.data or {}
    summary = data.get("tax_summary") or {}
    seller_gstin = profile.get("gstin") or ""
    if not GSTIN.match(seller_gstin):
        raise HTTPException(status_code=400, detail="Set the company's GSTIN in Masters > Company Profile first.")
    from_pin = _pin(*(profile.get("address_lines") or []))
    if from_pin is None:
        raise HTTPException(status_code=400, detail="The company address in Company Profile needs a 6-digit pincode.")

    ship = invoice.ship_to or {}
    bill = invoice.bill_to or {}
    buyer_gstin = str((data.get("customer_information") or {}).get("gst") or "").strip().upper()
    to_pin = _pin(ship.get("pin"), ship.get("zipCode"), ship.get("street"))
    if to_pin is None:
        raise HTTPException(status_code=400, detail="The ship-to address needs a 6-digit pincode for the e-way bill.")
    to_state = _code(buyer_gstin, data.get("buyer_state_code"))
    ship_state = _code(None, data.get("buyer_state_code")) or to_state
    if to_state is None:
        raise HTTPException(status_code=400, detail="The buyer's state is not known: set the place of supply on the order.")

    taxable_total = float(summary.get("taxable_total") or 0)
    items = data.get("items") or []
    gross = sum(float(i.get("qty") or 0) * float(i.get("rate") or i.get("price") or 0)
                * (1 - float(i.get("discount") or 0) / 100) for i in items) or 1.0
    interstate = bool(summary.get("interstate"))
    item_list = []
    for item in items:
        qty = float(item.get("qty") or item.get("quantity_case") or 0)
        line = qty * float(item.get("rate") or item.get("price") or 0) * (1 - float(item.get("discount") or 0) / 100)
        rate = float(item.get("tax_rate") or 18)
        item_list.append({
            "productName": str(item.get("product") or item.get("description") or "Goods")[:100],
            "productDesc": str(item.get("model") or item.get("sku") or "")[:100],
            "hsnCode": int(re.sub(r"\D", "", str(item.get("hsn") or "0")) or 0),
            "quantity": qty,
            "qtyUnit": "NOS",
            # Scaled so the lines add up to the invoice's taxable value.
            "taxableAmount": round(line * taxable_total / gross, 2),
            "igstRate": rate if interstate else 0,
            "cgstRate": 0 if interstate else rate / 2,
            "sgstRate": 0 if interstate else rate / 2,
            "cessRate": 0,
        })
    if not item_list or any(i["hsnCode"] == 0 for i in item_list):
        raise HTTPException(status_code=400, detail="Every line needs its HSN code for the e-way bill.")

    taxes = float(summary.get("igst_total") or 0) + float(summary.get("cgst_total") or 0) + float(summary.get("sgst_total") or 0)
    other = round(float(invoice.grand_total or 0) - taxable_total - taxes, 2)
    party = data.get("company_name") or data.get("customer_name") or ""
    bill_ship_differ = bool(ship) and bill and (ship.get("street"), ship.get("city")) != (bill.get("street"), bill.get("city"))
    return {
        "supplyType": "O", "subSupplyType": "1", "docType": "INV",
        "docNo": invoice.invoice_number,
        "docDate": invoice.invoice_date.strftime("%d/%m/%Y"),
        "fromGstin": seller_gstin, "fromTrdName": (profile.get("legal_name") or "")[:100],
        "fromAddr1": ((profile.get("address_lines") or [""])[0])[:120],
        "fromAddr2": (" ".join((profile.get("address_lines") or [])[1:]))[:120],
        "fromPlace": "", "fromPincode": from_pin,
        "fromStateCode": int(seller_gstin[:2]), "actFromStateCode": int(seller_gstin[:2]),
        "toGstin": buyer_gstin if GSTIN.match(buyer_gstin) else "URP",
        "toTrdName": party[:100],
        "toAddr1": str(ship.get("street") or "")[:120], "toAddr2": "",
        "toPlace": str(ship.get("city") or "")[:50], "toPincode": to_pin,
        "toStateCode": to_state, "actToStateCode": ship_state,
        "transactionType": 2 if bill_ship_differ else 1,
        "totalValue": round(taxable_total, 2),
        "cgstValue": round(float(summary.get("cgst_total") or 0), 2),
        "sgstValue": round(float(summary.get("sgst_total") or 0), 2),
        "igstValue": round(float(summary.get("igst_total") or 0), 2),
        "cessValue": 0, "cessNonAdvolValue": 0, "otherValue": other,
        "totInvValue": round(float(invoice.grand_total or 0), 2),
        "transMode": transport["transport_mode"], "transDistance": str(transport["distance_km"]),
        "transporterId": transport["transporter_id"], "transporterName": transport["transporter_name"],
        "transDocNo": transport["transport_doc_no"],
        "transDocDate": (datetime.strptime(transport["transport_doc_date"], "%Y-%m-%d").strftime("%d/%m/%Y")
                         if transport["transport_doc_date"] else ""),
        "vehicleNo": transport["vehicle_number"], "vehicleType": "R" if transport["vehicle_number"] else "",
        "itemList": item_list,
    }


# ----------------------------------------------------------------------
# NIC's encryption
# ----------------------------------------------------------------------
def rsa_encrypt(public_key_pem: str, data: bytes) -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    key = serialization.load_pem_public_key(public_key_pem.encode())
    return base64.b64encode(key.encrypt(data, padding.PKCS1v15())).decode()


def _aes(key: bytes, data: bytes, *, encrypt: bool) -> bytes:
    from cryptography.hazmat.primitives import padding as pad
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    cipher = Cipher(algorithms.AES(key), modes.ECB())
    if encrypt:
        padder = pad.PKCS7(128).padder()
        enc = cipher.encryptor()
        return enc.update(padder.update(data) + padder.finalize()) + enc.finalize()
    dec = cipher.decryptor()
    unpadder = pad.PKCS7(128).unpadder()
    return unpadder.update(dec.update(data) + dec.finalize()) + unpadder.finalize()


def aes_encrypt(key: bytes, data: bytes) -> str:
    return base64.b64encode(_aes(key, data, encrypt=True)).decode()


def aes_decrypt(key: bytes, data_b64: str) -> bytes:
    return _aes(key, base64.b64decode(data_b64), encrypt=False)


def _error(body: dict) -> str:
    raw = body.get("error") or body.get("message") or ""
    try:
        decoded = json.loads(base64.b64decode(raw).decode())
        return f"The e-way bill portal refused it (error {decoded.get('errorCodes') or decoded})."
    except Exception:  # noqa: BLE001 - not base64: show it as it came
        return f"The e-way bill portal refused it: {str(raw)[:300] or 'no reason given'}."


def nic_generate(payload: dict, *, post=None) -> dict:
    """Log in to NIC and generate the e-way bill. ``post`` is injectable for
    tests; it is requests.post otherwise. Returns NIC's answer:
    {ewayBillNo, ewayBillDate, validUpto, alert}."""

    import requests

    post = post or requests.post
    env = os.environ
    base = env["EWB_BASE_URL"].rstrip("/")
    headers = {"client-id": env["EWB_CLIENT_ID"], "client-secret": env["EWB_CLIENT_SECRET"],
               "gstin": env["EWB_GSTIN"], "Content-Type": "application/json"}
    app_key = os.urandom(32)
    try:
        auth = post(base + env.get("EWB_AUTH_PATH", "/ewaybillapi/v1.03/auth"), headers=headers, timeout=30, json={
            "action": "ACCESSTOKEN", "username": env["EWB_USERNAME"],
            "password": rsa_encrypt(env["EWB_PUBLIC_KEY"], env["EWB_PASSWORD"].encode()),
            "app_key": rsa_encrypt(env["EWB_PUBLIC_KEY"], app_key),
        }).json()
    except Exception as failure:  # noqa: BLE001 - the portal or the network
        raise HTTPException(status_code=502, detail=f"Could not reach the e-way bill portal: {type(failure).__name__}.")
    if str(auth.get("status")) != "1":
        raise HTTPException(status_code=502, detail=_error(auth))
    sek = aes_decrypt(app_key, auth["sek"])
    try:
        answer = post(base + env.get("EWB_GEN_PATH", "/ewaybillapi/v1.03/ewayapi"), timeout=60,
                      headers={**headers, "authtoken": auth["authtoken"]},
                      json={"action": "GENEWAYBILL", "data": aes_encrypt(sek, json.dumps(payload).encode())}).json()
    except Exception as failure:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Could not reach the e-way bill portal: {type(failure).__name__}.")
    if str(answer.get("status")) != "1":
        raise HTTPException(status_code=422, detail=_error(answer))
    return json.loads(aes_decrypt(sek, answer["data"]).decode())


# ----------------------------------------------------------------------
# On the invoice
# ----------------------------------------------------------------------
def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in ("%d/%m/%Y %I:%M:%S %p", "%d/%m/%Y %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(value).strip(), fmt)
        except ValueError:
            continue
    raise HTTPException(status_code=400, detail=f"'{value}' is not a date and time.")


def _accounts_invoice(invoice_id: int, current_user: dict, db: Session) -> TaxInvoice:
    from app.core.fulfilment import ACCOUNTS
    from app.services.fulfilment_desk_service import FulfilmentDeskService

    FulfilmentDeskService.assert_staffs(ACCOUNTS, current_user, db)
    invoice = db.query(TaxInvoice).filter(TaxInvoice.id == invoice_id).with_for_update().first()
    if invoice is None or invoice.status != "GENERATED":
        raise HTTPException(status_code=404, detail="Tax invoice not found.")
    if invoice.eway_bill_no:
        raise HTTPException(status_code=409, detail=f"{invoice.invoice_number} already has e-way bill {invoice.eway_bill_no}.")
    return invoice


def generate(invoice_id: int, payload: dict, current_user: dict, db: Session) -> TaxInvoice:
    """Generate the e-way bill through NIC; the portal's refusal is kept on
    the invoice and shown, never hidden."""

    from app.services.proforma_invoice_service import ProformaInvoiceService

    invoice = _accounts_invoice(invoice_id, current_user, db)
    if not settings()["can_generate"]:
        raise HTTPException(
            status_code=409,
            detail="The e-way bill API is not set up on the server yet. Generate it on ewaybillgst.gov.in and enter the number here.",
        )
    transport = transport_from(payload)
    request = build_payload(invoice, transport, ProformaInvoiceService.company_profile(db))
    try:
        answer = nic_generate(request)
    except HTTPException as refused:
        invoice.eway_status, invoice.eway_error, invoice.eway_details = "FAILED", str(refused.detail), transport
        db.commit()
        raise
    invoice.eway_status = "GENERATED"
    invoice.eway_bill_no = str(answer.get("ewayBillNo") or "")
    invoice.eway_bill_date = _when(answer.get("ewayBillDate"))
    invoice.eway_valid_upto = _when(answer.get("validUpto"))
    invoice.eway_details = {**transport, "alert": answer.get("alert")}
    invoice.eway_error = None
    if transport["vehicle_number"] and not invoice.vehicle_number:
        invoice.vehicle_number = transport["vehicle_number"]
    db.commit()
    db.refresh(invoice)
    return invoice


def record_manual(invoice_id: int, payload: dict, current_user: dict, db: Session) -> TaxInvoice:
    """An e-way bill generated on the portal, entered here by Accounts."""

    invoice = _accounts_invoice(invoice_id, current_user, db)
    number = re.sub(r"\s+", "", str(payload.get("eway_bill_no") or ""))
    if not re.fullmatch(r"[0-9]{12}", number):
        raise HTTPException(status_code=400, detail="An e-way bill number is 12 digits.")
    if db.query(TaxInvoice.id).filter(TaxInvoice.eway_bill_no == number, TaxInvoice.id != invoice.id).first():
        raise HTTPException(status_code=409, detail=f"E-way bill {number} is already on another invoice.")
    transport = transport_from(payload)
    generated = _when(payload.get("eway_bill_date"))
    valid = _when(payload.get("eway_valid_upto"))
    if generated is None or valid is None:
        raise HTTPException(status_code=400, detail="Enter when the e-way bill was generated and until when it is valid.")
    if valid < generated:
        raise HTTPException(status_code=400, detail="The e-way bill cannot expire before it was generated.")
    invoice.eway_status, invoice.eway_bill_no = "MANUAL", number
    invoice.eway_bill_date, invoice.eway_valid_upto = generated, valid
    invoice.eway_details, invoice.eway_error = transport, None
    if transport["vehicle_number"] and not invoice.vehicle_number:
        invoice.vehicle_number = transport["vehicle_number"]
    db.commit()
    db.refresh(invoice)
    return invoice
