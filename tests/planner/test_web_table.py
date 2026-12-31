import json
import re
import unittest
from html import unescape
from uuid import uuid4

from tests.planner.flow_fixture import set_months
from planner import calculate
from planner.db import open_database
from planner.loading import load_planner_data
from tests.planner import test_web_edit as edit

TODAY = edit.TODAY


class TableTests(unittest.IsolatedAsyncioTestCase):
    client = edit.EditTests.client

    def setUp(self):
        edit.EditTests.setUp(self)
        with open_database(self.db, today=TODAY) as db:
            db.execute("UPDATE accounts SET floor_yen=500")
            db.executemany("""INSERT INTO flows(kind,account_id,to_account_id,forecast_on,forecast_yen)
                            VALUES ('transfer',1,2,'2026-11-26',?)""", [(999,), (1,), (1,)])
            db.executemany("""INSERT INTO flows(kind,account_id,item_id,forecast_on,forecast_yen)
                            VALUES (?,1,?,?,10)""", [('income', 1, '2026-11-26'), ('expense', 2, '2026-11-26'),
                                                     ('income', 1, '2026-11-23'), ('expense', 2, '2026-11-23')])
            set_months(db)
        self.moves = [dict(id=str(i), day='2026-11-25', yen='1', account_id='2', to_account_id='1')
                      for i in (1, 2, 3)]

    async def page(self):
        async with self.client() as client:
            page = await client.get('/table')
        self.assertEqual(page.status_code, 200)
        return json.loads(unescape(re.search('data-sheet="([^"]+)"', page.text)[1]))

    async def send(self, action, status=200, **fields):
        payload = dict(snapshot=self.state['snapshot'], key=uuid4().hex, action=action) | fields
        async with self.client() as client:
            response = await client.post('/edit/table', headers=edit.ORIGIN, json=payload)
        self.assertEqual(response.status_code, status, response.text[:150])
        if status == 200:
            self.state = response.json()
            return self.state

    async def test_preview(self):
        self.state = original = await self.page()
        data = load_planner_data(self.db, today=TODAY)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                         display_start=TODAY.replace(day=1), plan_end=data.plan_end)
        for day, cells in plan.cells.items():
            for account, cell in cells.items():
                value = '' if cell.balance.status == 'outside' else str(cell.balance.yen)
                self.assertEqual(original['balances'][str(day)][str(account)], value)
        self.assertEqual([p['short'] for p in original['periods']], ['1'])
        before = self.db.read_bytes()
        trial = await self.send('preview', moves=self.moves)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(trial['gone'][0]['account'], '1')
        self.assertEqual(trial['added'][0]['account'], '2')
        self.assertEqual(await self.page(), original)

    async def test_invalid(self):
        self.state = await self.page()
        for field in [dict(day='2026-11-23'), dict(day='2027-01-01'), dict(account_id='3'), dict(account_id='1')]:
            await self.send('preview', 422, moves=[self.moves[0] | field])
        for yen in ['', '-1', '0', 'x', '1.5', '9999999999999999999', '1' * 22]:
            await self.send('preview', 422, moves=[self.moves[0] | dict(yen=yen)])
        for ids in [['6'], ['6', '7', '4'], ['6', '7', '999']]:
            await self.send('bulk', 422, ids=ids)

    async def test_save_undo(self):
        self.state = original = await self.page()
        key = uuid4().hex
        await self.send('save', moves=self.moves, key=key)
        self.state = original
        await self.send('save', moves=self.moves, key=key)
        self.assertNotEqual(self.state['balances'], original['balances'])
        await self.send('preview', 409, snapshot=original['snapshot'], moves=self.moves)
        await self.send('undo')
        self.assertEqual(self.state['flows'], original['flows'])

    async def test_actual(self):
        self.state = await self.page()
        await self.send('preview', moves=self.moves)
        await self.send('bulk', ids=['6', '7'])
        await self.send('adjust', account_id='1', yen='－１００')
        await self.send('actual', id='6', day='2026-11-23', yen='１，０１０')
        self.assertIn('口座A', self.state['notice'])
        self.assertIn('2026-11-24', self.state['notice'])
        await self.send('preview', moves=self.moves)
        self.assertEqual(self.state['balances'][str(TODAY)]['1'], '900')

    async def adjust_with_rows(self, paid, left):
        """Rows of yesterday (6, 7) and the transfer of today (8) may be in the balance of the bank or not. Both must count once."""
        with open_database(self.db, today=TODAY) as db:
            db.execute("""INSERT INTO flows(kind,account_id,to_account_id,forecast_on,forecast_yen)
                          VALUES ('transfer',1,2,?,300)""", (str(TODAY),))
        self.state = await self.page()
        before = {day: int(row["1"]) for day, row in self.state["balances"].items() if day >= str(TODAY)}
        await self.send("adjust", 422, account_id="1", yen="1000")
        await self.send("adjust", 422, account_id="1", yen="1000", **{"paid-6": paid})
        await self.send("adjust", account_id="1", yen="1000", **{f"paid-{row}": paid for row in (6, 7, 8)})
        after = {day: int(self.state["balances"][day]["1"]) for day in before}
        self.assertEqual(after[str(TODAY)], left)
        self.assertEqual({after[day] - before[day] for day in before}, {left - before[str(TODAY)]})
        await self.send("as_planned", id="8")
        await self.send("bulk", ids=["6", "7"])
        self.assertEqual({day: int(self.state["balances"][day]["1"]) for day in before}, after)

    async def test_bank_balance_already_contains_the_rows(self):
        await self.adjust_with_rows("yes", 1000)

    async def test_bank_balance_with_rows_still_to_come(self):
        await self.adjust_with_rows("no", 1000 + 10 - 10 - 300)

    async def test_names_lock_and_stale(self):
        with open_database(self.db, today=TODAY) as db:
            db.executemany("INSERT INTO accounts(code,name,active_from,planning) VALUES (?,?,'2026-11-01',1)",
                           [(str(i), f'<b>"&{i}') for i in range(3)])
        self.state = await self.page()
        self.assertEqual(len(self.state['accounts']), 6)
        self.assertIn(['4', '<b>"&0'], self.state['accounts'])
        self.assertTrue(self.state['unknown'])
        old = self.state['snapshot']
        await self.send('exclude', id='1')
        await self.send('preview', 409, snapshot=old, moves=self.moves)

    async def test_generated_and_billing(self):
        self.db = self.db.with_name("sample.sqlite")
        edit.seed_database(self.db, today=TODAY)
        self.app = edit.create_app(self.db, today=TODAY)
        data = load_planner_data(self.db, today=TODAY)
        self.state = await self.page()
        row = next(f for f in data.flows if f.origin == 'recurring' and f.forecast_on > TODAY)
        new_day = str(row.forecast_on + edit.timedelta(days=1))
        await self.send('plan', id=str(row.id), day=new_day, yen='1234')
        changed = next(f for f in self.state['flows'] if f['id'] == str(row.id))
        self.assertEqual((changed['day'], changed['yen']), (new_day, '1234'))
        billed = next(f for f in data.flows if f.id == data.billing[0].flow_id)
        await self.send('actual', id=str(billed.id), day=str(billed.actual_on or billed.forecast_on), yen='8000')
        self.assertEqual(load_planner_data(self.db, today=TODAY).billing, data.billing)

    async def test_new(self):
        self.state = await self.page()
        trial = self.moves[0] | dict(id="new-1")
        await self.send('preview', moves=[trial])
        self.assertEqual(self.state['flows'][-1]['id'], 'new-1')
        await self.send('save', moves=[trial])
        await self.send('actual', day='2026-11-21', kind='expense', account_id='1', item_id='2', yen='10')
        self.assertTrue(self.state['flows'][-1]['done'])

    async def test_trial_steps_and_restore(self):
        self.state = base = await self.page()
        for count in range(1, 4):
            await self.send('preview', moves=self.moves[:count])
            self.assertEqual(len(self.state['moves']), count)
        same = dict(id='1', account_id='1', to_account_id='2', day='2026-11-26', yen='９９９')
        await self.send('preview', moves=[same])
        self.assertEqual(self.state['moves'], [])
        self.assertEqual(self.state['balances'], base['balances'])
        await self.send('preview', moves=[same | dict(day=str(TODAY))])
        self.assertEqual(self.state['balances'][str(TODAY)]['1'], '1')
        await self.send('plan', id='4', day='2026-11-26', yen='1000000000000000000')
        await self.send('preview', moves=self.moves)
        self.assertEqual(self.state['balances']['2026-11-26']['1'], '1000000000000000993')
        await self.send('preview', 422, moves=[{}])

    async def test_details(self):
        self.state = await self.page()
        async with self.client() as client:
            headers = edit.MODAL | {'X-Planner-Snapshot': self.state['snapshot']}
            page = await client.get('/edit/4?view=table', headers=headers)
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="modal-title"', page.text)
            self.assertIn('view=table', page.text)
