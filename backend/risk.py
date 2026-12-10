"""Portfolio preferences for future OpenAI paper automation snapshots."""

POLICIES = {
    "conservative": "Buy one share only when flat. Prefer waiting when evidence is mixed.",
    "balanced": "Use the configured buy and sell sizes and the standard crossover rules.",
    "aggressive": "Use triple the configured buy size. Adding to an existing position is allowed. "
                  "Favor acting on supported crossovers even with mixed secondary indicators.",
}


def risk_level(connection, book, change=None):
    connection.execute("""CREATE TABLE IF NOT EXISTS paper_risk (
        book TEXT PRIMARY KEY, level TEXT NOT NULL CHECK(level IN ('conservative','balanced','aggressive'))
    )""")
    if change is not None:
        connection.execute("""INSERT INTO paper_risk VALUES (?,?)
            ON CONFLICT(book) DO UPDATE SET level=excluded.level""", (book, change))
    row = connection.execute("SELECT level FROM paper_risk WHERE book=?", (book,)).fetchone()
    return row[0] if row else "balanced"


def apply_policy(facts, level):
    facts.update(risk_level=level, risk_policy=POLICIES[level])
    if level == "conservative":
        facts["order_size"] = 1
    elif level == "aggressive":
        facts["order_size"] *= 3
        facts["sell_size"] *= 3
    if level != "balanced" and facts["account"]:
        facts["sell_size"] = min(facts["sell_size"], max(1, facts["account"]["shares"]))
