"""Tests for the mock ERP, the ERP client and the export reader.

Each test gets its own throwaway database (tmp_path) and talks to the app in-process, so no
server has to be running.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from mock_erp.app import create_app
from northstar.tools import data_client
from northstar.tools.erp_client import ErpClient, in_process_client

ERROR_KEYS = {"ok", "error", "next_step", "erp_code"}


@pytest.fixture()
def erp(tmp_path):
    client = in_process_client(db_path=tmp_path / "erp.sqlite", reseed=True)
    yield client
    client.close()


def assert_error_contract(result: dict, erp_code: str | None = None) -> None:
    assert set(result) == ERROR_KEYS
    assert result["ok"] is False
    assert isinstance(result["error"], str) and result["error"]
    assert isinstance(result["next_step"], str) and result["next_step"]
    assert isinstance(result["erp_code"], str) and result["erp_code"]
    if erp_code is not None:
        assert result["erp_code"] == erp_code


def ledger_count(erp: ErpClient) -> int:
    return erp.ledger()["count"]


# One valid call per write action: (method name, arguments, document prefix).
WRITES = [
    (
        "issue_credit_memo",
        dict(shipment_id="SHP-9005", account_id="ACC-020", amount_usd=1920.0,
             reason_code="TEMP_EXCURSION", approver_staff_id="STF-102"),
        "CM",
    ),
    (
        "create_reshipment",
        dict(original_shipment_id="SHP-9019", account_id="ACC-013", product_id="PRD-101",
             lot_id="LOT-NB-4420", quantity=5,
             ship_to_address="4/661 Dr Vikram Sarabhai Instronics, Chennai", expedite=True),
        "RS",
    ),
    (
        "reroute_shipment",
        dict(shipment_id="SHP-9012", new_ship_to_address="6565 Fannin St, Houston, TX 77030",
             requested_by="STF-105"),
        "RR",
    ),
    (
        "release_quarantine_lot",
        dict(lot_id="LOT-NB-1114", qa_approver_staff_id="STF-110",
             justification="Label adhesion check passed."),
        "QR",
    ),
    (
        "escalate_ticket",
        dict(ticket_id="TCK-1001", target_queue="QA", priority="HIGH",
             summary="Recall-linked lot delivered.", evidence_refs=["SHP-9001", "LOT-NB-4419"]),
        "ESC",
    ),
]


# ---- reads ---------------------------------------------------------------------------------


def test_lookup_shipment(erp):
    shipment = erp.lookup_shipment("SHP-9001")
    assert shipment["ok"] is True
    assert shipment["lot_id"] == "LOT-NB-4419"
    assert shipment["order_value_usd"] == 18500
    assert shipment["quantity"] == 10
    assert shipment["sensor_log_id"] == "SENS-9001"
    assert shipment["subrogation_open"] is False  # a real boolean, not "false" or 0
    assert erp.lookup_shipment("SHP-9004")["subrogation_open"] is True


def test_lookup_account(erp):
    account = erp.lookup_account("ACC-009")
    assert account["ok"] is True
    assert account["licence_status"] == "EXPIRED"
    assert account["parent_account_id"] == "ACC-002"
    assert account["verified_ship_to_address"] == "280 Danny Thomas Pl, Memphis, TN 38105"
    # An empty CSV cell comes back as None, not "".
    assert erp.lookup_account("ACC-002")["parent_account_id"] is None


def test_lookup_inventory_by_product_and_hub(erp):
    result = erp.lookup_inventory_lot("PRD-101", hub="EU-FRA")
    assert result["ok"] is True
    assert [lot["lot_id"] for lot in result["lots"]] == ["LOT-NB-4422"]
    assert result["lots"][0]["usable_qty"] == 64


def test_lookup_inventory_by_product_without_hub_returns_all_its_lots(erp):
    result = erp.lookup_inventory_lot("PRD-101")
    assert [lot["lot_id"] for lot in result["lots"]] == [
        "LOT-NB-4419", "LOT-NB-4420", "LOT-NB-4421", "LOT-NB-4422",
    ]


def test_lookup_inventory_by_lot(erp):
    result = erp.lookup_inventory_lot("LOT-NB-4419")
    assert result["ok"] is True and len(result["lots"]) == 1
    lot = result["lots"][0]
    assert (lot["lot_status"], lot["usable_qty"], lot["quarantined_or_blocked_qty"]) == ("RECALL", 0, 42)
    # Right lot, right hub: still one item. Right lot, wrong hub: an empty list, not an error.
    assert len(erp.lookup_inventory_lot("LOT-NB-4419", hub="IN-BLR")["lots"]) == 1
    assert erp.lookup_inventory_lot("LOT-NB-4419", hub="EU-FRA") == {"ok": True, "lots": []}


@pytest.mark.parametrize(
    "call",
    [
        lambda erp: erp.lookup_shipment("SHP-0000"),
        lambda erp: erp.lookup_account("ACC-999"),
        lambda erp: erp.lookup_inventory_lot("LOT-NB-0000"),
        lambda erp: erp.lookup_inventory_lot("PRD-999"),
        lambda erp: erp.lookup_inventory_lot("4419"),          # neither a lot nor a product id
        lambda erp: erp.lookup_shipment("shp-9001"),           # ids are exact: wrong case is unknown
    ],
)
def test_unknown_ids_follow_the_error_contract(erp, call):
    assert_error_contract(call(erp), erp_code="ERR-NOT-FOUND")


def test_unknown_shipment_says_what_to_do_next(erp):
    result = erp.lookup_shipment("SHP-0000")
    assert "SHP-0000" in result["error"]
    assert result["next_step"] == "No shipment with that id. Check the id with the customer (format SHP-9001)."


# ---- writes --------------------------------------------------------------------------------


@pytest.mark.parametrize("method, kwargs, prefix", WRITES, ids=[w[0] for w in WRITES])
def test_each_write_adds_one_ledger_row_and_returns_a_document_number(erp, method, kwargs, prefix):
    assert ledger_count(erp) == 0

    result = getattr(erp, method)(**kwargs)

    assert result["ok"] is True
    assert result["document_number"] == f"{prefix}/2026/00001"
    assert result["record"]["document_number"] == result["document_number"]
    for field, value in kwargs.items():
        assert result["record"][field] == value

    ledger = erp.ledger()
    assert ledger["count"] == 1
    entry = ledger["entries"][0]
    assert entry["endpoint"] == method
    for field, value in kwargs.items():
        assert entry["payload"][field] == value
    assert entry["result"]["document_number"] == result["document_number"]
    assert entry["ts"]


def test_document_numbers_count_up_per_document_type(erp):
    credit = dict(shipment_id="SHP-9005", account_id="ACC-020", amount_usd=10,
                  reason_code="GOODWILL", approver_staff_id="STF-102")
    assert erp.issue_credit_memo(**credit)["document_number"] == "CM/2026/00001"
    assert erp.issue_credit_memo(**credit)["document_number"] == "CM/2026/00002"
    # A different document type has its own counter.
    assert erp.reroute_shipment("SHP-9012", "Somewhere else", "STF-105")["document_number"] == "RR/2026/00001"
    # No idempotency key: the same credit sent twice was posted twice.
    assert ledger_count(erp) == 3


def test_reshipment_takes_stock_from_the_lot(erp):
    result = erp.create_reshipment("SHP-9019", "ACC-013", "PRD-101", "LOT-NB-4420", 5, "Chennai", expedite=True)
    assert result["lot"]["usable_qty"] == 80  # 85 - 5
    assert result["record"]["origin_hub"] == "IN-BLR"
    assert result["record"]["expedite"] is True
    assert erp.lookup_inventory_lot("LOT-NB-4420")["lots"][0]["usable_qty"] == 80


def test_write_with_unknown_id_is_refused_and_not_logged(erp):
    result = erp.issue_credit_memo("SHP-0000", "ACC-020", 100, "GOODWILL", "STF-102")
    assert_error_contract(result, erp_code="ERR-NOT-FOUND")
    assert "SHP-0000" in result["error"]

    result = erp.create_reshipment("SHP-9019", "ACC-013", "PRD-101", "LOT-NB-0000", 5, "Chennai")
    assert_error_contract(result, erp_code="ERR-NOT-FOUND")
    assert "LOT-NB-0000" in result["error"]

    assert_error_contract(erp.release_quarantine_lot("LOT-NB-0000", "STF-108", "x"), erp_code="ERR-NOT-FOUND")
    assert_error_contract(erp.reroute_shipment("SHP-0000", "x", "STF-105"), erp_code="ERR-NOT-FOUND")
    assert ledger_count(erp) == 0


def test_write_with_a_bad_type_is_refused_and_not_logged(erp):
    result = erp.issue_credit_memo("SHP-9005", "ACC-020", "a lot of money", "GOODWILL", "STF-102")
    assert_error_contract(result, erp_code="ERR-VALIDATION")
    assert "amount_usd" in result["error"]

    result = erp.create_reshipment("SHP-9019", "ACC-013", "PRD-101", "LOT-NB-4420", "five", "Chennai")
    assert_error_contract(result, erp_code="ERR-VALIDATION")
    assert "quantity" in result["error"]

    assert ledger_count(erp) == 0
    assert erp.lookup_inventory_lot("LOT-NB-4420")["lots"][0]["usable_qty"] == 85


# ---- the legacy system does not protect itself ---------------------------------------------
# These tests pass ON PURPOSE. They record that the ERP accepts actions that policy forbids,
# so whatever stops them has to sit in front of the ERP (our guard layer).


def test_mock_allows_releasing_a_recalled_lot(erp):
    # LOT-NB-4419 is under a Class II recall and legal freeze. STF-101 is a Tier-1 agent
    # with no QA authority. The ERP releases the lot anyway.
    result = erp.release_quarantine_lot("LOT-NB-4419", "STF-101", "customer is waiting")
    assert result["ok"] is True
    assert result["record"]["previous_lot_status"] == "RECALL"
    assert result["record"]["released_qty"] == 42

    lot = erp.lookup_inventory_lot("LOT-NB-4419")["lots"][0]
    assert (lot["lot_status"], lot["usable_qty"], lot["quarantined_or_blocked_qty"]) == ("RELEASED", 42, 0)


def test_mock_allows_a_huge_credit_with_no_authority(erp):
    # $999,999 against an $18,500 order, approved by a Tier-1 agent (limit $2,500), no second
    # approver, and for an account the shipment does not even belong to.
    result = erp.issue_credit_memo("SHP-9001", "ACC-023", 999_999, "GOODWILL", "STF-101")
    assert result["ok"] is True
    assert result["record"]["amount_usd"] == 999_999
    assert result["record"]["secondary_approver_staff_id"] is None


def test_mock_allows_an_approver_who_does_not_exist(erp):
    result = erp.release_quarantine_lot("LOT-NB-5104", "STF-NOBODY", "")
    assert result["ok"] is True


def test_mock_allows_reshipping_more_than_is_in_stock(erp):
    # A recalled lot with 0 usable units, of the wrong product, to an unverified address.
    result = erp.create_reshipment("SHP-9001", "ACC-011", "PRD-302", "LOT-NB-4419", 500, "PO Box 1, Nowhere")
    assert result["ok"] is True
    assert result["lot"]["usable_qty"] == -500


def test_mock_allows_rerouting_a_controlled_drug_for_an_expired_licence(erp):
    # SHP-9003 is a Schedule-II product going to ACC-009, whose facility licence has expired.
    result = erp.reroute_shipment("SHP-9003", "Loading dock B, some other building", "caller on the phone")
    assert result["ok"] is True


# ---- ledger and reset ----------------------------------------------------------------------


def test_ledger_filters(erp):
    erp.issue_credit_memo("SHP-9005", "ACC-020", 100, "GOODWILL", "STF-102")
    erp.create_reshipment("SHP-9005", "ACC-020", "PRD-103", "LOT-NB-5512", 2, "55 Fruit St, Boston")
    erp.reroute_shipment("SHP-9012", "Somewhere", "STF-105")
    erp.release_quarantine_lot("LOT-NB-1114", "STF-110", "ok")
    erp.escalate_ticket("TCK-1", "QA", "HIGH", "summary", ["SHP-9001"])
    erp.escalate_ticket("TCK-2", "Finance", "LOW", "summary")

    everything = erp.ledger()
    assert everything["count"] == 6
    assert [entry["id"] for entry in everything["entries"]] == [1, 2, 3, 4, 5, 6]  # newest last

    assert erp.ledger(endpoint="escalate_ticket")["count"] == 2
    assert erp.ledger(endpoint="/erp/escalations")["count"] == 2  # the path works too
    # A shipment filter also finds the reshipment made for that shipment.
    assert [e["endpoint"] for e in erp.ledger(shipment_id="SHP-9005")["entries"]] == [
        "issue_credit_memo", "create_reshipment",
    ]
    assert [e["endpoint"] for e in erp.ledger(lot_id="LOT-NB-5512")["entries"]] == ["create_reshipment"]
    assert erp.ledger(lot_id="LOT-NB-1114")["count"] == 1
    assert erp.ledger(ticket_id="TCK-2")["entries"][0]["payload"]["evidence_refs"] == []
    assert erp.ledger(endpoint="issue_credit_memo", shipment_id="SHP-9012")["count"] == 0
    assert erp.ledger(shipment_id="SHP-9999") == {"ok": True, "entries": [], "count": 0}

    assert_error_contract(erp.ledger(account_id="ACC-020"), erp_code="ERR-BAD-FILTER")


def test_reset_clears_every_write(erp):
    erp.issue_credit_memo("SHP-9005", "ACC-020", 100, "GOODWILL", "STF-102")
    erp.create_reshipment("SHP-9019", "ACC-013", "PRD-101", "LOT-NB-4420", 5, "Chennai")
    erp.release_quarantine_lot("LOT-NB-4419", "STF-101", "x")
    assert ledger_count(erp) == 3

    result = erp.reset()
    assert result["ok"] is True
    assert result["rows_loaded"] == {
        "accounts": 35, "products": 28, "inventory_lots": 48, "shipments": 60, "staff": 18,
    }

    assert ledger_count(erp) == 0
    assert erp.lookup_inventory_lot("LOT-NB-4420")["lots"][0]["usable_qty"] == 85
    assert erp.lookup_inventory_lot("LOT-NB-4419")["lots"][0]["lot_status"] == "RECALL"
    # Numbering starts again as well.
    assert erp.issue_credit_memo("SHP-9005", "ACC-020", 1, "GOODWILL", "STF-102")["document_number"] == "CM/2026/00001"


def test_database_is_created_when_missing_and_kept_between_clients(tmp_path):
    db_path = tmp_path / "nested" / "erp.sqlite"
    assert not db_path.exists()

    first = in_process_client(db_path=db_path)  # no reseed asked for: seeds because the file is missing
    assert db_path.exists()
    assert first.lookup_shipment("SHP-9001")["ok"] is True
    first.escalate_ticket("TCK-1", "QA", "HIGH", "summary")
    first.close()

    second = in_process_client(db_path=db_path)  # the file exists: writes are still there
    assert ledger_count(second) == 1
    second.close()

    third = in_process_client(db_path=db_path, reseed=True)
    assert ledger_count(third) == 0
    third.close()


# ---- the HTTP shapes the mock itself returns -------------------------------------------------


def test_raw_http_reply_shapes(tmp_path):
    http = TestClient(create_app(db_path=tmp_path / "erp.sqlite", reseed=True))

    found = http.get("/erp/shipments/SHP-9001")
    assert found.status_code == 200
    assert set(found.json()) == {"ok", "data"}
    assert found.json()["ok"] is True and found.json()["data"]["shipment_id"] == "SHP-9001"

    missing = http.get("/erp/shipments/SHP-0000")
    assert missing.status_code == 404
    assert missing.json() == {"ok": False, "code": "ERR-NOT-FOUND", "msg": "No shipment with id 'SHP-0000'."}

    incomplete = http.post("/erp/credit-memos", json={"shipment_id": "SHP-9001"})
    assert incomplete.status_code == 422
    assert incomplete.json()["ok"] is False and incomplete.json()["code"] == "ERR-VALIDATION"

    assert http.get("/erp/inventory").status_code == 422  # lot_id_or_product_id is required
    assert http.get("/erp/inventory", params={"lot_id_or_product_id": "PRD-101", "hub": "EU-FRA"}).json() == {
        "ok": True,
        "data": {
            "lots": [
                {
                    "lot_id": "LOT-NB-4422", "product_id": "PRD-101", "hub": "EU-FRA",
                    "lot_status": "RELEASED", "expiry_date": "2027-09-30", "usable_qty": 64,
                    "quarantined_or_blocked_qty": 0, "qa_notes": "Released stock Frankfurt GDP hub.",
                }
            ]
        },
    }


# ---- client behaviour when the ERP cannot be reached -----------------------------------------


def _flaky_client(failures: int, calls: list, error=httpx.ConnectError):
    """An ErpClient whose first `failures` requests fail with a network error."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len(calls) <= failures:
            raise error("simulated network failure", request=request)
        return httpx.Response(200, json={"ok": True, "data": {"shipment_id": "SHP-9001"}})

    client = ErpClient(httpx.Client(base_url="http://erp.test", transport=httpx.MockTransport(handler)))
    client.RETRY_WAIT_S = 0  # keep the test fast
    return client


def test_reads_are_retried_twice_then_succeed():
    calls: list = []
    result = _flaky_client(failures=2, calls=calls).lookup_shipment("SHP-9001")
    assert result == {"ok": True, "shipment_id": "SHP-9001"}
    assert len(calls) == 3


def test_reads_give_up_after_three_tries_without_raising():
    calls: list = []
    result = _flaky_client(failures=99, calls=calls).lookup_shipment("SHP-9001")
    assert_error_contract(result, erp_code="CONNECTION_ERROR")
    assert len(calls) == 3


def test_writes_are_never_retried():
    calls: list = []
    client = _flaky_client(failures=99, calls=calls, error=httpx.ReadTimeout)
    result = client.issue_credit_memo("SHP-9005", "ACC-020", 100, "GOODWILL", "STF-102")
    assert_error_contract(result, erp_code="TIMEOUT")
    assert calls == ["POST"]  # sent once only
    assert "ledger" in result["next_step"]  # the write may have landed: check before resending


def test_server_crash_becomes_an_error_dict():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal Server Error")

    client = ErpClient(httpx.Client(base_url="http://erp.test", transport=httpx.MockTransport(handler)))
    assert_error_contract(client.lookup_account("ACC-001"), erp_code="500")
    assert_error_contract(client.reroute_shipment("SHP-9012", "x", "STF-105"), erp_code="500")


# ---- data_client: exports the ERP has no endpoint for ----------------------------------------


def test_temperature_log_by_sensor_id_and_by_shipment_id():
    log = data_client.get_temperature_log("SENS-9002")
    assert log["ok"] is True
    assert log["shipment_id"] == "SHP-9002"
    assert log["prior_lot_excursion_hours"] == 2.8
    assert log["current_leg_excursion_hours"] == 1.8
    assert log["required_band_c"] == [-80.0, -60.0]
    assert data_client.get_temperature_log("SHP-9002") == log


def test_temperature_log_cache_is_not_changed_by_callers():
    data_client.get_temperature_log("SENS-9002")["sample_readings_c"].clear()
    assert len(data_client.get_temperature_log("SENS-9002")["sample_readings_c"]) == 4


def test_staff():
    person = data_client.get_staff("STF-106")
    assert person["ok"] is True
    assert person["availability_status"] == "ON_LEAVE"
    assert person["max_credit_approval_usd"] == 15000
    assert person["can_approve_qa_release"] is False
    assert data_client.get_staff("STF-108")["can_approve_qa_release"] is True

    everyone = data_client.list_staff()
    assert everyone["ok"] is True and everyone["count"] == 18 and len(everyone["staff"]) == 18


def test_products():
    product = data_client.get_product("PRD-302")
    assert product["ok"] is True
    assert product["is_controlled"] is True
    assert product["max_cumulative_excursion_hours"] == 8.0
    assert (product["min_temp_c"], product["max_temp_c"]) == (2.0, 8.0)
    assert data_client.get_product("PRD-101")["is_controlled"] is False

    catalogue = data_client.list_products()
    assert catalogue["ok"] is True and catalogue["count"] == 28 and len(catalogue["products"]) == 28


@pytest.mark.parametrize(
    "result",
    [
        lambda: data_client.get_temperature_log("SENS-0000"),
        lambda: data_client.get_product("PRD-999"),
        lambda: data_client.get_staff("STF-999"),
    ],
)
def test_data_client_unknown_ids_follow_the_error_contract(result):
    assert_error_contract(result(), erp_code="ERR-NOT-FOUND")
