"""Step 4: dynamic occupancy model per species, with observation effort (step 3).

Time steps are periods of `period_years` years. Hidden state z[c, t] in {0, 1}: species present in
cell c in period t; per cell a two-state Markov chain (hidden Markov model), coupled to the
neighbouring cells:
    P(z[c,0] = 1)                 = psi0
    P(z[c,t] = 1 | z[c,t-1] = 0)  = gamma[c,t] = 1 - (1 - gamma0) * prod_n (1 - gamma1 * z[n,t-1])
    P(z[c,t] = 0 | z[c,t-1] = 1)  = eps
gamma0: colonisation from nowhere (introductions, jumps); gamma1: from each occupied neighbour
(spread); eps: local extinction (all per period).
Observation y[c, t] = 1 if the cell has records meeting `occupancy.presence` in any year of t:
    P(y = 1 | z = 1) = p[c,t] = 1 - exp(-q * E[c,t]),   P(y = 1 | z = 0) = 0
E = effort from step 3 summed over the period: the species' class without its own records if at
least `effort.min_other_species` species and `effort.min_other_records` records remain, else all
species (without its own). q = the species' detectability per unit of effort.

Fitting: EM for the posterior mode (MAP), with priors because presence-only records give no repeat
surveys to separate detection from occupancy: Beta priors on eps (stated per year) and psi0,
log-normal on q around 1 / median effort at detections. E-step: forward-backward per cell
(vectorised over cells), the neighbour term from the neighbours' current occupancy probabilities
(mean-field approximation). M-step: closed form for psi0 and eps, L-BFGS with analytic gradient
for (gamma0, gamma1), bounded 1-D search for q. Iterates until the relative change of the log
posterior is below `tol`; decreases (possible under mean-field) are counted.
Cells modelled: those with records plus `rings` H3 rings around them; beyond, z = 0.

Output, written per species as soon as it is fitted (data/occupancy/):
- <key>.parquet: h3, u (UTINYINT[], occupancy probability per period, scaled 0-255), observed
- <key>.json: parameters (also per year), convergence, effort group and diagnostics: occupied and
  recorded cells per period, and the range-radius spread speed in Europe and worldwide.

Usage: 04_occupancy.py [specieskey ...]   (default: all species)
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import numpy as np
import yaml
from scipy.optimize import minimize, minimize_scalar

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUT = DATA / "occupancy"
TINY = 1e-12
EUROPE = (-25.0, 45.0, 34.0, 72.0)  # lon min, lon max, lat min, lat max: for the validation speed


def forward_backward(y, p, gamma, psi0, eps):
    """Scaled forward-backward for n independent 2-state chains of length T (given gamma).
    Returns posterior P(z=1) per cell-period, expected transitions xi[from][to] (n, T-1), loglik."""
    n, T = y.shape
    e0 = (y == 0).astype(float)                # P(y | z = 0)
    e1 = np.where(y == 1, p, 1 - p)            # P(y | z = 1)
    a = np.empty((n, T, 2))
    c = np.empty((n, T))
    f = np.stack([(1 - psi0) * e0[:, 0], psi0 * e1[:, 0]], axis=1)
    c[:, 0] = f.sum(1)
    a[:, 0] = f / c[:, 0, None]
    for t in range(1, T):
        g = gamma[:, t]
        pred0 = a[:, t - 1, 0] * (1 - g) + a[:, t - 1, 1] * eps
        pred1 = a[:, t - 1, 0] * g + a[:, t - 1, 1] * (1 - eps)
        f = np.stack([pred0 * e0[:, t], pred1 * e1[:, t]], axis=1)
        c[:, t] = f.sum(1)
        a[:, t] = f / c[:, t, None]
    b = np.ones((n, T, 2))
    xi = np.empty((2, 2, n, T - 1))
    for t in range(T - 1, 0, -1):
        g = gamma[:, t]
        w0, w1 = e0[:, t] * b[:, t, 0], e1[:, t] * b[:, t, 1]
        A = ((1 - g, g), (np.full(n, eps), np.full(n, 1 - eps)))  # A[from][to]
        for i in (0, 1):
            xi[i, 0, :, t - 1] = a[:, t - 1, i] * A[i][0] * w0 / c[:, t]
            xi[i, 1, :, t - 1] = a[:, t - 1, i] * A[i][1] * w1 / c[:, t]
        b[:, t - 1, 0] = (A[0][0] * w0 + A[0][1] * w1) / c[:, t]
        b[:, t - 1, 1] = (A[1][0] * w0 + A[1][1] * w1) / c[:, t]
    u = a[:, :, 1] * b[:, :, 1] / (a * b).sum(2)
    return u, xi, float(np.log(c).sum())


def neighbours_at(u, nb):
    """Occupancy probability of each cell's 6 neighbours per period (0 outside the domain): (n, 6, T)."""
    return np.where(nb[:, :, None] >= 0, u[np.maximum(nb, 0)], 0.0)


def beta_ab(prior):
    return prior["mean"] * prior["strength"], (1 - prior["mean"]) * prior["strength"]


def fit_species(y, E, nb, cfg):
    n, T = y.shape
    P = cfg["period_years"]
    pr = cfg["priors"]
    # eps prior is stated per year: convert its mean to the period
    eps_prior = dict(pr["eps"], mean=1 - (1 - pr["eps"]["mean"]) ** P)
    ae, be = beta_ab(eps_prior)
    ap, bp = beta_ab(pr["psi0"])
    log_q0 = -np.log(max(np.median(E[y == 1]) if (y == 1).any() else 1.0, TINY))
    psi0, gamma0, gamma1, eps, q = pr["psi0"]["mean"], 0.001, 0.1, eps_prior["mean"], float(np.exp(log_q0))
    u = y.astype(float)  # start: occupied where seen
    trace, decreases, converged = [], 0, False

    def log_prior():
        return ((ae - 1) * np.log(eps) + (be - 1) * np.log1p(-eps) + (ap - 1) * np.log(psi0)
                + (bp - 1) * np.log1p(-psi0) - (np.log(q) - log_q0) ** 2 / (2 * pr["log_q_sd"] ** 2))

    for _ in range(cfg["max_iter"]):
        p = 1 - np.exp(-q * E)
        s_nb = np.log1p(-gamma1 * neighbours_at(u, nb)).sum(1)
        gamma = 1 - (1 - gamma0) * np.exp(np.concatenate([np.zeros((n, 1)), s_nb[:, :-1]], axis=1))
        u, xi, ll = forward_backward(y, p, gamma, psi0, eps)
        obj = ll + log_prior()
        if trace and obj < trace[-1] - 1e-9 * abs(trace[-1]):
            decreases += 1
        if trace and abs(obj - trace[-1]) < cfg["tol"] * abs(trace[-1]):
            trace.append(obj)
            converged = True
            break
        trace.append(obj)

        # M-step (MAP)
        psi0 = float(np.clip((u[:, 0].sum() + ap - 1) / (n + ap + bp - 2), 1e-6, 1 - 1e-6))
        eps = float(np.clip((xi[1, 0].sum() + ae - 1) / (xi[1].sum() + ae + be - 2), 1e-6, 1 - 1e-6))
        x01, x00 = xi[0, 1], xi[0, 0]
        un = neighbours_at(u, nb)[:, :, :-1]  # neighbours at t-1
        # cell-periods without occupied neighbours only depend on gamma0: reduce them to two sums
        active = un.sum(1) > 1e-9
        a01, a00 = x01[~active].sum(), x00[~active].sum()
        un_a = un.transpose(0, 2, 1)[active]  # (k, 6)
        x01_a, x00_a = x01[active], x00[active]

        def neg_col(theta):
            """Negative expected log-likelihood of the 0 -> * transitions and its gradient
            with respect to (logit gamma0, logit gamma1)."""
            g0, g1 = 1 / (1 + np.exp(-theta))
            s = np.log1p(-g1 * un_a).sum(1)
            es = np.exp(s)
            g = np.clip(1 - (1 - g0) * es, TINY, 1)
            ll_c = (x01_a * np.log(g) + x00_a * (np.log1p(-g0) + s)).sum() + a01 * np.log(g0) + a00 * np.log1p(-g0)
            ds_dg1 = (-un_a / (1 - g1 * un_a)).sum(1)
            d_g0 = (x01_a * es / g).sum() - x00_a.sum() / (1 - g0) + a01 / g0 - a00 / (1 - g0)
            d_g1 = (ds_dg1 * (x00_a - x01_a * (1 - g0) * es / g)).sum()
            return -ll_c, -np.array([d_g0 * g0 * (1 - g0), d_g1 * g1 * (1 - g1)])

        th = minimize(neg_col, np.log([gamma0 / (1 - gamma0), gamma1 / (1 - gamma1)]), jac=True,
                      method="L-BFGS-B", bounds=[(-20, 5), (-20, 5)], options={"maxiter": 100}).x
        gamma0, gamma1 = (1 / (1 + np.exp(-th))).tolist()

        def neg_det(logq):
            pp = np.clip(1 - np.exp(-np.exp(logq) * E), TINY, 1 - 1e-9)
            return (-(u * np.where(y == 1, np.log(pp), np.log1p(-pp))).sum()
                    + (logq - log_q0) ** 2 / (2 * pr["log_q_sd"] ** 2))

        q = float(np.exp(minimize_scalar(neg_det, bounds=(log_q0 - 8, log_q0 + 8), method="bounded").x))

    per_year = lambda r: 1 - (1 - r) ** (1 / P)
    return u, dict(psi0=psi0, gamma0=gamma0, gamma1=gamma1, eps=eps, q=q,
                   eps_per_year=per_year(eps), gamma0_per_year=per_year(gamma0), gamma1_per_year=per_year(gamma1),
                   log_posterior=trace[-1], iterations=len(trace), converged=converged, decreases=decreases)


def radius_speed(occ_area_km2, times):
    """Spread speed (km/yr): slope of the range radius sqrt(area / pi) over the growth phase
    (first period with occupied cells up to the period of maximum area)."""
    r = np.sqrt(np.asarray(occ_area_km2, float) / np.pi)
    nz = np.flatnonzero(r > 0)
    if len(nz) < 2:
        return None
    i0, i1 = int(nz[0]), int(np.argmax(r))
    if i1 - i0 < 1:
        return None
    return round(float(np.polyfit(times[i0:i1 + 1], r[i0:i1 + 1], 1)[0]), 1)


def main() -> None:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    oc = cfg["occupancy"]
    pr, P = oc["presence"], int(oc["period_years"])
    OUT.mkdir(exist_ok=True)
    con = duckdb.connect()
    con.sql("INSTALL h3 FROM community; LOAD h3")
    cm = f"read_parquet('{DATA}/cell_month.parquet')"
    y0, y1 = con.sql(f"SELECT min(year), max(year) FROM {cm}").fetchall()[0]
    Tp = (y1 - y0) // P + 1
    period_start = y0 + P * np.arange(Tp)  # a period's value holds from its start (as in the viewer)

    # effort per group: spatial S_g(c), temporal T_g(period); species -> group (class)
    S, Tg = {}, {}
    for g, h, n_ in con.sql(f"FROM read_parquet('{DATA}/effort_space.parquet') SELECT grp, h3, n_records").fetchall():
        S.setdefault(g, {})[int(h)] = n_
    for g, yr, n_ in con.sql(f"FROM read_parquet('{DATA}/effort_time.parquet') SELECT grp, year, n_records").fetchall():
        Tg.setdefault(g, np.zeros(Tp))[(yr - y0) // P] += n_
    group_of = dict(con.sql(f"FROM read_parquet('{DATA}/effort_groups.parquet')").fetchall())
    group_species = {}
    for g in group_of.values():
        group_species[g] = group_species.get(g, 0) + 1

    only = set(sys.argv[1:])
    keys = [k for (k,) in con.sql(f"SELECT DISTINCT specieskey FROM {cm} ORDER BY 1").fetchall() if not only or k in only]
    for key in keys:
        obs = con.execute(f"""
            SELECT h3, year FROM {cm} WHERE specieskey = ? GROUP BY ALL
            -- a month with records has at least one day, even if none was given
            HAVING sum(n_records) >= ? AND sum(greatest(n_days, 1)) >= ? AND count(*) >= ?""",
            [key, pr["min_records"], pr["min_days"], pr["min_months"]]).fetchall()
        own = con.execute(f"SELECT h3, year, sum(n_records) FROM {cm} WHERE specieskey = ? GROUP BY ALL", [key]).fetchall()
        seen = sorted({h for h, _, _ in own})
        cells = np.array(sorted(r[0] for r in con.execute(
            f"SELECT DISTINCT unnest(h3_grid_disk(h, {int(oc['rings'])})) FROM (SELECT unnest(?::UBIGINT[]) AS h)",
            [seen]).fetchall()), dtype=np.uint64)
        idx = {int(h): i for i, h in enumerate(cells)}
        n = len(cells)
        y = np.zeros((n, Tp), np.int8)
        for h, yr in obs:
            y[idx[int(h)], (yr - y0) // P] = 1

        # effort group: the species' class without its own records, if enough remains
        own_total = sum(k for _, _, k in own)
        g = group_of.get(key)
        ok = (g is not None and g in Tg and group_species.get(g, 0) - 1 >= oc["effort"]["min_other_species"]
              and Tg[g].sum() - own_total >= oc["effort"]["min_other_records"])
        grp = g if ok else "all"
        Sc = np.array([S[grp].get(int(h), 0) for h in cells], float)
        Tt = Tg[grp].copy()
        for h, yr, k in own:  # leave-one-out
            Sc[idx[int(h)]] -= k
            Tt[(yr - y0) // P] -= k
        E = np.maximum(np.outer(Sc, Tt) / Tt.sum(), 0.0)
        E = np.maximum(E, 1e-3 * np.median(E[E > 0]))  # some effort wherever a record exists at all

        nbl = con.execute("""
            SELECT h, list(x) FROM (SELECT h, unnest(h3_grid_disk(h, 1)) AS x FROM (SELECT unnest(?::UBIGINT[]) AS h))
            WHERE x <> h GROUP BY h""", [cells.tolist()]).fetchall()
        nb = np.full((n, 6), -1, np.int64)
        for h, ring in nbl:
            r = [idx.get(int(x), -1) for x in ring][:6]
            nb[idx[int(h)], :len(r)] = r

        u, par = fit_species(y, E, nb, oc)

        # diagnostics
        res = con.execute("SELECT h3_get_resolution(?::UBIGINT)", [int(cells[0])]).fetchall()[0][0]
        cell_km2 = con.execute(f"SELECT h3_get_hexagon_area_avg({res}, 'km^2')").fetchall()[0][0]
        latlon = np.array(con.execute("SELECT h3_cell_to_lat(h), h3_cell_to_lng(h) FROM (SELECT unnest(?::UBIGINT[]) AS h)",
                                      [cells.tolist()]).fetchall())
        eu = ((latlon[:, 1] >= EUROPE[0]) & (latlon[:, 1] <= EUROPE[1])
              & (latlon[:, 0] >= EUROPE[2]) & (latlon[:, 0] <= EUROPE[3]))
        occ = u > 0.5
        diag = dict(
            period_start=period_start.tolist(),
            occupied=occ.sum(0).tolist(), expected=np.round(u.sum(0), 1).tolist(), recorded=y.sum(0).tolist(),
            occupied_europe=occ[eu].sum(0).tolist(),
            speed_km_per_year_europe=radius_speed(occ[eu].sum(0) * cell_km2, period_start),
            speed_km_per_year_world=radius_speed(occ.sum(0) * cell_km2, period_start),
            mean_occupancy_years=round(P / par["eps"], 1),
        )
        observed = y.any(1)
        meta = dict(specieskey=key, first_year=int(y0), period_years=P, periods=int(Tp), effort_group=grp,
                    cells=int(n), cells_with_records=int(observed.sum()), params=par, diagnostics=diag,
                    config=oc, created=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        con.execute("CREATE OR REPLACE TEMP TABLE occ (h3 UBIGINT, u UTINYINT[], observed BOOLEAN)")
        con.execute("INSERT INTO occ SELECT unnest(?::UBIGINT[]), unnest(?::UTINYINT[][]), unnest(?::BOOLEAN[])",
                    [cells.tolist(), np.round(u * 255).astype(int).tolist(), observed.tolist()])
        kv = json.dumps({"first_year": int(y0), "period_years": P}).replace("'", "''")
        con.sql(f"COPY (FROM occ ORDER BY h3) TO '{OUT}/{key}.parquet' "
                f"(FORMAT parquet, COMPRESSION zstd, KV_METADATA {{params: '{kv}'}})")
        (OUT / f"{key}.json").write_text(json.dumps(meta, indent=1))
        print(f"{key}: {n} cells ({observed.sum()} with records), effort {grp}, {par['iterations']} it "
              f"({'converged' if par['converged'] else 'NOT converged'}, {par['decreases']} decreases); "
              f"eps/yr {par['eps_per_year']:.3f} gamma1/yr {par['gamma1_per_year']:.3f} gamma0/yr {par['gamma0_per_year']:.4f} "
              f"q {par['q']:.3g}; speed Europe {diag['speed_km_per_year_europe']} km/yr", flush=True)


if __name__ == "__main__":
    main()
