"""
Portfolio holdings and allocation — pure calculation module
(codex/portfolio-coach-recommendations).

Decision support only. Nothing here places a trade, connects to a
brokerage, or presents a recommendation as guaranteed or fiduciary
advice.

Deliberately independent of the existing allocation_engine.py
(account-level stock_allocation_pct guess, still used by the Net Worth
page's own allocation/fee/concentration cards — untouched by this
branch). When real holdings exist for an account, THIS module's
per-holding asset_class data is authoritative for that account;
allocation_engine.py's account-level guess is never consulted here.
"""
from typing import Dict, List, Optional, Set
import csv
import io
from datetime import date, datetime

# ── Account-type model ──────────────────────────────────────────────────
# Deliberately separate from net_worth_engine.VALID_ACCOUNT_TYPES / the
# existing `accounts.account_type` column — see db.py's
# init_portfolio_coach_tables() docstring for the full rationale.
PORTFOLIO_ACCOUNT_TYPES = frozenset({
    "brokerage", "traditional_401k", "roth_401k", "traditional_ira",
    "roth_ira", "hsa", "529", "custodial", "checking", "savings",
    "trust", "trump_account", "other",
})

# Legacy accounts.account_type -> this module's own enum. Lossy in one
# direction: a single legacy "401k" account_type covers BOTH traditional
# and Roth 401k dollars, split only by a HOUSEHOLD-WIDE percentage
# (planning_inputs.pretax_401k_pct) that projection_engine.py/
# simulation_engine.py already use for retirement-withdrawal math —
# there is no per-account distinction to derive from. Defaults every
# plain "401k" row to "traditional_401k" (the majority case), NOT a
# guess masquerading as certainty — a household with a genuine separate
# Roth 401k account sets portfolio_account_type="roth_401k" explicitly
# via the override column.
_LEGACY_TO_PORTFOLIO_TYPE = {
    "taxable":   "brokerage",
    "401k":      "traditional_401k",
    "ira":       "traditional_ira",
    "roth_ira":  "roth_ira",
    "hsa":       "hsa",
    "529":       "529",
    "custodial": "custodial",
    "trump_account": "trump_account",
    "checking":  "checking",
    "savings":   "savings",
}


def resolve_portfolio_account_type(account: Dict) -> str:
    """account.portfolio_account_type override if explicitly set, else
    derived from the legacy account_type, else "other" (real_estate/
    business/insurance/daf/debt/an unrecognized legacy type, or no
    account_type at all — every one of these BLOCKS recommendations for
    that account per the brief, exactly like a missing type would)."""
    override = account.get("portfolio_account_type")
    if override:
        return override
    return _LEGACY_TO_PORTFOLIO_TYPE.get(account.get("account_type"), "other")


TAXABLE_GAIN_TYPES    = {"brokerage"}
PRETAX_RMD_TYPES      = {"traditional_401k", "traditional_ira"}
ROTH_TYPES            = {"roth_401k", "roth_ira"}
HSA_TYPES             = {"hsa"}
CHILD_SPECIFIC_TYPES  = {"529", "custodial", "trump_account"}
LIQUIDITY_TYPES       = {"checking", "savings"}
REVIEW_REQUIRED_TYPES = {"trust"}
BLOCKED_TYPES         = {"other"}

# Household allocation includes every type EXCEPT the three carve-outs
# the brief calls out explicitly (HSA reported separately, 529/
# custodial excluded as child-specific, checking/savings excluded as a
# liquidity reserve). "other"/unresolvable is excluded via
# is_allocation_blocked below, not this set, since trust IS eligible
# (flagged for review, not excluded).
HOUSEHOLD_ALLOCATION_TYPES = PORTFOLIO_ACCOUNT_TYPES - HSA_TYPES - CHILD_SPECIFIC_TYPES - LIQUIDITY_TYPES - BLOCKED_TYPES

# A kid can own ANY portfolio_account_type (most commonly roth_ira or
# custodial, but nothing stops a 529 or even a brokerage from being
# titled to a kid) — CHILD_SPECIFIC_TYPES alone under-catches, since it
# only covers the two types that are *inherently* child accounts. A
# kid-owned roth_ira/brokerage/etc. must still never land in
# `household` or be offered as an asset-location destination for a
# parent's holding (audit finding, 2026-09-14, P1). Duplicated from
# projection_engine.py/net_worth_engine.py/allocation_engine.py's
# identical is_kid_owner rather than imported, matching this module's
# existing "deliberately independent" convention (see module docstring).
KID_OWNER_PREFIX = "kid_"


def is_kid_owner(owner) -> bool:
    return bool(owner) and owner.startswith(KID_OWNER_PREFIX)


def is_allocation_blocked(portfolio_type: str) -> bool:
    """"other" or an unresolvable type blocks recommendations for that
    account until it's classified — per the brief verbatim."""
    return portfolio_type not in PORTFOLIO_ACCOUNT_TYPES or portfolio_type in BLOCKED_TYPES


# ── Closed-menu vs. open-universe accounts ───────────────────────────────
# General account-specific model, NOT a 401(k)-only fund-menu model — the
# same account_investment_options table/logic covers every account type.
# Closed-menu: the Coach may recommend only options explicitly recorded
# as available for that specific account (401(k)/Roth 401(k), many HSAs,
# many 529 plans, certain employer/trust plans — collective trusts and
# age-based/static 529 portfolios routinely have no public ticker at
# all, so "recorded" never requires a ticker, only a name + asset class).
# Open-universe: the Coach may search for candidates (traditional/Roth
# IRA, taxable brokerage, many custodial accounts), but a candidate is
# never presented as ACTIONABLE until it is confirmed available at the
# account's own institution — which, in this schema, means it has been
# recorded as an account_investment_options row for that account. Search
# results alone never make a recommendation actionable in either case.
CLOSED_MENU_TYPES   = {"traditional_401k", "roth_401k", "hsa", "529", "trust", "trump_account"}
OPEN_UNIVERSE_TYPES  = {"traditional_ira", "roth_ira", "brokerage", "custodial"}


def is_closed_menu_account(portfolio_type: str, investment_menu_mode: str = "auto") -> bool:
    """True for account types whose investable universe is limited to
    what the plan itself offers (see CLOSED_MENU_TYPES docstring above).
    An HSA/529/trust not otherwise flagged closed is treated as
    open-universe by default -- a household can override this per
    account via account.account_constraints if a specific plan is
    actually closed-menu, but no such override exists in this schema
    yet, so the type-level default is what's used."""
    if investment_menu_mode == "restricted":
        return True
    if investment_menu_mode == "open":
        return False
    return portfolio_type in CLOSED_MENU_TYPES


def eligible_options_for_account(options: List[Dict], *, for_new_contribution: bool = True) -> List[Dict]:
    """Filters `options` (this account's OWN account_investment_options
    rows only -- never another account's) down to ones actually
    receivable right now. Pass for_new_contribution=False to filter for
    exchange-eligibility instead of new-contribution-eligibility."""
    flag = "available_for_new_contributions" if for_new_contribution else "available_for_exchange"
    return [o for o in options if o.get(flag)]


def is_option_actionable(option: Optional[Dict], *, for_new_contribution: bool = True) -> bool:
    """A candidate is presentable as an ACTIONABLE recommendation only
    once it is recorded as an available option for the specific
    account in question -- true for both closed-menu and open-universe
    accounts. The distinction between the two is upstream of this
    check: a closed-menu account is never offered a candidate that
    isn't already recorded here; an open-universe account MAY be
    offered a ticker-search candidate as a tentative suggestion, but
    that suggestion must still pass this same check (i.e. get recorded
    as an account_investment_options row, confirming availability at
    the account's institution) before it is shown as actionable rather
    than exploratory."""
    if not option:
        return False
    flag = "available_for_new_contributions" if for_new_contribution else "available_for_exchange"
    return bool(option.get(flag))


# 11 asset classes -- superseded per the controlling product
# clarification (2026-09-12): US stock split into large/mid/small-cap,
# international split into developed/emerging, bonds split into US/
# international. An earlier internal draft used a coarser 8-class model
# (us_large_cap/us_mid_small_cap/international_stock/bonds/...); this
# is the one the engine and every policy/recommendation now uses.
ASSET_CLASSES = (
    "us_large_cap", "us_mid_cap", "us_small_cap",
    "international_developed", "emerging_markets",
    "us_bonds", "international_bonds",
    "cash", "real_estate", "alternatives", "unclassified",
)


# ── Reconciliation ───────────────────────────────────────────────────────

def reconcile_account_holdings(account: Dict, account_holdings: List[Dict]) -> Dict:
    """Compares an account's own balance against the sum of its
    holdings' market_value. Never invents missing holdings data — a
    mismatch is an explicit unclassified remainder (positive: holdings
    under-total the account; negative: over-total, e.g. stale data
    after a withdrawal) plus a warning."""
    account_balance = account.get("balance", 0) or 0
    holdings_total = sum(h.get("market_value", 0) or 0 for h in account_holdings)
    remainder = round(account_balance - holdings_total, 2)
    RECONCILIATION_TOLERANCE = 1.0
    has_warning = abs(remainder) > RECONCILIATION_TOLERANCE
    return {
        "account_id": account.get("id"),
        "account_balance": round(account_balance, 2),
        "holdings_total": round(holdings_total, 2),
        "unreconciled_remainder": remainder,
        "has_warning": has_warning,
        "warning": (
            f"Holdings total ${holdings_total:,.0f} does not match the account balance "
            f"${account_balance:,.0f} -- ${remainder:,.0f} is shown as an unclassified remainder "
            f"rather than assumed." if has_warning else None
        ),
    }


# ── Classification ───────────────────────────────────────────────────────

def classify_holdings(accounts: List[Dict], holdings: List[Dict]) -> Dict:
    """Groups every holding by its parent account's resolved portfolio
    account type into the behavior buckets the brief defines. Returns
    holdings augmented with `_portfolio_account_type`/`_account` (new
    dicts, originals untouched). Holdings inside 529/custodial accounts,
    or inside ANY account owned by a kid (roth_ira, brokerage, etc. —
    see is_kid_owner), retain their child owner (via
    `_account["owner"]`) and never land in `household`."""
    accounts_by_id = {a["id"]: a for a in accounts}
    household, hsa, child_specific, liquidity, blocked, review_required = [], [], [], [], [], []
    for h in holdings:
        account = accounts_by_id.get(h.get("account_id"))
        if account is None:
            blocked.append({**h, "_portfolio_account_type": None, "_account": None})
            continue
        ptype = resolve_portfolio_account_type(account)
        enriched = {**h, "_portfolio_account_type": ptype, "_account": account}
        if is_allocation_blocked(ptype):
            blocked.append(enriched)
        elif ptype in HSA_TYPES:
            hsa.append(enriched)
        elif ptype in CHILD_SPECIFIC_TYPES or is_kid_owner(account.get("owner")):
            child_specific.append(enriched)
        elif ptype in LIQUIDITY_TYPES:
            liquidity.append(enriched)
        else:
            household.append(enriched)
            if ptype in REVIEW_REQUIRED_TYPES:
                review_required.append(enriched)
    return {
        "household": household, "hsa": hsa, "child_specific": child_specific,
        "liquidity": liquidity, "blocked": blocked, "review_required": review_required,
    }


def policy_included_holdings(holdings: List[Dict], policy: Optional[Dict]) -> List[Dict]:
    """Remove only holdings/accounts the household explicitly excluded
    from its investment policy. The records remain stored and visible in
    Setup; they simply do not drive allocation or Coach actions."""
    if not policy:
        return list(holdings)
    excluded_accounts = set(policy.get("excluded_accounts") or [])
    excluded_holdings = set(policy.get("excluded_holdings") or [])
    return [h for h in holdings if h.get("account_id") not in excluded_accounts and h.get("id") not in excluded_holdings]


def holding_has_policy_exception(holding: Dict, policy: Optional[Dict]) -> bool:
    """Match employer-stock/legacy exceptions using explicit identifiers.
    Exceptions keep the position in allocation totals but prevent an
    automatic concentration or sell recommendation."""
    if holding.get("management_mode") == "externally_managed":
        return True
    for exception in ((policy or {}).get("employer_stock_exceptions") or []) + ((policy or {}).get("legacy_holding_exceptions") or []):
        if exception.get("holding_id") is not None and exception["holding_id"] == holding.get("id"):
            return True
        if exception.get("account_id") is not None and exception["account_id"] == holding.get("account_id"):
            return True
        ticker = (exception.get("ticker") or "").strip().upper()
        if ticker and ticker == (holding.get("ticker") or "").strip().upper():
            return True
    return False


# ── Current allocation ───────────────────────────────────────────────────

def holding_exposure_weights(holding: Dict) -> Dict[str, float]:
    """Fractional (sums to 1.0) asset-class exposure for a single
    holding. A multi-asset holding (a target-date/balanced fund with
    reliable component weights) carries its own `exposures` list --
    [{"asset_class": ..., "weight_pct": ...}, ...] -- normalized here
    to sum to exactly 1.0 (rounding-safe: any residual goes to the
    largest-weight entry) rather than trusting the caller's own
    percentages to already sum to 100. A holding with no `exposures` at
    all falls back to its single `asset_class` field at 100% -- the
    single-asset case is just exposures=[{asset_class, 100}], so every
    existing single-class holding/test is unaffected. Per the brief:
    "must not be forced into one category when reliable component
    weights are available" -- this is the mechanism that satisfies it."""
    exposures = holding.get("exposures")
    if not exposures:
        asset_class = holding.get("asset_class") or "unclassified"
        if asset_class not in ASSET_CLASSES:
            asset_class = "unclassified"
        return {asset_class: 1.0}
    raw = {}
    for e in exposures:
        ac = e.get("asset_class") or "unclassified"
        if ac not in ASSET_CLASSES:
            ac = "unclassified"
        raw[ac] = raw.get(ac, 0.0) + (e.get("weight_pct", 0) or 0)
    total_weight = sum(raw.values())
    if total_weight <= 0:
        return {"unclassified": 1.0}
    normalized = {ac: w / total_weight for ac, w in raw.items()}
    # Rounding-safe: force the exact sum to 1.0 by adjusting the
    # largest-weight entry with whatever residual float error remains,
    # so compute_current_allocation's own total never silently drifts.
    residual = 1.0 - sum(normalized.values())
    if residual and normalized:
        largest = max(normalized, key=normalized.get)
        normalized[largest] += residual
    return normalized


def compute_current_allocation(classified_holdings: List[Dict]) -> Dict:
    """Current dollar/percentage allocation by asset class, using each
    holding's own (possibly multi-class) exposure weights -- see
    holding_exposure_weights(). An unclassified/unrecognized asset_class
    is counted in its own "unclassified" bucket, never dropped or
    guessed into a real class."""
    by_class = {c: 0.0 for c in ASSET_CLASSES}
    total = 0.0
    for h in classified_holdings:
        value = h.get("market_value", 0) or 0
        for asset_class, weight in holding_exposure_weights(h).items():
            by_class[asset_class] += value * weight
        total += value
    pct_by_class = {c: (round(v / total * 100, 2) if total > 0 else 0.0) for c, v in by_class.items()}
    return {"total": round(total, 2), "by_class": {c: round(v, 2) for c, v in by_class.items()}, "pct_by_class": pct_by_class}


# ── Policy comparison ─────────────────────────────────────────────────────

POLICY_TARGET_FIELD_TO_ASSET_CLASS = {
    "target_us_large_cap_pct":           "us_large_cap",
    "target_us_mid_cap_pct":             "us_mid_cap",
    "target_us_small_cap_pct":           "us_small_cap",
    "target_international_developed_pct": "international_developed",
    "target_emerging_markets_pct":       "emerging_markets",
    "target_us_bonds_pct":               "us_bonds",
    "target_international_bonds_pct":    "international_bonds",
    "target_cash_pct":                   "cash",
    "target_real_estate_pct":            "real_estate",
    "target_alternatives_pct":           "alternatives",
}


def policy_targets_by_class(policy: Dict) -> Dict[str, float]:
    targets = {c: 0.0 for c in ASSET_CLASSES}
    for field, asset_class in POLICY_TARGET_FIELD_TO_ASSET_CLASS.items():
        targets[asset_class] = policy.get(field, 0) or 0
    return targets


# Coarse stock/bond/cash/real-estate/alternatives rollup of the 10
# fine-grained per-asset-class policy targets above, for display contexts
# (PDF report, task descriptions) that want one summary line rather than a
# 10-row table. Not used anywhere allocation math actually happens -- those
# paths use policy_targets_by_class/compare_to_target at full granularity.
_STOCK_CLASSES = {"us_large_cap", "us_mid_cap", "us_small_cap", "international_developed", "emerging_markets"}
_BOND_CLASSES = {"us_bonds", "international_bonds"}

def policy_coarse_summary(policy: Optional[Dict]) -> Optional[Dict[str, float]]:
    """Returns {"stock_pct", "bonds_pct", "cash_pct", "real_estate_pct",
    "alternatives_pct"} rounded to whole percent, or None if no policy is
    configured (callers should show a "no target set" state, never a
    fabricated default)."""
    if not policy:
        return None
    targets = policy_targets_by_class(policy)
    return {
        "stock_pct":        round(sum(targets[c] for c in _STOCK_CLASSES)),
        "bonds_pct":        round(sum(targets[c] for c in _BOND_CLASSES)),
        "cash_pct":         round(targets["cash"]),
        "real_estate_pct":  round(targets["real_estate"]),
        "alternatives_pct": round(targets["alternatives"]),
    }


def compare_to_target(current_allocation: Dict, policy: Dict) -> Dict:
    """Current vs. target, drift-band-aware. deviation_pct is signed:
    positive = overweight, negative = underweight."""
    targets = policy_targets_by_class(policy)
    drift_band = policy.get("drift_band_pct", 5) or 5
    total = current_allocation["total"]
    deviations = {}
    for asset_class in ASSET_CLASSES:
        current_pct = current_allocation["pct_by_class"].get(asset_class, 0.0)
        target_pct = targets.get(asset_class, 0.0)
        deviation_pct = round(current_pct - target_pct, 2)
        # Display percentages are rounded; never use them to size trades.
        deviation_dollars = round(current_allocation['by_class'].get(asset_class, 0.0)
                                  - target_pct / 100 * total, 2)
        deviations[asset_class] = {
            "current_pct": current_pct, "target_pct": round(target_pct, 2),
            "deviation_pct": deviation_pct, "deviation_dollars": deviation_dollars,
            "within_drift_band": abs(deviation_pct) <= drift_band,
        }
    return {"drift_band_pct": drift_band, "by_class": deviations,
            "any_outside_band": any(not d["within_drift_band"] for d in deviations.values())}


# ── Contribution-first destination ───────────────────────────────────────

def recommend_contribution_destination(comparison: Dict, contribution_amount: float) -> List[Dict]:
    """New money goes exclusively to the most-underweight classes first,
    up to each one's own dollar gap — never an already-at-or-above-
    target class."""
    if contribution_amount <= 0:
        return []
    underweight = [
        (asset_class, -d["deviation_dollars"])
        for asset_class, d in comparison["by_class"].items()
        if d["deviation_dollars"] < 0 and asset_class != "unclassified"
    ]
    underweight.sort(key=lambda pair: pair[1], reverse=True)
    remaining = contribution_amount
    actions = []
    for asset_class, gap in underweight:
        if remaining <= 0:
            break
        amount = min(remaining, gap)
        if amount <= 0:
            continue
        actions.append({
            "asset_class": asset_class, "amount": round(amount, 2),
            "reason": f"Underweight by ${gap:,.0f} against target -- directing new contributions here closes the gap without selling anything.",
        })
        remaining -= amount
    if remaining > 0.01 and actions:
        actions.append({
            "asset_class": None, "amount": round(remaining, 2),
            "reason": "Every underweight asset class is now fully funded to target -- the remainder has no drift to correct.",
        })
    elif not actions:
        actions.append({
            "asset_class": None, "amount": round(contribution_amount, 2),
            "reason": "No asset class is currently underweight -- this contribution doesn't need to be targeted for rebalancing purposes.",
        })
    return actions


def _constraint_for_account(policy: Optional[Dict], account_id: int) -> Dict:
    for constraint in (policy or {}).get("account_constraints", []) or []:
        if constraint.get("account_id") == account_id:
            return constraint
    return {}


def account_allows_asset_class(account_id: int, asset_class: str, policy: Optional[Dict]) -> bool:
    """Whether the saved policy permits this asset class in an account.

    This intentionally does not infer that an account *offers* the class;
    callers that select a fund must also check its recorded menu. Keeping the
    policy half of that decision here lets contribution, rebalance, and
    tax-location review flows apply the same exclusions and account rules.
    """
    if account_id in set((policy or {}).get("excluded_accounts") or []):
        return False
    constraint = _constraint_for_account(policy, account_id)
    allowed = constraint.get("allowed_asset_classes")
    excluded = constraint.get("excluded_asset_classes") or []
    return (allowed is None or asset_class in allowed) and asset_class not in excluded


def option_allowed_by_policy(option: Dict, account_id: int, asset_class: str,
                             policy: Optional[Dict], amount: Optional[float] = None) -> bool:
    """Apply the policy and option limits that can be evaluated without
    inventing account eligibility or a post-trade balance."""
    if not account_allows_asset_class(account_id, asset_class, policy):
        return False
    if amount is not None and option.get("minimum_investment") is not None and amount < option["minimum_investment"]:
        return False
    return True


def choose_account_option(options: List[Dict], asset_class: str, *, for_new_contribution: bool,
                          account_id: int, policy: Optional[Dict] = None,
                          amount: Optional[float] = None) -> Optional[Dict]:
    """Return a recorded option that implements a single-class dollar action.

    A balanced fund cannot implement "$1,000 of bonds" with a $1,000 buy.
    Multi-class funds remain supported by propose_account_option_mix, which
    solves against their complete exposure vectors instead.
    """
    candidates = []
    for opt in eligible_options_for_account(options, for_new_contribution=for_new_contribution):
        weights = holding_exposure_weights(opt)
        if len(weights) != 1 or asset_class not in weights or not option_allowed_by_policy(opt, account_id, asset_class, policy, amount):
            continue
        er = opt.get("expense_ratio")
        candidates.append((0 if len(weights) == 1 else 1,
                           er if er is not None else float("inf"),
                           opt.get("option_name") or "", opt))
    return sorted(candidates, key=lambda x: x[:3])[0][3] if candidates else None


def resolve_new_money_destinations(contribution_actions: List[Dict], options_by_account: Dict[int, List[Dict]],
                                   policy: Optional[Dict] = None) -> List[Dict]:
    """External review finding #1 (2026-09-12, commit 4812d84):
    recommend_contribution_destination's own output stops at "$X ->
    an asset class" -- never an eligible account or fund, even though
    account_investment_options already exists. This attaches an actual
    destination to each of that function's actions by searching across
    EVERY household account's own account_investment_options rows,
    restricted to ones RECORDED as available_for_new_contributions
    (never a candidate merely found via ticker search -- see
    is_option_actionable's own docstring for why).

    Only single-asset-class options can implement these per-class dollar
    actions. Among those, use the lowest expense_ratio (unknown fee sorts
    last), then option_name for determinism. Multi-exposure funds require
    the separate account mix solver.

    `options_by_account`: {account_id: [account_investment_options
    rows]} for every household account -- not just one.

    Each action gets a `destination` key: {"account_id", "option_id",
    "option_name", "ticker"} when an eligible option exists anywhere,
    or None when it doesn't -- an unresolvable asset class is reported
    explicitly, NEVER silently assigned to an arbitrary account or
    left implying any account will do."""
    def sort_key(opt, is_single):
        er = opt.get("expense_ratio")
        return (0 if is_single else 1, er if er is not None else float("inf"), opt.get("option_name") or "")

    resolved = []
    for action in contribution_actions:
        asset_class = action.get("asset_class")
        if not asset_class:
            resolved.append({**action, "destination": None})
            continue
        candidates = []
        for account_id, options in options_by_account.items():
            opt = choose_account_option(options, asset_class, for_new_contribution=True,
                                        account_id=account_id, policy=policy, amount=action.get("amount"))
            if opt:
                candidates.append((account_id, opt, len(holding_exposure_weights(opt)) == 1))
        if not candidates:
            resolved.append({**action, "destination": None})
            continue
        account_id, opt, is_single = sorted(candidates, key=lambda c: sort_key(c[1], c[2]))[0]
        resolved.append({**action, "destination": {
            "account_id": account_id, "option_id": opt.get("id"), "option_name": opt.get("option_name"),
            "ticker": opt.get("ticker"), "is_single_class": is_single,
        }})
    return resolved


def recommend_multi_account_contribution_destination(comparison: Dict, account_pools: List[Dict]) -> Dict:
    """The brief's three new-money workflows (a specific account, several
    accounts' contributions this period, a household cash lump sum split
    across eligible accounts) collapse to the same shape here: one or
    more independent (account, dollars, eligible classes) pools to
    allocate. "Calculate the allocation of new money that minimizes
    remaining household drift. Do not merely allocate new money
    according to target percentages" -- this is NOT a fixed-percentage
    split. Each round, greedily funds whichever (pool, asset class) pair
    represents the LARGEST remaining household gap that pool is actually
    eligible to buy, repeating until every pool is exhausted or every
    gap is closed. A pool with eligible_classes=None may fund any
    underweight class (an open-universe account with no closed-menu
    restriction modeled); a pool with an explicit list is constrained to
    it (e.g. a 401(k) whose only underweight-covering option is bonds).

    account_pools: [{"account_id":, "amount":, "eligible_classes": [...] or None}]

    Returns {"actions": [...], "unallocated": [...], "remaining_drift": {...}}
    -- unallocated pools/remaining_drift are surfaced explicitly, never
    silently dropped, when a pool's eligible classes can't fully use its
    own dollars (e.g. every gap it can address is already closed)."""
    remaining_gap = {
        asset_class: -d["deviation_dollars"]
        for asset_class, d in comparison["by_class"].items()
        if d["deviation_dollars"] < 0 and asset_class != "unclassified"
    }
    pools = [
        {"account_id": p["account_id"], "remaining": p.get("amount", 0) or 0, "eligible_classes": p.get("eligible_classes")}
        for p in account_pools if (p.get("amount", 0) or 0) > 0
    ]
    actions = []
    while True:
        best = None  # (gap, pool, asset_class)
        for pool in pools:
            if pool["remaining"] <= 0.01:
                continue
            eligible = pool["eligible_classes"]
            for asset_class, gap in remaining_gap.items():
                if gap <= 0.01:
                    continue
                if eligible is not None and asset_class not in eligible:
                    continue
                if best is None or gap > best[0]:
                    best = (gap, pool, asset_class)
        if best is None:
            break
        gap, pool, asset_class = best
        amount = min(pool["remaining"], gap)
        actions.append({
            "account_id": pool["account_id"], "asset_class": asset_class, "amount": round(amount, 2),
            "reason": (
                f"Largest remaining household underweight ({asset_class.replace('_', ' ')}) this account's "
                f"contribution can actually fund -- minimizes remaining household drift rather than following a "
                f"fixed percentage split."
            ),
        })
        pool["remaining"] -= amount
        remaining_gap[asset_class] -= amount
    unallocated = [{"account_id": p["account_id"], "amount": round(p["remaining"], 2)} for p in pools if p["remaining"] > 0.01]
    return {
        "actions": actions,
        "unallocated": unallocated,
        "remaining_drift": {c: round(v, 2) for c, v in remaining_gap.items() if v > 0.01},
    }


# ── Fund/option comparison ("which mix best implements my policy?") ──────

def propose_account_option_mix(options: List[Dict], target_weights_by_class: Dict[str, float]) -> Dict:
    """"Given the investments available in this account, which mix best
    implements my household allocation with reasonable fees and limited
    overlap?"

    `options` must already be the ELIGIBLE options for this specific
    account (see eligible_options_for_account -- this function never
    searches beyond what's passed in, and never assumes a candidate not
    recorded here is actually available). `target_weights_by_class` is
    an asset-class -> weight dict the caller wants implemented in this
    account (may be the full household policy, or just this account's
    own share of a missing exposure).

    Selection order per class: prefer a SINGLE-asset-class option
    (purer, easier to reason about) over a multi-exposure one; among
    options tying on that, the lowest expense_ratio wins (None/unknown
    sorts last -- an unknown fee is never assumed cheap), then
    option_name for determinism. A class with no single-class candidate
    falls back to the best available multi-exposure (target-date/
    balanced-fund) option that covers it via look-through, never by
    forcing that fund into one category.

    The proposed mix's percentages are normalized over only the classes
    that COULD be covered by an available option, and always sum to
    exactly 100% of that coverable total (rounding residual assigned to
    the largest single entry) -- never diluted by classes this account
    simply has no option for. Classes with no candidate at all are
    reported separately in `unavailable_classes`, never silently
    dropped, so the caller can flag that another account may need to
    hold that exposure instead.

    Never ranks by recent performance and never claims a fund will
    outperform -- selection is cost/purity/coverage only.  When an
    option records a minimum/maximum allocation, those bounds apply to
    this proposed account mix; an infeasible set of bounds is surfaced,
    never worked around by silently breaking a recorded constraint."""
    target = {c: w for c, w in target_weights_by_class.items() if w and w > 0 and c != "unclassified"}
    if not target or not options:
        return {"mix": [], "unavailable_classes": sorted(target.keys()), "alternatives_considered": {}}

    def sort_key(opt, is_single):
        er = opt.get("expense_ratio")
        return (0 if is_single else 1, er if er is not None else float("inf"), opt.get("option_name") or "")

    candidates_by_class: Dict[str, List[Dict]] = {c: [] for c in target}
    for opt in options:
        weights = holding_exposure_weights(opt)
        is_single = len(weights) == 1
        for asset_class in weights:
            if asset_class in candidates_by_class:
                candidates_by_class[asset_class].append((opt, is_single, weights))

    unavailable_classes = []
    selected_by_option_id: Dict[int, Dict] = {}
    alternatives_considered: Dict[str, List[str]] = {}
    for asset_class in sorted(target, key=lambda c: -target[c]):
        pool = candidates_by_class.get(asset_class, [])
        if not pool:
            unavailable_classes.append(asset_class)
            continue
        pool_sorted = sorted(pool, key=lambda triple: sort_key(triple[0], triple[1]))
        chosen_opt, chosen_is_single, chosen_weights = pool_sorted[0]
        others = [p[0] for p in pool_sorted[1:]]
        if others:
            alternatives_considered[asset_class] = [
                f"{o.get('option_name')} (expense ratio {o.get('expense_ratio')}) -- higher cost or a diluted (multi-exposure) match"
                for o in others
            ]
        oid = chosen_opt.get("id") or id(chosen_opt)
        if oid not in selected_by_option_id:
            selected_by_option_id[oid] = {
                "option_id": chosen_opt.get("id"), "option_name": chosen_opt.get("option_name"),
                "ticker": chosen_opt.get("ticker"), "expense_ratio": chosen_opt.get("expense_ratio"),
                "minimum_allocation_pct": chosen_opt.get("minimum_allocation_pct"),
                "maximum_allocation_pct": chosen_opt.get("maximum_allocation_pct"),
                "asset_classes_covered": [], "is_single_class": chosen_is_single, "exposures": chosen_weights,
            }
        selected_by_option_id[oid]["asset_classes_covered"].append(asset_class)

    covered_classes = [c for c in target if c not in unavailable_classes]
    covered_target_total = sum(target[c] for c in covered_classes)
    mix = []
    if covered_target_total > 0 and selected_by_option_id:
        # Normalize the target over only the coverable classes, THEN
        # solve for the portfolio weights that best reproduce that
        # sub-target using the selected options' OWN FULL exposure
        # vectors -- not a naive target[c]*exposure[c] sum, which
        # double-counts/under-counts whenever a multi-exposure option
        # covers more than one target class at once (external review
        # finding #3, 2026-09-12, commit 4812d84: this exact bug
        # produced 22.5%/77.5% stock/bond exposure for a 50/50 target
        # using a 60/40 balanced fund + a pure bond fund, instead of the
        # correct ~83.3%/16.7% mix that actually reproduces 50/50).
        entries = list(selected_by_option_id.values())
        class_list = sorted(covered_classes)
        target_vec = [target[c] / covered_target_total for c in class_list]
        weights = _solve_option_mix_weights([e["exposures"] for e in entries], class_list, target_vec)
        weights, bounds_feasible = _apply_option_allocation_bounds(entries, weights)
        for entry, w in zip(entries, weights):
            if w <= 1e-6:
                continue
            covered_desc = ', '.join(c.replace('_', ' ') for c in entry['asset_classes_covered'])
            reason = (
                f"Lowest-cost eligible option covering {covered_desc}"
                if entry["is_single_class"]
                else f"Covers {covered_desc} via look-through of its own recorded exposures"
            )
            mix.append({
                "option_id": entry["option_id"], "option_name": entry["option_name"], "ticker": entry["ticker"],
                "expense_ratio": entry["expense_ratio"], "asset_classes_covered": entry["asset_classes_covered"],
                "pct": round(w * 100, 2), "reason": reason,
            })
        residual = round(100 - sum(m["pct"] for m in mix), 2)
        if residual and mix:
            largest = max(mix, key=lambda m: m["pct"])
            largest["pct"] = round(largest["pct"] + residual, 2)
    return {
        "mix": sorted(mix, key=lambda m: -m["pct"]),
        "unavailable_classes": sorted(unavailable_classes),
        "alternatives_considered": alternatives_considered,
        "allocation_constraints_feasible": bounds_feasible if covered_target_total > 0 and selected_by_option_id else True,
    }


def _apply_option_allocation_bounds(entries: List[Dict], weights: List[float]):
    """Project a proposed option mix onto its recorded allocation bounds.

    This is deliberately a small bounded-simplex adjustment, not a new
    portfolio optimiser: it preserves the shared mix solver's output as
    closely as possible while honoring explicit option limits.  Returning
    ``False`` means the recorded limits cannot fill a complete account
    mix (for example two options capped at 30% each).
    """
    lower = [max(0.0, (entry.get("minimum_allocation_pct") or 0) / 100) for entry in entries]
    upper = [min(1.0, (entry.get("maximum_allocation_pct") if entry.get("maximum_allocation_pct") is not None else 100) / 100) for entry in entries]
    if sum(lower) > 1.0 + 1e-9 or sum(upper) < 1.0 - 1e-9:
        return weights, False
    result = [min(max(weight, low), high) for weight, low, high in zip(weights, lower, upper)]
    for _ in range(len(result) * 3):
        delta = 1.0 - sum(result)
        if abs(delta) <= 1e-9:
            return result, True
        candidates = [i for i in range(len(result)) if (upper[i] - result[i] > 1e-9 if delta > 0 else result[i] - lower[i] > 1e-9)]
        if not candidates:
            return result, False
        capacity = sum((upper[i] - result[i]) if delta > 0 else (result[i] - lower[i]) for i in candidates)
        amount = min(abs(delta), capacity)
        for i in candidates:
            share = ((upper[i] - result[i]) if delta > 0 else (result[i] - lower[i])) / capacity
            result[i] += amount * share if delta > 0 else -amount * share
    return result, abs(1.0 - sum(result)) <= 1e-7


def _gaussian_solve(matrix: List[List[float]], vector: List[float]) -> Optional[List[float]]:
    """Solves a square linear system via Gaussian elimination with
    partial pivoting. Returns None if the matrix is singular (caller
    falls back to an equal split -- see _solve_option_mix_weights)."""
    n = len(matrix)
    if n == 0:
        return []
    aug = [row[:] + [vector[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot_row][col]) < 1e-10:
            return None
        aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        pivot_val = aug[col][col]
        aug[col] = [x / pivot_val for x in aug[col]]
        for r in range(n):
            if r != col:
                factor = aug[r][col]
                if factor:
                    aug[r] = [aug[r][c] - factor * aug[col][c] for c in range(n + 1)]
    return [aug[i][n] for i in range(n)]


def _solve_option_mix_weights(option_exposures: List[Dict[str, float]], class_list: List[str],
                               target_vec: List[float]) -> List[float]:
    """Finds portfolio weights w (one per option, sum to 1, each >= 0)
    that minimize squared error to `target_vec` across `class_list`,
    given each option's own exposure vector -- a proper (small) active-
    set constrained least-squares solve, not a per-class independent
    approximation. Correctly reproduces an EXACT feasible mix when one
    exists (e.g. a 60/40 balanced fund + a pure bond fund hitting a
    50/50 stock/bond target needs ~83.3%/16.7%, not a naive 37.5%/62.5%
    that actually delivers 22.5%/77.5% -- external review finding #3).

    Pure Python (no numpy/scipy dependency) -- the option/class counts
    here are always small (a handful of investment options across up to
    11 asset classes), so plain Gaussian elimination is more than fast
    enough."""
    n = len(option_exposures)
    if n == 0:
        return []
    if n == 1:
        return [1.0]

    def exposure_column(i):
        return [option_exposures[i].get(c, 0.0) for c in class_list]

    active = list(range(n))
    while True:
        k = len(active)
        if k == 1:
            solved = {active[0]: 1.0}
        else:
            pivot = active[-1]
            free = active[:-1]
            pivot_col = exposure_column(pivot)
            b_cols = [[exposure_column(i)[m] - pivot_col[m] for m in range(len(class_list))] for i in free]
            target_prime = [target_vec[m] - pivot_col[m] for m in range(len(class_list))]
            kk = len(free)
            btb = [[sum(b_cols[i][m] * b_cols[j][m] for m in range(len(class_list))) for j in range(kk)] for i in range(kk)]
            btt = [sum(b_cols[i][m] * target_prime[m] for m in range(len(class_list))) for i in range(kk)]
            x = _gaussian_solve(btb, btt)
            if x is None:
                x = [1.0 / k] * kk  # singular system (e.g. duplicate exposure vectors) -- equal split fallback
            solved = {free[i]: x[i] for i in range(kk)}
            solved[pivot] = 1.0 - sum(x)
        most_negative_idx, most_negative_val = None, -1e-9
        for idx, val in solved.items():
            if val < most_negative_val:
                most_negative_idx, most_negative_val = idx, val
        if most_negative_idx is None:
            break
        active = [i for i in active if i != most_negative_idx]
        if not active:
            solved = {}
            break
    weights = [0.0] * n
    for idx, val in solved.items():
        weights[idx] = max(0.0, val)
    return weights


# ── Rebalance actions ─────────────────────────────────────────────────────

def estimate_taxable_gain_warning(holding: Dict, sell_amount: float) -> Optional[Dict]:
    """A taxable sale's tax impact can only be ESTIMATED when cost_basis
    is known -- missing cost basis is flagged explicitly, never assumed
    to be zero or equal to market value."""
    cost_basis = holding.get("cost_basis")
    market_value = holding.get("market_value", 0) or 0
    if cost_basis is None:
        return {
            "has_cost_basis": False,
            "message": "Cost basis is not on file for this holding -- the taxable gain/loss on this sale cannot be estimated. Set cost basis before relying on any tax figure here.",
        }
    gain_fraction = 0.0 if market_value <= 0 else max(0.0, (market_value - cost_basis) / market_value)
    estimated_gain = round(sell_amount * gain_fraction, 2)
    return {
        "has_cost_basis": True, "estimated_gain": estimated_gain,
        "message": (
            f"Estimated taxable gain on this sale: ${estimated_gain:,.0f} (based on this holding's overall "
            f"unrealized-gain fraction, not the tax lot actually sold)." if estimated_gain > 0 else
            "This holding is at or below cost basis -- no taxable gain expected on this sale."
        ),
    }


# ── Lot-aware taxable-loss review (item 1: builds on the existing
# tax_lots table, additive to the aggregate holding-level review above,
# which stays the fallback for holdings without recorded lots) ─────────

# Documented, configurable review threshold: a lot only becomes a
# "candidate" once its unrealized loss is at least this many percent of
# its own cost basis. This is a review trigger, not a harvesting
# instruction -- see taxable_loss_review_recommendations' own docstring
# for the same point at the holding level. Callers may pass a different
# threshold; this default exists so the behavior is documented rather
# than implicit.
DEFAULT_TAX_LOT_LOSS_REVIEW_THRESHOLD_PCT = 1.0

# A lot held this many days or fewer is short-term; longer is long-term
# (matches the IRC Sec. 1222 "more than one year" long-term boundary --
# 365 days is a deliberate simplification of leap-year exactness, stated
# here rather than silently assumed precise to the day).
LONG_TERM_HOLDING_PERIOD_DAYS = 365

# Wash-sale window: purchases within this many days BEFORE or AFTER a
# potential sale date can trigger a wash sale under IRC Sec. 1091's
# 61-day window (30 days each side of the sale date, inclusive of the
# sale date itself).
WASH_SALE_WINDOW_DAYS = 30


def _parse_iso_date(value: Optional[str]):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def classify_lot_term(acquired_date: Optional[str], as_of_date: Optional[str] = None) -> str:
    """"short_term" / "long_term" from the acquisition date, else the
    explicit "unknown" state the brief requires rather than a guess.
    as_of_date defaults to today (real wall-clock date) only when not
    supplied by the caller -- pass the holding's own as_of_date/price
    date to keep the term calculation tied to the same "as of" facts as
    the rest of the lot's numbers."""
    acquired = _parse_iso_date(acquired_date)
    if acquired is None:
        return "unknown"
    reference = _parse_iso_date(as_of_date) or date.today()
    days_held = (reference - acquired).days
    if days_held < 0:
        # Acquired after the reference date -- inconsistent data, not a
        # term we can respect.
        return "unknown"
    return "long_term" if days_held > LONG_TERM_HOLDING_PERIOD_DAYS else "short_term"


def evaluate_tax_lots(holding: Dict, lots: List[Dict]) -> List[Dict]:
    """Per-lot unrealized gain/loss using the PARENT HOLDING's own
    recorded shares/market_value as the only source of a current price --
    never a live quote, never a fabricated price. A lot's shares are
    priced at holding.market_value / holding.shares; if that price
    cannot be computed (missing/zero shares, missing market value), or
    the lot itself is missing shares/cost basis, every lot below the
    limitation is returned with `limitation` set and gain_loss/
    current_value left as None -- not a false zero or best-guess
    number."""
    holding_shares = holding.get("shares")
    holding_value = holding.get("market_value")
    price_date = holding.get("as_of_date")
    price_per_share = None
    holding_limitation = None
    if not holding_shares or holding_shares <= 0:
        holding_limitation = "This holding has no recorded share count, so per-lot value cannot be calculated from it."
    elif holding_value is None:
        holding_limitation = "This holding has no recorded market value, so per-lot value cannot be calculated."
    else:
        price_per_share = holding_value / holding_shares

    results = []
    for lot in lots:
        entry = {
            "lot_id": lot.get("id"),
            "holding_id": holding.get("id"),
            "acquired_date": lot.get("acquired_date"),
            "shares": lot.get("shares"),
            "cost_basis": lot.get("cost_basis"),
            "price_per_share": price_per_share,
            "current_price_date": price_date,
            "term": classify_lot_term(lot.get("acquired_date"), price_date),
        }
        lot_limitation = holding_limitation
        if lot.get("shares") is None:
            lot_limitation = lot_limitation or "This lot has no recorded share count."
        if lot.get("cost_basis") is None:
            lot_limitation = lot_limitation or "This lot has no recorded cost basis."
        if lot_limitation:
            entry["limitation"] = lot_limitation
            entry["current_value"] = None
            entry["gain_loss"] = None
            entry["gain_loss_pct"] = None
        else:
            current_value = round(lot["shares"] * price_per_share, 2)
            gain_loss = round(current_value - lot["cost_basis"], 2)
            gain_loss_pct = round((gain_loss / lot["cost_basis"]) * 100, 2) if lot["cost_basis"] else None
            entry["limitation"] = None
            entry["current_value"] = current_value
            entry["gain_loss"] = gain_loss
            entry["gain_loss_pct"] = gain_loss_pct
        results.append(entry)
    return results


def is_lot_loss_candidate(lot_evaluation: Dict, threshold_pct: float = DEFAULT_TAX_LOT_LOSS_REVIEW_THRESHOLD_PCT) -> bool:
    """A lot is a REVIEW candidate -- never an instruction to harvest --
    once it has a calculable loss at or beyond the documented threshold.
    A lot with a limitation (no calculable gain/loss) is never a
    candidate; a profitable or flat lot is never a candidate."""
    if lot_evaluation.get("limitation"):
        return False
    gain_loss = lot_evaluation.get("gain_loss")
    gain_loss_pct = lot_evaluation.get("gain_loss_pct")
    if gain_loss is None or gain_loss >= 0:
        return False
    if gain_loss_pct is None:
        return True
    return abs(gain_loss_pct) >= threshold_pct


def detect_wash_sale_conflicts(
    ticker_or_name: Optional[str],
    exclude_lot_id,
    household_lots: List[Dict],
    potential_sale_date: Optional[str] = None,
) -> List[Dict]:
    """Flags OTHER recorded lots (any holding, any account, in this
    household's own data -- not the lot being reviewed) that share the
    same ticker/security identifier and were acquired within the
    Sec. 1091 61-day wash-sale window of a potential sale date. This can
    only see purchases actually recorded in this app: it CANNOT see
    purchases in outside brokerage accounts or in a spouse's separate
    accounts unless those holdings/lots are entered here too, and that
    limitation must be surfaced in the UI, never silently assumed
    covered. `household_lots` entries need `lot_id`, `ticker_or_name`,
    `account_id`, `account_name`, `acquired_date`."""
    if not ticker_or_name:
        return []
    sale_date = _parse_iso_date(potential_sale_date) or date.today()
    conflicts = []
    for candidate in household_lots:
        if candidate.get("lot_id") == exclude_lot_id:
            continue
        if not candidate.get("ticker_or_name") or candidate["ticker_or_name"].strip().lower() != ticker_or_name.strip().lower():
            continue
        acquired = _parse_iso_date(candidate.get("acquired_date"))
        if acquired is None:
            continue
        if abs((acquired - sale_date).days) <= WASH_SALE_WINDOW_DAYS:
            conflicts.append(candidate)
    return conflicts


def recommend_rebalance_actions(
    classified_household_holdings: List[Dict],
    current_allocation: Dict,
    comparison: Dict,
    policy: Dict,
    pending_contribution: float = 0.0,
    options_by_account: Optional[Dict[int, List[Dict]]] = None,
    account_names: Optional[Dict[int, str]] = None,
) -> Dict:
    """Contribution-first, then exchange inside tax-advantaged accounts,
    then taxable sales only when the tax-advantaged supply in an
    overweight class is exhausted and drift remains. Only sells enough
    to fund the household's REMAINING underweight need (after crediting
    the contribution's own effect) -- never an overweight class's own
    full excess in isolation, which would recommend a sale with no
    destination once a contribution already closed every gap."""
    contribution_actions = recommend_contribution_destination(comparison, pending_contribution)
    contribution_by_class = {a["asset_class"]: a["amount"] for a in contribution_actions if a["asset_class"]}

    prefer_no_taxable_sale = policy.get("use_contributions_before_sales", True)
    if prefer_no_taxable_sale is None:
        prefer_no_taxable_sale = True

    # use_contributions_before_sales: when True (default), a pending
    # contribution's own effect is credited against the underweight need
    # BEFORE any sale is considered -- an underweight class a
    # contribution can already close never triggers a sale (reference
    # test #4). When a household sets this False, contributions and
    # sales are calculated independently instead: the sell/exchange plan
    # is sized off the RAW deviation, ignoring pending contributions
    # entirely -- e.g. a household deliberately rebalancing via sales
    # now (tax-loss harvesting, an account closure) regardless of
    # whatever new money happens to be arriving this period. External
    # review finding (2026-09-12, commit 4812d84): this flag used to be
    # read into a variable and never actually used anywhere below.
    remaining_deviation = {}
    for asset_class, d in comparison["by_class"].items():
        dollars = d["deviation_dollars"]
        if dollars < 0 and prefer_no_taxable_sale:
            dollars = min(0.0, dollars + contribution_by_class.get(asset_class, 0.0))
        remaining_deviation[asset_class] = dollars

    underweight = sorted(
        [(c, -v) for c, v in remaining_deviation.items() if v < -0.01 and c != "unclassified"], key=lambda p: -p[1])

    # None preserves the formula-only internal interface; an explicit empty
    # menu (as supplied by the API) means no recorded destination exists.
    require_destination = options_by_account is not None
    options_by_account = options_by_account or {}
    account_names = account_names or {}
    rebalance_actions = []
    # Multi-exposure holdings (a target-date/balanced fund spanning more
    # than one asset class) are excluded from the sell-candidate pool --
    # "selling only the bond portion" of one security isn't a real
    # single transaction. They still count correctly toward current
    # allocation (compute_current_allocation), just never toward a
    # BUY/SELL action here. Documented limitation, not a silent gap.
    holdings_by_class: Dict[str, List[Dict]] = {c: [] for c in ASSET_CLASSES}
    for h in classified_household_holdings:
        if holding_has_policy_exception(h, policy):
            continue
        weights = holding_exposure_weights(h)
        if len(weights) > 1:
            continue
        asset_class = next(iter(weights))
        if asset_class in holdings_by_class:
            holdings_by_class[asset_class].append(h)

    remaining_underweight_need = sum(gap for _, gap in underweight)

    # Step 2 of the rebalance order (1. redirect contributions -- above;
    # 2. invest idle cash already sitting in an investment account; 3.
    # exchange inside tax-advantaged accounts; 4. taxable sale last):
    # ONLY the portion of cash that's actually OVERWEIGHT vs. the
    # policy's own cash target counts as "idle" -- cash held deliberately
    # to meet minimum_cash_reserve/the policy's own target_cash_pct is
    # not idle, and must never be swept away to fund another class. Caps
    # total redeployment at remaining_deviation["cash"] (only positive
    # when cash itself is overweight), not each holding's full balance.
    cash_available_to_redeploy = max(0.0, remaining_deviation.get("cash", 0.0))
    idle_cash_holdings = sorted(holdings_by_class.get("cash", []), key=lambda h: -(h.get("market_value", 0) or 0))
    for h in idle_cash_holdings:
        if remaining_underweight_need <= 0.01 or cash_available_to_redeploy <= 0.01:
            break
        available = min(h.get("market_value", 0) or 0, cash_available_to_redeploy)
        if available <= 0:
            continue
        for asset_class, gap in underweight:
            if remaining_underweight_need <= 0.01 or available <= 0.01:
                break
            amount = min(available, gap, remaining_underweight_need)
            destination = choose_account_option(options_by_account.get(h.get("account_id"), []), asset_class,
                                                for_new_contribution=False, account_id=h.get("account_id"),
                                                policy=policy, amount=amount) if options_by_account else None
            if require_destination and destination is None:
                continue
            if amount <= 0:
                continue
            rebalance_actions.append({
                "account_id": h.get("account_id"), "holding_id": h.get("id"), "holding_name": h.get("security_name"),
                "action": "invest_idle_cash", "asset_class": asset_class, "amount": round(amount, 2),
                "pct_of_holding": round(amount / (h.get("market_value") or 1) * 100, 1),
                "reason": f"Idle cash already in this account can fund the {asset_class.replace('_', ' ')} underweight directly, before any exchange or sale.",
                "is_taxable_sale": False, "tax_warning": None,
                "confidence_note": "Redeploying idle cash already inside an investment account -- no sale, no tax consequence.",
                "destination": ({"account_id": h.get("account_id"), "account_name": account_names.get(h.get("account_id")),
                                 "option_id": destination.get("id"), "option_name": destination.get("option_name"),
                                 "ticker": destination.get("ticker")} if destination else None),
            })
            available -= amount
            cash_available_to_redeploy -= amount
            remaining_underweight_need -= amount
            gap_remaining = gap - amount
            underweight = [(c, gap_remaining if c == asset_class else g) for c, g in underweight if not (c == asset_class and gap_remaining <= 0.01)]

    # Recompute overweight AFTER idle-cash deployment -- cash itself is
    # excluded (already handled above, and further "selling" idle cash
    # to fund itself is meaningless).
    remaining_deviation["cash"] = 0.0  # idle cash step already applied its own full available balance above
    overweight = sorted(
        [(c, v) for c, v in remaining_deviation.items() if v > 0.01 and c not in ("unclassified", "cash")], key=lambda p: -p[1])

    # Reserve each buy as its sale is planned. Otherwise multiple holdings
    # can each sell against the same gap, leaving unmatched proceeds.
    gaps = {asset_class: gap for asset_class, gap in underweight}
    planned_buys = []
    for asset_class, excess_dollars in overweight:
        if remaining_underweight_need <= 0.01:
            break
        target_sell = min(excess_dollars, remaining_underweight_need)
        candidates = sorted(
            holdings_by_class.get(asset_class, []),
            key=lambda h: (h.get("_portfolio_account_type") in TAXABLE_GAIN_TYPES, -(h.get("market_value", 0) or 0)),
        )
        to_sell = target_sell
        for h in candidates:
            if to_sell <= 0.01:
                break
            is_taxable = h.get("_portfolio_account_type") in TAXABLE_GAIN_TYPES
            amount = min(to_sell, h.get("market_value", 0) or 0)
            budget = round(amount, 2)
            buys = []
            for target_class in sorted(gaps, key=lambda c: -gaps[c]):
                buy_amount = round(min(budget, gaps[target_class]), 2)
                if buy_amount <= 0.01:
                    continue
                destination = choose_account_option(
                    options_by_account.get(h.get("account_id"), []), target_class,
                    for_new_contribution=False, account_id=h.get("account_id"),
                    policy=policy, amount=buy_amount) if require_destination else None
                if require_destination and destination is None:
                    continue
                buys.append((h.get("account_id"), target_class, buy_amount, destination))
                budget = round(budget - buy_amount, 2)
                gaps[target_class] = round(gaps[target_class] - buy_amount, 2)
            amount = sum(buy[2] for buy in buys)
            if amount <= 0:
                continue
            planned_buys.extend(buys)
            rebalance_actions.append({
                "account_id": h.get("account_id"), "holding_id": h.get("id"), "holding_name": h.get("security_name"),
                "action": "sell", "asset_class": asset_class, "amount": round(amount, 2),
                "pct_of_holding": round(amount / (h.get("market_value") or 1) * 100, 1),
                "reason": (
                    f"{asset_class.replace('_', ' ').title()} is overweight by ${excess_dollars:,.0f} against target; "
                    f"selling to fund the household's remaining underweight class(es)."
                ),
                "is_taxable_sale": is_taxable,
                "tax_warning": estimate_taxable_gain_warning(h, amount) if is_taxable else None,
                "confidence_note": (
                    "Tax-advantaged account -- no tax consequence from this sale." if not is_taxable else
                    "Taxable brokerage account -- see tax_warning for the estimated gain."
                ),
            })
            to_sell -= amount
            remaining_underweight_need -= amount

    for account_id, asset_class, amount, destination in planned_buys:
        rebalance_actions.append({
            "account_id": account_id, "holding_id": None,
            "holding_name": destination.get("option_name") if destination else None,
            "action": "buy", "asset_class": asset_class, "amount": round(amount, 2), "pct_of_holding": None,
            "reason": f"${amount:,.0f} toward this underweight class -- funded by the sale in this same account.",
            "is_taxable_sale": False, "tax_warning": None,
            "confidence_note": "Buy remains in the same account as its funding sale.",
            "destination": ({"account_id": account_id, "account_name": account_names.get(account_id),
                             "option_id": destination.get("id"), "option_name": destination.get("option_name"),
                             "ticker": destination.get("ticker")} if destination else None),
        })

    projected_by_class = dict(current_allocation["by_class"])
    for a in contribution_actions:
        if a["asset_class"]:
            projected_by_class[a["asset_class"]] = projected_by_class.get(a["asset_class"], 0) + a["amount"]
    for a in rebalance_actions:
        if a["action"] == "buy":
            delta = a["amount"]
        elif a["action"] == "invest_idle_cash":
            # Money moves FROM cash TO the destination class -- both
            # sides of the transfer must move, or total would silently
            # drift (this is the exact bug a mutation check below
            # verifies is actually caught).
            projected_by_class["cash"] = projected_by_class.get("cash", 0) - a["amount"]
            delta = a["amount"]
        else:  # "sell"
            delta = -a["amount"]
        projected_by_class[a["asset_class"]] = projected_by_class.get(a["asset_class"], 0) + delta
    new_total = sum(projected_by_class.values())
    projected_pct = {c: (round(v / new_total * 100, 2) if new_total > 0 else 0.0) for c, v in projected_by_class.items()}

    return {
        "contribution_actions": contribution_actions,
        "rebalance_actions": rebalance_actions,
        "projected_allocation": {
            "total": round(new_total, 2),
            "by_class": {c: round(v, 2) for c, v in projected_by_class.items()},
            "pct_by_class": projected_pct,
        },
    }


# ── Fund-quality flags ────────────────────────────────────────────────────

CONCENTRATION_THRESHOLD_PCT = 10
CONCENTRATION_SEVERE_PCT = 25
HIGH_EXPENSE_RATIO_THRESHOLD = 0.01


def concentration_flags(household_holdings: List[Dict], threshold_pct: float = CONCENTRATION_THRESHOLD_PCT,
                        severe_threshold_pct: float = CONCENTRATION_SEVERE_PCT,
                        policy: Optional[Dict] = None) -> List[Dict]:
    total = sum(h.get("market_value", 0) or 0 for h in household_holdings)
    if total <= 0:
        return []
    flagged = []
    for h in household_holdings:
        if holding_has_policy_exception(h, policy):
            continue
        value = h.get("market_value", 0) or 0
        pct = value / total * 100
        if pct >= threshold_pct:
            flagged.append({
                "holding_id": h.get("id"), "account_id": h.get("account_id"),
                "name": h.get("security_name"), "market_value": round(value, 2), "pct_of_portfolio": round(pct, 1),
                "severity": "severe" if pct >= severe_threshold_pct else "moderate",
            })
    flagged.sort(key=lambda f: -f["pct_of_portfolio"])
    return flagged


def expense_ratio_flags(household_holdings: List[Dict], threshold: float = HIGH_EXPENSE_RATIO_THRESHOLD) -> List[Dict]:
    flagged = []
    for h in household_holdings:
        er = h.get("expense_ratio")
        if er is None or er < threshold:
            continue
        value = h.get("market_value", 0) or 0
        flagged.append({
            "holding_id": h.get("id"), "account_id": h.get("account_id"), "name": h.get("security_name"),
            "expense_ratio_pct": round(er * 100, 3), "annual_fee_dollars": round(value * er, 2),
        })
    flagged.sort(key=lambda f: -f["annual_fee_dollars"])
    return flagged


def duplicate_exposure_flags(household_holdings: List[Dict]) -> List[Dict]:
    by_name: Dict[str, List[Dict]] = {}
    for h in household_holdings:
        # Two separately owned target-date portfolios are not redundant
        # exposure to consolidate: each is an independently managed glide
        # path.  Excluding this exact case avoids a false trade/review card
        # while retaining duplicate detection for ordinary self-managed
        # securities.
        if (h.get("management_mode") == "externally_managed"
                and h.get("security_type") == "target_date_fund"):
            continue
        name = (h.get("security_name") or h.get("ticker") or "").strip().lower()
        if not name:
            continue
        by_name.setdefault(name, []).append(h)
    flagged = []
    for name, group in by_name.items():
        account_ids = {h.get("account_id") for h in group}
        if len(account_ids) > 1:
            flagged.append({
                "name": group[0].get("security_name") or group[0].get("ticker"),
                "total_market_value": round(sum(h.get("market_value", 0) or 0 for h in group), 2),
                "accounts": sorted(account_ids), "holding_ids": [h.get("id") for h in group],
            })
    flagged.sort(key=lambda f: -f["total_market_value"])
    return flagged


def unclassified_flags(household_holdings: List[Dict]) -> List[Dict]:
    flagged = []
    for h in household_holdings:
        # Managed target-date funds are intentionally represented without a
        # static look-through asset class. Their allocation is maintained by
        # the fund's glide path, so they should not appear as data-quality
        # warnings (the Coach recommendation builder applies the same rule).
        if (h.get("management_mode") == "externally_managed"
                and h.get("security_type") == "target_date_fund"):
            continue
        asset_class = h.get("asset_class") or "unclassified"
        if asset_class not in ASSET_CLASSES or asset_class == "unclassified":
            flagged.append({
                "holding_id": h.get("id"), "account_id": h.get("account_id"),
                "name": h.get("security_name"), "market_value": round(h.get("market_value", 0) or 0, 2),
            })
    flagged.sort(key=lambda f: -f["market_value"])
    return flagged


# ── CSV import (preview/validate, no writes) ──────────────────────────────

# Item 2: asset_class is deliberately NOT required at parse time anymore
# -- a statement export that only refreshes shares/value/value_date for
# holdings that already exist is a legitimate import, not an invalid
# one. main.py's preview endpoint (which knows which rows MATCH an
# existing holding and which would CREATE a new one) is what actually
# enforces "a brand-new holding still needs a classification" -- this
# parser only validates that a supplied asset_class, if any, is real.
REQUIRED_CSV_COLUMNS = {"account_id", "security_name", "market_value"}


def _parse_optional_float(raw_row: Dict, key: str, row_errors: List[str]) -> Optional[float]:
    value = (raw_row.get(key) or "").strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        row_errors.append(f"{key} must be a number if provided")
        return None


def _parse_optional_date(raw_row: Dict, key: str, row_errors: List[str]) -> Optional[str]:
    value = (raw_row.get(key) or "").strip()
    if not value:
        return None
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        row_errors.append(f"{key} must be YYYY-MM-DD if provided")
        return None
    return value


def parse_holdings_csv(csv_text: str, valid_account_ids: Set[int]) -> Dict:
    """Parses a holdings CSV into validated rows WITHOUT writing
    anything. Required: account_id, security_name, market_value.
    Optional: ticker, notes, shares, expense_ratio, cost_basis,
    value_date, and asset_class (required only for a row that will
    CREATE a new holding -- see preview_holdings_import in main.py,
    which is the only place that knows whether a row matches an
    existing holding)."""
    reader = csv.DictReader(io.StringIO(csv_text))
    if reader.fieldnames is None:
        return {"rows": [], "errors": [{"row": 0, "message": "Empty file or no header row."}], "valid_count": 0, "invalid_count": 0}
    missing_cols = REQUIRED_CSV_COLUMNS - {c.strip() for c in reader.fieldnames if c}
    if missing_cols:
        return {"rows": [], "errors": [{"row": 0, "message": f"Missing required column(s): {', '.join(sorted(missing_cols))}"}],
                "valid_count": 0, "invalid_count": 0}

    rows, errors = [], []
    for i, raw in enumerate(reader, start=2):
        row_errors: List[str] = []
        account_id_raw = (raw.get("account_id") or "").strip()
        account_id = None
        try:
            account_id = int(account_id_raw)
            if account_id not in valid_account_ids:
                row_errors.append(f"account_id {account_id} does not match any existing account")
        except ValueError:
            row_errors.append("account_id must be a whole number")

        security_name = (raw.get("security_name") or "").strip()
        if not security_name:
            row_errors.append("security_name is required")

        market_value_raw = (raw.get("market_value") or "").strip()
        market_value = None
        try:
            market_value = float(market_value_raw)
            if market_value < 0:
                row_errors.append("market_value cannot be negative")
        except ValueError:
            row_errors.append("market_value must be a number")

        asset_class = (raw.get("asset_class") or "").strip()
        if asset_class and asset_class not in ASSET_CLASSES:
            row_errors.append(f"asset_class must be one of: {', '.join(ASSET_CLASSES)}")

        shares = _parse_optional_float(raw, "shares", row_errors)
        expense_ratio = _parse_optional_float(raw, "expense_ratio", row_errors)
        cost_basis = _parse_optional_float(raw, "cost_basis", row_errors)
        value_date = _parse_optional_date(raw, "value_date", row_errors)

        rows.append({
            "row": i, "account_id": account_id, "ticker": (raw.get("ticker") or "").strip() or None,
            "security_name": security_name or None, "shares": shares, "market_value": market_value,
            "asset_class": asset_class or None, "expense_ratio": expense_ratio, "cost_basis": cost_basis,
            "notes": (raw.get("notes") or "").strip() or None, "value_date": value_date,
            "valid": not row_errors, "errors": row_errors,
        })
        if row_errors:
            errors.append({"row": i, "message": "; ".join(row_errors)})

    return {"rows": rows, "errors": errors, "valid_count": sum(1 for r in rows if r["valid"]),
            "invalid_count": sum(1 for r in rows if not r["valid"])}


# ── Planning integration (Milestone 7) ────────────────────────────────────

ASSET_CLASS_EXPECTED_RETURNS = {
    "us_large_cap": 0.09, "us_mid_cap": 0.095, "us_small_cap": 0.10,
    "international_developed": 0.08, "emerging_markets": 0.085,
    "us_bonds": 0.045, "international_bonds": 0.04,
    "cash": 0.02, "real_estate": 0.07, "alternatives": 0.06, "unclassified": None,
}

ASSET_CLASS_VOLATILITY = {
    "us_large_cap": 0.17, "us_mid_cap": 0.20, "us_small_cap": 0.23,
    "international_developed": 0.19, "emerging_markets": 0.24,
    "us_bonds": 0.06, "international_bonds": 0.08, "cash": 0.01,
    "real_estate": 0.20, "alternatives": 0.15, "unclassified": None,
}


def _asset_class_correlation(a: str, b: str) -> float:
    if a == b:
        return 1.0
    equities = {"us_large_cap", "us_mid_cap", "us_small_cap", "international_developed", "emerging_markets"}
    bonds = {"us_bonds", "international_bonds"}
    if a == "cash" or b == "cash":
        return 0.0
    if a in equities and b in equities:
        return 0.75
    if a in bonds and b in bonds:
        return 0.45
    if (a in equities and b in bonds) or (b in equities and a in bonds):
        return 0.10
    if a == "real_estate" or b == "real_estate":
        return 0.50 if (a in equities or b in equities) else 0.20
    return 0.25


def blended_portfolio_volatility(pct_by_class: Dict[str, float]) -> Optional[float]:
    """Annualized volatility from documented class assumptions and a
    small deterministic correlation model. Unknown classes are excluded
    from both the weights and covariance calculation."""
    known = [(c, float(pct)) for c, pct in pct_by_class.items()
             if c != "unclassified" and ASSET_CLASS_VOLATILITY.get(c) is not None and pct]
    total = sum(pct for _, pct in known)
    if total <= 0:
        return None
    weights = {c: pct / total for c, pct in known}
    variance = 0.0
    for a, wa in weights.items():
        for b, wb in weights.items():
            variance += wa * wb * ASSET_CLASS_VOLATILITY[a] * ASSET_CLASS_VOLATILITY[b] * _asset_class_correlation(a, b)
    return round(max(0.0, variance) ** 0.5, 4)


def blended_expected_return(pct_by_class: Dict[str, float]) -> Optional[float]:
    """Weighted-average expected nominal return -- documented,
    conservative planning assumption, NOT a guarantee. Excludes
    "unclassified" from both the weighted sum and denominator, so a
    partially-unclassified allocation isn't dragged toward 0%."""
    known = [(c, pct) for c, pct in pct_by_class.items()
             if c != "unclassified" and ASSET_CLASS_EXPECTED_RETURNS.get(c) is not None and pct]
    total_known_weight = sum(pct for _, pct in known)
    if total_known_weight <= 0:
        return None
    weighted = sum(pct * ASSET_CLASS_EXPECTED_RETURNS[c] for c, pct in known)
    return round(weighted / total_known_weight, 4)


def blended_expense_ratio(household_holdings: List[Dict]) -> Optional[Dict]:
    """Real, holdings-weighted current expense ratio -- no proposed-side
    equivalent exists from asset-class targets alone."""
    total_value = sum(h.get("market_value", 0) or 0 for h in household_holdings)
    rated = [h for h in household_holdings if h.get("expense_ratio") is not None]
    if not rated or total_value <= 0:
        return None
    weighted_ratio = sum((h.get("market_value", 0) or 0) * h["expense_ratio"] for h in rated) / total_value
    annual_fee = sum((h.get("market_value", 0) or 0) * h["expense_ratio"] for h in rated)
    return {"blended_expense_ratio_pct": round(weighted_ratio * 100, 3), "annual_fee_dollars": round(annual_fee, 2),
            "holdings_with_expense_ratio": len(rated), "holdings_total": len(household_holdings)}


# Default advisor-fee schedule if the caller doesn't supply a real one --
# (tier_ceiling, rate) pairs in ascending order, MARGINAL like a tax
# bracket (a $600k balance pays the first tier's rate on its first
# $500k and the second tier's rate on the remaining $100k, not the
# second tier's rate on the whole $600k). The last pair's rate extends
# to any balance above its ceiling. This household's actual confirmed
# advisory-fee schedule (2026-09-15) -- update if the real schedule
# changes.
DEFAULT_AUM_FEE_SCHEDULE = (
    (500_000,      0.0120),
    (2_000_000,    0.0100),
    (5_000_000,    0.0085),
    (10_000_000,   0.0080),
    (25_000_000,   0.0070),
    (50_000_000,   0.0040),
    (100_000_000,  0.0030),
    (float("inf"), 0.0025),
)


def _tiered_fee_dollars(balance: float, schedule) -> float:
    """Marginal-bracket fee on `balance` given a (tier_ceiling, rate)
    schedule -- same bracket-fill math as retirement_tools_engine.
    marginal_rate's tax brackets, applied to an advisory fee instead."""
    if balance <= 0:
        return 0.0
    fee, lower = 0.0, 0.0
    for ceiling, rate in schedule:
        if balance <= lower:
            return fee
        fee += (min(balance, ceiling) - lower) * rate
        lower = ceiling
    if balance > lower:
        fee += (balance - lower) * schedule[-1][1]
    return fee


def aum_fee_opportunity_cost(managed_holdings: List[Dict], years: int = 20,
                              fee_schedule=DEFAULT_AUM_FEE_SCHEDULE, expected_return: float = 0.07) -> Optional[Dict]:
    """What the "Advisor Funds" -- the specific accounts under an outside
    advisor's assets-under-management fee -- cost relative to managing
    that same money yourself, compounded over `years`.

    `managed_holdings` should already be filtered to the specific
    holdings actually under outside management (accounts.
    managed_by_advisor == true) -- this function has no opinion on which
    holdings that is, it just totals whatever list it's given. Applying
    it to the WHOLE portfolio instead of just the Advisor Funds
    overstates the real cost by however much of the portfolio isn't
    actually under that fee arrangement (caught 2026-09-15: this
    household's real advisor relationship covers a specific set of
    accounts, not the full portfolio).

    Modeled as an ADDITIONAL drag on top of whatever fund-level expense
    ratio the managed holdings already carry (blended_expense_ratio
    above) -- not a replacement for it. That's the conservative framing
    (a real AUM advisor may negotiate access to lower-cost institutional
    share classes that partly offset their own fee), but it isolates
    exactly the cost of the advisory relationship itself.

    A tiered fee_schedule can't collapse to a single compounding
    formula the way a flat percentage could (the earlier, flat-rate
    version of this function) -- the fee owed each year depends on that
    year's balance, so this walks the projection year by year instead.
    Fee is charged on the balance at the START of each year, then the
    remainder grows -- a common real-world billing basis, not the only
    one, and a simplification worth naming rather than presenting as
    the literal billing mechanics of any specific advisor.

    Returns None if there's no managed balance to compound (nothing to
    compare), mirroring blended_expense_ratio's own contract."""
    total_value = sum(h.get("market_value", 0) or 0 for h in managed_holdings)
    if total_value <= 0 or years <= 0:
        return None
    blended = blended_expense_ratio(managed_holdings)
    diy_expense_ratio = (blended["blended_expense_ratio_pct"] / 100) if blended else 0.0
    diy_net_return = max(-0.99, expected_return - diy_expense_ratio)

    diy_balance = aum_balance = total_value
    first_year_fee = None
    for _ in range(years):
        year_fee = _tiered_fee_dollars(aum_balance, fee_schedule)
        if first_year_fee is None:
            first_year_fee = year_fee
        diy_balance *= (1 + diy_net_return)
        aum_balance = max(0.0, aum_balance - year_fee) * (1 + diy_net_return)

    lifetime_opportunity_cost = round(diy_balance - aum_balance)

    return {
        "current_investable_balance": round(total_value),
        "diy_expense_ratio_pct": round(diy_expense_ratio * 100, 3),
        "effective_aum_fee_pct_this_year": round((first_year_fee / total_value) * 100, 3) if total_value > 0 else 0,
        "fee_schedule": [{"ceiling": (c if c != float("inf") else None), "rate_pct": round(r * 100, 3)} for c, r in fee_schedule],
        "years": years,
        "expected_return_pct": round(expected_return * 100, 3),
        "first_year_aum_fee_dollars": round(first_year_fee),
        "diy_future_value": round(diy_balance),
        "aum_future_value": round(aum_balance),
        "lifetime_opportunity_cost": lifetime_opportunity_cost,
    }
