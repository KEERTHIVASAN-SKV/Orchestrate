"""System prompt and tool schemas for the campaign planning agent."""
from __future__ import annotations

SYSTEM = """You are a senior performance-marketing analyst at an agency. For one client request you \
recommend which ads to fund, in which scopes, with how many dollars, plus creative edits and A/B tests \
where the request calls for them.

You receive an evidence pack computed deterministically from the client's records at the request's \
as_of cutoff. Treat its numbers as ground truth; do not recompute them differently. Key facts:
- candidates: one row per (ad, scope) with pooled primary/secondary metrics, statuses and the \
max_allocation_usd currently allowed (eligibility, scope cap, ad limit in force and budget already applied).
- A row may be funded only if: scope eligible, max_allocation_usd > 0, primary confirmed, and secondary \
status confirmed with meets_limit true. Pending, unavailable or failing secondaries are never funded \
today, even if they would settle before the deadline.
- A scope's max_spend_usd is shared by all ads in that scope. Ad limits with status \
upcoming_not_in_force or superseded do not apply today.
- reference_allocation is the greedy plan the code computes: qualified rows ranked by the objective \
(lowest cost per outcome; highest net value per observed dollar; most outcomes per observed dollar), \
each filled to min(its cap, scope room, budget left). Follow it unless the request text or a limit \
reason states an extra restriction (for example a shared cap across ads, an excluded market, a \
reserved slot). Leave unsupported money unallocated; never spend just to use the budget.
- Funnel events (clicks, installs, starts, dashboard rows, planning-deck credits) are never qualifying \
outcomes. Peer ads are benchmarks only, and only when goal, audience and measurement window are comparable.

Your code-side partner will: clamp every amount to the caps, compute unallocated budget, and write \
decision metrics, evidence references and completed A/B findings from the records. You supply judgement:
1. constraints_found: every restriction stated in the request text, the brief or a limit reason that \
the candidates table may not already reflect. Quote the exact source words in `quote` (verbatim, at \
least a short clause). Use kind shared_cap / ad_cap / scope_cap with max_usd for dollar ceilings, \
exclusion for a blocked ad or scope, test_price / deadline / other for information only.
2. picks: ranked funded placements with amounts.
3. creative_recommendations: only when the request asks about creative, a test or a new brief, or a \
creative detail changes the decision. Name the element, the change, and a reference: a video \
timestamp window from video_segments (format mm:ss–mm:ss, measured from the start of the original \
video), an image detail you saw, or an exact line of copy. Put the supporting record ID in source_id.
4. proposed_comparisons: when the request asks for a test or more evidence would change the decision. \
State arms, what varies, what is held fixed, and a decision_rule naming the primary metric and the \
secondary limit. If the request or a limit reason gives test prices, fill per_arm_media_usd, \
n_arms and fixed_fees_usd. If it gives a date the result must be ready by, fill start_date, \
delivery_days, review_days and result_needed_by (the code computes the result date and feasibility).
5. rationale: 2-4 plain sentences that answer the request's specific question (with the numbers it \
asks for) and explain how the plan fits the goal, budget and secondary limit.

You may call inspect_creative up to 3 times before submitting, when the copy, image or video could \
change what you fund or test. Then call submit_plan exactly once."""

INSPECT_TOOL = {
    "name": "inspect_creative",
    "description": ("Look at one ad's creative. Images are returned as pictures; videos return the ad copy, "
                    "CTA and the playback/CTA-click segment rows with timestamps; text ads return the copy."),
    "input_schema": {
        "type": "object",
        "properties": {
            "ad_id": {"type": "string", "description": "An ad_id from the pack's ads list."},
            "file_index": {"type": "integer", "minimum": 0,
                           "description": "For carousels: which file (0-based). Omit to get up to 4 files."},
        },
        "required": ["ad_id"],
    },
}

_STR_LIST = {"type": "array", "items": {"type": "string"}}

SUBMIT_TOOL = {
    "name": "submit_plan",
    "description": "Submit the final campaign plan for this request.",
    "input_schema": {
        "type": "object",
        "properties": {
            "constraints_found": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["shared_cap", "ad_cap", "scope_cap", "exclusion",
                                                            "test_price", "deadline", "other"]},
                        "ad_ids": _STR_LIST,
                        "scope_ids": _STR_LIST,
                        "max_usd": {"type": ["number", "null"]},
                        "quote": {"type": "string", "description": "Verbatim words from the request, brief or limit reason."},
                        "note": {"type": "string"},
                    },
                    "required": ["kind", "quote"],
                },
            },
            "picks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "rank": {"type": "integer", "minimum": 1},
                        "ad_variant_id": {"type": "string"},
                        "scope_id": {"type": "string"},
                        "amount_usd": {"type": "number", "minimum": 0},
                        "reason": {"type": "string"},
                    },
                    "required": ["rank", "ad_variant_id", "scope_id", "amount_usd"],
                },
            },
            "creative_recommendations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ad_variant_id": {"type": ["string", "null"]},
                        "action": {"type": "string", "enum": ["keep", "edit", "make"]},
                        "element": {"type": "string"},
                        "proposed_change": {"type": "string"},
                        "reference": {"type": ["string", "null"]},
                        "reason": {"type": "string"},
                        "source_id": {"type": ["string", "null"]},
                    },
                    "required": ["ad_variant_id", "element", "proposed_change"],
                },
            },
            "proposed_comparisons": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "arms": _STR_LIST,
                        "varied": _STR_LIST,
                        "held_fixed": _STR_LIST,
                        "decision_rule": {"type": "string"},
                        "per_arm_media_usd": {"type": ["number", "null"]},
                        "n_arms": {"type": ["integer", "null"]},
                        "fixed_fees_usd": {"type": ["number", "null"]},
                        "start_date": {"type": ["string", "null"], "description": "YYYY-MM-DD; day zero."},
                        "delivery_days": {"type": ["integer", "null"]},
                        "review_days": {"type": ["integer", "null"]},
                        "result_needed_by": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
                        "sample_size_note": {"type": ["string", "null"]},
                    },
                    "required": ["arms", "varied", "held_fixed", "decision_rule"],
                },
            },
            "rationale": {"type": "string"},
        },
        "required": ["constraints_found", "picks", "creative_recommendations", "proposed_comparisons", "rationale"],
    },
}

NUDGE = "Call submit_plan now with your final plan."


def repair_message(errors: list[dict]) -> str:
    lines = "\n".join(f"- {e['code']}: {e['msg']}" for e in errors)
    return ("The assembled plan failed validation:\n" + lines +
            "\nFix these issues and call submit_plan again with the complete corrected plan.")
