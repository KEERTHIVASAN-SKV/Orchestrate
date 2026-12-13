"""Offline provider for dry runs (`--model offline:reference`).

It makes no network call and no judgement: it reads the evidence pack from the first user
message and submits the code's reference allocation with no creative or test proposals.
Use it to exercise the pipeline (packing, clamping, assembly, validation, CSV, diff)
without an API key. Its output is NOT an LLM plan.
"""
from __future__ import annotations

import json

from llm import LLMResponse, Provider, register_provider


class OfflineReferenceProvider(Provider):
    name = "offline"

    def complete(self, model, messages, tools, max_tokens, timeout, temperature):
        first = next(m for m in messages if m["role"] == "user")
        text = first["content"] if isinstance(first["content"], str) else first["content"][0]["text"]
        pack = json.loads(text.split("Evidence pack (JSON):\n", 1)[1].split("\n\nAnswer the request", 1)[0])
        picks = [{"rank": i + 1, "ad_variant_id": a["ad_variant_id"], "scope_id": a["scope_id"],
                  "amount_usd": a["allocation_usd"]} for i, a in enumerate(pack["reference_allocation"])]
        plan = {"constraints_found": [], "picks": picks, "creative_recommendations": [],
                "proposed_comparisons": [],
                "rationale": "Offline dry run: reference allocation from the deterministic planner."}
        return LLMResponse(text="", tool_calls=[{"id": "offline_1", "name": "submit_plan", "arguments": plan}],
                           stop_reason="tool_use", input_tokens=0, output_tokens=0, provider="offline", model=model)


def register() -> None:
    register_provider("offline", OfflineReferenceProvider)
