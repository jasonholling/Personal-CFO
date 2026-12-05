"""
Smaller retirement calculators that don't need their own full projection
run: RMD planning, pension-vs-lump-sum, and backdoor Roth eligibility.

RMD planning reuses projection_engine's RMD table/formula and 401k-bucket
math rather than duplicating it — see the earlier calc-consistency work
this session (that duplication is exactly what caused bugs before).
"""
from typing import Dict, List, Optional

from projection_engine import _fv, _pv_annuity, _rmd, rmd_start_age, run_retirement_projection, is_kid_owner, pension_for_age

# 2026 MFJ ordinary brackets (IRS Rev. Proc. 2025-32) — keep in sync with
# frontend/src/pages/TaxPlanning.jsx's ORDINARY_2026. Two copies (one Python,
# one JS) because the backend needs this for the RMD bracket-jump check and
# the frontend needs it for the interactive capital-gains/bracket tool —
# genuinely different call sites, not the same duplication problem as the
# calc-engine bugs from earlier.
# NOTE: the previous figures here (23850/96950/206700/...) were actually the
# 2025 brackets mislabeled 2026 — caught by external audit 2026-09-05.
ORDINARY_BRACKETS_MFJ_2026 = [
    (0.10, 24800), (0.12, 100800), (0.22, 211400), (0.24, 403550),
    (0.32, 512450), (0.35, 768700), (0.37, float("inf")),
]

# Standard deduction, MFJ, 2026 — also the canonical copy backing
# simulation_engine.py's Roth-conversion bracket-fill math, so it can't
# drift out of sync the way it did before (that version hardcoded a stale
# 2024 figure). Was $30,000 (a 2025 figure); actual 2026 is $32,200.
STD_DEDUCTION_MFJ_2026 = 32200

# Roth IRA MAGI phase-out range, married filing jointly, per IRS Notice
# 2025-... 2026 COLA figures. Update annually — verify against the
# current-year IRS figures before relying on this for a real contribution
# decision. (Previous range here, $236,000-$246,000, was 2025's.)
ROTH_MAGI_PHASEOUT_MFJ = (242000, 252000)
ROTH_IRA_CONTRIBUTION_LIMIT_2026 = 7500

# Per-person annual QCD limit, inflation-adjusted from the IRC's $100,000
# base (2024: $105,000) — verify against the current-year IRS figure
# before relying on this for a real donation decision.
QCD_ANNUAL_LIMIT_2026 = 108000
QCD_MIN_AGE = 70.5


def marginal_rate(taxable_income: float) -> float:
    for rate, cap in ORDINARY_BRACKETS_MFJ_2026:
        if taxable_income <= cap:
            return rate
    return ORDINARY_BRACKETS_MFJ_2026[-1][0]


# IRMAA (Medicare Part B/D income-related monthly adjustment amount),
# married filing jointly, 2026. Source: CMS's 2026 Medicare Parts A & B
# premium announcement (thefinancebuff.com / ustax.tools cross-checked,
# 2026-09-15). IRMAA is a genuine CLIFF, not a phase-in -- $1 of MAGI over
# a threshold moves the household into the entire next tier, and the
# surcharge is billed PER Medicare-enrolled person, not per household (a
# couple both on Medicare each pay their own copy of it). Update this
# table annually -- verify against the current CMS release before relying
# on it for a real Medicare enrollment or Roth-conversion decision.
#
# Real-world lookback caveat (surfaced in irmaa_tier's return, not hidden):
# a given year's IRMAA is actually billed off MAGI from TWO YEARS earlier
# (2026 premiums use 2024 MAGI), so "this year's MAGI -> this year's
# IRMAA tier" is a planning simplification, not the literal billing rule
# -- the same simplification every consumer retirement tool (Boldin
# included) makes, since nobody is modeling a return two years hence.
#
# (magi_floor, part_b_monthly_total_per_person, part_b_surcharge_monthly_per_person, part_d_surcharge_monthly_per_person)
IRMAA_BRACKETS_MFJ_2026 = [
    (0,       202.90, 0.00,   0.00),
    (218000,  284.10, 81.20,  14.50),
    (274000,  405.80, 202.90, 37.50),
    (342000,  527.50, 324.60, 60.40),
    (410000,  649.20, 446.30, 83.30),
    (750000,  689.90, 487.00, 91.00),
]


def irmaa_tier(magi: float, people_on_medicare: int = 2) -> Dict:
    """Which 2026 IRMAA tier a given MAGI falls into, and the resulting
    annual Part B + Part D surcharge.

    people_on_medicare defaults to 2 (both spouses billed separately at
    the same household-MAGI tier) -- pass 1 if only one spouse is
    Medicare-enrolled, or 0 to suppress the dollar surcharge (e.g. neither
    spouse has reached 65 yet) while still reporting which tier the MAGI
    falls in.
    """
    floor, part_b_total, part_b_surcharge, part_d_surcharge = IRMAA_BRACKETS_MFJ_2026[0]
    tier_index = 0
    for i, (f, b_total, b_sur, d_sur) in enumerate(IRMAA_BRACKETS_MFJ_2026):
        if magi >= f:
            floor, part_b_total, part_b_surcharge, part_d_surcharge = f, b_total, b_sur, d_sur
            tier_index = i
        else:
            break
    next_tier = IRMAA_BRACKETS_MFJ_2026[tier_index + 1] if tier_index + 1 < len(IRMAA_BRACKETS_MFJ_2026) else None
    monthly_surcharge_per_person = part_b_surcharge + part_d_surcharge
    return {
        "magi": round(magi),
        "tier_index": tier_index,
        "is_surcharged": tier_index > 0,
        "part_b_monthly_total_per_person": part_b_total,
        "part_b_surcharge_monthly_per_person": part_b_surcharge,
        "part_d_surcharge_monthly_per_person": part_d_surcharge,
        "annual_surcharge_total": round(monthly_surcharge_per_person * 12 * people_on_medicare),
        "next_tier_magi_floor": next_tier[0] if next_tier else None,
        "room_to_next_tier": round(next_tier[0] - magi) if next_tier else None,
        "lookback_note": "Uses this year's MAGI as a planning approximation; real IRMAA billing uses MAGI from 2 years earlier.",
    }


def run_rmd_planning(inputs: Dict, accounts: List[Dict], ret_age: int = 60, ss_timing: str = "early",
                      life_events: List[Dict] = None, surplus_allocations: List[Dict] = None) -> Dict:
    """Projects your pretax (401k/IRA) balance to your RMD start age, then
    simulates RMDs year by year, flagging whether the first RMD pushes you
    into a higher bracket than your other retirement income already puts
    you in — that's the signal for whether Roth-converting before then is
    worth it.

    ret_age/ss_timing/life_events/surplus_allocations: same knobs every
    other retirement-tools call site takes (see get_roth_conversion in
    main.py) — ret_age defaults to 60, matching the rest of the app's
    "headline scenario" convention. Threaded through to
    run_retirement_projection below so the balance this tool projects to
    RMD age reflects the household's ACTUAL retirement withdrawals, not a
    balance nothing is ever spent from."""
    jason_age = inputs["jason_age"]
    pre_ret  = inputs["expected_return_pre_retirement"]
    post_ret = inputs["expected_return_post_retirement"]

    # Kid-owned 401(k) excluded (audit finding, 2026-09-14, P1) -- the main
    # projection already filters is_kid_owner for every bucket; this tool's
    # own separate balance-to-RMD-age projection didn't, so a child-owned
    # 401(k) (unusual, but not disallowed by the account model) could
    # inflate pretax_start into a phantom RMD recommendation.
    total_401k = sum(a["balance"] for a in accounts if a.get("account_type") == "401k" and not is_kid_owner(a.get("owner")))
    pretax_pct = inputs.get("pretax_401k_pct", 0.75)
    pretax_start = total_401k * pretax_pct + sum(
        a["balance"] for a in accounts
        if a.get("account_type") == "ira" and not is_kid_owner(a.get("owner"))
    )

    if pretax_start <= 0:
        return {"has_pretax_balance": False}

    # SECURE Act 2.0: 73 or 75 depending on birth year — was hardcoded to
    # 73 everywhere in this file, caught by external audit 2026-09-05.
    start_age = rmd_start_age(jason_age)
    years_to_start = max(0, start_age - jason_age)

    # Was: balance_at_start = _fv(pretax_start, pre_ret, years_to_start) —
    # pure growth, no withdrawals subtracted. That meant this tool's
    # headline "balance at RMD age" (and the RMD computed from it) could
    # describe money that the household's own retirement plan has already
    # spent down to zero years before RMD age arrives — e.g. a $1M pretax
    # balance with $100k/yr spending and 0% returns is fully depleted by
    # the real projection well before age 75, yet this used to still
    # report a $40,650 first RMD off an untouched $1M. Caught by external
    # audit 2026-09-07.
    #
    # Fix: read the SAME pretax trajectory run_retirement_projection
    # produces for this household (the pattern run_roth_conversion_analysis
    # in simulation_engine.py already follows) instead of independently
    # compounding today's raw balance. Simplification that remains: once
    # the real projection actually reaches RMD age it starts subtracting
    # its own RMDs from the pretax bucket before this function's own
    # schedule loop below even starts — we take the balance from the LAST
    # pre-RMD year (start_age - 1) as the base, which is exactly what this
    # function's own RMD-schedule loop expects to work from. If retirement
    # happens at or after RMD age, there is no pre-RMD year to read, so we
    # fall back to the pretax balance at retirement itself (the household
    # hasn't had any pre-retirement withdrawal years to deplete it in that
    # case).
    proj = run_retirement_projection(inputs, accounts, ret_ages=[ret_age],
                                      life_events=life_events, surplus_allocations=surplus_allocations)
    scenario = next((s for s in proj["scenarios"] if s["label"] == f"age_{ret_age}_{ss_timing}"), None)
    if scenario is None:
        balance_at_start = _fv(pretax_start, pre_ret, years_to_start)
    elif ret_age >= start_age:
        balance_at_start = scenario["pretax_at_retirement"]
    else:
        pre_rmd_year = next((y for y in scenario["yearly_detail"] if y["jason_age"] == start_age - 1), None)
        # Projection didn't reach that far (e.g. plan runs past
        # life_expectancy before start_age - 1) — the pretax bucket at the
        # household's actual retirement is the best available estimate
        # rather than falling back to unadjusted compounding.
        balance_at_start = pre_rmd_year["pretax_balance"] if pre_rmd_year is not None else scenario["pretax_at_retirement"]

    # "Other income" once RMDs start — pension + both SS benefits at their
    # steady-state (age-65 pension, since RMDs start well past any
    # early/delayed SS claiming window).
    other_income = (
        inputs.get("pension_65", 0)
        + inputs.get("jason_social_security", 0)
        + inputs.get("justin_social_security", 0)
    )
    pre_rmd_bracket = marginal_rate(other_income)

    schedule = []
    bal = balance_at_start
    cumulative_rmd = 0.0
    for age in range(start_age, 100):
        if bal <= 0:
            break
        rmd = _rmd(bal, age, start_age)
        taxable_income_this_year = other_income + rmd
        schedule.append({
            "age": age,
            "starting_balance": round(bal),
            "rmd_amount": round(rmd),
            "marginal_rate": marginal_rate(taxable_income_this_year),
            # taxable_income_this_year is a MAGI approximation (gross
            # ordinary income, no standard-deduction subtraction) -- the
            # right base for IRMAA, which is a MAGI test, unlike the
            # marginal_rate line above which needs actual taxable income.
            "irmaa": irmaa_tier(taxable_income_this_year),
        })
        cumulative_rmd += rmd
        bal = max(0, (bal - rmd) * (1 + post_ret))

    first_rmd = schedule[0] if schedule else None
    first_rmd_amount = first_rmd["rmd_amount"] if first_rmd else 0
    first_rmd_bracket = first_rmd["marginal_rate"] if first_rmd else pre_rmd_bracket
    bracket_jump = first_rmd_bracket > pre_rmd_bracket

    pre_rmd_irmaa = irmaa_tier(other_income)
    first_rmd_irmaa = first_rmd["irmaa"] if first_rmd else pre_rmd_irmaa
    irmaa_tier_jump = first_rmd_irmaa["tier_index"] > pre_rmd_irmaa["tier_index"]

    if bracket_jump:
        recommendation = (
            f"Your first RMD at {start_age} adds about ${first_rmd_amount:,.0f}/yr of forced taxable income, "
            f"pushing your marginal rate from {pre_rmd_bracket*100:.0f}% to {first_rmd_bracket*100:.0f}%. "
            f"Consider Roth-converting some of your pretax balance in the years before {start_age}, while you're "
            f"still in the {pre_rmd_bracket*100:.0f}% bracket, to shrink future RMDs — see the Roth Conversion page."
        )
    else:
        recommendation = (
            f"Your first RMD at {start_age} adds about ${first_rmd_amount:,.0f}/yr of forced taxable income, but "
            f"doesn't push you into a higher bracket ({first_rmd_bracket*100:.0f}%) given your other income. "
            f"No urgency to Roth-convert purely to avoid RMD bracket creep."
        )

    if irmaa_tier_jump:
        recommendation += (
            f" It also pushes projected MAGI into IRMAA tier {first_rmd_irmaa['tier_index']}, adding about "
            f"${first_rmd_irmaa['annual_surcharge_total']:,.0f}/yr in Medicare Part B/D surcharges (both spouses) "
            f"that your current income doesn't trigger — another reason to review pre-RMD Roth conversions, but "
            f"watch that conversions themselves can push MAGI into a surcharge tier too."
        )

    return {
        "has_pretax_balance": True,
        "pretax_balance_today": round(pretax_start),
        "projected_balance_at_start_age": round(balance_at_start),
        "first_rmd_age": start_age,
        "first_rmd_amount": first_rmd_amount,
        "lifetime_rmd_total": round(cumulative_rmd),
        # External audit follow-up, 2026-09-09: RetirementTools.jsx's own
        # "Lifetime RMD Total (through age X)" label used to hardcode 73
        # as the base and infer X from the SAMPLED schedule's length
        # (73 + len*2-2) -- wrong twice over for anyone whose real
        # first_rmd_age is 75 (SECURE 2.0 birth-year rule, already
        # computed correctly right above and displayed two rows up on
        # the same page), and structurally unreliable regardless, since
        # lifetime_rmd_total sums the FULL year-by-year schedule while
        # that arithmetic assumed a fixed stride through the sampled
        # (every-other-year) one. Computed here directly off the real,
        # unsampled schedule so the frontend never has to infer it.
        "last_rmd_age": schedule[-1]["age"] if schedule else start_age,
        "bracket_jump": bracket_jump,
        "pre_rmd_bracket": pre_rmd_bracket,
        "first_rmd_bracket": first_rmd_bracket,
        "pre_rmd_irmaa": pre_rmd_irmaa,
        "first_rmd_irmaa": first_rmd_irmaa,
        "irmaa_tier_jump": irmaa_tier_jump,
        "recommendation": recommendation,
        "schedule": schedule[::2],  # every other year keeps the response small
    }


# 65 -- not a Medicare-specific constant here, just the same "bridge to
# guaranteed income" cutoff projection_engine.py's own bridge_income_55/
# bridge_years_55 mechanism already uses (see run_retirement_projection).
# Reused as the horizon over which a Barista FI income gap gets spread.
BARISTA_BRIDGE_END_AGE = 65


def coast_fi_status(inputs: Dict, accounts: List[Dict], target_ret_age: int = 60, ss_timing: str = "early",
                     life_events: List[Dict] = None, surplus_allocations: List[Dict] = None) -> Dict:
    """Coast FI: would your CURRENT invested balance alone, compounding
    untouched with zero further contributions, reach the portfolio value
    your real retirement plan actually needs by target_ret_age? Barista
    FI (a looser milestone): if you stopped working entirely TODAY
    instead, how big is the shortfall, and what would it take spread as
    a part-time "bridge" income between now and age 65 to close it?

    Deliberately does NOT re-run the projection with every contribution
    field zeroed out (401k/HSA/RSU/bonus/second-earner variants are
    numerous and easy to miss one of, which would silently overstate
    "coast" status -- a wrong-direction bug specifically worth avoiding
    here). Instead it reuses the SAME real projection's own
    capitalized_needed_from_assets (the dollar value already required
    at retirement, independent of how it gets funded) and discounts that
    back to today at the household's own pre-retirement growth rate --
    the textbook Coast FI formula, computed from real numbers instead of
    a generic 25x-expenses rule. For Barista FI, setting ret_age to the
    household's CURRENT age collapses the accumulation phase to zero
    years automatically (there's no time left to contribute anything),
    so it gets the same "no more contributions" property for free,
    without touching a single contribution input."""
    jason_age = inputs["jason_age"]
    pre_ret = inputs["expected_return_pre_retirement"]

    proj = run_retirement_projection(inputs, accounts, ret_ages=[target_ret_age],
                                      life_events=life_events, surplus_allocations=surplus_allocations)
    target_scenario = next((s for s in proj["scenarios"] if s["label"] == f"age_{target_ret_age}_{ss_timing}"), None)
    if target_scenario is None:
        return {"has_data": False}

    current_investable_balance = target_scenario["current_investable_assets"]
    years_to_target = max(0, target_ret_age - jason_age)
    coast_number_today = target_scenario["capitalized_needed_from_assets"] / ((1 + pre_ret) ** years_to_target) \
        if years_to_target > 0 else target_scenario["capitalized_needed_from_assets"]
    is_coast_fi = current_investable_balance >= coast_number_today
    coast_gap = max(0, round(coast_number_today - current_investable_balance))
    coast_surplus = max(0, round(current_investable_balance - coast_number_today))

    if is_coast_fi:
        coast_recommendation = (
            f"Your current invested balance (${current_investable_balance:,.0f}) already exceeds the "
            f"${round(coast_number_today):,.0f} 'coast number' needed today -- growth alone, with zero further "
            f"contributions, is projected to reach what your plan needs by age {target_ret_age}. That doesn't mean "
            f"stop contributing (more savings still shortens the timeline or raises your spending ceiling), just "
            f"that you're no longer DEPENDENT on new contributions to hit this specific target."
        )
    else:
        coast_recommendation = (
            f"You're about ${coast_gap:,.0f} short of your 'coast number' today (${round(coast_number_today):,.0f}) -- "
            f"at your current balance, you're still relying on new contributions (or investment growth beating "
            f"{pre_ret*100:.1f}%/yr) to reach what your plan needs by age {target_ret_age}."
        )

    # Barista FI: retiring literally today (ret_age = current age)
    # collapses the accumulation phase, so this scenario's own numbers
    # already reflect "no more contributions, no more years of growth
    # before the money has to start working."
    retire_now_age = int(jason_age)
    barista_gap, barista_annual_income_needed, is_full_fi_now = 0, None, False
    bridge_years = max(0, BARISTA_BRIDGE_END_AGE - retire_now_age)
    if retire_now_age != target_ret_age:
        now_proj = run_retirement_projection(inputs, accounts, ret_ages=[retire_now_age],
                                              life_events=life_events, surplus_allocations=surplus_allocations)
        now_scenario = next((s for s in now_proj["scenarios"] if s["label"] == f"age_{retire_now_age}_{ss_timing}"), None)
    else:
        now_scenario = target_scenario
    barista_percent_funded = None
    if now_scenario is not None:
        barista_percent_funded = now_scenario["percent_funded"]
        is_full_fi_now = now_scenario["percent_funded"] >= 100
        if not is_full_fi_now:
            barista_gap = max(0, -now_scenario["projected_surplus"])
            if bridge_years > 0:
                # Straight-line amortization of the shortfall across the
                # bridge years -- a simplification (no compounding/
                # sequence-risk modeling of the bridge income itself),
                # flagged explicitly rather than presented as a precise
                # simulation.
                barista_annual_income_needed = round(barista_gap / bridge_years)

    if is_full_fi_now:
        barista_recommendation = (
            f"Your current balance alone is already projected to fully fund retirement starting TODAY, with zero "
            f"further contributions -- you're not just Coast FI for age {target_ret_age}, you're fully there now."
        )
    elif barista_annual_income_needed:
        barista_recommendation = (
            f"Stopping full-time work entirely today would leave roughly a ${round(barista_gap):,.0f} funding gap. "
            f"Spread evenly, about ${barista_annual_income_needed:,.0f}/yr of part-time 'bridge' income between now "
            f"and age {BARISTA_BRIDGE_END_AGE} (a simplification -- not a full simulation of sequence risk during "
            f"the bridge) would close it. This app already has a bridge-income input (Settings) for exactly this."
        )
    else:
        barista_recommendation = (
            f"Retiring today would leave a funding gap with no bridge years left before age "
            f"{BARISTA_BRIDGE_END_AGE} to spread part-time income across -- reaching full retirement funding would "
            f"need either a lump-sum gap closed some other way, or working longer."
        )

    return {
        "has_data": True,
        "target_ret_age": target_ret_age,
        "current_investable_balance": round(current_investable_balance),
        "coast_number_today": round(coast_number_today),
        "is_coast_fi": is_coast_fi,
        "coast_gap": coast_gap,
        "coast_surplus": coast_surplus,
        # Capped the same way the rest of the app caps percent_funded
        # (0-100) -- a genuine surplus can push the raw ratio well past
        # 100%, which is real information for the recommendation text
        # above but would make a percent-funded progress bar overflow.
        "coast_percent": round(max(0, min(100, (current_investable_balance / coast_number_today * 100) if coast_number_today > 0 else 100))),
        "coast_recommendation": coast_recommendation,
        "current_age": jason_age,
        "is_full_fi_now": is_full_fi_now,
        "barista_gap": round(barista_gap),
        "barista_percent_funded": barista_percent_funded,
        "bridge_years_to_65": bridge_years,
        "barista_annual_income_needed": barista_annual_income_needed,
        "barista_recommendation": barista_recommendation,
    }


def coast_fi_curve(inputs: Dict, accounts: List[Dict], ss_timing: str = "early",
                    life_events: List[Dict] = None, surplus_allocations: List[Dict] = None,
                    horizon_years: int = 15) -> Dict:
    """"Retire-Earlier Explorer": how coast_fi_status's own coast_percent
    changes across a range of RETIREMENT ages, so the household can see
    at a glance the earliest age their CURRENT balance alone -- with no
    more contributions -- would already be enough. A positive, growth-
    framed companion to coast_fi_status rather than a new calculation:
    every point on the curve is that same function's own coast_percent,
    just swept across ages instead of evaluated at one.

    horizon_years bounds the sweep to jason_age+1 .. jason_age+
    horizon_years (default 15) -- runs coast_fi_status, and therefore
    run_retirement_projection, once per age in that range, so an
    unbounded horizon would mean an unbounded number of full projection
    runs per request."""
    jason_age = inputs["jason_age"]
    points = []
    earliest_coast_age = None
    for age in range(jason_age + 1, jason_age + horizon_years + 1):
        status = coast_fi_status(inputs, accounts, target_ret_age=age, ss_timing=ss_timing,
                                  life_events=life_events, surplus_allocations=surplus_allocations)
        if not status.get("has_data"):
            continue
        points.append({
            "target_ret_age": age,
            "coast_percent": status["coast_percent"],
            "is_coast_fi": status["is_coast_fi"],
        })
        if earliest_coast_age is None and status["is_coast_fi"]:
            earliest_coast_age = age

    return {
        "has_data": bool(points),
        "current_age": jason_age,
        "points": points,
        "earliest_coast_age": earliest_coast_age,
    }


def _implied_discount_rate(annual_pension: float, years_receiving: int, lump_sum: float,
                            years_until_start: int) -> Optional[float]:
    """The discount rate at which the pension's present value equals the
    lump-sum offer — bisection since _pv_annuity is monotonic in rate."""
    if annual_pension <= 0 or years_receiving <= 0 or lump_sum <= 0:
        return None

    def pv_at_rate(rate):
        pv_at_start = _pv_annuity(annual_pension, rate, years_receiving)
        return pv_at_start / ((1 + rate) ** years_until_start)

    lo, hi = 0.0001, 0.30
    if pv_at_rate(lo) < lump_sum:
        return None  # even a near-zero discount rate can't make the pension worth this little
    if pv_at_rate(hi) > lump_sum:
        return hi  # implied rate is above our search ceiling
    for _ in range(60):
        mid = (lo + hi) / 2
        if pv_at_rate(mid) > lump_sum:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def estimate_pension_lump_sum(inputs: Dict, buyout_age: int = 58, discount_rate: float = 0.06) -> Dict:
    """Estimates what a lump-sum buyout of the HOUSEHOLD'S OWN modeled
    pension (pension_55/60/65, interpolated via projection_engine.
    pension_for_age) might be worth -- NOT a real employer-quoted figure;
    this household hasn't received one. Reuses the exact same actuarial
    PV math pension_vs_lump_sum below already uses (_pv_annuity), just
    computing the annuity value directly instead of comparing it against
    a manually-entered offer.

    life_expectancy_age assumed = inputs["retirement_end_age"] (default
    99) -- the household's own modeled planning horizon, the same
    longevity convention used everywhere else in this app (there's no
    separate mortality table anywhere in this codebase; adding one here
    specifically would be inconsistent with how every other tool treats
    "how long do we plan for"). CALCULATION_CONTRACT.md section 83."""
    annual_pension = pension_for_age(inputs, buyout_age)
    life_expectancy_age = inputs.get("retirement_end_age") or 99
    years_receiving = max(0, life_expectancy_age - buyout_age)
    estimated_lump_sum = round(_pv_annuity(annual_pension, discount_rate, years_receiving))
    return {
        "buyout_age": buyout_age,
        "annual_pension_at_buyout_age": round(annual_pension),
        "discount_rate_pct": round(discount_rate * 100, 2),
        "life_expectancy_age_assumed": life_expectancy_age,
        "years_receiving_assumed": years_receiving,
        "estimated_lump_sum": estimated_lump_sum,
    }


def pension_vs_lump_sum(monthly_pension: float, lump_sum: float, current_age: int,
                         pension_start_age: int, life_expectancy_age: int = 90,
                         discount_rate: float = 0.06) -> Dict:
    annual_pension = monthly_pension * 12
    years_receiving = max(0, life_expectancy_age - pension_start_age)
    years_until_start = max(0, pension_start_age - current_age)

    pv_at_start = _pv_annuity(annual_pension, discount_rate, years_receiving)
    pv_today = pv_at_start / ((1 + discount_rate) ** years_until_start)

    implied_rate = _implied_discount_rate(annual_pension, years_receiving, lump_sum, years_until_start)
    favors_lump_sum = lump_sum > pv_today

    # _implied_discount_rate returns None from its "even a near-zero
    # discount rate can't make the pension worth this little" branch
    # whenever the pension's own nominal total is already below the lump
    # sum (e.g. $100/mo * 10yr = $12,000 nominal vs. a $20,000 lump sum) —
    # no positive rate satisfies PV(pension) = lump_sum because the pension
    # is structurally the worse deal, full stop. That failure used to be
    # mislabeled as "implied rate is very high — hard to beat", the exact
    # opposite conclusion: a search that can't find ANY rate making the
    # pension worth the lump sum is a signal the lump sum wins, not that
    # the pension has a great return. Caught by external audit 2026-09-07.
    if implied_rate is not None:
        rate_note = (
            f"The pension is equivalent to investing the lump sum at a guaranteed "
            f"{implied_rate*100:.1f}%/yr — take the lump sum only if you're confident you can beat that "
            f"investing it yourself, after accounting for the guarantee you'd be giving up."
        )
    elif favors_lump_sum:
        rate_note = (
            "No positive discount rate makes the pension worth as much as the lump sum — its total nominal "
            "payments over the payout period are already less than what's being offered up front, so the lump "
            "sum is the clear choice here."
        )
    else:
        rate_note = (
            "The implied break-even rate couldn't be pinned down for these inputs, but the pension is still "
            "worth more than the lump sum at your assumed discount rate."
        )

    return {
        "present_value_of_pension": round(pv_today),
        "lump_sum_offer": round(lump_sum),
        "favors": "lump_sum" if favors_lump_sum else "pension",
        "implied_discount_rate_pct": round(implied_rate * 100, 2) if implied_rate is not None else None,
        "years_receiving_assumed": years_receiving,
        "recommendation": (
            (f"At a {discount_rate*100:.0f}% discount rate and life expectancy of {life_expectancy_age}, the pension is "
             f"worth about ${pv_today:,.0f} in today's dollars — {'less' if favors_lump_sum else 'more'} than the "
             f"${lump_sum:,.0f} lump-sum offer. {rate_note}")
        ),
    }


def backdoor_roth_eligibility(magi: float, existing_traditional_ira_balance: float = 0,
                               existing_traditional_ira_basis: float = 0,
                               planned_contribution: float = ROTH_IRA_CONTRIBUTION_LIMIT_2026) -> Dict:
    low, high = ROTH_MAGI_PHASEOUT_MFJ
    if magi < low:
        direct_eligible, phaseout_pct = True, 0.0
    elif magi >= high:
        direct_eligible, phaseout_pct = False, 1.0
    else:
        direct_eligible, phaseout_pct = False, round((magi - low) / (high - low), 3)

    needs_backdoor = not direct_eligible

    # Pro-rata rule (Form 8606): the IRS treats all your traditional IRAs as
    # one pot. The nontaxable fraction of ANY conversion = total basis /
    # total year-end balance across all traditional IRAs — you can't
    # cherry-pick which dollars convert tax-free.
    total_balance = existing_traditional_ira_balance + planned_contribution
    total_basis   = existing_traditional_ira_basis + planned_contribution
    nontaxable_fraction = (total_basis / total_balance) if total_balance > 0 else 1.0
    taxable_fraction = 1 - nontaxable_fraction
    taxable_amount = round(planned_contribution * taxable_fraction)
    pro_rata_applies = existing_traditional_ira_balance > existing_traditional_ira_basis

    if not needs_backdoor:
        recommendation = f"Your MAGI (${magi:,.0f}) is under the phase-out — contribute directly to a Roth IRA, no backdoor needed."
    elif not pro_rata_applies:
        recommendation = (
            f"Your MAGI (${magi:,.0f}) is above the direct-contribution limit, but you have no other pretax "
            f"traditional IRA balance, so a backdoor Roth is clean: the full ${planned_contribution:,.0f} "
            f"converts tax-free."
        )
    else:
        recommendation = (
            f"Your MAGI (${magi:,.0f}) is above the direct-contribution limit, and because you already hold "
            f"${existing_traditional_ira_balance:,.0f} in pretax traditional IRA balance, the pro-rata rule "
            f"means only {nontaxable_fraction*100:.0f}% of any conversion is tax-free — converting "
            f"${planned_contribution:,.0f} would trigger about ${taxable_amount:,.0f} of taxable income. "
            f"Consider rolling existing pretax IRA balances into a 401k first (if your plan accepts incoming "
            f"rollovers) to clear the pro-rata problem before doing the backdoor conversion."
        )

    return {
        "magi": magi,
        "direct_roth_eligible": direct_eligible,
        "phaseout_pct": phaseout_pct,
        "needs_backdoor": needs_backdoor,
        "pro_rata_applies": pro_rata_applies,
        "nontaxable_fraction": round(nontaxable_fraction, 3),
        "taxable_amount_of_conversion": taxable_amount,
        "recommendation": recommendation,
    }


def qcd_planner(age: float, ira_balance: float, rmd_amount: float,
                 desired_qcd_amount: float, other_taxable_income: float = 0) -> Dict:
    """Qualified Charitable Distribution — giving straight from a
    traditional IRA once you're 70½+. Unlike a DAF/itemized deduction,
    QCD dollars are excluded from AGI entirely (full marginal-rate value,
    not capped by the standard deduction), and up to the annual limit they
    count toward satisfying that year's RMD dollar-for-dollar."""
    if age < QCD_MIN_AGE:
        return {
            "eligible": False,
            "min_age": QCD_MIN_AGE,
            "recommendation": f"QCDs require the IRA owner to be at least {QCD_MIN_AGE} — not eligible yet.",
        }

    qcd_amount = max(0, min(desired_qcd_amount, QCD_ANNUAL_LIMIT_2026, ira_balance))
    rmd_satisfied_by_qcd = min(qcd_amount, rmd_amount)
    remaining_taxable_rmd = max(0, rmd_amount - rmd_satisfied_by_qcd)

    rate = marginal_rate(other_taxable_income + remaining_taxable_rmd)
    tax_savings = qcd_amount * rate

    if qcd_amount <= 0:
        recommendation = "Enter a donation amount to see the QCD impact."
    else:
        rmd_note = (
            f" This satisfies {rmd_satisfied_by_qcd:,.0f} of your ${rmd_amount:,.0f} RMD, leaving "
            f"${remaining_taxable_rmd:,.0f} still taxable."
            if rmd_amount > 0 else " You don't have an RMD yet, but the QCD still counts toward future giving without touching your return."
        )
        recommendation = (
            f"Donating ${qcd_amount:,.0f} via QCD instead of writing a check (or even instead of a DAF "
            f"contribution) keeps that money off your tax return entirely — an estimated ${tax_savings:,.0f} "
            f"in tax savings at your {rate*100:.0f}% marginal rate, since it's excluded from AGI rather than "
            f"just deducted.{rmd_note}"
        )

    return {
        "eligible": True,
        "qcd_amount": round(qcd_amount),
        "annual_limit": QCD_ANNUAL_LIMIT_2026,
        "rmd_amount": round(rmd_amount),
        "rmd_satisfied_by_qcd": round(rmd_satisfied_by_qcd),
        "remaining_taxable_rmd": round(remaining_taxable_rmd),
        "marginal_rate": rate,
        "estimated_tax_savings": round(tax_savings),
        "recommendation": recommendation,
    }


def hsa_stealth_ira_strategy(oop_expense_this_year: float, years_to_delay: int,
                              growth_rate: float = 0.07) -> Dict:
    """The 'stealth IRA' HSA move: pay a medical expense out of pocket now,
    save the receipt, and reimburse yourself from the HSA any time later —
    there's no deadline — letting that money compound tax-free in the
    meantime instead of pulling it out today."""
    if oop_expense_this_year <= 0:
        return {"has_expense": False}

    future_value_if_delayed = oop_expense_this_year * ((1 + growth_rate) ** years_to_delay)
    extra_value_from_delaying = future_value_if_delayed - oop_expense_this_year

    recommendation = (
        f"Pay the ${oop_expense_this_year:,.0f} out of pocket now and keep the receipt, rather than "
        f"reimbursing yourself from the HSA today. Reimbursing in {years_to_delay} years instead leaves that "
        f"money growing tax-free — worth an estimated ${future_value_if_delayed:,.0f} by then, about "
        f"${extra_value_from_delaying:,.0f} more than pulling it out now — as long as covering it out of "
        f"pocket doesn't strain your cash flow."
    )

    return {
        "has_expense": True,
        "oop_expense": round(oop_expense_this_year),
        "years_to_delay": years_to_delay,
        "growth_rate": growth_rate,
        "future_value_if_delayed": round(future_value_if_delayed),
        "extra_value_from_delaying": round(extra_value_from_delaying),
        "recommendation": recommendation,
    }
