"""
Retirement Simulation Engine
Monte Carlo (1000 runs) + Historical Stress Tests
Uses full bucket structure: pretax (RMDs at 73 or 75, see rmd_start_age()), roth, taxable, hsa
"""

import random
import math
from typing import List, Dict, Tuple
from projection_engine import (
    JASON_SS_EARLY_DEFAULT as JASON_SS_EARLY,
    JASON_SS_DELAYED_DEFAULT as JASON_SS_DELAYED,
    JUSTIN_SPOUSAL_ANNUAL, JUSTIN_SPOUSAL_AGE, CURRENT_YEAR,
    resolve_ss_benefits, resolve_ss_claim_ages,
    _fv, _fv_annuity, _fv_annuity_monthly, _rmd, pension_for_age, rmd_start_age,
    _split_life_events, _post_retirement_year_effects, _post_retirement_asset_sale_events,
    justin_years_to_retire_for, justin_gap_income_inputs, justin_gap_income_for_year,
    SECOND_EARNER_NET_OF_TAX_FACTOR,
    two_age_spending_need_fn, two_age_pension_for_year, two_age_still_working_income_inputs,
    spending_band_multiplier,
)
from annual_engine import (AccountState, DEFAULT_ORDER, ROTH_FIRST_ORDER, marginal_bracket_tax_model, no_tax_model,
                           simulate_conversion, simulate_withdrawal_year)
from timeline_engine import build_cumulative_inflation, build_timeline, build_two_person_timeline, healthcare_for_age
from annual_inputs import build_annual_income_inputs
# Module-level, not lazy/per-call — _pretax_marginal_tax_rate below is
# called once per simulated year per trial (up to ~40 years x 1000 trials
# per Monte Carlo/SWR request), so a per-call `from X import Y` measurably
# slowed the whole suite (112s -> 164s) the first time this was wired in
# as a lazy import matching projection_engine.py's own pattern. No import
# cycle here (retirement_tools_engine imports FROM projection_engine, not
# from this module), so there's no reason for it to be lazy in this file.
from retirement_tools_engine import marginal_rate as _marginal_rate, STD_DEDUCTION_MFJ_2026 as _STD_DEDUCTION, irmaa_tier as _irmaa_tier

# Historical return parameters (annual, nominal)
EQUITY_MEAN   = 0.09    # ~9% long-run US equity (conservative)
EQUITY_STD    = 0.17    # ~17% std dev
BOND_MEAN     = 0.04
BOND_STD      = 0.06
EQUITY_WEIGHT = 0.80    # 80/20 portfolio assumption
BOND_WEIGHT   = 0.20

# Blended portfolio stats — targets ~7% mean to match planning assumptions
PORT_MEAN = 0.07
PORT_STD  = math.sqrt((EQUITY_WEIGHT * EQUITY_STD)**2 + (BOND_WEIGHT * BOND_STD)**2)

# Stress scenarios: list of (year_offset, return_override)
# year_offset 0 = first year of retirement
SCENARIOS = {
    "crash_2008": {
        "label": "2008 Market Crash",
        "description": "Year 1 down 37%, Year 2 down 5%, recovery follows",
        "overrides": {0: -0.37, 1: -0.05, 2: 0.265, 3: 0.15, 4: 0.02},
        "inflation_mult": 1.0,
    },
    "stagflation_1970s": {
        "label": "1970s Stagflation",
        "description": "10 years of 2% real returns with 8% inflation",
        "overrides": {i: 0.02 for i in range(10)},
        "inflation_mult": 4.0,
    },
    "lost_decade": {
        "label": "Lost Decade",
        "description": "10 years flat nominal returns (Japan/2000s), then recovery",
        "overrides": {i: 0.00 for i in range(10)},
        "inflation_mult": 1.0,
    },
    "early_sequence": {
        "label": "Early Retirement Sequence Risk",
        "description": "Worst 5 years land at retirement — down 30%, 18%, 12%, 25%, 8% — then recovery",
        "overrides": {0: -0.30, 1: -0.18, 2: -0.12, 3: -0.25, 4: -0.08, 5: 0.26, 6: 0.18, 7: 0.15},
        "inflation_mult": 1.0,
    },
    "bridge_job_loss": {
        "label": "Bridge Job Loss at Year 2",
        # This literal string is a template default only -- both
        # consumers (single-axis and two-age run_stress_tests) always
        # override it with a description computed from the household's
        # actual ret_age/bridge duration before display (follow-up
        # audit, 2026-09-14: this fixed text was stale for every ret_age
        # under the 2026-09-13 `65 - ret_age` bridge-duration formula).
        "description": "Bridge job ends 2 years earlier than the base plan's own bridge duration",
        "overrides": {},
        "inflation_mult": 1.0,
        "bridge_years_override": 2,
    },
    "ss_reduction": {
        "label": "Social Security Cut 25%",
        "description": "SS benefits reduced to 75% of projected — reflects projected 2033 shortfall",
        "overrides": {},
        "inflation_mult": 1.0,
        "ss_reduction": 0.25,
    },
}


def _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, rmd, state_tax_rate=0.0, gross_income=0.0):
    """Same estimate run_retirement_projection's own withdrawal waterfall
    already uses for a year's pretax withdrawal — the current MFJ bracket
    table plus the household's state rate, applied to guaranteed income
    (pension + 85%-taxable SS) plus this year's RMD. Shared here so every
    withdrawal loop in this file prices a pretax dollar the same way
    run_retirement_projection does, instead of each one either inventing
    its own flat approximation or (until this fix) treating pretax
    withdrawals as tax-free entirely (external audit 2026-09-07 — Monte
    Carlo/Stress Tests/SWR did the latter).

    gross_income (2026-09-08, Roth Conversion two-age follow-up, second
    pass): optional additional ordinary taxable income -- a still-
    working spouse's gross wages/bonus/RSU -- to fold into the marginal-
    rate estimate. Defaults to 0, so every existing call site (single-
    axis and every other two-age consumer, none of which model working
    income as taxable) is completely unaffected. A household's real
    marginal bracket for a given year's own pretax draw must reflect
    ALL of that year's ordinary income, not just guaranteed income/RMD —
    otherwise a household with substantial working income would price
    its own withdrawal at an artificially low rate the same year its
    Roth Conversion bracket-capacity math already correctly counts that
    income."""
    taxable_income_est = max(0, year_pen + (year_jss + year_uss) * 0.85 + rmd + gross_income - _STD_DEDUCTION)
    return min(0.90, _marginal_rate(taxable_income_est) + max(0, state_tax_rate or 0))


def _grossed_up_draw(remaining_need, bucket_balance, tax_rate):
    """Draw from a taxed bucket so its AFTER-TAX proceeds (not the gross
    withdrawal) cover remaining_need — the pattern already established in
    run_retirement_projection's waterfall and reused piecemeal elsewhere
    in this file. Returns (new_bucket_balance, tax_paid, new_remaining_need).
    tax_rate == 0 degenerates to a plain untaxed draw."""
    if tax_rate <= 0:
        draw = min(remaining_need, bucket_balance)
        return bucket_balance - draw, 0.0, remaining_need - draw
    gross = remaining_need / (1 - tax_rate)
    draw  = min(gross, bucket_balance)
    tax   = draw * tax_rate
    return bucket_balance - draw, tax, remaining_need - (draw - tax)


def _swr_year_step(pretax, roth, taxable, hsa, portfolio_draw, event_cash, event_monthly,
                    rmd, pretax_tax_rate):
    """SWR's own per-year withdrawal step, extracted (consolidation
    follow-up, 2026-09-07, item 3) so it can be parity-tested against
    annual_engine.simulate_withdrawal_year across randomized cases,
    rather than only asserted correct by inspection. Kept as its own
    fast, allocation-free implementation — the same measured performance
    reason as _ordered_draw/_optimal_draw: this loop runs the withdrawal
    step up to ~32x more often than any other consumer (binary search x
    1000 trials x ~40yrs), where the shared engine's per-year dataclass/
    dict allocations stop being free (documented in
    CALCULATION_CONTRACT.md's run_swr_analysis exception).

    Note SWR's own material assumption (CALCULATION_CONTRACT.md 3.5):
    `portfolio_draw` is drawn from the portfolio ON TOP OF guaranteed
    income, which this function never subtracts — SWR answers "how much
    can I safely withdraw from the portfolio alone," a different
    question from every other consumer's "given my itemized spending
    need, do I survive." Guaranteed income only enters this step
    indirectly, via the caller-supplied `pretax_tax_rate` (priced against
    the household's real bracket, which includes guaranteed income).

    Draw order (taxable, pretax, hsa, roth) matches
    annual_engine.DEFAULT_ORDER exactly. Returns (pretax, roth, taxable,
    hsa, remaining) — remaining > 0 means unmet need this year."""
    taxable += event_cash
    remaining = max(0, portfolio_draw - event_monthly) + max(0, -taxable)
    taxable = max(0, taxable) + max(0, event_monthly - portfolio_draw)

    if rmd > 0:
        actual_rmd = min(rmd, pretax)
        pretax -= actual_rmd
        rmd_tax = actual_rmd * pretax_tax_rate
        after_tax_rmd = actual_rmd - rmd_tax
        if after_tax_rmd <= remaining:
            remaining -= after_tax_rmd
        else:
            taxable += after_tax_rmd - remaining
            remaining = 0

    if remaining > 0 and taxable > 0:
        draw = min(remaining, taxable); taxable -= draw; remaining -= draw
    # Previously gated on `rmd == 0`, blocking any further pretax
    # withdrawal for the rest of the plan once RMD age was reached —
    # external audit 2026-09-06, same bug as
    # projection_engine.py/_run_single (see their comments). Grossed up
    # for tax like the RMD above — this whole loop used to treat every
    # pretax withdrawal as tax-free (external audit 2026-09-07, same
    # root cause as _run_single).
    if remaining > 0 and pretax > 0:
        pretax, _tax, remaining = _grossed_up_draw(remaining, pretax, pretax_tax_rate)
    if remaining > 0 and hsa > 0:
        draw = min(remaining, hsa); hsa -= draw; remaining -= draw
    if remaining > 0 and roth > 0:
        draw = min(remaining, roth); roth -= draw; remaining -= draw

    return pretax, roth, taxable, hsa, remaining


def _run_single(
    pretax_start, roth_start, taxable_start, hsa_start,
    ret_age, jason_age, justin_age,
    pension_annual, jason_ss_annual, jason_ss_age,
    income_at_ret, inflation, post_ret,
    annual_returns: List[float],
    inflation_mults: List[float] = None,
    phase_inputs: dict = None,
    post_life_events: List[Dict] = None,
    justin_ss_annual: float = JUSTIN_SPOUSAL_ANNUAL,
    justin_ss_age: float = JUSTIN_SPOUSAL_AGE,
    retirement_end_age: int = 99,
    state_tax_rate: float = 0.0,
    justin_gap_years: int = 0,
    justin_gap_income_at_start: float = 0.0,
    salary_growth_pct: float = 0.0,
    proportional: bool = False,
    inputs: dict = None,
) -> Tuple[bool, List[float], List[float]]:
    """
    Run a single retirement simulation.
    Returns success through the configured horizon and annual bucket balances.

    post_life_events: withdrawal-phase life events already classified by
    _split_life_events() (i.e. only the "post" half) — the caller derives
    these once outside the N-run Monte Carlo loop rather than re-splitting
    life_events on every single simulated run. Defaults to None/no-op so
    every existing call site is unaffected.

    state_tax_rate: added on top of the estimated federal marginal rate
    for pretax withdrawals — every draw here used to move money between
    buckets with NO tax modeling at all, as if every dollar (RMDs
    included) were tax-free, unlike run_retirement_projection's own
    waterfall (external audit 2026-09-07, reproduced: $1M IRA / $100K
    spend / 1yr / 0% growth ended at $900,000 here vs. the deterministic
    projection's correctly-taxed $888,889). Now uses
    annual_engine.simulate_withdrawal_year — the same shared engine
    run_retirement_projection's waterfall uses — via
    marginal_bracket_tax_model, priced with the module-level
    _pretax_marginal_tax_rate helper. Defaults to 0.0 (added federal-only
    if a caller doesn't pass a state rate) so this is purely additive for
    existing callers.

    justin_ss_annual/justin_ss_age: default to the module-level fallback
    constants (both 0) only for backward compatibility with any caller that
    doesn't pass real values — run_monte_carlo/run_stress_tests now always
    pass the actual configured Settings values (see their own docstrings);
    previously these were silently hardcoded to the JUSTIN_SPOUSAL_ANNUAL/
    JUSTIN_SPOUSAL_AGE fallback constants (both 0) regardless of what was
    actually configured in Settings, so spousal Social Security never
    showed up in Monte Carlo/Historical Stress at all (external audit
    2026-09-06).

    `survived` (the first tuple element) now also requires that no
    simulated year came up short on funding its spending need — previously
    it only checked whether the final balance was positive, so a run that
    silently rationed spending down to whatever a blocked withdrawal step
    allowed (see the RMD-gate fix below) could still be counted a
    "success" (external audit 2026-09-06, same root cause as
    projection_engine.py's on_track fix).

    justin_gap_years/justin_gap_income_at_start/salary_growth_pct
    (2026-09-08, CALCULATION_CONTRACT.md section 13, backlog item 1):
    from projection_engine.justin_gap_income_inputs() — the caller
    (run_monte_carlo/run_stress_tests) computes these once outside the
    N-run loop, same precedent as pension_annual/income_at_ret above.
    All default to 0, so an existing caller that never touches this
    feature sees no change.

    inputs (2026-09-14, CALCULATION_CONTRACT.md section 86): the raw
    household inputs dict, used for spending_band_multiplier's
    go-go/slow-go/no-go lookup AND (section 91) guardrails_enabled/
    guardrails_band_pct/guardrails_adjustment_pct -- see
    _apply_guardrails below. Optional/None-default like every field
    above -- an empty dict makes the multiplier a no-op (1.0) for every
    existing caller/test that doesn't pass it.
    """
    # `timeline` is the single shared source of effective_start_age,
    # retirement_year, end_age/retire_yrs, and age-gap arithmetic —
    # extracted into timeline_engine.py (2026-09-07 consolidation
    # follow-up) after the third independent review found this exact
    # computation duplicated (and, until an earlier fix, WRONG in this
    # copy specifically) across every withdrawal-phase consumer. Mirrors
    # run_retirement_projection's own convention exactly: `ret_age`
    # itself is left untouched below for genuinely age-55-specific
    # POLICY (the bridge-job/kids-at-home branch) — that's a selection,
    # not a timeline, same precedent as pension_annual using raw ret_age
    # via the caller's pension_for_age.
    timeline = build_timeline(jason_age, justin_age, ret_age, retirement_end_age)
    withdrawal_start_age = timeline.effective_start_age
    retire_yrs = timeline.retire_yrs
    retirement_year = timeline.retirement_year

    pretax  = pretax_start
    roth    = roth_start
    taxable = taxable_start
    hsa     = hsa_start

    balances       = []
    pretax_bals    = []
    roth_bals      = []
    taxable_bals   = []
    _rmd_start     = rmd_start_age(jason_age)
    any_unmet_need = False

    # A true cumulative inflation index (timeline_engine.build_cumulative_
    # inflation) — cum_inflation[k] is the accumulated price-growth factor
    # from the start of retirement through the start of year k
    # (cum_inflation[0] == 1.0, today's dollars). Every inflated figure
    # below used to be computed as (1 + eff_inf)**yr — using THIS year's
    # inflation_mult (which some stress scenarios, e.g. stagflation_1970s,
    # deliberately change partway through the horizon) raised to the
    # power of ALL elapsed years. That retroactively re-derives the
    # entire price history from whatever rate happens to be in effect
    # this year, instead of accumulating it — a rate that drops next year
    # doesn't just slow future growth, it silently erases the compounding
    # already "banked" from earlier, higher-inflation years (external
    # audit 2026-09-07, reproduced: spending step from $100,000 to
    # $112,000 to $106,090 as inflation eased, an actual DECREASE in
    # nominal spending need that should never happen just because the
    # inflation *rate* slowed). Reduces to the exact original
    # (1+inflation)**yr whenever inf_mult is constant across the whole
    # horizon — true for every stress scenario except stagflation_1970s
    # and for ordinary Monte Carlo, so this is a zero-behavior-change fix
    # for the overwhelming majority of runs.
    cum_inflation = build_cumulative_inflation(inflation, retire_yrs, inflation_mults)

    # Dynamic spending guardrails (2026-09-14, Guyton-Klinger style,
    # opt-in via guardrails_enabled -- see db.py's migration comment).
    # _guardrail_mult starts at 1.0 (no-op) and is updated permanently
    # (compounding with any earlier cuts/raises) whenever a year's
    # withdrawal rate strays outside the band around the FIRST
    # retirement year's own rate -- a real retiree's guardrail decision
    # sticks going forward, it isn't re-evaluated fresh every year
    # against a moving target. Disabled (the default), this returns
    # spend_mult completely unchanged for every existing caller/test.
    _guardrails_enabled = bool((inputs or {}).get("guardrails_enabled"))
    _guardrails_band_pct = (inputs or {}).get("guardrails_band_pct") or 20
    _guardrails_adjustment_pct = (inputs or {}).get("guardrails_adjustment_pct") or 10
    _guardrail_mult = 1.0
    _guardrail_initial_wr = None

    def _apply_guardrails(spend_mult, current_balance):
        """Scales ONLY the discretionary base-spending multiplier --
        never healthcare/kids/bridge income -- same "only the base
        term" convention as spending_band_multiplier just above.
        current_balance is this year's OPENING portfolio balance
        (last year's closing balance), before this year's withdrawal."""
        nonlocal _guardrail_mult, _guardrail_initial_wr
        if not _guardrails_enabled:
            return spend_mult
        projected = income_at_ret * cum_inf * spend_mult * _guardrail_mult
        if _guardrail_initial_wr is None:
            _guardrail_initial_wr = (projected / current_balance) if current_balance > 0 else 0
        elif current_balance > 0 and _guardrail_initial_wr > 0:
            current_wr = projected / current_balance
            if current_wr > _guardrail_initial_wr * (1 + _guardrails_band_pct / 100):
                _guardrail_mult *= (1 - _guardrails_adjustment_pct / 100)
            elif current_wr < _guardrail_initial_wr * (1 - _guardrails_band_pct / 100):
                _guardrail_mult *= (1 + _guardrails_adjustment_pct / 100)
        return spend_mult * _guardrail_mult

    for yr in range(retire_yrs):
        age      = timeline.age(yr)
        ret      = annual_returns[yr] if yr < len(annual_returns) else random.gauss(post_ret, PORT_STD)
        inf_mult = inflation_mults[yr] if inflation_mults and yr < len(inflation_mults) else 1.0
        eff_inf  = inflation * inf_mult
        cum_inf  = cum_inflation[yr]

        # healthcare_pre/healthcare_post used to only get read out of
        # phase_inputs inside the `ret_age == 55` branch below, so every
        # other retirement age (56, 57, 58...) silently modeled $0
        # healthcare cost for the entire retirement -- an in-between-age
        # gap in the same family as the ones already fixed elsewhere in
        # this codebase (see CLAUDE.md). Read unconditionally here instead;
        # the age-55 branch below still owns the bridge-job/kids-at-home
        # phasing, but no longer needs its own separate hc_pre/hc_post
        # copies since it can just reuse these.
        healthcare_pre  = (phase_inputs or {}).get("healthcare_pre", 0) * ((1 + inflation) ** max(0, withdrawal_start_age - jason_age))
        healthcare_post = (phase_inputs or {}).get("healthcare_post", 0) * ((1 + inflation) ** max(0, withdrawal_start_age - jason_age))
        # hc_this_year is only meaningful inside the ret_age==55 bridge/kids
        # branch below (which overwrites it); the non-55 path uses
        # income.healthcare from the shared builder instead. Left unset here
        # on purpose -- don't reintroduce the unconditional healthcare_for_age
        # call this hot loop (N=1000 Monte Carlo trials x retire_yrs) used to
        # pay for on every non-55 iteration with no observable effect.

        # Shared annual-input builder (consolidation, 2026-09-07): Social
        # Security (COLA'd from each spouse's own claim age, including
        # the pre-loop-start leg) and signed life-event offsets,
        # generalized from this exact function's own formulas below into
        # annual_inputs.py so run_retirement_projection and every other
        # consumer share it instead of five independent copies. Healthcare
        # is consolidated too, EXCEPT inside the ret_age==55 bridge/kids
        # branch just below, which is a genuinely different, deliberate
        # policy this consolidation preserves rather than erasing.
        income = build_annual_income_inputs(
            timeline, yr, cum_inflation, inflation,
            healthcare_pre_at_start=healthcare_pre, healthcare_post_at_start=healthcare_post,
            jason_ss_annual=jason_ss_annual, jason_ss_age=jason_ss_age,
            justin_ss_annual=justin_ss_annual, justin_ss_age=justin_ss_age,
            post_life_events=post_life_events, post_retirement_year_effects=_post_retirement_year_effects,
            justin_gap_years=justin_gap_years, justin_gap_income_at_start=justin_gap_income_at_start,
            salary_growth_pct=salary_growth_pct,
        )

        if phase_inputs and ret_age < 65:
            # Bridge duration (2026-09-13): computed to Medicare
            # eligibility (65) from the selected retirement age, no
            # longer the fixed phase_inputs["bridge_years"] input --
            # bridge income is a bridge to Medicare, so it should apply
            # for however long that actually takes, at whatever age
            # someone retires (previously gated to exactly ret_age==55
            # with a fixed duration that didn't even reach 65 from 55).
            # bridge_years_override is a transient, non-persisted cap
            # run_stress_tests' bridge_job_loss scenario sets to end the
            # bridge early.
            # Anchored to withdrawal_start_age (timeline.effective_start_age),
            # not the raw selected ret_age (audit finding, 2026-09-14, P1,
            # mirrors run_retirement_projection's own identical fix) -- a
            # stale/past ret_age selection would otherwise extend
            # bridge-active treatment (zeroed healthcare, bridge income)
            # past the household's real current age, into years they're
            # already Medicare-eligible. Reduces to the original formula
            # whenever ret_age >= jason_age.
            bridge_years = max(0, 65 - withdrawal_start_age)
            if phase_inputs.get("bridge_years_override") is not None:
                bridge_years = min(bridge_years, phase_inputs["bridge_years_override"])
            # kids-at-home stays gated to exactly age 55 (unchanged) --
            # only bridge income widened to any pre-65 retirement age.
            kids_years    = phase_inputs.get("kids_years", 0) if ret_age == 55 else 0
            kids_cost     = phase_inputs.get("kids_annual_cost", 0) * ((1 + inflation) ** max(0, withdrawal_start_age - jason_age))
            bridge_income = phase_inputs.get("bridge_income", 0) * ((1 + inflation) ** max(0, withdrawal_start_age - jason_age))
            hc_kids       = phase_inputs.get("healthcare_kids", 0) * ((1 + inflation) ** max(0, withdrawal_start_age - jason_age))
            # No actual bridge job configured -- don't treat a household
            # retiring before 65 as bridge-active just because the
            # computed duration is nonzero (that would wrongly zero out
            # healthcare for years 55-64 for anyone without a bridge job).
            if bridge_income <= 0:
                bridge_years = 0
            # Age-banded spending curve (2026-09-14, section 86): scales
            # only the base income term below, not healthcare/kids/bridge.
            # Guardrails (opt-in) layer on top of that same base term.
            _spend_mult = _apply_guardrails(spending_band_multiplier(age, inputs or {}), pretax + roth + taxable + hsa)
            if yr < bridge_years:
                hc_this_year = 0
                # Single-age bridge-surplus fix (2026-09-10, sibling to
                # the two-age fix -- CALCULATION_CONTRACT.md section 76):
                # year_need no longer nets bridge income at all. The old
                # `max(0, target - bridge)` clamp discarded any bridge
                # surplus before simulate_withdrawal_year below ever saw
                # it -- not withdrawn, not saved, not reported. bridge_
                # this_year now joins `fixed` (guaranteed_income) just
                # like pension/SS, reusing simulate_withdrawal_year's own
                # existing surplus-sweep behavior instead of a new,
                # bridge-specific adjustment.
                year_need = income_at_ret*cum_inf*_spend_mult + kids_cost*cum_inf
                bridge_this_year = bridge_income * cum_inf
            elif yr < kids_years and age < 65:
                hc_this_year = hc_kids
                year_need = income_at_ret*cum_inf*_spend_mult + kids_cost*cum_inf + hc_kids*cum_inf
                bridge_this_year = 0.0
            elif age < 65:
                hc_this_year = healthcare_pre
                year_need = income_at_ret*cum_inf*_spend_mult + healthcare_pre*cum_inf
                bridge_this_year = 0.0
            else:
                hc_this_year = healthcare_post
                year_need = income_at_ret*cum_inf*_spend_mult + healthcare_post*cum_inf
                bridge_this_year = 0.0
        else:
            _spend_mult = _apply_guardrails(spending_band_multiplier(age, inputs or {}), pretax + roth + taxable + hsa)
            year_need = income_at_ret * cum_inf * _spend_mult + income.healthcare
            bridge_this_year = 0.0

        # Life events active in the withdrawal phase — computed above via
        # the shared builder (same _post_retirement_year_effects call
        # this function used inline before).
        calendar_year = retirement_year + yr
        life_event_cash, life_event_monthly = income.life_event_cash, income.life_event_monthly
        year_need -= life_event_monthly

        # Second-earner gap income (2026-09-08, CALCULATION_CONTRACT.md
        # section 13, backlog item 1) — computed by the shared builder
        # above from the justin_gap_years/justin_gap_income_at_start
        # params this function's own callers pass in. 0 by default, so
        # an existing caller that never touches this feature sees no
        # change.
        year_need -= income.justin_gap_income

        # SS COLA — computed above via the shared builder (same formula
        # this function's own comment/history documents: COLA relative to
        # each person's OWN claim year, cumulative-inflation-accurate
        # under variable per-trial inflation_mults, with the pre-loop-
        # start leg for a claim that already happened before
        # effective_start_age).
        year_pen  = pension_annual  # frozen pension, no COLA
        year_jss  = income.jason_ss
        year_uss  = income.justin_ss
        # bridge_this_year joins guaranteed income here, like pension/SS
        # -- see the bridge-active branch above (CALCULATION_CONTRACT.md
        # section 76).
        fixed     = year_pen + year_jss + year_uss + bridge_this_year

        # RMD (proportional=proportional threaded to the withdrawal step
        # just below)
        rmd = _rmd(pretax, age, _rmd_start)
        pretax_tax_rate = _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, rmd, state_tax_rate)

        # Shared withdrawal-phase step (annual_engine.simulate_withdrawal_year)
        # — same RMD -> taxable -> grossed-up pretax -> HSA -> Roth order,
        # growth applied last, as run_retirement_projection's waterfall.
        # Further pretax withdrawal used to be gated on `rmd == 0`, blocking
        # any additional draw for the rest of the plan once RMD age was
        # reached even with plenty of pretax balance and a large unmet
        # need left — external audit 2026-09-06, same bug as
        # projection_engine.py's withdrawal waterfall (see its comment).
        # RMD tax and further pretax draws used to be entirely untaxed here,
        # unlike run_retirement_projection's own waterfall (external audit
        # 2026-09-07) — both fixes now live once, in the shared engine.
        year_result = simulate_withdrawal_year(
            opening=AccountState(pretax=pretax, roth=roth, taxable=taxable, hsa=hsa),
            spending_need=year_need,
            guaranteed_income=fixed,
            life_event_cash=life_event_cash,
            rmd_amount=rmd,
            tax_model=marginal_bracket_tax_model(pretax_rate=pretax_tax_rate, taxable_rate=0.0),
            growth_rate=ret,
            order=DEFAULT_ORDER,
            proportional=proportional,
        )
        if year_result.unmet_need > 0:
            any_unmet_need = True

        pretax  = year_result.closing.pretax
        roth    = year_result.closing.roth
        taxable = year_result.closing.taxable
        hsa     = year_result.closing.hsa

        total = pretax + roth + taxable + hsa
        balances.append(round(total))
        pretax_bals.append(round(pretax))
        roth_bals.append(round(roth))
        taxable_bals.append(round(taxable))

    survived = (balances[-1] > 0 if balances else False) and not any_unmet_need
    return survived, balances, pretax_bals, roth_bals, taxable_bals


def _run_single_two_age(
    pretax_start, roth_start, taxable_start, hsa_start,
    timeline, inputs,
    pension_annual, jason_ss_annual, jason_ss_age,
    income_today, inflation, post_ret,
    annual_returns: List[float],
    post_life_events: List[Dict] = None,
    justin_ss_annual: float = JUSTIN_SPOUSAL_ANNUAL,
    justin_ss_age: float = JUSTIN_SPOUSAL_AGE,
    state_tax_rate: float = 0.0,
    salary_growth_pct: float = 0.0,
    inflation_mults: List[float] = None,
) -> Tuple[bool, List[float], List[float], List[float], List[float]]:
    """Two-age analog of _run_single -- one simulated trial (Monte
    Carlo) or one deterministic scenario (Stress Tests) across a
    TwoPersonTimeline's phase2 (one retired, one still working)/phase3
    (both retired) span, instead of _run_single's single-phase
    withdrawal_start_age loop.

    Explicit instruction (CALCULATION_CONTRACT.md section 22): reuse
    shared calculation helpers, avoid copying another independent set
    of income/pension/bridge/contribution formulas. This function calls
    the SAME three module-level helpers
    run_two_dimensional_retirement_projection itself uses --
    two_age_spending_need_fn (income/healthcare/bridge/kids),
    two_age_pension_for_year, two_age_still_working_income_inputs (with
    justin_gap_income_for_year for the per-year lookup) -- rather than
    re-deriving any of that math here. Contribution/RSU/asset-sale/
    life-event/surplus-allocation accumulation-phase formulas aren't
    reused OR duplicated at all: the caller (run_monte_carlo/
    run_stress_tests) gets the starting bucket balances by calling
    run_two_dimensional_retirement_projection once and reading its
    pretax_at_phase2_start/roth_at_phase2_start/etc. fields, the exact
    same pattern the existing single-axis _run_single's own callers
    already use against run_retirement_projection.

    `timeline` is built ONCE by the caller (build_two_person_timeline)
    and passed in, rather than rebuilt inside this function on every
    one of N=1000 trials -- _run_single's own single-axis Timeline IS
    rebuilt on every call; passing a pre-built TwoPersonTimeline here
    instead is a deliberate efficiency improvement, not required for
    correctness.

    inflation_mults (independent review, 2026-09-08, "Incomplete scope"
    finding, CALCULATION_CONTRACT.md section 23): per-loop-year
    inflation multiplier list, same convention every other consumer's
    stress-scenario inflation handling already uses -- passed straight
    through to two_age_spending_need_fn, and used here for Social
    Security's own COLA so both stay consistent with each other during
    a variable-inflation scenario like stagflation_1970s. Defaults to
    None (flat `inflation` every year), under which this reduces to the
    exact same formulas as before -- run_two_dimensional_retirement_
    projection's own behavior and this function's non-stagflation
    callers are unaffected. annual_returns (varying RETURNS, the actual
    point of Monte Carlo/Stress) is independently supported regardless,
    including adverse sequences during phase2 or spanning the
    phase2->phase3 boundary."""
    retire_yrs = timeline.retire_yrs
    jason_effective_start_age = timeline.jason_effective_start_age

    pretax, roth, taxable, hsa = pretax_start, roth_start, taxable_start, hsa_start
    balances, pretax_bals, roth_bals, taxable_bals = [], [], [], []
    _rmd_start = rmd_start_age(timeline.jason_age)
    any_unmet_need = False

    need_for_year = two_age_spending_need_fn(inputs, income_today, inflation, timeline, inflation_mults)
    phase2_duration_years, still_working_income_at_start = two_age_still_working_income_inputs(
        inputs, timeline, salary_growth_pct)
    # Same cum_inflation[yr] accumulation two_age_spending_need_fn builds
    # internally (phase2-anchored) -- Social Security's own COLA uses it
    # too so both stay consistent with each other during a variable-rate
    # scenario, rather than SS silently keeping the flat pre-stagflation
    # formula while spending need doesn't. SS COLA is relative to each
    # spouse's own CLAIM age, not phase2_start, so it needs rebasing the
    # same way two_age_spending_need_fn's bridge branch rebases to
    # jason_effective_start_age: `offset` is the loop-relative yr-index
    # at which that spouse's claim age falls (negative/zero if already
    # claiming before the loop starts, in which case the already-elapsed
    # gap compounds at the flat `inflation` rate -- consistent with
    # Timeline.pre_start_cola's identical convention for the single-axis
    # case -- and the variable curve only applies from yr=0 onward).
    phase2_start_age = timeline.age(0)
    cum_inflation = build_cumulative_inflation(inflation, retire_yrs, inflation_mults)

    def _cola(annual_amount, offset, yr):
        if annual_amount <= 0:
            return 0.0
        if offset <= 0:
            return annual_amount * ((1 + inflation) ** (-offset)) * cum_inflation[yr]
        return annual_amount * cum_inflation[yr] / cum_inflation[offset]

    jason_ss_offset  = jason_ss_age  - phase2_start_age
    justin_ss_offset = justin_ss_age - phase2_start_age + timeline.age_gap

    for yr in range(retire_yrs):
        age = timeline.age(yr)
        ret = annual_returns[yr] if yr < len(annual_returns) else random.gauss(post_ret, PORT_STD)
        justin_age_this_year = timeline.justin_age_at(age)
        calendar_year = timeline.calendar_year(yr)

        year_need, healthcare_inflated, bridge_income_this_year = need_for_year(age, yr)

        life_event_cash, life_event_monthly = _post_retirement_year_effects(post_life_events or [], calendar_year)
        year_need -= life_event_monthly

        still_working_income_this_year = justin_gap_income_for_year(
            yr, phase2_duration_years, still_working_income_at_start, salary_growth_pct)
        year_need -= still_working_income_this_year

        year_pen = two_age_pension_for_year(pension_annual, age, jason_effective_start_age,
                                             pension_stop_age=inputs.get("_pension_stop_age"))
        year_jss = _cola(jason_ss_annual, jason_ss_offset, yr) if age >= jason_ss_age else 0.0
        year_uss = _cola(justin_ss_annual, justin_ss_offset, yr) if justin_age_this_year >= justin_ss_age else 0.0
        # Two-age bridge-surplus fix (2026-09-10): same fix as every
        # other two_age_spending_need_fn caller -- bridge income above
        # spending used to vanish entirely (year_need's own clamp
        # discarded it, and this Monte Carlo/Stress Tests trial loop
        # discarded the returned value on top of that). Now flows into
        # `fixed` (guaranteed_income) like pension/SS.
        fixed = year_pen + year_jss + year_uss + bridge_income_this_year

        rmd = _rmd(pretax, age, _rmd_start)
        pretax_tax_rate = _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, rmd, state_tax_rate)

        year_result = simulate_withdrawal_year(
            opening=AccountState(pretax=pretax, roth=roth, taxable=taxable, hsa=hsa),
            spending_need=year_need,
            guaranteed_income=fixed,
            life_event_cash=life_event_cash,
            rmd_amount=rmd,
            tax_model=marginal_bracket_tax_model(pretax_rate=pretax_tax_rate, taxable_rate=0.0),
            growth_rate=ret,
            order=DEFAULT_ORDER,
            proportional=inputs.get("withdrawal_strategy") == "proportional",
        )
        if year_result.unmet_need > 0:
            any_unmet_need = True

        pretax  = year_result.closing.pretax
        roth    = year_result.closing.roth
        taxable = year_result.closing.taxable
        hsa     = year_result.closing.hsa

        total = pretax + roth + taxable + hsa
        balances.append(round(total))
        pretax_bals.append(round(pretax))
        roth_bals.append(round(roth))
        taxable_bals.append(round(taxable))

    # Matches run_two_dimensional_retirement_projection's own on_track
    # definition exactly: not any(unmet_need > 0). A trial that funds
    # every single year in full but ends at exactly $0 -- the money
    # lasted precisely as long as the plan needed it to -- is a real
    # success, not a failure; requiring balances[-1] > 0 on top of
    # "every year funded" double-counted the same condition and reported
    # 0% success for a plan the deterministic Projection itself calls
    # on_track (independent review, 2026-09-08, P2 -- reproduced: $80,000
    # available, $80,000 spend, one year, 0% return -- Projection
    # on_track=True, unmet_need=0 every year, but this formula's stray
    # `balances[-1] > 0` failed the trial anyway on the exact-zero ending
    # balance). _run_single's own single-axis formula has the identical
    # property (same `> 0` check) -- left unchanged here since that's
    # existing behavior for every other consumer, out of scope for this
    # two-age branch; see CALCULATION_CONTRACT.md section 23 for the note
    # to revisit it separately.
    survived = not any_unmet_need
    return survived, balances, pretax_bals, roth_bals, taxable_bals


def _swr_success_rate_two_age(
    annual_withdrawal_today, pretax_start, roth_start, taxable_start, hsa_start,
    timeline, inputs, pension_annual, jason_ss_annual, jason_ss_age,
    justin_ss_annual, justin_ss_age, inflation, all_returns, post_events,
    retirement_year, salary_growth_pct, state_tax_rate,
) -> float:
    """Two-age SWR's own per-withdrawal success rate -- the two-age
    analog of run_swr_analysis's local success_at_withdrawal closure,
    but a real, independently-callable module-level function (matching
    _run_single_two_age's own precedent) so the search itself can be
    tested directly, not just inferred from the converged result
    (CALCULATION_CONTRACT.md section 25/26, explicit instruction:
    "Independently test the search itself").

    Reuses the exact same allocation-free primitives the single-axis
    version's own documented performance exception already established
    -- _swr_year_step, _pretax_marginal_tax_rate, _rmd/rmd_start_age,
    _post_retirement_year_effects, justin_gap_income_for_year -- plus
    the two-age-specific two_age_pension_for_year (gates pension to
    Jason's own retirement) and two_age_still_working_income_inputs
    (the still-working spouse's phase2 income, symmetric to whichever
    spouse is later_retiree). No new performance exception: these are
    the same primitives, just fed two-age inputs.

    Per section 25's contract, guaranteed income (pension/SS) is NOT
    folded into event_monthly and has no direct effect on how much a
    trial can withdraw from the portfolio -- it only affects the tax
    rate used for pretax withdrawals, exactly the existing single-axis
    behavior. Only the still-working spouse's phase2 income gets folded
    into event_monthly, the same treatment the existing gap-income
    offset already receives.

    Returns the fraction of all_returns trials (already pre-generated
    by the caller, same reproducible-seed pattern the single-axis
    version uses) that fund every single loop year in full."""
    retire_yrs = timeline.retire_yrs
    jason_effective_start_age = timeline.jason_effective_start_age
    _rmd_start = rmd_start_age(timeline.jason_age)
    phase2_duration_years, still_working_income_at_start = two_age_still_working_income_inputs(
        inputs, timeline, salary_growth_pct)

    successes = 0
    for returns in all_returns:
        pretax, roth, taxable, hsa = pretax_start, roth_start, taxable_start, hsa_start
        survived = True
        for yr in range(retire_yrs):
            age = timeline.age(yr)
            ret = returns[yr]
            justin_age_this_year = timeline.justin_age_at(age)

            year_pen = two_age_pension_for_year(pension_annual, age, jason_effective_start_age)
            year_jss = jason_ss_annual * ((1 + inflation) ** max(0, age - jason_ss_age)) if age >= jason_ss_age else 0.0
            year_uss = (justin_ss_annual * ((1 + inflation) ** max(0, justin_age_this_year - justin_ss_age))
                        if justin_age_this_year >= justin_ss_age else 0.0)

            portfolio_draw = annual_withdrawal_today * ((1 + inflation) ** yr)

            rmd = _rmd(pretax, age, _rmd_start)
            event_cash, event_monthly = _post_retirement_year_effects(post_events, retirement_year + yr)
            still_working_income_this_year = justin_gap_income_for_year(
                yr, phase2_duration_years, still_working_income_at_start, salary_growth_pct)
            pretax_tax_rate = _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, rmd, state_tax_rate)
            pretax, roth, taxable, hsa, remaining = _swr_year_step(
                pretax, roth, taxable, hsa, portfolio_draw, event_cash,
                event_monthly + still_working_income_this_year,
                rmd, pretax_tax_rate)

            if remaining > 0:
                survived = False
                break

            pretax  = max(0, pretax  * (1 + ret))
            roth    = max(0, roth    * (1 + ret))
            taxable = max(0, taxable * (1 + ret))
            hsa     = max(0, hsa     * (1 + ret))

        if survived:
            successes += 1
    return successes / len(all_returns)


def _household_spending_success_rate_two_age(
    candidate_income_today, pretax_start, roth_start, taxable_start, hsa_start,
    timeline, inputs, pension_annual, jason_ss_annual, jason_ss_age,
    justin_ss_annual, justin_ss_age, inflation, all_returns, post_events,
    retirement_year, salary_growth_pct, state_tax_rate,
) -> float:
    """The genuine "how much can this household actually spend, in total"
    search (independent review, 2026-09-08, second follow-up, P1):
    _swr_success_rate_two_age above deliberately never modeled bridge/
    kids costs or per-year healthcare (section 25's contract, preserved
    exactly), so the summary's own on_track/cushion_pct/total_safe_spend
    fields can't be derived from it -- comparing the FIRST round's fix
    (run_two_dimensional_retirement_projection's on_track) against the
    ORIGINAL stated spending target answered "is the household's current
    target affordable," not "is the RECOMMENDED number itself safe" --
    replaying that recommendation (total_safe_spend) through the full
    dated cash flow could still come up short (reproduced: a $125,238
    recommendation left $3,000 unfunded).

    This function searches over candidate_income_today itself -- the
    same "income_today" two_age_spending_need_fn already takes -- so the
    boundary IS a genuine, replayable household spending recommendation:
    bridge/kids costs, per-year healthcare, guaranteed income (pension/
    SS, netted the same way as still-working income, both offsetting the
    full year_need rather than sitting outside it as
    _swr_success_rate_two_age's separate-and-additional treatment does),
    and the still-working spouse's income are all included, at the
    target_success rate across the SAME N randomized return trials the
    portfolio-only search already uses -- not the single deterministic
    path run_two_dimensional_retirement_projection walks. Reuses
    two_age_spending_need_fn/two_age_pension_for_year/
    two_age_still_working_income_inputs/_swr_year_step exactly as every
    other two-age withdrawal loop in this file does -- no second,
    independent set of formulas."""
    retire_yrs = timeline.retire_yrs
    jason_effective_start_age = timeline.jason_effective_start_age
    _rmd_start = rmd_start_age(timeline.jason_age)
    phase2_duration_years, still_working_income_at_start = two_age_still_working_income_inputs(
        inputs, timeline, salary_growth_pct)
    # Spending-band audit (2026-09-14, CALCULATION_CONTRACT.md section
    # 85): SWR Analysis is documented as unaffected by the go-go/slow-go/
    # no-go curve (same simplified-spending scope as the single-age SWR
    # search) -- strip the band fields here so need_for_year's shared
    # factory can't silently pull this two-age search into scope just
    # because it happens to reuse the same closure Monte Carlo does.
    need_for_year = two_age_spending_need_fn(
        {**inputs, "spending_slowgo_dollars": 0, "spending_nogo_dollars": 0},
        candidate_income_today, inflation, timeline)

    successes = 0
    for returns in all_returns:
        pretax, roth, taxable, hsa = pretax_start, roth_start, taxable_start, hsa_start
        survived = True
        for yr in range(retire_yrs):
            age = timeline.age(yr)
            ret = returns[yr]
            justin_age_this_year = timeline.justin_age_at(age)

            # Two-age bridge-surplus fix (2026-09-10): need_for_year no
            # longer nets bridge income into year_need at all (previously
            # it did, via a clamp that silently discarded any bridge
            # surplus above spending -- CALCULATION_CONTRACT.md section
            # 73/its two-age follow-up). bridge_income_this_year is now
            # captured and added into the guaranteed-income argument
            # below, alongside pension/SS/still-working income, so
            # _swr_year_step's own existing surplus-sweep behavior
            # (event_monthly exceeding portfolio_draw sweeps into
            # taxable) handles a bridge surplus the same way it already
            # handles every other guaranteed-income source -- not a new,
            # bridge-specific adjustment.
            year_need, _healthcare_inflated, bridge_income_this_year = need_for_year(age, yr)

            year_pen = two_age_pension_for_year(pension_annual, age, jason_effective_start_age)
            year_jss = jason_ss_annual * ((1 + inflation) ** max(0, age - jason_ss_age)) if age >= jason_ss_age else 0.0
            year_uss = (justin_ss_annual * ((1 + inflation) ** max(0, justin_age_this_year - justin_ss_age))
                        if justin_age_this_year >= justin_ss_age else 0.0)

            rmd = _rmd(pretax, age, _rmd_start)
            event_cash, event_monthly = _post_retirement_year_effects(post_events, retirement_year + yr)
            still_working_income_this_year = justin_gap_income_for_year(
                yr, phase2_duration_years, still_working_income_at_start, salary_growth_pct)
            pretax_tax_rate = _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, rmd, state_tax_rate)

            # Unlike _swr_success_rate_two_age (where guaranteed income
            # stays OUTSIDE the search, only pricing the tax rate),
            # here it funds the household's full need directly, exactly
            # the way run_two_dimensional_retirement_projection's
            # guaranteed_income argument to simulate_withdrawal_year
            # does -- this search answers "is total spending safe," so
            # every income source must offset it.
            pretax, roth, taxable, hsa, remaining = _swr_year_step(
                pretax, roth, taxable, hsa, year_need, event_cash,
                event_monthly + still_working_income_this_year + year_pen + year_jss + year_uss + bridge_income_this_year,
                rmd, pretax_tax_rate)

            if remaining > 0:
                survived = False
                break

            pretax  = max(0, pretax  * (1 + ret))
            roth    = max(0, roth    * (1 + ret))
            taxable = max(0, taxable * (1 + ret))
            hsa     = max(0, hsa     * (1 + ret))

        if survived:
            successes += 1
    return successes / len(all_returns)


def _run_swr_analysis_two_age(inputs: Dict, accounts: List[Dict], jason_ret_age: int, justin_ret_age: int,
                               ss_timing: str, target_success: float, life_events: List[Dict],
                               surplus_allocations: List[Dict]) -> Dict:
    """Two-age SWR -- explicit, independent retirement ages for both
    spouses instead of run_swr_analysis's single ret_age
    (CALCULATION_CONTRACT.md section 25). Same N=1000/20-iteration
    binary-search structure and the same "additional portfolio-funded
    spending on top of guaranteed income" search meaning as the
    single-axis version -- see section 25 for the full contract this
    was written against before any code existed."""
    random.seed(42)

    jason_age    = inputs["jason_age"]
    justin_age   = inputs["justin_age"]
    inflation    = inputs["inflation_rate"]
    post_ret     = inputs["expected_return_post_retirement"]
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)

    pension_annual = pension_for_age(inputs, jason_ret_age)
    # SS resolution (2026-09-08, CALCULATION_CONTRACT.md section 44,
    # milestone 5): resolve_ss_benefits, claim ages read off `inputs`
    # (see run_two_dimensional_retirement_projection's identical
    # convention -- the public dispatcher injects its own
    # jason_ss_claim_age/justin_ss_claim_age params into `inputs`
    # before delegating to this function).
    jason_ss_annual, jason_ss_age, justin_ss_annual, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, inputs.get("jason_ss_claim_age"), inputs.get("justin_ss_claim_age"))

    from projection_engine import run_two_dimensional_retirement_projection
    _proj = run_two_dimensional_retirement_projection(inputs, accounts, jason_ret_age=jason_ret_age,
                                                        justin_ret_age=justin_ret_age, ss_timing=ss_timing,
                                                        life_events=life_events,
                                                        surplus_allocations=surplus_allocations)
    pretax_at_start  = _proj["pretax_at_phase2_start"]
    roth_at_start    = _proj["roth_at_phase2_start"]
    taxable_at_start = _proj["taxable_at_phase2_start"]
    hsa_at_start     = _proj["hsa_at_phase2_start"]
    portfolio = pretax_at_start + roth_at_start + taxable_at_start + hsa_at_start

    timeline = build_two_person_timeline(jason_age, justin_age, jason_ret_age, justin_ret_age,
                                          inputs.get("retirement_end_age"))
    phase2_start_age = jason_age + timeline.phase2_start_years
    phase3_start_age = jason_age + timeline.phase3_start_years
    end_age = timeline.end_age
    retire_yrs = timeline.retire_yrs
    N = 1000
    state_tax_rate = inputs.get("state_income_tax_rate", 0)
    income_today = inputs["retirement_income_today_dollars"]
    still_working_income_at_start = two_age_still_working_income_inputs(inputs, timeline, _salary_growth_pct)[1]

    all_returns = [[random.gauss(post_ret, PORT_STD) for _ in range(retire_yrs)] for _ in range(N)]

    retirement_year_for_events = timeline.retirement_year
    _, post_events = _split_life_events(life_events, retirement_year_for_events)
    post_events = post_events + _post_retirement_asset_sale_events(inputs, jason_age, phase2_start_age)

    def success_at_withdrawal(annual_withdrawal_today):
        return _swr_success_rate_two_age(
            annual_withdrawal_today, pretax_at_start, roth_at_start, taxable_at_start, hsa_at_start,
            timeline, inputs, pension_annual, jason_ss_annual, jason_ss_age,
            justin_ss_annual, justin_ss_age, inflation, all_returns, post_events,
            retirement_year_for_events, _salary_growth_pct, state_tax_rate,
        )

    # Same expanding-then-bisecting search as the single-axis version --
    # see its own comment for why the upper bound isn't a fixed cap.
    #
    # The seed bound used to be `portfolio * 0.15`, gated entirely behind
    # `if portfolio > 0` -- a household with $0 starting portfolio but
    # substantial still-working income never got the expansion loop at
    # all, so the search was pinned to lo=hi=0 and reported $0 safe
    # withdrawal even when a trial's surplus wages fully funded real
    # spending after the still-working spouse retired (independent
    # review, 2026-09-08, P2 -- reproduced: $0 starting portfolio,
    # $130,000 net working income in year one then full retirement in
    # year two, $65,000/yr spending -- Projection confirms it's fully
    # funded from the swept-in wage surplus; this search returned $0).
    # Seed from whichever of portfolio, still-working income, or the
    # household's own spending scale is largest, with a small fixed
    # floor, so a $0-portfolio household still gets a real bracket to
    # expand from -- the expansion loop itself (unchanged) still
    # verifies the seed actually succeeds before trusting it, and still
    # converges to exactly $0 when nothing (no portfolio, no income) can
    # fund any withdrawal at all.
    hi_seed = max(portfolio, still_working_income_at_start, income_today, 1000.0) * 0.15
    lo, hi = 0, hi_seed
    expansions = 0
    while success_at_withdrawal(hi) >= target_success and expansions < 12:
        lo = hi
        hi *= 2
        expansions += 1
    hit_search_limit = expansions >= 12
    for _ in range(20):
        mid = (lo + hi) / 2
        rate = success_at_withdrawal(mid)
        if rate >= target_success:
            lo = mid
        else:
            hi = mid

    safe_withdrawal = lo
    safe_withdrawal_rate = safe_withdrawal / portfolio if portfolio > 0 else 0

    # Guaranteed-income summary -- pension gates to Jason's own
    # retirement (jason_effective_start_age), not phase2_start_age,
    # same as the withdrawal loop itself. SS uses each spouse's OWN
    # claim age for its own inflation compounding, not a shared exponent
    # (independent review, 2026-09-08, P2 -- reproduced: $30,000 claimed
    # at 62, retiring at 67, 3% inflation -- Projection correctly compounds
    # 5 years of COLA to $34,778; this summary reported a flat $30,000,
    # since guaranteed_day_one never compounded SS at all and
    # guaranteed_first_year compounded BOTH spouses' benefits from a
    # single shared years_to_steadystate instead of each one's own years-
    # since-claiming). Fixed by computing each spouse's own elapsed years
    # since their own claim age at the age in question, matching exactly
    # the per-year loop's own year_jss/year_uss formulas above.
    jason_effective_start_age = timeline.jason_effective_start_age
    age_gap = timeline.age_gap
    justin_age_at_phase2_start = phase2_start_age - age_gap
    years_until_jason_claims  = max(0, jason_ss_age  - phase2_start_age)
    years_until_justin_claims = max(0, justin_ss_age - justin_age_at_phase2_start)
    years_to_ss = max(years_until_jason_claims, years_until_justin_claims)
    ss_start_age = phase2_start_age + years_to_ss
    justin_age_at_ss_start = ss_start_age - age_gap
    jason_ss_years_since_claim_at_steadystate  = max(0, ss_start_age - jason_ss_age)
    justin_ss_years_since_claim_at_steadystate = max(0, justin_age_at_ss_start - justin_ss_age)
    guaranteed_day_one = pension_annual if phase2_start_age >= jason_effective_start_age else 0.0
    if phase2_start_age >= jason_ss_age:
        guaranteed_day_one += jason_ss_annual * ((1 + inflation) ** max(0, phase2_start_age - jason_ss_age))
    if justin_age_at_phase2_start >= justin_ss_age:
        guaranteed_day_one += justin_ss_annual * ((1 + inflation) ** max(0, justin_age_at_phase2_start - justin_ss_age))

    # Steady-state date -- the LATER of "both SS claims active" and
    # "Jason's pension has actually started," not just SS (independent
    # review, 2026-09-08, second follow-up, P2 -- the first fix computed
    # ss_start_age from SS claim ages alone and dropped the earlier code's
    # implicit max() against years_to_pension, so guaranteed_first_year
    # could include a pension that hadn't started yet. Reproduced: both
    # 65 today, Justin retires now, Jason at 70 -- SS fully active by 67,
    # but Jason's pension not until 70 -- this reported $69,778 (age-67
    # SS + a pension unavailable until 70); the real steady-state figure,
    # once ALL sources are active (age 70), is $74,394 (SS still COLA'd
    # further to age 70 too, not frozen at its age-67 value)).
    years_to_pension = max(0, jason_effective_start_age - phase2_start_age)
    years_to_steadystate = max(years_to_ss, years_to_pension)
    steadystate_age = phase2_start_age + years_to_steadystate
    justin_age_at_steadystate = steadystate_age - age_gap
    jason_ss_years_since_claim  = max(0, steadystate_age - jason_ss_age)
    justin_ss_years_since_claim = max(0, justin_age_at_steadystate - justin_ss_age)
    guaranteed_first_year = (
        (pension_annual if steadystate_age >= jason_effective_start_age else 0.0) +
        jason_ss_annual * ((1 + inflation) ** jason_ss_years_since_claim) +
        justin_ss_annual * ((1 + inflation) ** justin_ss_years_since_claim)
    )

    # Household spending search -- the genuine, replayable recommendation
    # (independent review, 2026-09-08, second follow-up, P1 -- the first
    # fix compared the ORIGINAL stated spending target against
    # run_two_dimensional_retirement_projection's on_track flag, so
    # on_track/cushion_pct answered "is the household's CURRENT target
    # affordable," not "is the number this tool is about to recommend
    # (total_safe_spend) itself safe" -- total_safe_spend was left as
    # safe_withdrawal (the portfolio-only search) + guaranteed_day_one,
    # unvalidated against bridge/kids/healthcare or against the
    # target_success rate at all. Reproduced: replaying a $125,238
    # recommendation through the full pension/inflation scenario left
    # $3,000 unfunded. total_safe_spend now comes directly from
    # _household_spending_success_rate_two_age's own search boundary --
    # the largest total household spending level (nominal dollars at
    # phase2_start, matching income_target's own basis) that funds every
    # single year in full across the same N randomized trials, at the
    # same target_success rate, as safe_withdrawal_annual's search uses.
    # cushion_pct is now genuine spare CAPACITY (this boundary vs the
    # stated target), not a proportion of a fixed target left unfunded --
    # a $1,000,000 portfolio and a $200,000 portfolio against the same
    # $80,000 target now report very different cushions, since the
    # boundary itself differs, not just whether the flat target clears.
    def success_at_household_spending(candidate_income_today):
        return _household_spending_success_rate_two_age(
            candidate_income_today, pretax_at_start, roth_at_start, taxable_at_start, hsa_at_start,
            timeline, inputs, pension_annual, jason_ss_annual, jason_ss_age,
            justin_ss_annual, justin_ss_age, inflation, all_returns, post_events,
            retirement_year_for_events, _salary_growth_pct, state_tax_rate,
        )

    healthcare_pre = inputs.get("healthcare_pre_medicare", 0)
    income_target  = (income_today + healthcare_pre) * ((1 + inflation) ** timeline.phase2_start_years)

    # Verify the $0-discretionary-spending floor is actually feasible
    # BEFORE searching, rather than assuming it (independent review,
    # 2026-09-08, third follow-up, P1). The search's lower bound starts
    # at candidate_income_today=0 and healthcare_pre (a fixed cost, not
    # part of the search) gets added back onto whatever boundary is
    # found -- with $0 assets and a $20,000 fixed healthcare cost, the
    # old code never checked whether even $0 discretionary spending was
    # fundable, so it silently added the $20,000 fixed cost back onto an
    # unverified $0 "boundary" and reported $20,000 as a safe,
    # on-track recommendation -- while Projection correctly reports the
    # full $20,000 as unmet need, since nothing funds it at all. If even
    # zero discretionary spending fails, there is no valid household
    # spending recommendation to search for: report that the household's
    # fixed costs themselves aren't funded (total_safe_spend=0) rather
    # than returning a number built on an unverified assumption.
    if not success_at_household_spending(0) >= target_success:
        safe_household_spend_today = 0.0
        total_safe_spend = 0.0
        hh_hit_search_limit = False
    else:
        hh_hi_seed = max(income_today, healthcare_pre, 1000.0) * 1.5
        hh_lo, hh_hi = 0, hh_hi_seed
        hh_expansions = 0
        while success_at_household_spending(hh_hi) >= target_success and hh_expansions < 12:
            hh_lo = hh_hi
            hh_hi *= 2
            hh_expansions += 1
        hh_hit_search_limit = hh_expansions >= 12
        for _ in range(20):
            hh_mid = (hh_lo + hh_hi) / 2
            hh_rate = success_at_household_spending(hh_mid)
            if hh_rate >= target_success:
                hh_lo = hh_mid
            else:
                hh_hi = hh_mid

        # safe_household_spend_today is the searched boundary for the
        # discretionary income_today figure itself (healthcare_pre, like
        # every other fixed household cost, is held constant during the
        # search, not treated as part of the recommendation) -- add it
        # back in before growing to phase2_start-nominal dollars so
        # total_safe_spend is on the exact same basis as income_target
        # (income_today + healthcare_pre, both grown the same way), not
        # an apples-to-oranges comparison between an income-only figure
        # and a target that also bundles healthcare.
        safe_household_spend_today = hh_lo
        total_safe_spend = (safe_household_spend_today + healthcare_pre) * ((1 + inflation) ** timeline.phase2_start_years)

    cushion_pct = round((total_safe_spend / income_target - 1) * 100, 1) if income_target > 0 else 0
    # on_track evaluates the household's ACTUAL stated target directly
    # (independent review, 2026-09-08, third follow-up, P2), not a
    # `total_safe_spend >= income_target` comparison against the search's
    # own numeric boundary -- a 20-iteration bisection converges to
    # WITHIN a tiny epsilon of the true boundary, approaching from below,
    # so an exactly-funded plan (the true boundary EQUALS the target)
    # reliably lands a hair short of it, e.g. $99,999.9998 instead of
    # exactly $100,000, and `>=` then reports on_track=False for a plan
    # Projection itself confirms is fully funded. Testing the target
    # itself through the exact same success-rate function the search
    # already uses sidesteps the search's own approximation error
    # entirely -- this is a direct, independent yes/no answer to "is the
    # household's current target affordable at the requested success
    # rate," not an inference from a nearby searched number.
    on_track = success_at_household_spending(income_today) >= target_success
    shortfall_pct = round(-cushion_pct, 1) if cushion_pct < 0 else 0.0

    return {
        "portfolio_at_retirement":   round(portfolio),
        "safe_withdrawal_annual":    round(safe_withdrawal),
        "safe_withdrawal_rate":      round(safe_withdrawal_rate * 100, 2),
        "guaranteed_income_annual":  round(guaranteed_day_one),
        "guaranteed_income_steadystate": round(guaranteed_first_year),
        "income_target":             round(income_target),
        "cushion_pct":               cushion_pct,
        "on_track":                  on_track,
        "shortfall_pct":             shortfall_pct,
        "pension_annual":            round(pension_annual),
        "jason_ss_annual":           round(jason_ss_annual),
        "justin_ss_annual":          round(justin_ss_annual),
        "ss_start_age":              ss_start_age,
        "total_safe_spend":          round(total_safe_spend),
        "target_success_rate":       round(target_success * 100),
        "hit_search_limit":          hit_search_limit or hh_hit_search_limit,
        "mode": "two_age",
        "jason_ret_age": jason_ret_age,
        "justin_ret_age": justin_ret_age,
        "phase2_start_age": phase2_start_age,
        "phase3_start_age": phase3_start_age,
        "later_retiree": timeline.later_retiree,
        "retirement_end_age": end_age,
        "ss_timing": ss_timing,
        "still_working_spouse_income_first_year": round(still_working_income_at_start),
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
        "account_ownership_limitation": _proj["account_ownership_limitation"],
    }


def run_swr_analysis(inputs: Dict, accounts: List[Dict], ret_age: int = 60, ss_timing: str = "early",
                      target_success: float = 0.95, life_events: List[Dict] = None,
                      surplus_allocations: List[Dict] = None,
                      jason_ret_age: int = None, justin_ret_age: int = None,
                      jason_ss_claim_age: int = None, justin_ss_claim_age: int = None) -> Dict:
    """Find the safe withdrawal rate at target success rate (default 95%).

    jason_ss_claim_age/justin_ss_claim_age (2026-09-08, CALCULATION_
    CONTRACT.md section 44, milestone 3): opt-in continuous SS claiming
    age 62-70 per spouse -- see resolve_ss_benefits's own docstring.
    None-default leaves the existing ss_timing behavior unchanged.

    life_events: threaded through to run_retirement_projection below so
    pre-retirement events affect the starting portfolio; withdrawal-phase
    events also adjust each trial's available cash and spending.

    surplus_allocations: threaded through to run_retirement_projection
    below for the starting portfolio only — this feature has no
    withdrawal-phase half at all (see projection_engine.py), so there is
    nothing further to wire in here.

    jason_ret_age/justin_ret_age (2026-09-08, CALCULATION_CONTRACT.md
    section 25, Milestone 1 of 4): explicit, independent retirement ages
    for both spouses instead of the single ret_age above -- BOTH
    required together (a ValueError if only one is given), delegating
    entirely to _run_swr_analysis_two_age. ret_age/ss_timing's own
    single-axis behavior below is completely unaffected when these are
    left at their None default -- this is new, additive behavior, not a
    modification of the existing search."""
    if _require_both_two_age_or_neither(jason_ret_age, justin_ret_age):
        # Independent review, 2026-09-08, ninth follow-up, finding 1 (P1):
        # the old version here blindly overwrote BOTH spouses' claim-age
        # fields with this call's own explicit params, even when only
        # ONE spouse was actually being overridden -- silently clearing
        # the OTHER spouse's own saved value back to None. Fixed:
        # resolve_ss_claim_ages layers explicit override > whatever
        # `inputs` already has (the saved value) > None, per spouse
        # independently, and clamps to [62, 70].
        _jason_ss_claim_age, _justin_ss_claim_age = resolve_ss_claim_ages(
            inputs, jason_ss_claim_age, justin_ss_claim_age)
        if _jason_ss_claim_age is not None or _justin_ss_claim_age is not None:
            inputs = {**inputs, "jason_ss_claim_age": _jason_ss_claim_age, "justin_ss_claim_age": _justin_ss_claim_age}
        return _run_swr_analysis_two_age(inputs, accounts, jason_ret_age, justin_ret_age, ss_timing,
                                          target_success, life_events, surplus_allocations)

    random.seed(42)

    jason_age    = inputs["jason_age"]
    justin_age   = inputs["justin_age"]
    inflation    = inputs["inflation_rate"]
    post_ret     = inputs["expected_return_post_retirement"]
    income_today = inputs["retirement_income_today_dollars"]
    healthcare_pre  = inputs.get("healthcare_pre_medicare", 0)
    healthcare_post = inputs.get("healthcare_post_medicare", 0)

    years_to_ret = max(0, ret_age - jason_age)
    # Second-earner gap income (2026-09-08 second follow-up,
    # CALCULATION_CONTRACT.md section 14 → 15): computed once here, same
    # precedent as pension_annual, and looked up per-year inside
    # success_at_withdrawal's inner loop via the allocation-free
    # justin_gap_income_for_year (not the dataclass-returning shared
    # builder — this loop runs N=1000 trials x retire_yrs x the binary
    # search's iteration count).
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)
    _justin_years_to_retire = justin_years_to_retire_for(inputs, justin_age, years_to_ret)
    justin_gap_years, justin_gap_income_at_start = justin_gap_income_inputs(
        inputs, _justin_years_to_retire, years_to_ret, _salary_growth_pct)
    pension_annual = pension_for_age(inputs, ret_age)
    jason_ss_annual, jason_ss_age, justin_ss, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, jason_ss_claim_age, justin_ss_claim_age)

    # Get portfolio at retirement from projection engine — pass ret_age explicitly
    # so this works for any age, not just the default 55/60/65 anchors.
    from projection_engine import run_retirement_projection
    # run_retirement_projection now takes jason_ss_claim_age/
    # justin_ss_claim_age as EXPLICIT params (CALCULATION_CONTRACT.md
    # section 44, milestone 6/ninth follow-up finding 1) -- passed
    # directly below, no inputs-dict injection needed (and no risk of
    # an unrelated caller's inputs dict silently switching this call
    # into continuous-claim-age mode).
    _proj     = run_retirement_projection(inputs, accounts, ret_ages=[ret_age], life_events=life_events,
                                           surplus_allocations=surplus_allocations,
                                           jason_ss_claim_age=jason_ss_claim_age, justin_ss_claim_age=justin_ss_claim_age)
    _ss_label = "custom" if jason_ss_claim_age is not None else ss_timing
    _scenario = next((s for s in _proj["scenarios"] if s["label"] == f"age_{ret_age}_{_ss_label}"), None)
    # _exact fields (audit finding, 2026-09-14, P2): this used to read the
    # ROUNDED *_at_retirement fields as its own opening balance -- a
    # small, silent starting-balance drift against this same scenario's
    # own full-precision arithmetic, unlike the two-age path's equivalent
    # (pretax_at_phase2_start etc.), which was already unrounded. The
    # rounded fields still exist for display/API presentation.
    pretax_at_ret  = _scenario["pretax_at_retirement_exact"]
    roth_at_ret    = _scenario["roth_at_retirement_exact"]
    taxable_at_ret = _scenario["taxable_at_retirement_exact"]
    hsa_at_ret     = _scenario["hsa_at_retirement_exact"]
    portfolio = pretax_at_ret + roth_at_ret + taxable_at_ret + hsa_at_ret

    # timeline_engine.build_timeline: the single shared source of
    # effective_start_age/end_age/retire_yrs, used by every withdrawal-
    # phase consumer (consolidation follow-up, 2026-09-07) — a household
    # selecting an already-past ret_age must simulate forward from its
    # actual current age, not re-run the years already behind it.
    timeline = build_timeline(jason_age, justin_age, ret_age, inputs.get("retirement_end_age"))
    withdrawal_start_age = timeline.effective_start_age
    end_age = timeline.end_age
    retire_yrs = timeline.retire_yrs
    N          = 1000
    _rmd_start = rmd_start_age(jason_age)

    # Pre-generate random returns for reproducibility
    all_returns = [[random.gauss(post_ret, PORT_STD) for _ in range(retire_yrs)] for _ in range(N)]

    retirement_year = CURRENT_YEAR + years_to_ret
    _, post_events = _split_life_events(life_events, retirement_year)
    post_events = post_events + _post_retirement_asset_sale_events(inputs, jason_age, timeline.effective_start_age)

    def success_at_withdrawal(annual_withdrawal_today):
        """How many of N simulations survive with this portfolio withdrawal?"""
        successes = 0
        for returns in all_returns:
            pretax  = pretax_at_ret
            roth    = roth_at_ret
            taxable = taxable_at_ret
            hsa     = hsa_at_ret
            survived = True

            # SS formula below is the same one annual_inputs.
            # build_annual_income_inputs() generalizes — deliberately
            # kept inline as a documented performance exception (see
            # docs/CALCULATION_CONTRACT.md, "run_swr_analysis's inner loop"
            # section, and _swr_year_step's own docstring):
            # this loop runs N times per binary-search iteration, and is
            # algebraically equivalent to the shared builder's output for
            # every case this tool exercises (no stress inflation_mults
            # apply here; healthcare is already baked into
            # annual_withdrawal_today by the earlier run_retirement_
            # projection call rather than computed per-year here).
            # test_annual_inputs.py's TestPerformanceExceptionParity
            # verifies this equivalence directly against the builder.
            for yr in range(retire_yrs):
                age = timeline.age(yr)
                ret = returns[yr]

                # Guaranteed income this year
                year_pen = pension_annual
                year_jss = jason_ss_annual * ((1+inflation)**max(0,age-jason_ss_age)) if age >= jason_ss_age else 0
                # justin_ss_age is Justin's own claiming age — compare it to
                # Justin's own current age (age offset by the couple's age
                # gap), not Jason's `age` directly (external audit
                # 2026-09-06, same bug fixed in _run_single/
                # run_retirement_projection).
                justin_age_this_year = timeline.justin_age_at(age)
                year_uss = justin_ss * ((1+inflation)**max(0,justin_age_this_year-justin_ss_age)) if justin_age_this_year >= justin_ss_age else 0
                guaranteed = year_pen + year_jss + year_uss

                # Portfolio withdrawal needed (inflation-adjusted, on top of guaranteed)
                portfolio_draw = annual_withdrawal_today * ((1+inflation)**yr)

                # RMD
                rmd = _rmd(pretax, age, _rmd_start)
                event_cash, event_monthly = _post_retirement_year_effects(post_events, retirement_year + yr)
                # Second-earner gap income (backlog item 1, closed for SWR
                # 2026-09-08 second follow-up): folded into event_monthly
                # rather than portfolio_draw itself, matching SWR's own
                # documented convention (CALCULATION_CONTRACT.md 3.5) that
                # guaranteed/extra income stays separate from "how much can
                # I safely draw from the portfolio alone" — the same
                # treatment a recurring life-event income offset already
                # gets here (_swr_year_step already reduces portfolio_draw
                # by event_monthly before checking for unmet need).
                gap_income_this_year = justin_gap_income_for_year(
                    yr, justin_gap_years, justin_gap_income_at_start, _salary_growth_pct)
                pretax_tax_rate = _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, rmd,
                                                              inputs.get("state_income_tax_rate", 0))
                pretax, roth, taxable, hsa, remaining = _swr_year_step(
                    pretax, roth, taxable, hsa, portfolio_draw, event_cash,
                    event_monthly + gap_income_this_year,
                    rmd, pretax_tax_rate)

                # Fail if the portfolio is fully depleted, OR if spending
                # need went unmet this year even though buckets still held
                # money (rationing) — previously only the full-depletion
                # case counted as failure, so the success rate never
                # reflected a plan quietly failing to fund its stated
                # withdrawal (external audit 2026-09-06).
                total = pretax + roth + taxable + hsa
                if remaining > 0:
                    survived = False
                    break

                pretax  = max(0, pretax  * (1 + ret))
                roth    = max(0, roth    * (1 + ret))
                taxable = max(0, taxable * (1 + ret))
                hsa     = max(0, hsa     * (1 + ret))

            if survived:
                successes += 1
        return successes / N

    # Binary search for the withdrawal amount that hits target_success.
    # The upper bound used to be a hardcoded portfolio * 0.15 with no
    # expansion — if the TRUE safe withdrawal rate was actually higher
    # than 15% (plausible for a short horizon, strong guaranteed income,
    # or event cash covering most of retirement), the search just
    # converged to that fixed ceiling and silently reported 15% as "the"
    # safe rate instead of the real, higher number (external audit
    # 2026-09-07, reproduced: $1M brokerage, one modeled retirement year,
    # no taxes/returns/inflation -> true safe spend is most of the $1M,
    # not the $150K the old fixed cap reported). Expand hi by doubling
    # until it actually fails target_success (bounded so this can't loop
    # forever), then binary-search within that real bracket.
    lo, hi = 0, portfolio * 0.15 if portfolio > 0 else 0
    hit_search_limit = False
    if portfolio > 0:
        expansions = 0
        while success_at_withdrawal(hi) >= target_success and expansions < 12:
            lo = hi
            hi *= 2
            expansions += 1
        hit_search_limit = expansions >= 12
    for _ in range(20):
        mid = (lo + hi) / 2
        rate = success_at_withdrawal(mid)
        if rate >= target_success:
            lo = mid
        else:
            hi = mid

    safe_withdrawal = lo
    safe_withdrawal_rate = safe_withdrawal / portfolio if portfolio > 0 else 0

    # Guaranteed income steady-state (once all income sources active).
    # justin_ss_age is JUSTIN's own claiming age — comparing it against
    # ret_age (Jason's retirement age) directly, with no adjustment for
    # the couple's age gap, is the same class of bug already fixed in the
    # withdrawal loop just above (and in _run_single/
    # run_retirement_projection) — just missed here, in this summary-only
    # block (external audit 2026-09-07, reproduced: primary age 67, spouse
    # age 57, spouse claiming at 62 — 5 years still to wait — reported as
    # "$20K guaranteed income on day one").
    # "Day one" here means the day the withdrawal-phase loop above
    # actually starts (withdrawal_start_age), not the nominal (possibly
    # already-past) ret_age — same fix as the loop itself (independent
    # review, 2026-09-07 second follow-up).
    year_gap          = jason_age - justin_age
    justin_age_at_ret = withdrawal_start_age - year_gap
    years_until_jason_claims  = max(0, jason_ss_age - withdrawal_start_age)
    years_until_justin_claims = max(0, justin_ss_age - justin_age_at_ret)
    years_to_ss    = max(years_until_jason_claims, years_until_justin_claims)  # both active
    # Jason's own age once both SS streams are active — replaces the old
    # ss_start_age = max(jason_ss_age, justin_ss_age), which mixed two
    # different people's raw claim ages together with no age-gap
    # adjustment and wasn't even a meaningful single "age" for the couple.
    ss_start_age   = withdrawal_start_age + years_to_ss
    guaranteed_first_year = (
        pension_annual +
        jason_ss_annual * ((1 + inflation) ** years_to_ss) +
        justin_ss * ((1 + inflation) ** years_to_ss)
    )
    # Also track day-one guaranteed (pension only if retiring before SS)
    guaranteed_day_one = pension_annual
    if withdrawal_start_age >= jason_ss_age:
        guaranteed_day_one += jason_ss_annual
    if justin_age_at_ret >= justin_ss_age:
        guaranteed_day_one += justin_ss

    total_safe_spend    = safe_withdrawal + guaranteed_day_one
    income_target       = (income_today + healthcare_pre) * ((1+inflation)**years_to_ret)
    cushion_pct         = round((total_safe_spend / income_target - 1) * 100, 1) if income_target > 0 else 0

    return {
        "portfolio_at_retirement":   round(portfolio),
        "safe_withdrawal_annual":    round(safe_withdrawal),
        "safe_withdrawal_rate":      round(safe_withdrawal_rate * 100, 2),
        "guaranteed_income_annual":  round(guaranteed_day_one),
        "guaranteed_income_steadystate": round(guaranteed_first_year),
        "pension_annual":            round(pension_annual),
        "jason_ss_annual":           round(jason_ss_annual),
        "justin_ss_annual":          round(justin_ss),
        "ss_start_age":              ss_start_age,
        "total_safe_spend":          round(total_safe_spend),
        "income_target":             round(income_target),
        "cushion_pct":               cushion_pct,
        "on_track":                  total_safe_spend >= income_target,
        "target_success_rate":       round(target_success * 100),
        "retirement_age":            ret_age,
        "ss_timing":                 ss_timing,
        "hit_search_limit":          hit_search_limit,
        # Second-earner gap income visibility (backlog P1,
        # CALCULATION_CONTRACT.md section 16): this loop applies it
        # inside the withdrawal math (folded into event_monthly, see
        # section 15) without ever surfacing WHY the number moved. Same
        # "first year, today's-dollars-grown-to-start" convention as
        # pension_annual/jason_ss_annual above — SWR has no per-year
        # schedule for ANY income source to attach a full series to.
        "justin_gap_income_first_year": round(justin_gap_income_at_start),
        "justin_gap_years":          justin_gap_years,
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
    }


def _require_both_two_age_or_neither(jason_ret_age, justin_ret_age):
    """Two-age mode (Monte Carlo/Stress Tests) requires BOTH ages
    explicit -- no silent single-axis fallback if only one is supplied
    (explicit instruction: "In two-age mode, require both retirement
    ages"). Returns True if two-age mode should run, False for the
    existing single-axis mode (neither supplied)."""
    if (jason_ret_age is None) != (justin_ret_age is None):
        raise ValueError("two-age mode requires both jason_ret_age and justin_ret_age, not just one")
    return jason_ret_age is not None and justin_ret_age is not None


# Adaptive retirement timing (2026-09-14, CALCULATION_CONTRACT.md section
# 87): a trial whose own randomized pre-retirement accumulation comes in
# below these fractions of the deterministic baseline delays retirement
# rather than retiring into a bad market on schedule -- named constants,
# not buried magic numbers.
ACCUMULATION_SHORTFALL_DELAY_THRESHOLD_1YR = 0.75
ACCUMULATION_SHORTFALL_DELAY_THRESHOLD_2YR = 0.60


def _run_monte_carlo_two_age(inputs: Dict, accounts: List[Dict], jason_ret_age: int, justin_ret_age: int,
                              ss_timing: str, life_events: List[Dict], surplus_allocations: List[Dict],
                              portfolio_std: float = None, randomize_accumulation: bool = False) -> Dict:
    """Two-age Monte Carlo -- explicit, independent retirement ages for
    both spouses instead of run_monte_carlo's single ret_age
    (CALCULATION_CONTRACT.md section 22). Mirrors run_monte_carlo's own
    structure (starting balances from the deterministic reference
    projection, N=1000 trials, percentile chart, depletion age) but
    against a TwoPersonTimeline's phase2/phase3 span via
    _run_single_two_age instead of _run_single's single-phase loop.

    Starting bucket balances come from run_two_dimensional_retirement_
    projection's own pretax_at_phase2_start/roth_at_phase2_start/etc.
    fields -- the same "call the deterministic reference once, read its
    bucket breakdown" pattern run_monte_carlo's single-axis mode already
    uses against run_retirement_projection, not a re-derivation of the
    accumulation-phase contribution/RSU/asset-sale/life-event/surplus-
    allocation math.

    randomize_accumulation (2026-09-14, CALCULATION_CONTRACT.md section
    87): default False keeps EXACTLY today's behavior -- the single
    deterministic accumulation call above supplies every trial's
    identical starting balance, no pre-retirement variance modeled at
    all. When True, each trial instead randomizes its OWN pre-retirement
    returns via projection_engine.randomize_accumulation_trial, and a
    trial whose resulting portfolio comes in significantly short of the
    deterministic baseline delays retirement 1-2 years before starting
    withdrawals -- modeling a household that would realistically wait
    out a bad market rather than retire into it on schedule regardless."""
    random.seed(42)  # reproducible, same seed run_monte_carlo's single-axis mode uses

    jason_age  = inputs["jason_age"]
    justin_age = inputs["justin_age"]
    inflation  = inputs["inflation_rate"]
    pre_ret    = inputs["expected_return_pre_retirement"]  # only used when randomize_accumulation=True
    post_ret   = inputs["expected_return_post_retirement"]
    income_today = inputs["retirement_income_today_dollars"]
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)

    pension_annual = pension_for_age(inputs, jason_ret_age)
    # SS resolution (2026-09-08, CALCULATION_CONTRACT.md section 44,
    # milestone 5): resolve_ss_benefits, claim ages read off `inputs`
    # (see run_two_dimensional_retirement_projection's identical
    # convention -- the public dispatcher injects its own
    # jason_ss_claim_age/justin_ss_claim_age params into `inputs`
    # before delegating to this function).
    jason_ss_annual, jason_ss_age, justin_ss_annual, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, inputs.get("jason_ss_claim_age"), inputs.get("justin_ss_claim_age"))

    from projection_engine import run_two_dimensional_retirement_projection
    _proj = run_two_dimensional_retirement_projection(inputs, accounts, jason_ret_age=jason_ret_age,
                                                        justin_ret_age=justin_ret_age, ss_timing=ss_timing,
                                                        life_events=life_events,
                                                        surplus_allocations=surplus_allocations)
    pretax_at_start  = _proj["pretax_at_phase2_start"]
    roth_at_start    = _proj["roth_at_phase2_start"]
    taxable_at_start = _proj["taxable_at_phase2_start"]
    hsa_at_start     = _proj["hsa_at_phase2_start"]

    timeline = build_two_person_timeline(jason_age, justin_age, jason_ret_age, justin_ret_age,
                                          inputs.get("retirement_end_age"))
    phase2_start_age = jason_age + timeline.phase2_start_years
    phase3_start_age = jason_age + timeline.phase3_start_years
    end_age = timeline.end_age
    retire_yrs = timeline.retire_yrs
    N = 1000

    retirement_year_for_events = timeline.retirement_year
    _, post_life_events = _split_life_events(life_events, retirement_year_for_events)
    post_life_events = post_life_events + _post_retirement_asset_sale_events(
        inputs, jason_age, phase2_start_age)

    successes = 0
    all_balances = []
    delayed_trials = 0
    delayed_years_total = 0

    volatility = PORT_STD if portfolio_std is None else max(0.0, portfolio_std)
    phase2_years = timeline.phase2_start_years
    deterministic_portfolio = pretax_at_start + roth_at_start + taxable_at_start + hsa_at_start

    for _ in range(N):
        trial_pretax, trial_roth, trial_taxable, trial_hsa = pretax_at_start, roth_at_start, taxable_at_start, hsa_at_start
        trial_timeline = timeline
        trial_pension_annual = pension_annual
        trial_post_life_events = post_life_events
        chart_pad_value = None
        delay_years = 0

        if randomize_accumulation and phase2_years > 0:
            from projection_engine import randomize_accumulation_trial
            pre_ret_returns = [random.gauss(pre_ret, volatility) for _ in range(phase2_years)]
            accum = randomize_accumulation_trial(inputs, accounts, jason_ret_age, justin_ret_age,
                                                  life_events, surplus_allocations, pre_ret_returns)
            trial_portfolio = accum["pretax"] + accum["roth"] + accum["taxable"] + accum["hsa"]
            ratio = (trial_portfolio / deterministic_portfolio) if deterministic_portfolio > 0 else 1.0
            if ratio < ACCUMULATION_SHORTFALL_DELAY_THRESHOLD_2YR:
                delay_years = 2
            elif ratio < ACCUMULATION_SHORTFALL_DELAY_THRESHOLD_1YR:
                delay_years = 1

            if delay_years:
                # Household waits out the bad start -- both spouses delay
                # together (a joint decision, not modeled per-spouse
                # independently; a documented simplification). Extend
                # THIS trial's own already-drawn return sequence rather
                # than re-sampling from scratch, and re-derive everything
                # that depends on the now-later retirement age (timeline,
                # pension, bridge/spending-band gating all fall out of
                # trial_timeline/trial_pension_annual automatically).
                extra_returns = [random.gauss(pre_ret, volatility) for _ in range(delay_years)]
                delayed_accum = randomize_accumulation_trial(
                    inputs, accounts, jason_ret_age + delay_years, justin_ret_age + delay_years,
                    life_events, surplus_allocations, pre_ret_returns + extra_returns)
                trial_pretax  = delayed_accum["pretax"]
                trial_roth    = delayed_accum["roth"]
                trial_taxable = delayed_accum["taxable"]
                trial_hsa     = delayed_accum["hsa"]
                trial_timeline = build_two_person_timeline(
                    jason_age, justin_age, jason_ret_age + delay_years, justin_ret_age + delay_years,
                    inputs.get("retirement_end_age"))
                trial_pension_annual = pension_for_age(inputs, jason_ret_age + delay_years)
                # Event reclassification (audit finding, 2026-09-14, P1):
                # post_life_events above was split against the ORIGINAL,
                # undelayed retirement_year/phase2_start_age -- reusing it
                # for a delayed trial double-counts an asset sale dated
                # between the original and delayed retirement (it's
                # already inside delayed_accum's own extended accumulation
                # window above AND still classified "post" here), and lets
                # a life event that now falls inside the delayed
                # accumulation period still fire again during withdrawal.
                # Rebuilt against THIS trial's own delayed timeline, same
                # as every other consumer's own post_life_events call.
                trial_retirement_year_for_events = trial_timeline.retirement_year
                trial_phase2_start_age = jason_age + trial_timeline.phase2_start_years
                _, trial_post_life_events = _split_life_events(life_events, trial_retirement_year_for_events)
                trial_post_life_events = trial_post_life_events + _post_retirement_asset_sale_events(
                    inputs, jason_age, trial_phase2_start_age)
                # Percentile chart's `ages` array is anchored to the
                # ORIGINAL (undelayed) phase2_start_age -- pad this
                # trial's balances with its own pre-delay portfolio total
                # (held flat for the padding years, a simplification: not
                # tracking the exact intra-delay growth path) so the
                # array stays aligned to that shared age index instead of
                # reading as a false $0 dip during years this trial
                # simply hadn't retired yet.
                chart_pad_value = trial_portfolio
                delayed_trials += 1
                delayed_years_total += delay_years
            else:
                trial_pretax, trial_roth, trial_taxable, trial_hsa = (
                    accum["pretax"], accum["roth"], accum["taxable"], accum["hsa"])

        returns = [random.gauss(post_ret, volatility) for _ in range(trial_timeline.retire_yrs)]
        survived, balances, *_ = _run_single_two_age(
            trial_pretax, trial_roth, trial_taxable, trial_hsa,
            trial_timeline, inputs,
            trial_pension_annual, jason_ss_annual, jason_ss_age,
            income_today, inflation, post_ret, returns,
            post_life_events=trial_post_life_events,
            justin_ss_annual=justin_ss_annual,
            justin_ss_age=justin_ss_age,
            state_tax_rate=inputs.get("state_income_tax_rate", 0),
            salary_growth_pct=_salary_growth_pct,
        )
        if delay_years:
            balances = [chart_pad_value] * delay_years + balances
        if survived: successes += 1
        all_balances.append(balances)

    success_rate = round(successes / N * 100, 1)

    ages = list(range(phase2_start_age, end_age))
    p10, p25, p50, p75, p90 = [], [], [], [], []
    for yr in range(retire_yrs):
        vals = sorted(b[yr] if yr < len(b) else 0 for b in all_balances)
        p10.append({"age": ages[yr], "balance": vals[int(N*0.10)]})
        p25.append({"age": ages[yr], "balance": vals[int(N*0.25)]})
        p50.append({"age": ages[yr], "balance": vals[int(N*0.50)]})
        p75.append({"age": ages[yr], "balance": vals[int(N*0.75)]})
        p90.append({"age": ages[yr], "balance": vals[int(N*0.90)]})

    chart = [{"age": ages[yr],
              "p10": p10[yr]["balance"], "p25": p25[yr]["balance"],
              "p50": p50[yr]["balance"],
              "p75": p75[yr]["balance"], "p90": p90[yr]["balance"]}
             for yr in range(0, retire_yrs, 2)]

    median_run = sorted(all_balances, key=lambda b: b[-1])[N//2]
    depletion_age = end_age
    for i, bal in enumerate(median_run):
        if bal <= 0:
            depletion_age = phase2_start_age + i
            break

    _, still_working_income_at_start = two_age_still_working_income_inputs(inputs, timeline, _salary_growth_pct)

    return {
        "success_rate": success_rate,
        # Echo the assumptions that generated this result so a large change
        # in success rate is auditable from the result itself.
        "expected_return_pre_retirement": inputs["expected_return_pre_retirement"],
        "expected_return_post_retirement": post_ret,
        "inflation_rate": inflation,
        "mode": "two_age",
        "jason_ret_age": jason_ret_age,
        "justin_ret_age": justin_ret_age,
        "phase2_start_age": phase2_start_age,
        "phase3_start_age": phase3_start_age,
        "later_retiree": timeline.later_retiree,
        "retirement_end_age": end_age,
        "ss_timing": ss_timing,
        "portfolio_at_retirement": round(pretax_at_start + roth_at_start + taxable_at_start + hsa_at_start),
        "median_final_balance": round(sorted(b[-1] for b in all_balances)[N//2]),
        # Upside highlight (2026-09-15): the fan chart already plots a p90
        # band and this endpoint already surfaces the p10-adjacent
        # depletion-age downside stat below -- this is the missing upside
        # counterpart, same 90th-percentile-of-final-balance convention
        # the chart's own p90 line uses, just for the SINGLE ending
        # number rather than the whole trajectory.
        "p90_final_balance": round(sorted(b[-1] for b in all_balances)[int(N * 0.90)]),
        "median_depletion_age": depletion_age,
        "simulations": N,
        "chart": chart,
        # Working-spouse income and the flat net-of-tax assumption --
        # same disclosure convention every other consumer's second-earner
        # gap income already surfaces (backlog P1, CALCULATION_CONTRACT.md
        # section 16), deterministic (doesn't vary by trial) so it's a
        # single first-year/duration summary like Monte Carlo's existing
        # single-axis justin_gap_income_first_year field.
        "still_working_spouse_income_first_year": round(still_working_income_at_start),
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
        "account_ownership_limitation": _proj["account_ownership_limitation"],
        # Adaptive retirement timing (section 87): 0/0.0 whenever
        # randomize_accumulation is False (every existing caller) --
        # these fields exist unconditionally so the frontend never has
        # to branch on whether the request opted in.
        "randomize_accumulation": randomize_accumulation,
        "delayed_trials_pct": round(delayed_trials / N * 100, 1),
        "avg_delay_years_when_delayed": round(delayed_years_total / delayed_trials, 2) if delayed_trials else 0.0,
    }


def run_monte_carlo(inputs: Dict, accounts: List[Dict], ret_age: int = 60, ss_timing: str = "early",
                     life_events: List[Dict] = None, surplus_allocations: List[Dict] = None,
                     jason_ret_age: int = None, justin_ret_age: int = None,
                     jason_ss_claim_age: int = None, justin_ss_claim_age: int = None,
                     portfolio_std: float = None, randomize_accumulation: bool = False) -> Dict:
    """Run 1000 Monte Carlo simulations.

    randomize_accumulation (2026-09-14, CALCULATION_CONTRACT.md section
    87): two-age mode only -- see _run_monte_carlo_two_age's own
    docstring. Ignored (no effect, no error) in single-axis mode below;
    default False is a no-op for every existing caller either way.

    jason_ss_claim_age/justin_ss_claim_age (2026-09-08, CALCULATION_
    CONTRACT.md section 44, milestone 2): opt-in continuous SS claiming
    age 62-70 per spouse, independent of each other -- see
    resolve_ss_benefits's own docstring. Every existing caller that
    leaves these at None gets the EXACT unchanged ss_timing-derived
    early(62)/delayed(67) behavior.

    life_events: optional list of life_events rows (already filtered to
    included_in_projection=true by the caller). Pre-retirement events
    affect the starting bucket balances via run_retirement_projection
    below; withdrawal-phase events are applied inside each simulated run
    via _run_single. Defaults to None/no-op.

    surplus_allocations: optional list of surplus_allocations rows (only
    the two retirement-relevant goals matter — see projection_engine.py).
    Affects only the starting bucket balances via run_retirement_projection
    below — this feature has no withdrawal-phase half, so _run_single is
    untouched. Defaults to None/no-op.

    jason_ret_age/justin_ret_age (2026-09-08, CALCULATION_CONTRACT.md
    section 22): explicit, independent retirement ages for both spouses
    instead of the single ret_age above -- BOTH required together (a
    ValueError if only one is given), delegating entirely to
    _run_monte_carlo_two_age. ret_age/ss_timing's own single-axis
    behavior below is completely unaffected when these are left at
    their None default -- this is new, additive behavior, not a
    modification of the existing mode."""
    if _require_both_two_age_or_neither(jason_ret_age, justin_ret_age):
        # Independent review, 2026-09-08, ninth follow-up, finding 1 (P1):
        # the old version here blindly overwrote BOTH spouses' claim-age
        # fields with this call's own explicit params, even when only
        # ONE spouse was actually being overridden -- silently clearing
        # the OTHER spouse's own saved value back to None. Fixed:
        # resolve_ss_claim_ages layers explicit override > whatever
        # `inputs` already has (the saved value) > None, per spouse
        # independently, and clamps to [62, 70].
        _jason_ss_claim_age, _justin_ss_claim_age = resolve_ss_claim_ages(
            inputs, jason_ss_claim_age, justin_ss_claim_age)
        if _jason_ss_claim_age is not None or _justin_ss_claim_age is not None:
            inputs = {**inputs, "jason_ss_claim_age": _jason_ss_claim_age, "justin_ss_claim_age": _justin_ss_claim_age}
        return _run_monte_carlo_two_age(inputs, accounts, jason_ret_age, justin_ret_age, ss_timing,
                                         life_events, surplus_allocations, portfolio_std,
                                         randomize_accumulation=randomize_accumulation)

    random.seed(42)  # reproducible

    jason_age  = inputs["jason_age"]
    justin_age = inputs["justin_age"]
    inflation  = inputs["inflation_rate"]
    pre_ret    = inputs["expected_return_pre_retirement"]
    post_ret   = inputs["expected_return_post_retirement"]
    income_today = inputs["retirement_income_today_dollars"]
    annual_hsa   = inputs["annual_hsa_contribution"]
    annual_rsu   = inputs["annual_rsu_value"]

    years_to_ret = max(0, ret_age - jason_age)
    # Second-earner gap income (2026-09-08, CALCULATION_CONTRACT.md
    # section 13, backlog item 1) — computed once here, same precedent as
    # pension_annual/income_at_ret below, and passed into every _run_single
    # call in the N-run loop.
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)
    _justin_years_to_retire = justin_years_to_retire_for(inputs, justin_age, years_to_ret)
    justin_gap_years, justin_gap_income_at_start = justin_gap_income_inputs(
        inputs, _justin_years_to_retire, years_to_ret, _salary_growth_pct)
    pension_annual  = pension_for_age(inputs, ret_age)
    # SS resolution (2026-09-08, CALCULATION_CONTRACT.md section 44,
    # milestone 2): resolve_ss_benefits replaces this file's own
    # previously-independent ss_timing ternary -- previously hardcoded
    # to the JUSTIN_SPOUSAL_ANNUAL/JUSTIN_SPOUSAL_AGE fallback constants
    # (both 0) inside _run_single regardless of what was actually
    # configured (external audit 2026-09-06), now read the same way
    # every other consumer does, PLUS the new opt-in continuous claim-
    # age support.
    jason_ss_annual, jason_ss_age, justin_ss_annual, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, jason_ss_claim_age, justin_ss_claim_age)
    income_at_ret   = income_today * ((1 + inflation) ** years_to_ret)

    # Pull bucket values from projection_engine — pass ret_age explicitly so
    # this works for any age, not just the default 55/60/65 anchors.
    # jason_ss_claim_age/justin_ss_claim_age forwarded so the internal
    # scenario label matches: run_retirement_projection reports "custom"
    # (not "early"/"delayed") when Jason's own claim age is set (see its
    # own docstring, section 44 milestone 1).
    from projection_engine import (run_retirement_projection)
    # run_retirement_projection now takes jason_ss_claim_age/
    # justin_ss_claim_age as EXPLICIT params (CALCULATION_CONTRACT.md
    # section 44, milestone 6/ninth follow-up finding 1) -- passed
    # directly below, no inputs-dict injection needed (and no risk of
    # an unrelated caller's inputs dict silently switching this call
    # into continuous-claim-age mode).
    _proj = run_retirement_projection(inputs, accounts, ret_ages=[ret_age], life_events=life_events,
                                       surplus_allocations=surplus_allocations,
                                       jason_ss_claim_age=jason_ss_claim_age, justin_ss_claim_age=justin_ss_claim_age)
    _ss_label = "custom" if jason_ss_claim_age is not None else ss_timing
    _scenario = next((s for s in _proj["scenarios"] if s["label"] == f"age_{ret_age}_{_ss_label}"), None)
    pretax_at_ret  = _scenario["pretax_at_retirement_exact"]
    roth_at_ret    = _scenario["roth_at_retirement_exact"]
    taxable_at_ret = _scenario["taxable_at_retirement_exact"]
    hsa_at_ret     = _scenario["hsa_at_retirement_exact"]

    # timeline_engine.build_timeline: same shared source _run_single uses
    # internally — end_age/retire_yrs/the chart's own age labels must
    # anchor to whichever is later, ret_age or the household's actual
    # current age, or a past-ret_age selection reports a wildly wrong
    # number of simulated years and mislabeled ages on the chart even
    # though _run_single's own internal loop is correct.
    timeline = build_timeline(jason_age, justin_age, ret_age, inputs.get("retirement_end_age"))
    withdrawal_start_age = timeline.effective_start_age
    end_age = timeline.end_age
    retire_yrs = timeline.retire_yrs
    N = 1000

    # Withdrawal-phase life events, split once outside the N-run loop —
    # the pre-retirement half was already folded into the bucket values
    # above via run_retirement_projection. retirement_year is already
    # correct unchanged: years_to_ret == withdrawal_start_age - jason_age
    # in both branches (years_to_ret is already max(0, ret_age-jason_age),
    # which equals withdrawal_start_age-jason_age whether or not the
    # clamp binds) -- same value as timeline.retirement_year.
    retirement_year = CURRENT_YEAR + years_to_ret
    _, post_life_events = _split_life_events(life_events, retirement_year)
    post_life_events = post_life_events + _post_retirement_asset_sale_events(inputs, jason_age, timeline.effective_start_age)

    successes = 0
    all_balances = []

    # Built once outside the N-run loop — doesn't depend on the loop
    # variable. Always populated (not gated to ret_age==55): healthcare_pre/
    # healthcare_post need to reach _run_single for every retirement age, not
    # just the bridge-eligible ones (see _run_single's own comment for the
    # in-between-age bug this fixes). bridge_years itself is no longer read
    # from here (2026-09-13) -- _run_single computes it as 65-ret_age; the
    # kids/bridge-income fields are harmless for ages >=65, where
    # _run_single's own `ret_age < 65` gate never reads them.
    _phase = {
        "kids_years":       inputs.get("kids_years_at_home_55", 0),
        "kids_annual_cost": inputs.get("kids_annual_cost", 0),
        "bridge_income":    inputs.get("bridge_income_55", 0),
        "healthcare_kids":  inputs.get("healthcare_kids", 0),
        "healthcare_pre":   inputs.get("healthcare_pre_medicare", 0),
        "healthcare_post":  inputs.get("healthcare_post_medicare", 0),
    }

    volatility = PORT_STD if portfolio_std is None else max(0.0, portfolio_std)
    for _ in range(N):
        returns = [random.gauss(post_ret, volatility) for _ in range(retire_yrs)]
        survived, balances, *_ = _run_single(
            pretax_at_ret, roth_at_ret, taxable_at_ret, hsa_at_ret,
            ret_age, jason_age, justin_age,
            pension_annual, jason_ss_annual, jason_ss_age,
            income_at_ret, inflation, post_ret, returns,
            phase_inputs=_phase,
            inputs=inputs,
            post_life_events=post_life_events,
            justin_ss_annual=justin_ss_annual,
            justin_ss_age=justin_ss_age,
            retirement_end_age=end_age,
            state_tax_rate=inputs.get("state_income_tax_rate", 0),
            justin_gap_years=justin_gap_years,
            justin_gap_income_at_start=justin_gap_income_at_start,
            salary_growth_pct=_salary_growth_pct,
            proportional=inputs.get("withdrawal_strategy") == "proportional",
        )
        if survived: successes += 1
        all_balances.append(balances)

    success_rate = round(successes / N * 100, 1)

    # Percentile bands — every 2 years for chart
    ages = list(range(withdrawal_start_age, end_age))
    p10, p25, p50, p75, p90 = [], [], [], [], []
    for yr in range(retire_yrs):
        vals = sorted(b[yr] if yr < len(b) else 0 for b in all_balances)
        p10.append({"age": ages[yr], "balance": vals[int(N*0.10)]})
        p25.append({"age": ages[yr], "balance": vals[int(N*0.25)]})
        p50.append({"age": ages[yr], "balance": vals[int(N*0.50)]})
        p75.append({"age": ages[yr], "balance": vals[int(N*0.75)]})
        p90.append({"age": ages[yr], "balance": vals[int(N*0.90)]})

    # Chart data combining percentiles
    chart = [{"age": ages[yr],
              "p10": p10[yr]["balance"], "p25": p25[yr]["balance"],
              "p50": p50[yr]["balance"],
              "p75": p75[yr]["balance"], "p90": p90[yr]["balance"]}
             for yr in range(0, retire_yrs, 2)]

    # Median depletion age
    median_run = sorted(all_balances, key=lambda b: b[-1])[N//2]
    depletion_age = end_age
    for i, bal in enumerate(median_run):
        if bal <= 0:
            depletion_age = withdrawal_start_age + i
            break

    return {
        "success_rate": success_rate,
        # Echo the assumptions that generated this result so a large change
        # in success rate is auditable from the result itself.
        "expected_return_pre_retirement": pre_ret,
        "expected_return_post_retirement": post_ret,
        "inflation_rate": inflation,
        "retirement_age": ret_age,
        "retirement_end_age": end_age,
        "ss_timing": ss_timing,
        "portfolio_at_retirement": round(pretax_at_ret + roth_at_ret + taxable_at_ret + hsa_at_ret),
        "median_final_balance": round(sorted(b[-1] for b in all_balances)[N//2]),
        # Upside highlight (2026-09-15) -- see the two-age variant's
        # identical comment.
        "p90_final_balance": round(sorted(b[-1] for b in all_balances)[int(N * 0.90)]),
        "median_depletion_age": depletion_age,
        "simulations": N,
        "chart": chart,
        # Second-earner gap income visibility (backlog P1,
        # CALCULATION_CONTRACT.md section 16) — same convention as SWR's
        # own new fields: this figure is deterministic (doesn't vary by
        # trial), so it's a single first-year/duration summary, not a
        # per-trial series. Monte Carlo has no per-year schedule for ANY
        # income source to attach a full series to either.
        "justin_gap_income_first_year": round(justin_gap_income_at_start),
        "justin_gap_years": justin_gap_years,
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
    }


def _run_stress_tests_two_age(inputs: Dict, accounts: List[Dict], jason_ret_age: int, justin_ret_age: int,
                               ss_timing: str, life_events: List[Dict], surplus_allocations: List[Dict]) -> Dict:
    """Two-age Stress Tests -- explicit, independent retirement ages for
    both spouses instead of run_stress_tests's single ret_age
    (CALCULATION_CONTRACT.md section 22). The 'base' scenario (post_ret
    every year) must reproduce run_two_dimensional_retirement_
    projection's own yearly balances exactly -- verified in
    test_two_age_monte_carlo_stress.py.

    Runs every scenario in the shared SCENARIOS dict, mirroring the
    single-axis run_stress_tests loop's own handling of each
    (independent review, 2026-09-08, "Incomplete scope" finding --
    stagflation_1970s/bridge_job_loss/ss_reduction were skipped in the
    first cut of this function; all three are implemented here now,
    not just the pure return-override scenarios):
    - stagflation_1970s: variable inflation, via inflation_mults threaded
      through to _run_single_two_age/two_age_spending_need_fn's shared
      cum_inflation curve (CALCULATION_CONTRACT.md section 23) --
      Social Security's own COLA uses the identical curve so the two
      stay consistent with each other during the scenario.
    - bridge_job_loss: re-projects starting balances with a shortened
      bridge_years_55, same as the single-axis version's own
      `if bridge_override is not None and ret_age == 55` re-projection,
      generalized to `jason_ret_age == 55` (bridge/kids timing is always
      anchored to Jason's own retirement, section 21).
    - ss_reduction: a scenario-level multiplier applied to both spouses'
      SS annual amount before calling _run_single_two_age, the same
      "compute a reduced scenario_ss, pass it as this call's own
      jason_ss_annual/justin_ss_annual" pattern the single-axis version
      already uses (and the same P1 fix that version needed for
      Justin's own benefit -- CALCULATION_CONTRACT.md external audit
      2026-09-06 -- applied here from the start, not as a separate
      follow-up)."""
    jason_age  = inputs["jason_age"]
    justin_age = inputs["justin_age"]
    inflation  = inputs["inflation_rate"]
    post_ret   = inputs["expected_return_post_retirement"]
    income_today = inputs["retirement_income_today_dollars"]
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)

    pension_annual = pension_for_age(inputs, jason_ret_age)
    # SS resolution (2026-09-08, CALCULATION_CONTRACT.md section 44,
    # milestone 5): resolve_ss_benefits, claim ages read off `inputs`
    # (see run_two_dimensional_retirement_projection's identical
    # convention -- the public dispatcher injects its own
    # jason_ss_claim_age/justin_ss_claim_age params into `inputs`
    # before delegating to this function).
    jason_ss_annual, jason_ss_age, justin_ss_annual, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, inputs.get("jason_ss_claim_age"), inputs.get("justin_ss_claim_age"))

    from projection_engine import run_two_dimensional_retirement_projection
    _proj = run_two_dimensional_retirement_projection(inputs, accounts, jason_ret_age=jason_ret_age,
                                                        justin_ret_age=justin_ret_age, ss_timing=ss_timing,
                                                        life_events=life_events,
                                                        surplus_allocations=surplus_allocations)
    pretax_at_start  = _proj["pretax_at_phase2_start"]
    roth_at_start    = _proj["roth_at_phase2_start"]
    taxable_at_start = _proj["taxable_at_phase2_start"]
    hsa_at_start     = _proj["hsa_at_phase2_start"]

    timeline = build_two_person_timeline(jason_age, justin_age, jason_ret_age, justin_ret_age,
                                          inputs.get("retirement_end_age"))
    phase2_start_age = jason_age + timeline.phase2_start_years
    phase3_start_age = jason_age + timeline.phase3_start_years
    end_age = timeline.end_age
    retire_yrs = timeline.retire_yrs

    retirement_year_for_events = timeline.retirement_year
    _, post_life_events = _split_life_events(life_events, retirement_year_for_events)
    post_life_events = post_life_events + _post_retirement_asset_sale_events(
        inputs, jason_age, phase2_start_age)

    base_returns = [post_ret] * retire_yrs
    base_survived, base_bals, *_ = _run_single_two_age(
        pretax_at_start, roth_at_start, taxable_at_start, hsa_at_start,
        timeline, inputs,
        pension_annual, jason_ss_annual, jason_ss_age,
        income_today, inflation, post_ret, base_returns,
        post_life_events=post_life_events,
        justin_ss_annual=justin_ss_annual,
        justin_ss_age=justin_ss_age,
        state_tax_rate=inputs.get("state_income_tax_rate", 0),
        salary_growth_pct=_salary_growth_pct,
    )

    results = {"base": {
        "label": f"Base Case ({post_ret * 100:g}% every year)",
        "survived": base_survived,
        "final_balance": base_bals[-1],
        "chart": [{"age": phase2_start_age+i, "balance": b} for i, b in enumerate(base_bals) if i % 2 == 0],
    }}

    for key, scenario in SCENARIOS.items():
        overrides  = scenario["overrides"]
        inf_mult   = scenario.get("inflation_mult", 1.0)
        ss_mult    = 1.0 - scenario.get("ss_reduction", 0.0)
        bridge_override = scenario.get("bridge_years_override", None)

        # Bridge job loss -- modify inputs copy, same as the single-axis
        # version's own sim_inputs pattern. Capped at the household's own
        # existing bridge_years_55 -- never extended (independent review,
        # 2026-09-08, third follow-up, P2): this scenario models the
        # bridge job ending EARLY, not lasting longer than planned.
        # Unconditionally setting it to 2 could ADD income for a
        # household that configured 0 or 1 bridge years, the opposite of
        # what "bridge job loss" means (reproduced: $30,000/yr bridge
        # income configured with 0 bridge years -- the stress scenario
        # invented $60,000 of income the household never actually has).
        sim_inputs = dict(inputs)
        if bridge_override is not None:
            # 2026-09-13: bridge duration is no longer the fixed
            # bridge_years_55 input -- the cap is now expressed directly
            # via bridge_years_override, applied on top of whatever the
            # computed 65-minus-retirement-age duration is.
            sim_inputs["bridge_years_override"] = bridge_override

        # External audit follow-up, 2026-09-09: "bridge_job_loss"'s
        # description was a fixed string ("Bridge job ends at age 57
        # instead of 60") regardless of the household's actual
        # bridge_years_55/bridge_income_55 config or retirement age --
        # the CALCULATION already correctly caps to 0 effect when there
        # is no real bridge job (the fix above, independent review
        # 2026-09-08 third follow-up), but the DESCRIPTION kept
        # claiming a scenario that wasn't actually happening, reading
        # as contradictory next to a "survives" result that just means
        # "nothing changed." Reproduced: retirement at 65 (bridge
        # income only ever applies at 55), description still said "age
        # 57 instead of 60." Overridden to say so explicitly rather
        # than run a no-op scenario under a misleading label.
        #
        # Follow-up (2026-09-09, later same day): the FIRST version of
        # this fix only checked bridge_years_55 <= 0 -- but the actual
        # re-projection just below (the only place this scenario has
        # any numeric effect) is separately gated to jason_ret_age ==
        # 55. A household WITH bridge years configured, viewed at any
        # OTHER retirement age, still hit the original bug: description
        # said "applicable," re-projection was skipped, numbers were a
        # no-op. Exactly the reproduction case this comment already
        # described, just missed by the first fix's condition. Now
        # gated on both.
        scenario_description = scenario["description"]
        if key == "bridge_job_loss" and inputs.get("bridge_income_55", 0) <= 0:
            scenario_description = "Not applicable to this scenario — no bridge job is modeled for this household (Settings has no bridge income configured)."
        elif key == "bridge_job_loss" and jason_ret_age >= 65:
            scenario_description = "Not applicable to this scenario — retiring at or after 65 means Medicare is already available, so there's no bridge period to lose."
        elif key == "bridge_job_loss":
            # See the single-axis copy's identical comment (follow-up
            # audit finding, 2026-09-14) -- the literal "age 57 instead
            # of 60 -- 3 years" text was written for the old fixed 5-year
            # bridge model and is wrong for every ret_age under the
            # 2026-09-13 `65 - ret_age` duration formula.
            normal_years = max(0, 65 - jason_ret_age)
            stressed_years = min(normal_years, bridge_override) if bridge_override is not None else normal_years
            years_cut = normal_years - stressed_years
            if years_cut <= 0:
                scenario_description = (
                    f"Not applicable to this scenario — at retirement age {jason_ret_age}, the base plan's own "
                    f"bridge already ends by age {jason_ret_age + normal_years}, so there's no early loss left to model."
                )
            else:
                scenario_description = (
                    f"Bridge job ends at age {jason_ret_age + stressed_years} instead of {jason_ret_age + normal_years} — "
                    f"{years_cut} year{'s' if years_cut != 1 else ''} of full retirement costs early"
                )

        scenario_jason_ss  = jason_ss_annual * ss_mult
        scenario_justin_ss = justin_ss_annual * ss_mult

        returns = []
        inf_mults = []
        for yr in range(retire_yrs):
            if yr in overrides:
                returns.append(overrides[yr])
                inf_mults.append(inf_mult if yr < 10 else 1.0)
            else:
                returns.append(post_ret)
                inf_mults.append(1.0)

        # Re-project starting balances if bridge years changed -- bridge/
        # kids timing is anchored to Jason's own retirement (section 21),
        # so the single-axis version's `ret_age < 65` gate (2026-09-13)
        # becomes `jason_ret_age < 65` here.
        if bridge_override is not None and jason_ret_age < 65:
            _proj2 = run_two_dimensional_retirement_projection(sim_inputs, accounts, jason_ret_age=jason_ret_age,
                                                                 justin_ret_age=justin_ret_age, ss_timing=ss_timing,
                                                                 life_events=life_events,
                                                                 surplus_allocations=surplus_allocations)
            sim_pretax  = _proj2["pretax_at_phase2_start"]
            sim_roth    = _proj2["roth_at_phase2_start"]
            sim_taxable = _proj2["taxable_at_phase2_start"]
            sim_hsa     = _proj2["hsa_at_phase2_start"]
        else:
            sim_pretax, sim_roth, sim_taxable, sim_hsa = pretax_at_start, roth_at_start, taxable_at_start, hsa_at_start

        if key == "early_sequence":
            # Lazy branch, not dict.get's eager default arg -- a short
            # two-age horizon (retire_yrs <= len(overrides)) means every
            # yr is already covered by `overrides` and normal_returns is
            # never actually indexed, but dict.get() would still
            # evaluate an out-of-range index as its (unused) default
            # argument every iteration and crash regardless.
            normal_returns = [random.gauss(post_ret, PORT_STD) for _ in range(max(0, retire_yrs - len(overrides)))]
            normal_returns.sort()
            returns = [overrides[yr] if yr in overrides else normal_returns[max(0, yr-len(overrides))]
                       for yr in range(retire_yrs)]

        # Same "only actually reduced for the ss_reduction scenario"
        # gating the single-axis version uses -- every other scenario
        # keeps the real jason_ss_annual/justin_ss_annual unchanged.
        run_jason_ss  = scenario_jason_ss  if scenario.get("ss_reduction") else jason_ss_annual
        run_justin_ss = scenario_justin_ss if scenario.get("ss_reduction") else justin_ss_annual

        survived, bals, *_ = _run_single_two_age(
            sim_pretax, sim_roth, sim_taxable, sim_hsa,
            timeline, sim_inputs,
            pension_annual, run_jason_ss, jason_ss_age,
            income_today, inflation, post_ret, returns,
            post_life_events=post_life_events,
            justin_ss_annual=run_justin_ss,
            justin_ss_age=justin_ss_age,
            state_tax_rate=inputs.get("state_income_tax_rate", 0),
            salary_growth_pct=_salary_growth_pct,
            inflation_mults=inf_mults,
        )
        dep_age = end_age
        for i, b in enumerate(bals):
            if b <= 0:
                dep_age = phase2_start_age + i
                break

        results[key] = {
            "label": scenario["label"],
            "description": scenario_description,
            "survived": survived,
            "final_balance": bals[-1],
            "depletion_age": dep_age,
            "lowest_balance": min(bals),
            "lowest_balance_age": phase2_start_age + bals.index(min(bals)),
            "chart": [{"age": phase2_start_age+i, "balance": b, "base": base_bals[i]}
                      for i, b in enumerate(bals) if i % 2 == 0],
        }

    _, still_working_income_at_start = two_age_still_working_income_inputs(inputs, timeline, _salary_growth_pct)

    return {
        "scenarios": results,
        "mode": "two_age",
        "jason_ret_age": jason_ret_age,
        "justin_ret_age": justin_ret_age,
        "phase2_start_age": phase2_start_age,
        "phase3_start_age": phase3_start_age,
        "later_retiree": timeline.later_retiree,
        "retirement_end_age": end_age,
        "ss_timing": ss_timing,
        "portfolio_at_retirement": round(pretax_at_start + roth_at_start + taxable_at_start + hsa_at_start),
        "still_working_spouse_income_first_year": round(still_working_income_at_start),
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
        "account_ownership_limitation": _proj["account_ownership_limitation"],
    }


def run_stress_tests(inputs: Dict, accounts: List[Dict], ret_age: int = 60, ss_timing: str = "early",
                      life_events: List[Dict] = None, surplus_allocations: List[Dict] = None,
                      jason_ret_age: int = None, justin_ret_age: int = None,
                      jason_ss_claim_age: int = None, justin_ss_claim_age: int = None) -> Dict:
    """Run deterministic stress test scenarios.

    life_events: see run_monte_carlo — same optional, defaults-to-no-op
    wiring.

    surplus_allocations: see run_monte_carlo — same optional,
    starting-balance-only wiring.

    jason_ret_age/justin_ret_age: see run_monte_carlo's identical
    params -- both required together, delegates to
    _run_stress_tests_two_age, completely unaffected when left at their
    None default (2026-09-08, CALCULATION_CONTRACT.md section 22).

    jason_ss_claim_age/justin_ss_claim_age: see run_monte_carlo's
    identical params (2026-09-08, CALCULATION_CONTRACT.md section 44,
    milestone 2) -- opt-in continuous SS claiming age, None-default
    leaves existing ss_timing behavior completely unchanged."""
    if _require_both_two_age_or_neither(jason_ret_age, justin_ret_age):
        # Independent review, 2026-09-08, ninth follow-up, finding 1 (P1):
        # the old version here blindly overwrote BOTH spouses' claim-age
        # fields with this call's own explicit params, even when only
        # ONE spouse was actually being overridden -- silently clearing
        # the OTHER spouse's own saved value back to None. Fixed:
        # resolve_ss_claim_ages layers explicit override > whatever
        # `inputs` already has (the saved value) > None, per spouse
        # independently, and clamps to [62, 70].
        _jason_ss_claim_age, _justin_ss_claim_age = resolve_ss_claim_ages(
            inputs, jason_ss_claim_age, justin_ss_claim_age)
        if _jason_ss_claim_age is not None or _justin_ss_claim_age is not None:
            inputs = {**inputs, "jason_ss_claim_age": _jason_ss_claim_age, "justin_ss_claim_age": _justin_ss_claim_age}
        return _run_stress_tests_two_age(inputs, accounts, jason_ret_age, justin_ret_age, ss_timing,
                                          life_events, surplus_allocations)

    jason_age  = inputs["jason_age"]
    justin_age = inputs["justin_age"]
    inflation  = inputs["inflation_rate"]
    pre_ret    = inputs["expected_return_pre_retirement"]
    post_ret   = inputs["expected_return_post_retirement"]
    income_today = inputs["retirement_income_today_dollars"]
    annual_hsa   = inputs["annual_hsa_contribution"]
    annual_rsu   = inputs["annual_rsu_value"]

    years_to_ret   = max(0, ret_age - jason_age)
    # See run_monte_carlo's identical comment — second-earner gap income
    # (2026-09-08, CALCULATION_CONTRACT.md section 13, backlog item 1),
    # computed once here and passed into every _run_single call below.
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)
    _justin_years_to_retire = justin_years_to_retire_for(inputs, justin_age, years_to_ret)
    justin_gap_years, justin_gap_income_at_start = justin_gap_income_inputs(
        inputs, _justin_years_to_retire, years_to_ret, _salary_growth_pct)
    pension_annual  = pension_for_age(inputs, ret_age)
    # SS resolution — see run_monte_carlo's identical comment (section
    # 44, milestone 2). Previously hardcoded to 0 inside _run_single
    # regardless of Settings (external audit 2026-09-06).
    jason_ss_annual, jason_ss_age, justin_ss_annual, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, jason_ss_claim_age, justin_ss_claim_age)
    income_at_ret   = income_today * ((1 + inflation) ** years_to_ret)

    from projection_engine import run_retirement_projection
    # run_retirement_projection now takes jason_ss_claim_age/
    # justin_ss_claim_age as EXPLICIT params (CALCULATION_CONTRACT.md
    # section 44, milestone 6/ninth follow-up finding 1) -- passed
    # directly below, no inputs-dict injection needed (and no risk of
    # an unrelated caller's inputs dict silently switching this call
    # into continuous-claim-age mode).
    _proj = run_retirement_projection(inputs, accounts, ret_ages=[ret_age], life_events=life_events,
                                       surplus_allocations=surplus_allocations,
                                       jason_ss_claim_age=jason_ss_claim_age, justin_ss_claim_age=justin_ss_claim_age)
    _ss_label = "custom" if jason_ss_claim_age is not None else ss_timing
    _scenario = next(s for s in _proj["scenarios"] if s["label"] == f"age_{ret_age}_{_ss_label}")
    pretax_at_ret  = _scenario["pretax_at_retirement_exact"]
    roth_at_ret    = _scenario["roth_at_retirement_exact"]
    taxable_at_ret = _scenario["taxable_at_retirement_exact"]
    hsa_at_ret     = _scenario["hsa_at_retirement_exact"]

    # timeline_engine.build_timeline: same shared source run_monte_carlo
    # uses — end_age/retire_yrs and every chart/depletion-age label below
    # must anchor to whichever is later, ret_age or the household's
    # actual current age.
    timeline = build_timeline(jason_age, justin_age, ret_age, inputs.get("retirement_end_age"))
    withdrawal_start_age = timeline.effective_start_age
    end_age = timeline.end_age
    retire_yrs = timeline.retire_yrs

    # Withdrawal-phase life events, split once — the pre-retirement half
    # is already folded into the bucket values above.
    retirement_year = CURRENT_YEAR + years_to_ret
    _, post_life_events = _split_life_events(life_events, retirement_year)
    post_life_events = post_life_events + _post_retirement_asset_sale_events(inputs, jason_age, timeline.effective_start_age)

    # Base case — deterministic at post_ret every year
    base_returns = [post_ret] * retire_yrs
    _phase_base = {
        "kids_years":       inputs.get("kids_years_at_home_55", 0),
        "kids_annual_cost": inputs.get("kids_annual_cost", 0),
        "bridge_income":    inputs.get("bridge_income_55", 0),
        "healthcare_kids":  inputs.get("healthcare_kids", 0),
        "healthcare_pre":   inputs.get("healthcare_pre_medicare", 0),
        "healthcare_post":  inputs.get("healthcare_post_medicare", 0),
    }  # always populated -- see _run_single's comment on the in-between-age fix
    base_survived, base_bals, *_ = _run_single(
        pretax_at_ret, roth_at_ret, taxable_at_ret, hsa_at_ret,
        ret_age, jason_age, justin_age,
        pension_annual, jason_ss_annual, jason_ss_age,
        income_at_ret, inflation, post_ret, base_returns,
        phase_inputs=_phase_base,
        inputs=inputs,
        post_life_events=post_life_events,
        justin_ss_annual=justin_ss_annual,
        justin_ss_age=justin_ss_age,
        retirement_end_age=end_age,
        state_tax_rate=inputs.get("state_income_tax_rate", 0),
        justin_gap_years=justin_gap_years,
        justin_gap_income_at_start=justin_gap_income_at_start,
        salary_growth_pct=_salary_growth_pct,
        proportional=inputs.get("withdrawal_strategy") == "proportional",
    )

    results = {"base": {
        "label": f"Base Case ({post_ret * 100:g}% every year)",
        "survived": base_survived,
        "final_balance": base_bals[-1],
        "chart": [{"age": withdrawal_start_age+i, "balance": b} for i, b in enumerate(base_bals) if i%2==0],
    }}

    for key, scenario in SCENARIOS.items():
        overrides  = scenario["overrides"]
        inf_mult   = scenario.get("inflation_mult", 1.0)
        ss_mult    = 1.0 - scenario.get("ss_reduction", 0.0)
        bridge_override = scenario.get("bridge_years_override", None)

        # For bridge job loss — modify inputs copy. Capped at the
        # household's own existing bridge_years_55 -- never extended
        # (independent review, 2026-09-08, third follow-up, P2, found
        # via the two-age copy of this same code -- the identical bug
        # was already present here, the copy's source): this scenario
        # models the bridge job ending EARLY, not lasting longer than
        # planned. Unconditionally setting it to 2 could ADD income for
        # a household that configured 0 or 1 bridge years.
        sim_inputs = dict(inputs)
        if bridge_override is not None:
            # 2026-09-13: bridge duration is no longer the fixed
            # bridge_years_55 input -- the cap is now expressed directly
            # via bridge_years_override, applied on top of whatever the
            # computed 65-minus-retirement-age duration is.
            sim_inputs["bridge_years_override"] = bridge_override

        # External audit follow-up, 2026-09-09: see the two-age copy's
        # identical comment above -- "bridge_job_loss"'s description
        # was a fixed string regardless of whether this household
        # actually has a bridge job configured. Later follow-up (same
        # day): also gate on ret_age == 55, matching the re-projection
        # gate just below -- bridge_years_55 > 0 alone doesn't make this
        # scenario applicable at any OTHER retirement age.
        scenario_description = scenario["description"]
        if key == "bridge_job_loss" and inputs.get("bridge_income_55", 0) <= 0:
            scenario_description = "Not applicable to this scenario — no bridge job is modeled for this household (Settings has no bridge income configured)."
        elif key == "bridge_job_loss" and ret_age >= 65:
            scenario_description = "Not applicable to this scenario — retiring at or after 65 means Medicare is already available, so there's no bridge period to lose."
        elif key == "bridge_job_loss":
            # The literal "age 57 instead of 60 — 3 years" text on the
            # SCENARIOS template above was written for the OLD fixed
            # 5-year (55->60) bridge model. The 2026-09-13 generalization
            # (bridge now runs `65 - ret_age` years, capped to
            # bridge_years_override=2 here) made that string wrong for
            # every retirement age except by coincidence -- it named the
            # wrong "instead of" age and the wrong year count regardless
            # of ret_age (follow-up audit finding, 2026-09-14). Computed
            # fresh from the actual duration this scenario models.
            normal_years = max(0, 65 - ret_age)
            stressed_years = min(normal_years, bridge_override) if bridge_override is not None else normal_years
            years_cut = normal_years - stressed_years
            if years_cut <= 0:
                scenario_description = (
                    f"Not applicable to this scenario — at retirement age {ret_age}, the base plan's own bridge "
                    f"already ends by age {ret_age + normal_years}, so there's no early loss left to model."
                )
            else:
                scenario_description = (
                    f"Bridge job ends at age {ret_age + stressed_years} instead of {ret_age + normal_years} — "
                    f"{years_cut} year{'s' if years_cut != 1 else ''} of full retirement costs early"
                )

        # For SS reduction. Independent review, 2026-09-08, ninth
        # follow-up, finding 2 (P1): scenario_justin_ss used to reduce
        # Justin's RAW FRA input (inputs.get("justin_social_security"))
        # instead of his RESOLVED, claiming-age-selected benefit
        # (justin_ss_annual) -- with an early claim age already below
        # FRA, applying a further "reduction" to the un-adjusted FRA
        # figure could produce a stressed benefit HIGHER than the real
        # unstressed one. Reproduced: $10,500 selected (Justin's own
        # resolved benefit at 62) vs. $15,000 FRA -- the old "25%
        # reduction" paid $15,000*0.75=$11,250, more than the correct,
        # already-lower $10,500. Fixed to match two-age mode's own
        # already-correct treatment (line ~1873 above).
        scenario_ss = jason_ss_annual * ss_mult
        scenario_justin_ss = justin_ss_annual * ss_mult

        returns = []
        inf_mults = []
        for yr in range(retire_yrs):
            if yr in overrides:
                returns.append(overrides[yr])
                inf_mults.append(inf_mult if yr < 10 else 1.0)
            else:
                returns.append(post_ret)
                inf_mults.append(1.0)

        # Re-project buckets if bridge years changed (2026-09-13: widened
        # from exactly ret_age==55 to any pre-65 retirement age)
        if bridge_override is not None and ret_age < 65:
            _proj2 = run_retirement_projection(sim_inputs, accounts, ret_ages=[ret_age], life_events=life_events,
                                                surplus_allocations=surplus_allocations)
            _s2 = next(s for s in _proj2["scenarios"] if s["label"] == f"age_{ret_age}_{ss_timing}")
            sim_pretax  = _s2["pretax_at_retirement_exact"]
            sim_roth    = _s2["roth_at_retirement_exact"]
            sim_taxable = _s2["taxable_at_retirement_exact"]
            sim_hsa     = _s2["hsa_at_retirement_exact"]
        else:
            sim_pretax, sim_roth, sim_taxable, sim_hsa = pretax_at_ret, roth_at_ret, taxable_at_ret, hsa_at_ret

        # For early sequence risk — sort worst returns to front
        if key == "early_sequence":
            normal_returns = [random.gauss(post_ret, PORT_STD) for _ in range(retire_yrs - len(overrides))]
            normal_returns.sort()  # worst first after the override years
            seq_returns = [overrides.get(yr, normal_returns[max(0, yr-len(overrides))]) for yr in range(retire_yrs)]
            returns = seq_returns

        # Use scenario SS for ss_reduction scenario — previously only
        # Jason's benefit was ever actually reduced and passed through;
        # scenario_justin_ss was computed above but never used, so the "SS
        # Cut 25%" stress scenario silently left Justin's spousal benefit
        # at its full, un-cut value (external audit 2026-09-06, same
        # hardcoded/unwired-spousal-SS root cause as run_monte_carlo's fix
        # above).
        run_ss = scenario_ss if scenario.get("ss_reduction") else jason_ss_annual
        run_justin_ss = scenario_justin_ss if scenario.get("ss_reduction") else justin_ss_annual

        _phase_st = {
            # bridge_years_override (2026-09-13): carries the bridge_job_loss
            # scenario's cap through to _run_single, which computes the
            # normal (uncapped) duration itself as 65-ret_age.
            "bridge_years_override": sim_inputs.get("bridge_years_override"),
            "kids_years":       inputs.get("kids_years_at_home_55", 0),
            "kids_annual_cost": inputs.get("kids_annual_cost", 0),
            "bridge_income":    inputs.get("bridge_income_55", 0),
            "healthcare_kids":  inputs.get("healthcare_kids", 0),
            "healthcare_pre":   inputs.get("healthcare_pre_medicare", 0),
            "healthcare_post":  inputs.get("healthcare_post_medicare", 0),
        }  # always populated -- see _run_single's comment on the in-between-age fix
        scen_survived, bals, ptx, rth, txb = _run_single(
            sim_pretax, sim_roth, sim_taxable, sim_hsa,
            ret_age, jason_age, justin_age,
            pension_annual, run_ss, jason_ss_age,
            income_at_ret, inflation, post_ret, returns, inf_mults,
            phase_inputs=_phase_st,
            inputs=sim_inputs,
            post_life_events=post_life_events,
            justin_ss_annual=run_justin_ss,
            justin_ss_age=justin_ss_age,
            retirement_end_age=end_age,
            state_tax_rate=inputs.get("state_income_tax_rate", 0),
            justin_gap_years=justin_gap_years,
            justin_gap_income_at_start=justin_gap_income_at_start,
            salary_growth_pct=_salary_growth_pct,
            proportional=inputs.get("withdrawal_strategy") == "proportional",
        )

        # Find depletion age
        dep_age = end_age
        for i, b in enumerate(bals):
            if b <= 0:
                dep_age = withdrawal_start_age + i
                break

        results[key] = {
            "label": scenario["label"],
            "description": scenario_description,
            "survived": scen_survived,
            "final_balance": bals[-1],
            "depletion_age": dep_age,
            "lowest_balance": min(bals),
            "lowest_balance_age": withdrawal_start_age + bals.index(min(bals)),
            "chart": [{"age": withdrawal_start_age+i, "balance": b, "base": base_bals[i]}
                      for i, b in enumerate(bals) if i%2==0],
        }

    return {
        "retirement_age": ret_age,
        "retirement_end_age": end_age,
        "ss_timing": ss_timing,
        "scenarios": results,
        # Second-earner gap income visibility (backlog P1,
        # CALCULATION_CONTRACT.md section 16) — same convention as Monte
        # Carlo's own new fields, shared across every named scenario
        # below (the gap-income figure itself doesn't vary by scenario,
        # only the market-return sequence does).
        "justin_gap_income_first_year": round(justin_gap_income_at_start),
        "justin_gap_years": justin_gap_years,
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
    }


def _progressive_federal_tax(taxable_income: float, brackets) -> float:
    """Total federal ordinary-income tax owed on `taxable_income` under a
    progressive bracket table (a list of (rate, cap) tuples, cumulative
    caps, same shape as retirement_tools_engine.ORDINARY_BRACKETS_MFJ_2026)
    -- independent review, 2026-09-08, Roth Conversion follow-up, P1/P2:
    no consumer in this codebase had a real progressive-tax calculator
    before this (every existing withdrawal-phase consumer, single-axis
    and two-age, only ever prices a MARGINAL rate via
    _pretax_marginal_tax_rate, appropriate for "what rate applies to the
    NEXT dollar," not "what's owed on this whole amount"). `taxable_income`
    is assumed already net of any standard deduction, matching this
    file's own base_taxable convention. Returns 0 for taxable_income<=0
    (a standard deduction that more than offsets income means no tax, not
    a negative one)."""
    if taxable_income <= 0:
        return 0.0
    tax = 0.0
    prev_cap = 0.0
    for rate, cap in brackets:
        if taxable_income > cap:
            tax += (cap - prev_cap) * rate
            prev_cap = cap
        else:
            tax += (taxable_income - prev_cap) * rate
            break
    return tax


def _incremental_conversion_tax(pre_conversion_taxable: float, conversion_amount: float,
                                 state_tax_rate: float, brackets) -> float:
    """The conversion's OWN tax cost -- tax(base + conversion) -
    tax(base), not a flat rate x amount (independent review, 2026-09-08,
    Roth Conversion follow-up, P2: reproduced, $0 other taxable income,
    a $243,600 conversion costs $35,932 under the real progressive table,
    not the $53,592 a flat 22% charged -- a materially wrong price for
    every conversion this tool ever recommends, distorting both
    affordability and the reported benefit). `pre_conversion_taxable` may
    be negative (unused standard-deduction room from a low-income year,
    this file's own base_taxable convention) -- floored at 0 on both
    sides of the subtraction, so a conversion first "fills" any leftover
    deduction room tax-free before progressive rates apply, exactly the
    way a real tax return works. State tax is a flat additional rate on
    the conversion amount itself (the same flat-rate-on-top convention
    _pretax_marginal_tax_rate already uses elsewhere in this file --
    no state bracket table exists to make this progressive too)."""
    pre  = max(0.0, pre_conversion_taxable)
    post = max(0.0, pre_conversion_taxable + conversion_amount)
    federal = _progressive_federal_tax(post, brackets) - _progressive_federal_tax(pre, brackets)
    return federal + conversion_amount * max(0.0, state_tax_rate)


def _max_conversion_for_tax_budget(pre_conversion_taxable: float, budget: float,
                                    state_tax_rate: float, brackets) -> float:
    """The largest conversion whose OWN incremental tax (see
    _incremental_conversion_tax) fits within `budget` (available taxable
    cash) -- replaces the old flat `budget / TAX_BRACKET_22` affordability
    cap, which priced every dollar at the top bracket's own rate
    regardless of how much of the conversion actually lands in cheaper,
    lower brackets. Walks the bracket table from `pre_conversion_taxable`
    (floored at 0) upward, greedily filling each bracket's remaining room
    until the budget runs out, mirroring the same greedy-fill logic
    room_in_22 already expresses as a policy choice, but applied to a
    dollar budget instead of a bracket-top target.

    free_room (independent review, 2026-09-08, Roth Conversion
    follow-up, second pass): when `pre_conversion_taxable` is negative
    (this file's own convention for unused standard-deduction room —
    _incremental_conversion_tax already floors both sides of its own
    subtraction at 0, so a conversion "fills" that leftover deduction
    tax-free before any bracket rate applies), this cap used to floor
    `pre` at 0 and start walking brackets from $0 immediately, silently
    dropping that free zone — understating how much a low-taxable-
    income household could actually afford to convert on a given
    budget, inconsistent with _incremental_conversion_tax's own
    formula.

    free_room is only free of FEDERAL tax, not state (independent
    review, 2026-09-08, third follow-up, P1): _incremental_conversion_tax
    charges state_tax_rate on the ENTIRE conversion amount, including
    whatever portion falls in this free zone -- state tax was never
    netted against the federal standard deduction to begin with. The
    first fix above treated the whole free zone as costing nothing
    REGARDLESS of budget, so with $0 taxable cash and a nonzero state
    rate this cap still returned the full free_room as "affordable"
    even though the actual state-tax bill on that amount had nowhere to
    be paid from -- reproduced: $0 cash, 5% state tax, $32,200 unused
    deduction -- this used to say $32,200 was affordable (state tax
    ignored), but the real state-tax cost ($1,610) then had nowhere to
    come from and silently ate into Roth via simulate_conversion's own
    conversion_shortfall fallback, contradicting the stated
    taxable-cash-only funding policy. Fixed: the free zone's own state-
    tax cost is now checked against the budget exactly like every taxed
    bracket below it, using the same greedy-fill logic."""
    state_tax_rate = max(0.0, state_tax_rate)
    budget = max(0.0, budget)
    free_room = max(0.0, -pre_conversion_taxable)
    if state_tax_rate > 0:
        affordable_free = min(free_room, budget / state_tax_rate)
        remaining_budget = budget - affordable_free * state_tax_rate
    else:
        affordable_free = free_room
        remaining_budget = budget
    pre = max(0.0, pre_conversion_taxable)
    total_convertible = affordable_free
    prev_cap = 0.0
    for rate, cap in brackets:
        if cap <= pre:
            prev_cap = cap
            continue
        bracket_start = max(prev_cap, pre)
        bracket_room  = cap - bracket_start
        effective_rate = rate + max(0.0, state_tax_rate)
        if effective_rate <= 0:
            total_convertible += bracket_room if bracket_room != float("inf") else 0.0
            prev_cap = cap
            continue
        cost_of_full_bracket = bracket_room * effective_rate if bracket_room != float("inf") else float("inf")
        if cost_of_full_bracket <= remaining_budget:
            total_convertible += bracket_room
            remaining_budget -= cost_of_full_bracket
            prev_cap = cap
        else:
            total_convertible += remaining_budget / effective_rate
            remaining_budget = 0.0
            break
    return total_convertible


def _run_roth_conversion_analysis_two_age(inputs: Dict, accounts: List[Dict], jason_ret_age: int, justin_ret_age: int,
                                           ss_timing: str, life_events: List[Dict],
                                           surplus_allocations: List[Dict],
                                           custom_annual_conversion: float = None) -> Dict:
    """Two-age Roth Conversion -- explicit, independent retirement ages
    for both spouses instead of run_roth_conversion_analysis's single
    ret_age (CALCULATION_CONTRACT.md section 30, written and committed
    before any of this existed). Reuses the exact shared timeline/
    income/spending/withdrawal helpers section 25-29's SWR work already
    established -- two_age_pension_for_year, two_age_spending_need_fn,
    two_age_still_working_income_inputs, justin_gap_income_for_year,
    build_two_person_timeline, run_two_dimensional_retirement_projection
    for starting balances -- no second, independent set of formulas.

    Per section 30's contract: gross wages/bonus/RSU income (either
    spouse) is folded ONLY into the spending-need offset
    (still_working_income_this_year), never into base_taxable/
    room_in_22, in either direction -- exactly the existing single-axis
    behavior. The conversion window runs from phase2_start_age (the
    earlier retiree's own retirement, same anchor every other two-age
    withdrawal-phase consumer uses) through RMD_START_AGE (still
    Jason-anchored -- RMDs and the pretax account being converted are
    Jason-anchored throughout this entire app, unchanged). Per-year
    order (income offsets need, simulate_withdrawal_year runs the
    waterfall with growth applied last, simulate_conversion layers on
    the already-grown closing state) is identical to single-axis,
    unmodified.

    custom_annual_conversion (2026-09-13, CALCULATION_CONTRACT.md
    section 82): an explicit per-year conversion target, e.g. "$100,000
    every year" -- replaces the auto "fill the 22% bracket" target
    (room_in_22) each year when set; still capped by the same
    affordability guards (post-draw pretax balance, tax-budget-affordable
    ceiling) as the auto target always was, so a custom amount can never
    over-convert past what's actually there or leave its own tax bill
    unfunded. None (the default) is a complete no-op -- every existing
    caller's behavior is unchanged."""
    inflation    = inputs["inflation_rate"]
    post_ret     = inputs["expected_return_post_retirement"]
    income_today = inputs["retirement_income_today_dollars"]
    jason_age    = inputs["jason_age"]
    justin_age   = inputs["justin_age"]
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)
    state_tax_rate = inputs.get("state_income_tax_rate", 0) or 0

    pension_annual = pension_for_age(inputs, jason_ret_age)
    # SS resolution (2026-09-08, CALCULATION_CONTRACT.md section 44,
    # milestone 5): resolve_ss_benefits, claim ages read off `inputs`
    # (see run_two_dimensional_retirement_projection's identical
    # convention -- the public dispatcher injects its own
    # jason_ss_claim_age/justin_ss_claim_age params into `inputs`
    # before delegating to this function).
    jason_ss_annual, jason_ss_age, justin_ss_annual, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, inputs.get("jason_ss_claim_age"), inputs.get("justin_ss_claim_age"))

    from retirement_tools_engine import ORDINARY_BRACKETS_MFJ_2026, STD_DEDUCTION_MFJ_2026
    BRACKET_TOP_22  = next(cap for rate, cap in ORDINARY_BRACKETS_MFJ_2026 if rate == 0.22)
    STD_DEDUCTION   = STD_DEDUCTION_MFJ_2026
    # TAX_BRACKET_22 (a flat 22% conversion-tax rate) is gone -- the
    # conversion's own tax is now computed progressively via
    # _incremental_conversion_tax/_max_conversion_for_tax_budget below
    # (independent review, 2026-09-08, Roth Conversion follow-up, P2).
    # TAX_BRACKET_24 remains -- the future-RMD-tax-avoided ESTIMATE is a
    # deliberately simplified flat-rate figure, unchanged, matching
    # single-axis's own documented convention (and the frontend's own
    # "Estimate assumes a 24% marginal rate" disclosure).
    TAX_BRACKET_24  = 0.24
    RMD_START_AGE   = rmd_start_age(jason_age)

    from projection_engine import run_two_dimensional_retirement_projection
    _proj = run_two_dimensional_retirement_projection(inputs, accounts, jason_ret_age=jason_ret_age,
                                                        justin_ret_age=justin_ret_age, ss_timing=ss_timing,
                                                        life_events=life_events,
                                                        surplus_allocations=surplus_allocations)
    pretax_at_start  = _proj["pretax_at_phase2_start"]
    roth_at_start    = _proj["roth_at_phase2_start"]
    taxable_at_start = _proj["taxable_at_phase2_start"]

    # No retirement_end_age passed here -- build_two_person_timeline's
    # own end_age is floored at `phase2_start_age + 1` (every OTHER
    # two-age consumer needs at least one withdrawal-loop year, since
    # "already retired" never means "zero years of retirement"), which
    # would silently force this window to at least 1 year even for a
    # household already AT or PAST RMD age, where zero is the correct
    # answer. conversion_years is computed directly instead, using only
    # phase2_start_years (unaffected by end_age/retire_yrs) -- the same
    # `age()`/`justin_age_at()`/`jason_effective_start_age` helpers below
    # don't depend on end_age either, so this is still the one shared
    # timeline object, just not relying on its retire_yrs field for a
    # horizon it was never designed to express.
    timeline = build_two_person_timeline(jason_age, justin_age, jason_ret_age, justin_ret_age)
    phase2_start_age = jason_age + timeline.phase2_start_years
    phase3_start_age = jason_age + timeline.phase3_start_years
    jason_effective_start_age = timeline.jason_effective_start_age
    conversion_years = max(0, RMD_START_AGE - phase2_start_age)

    retirement_year_for_events = timeline.retirement_year
    _, post_events = _split_life_events(life_events, retirement_year_for_events)
    post_events = post_events + _post_retirement_asset_sale_events(inputs, jason_age, phase2_start_age)

    # Spending-band audit (2026-09-14, section 85): Roth Conversion
    # Analysis and Tax Efficiency Analysis are both documented out of
    # scope for the spending curve -- see the SWR call site's identical
    # comment above (_household_spending_success_rate_two_age).
    need_for_year = two_age_spending_need_fn(
        {**inputs, "spending_slowgo_dollars": 0, "spending_nogo_dollars": 0},
        income_today, inflation, timeline)
    phase2_duration_years, still_working_income_at_start = two_age_still_working_income_inputs(
        inputs, timeline, _salary_growth_pct)

    # The still-working spouse's GROSS income (salary + bonus + RSU),
    # for taxable-income/bracket-capacity purposes -- independent
    # review, 2026-09-08, Roth Conversion follow-up, second pass:
    # dividing the net spending-offset figure back out by
    # SECOND_EARNER_NET_OF_TAX_FACTOR (the first pass's approach) only
    # ever recovered the SALARY component, since
    # two_age_still_working_income_inputs itself only reads w2_salary/
    # justin_w2_salary -- bonus and RSU compensation (annual_bonus_pct/
    # annual_rsu_value, justin_annual_bonus_pct/justin_annual_rsu_value
    # -- the same fields run_two_dimensional_retirement_projection's own
    # accumulation-phase math already reads for this exact spouse) never
    # entered base_taxable at all. Computed independently here (same
    # later_retiree branching two_age_still_working_income_inputs uses,
    # since that helper has no gross-including variant), then run
    # through the same justin_gap_income_for_year per-year lookup every
    # other two-age gap-income figure already uses -- one shared
    # per-year formula, just fed a different "at_start" base.
    if timeline.later_retiree == "justin":
        _still_working_salary = inputs.get("justin_w2_salary", 0)
        _still_working_bonus  = _still_working_salary * inputs.get("justin_annual_bonus_pct", 0)
        _still_working_rsu    = inputs.get("justin_annual_rsu_value", 0)
    elif timeline.later_retiree == "jason":
        _still_working_salary = inputs.get("w2_salary", 0)
        _still_working_bonus  = _still_working_salary * inputs.get("annual_bonus_pct", 0)
        _still_working_rsu    = inputs.get("annual_rsu_value", 0)
    else:
        _still_working_salary = _still_working_bonus = _still_working_rsu = 0.0
    still_working_gross_income_at_start = (
        (_still_working_salary + _still_working_bonus + _still_working_rsu)
        * ((1 + _salary_growth_pct) ** timeline.phase2_start_years)
        if phase2_duration_years > 0 else 0.0
    )

    schedule = []
    pretax, roth, taxable = pretax_at_start, roth_at_start, taxable_at_start
    for yr in range(conversion_years):
        age = timeline.age(yr)
        justin_age_this_year = timeline.justin_age_at(age)

        # Two-age bridge-surplus fix (2026-09-10): bridge_income_this_year
        # joins pension/SS in `guaranteed` below -- previously discarded,
        # meaning any bridge income above this year's spending need
        # vanished instead of being swept into taxable the way
        # simulate_withdrawal_year's own surplus handling already does
        # for every other guaranteed-income source.
        year_need, _healthcare_inflated, bridge_income_this_year = need_for_year(age, yr)
        year_pen = two_age_pension_for_year(pension_annual, age, jason_effective_start_age)
        year_jss = jason_ss_annual * ((1 + inflation) ** max(0, age - jason_ss_age)) if age >= jason_ss_age else 0.0
        year_uss = (justin_ss_annual * ((1 + inflation) ** max(0, justin_age_this_year - justin_ss_age))
                    if justin_age_this_year >= justin_ss_age else 0.0)
        guaranteed = year_pen + year_jss + year_uss + bridge_income_this_year

        life_event_cash, life_event_monthly = _post_retirement_year_effects(post_events, retirement_year_for_events + yr)
        still_working_income_this_year = justin_gap_income_for_year(
            yr, phase2_duration_years, still_working_income_at_start, _salary_growth_pct)
        # The GROSS wage/bonus/RSU figure, for taxable-income/bracket-
        # capacity purposes only -- section 32/33's contract. NET
        # spending-need offset above is unchanged. Reused per-year
        # lookup, different "at_start" base -- see
        # still_working_gross_income_at_start's own comment above.
        gross_wages_this_year = justin_gap_income_for_year(
            yr, phase2_duration_years, still_working_gross_income_at_start, _salary_growth_pct)

        # The year's own pretax SPENDING draw is priced at the
        # household's REAL marginal rate, including gross wages --
        # independent review, 2026-09-08, Roth Conversion follow-up,
        # second pass: this used to omit gross_wages_this_year entirely,
        # so a household with substantial working income priced its own
        # spending withdrawal at an artificially low rate the same year
        # its conversion bracket-capacity math (base_taxable, below)
        # already correctly counted that income -- an internally
        # inconsistent picture of the same household's same tax year.
        pretax_tax_rate = _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, 0.0, state_tax_rate,
                                                      gross_income=gross_wages_this_year)
        base_result = simulate_withdrawal_year(
            opening=AccountState(pretax=pretax, roth=roth, taxable=taxable, hsa=0.0),
            spending_need=year_need - life_event_monthly - still_working_income_this_year,
            guaranteed_income=guaranteed,
            life_event_cash=life_event_cash,
            rmd_amount=0.0,
            tax_model=marginal_bracket_tax_model(pretax_rate=pretax_tax_rate, taxable_rate=0.0),
            growth_rate=post_ret,
            order=("taxable", "pretax", "roth"),
        )
        pretax_draw = base_result.draws.get("pretax", 0.0)

        # base_taxable/room_in_22: section 32's corrected contract --
        # gross wages now count in full, same as pension/SS/pretax
        # draws. room_in_22 itself is still a bracket-EDGE policy target
        # ("fill up through the 22% bracket"), unaffected in form -- it
        # just reads a base_taxable that now reflects reality.
        ss_taxable   = (year_jss + year_uss) * 0.85
        base_taxable = year_pen + ss_taxable + pretax_draw + gross_wages_this_year - STD_DEDUCTION
        room_in_22   = max(0, BRACKET_TOP_22 - base_taxable)

        # Conversion tax is now PROGRESSIVE/incremental -- tax(base +
        # conversion) - tax(base) -- not a flat 22% x amount (independent
        # review, 2026-09-08, Roth Conversion follow-up, P2: reproduced,
        # $0 other taxable income, a $243,600 conversion costs $35,932
        # under the real table, not the $53,592 flat 22% charged). Both
        # the affordability cap and the tax actually charged use the
        # same incremental formula, so they agree with each other by
        # construction.
        max_conversion_affordable = _max_conversion_for_tax_budget(
            base_taxable, base_result.closing.taxable, state_tax_rate, ORDINARY_BRACKETS_MFJ_2026)
        # custom_annual_conversion (2026-09-13, section 82): an explicit
        # per-year target overrides the auto "fill 22% bracket" target --
        # same affordability caps apply either way, so a custom amount
        # can never over-convert or leave its own tax bill unfunded.
        conversion_target = room_in_22 if custom_annual_conversion is None else custom_annual_conversion
        optimal_conversion = min(conversion_target, base_result.closing.pretax, max_conversion_affordable)

        conv_result = simulate_conversion(
            base_result, optimal_conversion,
            tax_model=lambda bucket, gross, _base=base_taxable, _state=state_tax_rate: (
                _incremental_conversion_tax(_base, gross, _state, ORDINARY_BRACKETS_MFJ_2026)
                if bucket == "pretax" else 0.0
            ),
            tax_funding_order=("taxable",),
        )
        tax_cost = conv_result.taxes_paid.get("conversion", 0.0) + conv_result.taxes_paid.get("conversion_shortfall", 0.0)

        pretax_after  = conv_result.closing.pretax
        roth_after    = conv_result.closing.roth
        taxable_after = conv_result.closing.taxable

        # simulate_conversion is layered on the already-grown closing
        # state (section 30.4) -- one fewer year of compounding than the
        # naive age difference, same as single-axis.
        yrs_to_rmd  = max(0, RMD_START_AGE - age - 1)
        roth_fv_73  = optimal_conversion * ((1 + post_ret) ** yrs_to_rmd)
        tax_avoided = roth_fv_73 * TAX_BRACKET_24
        net_benefit = tax_avoided - tax_cost

        schedule.append({
            "age":                 age,
            "justin_age":          justin_age_this_year,
            "year":                retirement_year_for_events + yr,
            "pretax_balance":      round(pretax),
            "roth_balance":        round(roth),
            "taxable_balance":     round(taxable),
            "base_taxable_income": round(base_taxable),
            "room_in_22_bracket":  round(room_in_22),
            "optimal_conversion":  round(optimal_conversion),
            "tax_cost":            round(tax_cost),
            "roth_fv_at_73":       round(roth_fv_73),
            "tax_avoided_at_73":   round(tax_avoided),
            "net_benefit":         round(net_benefit),
            "pretax_after":        round(pretax_after),
            "roth_after":          round(roth_after),
            "taxable_after":       round(taxable_after),
            "unmet_need":          round(base_result.unmet_need),
            "still_working_spouse_income": round(still_working_income_this_year),
            # MAGI approx = the year's taxable income before the standard
            # deduction (base_taxable already subtracted it) PLUS the
            # conversion itself, since a Roth conversion is ordinary
            # taxable income and counts toward IRMAA's MAGI test.
            "irmaa": _irmaa_tier(base_taxable + STD_DEDUCTION + optimal_conversion),
        })

        pretax, roth, taxable = pretax_after, roth_after, taxable_after

    total_conversions = sum(s["optimal_conversion"] for s in schedule)
    total_tax_cost    = sum(s["tax_cost"] for s in schedule)

    # "Without conversions" baseline -- re-runs the IDENTICAL spending
    # pattern (same income/guaranteed income/gap income/life events),
    # conversions forced to zero, so only the conversion policy differs
    # between the two paths (same methodology as single-axis).
    no_conv_pretax  = pretax_at_start
    no_conv_taxable = taxable_at_start
    no_conv_roth    = roth_at_start
    for yr in range(conversion_years):
        age = timeline.age(yr)
        justin_age_this_year = timeline.justin_age_at(age)
        # Two-age bridge-surplus fix (2026-09-10): same fix as the
        # with-conversions loop above -- bridge_income_this_year joins
        # guaranteed_income instead of being discarded, so this baseline
        # path reflects the same corrected behavior the conversions path
        # does (otherwise the "without conversions" comparison itself
        # would be biased by whichever path still lost the surplus).
        year_need, _hc, bridge_income_this_year = need_for_year(age, yr)
        year_pen = two_age_pension_for_year(pension_annual, age, jason_effective_start_age)
        year_jss = jason_ss_annual * ((1 + inflation) ** max(0, age - jason_ss_age)) if age >= jason_ss_age else 0.0
        year_uss = (justin_ss_annual * ((1 + inflation) ** max(0, justin_age_this_year - justin_ss_age))
                    if justin_age_this_year >= justin_ss_age else 0.0)
        guaranteed = year_pen + year_jss + year_uss + bridge_income_this_year
        life_event_cash, life_event_monthly = _post_retirement_year_effects(post_events, retirement_year_for_events + yr)
        still_working_income_this_year = justin_gap_income_for_year(
            yr, phase2_duration_years, still_working_income_at_start, _salary_growth_pct)
        # Same gross-income-aware rate as the with-conversions loop
        # above, for the same reason -- keeps the two paths' own
        # spending-draw taxation apples-to-apples, isolating the
        # conversion policy as the only real difference between them.
        no_conv_gross_wages_this_year = justin_gap_income_for_year(
            yr, phase2_duration_years, still_working_gross_income_at_start, _salary_growth_pct)
        no_conv_pretax_rate = _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, 0.0, state_tax_rate,
                                                          gross_income=no_conv_gross_wages_this_year)
        no_conv_result = simulate_withdrawal_year(
            opening=AccountState(pretax=no_conv_pretax, roth=no_conv_roth, taxable=no_conv_taxable, hsa=0.0),
            spending_need=year_need - life_event_monthly - still_working_income_this_year,
            guaranteed_income=guaranteed,
            life_event_cash=life_event_cash,
            rmd_amount=0.0,
            tax_model=marginal_bracket_tax_model(pretax_rate=no_conv_pretax_rate, taxable_rate=0.0),
            growth_rate=post_ret,
            order=("taxable", "pretax", "roth"),
        )
        no_conv_pretax  = no_conv_result.closing.pretax
        no_conv_taxable = no_conv_result.closing.taxable
        no_conv_roth    = no_conv_result.closing.roth
    estimated_rmd_base = _rmd(no_conv_pretax, RMD_START_AGE, RMD_START_AGE)

    total_tax_avoided    = sum(s["tax_avoided_at_73"] for s in schedule)
    net_lifetime_benefit = total_tax_avoided - total_tax_cost

    return {
        "schedule":               schedule,
        "total_conversions":      round(total_conversions),
        "total_tax_cost":         round(total_tax_cost),
        "total_tax_avoided":      round(total_tax_avoided),
        "net_lifetime_benefit":   round(net_lifetime_benefit),
        "estimated_rmd_without_conversions": round(estimated_rmd_base),
        "estimated_rmd_with_conversions":    round(_rmd(pretax, RMD_START_AGE, RMD_START_AGE)),
        "pretax_at_rmd_age_no_conversion":   round(no_conv_pretax),
        "pretax_at_rmd_age_with_conversion": round(pretax),
        "roth_at_rmd_age_with_conversion":   round(roth),
        "conversion_years":       conversion_years,
        "rmd_start_age":          RMD_START_AGE,
        "total_unmet_need":       round(sum(s["unmet_need"] for s in schedule)),
        "any_unmet_need":         any(s["unmet_need"] > 0 for s in schedule),
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
        "mode": "two_age",
        "jason_ret_age": jason_ret_age,
        "justin_ret_age": justin_ret_age,
        "phase2_start_age": phase2_start_age,
        "phase3_start_age": phase3_start_age,
        "later_retiree": timeline.later_retiree,
        "ss_timing": ss_timing,
        "still_working_spouse_income_first_year": round(still_working_income_at_start),
        "account_ownership_limitation": _proj["account_ownership_limitation"],
    }


def run_roth_conversion_analysis(inputs: Dict, accounts: List[Dict], ret_age: int = 60, ss_timing: str = "early",
                                  life_events: List[Dict] = None,
                                  surplus_allocations: List[Dict] = None,
                                  jason_ret_age: int = None, justin_ret_age: int = None,
                                  jason_ss_claim_age: int = None, justin_ss_claim_age: int = None,
                                  custom_annual_conversion: float = None) -> Dict:
    """
    Find optimal annual Roth conversion amount between retirement and RMD age.
    Goal: fill the 22% bracket each year to minimize lifetime taxes.

    custom_annual_conversion (2026-09-13, CALCULATION_CONTRACT.md section
    82): an explicit per-year conversion target (e.g. "$100,000 every
    year") that overrides the auto bracket-fill target -- see
    _run_roth_conversion_analysis_two_age's own docstring for the full
    contract, identical here. None (default): no-op, existing behavior
    unchanged.

    life_events/surplus_allocations: threaded through to
    run_retirement_projection below for the starting pretax/roth balances
    only; both default to None/no-op.

    jason_ret_age/justin_ret_age (2026-09-08, CALCULATION_CONTRACT.md
    section 30, Milestone 2 of 4): explicit, independent retirement ages
    for both spouses instead of the single ret_age above -- BOTH
    required together (a ValueError if only one is given), delegating
    entirely to _run_roth_conversion_analysis_two_age. ret_age/ss_timing's
    own single-axis behavior below is completely unaffected when these
    are left at their None default.

    jason_ss_claim_age/justin_ss_claim_age (2026-09-08, CALCULATION_
    CONTRACT.md section 44, milestone 3): opt-in continuous SS claiming
    age 62-70 per spouse, via the shared resolve_ss_benefits -- also
    fixes a pre-existing inconsistency this function had versus every
    other consumer: `jason_ss`/`justin_ss` used to default to a bare 0
    when the corresponding Settings field was unset (`inputs.get(key,
    0)`), instead of the JASON_SS_DELAYED_RATIO-based fallback every
    sibling consumer already applies. A household with jason_social_
    security set but jason_ss_delayed unset, requesting ss_timing=
    "delayed", now gets the same fallback figure run_swr_analysis/
    run_monte_carlo/run_stress_tests/run_retirement_projection already
    give it, instead of a silent $0."""
    if _require_both_two_age_or_neither(jason_ret_age, justin_ret_age):
        # Independent review, 2026-09-08, ninth follow-up, finding 1 (P1):
        # the old version here blindly overwrote BOTH spouses' claim-age
        # fields with this call's own explicit params, even when only
        # ONE spouse was actually being overridden -- silently clearing
        # the OTHER spouse's own saved value back to None. Fixed:
        # resolve_ss_claim_ages layers explicit override > whatever
        # `inputs` already has (the saved value) > None, per spouse
        # independently, and clamps to [62, 70].
        _jason_ss_claim_age, _justin_ss_claim_age = resolve_ss_claim_ages(
            inputs, jason_ss_claim_age, justin_ss_claim_age)
        if _jason_ss_claim_age is not None or _justin_ss_claim_age is not None:
            inputs = {**inputs, "jason_ss_claim_age": _jason_ss_claim_age, "justin_ss_claim_age": _justin_ss_claim_age}
        return _run_roth_conversion_analysis_two_age(inputs, accounts, jason_ret_age, justin_ret_age, ss_timing,
                                                       life_events, surplus_allocations,
                                                       custom_annual_conversion=custom_annual_conversion)

    inflation    = inputs["inflation_rate"]
    post_ret     = inputs["expected_return_post_retirement"]
    income_today = inputs["retirement_income_today_dollars"]
    # Healthcare wasn't modeled in this function's spending need at all —
    # every other withdrawal-phase loop in this file (run_tax_efficiency_
    # simulation, _run_single, run_swr_analysis) adds it, so leaving it
    # out here understated real spending and overstated how much 22%-
    # bracket room was actually available for a genuine conversion
    # (external audit 2026-09-07). Doesn't attempt the age-55 bridge-job/
    # kids-at-home phase modeling _run_single has — that's a separate,
    # larger scope than this fix; the simple pre/post-Medicare split
    # already matches run_tax_efficiency_simulation's own treatment.
    healthcare_pre  = inputs.get("healthcare_pre_medicare", 0)
    healthcare_post = inputs.get("healthcare_post_medicare", 0)
    jason_age    = inputs["jason_age"]
    justin_age   = inputs["justin_age"]
    pension_annual = pension_for_age(inputs, ret_age)
    jason_ss, jason_ss_age, justin_ss, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, jason_ss_claim_age, justin_ss_claim_age)

    # Derived from the canonical 2026 MFJ bracket table in
    # retirement_tools_engine.py instead of a local hardcoded copy — this
    # used to be a stale 2024 figure ($201,050/$29,200) that had drifted out
    # of sync with every other tax calc in the app.
    from retirement_tools_engine import ORDINARY_BRACKETS_MFJ_2026, STD_DEDUCTION_MFJ_2026
    BRACKET_TOP_22  = next(cap for rate, cap in ORDINARY_BRACKETS_MFJ_2026 if rate == 0.22)
    STD_DEDUCTION   = STD_DEDUCTION_MFJ_2026
    TAX_BRACKET_22  = 0.22
    TAX_BRACKET_24  = 0.24
    # SECURE Act 2.0: 73 or 75 depending on birth year, not a fixed 73 —
    # caught by external audit 2026-09-05.
    RMD_START_AGE   = rmd_start_age(jason_age)

    from projection_engine import run_retirement_projection
    # run_retirement_projection now takes jason_ss_claim_age/
    # justin_ss_claim_age as EXPLICIT params (CALCULATION_CONTRACT.md
    # section 44, milestone 6/ninth follow-up finding 1) -- passed
    # directly below, no inputs-dict injection needed (and no risk of
    # an unrelated caller's inputs dict silently switching this call
    # into continuous-claim-age mode).
    _proj = run_retirement_projection(inputs, accounts, ret_ages=[ret_age], life_events=life_events,
                                       surplus_allocations=surplus_allocations,
                                       jason_ss_claim_age=jason_ss_claim_age, justin_ss_claim_age=justin_ss_claim_age)
    _ss_label = "custom" if jason_ss_claim_age is not None else ss_timing
    _s = next(s for s in _proj["scenarios"] if s["label"] == f"age_{ret_age}_{_ss_label}")

    years_to_ret   = max(0, ret_age - jason_age)
    pretax_at_ret  = _s["pretax_at_retirement_exact"]
    roth_at_ret    = _s["roth_at_retirement_exact"]
    taxable_at_ret = _s["taxable_at_retirement_exact"]

    # Second-earner gap income (2026-09-08, CALCULATION_CONTRACT.md
    # section 13, backlog item 1) — see run_monte_carlo's identical
    # comment. Computed once here, passed to both build_annual_income_inputs
    # calls below (with-conversion and without-conversion loops), so the
    # comparison stays apples-to-apples.
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)
    _justin_years_to_retire = justin_years_to_retire_for(inputs, justin_age, years_to_ret)
    justin_gap_years, justin_gap_income_at_start = justin_gap_income_inputs(
        inputs, _justin_years_to_retire, years_to_ret, _salary_growth_pct)

    schedule = []
    pretax  = pretax_at_ret
    roth    = roth_at_ret
    taxable = taxable_at_ret

    # timeline_engine.build_timeline: same shared source every other
    # withdrawal-phase consumer in this file uses — a household selecting
    # an already-past ret_age must start its conversion window from its
    # actual current age, not re-open a window that (nominally) started
    # years ago. retirement_end_age doesn't apply to this function's own
    # horizon (RMD_START_AGE does instead — see conversion_years below),
    # so it's omitted here.
    timeline = build_timeline(jason_age, justin_age, ret_age)
    withdrawal_start_age = timeline.effective_start_age
    conversion_years = RMD_START_AGE - withdrawal_start_age

    # Pre-inflate today's-dollars figures to the retirement start date —
    # the yearly loop below then inflates further by `yr` each year. This
    # used to inflate income_need by years_to_ret ONCE and then reuse that
    # SAME value for every year of the conversion window, effectively
    # freezing spending at the retirement-year figure for the whole
    # horizon instead of continuing to inflate year over year (external
    # audit 2026-09-07 — "inflates to retirement once, then freezes
    # spending for all conversion years").
    income_at_ret        = income_today * ((1 + inflation) ** years_to_ret)
    healthcare_pre_at_ret  = healthcare_pre  * ((1 + inflation) ** years_to_ret)
    healthcare_post_at_ret = healthcare_post * ((1 + inflation) ** years_to_ret)

    # Post-retirement life events and Settings-page asset sales — this
    # loop used to have no way to see either, unlike run_retirement_
    # projection/Monte Carlo/stress/SWR, which all apply them during the
    # withdrawal phase. A $500K sale dated after retirement produced
    # identical Roth-conversion output with or without it (external audit
    # 2026-09-07).
    retirement_year = CURRENT_YEAR + years_to_ret
    _, post_events = _split_life_events(life_events, retirement_year)
    post_events = post_events + _post_retirement_asset_sale_events(inputs, jason_age, timeline.effective_start_age)
    # Shared annual-input builder (consolidation, 2026-09-07): same SS
    # COLA and life-event formulas this function's own comment history
    # documents fixing inline, now sourced from annual_inputs.py instead
    # of a fifth independent copy. No stress inflation_mults apply to
    # this tool, so a flat (mults=None) cum_inflation array is exactly
    # equivalent to the pre-existing `(1+inflation)**yr` shortcut.
    cum_inflation = build_cumulative_inflation(inflation, conversion_years)

    for yr in range(conversion_years):
        age = timeline.age(yr)

        income = build_annual_income_inputs(
            timeline, yr, cum_inflation, inflation,
            healthcare_pre_at_start=healthcare_pre_at_ret, healthcare_post_at_start=healthcare_post_at_ret,
            jason_ss_annual=jason_ss, jason_ss_age=jason_ss_age,
            justin_ss_annual=justin_ss, justin_ss_age=justin_ss_age,
            post_life_events=post_events, post_retirement_year_effects=_post_retirement_year_effects,
            justin_gap_years=justin_gap_years, justin_gap_income_at_start=justin_gap_income_at_start,
            salary_growth_pct=_salary_growth_pct,
        )
        # Income this year (portfolio draw + pension + SS if active)
        income_need   = income_at_ret * ((1 + inflation) ** yr) + income.healthcare
        year_pen      = pension_annual
        year_jss      = income.jason_ss
        year_uss      = income.justin_ss
        guaranteed    = year_pen + year_jss + year_uss

        life_event_cash, life_event_monthly = income.life_event_cash, income.life_event_monthly

        # Migrated onto the shared withdrawal engine (backend/annual_engine.py,
        # calculation-engine consolidation Phase 4). Previously this
        # function counted the pretax-funded portion of spending as
        # taxable income when computing 22%-bracket room, but never
        # actually deducted that tax from any balance — only the
        # conversion's own tax was ever paid. That's the same class of
        # "untaxed withdrawal" bug fixed everywhere else in this file
        # (Monte Carlo/Stress Tests/SWR, external audit 2026-09-07);
        # confirmed materially wrong here too (2026-09-07 consolidation
        # follow-up): a scenario with a modest taxable balance produced a
        # year with $63,284 of self-reported taxable income and $0 of tax
        # paid anywhere. Fixed per explicit product decision (Jason,
        # 2026-09-07) rather than silently: real pretax draws are now
        # taxed at the household's actual marginal rate (same
        # _pretax_marginal_tax_rate helper run_retirement_projection/
        # _run_single use), gross-up included, so numbers WILL move for
        # any household whose taxable brokerage runs dry during the
        # conversion window — that's the fix working as intended, not a
        # regression.
        #
        # Draw order is taxable, then pretax, then Roth as a LAST-RESORT
        # spending fallback — corrected from an earlier version of this
        # migration that dropped Roth from the order entirely on the
        # mistaken claim that "this tool has never modeled Roth spending."
        # It has: the pre-migration code's roth_after formula explicitly
        # spilled any spending shortfall into Roth whenever pretax
        # couldn't cover both the year's own draw and the conversion
        # (`roth + optimal_conversion - max(0, pretax_draw - max(0, pretax
        # - optimal_conversion))`). Dropping Roth from the order silently
        # stopped funding spending once pretax ran out and reported the
        # untouched Roth balance as if the plan were still fully funded —
        # caught by independent review, 2026-09-07 (reproduced: $1M Roth
        # only / $100K spend / 0% growth/inflation/income — the
        # unmigrated tool depletes after 10 years; this migration was
        # reporting $1M untouched at RMD age instead). HSA is still
        # excluded — the original never modeled HSA spending here and
        # this tool has no HSA input at all.
        pretax_tax_rate = _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, 0.0,
                                                      inputs.get("state_income_tax_rate", 0) or 0)
        base_result = simulate_withdrawal_year(
            opening=AccountState(pretax=pretax, roth=roth, taxable=taxable, hsa=0.0),
            # Second-earner gap income (backlog item 1) offsets need
            # directly, same as life_event_monthly.
            spending_need=income_need - life_event_monthly - income.justin_gap_income,
            guaranteed_income=guaranteed,
            life_event_cash=life_event_cash,
            rmd_amount=0.0,
            tax_model=marginal_bracket_tax_model(pretax_rate=pretax_tax_rate, taxable_rate=0.0),
            growth_rate=post_ret,
            order=("taxable", "pretax", "roth"),
        )
        pretax_draw = base_result.draws.get("pretax", 0.0)

        # Taxable income before conversion
        # Simplified: pension + SS (85% includable) + the pretax-funded
        # portion of the portfolio draw (taxable-funded spending excluded
        # — see above)
        ss_taxable    = (year_jss + year_uss) * 0.85
        base_taxable  = year_pen + ss_taxable + pretax_draw - STD_DEDUCTION

        # Room in 22% bracket
        room_in_22 = max(0, BRACKET_TOP_22 - base_taxable)

        # Standard practice: pay the conversion's tax bill from OUTSIDE
        # the IRA (taxable/brokerage), not from the IRA itself — otherwise
        # you're taxed on money that never makes it into Roth at all. Cap
        # the conversion itself by what its own tax bill can actually
        # afford from remaining taxable (post spending-draw, post-growth —
        # simulate_conversion is layered on top of an already-computed
        # withdrawal year, per its own contract), rather than ever
        # leaving a tax bill unfunded.
        max_conversion_affordable = (base_result.closing.taxable / TAX_BRACKET_22) if TAX_BRACKET_22 > 0 else float("inf")

        # Optimal conversion = fill 22% bracket, capped by what's actually
        # affordable (funds available, and a tax bill that can be paid),
        # and by what's actually left in pretax after this year's own
        # spending draw and growth — the original capped this by the
        # YEAR'S OPENING pretax balance instead, which could silently
        # over-convert past what the draw left behind (floored to 0
        # rather than actually capped); using the post-draw balance fixes
        # that as a side effect of the same migration.
        # custom_annual_conversion (2026-09-13, section 82): an explicit
        # per-year target overrides the auto "fill 22% bracket" target --
        # same affordability caps apply either way.
        conversion_target = room_in_22 if custom_annual_conversion is None else custom_annual_conversion
        optimal_conversion = min(conversion_target, base_result.closing.pretax, max_conversion_affordable)

        conv_result = simulate_conversion(
            base_result, optimal_conversion,
            tax_model=marginal_bracket_tax_model(pretax_rate=TAX_BRACKET_22, taxable_rate=0.0),
            tax_funding_order=("taxable",),
        )
        tax_cost = conv_result.taxes_paid.get("conversion", 0.0) + conv_result.taxes_paid.get("conversion_shortfall", 0.0)

        pretax_after  = conv_result.closing.pretax
        roth_after    = conv_result.closing.roth
        taxable_after = conv_result.closing.taxable

        # `optimal_conversion` is capped by base_result.closing.pretax,
        # which already reflects THIS year's growth (simulate_conversion
        # layers the conversion on top of an already-grown year, per its
        # own contract) — so the dollar amount landing in Roth already
        # represents its value at the END of year `age` / the START of
        # year `age + 1`. Compounding it forward by `RMD_START_AGE - age`
        # more years double-counts that year's growth (independent
        # review, 2026-09-07 — reproduced: a $100K IRA growing to $110K
        # at 10% and converting at year-end reported $121K/$29,040 tax
        # avoided at RMD age instead of the actual $110K/$26,400). One
        # fewer year of compounding is needed than the naive age
        # difference suggests.
        yrs_to_rmd   = max(0, RMD_START_AGE - age - 1)
        roth_fv_73   = optimal_conversion * ((1 + post_ret) ** yrs_to_rmd)
        tax_avoided  = roth_fv_73 * 0.24  # 24% bracket at RMD age
        net_benefit  = tax_avoided - tax_cost

        schedule.append({
            "age":                age,
            "year":               CURRENT_YEAR + years_to_ret + yr,
            "pretax_balance":     round(pretax),
            "roth_balance":       round(roth),
            "taxable_balance":    round(taxable),
            "base_taxable_income": round(base_taxable),
            "room_in_22_bracket": round(room_in_22),
            "optimal_conversion": round(optimal_conversion),
            "tax_cost":           round(tax_cost),
            "roth_fv_at_73":      round(roth_fv_73),
            "tax_avoided_at_73":  round(tax_avoided),
            "net_benefit":        round(net_benefit),
            "pretax_after":       round(pretax_after),
            "roth_after":         round(roth_after),
            "taxable_after":      round(taxable_after),
            # Surfaced rather than silently dropped (independent review,
            # 2026-09-07) — nonzero only if taxable+pretax+Roth together
            # can't fund the year's spending need even after RMD/growth;
            # a schedule row is NOT a fully-funded trajectory if this is
            # nonzero, regardless of how healthy the balances look.
            "unmet_need":         round(base_result.unmet_need),
            # Second-earner gap income visibility (backlog P1,
            # CALCULATION_CONTRACT.md section 16) — this loop already has
            # a per-year schedule and already computes `income` via the
            # shared builder (see section 15), so it gets a real per-year
            # field, same name as run_retirement_projection's own
            # yearly_detail.
            "justin_gap_income":  round(income.justin_gap_income),
            # See the two-age schedule's identical comment: MAGI approx =
            # pre-standard-deduction taxable income + the conversion
            # itself (ordinary income, counts toward IRMAA's MAGI test).
            "irmaa": _irmaa_tier(base_taxable + STD_DEDUCTION + optimal_conversion),
        })

        pretax  = pretax_after
        roth    = roth_after
        taxable = taxable_after

    total_conversions  = sum(s["optimal_conversion"] for s in schedule)
    total_tax_cost     = sum(s["tax_cost"] for s in schedule)

    # "Without conversions" RMD baseline — used to just compound
    # pretax_at_ret with ZERO withdrawals for the whole conversion
    # window, as if the household spent nothing at all during that time.
    # That's not a fair comparison to the with-conversions path above
    # (which DOES spend down pretax for real living expenses every year)
    # — crediting the no-conversion side with spending nothing made
    # conversions look like they'd caused more of the pretax decline than
    # they actually did, overstating the apparent RMD reduction
    # attributable to converting (external audit 2026-09-07). Re-run the
    # identical spending pattern (same income/guaranteed income/life
    # events), with conversions forced to zero, so only the conversion
    # policy differs between the two paths.
    no_conv_pretax  = pretax_at_ret
    no_conv_taxable = taxable_at_ret
    # Track Roth too, for the same reason as the with-conversions loop
    # above: the two paths are meant to isolate the conversion policy
    # difference, holding everything else (including the spending
    # waterfall's bucket order) identical — leaving Roth out of the
    # baseline while the with-conversions path can fall back to it would
    # make the comparison measure "conversions AND a Roth spending
    # fallback" vs. "neither," not conversions in isolation.
    no_conv_roth = roth_at_ret
    for yr in range(conversion_years):
        age = timeline.age(yr)
        income = build_annual_income_inputs(
            timeline, yr, cum_inflation, inflation,
            healthcare_pre_at_start=healthcare_pre_at_ret, healthcare_post_at_start=healthcare_post_at_ret,
            jason_ss_annual=jason_ss, jason_ss_age=jason_ss_age,
            justin_ss_annual=justin_ss, justin_ss_age=justin_ss_age,
            post_life_events=post_events, post_retirement_year_effects=_post_retirement_year_effects,
            justin_gap_years=justin_gap_years, justin_gap_income_at_start=justin_gap_income_at_start,
            salary_growth_pct=_salary_growth_pct,
        )
        income_need = income_at_ret * ((1 + inflation) ** yr) + income.healthcare
        year_pen = pension_annual
        year_jss = income.jason_ss
        year_uss = income.justin_ss
        guaranteed = year_pen + year_jss + year_uss
        life_event_cash, life_event_monthly = income.life_event_cash, income.life_event_monthly
        # Same shared-engine migration and same tax fix as the with-
        # conversions loop above, applied to the baseline — otherwise the
        # comparison would still be apples-to-oranges (a correctly-taxed
        # "with conversions" path against a still-untaxed "without" one).
        no_conv_pretax_rate = _pretax_marginal_tax_rate(year_pen, year_jss, year_uss, 0.0,
                                                          inputs.get("state_income_tax_rate", 0) or 0)
        no_conv_result = simulate_withdrawal_year(
            opening=AccountState(pretax=no_conv_pretax, roth=no_conv_roth, taxable=no_conv_taxable, hsa=0.0),
            # Second-earner gap income (backlog item 1) offsets need
            # directly, same as the with-conversions loop above.
            spending_need=income_need - life_event_monthly - income.justin_gap_income,
            guaranteed_income=guaranteed,
            life_event_cash=life_event_cash,
            rmd_amount=0.0,
            tax_model=marginal_bracket_tax_model(pretax_rate=no_conv_pretax_rate, taxable_rate=0.0),
            growth_rate=post_ret,
            order=("taxable", "pretax", "roth"),
        )
        no_conv_pretax  = no_conv_result.closing.pretax
        no_conv_taxable = no_conv_result.closing.taxable
        no_conv_roth    = no_conv_result.closing.roth
    estimated_rmd_base = _rmd(no_conv_pretax, RMD_START_AGE, RMD_START_AGE)

    total_tax_avoided = sum(s["tax_avoided_at_73"] for s in schedule)
    net_lifetime_benefit = total_tax_avoided - total_tax_cost

    return {
        "schedule":               schedule,
        "total_conversions":      round(total_conversions),
        "total_tax_cost":         round(total_tax_cost),
        "total_tax_avoided":      round(total_tax_avoided),
        "net_lifetime_benefit":   round(net_lifetime_benefit),
        "estimated_rmd_without_conversions": round(estimated_rmd_base),
        "estimated_rmd_with_conversions":    round(_rmd(pretax, RMD_START_AGE, RMD_START_AGE)),
        # Same fix as estimated_rmd_base above — this used to be pure
        # compounding with no withdrawals subtracted, the identical bug
        # duplicated in a second field.
        "pretax_at_rmd_age_no_conversion":   round(no_conv_pretax),
        "pretax_at_rmd_age_with_conversion": round(pretax),
        "roth_at_rmd_age_with_conversion":   round(roth),
        "conversion_years":       conversion_years,
        "ret_age":                ret_age,
        "rmd_start_age":          RMD_START_AGE,
        "total_unmet_need":       round(sum(s["unmet_need"] for s in schedule)),
        "any_unmet_need":         any(s["unmet_need"] > 0 for s in schedule),
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
    }

def _cash_available_offsets_need(year_need, guaranteed_income, life_event_cash, life_event_monthly):
    """How much of a year's spending need remains after guaranteed income
    and signed life-event cash (one-time + recurring) are applied, and
    how much surplus (if any) should be swept into taxable as savings —
    extracted from run_tax_efficiency_simulation's per-year setup
    (independent review, 2026-09-07 follow-up) so this exact cash-flow
    arithmetic is a single testable function instead of inline code with
    two DIFFERENT ways to get it wrong depending on the sign of the net
    effect:

    - A negative one-time event large enough to exceed available cash
      must INCREASE net_need, not just get subtracted from a bucket with
      nothing tracking the resulting deficit (the first fix, 2026-09-07).
    - A positive recurring event large enough to exceed the ordinary
      spending need must be BANKED as savings via the surplus branch, not
      discarded by flooring the target at 0 before comparing it to cash
      available (this second fix — the first fix's own
      `max(0, year_need - life_event_monthly)` introduced this).

    `year_need - life_event_monthly` is deliberately NOT floored at 0 —
    matches annual_engine.simulate_withdrawal_year's own convention
    exactly (spending_need is never floored there either; see its
    cash_available >= spending_need branch), which is what lets a large
    enough recurring income correctly produce a negative target and flow
    the entire excess into the surplus branch below.

    Returns (net_need, surplus_credit) — net_need is what's left to draw
    from the withdrawal-order buckets (always >= 0); surplus_credit is
    what to add to taxable (0.0 whenever there's a net_need instead)."""
    cash_available = guaranteed_income + life_event_cash
    spending_target = year_need - life_event_monthly
    if cash_available >= spending_target:
        return 0.0, cash_available - spending_target
    return spending_target - cash_available, 0.0


def _ordered_draw(pretax, roth, taxable, hsa, remaining, order, tax_pretax_rate, tax_taxable_rate):
    """Draw `remaining` need from the four buckets in `order`, taxed/
    grossed-up exactly like annual_engine.simulate_withdrawal_year's own
    per-bucket loop, but as four plain floats in/four plain floats out —
    no dataclass, no dict, no Transfer list. Extracted from
    run_tax_efficiency_simulation's inline taxable_first/roth_first
    strategy blocks (calculation-engine consolidation Phase 4) so the two
    strategies share one order-driven implementation instead of two
    copy-pasted ones, and so a parity test (test_annual_engine_reference.py)
    can prove this gives byte-identical results to the shared engine.

    NOT migrated onto simulate_withdrawal_year itself: measured >2x
    slower at this call volume (1000 trials x ~35 years x 2 of 3
    strategies, timed 2026-09-07) — same class of hot-path exception as
    run_swr_analysis's, documented in CALCULATION_CONTRACT.md. This
    function is the shared-formula compromise: one implementation, zero
    extra allocation, verified equivalent to the engine rather than
    merely assumed so."""
    total_tax = 0.0
    for bucket in order:
        if remaining <= 0:
            break
        if bucket == "pretax":
            bal = pretax
        elif bucket == "roth":
            bal = roth
        elif bucket == "taxable":
            bal = taxable
        else:
            bal = hsa
        if bal <= 0:
            continue
        rate = tax_pretax_rate if bucket == "pretax" else (tax_taxable_rate if bucket == "taxable" else 0.0)
        if rate > 0:
            gross = remaining / (1 - rate) if rate < 1 else remaining
            draw = min(gross, bal)
            tax = draw * rate
            net = draw - tax
        else:
            draw = min(remaining, bal)
            tax = 0.0
            net = draw
        if bucket == "pretax":
            pretax = bal - draw
        elif bucket == "roth":
            roth = bal - draw
        elif bucket == "taxable":
            taxable = bal - draw
        else:
            hsa = bal - draw
        remaining -= net
        total_tax += tax
    return pretax, roth, taxable, hsa, remaining, total_tax


def _optimal_draw(pretax, roth, taxable, hsa, remaining, cap_gains_limit, tax_pretax_rate, tax_taxable_rate):
    """The 'optimal' strategy's own draw policy — genuinely different
    from `_ordered_draw`'s single fixed bucket order, not just a
    performance twin of it: taxable up to `cap_gains_limit` at 0% (the
    LTCG threshold), then pretax/roth/hsa in that order, then any
    taxable remainder ABOVE the threshold at `tax_taxable_rate`. Same
    consolidation-follow-up extraction as `_ordered_draw` (item 4 of the
    2026-09-07 task list: "its taxable-gain threshold policy can remain
    distinct, but it should use the shared ledger conventions for
    funding, taxes, shortfalls, growth, and transfers") — this function
    IS the shared-ledger conventions (gross-up-so-after-tax-proceeds-
    fund-the-need, unmet need never silently dropped), just not a literal
    call into `simulate_withdrawal_year` for the same measured
    performance reason `_ordered_draw` isn't either. Parity-tested
    against a hand-composed 3-step `simulate_withdrawal_year` chain in
    test_tax_efficiency_engine_parity.py, the same way `_ordered_draw`
    is proven equivalent to a single call."""
    total_tax = 0.0
    # Phase 1: taxable up to cap_gains_limit, untaxed.
    if remaining > 0 and taxable > 0:
        draw = min(remaining, taxable, cap_gains_limit)
        taxable -= draw
        remaining -= draw
    # Phase 2: pretax (taxed, grossed-up), then roth, then hsa (both untaxed).
    for bucket, rate in (("pretax", tax_pretax_rate), ("roth", 0.0), ("hsa", 0.0)):
        if remaining <= 0:
            break
        bal = pretax if bucket == "pretax" else (roth if bucket == "roth" else hsa)
        if bal <= 0:
            continue
        if rate > 0:
            gross = remaining / (1 - rate) if rate < 1 else remaining
            draw = min(gross, bal)
            tax = draw * rate
            net = draw - tax
        else:
            draw = min(remaining, bal)
            tax = 0.0
            net = draw
        if bucket == "pretax":
            pretax = bal - draw
        elif bucket == "roth":
            roth = bal - draw
        else:
            hsa = bal - draw
        remaining -= net
        total_tax += tax
    # Phase 3: taxable again, above the 0% threshold, taxed at tax_taxable_rate.
    if remaining > 0 and taxable > 0:
        rate = tax_taxable_rate
        gross = remaining / (1 - rate) if rate < 1 else remaining
        draw = min(gross, taxable)
        tax = draw * rate
        taxable -= draw
        total_tax += tax
        remaining -= (draw - tax)
    return pretax, roth, taxable, hsa, remaining, total_tax


def _run_tax_efficiency_simulation_two_age(inputs: Dict, accounts: List[Dict], jason_ret_age: int, justin_ret_age: int,
                                            ss_timing: str, life_events: List[Dict],
                                            surplus_allocations: List[Dict]) -> Dict:
    """Two-age Tax Efficiency -- explicit, independent retirement ages
    for both spouses instead of run_tax_efficiency_simulation's single
    ret_age (CALCULATION_CONTRACT.md section 34, written and committed
    before any of this existed). Reuses the shared timeline/income/
    spending helpers section 25-33's SWR/Roth Conversion work already
    established -- two_age_pension_for_year, two_age_spending_need_fn,
    two_age_still_working_income_inputs, justin_gap_income_for_year,
    build_two_person_timeline, run_two_dimensional_retirement_projection
    for starting balances -- and the completely UNMODIFIED
    _ordered_draw/_optimal_draw/_cash_available_offsets_need every
    other consumer of this file's own draw-order strategies already
    uses. Per section 34's contract: this tool has never had bracket-
    aware or marginal-rate-aware taxation (a single flat TAX_PRETAX/
    TAX_TAXABLE/TAX_ROTH rate set, regardless of income), so there is no
    base_taxable/room_in_22 concept for the Roth milestone's actual bug
    (gross wages omitted from bracket capacity) to recur in -- working
    income here is modeled exactly as every other two-age consumer's
    gap income already is, net-of-tax, folded only into the spending-
    need offset."""
    random.seed(42)

    jason_age    = inputs["jason_age"]
    justin_age   = inputs["justin_age"]
    inflation    = inputs["inflation_rate"]
    post_ret     = inputs["expected_return_post_retirement"]
    income_today = inputs["retirement_income_today_dollars"]
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)

    pension_annual = pension_for_age(inputs, jason_ret_age)
    # SS resolution (2026-09-08, CALCULATION_CONTRACT.md section 44,
    # milestone 5): resolve_ss_benefits, claim ages read off `inputs`
    # (see run_two_dimensional_retirement_projection's identical
    # convention -- the public dispatcher injects its own
    # jason_ss_claim_age/justin_ss_claim_age params into `inputs`
    # before delegating to this function).
    jason_ss_annual, jason_ss_age, justin_ss_annual, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, inputs.get("jason_ss_claim_age"), inputs.get("justin_ss_claim_age"))

    from projection_engine import run_two_dimensional_retirement_projection
    _proj = run_two_dimensional_retirement_projection(inputs, accounts, jason_ret_age=jason_ret_age,
                                                        justin_ret_age=justin_ret_age, ss_timing=ss_timing,
                                                        life_events=life_events,
                                                        surplus_allocations=surplus_allocations)
    pretax_start  = _proj["pretax_at_phase2_start"]
    roth_start    = _proj["roth_at_phase2_start"]
    taxable_start = _proj["taxable_at_phase2_start"]
    hsa_start     = _proj["hsa_at_phase2_start"]

    timeline = build_two_person_timeline(jason_age, justin_age, jason_ret_age, justin_ret_age,
                                          inputs.get("retirement_end_age"))
    phase2_start_age = jason_age + timeline.phase2_start_years
    phase3_start_age = jason_age + timeline.phase3_start_years
    jason_effective_start_age = timeline.jason_effective_start_age
    end_age = timeline.end_age
    retire_yrs = timeline.retire_yrs
    N = 1000
    TAX_PRETAX  = 0.22
    TAX_TAXABLE = 0.15

    all_returns = [[random.gauss(post_ret, PORT_STD) for _ in range(retire_yrs)] for _ in range(N)]
    _rmd_start = rmd_start_age(jason_age)

    retirement_year_te = timeline.retirement_year
    _, post_events_te = _split_life_events(life_events, retirement_year_te)
    post_events_te = post_events_te + _post_retirement_asset_sale_events(inputs, jason_age, phase2_start_age)

    # Spending-band audit (2026-09-14, section 85): Roth Conversion
    # Analysis and Tax Efficiency Analysis are both documented out of
    # scope for the spending curve -- see the SWR call site's identical
    # comment above (_household_spending_success_rate_two_age).
    need_for_year = two_age_spending_need_fn(
        {**inputs, "spending_slowgo_dollars": 0, "spending_nogo_dollars": 0},
        income_today, inflation, timeline)
    phase2_duration_years, still_working_income_at_start = two_age_still_working_income_inputs(
        inputs, timeline, _salary_growth_pct)

    def run_strategy(strategy):
        """strategy: 'taxable_first', 'roth_first', 'optimal' -- same
        three policies, same shared all_returns/timeline/income/
        starting balances as every other strategy call, so only the
        draw POLICY differs between them (section 34's explicit
        requirement)."""
        total_taxes = []
        final_balances = []
        unmet_flags = []

        for returns in all_returns:
            pretax  = pretax_start
            roth    = roth_start
            taxable = taxable_start
            hsa     = hsa_start
            lifetime_tax = 0
            any_unmet_need = False

            for yr in range(retire_yrs):
                age = timeline.age(yr)
                ret = returns[yr]
                justin_age_this_year = timeline.justin_age_at(age)

                # Two-age bridge-surplus fix (2026-09-10): bridge_income_
                # this_year joins `guaranteed` below, feeding into
                # _cash_available_offsets_need's own existing surplus-
                # sweep return value (surplus_credit, added to taxable
                # just below) instead of being discarded -- the same
                # shared mechanism every other income source here already
                # goes through, not a new bridge-specific rule.
                year_need, _healthcare_inflated, bridge_income_this_year = need_for_year(age, yr)
                year_pen = two_age_pension_for_year(pension_annual, age, jason_effective_start_age)
                year_jss = jason_ss_annual * ((1 + inflation) ** max(0, age - jason_ss_age)) if age >= jason_ss_age else 0.0
                year_uss = (justin_ss_annual * ((1 + inflation) ** max(0, justin_age_this_year - justin_ss_age))
                            if justin_age_this_year >= justin_ss_age else 0.0)
                guaranteed = year_pen + year_jss + year_uss + bridge_income_this_year

                calendar_year_te = retirement_year_te + yr
                life_event_cash, life_event_monthly = _post_retirement_year_effects(post_events_te, calendar_year_te)
                still_working_income_this_year = justin_gap_income_for_year(
                    yr, phase2_duration_years, still_working_income_at_start, _salary_growth_pct)
                net_need, surplus_credit = _cash_available_offsets_need(
                    year_need, guaranteed, life_event_cash, life_event_monthly + still_working_income_this_year)
                taxable += surplus_credit

                rmd = _rmd(pretax, age, _rmd_start)
                tax_this_year = 0
                remaining = net_need

                if rmd > 0:
                    actual_rmd = min(rmd, pretax)
                    pretax -= actual_rmd
                    rmd_tax = actual_rmd * TAX_PRETAX
                    tax_this_year += rmd_tax
                    after_tax_rmd = actual_rmd - rmd_tax
                    if after_tax_rmd <= remaining:
                        remaining -= after_tax_rmd
                    else:
                        taxable += after_tax_rmd - remaining
                        remaining = 0

                if strategy in ('taxable_first', 'roth_first'):
                    _order = DEFAULT_ORDER if strategy == 'taxable_first' else ROTH_FIRST_ORDER
                    pretax, roth, taxable, hsa, remaining, _tax = _ordered_draw(
                        pretax, roth, taxable, hsa, remaining, _order, TAX_PRETAX, TAX_TAXABLE)
                    tax_this_year += _tax
                else:  # optimal
                    cap_gains_limit = 98900
                    pretax, roth, taxable, hsa, remaining, _tax = _optimal_draw(
                        pretax, roth, taxable, hsa, remaining, cap_gains_limit, TAX_PRETAX, TAX_TAXABLE)
                    tax_this_year += _tax

                if remaining > 0:
                    any_unmet_need = True

                lifetime_tax += tax_this_year
                pretax  = max(0, pretax  * (1 + ret))
                roth    = max(0, roth    * (1 + ret))
                taxable = max(0, taxable * (1 + ret))
                hsa     = max(0, hsa     * (1 + ret))

            total_taxes.append(round(lifetime_tax))
            final_balances.append(round(pretax + roth + taxable + hsa))
            unmet_flags.append(any_unmet_need)

        taxes_sorted = sorted(total_taxes)
        bals_sorted  = sorted(final_balances)
        return {
            "median_lifetime_tax":  taxes_sorted[N // 2],
            "p10_lifetime_tax":     taxes_sorted[int(N * 0.10)],
            "p90_lifetime_tax":     taxes_sorted[int(N * 0.90)],
            "median_final_balance": bals_sorted[N // 2],
            "success_rate": round(sum(1 for b, unmet in zip(final_balances, unmet_flags) if b > 0 and not unmet) / N * 100, 1),
        }

    taxable_first = run_strategy('taxable_first')
    roth_first    = run_strategy('roth_first')
    optimal       = run_strategy('optimal')

    best_tax = min(taxable_first["median_lifetime_tax"],
                   roth_first["median_lifetime_tax"],
                   optimal["median_lifetime_tax"])

    return {
        "retirement_age": jason_ret_age,
        "retirement_end_age": end_age,
        "ss_timing": ss_timing,
        "strategies": {
            "taxable_first": {**taxable_first, "label": "Taxable First", "description": "Draw taxable → pretax → Roth last"},
            "roth_first":    {**roth_first,    "label": "Roth First",    "description": "Draw Roth → taxable → pretax last"},
            "optimal":       {**optimal,        "label": "Optimal",       "description": "Fill 0% cap gains bracket, then pretax, Roth as buffer"},
        },
        "best_strategy_tax": best_tax,
        "simulations": N,
        "mode": "two_age",
        "jason_ret_age": jason_ret_age,
        "justin_ret_age": justin_ret_age,
        "phase2_start_age": phase2_start_age,
        "phase3_start_age": phase3_start_age,
        "later_retiree": timeline.later_retiree,
        "still_working_spouse_income_first_year": round(still_working_income_at_start),
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
        "account_ownership_limitation": _proj["account_ownership_limitation"],
    }


def run_tax_efficiency_simulation(inputs: Dict, accounts: List[Dict], ret_age: int = 60, ss_timing: str = "early",
                                   life_events: List[Dict] = None,
                                   surplus_allocations: List[Dict] = None,
                                   jason_ret_age: int = None, justin_ret_age: int = None,
                                   jason_ss_claim_age: int = None, justin_ss_claim_age: int = None) -> Dict:
    """
    Run 1000 market scenarios for 3 draw order strategies.
    Simplified tax: flat 22% on pretax withdrawals, 0% on Roth, 15% on taxable gains.

    life_events/surplus_allocations: threaded through to
    run_retirement_projection below for the starting bucket balances only;
    both default to None/no-op.

    jason_ret_age/justin_ret_age (2026-09-08, CALCULATION_CONTRACT.md
    section 34, Milestone 3 of 4): explicit, independent retirement ages
    for both spouses instead of the single ret_age above -- BOTH
    required together (a ValueError if only one is given), delegating
    entirely to _run_tax_efficiency_simulation_two_age. ret_age/
    ss_timing's own single-axis behavior below is completely unaffected
    when these are left at their None default.

    jason_ss_claim_age/justin_ss_claim_age (2026-09-08, CALCULATION_
    CONTRACT.md section 44, milestone 3): opt-in continuous SS claiming
    age 62-70 per spouse, via the shared resolve_ss_benefits. None-
    default leaves the existing ss_timing behavior unchanged."""
    if _require_both_two_age_or_neither(jason_ret_age, justin_ret_age):
        # Independent review, 2026-09-08, ninth follow-up, finding 1 (P1):
        # the old version here blindly overwrote BOTH spouses' claim-age
        # fields with this call's own explicit params, even when only
        # ONE spouse was actually being overridden -- silently clearing
        # the OTHER spouse's own saved value back to None. Fixed:
        # resolve_ss_claim_ages layers explicit override > whatever
        # `inputs` already has (the saved value) > None, per spouse
        # independently, and clamps to [62, 70].
        _jason_ss_claim_age, _justin_ss_claim_age = resolve_ss_claim_ages(
            inputs, jason_ss_claim_age, justin_ss_claim_age)
        if _jason_ss_claim_age is not None or _justin_ss_claim_age is not None:
            inputs = {**inputs, "jason_ss_claim_age": _jason_ss_claim_age, "justin_ss_claim_age": _justin_ss_claim_age}
        return _run_tax_efficiency_simulation_two_age(inputs, accounts, jason_ret_age, justin_ret_age, ss_timing,
                                                        life_events, surplus_allocations)

    random.seed(42)

    jason_age    = inputs["jason_age"]
    justin_age   = inputs["justin_age"]
    inflation    = inputs["inflation_rate"]
    post_ret     = inputs["expected_return_post_retirement"]
    income_today = inputs["retirement_income_today_dollars"]
    healthcare_pre  = inputs.get("healthcare_pre_medicare", 0)
    healthcare_post = inputs.get("healthcare_post_medicare", 0)

    # income_today/healthcare_pre/healthcare_post are today's-dollars
    # estimates — this loop used to inflate them only by `yr` (years INTO
    # retirement), omitting the years BETWEEN today and retirement
    # entirely, unlike run_retirement_projection's income_at_ret (which
    # inflates by years_to_retire before the yearly loop inflates further)
    # and _run_single's identical treatment. A household retiring 10 years
    # from now with 3% inflation should enter retirement with a $134,392
    # target (from $100,000 today), not $100,000 (external audit
    # 2026-09-07). Matches run_roth_conversion_analysis's own
    # years_to_ret_te-style pre-inflation, kept consistent across both.
    years_to_ret_te      = max(0, ret_age - jason_age)
    income_at_ret_te     = income_today * ((1 + inflation) ** years_to_ret_te)
    healthcare_pre_te    = healthcare_pre * ((1 + inflation) ** years_to_ret_te)
    healthcare_post_te   = healthcare_post * ((1 + inflation) ** years_to_ret_te)

    # Second-earner gap income (2026-09-08 second follow-up,
    # CALCULATION_CONTRACT.md section 14 → 15) — computed once, shared by
    # all 3 strategies inside run_strategy below.
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)
    _justin_years_to_retire_te = justin_years_to_retire_for(inputs, justin_age, years_to_ret_te)
    justin_gap_years, justin_gap_income_at_start = justin_gap_income_inputs(
        inputs, _justin_years_to_retire_te, years_to_ret_te, _salary_growth_pct)

    pension_annual = pension_for_age(inputs, ret_age)
    jason_ss_annual, jason_ss_age, justin_ss, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, jason_ss_claim_age, justin_ss_claim_age)

    from projection_engine import run_retirement_projection
    # run_retirement_projection now takes jason_ss_claim_age/
    # justin_ss_claim_age as EXPLICIT params (CALCULATION_CONTRACT.md
    # section 44, milestone 6/ninth follow-up finding 1) -- passed
    # directly below, no inputs-dict injection needed (and no risk of
    # an unrelated caller's inputs dict silently switching this call
    # into continuous-claim-age mode).
    _proj = run_retirement_projection(inputs, accounts, ret_ages=[ret_age], life_events=life_events,
                                       surplus_allocations=surplus_allocations,
                                       jason_ss_claim_age=jason_ss_claim_age, justin_ss_claim_age=justin_ss_claim_age)
    _ss_label = "custom" if jason_ss_claim_age is not None else ss_timing
    _s = next(s for s in _proj["scenarios"] if s["label"] == f"age_{ret_age}_{_ss_label}")
    pretax_start  = _s["pretax_at_retirement_exact"]
    roth_start    = _s["roth_at_retirement_exact"]
    taxable_start = _s["taxable_at_retirement_exact"]
    hsa_start     = _s["hsa_at_retirement_exact"]

    # timeline_engine.build_timeline: same shared source every other
    # withdrawal-phase consumer in this file uses — a household selecting
    # an already-past ret_age must simulate forward from its actual
    # current age.
    timeline = build_timeline(jason_age, justin_age, ret_age, inputs.get("retirement_end_age"))
    withdrawal_start_age = timeline.effective_start_age
    end_age = timeline.end_age
    retire_yrs = timeline.retire_yrs
    N = 1000
    TAX_PRETAX   = 0.22
    TAX_TAXABLE  = 0.15
    TAX_ROTH     = 0.00

    all_returns = [[random.gauss(post_ret, PORT_STD) for _ in range(retire_yrs)] for _ in range(N)]
    _rmd_start = rmd_start_age(jason_age)

    # Post-retirement life events and Settings-page asset sales — this
    # loop had no way to see either, unlike run_retirement_projection/
    # Monte Carlo/stress/SWR, which all apply them during the withdrawal
    # phase (external audit 2026-09-07).
    retirement_year_te = CURRENT_YEAR + years_to_ret_te
    _, post_events_te = _split_life_events(life_events, retirement_year_te)
    post_events_te = post_events_te + _post_retirement_asset_sale_events(inputs, jason_age, timeline.effective_start_age)

    def run_strategy(strategy):
        """strategy: 'taxable_first', 'roth_first', 'optimal'"""
        total_taxes = []
        final_balances = []
        unmet_flags = []

        for returns in all_returns:
            pretax  = pretax_start
            roth    = roth_start
            taxable = taxable_start
            hsa     = hsa_start
            lifetime_tax = 0
            any_unmet_need = False

            # SS/healthcare/life-event formulas below are the same ones
            # annual_inputs.build_annual_income_inputs() generalizes —
            # deliberately kept inline rather than migrated, as a
            # documented performance exception matching
            # run_swr_analysis's own precedent (docs/CALCULATION_CONTRACT.md,
            # "run_tax_efficiency_simulation's ordered strategies" section):
            # this loop runs N=1000 * retire_yrs * 3
            # strategies times per call, and both are algebraically
            # equivalent to the shared builder's output for every case
            # this tool exercises (no stress inflation_mults apply here).
            # test_annual_inputs.py's TestPerformanceExceptionParity
            # verifies this equivalence directly against the builder.
            for yr in range(retire_yrs):
                age = timeline.age(yr)
                ret = returns[yr]
                hc  = healthcare_for_age(age, healthcare_pre_te, healthcare_post_te)
                year_need  = income_at_ret_te * ((1+inflation)**yr) + hc * ((1+inflation)**yr)
                year_pen   = pension_annual
                year_jss   = jason_ss_annual * ((1+inflation)**max(0,age-jason_ss_age)) if age >= jason_ss_age else 0
                justin_age_this_year = timeline.justin_age_at(age)
                year_uss   = justin_ss * ((1+inflation)**max(0,justin_age_this_year-justin_ss_age)) if justin_age_this_year >= justin_ss_age else 0
                guaranteed = year_pen + year_jss + year_uss

                calendar_year_te = retirement_year_te + yr
                life_event_cash, life_event_monthly = _post_retirement_year_effects(post_events_te, calendar_year_te)
                # Signed life-event cash must offset (or add to) this
                # year's spending need BEFORE anything is drawn — not get
                # unconditionally credited/debited to taxable while the
                # need calc pretends it doesn't exist. The old
                # "taxable += life_event_cash" version worked out fine for
                # a positive windfall (extra savings on top of an
                # unadjusted draw) but for a negative one-time cost with
                # taxable at or near zero, it drove taxable negative with
                # nothing tracking the resulting deficit — floored to 0 at
                # the end of the year, silently erasing the expense
                # (independent review, 2026-09-07 — reproduced: a $100K
                # one-time expense against a $1M pretax-only household
                # with zero ordinary spending produced $0 tax, 100%
                # success, and a final balance barely below $1M in every
                # strategy, instead of the shared engine's own
                # correctly-taxed ~$888,889). Matches the cash_available-
                # offsets-need convention every other migrated consumer
                # already uses (annual_engine.simulate_withdrawal_year):
                # guaranteed income + life-event cash covers need first: a
                # shortfall increases what must be drawn from the
                # buckets below, a surplus is swept into taxable as
                # savings — never both, never neither.
                # spending_target is NOT floored at 0 — a large enough
                # recurring life_event_monthly can make it negative (income
                # exceeding the ordinary spending need), and that excess
                # must still land in taxable as savings via the surplus
                # branch below. An earlier version of this fix floored it
                # at 0, which silently discarded any recurring income
                # above spending entirely (independent review, 2026-09-07
                # follow-up — reproduced: $1M pretax-only / $0 ordinary
                # spending / $10,000/mo recurring income for 24 months
                # ($240,000 total) ended at ~$980,121, the same as if the
                # $240,000 had never existed). Matches
                # annual_engine.simulate_withdrawal_year's own convention
                # exactly (spending_need is never floored there either —
                # see its cash_available >= spending_need branch).
                # Second-earner gap income (backlog item 1, closed for
                # Tax Efficiency 2026-09-08 second follow-up): folded into
                # the recurring life_event_monthly channel — economically
                # the same thing (extra income reducing this year's net
                # need, banked as surplus if it exceeds the need), and
                # this loop already has a tested function for exactly
                # that shape. Allocation-free lookup (justin_gap_income_
                # for_year), same performance reasoning as the SS/
                # healthcare formulas already kept inline here.
                gap_income_this_year = justin_gap_income_for_year(
                    yr, justin_gap_years, justin_gap_income_at_start, _salary_growth_pct)
                net_need, surplus_credit = _cash_available_offsets_need(
                    year_need, guaranteed, life_event_cash, life_event_monthly + gap_income_this_year)
                taxable += surplus_credit

                # RMD — must take regardless of strategy
                rmd = _rmd(pretax, age, _rmd_start)
                tax_this_year = 0
                remaining = net_need

                # Every taxed draw below is grossed up so its AFTER-TAX
                # proceeds (not the gross withdrawal) cover `remaining` —
                # otherwise the tax accumulated in tax_this_year/lifetime_tax
                # is purely a reported number with no funding source: the
                # bucket only ever shrinks by the net spending need, so
                # final_balances/success_rate come out as if every
                # withdrawal had been tax-free while still claiming a real
                # lifetime tax bill was paid (external audit 2026-09-07,
                # reproduced with a $1M IRA / $100K spend / 1yr / 0% growth
                # — $22K "tax paid" alongside a $900K ending balance that
                # never actually paid for it). Matches
                # run_retirement_projection's existing gross-up pattern.
                if rmd > 0:
                    actual_rmd = min(rmd, pretax)
                    pretax -= actual_rmd
                    rmd_tax = actual_rmd * TAX_PRETAX
                    tax_this_year += rmd_tax
                    after_tax_rmd = actual_rmd - rmd_tax
                    if after_tax_rmd <= remaining:
                        remaining -= after_tax_rmd
                    else:
                        taxable += after_tax_rmd - remaining
                        remaining = 0

                if strategy in ('taxable_first', 'roth_first'):
                    _order = DEFAULT_ORDER if strategy == 'taxable_first' else ROTH_FIRST_ORDER
                    pretax, roth, taxable, hsa, remaining, _tax = _ordered_draw(
                        pretax, roth, taxable, hsa, remaining, _order, TAX_PRETAX, TAX_TAXABLE)
                    tax_this_year += _tax

                else:  # optimal — fill 0% LTCG bracket from taxable, then pretax/roth/hsa
                    # 0% LTCG threshold, MFJ 2026 — matches TaxPlanning.jsx's
                    # LTCG_2026 table. (Chain of stale figures here: $89,250
                    # was 2024, then $96,700 — caught 2026-09-05 — was 2025.)
                    # Extracted to _optimal_draw (consolidation follow-up,
                    # 2026-09-07, item 4) — a distinct draw POLICY from
                    # _ordered_draw's fixed bucket order, but the same
                    # shared-ledger conventions (gross-up, unmet need never
                    # silently dropped — see that function's docstring for
                    # the "$98,900 ever funded, reported 100% success
                    # anyway" bug this already fixed) and the same parity-
                    # tested-against-the-shared-engine standard.
                    cap_gains_limit = 98900
                    pretax, roth, taxable, hsa, remaining, _tax = _optimal_draw(
                        pretax, roth, taxable, hsa, remaining, cap_gains_limit, TAX_PRETAX, TAX_TAXABLE)
                    tax_this_year += _tax

                if remaining > 0:
                    any_unmet_need = True

                lifetime_tax += tax_this_year
                pretax  = max(0, pretax  * (1 + ret))
                roth    = max(0, roth    * (1 + ret))
                taxable = max(0, taxable * (1 + ret))
                hsa     = max(0, hsa     * (1 + ret))

            total_taxes.append(round(lifetime_tax))
            final_balances.append(round(pretax + roth + taxable + hsa))
            unmet_flags.append(any_unmet_need)

        taxes_sorted = sorted(total_taxes)
        bals_sorted  = sorted(final_balances)
        return {
            "median_lifetime_tax":    taxes_sorted[N//2],
            "p10_lifetime_tax":       taxes_sorted[int(N*0.10)],
            "p90_lifetime_tax":       taxes_sorted[int(N*0.90)],
            "median_final_balance":   bals_sorted[N//2],
            # A trial with money left but an unmet spending year in
            # between (the "optimal" strategy's fall-through gap above,
            # before this fix) used to still count as a success — checked
            # only the ending balance, never whether every year's need was
            # actually funded (external audit 2026-09-07, same root cause
            # as _run_single's on_track fix).
            "success_rate":           round(sum(1 for b, unmet in zip(final_balances, unmet_flags) if b > 0 and not unmet) / N * 100, 1),
        }

    taxable_first = run_strategy('taxable_first')
    roth_first    = run_strategy('roth_first')
    optimal       = run_strategy('optimal')

    best_tax = min(taxable_first["median_lifetime_tax"],
                   roth_first["median_lifetime_tax"],
                   optimal["median_lifetime_tax"])

    return {
        "retirement_age": ret_age,
        "retirement_end_age": end_age,
        "ss_timing":      ss_timing,
        "strategies": {
            "taxable_first": {**taxable_first, "label": "Taxable First", "description": "Draw taxable → pretax → Roth last"},
            "roth_first":    {**roth_first,    "label": "Roth First",    "description": "Draw Roth → taxable → pretax last"},
            "optimal":       {**optimal,        "label": "Optimal",       "description": "Fill 0% cap gains bracket, then pretax, Roth as buffer"},
        },
        "best_strategy_tax": best_tax,
        "simulations": N,
        # Second-earner gap income visibility (backlog P1,
        # CALCULATION_CONTRACT.md section 16) — shared by all 3
        # strategies above (computed once, before they branch — see
        # section 15), so it's surfaced once here rather than repeated
        # inside each strategy's own dict.
        "justin_gap_income_first_year": round(justin_gap_income_at_start),
        "justin_gap_years": justin_gap_years,
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
    }


def run_contribution_sensitivity(inputs: Dict, accounts: List[Dict], ret_age: int = 60,
                                  life_events: List[Dict] = None,
                                  surplus_allocations: List[Dict] = None) -> Dict:
    """
    Compare retirement outcomes at different contribution rates for remaining working years.
    Extra contributions above 6% go to Roth. Employer stays fixed at 9%.

    life_events/surplus_allocations: threaded through to the base
    run_retirement_projection call below only, for the base_portfolio/
    base_surplus comparison figures; both default to None/no-op.
    """
    from projection_engine import run_retirement_projection, _fv, _fv_annuity

    jason_age    = inputs["jason_age"]
    salary       = inputs.get("w2_salary", 0)
    pre_ret      = inputs["expected_return_pre_retirement"]
    inflation    = inputs["inflation_rate"]
    emp_pct_base = inputs.get("employee_401k_pct", 0.06)
    er_pct       = inputs.get("employer_401k_pct", 0.09)
    years_to_ret = max(0, ret_age - jason_age)

    # IRS 401(k) elective-deferral limits, 2026 (was a stale 2024 figure,
    # $23,000/$30,500) — verify against the current-year IRS figures
    # annually, same caveat as retirement_tools_engine.py's Roth phase-out
    # thresholds.
    LIMIT_UNDER_50  = 24500
    LIMIT_CATCHUP   = 32500  # age 50+ catch-up (base + $8,000)

    scenarios = []
    catch_up_limit = LIMIT_CATCHUP if jason_age >= 50 else LIMIT_UNDER_50

    contribution_scenarios = [
        # "Current" used to be hardcoded to 0.06 regardless of the
        # household's real employee_401k_pct — with a real rate of, say,
        # 10%, the fixed comparison points at or below 10% (including the
        # mislabeled "Current (6%)" row itself) all showed identical
        # projected portfolios, since the delta math below only ever
        # measured a scenario against this hardcoded 6% baseline, never
        # against what the household actually contributes (external
        # audit 2026-09-07).
        (f"Current ({emp_pct_base*100:.0f}%)", emp_pct_base),
        ("7% employee",      0.07),
        ("8% employee",      0.08),
        ("10% employee",     0.10),
        # salary=0 (not yet entered in Settings, or genuinely retired/no
        # W2 income) used to divide by zero here — a valid $0 shouldn't
        # crash Contribution Sensitivity, and by extension the whole
        # Historical Stress tab, which waits on this endpoint alongside
        # Roth conversion and its own stress-test call via Promise.all
        # and swallows any one of their failures (external audit
        # 2026-09-07). A scenario expressed as "% of salary" is
        # meaningless at $0 salary, so it contributes nothing rather than
        # crashing.
        ("Max catch-up",     min(catch_up_limit / salary, 0.99) if salary > 0 else 0.0),
    ]

    # Base retirement projection for comparison
    base_result = run_retirement_projection(inputs, accounts, ret_ages=[ret_age], life_events=life_events,
                                             surplus_allocations=surplus_allocations)
    timing = inputs.get("_ss_timing", "early")
    base_scenario = next(s for s in base_result["scenarios"] if s["label"] == f"age_{ret_age}_{timing}")
    base_surplus   = base_scenario["projected_surplus"]
    base_portfolio = base_scenario["portfolio_at_retirement"]

    # Every scenario's own annual_employee is capped at the IRS limit —
    # the reference point for "how much extra is this scenario
    # contributing" must be capped the exact same way, or the "Current"
    # row disagrees with itself: at a high enough salary (e.g. $500K at
    # 10% = $50,000/yr, above the $32,500 catch-up limit), "Current"'s own
    # annual_employee gets capped to $32,500 while the un-capped
    # salary * emp_pct_base ($50,000) was used as the delta reference,
    # producing a nonzero "Current" delta against itself — the base
    # projection's own $1.65M portfolio and "Current"'s reported $1.475M
    # disagreeing with no setting having changed at all (external audit
    # 2026-09-07).
    current_annual_employee = min(salary * emp_pct_base, catch_up_limit)

    for label, emp_pct in contribution_scenarios:
        annual_employee = min(salary * emp_pct, catch_up_limit)
        annual_employer = salary * er_pct
        annual_total    = annual_employee + annual_employer
        monthly_cost    = (annual_employee - current_annual_employee) / 12
        monthly_spending_cut = max(0, (annual_employee - current_annual_employee) * (1 - 0.32) / 12)

        # Extra (or reduced) Roth contributions vs. the real current rate,
        # compounded to retirement — signed, not clamped to a minimum of 0.
        # A scenario contributing LESS than emp_pct_base is a real,
        # legitimate comparison point (test it against a rate below your
        # own) and must show a negative delta, not an identical-to-current
        # 0 like every other below-current scenario would then also show
        # (external audit 2026-09-07 — "10%, current, and reductions all
        # showed the same portfolio").
        extra_annual    = annual_employee - current_annual_employee
        extra_fv_at_ret = _fv_annuity(extra_annual, pre_ret, years_to_ret)

        # For age 55: contributions stop at retirement (no employer match on extra)
        # For age 60+: contributions continue so full FV applies
        portfolio_delta = round(extra_fv_at_ret)
        surplus_delta   = round(extra_fv_at_ret)

        # Breakeven: how many years of retirement spending does the extra surplus buy
        # (only meaningful for a genuine gain — a reduced-contribution scenario's
        # negative surplus_delta doesn't "buy" years of anything).
        annual_spend = inputs["retirement_income_today_dollars"]
        breakeven_years = surplus_delta / annual_spend if annual_spend > 0 and surplus_delta > 0 else 0

        scenarios.append({
            "label":                 label,
            "employee_pct":          round(emp_pct * 100, 1),
            "annual_employee":       round(annual_employee),
            "annual_employer":       round(annual_employer),
            "annual_total":          round(annual_total),
            "monthly_spending_cut":  round(monthly_spending_cut),
            "portfolio_at_ret":      round(base_portfolio + portfolio_delta),
            "surplus_at_ret":        round(base_surplus + surplus_delta),
            "portfolio_delta":       round(portfolio_delta),
            "surplus_delta":         round(surplus_delta),
            "breakeven_years":       round(breakeven_years, 1),
        })

    return {
        "base_portfolio":  base_portfolio,
        "base_surplus":    base_surplus,
        "years_to_retire": years_to_ret,
        "retirement_age":  ret_age,
        "salary":          salary,
        "scenarios":       scenarios,
    }


def _minimum_survivor_funding(net_needs: List[float], post_ret: float) -> float:
    """Minimum non-negative starting capital that funds every year of a
    dated, signed cash-flow sequence, replaying the same spend-then-grow
    order the shared annual engine uses (independent review,
    2026-09-08, sixth pass -- CALCULATION_CONTRACT.md section 18).

    `net_needs[i]` is that year's UNFLOORED (need - guaranteed) figure --
    positive means a real shortfall to fund, negative means a real
    surplus (e.g. Justin's gap wages exceeding spending) that reduces
    what must be funded *for that year*, but a surplus in a later year
    can never retroactively cover an earlier year's shortfall, because
    the money simply isn't available yet at that point in the timeline.

    Solved by backward substitution: walk the years in reverse, and at
    each step compute the capital that must exist at the START of that
    year to (a) cover its own net need immediately -- funds are spent
    before that year's growth is applied, matching
    simulate_withdrawal_year's own order, so the first year in the
    sequence must be entirely undiscounted -- and (b) still leave enough,
    after one year of growth, to cover everything required from the
    years after it:

        required = max(0, net_need + required_from_later_years / (1 + post_ret))

    The max(0, ...) at each step is what prevents an early surplus from
    "spending forward" into a later shortfall: once a year's own need is
    covered, any leftover from later requirements is dropped, not carried
    backward past that point either -- each year is only ever asked to
    hold what the years at-or-after it still need, discounted to its own
    start.
    """
    required = 0.0
    for net_need in reversed(net_needs):
        required = max(0.0, net_need + required / (1 + post_ret))
    return required


def _run_survivor_scenario_two_age(inputs: Dict, accounts: List[Dict], jason_ret_age: int, justin_ret_age: int,
                                    ss_timing: str, deceased: str, death_age: int,
                                    survivor_need_factor: float,
                                    life_events: List[Dict], surplus_allocations: List[Dict],
                                    trust_available_to_survivor: bool = False,
                                    joint_accounts_survivorship: bool = True,
                                    spousal_rollover_election: bool = True) -> Dict:
    """Two-age Survivor Scenario -- explicit, independent retirement ages
    for both spouses, and an owner-attributed account ledger, instead of
    run_survivor_scenario's single ret_age and single pooled portfolio
    (CALCULATION_CONTRACT.md sections 36-37, Milestone 4 of 4, design
    approved before any of this existed).

    trust_available_to_survivor/joint_accounts_survivorship/
    spousal_rollover_election (section 37.1-37.3): explicit scenario
    assumptions, never inferred from an account's owner label alone --
    - trust_available_to_survivor (default False, conservative): trust-
      owned balances are excluded from the survivor's resources unless
      explicitly confirmed available (this app has no way to know a
      trust's own succession terms).
    - joint_accounts_survivorship (default True, JTWROS being the
      common case for a married couple, but a STATED default, not an
      inference from the word "joint"): True passes the joint bucket to
      the survivor in full; False applies the tenants-in-common legal
      default (only half is the survivor's own, the other half is
      modeled as lost to the household).
    - spousal_rollover_election (default True, the single most common
      real choice and the only one this narrow v1 supports): True
      merges the deceased's own pretax balance into the survivor's own
      for spending AND for computing the survivor's own post-death RMDs
      against the merged total; False excludes the deceased's own
      pretax entirely (v1 does not attempt to model a separately-
      scheduled inherited IRA with its own RMD timeline -- flagged in
      the result, not silently defaulted to rollover behavior anyway).
      Roth/taxable/HSA balances are NOT gated by this election -- unlike
      pretax, they carry no election-dependent RMD mechanics in this
      app's model, so they always merge into the survivor's own
      resources regardless.

    Death-year ordering (section 37.5): the pre-death walk
    (run_owner_split_two_dimensional_projection) runs the death year
    itself as a normal both-alive year, so that year's own RMD (if any)
    is already satisfied by construction, not a separate event. Wages
    stop for the deceased at year-end; the insurance payout, ownership
    transfer, and the survivor's own distinct (reduced) spending pattern
    all begin together in the FIRST post-death year -- unchanged from
    single-axis's own reviewed timing (section 18).

    Post-death RMDs (section 37.4, v1-required) are REAL, not just
    reported: the survivor's own merged pretax sub-balance is tracked
    separately from every other bucket type through the post-death
    walk, and _rmd is computed against it using the SURVIVOR's own age
    (not Jason's, unlike every other two-age consumer's still-out-of-
    scope aggregate/Jason-anchored RMD) -- a real, forced draw each year
    once the survivor reaches their own rmd_start_age. The RMD amount and
    every ongoing pretax withdrawal ARE taxed (audit fix, 2026-09-14, P1
    -- this used to pair real RMD mechanics with no_tax_model(), taxing
    neither the RMD nor anything else, which was never the intent of
    this milestone's own "stays as unmodeled as single-axis's documented
    limitation" note below -- that note was always about the MFJ->single
    bracket TABLE, not about skipping taxation outright). Priced via
    _pretax_marginal_tax_rate, the same MFJ-bracket-table simplification
    single-axis Survivor documents (no MFJ->single bracket jump) -- this
    milestone adds real RMD mechanics AND real taxation on top of that
    same simplification, it does not remove either.

    Pension commencement before Jason's own retirement (section 37.5,
    decided by Jason 2026-09-08: Option A) -- if Jason is the deceased
    and dies before his own actual retirement, the survivor still
    receives the full 100% Joint & Survivor pension figure, exactly as
    if Jason had retired at the moment of death.

    Independent review, 2026-09-08, fourth follow-up: findings 2, 3, 5,
    6, 7, 8 (all reproduced against this function specifically) --
    2. (P1) Pension is now re-evaluated PER YEAR in the post-death loop
       against the survivor's own advancing age (two_age_pension_for_year),
       not frozen at the death row's single snapshot -- previously, if
       Justin died before Jason's own retirement, Jason's pension stayed
       frozen at the death-year's $0 forever, even after Jason himself
       later reached his actual retirement age.
    3. (P1) Social Security is now computed PER YEAR the same way the
       pre-death walk computes it (each spouse's own ss_timing-selected
       annual benefit, COLA-compounded from their own claim age), taking
       the higher of the two for the survivor -- previously a single flat
       max(raw jason_social_security, raw justin_social_security) input
       ignored ss_timing entirely and never carried forward the already-
       selected benefit's own accumulated COLA.
    5. (P1) Post-death life events (post_events, built the same way
       run_owner_split_two_dimensional_projection builds its own
       post_life_events) are now applied both to the withdrawal schedule
       (life_event_cash passed into simulate_withdrawal_year, event_monthly
       netted against need) and to net_needs, so _minimum_survivor_funding's
       insurance-shortfall calc reflects them too -- previously
       life_event_cash=0.0 was hardcoded, silently dropping any expense or
       windfall dated after the death year from both.
    6. (P2) A death requested before either spouse has retired (i.e.
       death_jason_age < phase2_start_age, before the owner-split walk has
       any accumulation-phase row to model against) is now explicitly
       rejected (has_data: False, an error/message explaining why) instead
       of silently snapping forward to the first available row while still
       reporting the originally-requested death_age unchanged.
    7. (P2) Joint/trust contributions are now split into their own
       pretax/other components (joint_pretax_contribution/
       joint_other_contribution, trust_pretax_contribution/
       trust_other_contribution) and added respectively into
       starting_pretax/starting_other -- previously the whole joint/trust
       balance (every type summed together) was folded entirely into
       starting_other, so any pretax portion lost its RMD-triggering
       status the moment it transferred to the survivor.
    8. (P2) When Justin is deceased, his own final-year RMD obligation
       (computed against HIS OWN age and HIS OWN individually-owned pretax
       balance, since the pre-death walk's RMD is always Jason-anchored
       and never independently checks Justin's own age) is now forced out
       of his pretax bucket into taxable before the ownership transfer --
       previously an older Justin's own RMD obligation in his final year
       could go completely unenforced (reproduced: Jason 61/Justin 75,
       Justin's own $1,000,000 IRA produced $0 death-year RMD versus the
       $40,650 this repository's own RMD table produces for that balance
       and age)."""
    from projection_engine import (run_owner_split_two_dimensional_projection, OWNER_BUCKETS,
                                    two_age_still_working_income_inputs)

    jason_age  = inputs["jason_age"]
    justin_age = inputs["justin_age"]
    post_ret   = inputs["expected_return_post_retirement"]
    inflation  = inputs["inflation_rate"]
    age_gap    = jason_age - justin_age
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)
    state_tax_rate = inputs.get("state_income_tax_rate", 0) or 0

    # timeline built once, up front -- used for the pension-gate age
    # (jason_effective_start_age), post-death life events, gap income
    # below, AND (independent review, 2026-09-08, eighth follow-up) to
    # compute phase2_start_age/later_retiree directly -- the IDENTICAL
    # formulas run_owner_split_two_dimensional_projection uses
    # internally (phase2_start_age = jason_age + timeline.phase2_start_years,
    # later_retiree = timeline.later_retiree), needed here BEFORE the
    # walk itself runs so death_jason_age can be threaded into that
    # single walk call from the start (see below).
    timeline = build_two_person_timeline(jason_age, justin_age, jason_ret_age, justin_ret_age,
                                          inputs.get("retirement_end_age"))
    jason_effective_start_age = timeline.jason_effective_start_age
    phase2_start_age = jason_age + timeline.phase2_start_years
    later_retiree = timeline.later_retiree

    if death_age is None:
        deceased_effective_start_age = (phase2_start_age if deceased == "jason"
                                         else phase2_start_age - age_gap)
        death_age = deceased_effective_start_age + 10

    death_jason_age = death_age if deceased == "jason" else death_age + age_gap

    # Finding 6 fix: a death before EITHER spouse has retired has no
    # accumulation-phase row in `yearly` (the owner-split walk only
    # starts at phase2_start_age) -- reject explicitly rather than
    # silently snapping forward to the first available row while still
    # reporting the originally-requested death_age.
    if death_jason_age < phase2_start_age:
        return {
            "has_data": False,
            "mode": "two_age",
            "error": "death_before_first_retirement_unsupported",
            "message": (
                f"A death at age {death_age} is before age {phase2_start_age}, when either spouse "
                f"first retires in this scenario -- the owner-split projection has no pre-retirement "
                f"accumulation-phase data to model a death against. Choose a death age on or after "
                f"the first retirement, or adjust the retirement ages."
            ),
        }

    # Independent review, 2026-09-08, eighth follow-up, P1: death_jason_age
    # and deceased are now passed INTO the walk itself, so the deceased's
    # own final-year RMD is incorporated as part of THAT year's own
    # single calculation (tax rate, spending funding, ownership
    # allocation, growth all computed together) -- not as a downstream
    # patch applied after the year's own numbers were already final.
    # Every earlier round of this fix (findings 8, fifth-follow-up-1,
    # sixth-follow-up-2) patched death_row's already-finished balances
    # afterward and kept finding new ways that went wrong: double-
    # withdrawing, bypassing tax, bypassing growth, and now (eighth
    # follow-up) funding spending from the wrong money and using a
    # stale tax rate. Reproduced: Jason 61, Justin 75, Justin's
    # $1,000,000 IRA, $100,000 joint taxable, $50,000 spending, joint
    # survivorship disabled -- the old patch-after-the-fact approach
    # reported $1,020,935 (the RMD never got the chance to fund spending
    # before joint taxable was drawn down); integrated, it's $1,002,642.
    # With a $100,000 pension funding $100,000 spending, folding the
    # extra RMD into `rmd` BEFORE the tax-rate estimate correctly moves
    # the marginal rate from 12% to 22% (was stuck at the stale
    # pre-addition rate) -- $991,057, not $995,122.
    # External audit review of commit 0c1a569, finding 1 (P1):
    # run_owner_split_two_dimensional_projection now takes
    # jason_ss_claim_age/justin_ss_claim_age as EXPLICIT parameters only
    # (CALCULATION_CONTRACT.md section 49, finding 1's architectural
    # fix) -- it no longer reads them off `inputs` at all. This call
    # left them unset, so the pre-death owner walk silently fell back to
    # the legacy ss_timing early/delayed default regardless of what
    # claim age the dispatcher had already resolved and injected into
    # `inputs` above resolve_ss_benefits's own call a few lines down.
    # Reproduced exactly: both spouses 67, Jason claims at 70, Justin
    # dies at 69, $1M portfolio, zero spending/returns -- the pre-death
    # walk credited three years (67-69) of Jason's EARLY benefit he
    # never actually claims, reporting $1,063,000 at death instead of
    # $1,000,000. Fixed by passing the same claim ages the post-death
    # resolve_ss_benefits call below already reads off `inputs`.
    _jason_ss_claim_age = inputs.get("jason_ss_claim_age")
    _justin_ss_claim_age = inputs.get("justin_ss_claim_age")
    walk = run_owner_split_two_dimensional_projection(inputs, accounts, jason_ret_age, justin_ret_age,
                                                        ss_timing=ss_timing, salary_growth_pct=_salary_growth_pct,
                                                        life_events=life_events, surplus_allocations=surplus_allocations,
                                                        death_jason_age=death_jason_age, deceased=deceased,
                                                        jason_ss_claim_age=_jason_ss_claim_age, justin_ss_claim_age=_justin_ss_claim_age)
    yearly = walk["yearly_detail"]

    death_row_index = next((i for i, y in enumerate(yearly) if y["jason_age"] >= death_jason_age), None)
    if death_row_index is None:
        return {"has_data": False}
    death_row = yearly[death_row_index]
    death_jason_age = death_row["jason_age"]

    end_age = max(death_jason_age + 1, min(110, int(inputs.get("retirement_end_age") or 99)))

    if deceased == "jason":
        payout = (inputs.get("jason_life_basic", 0) + inputs.get("jason_life_supplemental", 0)
                  + inputs.get("jason_life_term", 0))
        survivor_owner, deceased_owner = "justin", "jason"
    else:
        payout = (inputs.get("justin_life_ul", 0) + inputs.get("justin_life_whole", 0)
                  + inputs.get("person2_life_employer", 0) + inputs.get("justin_life_term", 0)
                  + inputs.get("justin_life_kids", 0))
        survivor_owner, deceased_owner = "jason", "justin"

    # The deceased's own final-year RMD (findings 8, fifth-follow-up-1,
    # sixth-follow-up-2, eighth-follow-up-1) is now fully incorporated
    # INSIDE death_row itself -- run_owner_split_two_dimensional_projection
    # folded it into that year's own tax rate, spending funding, ownership
    # allocation, and growth as a single calculation (death_jason_age/
    # deceased passed into the walk above). death_row["owner_balances"]
    # is simply read as-is, no downstream patch needed or applied.
    ob = death_row["owner_balances"]

    # Ownership transfer at death (section 37.1-37.3, explicit scenario
    # assumptions, never inferred).
    survivor_pretax_start = ob[survivor_owner]["pretax"] + (ob[deceased_owner]["pretax"] if spousal_rollover_election else 0.0)
    survivor_other_start = (
        ob[survivor_owner]["roth"] + ob[survivor_owner]["taxable"] + ob[survivor_owner]["hsa"]
        + ob[deceased_owner]["roth"] + ob[deceased_owner]["taxable"] + ob[deceased_owner]["hsa"]
    )
    # Finding 7 fix: joint/trust contributions split into their own
    # pretax/other components so a transferred pretax dollar keeps its
    # RMD-triggering status in the survivor's own pretax bucket, instead
    # of every type getting blended into "other" money.
    joint_pretax = ob["joint"]["pretax"]
    joint_other  = ob["joint"]["roth"] + ob["joint"]["taxable"] + ob["joint"]["hsa"]
    joint_total  = joint_pretax + joint_other
    joint_pretax_contribution = joint_pretax if joint_accounts_survivorship else joint_pretax * 0.5
    joint_other_contribution  = joint_other  if joint_accounts_survivorship else joint_other  * 0.5
    trust_pretax = ob["trust"]["pretax"]
    trust_other  = ob["trust"]["roth"] + ob["trust"]["taxable"] + ob["trust"]["hsa"]
    trust_total  = trust_pretax + trust_other
    trust_pretax_contribution = trust_pretax if trust_available_to_survivor else 0.0
    trust_other_contribution  = trust_other  if trust_available_to_survivor else 0.0

    portfolio_at_death = sum(ob[o][t] for o in OWNER_BUCKETS for t in ("pretax", "roth", "taxable", "hsa"))
    starting_pretax = survivor_pretax_start + joint_pretax_contribution + trust_pretax_contribution
    starting_other  = survivor_other_start + joint_other_contribution + trust_other_contribution + payout
    starting_balance = starting_pretax + starting_other

    # Social Security selection (finding 3 fix): the SAME per-spouse,
    # ss_timing-selected, own-claim-age convention every other two-age
    # consumer in this file already uses -- these base annual/age
    # figures feed the per-year COLA-compounding gate in the post-death
    # loop below, not a single flat scalar applied directly. As of
    # 2026-09-08 (CALCULATION_CONTRACT.md section 44, milestone 5),
    # resolve_ss_benefits provides them -- jason_ss_claim_age/justin_ss_
    # claim_age read off `inputs` (the public run_survivor_scenario
    # dispatcher injects its own same-named params into `inputs` before
    # delegating here), same convention as every other two-age consumer.
    jason_ss_annual, jason_ss_age, justin_ss_annual, justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, inputs.get("jason_ss_claim_age"), inputs.get("justin_ss_claim_age"))

    # Pension (finding 2 fix): section 37.5, Option A (decided) -- if
    # Jason (its owner) is the deceased, the survivor gets the full
    # pension figure unconditionally, every post-death year, regardless
    # of whether Jason had actually retired yet. If Justin is deceased,
    # Jason (the survivor) continues toward his own actual retirement and
    # the pension is gated per year against his own advancing age in the
    # loop below (two_age_pension_for_year), not frozen at the death
    # row's own (possibly still-gated-to-$0) snapshot.
    pension_annual = pension_for_age(inputs, jason_ret_age)

    years_since_today = death_row["year"] - CURRENT_YEAR
    income_today = inputs["retirement_income_today_dollars"]
    income_need_at_death = income_today * ((1 + inflation) ** years_since_today) * survivor_need_factor

    # Gap income (section 37.3): generalizes single-axis's own
    # `deceased != "justin"` gate to whichever spouse is actually
    # later_retiree -- the still-working spouse's income doesn't exist
    # if THEY are the one who died, regardless of which spouse that is.
    phase2_duration_years, still_working_income_at_start = two_age_still_working_income_inputs(
        inputs, timeline, _salary_growth_pct)
    gap_income_still_applies = deceased != later_retiree

    # Post-death life events (finding 5 fix): built the identical way
    # run_owner_split_two_dimensional_projection builds its own
    # post_life_events, so the post-death schedule sees the same events
    # the pre-death walk would have, instead of none at all.
    retirement_year_for_events = timeline.retirement_year
    _, post_events = _split_life_events(life_events, retirement_year_for_events)
    post_events = post_events + _post_retirement_asset_sale_events(inputs, jason_age, phase2_start_age)

    survivor_rmd_start_age = rmd_start_age(inputs["justin_age"] if survivor_owner == "justin" else inputs["jason_age"])

    schedule = []
    net_needs = []
    pretax_bal = max(0.0, starting_pretax)
    other_bal  = max(0.0, starting_other)
    depleted_age = None
    first_year_pension = None
    first_year_ss = None
    for i, age in enumerate(range(death_jason_age + 1, end_age)):
        calendar_year = death_row["year"] + (i + 1)
        need = income_need_at_death * ((1 + inflation) ** (i + 1))

        # Pension, finding 2 fix -- see the pension_annual comment above.
        year_pen = pension_annual if deceased == "jason" else two_age_pension_for_year(
            pension_annual, age, jason_effective_start_age)

        # Social Security, finding 3 fix -- each spouse's own selected-
        # timing, age-adjusted, COLA-compounding benefit, the survivor
        # receiving the higher of the two (their own continuing benefit,
        # or a widow(er)'s survivor benefit on the deceased's record).
        justin_age_this_year = age - age_gap
        year_jss = jason_ss_annual * ((1 + inflation) ** max(0, age - jason_ss_age)) if age >= jason_ss_age else 0.0
        year_uss = (justin_ss_annual * ((1 + inflation) ** max(0, justin_age_this_year - justin_ss_age))
                    if justin_age_this_year >= justin_ss_age else 0.0)
        survivor_ss_this_year = max(year_jss, year_uss)

        guaranteed = year_pen + survivor_ss_this_year
        if first_year_pension is None:
            first_year_pension, first_year_ss = year_pen, survivor_ss_this_year

        # Post-death life events, finding 5 fix.
        event_cash, event_monthly = _post_retirement_year_effects(post_events, calendar_year)
        need -= event_monthly

        # yr (relative to phase2_start, TwoPersonTimeline's own anchor,
        # not single-axis Timeline's effective_start_age) -- age is
        # always in Jason-age terms in this loop.
        gap_income_this_year = (
            justin_gap_income_for_year(age - phase2_start_age, phase2_duration_years,
                                        still_working_income_at_start, _salary_growth_pct)
            if gap_income_still_applies else 0.0
        )
        need -= gap_income_this_year

        survivor_age_this_year = age if survivor_owner == "jason" else age - age_gap
        rmd = _rmd(pretax_bal, survivor_age_this_year, survivor_rmd_start_age)
        # RMD/pretax taxation (audit finding, 2026-09-14, P1): this used
        # no_tax_model() -- the RMD amount was computed correctly (section
        # 37.4) but never actually taxed, nor was any further pretax draw,
        # contradicting the contract's "RMD tax is always at the pretax
        # marginal rate" rule (section 2.5) and this function's own
        # docstring, which only ever meant to leave the MFJ->single
        # bracket-table jump unmodeled -- not skip taxation entirely.
        # Priced the same way every other consumer in this file prices a
        # survivor-year pretax dollar: current MFJ bracket table (still the
        # documented simplification) plus state rate, against guaranteed
        # income + this year's RMD. survivor_ss_this_year is passed as the
        # single "jss" arg (a survivor only ever has ONE active SS
        # benefit, already deduplicated via max() above), uss=0.
        pretax_tax_rate = _pretax_marginal_tax_rate(year_pen, survivor_ss_this_year, 0.0, rmd, state_tax_rate)

        draw = max(0, need - guaranteed - event_cash)
        net_needs.append(need - guaranteed - event_cash)
        total_bal = pretax_bal + other_bal
        if depleted_age is None and total_bal <= 0 and draw > 0:
            depleted_age = age

        result = simulate_withdrawal_year(
            opening=AccountState(pretax=pretax_bal, taxable=other_bal),
            spending_need=need,
            guaranteed_income=guaranteed,
            life_event_cash=event_cash,
            rmd_amount=rmd,
            tax_model=marginal_bracket_tax_model(pretax_rate=pretax_tax_rate, taxable_rate=0.0),
            growth_rate=post_ret,
            order=("taxable", "pretax"),
        )
        pretax_bal, other_bal = result.closing.pretax, result.closing.taxable
        bal_after = pretax_bal + other_bal

        schedule.append({"age": age, "starting_balance": round(total_bal), "draw": round(draw),
                          "required_minimum_distribution": round(rmd),
                          "ending_balance": round(bal_after)})
        if bal_after <= 0 and depleted_age is None and total_bal > 0:
            depleted_age = age

    if first_year_pension is None:
        # No post-death years at all (end_age == death_jason_age + 1) --
        # report what the very first (only) year would have been, same
        # formulas as inside the loop, so the headline figures are never
        # left as None.
        first_year_pension = (pension_annual if deceased == "jason"
                               else two_age_pension_for_year(pension_annual, death_jason_age + 1, jason_effective_start_age))
        _justin_age_next = (death_jason_age + 1) - age_gap
        _year_jss = (jason_ss_annual * ((1 + inflation) ** max(0, (death_jason_age + 1) - jason_ss_age))
                     if (death_jason_age + 1) >= jason_ss_age else 0.0)
        _year_uss = (justin_ss_annual * ((1 + inflation) ** max(0, _justin_age_next - justin_ss_age))
                     if _justin_age_next >= justin_ss_age else 0.0)
        first_year_ss = max(_year_jss, _year_uss)

    survives = depleted_age is None
    additional_insurance_needed = 0
    if not survives:
        cap_need = _minimum_survivor_funding(net_needs, post_ret)
        additional_insurance_needed = max(0, round(cap_need - starting_balance))

    if survives:
        recommendation = (
            f"If {deceased} dies at {death_age}, the ${payout:,.0f} life insurance payout plus the portfolio "
            f"(${portfolio_at_death:,.0f} at that point) covers the survivor's needs through age {end_age}, assuming "
            f"living costs drop to {survivor_need_factor*100:.0f}% of the couple's target and Social Security "
            f"switches to the higher of the two benefits. This doesn't account for the tax-bracket jump from "
            f"filing jointly to filing single, which would add real drag on top of this."
        )
    else:
        recommendation = (
            f"If {deceased} dies at {death_age}, the plan runs out around age {depleted_age} for the survivor — "
            f"about ${additional_insurance_needed:,.0f} more life insurance on {deceased} would close that gap "
            f"(today's dollars, before accounting for the MFJ-to-single tax-bracket jump, which would push the "
            f"real number higher)."
        )

    return {
        "has_data": True,
        "mode": "two_age",
        "jason_ret_age": jason_ret_age,
        "justin_ret_age": justin_ret_age,
        "deceased": deceased,
        "death_age": death_age,
        "survivor_end_age": end_age,
        "portfolio_at_death": round(portfolio_at_death),
        "life_insurance_payout": round(payout),
        "starting_balance_after_payout": round(starting_balance),
        # Finding 7/8 fix diagnostics: the pretax/other split of the
        # survivor's own starting balance, same purpose as
        # trust_balance_at_death/joint_balance_at_death below -- lets a
        # caller see that a transferred pretax dollar (finding 7) and a
        # deceased spouse's own final-year RMD catch-up (finding 8)
        # actually moved money between buckets, not just that the total
        # is unchanged.
        "starting_pretax_after_payout": round(starting_pretax),
        "starting_other_after_payout": round(starting_other),
        # Finding 2/3 fix: pension/SS are now computed PER YEAR in the
        # post-death loop (see the docstring), not a single frozen
        # scalar -- report the first post-death year's own values as the
        # headline figures, same key names as before.
        "survivor_ss_annual": round(first_year_ss),
        "pension_annual": round(first_year_pension),
        "income_need_at_death": round(income_need_at_death),
        "survivor_need_factor": survivor_need_factor,
        "survives": survives,
        "depleted_age": depleted_age,
        "additional_insurance_needed": additional_insurance_needed,
        "recommendation": recommendation,
        "schedule": schedule[::2],
        "trust_available_to_survivor": trust_available_to_survivor,
        "joint_accounts_survivorship": joint_accounts_survivorship,
        "spousal_rollover_election": spousal_rollover_election,
        "trust_balance_at_death": round(trust_total),
        "joint_balance_at_death": round(joint_total),
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
        "account_ownership_limitation": walk["account_ownership_limitation"],
    }


def run_survivor_scenario(inputs: Dict, accounts: List[Dict], ret_age: int = 60,
                           deceased: str = "jason", death_age: int = None,
                           survivor_need_factor: float = 0.75,
                           life_events: List[Dict] = None,
                           surplus_allocations: List[Dict] = None,
                           jason_ret_age: int = None, justin_ret_age: int = None,
                           ss_timing: str = "early",
                           trust_available_to_survivor: bool = False,
                           joint_accounts_survivorship: bool = True,
                           spousal_rollover_election: bool = True,
                           jason_ss_claim_age: int = None, justin_ss_claim_age: int = None) -> Dict:
    """jason_ss_claim_age/justin_ss_claim_age (2026-09-08, CALCULATION_
    CONTRACT.md section 44, milestone 4): opt-in continuous SS claiming
    age 62-70 per spouse, via the shared resolve_ss_benefits -- also
    fixes a pre-existing gap this function had versus every other
    consumer: survivor_ss_annual read the raw jason_social_security/
    justin_social_security inputs directly, ignoring ss_timing entirely
    (a household that selected "delayed" still saw the survivor
    schedule computed off the early-claim figure). Still a single flat
    figure COLA'd from the death year forward (unchanged simplification
    -- rebuilding this into a genuinely per-year claim-age-gated
    schedule, like the two-age Survivor's own finding-3 fix, is a
    larger scope than adding claim-age input support and not attempted
    here).

    jason_ret_age/justin_ret_age (2026-09-08, CALCULATION_CONTRACT.md
    sections 36-37, Milestone 4 of 4): two-age mode with an owner-
    attributed account ledger, both ages required together, delegating
    entirely to _run_survivor_scenario_two_age. ret_age's own single-axis
    behavior below is completely unaffected when these are left at their
    None default. trust_available_to_survivor/joint_accounts_
    survivorship/spousal_rollover_election are two-age-only explicit
    scenario assumptions (section 37.1-37.3) with no single-axis
    equivalent (single-axis has never distinguished account ownership at
    all).

    Stress-tests the plan assuming one spouse dies during retirement:
    the deceased's life insurance payout is added to the portfolio, Social
    Security switches to the survivor benefit (the higher of the two, not
    both — that's how SS survivor benefits actually work), pension is
    assumed 100% Joint & Survivor (matching this codebase's existing
    PENSION_100J_S assumption), and income need is scaled down by
    survivor_need_factor to reflect one person's living costs instead of
    two (0.75 is a common financial-planning rule of thumb; adjustable).

    RMD and pretax withdrawals ARE taxed (audit fix, 2026-09-14, P1 —
    previously no_tax_model() left every survivor-year withdrawal
    completely untaxed, including the mandatory RMD itself, contradicting
    the contract's "RMD tax is always at the pretax marginal rate" rule).
    Priced the same way every other consumer in this file prices a
    pretax dollar: the current MFJ bracket table plus the household's
    state rate (_pretax_marginal_tax_rate). Does NOT fully model the
    MFJ->Single tax-bracket change on ongoing withdrawals — i.e. still
    uses the MFJ table rather than switching to single-filer brackets —
    that's a real additional drag this doesn't capture, flagged in the
    recommendation rather than silently baked in as a precise number,
    since integrating it would mean re-deriving the whole withdrawal-
    order/tax engine rather than reusing the baseline projection the way
    everything else here does. Post-death life events/asset sales ARE
    now applied (same fix pass) — see _split_life_events/
    _post_retirement_asset_sale_events below.

    life_events/surplus_allocations: threaded through to
    run_retirement_projection below for the pre-death baseline portfolio
    only; both default to None/no-op.

    **Second-earner gap income — explicit timing contract** (backlog P2,
    CALCULATION_CONTRACT.md section 16): justin_gap_years/
    justin_gap_income_at_start are computed ONCE, from the household's
    original withdrawal timeline (`years_to_ret = max(0, ret_age -
    jason_age)`, the same scenario-relative window every other consumer
    uses) — death does not shift or reset this window. Concretely:
    - `deceased == "jason"` (Justin survives): gap income applies for
      each survivor-schedule year `age` (Jason-age terms) where
      `age - timeline.effective_start_age < justin_gap_years` — i.e.
      exactly the years that would have been gap-income years in the
      pre-death baseline, restricted to the years AFTER death (the
      schedule already starts at `death_jason_age + 1`, never the death
      year itself — see the loop's own comment on that boundary). If
      Justin's own gap window ends before death, or death happens after
      Justin has already retired, gap income is 0 for the entire
      survivor schedule — there's no year left in the window to apply
      it to.
    - `deceased == "justin"`: gap income is 0 for every year, full stop
      — Justin's income doesn't exist once he's the one who died,
      regardless of where death falls relative to his own gap window.
    - An already-past `ret_age` selection (household older than the
      selected scenario age) still uses `timeline.effective_start_age`
      (the real current age, not the fictional selected one) as the
      window's anchor — same past-ret_age correction every other
      consumer already applies, so the gap window's start doesn't shift
      just because a stale ret_age was picked.
    See `TestRunSurvivorScenario`'s gap-income tests for hand-calculated
    cases covering Justin dying before/during/after his own gap window,
    and a past-selected-ret_age scenario.
    """
    if _require_both_two_age_or_neither(jason_ret_age, justin_ret_age):
        # Independent review, 2026-09-08, ninth follow-up, finding 1 (P1):
        # the old version here blindly overwrote BOTH spouses' claim-age
        # fields with this call's own explicit params, even when only
        # ONE spouse was actually being overridden -- silently clearing
        # the OTHER spouse's own saved value back to None. Fixed:
        # resolve_ss_claim_ages layers explicit override > whatever
        # `inputs` already has (the saved value) > None, per spouse
        # independently, and clamps to [62, 70].
        _jason_ss_claim_age, _justin_ss_claim_age = resolve_ss_claim_ages(
            inputs, jason_ss_claim_age, justin_ss_claim_age)
        if _jason_ss_claim_age is not None or _justin_ss_claim_age is not None:
            inputs = {**inputs, "jason_ss_claim_age": _jason_ss_claim_age, "justin_ss_claim_age": _justin_ss_claim_age}
        return _run_survivor_scenario_two_age(inputs, accounts, jason_ret_age, justin_ret_age, ss_timing,
                                               deceased, death_age, survivor_need_factor,
                                               life_events, surplus_allocations,
                                               trust_available_to_survivor, joint_accounts_survivorship,
                                               spousal_rollover_election)

    from projection_engine import run_retirement_projection

    jason_age  = inputs["jason_age"]
    justin_age = inputs["justin_age"]
    post_ret   = inputs["expected_return_post_retirement"]
    inflation  = inputs["inflation_rate"]
    age_gap    = jason_age - justin_age  # positive: jason is older
    state_tax_rate = inputs.get("state_income_tax_rate", 0) or 0

    # Second-earner gap income (2026-09-08 second follow-up,
    # CALCULATION_CONTRACT.md section 14 → 15): only meaningful if Justin
    # is the SURVIVOR, not the deceased -- Justin's own continued working
    # income obviously stops entirely if Justin is the one who died,
    # rather than just tapering off at his own retirement age like every
    # other consumer's version of this offset. Gated at the point of use
    # below (deceased != "justin"), not here, since justin_gap_years/
    # justin_gap_income_at_start themselves don't depend on who died.
    _salary_growth_pct = inputs.get("_salary_growth_pct", 0.0)
    _years_to_ret_survivor = max(0, ret_age - jason_age)
    _justin_years_to_retire_survivor = justin_years_to_retire_for(inputs, justin_age, _years_to_ret_survivor)
    justin_gap_years, justin_gap_income_at_start = justin_gap_income_inputs(
        inputs, _justin_years_to_retire_survivor, _years_to_ret_survivor, _salary_growth_pct)

    # timeline_engine.build_timeline: same shared source every other
    # withdrawal-phase consumer uses. The death_age default below was the
    # second of the two adjacent cases flagged alongside the asset-sale
    # timing fix (independent review, 2026-09-07, third follow-up): "10
    # years into retirement" defaulted to `ret_age + 10`, which for an
    # already-past selected ret_age (e.g. 55 while actually 65 today)
    # could default to a death age at or before the household's REAL
    # current age — effectively "already dead" rather than 10 years from
    # now.
    timeline = build_timeline(jason_age, justin_age, ret_age, inputs.get("retirement_end_age"))
    if death_age is None:
        # Fixed to effective_start_age but computed in JASON's terms
        # unconditionally — wrong for deceased="justin", since the code
        # just below (death_jason_age = death_age if deceased == "jason"
        # else death_age + age_gap) treats `death_age` as already being
        # in the DECEASED person's own age terms whenever deceased !=
        # "jason" (independent review, 2026-09-07, fourth follow-up —
        # reproduced: Jason 65, Justin 55, requested retirement 55,
        # deceased="justin" defaulted to death_age=75, read as "Justin
        # dies at 75," but actually indexed to Jason's age 85 — twenty
        # years from today, not the intended ten. $1M taxable-only, $10K/
        # yr spending, 0% growth/inflation selected a $790,000 baseline
        # instead of the correct $890,000). Default in the SAME person's
        # own age terms the rest of this function already expects:
        # effective_start_age converted to Justin's own age
        # (timeline.justin_age_at) when Justin is the deceased spouse.
        deceased_effective_start_age = (timeline.effective_start_age if deceased == "jason"
                                         else timeline.justin_age_at(timeline.effective_start_age))
        death_age = deceased_effective_start_age + 10

    # run_retirement_projection now takes jason_ss_claim_age/
    # justin_ss_claim_age as EXPLICIT params (CALCULATION_CONTRACT.md
    # section 44, milestone 6/ninth follow-up finding 1) -- passed
    # directly below, no inputs-dict injection needed (and no risk of
    # an unrelated caller's inputs dict silently switching this call
    # into continuous-claim-age mode).
    _proj = run_retirement_projection(inputs, accounts, ret_ages=[ret_age], life_events=life_events,
                                       surplus_allocations=surplus_allocations,
                                       jason_ss_claim_age=jason_ss_claim_age, justin_ss_claim_age=justin_ss_claim_age)
    # Independent review, 2026-09-08, ninth follow-up, finding 3 (P1):
    # this used to hardcode "early" regardless of ss_timing, on the
    # theory that "portfolio/pension figures don't vary by SS choice" --
    # wrong: death_row["portfolio_balance"] comes from the WITHDRAWAL-
    # PHASE walk, where SS directly affects each year's guaranteed
    # income and therefore how much gets drawn from the portfolio.
    # Hardcoding "early" silently used the wrong scenario's own
    # portfolio trajectory for a household that had selected "delayed"
    # (reproduced: $1,126,000 at death reported instead of the correct
    # $1,030,000). Fixed to fall back to the real ss_timing, matching
    # every other consumer's own convention.
    _ss_label = "custom" if jason_ss_claim_age is not None else ss_timing
    _scenario = next((s for s in _proj["scenarios"] if s["label"] == f"age_{ret_age}_{_ss_label}"), None)
    if not _scenario:
        return {"has_data": False}

    # death_age is the DECEASED spouse's age — convert to jason_age terms
    # to index into yearly_detail, which is always keyed by jason's age.
    death_jason_age = death_age if deceased == "jason" else death_age + age_gap

    yearly = _scenario["yearly_detail"]
    death_row = next((y for y in yearly if y["jason_age"] >= death_jason_age), None)
    if not death_row:
        return {"has_data": False}
    death_jason_age = death_row["jason_age"]  # snap to an actual modeled year

    # Every other simulation in this file (run_monte_carlo/run_stress_tests/
    # run_swr_analysis/run_tax_efficiency_simulation) reads the household's
    # actual retirement_end_age instead of hardcoding 99 — this function
    # didn't, so a survivor plan was modeled and reported against a
    # mortality age that could be years off from what the rest of the app
    # (and the household's own Settings) uses.
    end_age = max(death_jason_age + 1, min(110, int(inputs.get("retirement_end_age") or 99)))

    if deceased == "jason":
        payout = (inputs.get("jason_life_basic", 0) + inputs.get("jason_life_supplemental", 0)
                  + inputs.get("jason_life_term", 0))
    else:
        payout = (inputs.get("justin_life_ul", 0) + inputs.get("justin_life_whole", 0)
                  + inputs.get("person2_life_employer", 0) + inputs.get("justin_life_term", 0)
                  + inputs.get("justin_life_kids", 0))

    portfolio_at_death   = death_row["portfolio_balance"]
    starting_balance     = portfolio_at_death + payout
    # Bucket split at death (audit finding, 2026-09-14, P1): this used to
    # collapse the whole portfolio into one untaxed "taxable" bucket,
    # which is what made no_tax_model()/rmd_amount=0.0 below look
    # consistent -- there was no pretax bucket to compute an RMD against
    # in the first place. death_row already carries the real pretax/roth/
    # taxable/hsa split (run_retirement_projection's own yearly_detail
    # fields) -- read it directly instead of discarding it. The insurance
    # payout lands in taxable, same as every other one-time cash injection
    # in this codebase (life events, asset sales).
    starting_pretax  = death_row["pretax_balance"]
    starting_roth    = death_row["roth_balance"]
    starting_taxable = death_row["taxable_balance"] + payout
    starting_hsa     = death_row["hsa_balance"]
    survivor_rmd_start_age = rmd_start_age(inputs["justin_age"] if deceased == "jason" else inputs["jason_age"])
    # Post-death life events/asset sales (audit finding, 2026-09-14, P1):
    # this loop never applied either -- a future event dated after death
    # simply vanished for a household modeling this scenario, contradicting
    # the contract's "a future event must be applied exactly once, ...
    # regardless of which consumer is asking" rule (section 2.6). Built
    # the identical way every other post-death consumer in this file
    # builds its own post_events (compare _run_survivor_scenario_two_age
    # just above).
    _, post_events = _split_life_events(life_events or [], timeline.retirement_year)
    post_events = post_events + _post_retirement_asset_sale_events(inputs, jason_age, timeline.effective_start_age)
    # Independent review, 2026-09-08, ninth follow-up, finding 3 (P1),
    # part 2: survivor_ss_annual used to be a single flat figure (the
    # higher of the two spouses' RESOLVED benefits) applied from the
    # very first survivor year regardless of whether either spouse had
    # actually REACHED their own claim age yet. Reproduced: Jason
    # claiming at 70, Justin dies at 62 -- the survivor schedule paid
    # Jason's full $37,200 (his age-70 benefit) starting at age 63, 7
    # years before he'd have actually claimed it. Fixed to match the
    # two-age Survivor's own already-reviewed per-year gate (its own
    # finding 3, sections 39-43): each spouse's own resolved annual/age
    # feed a PER-YEAR check in the loop below (age >= that spouse's own
    # claim age), taking the higher of whichever is actually active
    # that year, continuing each one's own COLA from ITS OWN claim year
    # -- not the death year.
    _jason_ss_annual, _jason_ss_age, _justin_ss_annual, _justin_ss_age = resolve_ss_benefits(
        inputs, ss_timing, jason_ss_claim_age, justin_ss_claim_age)
    pension_annual       = death_row["pension"]  # 100% J&S assumption already baked into this figure
    # Total years from TODAY to the death year, not just from retirement
    # to death — the old years_since_ret omitted the years between today
    # and retirement entirely, understating income_need_at_death by
    # exactly the same "missing pre-retirement inflation" bug already
    # fixed elsewhere in this file for run_tax_efficiency_simulation
    # (external audit 2026-09-07).
    years_since_today    = death_row["year"] - CURRENT_YEAR
    income_today         = inputs["retirement_income_today_dollars"]
    income_need_at_death = income_today * ((1 + inflation) ** years_since_today) * survivor_need_factor

    schedule = []
    # Signed, UNFLOORED net need per year (need - guaranteed, before the
    # max(0, ...) that produces the displayed `draw`) — a negative value
    # is a real savings surplus that year. Collected alongside `schedule`
    # so additional_insurance_needed below can compute minimum funding
    # from the exact same ordered cash flows, without the flooring that
    # silently discarded wage surpluses (backlog P1, CALCULATION_CONTRACT.md
    # section 18).
    net_needs = []
    pretax_bal  = max(0.0, starting_pretax)
    roth_bal    = max(0.0, starting_roth)
    taxable_bal = max(0.0, starting_taxable)
    hsa_bal     = max(0.0, starting_hsa)
    depleted_age = None
    # The baseline's death_row["portfolio_balance"] is an END-OF-YEAR
    # figure — it already reflects a full year of BOTH spouses' spending
    # for the death year itself. Starting the survivor's own (reduced)
    # spending pattern at that SAME age double-counted that year's
    # spending: once implicitly (baked into portfolio_at_death), once
    # explicitly (this loop's first iteration). The survivor's distinct
    # spending pattern only actually applies from the year AFTER death
    # (external audit 2026-09-07, reproduced: baseline age 60 ends at
    # $865,608 after spending $134,392; survivor age 60 then spent
    # another $100,000 in the same nominal year).
    first_year_ss = None
    for i, age in enumerate(range(death_jason_age + 1, end_age)):
        need       = income_need_at_death * ((1 + inflation) ** (i + 1))
        # Pension is frozen (no COLA) everywhere else in this app — only
        # Social Security gets an annual COLA. guaranteed_at_death used to
        # apply COLA to the combined pension+SS total, inflating the
        # (supposedly frozen) pension portion right along with SS
        # (external audit 2026-09-07).
        # Finding 3 fix (see above): each spouse's own resolved benefit
        # only actually applies once THEY reach their own claim age --
        # computed per year here instead of a single flat figure applied
        # from the first survivor year regardless of either spouse's own
        # timing, each continuing its own COLA from its own claim year.
        justin_age_this_year = age - age_gap
        year_jss = (_jason_ss_annual * ((1 + inflation) ** max(0, age - _jason_ss_age))
                    if age >= _jason_ss_age else 0.0)
        year_uss = (_justin_ss_annual * ((1 + inflation) ** max(0, justin_age_this_year - _justin_ss_age))
                    if justin_age_this_year >= _justin_ss_age else 0.0)
        survivor_ss_this_year = max(year_jss, year_uss)
        if first_year_ss is None:
            first_year_ss = survivor_ss_this_year
        guaranteed = pension_annual + survivor_ss_this_year
        # Second-earner gap income (backlog item 1, closed for Survivor
        # 2026-09-08 second follow-up): only applies if Justin is the
        # SURVIVOR (deceased != "justin") -- if Justin is the one who
        # died, this working income doesn't exist anymore at all, not
        # just tapered off at his own retirement age. `age` here is in
        # JASON-age terms (this loop is always keyed that way); convert
        # to "years since this scenario's own withdrawal start"
        # (timeline.effective_start_age) to look up the same yr index
        # every other consumer uses.
        gap_income_this_year = (
            justin_gap_income_for_year(
                age - timeline.effective_start_age, justin_gap_years,
                justin_gap_income_at_start, _salary_growth_pct)
            if deceased != "justin" else 0.0
        )
        need -= gap_income_this_year

        # Post-death life events/asset sales (audit finding, 2026-09-14,
        # P1) -- same treatment as every other post-death consumer:
        # one-time cash joins guaranteed income/gap income as an offset,
        # the monthly delta adjusts need directly.
        calendar_year = death_row["year"] + (i + 1)
        event_cash, event_monthly = _post_retirement_year_effects(post_events, calendar_year)
        need -= event_monthly

        survivor_age_this_year = age if deceased == "justin" else age - age_gap
        rmd = _rmd(pretax_bal, survivor_age_this_year, survivor_rmd_start_age)
        # RMD/pretax taxation (audit finding, 2026-09-14, P1): matches
        # _run_survivor_scenario_two_age's own fix just above -- same
        # MFJ-bracket-table simplification (this function's docstring's
        # own documented limitation), not zero taxation.
        pretax_tax_rate = _pretax_marginal_tax_rate(pension_annual, survivor_ss_this_year, 0.0, rmd, state_tax_rate)

        draw       = max(0, need - guaranteed - event_cash)
        net_needs.append(need - guaranteed - event_cash)  # unfloored -- see net_needs' own comment above
        total_bal = pretax_bal + roth_bal + taxable_bal + hsa_bal
        # Catch the edge case where the portfolio is already at (or below)
        # zero going into this year and there's still a real gap to cover —
        # without this check, a starting_balance of 0 never triggers the
        # bal_after<=0-and-total_bal>0 transition below, so an already-
        # depleted plan would be silently reported as "survives".
        if depleted_age is None and total_bal <= 0 and draw > 0:
            depleted_age = age
        # Migrated onto the shared withdrawal engine (backend/annual_engine.py,
        # calculation-engine consolidation Phase 4). A year where
        # guaranteed income (pension+SS) exceeds survivor need sweeps the
        # surplus into the portfolio as savings, same as every other
        # migrated consumer, instead of silently discarding it. Verified
        # via golden diff against the pre-migration implementation across
        # 8 synthetic scenarios (tools/capture_survivor_golden.py) — none
        # of them happen to exercise a surplus year, so none of the golden
        # numbers moved; a real household whose guaranteed income outgrows
        # a reduced survivor need late in retirement will now see a
        # higher ending balance than before.
        result = simulate_withdrawal_year(
            opening=AccountState(pretax=pretax_bal, roth=roth_bal, taxable=taxable_bal, hsa=hsa_bal),
            spending_need=need,
            guaranteed_income=guaranteed,
            life_event_cash=event_cash,
            rmd_amount=rmd,
            tax_model=marginal_bracket_tax_model(pretax_rate=pretax_tax_rate, taxable_rate=0.0),
            growth_rate=post_ret,
            order=DEFAULT_ORDER,
        )
        pretax_bal, roth_bal, taxable_bal, hsa_bal = (
            result.closing.pretax, result.closing.roth, result.closing.taxable, result.closing.hsa)
        bal_after = result.closing.total()
        # Second-earner gap income visibility (backlog P1,
        # CALCULATION_CONTRACT.md section 16): this loop already has a
        # per-year schedule, so it gets a real per-year field, same name
        # as run_retirement_projection's own yearly_detail — 0 whenever
        # deceased == "justin" (see gap_income_this_year's own gating
        # above), not just omitted.
        schedule.append({"age": age, "starting_balance": round(total_bal), "draw": round(draw),
                          "required_minimum_distribution": round(rmd),
                          "ending_balance": round(bal_after), "justin_gap_income": round(gap_income_this_year)})
        if bal_after <= 0 and depleted_age is None and total_bal > 0:
            depleted_age = age

    survives = depleted_age is None

    additional_insurance_needed = 0
    if not survives:
        # Capitalize the SAME dated cash flows the survivor simulation
        # loop above actually used (backlog P1, CALCULATION_CONTRACT.md
        # section 17) — each year's real `draw` from `schedule`, which
        # already reflects justin_gap_income (its exact end date and
        # salary_growth_pct escalation), the survivor_need_factor
        # scaling, and every other year-to-year variation in need — NOT
        # a flat constant-real-annuity approximation. That approximation
        # (previously `_pv_annuity(net_need, real_rate, ...)`, net_need
        # a single day-one figure with no gap income subtracted at all)
        # silently ignored gap income entirely: a household with real
        # future wages between death and the working spouse's own
        # retirement reported the IDENTICAL insurance need as a
        # household with no such income, understating the fix by
        # exactly the capitalized value of those missing wages
        # (independent review, 2026-09-08 — reproduced: $100K spend/
        # 75% survivor factor/$100K Justin salary through 65/$135K
        # taxable/0% everything gave $574,663 either way; the correct,
        # dated-cash-flow answer is $315,000).
        #
        # Two further findings from the same review, both fixed here
        # (CALCULATION_CONTRACT.md section 18):
        #
        # 1. The engine spends BEFORE applying that year's growth
        #    (simulate_withdrawal_year's own convention, matched above) —
        #    the first survivor year's need must be funded immediately,
        #    not discounted by one extra year as a naive
        #    sum(draw[i]/(1+post_ret)**(i+1)) does. Reproduced: a single
        #    survivor year, $75,000 need, 10% return -- the discounted
        #    formula asked for only $68,182, which still leaves
        #    survives=False when actually injected as the payout.
        # 2. Using the FLOORED `draw` (not the signed, unfloored net
        #    need) discarded real wage surpluses the simulator itself
        #    preserves as savings -- overstating the funding required for
        #    later years. Reproduced: Justin's wages exceed spending in
        #    the first survivor year by $55,000; the correct answer
        #    ($65,000) is $55,000 less than what flooring produced
        #    ($120,000).
        #
        # _minimum_survivor_funding solves both by replaying the exact
        # ordered, signed cash flows via backward substitution (see its
        # own docstring) rather than a flat sum in either direction —
        # this also correctly refuses to let a LATER surplus retroactively
        # fund an EARLIER shortfall, which a full-horizon signed sum alone
        # would get wrong.
        cap_need = _minimum_survivor_funding(net_needs, post_ret)
        additional_insurance_needed = max(0, round(cap_need - starting_balance))


    if first_year_ss is None:
        # No post-death years at all (end_age == death_jason_age + 1) --
        # report what the first (only) year would have been, same
        # formulas as inside the loop, so this field is never left None.
        _next_age = death_jason_age + 1
        _next_justin_age = _next_age - age_gap
        first_year_ss = max(
            _jason_ss_annual * ((1 + inflation) ** max(0, _next_age - _jason_ss_age)) if _next_age >= _jason_ss_age else 0.0,
            _justin_ss_annual * ((1 + inflation) ** max(0, _next_justin_age - _justin_ss_age)) if _next_justin_age >= _justin_ss_age else 0.0,
        )
    if survives:
        recommendation = (
            f"If {deceased} dies at {death_age}, the ${payout:,.0f} life insurance payout plus the portfolio "
            f"(${portfolio_at_death:,.0f} at that point) covers the survivor's needs through age {end_age}, assuming "
            f"living costs drop to {survivor_need_factor*100:.0f}% of the couple's target and Social Security "
            f"switches to the higher of the two benefits. This doesn't account for the tax-bracket jump from "
            f"filing jointly to filing single, which would add real drag on top of this."
        )
    else:
        recommendation = (
            f"If {deceased} dies at {death_age}, the plan runs out around age {depleted_age} for the survivor — "
            f"about ${additional_insurance_needed:,.0f} more life insurance on {deceased} would close that gap "
            f"(today's dollars, before accounting for the MFJ-to-single tax-bracket jump, which would push the "
            f"real number higher)."
        )

    return {
        "has_data": True,
        "deceased": deceased,
        "death_age": death_jason_age if deceased == "jason" else death_age,
        "survivor_end_age": end_age,
        "portfolio_at_death": round(portfolio_at_death),
        "life_insurance_payout": round(payout),
        "starting_balance_after_payout": round(starting_balance),
        "survivor_ss_annual": round(first_year_ss),
        "pension_annual": round(pension_annual),
        "income_need_at_death": round(income_need_at_death),
        "survivor_need_factor": survivor_need_factor,
        "survives": survives,
        "depleted_age": depleted_age,
        "additional_insurance_needed": additional_insurance_needed,
        "recommendation": recommendation,
        "schedule": schedule[::2],
        # Second-earner gap income visibility (backlog P1/P2,
        # CALCULATION_CONTRACT.md section 16) — the factor is the same
        # everywhere it's used; surfaced once here for the UI/docs,
        # matching every other consumer's own new field of this name.
        "second_earner_net_of_tax_factor": SECOND_EARNER_NET_OF_TAX_FACTOR,
        # Explicit remaining-gap-income duration (backlog P2,
        # CALCULATION_CONTRACT.md section 18): counted from the FULL
        # per-year `schedule` list above (not the [::2] sampling applied
        # just above for `schedule` itself) — a frontend deriving "years
        # remaining" by filtering the SAMPLED schedule for
        # justin_gap_income > 0 undercounts by roughly half whenever the
        # gap spans more than one displayed row (independent review,
        # 2026-09-08 — reproduced: wages continuing at ages 61-64 sampled
        # down to just 61 and 63, reporting "2 more years" instead of 4).
        "justin_gap_income_years_remaining": sum(1 for row in schedule if row["justin_gap_income"] > 0),
    }
