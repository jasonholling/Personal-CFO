"""
Portfolio holdings/allocation engine tests (codex/portfolio-coach-
recommendations). Every dollar figure is hand-calculated before being
asserted. Decision support only.

Covers several of the controlling product clarification's 22 numbered
reference tests directly: #1 (exact match, no recommendation), #2 (US
large-cap underweight -> new money there), #4/#5/#6/#7 (contribution-
first / tax-advantaged-exchange / taxable-sale-last / missing-basis
warning), #12/#16 (multi-asset exposure look-through), #17 (a mix must
sum to exactly 100%, verified at the projected_allocation level).
"""
import pytest

from holdings_engine import (
    resolve_portfolio_account_type, is_allocation_blocked, PORTFOLIO_ACCOUNT_TYPES,
    reconcile_account_holdings, classify_holdings, compute_current_allocation,
    holding_exposure_weights, policy_targets_by_class, compare_to_target,
    recommend_contribution_destination, resolve_new_money_destinations,
    recommend_multi_account_contribution_destination,
    recommend_rebalance_actions,
    concentration_flags, expense_ratio_flags, duplicate_exposure_flags, unclassified_flags,
    parse_holdings_csv, blended_expected_return, blended_expense_ratio, aum_fee_opportunity_cost, _tiered_fee_dollars,
    DEFAULT_AUM_FEE_SCHEDULE, ASSET_CLASSES,
    is_closed_menu_account, eligible_options_for_account, is_option_actionable,
    CLOSED_MENU_TYPES, OPEN_UNIVERSE_TYPES, propose_account_option_mix,
    policy_included_holdings, blended_portfolio_volatility,
    classify_lot_term, evaluate_tax_lots, is_lot_loss_candidate, detect_wash_sale_conflicts,
)


def lot(id, holding_id, acquired_date, shares, cost_basis, notes=None):
    return {"id": id, "holding_id": holding_id, "acquired_date": acquired_date, "shares": shares,
            "cost_basis": cost_basis, "notes": notes}


def option(id, account_id, option_name="Fund", ticker=None, asset_class="us_large_cap",
           available_for_new_contributions=True, available_for_exchange=True, exposures=None, **extra):
    return {"id": id, "account_id": account_id, "option_name": option_name, "ticker": ticker,
            "asset_class": asset_class, "available_for_new_contributions": available_for_new_contributions,
            "available_for_exchange": available_for_exchange, "exposures": exposures, **extra}


def account(id, account_type=None, portfolio_account_type=None, balance=0, owner="jason"):
    return {"id": id, "account_type": account_type, "portfolio_account_type": portfolio_account_type,
            "balance": balance, "owner": owner, "name": f"Account {id}"}


def holding(id, account_id, security_name="Fund", market_value=0, asset_class="us_large_cap",
            cost_basis=None, expense_ratio=None, shares=None, ticker=None, exposures=None,
            management_mode="self_directed", security_type=None):
    return {"id": id, "account_id": account_id, "security_name": security_name, "ticker": ticker,
            "market_value": market_value, "asset_class": asset_class, "cost_basis": cost_basis,
            "expense_ratio": expense_ratio, "shares": shares, "exposures": exposures,
            "management_mode": management_mode, "security_type": security_type}


def policy(**overrides):
    p = {"target_us_large_cap_pct": 40, "target_us_mid_cap_pct": 5, "target_us_small_cap_pct": 5,
         "target_international_developed_pct": 0, "target_emerging_markets_pct": 0,
         "target_us_bonds_pct": 30, "target_international_bonds_pct": 0, "target_cash_pct": 20,
         "target_real_estate_pct": 0, "target_alternatives_pct": 0,
         "drift_band_pct": 5, "use_contributions_before_sales": True}
    p.update(overrides)
    return p


class TestResolvePortfolioAccountType:
    def test_explicit_override_wins(self):
        assert resolve_portfolio_account_type(account(1, "taxable", "trust")) == "trust"

    @pytest.mark.parametrize("legacy,expected", [
        ("taxable", "brokerage"), ("401k", "traditional_401k"), ("ira", "traditional_ira"),
        ("roth_ira", "roth_ira"), ("hsa", "hsa"), ("529", "529"), ("custodial", "custodial"),
        ("trump_account", "trump_account"),
        ("checking", "checking"), ("savings", "savings"),
    ])
    def test_legacy_type_mapping(self, legacy, expected):
        assert resolve_portfolio_account_type(account(1, legacy)) == expected

    def test_unmapped_legacy_type_is_other(self):
        assert resolve_portfolio_account_type(account(1, "real_estate")) == "other"

    def test_missing_account_type_is_other(self):
        assert resolve_portfolio_account_type(account(1, None)) == "other"


class TestIsAllocationBlocked:
    def test_other_is_blocked(self):
        assert is_allocation_blocked("other") is True

    def test_brokerage_is_not_blocked(self):
        assert is_allocation_blocked("brokerage") is False

    def test_unknown_string_is_blocked(self):
        assert is_allocation_blocked("not_a_real_type") is True


class TestReconcileAccountHoldings:
    def test_exact_match_no_warning(self):
        acc = account(1, "taxable", balance=100000)
        hs = [holding(1, 1, market_value=60000), holding(2, 1, market_value=40000)]
        result = reconcile_account_holdings(acc, hs)
        assert result["unreconciled_remainder"] == 0
        assert result["has_warning"] is False

    def test_under_totaled_holdings_flagged_with_positive_remainder(self):
        acc = account(1, "taxable", balance=100000)
        hs = [holding(1, 1, market_value=95000)]
        result = reconcile_account_holdings(acc, hs)
        assert result["unreconciled_remainder"] == 5000
        assert result["has_warning"] is True

    def test_over_totaled_holdings_flagged_with_negative_remainder(self):
        acc = account(1, "taxable", balance=50000)
        hs = [holding(1, 1, market_value=60000)]
        result = reconcile_account_holdings(acc, hs)
        assert result["unreconciled_remainder"] == -10000
        assert result["has_warning"] is True

    def test_tiny_rounding_remainder_not_flagged(self):
        acc = account(1, "taxable", balance=100000.40)
        hs = [holding(1, 1, market_value=100000.00)]
        assert reconcile_account_holdings(acc, hs)["has_warning"] is False

    def test_no_holdings_shows_full_balance_as_remainder(self):
        acc = account(1, "taxable", balance=25000)
        result = reconcile_account_holdings(acc, [])
        assert result["unreconciled_remainder"] == 25000
        assert result["has_warning"] is True


class TestManagedHoldingProtection:
    def test_managed_holding_remains_in_allocation_but_is_a_policy_exception(self):
        from holdings_engine import holding_has_policy_exception
        managed = holding(1, 1, market_value=100000, asset_class="us_large_cap")
        managed["management_mode"] = "externally_managed"
        allocation = compute_current_allocation([managed])
        assert allocation["by_class"]["us_large_cap"] == 100000
        assert holding_has_policy_exception(managed, {}) is True


class TestClassifyHoldings:
    def _accounts(self):
        return [
            account(1, "taxable"), account(2, "401k"), account(3, "hsa"), account(4, "529"),
            account(5, "custodial"), account(6, "checking"), account(7, None, "trust"), account(8, "business"),
        ]

    def test_household_bucket_includes_brokerage_and_401k(self):
        hs = [holding(1, 1, market_value=1000), holding(2, 2, market_value=1000)]
        result = classify_holdings(self._accounts(), hs)
        assert len(result["household"]) == 2

    def test_hsa_reported_separately(self):
        result = classify_holdings(self._accounts(), [holding(1, 3, market_value=5000)])
        assert len(result["hsa"]) == 1
        assert result["household"] == []

    def test_529_custodial_excluded_and_retains_child_owner(self):
        accs = self._accounts()
        accs[3] = account(4, "529", owner="kid_1")
        result = classify_holdings(accs, [holding(1, 4, market_value=5000)])
        assert len(result["child_specific"]) == 1
        assert result["child_specific"][0]["_account"]["owner"] == "kid_1"
        assert result["household"] == []

    def test_checking_savings_excluded(self):
        result = classify_holdings(self._accounts(), [holding(1, 6, market_value=10000)])
        assert len(result["liquidity"]) == 1
        assert result["household"] == []

    def test_trust_included_but_flagged_for_review(self):
        result = classify_holdings(self._accounts(), [holding(1, 7, market_value=20000)])
        assert len(result["household"]) == 1
        assert len(result["review_required"]) == 1

    def test_missing_or_other_type_blocks_and_excludes(self):
        result = classify_holdings(self._accounts(), [holding(1, 8, market_value=7000)])
        assert len(result["blocked"]) == 1
        assert result["household"] == []

    def test_holding_with_no_matching_account_is_blocked(self):
        assert len(classify_holdings([], [holding(1, 999, market_value=100)])["blocked"]) == 1

    def test_kid_owned_roth_ira_excluded_from_household_despite_not_being_a_child_specific_type(self):
        # roth_ira/brokerage/etc. aren't in CHILD_SPECIFIC_TYPES (only 529/
        # custodial are) -- a kid can still own one, and it must never land
        # in `household` (audit finding, 2026-09-14, P1).
        accs = self._accounts()
        accs[0] = account(1, "taxable", owner="kid_1")
        result = classify_holdings(accs, [holding(1, 1, market_value=5000)])
        assert result["household"] == []
        assert len(result["child_specific"]) == 1
        assert result["child_specific"][0]["_account"]["owner"] == "kid_1"


class TestPolicyCoarseSummary:
    def test_rolls_up_fine_grained_targets_into_stock_bonds_cash(self):
        from holdings_engine import policy_coarse_summary
        summary = policy_coarse_summary(policy())
        assert summary == {"stock_pct": 50, "bonds_pct": 30, "cash_pct": 20, "real_estate_pct": 0, "alternatives_pct": 0}

    def test_none_when_no_policy_configured(self):
        from holdings_engine import policy_coarse_summary
        assert policy_coarse_summary(None) is None
        assert policy_coarse_summary({}) is None


class TestHoldingExposureWeights:
    def test_single_asset_class_is_100pct(self):
        assert holding_exposure_weights(holding(1, 1, asset_class="us_large_cap")) == {"us_large_cap": 1.0}

    def test_multi_exposure_normalizes_to_one(self):
        """Reference test #16: a target-date fund is NOT counted as
        100% stock. 60/40 stock/bond fund -> exact fractional weights."""
        h = holding(1, 1, exposures=[{"asset_class": "us_large_cap", "weight_pct": 60}, {"asset_class": "us_bonds", "weight_pct": 40}])
        weights = holding_exposure_weights(h)
        assert weights["us_large_cap"] == pytest.approx(0.6)
        assert weights["us_bonds"] == pytest.approx(0.4)
        assert sum(weights.values()) == pytest.approx(1.0)

    def test_multi_exposure_not_summing_to_100_is_renormalized(self):
        """Reference test #12: a 529 age-based portfolio's exposures may
        not be hand-entered as exactly 100 -- renormalize rather than
        silently under/over-counting."""
        h = holding(1, 1, exposures=[{"asset_class": "us_large_cap", "weight_pct": 30}, {"asset_class": "us_bonds", "weight_pct": 70}])
        weights = holding_exposure_weights(h)
        assert sum(weights.values()) == pytest.approx(1.0)
        assert weights["us_bonds"] == pytest.approx(0.7)

    def test_unrecognized_asset_class_in_exposures_falls_to_unclassified(self):
        h = holding(1, 1, exposures=[{"asset_class": "crypto", "weight_pct": 100}])
        assert holding_exposure_weights(h) == {"unclassified": 1.0}


class TestComputeCurrentAllocation:
    def test_exact_dollar_and_percentage_math(self):
        hs = [holding(1, 1, market_value=60000, asset_class="us_large_cap"),
              holding(2, 1, market_value=30000, asset_class="us_bonds"),
              holding(3, 1, market_value=10000, asset_class="cash")]
        result = compute_current_allocation(hs)
        assert result["total"] == 100000
        assert result["pct_by_class"]["us_large_cap"] == 60.0
        assert result["pct_by_class"]["us_bonds"] == 30.0
        assert result["pct_by_class"]["cash"] == 10.0

    def test_multi_exposure_holding_split_across_classes(self):
        """Reference test #16, at the allocation-math level: a
        $100,000 60/40 target-date fund contributes $60,000 to
        us_large_cap and $40,000 to us_bonds, not $100,000 to one
        class."""
        hs = [holding(1, 1, market_value=100000, exposures=[
            {"asset_class": "us_large_cap", "weight_pct": 60}, {"asset_class": "us_bonds", "weight_pct": 40}])]
        result = compute_current_allocation(hs)
        assert result["by_class"]["us_large_cap"] == 60000
        assert result["by_class"]["us_bonds"] == 40000
        assert result["total"] == 100000

    def test_unclassified_counted_not_dropped(self):
        hs = [holding(1, 1, market_value=50000, asset_class="us_large_cap"),
              holding(2, 1, market_value=50000, asset_class="unclassified")]
        assert compute_current_allocation(hs)["by_class"]["unclassified"] == 50000

    def test_bogus_asset_class_treated_as_unclassified(self):
        assert compute_current_allocation([holding(1, 1, market_value=1000, asset_class="crypto")])["by_class"]["unclassified"] == 1000

    def test_empty_holdings_no_divide_by_zero(self):
        result = compute_current_allocation([])
        assert result["total"] == 0
        assert all(v == 0.0 for v in result["pct_by_class"].values())


class TestCompareToTarget:
    def test_exact_match_no_drift_reference_case_1(self):
        """Reference test #1: portfolio exactly matches policy -> no
        class is outside the drift band, i.e. no rebalance
        recommendation would be warranted."""
        current = compute_current_allocation([
            holding(1, 1, market_value=40000, asset_class="us_large_cap"),
            holding(2, 1, market_value=5000, asset_class="us_mid_cap"),
            holding(3, 1, market_value=5000, asset_class="us_small_cap"),
            holding(4, 1, market_value=30000, asset_class="us_bonds"),
            holding(5, 1, market_value=20000, asset_class="cash"),
        ])
        result = compare_to_target(current, policy())
        assert result["any_outside_band"] is False

    def test_overweight_outside_drift_band(self):
        current = compute_current_allocation([
            holding(1, 1, market_value=70000, asset_class="us_large_cap"),
            holding(2, 1, market_value=10000, asset_class="us_bonds"),
            holding(3, 1, market_value=20000, asset_class="cash"),
        ])
        result = compare_to_target(current, policy())
        lc = result["by_class"]["us_large_cap"]
        assert lc["current_pct"] == 70.0 and lc["target_pct"] == 40.0
        assert lc["deviation_dollars"] == 30000.0
        assert lc["within_drift_band"] is False


class TestRecommendContributionDestination:
    def test_reference_case_2_us_large_cap_underweight_gets_new_money(self):
        """Reference test #2: US large-cap underweight -> new money
        goes toward large-cap."""
        current = compute_current_allocation([
            holding(1, 1, market_value=20000, asset_class="us_large_cap"),
            holding(2, 1, market_value=5000, asset_class="us_mid_cap"),
            holding(3, 1, market_value=5000, asset_class="us_small_cap"),
            holding(4, 1, market_value=50000, asset_class="us_bonds"),
            holding(5, 1, market_value=20000, asset_class="cash"),
        ])
        comparison = compare_to_target(current, policy())
        actions = recommend_contribution_destination(comparison, 5000)
        assert actions[0]["asset_class"] == "us_large_cap"

    def test_reference_case_3_bonds_underweight_selects_only_eligible_class(self):
        """Reference test #3 (engine half -- account-option eligibility
        is verified in test_coach_engine.py): bonds underweight and
        nothing else is -> contribution goes entirely to bonds."""
        current = compute_current_allocation([
            holding(1, 1, market_value=40000, asset_class="us_large_cap"),
            holding(2, 1, market_value=5000, asset_class="us_mid_cap"),
            holding(3, 1, market_value=5000, asset_class="us_small_cap"),
            holding(4, 1, market_value=20000, asset_class="us_bonds"),
            holding(5, 1, market_value=20000, asset_class="cash"),
        ])
        comparison = compare_to_target(current, policy())
        actions = recommend_contribution_destination(comparison, 5000)
        assert len(actions) == 1 and actions[0]["asset_class"] == "us_bonds"

    def test_contribution_never_funds_overweight_class(self):
        current = compute_current_allocation([
            holding(1, 1, market_value=90000, asset_class="us_large_cap"),
            holding(2, 1, market_value=5000, asset_class="us_bonds"),
            holding(3, 1, market_value=5000, asset_class="cash"),
        ])
        comparison = compare_to_target(current, policy())
        actions = recommend_contribution_destination(comparison, 1000)
        assert all(a["asset_class"] != "us_large_cap" for a in actions)

    def test_zero_contribution_returns_no_actions(self):
        current = compute_current_allocation([holding(1, 1, market_value=100000, asset_class="us_large_cap")])
        assert recommend_contribution_destination(compare_to_target(current, policy()), 0) == []


class TestResolveNewMoneyDestinations:
    """External review finding #1 (2026-09-12, commit 4812d84):
    "Where should new money go?" must name an actual account and fund,
    not stop at the asset class."""

    def test_names_the_eligible_account_and_fund(self):
        actions = [{"asset_class": "us_bonds", "amount": 5000, "reason": "underweight"}]
        options_by_account = {
            1: [mix_option(1, "Total Bond Index", ticker="BND", asset_class="us_bonds", expense_ratio=0.0005)],
        }
        resolved = resolve_new_money_destinations(actions, options_by_account)
        assert resolved[0]["destination"]["account_id"] == 1
        assert resolved[0]["destination"]["option_name"] == "Total Bond Index"
        assert resolved[0]["destination"]["ticker"] == "BND"
        assert resolved[0]["amount"] == 5000  # underlying dollar amount untouched

    def test_prefers_lower_cost_eligible_option_across_accounts(self):
        actions = [{"asset_class": "us_large_cap", "amount": 1000, "reason": "underweight"}]
        options_by_account = {
            1: [mix_option(1, "Pricier Index", asset_class="us_large_cap", expense_ratio=0.005)],
            2: [mix_option(2, "Cheaper Index", asset_class="us_large_cap", expense_ratio=0.0003)],
        }
        resolved = resolve_new_money_destinations(actions, options_by_account)
        assert resolved[0]["destination"]["account_id"] == 2
        assert resolved[0]["destination"]["option_name"] == "Cheaper Index"

    def test_prefers_single_class_option_over_multi_exposure(self):
        actions = [{"asset_class": "us_bonds", "amount": 1000, "reason": "underweight"}]
        options_by_account = {
            1: [mix_option(1, "Target Date 2050", expense_ratio=0.0003,
                            exposures=[{"asset_class": "us_large_cap", "weight_pct": 60}, {"asset_class": "us_bonds", "weight_pct": 40}])],
            2: [mix_option(2, "Pure Bond Index", asset_class="us_bonds", expense_ratio=0.002)],
        }
        resolved = resolve_new_money_destinations(actions, options_by_account)
        assert resolved[0]["destination"]["option_name"] == "Pure Bond Index"

    def test_no_eligible_destination_anywhere_is_explicit_not_silent(self):
        actions = [{"asset_class": "real_estate", "amount": 1000, "reason": "underweight"}]
        options_by_account = {1: [mix_option(1, "Bond Index", asset_class="us_bonds")]}
        resolved = resolve_new_money_destinations(actions, options_by_account)
        assert resolved[0]["destination"] is None

    def test_closed_to_new_contributions_option_never_selected(self):
        """Reference tests #9/#10's counterpart for new-money."""
        actions = [{"asset_class": "us_large_cap", "amount": 1000, "reason": "underweight"}]
        options_by_account = {
            1: [mix_option(1, "Closed Fund", asset_class="us_large_cap", available_for_new_contributions=False)],
        }
        resolved = resolve_new_money_destinations(actions, options_by_account)
        assert resolved[0]["destination"] is None

    def test_action_with_no_asset_class_gets_no_destination(self):
        actions = [{"asset_class": None, "amount": 500, "reason": "no gap to correct"}]
        resolved = resolve_new_money_destinations(actions, {1: [mix_option(1, "Any Fund", asset_class="us_large_cap")]})
        assert resolved[0]["destination"] is None


class TestRecommendMultiAccountContributionDestination:
    """Reference test #18: multiple-account new money reduces household
    drift -- NOT a fixed-percentage split across accounts."""

    def test_reference_case_18_multiple_accounts_minimize_household_drift(self):
        """401(k) contribution can only buy bonds (its only eligible
        underweight-covering option); brokerage contribution is
        unrestricted. Both us_large_cap and us_bonds are underweight.
        The 401(k)'s money must go to bonds (its only option); the
        greedy largest-gap-first algorithm then uses the brokerage
        money for whichever gap remains larger -- proving the
        allocation is driven by minimizing remaining drift, not a fixed
        per-account percentage."""
        current = compute_current_allocation([
            holding(1, 1, market_value=10000, asset_class="us_large_cap"),
            holding(2, 1, market_value=0, asset_class="us_bonds"),
            holding(3, 1, market_value=0, asset_class="cash"),
        ])
        p = policy(target_us_large_cap_pct=40, target_us_mid_cap_pct=0, target_us_small_cap_pct=0,
                   target_us_bonds_pct=40, target_cash_pct=20)
        comparison = compare_to_target(current, p)
        # total=10000: large_cap target 4000 (over by 6000), bonds target
        # 4000 (under by 4000), cash target 2000 (under by 2000).
        result = recommend_multi_account_contribution_destination(comparison, [
            {"account_id": 1, "amount": 4000, "eligible_classes": ["us_bonds"]},  # 401k: bonds-only option
            {"account_id": 2, "amount": 2000, "eligible_classes": None},  # brokerage: open universe
        ])
        by_account = {a["account_id"]: a for a in result["actions"]}
        assert by_account[1]["asset_class"] == "us_bonds"
        assert by_account[1]["amount"] == 4000
        # Bonds gap is now fully closed by the 401k; the brokerage's
        # $2000 funds the next-largest remaining gap (cash, $2000).
        assert by_account[2]["asset_class"] == "cash"
        assert by_account[2]["amount"] == 2000
        assert result["unallocated"] == []
        assert result["remaining_drift"] == {}

    def test_pool_with_no_eligible_gap_left_unallocated(self):
        current = compute_current_allocation([holding(1, 1, market_value=100000, asset_class="us_large_cap")])
        p = policy(target_us_large_cap_pct=100, target_us_mid_cap_pct=0, target_us_small_cap_pct=0,
                   target_us_bonds_pct=0, target_cash_pct=0)
        comparison = compare_to_target(current, p)  # nothing underweight
        result = recommend_multi_account_contribution_destination(comparison, [
            {"account_id": 1, "amount": 5000, "eligible_classes": ["us_bonds"]},
        ])
        assert result["actions"] == []
        assert result["unallocated"] == [{"account_id": 1, "amount": 5000}]

    def test_does_not_merely_split_by_target_percentage(self):
        """Mutation-style check required by the brief: a naive
        percentage-based split would divide new money proportionally to
        each class's OWN target weight regardless of which pool can buy
        it and regardless of remaining gap size. This algorithm doesn't
        -- a bonds-only pool never receives a large-cap allocation even
        though large-cap has the bigger target percentage."""
        current = compute_current_allocation([
            holding(1, 1, market_value=0, asset_class="us_large_cap"),
            holding(2, 1, market_value=0, asset_class="us_bonds"),
        ])
        p = policy(target_us_large_cap_pct=80, target_us_mid_cap_pct=0, target_us_small_cap_pct=0,
                   target_us_bonds_pct=20, target_cash_pct=0)
        comparison = compare_to_target(current, p)
        result = recommend_multi_account_contribution_destination(comparison, [
            {"account_id": 1, "amount": 1000, "eligible_classes": ["us_bonds"]},
        ])
        assert all(a["asset_class"] == "us_bonds" for a in result["actions"])


class TestHsaCashThresholdPreserved:
    """Reference test #11: HSA cash threshold is preserved -- the
    household rebalance engine operates ONLY on classify_holdings'
    "household" bucket (see main.py's real call sites), and HSA
    holdings are routed to their own separate "hsa" bucket, never
    "household" -- so no matter how large an HSA cash balance is, the
    household idle-cash/rebalance step can never touch it to fund a
    household-side gap. This is what "the HSA cash threshold is
    preserved" means in this engine: the threshold is never even a
    candidate for redeployment because it's a different bucket
    entirely, not a threshold check the rebalance step could bypass."""

    def test_hsa_cash_never_enters_household_rebalance_actions(self):
        accs = [account(1, "taxable"), account(2, "hsa")]
        holdings = [
            holding(1, 1, security_name="Taxable Large Cap", market_value=60000, asset_class="us_large_cap"),
            holding(2, 2, security_name="HSA Cash Reserve", market_value=100000, asset_class="cash"),
        ]
        classified = classify_holdings(accs, holdings)
        assert classified["hsa"][0]["market_value"] == 100000
        assert all(h["id"] != 2 for h in classified["household"])

        # Even a policy with a large bonds underweight must never pull
        # from the HSA's cash bucket -- it's simply not in the
        # household-only input this function is ever called with.
        current = compute_current_allocation(classified["household"])
        p = policy(target_us_large_cap_pct=40, target_us_mid_cap_pct=0, target_us_small_cap_pct=0, target_us_bonds_pct=60, target_cash_pct=0)
        comparison = compare_to_target(current, p)
        result = recommend_rebalance_actions(classified["household"], current, comparison, p, pending_contribution=0)
        assert all(a.get("holding_id") != 2 for a in result["rebalance_actions"])
        idle_cash_actions = [a for a in result["rebalance_actions"] if a["action"] == "invest_idle_cash"]
        assert idle_cash_actions == []  # no cash at all in the household bucket to redeploy

    def test_hsa_allocation_reported_separately_from_household(self):
        accs = [account(1, "taxable"), account(2, "hsa")]
        holdings = [
            holding(1, 1, market_value=50000, asset_class="us_large_cap"),
            holding(2, 2, market_value=25000, asset_class="us_bonds"),
        ]
        classified = classify_holdings(accs, holdings)
        household_alloc = compute_current_allocation(classified["household"])
        hsa_alloc = compute_current_allocation(classified["hsa"])
        assert household_alloc["total"] == 50000
        assert hsa_alloc["total"] == 25000


class TestRecommendRebalanceActions:
    def test_reference_case_4_taxable_overweight_but_contribution_corrects_it_no_sale(self):
        """Reference test #4: taxable equity overweight but
        contributions can correct it -> no taxable sale."""
        accs = [account(1, "taxable")]
        household = [
            holding(1, 1, security_name="Taxable Large Cap", market_value=60000, asset_class="us_large_cap"),
            holding(2, 1, security_name="Taxable Bonds", market_value=20000, asset_class="us_bonds"),
            holding(3, 1, security_name="Taxable Cash", market_value=20000, asset_class="cash"),
        ]
        classified = classify_holdings(accs, household)["household"]
        current = compute_current_allocation(classified)
        p = policy(target_us_large_cap_pct=40, target_us_mid_cap_pct=0, target_us_small_cap_pct=0, target_us_bonds_pct=40, target_cash_pct=20)
        comparison = compare_to_target(current, p)
        # bonds underweight by 20000, exactly matching a 20000 contribution.
        result = recommend_rebalance_actions(classified, current, comparison, p, pending_contribution=20000)
        assert [a for a in result["rebalance_actions"] if a["action"] == "sell"] == []

    def test_reference_case_5_insufficient_contribution_uses_tax_advantaged_exchange_first(self):
        """Reference test #5: contributions insufficient -> recommend
        tax-advantaged exchange before any taxable sale."""
        accs = [account(1, "401k"), account(2, "taxable")]
        household = [
            holding(1, 1, security_name="401k Large Cap", market_value=30000, asset_class="us_large_cap"),
            holding(2, 2, security_name="Taxable Large Cap", market_value=30000, asset_class="us_large_cap", cost_basis=25000),
            holding(3, 1, security_name="401k Bonds", market_value=20000, asset_class="us_bonds"),
            holding(4, 1, security_name="401k Cash", market_value=20000, asset_class="cash"),
        ]
        classified = classify_holdings(accs, household)["household"]
        current = compute_current_allocation(classified)
        p = policy(target_us_large_cap_pct=40, target_us_mid_cap_pct=0, target_us_small_cap_pct=0, target_us_bonds_pct=40, target_cash_pct=20)
        comparison = compare_to_target(current, p)
        result = recommend_rebalance_actions(classified, current, comparison, p, pending_contribution=5000)
        sells = [a for a in result["rebalance_actions"] if a["action"] == "sell"]
        assert sells
        assert all(not a["is_taxable_sale"] for a in sells)  # 401k Large Cap alone covers the remaining need

    def test_reference_case_6_only_taxable_sale_can_address_concentration_shows_tax_warning(self):
        """Reference test #6."""
        accs = [account(1, "taxable")]
        household = [
            holding(1, 1, security_name="Concentrated Stock", market_value=60000, asset_class="us_large_cap", cost_basis=20000),
            holding(2, 1, security_name="Taxable Bonds", market_value=20000, asset_class="us_bonds"),
            holding(3, 1, security_name="Taxable Cash", market_value=20000, asset_class="cash"),
        ]
        classified = classify_holdings(accs, household)["household"]
        current = compute_current_allocation(classified)
        p = policy(target_us_large_cap_pct=40, target_us_mid_cap_pct=0, target_us_small_cap_pct=0, target_us_bonds_pct=40, target_cash_pct=20)
        comparison = compare_to_target(current, p)
        result = recommend_rebalance_actions(classified, current, comparison, p, pending_contribution=0)
        taxable_sells = [a for a in result["rebalance_actions"] if a["action"] == "sell" and a["is_taxable_sale"]]
        assert taxable_sells
        assert taxable_sells[0]["tax_warning"]["has_cost_basis"] is True
        assert taxable_sells[0]["tax_warning"]["estimated_gain"] > 0

    def test_reference_case_7_missing_basis_does_not_invent_tax_cost(self):
        """Reference test #7."""
        accs = [account(1, "taxable")]
        household = [
            holding(1, 1, security_name="No Basis Stock", market_value=60000, asset_class="us_large_cap", cost_basis=None),
            holding(2, 1, security_name="Taxable Bonds", market_value=20000, asset_class="us_bonds"),
            holding(3, 1, security_name="Taxable Cash", market_value=20000, asset_class="cash"),
        ]
        classified = classify_holdings(accs, household)["household"]
        current = compute_current_allocation(classified)
        p = policy(target_us_large_cap_pct=40, target_us_mid_cap_pct=0, target_us_small_cap_pct=0, target_us_bonds_pct=40, target_cash_pct=20)
        comparison = compare_to_target(current, p)
        result = recommend_rebalance_actions(classified, current, comparison, p, pending_contribution=0)
        taxable_sells = [a for a in result["rebalance_actions"] if a["action"] == "sell" and a["is_taxable_sale"]]
        assert taxable_sells
        assert taxable_sells[0]["tax_warning"]["has_cost_basis"] is False
        assert "estimated_gain" not in taxable_sells[0]["tax_warning"]

    def test_idle_cash_deployed_before_any_exchange_or_sale(self):
        """Rebalance order step 2: idle cash already in an investment
        account is deployed BEFORE any exchange/sale -- no tax
        consequence, own action type. Policy has NO cash target (0%),
        so the full $20,000 cash holding is genuinely idle -- none of
        it is protected as a deliberate reserve. $80,000 total:
        large_cap $60,000 (75%, target 60% -> $12,000 over), cash
        $20,000 (25%, target 0% -> $20,000 over, all idle), bonds $0
        (target 40% -> $32,000 under). Idle cash covers $20,000 of the
        $32,000 bond gap; the remaining $12,000 is funded by selling
        the exact large_cap excess."""
        accs = [account(1, "401k")]
        household = [
            holding(1, 1, security_name="401k Large Cap", market_value=60000, asset_class="us_large_cap"),
            holding(2, 1, security_name="401k Idle Cash", market_value=20000, asset_class="cash"),
        ]
        classified = classify_holdings(accs, household)["household"]
        current = compute_current_allocation(classified)
        p = policy(target_us_large_cap_pct=60, target_us_mid_cap_pct=0, target_us_small_cap_pct=0, target_us_bonds_pct=40, target_cash_pct=0)
        comparison = compare_to_target(current, p)
        result = recommend_rebalance_actions(classified, current, comparison, p, pending_contribution=0)
        idle_actions = [a for a in result["rebalance_actions"] if a["action"] == "invest_idle_cash"]
        assert idle_actions
        assert idle_actions[0]["is_taxable_sale"] is False
        assert idle_actions[0]["asset_class"] == "us_bonds"
        assert idle_actions[0]["amount"] == 20000
        sells = [a for a in result["rebalance_actions"] if a["action"] == "sell"]
        assert sells and sells[0]["amount"] == 12000

    def test_multi_exposure_holding_excluded_from_sell_candidates(self):
        """A target-date/balanced fund is never a sell candidate --
        "selling only the bond portion" of one security isn't a real
        transaction."""
        accs = [account(1, "taxable")]
        household = [
            holding(1, 1, security_name="Target Date Fund", market_value=80000,
                    exposures=[{"asset_class": "us_large_cap", "weight_pct": 100}]),
            holding(2, 1, security_name="Taxable Bonds", market_value=10000, asset_class="us_bonds"),
            holding(3, 1, security_name="Taxable Cash", market_value=10000, asset_class="cash"),
        ]
        classified = classify_holdings(accs, household)["household"]
        current = compute_current_allocation(classified)
        p = policy(target_us_large_cap_pct=40, target_us_mid_cap_pct=0, target_us_small_cap_pct=0, target_us_bonds_pct=40, target_cash_pct=20)
        comparison = compare_to_target(current, p)
        # This fund has a SINGLE exposure entry (100% one class), so it
        # should NOT be excluded -- confirms the single-entry case still
        # participates normally.
        result = recommend_rebalance_actions(classified, current, comparison, p, pending_contribution=0)
        sells = [a for a in result["rebalance_actions"] if a["action"] == "sell"]
        assert any(a["holding_id"] == 1 for a in sells)

        # Now make it genuinely multi-exposure -- must be excluded.
        household[0]["exposures"] = [{"asset_class": "us_large_cap", "weight_pct": 60}, {"asset_class": "us_bonds", "weight_pct": 40}]
        classified2 = classify_holdings(accs, household)["household"]
        current2 = compute_current_allocation(classified2)
        comparison2 = compare_to_target(current2, p)
        result2 = recommend_rebalance_actions(classified2, current2, comparison2, p, pending_contribution=0)
        sells2 = [a for a in result2["rebalance_actions"] if a["action"] == "sell"]
        assert not any(a["holding_id"] == 1 for a in sells2)

    def test_contribution_first_eliminates_need_for_sale(self):
        """$100,000 total, all round percentages (avoids any rounding
        noise from deviation_pct's own 2-decimal rounding): large_cap
        $50,000 (50%, target 40% -> $10,000 over), bonds $20,000 (20%,
        target 30% -> $10,000 under), cash $30,000 (30%, target 20% ->
        $10,000 over, but idle-cash deployment is capped at what's
        overweight so this doesn't interfere), mid/small-cap $0 each
        (target 5% each -> $5,000 under each). Total underweight need:
        10,000 (bonds) + 5,000 (mid) + 5,000 (small) = $20,000, exactly
        matching the contribution -- no sale needed."""
        accs = [account(1, "taxable")]
        household = [
            holding(1, 1, security_name="Large Cap", market_value=50000, asset_class="us_large_cap"),
            holding(2, 1, security_name="Bonds", market_value=20000, asset_class="us_bonds"),
            holding(3, 1, security_name="Cash", market_value=30000, asset_class="cash"),
        ]
        classified = classify_holdings(accs, household)["household"]
        current = compute_current_allocation(classified)
        comparison = compare_to_target(current, policy())
        result = recommend_rebalance_actions(classified, current, comparison, policy(), pending_contribution=20000)
        assert [a for a in result["rebalance_actions"] if a["action"] == "sell"] == []

    def test_exact_before_after_projected_allocation_math(self):
        accs = [account(1, "401k")]
        household = [
            holding(1, 1, security_name="401k Large Cap", market_value=70000, asset_class="us_large_cap"),
            holding(2, 1, security_name="401k Bonds", market_value=10000, asset_class="us_bonds"),
            holding(3, 1, security_name="401k Cash", market_value=20000, asset_class="cash"),
        ]
        classified = classify_holdings(accs, household)["household"]
        current = compute_current_allocation(classified)
        p = policy(target_us_large_cap_pct=50, target_us_mid_cap_pct=0, target_us_small_cap_pct=0, target_us_bonds_pct=30, target_cash_pct=20)
        comparison = compare_to_target(current, p)
        result = recommend_rebalance_actions(classified, current, comparison, p, pending_contribution=0)
        projected = result["projected_allocation"]
        assert projected["total"] == 100000
        assert projected["by_class"]["us_large_cap"] == 50000
        assert projected["by_class"]["us_bonds"] == 30000
        assert projected["by_class"]["cash"] == 20000


class TestFundQualityFlags:
    def _rest(self, n, each_value):
        return [holding(100 + i, 1, security_name=f"Rest {i}", market_value=each_value) for i in range(n)]

    def test_moderate_concentration_flagged(self):
        household = [holding(1, 1, security_name="Big Position", market_value=15000)] + self._rest(9, 85000 / 9)
        assert concentration_flags(household)[0]["severity"] == "moderate"

    def test_severe_concentration_flagged(self):
        household = [holding(1, 1, security_name="Huge Position", market_value=30000)] + self._rest(9, 70000 / 9)
        assert concentration_flags(household)[0]["severity"] == "severe"

    def test_below_threshold_not_flagged(self):
        household = [holding(1, 1, security_name="Small", market_value=5000)] + self._rest(10, 9500)
        assert concentration_flags(household) == []

    def test_high_expense_ratio_flagged_with_exact_dollar_fee(self):
        household = [holding(1, 1, security_name="Expensive Fund", market_value=50000, expense_ratio=0.0125)]
        assert expense_ratio_flags(household)[0]["annual_fee_dollars"] == 625.0

    def test_missing_expense_ratio_not_flagged(self):
        assert expense_ratio_flags([holding(1, 1, security_name="Unknown", market_value=50000, expense_ratio=None)]) == []

    def test_duplicate_exposure_across_accounts_flagged(self):
        household = [holding(1, 1, security_name="VTI", market_value=10000), holding(2, 2, security_name="VTI", market_value=20000)]
        flags = duplicate_exposure_flags(household)
        assert len(flags) == 1 and flags[0]["total_market_value"] == 30000

    def test_same_account_duplicate_name_not_flagged(self):
        household = [holding(1, 1, security_name="VTI", market_value=10000), holding(2, 1, security_name="VTI", market_value=5000)]
        assert duplicate_exposure_flags(household) == []

    def test_managed_target_date_funds_across_accounts_are_not_duplicate_exposure(self):
        household = [
            holding(1, 1, security_name="Target 2055", market_value=400, asset_class="unclassified",
                    management_mode="externally_managed", security_type="target_date_fund"),
            holding(2, 2, security_name="Target 2055", market_value=350, asset_class="unclassified",
                    management_mode="externally_managed", security_type="target_date_fund"),
        ]
        assert duplicate_exposure_flags(household) == []

    def test_unclassified_flagged(self):
        assert len(unclassified_flags([holding(1, 1, security_name="Mystery", market_value=8000, asset_class="unclassified")])) == 1

    def test_managed_target_date_fund_not_flagged_as_unclassified(self):
        household = [holding(
            1, 1, security_name="Target 2055", market_value=8000,
            asset_class="unclassified", management_mode="externally_managed",
            security_type="target_date_fund",
        )]
        assert unclassified_flags(household) == []

    def test_classified_not_flagged(self):
        assert unclassified_flags([holding(1, 1, security_name="Fund", market_value=1000, asset_class="us_large_cap")]) == []


class TestParseHoldingsCsv:
    HEADER = "account_id,ticker,security_name,shares,market_value,asset_class,expense_ratio,cost_basis,notes"

    def test_valid_row_parsed(self):
        csv_text = self.HEADER + "\n1,VTI,Vanguard Total Market,100,50000,us_large_cap,0.0003,45000,core\n"
        result = parse_holdings_csv(csv_text, {1})
        assert result["valid_count"] == 1
        assert result["rows"][0]["market_value"] == 50000

    def test_unknown_account_id_invalid(self):
        csv_text = self.HEADER + "\n999,VTI,Vanguard,,50000,us_large_cap,,,\n"
        assert parse_holdings_csv(csv_text, {1})["invalid_count"] == 1

    def test_missing_security_name_invalid(self):
        csv_text = self.HEADER + "\n1,VTI,,,50000,us_large_cap,,,\n"
        assert not parse_holdings_csv(csv_text, {1})["rows"][0]["valid"]

    def test_invalid_asset_class_preserved_for_review(self):
        csv_text = self.HEADER + "\n1,X,Bad Fund,,50000,crypto,,,\n"
        result = parse_holdings_csv(csv_text, {1})
        assert not result["rows"][0]["valid"]
        assert result["rows"][0]["asset_class"] == "crypto"

    def test_missing_required_column_rejects_whole_file(self):
        csv_text = "account_id,market_value\n1,50000\n"
        result = parse_holdings_csv(csv_text, {1})
        assert result["rows"] == []
        assert "security_name" in result["errors"][0]["message"]

    def test_asset_class_column_is_optional_for_a_value_only_refresh_csv(self):
        """Item 2: a statement export with no asset_class column at all
        (just refreshing shares/value) is a legitimate import -- whether
        a MISSING asset_class blocks a particular row depends on
        whether that row would create a brand-new holding, which only
        main.py's preview endpoint (aware of existing holdings) can
        decide. The parser itself never rejects the row or the file."""
        csv_text = "account_id,ticker,security_name,shares,market_value\n1,VTI,Vanguard Total Market,100,50000\n"
        result = parse_holdings_csv(csv_text, {1})
        assert result["valid_count"] == 1
        assert result["rows"][0]["asset_class"] is None

    def test_value_date_column_is_optional_and_validated_when_present(self):
        csv_text = self.HEADER + ",value_date\n1,VTI,Vanguard,100,50000,us_large_cap,,,,2026-09-01\n"
        result = parse_holdings_csv(csv_text, {1})
        assert result["rows"][0]["value_date"] == "2026-09-01"

    def test_malformed_value_date_is_flagged(self):
        csv_text = self.HEADER + ",value_date\n1,VTI,Vanguard,100,50000,us_large_cap,,,,not-a-date\n"
        result = parse_holdings_csv(csv_text, {1})
        assert not result["rows"][0]["valid"]


def mix_option(id, option_name="Fund", ticker=None, asset_class="us_large_cap", expense_ratio=None, exposures=None,
               available_for_new_contributions=True, available_for_exchange=True):
    return {"id": id, "option_name": option_name, "ticker": ticker, "asset_class": asset_class,
            "expense_ratio": expense_ratio, "exposures": exposures,
            "available_for_new_contributions": available_for_new_contributions,
            "available_for_exchange": available_for_exchange}


class TestProposeAccountOptionMix:
    """"Which mix best implements my household policy?" (reference tests
    #14/#15/#17)."""

    def test_reference_case_15_lower_cost_index_preferred(self):
        """Two similar index options for the same asset class -- the
        lower-cost one is selected, and the other appears as an
        alternative considered, not silently dropped."""
        # Deliberately alphabetically REVERSE of cost order (the cheaper
        # fund sorts later by name) so a tie-break-by-name bug can't
        # accidentally pass this test for the wrong reason.
        opts = [
            mix_option(1, "Z-Series S&P 500 Index", expense_ratio=0.0003, asset_class="us_large_cap"),
            mix_option(2, "A-Series S&P 500 Index", expense_ratio=0.0045, asset_class="us_large_cap"),
        ]
        result = propose_account_option_mix(opts, {"us_large_cap": 100})
        assert len(result["mix"]) == 1
        assert result["mix"][0]["option_name"] == "Z-Series S&P 500 Index"
        assert "A-Series S&P 500 Index" in " ".join(result["alternatives_considered"]["us_large_cap"])

    def test_reference_case_17_mix_totals_exactly_100(self):
        opts = [
            mix_option(1, "US Stock Index", expense_ratio=0.0003, asset_class="us_large_cap"),
            mix_option(2, "Bond Index", expense_ratio=0.0005, asset_class="us_bonds"),
            mix_option(3, "International Index", expense_ratio=0.0008, asset_class="international_developed"),
        ]
        result = propose_account_option_mix(opts, {"us_large_cap": 50, "us_bonds": 30, "international_developed": 20})
        assert sum(m["pct"] for m in result["mix"]) == 100
        assert result["unavailable_classes"] == []

    def test_unavailable_class_reported_not_silently_dropped(self):
        opts = [mix_option(1, "US Stock Index", expense_ratio=0.0003, asset_class="us_large_cap")]
        result = propose_account_option_mix(opts, {"us_large_cap": 60, "us_bonds": 40})
        assert result["unavailable_classes"] == ["us_bonds"]
        # The covered portion (us_large_cap) still sums to exactly 100% of what COULD be covered.
        assert sum(m["pct"] for m in result["mix"]) == 100

    def test_target_date_fund_used_via_look_through_when_no_single_class_option(self):
        """No pure bond option exists -- a target-date fund's own
        recorded multi-asset exposures cover it via look-through
        instead of forcing a wrong single classification (reference
        test #16's option-side counterpart)."""
        opts = [
            mix_option(1, "Target Date 2050", expense_ratio=0.0012,
                   exposures=[{"asset_class": "us_large_cap", "weight_pct": 60}, {"asset_class": "us_bonds", "weight_pct": 40}]),
        ]
        result = propose_account_option_mix(opts, {"us_bonds": 100})
        assert len(result["mix"]) == 1
        assert result["mix"][0]["option_name"] == "Target Date 2050"
        assert "look-through" in result["mix"][0]["reason"]

    def test_single_class_option_preferred_over_multi_exposure_for_same_class(self):
        opts = [
            mix_option(1, "Pure Bond Index", expense_ratio=0.002, asset_class="us_bonds"),
            mix_option(2, "Target Date 2050", expense_ratio=0.0005,
                   exposures=[{"asset_class": "us_large_cap", "weight_pct": 60}, {"asset_class": "us_bonds", "weight_pct": 40}]),
        ]
        # Even though the target-date fund is CHEAPER, a purer
        # single-class option is preferred for a single-class target.
        result = propose_account_option_mix(opts, {"us_bonds": 100})
        assert result["mix"][0]["option_name"] == "Pure Bond Index"

    def test_no_eligible_options_returns_empty_mix_with_full_unavailable_list(self):
        result = propose_account_option_mix([], {"us_large_cap": 100})
        assert result["mix"] == []
        assert result["unavailable_classes"] == ["us_large_cap"]

    def test_external_review_repro_balanced_fund_plus_pure_bond_solves_exactly(self):
        """External review finding #3 (2026-09-12, commit 4812d84): the
        prior implementation assigned each selected option's weight as
        target[c]*exposure[c] independently per class, which double-
        counts/under-counts whenever one option covers more than one
        target class. Exact repro: 50/50 stock/bond target, a 60/40
        balanced fund, and a pure bond fund -- the prior (wrong) code
        produced 37.5%/62.5%, which actually delivers 22.5% stock /
        77.5% bonds, not 50/50. The correct feasible mix is ~83.3%
        balanced / ~16.7% bonds (0.8333*0.6=0.5 stock exactly;
        0.8333*0.4+0.1667=0.5 bonds exactly)."""
        opts = [
            mix_option(1, "Balanced 60/40", ticker="BAL", asset_class="us_large_cap", expense_ratio=0.001,
                   exposures=[{"asset_class": "us_large_cap", "weight_pct": 60}, {"asset_class": "us_bonds", "weight_pct": 40}]),
            mix_option(2, "Pure Bond Fund", ticker="BND", asset_class="us_bonds", expense_ratio=0.001),
        ]
        result = propose_account_option_mix(opts, {"us_large_cap": 50, "us_bonds": 50})
        by_name = {m["option_name"]: m["pct"] for m in result["mix"]}
        assert by_name["Balanced 60/40"] == pytest.approx(83.33, abs=0.1)
        assert by_name["Pure Bond Fund"] == pytest.approx(16.67, abs=0.1)
        # Verify the resulting mix actually reproduces the 50/50 target
        # (not just that the percentages look plausible).
        w_balanced = by_name["Balanced 60/40"] / 100
        w_bond = by_name["Pure Bond Fund"] / 100
        implied_stock = w_balanced * 0.6
        implied_bonds = w_balanced * 0.4 + w_bond * 1.0
        assert implied_stock == pytest.approx(0.5, abs=0.01)
        assert implied_bonds == pytest.approx(0.5, abs=0.01)

    def test_never_ranks_by_a_performance_field(self):
        """Guard against ever adding a performance-based sort -- the
        function signature and its options never take/require a
        'return' or 'performance' field."""
        opts = [mix_option(1, "Fund", expense_ratio=0.001, asset_class="us_large_cap")]
        result = propose_account_option_mix(opts, {"us_large_cap": 100})
        assert "performance" not in str(result).lower()
        assert "outperform" not in str(result).lower()


class TestBlendedExpectedReturn:
    def test_exact_weighted_average(self):
        assert blended_expected_return({"us_large_cap": 60, "us_bonds": 40}) == pytest.approx(0.072, abs=1e-3)

    def test_unclassified_excluded_from_both_sides(self):
        assert blended_expected_return({"us_large_cap": 50, "unclassified": 50}) == blended_expected_return({"us_large_cap": 100})

    def test_entirely_unclassified_returns_none(self):
        assert blended_expected_return({"unclassified": 100}) is None

    def test_empty_returns_none(self):
        assert blended_expected_return({}) is None


class TestPortfolioCoachFinish:
    def test_rebalance_buy_names_same_account_option(self):
        accounts = [account(1, "401k", balance=100000)]
        household = classify_holdings(accounts, [
            holding(1, 1, security_name="Stock Fund", market_value=80000, asset_class="us_large_cap"),
            holding(2, 1, security_name="Bond Fund", market_value=20000, asset_class="us_bonds"),
        ])["household"]
        current = compute_current_allocation(household)
        p = policy(target_us_large_cap_pct=50, target_us_mid_cap_pct=0, target_us_small_cap_pct=0,
                   target_us_bonds_pct=50, target_cash_pct=0)
        result = recommend_rebalance_actions(
            household, current, compare_to_target(current, p), p,
            options_by_account={1: [option(10, 1, option_name="Low Cost Bond", ticker="BND",
                                                    asset_class="us_bonds", available_for_exchange=True)]},
            account_names={1: "Workplace 401k"},
        )
        buy = next(a for a in result["rebalance_actions"] if a["action"] == "buy")
        assert buy["account_id"] == 1
        assert buy["holding_name"] == "Low Cost Bond"
        assert buy["destination"] == {"account_id": 1, "account_name": "Workplace 401k",
                                      "option_id": 10, "option_name": "Low Cost Bond", "ticker": "BND"}

    def test_rebalance_does_not_sell_without_same_account_destination(self):
        accounts = [account(1, "401k", balance=100000)]
        household = classify_holdings(accounts, [holding(1, 1, market_value=100000, asset_class="us_large_cap")])["household"]
        current = compute_current_allocation(household)
        p = policy(target_us_large_cap_pct=50, target_us_mid_cap_pct=0, target_us_small_cap_pct=0,
                   target_us_bonds_pct=50, target_cash_pct=0)
        result = recommend_rebalance_actions(household, current, compare_to_target(current, p), p,
                                             options_by_account={1: []})
        assert result["rebalance_actions"] == []

    def test_policy_exclusions_remove_only_named_records(self):
        rows = [holding(1, 10), holding(2, 10), holding(3, 11)]
        assert [h["id"] for h in policy_included_holdings(rows, {
            "excluded_accounts": [11], "excluded_holdings": [2]
        })] == [1]

    def test_excluded_account_and_account_constraint_block_destinations(self):
        options = {1: [option(10, 1, option_name="Bond Index", asset_class="us_bonds")],
                   2: [option(20, 2, option_name="Other Bond", asset_class="us_bonds")]}
        actions = [{"asset_class": "us_bonds", "amount": 1000, "reason": "underweight"}]
        policy_row = {
            "excluded_accounts": [1],
            "account_constraints": [{"account_id": 2, "allowed_asset_classes": ["us_large_cap"]}],
        }
        assert resolve_new_money_destinations(actions, options, policy_row)[0]["destination"] is None

    def test_policy_concentration_limit_and_exception(self):
        rows = [holding(1, 1, market_value=60000, ticker="EMP"), holding(2, 1, market_value=40000, ticker="INDEX")]
        assert concentration_flags(rows, threshold_pct=50, severe_threshold_pct=50)[0]["holding_id"] == 1
        assert concentration_flags(rows, threshold_pct=50, severe_threshold_pct=50,
                                   policy={"employer_stock_exceptions": [{"ticker": "EMP"}]}) == []

    def test_all_bond_mix_has_less_volatility_than_all_stock(self):
        assert blended_portfolio_volatility({"us_bonds": 100}) < blended_portfolio_volatility({"us_large_cap": 100})


class TestBlendedExpenseRatio:
    def test_exact_weighted_fee(self):
        household = [holding(1, 1, market_value=60000, expense_ratio=0.0005), holding(2, 1, market_value=40000, expense_ratio=0.002)]
        result = blended_expense_ratio(household)
        assert result["blended_expense_ratio_pct"] == 0.11
        assert result["annual_fee_dollars"] == 110.0

    def test_no_data_returns_none(self):
        assert blended_expense_ratio([holding(1, 1, market_value=50000, expense_ratio=None)]) is None


class TestTieredFeeDollars:
    def test_balance_under_first_ceiling_pays_the_first_tier_rate_only(self):
        assert _tiered_fee_dollars(300000, ((500_000, 0.012),)) == pytest.approx(3600)

    def test_balance_above_the_last_ceiling_extends_the_last_rate(self):
        # $600k on a single-tier (500k, 1.2%) schedule: 1.2% on the
        # first 500k, then the SAME 1.2% (the last/only tier's rate)
        # on the remaining 100k -- extending, not a cliff to $0.
        assert _tiered_fee_dollars(600000, ((500_000, 0.012),)) == pytest.approx(7200)

    def test_real_default_schedule_at_3_million(self):
        # 500k @ 1.20% + 1,500k @ 1.00% + 1,000k @ 0.85%
        # = 6000 + 15000 + 8500 = 29500
        assert _tiered_fee_dollars(3_000_000, DEFAULT_AUM_FEE_SCHEDULE) == pytest.approx(29500)

    def test_real_default_schedule_top_tier_extends_past_100_million(self):
        # Every tier up to 100M, plus 0.25% on the remainder above it.
        below_100m = _tiered_fee_dollars(100_000_000, DEFAULT_AUM_FEE_SCHEDULE)
        assert _tiered_fee_dollars(110_000_000, DEFAULT_AUM_FEE_SCHEDULE) == pytest.approx(below_100m + 10_000_000 * 0.0025)

    def test_marginal_not_cliff_across_multiple_tiers(self):
        schedule = ((500_000, 0.012), (1_000_000, 0.010), (float("inf"), 0.008))
        # 500k @ 1.2% + 400k @ 1.0% = 6000 + 4000 = 10000
        assert _tiered_fee_dollars(900000, schedule) == pytest.approx(10000)

    def test_zero_balance_is_zero_fee(self):
        assert _tiered_fee_dollars(0, ((500_000, 0.012),)) == 0.0


class TestAumFeeOpportunityCost:
    def test_no_holdings_returns_none(self):
        assert aum_fee_opportunity_cost([]) is None

    def test_zero_balance_returns_none(self):
        assert aum_fee_opportunity_cost([holding(1, 1, market_value=0, expense_ratio=0.0005)]) is None

    def test_opportunity_cost_is_positive_and_grows_with_a_higher_fee_schedule(self):
        household = [holding(1, 1, market_value=500000, expense_ratio=0.0005)]
        low = aum_fee_opportunity_cost(household, years=20, fee_schedule=((500_000, 0.005),))
        high = aum_fee_opportunity_cost(household, years=20, fee_schedule=((500_000, 0.01),))
        assert low["lifetime_opportunity_cost"] > 0
        assert high["lifetime_opportunity_cost"] > low["lifetime_opportunity_cost"]

    def test_first_year_fee_matches_the_tiered_schedule(self):
        result = aum_fee_opportunity_cost([holding(1, 1, market_value=1_000_000, expense_ratio=0.0)],
                                           fee_schedule=((500_000, 0.012),))
        # 500k @ 1.2% + 500k (extends the last tier) @ 1.2% = 12000
        assert result["first_year_aum_fee_dollars"] == 12000

    def test_only_the_first_tier_applies_below_its_ceiling(self):
        result = aum_fee_opportunity_cost([holding(1, 1, market_value=300000, expense_ratio=0.0)],
                                           fee_schedule=((500_000, 0.012),))
        assert result["first_year_aum_fee_dollars"] == 3600
        assert result["effective_aum_fee_pct_this_year"] == pytest.approx(1.2, abs=0.01)

    def test_longer_horizon_compounds_to_a_larger_opportunity_cost(self):
        household = [holding(1, 1, market_value=500000, expense_ratio=0.0004)]
        short = aum_fee_opportunity_cost(household, years=5)
        long = aum_fee_opportunity_cost(household, years=30)
        assert long["lifetime_opportunity_cost"] > short["lifetime_opportunity_cost"]

    def test_falls_back_to_zero_diy_expense_ratio_when_no_holdings_are_rated(self):
        result = aum_fee_opportunity_cost([holding(1, 1, market_value=500000, expense_ratio=None)], years=10)
        assert result is not None
        assert result["diy_expense_ratio_pct"] == 0.0

    def test_zero_years_returns_none(self):
        assert aum_fee_opportunity_cost([holding(1, 1, market_value=500000, expense_ratio=0.001)], years=0) is None

    def test_fee_schedule_echoed_back_with_null_ceiling_for_infinity(self):
        result = aum_fee_opportunity_cost([holding(1, 1, market_value=100000, expense_ratio=0.0)],
                                           fee_schedule=((500_000, 0.012), (float("inf"), 0.01)))
        assert result["fee_schedule"] == [{"ceiling": 500000, "rate_pct": 1.2}, {"ceiling": None, "rate_pct": 1.0}]


class TestAccountInvestmentOptionEligibility:
    """Closed-menu vs. open-universe account behavior (reference tests
    #8, #9, #10, #13)."""

    def test_closed_menu_types_cover_401k_hsa_529_trust(self):
        assert CLOSED_MENU_TYPES == {"traditional_401k", "roth_401k", "hsa", "529", "trust", "trump_account"}
        for t in CLOSED_MENU_TYPES:
            assert is_closed_menu_account(t)

    def test_open_universe_types_not_closed_menu(self):
        for t in OPEN_UNIVERSE_TYPES:
            assert not is_closed_menu_account(t)

    def test_option_mix_honors_recorded_minimum_and_maximum_allocations(self):
        result = propose_account_option_mix([
            option(1, 1, option_name="Stock", asset_class="us_large_cap", minimum_allocation_pct=40, maximum_allocation_pct=60),
            option(2, 1, option_name="Bond", asset_class="us_bonds", minimum_allocation_pct=40, maximum_allocation_pct=60),
        ], {"us_large_cap": 90, "us_bonds": 10})
        by_name = {row["option_name"]: row["pct"] for row in result["mix"]}
        assert result["allocation_constraints_feasible"] is True
        assert by_name == {"Stock": 60.0, "Bond": 40.0}

    def test_option_mix_reports_infeasible_recorded_allocation_caps(self):
        result = propose_account_option_mix([
            option(1, 1, option_name="Stock", asset_class="us_large_cap", maximum_allocation_pct=30),
            option(2, 1, option_name="Bond", asset_class="us_bonds", maximum_allocation_pct=30),
        ], {"us_large_cap": 50, "us_bonds": 50})
        assert result["allocation_constraints_feasible"] is False

    def test_option_mix_redistributes_excess_across_multiple_options(self):
        """Three options where clipping the first option to its cap leaves
        a shortfall that must be shared across the other two headroom
        options -- exercises the bounds solver's iterative redistribution,
        not just a single two-option clip."""
        result = propose_account_option_mix([
            option(1, 1, option_name="Stock", asset_class="us_large_cap", maximum_allocation_pct=50),
            option(2, 1, option_name="Bond", asset_class="us_bonds"),
            option(3, 1, option_name="Intl", asset_class="international_developed"),
        ], {"us_large_cap": 80, "us_bonds": 10, "international_developed": 10})
        assert result["allocation_constraints_feasible"] is True
        by_name = {row["option_name"]: row["pct"] for row in result["mix"]}
        assert by_name["Stock"] == 50.0
        assert round(by_name["Bond"] + by_name["Intl"], 2) == 50.0
        # The uncapped options split the 30-point shortfall proportionally
        # to their own headroom (both unbounded here, so evenly).
        assert by_name["Bond"] == by_name["Intl"]


    def test_reference_case_8_same_fund_available_in_one_account_not_another(self):
        """A fund recorded as available in account 1 does not become
        available in account 2 just because it exists somewhere."""
        acct1_options = [option(1, 1, option_name="Low-Cost Bond Index", available_for_new_contributions=True)]
        acct2_options = []  # same fund never recorded for account 2
        assert eligible_options_for_account(acct1_options)
        assert eligible_options_for_account(acct2_options) == []

    def test_reference_case_9_closed_menu_never_receives_unavailable_option(self):
        """A closed-menu account (401k) must never be offered an option
        that isn't recorded as available for new contributions in that
        SAME account, even if the option row exists (e.g. it was closed
        to new money by the plan)."""
        opts = [option(1, 1, option_name="Legacy Fund (closed to new money)", available_for_new_contributions=False)]
        assert is_closed_menu_account("traditional_401k")
        assert eligible_options_for_account(opts) == []
        assert not is_option_actionable(opts[0])

    def test_reference_case_10_open_universe_requires_recorded_availability(self):
        """An open-universe account (e.g. a Roth IRA) may search
        broadly, but a candidate found via ticker search alone --
        never recorded as an account_investment_options row for THIS
        account -- is not actionable. is_option_actionable(None)
        models "found via search, not yet confirmed available.\""""
        assert not is_closed_menu_account("roth_ira")
        search_candidate_not_yet_recorded = None
        assert not is_option_actionable(search_candidate_not_yet_recorded)
        recorded_and_confirmed = option(1, 5, option_name="Total Market Index", available_for_new_contributions=True)
        assert is_option_actionable(recorded_and_confirmed)

    def test_reference_case_13_no_ticker_collective_trust_classified_and_recommended(self):
        """A 401(k) collective investment trust has no public ticker but
        can still be recorded (name + asset class only) and is fully
        eligible -- ticker is optional, never required."""
        opts = [option(1, 1, option_name="Stable Value Collective Trust", ticker=None,
                        asset_class="us_bonds", available_for_new_contributions=True)]
        assert opts[0]["ticker"] is None
        assert eligible_options_for_account(opts) == opts
        assert is_option_actionable(opts[0])

    def test_reference_case_14_custodial_holdings_excluded_from_household_allocation(self):
        """Custodial/529 assets never correct the parents' retirement
        allocation -- classify_holdings routes them to their own
        "child_specific" bucket, never "household," so
        compute_current_allocation over the household bucket is
        unaffected no matter how large the child account is."""
        accs = [account(1, "taxable"), account(2, "custodial")]
        household_only = [holding(1, 1, market_value=50000, asset_class="us_large_cap")]
        with_custodial = household_only + [holding(2, 2, market_value=500000, asset_class="us_bonds")]
        classified_without = classify_holdings(accs, household_only)
        classified_with = classify_holdings(accs, with_custodial)
        assert compute_current_allocation(classified_without["household"]) == compute_current_allocation(classified_with["household"])
        assert classified_with["child_specific"][0]["market_value"] == 500000

    def test_exchange_eligibility_is_a_separate_flag_from_new_contributions(self):
        opts = [option(1, 1, available_for_new_contributions=False, available_for_exchange=True)]
        assert eligible_options_for_account(opts, for_new_contribution=True) == []
        assert eligible_options_for_account(opts, for_new_contribution=False) == opts
        assert not is_option_actionable(opts[0], for_new_contribution=True)
        assert is_option_actionable(opts[0], for_new_contribution=False)


class TestClassifyLotTerm:
    def test_long_term_lot_beyond_one_year(self):
        assert classify_lot_term("2020-01-01", as_of_date="2024-01-15") == "long_term"

    def test_short_term_lot_within_one_year(self):
        assert classify_lot_term("2024-06-01", as_of_date="2024-08-01") == "short_term"

    def test_missing_acquired_date_is_unknown(self):
        assert classify_lot_term(None, as_of_date="2024-08-01") == "unknown"

    def test_unparseable_acquired_date_is_unknown(self):
        assert classify_lot_term("not-a-date", as_of_date="2024-08-01") == "unknown"

    def test_acquired_after_reference_date_is_unknown(self):
        assert classify_lot_term("2024-09-01", as_of_date="2024-08-01") == "unknown"


class TestEvaluateTaxLots:
    def test_long_term_loss_lot_is_a_review_candidate(self):
        h = holding(1, 1, market_value=8000, shares=100)
        h["as_of_date"] = "2024-08-01"
        lots = [lot(1, 1, "2020-01-01", shares=100, cost_basis=10000)]
        evaluations = evaluate_tax_lots(h, lots)
        assert len(evaluations) == 1
        e = evaluations[0]
        assert e["term"] == "long_term"
        assert e["current_value"] == 8000.0
        assert e["gain_loss"] == -2000.0
        assert is_lot_loss_candidate(e) is True

    def test_short_term_loss_lot_is_labeled_short_term(self):
        h = holding(1, 1, market_value=8000, shares=100)
        h["as_of_date"] = "2024-08-01"
        lots = [lot(1, 1, "2024-06-01", shares=100, cost_basis=10000)]
        e = evaluate_tax_lots(h, lots)[0]
        assert e["term"] == "short_term"
        assert is_lot_loss_candidate(e) is True

    def test_profitable_lot_is_not_a_loss_candidate(self):
        h = holding(1, 1, market_value=12000, shares=100)
        h["as_of_date"] = "2024-08-01"
        lots = [lot(1, 1, "2020-01-01", shares=100, cost_basis=10000)]
        e = evaluate_tax_lots(h, lots)[0]
        assert e["gain_loss"] == 2000.0
        assert is_lot_loss_candidate(e) is False

    def test_missing_holding_shares_produces_a_limitation_not_a_fake_number(self):
        h = holding(1, 1, market_value=8000, shares=None)
        h["as_of_date"] = "2024-08-01"
        lots = [lot(1, 1, "2020-01-01", shares=100, cost_basis=10000)]
        e = evaluate_tax_lots(h, lots)[0]
        assert e["limitation"] is not None
        assert e["current_value"] is None
        assert e["gain_loss"] is None
        assert is_lot_loss_candidate(e) is False

    def test_missing_holding_market_value_produces_a_limitation(self):
        h = holding(1, 1, market_value=None, shares=100)
        h["market_value"] = None
        lots = [lot(1, 1, "2020-01-01", shares=100, cost_basis=10000)]
        e = evaluate_tax_lots(h, lots)[0]
        assert e["limitation"] is not None
        assert e["current_value"] is None

    def test_missing_lot_shares_or_cost_basis_produces_a_limitation(self):
        h = holding(1, 1, market_value=8000, shares=100)
        lots = [lot(1, 1, "2020-01-01", shares=None, cost_basis=10000),
                lot(2, 1, "2020-01-01", shares=100, cost_basis=None)]
        evaluations = evaluate_tax_lots(h, lots)
        assert all(e["limitation"] is not None and e["current_value"] is None for e in evaluations)

    def test_below_threshold_loss_is_not_a_candidate(self):
        h = holding(1, 1, market_value=9990, shares=100)
        h["as_of_date"] = "2024-08-01"
        lots = [lot(1, 1, "2020-01-01", shares=100, cost_basis=10000)]
        e = evaluate_tax_lots(h, lots)[0]
        # A $10 loss on $10,000 (0.1%) is below the default 1% threshold.
        assert is_lot_loss_candidate(e) is False

    def test_a_loss_with_no_percent_available_is_still_a_candidate(self):
        # gain_loss_pct is None whenever cost_basis is falsy (0) --
        # is_lot_loss_candidate must still flag a real dollar loss rather
        # than requiring a percentage it cannot compute.
        e = {"limitation": None, "gain_loss": -5.0, "gain_loss_pct": None}
        assert is_lot_loss_candidate(e) is True


class TestDetectWashSaleConflicts:
    def test_matching_recent_purchase_is_flagged(self):
        household_lots = [
            {"lot_id": 1, "ticker_or_name": "VTI", "acquired_date": "2024-08-05", "account_id": 2, "account_name": "Brokerage 2"},
        ]
        conflicts = detect_wash_sale_conflicts("VTI", exclude_lot_id=99, household_lots=household_lots, potential_sale_date="2024-08-15")
        assert len(conflicts) == 1

    def test_purchase_outside_window_is_not_flagged(self):
        household_lots = [
            {"lot_id": 1, "ticker_or_name": "VTI", "acquired_date": "2024-01-01", "account_id": 2, "account_name": "Brokerage 2"},
        ]
        conflicts = detect_wash_sale_conflicts("VTI", exclude_lot_id=99, household_lots=household_lots, potential_sale_date="2024-08-15")
        assert conflicts == []

    def test_different_ticker_is_not_flagged(self):
        household_lots = [
            {"lot_id": 1, "ticker_or_name": "VOO", "acquired_date": "2024-08-05", "account_id": 2, "account_name": "Brokerage 2"},
        ]
        conflicts = detect_wash_sale_conflicts("VTI", exclude_lot_id=99, household_lots=household_lots, potential_sale_date="2024-08-15")
        assert conflicts == []

    def test_the_lot_being_reviewed_never_flags_itself(self):
        household_lots = [
            {"lot_id": 1, "ticker_or_name": "VTI", "acquired_date": "2024-08-05", "account_id": 2, "account_name": "Brokerage 2"},
        ]
        conflicts = detect_wash_sale_conflicts("VTI", exclude_lot_id=1, household_lots=household_lots, potential_sale_date="2024-08-15")
        assert conflicts == []

    def test_no_ticker_or_name_returns_no_conflicts(self):
        assert detect_wash_sale_conflicts(None, exclude_lot_id=1, household_lots=[{"lot_id": 2, "ticker_or_name": "VTI", "acquired_date": "2024-08-05"}], potential_sale_date="2024-08-15") == []
        assert detect_wash_sale_conflicts("", exclude_lot_id=1, household_lots=[{"lot_id": 2, "ticker_or_name": "VTI", "acquired_date": "2024-08-05"}], potential_sale_date="2024-08-15") == []

    def test_a_household_lot_with_an_unparseable_acquired_date_is_skipped(self):
        household_lots = [
            {"lot_id": 2, "ticker_or_name": "VTI", "acquired_date": "not-a-date", "account_id": 2, "account_name": "Other"},
        ]
        conflicts = detect_wash_sale_conflicts("VTI", exclude_lot_id=1, household_lots=household_lots, potential_sale_date="2024-08-15")
        assert conflicts == []
