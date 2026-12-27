"""The LIVE account registry (Prompt 87 C-be): linked brokerage accounts and manually tracked external accounts.

Live rows have their own tables and ``lv_`` ids, so nothing here reads or writes a paper book, and no function here talks to
a broker or can place an order. Every function takes the signed-in profile and treats another profile's account as unknown.
Manual figures are what the owner typed or imported, priced from stored marks. Of a broker account only its fingerprint,
mask, type and one total per trading date are kept."""
import asyncio
from collections import OrderedDict, defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import re
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException

from . import schwab, settings
from .imports import GONE, MAX_LIST, MAX_PREVIEWS, PREVIEW_SECONDS, STALE, _confirm, _diff, _reading, _shape
from .lists import TICKER, parse_csv
from .overview import latest_mark
from .paper import stamp, transaction
from .schwab import parse_option
from .timeframes import EASTERN
from .workspace import _trading_day_start

PROVIDERS = {"schwab": "Schwab", "webull": "Webull"}
MAX_AMOUNT = Decimal(10**12)
MAX_TOTAL = Decimal(10**15)         # what manual_valuations takes; a larger figure comes from a wrong price or quantity
TRADABLE = ("cash", "margin")
OPTION = re.compile(r"\d{6}[CP]\d{8}$")        # the end of an OCC symbol; a short one also fits a ticker's length
HOLDING = "SELECT * FROM manual_holdings WHERE account=? ORDER BY instrument"
_previews, _lock = OrderedDict(), Lock()
# One per provider, for the event loop: a login's saved owner, its token and the broker service change together.
turns = defaultdict(asyncio.Lock)
# Counts every connect, disconnect, release and sign-in of a provider, and holds the broker requests that belong to the
# present count. In memory only: ``broker_bindings.connected_at`` is what tells saved connections apart.
changes, asking = defaultdict(int), defaultdict(set)


def login_changed(provider):
    """In the provider's turn: nothing asked before now may ask the broker further or be saved."""
    changes[provider] += 1
    for task in tuple(asking[provider]):
        task.cancel()


def _now():
    return stamp(datetime.now(UTC))


def _day(moment):
    return _trading_day_start(moment).astimezone(EASTERN).date().isoformat()


def _text(value, places=8):
    """Plain decimal text without trailing zeros."""
    if value is None:
        return None
    text = format(value.quantize(Decimal(1).scaleb(-places)), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _cents(value):
    return None if value is None else format(value.quantize(Decimal("0.01")), "f")


def instrument(text):
    """The canonical key and option fields of a stock ticker or an OCC option symbol (padded or not)."""
    text = text.strip().upper()
    if not OPTION.search(text):
        if not TICKER.fullmatch(text):
            raise ValueError("Enter a US stock ticker or an OCC option symbol.")
        return dict(instrument=text, asset_type="equity", underlying=None, expiry=None, strike=None, option_type=None,
                    multiplier=None)
    option = parse_option(text)
    strike = Decimal(option["symbol"][-8:]) / 1000
    if not strike or not TICKER.fullmatch(option["underlying"]):
        raise ValueError("Enter a US stock ticker or an OCC option symbol.")
    return dict(instrument=option["symbol"], asset_type="option", underlying=option["underlying"], expiry=option["expiry"],
                strike=_text(strike), option_type=option["kind"], multiplier=100)


# ------------------------------------------------------------------------------- accounts

def _account(db, profile, account, *, manual=False, change=False):
    row = db.execute("SELECT * FROM live_accounts WHERE id=? AND profile=?", (account, profile)).fetchone()
    if row is None:
        raise HTTPException(404, "LIVE account not found.")
    if manual and row["kind"] != "manual":
        raise HTTPException(409, "This is a brokerage account. Its data comes from the broker.")
    if change and row["status"] == "archived":
        raise HTTPException(409, "This account is archived and can no longer be changed.")
    return row


def _public(row):
    fields = ("id", "kind", "provider", "name", "fingerprint", "mask", "account_type", "account_class", "execution", "status",
              "created_at", "archived_at")
    return {**{name: row[name] for name in fields}, "capabilities": json.loads(row["capabilities"]),
            "cash": row["manual_cash"], "cash_at": row["manual_cash_at"]}


def configured(provider):
    """Whether this workstation has the app key the provider needs. Says nothing about a sign-in, and asks no broker."""
    if provider == "schwab":
        return schwab.configured()
    return (settings.setting("WEBULL_LIVE_READ_ENABLED") == "1"
            and all(settings.setting(name) for name in ("WEBULL_LIVE_APP_KEY", "WEBULL_LIVE_APP_SECRET")))


def accounts(path, profile):
    """The profile's accounts, archived ones included, and which brokerage logins it can use."""
    ready = {key: configured(key) for key in PROVIDERS}
    with _reading(path) as db:
        rows = [_public(row) for row in db.execute(
            "SELECT * FROM live_accounts WHERE profile=? ORDER BY status, created_at, id", (profile,))]
        providers = []
        for key in PROVIDERS:
            owner, connected = _login(db, key)
            # Another profile's Schwab login can be replaced by a new sign-in while disconnected; Webull's stays reserved.
            taken = owner not in (None, profile) and (connected or key == "webull")
            providers.append(dict(provider=key, configured=ready[key], connected=connected and owner == profile,
                                  owned=owner == profile, available=not taken))
    return dict(accounts=rows, providers=providers)


def create(path, profile, name, account_type="unknown", cash=None):
    key, now = "lv_" + uuid4().hex, _now()
    with transaction(path) as db:
        db.execute("""INSERT INTO live_accounts (id, profile, kind, provider, name, account_type, manual_cash, manual_cash_at,
                      created_at) VALUES (?, ?, 'manual', 'manual', ?, ?, ?, ?, ?)""",
                   (key, profile, name, account_type, _cents(cash), now if cash is not None else None, now))
        return _public(_account(db, profile, key))


def _update(path, profile, account, sql, *values):
    with transaction(path) as db:
        _account(db, profile, account, manual=True, change=True)
        db.execute(f"UPDATE live_accounts SET {sql} WHERE id=?", (*values, account))
        return _public(_account(db, profile, account))


def rename(path, profile, account, name):
    return _update(path, profile, account, "name=?", name)


def set_cash(path, profile, account, cash):
    return _update(path, profile, account, "manual_cash=?, manual_cash_at=?", _cents(cash), _now())


def archive(path, profile, account):
    return _update(path, profile, account, "status='archived', archived_at=?", _now())


# ------------------------------------------------------------------------------- manual holdings and valuations

def _version(db, account):
    rows = [(r["instrument"], r["quantity"], r["cost_basis"], r["updated_at"]) for r in db.execute(HOLDING, (account,))]
    cash = db.execute("SELECT manual_cash FROM live_accounts WHERE id=?", (account,)).fetchone()[0]
    return sha256(json.dumps([rows, cash]).encode()).hexdigest()


def _mark(db, row, now):
    """(price, time) of the latest stored mark, or (None, None). Indexed reads only."""
    if row["asset_type"] == "equity":
        price, at = latest_mark(db, row["instrument"], now)[:2]
    else:
        found = db.execute("SELECT mark, seen FROM option_marks WHERE code=? ORDER BY day DESC LIMIT 1",
                           (row["instrument"],)).fetchone()
        try:
            price, at = (Decimal(found["mark"]), datetime.fromisoformat(found["seen"])) if found else (None, None)
        except (ArithmeticError, TypeError, ValueError):
            price = None
    if price is None or not price.is_finite() or not 0 <= price <= MAX_AMOUNT:
        return None, None
    return price, (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC)


def _valued(db, account, now):
    """Every holding with its stored mark. ``source`` says what its value rests on: ``mark``, ``cost`` (no price stored),
    ``expired`` (a contract past its expiry, whose outcome is not known here) or ``unpriced``. A value beyond ``MAX_TOTAL``
    is not believed."""
    today, rows = date.fromisoformat(_day(now)), []
    for row in db.execute(HOLDING, (account,)).fetchall():
        price, at = _mark(db, row, now)
        value = None if price is None else price * Decimal(row["quantity"]) * (row["multiplier"] or 1)
        if row["expiry"] and date.fromisoformat(row["expiry"]) < today:
            source, price, at, value = "expired", None, None, None
        elif value is not None and value <= MAX_TOTAL:
            source = "mark"
        else:
            value = Decimal(row["cost_basis"]) if row["cost_basis"] is not None else None
            source = "unpriced" if value is None else "cost"
        rows.append(dict({name: row[name] for name in row.keys() if name not in ("account", "kind")},
                         price=None if price is None else format(price, "f"), price_at=stamp(at) if at else None,
                         source=source, value=value))
    return rows


def _total(row, holdings, now):
    """Today's valuation, or None when nothing about the account's worth is known or the sum is beyond ``MAX_TOTAL``."""
    values = [item["value"] for item in holdings if item["value"] is not None]
    if row["manual_cash"] is None and not values:
        return None
    positions = sum(values, Decimal(0))
    cash = None if row["manual_cash"] is None else Decimal(row["manual_cash"])
    if positions + (cash or 0) > MAX_TOTAL:
        return None
    # As old as the oldest price in it. Without one, the time of the owner's last entry: never the clock, which would make
    # every view look like a change. Both are UTC stamps of one format, so they sort as text.
    times = [item["price_at"] for item in holdings if item["source"] == "mark"]
    entered = [row["created_at"], row["manual_cash_at"] or "", *(item["updated_at"] for item in holdings)]
    return dict(day=_day(now), equity=_cents(positions + (cash or 0)), cash=_cents(cash), positions_value=_cents(positions),
                source="marks" if cash is not None and all(item["source"] == "mark" for item in holdings) else "partial",
                as_of=min(times) if times else max(entered))


def _save_total(db, account, kind, total):
    db.execute("""INSERT INTO manual_valuations (account, kind, day, equity, cash, positions_value, source, as_of)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (account, day) DO UPDATE SET equity=excluded.equity,
                  cash=excluded.cash, positions_value=excluded.positions_value, source=excluded.source,
                  as_of=excluded.as_of""",
               (account, kind, *(total[name] for name in ("day", "equity", "cash", "positions_value", "source", "as_of"))))


def _value(path, profile, account):
    """(account row, valued holdings, today's total). Saves the total when it changed, and clears today's saved one when
    nothing is known any more. Marks are read before the write."""
    now = datetime.now(UTC)
    with _reading(path) as db:
        row = _account(db, profile, account, manual=True)
        holdings, version = _valued(db, account, now), _version(db, account)
        total = _total(row, holdings, now)
        saved = db.execute("""SELECT day, equity, cash, positions_value, source, as_of FROM manual_valuations
                              WHERE account=? AND day=?""", (account, _day(now))).fetchone()
    if row["status"] == "active" and total != (saved and dict(saved)):
        with transaction(path) as db:
            # A change of the holdings in the meantime makes this total wrong; the next view values the new state.
            if _version(db, account) == version and _account(db, profile, account)["status"] == "active":
                if total:
                    _save_total(db, account, "manual", total)
                else:
                    db.execute("DELETE FROM manual_valuations WHERE account=? AND day=?", (account, saved["day"]))
    return row, holdings, total


def holdings(path, profile, account):
    row, rows, total = _value(path, profile, account)
    return dict(account=_public(row), holdings=[{**item, "value": _cents(item["value"])} for item in rows], total=total)


def held(path, profile, account):
    """(holdings with their stored marks, cash) of a manual account. Unlike ``holdings`` it saves nothing."""
    with _reading(path) as db:
        row = _account(db, profile, account, manual=True)
        return _valued(db, account, datetime.now(UTC)), row["manual_cash"]


def valuations(path, profile, account, days):
    """Saved totals, oldest first. A manual account is valued first; a broker account's total is saved by ``refresh``."""
    with _reading(path) as db:
        kind = _account(db, profile, account)["kind"]
    if kind == "manual":
        _value(path, profile, account)
    since = (date.fromisoformat(_day(datetime.now(UTC))) - timedelta(days=days)).isoformat()
    with _reading(path) as db:
        return dict(valuations=[dict(row) for row in db.execute(
            """SELECT day, equity, cash, positions_value, source, as_of FROM manual_valuations
               WHERE account=? AND day>=? ORDER BY day""", (account, since))])


def _write_holding(db, account, fields, quantity, cost_basis, now):
    row = dict(account=account, **fields, quantity=_text(quantity), cost_basis=_text(cost_basis), updated_at=now)
    db.execute(f"INSERT OR REPLACE INTO manual_holdings ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
               tuple(row.values()))


def put_holding(path, profile, account, text, quantity, cost_basis, *, new):
    fields = instrument(text)
    key = fields["instrument"]
    with transaction(path) as db:
        _account(db, profile, account, manual=True, change=True)
        held = {row["instrument"] for row in db.execute(HOLDING, (account,))}
        if new and key in held:
            raise HTTPException(409, f"{key} is already in this account. Edit it instead.")
        if not new and key not in held:
            raise HTTPException(404, "Holding not found.")
        if new and len(held) >= MAX_LIST:
            raise HTTPException(409, f"An account holds at most {MAX_LIST} positions.")
        _write_holding(db, account, fields, quantity, cost_basis, _now())
    return holdings(path, profile, account)


def remove_holding(path, profile, account, text):
    key = instrument(text)["instrument"]
    with transaction(path) as db:
        _account(db, profile, account, manual=True, change=True)
        if not db.execute("DELETE FROM manual_holdings WHERE account=? AND instrument=?", (account, key)).rowcount:
            raise HTTPException(404, "Holding not found.")
    return holdings(path, profile, account)


# ------------------------------------------------------------------------------- manual CSV import

def _csv_rows(data):
    """(rows, rejected rows, cash) of a holdings file. Fractional shares are allowed and a cost may be missing."""
    rejected, rows = [], []
    parsed = parse_csv(data, False, rejected, preserve_basis=True)
    for row in parsed["rows"]:
        shares, basis, reason = row["shares"], row["basis"], None
        if OPTION.search(row["symbol"]):
            reason = "Add option contracts by hand. A CSV import takes shares only."
        elif shares is None or not 0 < shares <= MAX_AMOUNT or shares != shares.quantize(Decimal("1E-8")):
            reason = "Quantity must be above zero with at most 8 decimals."
        elif basis is not None and not 0 <= basis <= MAX_AMOUNT:
            reason = "Reported gain exceeds value." if basis < 0 else "Cost is too large."
        if reason:
            rejected.append(dict(row=row["row"], symbol=row["symbol"], reason=reason))
        else:
            rows.append(dict(row=row["row"], symbol=row["symbol"], shares=shares, basis=basis))
    return rows, sorted(rejected, key=lambda item: item["row"]), parsed["cash"]


def _same(held, row):
    if held["shares"] != row["shares"]:
        return False
    # A file without a cost says nothing about the saved one.
    return row["basis"] is None or (held["basis"] is not None and abs(held["basis"] - row["basis"]) < Decimal("0.005"))


def _import_plan(db, account, entry):
    saved = db.execute(HOLDING, (account,)).fetchall()
    current = {row["instrument"]: dict(shares=Decimal(row["quantity"]),
                                       basis=None if row["cost_basis"] is None else Decimal(row["cost_basis"]))
               for row in saved if row["asset_type"] == "equity"}
    options = len(saved) - len(current)
    groups, blockers = _diff(entry["mode"], current, entry["rows"], entry["rejected"], _same)
    if len(current) + options + len(groups["added"]) - len(groups["removed"]) > MAX_LIST:
        blockers.insert(0, f"An account holds at most {MAX_LIST} positions.")
    warnings = []
    if entry["cash"]:
        warnings.append(f"The file lists ${entry['cash']:,.2f} in cash. An import changes holdings only; set the cash yourself.")
    if entry["mode"] == "replace" and options:
        warnings.append("Option contracts are not part of a holdings CSV and stay as they are.")
    if unknown := [item["symbol"] for key in ("added", "modified") for item in groups[key] if item["after"]["basis"] is None]:
        warnings.append(f"The file has no cost for {', '.join(unknown[:20])}"
                        + (f" and {len(unknown) - 20} more" if len(unknown) > 20 else "") + ", so it is saved as unknown.")
    return dict(groups=groups, blockers=blockers, warnings=warnings)


def _shown(side):
    return side and dict(shares=_text(side["shares"]), basis=_text(side["basis"]))


def _counts(plan):
    return {key: len(items) for key, items in plan["groups"].items()}


def preview_import(path, profile, account, mode, data):
    with _reading(path) as db:
        _account(db, profile, account, manual=True, change=True)
    rows, rejected, cash = _csv_rows(data)
    entry = dict(account=account, mode=mode, sha256=sha256(data.encode()).hexdigest(), rows=rows, rejected=rejected,
                 cash=cash, expires=monotonic() + PREVIEW_SECONDS)
    with _reading(path) as db:
        _account(db, profile, account, manual=True, change=True)
        plan, entry["version"] = _import_plan(db, account, entry), _version(db, account)
    entry["shape"], preview_id = _shape(plan), uuid4().hex
    with _lock:
        while len(_previews) >= MAX_PREVIEWS:
            _previews.popitem(last=False)
        _previews[preview_id] = entry
    shown = {key: [{**item, "before": _shown(item.get("before")), "after": _shown(item.get("after"))} for item in items]
             for key, items in plan["groups"].items()}
    return dict(preview_id=preview_id, mode=mode, target_version=entry["version"], rows=shown,
                totals={**_counts(plan), "csv_cash": _cents(cash)}, warnings=plan["warnings"],
                can_apply=not plan["blockers"], blockers=plan["blockers"], expires_in=PREVIEW_SECONDS)


def apply_import(path, profile, account, preview_id, confirm):
    with transaction(path) as db:
        name = _account(db, profile, account, manual=True, change=True)["name"]
        with _lock:
            entry = _previews.get(preview_id)
        if entry is None or entry["account"] != account or entry["expires"] <= monotonic():
            raise HTTPException(409, GONE)
        if _version(db, account) != entry["version"]:
            raise HTTPException(409, STALE.format("account"))
        _confirm(entry["mode"], confirm, name)
        plan = _import_plan(db, account, entry)
        if plan["blockers"] or _shape(plan) != entry["shape"]:
            raise HTTPException(409, " ".join(plan["blockers"]) or STALE.format("account"))
        now, batch = _now(), str(uuid4())
        for item in plan["groups"]["removed"]:
            db.execute("DELETE FROM manual_holdings WHERE account=? AND instrument=?", (account, item["symbol"]))
        for item in plan["groups"]["added"] + plan["groups"]["modified"]:
            _write_holding(db, account, instrument(item["symbol"]), item["after"]["shares"], item["after"]["basis"], now)
        counts = _counts(plan)
        db.execute("""INSERT INTO manual_imports (id, account, mode, sha256, added, modified, removed, unchanged, rejected,
                      applied_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                   (batch, account, entry["mode"], entry["sha256"],
                    *(counts[key] for key in ("added", "modified", "removed", "unchanged", "rejected")), now))
    with _lock:
        _previews.pop(preview_id, None)
    _value(path, profile, account)
    return dict(batch_id=batch, mode=entry["mode"], applied_at=now, totals=counts)


# ------------------------------------------------------------------------------- brokerage logins and accounts

def _login(db, provider):
    """(the profile the workstation's login belongs to, whether that profile has it connected)"""
    row = db.execute("SELECT token_owner, connected_at FROM broker_bindings WHERE provider=?", (provider,)).fetchone()
    return (row["token_owner"], row["connected_at"] is not None) if row else (None, False)


def _require_connected(db, profile, provider):
    if _login(db, provider) != (profile, True):
        raise HTTPException(409, f"Connect {PROVIDERS[provider]} first.")


def _require_free(db, profile, provider):
    owner, connected = _login(db, provider)
    if connected and owner != profile:
        raise HTTPException(409, f"Another profile has connected {PROVIDERS[provider]}. It must disconnect first.")


def _require_connectable(db, profile, provider):
    """Schwab's login belongs to whoever signed in with it; Webull's one key to the first profile that connected."""
    _require_free(db, profile, provider)
    owner = _login(db, provider)[0]
    if provider == "schwab" and owner != profile:
        raise HTTPException(409, "Sign in to Schwab with this profile first.")
    if owner not in (None, profile):
        raise HTTPException(409, f"Another profile holds the {PROVIDERS[provider]} login. It must release it first.")


def require_connected(path, profile, provider):
    with _reading(path) as db:
        _require_connected(db, profile, provider)


def require_free(path, profile, provider):
    """A new login would replace the one another profile's accounts are read with."""
    with _reading(path) as db:
        _require_free(db, profile, provider)


def require_connectable(path, profile, provider):
    with _reading(path) as db:
        _require_connectable(db, profile, provider)


def login(path, provider):
    with _reading(path) as db:
        return _login(db, provider)


def replace_login(path, profile, provider, still_open):
    """Just before a new login is saved. Until ``own_login`` it belongs to nobody, so an interruption between the two never
    leaves one profile's login with another. ``still_open`` raises if the sign-in was cancelled, before anything changes.
    Returns whether this profile has the provider connected."""
    with transaction(path) as db:
        _require_free(db, profile, provider)
        still_open()
        db.execute("UPDATE broker_bindings SET token_owner=NULL, owned_at=NULL WHERE provider=? AND token_owner<>?",
                   (provider, profile))
        return _login(db, provider)[1]


def _own(db, profile, provider):
    db.execute("""INSERT INTO broker_bindings (provider, token_owner, owned_at) VALUES (?, ?, ?)
                  ON CONFLICT (provider) DO UPDATE SET token_owner=excluded.token_owner, owned_at=excluded.owned_at""",
               (provider, profile, _now()))


def own_login(path, profile, provider):
    with transaction(path) as db:
        _require_free(db, profile, provider)
        _own(db, profile, provider)


def bind(path, profile, provider):
    """This profile has the login connected from now on."""
    with transaction(path) as db:
        _require_connectable(db, profile, provider)
        if _login(db, provider)[0] is None:
            _own(db, profile, provider)
        db.execute("UPDATE broker_bindings SET connected_at=coalesce(connected_at, ?), disconnected_at=NULL WHERE provider=?",
                   (_now(), provider))


def unbind(path, profile, provider, leaving):
    """Archive the provider's accounts. The login still belongs to this profile. ``leaving``: see ``set_class``."""
    now = _now()
    with transaction(path) as db:
        _require_connected(db, profile, provider)
        leaving(db, [row["id"] for row in db.execute(
            "SELECT id FROM live_accounts WHERE profile=? AND provider=? AND status='active' ORDER BY rowid", (profile, provider))])
        db.execute("""UPDATE live_accounts SET status='archived', archived_at=?
                      WHERE profile=? AND provider=? AND status='active'""", (now, profile, provider))
        db.execute("UPDATE broker_bindings SET connected_at=NULL, disconnected_at=? WHERE provider=?", (now, provider))


def release(path, profile, provider):
    """Give the login up, so another profile can connect Webull. A released Schwab login needs a new sign-in by anyone."""
    with transaction(path) as db:
        owner, active = _login(db, provider)
        if owner != profile:
            raise HTTPException(409, f"This profile does not hold the {PROVIDERS[provider]} login.")
        if active:
            raise HTTPException(409, f"Disconnect {PROVIDERS[provider]} first.")
        db.execute("UPDATE broker_bindings SET token_owner=NULL, owned_at=NULL WHERE provider=?", (provider,))


def scope(path, profile):
    """{provider: fingerprints} of the accounts this profile may read: its active rows under a login it has connected."""
    found = {}
    with _reading(path) as db:
        for row in db.execute("""SELECT a.provider, a.fingerprint FROM live_accounts a JOIN broker_bindings b
                                 ON b.provider=a.provider AND b.token_owner=a.profile AND b.connected_at IS NOT NULL
                                 WHERE a.profile=? AND a.kind='broker' AND a.status='active'""", (profile,)):
            found.setdefault(row["provider"], set()).add(row["fingerprint"])
    return {provider: frozenset(fingerprints) for provider, fingerprints in found.items()}


def _standing(account_class, account_type):
    """(class, type, execution) that belong together. Only the owner's "taxable" with a broker type of cash or margin is
    ``locked``. A broker that calls the account an IRA overrules "taxable"; one that calls it cash or margin proves nothing,
    because Schwab says that of IRAs too."""
    if account_class != "taxable" or account_type == "ira":
        return "retirement", "ira", "none"
    return "taxable", account_type, "locked" if account_type in TRADABLE else "none"


def _leaves(row, standing):
    """Whether an account that can trade no longer can with this standing."""
    return row["status"] == "active" and row["execution"] == "locked" and standing[2] != "locked"


def set_class(path, profile, account, account_class, leaving):
    """The owner says whether a brokerage account is taxable or a retirement account. ``leaving(db, accounts)`` raises
    while something still needs one of them to trade."""
    with transaction(path) as db:
        row = _account(db, profile, account, change=True)
        if row["kind"] != "broker":
            raise HTTPException(409, "Only a brokerage account has a class.")
        # The type behind an earlier retirement mark is not known here; the next refresh asks the broker again.
        kind = "unknown" if row["account_type"] == "ira" else row["account_type"]
        standing = _standing(account_class, kind)
        if _leaves(row, standing):
            leaving(db, [account])
        db.execute("UPDATE live_accounts SET account_class=?, account_type=?, execution=? WHERE id=?", (*standing, account))
        return _public(_account(db, profile, account))


def claim(path, profile, provider, chosen, leaving):
    """Add accounts of the login: (``BrokerAccount``, class, capabilities) each. One this profile had before keeps its id,
    and its retirement mark whatever class is given now. ``leaving``: see ``set_class``."""
    now = _now()
    with transaction(path) as db:
        _require_connected(db, profile, provider)
        rows, ended = [], []
        for account, account_class, capabilities in chosen:
            key = (provider, account.fingerprint)
            if db.execute("""SELECT 1 FROM live_accounts WHERE provider=? AND fingerprint=? AND status='active'
                             AND profile<>?""", (*key, profile)).fetchone():
                raise HTTPException(409, "Another profile has added this account.")
            row = db.execute("""SELECT id, account_type, status, execution FROM live_accounts WHERE provider=? AND fingerprint=? AND profile=?
                                ORDER BY status, archived_at DESC LIMIT 1""", (*key, profile)).fetchone()
            kind = account.account_type
            if row and (kind == "unknown" or row["account_type"] == "ira"):
                kind = row["account_type"]
            standing = _standing(account_class, kind)
            values = (account.mask, json.dumps(capabilities), *standing)
            if row:
                if _leaves(row, standing):
                    ended.append(row["id"])
                db.execute("""UPDATE live_accounts SET status='active', archived_at=NULL, mask=?, capabilities=?,
                              account_class=?, account_type=?, execution=? WHERE id=?""", (*values, row["id"]))
            else:
                db.execute("""INSERT INTO live_accounts (id, profile, kind, provider, name, created_at, fingerprint, mask,
                              capabilities, account_class, account_type, execution)
                              VALUES (?, ?, 'broker', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                           ("lv_" + uuid4().hex, profile, provider, f"{PROVIDERS[provider]} {account.mask}", now,
                            account.fingerprint, *values))
            rows.append(_public(db.execute("SELECT * FROM live_accounts WHERE provider=? AND fingerprint=? AND status='active'",
                                           key).fetchone()))
        if ended:
            leaving(db, ended)
        return rows


def record(path, profile, snapshot):
    """After a refresh: each account's total for the trading date, and its type once the broker states it."""
    with transaction(path) as db:
        for item in snapshot.accounts:
            row = db.execute("""SELECT id, account_class, account_type FROM live_accounts WHERE provider=? AND fingerprint=?
                                AND profile=? AND status='active'""",
                             (snapshot.provider, item.account.fingerprint, profile)).fetchone()
            if row is None:
                continue        # disconnected while the broker was being read
            kind = item.account.account_type
            if kind != "unknown" and row["account_type"] not in ("ira", kind):
                db.execute("UPDATE live_accounts SET account_class=?, account_type=?, execution=? WHERE id=?",
                           (*_standing(row["account_class"], kind), row["id"]))
            equity = item.balances.equity if item.balances else None
            if equity is not None and abs(equity) < MAX_AMOUNT:
                _save_total(db, row["id"], "broker", dict(
                    day=_day(item.balances.as_of), equity=_cents(equity), cash=None, positions_value=None, source="broker",
                    as_of=stamp(item.balances.as_of)))
