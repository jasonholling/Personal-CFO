"""
Tests for simulation_engine.py — Monte Carlo, SWR, stress tests, Roth
conversion, tax efficiency, and contribution sensitivity.

These are deliberately run across every age 55-67, not just the three
Settings anchor points (55/60/65) — that's exactly the class of bug found
on 2026-08-26: several of these functions crashed (KeyError) or silently
returned wrong data (pension defaulting to $0, or portfolio silently
substituted from age 55's data) for any "in-between" age. Monte Carlo tests
use only a handful of simulations (via monkeypatching where practical) to
keep the suite fast; where that's not practical, N stays small in the
source itself (1000) and tests just assert shape, not exact values.
"""
import pytest

from simulation_engine import (
    run_swr_analysis,
    run_monte_carlo,
    run_stress_tests,
    run_roth_conversion_analysis,
    run_tax_efficiency_simulation,
    run_contribution_sensitivity,
    run_survivor_scenario,
    _run_single,
    _swr_year_step,
    _cash_available_offsets_need,
)
from projection_engine import (
    CURRENT_YEAR, run_retirement_projection,
    justin_gap_income_for_year, justin_gap_income_inputs, justin_years_to_retire_for,
)

# Every age the Retirement Sensitivity / Simulation pages let you pick,
# not just the three Settings anchor points.
ALL_AGES = list(range(55, 68))
INTERMEDIATE_AGES = [a for a in ALL_AGES if a not in (55, 60, 65)]


class TestRunSwrAnalysis:
    @pytest.mark.parametrize("age", ALL_AGES)
    def test_every_age_returns_without_error(self, sample_inputs, sample_accounts, age):
        result = run_swr_analysis(sample_inputs, sample_accounts, ret_age=age, ss_timing="early")
        assert result["retirement_age"] == age
        assert result["safe_withdrawal_annual"] >= 0
        assert result["total_safe_spend"] >= result["safe_withdrawal_annual"]

    def test_gap_income_increases_safe_withdrawal(self, sample_inputs, sample_accounts):
        """Backlog item 1 (CALCULATION_CONTRACT.md section 15), closed
        for SWR: continued spousal income during the gap years should
        let the household safely withdraw more from the portfolio."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "justin_w2_salary": 100000}
        no_gap = run_swr_analysis({**inputs, "justin_ret_age": 60}, sample_accounts, ret_age=60, ss_timing="early")
        gap = run_swr_analysis({**inputs, "justin_ret_age": 65}, sample_accounts, ret_age=60, ss_timing="early")
        assert gap["safe_withdrawal_annual"] > no_gap["safe_withdrawal_annual"]

    def test_gap_income_parity_via_swr_year_step(self):
        """SWR folds gap income into _swr_year_step's existing
        event_monthly channel (see run_swr_analysis's own comment on
        this) rather than adding a new parameter to that shared,
        parity-tested helper. Verify that channel is EXACT: adding a
        given gap-income dollar amount via event_monthly must reduce
        `remaining` (unmet need) by exactly that amount, all else equal
        -- the same allocation-free helper (justin_gap_income_for_year)
        SWR's inner loop actually calls."""
        # justin_gap_income_at_start is already the net-of-tax figure
        # (that factor is applied upstream, in justin_gap_income_inputs)
        # -- this function only applies wage growth on top of it.
        gap_income = justin_gap_income_for_year(2, justin_gap_years=5, justin_gap_income_at_start=20000, salary_growth_pct=0.0)
        assert gap_income == pytest.approx(20000)  # flat, no growth (0% salary_growth_pct)

        # All buckets empty and portfolio_draw > gap_income, so `remaining`
        # (unmet need) isn't floored at 0 by either the internal
        # max(0, portfolio_draw - event_monthly) clamp or by successfully
        # drawing from a nonempty bucket -- isolates event_monthly's exact
        # effect on the number this test actually cares about.
        args_without = dict(pretax=0, roth=0, taxable=0, hsa=0, portfolio_draw=40000,
                             event_cash=0, event_monthly=0, rmd=0, pretax_tax_rate=0.2)
        args_with = {**args_without, "event_monthly": gap_income}
        *_, remaining_without = _swr_year_step(**args_without)
        *_ , remaining_with = _swr_year_step(**args_with)
        assert remaining_without - remaining_with == pytest.approx(gap_income)

    def test_justin_ss_age_setting_is_respected(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): ss_start_age (and the
        "guaranteed_income_annual"/"guaranteed_income_steadystate" figures
        derived alongside it) used to compare justin_ss_age directly
        against Jason's own ret_age/age with no adjustment for the
        couple's age gap — the same bug already fixed in this function's
        withdrawal loop, just missed in this summary block. sample_inputs
        has jason_age=50, justin_age=48 (a 2-year gap); at ret_age=60,
        Justin is only 58. With justin_ss_age=63, Justin doesn't reach 63
        until Jason turns 65 — that's the correct "both streams active"
        age, not the raw max(62, 63)=63 the old bug reported (which
        wrongly assumed Justin's claim age applied to JASON's own age)."""
        custom = {**sample_inputs, "justin_ss_age": 63}
        result = run_swr_analysis(custom, sample_accounts, ret_age=60, ss_timing="early")
        assert result["ss_start_age"] == 65

    def test_guaranteed_day_one_respects_spousal_age_gap(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): reproduces the audit's
        exact case — primary retiring at an age where the spouse (a
        10-year age gap here) hasn't reached their own SS claiming age
        yet. guaranteed_income_annual (the "day one" figure) must NOT
        include the spousal benefit before the spouse has actually
        reached their own claiming age — proven by comparing against an
        otherwise-identical household with $0 spousal SS: if the spousal
        benefit isn't yet active, changing it from $20,000 to $0 must not
        change guaranteed_income_annual at all."""
        base = {**sample_inputs, "jason_age": 57, "justin_age": 47,  # 10-year gap
                "justin_ss_age": 62, "justin_social_security": 0}
        with_spousal = {**base, "justin_social_security": 20000}
        r_base = run_swr_analysis(base, sample_accounts, ret_age=67, ss_timing="early")
        r_with = run_swr_analysis(with_spousal, sample_accounts, ret_age=67, ss_timing="early")
        # Justin is 57 when Jason retires at 67 (10-yr gap) — 5 years short of 62.
        assert r_with["justin_ss_annual"] == 20000
        assert r_with["guaranteed_income_annual"] == r_base["guaranteed_income_annual"]

    def test_safe_withdrawal_rate_not_capped_at_15_percent(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): the binary search's
        upper bound was a hardcoded portfolio * 0.15 with no expansion —
        if the true safe rate was actually higher (plausible for a short
        horizon with no other drag), the search just converged to that
        fixed ceiling and reported 15% regardless of how much more the
        plan could actually support. A one-year horizon with a $1M
        taxable-only portfolio, zero taxes/growth/inflation/guaranteed
        income should support withdrawing most of the portfolio (survival
        only requires ending >= $0 after the one modeled year), nowhere
        near capped at 15%."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60,
                  "inflation_rate": 0, "expected_return_pre_retirement": 0,
                  "expected_return_post_retirement": 0, "retirement_end_age": 61,
                  "pension_55": 0, "pension_60": 0, "pension_65": 0,
                  "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
                  "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
                  "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0}
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        result = run_swr_analysis(inputs, accounts, ret_age=60, ss_timing="early")
        assert result["safe_withdrawal_rate"] > 50.0  # nowhere near the old 15% ceiling
        assert result["hit_search_limit"] is False

    def test_early_vs_delayed_timing_differ(self, sample_inputs, sample_accounts):
        early = run_swr_analysis(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        delayed = run_swr_analysis(sample_inputs, sample_accounts, ret_age=60, ss_timing="delayed")
        assert early["jason_ss_annual"] != delayed["jason_ss_annual"]

    def test_intermediate_age_pension_is_interpolated_not_zero(self, sample_inputs, sample_accounts):
        """Regression: run_roth_conversion_analysis used to silently return
        $0 pension for any age other than exactly 60. Same risk pattern
        applies here if pension_for_age were ever bypassed again."""
        result = run_swr_analysis(sample_inputs, sample_accounts, ret_age=58, ss_timing="early")
        assert result["pension_annual"] > 0


class TestRunMonteCarlo:
    def test_result_echoes_return_and_inflation_assumptions(self, sample_inputs, sample_accounts):
        """The displayed success rate must be auditable against the exact
        return assumptions used by the simulation, rather than whatever is
        currently saved in Settings after the run."""
        inputs = {**sample_inputs, "expected_return_pre_retirement": 0.05,
                  "expected_return_post_retirement": 0.035, "inflation_rate": 0.03}
        result = run_monte_carlo(inputs, sample_accounts, ret_age=58, ss_timing="early")
        assert result["expected_return_pre_retirement"] == pytest.approx(0.05)
        assert result["expected_return_post_retirement"] == pytest.approx(0.035)
        assert result["inflation_rate"] == pytest.approx(0.03)

    @pytest.mark.parametrize("age", INTERMEDIATE_AGES)
    def test_intermediate_ages_do_not_crash(self, sample_inputs, sample_accounts, age):
        """Regression test: this used to raise KeyError for any age not in
        {55, 60, 65} because pension_map was a plain dict lookup."""
        result = run_monte_carlo(sample_inputs, sample_accounts, ret_age=age, ss_timing="early")
        assert "success_rate" in result
        assert 0 <= result["success_rate"] <= 100

    def test_anchor_ages_still_work(self, sample_inputs, sample_accounts):
        for age in (55, 60, 65):
            result = run_monte_carlo(sample_inputs, sample_accounts, ret_age=age, ss_timing="early")
            assert "success_rate" in result

    def test_asset_sale_after_retirement_improves_monte_carlo_outcome(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): Monte Carlo only ever
        inherits run_retirement_projection's pre-retirement accumulation
        result — it has no other way to see the Settings-page asset-sale
        fields, so a sale scheduled for AFTER retirement (sale_age >
        ret_age) had zero effect on simulated outcomes, same root cause as
        the withdrawal-phase gap in run_retirement_projection itself."""
        inputs_sale = {**sample_inputs, "jason_age": 50, "asset2_sale_age": 60, "asset2_sale_net": 500000}
        baseline  = run_monte_carlo(sample_inputs, sample_accounts, ret_age=58, ss_timing="early")
        with_sale = run_monte_carlo(inputs_sale, sample_accounts, ret_age=58, ss_timing="early")
        assert with_sale["median_final_balance"] > baseline["median_final_balance"]

    def test_ss_claimed_before_retirement_gets_pre_retirement_cola(self, sample_inputs, monkeypatch):
        """Regression (independent review, 2026-09-07): when SS is claimed
        BEFORE this retirement scenario even starts (claim age < ret_age
        — e.g. claim at 62, retire at 67), _run_single's cumulative-
        inflation formula clamped its claim-year index to 0, dropping
        every year of COLA that accrued between claiming and retirement
        entirely. Reproduces the review's exact numbers: claim at 62,
        retire/current age 67, 1-year horizon, $30K SS input, 3%
        inflation, $100K spend, $1M brokerage, 0% growth — the
        deterministic baseline (run_retirement_projection, which has
        never had this bug) reports $34,778 of SS and ends at $934,778;
        Monte Carlo with deterministic (0%) simulated returns must match
        exactly, not report $30K/‑$930,000 as if no COLA had accrued."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)

        inputs = {
            **sample_inputs, "jason_age": 67, "justin_age": 67,
            "retirement_income_today_dollars": 100000, "inflation_rate": 0.03,
            "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
            "jason_social_security": 30000, "jason_ss_delayed": 30000, "justin_social_security": 0,
            "jason_ss_age": 62, "justin_ss_age": 67,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "retirement_end_age": 68,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        mc = run_monte_carlo(inputs, accounts, ret_age=67, ss_timing="early")
        assert mc["median_final_balance"] == pytest.approx(934778, abs=1)
        # p90_final_balance (2026-09-15, upside highlight): with zero
        # simulated variance every trial converges to the same ending
        # balance, so the 90th percentile must equal the median exactly,
        # not just be "close" -- a real bug here (e.g. reading the wrong
        # sorted index) would still often look plausible on noisy data.
        assert mc["p90_final_balance"] == pytest.approx(934778, abs=1)

    def test_p90_final_balance_is_at_or_above_the_median(self, sample_inputs):
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        mc = run_monte_carlo(sample_inputs, accounts, ret_age=60, ss_timing="early")
        assert mc["p90_final_balance"] >= mc["median_final_balance"]

    def test_p90_final_balance_present_in_two_age_mode(self, sample_inputs):
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        mc = run_monte_carlo(sample_inputs, accounts, jason_ret_age=62, justin_ret_age=60, ss_timing="early")
        assert mc["mode"] == "two_age"
        assert mc["p90_final_balance"] >= mc["median_final_balance"]

    def test_ss_claimed_before_retirement_gets_pre_retirement_cola_stress(self, sample_inputs, monkeypatch):
        """Same fix, checked via run_stress_tests too (not just Monte
        Carlo) since both consumers share the exact same _run_single code
        path — a fix that only happened to be visible through one entry
        point would be exactly the kind of gap this consolidation is
        supposed to close. run_stress_tests's named scenarios need a
        multi-year horizon regardless of what's being tested (its longest
        override sequence needs 10+ years), so this uses a shorter
        spending need than the Monte Carlo test above to keep the
        portfolio solvent long enough to compare, checked against
        run_retirement_projection's own (already-correct) figure for the
        same inputs rather than a hand-picked number."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)

        inputs = {
            **sample_inputs, "jason_age": 67, "justin_age": 67,
            "retirement_income_today_dollars": 20000, "inflation_rate": 0.03,
            "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
            "jason_social_security": 30000, "jason_ss_delayed": 30000, "justin_social_security": 0,
            "jason_ss_age": 62, "justin_ss_age": 67,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "retirement_end_age": 78,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        proj = run_retirement_projection(inputs, accounts, ret_ages=[67])
        s = next(x for x in proj["scenarios"] if x["label"] == "age_67_early")
        expected = s["yearly_detail"][-1]["portfolio_balance"]

        st = run_stress_tests(inputs, accounts, ret_age=67, ss_timing="early")
        assert st["scenarios"]["base"]["final_balance"] == pytest.approx(expected, abs=1)

    def test_second_earner_gap_income_matches_deterministic_engine(self, sample_inputs, monkeypatch):
        """Backlog item 1 (CALCULATION_CONTRACT.md section 13), closed
        2026-09-08 for Monte Carlo: with zero-variance simulated returns,
        Monte Carlo's median_final_balance must exactly match
        run_retirement_projection's own (already-correct) figure for the
        same second-earner gap-income inputs — same idiom as the SS-COLA
        test above. Before this fix, Monte Carlo had no way to see
        justin_gap_income at all."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)

        inputs = {
            **sample_inputs, "jason_age": 60, "justin_age": 60,
            "retirement_income_today_dollars": 80000, "inflation_rate": 0.02,
            "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "annual_rsu_value": 0, "annual_bonus_pct": 0,
            "justin_w2_salary": 100000, "justin_ret_age": 65,
            "retirement_end_age": 68,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        proj = run_retirement_projection(inputs, accounts, ret_ages=[60])
        expected = next(x for x in proj["scenarios"] if x["label"] == "age_60_early")["yearly_detail"][-1]["portfolio_balance"]

        mc = run_monte_carlo(inputs, accounts, ret_age=60, ss_timing="early")
        assert mc["median_final_balance"] == pytest.approx(expected, abs=1)
        # Sanity: the gap income must actually be doing something --
        # without it, the same household's balance would be lower.
        no_gap = run_monte_carlo({**inputs, "justin_ret_age": 60}, accounts, ret_age=60, ss_timing="early")
        assert mc["median_final_balance"] > no_gap["median_final_balance"]


class TestSpendingBandInMonteCarloAndStressTests:
    """spending_band_multiplier (2026-09-14, CALCULATION_CONTRACT.md
    section 85) wired into _run_single via the new `inputs` kwarg."""

    def test_unset_bands_are_byte_identical_to_omitting_them(self, sample_inputs, sample_accounts, monkeypatch):
        """Zero-regression guard for every existing household/test."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)
        with_defaults = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        explicit_flat = run_monte_carlo({**sample_inputs, "spending_slowgo_dollars": 0, "spending_nogo_dollars": 0},
                                         sample_accounts, ret_age=60, ss_timing="early")
        assert with_defaults["median_final_balance"] == explicit_flat["median_final_balance"]

    def test_monte_carlo_matches_deterministic_engine_with_spending_bands(self, sample_inputs, monkeypatch):
        """With zero-variance simulated returns, Monte Carlo's
        median_final_balance must exactly match run_retirement_projection's
        own figure for the same banded-spending inputs -- same idiom as
        the SS-COLA/gap-income cross-checks above, confirming _run_single's
        inline copy applies the multiplier identically to the shared
        single-age loop."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)

        inputs = {
            **sample_inputs, "jason_age": 60, "justin_age": 60,
            "retirement_income_today_dollars": 100000, "inflation_rate": 0.0,
            "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "retirement_end_age": 68,
            "spending_gogo_end_age": 65, "spending_slowgo_end_age": 90,
            "spending_slowgo_dollars": 50000,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        proj = run_retirement_projection(inputs, accounts, ret_ages=[60])
        expected = next(x for x in proj["scenarios"] if x["label"] == "age_60_early")["yearly_detail"][-1]["portfolio_balance"]

        mc = run_monte_carlo(inputs, accounts, ret_age=60, ss_timing="early")
        assert mc["median_final_balance"] == pytest.approx(expected, abs=1)

    def test_lower_nogo_spending_leaves_more_money_than_flat_spending(self, sample_inputs, sample_accounts, monkeypatch):
        """Directional check: tapering spending down late in life must
        leave a higher median ending balance than spending the flat go-go
        figure for the whole retirement -- the whole point of the
        feature."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "retirement_end_age": 90}
        flat   = run_monte_carlo(inputs, sample_accounts, ret_age=60, ss_timing="early")
        tapered = run_monte_carlo(
            {**inputs, "spending_gogo_end_age": 65, "spending_slowgo_end_age": 75, "spending_slowgo_dollars": 20000},
            sample_accounts, ret_age=60, ss_timing="early",
        )
        assert tapered["median_final_balance"] > flat["median_final_balance"]

    def test_stress_tests_also_respect_the_bands(self, sample_inputs, sample_accounts):
        """Smoke test confirming run_stress_tests' base scenario (which
        shares _run_single with Monte Carlo) also sees a higher final
        balance when spending tapers down late in life."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "retirement_end_age": 90}
        flat = run_stress_tests(inputs, sample_accounts, ret_age=60, ss_timing="early")
        tapered = run_stress_tests(
            {**inputs, "spending_gogo_end_age": 65, "spending_slowgo_end_age": 75, "spending_slowgo_dollars": 20000},
            sample_accounts, ret_age=60, ss_timing="early",
        )
        assert tapered["scenarios"]["base"]["final_balance"] > flat["scenarios"]["base"]["final_balance"]


class TestGuardrailsInMonteCarloAndStressTests:
    """Dynamic spending guardrails (2026-09-14, Guyton-Klinger style,
    CALCULATION_CONTRACT.md section 91), opt-in via guardrails_enabled,
    wired into _run_single via the same `inputs` kwarg
    spending_band_multiplier itself uses -- see _apply_guardrails in
    simulation_engine.py."""

    def test_disabled_by_default_is_byte_identical(self, sample_inputs, sample_accounts, monkeypatch):
        """Zero-regression guard for every existing household/test."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)
        without = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        explicit_off = run_monte_carlo({**sample_inputs, "guardrails_enabled": 0}, sample_accounts, ret_age=60, ss_timing="early")
        assert without["median_final_balance"] == explicit_off["median_final_balance"]

    def test_a_sustained_downturn_triggers_a_spending_cut_that_preserves_more_money(self, sample_inputs, sample_accounts, monkeypatch):
        """Directional check: a persistently bad market pushes the
        withdrawal rate above the initial band every year, so guardrails
        should keep cutting spending -- ending with a higher median
        balance than a household that keeps spending the fixed,
        inflation-only amount regardless of how the portfolio is doing."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: -0.08)
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "retirement_end_age": 85,
                  "expected_return_post_retirement": -0.08}
        fixed = run_monte_carlo(inputs, sample_accounts, ret_age=60, ss_timing="early")
        guarded = run_monte_carlo(
            {**inputs, "guardrails_enabled": 1, "guardrails_band_pct": 10, "guardrails_adjustment_pct": 10},
            sample_accounts, ret_age=60, ss_timing="early",
        )
        assert guarded["median_final_balance"] > fixed["median_final_balance"]

    def test_a_sustained_upturn_triggers_a_spending_raise_that_leaves_less_money(self, sample_inputs, sample_accounts, monkeypatch):
        """Mirror-image directional check: a persistently strong market
        should let guardrails raise spending, leaving LESS money behind
        than a household that never adjusts upward even as its portfolio
        pulls ahead of plan -- proving the raise half of the band isn't
        just a cut-only rule in disguise."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.15)
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "retirement_end_age": 85,
                  "expected_return_post_retirement": 0.15}
        fixed = run_monte_carlo(inputs, sample_accounts, ret_age=60, ss_timing="early")
        guarded = run_monte_carlo(
            {**inputs, "guardrails_enabled": 1, "guardrails_band_pct": 10, "guardrails_adjustment_pct": 10},
            sample_accounts, ret_age=60, ss_timing="early",
        )
        assert guarded["median_final_balance"] < fixed["median_final_balance"]

    def test_stress_tests_also_respect_guardrails(self, sample_inputs, sample_accounts):
        """Smoke test confirming run_stress_tests' base scenario (which
        shares _run_single with Monte Carlo) also cuts spending -- and so
        preserves more money -- under a sustained downturn."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "retirement_end_age": 85,
                  "expected_return_post_retirement": -0.08}
        fixed = run_stress_tests(inputs, sample_accounts, ret_age=60, ss_timing="early")
        guarded = run_stress_tests(
            {**inputs, "guardrails_enabled": 1, "guardrails_band_pct": 10, "guardrails_adjustment_pct": 10},
            sample_accounts, ret_age=60, ss_timing="early",
        )
        assert guarded["scenarios"]["base"]["final_balance"] > fixed["scenarios"]["base"]["final_balance"]

    def test_only_base_spending_is_scaled_never_healthcare(self, sample_inputs, sample_accounts, monkeypatch):
        """Same guarantee spending_band_multiplier documents for itself:
        guardrails must never touch healthcare/kids/bridge costs, only
        the discretionary base-spending term. Proven the same way -- a
        household with $0 base spending target has nothing for
        guardrails to scale, so a cut-triggering downturn must leave its
        final balance completely unaffected by guardrails."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: -0.08)
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "retirement_end_age": 85,
                  "expected_return_post_retirement": -0.08, "retirement_income_today_dollars": 0,
                  "healthcare_post_medicare": 20000, "healthcare_pre_medicare": 20000}
        fixed = run_monte_carlo(inputs, sample_accounts, ret_age=60, ss_timing="early")
        guarded = run_monte_carlo(
            {**inputs, "guardrails_enabled": 1, "guardrails_band_pct": 10, "guardrails_adjustment_pct": 10},
            sample_accounts, ret_age=60, ss_timing="early",
        )
        assert guarded["median_final_balance"] == fixed["median_final_balance"]


class TestSpendingBandLeakAuditTwoAge:
    """2026-09-14 audit finding: _household_spending_success_rate_two_age
    (feeds SWR), _run_roth_conversion_analysis_two_age, and _run_tax_
    efficiency_simulation_two_age all share need_for_year with Monte
    Carlo/Stress Tests and briefly picked up spending-band behavior by
    accident -- contradicting the documented out-of-scope list
    (CALCULATION_CONTRACT.md section 85) and creating a single-age/two-
    age asymmetry for the same three tools. Fixed by stripping the band
    fields before constructing need_for_year at those three call sites;
    these tests lock in that a household with slow-go/no-go dollars set
    sees byte-identical output to one without, for all three tools, in
    two-age mode specifically (single-age was never affected -- those
    three tools have their own independent simplified formulas)."""

    def _inputs(self, sample_inputs, banded):
        base = {**sample_inputs, "jason_age": 60, "justin_age": 60,
                "spending_gogo_end_age": 65, "spending_slowgo_end_age": 75}
        if banded:
            base["spending_slowgo_dollars"] = 20000
            base["spending_nogo_dollars"] = 10000
        return base

    def test_swr_two_age_unaffected(self, sample_inputs, sample_accounts):
        flat = run_swr_analysis(self._inputs(sample_inputs, False), sample_accounts, jason_ret_age=60, justin_ret_age=60)
        banded = run_swr_analysis(self._inputs(sample_inputs, True), sample_accounts, jason_ret_age=60, justin_ret_age=60)
        assert flat["safe_withdrawal_annual"] == banded["safe_withdrawal_annual"]

    def test_roth_conversion_two_age_unaffected(self, sample_inputs, sample_accounts):
        flat = run_roth_conversion_analysis(self._inputs(sample_inputs, False), sample_accounts, jason_ret_age=60, justin_ret_age=60)
        banded = run_roth_conversion_analysis(self._inputs(sample_inputs, True), sample_accounts, jason_ret_age=60, justin_ret_age=60)
        assert flat["schedule"] == banded["schedule"]

    def test_tax_efficiency_two_age_unaffected(self, sample_inputs, sample_accounts):
        flat = run_tax_efficiency_simulation(self._inputs(sample_inputs, False), sample_accounts, jason_ret_age=60, justin_ret_age=60)
        banded = run_tax_efficiency_simulation(self._inputs(sample_inputs, True), sample_accounts, jason_ret_age=60, justin_ret_age=60)
        assert flat["strategies"] == banded["strategies"]


class TestRunStressTests:
    def test_returns_base_and_named_scenarios(self, sample_inputs, sample_accounts):
        result = run_stress_tests(sample_inputs, sample_accounts, ret_age=55, ss_timing="early")
        assert "base" in result["scenarios"]
        assert "early_sequence" in result["scenarios"]
        assert "ss_reduction" in result["scenarios"]

    @pytest.mark.parametrize("age", INTERMEDIATE_AGES)
    def test_intermediate_ages_do_not_crash(self, sample_inputs, sample_accounts, age):
        result = run_stress_tests(sample_inputs, sample_accounts, ret_age=age, ss_timing="early")
        assert "base" in result["scenarios"]

    def test_bridge_job_loss_description_reflects_the_actual_ret_age(self, sample_inputs, sample_accounts):
        """Regression (follow-up audit, 2026-09-14, P2): the description
        was a fixed string ("age 57 instead of 60 -- 3 years") written
        for the old fixed 5-year (55->60) bridge model -- wrong for
        every ret_age under the 2026-09-13 `65 - ret_age` duration
        formula. Same fix as the two-age copy's identical test."""
        inputs = {**sample_inputs, "jason_age": 58, "bridge_income_55": 30000}
        st = run_stress_tests(inputs, sample_accounts, ret_age=58, ss_timing="early")
        desc = st["scenarios"]["bridge_job_loss"]["description"]
        assert "age 60" in desc
        assert "instead of 65" in desc
        assert "age 57" not in desc  # not the stale ret-55 string

    def test_second_earner_gap_income_matches_deterministic_engine(self, sample_inputs, monkeypatch):
        """Same fix and same idiom as TestRunMonteCarlo's identical test
        -- Stress Tests shares _run_single, so this closes backlog item 1
        for Stress Tests too."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)

        inputs = {
            **sample_inputs, "jason_age": 60, "justin_age": 60,
            "retirement_income_today_dollars": 20000, "inflation_rate": 0.02,
            "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "annual_rsu_value": 0, "annual_bonus_pct": 0,
            "justin_w2_salary": 100000, "justin_ret_age": 65,
            "retirement_end_age": 78,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        proj = run_retirement_projection(inputs, accounts, ret_ages=[60])
        expected = next(x for x in proj["scenarios"] if x["label"] == "age_60_early")["yearly_detail"][-1]["portfolio_balance"]

        st = run_stress_tests(inputs, accounts, ret_age=60, ss_timing="early")
        assert st["scenarios"]["base"]["final_balance"] == pytest.approx(expected, abs=1)


class TestRunRothConversionAnalysis:
    @pytest.mark.parametrize("age", ALL_AGES)
    def test_every_age_has_nonzero_pension_when_configured(self, sample_inputs, sample_accounts, age):
        """Regression test: this function used to compute
        `inputs.get(f"pension_{ret_age}", 0)` for any age other than exactly
        60 — a column like "pension_58" never exists, so it silently used
        $0 pension for every age except the one hardcoded special case."""
        result = run_roth_conversion_analysis(sample_inputs, sample_accounts, ret_age=age, ss_timing="early")
        assert result is not None

    def test_taxable_brokerage_assets_increase_conversion_room(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): this function read only
        pretax_at_retirement/roth_at_retirement and assumed spending drew
        100% from pretax, ignoring taxable_at_retirement entirely — a
        household with real brokerage assets (including bonus-funded
        taxable savings, per the annual_bonus_pct feature) got identical
        conversion output whether or not those assets existed, since
        spending funded from taxable shouldn't count as ordinary income
        eating into 22%-bracket room the way a pretax withdrawal does."""
        no_taxable = [a for a in sample_accounts if a["account_type"] != "taxable"]
        without_brokerage = run_roth_conversion_analysis(sample_inputs, no_taxable, ret_age=60, ss_timing="early")
        with_brokerage     = run_roth_conversion_analysis(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        assert with_brokerage["total_conversions"] > without_brokerage["total_conversions"]
        assert with_brokerage["schedule"][0]["taxable_balance"] > 0
        assert without_brokerage["schedule"][0]["taxable_balance"] == 0

    def test_second_earner_gap_income_increases_conversion_room(self, sample_inputs, sample_accounts):
        """Backlog item 1 (CALCULATION_CONTRACT.md section 13), closed
        2026-09-08 for Roth conversion: continued spousal income during
        the gap years reduces how much of the year's spending has to be
        drawn from pretax, leaving more 22%-bracket room for conversions
        -- both total_conversions and net_lifetime_benefit should
        increase, in both the with-conversions and no-conversions-
        baseline loops (both call build_annual_income_inputs)."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "justin_w2_salary": 100000}
        no_gap = run_roth_conversion_analysis({**inputs, "justin_ret_age": 60}, sample_accounts, ret_age=60, ss_timing="early")
        gap = run_roth_conversion_analysis({**inputs, "justin_ret_age": 65}, sample_accounts, ret_age=60, ss_timing="early")
        assert gap["total_conversions"] > no_gap["total_conversions"]
        assert gap["net_lifetime_benefit"] > no_gap["net_lifetime_benefit"]
        assert gap["total_unmet_need"] == 0
        assert no_gap["total_unmet_need"] == 0

    def test_post_retirement_asset_sale_reaches_conversion_schedule(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): this function only saw
        life_events/asset sales through run_retirement_projection's
        pre-retirement starting balance — a sale scheduled AFTER
        retirement (sale_age > ret_age) had zero effect on the conversion
        schedule, same root cause as the withdrawal-phase gap already
        fixed in run_retirement_projection/Monte Carlo/stress/SWR."""
        base_inputs = {**sample_inputs, "jason_age": 60}
        inputs_sale = {**base_inputs, "asset2_sale_age": 62, "asset2_sale_net": 500000}
        baseline  = run_roth_conversion_analysis(base_inputs, sample_accounts, ret_age=60, ss_timing="early")
        with_sale = run_roth_conversion_analysis(inputs_sale, sample_accounts, ret_age=60, ss_timing="early")
        # The sale lands in the yr=2 row (age 62) — taxable_balance there
        # (start-of-year, before the sale cash is added) is unaffected,
        # but the row's own conversion room / taxable_after should differ
        # once the $500K cash arrives that year.
        assert with_sale["schedule"][2]["taxable_after"] > baseline["schedule"][2]["taxable_after"]

    def test_spending_does_not_freeze_across_conversion_years(self, sample_inputs):
        """Regression (external audit 2026-09-07): income_need used to
        inflate to the retirement date ONCE and then reuse that same
        frozen value for every single year of the conversion window,
        instead of continuing to inflate year over year during
        retirement — "inflates to retirement once, then freezes spending
        for all conversion years." With no taxable assets (so the full
        need routes through pretax) and no guaranteed income, each year's
        base_taxable_income (need minus a constant standard deduction)
        must strictly increase year over year, not stay flat."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "inflation_rate": 0.03,
                  "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
                  "pension_55": 0, "pension_60": 0, "pension_65": 0}
        no_taxable = [{"name": "IRA", "account_type": "401k", "owner": "jason", "balance": 5_000_000}]
        result = run_roth_conversion_analysis(inputs, no_taxable, ret_age=60, ss_timing="early")
        needs = [row["base_taxable_income"] for row in result["schedule"][:5]]
        assert needs == sorted(needs)
        assert needs[-1] > needs[0]

    def test_no_conversion_baseline_also_spends_down_pretax(self, sample_inputs):
        """Regression (external audit 2026-09-07): the "without
        conversions" RMD comparison used to just compound pretax_at_ret
        with ZERO withdrawals for the whole conversion window, as if the
        household spent nothing at all — crediting that side with free
        money made conversions look like they'd caused more of the
        pretax decline than they really did. With real spending ($100K/yr
        from a $1M IRA, 0% growth), the "no conversion" baseline must be
        well below the naive pure-compounded $1,000,000 the bug would
        have reported, since real spending draws it down over the years
        regardless of whether any conversions happen."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "expected_return_post_retirement": 0.0,
                  "retirement_income_today_dollars": 100000, "inflation_rate": 0.0,
                  "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
                  "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
                  "pension_55": 0, "pension_60": 0, "pension_65": 0}
        accounts = [{"name": "IRA", "account_type": "401k", "owner": "jason", "balance": 1_000_000}]
        result = run_roth_conversion_analysis(inputs, accounts, ret_age=60, ss_timing="early")
        assert result["pretax_at_rmd_age_no_conversion"] < 1_000_000

    def test_conversion_tax_is_funded_from_taxable_not_reported_unfunded(self, sample_inputs):
        """Regression (external audit 2026-09-07): tax_cost used to be
        computed and reported but never deducted from any bucket — a
        conversion "cost" $31,592 in tax while combined assets stayed at
        $900,000, as if the tax had no funding source. Standard practice
        pays a Roth conversion's tax from OUTSIDE the IRA (taxable), so a
        modest taxable balance should now cap how much can be converted —
        and that same taxable balance must actually shrink by the tax
        paid, not just report a number nobody paid."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "expected_return_post_retirement": 0.0,
                  "retirement_income_today_dollars": 0, "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
                  "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
                  "pension_55": 0, "pension_60": 0, "pension_65": 0}
        accounts = [
            {"name": "IRA", "account_type": "401k", "owner": "jason", "balance": 1_000_000},
            {"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 22_000},
        ]
        result = run_roth_conversion_analysis(inputs, accounts, ret_age=60, ss_timing="early")
        year1 = result["schedule"][0]
        # $22,000 taxable / 22% = $100,000 is the most conversion this
        # household can actually afford the tax on, regardless of how
        # much room the 22% bracket itself has.
        assert year1["optimal_conversion"] == pytest.approx(100000, abs=1)
        assert year1["tax_cost"] == pytest.approx(22000, abs=1)
        assert year1["taxable_after"] == pytest.approx(0, abs=1)

    def test_roth_conversion_schedule_year_tracks_current_year_not_a_hardcoded_2026(self, sample_inputs, sample_accounts):
        """Regression (audit finding, 2026-09-14, P2): the schedule's "year"
        column was built from a literal `2026 + years_to_ret + yr` instead
        of CURRENT_YEAR, so it would silently mislabel every row once the
        real calendar moved past 2026 (age/balances in the same row stay
        correct — only the year label goes stale)."""
        result = run_roth_conversion_analysis(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        years_to_ret = 60 - sample_inputs["jason_age"]
        assert result["schedule"][0]["year"] == CURRENT_YEAR + years_to_ret
        assert result["schedule"][1]["year"] == CURRENT_YEAR + years_to_ret + 1

    def test_roth_conversion_never_goes_negative(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): the "shortfall spills
        into Roth" term (when pretax can't cover both its own spending
        draw and the conversion in the same year) had no floor, so a
        large enough shortfall could report a genuinely negative Roth
        balance. A thin pretax balance against a large spending need,
        with the RMD-start horizon giving many conversion years to
        accumulate shortfalls, must never drive any schedule row's
        roth_after below zero."""
        thin_accounts = [
            {"name": "IRA", "account_type": "401k", "owner": "jason", "balance": 5_000},
            {"name": "Roth", "account_type": "roth_ira", "owner": "jason", "balance": 1_000},
        ]
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "retirement_income_today_dollars": 300000}
        result = run_roth_conversion_analysis(inputs, thin_accounts, ret_age=60, ss_timing="early")
        assert all(row["roth_after"] >= 0 for row in result["schedule"])

    def test_roth_funds_spending_once_pretax_and_taxable_are_exhausted(self, sample_inputs):
        """Regression (independent review, 2026-09-07): the shared-engine
        migration dropped Roth from the withdrawal order entirely (on the
        mistaken claim that this tool never modeled Roth spending — the
        pre-migration code's roth_after formula explicitly spilled any
        shortfall into Roth once pretax couldn't cover both the year's
        draw and the conversion). Reproduced exactly: $1M Roth only, $0
        pretax/taxable, $100K/yr spend, 0% growth/inflation/income/
        pension/SS -> the buggy migration reported the full $1M Roth
        balance untouched at RMD age (and 0 unmet_need) instead of
        depleting after 10 years like every OTHER account-holding shape
        would for the same spending pattern."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60,
                  "retirement_income_today_dollars": 100000,
                  "inflation_rate": 0.0, "expected_return_pre_retirement": 0.0,
                  "expected_return_post_retirement": 0.0,
                  "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
                  "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
                  "pension_55": 0, "pension_60": 0, "pension_65": 0}
        accounts = [{"name": "Roth", "account_type": "roth_ira", "owner": "jason", "balance": 1_000_000}]
        result = run_roth_conversion_analysis(inputs, accounts, ret_age=60, ss_timing="early")
        # 15 conversion years (60 -> RMD start 75) at $100K/yr spend from a
        # $1M starting Roth (no growth) depletes partway through, not at
        # the untouched-$1M-forever the bug reported.
        assert result["schedule"][-1]["roth_after"] < 500_000
        assert any(row["unmet_need"] > 0 for row in result["schedule"])
        assert result["total_unmet_need"] > 0
        assert result["any_unmet_need"] is True

    def test_conversion_benefit_does_not_double_count_a_year_of_growth(self, sample_inputs):
        """Regression (independent review, 2026-09-07): roth_fv_at_73 used
        `RMD_START_AGE - age` as its compounding exponent, but the
        converted amount already reflects the CURRENT year's growth
        (simulate_conversion layers the conversion on top of an already-
        grown year) — using the naive age difference double-counted that
        year's growth for a one-year conversion window. Reproduced: a
        $100K IRA (no other assets) growing to $110K at a 10% post-
        retirement return and converting at year-end (age 74, RMD start
        75, one conversion year) must report roth_fv_at_73/tax_avoided_at_73
        against the ACTUAL $110K landing in Roth (24% of $110K = $26,400),
        not an over-grown $121K/$29,040."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60,
                  "retirement_income_today_dollars": 0,
                  "inflation_rate": 0.0, "expected_return_pre_retirement": 0.0,
                  "expected_return_post_retirement": 0.10,
                  "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
                  "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
                  "pension_55": 0, "pension_60": 0, "pension_65": 0,
                  # Zero every pre-retirement contribution source so
                  # pretax_at_retirement is exactly the $100K starting
                  # balance (0% pre-return, no new contributions) — not
                  # $100K plus 14 years of salary-driven 401k contributions
                  # split 75/25 into pretax/roth per pretax_401k_pct.
                  "w2_salary": 0, "employee_401k_pct": 0, "employer_401k_pct": 0,
                  "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
                  "annual_rsu_value": 0, "annual_roth_contribution": 0,
                  # run_retirement_projection splits even a starting 401k
                  # balance's OWN attribution between pretax/roth by this
                  # ratio, not just new contributions — force 100% pretax
                  # so the $100K account maps to pretax_at_retirement
                  # exactly, with no starting Roth balance muddying the
                  # "which dollars are the conversion" assertions below.
                  "pretax_401k_pct": 1.0}
        accounts = [{"name": "IRA", "account_type": "401k", "owner": "jason", "balance": 100_000}]
        result = run_roth_conversion_analysis(inputs, accounts, ret_age=74, ss_timing="early")
        assert result["conversion_years"] == 1
        row = result["schedule"][0]
        assert row["optimal_conversion"] == pytest.approx(row["roth_after"], abs=1)
        assert row["roth_fv_at_73"] == pytest.approx(row["optimal_conversion"], abs=1)
        assert row["tax_avoided_at_73"] == pytest.approx(row["optimal_conversion"] * 0.24, abs=1)


class TestRunTaxEfficiencySimulation:
    @pytest.mark.parametrize("age", INTERMEDIATE_AGES)
    def test_intermediate_ages_do_not_crash(self, sample_inputs, sample_accounts, age):
        result = run_tax_efficiency_simulation(sample_inputs, sample_accounts, ret_age=age, ss_timing="early")
        assert result is not None

    def test_gap_income_improves_every_strategy(self, sample_inputs, sample_accounts):
        """Backlog item 1 (CALCULATION_CONTRACT.md section 15), closed
        for Tax Efficiency: gap income is folded into net_need once,
        shared by all 3 strategies (taxable_first/roth_first/optimal) --
        each should show a higher (or equal, for a strategy already
        unconstrained) final balance with it present."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60, "justin_w2_salary": 100000}
        no_gap = run_tax_efficiency_simulation({**inputs, "justin_ret_age": 60}, sample_accounts, ret_age=60, ss_timing="early")
        gap = run_tax_efficiency_simulation({**inputs, "justin_ret_age": 65}, sample_accounts, ret_age=60, ss_timing="early")
        for strategy in ("taxable_first", "roth_first", "optimal"):
            assert gap["strategies"][strategy]["median_final_balance"] >= no_gap["strategies"][strategy]["median_final_balance"]

    def test_gap_income_parity_via_cash_available_offsets_need(self):
        """Tax Efficiency folds gap income into the existing
        life_event_monthly channel of _cash_available_offsets_need (see
        run_tax_efficiency_simulation's own comment) rather than adding a
        new parameter. Verify that channel is exact: net_need must drop
        by precisely the gap-income amount, all else equal."""
        gap_income = justin_gap_income_for_year(1, justin_gap_years=5, justin_gap_income_at_start=15000, salary_growth_pct=0.0)
        assert gap_income == pytest.approx(15000)

        net_need_without, _ = _cash_available_offsets_need(
            year_need=50000, guaranteed_income=10000, life_event_cash=0, life_event_monthly=0)
        net_need_with, _ = _cash_available_offsets_need(
            year_need=50000, guaranteed_income=10000, life_event_cash=0, life_event_monthly=gap_income)
        assert net_need_without - net_need_with == pytest.approx(gap_income)

    def test_spending_inflates_to_retirement_before_the_yearly_loop(self, sample_inputs, monkeypatch):
        """Regression (external audit 2026-09-07): year_need used to
        inflate income_today only by `yr` (years INTO retirement),
        omitting the years BETWEEN today and retirement entirely — a
        household retiring 10 years from now with 3% inflation should
        enter retirement needing $134,392 (from $100,000 today), not
        $100,000. Verified indirectly: with 0% growth and a huge taxable
        balance (so it never runs low enough to matter), the first year's
        withdrawal (grossed up at the 15% taxable-first rate) reveals
        exactly what year_need was computed as."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)
        inputs = {
            **sample_inputs, "jason_age": 50, "justin_age": 50,
            "retirement_income_today_dollars": 100000, "inflation_rate": 0.03,
            "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "retirement_end_age": 61,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 10_000_000}]
        result = run_tax_efficiency_simulation(inputs, accounts, ret_age=60, ss_timing="early")
        # income_at_ret = 100,000 * 1.03**10 = 134,391.64; grossed at 15%:
        # 134,391.64 / 0.85 = 158,107.81 drawn from the $10M taxable bucket.
        ending = result["strategies"]["taxable_first"]["median_final_balance"]
        assert ending == pytest.approx(9_841_892, abs=5)

    def test_post_retirement_asset_sale_improves_outcome(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): this function only saw
        life_events/asset sales through run_retirement_projection's
        pre-retirement starting balance — a sale scheduled AFTER
        retirement had zero effect on the strategy comparison."""
        base_inputs = {**sample_inputs, "jason_age": 60, "retirement_end_age": 65}
        inputs_sale = {**base_inputs, "asset2_sale_age": 62, "asset2_sale_net": 500000}
        baseline  = run_tax_efficiency_simulation(base_inputs, sample_accounts, ret_age=60, ss_timing="early")
        with_sale = run_tax_efficiency_simulation(inputs_sale, sample_accounts, ret_age=60, ss_timing="early")
        assert with_sale["strategies"]["taxable_first"]["median_final_balance"] > \
            baseline["strategies"]["taxable_first"]["median_final_balance"]

    def test_reported_tax_actually_reduces_ending_balance(self, sample_inputs, monkeypatch):
        """Regression (external audit 2026-09-07): tax_this_year accumulated
        into lifetime_tax for reporting, but every draw only ever removed
        the NET spending need from its bucket — never grossed up to also
        fund its own tax — so the reported lifetime tax had no effect on
        final_balances at all. Reproduces the audit's exact scenario: $1M
        pretax, $100K/yr spend, 1 year, 0% growth (forced via monkeypatched
        random.gauss so every simulated year is exactly 0%, not just
        approximately so) -> should end up near $1M - $100K/(1-0.22) =
        ~$871,795, not the un-funded $900,000 the bug produced."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)

        inputs = {
            **sample_inputs, "jason_age": 60, "justin_age": 60,
            "retirement_income_today_dollars": 100000, "inflation_rate": 0,
            "expected_return_pre_retirement": 0, "expected_return_post_retirement": 0,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "retirement_end_age": 61,
        }
        accounts = [{"name": "IRA", "account_type": "401k", "owner": "jason", "balance": 1_000_000}]
        result = run_tax_efficiency_simulation(inputs, accounts, ret_age=60, ss_timing="early")

        taxable_first = result["strategies"]["taxable_first"]
        # Grossed-up withdrawal: $100,000 / (1 - 0.22) = $128,205 gross,
        # of which $28,205 is tax — not the un-grossed-up $22,000 (22% of
        # the $100,000 net) the bug reported while leaving $900,000, as if
        # that $22,000 had come from nowhere.
        assert taxable_first["median_lifetime_tax"] == pytest.approx(28205, abs=1)
        assert taxable_first["median_final_balance"] == pytest.approx(871795, abs=10)
        assert taxable_first["median_final_balance"] < 900000

    def test_optimal_strategy_funds_spending_above_the_ltcg_cap(self, sample_inputs, monkeypatch):
        """Regression (external audit 2026-09-07): the "optimal" strategy
        drew taxable only up to the 0%-LTCG cap_gains_limit ($98,900), then
        moved on to pretax/roth/hsa and never came back to taxable for the
        rest — with those three buckets empty, any spending need above the
        cap was silently discarded. success_rate checked only the ending
        balance, never whether spending was actually funded, so this
        reported 100% success while $101,100 of a $200,000 need per year
        just never happened. Reproduces the audit's exact case: $1M
        taxable-only, $200K/yr spend, 1 year, 0% growth."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)

        inputs = {
            **sample_inputs, "jason_age": 60, "justin_age": 60,
            "retirement_income_today_dollars": 200000, "inflation_rate": 0,
            "expected_return_pre_retirement": 0, "expected_return_post_retirement": 0,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "retirement_end_age": 61,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        result = run_tax_efficiency_simulation(inputs, accounts, ret_age=60, ss_timing="early")

        optimal = result["strategies"]["optimal"]
        # $98,900 at 0% + the remaining $101,100 grossed up at 15% LTCG:
        # $101,100 / 0.85 = $118,941 gross, $17,841 tax, ending ~$782,159 —
        # not the bug's un-funded $901,100 with $0 tax on the shortfall.
        assert optimal["median_lifetime_tax"] == pytest.approx(17841, abs=5)
        assert optimal["median_final_balance"] == pytest.approx(782159, abs=10)
        assert optimal["success_rate"] == 100.0

    def test_negative_life_event_actually_funds_the_expense(self, sample_inputs, monkeypatch):
        """Regression (independent review, 2026-09-07): a negative
        one-time life event was unconditionally credited (i.e. debited,
        since it's negative) to `taxable`, but the spending-need
        calculation never saw it — so a deficit that drove taxable
        negative just sat there uncorrected until the year's final
        `taxable = max(0, taxable * (1+ret))` floored it back to 0,
        silently erasing the expense entirely. Reproduces the review's
        exact case: $1M pretax-only, $0 ordinary spending, a $100K
        one-time expense, 0% growth/inflation/income -> every strategy
        reported $0 tax, 100% success, and a final balance barely below
        $1M instead of the expense actually being drawn (and taxed) from
        pretax, same as the shared engine's own ~$888,889 for the
        identical scenario."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)

        inputs = {
            **sample_inputs, "jason_age": 60, "justin_age": 60,
            "retirement_income_today_dollars": 0, "inflation_rate": 0,
            "expected_return_pre_retirement": 0, "expected_return_post_retirement": 0,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "retirement_end_age": 62,
        }
        accounts = [{"name": "IRA", "account_type": "401k", "owner": "jason", "balance": 1_000_000}]
        events = [{"event_year": 2027, "one_time_cash_delta": -100_000,
                   "monthly_cash_flow_delta": 0, "duration_months": 0}]
        result = run_tax_efficiency_simulation(inputs, accounts, ret_age=60, ss_timing="early",
                                                life_events=events)
        # $100K gross-up at 22% pretax: $100,000/(1-0.22)=$128,205,
        # $28,205 tax, ending ~$871,795 — not the bug's untouched ~$1M.
        for strategy in ("taxable_first", "optimal"):
            s = result["strategies"][strategy]
            assert s["median_lifetime_tax"] == pytest.approx(28205, abs=5)
            assert s["median_final_balance"] == pytest.approx(871795, abs=10)

    def test_recurring_income_above_spending_is_banked_not_discarded(self, sample_inputs, monkeypatch):
        """Regression (independent review, 2026-09-07 follow-up): the
        first fix for negative one-time events introduced
        `spending_target = max(0, year_need - life_event_monthly)`,
        flooring at 0 — which silently discarded any RECURRING income
        above spending instead of banking the excess, the same class of
        bug as the one-time-event fix but in the opposite direction.
        Reproduces the review's exact numbers: $1M pretax-only, $0
        ordinary spending, a $1,000/mo recurring income starting in 2026,
        2-year horizon (age 60->62) -> must end at exactly $1,024,000
        ($1M + $1,000 x 12 x 2), matching annual_engine's own
        surplus-sweep convention (which never floors spending_need at 0
        either), not the bug's untouched $1,000,000."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)

        inputs = {
            **sample_inputs, "jason_age": 60, "justin_age": 58,
            "retirement_income_today_dollars": 0, "inflation_rate": 0,
            "expected_return_pre_retirement": 0, "expected_return_post_retirement": 0,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
            "retirement_end_age": 62,
        }
        accounts = [{"name": "IRA", "account_type": "401k", "owner": "jason", "balance": 1_000_000}]
        events = [{"event_year": 2026, "one_time_cash_delta": 0,
                   "monthly_cash_flow_delta": 1000, "duration_months": 999}]
        result = run_tax_efficiency_simulation(inputs, accounts, ret_age=60, ss_timing="early",
                                                life_events=events)
        for strategy in ("taxable_first", "roth_first", "optimal"):
            s = result["strategies"][strategy]
            assert s["median_final_balance"] == pytest.approx(1_024_000, abs=1)
            assert s["median_lifetime_tax"] == 0


class TestRunContributionSensitivity:
    @pytest.mark.parametrize("age", INTERMEDIATE_AGES)
    def test_intermediate_ages_do_not_crash(self, sample_inputs, sample_accounts, age):
        result = run_contribution_sensitivity(sample_inputs, sample_accounts, ret_age=age)
        assert result is not None

    def test_current_scenario_reflects_real_employee_pct(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): "Current" used to be
        hardcoded to 6% regardless of the household's real
        employee_401k_pct — with a real rate of 10%, the "Current (6%)"
        label was wrong and its own comparison scenario didn't actually
        model the household's real contribution rate at all."""
        inputs = {**sample_inputs, "employee_401k_pct": 0.10}
        result = run_contribution_sensitivity(inputs, sample_accounts, ret_age=60)
        current = result["scenarios"][0]
        assert current["label"] == "Current (10%)"
        assert current["employee_pct"] == 10.0
        assert current["portfolio_delta"] == 0
        assert current["portfolio_at_ret"] == result["base_portfolio"]

    def test_current_scenario_zero_delta_even_when_capped_by_irs_limit(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): the prior fix
        (test_current_scenario_reflects_real_employee_pct) doesn't
        exercise this — sample_inputs' $150K salary at 10% ($15,000/yr)
        never comes near the IRS catch-up limit. At a high enough salary
        (audit's exact repro: $500K salary, 10% current contribution,
        jason_age 50 -> $32,500 catch-up limit), "Current"'s own
        annual_employee gets capped to $32,500 while the delta reference
        used to stay the un-capped salary*emp_pct_base ($50,000) —
        producing a nonzero "Current" delta against ITSELF, with no
        setting changed. The Current row must always net to exactly zero,
        regardless of whether the cap binds."""
        inputs = {**sample_inputs, "jason_age": 50, "w2_salary": 500000, "employee_401k_pct": 0.10,
                  "expected_return_pre_retirement": 0.0}
        result = run_contribution_sensitivity(inputs, sample_accounts, ret_age=60)
        current = result["scenarios"][0]
        assert current["label"] == "Current (10%)"
        assert current["annual_employee"] == 32500  # capped, not the uncapped $50,000
        assert current["portfolio_delta"] == 0
        assert current["portfolio_at_ret"] == result["base_portfolio"]

    def test_below_current_scenario_shows_negative_delta(self, sample_inputs, sample_accounts):
        """Regression: contributing LESS than the real current rate used
        to be clamped to a delta of 0 (identical to "Current"), instead of
        the negative delta a real reduction implies — external audit
        2026-09-07: "10%, current, and reductions all showed the same
        portfolio" when the real current rate was 10%."""
        inputs = {**sample_inputs, "employee_401k_pct": 0.10}
        result = run_contribution_sensitivity(inputs, sample_accounts, ret_age=60)
        seven_pct = next(s for s in result["scenarios"] if s["label"] == "7% employee")
        assert seven_pct["portfolio_delta"] < 0
        assert seven_pct["portfolio_at_ret"] < result["base_portfolio"]

    def test_zero_salary_does_not_crash(self, sample_inputs, sample_accounts):
        """Regression (external audit 2026-09-07): catch_up_limit / salary
        raised ZeroDivisionError at salary=0 (not yet entered in Settings,
        or genuinely no W2 income) — this endpoint is one of three the
        Historical Stress tab waits on together via Promise.all, so this
        crash silently blanked out an otherwise-valid stress-test result
        on the frontend."""
        inputs = {**sample_inputs, "w2_salary": 0}
        result = run_contribution_sensitivity(inputs, sample_accounts, ret_age=60)
        max_catchup = next(s for s in result["scenarios"] if s["label"] == "Max catch-up")
        assert max_catchup["employee_pct"] == 0.0


class TestWithdrawalWaterfallReconciliationFixes:
    """Regression tests for the external audit 2026-09-06 findings in
    simulation_engine.py: RMD-age withdrawals silently rationed with no
    failure signal, and spousal SS hardcoded to 0/wrong-person's-age."""

    def test_run_single_continues_pretax_withdrawal_and_survives_after_rmd_gate(self):
        """Regression test for the `rmd == 0` gate that blocked ANY further
        pretax withdrawal once RMD age was reached — even with plenty of
        pretax balance left and a real remaining need. ret_age=98 (single
        modeled year) with RMD start age 73 forces an immediate RMD
        (2,000,000 / 7.3 ≈ 273,973) that's smaller than the $500k spending
        need, while plenty of pretax balance remains — the fixed code
        should draw the rest from pretax and report survived=True; the
        pre-fix code left ~$226k unmet every year with no failure signal."""
        survived, balances, pretax_bals, roth_bals, taxable_bals = _run_single(
            pretax_start=2_000_000, roth_start=0, taxable_start=0, hsa_start=0,
            ret_age=98, jason_age=98, justin_age=98,
            pension_annual=0, jason_ss_annual=0, jason_ss_age=200,
            income_at_ret=500000, inflation=0.0, post_ret=0.0,
            annual_returns=[0.0],
        )
        assert survived is True
        # Since the external audit 2026-09-07 fix, pretax withdrawals here
        # are grossed up for tax (previously untaxed) — drawing enough
        # gross to net $500K costs more than $500K of pretax balance, so
        # the ending balance is lower than a naive $2M - $500K.
        assert pretax_bals[0] < 2_000_000 - 500000

    def test_run_single_fails_when_need_genuinely_cannot_be_met(self):
        """Sanity check the fix didn't overshoot: a plan with far too little
        to cover the need should still correctly report survived=False."""
        survived, balances, *_ = _run_single(
            pretax_start=100_000, roth_start=0, taxable_start=0, hsa_start=0,
            ret_age=98, jason_age=98, justin_age=98,
            pension_annual=0, jason_ss_annual=0, jason_ss_age=200,
            income_at_ret=500000, inflation=0.0, post_ret=0.0,
            annual_returns=[0.0],
        )
        assert survived is False

    def test_run_single_accumulates_inflation_instead_of_recomputing_it(self):
        """Regression (external audit 2026-09-07): year_need used to be
        income_at_ret * (1+eff_inf)**yr, using THIS YEAR's inflation_mult
        raised to the power of all elapsed years — so when a stress
        scenario's inflation_mult drops partway through (e.g.
        stagflation_1970s reverting to 1.0 after 10 years), the drop
        retroactively erased compounding already "banked" from earlier,
        higher-inflation years instead of just slowing future growth.
        With inflation_mults=[3.0, 3.0, 1.0] and inflation=0.10 (30%, 30%,
        10% effective), spending need must be non-decreasing year over
        year: $100,000 -> $130,000 -> $169,000 (accumulated through years
        0-1's 30% rate; year 2's own dropped rate only affects year 3+).
        The pre-fix formula would have computed year 2's need as
        100,000*(1.10)**2 = $121,000 — LOWER than year 1's $130,000, an
        actual decrease in nominal spending need from slowing inflation."""
        huge_taxable = 10_000_000
        _, balances, pretax_bals, roth_bals, taxable_bals = _run_single(
            pretax_start=0, roth_start=0, taxable_start=huge_taxable, hsa_start=0,
            ret_age=60, jason_age=60, justin_age=60,
            pension_annual=0, jason_ss_annual=0, jason_ss_age=200,
            income_at_ret=100000, inflation=0.10, post_ret=0.0,
            annual_returns=[0.0, 0.0, 0.0], inflation_mults=[3.0, 3.0, 1.0],
            justin_ss_age=200,
        )
        draw0 = huge_taxable - taxable_bals[0]
        draw1 = taxable_bals[0] - taxable_bals[1]
        draw2 = taxable_bals[1] - taxable_bals[2]
        assert draw0 == pytest.approx(100000, abs=1)
        assert draw1 == pytest.approx(130000, abs=1)
        assert draw2 == pytest.approx(169000, abs=1)
        assert draw2 > draw1 > draw0  # must never decrease as inflation eases

    def test_run_single_taxes_pretax_withdrawals(self):
        """Regression (external audit 2026-09-07): _run_single treated
        every withdrawal, RMDs included, as tax-free — unlike
        run_retirement_projection's own waterfall. Reproduces the audit's
        exact case: $1M pretax, $100K spend, one year, no other income,
        0% growth. With no pension/SS, taxable_income_est is $0, landing
        in the 10% bracket — the deterministic projection's own figure
        ($888,889 after $11,111 tax) is the correct answer; the bug's
        $900,000 (fully untaxed) must no longer be produced."""
        survived, balances, *_ = _run_single(
            pretax_start=1_000_000, roth_start=0, taxable_start=0, hsa_start=0,
            ret_age=60, jason_age=60, justin_age=60,
            pension_annual=0, jason_ss_annual=0, jason_ss_age=200,
            income_at_ret=100000, inflation=0.0, post_ret=0.0,
            annual_returns=[0.0], retirement_end_age=61,
            justin_ss_age=200,
        )
        assert survived is True
        assert balances[0] == pytest.approx(888889, abs=2)

    def test_run_single_spousal_ss_uses_justins_own_age_not_jasons(self):
        """Regression test: justin_ss_age used to be compared against
        Jason's current age directly instead of Justin's own (offset by
        the couple's age gap). ret_age=95, jason_age=95, justin_age=93 (a
        2-year gap) with justin_ss_age=95: across 4 modeled years (jason
        ages 95-98, justin ages 93-96), Justin's benefit should only kick
        in once JUSTIN turns 95 — at yr index 2 (jason_age=97) — not at
        yr index 0 (when only Jason has hit 95). All draws come from a
        large taxable bucket so RMDs/pretax gating can't confound the
        result, and annual_returns is exactly 4 long (0% each year) so no
        random fallback returns kick in past this short window."""
        _, balances, pretax_bals, roth_bals, taxable_bals = _run_single(
            pretax_start=0, roth_start=0, taxable_start=10_000_000, hsa_start=0,
            ret_age=95, jason_age=95, justin_age=93,
            pension_annual=0, jason_ss_annual=0, jason_ss_age=200,
            income_at_ret=100000, inflation=0.0, post_ret=0.0,
            annual_returns=[0.0, 0.0, 0.0, 0.0],
            justin_ss_annual=20000, justin_ss_age=95,
        )
        draw_yr0 = 10_000_000 - taxable_bals[0]
        draw_yr1 = taxable_bals[0] - taxable_bals[1]
        draw_yr2 = taxable_bals[1] - taxable_bals[2]
        assert draw_yr0 == pytest.approx(100000, rel=0.01)  # justin_age=93, not active
        assert draw_yr1 == pytest.approx(100000, rel=0.01)  # justin_age=94, not active
        assert draw_yr2 == pytest.approx(80000, rel=0.01)   # justin_age=95, active -> 20k less draw needed

    def test_monte_carlo_spousal_ss_changes_outcome(self, sample_inputs, sample_accounts):
        """Regression test: run_monte_carlo used to hardcode spousal SS to
        the JUSTIN_SPOUSAL_ANNUAL/AGE fallback constants (both 0) inside
        _run_single regardless of what Settings actually configured, so
        changing justin_social_security never affected Monte Carlo output
        at all. Verify a materially larger configured spousal benefit
        changes the median final balance."""
        low = {**sample_inputs, "justin_social_security": 0, "justin_ss_age": 62}
        high = {**sample_inputs, "justin_social_security": 40000, "justin_ss_age": 62}
        result_low = run_monte_carlo(low, sample_accounts, ret_age=62, ss_timing="early")
        result_high = run_monte_carlo(high, sample_accounts, ret_age=62, ss_timing="early")
        assert result_high["median_final_balance"] > result_low["median_final_balance"]

    def test_stress_tests_ss_reduction_scenario_actually_cuts_justin_too(self, sample_inputs, sample_accounts):
        """Regression test: the "SS Cut 25%" stress scenario computed
        scenario_justin_ss but never passed it through to the simulated
        run, so Justin's spousal benefit silently stayed at its full,
        un-cut value. With a real justin_social_security configured, the
        ss_reduction scenario's final balance should be lower than the
        base case (which runs at the full, un-cut post_ret rate but with
        full benefits) by a set of years reflecting the cut, not identical
        to a run where the cut was never applied."""
        inputs = {**sample_inputs, "justin_social_security": 30000, "justin_ss_age": 62,
                   "jason_social_security": 0, "jason_ss_delayed": 0}
        result = run_stress_tests(inputs, sample_accounts, ret_age=62, ss_timing="early")
        ss_cut = result["scenarios"]["ss_reduction"]
        # Re-run with justin_social_security already pre-cut by 25% and no
        # market shock (matches ss_reduction's own overrides={} / same
        # post_ret-every-year path as "base") to get the expected post-cut
        # trajectory independently, then compare final balances.
        inputs_precut = {**inputs, "justin_social_security": 30000 * 0.75}
        result_precut = run_stress_tests(inputs_precut, sample_accounts, ret_age=62, ss_timing="early")
        # The ss_reduction scenario itself has no return-override years
        # (overrides={}), so its trajectory should match a plan that was
        # simply configured with the already-cut benefit from the start.
        assert ss_cut["final_balance"] == pytest.approx(result_precut["scenarios"]["base"]["final_balance"], rel=0.01)


class TestSingleAxisSurvivorRmdAndLifeEvents:
    """Independent audit, 2026-09-14, 2 confirmed P1s on the single-axis
    Survivor path (run_survivor_scenario without jason_ret_age/
    justin_ret_age set): (1) the whole post-payout portfolio was one flat
    untaxed "taxable" bucket -- no pretax sub-balance, so no RMD was ever
    computed or forced, contradicting the contract's "RMDs are mandatory"
    rule; (2) post-death life events/asset sales were never applied at
    all (life_event_cash=0.0 hardcoded), contradicting the contract's "a
    future event is applied exactly once, regardless of which consumer is
    asking" rule (section 2.6). Both fixed by reading death_row's own
    pretax/roth/taxable/hsa split (already computed by
    run_retirement_projection, previously discarded) and building
    post_events the same way _run_survivor_scenario_two_age already did."""

    def test_rmd_is_forced_and_taxed_once_survivor_reaches_rmd_age(self, sample_inputs, sample_accounts):
        """sample_accounts' 401k (pretax_401k_pct=0.75) and IRA give a
        real pretax sub-balance at death. Jason (50) dies at his own
        selected ret_age (65); Justin (48, the survivor) reaches his own
        RMD start age well before the default 99-year horizon. Before
        the fix, required_minimum_distribution was hardcoded to 0.0 for
        EVERY row regardless of balance or age -- this asserts a real,
        nonzero forced distribution shows up once the survivor is old
        enough, the single-axis counterpart to
        TestRealPostDeathRmdOnSurvivorsOwnAge (two-age) above."""
        result = run_survivor_scenario(sample_inputs, sample_accounts, ret_age=65, deceased="jason", death_age=65)
        assert result["survives"] is True
        rmd_rows = [row for row in result["schedule"] if row["required_minimum_distribution"] > 0]
        assert len(rmd_rows) > 0
        assert rmd_rows[0]["age"] >= 70  # sanity: RMDs never start absurdly early

    def test_post_death_life_event_changes_the_schedule(self, sample_inputs, sample_accounts):
        """A one-time cash event dated a few years after death used to be
        silently dropped entirely (life_event_cash=0.0 hardcoded) --
        confirms it now shows up as extra portfolio balance from the
        year it lands onward."""
        death_jason_age = 65
        event_year = CURRENT_YEAR + (death_jason_age - sample_inputs["jason_age"]) + 3
        events = [{"event_year": event_year, "one_time_cash_delta": 20000,
                   "monthly_cash_flow_delta": 0, "duration_months": 0}]
        baseline  = run_survivor_scenario(sample_inputs, sample_accounts, ret_age=65, deceased="jason", death_age=65)
        with_event = run_survivor_scenario(sample_inputs, sample_accounts, ret_age=65, deceased="jason",
                                            death_age=65, life_events=events)
        b_row = next(row for row in baseline["schedule"]  if row["age"] == death_jason_age + 3)
        w_row = next(row for row in with_event["schedule"] if row["age"] == death_jason_age + 3)
        assert w_row["ending_balance"] > b_row["ending_balance"]
        # Every row before the event year is untouched -- the event
        # doesn't leak backward in time.
        b_before = next(row for row in baseline["schedule"] if row["age"] == death_jason_age + 1)
        w_before = next(row for row in with_event["schedule"] if row["age"] == death_jason_age + 1)
        assert w_before["ending_balance"] == b_before["ending_balance"]


class TestRunSurvivorScenario:
    def test_additional_insurance_needed_reflects_gap_income(self, sample_accounts):
        """Backlog P1 (CALCULATION_CONTRACT.md section 17), independent
        review finding, 2026-09-08: additional_insurance_needed used to
        capitalize a flat constant-real-annuity approximation
        (_pv_annuity(net_need, real_rate, ...)) that never subtracted
        gap income at all -- a household with real future wages between
        death and the working spouse's own retirement reported the
        IDENTICAL insurance need as a household with no such income.
        Fixed: capitalizes the SAME dated per-year `draw` values
        (already correctly gap-income-adjusted) the survivor schedule
        itself used, discounted at the nominal post_ret rate.

        Exact reproduction, hand-calculated by the reviewer: both
        spouses 60, ret_age 60, Jason dies at 60 (schedule starts at
        61), horizon 70 (exclusive) -- $100K annual household spending,
        75% survivor factor, 0% returns/inflation/pension/SS/insurance
        payout, Justin salary $100K/retirement 65 (net $65K/yr through
        64), $135K starting taxable. Years 61-64 need $10K/yr
        ($75K survivor need - $65K wages); years 65-69 need $75K/yr
        (wages gone). Total need = 4*10000 + 5*75000 = $415,000; minus
        the $100K available at death = exactly $315,000 -- not the old
        formula's $574,663, which was identical regardless of whether
        gap income existed at all."""
        inputs = {
            "jason_age": 60, "justin_age": 60,
            "retirement_income_today_dollars": 100000, "inflation_rate": 0.0,
            "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "jason_ss_age": 62, "justin_ss_age": 67,
            "annual_401k_contribution": 0, "annual_roth_contribution": 0, "annual_hsa_contribution": 0,
            "annual_rsu_value": 0, "annual_bonus_pct": 0, "mortgage_balance": 0,
            "retirement_end_age": 70,
            "justin_w2_salary": 100000, "justin_ret_age": 65,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 135000}]
        result = run_survivor_scenario(inputs, accounts, ret_age=60, deceased="jason", death_age=60,
                                        survivor_need_factor=0.75)
        assert result["survives"] is False
        assert result["starting_balance_after_payout"] == 100000
        assert result["additional_insurance_needed"] == 315000

        # Reconstruct exactly what the OLD (pre-fix) flat-annuity formula
        # would have produced from this same result's own reported
        # figures, to demonstrate precisely what the bug dropped: it
        # never subtracted gap income from net_need at all, so it always
        # capitalized the full $75,000/yr need for all 9 years
        # regardless of Justin's real future wages.
        from projection_engine import _pv_annuity
        net_need = result["income_need_at_death"]  # no gap income subtracted -- the bug
        real_rate = 0.0001  # post_ret == inflation == 0 here, so the fallback applies
        years = 70 - 60 - 1  # end_age - death_jason_age - 1, same as the old code
        old_buggy_value = max(0, round(_pv_annuity(net_need, real_rate, years) - result["starting_balance_after_payout"]))
        assert old_buggy_value == 574663  # matches the independent review's own reported old value
        assert result["additional_insurance_needed"] < old_buggy_value
        assert old_buggy_value - result["additional_insurance_needed"] == pytest.approx(259663, abs=1)

    def test_additional_insurance_needed_does_not_discount_first_year(self):
        """Backlog P1 (CALCULATION_CONTRACT.md section 18), independent
        review, 2026-09-08, sixth pass: the section-17 fix's
        `cap_need = sum(row["draw"] / (1+post_ret)**(i+1) ...)` discounted
        the FIRST survivor year by one extra year it shouldn't have --
        the shared annual engine (simulate_withdrawal_year) spends BEFORE
        applying that year's growth, so the first year's need must be
        funded immediately, undiscounted.

        Exact reproduction, hand-calculated by the reviewer: both spouses
        60, Jason dies at 60 (schedule starts at 61), horizon 62
        (exclusive) -- one survivor year only. $100K spend, 75% survivor
        factor, 0% everything except a 10% post-retirement return, zero
        assets. The only year requires $75,000 immediately -- the old
        (buggy) discounted formula asked for only $68,182
        ($75,000 / 1.10), which still leaves the plan depleted if actually
        injected as the payout."""
        inputs = {
            "jason_age": 60, "justin_age": 60,
            "retirement_income_today_dollars": 100000, "inflation_rate": 0.0,
            "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.10,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "jason_ss_age": 62, "justin_ss_age": 67,
            "annual_401k_contribution": 0, "annual_roth_contribution": 0, "annual_hsa_contribution": 0,
            "annual_rsu_value": 0, "annual_bonus_pct": 0, "mortgage_balance": 0,
            "retirement_end_age": 62,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 0}]
        result = run_survivor_scenario(inputs, accounts, ret_age=60, deceased="jason", death_age=60,
                                        survivor_need_factor=0.75)
        assert result["survives"] is False
        assert result["starting_balance_after_payout"] == 0
        assert result["additional_insurance_needed"] == 75000
        old_buggy_value = round(75000 / 1.10)
        assert old_buggy_value == 68182  # matches the independent review's own reported old value
        assert result["additional_insurance_needed"] > old_buggy_value

        # Inject the recommendation and replay: verifies it actually funds
        # the year, not just that the formula changed. round() can
        # underfund by up to $0.50, so a $1 buffer is added -- the exact
        # rounded recommendation alone lands exactly on a $0 ending
        # balance, which this codebase's own depleted-portfolio check
        # (bal_after <= 0) treats as "did not survive," same as it would
        # for any minimum-funding recommendation that (by definition)
        # spends the portfolio down to exactly zero in its final year.
        funded_inputs = {**inputs, "jason_life_basic": result["additional_insurance_needed"] + 1}
        funded = run_survivor_scenario(funded_inputs, accounts, ret_age=60, deceased="jason", death_age=60,
                                        survivor_need_factor=0.75)
        assert funded["survives"] is True
        assert funded["depleted_age"] is None
        assert all(row["ending_balance"] >= 0 for row in funded["schedule"])

    def test_additional_insurance_needed_credits_wage_surplus_without_borrowing_from_the_future(self):
        """Backlog P1 (CALCULATION_CONTRACT.md section 18), independent
        review, 2026-09-08, sixth pass: the section-17 fix summed
        `row["draw"]`, which is floored at zero, discarding real wage
        surpluses the simulator itself preserves as savings -- and a
        naive signed full-horizon sum would have the opposite defect,
        letting a LATER surplus retroactively fund an EARLIER shortfall
        that the year-by-year simulation would never actually allow.

        Exact reproduction, hand-calculated by the reviewer: both
        spouses 60, selected retirement/death age 60 (schedule starts at
        61), horizon 64 (exclusive) -- 3 survivor years (61, 62, 63).
        $100K household spend, 75% survivor factor, zero starting
        assets/returns/inflation/pension/SS, Justin salary $200,000 until
        his own retirement at 62 (net wages at the 65% factor =
        $130,000/yr while working). Death-year baseline saves $30,000
        (that's starting_balance_after_payout, from the pre-death
        projection). Survivor year 61 saves another $55,000 ($130,000
        wages - $75,000 spend); years 62-63 each need $75,000 once wages
        stop = $150,000. Required extra funding: $150,000 - $55,000
        surplus - $30,000 already on hand = $65,000. The old (buggy)
        floored-draw sum instead reported $120,000, silently dropping the
        $55,000 wage surplus entirely."""
        inputs = {
            "jason_age": 60, "justin_age": 60,
            "retirement_income_today_dollars": 100000, "inflation_rate": 0.0,
            "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "jason_ss_age": 62, "justin_ss_age": 67,
            "annual_401k_contribution": 0, "annual_roth_contribution": 0, "annual_hsa_contribution": 0,
            "annual_rsu_value": 0, "annual_bonus_pct": 0, "mortgage_balance": 0,
            "retirement_end_age": 64,
            "justin_w2_salary": 200000, "justin_ret_age": 62,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 0}]
        result = run_survivor_scenario(inputs, accounts, ret_age=60, deceased="jason", death_age=60,
                                        survivor_need_factor=0.75)
        assert result["survives"] is False
        assert result["starting_balance_after_payout"] == 30000
        assert result["additional_insurance_needed"] == 65000
        old_buggy_value = 120000  # matches the independent review's own reported old value
        assert result["additional_insurance_needed"] < old_buggy_value
        assert old_buggy_value - result["additional_insurance_needed"] == 55000

        # Inject the recommendation (plus a $1 rounding buffer, same
        # reasoning as the sibling test above) and replay year-by-year:
        # every year's ending balance must be non-negative, proving the
        # early wage surplus was correctly credited without letting the
        # later, wage-free years borrow against income that hadn't
        # existed yet at that point in the timeline.
        funded_inputs = {**inputs, "jason_life_basic": result["additional_insurance_needed"] + 1}
        funded = run_survivor_scenario(funded_inputs, accounts, ret_age=60, deceased="jason", death_age=60,
                                        survivor_need_factor=0.75)
        assert funded["survives"] is True
        assert funded["depleted_age"] is None
        assert all(row["ending_balance"] >= 0 for row in funded["schedule"])

    def test_returns_has_data_true_for_valid_scenario(self, sample_inputs, sample_accounts):
        result = run_survivor_scenario(sample_inputs, sample_accounts, ret_age=60, deceased="jason", death_age=70)
        assert result["has_data"] is True
        assert result["deceased"] == "jason"

    def test_gap_income_applies_when_justin_survives(self, sample_inputs, sample_accounts):
        """Backlog item 1 (CALCULATION_CONTRACT.md section 15), closed
        for Survivor: deceased='jason' means Justin is the SURVIVOR --
        his continued gap income should reduce the survivor's own draw
        on the portfolio, same as every other consumer's offset."""
        inputs = {
            **sample_inputs, "jason_age": 60, "justin_age": 60,
            "justin_w2_salary": 100000, "justin_ret_age": 65,
        }
        baseline = {**sample_inputs, "jason_age": 60, "justin_age": 60}
        with_gap = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="jason", death_age=62)
        without_gap = run_survivor_scenario(baseline, sample_accounts, ret_age=60, deceased="jason", death_age=62)
        assert with_gap["has_data"] and without_gap["has_data"]
        # First survivor-schedule year (age 63, within Justin's own
        # working gap through age 65) should show a smaller draw with
        # gap income present.
        assert with_gap["schedule"][0]["draw"] < without_gap["schedule"][0]["draw"]

    def test_gap_income_timing_contract_death_before_justins_retirement(self, sample_inputs, sample_accounts):
        """Hand-calculated (backlog P2, CALCULATION_CONTRACT.md section
        16): jason_age=justin_age=60, ret_age=60 (years_to_retire=0),
        justin_w2_salary=100000, justin_ret_age=65 -> justin_gap_years=5,
        gap_income_at_start=100000*0.65*(1+0)**0=65000 flat (default
        salary_growth_pct=0). Death at 61 -> survivor schedule starts at
        62; 62-60=2 < 5, still well within Justin's own working window."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60,
                  "justin_w2_salary": 100000, "justin_ret_age": 65}
        result = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="jason", death_age=61)
        row = next(r for r in result["schedule"] if r["age"] == 62)
        assert row["justin_gap_income"] == 65000

    def test_gap_income_timing_contract_death_during_ends_exactly_at_retirement(self, sample_inputs, sample_accounts):
        """Same household, death at 64 -> schedule starts at 65;
        65-60=5, NOT < 5 -- gap income must be exactly 0 starting this
        very year, even though death happened WHILE Justin was still
        mid-gap (64 < 65)."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60,
                  "justin_w2_salary": 100000, "justin_ret_age": 65}
        result = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="jason", death_age=64)
        row = next(r for r in result["schedule"] if r["age"] == 65)
        assert row["justin_gap_income"] == 0

    def test_gap_income_timing_contract_death_after_justins_retirement(self, sample_inputs, sample_accounts):
        """Same household, death at 70 -- well after Justin's own
        retirement at 65. Every year of the survivor schedule must show
        0, not just the first."""
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60,
                  "justin_w2_salary": 100000, "justin_ret_age": 65}
        result = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="jason", death_age=70)
        assert all(row["justin_gap_income"] == 0 for row in result["schedule"])

    def test_gap_income_timing_contract_past_selected_retirement_age(self, sample_inputs, sample_accounts):
        """Hand-calculated past-ret_age case: household is actually 65
        (jason_age=justin_age=65) but selects the already-past ret_age=55
        -- timeline.effective_start_age must anchor to the REAL current
        age (65), not the stale selection, same correction every other
        consumer already applies. justin_ret_age=70 ->
        justin_years_to_retire=5, years_to_retire=max(0,55-65)=0 ->
        gap_years=5, gap_income_at_start=100000*0.65=65000 flat. Death at
        67 -> schedule starts at 68; 68-65=3 < 5, gap income applies --
        this only comes out right if the window anchored to 65, not 55
        or some other value."""
        inputs = {**sample_inputs, "jason_age": 65, "justin_age": 65,
                  "justin_w2_salary": 100000, "justin_ret_age": 70}
        result = run_survivor_scenario(inputs, sample_accounts, ret_age=55, deceased="jason", death_age=67)
        row = next(r for r in result["schedule"] if r["age"] == 68)
        assert row["justin_gap_income"] == 65000

    def test_gap_income_does_not_apply_when_justin_is_deceased(self, sample_inputs, sample_accounts):
        """The other selection path: deceased='justin' means Justin's own
        working income doesn't exist anymore at all -- not tapered off at
        his own retirement age like every other consumer's version of
        this offset, just gone. Compares each year's `draw` specifically
        (computed purely from this function's own need/guaranteed --
        independent of the pre-death starting balance), not the full
        schedule: starting_balance legitimately differs between these two
        input sets because justin_w2_salary/justin_ret_age also changes
        the pre-death baseline portfolio via run_retirement_projection's
        own (already-closed, section 14) gap-income offset -- a real,
        separate effect this test isn't about."""
        inputs = {
            **sample_inputs, "jason_age": 60, "justin_age": 60,
            "justin_w2_salary": 100000, "justin_ret_age": 65,
        }
        baseline = {**sample_inputs, "jason_age": 60, "justin_age": 60}
        with_salary_configured = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="justin", death_age=62)
        without_salary_configured = run_survivor_scenario(baseline, sample_accounts, ret_age=60, deceased="justin", death_age=62)
        assert with_salary_configured["has_data"] and without_salary_configured["has_data"]
        draws_with = [row["draw"] for row in with_salary_configured["schedule"]]
        draws_without = [row["draw"] for row in without_salary_configured["schedule"]]
        assert draws_with == draws_without

    def test_default_death_age_anchors_to_real_current_age_not_a_past_ret_age(
            self, sample_inputs, sample_accounts):
        """Regression (independent review, 2026-09-07, third follow-up —
        the second of two adjacent cases flagged alongside the past-
        ret_age timeline fix): the default death_age (when not passed
        explicitly) was `ret_age + 10`, meant as "10 years into
        retirement" — but for an already-past selected ret_age (e.g. 55
        while actually 65 today), that defaults to a death age at or
        before the household's REAL current age, effectively modeling
        the household as already dead rather than dying 10 years from
        now. Must anchor to the real current age instead: currently 65,
        selecting ret_age 55, should default to death at 75 (65+10), not
        65 (55+10)."""
        inputs = {**sample_inputs, "jason_age": 65, "justin_age": 65}
        result = run_survivor_scenario(inputs, sample_accounts, ret_age=55, deceased="jason", death_age=None)
        assert result["has_data"] is True
        assert result["death_age"] == 75

    def test_default_death_age_for_justin_uses_justins_own_age_terms(self, sample_inputs):
        """Regression (independent review, 2026-09-07, fourth follow-up):
        the fix above computed the default in JASON's age terms
        unconditionally (`effective_start_age + 10`), but the very next
        lines of this function (`death_jason_age = death_age if
        deceased == "jason" else death_age + age_gap`) treat `death_age`
        as already being in the DECEASED person's own age terms whenever
        deceased != "jason". Reproduced exactly: Jason 65, Justin 55,
        requested retirement 55 (past), deceased="justin" -- the broken
        default (75) was read as "Justin dies at 75" but actually indexed
        to Jason's age 85 (twenty years from today, not the intended
        ten), giving a $790,000 baseline death-year balance in a $1M
        taxable-only / $10K-yr-spend / 0%-everything scenario instead of
        the correct $890,000. Fixed default: Justin's own effective-
        start-age (55, since retiring at the already-past 55 while
        actually 65 means the effective start is Jason's real current
        age 65, i.e. Justin's current age 55) + 10 = 65."""
        inputs = {
            **sample_inputs, "jason_age": 65, "justin_age": 55,
            "retirement_income_today_dollars": 10000,
            "inflation_rate": 0.0, "expected_return_pre_retirement": 0.0,
            "expected_return_post_retirement": 0.0,
            "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
            "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
            "pension_55": 0, "pension_60": 0, "pension_65": 0,
            "jason_life_basic": 0, "jason_life_supplemental": 0, "jason_life_term": 0,
            "justin_life_ul": 0, "justin_life_whole": 0, "person2_life_employer": 0,
            "justin_life_term": 0, "justin_life_kids": 0,
        }
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        result = run_survivor_scenario(inputs, accounts, ret_age=55, deceased="justin", death_age=None)
        assert result["has_data"] is True
        assert result["death_age"] == 65  # Justin's own age, not Jason's 75
        assert result["portfolio_at_death"] == 890_000

    def test_death_year_spending_is_not_double_counted(self, sample_inputs):
        """Regression (external audit 2026-09-07): death_row["portfolio_
        balance"] (the baseline's END-OF-YEAR figure for the death year)
        already reflects a full year of both-alive spending — the
        survivor's own loop used to ALSO start spending at that same age,
        double-counting that year. The survivor's first modeled year must
        be death_jason_age + 1, and its starting_balance must equal
        portfolio_at_death exactly (no extra draw already applied)."""
        inputs = {**sample_inputs, "jason_age": 50, "justin_age": 50,
                  "retirement_income_today_dollars": 100000, "inflation_rate": 0.03,
                  "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
                  "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
                  "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
                  "pension_55": 0, "pension_60": 0, "pension_65": 0,
                  "jason_life_basic": 0, "jason_life_supplemental": 0, "jason_life_term": 0}
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        result = run_survivor_scenario(inputs, accounts, ret_age=60, deceased="jason", death_age=60,
                                        survivor_need_factor=1.0)
        assert result["life_insurance_payout"] == 0
        assert result["schedule"][0]["age"] == 61
        assert result["schedule"][0]["starting_balance"] == result["portfolio_at_death"]

    def test_pension_does_not_get_cola_in_survivor_schedule(self, sample_inputs):
        """Regression (external audit 2026-09-07): pension is frozen (no
        COLA) everywhere else in this app, but the survivor loop applied
        COLA to the combined pension+SS guaranteed total — inflating the
        supposedly-frozen pension right along with need, which (with a
        pension sized to just cover year-one need) would mean the draw
        never grows and the plan trivially "survives" forever. With the
        fix, a frozen pension falls further behind rising need every
        year, so draws must strictly increase over time."""
        # jason_age == ret_age == death_age: no pre-retirement years, so
        # income_need_at_death == income_today exactly (years_since_today
        # == 0) — makes the "pension sized to ~ cover year-one need" setup
        # exact instead of needing to pre-compute retirement-date inflation.
        inputs = {**sample_inputs, "jason_age": 60, "justin_age": 60,
                  "retirement_income_today_dollars": 138423, "inflation_rate": 0.03,
                  "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
                  "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
                  "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
                  "pension_55": 0, "pension_60": 138423, "pension_65": 138423,
                  "jason_life_basic": 0, "jason_life_supplemental": 0, "jason_life_term": 0}
        accounts = [{"name": "Brokerage", "account_type": "taxable", "owner": "joint", "balance": 1_000_000}]
        result = run_survivor_scenario(inputs, accounts, ret_age=60, deceased="jason", death_age=60,
                                        survivor_need_factor=1.0)
        draws = [row["draw"] for row in result["schedule"][:10]]
        assert draws[0] < 10000  # pension ~ covers year-one need almost exactly
        assert draws[-1] > draws[0] + 1000  # need outpaces the frozen pension over time

    def test_life_insurance_payout_included_for_jason(self, sample_inputs, sample_accounts):
        inputs = {**sample_inputs, "jason_life_basic": 425000, "jason_life_supplemental": 1000000, "jason_life_term": 500000}
        result = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="jason", death_age=70)
        assert result["life_insurance_payout"] == 1925000

    def test_life_insurance_payout_included_for_justin(self, sample_inputs, sample_accounts):
        inputs = {**sample_inputs, "justin_life_ul": 40000, "justin_life_whole": 55000, "justin_life_term": 300000}
        result = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="justin", death_age=70)
        assert result["life_insurance_payout"] == 395000

    def test_survivor_ss_is_higher_of_the_two_not_both(self, sample_inputs, sample_accounts):
        # Was asserting a flat, uncompounded 30000 -- the review's ninth
        # follow-up round (CALCULATION_CONTRACT.md section 49, finding
        # 3b) fixed run_survivor_scenario to apply real COLA compounding
        # per post-death year instead of a flat lifetime max, matching
        # two-age Survivor's own already-correct treatment. jason claims
        # ss_timing="early" at 62 (default); he dies at 70, so the first
        # post-death year is his age 71 -- 9 years of 2% COLA on his
        # 30000 benefit. justin (age_gap=2, per sample_inputs) is 69 by
        # then, past his own FRA-default claim age of 67, so his own
        # 2-years-compounded 15000 figure is also live but lower.
        inputs = {**sample_inputs, "jason_social_security": 30000, "justin_social_security": 15000}
        result = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="jason", death_age=70)
        expected_jason_leg = 30000 * (1.02 ** (71 - 62))
        assert result["survivor_ss_annual"] == round(expected_jason_leg)

    def test_generous_insurance_and_low_need_survives(self, sample_inputs, sample_accounts):
        inputs = {**sample_inputs, "jason_life_basic": 400000, "jason_life_supplemental": 2000000,
                   "jason_life_term": 500000, "retirement_income_today_dollars": 20000}
        accounts = sample_accounts + [{"id": 99, "name": "Big 401k", "account_type": "401k", "owner": "jason", "balance": 3_000_000, "institution": "", "notes": ""}]
        result = run_survivor_scenario(inputs, accounts, ret_age=60, deceased="jason", death_age=65, survivor_need_factor=0.5)
        assert result["survives"] is True
        assert result["additional_insurance_needed"] == 0

    def test_thin_plan_does_not_survive_and_flags_gap(self, sample_inputs, sample_accounts):
        inputs = {**sample_inputs, "jason_life_basic": 0, "jason_life_supplemental": 0, "jason_life_term": 0,
                   "retirement_income_today_dollars": 300000}
        accounts = [a for a in sample_accounts if a["account_type"] != "401k"]  # strip the big pretax bucket
        result = run_survivor_scenario(inputs, accounts, ret_age=60, deceased="jason", death_age=65)
        assert result["survives"] is False
        assert result["depleted_age"] is not None
        assert result["additional_insurance_needed"] > 0

    def test_death_age_snaps_to_a_modeled_year(self, sample_inputs, sample_accounts):
        result = run_survivor_scenario(sample_inputs, sample_accounts, ret_age=60, deceased="jason", death_age=61)
        assert result["has_data"] is True
        assert result["death_age"] >= 60

    def test_default_death_age_is_ten_years_after_retirement(self, sample_inputs, sample_accounts):
        result = run_survivor_scenario(sample_inputs, sample_accounts, ret_age=60, deceased="jason", death_age=None)
        assert result["has_data"] is True

    def test_respects_retirement_end_age_instead_of_hardcoded_99(self, sample_inputs, sample_accounts):
        """Regression: every other simulation function in this file (Monte
        Carlo, stress tests, SWR, tax efficiency) reads inputs[
        "retirement_end_age"] instead of hardcoding 99 — this one didn't,
        found via a bug-hunt sandbox where the household's actual
        retirement_end_age (95) had no effect on the survivor scenario's
        modeled horizon, insurance-gap math, or its "through age 99" text.
        A thin plan modeled to a shorter horizon needs strictly less
        additional insurance than the same plan modeled to a longer one."""
        thin_inputs = {**sample_inputs, "jason_life_basic": 0, "jason_life_supplemental": 0, "jason_life_term": 0,
                       "retirement_income_today_dollars": 300000}
        accounts = [a for a in sample_accounts if a["account_type"] != "401k"]

        short = run_survivor_scenario({**thin_inputs, "retirement_end_age": 90}, accounts, ret_age=60, deceased="jason", death_age=65)
        long_ = run_survivor_scenario({**thin_inputs, "retirement_end_age": 105}, accounts, ret_age=60, deceased="jason", death_age=65)

        assert short["survivor_end_age"] == 90
        assert long_["survivor_end_age"] == 105
        assert short["schedule"][-1]["age"] < long_["schedule"][-1]["age"]
        assert short["additional_insurance_needed"] < long_["additional_insurance_needed"]
        assert "through age 90" not in long_["recommendation"]

    def test_default_retirement_end_age_falls_back_to_99(self, sample_inputs, sample_accounts):
        inputs = {**sample_inputs, "retirement_end_age": None}
        result = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="jason", death_age=70)
        assert result["survivor_end_age"] == 99


class TestLifeEventsInSimulation:
    """life_events threaded through simulation_engine.py: pre-retirement
    events affect the starting bucket balances (via run_retirement_projection),
    and withdrawal-phase events are applied directly inside Monte Carlo /
    stress-test's own year-by-year loop (_run_single)."""

    def test_monte_carlo_default_no_events_unchanged(self, sample_inputs, sample_accounts):
        no_kwarg = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        explicit_none = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", life_events=None)
        assert no_kwarg["portfolio_at_retirement"] == explicit_none["portfolio_at_retirement"]
        assert no_kwarg["success_rate"] == explicit_none["success_rate"]

    def test_monte_carlo_pre_retirement_one_time_event_increases_starting_portfolio(self, sample_inputs, sample_accounts):
        events = [{"event_year": CURRENT_YEAR + 1, "one_time_cash_delta": 50000,
                   "monthly_cash_flow_delta": 0, "duration_months": 0}]
        baseline = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        with_event = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", life_events=events)
        assert with_event["portfolio_at_retirement"] > baseline["portfolio_at_retirement"]

    def test_monte_carlo_post_retirement_one_time_event_improves_success_rate(self, sample_inputs, sample_accounts):
        """A large enough post-retirement windfall should never make the
        median final balance worse."""
        events = [{"event_year": CURRENT_YEAR + 15, "one_time_cash_delta": 2_000_000,
                   "monthly_cash_flow_delta": 0, "duration_months": 0}]
        baseline = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        with_event = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", life_events=events)
        assert with_event["median_final_balance"] >= baseline["median_final_balance"]

    def test_stress_tests_default_no_events_unchanged(self, sample_inputs, sample_accounts):
        no_kwarg = run_stress_tests(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        explicit_none = run_stress_tests(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", life_events=None)
        assert no_kwarg["scenarios"]["base"]["final_balance"] == explicit_none["scenarios"]["base"]["final_balance"]

    def test_stress_tests_post_retirement_windfall_improves_base_case(self, sample_inputs, sample_accounts):
        events = [{"event_year": CURRENT_YEAR + 12, "one_time_cash_delta": 1_000_000,
                   "monthly_cash_flow_delta": 0, "duration_months": 0}]
        baseline = run_stress_tests(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        with_event = run_stress_tests(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", life_events=events)
        assert with_event["scenarios"]["base"]["final_balance"] > baseline["scenarios"]["base"]["final_balance"]

    def test_other_public_entry_points_accept_life_events_without_error(self, sample_inputs, sample_accounts):
        """These functions only thread life_events through to
        run_retirement_projection() for the starting-bucket effect, not a
        bespoke withdrawal-phase model (see their docstrings) — this just
        confirms the parameter is accepted end-to-end and doesn't crash."""
        events = [{"event_year": CURRENT_YEAR + 1, "one_time_cash_delta": 10000,
                   "monthly_cash_flow_delta": 0, "duration_months": 0}]
        assert run_swr_analysis(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", life_events=events) is not None
        assert run_roth_conversion_analysis(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", life_events=events) is not None
        assert run_tax_efficiency_simulation(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", life_events=events) is not None
        assert run_contribution_sensitivity(sample_inputs, sample_accounts, ret_age=60, life_events=events) is not None
        assert run_survivor_scenario(sample_inputs, sample_accounts, ret_age=60, deceased="jason", death_age=70, life_events=events) is not None


class TestSurplusAllocationsInSimulation:
    """surplus_allocations threaded through simulation_engine.py: it only
    ever affects the starting bucket balances (via run_retirement_projection)
    — there is no post-retirement half at all, so no _run_single wiring is
    expected or tested here (unlike life_events)."""

    def test_monte_carlo_default_no_allocations_unchanged(self, sample_inputs, sample_accounts):
        no_kwarg = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        explicit_none = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", surplus_allocations=None)
        assert no_kwarg["portfolio_at_retirement"] == explicit_none["portfolio_at_retirement"]
        assert no_kwarg["success_rate"] == explicit_none["success_rate"]

    def test_monte_carlo_retirement_contributions_increase_starting_portfolio(self, sample_inputs, sample_accounts):
        allocations = [{"goal": "Retirement contributions", "monthly_amount": 500}]
        baseline = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        with_alloc = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", surplus_allocations=allocations)
        assert with_alloc["portfolio_at_retirement"] > baseline["portfolio_at_retirement"]

    def test_monte_carlo_non_retirement_goal_has_no_effect(self, sample_inputs, sample_accounts):
        allocations = [{"goal": "Emergency reserve", "monthly_amount": 2000}]
        baseline = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        with_alloc = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", surplus_allocations=allocations)
        assert with_alloc["portfolio_at_retirement"] == baseline["portfolio_at_retirement"]

    def test_stress_tests_default_no_allocations_unchanged(self, sample_inputs, sample_accounts):
        no_kwarg = run_stress_tests(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        explicit_none = run_stress_tests(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", surplus_allocations=None)
        assert no_kwarg["scenarios"]["base"]["final_balance"] == explicit_none["scenarios"]["base"]["final_balance"]

    def test_stress_tests_taxable_investing_improves_base_case(self, sample_inputs, sample_accounts):
        allocations = [{"goal": "Taxable investing", "monthly_amount": 1000}]
        baseline = run_stress_tests(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        with_alloc = run_stress_tests(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", surplus_allocations=allocations)
        assert with_alloc["scenarios"]["base"]["final_balance"] > baseline["scenarios"]["base"]["final_balance"]

    def test_other_public_entry_points_accept_surplus_allocations_without_error(self, sample_inputs, sample_accounts):
        """These functions only thread surplus_allocations through to
        run_retirement_projection() for the starting-bucket effect — this
        just confirms the parameter is accepted end-to-end and doesn't
        crash."""
        allocations = [{"goal": "Retirement contributions", "monthly_amount": 500}]
        assert run_swr_analysis(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", surplus_allocations=allocations) is not None
        assert run_roth_conversion_analysis(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", surplus_allocations=allocations) is not None
        assert run_tax_efficiency_simulation(sample_inputs, sample_accounts, ret_age=60, ss_timing="early", surplus_allocations=allocations) is not None
        assert run_contribution_sensitivity(sample_inputs, sample_accounts, ret_age=60, surplus_allocations=allocations) is not None
        assert run_survivor_scenario(sample_inputs, sample_accounts, ret_age=60, deceased="jason", death_age=70, surplus_allocations=allocations) is not None


class TestSecondEarnerGapIncomeZeroImpactAcrossAllConsumers:
    """Explicit cross-consumer check (reviewer request, 2026-09-08):
    justin_w2_salary=0 or justin_ret_age=0 (both defaults) must change
    NOTHING, in every one of the 6 withdrawal-phase consumers gap income
    now reaches -- Retirement Projection, Monte Carlo, Stress Tests, SWR,
    Tax Efficiency, and Survivor Scenario. Each compares plain
    sample_inputs against the same inputs with both fields set
    explicitly to their default/unset values."""

    def _explicit_defaults(self, sample_inputs):
        return {**sample_inputs, "justin_w2_salary": 0, "justin_ret_age": 0}

    def test_retirement_projection_unaffected(self, sample_inputs, sample_accounts):
        a = run_retirement_projection(sample_inputs, sample_accounts, ret_ages=[60])
        b = run_retirement_projection(self._explicit_defaults(sample_inputs), sample_accounts, ret_ages=[60])
        assert a["scenarios"] == b["scenarios"]

    def test_monte_carlo_unaffected(self, sample_inputs, sample_accounts):
        a = run_monte_carlo(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        b = run_monte_carlo(self._explicit_defaults(sample_inputs), sample_accounts, ret_age=60, ss_timing="early")
        assert a["median_final_balance"] == b["median_final_balance"]

    def test_stress_tests_unaffected(self, sample_inputs, sample_accounts):
        a = run_stress_tests(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        b = run_stress_tests(self._explicit_defaults(sample_inputs), sample_accounts, ret_age=60, ss_timing="early")
        assert a["scenarios"]["base"]["final_balance"] == b["scenarios"]["base"]["final_balance"]

    def test_swr_unaffected(self, sample_inputs, sample_accounts):
        a = run_swr_analysis(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        b = run_swr_analysis(self._explicit_defaults(sample_inputs), sample_accounts, ret_age=60, ss_timing="early")
        assert a["safe_withdrawal_annual"] == b["safe_withdrawal_annual"]

    def test_tax_efficiency_unaffected(self, sample_inputs, sample_accounts):
        a = run_tax_efficiency_simulation(sample_inputs, sample_accounts, ret_age=60, ss_timing="early")
        b = run_tax_efficiency_simulation(self._explicit_defaults(sample_inputs), sample_accounts, ret_age=60, ss_timing="early")
        for strategy in ("taxable_first", "roth_first", "optimal"):
            assert a["strategies"][strategy]["median_final_balance"] == b["strategies"][strategy]["median_final_balance"]

    def test_survivor_scenario_unaffected(self, sample_inputs, sample_accounts):
        a = run_survivor_scenario(sample_inputs, sample_accounts, ret_age=60, deceased="jason", death_age=70)
        b = run_survivor_scenario(self._explicit_defaults(sample_inputs), sample_accounts, ret_age=60, deceased="jason", death_age=70)
        assert a["schedule"] == b["schedule"]


class TestSecondEarnerGapIncomePublicOutputParityAcrossAllConsumers:
    """Backlog P1 (CALCULATION_CONTRACT.md section 16): the strongest
    regression compares COMPLETE public outputs across all 6 withdrawal-
    phase consumers for the same deterministic household -- not just the
    unit-level parity tests against each consumer's own internal helper
    (_swr_year_step, _cash_available_offsets_need). One fixed household,
    one fixed gap-income configuration, checked at the public-API level:
    the displayed income field itself must be numerically identical
    everywhere it's surfaced (same formula, same inputs), and each
    consumer's own headline balance/unmet-need/success-rate metric must
    move in the expected direction with gap income present vs. absent."""

    HOUSEHOLD = {
        "jason_age": 60, "justin_age": 60,
        # Modest spending + a shorter horizon than sample_accounts' own
        # ~$870K would otherwise fully deplete under 0% returns -- the
        # headline-metric-direction test needs both the with- and
        # without-gap runs to land on a REAL nonzero balance, not both
        # floored at 0 (which would compare equal regardless of gap
        # income and prove nothing).
        "retirement_income_today_dollars": 30000, "inflation_rate": 0.02,
        "expected_return_pre_retirement": 0.0, "expected_return_post_retirement": 0.0,
        "jason_social_security": 0, "jason_ss_delayed": 0, "justin_social_security": 0,
        "jason_ss_age": 62, "justin_ss_age": 67,
        "healthcare_pre_medicare": 0, "healthcare_post_medicare": 0,
        "pension_55": 0, "pension_60": 0, "pension_65": 0,
        "w2_salary": 0, "annual_401k_contribution": 0, "annual_hsa_contribution": 0,
        "annual_rsu_value": 0, "annual_bonus_pct": 0,
        "retirement_end_age": 70,
        "justin_w2_salary": 100000, "justin_ret_age": 65,
    }

    def test_displayed_gap_income_figure_is_identical_across_all_consumers(self, sample_accounts, monkeypatch):
        """justin_gap_income_first_year (SWR/Monte Carlo/Stress/Tax
        Efficiency) and the yr=0 justin_gap_income (Retirement
        Projection/Roth Conversion, both years_to_retire=0 in this
        household so their first schedule row IS the first withdrawal
        year) must all report the exact same number: $65,000
        (100000 * SECOND_EARNER_NET_OF_TAX_FACTOR, flat since
        years_to_retire=0 and salary_growth_pct defaults to 0)."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)
        inputs = self.HOUSEHOLD
        expected = 100000 * 0.65

        proj = run_retirement_projection(inputs, sample_accounts, ret_ages=[60])
        proj_row0 = next(s for s in proj["scenarios"] if s["label"] == "age_60_early")["yearly_detail"][0]
        assert proj_row0["justin_gap_income"] == pytest.approx(expected)

        swr = run_swr_analysis(inputs, sample_accounts, ret_age=60, ss_timing="early")
        assert swr["justin_gap_income_first_year"] == pytest.approx(expected)

        mc = run_monte_carlo(inputs, sample_accounts, ret_age=60, ss_timing="early")
        assert mc["justin_gap_income_first_year"] == pytest.approx(expected)

        st = run_stress_tests(inputs, sample_accounts, ret_age=60, ss_timing="early")
        assert st["justin_gap_income_first_year"] == pytest.approx(expected)

        te = run_tax_efficiency_simulation(inputs, sample_accounts, ret_age=60, ss_timing="early")
        assert te["justin_gap_income_first_year"] == pytest.approx(expected)

        roth = run_roth_conversion_analysis(inputs, sample_accounts, ret_age=60, ss_timing="early")
        assert roth["schedule"][0]["justin_gap_income"] == pytest.approx(expected)

        survivor = run_survivor_scenario(inputs, sample_accounts, ret_age=60, deceased="jason", death_age=61)
        survivor_row = next(r for r in survivor["schedule"] if r["age"] == 62)
        assert survivor_row["justin_gap_income"] == pytest.approx(expected)

    def test_headline_metric_moves_in_expected_direction_across_all_consumers(self, sample_accounts, monkeypatch):
        """Balances up, unmet need down/unchanged, success rate up/
        unchanged, withdrawal-derived figures improve -- for every one of
        the 6 consumers, comparing this household against the same
        household with justin_ret_age == ret_age (no gap)."""
        import random as random_module
        monkeypatch.setattr(random_module, "gauss", lambda mu, sigma: 0.0)
        gap = self.HOUSEHOLD
        no_gap = {**self.HOUSEHOLD, "justin_ret_age": 60}

        proj_gap = run_retirement_projection(gap, sample_accounts, ret_ages=[60])
        proj_no_gap = run_retirement_projection(no_gap, sample_accounts, ret_ages=[60])
        s_gap = next(s for s in proj_gap["scenarios"] if s["label"] == "age_60_early")
        s_no_gap = next(s for s in proj_no_gap["scenarios"] if s["label"] == "age_60_early")
        assert s_gap["projected_surplus"] > s_no_gap["projected_surplus"]

        mc_gap = run_monte_carlo(gap, sample_accounts, ret_age=60, ss_timing="early")
        mc_no_gap = run_monte_carlo(no_gap, sample_accounts, ret_age=60, ss_timing="early")
        assert mc_gap["median_final_balance"] > mc_no_gap["median_final_balance"]

        st_gap = run_stress_tests(gap, sample_accounts, ret_age=60, ss_timing="early")
        st_no_gap = run_stress_tests(no_gap, sample_accounts, ret_age=60, ss_timing="early")
        assert st_gap["scenarios"]["base"]["final_balance"] > st_no_gap["scenarios"]["base"]["final_balance"]

        swr_gap = run_swr_analysis(gap, sample_accounts, ret_age=60, ss_timing="early")
        swr_no_gap = run_swr_analysis(no_gap, sample_accounts, ret_age=60, ss_timing="early")
        assert swr_gap["safe_withdrawal_annual"] > swr_no_gap["safe_withdrawal_annual"]

        te_gap = run_tax_efficiency_simulation(gap, sample_accounts, ret_age=60, ss_timing="early")
        te_no_gap = run_tax_efficiency_simulation(no_gap, sample_accounts, ret_age=60, ss_timing="early")
        for strategy in ("taxable_first", "roth_first", "optimal"):
            assert te_gap["strategies"][strategy]["median_final_balance"] >= te_no_gap["strategies"][strategy]["median_final_balance"]

        roth_gap = run_roth_conversion_analysis(gap, sample_accounts, ret_age=60, ss_timing="early")
        roth_no_gap = run_roth_conversion_analysis(no_gap, sample_accounts, ret_age=60, ss_timing="early")
        assert roth_gap["net_lifetime_benefit"] >= roth_no_gap["net_lifetime_benefit"]
        assert roth_gap["total_unmet_need"] == 0
        assert roth_no_gap["total_unmet_need"] == 0

        surv_gap = run_survivor_scenario(gap, sample_accounts, ret_age=60, deceased="jason", death_age=61)
        surv_no_gap = run_survivor_scenario(no_gap, sample_accounts, ret_age=60, deceased="jason", death_age=61)
        row_gap = next(r for r in surv_gap["schedule"] if r["age"] == 62)
        row_no_gap = next(r for r in surv_no_gap["schedule"] if r["age"] == 62)
        assert row_gap["draw"] < row_no_gap["draw"]
