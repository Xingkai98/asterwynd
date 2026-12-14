"""CLI surface for RSI playbook evolution."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Optional

import typer

from agent.config import ConfigError, RsiConfig, load_config
from agent.rsi.errors import (
    EvalIntegrityError,
    EvaluatorConfigError,
    EvaluatorExecutionError,
    EvaluatorTamperError,
    RsiError,
    SuiteError,
    StoreError,
    StoreVersionError,
)
from agent.rsi.evaluation import (
    Arena,
    BenchmarkArenaBackend,
    SyntheticArenaBackend,
)
from agent.rsi.engine import EvolutionEngine
from agent.rsi.gate import GatePolicy
from agent.rsi.mining import mine_paths
from agent.rsi.model import SPLITS, PlaybookConfig
from agent.rsi.reflector import HeuristicReflector, LLMReflector
from agent.rsi.store import EvolutionStore
from agent.rsi.suite import load_suite

rsi_app = typer.Typer(help="RSI playbook self-improvement commands")

_FAILURE_STOP_REASONS = {
    "proposal_failed",
    "proposal_rejected",
    "evaluator_tampered",
    "evaluator_error",
}


class CliFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _emit_json(payload: dict[str, Any]) -> None:
    typer.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _fail(
    command: str,
    json_output: bool,
    code: str,
    message: str,
) -> None:
    if json_output:
        _emit_json(
            {
                "ok": False,
                "command": command,
                "error": {"code": code, "message": message},
            }
        )
    else:
        typer.echo(f"Error ({code}): {message}", err=True)
    raise typer.Exit(code=1)


def _store_error_code(exc: StoreError) -> str:
    if isinstance(exc, StoreVersionError):
        return "store_version"
    if exc.code == "invalid_id":
        return "not_found"
    if exc.code in {
        "not_found",
        "not_eligible",
        "already_active",
        "no_previous",
        "invalid_target",
    }:
        return exc.code
    return "store_corrupt"


def _resolve_effective_model(provider: str, model: Optional[str]) -> str:
    if model:
        return model
    env_model = os.environ.get("ASTERWYND_MODEL")
    if env_model:
        return env_model
    if provider == "anthropic":
        return "claude-sonnet-4-20250514"
    return "gpt-4"


def _resolve_common(
    *,
    config_path: Optional[Path],
    workspace: Optional[str],
    store_dir: Optional[Path],
) -> tuple[Any, Path, EvolutionStore]:
    try:
        config = load_config(config_path=config_path)
    except ConfigError as exc:
        raise CliFailure("config_error", str(exc)) from exc
    if workspace:
        ws = Path(workspace).expanduser().resolve()
        if not ws.exists():
            raise CliFailure("not_found", f"workspace does not exist: {ws}")
    else:
        ws = Path.cwd().resolve()
    effective_store_dir = store_dir if store_dir is not None else config.rsi.store_dir
    store = EvolutionStore.for_workspace(ws, store_dir=effective_store_dir)
    return config, ws, store


def _playbook_config_from(config: Any) -> PlaybookConfig:
    rsi: RsiConfig = config.rsi
    try:
        return PlaybookConfig(
            max_entries=rsi.max_entries,
            max_entry_chars=rsi.max_entry_chars,
            max_total_chars=rsi.max_total_chars,
        )
    except ValueError as exc:
        raise CliFailure("config_error", str(exc)) from exc


@rsi_app.command("status")
def rsi_status(
    store_dir: Optional[Path] = typer.Option(None, "--store-dir", help="RSI store directory"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml path"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="Workspace root"),
    json_output: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Show active playbook, archive counts and rendered guidance."""
    try:
        config, _ws, store = _resolve_common(
            config_path=config_path, workspace=workspace, store_dir=store_dir
        )
        if not store.exists():
            payload = {
                "ok": True,
                "command": "status",
                "store_exists": False,
                "store_dir": str(store.root),
            }
            if json_output:
                _emit_json(payload)
            else:
                typer.echo(f"RSI store not initialized: {store.root}")
            return
        state = store.load_state()
        active = store.active_candidate()
        candidates, diagnostics = store.list_candidates()
        events = store.read_events()
        counts: dict[str, int] = {}
        for candidate in candidates:
            counts[candidate.status] = counts.get(candidate.status, 0) + 1
        rendered = active.playbook.render(config.rsi.max_total_chars)
        payload = {
            "ok": True,
            "command": "status",
            "store_exists": True,
            "store_dir": str(store.root),
            "active_candidate_id": state["active_candidate_id"],
            "previous_active_candidate_id": state["previous_active_candidate_id"],
            "playbook": {
                "candidate_id": active.id,
                "content_hash": active.playbook.content_hash(),
                "entry_count": len(active.playbook.entries),
                "char_count": active.playbook.char_count,
                "rendered": rendered,
            },
            "candidate_counts": counts,
            "events_count": len(events),
            "diagnostics": diagnostics,
        }
        if json_output:
            _emit_json(payload)
        else:
            typer.echo(f"Store: {store.root}")
            typer.echo(f"Active candidate: {active.id}")
            typer.echo(f"Previous active: {state['previous_active_candidate_id'] or '-'}")
            typer.echo(
                f"Playbook: {len(active.playbook.entries)} entries, "
                f"{active.playbook.char_count} chars"
            )
            typer.echo(f"Candidates: {counts}")
            typer.echo(f"Events: {len(events)}")
            if rendered:
                typer.echo("")
                typer.echo(rendered)
    except CliFailure as exc:
        _fail("status", json_output, exc.code, exc.message)
    except StoreError as exc:
        _fail("status", json_output, _store_error_code(exc), exc.message)


@rsi_app.command("mine")
def rsi_mine(
    runs: list[str] = typer.Argument(..., help="Trace/result/run artifact path(s)"),
    store_dir: Optional[Path] = typer.Option(None, "--store-dir", help="RSI store directory"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml path"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="Workspace root"),
    split: str = typer.Option("train", "--split", help="train | gate | sealed"),
    json_output: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Mine bounded redacted experiences from benchmark artifacts."""
    try:
        if split not in SPLITS:
            raise CliFailure(
                "invalid_argument", f"split must be one of {', '.join(SPLITS)}"
            )
        _config, _ws, store = _resolve_common(
            config_path=config_path, workspace=workspace, store_dir=store_dir
        )
        missing = [path for path in runs if not Path(path).expanduser().exists()]
        if missing:
            raise CliFailure("not_found", f"mining path(s) do not exist: {missing}")
        store.ensure_root()
        batch = mine_paths(runs, split=split)
        added, merged = store.upsert_experiences(batch.records)
        payload = {
            "ok": True,
            "command": "mine",
            "store_dir": str(store.root),
            "files_scanned": batch.files_scanned,
            "records": len(batch.records),
            "added": added,
            "merged": merged,
            "skipped": list(batch.skipped),
        }
        if json_output:
            _emit_json(payload)
        else:
            typer.echo(
                f"Mined {len(batch.records)} record(s) from {batch.files_scanned} file(s): "
                f"{added} added, {merged} merged, {len(batch.skipped)} skipped"
            )
    except CliFailure as exc:
        _fail("mine", json_output, exc.code, exc.message)
    except StoreError as exc:
        _fail("mine", json_output, _store_error_code(exc), exc.message)


def _build_evolve_arena(
    *,
    evaluator: str,
    config: Any,
    suite: Any,
    seed: int,
    provider: str,
    model: Optional[str],
    source_repo: Optional[Path],
    runs_dir: Optional[Path],
    store: EvolutionStore,
) -> Arena:
    if evaluator == "synthetic":
        return Arena(suite, SyntheticArenaBackend(), seed=seed)
    if evaluator != "benchmark":
        raise CliFailure(
            "invalid_argument", "evaluator must be 'benchmark' or 'synthetic'"
        )

    from benchmarks.agent_runner import AsterwyndRunner

    source_repo_path = (
        Path(source_repo).expanduser().resolve() if source_repo else Path.cwd().resolve()
    )
    if not source_repo_path.exists():
        raise CliFailure("not_found", f"source repo does not exist: {source_repo_path}")
    effective_runs_dir = (
        Path(runs_dir).expanduser().resolve()
        if runs_dir
        else (store.root / "evals")
    )

    effective_model = _resolve_effective_model(provider, model)

    def runner_factory(playbook):
        from agent.main import build_llm

        llm = build_llm(provider, model, config=config)
        return AsterwyndRunner(
            llm=llm,
            model=getattr(llm, "model", effective_model),
            mode=config.agent.default_mode.value,
            config=config,
            timeout_seconds=config.benchmark.timeout_seconds,
            playbook=playbook,
            playbook_max_chars=config.rsi.max_total_chars,
        )

    backend = BenchmarkArenaBackend(
        source_repo=source_repo_path,
        runs_dir=effective_runs_dir,
        runner_factory=runner_factory,
        model=effective_model,
        provider=provider,
        timeout_seconds=config.benchmark.timeout_seconds,
    )
    return Arena(suite, backend, seed=seed)


@rsi_app.command("evolve")
def rsi_evolve(
    suite_path: Path = typer.Option(..., "--suite", help="Suite manifest JSON path"),
    store_dir: Optional[Path] = typer.Option(None, "--store-dir", help="RSI store directory"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml path"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="Workspace root"),
    generations: Optional[int] = typer.Option(None, "--generations", help="Max generations"),
    seed: int = typer.Option(0, "--seed", help="Deterministic seed"),
    proposer: str = typer.Option("heuristic", "--proposer", help="heuristic | llm"),
    evaluator: str = typer.Option("benchmark", "--evaluator", help="benchmark | synthetic"),
    provider: str = typer.Option("openai", "--provider", help="LLM provider"),
    model: Optional[str] = typer.Option(None, "--model", help="LLM model"),
    source_repo: Optional[Path] = typer.Option(None, "--source-repo", help="Benchmark source repo"),
    runs_dir: Optional[Path] = typer.Option(None, "--runs-dir", help="Benchmark runs dir"),
    auto_promote: bool = typer.Option(
        False, "--auto-promote/--no-auto-promote", help="Explicitly auto-promote eligible candidates"
    ),
    require_significance: bool = typer.Option(
        False, "--require-significance", help="Require McNemar significance at gate"
    ),
    mine_runs: list[Path] = typer.Option(
        [], "--mine-runs", help="Optional train artifact paths to mine before evolving"
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Run bounded RSI playbook evolution."""
    try:
        if proposer not in {"heuristic", "llm"}:
            raise CliFailure(
                "invalid_argument", "proposer must be 'heuristic' or 'llm'"
            )
        if evaluator not in {"benchmark", "synthetic"}:
            raise CliFailure(
                "invalid_argument", "evaluator must be 'benchmark' or 'synthetic'"
            )
        if (proposer == "llm" or evaluator == "benchmark") and provider not in {
            "openai",
            "anthropic",
        }:
            raise CliFailure(
                "invalid_argument", "provider must be 'openai' or 'anthropic'"
            )
        config, ws, store = _resolve_common(
            config_path=config_path, workspace=workspace, store_dir=store_dir
        )
        max_generations = (
            generations if generations is not None else config.rsi.default_generations
        )
        if max_generations < 1:
            raise CliFailure("invalid_argument", "generations must be >= 1")
        missing_runs = [str(p) for p in mine_runs if not Path(p).expanduser().exists()]
        if missing_runs:
            raise CliFailure("not_found", f"--mine-runs path(s) do not exist: {missing_runs}")
        suite = load_suite(suite_path)
        playbook_config = _playbook_config_from(config)
        policy = GatePolicy(
            require_significance=bool(
                config.rsi.gate_require_significance or require_significance
            )
        )

        reflector_llm = None
        if proposer == "llm":
            from agent.main import build_llm

            reflector_llm = build_llm(provider, model, config=config)
            reflector = LLMReflector(reflector_llm, model=model)
        else:
            reflector = HeuristicReflector()

        arena = _build_evolve_arena(
            evaluator=evaluator,
            config=config,
            suite=suite,
            seed=seed,
            provider=provider,
            model=model,
            source_repo=source_repo,
            runs_dir=runs_dir,
            store=store,
        )
        engine = EvolutionEngine(
            store,
            suite,
            arena,
            reflector,
            policy=policy,
            playbook_config=playbook_config,
            max_generations=max_generations,
            seed=seed,
            auto_promote=auto_promote,
        )
        experience_paths = [Path(p).expanduser() for p in mine_runs]
        result = asyncio.run(
            engine.run(experience_paths=experience_paths or None)
        )
        if reflector_llm is not None:
            close = getattr(reflector_llm, "close", None)
            if callable(close):
                try:
                    asyncio.run(close())
                except Exception:  # noqa: BLE001
                    pass
        if result.stopped_reason in _FAILURE_STOP_REASONS:
            _fail(
                "evolve",
                json_output,
                result.stopped_reason,
                f"evolution stopped with failure reason {result.stopped_reason}; "
                f"report: {result.report_path}",
            )
        payload = {
            "ok": True,
            "command": "evolve",
            "store_dir": str(store.root),
            **result.to_dict(),
        }
        if json_output:
            _emit_json(payload)
        else:
            typer.echo(f"Run: {result.run_id}")
            typer.echo(f"Report: {result.report_path}")
            typer.echo(f"Markdown: {result.markdown_path}")
            typer.echo(
                f"Active: {result.active_before} -> {result.active_after}"
            )
            typer.echo(
                f"Generations: {result.generations_run}/{max_generations} | "
                f"Stopped: {result.stopped_reason or '-'} | Tampered: {result.tampered}"
            )
            for candidate in result.candidates:
                if candidate["generation"] == 0:
                    continue
                evals = candidate.get("evaluations") or {}
                typer.echo(
                    f"- {candidate['id']} gen={candidate['generation']} "
                    f"status={candidate['status']} "
                    f"train={(evals.get('train') or {}).get('success_rate')} "
                    f"gate={(evals.get('gate') or {}).get('success_rate')} "
                    f"sealed={(evals.get('sealed') or {}).get('success_rate')}"
                )
    except CliFailure as exc:
        _fail("evolve", json_output, exc.code, exc.message)
    except SuiteError as exc:
        _fail("evolve", json_output, "suite_invalid", str(exc))
    except StoreError as exc:
        _fail("evolve", json_output, _store_error_code(exc), exc.message)
    except (
        EvaluatorConfigError,
        EvaluatorExecutionError,
        EvaluatorTamperError,
        EvalIntegrityError,
    ) as exc:
        _fail("evolve", json_output, "evaluator_error", str(exc))
    except RsiError as exc:
        _fail("evolve", json_output, "evaluator_error", str(exc))
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - CLI JSON error contract
        _fail(
            "evolve",
            json_output,
            "internal_error",
            f"{type(exc).__name__}: {exc}",
        )


def _candidate_success_by_split(candidate: Any) -> dict[str, float | None]:
    result: dict[str, float | None] = {"train": None, "gate": None, "sealed": None}
    evaluations = getattr(candidate, "evaluations", {}) or {}
    for key, payload in evaluations.items():
        if not isinstance(payload, dict):
            continue
        parts = key.split(":")
        if len(parts) < 5 or parts[3] not in result:
            continue
        metrics = payload.get("metrics")
        if isinstance(metrics, dict) and isinstance(metrics.get("success_rate"), (int, float)):
            result[parts[3]] = float(metrics["success_rate"])
    return result


@rsi_app.command("list")
def rsi_list(
    store_dir: Optional[Path] = typer.Option(None, "--store-dir", help="RSI store directory"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml path"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="Workspace root"),
    json_output: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """List archived playbook candidates."""
    try:
        _config, _ws, store = _resolve_common(
            config_path=config_path, workspace=workspace, store_dir=store_dir
        )
        if not store.exists():
            payload = {
                "ok": True,
                "command": "list",
                "store_exists": False,
                "store_dir": str(store.root),
                "candidates": [],
                "diagnostics": [],
            }
            if json_output:
                _emit_json(payload)
            else:
                typer.echo(f"RSI store not initialized: {store.root}")
            return
        candidates, diagnostics = store.list_candidates()
        summaries = [
            {
                "id": candidate.id,
                "parent_id": candidate.parent_id,
                "generation": candidate.generation,
                "status": candidate.status,
                "mutation_count": len(candidate.mutations),
                "playbook_chars": candidate.playbook.char_count,
                "evaluations": _candidate_success_by_split(candidate),
            }
            for candidate in sorted(
                candidates, key=lambda item: (item.generation, item.id)
            )
        ]
        payload = {
            "ok": True,
            "command": "list",
            "store_exists": True,
            "store_dir": str(store.root),
            "candidates": summaries,
            "diagnostics": diagnostics,
        }
        if json_output:
            _emit_json(payload)
        else:
            for item in summaries:
                typer.echo(
                    f"{item['id']} gen={item['generation']} status={item['status']} "
                    f"parent={item['parent_id'] or '-'} mutations={item['mutation_count']}"
                )
            for diagnostic in diagnostics:
                typer.echo(f"diagnostic: {diagnostic}", err=True)
    except CliFailure as exc:
        _fail("list", json_output, exc.code, exc.message)
    except StoreError as exc:
        _fail("list", json_output, _store_error_code(exc), exc.message)


@rsi_app.command("show")
def rsi_show(
    candidate_id: str = typer.Argument(..., help="Candidate id"),
    store_dir: Optional[Path] = typer.Option(None, "--store-dir", help="RSI store directory"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml path"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="Workspace root"),
    json_output: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Show a candidate record in full."""
    try:
        _config, _ws, store = _resolve_common(
            config_path=config_path, workspace=workspace, store_dir=store_dir
        )
        if not store.exists():
            raise CliFailure("not_found", f"RSI store not initialized: {store.root}")
        candidate = store.load_candidate(candidate_id)
        payload = {
            "ok": True,
            "command": "show",
            "store_dir": str(store.root),
            "candidate": candidate.to_dict(),
        }
        if json_output:
            _emit_json(payload)
        else:
            typer.echo(f"Candidate: {candidate.id}")
            typer.echo(
                f"Parent: {candidate.parent_id or '-'} | Generation: {candidate.generation} "
                f"| Status: {candidate.status}"
            )
            typer.echo(f"Proposer: {candidate.proposer} | Rationale: {candidate.rationale or '-'}")
            typer.echo(candidate.playbook.render())
    except CliFailure as exc:
        _fail("show", json_output, exc.code, exc.message)
    except StoreError as exc:
        _fail("show", json_output, _store_error_code(exc), exc.message)


@rsi_app.command("promote")
def rsi_promote(
    candidate_id: str = typer.Argument(..., help="Candidate id to promote"),
    store_dir: Optional[Path] = typer.Option(None, "--store-dir", help="RSI store directory"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml path"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="Workspace root"),
    auto: bool = typer.Option(False, "--auto", help="Mark promotion as auto-approved in audit"),
    json_output: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Promote an eligible candidate to active playbook."""
    try:
        _config, _ws, store = _resolve_common(
            config_path=config_path, workspace=workspace, store_dir=store_dir
        )
        if not store.exists():
            raise CliFailure("not_found", f"RSI store not initialized: {store.root}")
        previous_state = store.load_state()
        promoted = store.promote(candidate_id, auto=auto)
        payload = {
            "ok": True,
            "command": "promote",
            "store_dir": str(store.root),
            "candidate_id": promoted.id,
            "active_candidate_id": promoted.id,
            "previous_active_candidate_id": previous_state["active_candidate_id"],
        }
        if json_output:
            _emit_json(payload)
        else:
            typer.echo(
                f"Promoted {promoted.id} (previous active: {previous_state['active_candidate_id']})"
            )
    except CliFailure as exc:
        _fail("promote", json_output, exc.code, exc.message)
    except StoreError as exc:
        _fail("promote", json_output, _store_error_code(exc), exc.message)


@rsi_app.command("rollback")
def rsi_rollback(
    to_candidate_id: Optional[str] = typer.Option(None, "--to", help="Target candidate id"),
    store_dir: Optional[Path] = typer.Option(None, "--store-dir", help="RSI store directory"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml path"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="Workspace root"),
    json_output: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Roll back the active playbook to the previous (or specified) candidate."""
    try:
        _config, _ws, store = _resolve_common(
            config_path=config_path, workspace=workspace, store_dir=store_dir
        )
        if not store.exists():
            raise CliFailure("not_found", f"RSI store not initialized: {store.root}")
        before = store.load_state()
        target = store.rollback(to_candidate_id=to_candidate_id)
        payload = {
            "ok": True,
            "command": "rollback",
            "store_dir": str(store.root),
            "active_candidate_id": target.id,
            "previous_active_candidate_id": before["active_candidate_id"],
        }
        if json_output:
            _emit_json(payload)
        else:
            typer.echo(
                f"Rolled back to {target.id} (previous active: {before['active_candidate_id']})"
            )
    except CliFailure as exc:
        _fail("rollback", json_output, exc.code, exc.message)
    except StoreError as exc:
        _fail("rollback", json_output, _store_error_code(exc), exc.message)
