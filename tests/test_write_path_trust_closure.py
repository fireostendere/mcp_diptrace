from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from diptrace_mcp.config import Settings
from diptrace_mcp.domain import DocumentProvenance, FixtureValidationLevel
from diptrace_mcp.errors import CapabilityUnavailableError
from diptrace_mcp.scaffolding import build_pcb_document
from diptrace_mcp.service import DipTraceService
from diptrace_mcp.sessions import SessionStore
from diptrace_mcp.xml_document import sha256_bytes

FIXTURES = Path(__file__).parent / "fixtures"
MAX_BYTES = 10_000_000


def _service(tmp_path: Path) -> DipTraceService:
    return DipTraceService(
        Settings(
            workspace=tmp_path,
            allowed_roots=(tmp_path,),
            state_dir=tmp_path / ".state",
            max_document_bytes=MAX_BYTES,
        )
    )


def _write_runtime_sidecar(service: DipTraceService, path: Path) -> None:
    raw = path.read_bytes()
    service._write_provenance_sidecar(
        path,
        DocumentProvenance(
            provenance="mcp_generated",
            validation_level=FixtureValidationLevel.synthetic_operation_fixture,
            current_document_sha256=sha256_bytes(raw),
        ),
    )


def _assert_transaction_invalidation(service: DipTraceService, path: Path) -> None:
    sidecar = service._load_seed_provenance(path)
    assert sidecar is not None
    assert sidecar.current_document_sha256 == sha256_bytes(path.read_bytes())
    assert sidecar.validation_level == FixtureValidationLevel.synthetic_operation_fixture
    assert sidecar.last_modified_by == "mcp_transaction_commit"


def _make_value_plan(
    service: DipTraceService,
    path: Path,
    *,
    plan_type: str,
):
    info = service.document_info(str(path))["result"]
    return service.plans.create(
        plan_type=plan_type,
        document_id=info["document_id"],
        source_sha256=info["sha256"],
        target_path=path,
        config={},
        operations=[
            {
                "kind": "set_component_value",
                "selector": {"refdes": ["R1"]},
                "value": "47k",
            }
        ],
        changed_ids=[],
        unresolved=[],
        candidates=[],
        score={},
        metrics={},
        assumptions=[],
        warnings=[],
        limitations=[],
    )


def test_apply_plan_refuses_plan_types_with_their_own_apply_path(tmp_path: Path) -> None:
    board = tmp_path / "board.dip"
    shutil.copy2(FIXTURES / "pcb.xml", board)
    service = _service(tmp_path)
    plan = _make_value_plan(service, board, plan_type="pcb_whole_board")
    before = board.read_bytes()

    with pytest.raises(CapabilityUnavailableError, match="cannot be applied with apply_plan"):
        service.apply_plan(plan.plan_id, dry_run=False, expected_sha256=plan.source_sha256)

    assert board.read_bytes() == before


def test_ses_import_entry_point_invalidates_trust_after_real_commit(tmp_path: Path) -> None:
    board = tmp_path / "board.dip"
    shutil.copy2(FIXTURES / "pcb.xml", board)
    service = _service(tmp_path)
    _write_runtime_sidecar(service, board)
    plan = _make_value_plan(service, board, plan_type="autorouter_ses_import")

    result = service.apply_plan(
        plan.plan_id,
        dry_run=False,
        expected_sha256=plan.source_sha256,
    )

    assert result["written"] is True
    assert result["plan"]["status"] == "committed"
    _assert_transaction_invalidation(service, board)


def test_schematic_to_pcb_sync_invalidates_trust_after_real_commit(tmp_path: Path) -> None:
    schematic = tmp_path / "schematic.dch"
    pattern_library = tmp_path / "patterns.lib"
    board = tmp_path / "board.dip"
    shutil.copy2(FIXTURES / "schematic.xml", schematic)
    shutil.copy2(FIXTURES / "pattern_library.xml", pattern_library)
    board.write_bytes(build_pcb_document())
    service = _service(tmp_path)
    _write_runtime_sidecar(service, board)
    source_sha = sha256_bytes(board.read_bytes())

    result = service.sync_schematic_to_pcb(
        str(schematic),
        str(board),
        component_mappings=[
            {
                "refdes": "R1", "pattern_style": "PatType0",
                "pin_map": [
                    {"part_id": "0", "pin": 0, "pad_number": "1"},
                    {"part_id": "0", "pin": 1, "pad_number": "2"},
                ],
            },
            {
                "refdes": "U1",
                "pattern_style": "PatType1",
                "pin_map": [
                    {"part_id": "1", "pin": 0, "pad_number": "1"},
                    {"part_id": "2", "pin": 0, "pad_number": "2"},
                ],
            },
        ],
        pattern_library_paths=[str(pattern_library)],
        dry_run=False,
        expected_sha256=source_sha,
        expected_schematic_sha256=sha256_bytes(schematic.read_bytes()),
    )

    assert result["written"] is True
    assert result["transaction"]["status"] == "committed"
    _assert_transaction_invalidation(service, board)


def test_live_apply_cannot_preserve_stale_exchange_trust(tmp_path: Path) -> None:
    exchange = tmp_path / "plugin_exchange.xml"
    shutil.copy2(FIXTURES / "pcb.xml", exchange)
    service = _service(tmp_path)
    _write_runtime_sidecar(service, exchange)
    original_sha = sha256_bytes(exchange.read_bytes())

    metadata = service.sessions.create(exchange)
    session_id = str(metadata["session_id"])
    working = service.sessions.working_path(session_id)
    changed = working.read_bytes().replace(b"<Value>10k</Value>", b"<Value>68k</Value>")
    working.write_bytes(changed)
    changed_sha = sha256_bytes(changed)

    request = service.sessions.request_finish("apply", changed_sha)
    result = service.sessions.finalize(
        session_id,
        "apply",
        str(request["expected_sha256"]),
    )

    assert result["status"] == "applied"
    assert sha256_bytes(exchange.read_bytes()) == changed_sha
    assert changed_sha != original_sha
    effective = service.resolve_effective_document_trust(exchange, changed_sha)
    assert effective.validation_level == FixtureValidationLevel.synthetic_parser_only
    assert effective.requires_diptrace_verification is True
    assert effective.warnings


def test_live_session_store_is_the_same_binding_used_by_service(tmp_path: Path) -> None:
    service = _service(tmp_path)
    assert isinstance(service.sessions, SessionStore)


def test_plan_preview_requires_its_exact_revision_even_with_a_txid(tmp_path: Path) -> None:
    from diptrace_mcp.errors import ConfirmationRequiredError, Sha256MismatchError

    board = tmp_path / "board.dip"
    shutil.copy2(FIXTURES / "pcb.xml", board)
    service = _service(tmp_path)
    old = board.read_bytes()
    board.write_bytes(old + b"\n")
    txid = service.begin_transaction(str(board))["transaction"]["txid"]
    board.write_bytes(old)
    plan = _make_value_plan(service, board, plan_type="autorouter_ses_import")
    with pytest.raises(Sha256MismatchError, match="requested revision"):
        service.apply_plan(plan.plan_id, txid=txid)
    assert service.transactions.read(txid).operations == []
    with pytest.raises(ConfirmationRequiredError):
        service.apply_plan(plan.plan_id, dry_run=False)
    assert board.read_bytes() == old


def test_unconfirmed_plan_preview_refuses_a_raced_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from diptrace_mcp.errors import Sha256MismatchError

    board = tmp_path / "board.dip"
    shutil.copy2(FIXTURES / "pcb.xml", board)
    service = _service(tmp_path)
    plan = _make_value_plan(service, board, plan_type="autorouter_ses_import")
    engine = service._semantic_engine_service
    original = engine._run_semantic_operations

    def change_document(*args, **kwargs):
        board.write_bytes(board.read_bytes() + b"\n")
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, "_run_semantic_operations", change_document)
    with pytest.raises(Sha256MismatchError):
        service.apply_plan(plan.plan_id)
    assert service.transactions.list() == []
