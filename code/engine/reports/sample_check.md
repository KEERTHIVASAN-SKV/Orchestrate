# Engine vs sample_output.csv

## Summary

- alloc.at_cap: 50
- alloc.below_cap.budget_remainder: 8
- alloc.below_cap.shared_scope_cap: 1
- alloc.checked: 59
- cases: 37
- cases_with_mismatch: 0
- comparisons.analyzed: 2
- metric_rows: 270
- primary.status.checked: 270
- primary.value.checked: 270
- qualifying_outcomes.checked: 266
- secondary.meets_limit.checked: 270
- secondary.status.checked: 270
- secondary.value.checked: 270
- spend_usd.checked: 266

## Validator issue codes on worked plans


## case_01 (cost_per_outcome, budget $180.0, as_of 2026-06-05)
- comparison ab-test_01 engine arms: arm_01 ['ad_13']@['scope_110'] cost_per_outcome=6.0 (confirmed), seven_day_uninstall_rate=12.0 (confirmed, meets=False); arm_02 ['ad_12']@['scope_110'] cost_per_outcome=9.0 (confirmed), seven_day_uninstall_rate=4.0 (confirmed, meets=True)
  sample finding: Video was cheaper at $6 per fulfilled order, but 12% uninstalls missed the 10% limit. Text passed at 4% and cost $9 per order.

## case_02 (cost_per_outcome, budget $171.0, as_of 2026-01-17)
- all checked metrics, allocations and validator checks match

## case_03 (max_confirmed_outcomes, budget $185.0, as_of 2026-12-11)
- all checked metrics, allocations and validator checks match

## case_04 (cost_per_outcome, budget $165.0, as_of 2026-05-26)
- all checked metrics, allocations and validator checks match

## case_05 (cost_per_outcome, budget $182.0, as_of 2026-12-07)
- all checked metrics, allocations and validator checks match

## case_06 (cost_per_outcome, budget $160.0, as_of 2026-02-04)
- note: allocation ad_27@scope_104 $86 below engine cap $95.0: budget exhausted (remainder of budget)

## case_07 (cost_per_outcome, budget $200.0, as_of 2026-03-10)
- all checked metrics, allocations and validator checks match

## case_08 (cost_per_outcome, budget $131.0, as_of 2026-05-07)
- all checked metrics, allocations and validator checks match

## case_09 (cost_per_outcome, budget $200.0, as_of 2026-11-07)
- all checked metrics, allocations and validator checks match

## case_10 (cost_per_outcome, budget $177.0, as_of 2026-03-21)
- note: allocation ad_41@scope_36 $74 below engine cap $77.0: budget exhausted (remainder of budget)

## case_11 (cost_per_outcome, budget $200.0, as_of 2026-08-07)
- all checked metrics, allocations and validator checks match

## case_12 (net_value, budget $125.0, as_of 2026-12-16)
- note: allocation ad_53@scope_46 $50 below engine cap $89.0: budget exhausted (remainder of budget)

## case_13 (cost_per_outcome, budget $200.0, as_of 2026-01-19)
- all checked metrics, allocations and validator checks match

## case_14 (cost_per_outcome, budget $160.0, as_of 2026-04-01)
- all checked metrics, allocations and validator checks match

## case_15 (cost_per_outcome, budget $171.0, as_of 2026-09-20)
- all checked metrics, allocations and validator checks match

## case_16 (cost_per_outcome, budget $200.0, as_of 2026-12-17)
- note: allocation ad_70@scope_93 $45 below engine cap $75.0: scope cap $75.0 shared with another ad

## case_17 (cost_per_outcome, budget $128.0, as_of 2026-05-10)
- note: allocation ad_71@scope_63 $59 below engine cap $71.0: budget exhausted (remainder of budget)

## case_18 (cost_per_outcome, budget $200.0, as_of 2026-04-13)
- all checked metrics, allocations and validator checks match

## case_19 (cost_per_outcome, budget $182.0, as_of 2026-07-07)
- all checked metrics, allocations and validator checks match

## case_20 (cost_per_outcome, budget $191.0, as_of 2026-11-27)
- all checked metrics, allocations and validator checks match

## case_21 (cost_per_outcome, budget $154.0, as_of 2026-09-30)
- note: allocation ad_94@scope_08 $55 below engine cap $71.0: budget exhausted (remainder of budget)

## case_22 (cost_per_outcome, budget $200.0, as_of 2026-10-16)
- all checked metrics, allocations and validator checks match

## case_23 (cost_per_outcome, budget $137.0, as_of 2026-07-19)
- all checked metrics, allocations and validator checks match

## case_24 (cost_per_outcome, budget $177.0, as_of 2026-10-08)
- note: allocation ad_108@scope_66 $93 below engine cap $98.0: budget exhausted (remainder of budget)

## case_25 (cost_per_outcome, budget $171.0, as_of 2026-02-15)
- all checked metrics, allocations and validator checks match

## case_26 (cost_per_outcome, budget $162.0, as_of 2026-07-23)
- note: allocation ad_117@scope_70 $50 below engine cap $105.0: budget exhausted (remainder of budget)

## case_27 (net_value, budget $197.0, as_of 2026-06-27)
- all checked metrics, allocations and validator checks match

## case_28 (cost_per_outcome, budget $177.0, as_of 2026-05-18)
- all checked metrics, allocations and validator checks match

## case_29 (cost_per_outcome, budget $145.0, as_of 2026-09-08)
- all checked metrics, allocations and validator checks match

## case_30 (cost_per_outcome, budget $188.0, as_of 2026-10-21)
- all checked metrics, allocations and validator checks match

## case_31 (cost_per_outcome, budget $151.0, as_of 2026-11-26)
- note: allocation ad_139@scope_61 $72 below engine cap $79.0: budget exhausted (remainder of budget)

## case_32 (cost_per_outcome, budget $40, as_of 2026-07-12)
- comparison ab-test_32 engine arms: arm_01 ['ad_102']@['scope_123'] cost_per_outcome=2.0 (confirmed), paid_pickup_cancellation_rate=2.0 (confirmed, meets=True); arm_02 ['ad_101']@['scope_123'] cost_per_outcome=3.0 (confirmed), paid_pickup_cancellation_rate=3.0 (confirmed, meets=True)
  sample finding: At $36 per arm, oolong had 18 fulfilled pickups at $2 each and 2% cancellations. Matcha had 12 at $3 each and 3% cancellations. Oolong’s 50% lift applies to the still as tested. Both the flavor and cup count changed.

## case_33 (cost_per_outcome, budget $50, as_of 2026-11-18)
- all checked metrics, allocations and validator checks match

## case_34 (cost_per_outcome, budget $0, as_of 2026-06-15)
- all checked metrics, allocations and validator checks match

## case_35 (cost_per_outcome, budget $70, as_of 2026-04-15)
- all checked metrics, allocations and validator checks match

## case_636 (cost_per_outcome, budget $150, as_of 2026-11-22)
- all checked metrics, allocations and validator checks match

## case_637 (cost_per_outcome, budget $150, as_of 2026-11-22)
- all checked metrics, allocations and validator checks match
