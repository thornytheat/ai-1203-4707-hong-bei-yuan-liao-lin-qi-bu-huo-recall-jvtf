from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlparse

from bakery_ingredient_recall.bakery_demand_norm import DemandParseError
from bakery_ingredient_recall.basket_cooccur_net import CooccurError
from bakery_ingredient_recall.coldchain_ban_gate import BanGateError, StaleRevisionError
from bakery_ingredient_recall.orchestrator import BakeryRecallOrchestrator, ServicePaths
from bakery_ingredient_recall.recipe_vector_recall import VectorRecallError
from bakery_ingredient_recall.restock_ledger import LedgerError
from bakery_ingredient_recall.transfer_allocation import AllocationError


class BakeryApiApplication:
    def __init__(self, orchestrator: BakeryRecallOrchestrator) -> None:
        self.orchestrator = orchestrator
        self._routes: dict[tuple[str, str], Callable[[dict[str, object], dict[str, list[str]]], tuple[int, dict[str, object]]]] = {
            ("GET", "/healthz"): self._handle_healthz,
            ("GET", "/routes"): self._handle_routes,
            ("GET", "/api/v1/state"): self._handle_state,
            ("GET", "/api/v1/dispatches"): self._handle_list_dispatches,
            ("POST", "/api/v1/recall"): self._handle_recall,
            ("POST", "/api/v1/blacklist/update"): self._handle_blacklist_update,
            ("POST", "/api/v1/dirty-check"): self._handle_dirty_check,
            ("GET", "/api/v1/allocations"): self._handle_list_allocations,
            ("POST", "/api/v1/allocations"): self._handle_allocate,
            ("POST", "/api/v1/allocations/pick-start"): self._handle_pick_start,
            ("POST", "/api/v1/allocations/pick-confirm"): self._handle_pick_confirm,
            ("POST", "/api/v1/allocations/adjudicate"): self._handle_adjudicate,
            ("GET", "/api/v1/occupancy"): self._handle_occupancy,
        }

    def route_catalog(self) -> list[dict[str, str]]:
        return [
            {"method": method, "path": path}
            for method, path in sorted(self._routes.keys(), key=lambda pair: (pair[1], pair[0]))
        ]

    def dispatch(
        self,
        method: str,
        raw_path: str,
        body: dict[str, object] | None = None,
    ) -> tuple[int, dict[str, object]]:
        parsed = urlparse(raw_path)
        query = parse_qs(parsed.query)
        handler = self._routes.get((method.upper(), parsed.path))
        if handler is None:
            return HTTPStatus.NOT_FOUND, {
                "ok": False,
                "error_code": "ROUTE_NOT_FOUND",
                "message": f"Unsupported endpoint {method} {parsed.path}",
            }
        try:
            return handler(body or {}, query)
        except StaleRevisionError as exc:
            return HTTPStatus.CONFLICT, {"ok": False, **exc.to_dict()}
        except (DemandParseError, CooccurError, BanGateError, VectorRecallError) as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, **exc.to_dict()}
        except LedgerError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, **exc.to_dict()}
        except AllocationError as exc:
            return exc.http_status, {"ok": False, **exc.to_dict()}

    def _handle_healthz(
        self,
        _body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        state = self.orchestrator.repo.status_snapshot()
        return HTTPStatus.OK, {
            "ok": True,
            "service": "bakery_ingredient_recall",
            "journal_mode": state["journal_mode"],
            "blacklist_revision": state["blacklist_revision"],
        }

    def _handle_routes(
        self,
        _body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        return HTTPStatus.OK, {"ok": True, "routes": self.route_catalog()}

    def _handle_state(
        self,
        _body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        return HTTPStatus.OK, {
            "ok": True,
            "state": self.orchestrator.repo.status_snapshot(),
            "ledger": self.orchestrator.ledger.summary().to_dict(),
        }

    def _handle_list_dispatches(
        self,
        _body: dict[str, object],
        query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        limit_raw = query.get("limit", ["10"])[0]
        limit = max(1, min(50, int(limit_raw))) if limit_raw.isdigit() else 10
        return HTTPStatus.OK, {
            "ok": True,
            "dispatches": self.orchestrator.ledger.list_dispatches(limit=limit),
        }

    def _handle_recall(
        self,
        body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        order_id = str(body.get("order_id", "API-ORDER-01")).strip()
        store_id = str(body.get("store_id", "STORE-API")).strip()
        lines = body.get("lines")
        if not isinstance(lines, list) or not lines:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error_code": "MISSING_LINES",
                "message": "Request body must provide a non-empty 'lines' array",
            }
        top_k = int(body.get("top_k", 5))
        result = self.orchestrator.process_shortage_order(
            order_id=order_id,
            store_id=store_id,
            lines=lines,
            top_k=top_k,
        )
        return HTTPStatus.OK, {"ok": True, **result}

    def _handle_blacklist_update(
        self,
        body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        if "expected_revision" not in body:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error_code": "MISSING_EXPECTED_REVISION",
                "message": "expected_revision is required for optimistic locking",
            }
        updated = self.orchestrator.update_blacklist(
            expected_revision=int(body["expected_revision"]),
            add_entries=body.get("add_entries") if isinstance(body.get("add_entries"), list) else (),
            remove_batch_ids=(
                [str(x) for x in body.get("remove_batch_ids", ())]
                if isinstance(body.get("remove_batch_ids"), list)
                else ()
            ),
            updated_by=str(body.get("updated_by", "api_operator")),
        )
        return HTTPStatus.OK, {"ok": True, "blacklist": updated}

    def _handle_dirty_check(
        self,
        _body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        return HTTPStatus.OK, {"ok": True, **self.orchestrator.run_dirty_diagnostics()}

    def _handle_allocate(
        self,
        body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        order_id = str(body.get("order_id", "API-ALLOC-ORDER-01")).strip()
        store_id = str(body.get("store_id", "STORE-API")).strip()
        lines = body.get("lines")
        if not isinstance(lines, list) or not lines:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error_code": "MISSING_LINES",
                "message": "Request body must provide a non-empty 'lines' array",
            }
        top_k = int(body.get("top_k", 5))
        idempotency_key = str(body.get("idempotency_key", "")).strip()
        auto_adjudicate = bool(body.get("auto_adjudicate", True))
        contention_policy = body.get("contention_policy")
        if isinstance(contention_policy, str) and contention_policy:
            auto_adjudicate = contention_policy.upper() == "ADJUDICATE"
        result = self.orchestrator.allocate_transfer_list(
            order_id=order_id,
            store_id=store_id,
            lines=lines,
            top_k=top_k,
            idempotency_key=idempotency_key,
            auto_adjudicate=auto_adjudicate,
        )
        return HTTPStatus.OK, result

    def _handle_list_allocations(
        self,
        _body: dict[str, object],
        query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        receipt_id = query.get("receipt_id", [""])[0].strip()
        if receipt_id:
            receipt = self.orchestrator.get_transfer_receipt(receipt_id)
            if receipt is None:
                raise AllocationError(
                    "TRANSFER_RECEIPT_NOT_FOUND",
                    f"Transfer receipt not found: {receipt_id}",
                    details={"receipt_id": receipt_id},
                    http_status=404,
                )
            events = self.orchestrator.transfer_events(receipt_id)
            return HTTPStatus.OK, {"ok": True, "transfer_receipt": receipt, "events": events}
        limit_raw = query.get("limit", ["20"])[0]
        limit = max(1, min(100, int(limit_raw))) if limit_raw.isdigit() else 20
        order_id = query.get("order_id", [""])[0].strip()
        receipts = self.orchestrator.list_transfer_receipts(limit=limit, order_id=order_id)
        return HTTPStatus.OK, {"ok": True, "transfer_receipts": receipts}

    def _handle_pick_start(
        self,
        body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        receipt_id = str(body.get("receipt_id", "")).strip()
        if not receipt_id:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error_code": "MISSING_RECEIPT_ID",
                "message": "receipt_id is required",
            }
        operator = str(body.get("operator", "warehouse_picker"))
        return HTTPStatus.OK, self.orchestrator.start_transfer_picking(
            receipt_id, operator=operator
        )

    def _handle_pick_confirm(
        self,
        body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        receipt_id = str(body.get("receipt_id", "")).strip()
        if not receipt_id:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error_code": "MISSING_RECEIPT_ID",
                "message": "receipt_id is required",
            }
        operator = str(body.get("operator", "warehouse_picker"))
        return HTTPStatus.OK, self.orchestrator.confirm_transfer_picked(
            receipt_id, operator=operator
        )

    def _handle_adjudicate(
        self,
        body: dict[str, object],
        _query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        receipt_id = str(body.get("receipt_id", "")).strip()
        if not receipt_id:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error_code": "MISSING_RECEIPT_ID",
                "message": "receipt_id is required",
            }
        batch_id = str(body.get("batch_id", "")).strip()
        dry_run = bool(body.get("dry_run", False))
        operator = str(body.get("operator", "dispatcher"))
        return HTTPStatus.OK, self.orchestrator.adjudicate_transfer(
            receipt_id,
            batch_id=batch_id,
            dry_run=dry_run,
            operator=operator,
        )

    def _handle_occupancy(
        self,
        _body: dict[str, object],
        query: dict[str, list[str]],
    ) -> tuple[int, dict[str, object]]:
        batch_id = query.get("batch_id", [""])[0].strip()
        return HTTPStatus.OK, {
            "ok": True,
            "occupancy": self.orchestrator.transfer_occupancy(batch_id=batch_id),
        }


def build_http_server(
    host: str,
    port: int,
    *,
    paths: ServicePaths | None = None,
) -> ThreadingHTTPServer:
    resolved = paths or ServicePaths.resolve()
    orchestrator = BakeryRecallOrchestrator(resolved)
    orchestrator.bootstrap(force=False)
    app = BakeryApiApplication(orchestrator)

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, status_code: int, payload: dict[str, object]) -> None:
            raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, object]:
            length_hdr = self.headers.get("Content-Length", "0")
            length = int(length_hdr) if length_hdr.isdigit() else 0
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed

        def do_GET(self) -> None:
            status_code, payload = app.dispatch("GET", self.path)
            self._send_json(status_code, payload)

        def do_POST(self) -> None:
            try:
                body = self._read_json_body()
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error_code": "INVALID_JSON_BODY", "message": str(exc)},
                )
                return
            status_code, payload = app.dispatch("POST", self.path, body)
            self._send_json(status_code, payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer((host, port), _Handler)
    return server
