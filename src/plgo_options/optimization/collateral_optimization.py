
import pulp
import numpy as np

# A composite whose net-vega discount (see optimize()'s composite_groups
# handling) falls at or below this fraction of its gross leg exposure is
# treated as "box-like" — vega has all but cancelled, same as a box's
# provably-zero net vega under put-call parity — and gets a bps-of-notional
# cost floor added back in (box_fee_bps) so it doesn't look free to trade.
# Small (not exactly 0) to tolerate floating-point/quantity-rounding noise
# on a real book without also catching genuinely directional composites that
# just happen to be partially hedged.
_BOX_LIKE_DISCOUNT_THRESHOLD = 0.05

# Safety ceiling on any single candidate's own buy/sell quantity, used only
# when max_qty itself isn't set (see optimize()'s buy_vars/sell_vars upBound
# below). Without SOME finite individual bound, a genuinely tradeable
# candidate's variable is upBound=None (infinite) — fine on its own, but if
# two different candidates happen to touch the same underlying leg (e.g. a
# naked leg and that same leg embedded in a spread) with a net-zero effect on
# cost and every other constraint, the LP has a mathematically flat direction
# along which both variables can scale to infinity together. max_qty's own
# cap only checks their SIGNED SUM (see leg_groups below), which stays ~0 the
# whole way up, so it never trips — the solver was free to return an
# arbitrary huge-but-finite quantity (observed: ~1e14, a wash trade netting
# to ~0 real risk) instead of a sane, boundable size. 100k is well above any
# realistic single-candidate trade size on this book (existing positions top
# out in the tens of thousands of contracts) so it never binds a genuine
# solution — it only forecloses this degenerate blow-up direction. This is
# a safety net, not a real business constraint: when max_qty is actually set
# (recommended), it's the tighter, preferred bound — see new_candidate_qty_bound
# below. This fallback only matters when max_qty is left unset, and even then
# it doesn't fix the underlying zero-cost degeneracy between certain candidate
# pairs (some combination still has no marginal cost/effect in the LP, so the
# solver will still push to whatever bound is available) — it only keeps the
# result bounded and economically implausible-looking rather than literally
# unbounded. Setting max_qty is what actually keeps results sane in practice.
_UNBOUNDED_CANDIDATE_QTY_SAFETY_CAP = 100_000.0


class CollateralOptimization:
    def __init__(self, asset, counterparties):
        self.asset = asset
        self.counterparties = counterparties
        self.positions = []

    @staticmethod
    def _resolve(param, cp, default=0.0):
        """Return per-CP value from a dict (its "*" entry for a CP it does not name), or
        the scalar itself, or default."""
        if isinstance(param, dict):
            return param.get(cp, param.get("*", default))
        if param is None:
            return default
        return param

    @classmethod
    def _cash_neutrality_rate(cls, cp, cash_neutrality_factor, box_fee_bps):
        """$/$ penalty rate on a counterparty's net cash imbalance.

        cash_neutrality_factor is an arbitrary tunable aversion to imbalance
        (e.g. funding-cost preference); box_fee_bps is the REAL cost of the
        box-neutralizer trade that _build_box_cash_neutralizer_trades will
        execute post-LP to close whatever imbalance is left (box_qty × box_debit
        ≈ imbalance, so its fee ≈ imbalance × box_fee_bps/10_000 — see that
        function). Adding it here makes the LP internalize that real future
        cost now, instead of only reporting it after the fact.
        """
        return (
            cls._resolve(cash_neutrality_factor, cp)
            + cls._resolve(box_fee_bps, cp, default=0.0) / 10_000.0
        )

    def optimize(
        self,
        spot_ladder,
        spot_weights,
        residual_payoff,
        candidates,
        c_payoffs,
        lam_factor=1.0,
        mu_factor=0.0,
        bid_ask_atm_pct=0.03,
        bid_ask_min_delta=0.05,
        bid_ask_vol_pts=None,
        perp_cost_bps=None,
        min_trade_delta=0.10,
        max_exposure_by_counterparty=None,
        max_gross_exposure_by_counterparty=None,
        collateral_tier_free_pct=0.0,
        collateral_tier_mu=None,
        cash_neutrality_factor=0.0,
        box_fee_bps=None,
        forced_cash_by_counterparty=None,
        max_qty=None,
        leg_groups=None,
        composite_groups=None,
        downside_factor=1.0,
        residual_payoff_90=None,
        c_payoffs_90=None,
        t90_weight=0.0,
        max_cp_loss_usd=None,
        base_stress_by_cp=None,
        collateral_floor_by_cp=None,
        enforce_collateral_floor=False,
        collateral_transfer=None,
        c_decay=None,
        base_decay=0.0,
        carry_weight=0.0,
        max_carry_usd=None,
        allowed=None,
        aggregate_collateral=None,
        pillar_anchor=None,
        deribit_margin=None,
        c_fee_usd=None,
        exchange_margins=None,
    ):
        n_spots = len(spot_ladder)
        n_candidates = len(candidates)

        existing_qty = np.array([float(getattr(c, "existing_qty", 0.0) or 0.0) for c in candidates])
        unwind_only = np.array([bool(getattr(c, "unwind_only", False)) for c in candidates])
        c_deltas = np.array([abs(float(getattr(c, "delta", 0.5) or 0.5)) for c in candidates])
        # Candidates below min_trade_delta are too illiquid to trade: freeze their bounds at 0.
        tradeable = c_deltas >= min_trade_delta
        # allowed (optional bool per candidate): the Max Trades re-solve freezes
        # every candidate outside the kept legs at 0, same as an illiquid one.
        if allowed is not None:
            tradeable = tradeable & np.asarray(allowed, dtype=bool)

        prob = pulp.LpProblem("CollateralOptimization", pulp.LpMinimize)

        # A genuinely new (not unwind-only, no existing position) candidate's
        # own individual size still needs SOME finite bound — see
        # _UNBOUNDED_CANDIDATE_QTY_SAFETY_CAP above for why upBound=None there
        # is exploitable. max_qty is tighter and preferred when the caller set
        # one; the safety cap is only the fallback ceiling otherwise.
        new_candidate_qty_bound = float(max_qty) if max_qty is not None else _UNBOUNDED_CANDIDATE_QTY_SAFETY_CAP

        buy_vars = [
            pulp.LpVariable(
                f"buy_qty_{j}",
                lowBound=0,
                upBound=(
                    0.0 if not tradeable[j]                              # below liquidity threshold
                    else 0.0 if (unwind_only[j] and existing_qty[j] >= 0)   # long unwind-only: no new buying
                    else float(-existing_qty[j]) if existing_qty[j] < 0  # short: cover only
                    else new_candidate_qty_bound
                ),
                cat="Continuous",
            )
            for j in range(n_candidates)
        ]
        sell_vars = [
            pulp.LpVariable(
                f"sell_qty_{j}",
                lowBound=0,
                upBound=(
                    0.0 if not tradeable[j]                              # below liquidity threshold
                    else float(existing_qty[j]) if existing_qty[j] > 0  # long: unwind only
                    else 0.0 if (unwind_only[j] and existing_qty[j] <= 0)  # short unwind-only: no new shorting
                    else new_candidate_qty_bound
                ),
                cat="Continuous",
            )
            for j in range(n_candidates)
        ]
        # Cap the *aggregated* per-leg-instrument quantity (matching what
        # _aggregate_trade_legs merges into the trades table), not each raw
        # candidate — a naked leg and several spreads can share the same strike
        # as one leg, and capping each candidate individually still lets their
        # sum exceed max_qty once merged. leg_groups maps a leg's own identity
        # (expiry_code, strike, opt, counterparty) to the (candidate_index, sign)
        # pairs that contribute to it, mirroring _candidate_trade_legs.
        if max_qty is not None and leg_groups:
            for gi, members in enumerate(leg_groups.values()):
                group_net = pulp.lpSum(sign * (buy_vars[j] - sell_vars[j]) for j, sign in members)
                prob += group_net <= float(max_qty), f"max_qty_pos_{gi}"
                prob += group_net >= -float(max_qty), f"max_qty_neg_{gi}"
        # Split the symmetric |error| penalty into two one-sided terms so a
        # shortfall (book below target) and a surplus (book above target) can
        # be weighted differently — downside_factor > 1 makes the LP treat the
        # target as a floor to clear rather than a bullseye to hit exactly,
        # since overshooting it (more cushion, less risk) isn't actually as
        # bad as falling short of it. downside_factor=1 is exactly the old
        # symmetric behavior (shortfall and surplus equally weighted).
        shortfall_vars = [pulp.LpVariable(f"shortfall_{i}", lowBound=0, cat="Continuous") for i in range(n_spots)]
        surplus_vars = [pulp.LpVariable(f"surplus_{i}", lowBound=0, cat="Continuous") for i in range(n_spots)]
        abs_net_pos_vars = [pulp.LpVariable(f"abs_net_pos_{j}", lowBound=0, cat="Continuous") for j in range(n_candidates)]

        for i in range(n_spots):
            trade_payoff_i = pulp.lpSum(
                (buy_vars[j] - sell_vars[j]) * float(c_payoffs[j][i]) for j in range(n_candidates)
            )
            # error_i > 0 => target > fitted (shortfall); < 0 => fitted > target (surplus).
            error_i = float(residual_payoff[i]) - trade_payoff_i
            prob += shortfall_vars[i] >= error_i, f"shortfall_{i}"
            prob += surplus_vars[i] >= -error_i, f"surplus_{i}"

        # T+90 mirror of the block above: same shortfall/surplus split and same
        # downside_factor, but against the book repriced 90 days forward, so
        # the fit can care about "still roughly on-target in 90 days" and not
        # just "on-target today" — blended in via t90_weight below.
        use_t90 = t90_weight and residual_payoff_90 is not None and c_payoffs_90 is not None
        if use_t90:
            shortfall_vars_90 = [pulp.LpVariable(f"shortfall90_{i}", lowBound=0, cat="Continuous") for i in range(n_spots)]
            surplus_vars_90 = [pulp.LpVariable(f"surplus90_{i}", lowBound=0, cat="Continuous") for i in range(n_spots)]
            for i in range(n_spots):
                trade_payoff_90_i = pulp.lpSum(
                    (buy_vars[j] - sell_vars[j]) * float(c_payoffs_90[j][i]) for j in range(n_candidates)
                )
                error_90_i = float(residual_payoff_90[i]) - trade_payoff_90_i
                prob += shortfall_vars_90[i] >= error_90_i, f"shortfall90_{i}"
                prob += surplus_vars_90[i] >= -error_90_i, f"surplus90_{i}"

        for j in range(n_candidates):
            net_pos_j = float(existing_qty[j]) + buy_vars[j] - sell_vars[j]
            prob += abs_net_pos_vars[j] >= net_pos_j, f"abs_net_pos_pos_{j}"
            prob += abs_net_pos_vars[j] >= -net_pos_j, f"abs_net_pos_neg_{j}"

        c_prices = np.array([max(float(getattr(c, "bs_price_usd", 0.0) or 0.0), 1e-8) for c in candidates])
        # Counterparty-specific directional prices (models.Candidate.buy/sell_
        # price_usd, set by base_optimizer.create_candidate from pricing.
        # cpty_pricing) — what the LP actually pays to buy / receives to sell a
        # calibrated counterparty's leg, instead of the single symmetric
        # bs_price_usd above. None (uncalibrated counterparty, or ETH — not
        # calibrated for anyone yet) falls back to bs_price_usd, so this is a
        # no-op everywhere it's used unless the leg's counterparty is
        # calibrated for this asset. c_prices itself is left untouched and
        # still drives every SIZE/exposure measure below (notional caps,
        # collateral cost basis, box-fee notional) — a reference fair value is
        # the right basis for risk sizing regardless of which side trades;
        # only real cash-flow terms (this counterparty's net cash, and the
        # final reported cash_by_counterparty) use the directional prices.
        c_buy_prices = np.array([
            float(bp) if (bp := getattr(c, "buy_price_usd", None)) is not None
            else float(getattr(c, "bs_price_usd", 0.0) or 0.0)
            for c in candidates
        ])
        c_sell_prices = np.array([
            float(sp) if (sp := getattr(c, "sell_price_usd", None)) is not None
            else float(getattr(c, "bs_price_usd", 0.0) or 0.0)
            for c in candidates
        ])
        c_has_cpty_price = np.array([getattr(c, "buy_price_usd", None) is not None for c in candidates])
        # Transaction cost per contract, modelled in VOL POINTS:
        #   cost = |vega| × VOLpts
        # vega is USD per 1 vol-point per contract; VOLpts is a per-counterparty
        # one-way (half-spread-from-mid) bid-ask width in implied-vol points,
        # entered manually per counterparty (resolved the same way as
        # collateral_tier_free_pct/cash_neutrality_factor). Replaces the earlier
        # delta-scaled %-of-price model. Each executed leg (buy OR sell) is
        # charged once, so a round trip costs 2× naturally.
        c_vegas = np.array([abs(float(getattr(c, "vega", 0.0) or 0.0)) for c in candidates])
        c_vol_pts = np.array([
            self._resolve(bid_ask_vol_pts, getattr(c, "counterparty", ""), default=0.75)
            for c in candidates
        ])
        # A calibrated counterparty's buy/sell prices already embed their real
        # bid-ask spread (e.g. Keyrock FIL: ~116% bid / ~163-185% ask) — charging
        # VOLpts on top would double-count that spread as a separate friction.
        c_vol_pts = np.where(c_has_cpty_price, 0.0, c_vol_pts)
        # A perp carries zero vega by construction, so the vol-points formula
        # above would price it as free to trade. Cost it instead as bps of
        # notional (price x qty) — the convention already used for perps
        # elsewhere in this codebase (e.g. optimizer_v3._build_roll_unwind_trades'
        # notional_cost, and the legacy OptimizerV2.compute_costs).
        is_perp = np.array([getattr(c, "opt", "") == "F" for c in candidates])
        c_perp_bps = np.array([
            self._resolve(perp_cost_bps, getattr(c, "counterparty", ""), default=2.0)
            for c in candidates
        ])
        c_costs = np.where(is_perp, c_prices * c_perp_bps / 10_000.0, c_vegas * c_vol_pts)

        # Composite unwind: legs of a multi-leg deal (see
        # base_optimizer.get_composite_groups) are forced to trade in
        # lockstep — one "how much of this deal is still on" variable per
        # composite, rather than letting the LP cherry-pick individual legs —
        # and their shared transaction cost is repriced off the composite's
        # NET vega instead of summing each leg's own |vega| independently
        # (same package-pricing idea as optimizer_v3._structure_leg_costs_usd,
        # applied here to a HELD structure instead of a newly proposed one).
        # Members are candidate indices into `candidates` (all must be plain,
        # single-leg Candidates with existing_qty != 0 — see caller).
        #
        # The net-vega discount below is applied to a SEPARATE c_trade_costs
        # array, used only for the trading_cost term (the cost of actually
        # executing the unwind) — never to c_costs itself, which also feeds
        # collateral_cost (the holding-cost penalty on gross position, in the
        # non-tiered branch below). Discounting c_costs directly would make an
        # untouched composite look cheaper to keep holding too, which cuts
        # against the whole point of this feature: it should make unwinding a
        # composite cheaper, not make leaving it alone cheaper.
        c_trade_costs = c_costs.copy()
        composite_vars: dict = {}
        if composite_groups:
            for cid, members in composite_groups.items():
                members = [j for j in members if 0 <= j < n_candidates]
                if len(members) < 2:
                    continue
                if any(not tradeable[j] for j in members):
                    # A leg with no liquidity can't trade at all — forcing the
                    # rest of the composite to move in lockstep with a leg
                    # that's pinned at zero would just freeze the whole
                    # composite. Leave every leg independent instead.
                    continue
                r = pulp.LpVariable(f"composite_remaining_{cid}", lowBound=0, upBound=1, cat="Continuous")
                composite_vars[cid] = r
                for j in members:
                    prob += (
                        buy_vars[j] - sell_vars[j] == (r - 1.0) * float(existing_qty[j]),
                        f"composite_link_{cid}_{j}",
                    )
                leg_exposure = [
                    float(existing_qty[j]) * float(getattr(candidates[j], "vega", 0.0) or 0.0)
                    for j in members
                ]
                total_abs_exposure = sum(abs(x) for x in leg_exposure)
                discount = abs(sum(leg_exposure)) / total_abs_exposure if total_abs_exposure > 1e-9 else 0.0
                for j in members:
                    c_trade_costs[j] *= discount
                # Put-call parity makes a box's (long call/short put at one
                # strike, the reverse at another) net vega exactly zero, so
                # the discount above prices it at ~0 — correct for what vega
                # can see, but a box is still 4 real fills against the
                # counterparty's real bid-ask, priced by dealers as bps of
                # notional (an implied-rate spread on the synthetic loan),
                # same convention already used for a newly-built box in
                # optimizer_v3._build_box_cash_neutralizer_trades. Add that
                # floor back in whenever the discount has all but zeroed the
                # cost out, using each leg's own price as the notional base
                # (mirrors the perp bps-of-notional cost above).
                if discount <= _BOX_LIKE_DISCOUNT_THRESHOLD:
                    for j in members:
                        box_fee_bp = self._resolve(
                            box_fee_bps, getattr(candidates[j], "counterparty", ""), default=0.0,
                        )
                        c_trade_costs[j] += float(c_prices[j]) * float(box_fee_bp or 0.0) / 10_000.0

        # An exchange's own fee per contract (c_fee_usd, one per candidate, its legs summed;
        # optimizer_v3.exchange_fee_usd): paid on every fill whatever the structure, so it is
        # added after the composite's net-vega discount, and only to the trading cost, never
        # to the holding cost (c_costs), since holding a position pays no fee.
        if c_fee_usd is not None:
            c_trade_costs = c_trade_costs + np.asarray(c_fee_usd, dtype=float)

        # Saturate mu_factor so holding cost ≤ 1 × price × qty at any mu_factor.
        # effective_mu → 1 as mu_factor → ∞, so the LP never unwinds purely for collateral
        # (holding cost < trading cost always); unwinding happens only when profile improvement
        # covers the residual net cost (1 − effective_mu) × price × qty.
        effective_mu = mu_factor / (1.0 + mu_factor)

        # Build cp → candidate index map (used by tiered collateral and exposure constraints).
        cp_indices: dict[str, list[int]] = {}
        for j, c in enumerate(candidates):
            cp = getattr(c, "counterparty", "")
            cp_indices.setdefault(cp, []).append(j)

        profile_error_t0 = pulp.lpSum(
            float(spot_weights[i]) * (float(downside_factor) * shortfall_vars[i] + surplus_vars[i])
            for i in range(n_spots)
        )
        if use_t90:
            profile_error_t90 = pulp.lpSum(
                float(spot_weights[i]) * (float(downside_factor) * shortfall_vars_90[i] + surplus_vars_90[i])
                for i in range(n_spots)
            )
            profile_error = (1.0 - float(t90_weight)) * profile_error_t0 + float(t90_weight) * profile_error_t90
        else:
            profile_error = profile_error_t0
        trading_cost = pulp.lpSum(float(c_trade_costs[j]) * (buy_vars[j] + sell_vars[j]) for j in range(n_candidates))

        tiered_mode = collateral_tier_mu is not None
        tier_vars: dict = {}  # cp → (t_base, t_steep, mu_base, mu_steep) — populated when tiered_mode
        if tiered_mode:
            # Piecewise-linear collateral cost per counterparty.
            # Tier 0 (cheap): gross notional up to G0_cp × (1 + free_pct) — penalised at effective_mu.
            # Tier 1 (steep): gross notional above that ceiling — penalised at effective_mu_steep.
            # Negative free_pct pushes the LP to reduce exposure (ceiling < current gross).
            # free_pct and mu_steep can be per-CP (dict) or a scalar applied to all CPs.
            for cp, indices in cp_indices.items():
                g0 = float(sum(abs(existing_qty[j]) * float(c_prices[j]) for j in indices))
                free_pct = self._resolve(collateral_tier_free_pct, cp, default=0.0)
                g_free = g0 * (1.0 + free_pct)
                mu_steep_cp = mu_factor + self._resolve(collateral_tier_mu, cp, default=0.07)
                effective_mu_steep = mu_steep_cp / (1.0 + mu_steep_cp)

                if g0 == 0.0:
                    t_base = pulp.LpVariable(f"tier_base_{cp}", lowBound=0, cat="Continuous")
                else:
                    t_base = pulp.LpVariable(f"tier_base_{cp}", lowBound=0, upBound=max(g_free, 0.0), cat="Continuous")
                t_steep = pulp.LpVariable(f"tier_steep_{cp}", lowBound=0, cat="Continuous")
                tier_vars[cp] = (t_base, t_steep, 0.0, effective_mu_steep)

                gross_notional_cp = pulp.lpSum(abs_net_pos_vars[j] * float(c_prices[j]) for j in indices)
                prob += t_base + t_steep == gross_notional_cp, f"tier_link_{cp}"

            collateral_cost = pulp.lpSum(
                mu_b * t_base + mu_s * t_steep
                for (t_base, t_steep, mu_b, mu_s) in tier_vars.values()
            )
        else:
            # Flat collateral cost: uniform penalty on absolute net position across all candidates.
            collateral_cost = pulp.lpSum(
                effective_mu * float(c_costs[j]) * abs_net_pos_vars[j] for j in range(n_candidates)
            )

        # Per-counterparty cash-neutrality penalty: premium paid (buys) vs.
        # premium collected (sells) — across the LP's own trades AND any
        # forced/DTE roll unwinds already locked in for that counterparty
        # (fixed before the LP runs, passed in as a constant offset so the LP
        # can actually counterbalance them, not just its own candidates) —
        # should roughly net to zero, so the desk isn't wiring cash to fund
        # trades it could have self-funded. Soft cost, not a hard constraint —
        # an equality would often be infeasible or force away a better risk
        # fit just to balance cash exactly. 0 (default) disables it.
        # Union with cp_indices: a forced roll can target a counterparty with
        # no tradeable candidates in this run (manual-selection mode bypasses
        # the counterparty filter) — still worth surfacing in the cost/report
        # even though the LP has nothing of its own to counterbalance it with.
        cash_cps = set(cp_indices) | set((forced_cash_by_counterparty or {}).keys())
        cash_imbalance_vars: dict[str, "pulp.LpVariable"] = {}
        for cp in cash_cps:
            indices = cp_indices.get(cp, [])
            forced_cash_cp = float((forced_cash_by_counterparty or {}).get(cp, 0.0))
            net_cash_cp = forced_cash_cp + pulp.lpSum(
                buy_vars[j] * float(c_buy_prices[j]) - sell_vars[j] * float(c_sell_prices[j])
                for j in indices
            )
            imbalance = pulp.LpVariable(f"cash_imbalance_{cp}", lowBound=0, cat="Continuous")
            prob += imbalance >= net_cash_cp, f"cash_imbalance_pos_{cp}"
            prob += imbalance >= -net_cash_cp, f"cash_imbalance_neg_{cp}"
            cash_imbalance_vars[cp] = imbalance

        cash_neutrality_cost = pulp.lpSum(
            self._cash_neutrality_rate(cp, cash_neutrality_factor, box_fee_bps) * imbalance
            for cp, imbalance in cash_imbalance_vars.items()
        )

        # Per-counterparty loss cap: the profile_error term above is a
        # FLEET-WIDE fit — a big loss with one counterparty on some move can be
        # invisible to the objective if it's netted out by a gain elsewhere,
        # even though that counterparty can't see the other side of the book
        # and would still object to the position (e.g. demand extra collateral)
        # on its own. This is a HARD floor, not a soft cost: for each CP with a
        # floor, its existing non-rolled book + its own share of this run's
        # trades may never be worth more than the floor less than it is today,
        # at any spot on the ladder. Two independent sources feed the floor,
        # combined by taking whichever is tighter at each spot:
        #   - max_cp_loss_usd: a flat manual $ number (same at every spot).
        #   - collateral_floor_by_cp: an actual posted-collateral curve (USD
        #     cash + native-asset qty x that spot on the SAME ladder), so
        #     native-asset collateral is marked down exactly where the loss is
        #     worst — capturing wrong-way risk instead of a flat $ guess.
        # Neither present (both None/empty) disables this entirely. Unlike the
        # soft weights elsewhere in this objective, too tight a floor here
        # (relative to the other constraints) can make the LP infeasible
        # outright rather than just trading off against a worse fit.
        # collateral_floor_by_cp only participates in ENFORCEMENT when
        # enforce_collateral_floor is set — it's always available below for
        # the (purely informational) cp_worst_case_net diagnostic regardless,
        # so you can see the collateral-adjusted worst case without forcing
        # the LP to trade around it.
        applied_floor_min: dict[str, float] = {}
        if base_stress_by_cp and (max_cp_loss_usd is not None or (enforce_collateral_floor and collateral_floor_by_cp)):
            for cp, indices in cp_indices.items():
                base_cp = base_stress_by_cp.get(cp)
                if base_cp is None:
                    continue
                manual_cap = (
                    self._resolve(max_cp_loss_usd, cp, default=None)
                    if max_cp_loss_usd is not None else None
                )
                coll_floor = (collateral_floor_by_cp or {}).get(cp) if enforce_collateral_floor else None
                if manual_cap is None and coll_floor is None:
                    continue
                floor_curve = np.full(n_spots, np.inf)
                if coll_floor is not None:
                    floor_curve = np.minimum(floor_curve, np.asarray(coll_floor, dtype=float))
                if manual_cap is not None:
                    floor_curve = np.minimum(floor_curve, abs(float(manual_cap)))
                for i in range(n_spots):
                    cp_trade_payoff_i = pulp.lpSum(
                        (buy_vars[j] - sell_vars[j]) * float(c_payoffs[j][i]) for j in indices
                    )
                    cp_total_i = float(base_cp[i]) + cp_trade_payoff_i
                    prob += cp_total_i >= -float(floor_curve[i]), f"cp_loss_cap_{cp}_{i}"
                applied_floor_min[cp] = float(np.min(floor_curve))

        # Carry: the whole book's (non-rolled legs + this run's trades) theta
        # run-rate over the carry horizon — see optimizer_v3.run_lp; c_decay is
        # per unit of each candidate, base_decay the fixed part the LP cannot
        # touch. carry_weight charges each dollar of net decay like a dollar of
        # trading cost; one-sided, so
        # a book that earns decay is not rewarded for selling more optionality.
        # max_carry_usd is a HARD cap on the same number — like Max CP Loss,
        # too tight a cap makes the run infeasible rather than a worse fit.
        carry_cost = 0.0
        if c_decay is not None and (carry_weight or max_carry_usd is not None):
            carry_after = float(base_decay) + pulp.lpSum(
                (buy_vars[j] - sell_vars[j]) * float(c_decay[j])
                for j in range(n_candidates) if c_decay[j]
            )
            if carry_weight:
                carry_burn = pulp.LpVariable("carry_burn", lowBound=0, cat="Continuous")
                prob += carry_burn >= carry_after, "carry_burn"
                carry_cost = float(carry_weight) * carry_burn
            if max_carry_usd is not None:
                prob += carry_after <= float(max_carry_usd), "max_carry"

        # Aggregate collateral survival (see optimizer_v3.run_lp): at every spot
        # in the mask, the collateral posted across ALL counterparties (haircut,
        # own-asset collateral marked at that spot) must cover the sum of each
        # counterparty's netted liability max(0, -value). Collateral moves
        # freely between counterparties, so only the aggregate is constrained;
        # the netting is still per counterparty, as each one margins its own
        # set. t >= -value and t >= 0 with sum(t) <= collateral is the exact LP
        # form of sum(max(0, -value)) <= collateral.
        if aggregate_collateral:
            agg_idx = [i for i, on in enumerate(aggregate_collateral["mask"]) if on]
            cand_by_cp: dict[str, list[int]] = {}
            for j, c in enumerate(candidates):
                cand_by_cp.setdefault(str(getattr(c, "counterparty", "") or "").strip().lower(), []).append(j)
            for i in agg_idx:
                owed_terms = []
                for k, (cp, value) in enumerate(aggregate_collateral["value_by_cp"].items()):
                    t = pulp.LpVariable(f"agg_owed_{k}_{i}", lowBound=0, cat="Continuous")
                    trade_i = pulp.lpSum((buy_vars[j] - sell_vars[j]) * float(c_payoffs[j][i])
                                         for j in cand_by_cp.get(cp, []))
                    prob += t >= -(float(value[i]) + trade_i), f"agg_owed_{k}_{i}"
                    owed_terms.append(t)
                prob += pulp.lpSum(owed_terms) <= float(aggregate_collateral["collateral"][i]), f"agg_collateral_{i}"

        # Pillar anchor: at every horizon listed, the trades' combined P&L at
        # today's spot (value then minus price now, per unit), plus the fixed
        # P&L of the rolled positions' unwinds, must not be negative.
        for days, pnl, offset in (pillar_anchor or []):
            prob += pulp.lpSum((buy_vars[j] - sell_vars[j]) * float(pnl[j])
                               for j in range(n_candidates) if pnl[j]) >= -float(offset), f"pillar_anchor_{days}"

        transfer_model = None
        transfer_cost = 0.0
        if collateral_transfer:
            transfer_model = self._add_collateral_transfers(
                prob, collateral_transfer, buy_vars, sell_vars, cp_indices, n_spots)
            transfer_cost = transfer_model["cost"]

        prob += (lam_factor * profile_error + trading_cost + collateral_cost
                 + cash_neutrality_cost + transfer_cost + carry_cost)

        # Per-counterparty signed net notional constraint (existing + net new <= max).
        if max_exposure_by_counterparty:
            for cp, max_exp in max_exposure_by_counterparty.items():
                indices = cp_indices.get(cp, [])
                if not indices:
                    continue
                existing_exp_cp = float(sum(existing_qty[j] * float(candidates[j].bs_price_usd or 0.0) for j in indices))
                prob += (
                    existing_exp_cp + pulp.lpSum(
                        (buy_vars[j] - sell_vars[j]) * float(candidates[j].bs_price_usd or 0.0)
                        for j in indices
                    ) <= float(max_exp),
                    f"collateral_{cp}",
                )

        # Per-counterparty gross notional constraint: sum(|final_qty| × price) <= cap.
        # Uses abs_net_pos_vars (already linearised above), so no extra binary variables needed.
        if max_gross_exposure_by_counterparty:
            for cp, max_gross in max_gross_exposure_by_counterparty.items():
                indices = cp_indices.get(cp, [])
                if not indices:
                    continue
                prob += (
                    pulp.lpSum(abs_net_pos_vars[j] * float(c_prices[j]) for j in indices) <= float(max_gross),
                    f"gross_collateral_{cp}",
                )

        # Exchange margin (see optimizer_v3.deribit_margin_used), one constraint per exchange
        # account (Deribit, OKX): the initial margin this run's legs there add, standard
        # margin, each instrument on its own, may not pass that account's limit_usd. Exact LP
        # form of the max()es: s >= -final, s >= 0 (short contracts), p >= final - held long,
        # p >= 0 (new long contracts), a >= |final| (perp); only <= constraints use them, so
        # the solver can always set them exact. ``deribit_margin`` is the one-account form.
        margins = list(exchange_margins or [])
        if deribit_margin:
            margins.append({"venue": "deribit", **deribit_margin})
        for m in margins:
            tag = "dbt" if m["venue"] == "deribit" else str(m["venue"])
            terms, fixed = [], 0.0
            for k, (name, leg) in enumerate(m["legs"].items()):
                e = float(leg["existing"])
                final = e + pulp.lpSum(sign * (buy_vars[j] - sell_vars[j]) for j, sign in leg["members"])
                if leg["perp"]:
                    a = pulp.LpVariable(f"{tag}_perp_{k}", lowBound=0, cat="Continuous")
                    prob += a >= final, f"{tag}_perp_pos_{k}"
                    prob += a >= -final, f"{tag}_perp_neg_{k}"
                    terms.append(float(leg["im"]) * a)
                    fixed += float(leg["im"]) * abs(e)
                    continue
                s_ = pulp.LpVariable(f"{tag}_short_{k}", lowBound=0, cat="Continuous")
                prob += s_ >= -final, f"{tag}_short_{k}"
                terms.append(float(leg["im"]) * s_)
                fixed += float(leg["im"]) * max(0.0, -e)
                if leg["premium"]:
                    p = pulp.LpVariable(f"{tag}_long_{k}", lowBound=0, cat="Continuous")
                    prob += p >= final - max(0.0, e), f"{tag}_long_{k}"
                    terms.append(float(leg["premium"]) * p)
            if terms:
                name = "deribit_margin" if m["venue"] == "deribit" else f"{m['venue']}_margin"
                prob += pulp.lpSum(terms) - fixed <= float(m["limit_usd"]), name

        # The transfer fee is a fixed $ per transfer, so the transfer model adds
        # binaries; give branch-and-bound room beyond the pure LP's 1s budget.
        self._solve_problem(prob, "PULP_CBC_CMD",
                            time_limit=10 if transfer_model and transfer_model["binaries"] else 1)

        if prob.status != pulp.LpStatusOptimal:
            print(f"CollateralOptimization failed: {pulp.LpStatus[prob.status]}")
            return None

        buy_qty = np.array([pulp.value(v) or 0.0 for v in buy_vars])
        sell_qty = np.array([pulp.value(v) or 0.0 for v in sell_vars])
        net_qty = buy_qty - sell_qty

        c_payoffs_arr = np.array(c_payoffs)  # (n_candidates, n_spots)
        trade_payoff = net_qty @ c_payoffs_arr
        residual_after = np.array(residual_payoff) - trade_payoff
        profile_error_val = float(np.sum(np.array(spot_weights) * np.abs(residual_after)))

        # Objective breakdown
        _profile_err_before = float(np.sum(np.array(spot_weights) * np.abs(residual_payoff)))
        _notional_traded = float(np.sum(c_prices * np.abs(net_qty)))
        _trading_cost_val = float(np.sum(c_trade_costs * (buy_qty + sell_qty)))
        _net_pos = existing_qty + net_qty
        if tiered_mode:
            _tier_base_val = float(sum(pulp.value(t_base) or 0.0 for (t_base, _, _, _) in tier_vars.values()))
            _tier_steep_val = float(sum(pulp.value(t_steep) or 0.0 for (_, t_steep, _, _) in tier_vars.values()))
            _coll_cost_val = float(sum(
                (pulp.value(t_base) or 0.0) * mu_b + (pulp.value(t_steep) or 0.0) * mu_s
                for (t_base, t_steep, mu_b, mu_s) in tier_vars.values()
            ))
            print(f"  LP  profile_err={_profile_err_before:,.0f}→{profile_error_val:,.0f}"
                  f"  notional_traded={_notional_traded:,.0f}"
                  f"  trading_cost={_trading_cost_val:,.0f} ({100*_trading_cost_val/max(_notional_traded,1):.1f}% of notional)"
                  f"  collateral_cost={_coll_cost_val:,.0f}"
                  f"  [tiered: base={_tier_base_val:,.0f}  steep={_tier_steep_val:,.0f}]"
                  f"  (effective_mu={effective_mu:.3f})")
        else:
            _coll_cost_val = float(np.sum(effective_mu * c_costs * np.abs(_net_pos)))
            print(f"  LP  profile_err={_profile_err_before:,.0f}→{profile_error_val:,.0f}"
                  f"  notional_traded={_notional_traded:,.0f}"
                  f"  trading_cost={_trading_cost_val:,.0f} ({100*_trading_cost_val/max(_notional_traded,1):.1f}% of notional)"
                  f"  collateral_cost={_coll_cost_val:,.0f}  (effective_mu={effective_mu:.3f})")
        _n_unwind = int(np.sum((net_qty * existing_qty < 0) & (np.abs(net_qty) > 0.5)))
        _n_new = int(np.sum((existing_qty == 0) & (np.abs(net_qty) > 0.5)))
        _n_frozen = int(np.sum(~tradeable))
        print(f"  LP trades  unwind={_n_unwind}  new={_n_new}  frozen_illiquid={_n_frozen} (|delta|<{min_trade_delta})")

        cash_by_counterparty = {
            cp: (
                float((forced_cash_by_counterparty or {}).get(cp, 0.0))
                + float(np.sum(buy_qty[indices] * c_buy_prices[indices]) - np.sum(sell_qty[indices] * c_sell_prices[indices]))
            )
            for cp, indices in ((cp, cp_indices.get(cp, [])) for cp in cash_cps)
        }
        if any(self._cash_neutrality_rate(cp, cash_neutrality_factor, box_fee_bps) for cp in cash_cps):
            _cash_cost_val = float(sum(
                self._cash_neutrality_rate(cp, cash_neutrality_factor, box_fee_bps) * abs(v)
                for cp, v in cash_by_counterparty.items()
            ))
            print(f"  cash_neutrality_cost={_cash_cost_val:,.0f}  " + "  ".join(
                f"{cp}={v:+,.0f}" for cp, v in cash_by_counterparty.items()
            ))

        # Worst-case stress P&L per counterparty (post-trade), for reporting —
        # same (base_stress_by_cp + this counterparty's own trade payoff) curve
        # the cp_downside penalty above is built from, just read off at its min
        # rather than fed through the shortfall/spot_weights objective.
        #
        # cp_worst_case_net is a DIFFERENT question, computed independently of
        # whether enforce_collateral_floor is on: "worst P&L" and "worst
        # NET position (P&L + collateral value AT THAT SAME SPOT)" don't
        # necessarily happen at the same spot — native-asset collateral moves
        # with the stress too, so a spot where the loss is merely moderate but
        # the same-asset collateral has also cratered can be a worse net
        # outcome than the spot with the single biggest raw loss. Always
        # computed when collateral_floor_by_cp has data for a CP, regardless
        # of whether that floor is actually being enforced as a constraint —
        # this is purely "what does the real cushion-adjusted picture look
        # like," independent of "should the LP be forced to respect it."
        cp_worst_case_stress: dict[str, dict] = {}
        cp_worst_case_net: dict[str, dict] = {}
        if base_stress_by_cp:
            for cp, indices in cp_indices.items():
                base_cp = base_stress_by_cp.get(cp)
                if base_cp is None:
                    continue
                cp_trade_curve = net_qty[indices] @ c_payoffs_arr[indices] if indices else np.zeros(n_spots)
                cp_total_curve = np.asarray(base_cp, dtype=float) + cp_trade_curve
                worst_idx = int(np.argmin(cp_total_curve))
                cp_worst_case_stress[cp] = {
                    "spot": float(spot_ladder[worst_idx]),
                    "pnl": float(cp_total_curve[worst_idx]),
                }

                coll_curve = (collateral_floor_by_cp or {}).get(cp)
                if coll_curve is not None:
                    coll_curve = np.asarray(coll_curve, dtype=float)
                    net_curve = cp_total_curve + coll_curve
                    net_idx = int(np.argmin(net_curve))
                    cp_worst_case_net[cp] = {
                        "spot": float(spot_ladder[net_idx]),
                        "net": float(net_curve[net_idx]),
                        "pnl": float(cp_total_curve[net_idx]),
                        "collateral": float(coll_curve[net_idx]),
                    }
            if cp_worst_case_stress:
                print("  per-CP worst-case stress P&L: " + "  ".join(
                    f"{cp}: {v['pnl']:+,.0f} @ spot={v['spot']:,.4f}" for cp, v in cp_worst_case_stress.items()
                ))
            if cp_worst_case_net:
                print("  per-CP worst-case NET (P&L + collateral): " + "  ".join(
                    f"{cp}: {v['net']:+,.0f} (pnl={v['pnl']:+,.0f}, collateral={v['collateral']:,.0f}) @ spot={v['spot']:,.4f}"
                    for cp, v in cp_worst_case_net.items()
                ))

        # Flag counterparties where the loss floor (manual cap and/or
        # collateral-derived) only "held" by pinning trades at max_qty — the
        # earlier one-dollar-cap experiment showed the LP will happily max out
        # every candidate's group_net at max_qty to chase an unrealistically
        # tight floor rather than come back infeasible, producing a
        # technically-satisfied but practically non-executable trade size.
        # Two conditions must both hold to flag a CP: (a) its floor is
        # actually binding (worst-case stress sits at ~the floor, not
        # comfortably inside it), and (b) at least one of its own legs is
        # pinned at the max_qty group bound — a CP hitting max_qty for
        # unrelated reasons (a big ordinary replacement trade) with a loose
        # floor is not a red flag on its own.
        cp_loss_cap_warnings: list[str] = []
        if applied_floor_min and cp_worst_case_stress:
            maxed_out_cps: set = set()
            if max_qty is not None and leg_groups:
                qty_tol = max(1e-6, 0.01 * float(max_qty))
                for key, members in leg_groups.items():
                    group_net_val = sum(sign * (buy_qty[j] - sell_qty[j]) for j, sign in members)
                    if abs(abs(group_net_val) - float(max_qty)) <= qty_tol:
                        cp = key[3] if len(key) > 3 else None
                        if cp:
                            maxed_out_cps.add(cp)

            for cp, floor in applied_floor_min.items():
                info = cp_worst_case_stress.get(cp)
                if info is None or not np.isfinite(floor):
                    continue
                is_binding = abs(info["pnl"] - (-floor)) <= max(1.0, 0.01 * floor)
                if is_binding and cp in maxed_out_cps:
                    cp_loss_cap_warnings.append(cp)

            if cp_loss_cap_warnings:
                print(f"  ⚠ max_cp_loss_usd only held by pinning trades at max_qty for: {cp_loss_cap_warnings}")

        composite_remaining = {cid: float(pulp.value(r) or 0.0) for cid, r in composite_vars.items()}
        if composite_remaining:
            _n_closed = sum(1 for v in composite_remaining.values() if v <= 0.01)
            print(f"  composite unwind: {len(composite_remaining)} linked deals, {_n_closed} fully closed "
                  f"({ {cid: round(v, 2) for cid, v in composite_remaining.items()} })")

        return {
            "net_qty": net_qty,
            "trade_payoff": trade_payoff,
            "profile_error": profile_error_val,
            "cash_by_counterparty": cash_by_counterparty,
            "cp_worst_case_stress": cp_worst_case_stress,
            "cp_worst_case_net": cp_worst_case_net,
            "cp_loss_cap_warnings": cp_loss_cap_warnings,
            "composite_remaining": composite_remaining,
            # The LP's own view; run_lp re-plans on the final book for display.
            "collateral_transfers": (
                self._collateral_transfer_report(transfer_model, net_qty, collateral_transfer,
                                                 verbose=False)
                if transfer_model else None
            ),
        }

    # ── Collateral transfers ──────────────────────────────────────────────
    #
    # Collateral posted with a counterparty other than the hub (Flowdesk)
    # carries a holding cost; at the hub it is free. Each counterparty with
    # exposure in this book must keep what we would owe it at today's spot,
    # plus a buffer — how counterparties actually call margin. The LP may move
    # collateral directly between any two counterparties, per asset, at a
    # fixed fee per transfer. So whatever a counterparty does not need goes to
    # the hub, a counterparty that is short is topped up straight from
    # whoever has spare, and — the part that touches the trades — every dollar
    # a trade adds to what we owe a non-hub counterparty is collateral that
    # must stay there and keep costing carry.
    #
    # Owed = max(0, -V_cp(spot)), V_cp = market value of that counterparty's
    # book (existing + this run's trades) at today's spot: what a counterparty
    # margins against is the value it would owe or be owed, not our P&L since
    # entry. Coverage, linear in the trades and transfers, collateral at
    # today's prices less today's blended haircut (a concentration tier makes
    # the true rate depend on the quantity, which is not linear):
    #     Σ_a (1 - h_a) · P_a · price_a  ≥  -V_cp(spot) + buffer
    #     Σ_a (1 - h_a) · P_a · price_a  ≥  buffer
    # with P_a the post-transfer quantity. A counterparty without exposure in
    # this book has no requirement. One that cannot be covered with what the
    # book holds gets a shortfall at `shortfall_cost` per $ ("post new
    # collateral") rather than making the whole run infeasible — and a
    # counterparty left short may not send anything: a shortfall is new
    # collateral to post, never something to reshuffle between counterparties.

    @staticmethod
    def _add_collateral_transfers(prob, cfg, buy_vars, sell_vars, cp_indices, n_spots):
        hub = cfg["hub"]
        posted = cfg["posted"]                       # {cp: {asset: qty}} — this book's allocation
        price_today = cfg["price_today"]             # {asset: usd}
        haircuts = cfg.get("haircuts") or {}         # {cp: {asset: rate}}
        base_value = cfg["base_value_by_cp"]         # {cp: np.ndarray(n_spots)}
        values = cfg["candidate_values"]             # np.ndarray(n_candidates, n_spots)
        carry = float(cfg["carry_rate"])             # fraction of value over the horizon
        buffer = float(cfg["buffer_usd"])
        fee = float(cfg["fee_usd"])
        shortfall_cost = float(cfg["shortfall_cost"])

        assets = sorted({a for by in posted.values() for a, q in by.items() if q})
        others = [cp for cp in posted if cp != hub]

        # Direct transfers between any two counterparties, per asset, sent only
        # from what the sender holds now: no relaying through the hub (or
        # anyone), which would pay the fee and settle twice for one move.
        cps = list(posted)
        flows, bin_vars = {}, {}
        for src in cps:
            for a in assets:
                held = float(posted[src].get(a, 0.0) or 0.0)
                if held <= 0:
                    continue
                for dst in cps:
                    if dst == src:
                        continue
                    tag = f"{src}_{dst}_{a}".replace(" ", "_")
                    f = pulp.LpVariable(f"xfer_{tag}", lowBound=0, upBound=held)
                    flows[(src, dst, a)] = f
                    if fee > 0:
                        z = pulp.LpVariable(f"xfer_on_{tag}", cat="Binary")
                        prob += f <= held * z, f"xfer_fee_link_{tag}"
                        bin_vars[(src, dst, a)] = z

        def qty_after(cp, a):
            q = float(posted.get(cp, {}).get(a, 0.0) or 0.0)
            return (q + pulp.lpSum(f for (s_, d, b), f in flows.items() if d == cp and b == a)
                    - pulp.lpSum(f for (s_, d, b), f in flows.items() if s_ == cp and b == a))

        # A counterparty cannot send more than it holds.
        for cp in cps:
            for a in assets:
                if float(posted[cp].get(a, 0.0) or 0.0) > 0:
                    prob += (pulp.lpSum(f for (s_, d, b), f in flows.items() if s_ == cp and b == a)
                             <= float(posted[cp][a])), f"xfer_held_{cp}_{a}".replace(" ", "_")

        spot_i = int(cfg.get("spot_index", 0))
        shortfall_vars, sending_bins = {}, {}
        for cp in posted:
            idx = cp_indices.get(cp, [])
            base = base_value.get(cp)
            sf = pulp.LpVariable(f"xfer_shortfall_{cp}".replace(" ", "_"), lowBound=0)
            shortfall_vars[cp] = sf
            # No exposure in this book, no requirement and no buffer: whatever
            # it holds can move (the hub included — it only receives).
            if base is None and not idx:
                continue
            rates = haircuts.get(cp, {})
            cover = pulp.lpSum((1.0 - rates.get(a, 0.0)) * float(price_today.get(a, 0.0)) * qty_after(cp, a)
                               for a in assets)
            value_now = (float(base[spot_i]) if base is not None else 0.0) + pulp.lpSum(
                (buy_vars[j] - sell_vars[j]) * float(values[j][spot_i]) for j in idx)
            tag = str(cp).replace(" ", "_")
            prob += cover + sf >= buffer, f"xfer_buffer_{tag}"
            prob += cover + sf >= -value_now + buffer, f"xfer_cover_{tag}"

        # Short means no sending: a per-counterparty "sends" switch. Big-M is
        # far above any shortfall this book can produce (everything posted,
        # everything owed today, the buffer — times ten for this run's trades).
        big_m = 10.0 * (
            sum(float(price_today.get(a, 0.0)) * float(q or 0.0)
                for by in posted.values() for a, q in by.items())
            + sum(abs(float(np.asarray(v)[spot_i])) for v in base_value.values())
            + buffer * max(len(posted), 1)
        )
        for cp in cps:
            out_cp = [(f, a) for (s_, d, a), f in flows.items() if s_ == cp]
            if not out_cp:
                continue
            held_usd = sum(float(price_today.get(a, 0.0)) * float(q or 0.0)
                           for a, q in posted[cp].items())
            sends = pulp.LpVariable(f"xfer_sends_{cp}".replace(" ", "_"), cat="Binary")
            sending_bins[cp] = sends
            prob += (pulp.lpSum(float(price_today.get(a, 0.0)) * f for f, a in out_cp)
                     <= max(held_usd, 1e-9) * sends), f"xfer_sends_link_{cp}".replace(" ", "_")
            prob += shortfall_vars[cp] <= big_m * (1 - sends), f"xfer_short_no_send_{cp}".replace(" ", "_")

        carry_cost = pulp.lpSum(
            carry * float(price_today.get(a, 0.0)) * qty_after(cp, a)
            for cp in others for a in assets
        )
        # A vanishing per-$ charge on every move, so a zero fee never lets the
        # solver send collateral out and straight back in (a free wash). 1e-6,
        # not smaller: CBC treats coefficients much below that as zero.
        churn = 1e-6 * pulp.lpSum(float(price_today.get(a, 0.0)) * f
                                  for (_, _, a), f in flows.items())
        cost = (carry_cost + fee * pulp.lpSum(bin_vars.values())
                + shortfall_cost * pulp.lpSum(shortfall_vars.values()) + churn)
        return {"cost": cost, "flows": flows, "binaries": {**bin_vars, **sending_bins},
                "shortfall": shortfall_vars, "assets": assets, "qty_after": qty_after}

    @classmethod
    def plan_transfers(cls, cfg, value_by_cp) -> dict | None:
        """Transfers for a FIXED book: ``value_by_cp`` is each counterparty's
        final market-value curve on the ladder (trades already decided). The
        LP's own transfer variables steer which trades it picks; this re-plans
        the transfers on the book the run actually proposes, after rounding,
        the box neutralizer and the delta rehedge's perps have changed it."""
        fixed = dict(cfg, base_value_by_cp=value_by_cp,
                     candidate_values=np.zeros((0, cfg["n_spots"])), candidate_cps=[])
        prob = pulp.LpProblem("CollateralTransfers", pulp.LpMinimize)
        model = cls._add_collateral_transfers(prob, fixed, [], [], {}, cfg["n_spots"])
        prob += model["cost"]
        prob.solve(pulp.PULP_CBC_CMD(msg=False, timeLimit=10))
        if prob.status != pulp.LpStatusOptimal:
            print(f"Collateral transfer plan failed: {pulp.LpStatus[prob.status]}")
            return None
        return cls._collateral_transfer_report(model, np.zeros(0), fixed)

    @staticmethod
    def _collateral_transfer_report(model, net_qty, cfg, verbose: bool = True) -> dict:
        hub = cfg["hub"]
        posted = cfg["posted"]
        price_today = cfg["price_today"]
        haircuts = cfg.get("haircuts") or {}
        assets = model["assets"]
        carry = float(cfg["carry_rate"])
        fee = float(cfg["fee_usd"])
        values = np.asarray(cfg["candidate_values"], dtype=float)
        cp_of = cfg["candidate_cps"]

        transfers = []
        for (src, dst, a), var in model["flows"].items():
            q = float(pulp.value(var) or 0.0)
            if q <= 1e-6:
                continue
            transfers.append({"from": src, "to": dst, "asset": a, "qty": round(q, 6),
                              "usd": round(q * float(price_today.get(a, 0.0)), 2)})
        transfers.sort(key=lambda t: -t["usd"])

        def value_usd(cp, after: bool) -> float:
            total = 0.0
            for a in assets:
                q = (pulp.value(model["qty_after"](cp, a)) if after
                     else float(posted.get(cp, {}).get(a, 0.0) or 0.0))
                total += float(q or 0.0) * float(price_today.get(a, 0.0))
            return total

        spot_i = int(cfg.get("spot_index", 0))
        exposed = set(cfg["base_value_by_cp"]) | set(cp_of)
        by_cp = {}
        for cp in posted:
            idx = [j for j, c in enumerate(cp_of) if c == cp]
            value_now = float(np.asarray(cfg["base_value_by_cp"].get(cp, np.zeros(cfg["n_spots"])),
                                         dtype=float)[spot_i])
            if idx and values.size:
                value_now += float(net_qty[idx] @ values[idx][:, spot_i])
            owed = max(0.0, -value_now)
            rates = haircuts.get(cp, {})
            cover = sum((1.0 - rates.get(a, 0.0)) * float(price_today.get(a, 0.0))
                        * float(pulp.value(model["qty_after"](cp, a)) or 0.0) for a in assets)
            by_cp[cp] = {
                "posted_before_usd": round(value_usd(cp, False), 2),
                "posted_after_usd": round(value_usd(cp, True), 2),
                "posted_after_qty": {a: round(float(pulp.value(model["qty_after"](cp, a)) or 0.0), 6)
                                     for a in assets},
                # What we would owe it at today's spot — the requirement.
                "requirement_today_usd": round(owed, 2),
                # Haircut collateral after transfers minus (owed + buffer).
                # None for a counterparty with no exposure in this book.
                "headroom_usd": round(cover - owed - float(cfg["buffer_usd"]), 2) if cp in exposed else None,
                "shortfall_usd": round(float(pulp.value(model["shortfall"][cp]) or 0.0), 2),
                "is_hub": cp == hub,
            }
        carry_before = sum(carry * v["posted_before_usd"] for cp, v in by_cp.items() if cp != hub)
        carry_after = sum(carry * v["posted_after_usd"] for cp, v in by_cp.items() if cp != hub)
        fees = fee * len({(t["from"], t["to"], t["asset"]) for t in transfers})
        report = {
            "hub": hub,
            "transfers": transfers,
            "by_counterparty": by_cp,
            "carry_before_usd": round(carry_before, 2),
            "carry_after_usd": round(carry_after, 2),
            "fees_usd": round(fees, 2),
            "horizon_days": cfg.get("horizon_days"),
        }
        if not verbose:
            return report
        print("=== Collateral transfers ===")
        for t in transfers:
            print(f"  {t['from']:>12s} -> {t['to']:<12s} {t['qty']:>16,.2f} {t['asset']:<5s} (${t['usd']:,.0f})")
        for cp, v in by_cp.items():
            print(f"  {cp:20s} posted {v['posted_before_usd']:>14,.0f} -> {v['posted_after_usd']:>14,.0f}"
                  f"  owed today {v['requirement_today_usd']:>14,.0f}"
                  f"  headroom {v['headroom_usd'] or 0:>14,.0f}  shortfall {v['shortfall_usd']:>12,.0f}")
        print(f"  carry over horizon {carry_before:,.0f} -> {carry_after:,.0f}  fees {fees:,.0f}")
        return report

    def _solve_problem(self, prob, algo, time_limit=1):
        if algo == "PULP_CBC_CMD":
            prob.solve(pulp.PULP_CBC_CMD(msg=False, timeLimit=time_limit))
        elif algo == "HiGHS":
            prob.solve(pulp.HiGHS(msg=False, timeLimit=time_limit))
        else:
            raise ValueError(f"Invalid algo: {algo}")
        return prob.status
