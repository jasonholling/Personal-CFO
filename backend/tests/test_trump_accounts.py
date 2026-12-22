"""Trump Account (IRC 530A) tracks in the kids projection."""
import sqlite3

import pytest

from projection_engine import run_kids_projection

STOCK = 2 * 150.0  # synthetic: two donated shares at a round price


def _kid(age, monthly=25, balance=STOCK):
    accounts = [{"account_type": "trump_account", "owner": "kid_1", "name": "TA", "balance": balance}]
    kids = [{"id": 1, "name": "Riley", "age": age, "monthly_529": 0, "monthly_trump": monthly}]
    return run_kids_projection(accounts, {"jason_age": 45, "unl_annual_cost": 0}, kids=kids)["kids"][0]


def _simulate(age, target, monthly=25, balance=STOCK):
    """Independent month-by-month version of the same rule."""
    contributed = 0.0
    for turning in range(age + 1, target + 1):
        balance *= 1.07
        if turning <= 17:  # contributing years: deposits compound monthly
            for _ in range(12):
                contributed = contributed * (1 + 0.07 / 12) + monthly
        else:
            contributed *= 1.07
    return round(balance + contributed)


@pytest.mark.parametrize("age", [0, 9, 13, 16, 17])
def test_matches_month_by_month_simulation(age):
    t = _kid(age)["trump"]
    for target in (18, 24, 60):
        assert t[f"at_{target}"] == pytest.approx(_simulate(age, target), abs=1)


def test_contributions_stop_the_year_they_turn_17():
    assert _kid(12)["trump"]["contribution_years"] == 5
    assert _kid(12)["trump"]["basis_at_18"] == 25 * 12 * 5
    assert _kid(16)["trump"]["contribution_years"] == 1
    # Already 17: no further contributions, only growth on what's there.
    assert _kid(17)["trump"]["at_18"] == round(STOCK * 1.07)
    assert _kid(17)["trump"]["contribution_years"] == 0


def test_timeline_agrees_with_headline_and_starts_ungrown():
    kid = _kid(11)
    by_age = {t["age"]: t["trump"] for t in kid["timeline"]}
    assert by_age[11] == STOCK
    assert by_age[18] == kid["trump"]["at_18"]
    assert by_age[24] == kid["trump"]["at_24"]


def test_does_not_move_other_tracks():
    with_ta, without = _kid(10), _kid(10, monthly=0, balance=0)
    for track in ("529", "roth", "custodial", "bonds"):
        assert with_ta[track] == without[track]
    assert without["trump"]["at_60"] == 0


def test_api_round_trip_and_net_worth_exclusion(client, sample_inputs):
    client.put("/api/inputs", json=sample_inputs)
    kid = client.post("/api/kids", json={"name": "Riley", "age": 10, "monthly_trump": 25}).json()
    owner = f"kid_{kid['id']}"
    r = client.post("/api/accounts", json={"name": "TA", "account_type": "trump_account", "owner": owner,
                                           "institution": "", "balance": STOCK})
    assert r.status_code == 200, r.text
    out = next(k for k in client.get("/api/projections/kids").json()["kids"] if k["child"] == owner)
    assert out["trump"]["current"] == STOCK
    assert out["trump"]["monthly_contribution"] == 25
    nw = client.get("/api/net-worth").json()
    assert nw["kids_assets"] == STOCK

    client.put(f"/api/kids/{kid['id']}", json={"name": "Riley", "age": 10, "monthly_trump": 40})
    assert client.get("/api/kids").json()[0]["monthly_trump"] == 40


def test_existing_database_gains_the_column_without_losing_kids(temp_db):
    import db
    conn = sqlite3.connect(db.DB_PATH)
    conn.executescript("""
        DROP TABLE kids;
        CREATE TABLE kids (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            age INTEGER NOT NULL DEFAULT 0, monthly_529 REAL NOT NULL DEFAULT 0,
            display_order INTEGER NOT NULL DEFAULT 0);
        INSERT INTO kids (name, age, monthly_529) VALUES ('Riley', 9, 150);
    """)
    conn.close()
    db.init_kids_table()
    db.init_kids_table()  # safe to run on every start
    conn = db.get_db()
    row = dict(conn.execute("SELECT * FROM kids WHERE name='Riley'").fetchone())
    conn.close()
    assert row["monthly_529"] == 150 and row["monthly_trump"] == 0
