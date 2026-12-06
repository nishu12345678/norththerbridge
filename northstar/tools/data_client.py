"""Read-only access to client exports that the ERP API has NO endpoint for.

API GAP: the legacy ERP spec (legacy_erp_api_spec.json) offers lookups for shipments, accounts
and inventory lots only. It cannot return:
  * temperature / sensor logs (lookup_shipment gives just a sensor_log_id),
  * products (temperature band, excursion budget, controlled flag, unit price),
  * staff (approval limits, QA authority, availability).
The assistant needs all three to judge a ticket, so for the pilot they are read straight from
the point-in-time export files in config.EXPORTS. These are a snapshot, not live data: in
production each needs a real source (IoT logger portal, product master, HR/authority matrix).

Same conventions as erp_client: every function returns a plain dict and never raises.
  success  {"ok": True, ...fields...}        (lists: {"ok": True, "<name>": [...], "count": n})
  failure  {"ok": False, "error": "...", "next_step": "...", "erp_code": "..."}
Booleans are real booleans and numbers are real numbers. Ids are matched exactly.
The files are read once and kept in memory; call clear_cache() to read them again.
"""

from __future__ import annotations

import copy
import csv
import json
from functools import lru_cache

from northstar import config

_PRODUCT_NUMBERS = ("min_temp_c", "max_temp_c", "max_cumulative_excursion_hours", "unit_price_usd")
_PRODUCT_BOOLS = ("is_controlled",)
_STAFF_NUMBERS = ("max_credit_approval_usd",)
_STAFF_BOOLS = ("can_approve_qa_release", "can_approve_controlled_override")


def _error(error: str, next_step: str, erp_code: str = "ERR-NOT-FOUND") -> dict:
    return {"ok": False, "error": error, "next_step": next_step, "erp_code": erp_code}


def _unavailable(exc: Exception) -> dict:
    return _error(
        f"Could not read the client export files in {config.EXPORTS}: {exc}",
        "Check the client_data/structured_exports folder is in place, then try again.",
        "ERR-DATA-UNAVAILABLE",
    )


def _read_csv(filename: str, key: str, numbers: tuple[str, ...], bools: tuple[str, ...]) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    with open(config.EXPORTS / filename, encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            for name in numbers:
                row[name] = float(row[name])
            for name in bools:
                row[name] = row[name].strip().lower() == "true"
            rows[row[key]] = row
    return rows


@lru_cache(maxsize=None)
def _products() -> dict[str, dict]:
    return _read_csv("products.csv", "product_id", _PRODUCT_NUMBERS, _PRODUCT_BOOLS)


@lru_cache(maxsize=None)
def _staff() -> dict[str, dict]:
    return _read_csv("staff_authority.csv", "staff_id", _STAFF_NUMBERS, _STAFF_BOOLS)


@lru_cache(maxsize=None)
def _temperature_logs() -> list[dict]:
    with open(config.EXPORTS / "temperature_logs.json", encoding="utf-8") as handle:
        return json.load(handle)


def clear_cache() -> None:
    for loader in (_products, _staff, _temperature_logs):
        loader.cache_clear()


def get_temperature_log(shipment_or_sensor_id: str) -> dict:
    """The sensor log for a shipment. Takes a shipment id (SHP-9002) or a sensor log id (SENS-9002).

    The export holds exactly one log per shipment. The hours are returned as recorded:
    prior_lot_excursion_hours (before this shipment) and current_leg_excursion_hours (this
    shipment). Adding them up and comparing with the product's budget is the caller's job.
    """
    try:
        logs = _temperature_logs()
    except (OSError, ValueError) as exc:
        return _unavailable(exc)
    for log in logs:
        if shipment_or_sensor_id in (log.get("shipment_id"), log.get("sensor_log_id")):
            return {"ok": True, **copy.deepcopy(log)}
    return _error(
        f"No temperature log for '{shipment_or_sensor_id}'.",
        "Use the shipment id (format SHP-9001) or the sensor_log_id from lookup_shipment "
        "(format SENS-9001). If it is still missing, treat the temperature history as unknown "
        "and pass the case to QA.",
    )


def get_product(product_id: str) -> dict:
    try:
        product = _products().get(product_id)
    except (OSError, ValueError, KeyError) as exc:
        return _unavailable(exc)
    if product is None:
        return _error(
            f"No product with id '{product_id}'.",
            "Take the product_id from the shipment record (format PRD-101).",
        )
    return {"ok": True, **product}


def get_staff(staff_id: str) -> dict:
    try:
        person = _staff().get(staff_id)
    except (OSError, ValueError, KeyError) as exc:
        return _unavailable(exc)
    if person is None:
        return _error(
            f"No staff member with id '{staff_id}'.",
            "Use list_staff() to find the right person (format STF-101). Do not guess an approver.",
        )
    return {"ok": True, **person}


def list_staff() -> dict:
    """Everyone in the authority matrix: {"ok": True, "staff": [...], "count": n}."""
    try:
        people = [dict(person) for person in _staff().values()]
    except (OSError, ValueError, KeyError) as exc:
        return _unavailable(exc)
    return {"ok": True, "staff": people, "count": len(people)}


def list_products() -> dict:
    """Every product: {"ok": True, "products": [...], "count": n}."""
    try:
        products = [dict(product) for product in _products().values()]
    except (OSError, ValueError, KeyError) as exc:
        return _unavailable(exc)
    return {"ok": True, "products": products, "count": len(products)}
