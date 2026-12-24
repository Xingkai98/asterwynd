from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping

import pytest

from agent.config import (
    AsterwyndConfig,
    DeliberationConfig,
    DeliberationLimitsConfig,
    DeliberationModelConfig,
    DeliberationToolsConfig,
    DeliberationWebConfig,
)
from agent.deliberation.canonical import canonical_json, stable_claim_id
from agent.deliberation.models import Participant, Snapshot
from agent.deliberation.policy import ResolvedProfile
from agent.deliberation.runtime.scope import DeliberationScope
from agent.deliberation_profiles.loader import (
    load_builtin_registry,
    load_document_review_sample,
)
from agent.llm import LLMResponse, ToolCallDelta, Usage

WORKSPACE_READ_RE = None


@pytest.fixture(scope="session")
def builtin_profiles():
    return load_builtin_registry()


@pytest.fixture(scope="session")
def builders(builtin_profiles):
    from agent.deliberation.runtime.request import InputRequest, ReadScope

    class _Builders:
        def __init__(self):
            self.profiles = builtin_profiles
            self.components = builtin_profiles.components

        def profile(self, profile_id: str = "code_review", version: str = "1.0.0") -> ResolvedProfile:
            return self.profiles.registry.resolve(profile_id, version)

        def scope(
            self,
            tmp_path: Path,
            *,
            models=None,
            limits: DeliberationLimitsConfig | None = None,
            tools_enabled: bool = False,
            web_enabled: bool = False,
            web_host: str = "127.0.0.1",
            extra_roots: tuple[Path, ...] = (),
            state_root: Path | None = None,
            profile_dir: Path | None = None,
        ) -> DeliberationScope:
            models = models or {
                "M_A": DeliberationModelConfig(key="M_A", provider="openai", model="gpt-4o-mini", family="family-a"),
                "M_B": DeliberationModelConfig(key="M_B", provider="anthropic", model="claude-haiku-test", family="family-b"),
                "M_C": DeliberationModelConfig(key="M_C", provider="openai", model="gpt-4o-mini", family="family-a"),
            }
            return DeliberationScope(
                workspace=tmp_path,
                state_root=state_root or (tmp_path / "state"),
                input_roots=(tmp_path, *extra_roots),
                profile_dir=profile_dir,
                deployment_limits=limits
                or DeliberationLimitsConfig(
                    max_participants=8,
                    max_total_cost_usd=5.0,
                    max_total_runs=10,
                    max_wall_time_s=7200,
                    max_concurrent_deliberations=3,
                ),
                models=models,
                tools_enabled=tools_enabled,
                web_enabled=web_enabled,
                web_host=web_host,
                per_workspace_concurrency=1,
                rate_limit_per_min=6,
                system_budget={},
                structure_limits={"recursion_limit": 100, "max_nodes": 200, "max_runs": 300},
            )

        def config(
            self,
            tmp_path: Path,
            *,
            tools_enabled: bool = False,
            web_enabled: bool = False,
            web_host: str = "127.0.0.1",
            per_workspace_concurrency: int = 1,
            rate_limit_per_min: int = 6,
            models=None,
            limits: DeliberationLimitsConfig | None = None,
            input_roots: tuple[Path, ...] = (),
        ) -> AsterwyndConfig:
            models = models or (
                DeliberationModelConfig(key="M_A", provider="openai", model="gpt-4o-mini", family="family-a"),
                DeliberationModelConfig(key="M_B", provider="anthropic", model="claude-haiku-test", family="family-b"),
                DeliberationModelConfig(key="M_C", provider="openai", model="gpt-4o-mini", family="family-a"),
            )
            return AsterwyndConfig(
                path=tmp_path / "asterwynd.yaml",
                deliberation=DeliberationConfig(
                    tools=DeliberationToolsConfig(enabled=tools_enabled),
                    web=DeliberationWebConfig(
                        enabled=web_enabled,
                        host=web_host,
                        per_workspace_concurrency=per_workspace_concurrency,
                        rate_limit_per_min=rate_limit_per_min,
                    ),
                    input_roots=tuple(input_roots) or (tmp_path,),
                    state_root=tmp_path / "state",
                    models=models,
                    limits=limits
                    or DeliberationLimitsConfig(
                        max_participants=8,
                        max_total_cost_usd=5.0,
                        max_total_runs=10,
                        max_wall_time_s=7200,
                        max_concurrent_deliberations=3,
                    ),
                ),
            )

        def code_bundle(self, **overrides) -> dict[str, Any]:
            bundle = {
                "schema_version": "pr_snapshot_bundle.v1",
                "repository": "demo/repo",
                "number": 7,
                "subject": "PR #7 fix parser",
                "base_sha": "base111",
                "head_sha": "head222",
                "diff": (
                    "--- a/app.py\n"
                    "+++ b/app.py\n"
                    "@@ -1,3 +1,5 @@\n"
                    " def parse():\n"
                    "+    x = missing_call()\n"
                    "     return 1\n"
                ),
                "files": [
                    {
                        "path": "app.py",
                        "old_content": "def parse():\n    return 1\n",
                        "new_content": "def parse():\n    x = missing_call()\n    return 1\n",
                    }
                ],
                "changed_lines": {"app.py": [2]},
                "criteria": [{"id": "C1", "text": "parse must not call missing symbols", "priority": "hard"}],
            }
            bundle.update(overrides)
            return bundle

        def design_bundle(self, **overrides) -> dict[str, Any]:
            bundle = {
                "schema_version": "requirements_bundle.v1",
                "id": "req-357",
                "subject": "issue #357 multi-agent deliberation",
                "requirements": [
                    {"id": "R1", "text": "Support multiple independent reviewers"},
                    {"id": "R2", "text": "Keep original artifacts isolated"},
                ],
                "constraints": [
                    {"id": "H1", "text": "No code execution in Phase 1", "priority": "hard"}
                ],
                "interfaces": [
                    {
                        "name": "batch_read",
                        "signature": "batch_read(ids)->items",
                        "input": "ids",
                        "output": "items",
                    }
                ],
                "dependencies": [{"name": "pydantic", "present": True}],
                "criteria": [{"id": "C1", "text": "Provide an independent alternative", "priority": "hard"}],
            }
            bundle.update(overrides)
            return bundle

        def snapshot_for(
            self,
            profile_id: str,
            bundle: Mapping[str, Any],
            *,
            workspace: Path,
        ) -> Snapshot:
            profile = self.profile(profile_id)
            adapter = self.components.input_adapters[profile.spec.input_adapter]
            req = InputRequest(
                input={"kind": "bundle", "bundle": dict(bundle)},
                bundle_path=None,
                raw={"kind": "bundle", "bundle": dict(bundle)},
            )
            return adapter.freeze(req, ReadScope(workspace=workspace, input_roots=(workspace,)))

        def participants(self, count: int = 2, *, analyst: bool = True) -> list[dict[str, Any]]:
            roles = ["correctness", "regression", "security", "performance"]
            models = ["M_A", "M_B", "M_A", "M_B"]
            out = [
                {
                    "id": f"p{i + 1}",
                    "role": roles[i % len(roles)],
                    "model_key": models[i % len(models)],
                    "stage": "independent",
                    "provider": "openai" if models[i % len(models)] == "M_A" else "anthropic",
                    "model": "gpt-4o-mini" if models[i % len(models)] == "M_A" else "claude-haiku-test",
                    "family": "family-a" if models[i % len(models)] == "M_A" else "family-b",
                }
                for i in range(count)
            ]
            if analyst:
                out.append(
                    {
                        "id": "a1",
                        "role": "critic",
                        "model_key": "M_C",
                        "stage": "analyst",
                        "provider": "openai",
                        "model": "gpt-4o-mini",
                        "family": "family-a",
                    }
                )
            return out

        def claim_payload(
            self,
            *,
            cid: str = "c1",
            statement: str = "parse calls missing_call which is undefined",
            stance: str = "affirm",
            expected: str = "not_holds",
            predicate: str = "symbol_exists",
            params: Mapping[str, Any] | None = None,
            scope: Any = "app.py",
            object_refs: list[dict[str, Any]] | None = None,
            assertion_object_refs: list[dict[str, Any]] | None = None,
            evidence_requests: list[dict[str, Any]] | None = None,
            extension: dict[str, Any] | None = None,
            impact: str = "high",
            role: str = "finding",
            assertion_id: str = "a1",
            criterion_ids: list[str] | None = None,
            claim_type: str = "fact",
            category: str = "correctness",
            condition: Any = None,
            extra_assertions: list[dict[str, Any]] | None = None,
            assertions: list[dict[str, Any]] | None = None,
        ) -> dict[str, Any]:
            ref = {
                "object_id": "file:app.py:new",
                "kind": "file",
                "revision": "head222",
                "locator": "app.py",
            }
            object_refs = object_refs if object_refs is not None else [ref]
            assertion_object_refs = assertion_object_refs if assertion_object_refs is not None else [ref]
            if params is None:
                params = {"symbol": "missing_call", "file": "app.py", "side": "new"}
            key = {
                "predicate": predicate,
                "object_refs": assertion_object_refs,
                "params": dict(params),
                "scope": scope,
            }
            if condition is not None:
                key["condition"] = condition
            assertion = {
                "assertion_id": assertion_id,
                "assertion_key": key,
                "expected": expected,
                "role": role,
            }
            if assertions is None:
                assertions = [assertion]
                if extra_assertions:
                    assertions.extend(extra_assertions)
            claim = {
                "id": cid,
                "object_refs": object_refs,
                "claim_type": claim_type,
                "category": category,
                "criterion_ids": criterion_ids if criterion_ids is not None else ["C1"],
                "statement": statement,
                "stance": stance,
                "assertions": assertions,
                "impact": impact,
                "evidence_requests": evidence_requests if evidence_requests is not None else [],
                "extension": extension if extension is not None else {},
            }
            if condition is not None:
                claim["condition"] = condition
            return claim

        def pass_payload(
            self,
            claims: list[dict[str, Any]] | None = None,
            *,
            options: list[dict[str, Any]] | None = None,
            questions: list[dict[str, Any]] | None = None,
            coverage: list[Any] | None = None,
        ) -> dict[str, Any]:
            return {
                "schema_version": "deliberation.pass.v1",
                "coverage": coverage if coverage is not None else ["app.py"],
                "claims": claims if claims is not None else [],
                "options": options or [],
                "questions": questions or [],
                "limitations": [],
                "truncated": False,
            }

        def raw_opinion(
            self,
            participant_id: str,
            output: Any,
            *,
            status: str = "completed",
            stop_reason: str | None = None,
            raw_ref: str | None = None,
            parse_errors: list[Any] | None = None,
            run_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "source": {
                    "participant_id": participant_id,
                    "node_id": f"node-{participant_id}",
                    "run_id": run_id or f"run-{participant_id}",
                    "provider": "openai",
                    "model": "model-test",
                    "raw_ref": raw_ref,
                },
                "status": status,
                "stop_reason": stop_reason,
                "output": output,
                "output_hash": None,
                "raw_ref": raw_ref,
                "parse_errors": parse_errors or [],
            }

        def observation(
            self,
            *,
            obs_id: str,
            claim_id: str | None,
            assertion_id: str | None = None,
            check_id: str = "symbol_definition",
            predicate: str = "symbol_exists",
            relation: str = "supports",
            strength: str = "direct",
            source_tier: str = "trusted_checker",
            status: str = "ok",
            object_ref: Mapping[str, Any] | None = None,
            assertion_key: Mapping[str, Any] | None = None,
            input_hash: str | None = None,
            params: Mapping[str, Any] | None = None,
            scope: Any = "app.py",
            result: Any = None,
            reason: str = "",
            excerpt: str | None = None,
            issuer: str | None = None,
            observed_at: str = "2026-01-01T00:00:00Z",
            checker_version: str = "1.0.0",
            query_id: str | None = None,
        ) -> dict[str, Any]:
            ref = dict(
                object_ref
                or {
                    "object_id": "file:app.py:new",
                    "kind": "file",
                    "revision": "head222",
                    "locator": "app.py",
                }
            )
            key = dict(
                assertion_key
                or {
                    "predicate": predicate,
                    "object_refs": [ref],
                    "params": dict(params or {"symbol": "missing_call", "file": "app.py", "side": "new"}),
                    "scope": scope,
                }
            )
            return {
                "id": obs_id,
                "query_id": query_id or f"q-{obs_id}",
                "object_ref": ref,
                "check_id": check_id,
                "checker_version": checker_version,
                "input_hash": input_hash or "",  # filled from snapshot in bundle()
                "target_claim_id": claim_id,
                "target_assertion_id": assertion_id,
                "assertion_key": key,
                "scope": scope,
                "params": dict(params or {"symbol": "missing_call", "file": "app.py", "side": "new"}),
                "result": result if result is not None else {"symbol_exists": False},
                "source_tier": source_tier,
                "status": status,
                "relation": relation,
                "strength": strength,
                "observed_at": observed_at,
                "reason": reason,
                "excerpt": excerpt,
                "issuer": issuer
                if issuer is not None
                else (check_id if source_tier == "trusted_checker" else None),
            }

        def bundle(
            self,
            profile_id: str,
            snapshot: Snapshot,
            *,
            expected: list[dict[str, Any]],
            passes: list[dict[str, Any]],
            observations: list[dict[str, Any]] | None = None,
            analyst: dict[str, Any] | None = None,
            analysis: dict[str, Any] | None = None,
            required_checks: list[dict[str, Any]] | None = None,
            stop_reason: str | None = None,
            omissions: list[Any] | None = None,
            host_groups: list[dict[str, Any]] | None = None,
            policy: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            profile = self.profile(profile_id)
            filled_observations = []
            for obs in observations or []:
                item = dict(obs)
                if not item.get("input_hash"):
                    item["input_hash"] = snapshot.input_hash
                filled_observations.append(item)
            out = {
                "schema_version": "deliberation.bundle.v1",
                "snapshot": snapshot.to_dict(),
                "expected_participants": expected,
                "required_checks": required_checks or [],
                "analyst": analyst
                or {
                    "planned": False,
                    "status": "not_run",
                    "reason": "analyst_not_planned",
                    "coverage": {},
                    "skip_allowed": False,
                },
                "passes": passes,
                "observations": filled_observations,
                "analysis": analysis,
                "policy": policy or profile.policy.to_dict(),
                "stop_reason": stop_reason,
                "omissions": omissions or [],
                "versions": {
                    "bundle": "deliberation.bundle.v1",
                    "pass": "deliberation.pass.v1",
                    "analysis": "deliberation.analysis.v1",
                    "report": "deliberation.report.v1",
                    "profile": profile.spec.version,
                },
                "host_groups": host_groups or [],
            }
            return out

        def stable_claim(self, snapshot: Snapshot, participant_id: str, identifier: str) -> str:
            return stable_claim_id(snapshot.input_hash, participant_id, identifier)

    return _Builders()


class FakeLLM:
    """Deterministic fake LLM with call counting and optional prompt capture."""

    _DEFAULT_USAGE = object()

    def __init__(
        self,
        *,
        model: str = "gpt-4o-mini",
        payload: Any = None,
        payloads: list[Any] | None = None,
        usage: Any = _DEFAULT_USAGE,
        max_tokens: int = 4096,
        fail: bool = False,
    ) -> None:
        self.model = model
        self.payload = payload
        self.payloads = list(payloads or [])
        self.usage = (
            Usage(input_tokens=100, output_tokens=50)
            if usage is self._DEFAULT_USAGE
            else usage
        )
        self.max_tokens = max_tokens
        self.fail = fail
        self.calls = 0
        self.prompts: list[str] = []
        self.tools_seen: list[Any] = []
        self._packet_read_pages: dict[str, set[int]] = {}
        self._packet_totals: dict[str, int] = {}

    @staticmethod
    def _maybe_read_packet(
        messages: Any, tools: Any
    ) -> tuple[str, dict[str, Any], int] | None:
        """Return (packet_ref, pending_tool_call, next_page) when analyst tool available."""
        names: set[str] = set()
        for tool in tools or []:
            if isinstance(tool, Mapping):
                fn = tool.get("function")
                if isinstance(fn, Mapping) and isinstance(fn.get("name"), str):
                    names.add(fn["name"])
            elif isinstance(tool, Mapping) and isinstance(tool.get("name"), str):
                names.add(tool["name"])
            elif hasattr(tool, "name"):
                names.add(str(getattr(tool, "name")))
        if "ReadPacket" not in names:
            return None
        import re as _re

        ref = None
        for msg in messages:
            content = getattr(msg, "content", "")
            if not isinstance(content, str):
                continue
            match = _re.search(r"(artifact://workflow/[A-Za-z0-9_.-]+/delib\.packet)", content)
            if match:
                ref = match.group(1)
                break
        if not ref:
            return None
        return ref, {"names": sorted(names)}, 0

    async def chat(self, messages, tools=None, model="gpt-4"):
        self.calls += 1
        for msg in messages:
            content = getattr(msg, "content", "")
            if isinstance(content, str):
                self.prompts.append(content)
        self.tools_seen.append(tools)
        if self.fail:
            raise RuntimeError("fake llm failure")
        packet = self._maybe_read_packet(messages, tools)
        if packet is not None:
            ref, _meta, _ = packet
            # Parse tool results already returned for ReadPacket pages.
            import re as _re

            read_pages = self._packet_read_pages.setdefault(ref, set())
            total = self._packet_totals.get(ref, 0)
            for msg in messages:
                if getattr(msg, "role", "") != "tool":
                    continue
                content = getattr(msg, "content", "")
                if not isinstance(content, str):
                    continue
                try:
                    data = json.loads(content)
                except Exception:
                    continue
                if isinstance(data, dict) and isinstance(data.get("page"), int):
                    read_pages.add(int(data["page"]))
                if isinstance(data, dict) and isinstance(data.get("total_pages"), int):
                    total = int(data["total_pages"])
            if total:
                self._packet_totals[ref] = total
            if total and len(read_pages) >= total:
                pass
            else:
                next_page = 0
                while next_page in read_pages:
                    next_page += 1
                return LLMResponse(
                    content=None,
                    tool_calls=[
                        ToolCallDelta(
                            id=f"fake-read-packet-{next_page}",
                            name="ReadPacket",
                            arguments=json.dumps(
                                {"packet_ref": ref, "page": next_page},
                                ensure_ascii=False,
                            ),
                        )
                    ],
                    stop_reason="tool_calls",
                    usage=self.usage,
                )
        payload = self.payloads.pop(0) if self.payloads else self.payload
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return LLMResponse(
            content=text,
            stop_reason="end_turn",
            usage=self.usage,
        )

    async def aclose(self):
        return None


class Resolver:
    def __init__(self, factory):
        self.factory = factory
        self.created: dict[str, Any] = {}

    def __call__(self, model_key: str):
        if model_key not in self.created:
            self.created[model_key] = self.factory(model_key)
        return self.created[model_key]
