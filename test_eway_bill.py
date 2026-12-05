"""E-way bill: the NIC request built from a tax invoice, and the NIC
exchange (RSA login, AES session key, encrypted request and answer)
against a stand-in portal with its own key pair. No live portal needed.

    docker exec -w /app backend_app python test_eway_bill.py
"""

import base64
import json
import os
import sys
from datetime import date
from types import SimpleNamespace

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException

from app.services import eway_bill_service as ewb

passed, failed = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + ("" if condition else f"   [{detail}]"))


def refused(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except HTTPException as error:
        return error
    return None


PROFILE = {"legal_name": "SYNERGY GLOBAL PRIVATE LIMITED", "gstin": "09AAACQ7899Q1Z6",
           "address_lines": ["B-66 Sector 65, Noida, Gautambuddha Nagar", "Uttar Pradesh 201301"]}
INVOICE = SimpleNamespace(
    invoice_number="TI/74/26-27", invoice_date=date(2026, 5, 1), grand_total=237000.0,
    ship_to={"street": "SH 55, Sidhi-Shahdol Road", "city": "Sidhi", "state": "Madhya Pradesh", "pin": "486666"},
    bill_to={"street": "SH 55, Sidhi-Shahdol Road", "city": "Sidhi"},
    data={
        "company_name": "Swami Vivekanand Academy School", "buyer_state_code": "23", "customer_information": {},
        "tax_summary": {"interstate": True, "taxable_total": 200847.0, "igst_total": 36152.46,
                        "cgst_total": 0, "sgst_total": 0},
        "items": [{"product": "65\" Interactive Flat Panel", "model": "CPX6 8/128", "hsn": "85285900",
                   "qty": 3, "rate": 66949.0, "discount": 0, "tax_rate": 18}],
    },
)

print("\nTransport details")
check("by road it needs a vehicle or a transporter", refused(ewb.transport_from, {"transport_mode": "1"}) is not None)
check("a vehicle number with odd characters is refused",
      refused(ewb.transport_from, {"vehicle_number": "UP-14/JT"}) is not None)
check("rail needs the transport document", refused(ewb.transport_from, {"transport_mode": "2"}) is not None)
check("a transporter ID must be a 15-character GSTIN",
      refused(ewb.transport_from, {"vehicle_number": "UP14JT1003", "transporter_id": "SAFEX"}) is not None)
check("a distance past 4000 km is refused",
      refused(ewb.transport_from, {"vehicle_number": "UP14JT1003", "distance_km": 5000}) is not None)
transport = ewb.transport_from({"transport_mode": "1", "distance_km": 942, "vehicle_number": "up14 jt 1003",
                                "transporter_id": "88AAECS4363H1ZA", "transporter_name": "SAFEXPRESS PVT. LTD."})
check("the vehicle is tidied to the portal's form", transport["vehicle_number"] == "UP14JT1003", transport["vehicle_number"])

print("\nThe NIC request")
payload = ewb.build_payload(INVOICE, transport, PROFILE)
check("an outward supply on a tax invoice", payload["supplyType"] == "O" and payload["docType"] == "INV")
check("numbered and dated as the invoice", payload["docNo"] == "TI/74/26-27" and payload["docDate"] == "01/05/2026")
check("from the company's GSTIN, state and pincode",
      payload["fromGstin"] == "09AAACQ7899Q1Z6" and payload["fromStateCode"] == 9 and payload["fromPincode"] == 201301)
check("to an unregistered buyer as URP, in their state and pincode",
      payload["toGstin"] == "URP" and payload["toStateCode"] == 23 and payload["toPincode"] == 486666)
check("the values are the invoice's", payload["totalValue"] == 200847.0 and payload["igstValue"] == 36152.46
      and payload["totInvValue"] == 237000.0 and abs(payload["otherValue"] - 0.54) < 0.01, str(payload["otherValue"]))
check("the item carries its HSN, quantity and IGST rate",
      payload["itemList"][0]["hsnCode"] == 85285900 and payload["itemList"][0]["quantity"] == 3
      and payload["itemList"][0]["igstRate"] == 18 and payload["itemList"][0]["cgstRate"] == 0)
check("the item values add up to the taxable total",
      abs(sum(i["taxableAmount"] for i in payload["itemList"]) - 200847.0) < 0.05)
check("road, 942 km, the vehicle and transporter",
      payload["transMode"] == "1" and payload["transDistance"] == "942" and payload["vehicleNo"] == "UP14JT1003"
      and payload["transporterId"] == "88AAECS4363H1ZA")
no_pin = SimpleNamespace(**{**INVOICE.__dict__, "ship_to": {"street": "Somewhere", "city": "Sidhi"}})
check("refused without a ship-to pincode", refused(ewb.build_payload, no_pin, transport, PROFILE) is not None)
check("refused without the company GSTIN", refused(ewb.build_payload, INVOICE, transport, {**PROFILE, "gstin": ""}) is not None)

print("\nThe NIC exchange, against a stand-in portal")
private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
public_pem = private.public_key().public_bytes(serialization.Encoding.PEM,
                                                serialization.PublicFormat.SubjectPublicKeyInfo).decode()
os.environ.update({"EWB_PROVIDER": "NIC", "EWB_BASE_URL": "https://sandbox.test", "EWB_CLIENT_ID": "id",
                   "EWB_CLIENT_SECRET": "secret", "EWB_GSTIN": "09AAACQ7899Q1Z6", "EWB_USERNAME": "user",
                   "EWB_PASSWORD": "pass-word", "EWB_PUBLIC_KEY": public_pem})
check("with every setting, it can generate from here", ewb.settings()["can_generate"] is True)
session_key = os.urandom(32)
seen = {}


class Reply:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def portal(url, headers=None, json=None, timeout=None, refuse=False):
    if url.endswith("/auth"):
        seen["password"] = private.decrypt(base64.b64decode(json["password"]), padding.PKCS1v15()).decode()
        app_key = private.decrypt(base64.b64decode(json["app_key"]), padding.PKCS1v15())
        seen["headers"] = headers
        return Reply({"status": "1", "authtoken": "token-1", "sek": ewb.aes_encrypt(app_key, session_key)})
    seen["request"] = globals()["json"].loads(ewb.aes_decrypt(session_key, json["data"]))
    seen["authtoken"] = headers.get("authtoken")
    if refuse:
        return Reply({"status": "0", "error": base64.b64encode(b'{"errorCodes":"238"}').decode()})
    answer = {"ewayBillNo": 481719461629, "ewayBillDate": "01/05/2026 03:39:00 PM", "validUpto": "06/05/2026 11:59:00 PM"}
    return Reply({"status": "1", "data": ewb.aes_encrypt(session_key, globals()["json"].dumps(answer).encode())})


answer = ewb.nic_generate(payload, post=portal)
check("the password reaches NIC encrypted with its public key", seen.get("password") == "pass-word")
check("the client id, secret and GSTIN are sent as headers",
      seen["headers"].get("client-id") == "id" and seen["headers"].get("gstin") == "09AAACQ7899Q1Z6")
check("the request reaches NIC whole, under the session key", seen.get("request") == json.loads(json.dumps(payload)))
check("with the auth token from the login", seen.get("authtoken") == "token-1")
check("the e-way bill number comes back decrypted", answer.get("ewayBillNo") == 481719461629, str(answer))
error = refused(ewb.nic_generate, payload, post=lambda *a, **k: portal(*a, **k, refuse=True))
check("the portal's refusal is reported with its error code", error is not None and "238" in str(error.detail),
      str(error and error.detail))
check("its dates are read", ewb._when("06/05/2026 11:59:00 PM").day == 6)

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
