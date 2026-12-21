from datetime import datetime
import sqlite3

import pytest

from backend import quote_view, stocks
from backend.database import migrate_database


def ms(iso):
    return int(datetime.fromisoformat(iso + 'Z').timestamp() * 1000)


CLOSE = dict(time=ms('2026-12-18T21:00:00.096'), price=727.39, previous=716.80)


@pytest.mark.parametrize('stamp, phase', [
    ('2026-12-18T23:12', 'ATH'), ('2026-12-21T03:00', 'OVN'), ('2026-12-21T11:00', 'PRE'),
    ('2026-12-18T20:58', None), ('2026-12-19T12:00', None), ('2026-12-21T15:00', None),
])
def test_sessions(stamp, phase):
    result = stocks.extended_trade(CLOSE, 728.41, ms(stamp), datetime.fromisoformat('2026-12-21T12:00Z'))
    if phase:
        assert result['session'] == phase
        assert result['previous'] == CLOSE['price']
    else:
        assert result is None


def test_hide_during_open_and_after_new_close():
    for hour in ('15', '22'):
        now = datetime.fromisoformat(f'2026-12-21T{hour}:00Z')
        assert stocks.extended_trade(CLOSE, 728, ms('2026-12-21T11:00'), now) is None


def test_half_day():
    now = datetime.fromisoformat('2026-11-27T19:00Z')
    quote = dict(CLOSE, time=ms('2026-11-27T18:00'))
    assert stocks.extended_trade(quote, 730, ms('2026-11-27T18:05'), now)['session'] == 'ATH'


def test_viewer_uses_only_regular_history_and_separate_contract_price(tmp_path, monkeypatch):
    path = tmp_path / 'fixtures.db'
    migrate_database(path)
    with sqlite3.connect(path) as db:
        for day, session, close in [('11', 'RTH', 700), ('18', 'RTH', 727), ('18', 'ATH', 729)]:
            minute = '20:59' if session == 'RTH' else '21:01'
            db.execute('INSERT INTO webull_bars(symbol, minute, acquired, session, close, origin) '
                       "VALUES ('SPY', ?, 'a', ?, ?, 'test')", (f'2026-12-{day}T{minute}:00Z', session, close))
    code = 'SPY261221C00730000'
    monkeypatch.setattr(stocks, 'listings', lambda: {'SPY': 'Fund'})
    monkeypatch.setattr(stocks, '_schwab_tape', lambda symbols: {code: dict(last=2.15, previous=2)})
    def regular(symbols):
        assert symbols == ['SPY']
        return {'SPY': dict(last=727.39, previous=716.8, time=CLOSE['time'])}
    monkeypatch.setattr(stocks, '_webull_tape', regular)
    stock, option = quote_view.viewer(['SPY', code], path)['items']
    assert stock['points'] == [727] and stock['1W'] == 700 and '1M' not in stock
    assert option['last'] == 2.15 and 'extended' not in option
