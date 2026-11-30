"""Offline regression tests of exact patched functions; no bot credentials or live DB."""
from __future__ import annotations

import asyncio
import sqlite3
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from unittest.mock import AsyncMock, Mock

from test_iteration2_patch1 import load, FakePool, TZ
from test_iteration2_patch2 import cb
from test_iteration2_patch3 import clock
from v2_foundation import ensure_v2_foundation

KEY = '2026-W49'


def user(**kw):
    row = dict(user_id=2, status='active', active=1, deleted_at=None, removed_by_admin=0,
               display_name='Old name', name_confirmed=1, team='commerce',
               responsibility_text='Work', onboarding_step='completed',
               profile_migration_required=0, access_denied_reason=None, role='user',
               org_team_id=12, updated_at=None)
    row.update(kw)
    return row


class SQLiteConn:
    """Exercise the UPDATE/SELECT predicates on synthetic rows. DDL remains PostgreSQL-only."""
    def __init__(self, rows):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.create_function('NOW', 0, lambda: 'now')
        self.db.execute('''CREATE TABLE users(user_id INTEGER PRIMARY KEY, status TEXT, active INT,
            deleted_at TEXT, removed_by_admin INT, display_name TEXT, name_confirmed INT,
            team TEXT, responsibility_text TEXT, onboarding_step TEXT, profile_migration_required INT,
            access_denied_reason TEXT, role TEXT, org_team_id INT, updated_at TEXT)''')
        self.db.execute('CREATE TABLE weekly_participation(user_id INT,cycle_key TEXT,invited_at TEXT,response TEXT)')
        self.db.execute('CREATE TABLE broadcast_deliveries(user_id INT,cycle_key TEXT,job_name TEXT)')
        self.db.execute('CREATE TABLE org_departments(department_key TEXT,is_active BOOLEAN)')
        self.db.executemany('INSERT INTO org_departments VALUES(?,?)',[('commerce',1),('analytics',1),('closed',0)])
        for row in rows:
            self.db.execute('INSERT INTO users ('+','.join(row)+') VALUES ('+','.join(':'+k for k in row)+')',row)

    def query(self, sql, args):
        # SQLite equivalent of PG null-safe comparison and explicit casts.
        sql=sql.replace(' IS DISTINCT FROM ', ' IS NOT ').replace('::text','').replace('::boolean','')
        return self.db.execute(sql, {str(i+1):a for i,a in enumerate(args)})

    async def execute(self, sql, *args):
        if sql.lstrip().startswith('UPDATE users'):
            return f'UPDATE {self.query(sql,args).rowcount}'
        # Ignore schema/index/other-table migration queries: tested on actual PG by installer option.
        return 'OK'

    async def fetchval(self, sql, *args):
        row=self.query(sql,args).fetchone()
        return row[0] if row else None

    @asynccontextmanager
    async def transaction(self, **kw):
        yield

    def row(self, uid):
        return dict(self.db.execute('SELECT * FROM users WHERE user_id=?',(uid,)).fetchone())

    def rows(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM users ORDER BY user_id')]


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_migration_categories_and_repeat(self):
        variants = [
            (dict(), 'active', 0),
            (dict(profile_migration_required=1), 'active', 0),
            (dict(team=None), 'active', 1),
            (dict(responsibility_text='   '), 'active', 1),
            (dict(status='paused',active=0,team=None), 'paused', 1),
            (dict(status='paused',active=0,profile_migration_required=1), 'paused', 0),
            (dict(onboarding_step='responsibility',profile_migration_required=1), 'active', 1),
            (dict(status='pending_activation',active=0,team=None,onboarding_step='team',profile_migration_required=1), 'pending_activation', 0),
            (dict(status='pending_activation',active=0,profile_migration_required=1), 'pending_activation', 0),
            (dict(status='self_deleted',active=0,deleted_at='date',team=None,profile_migration_required=1), 'self_deleted', 0),
            (dict(status='access_denied',active=0,removed_by_admin=1,team=None,profile_migration_required=0), 'access_denied', 0),
            (dict(status='access_denied',active=0,removed_by_admin=1,team=None,profile_migration_required=1), 'access_denied', 1),
            (dict(status='self_deleted',active=0,removed_by_admin=1,deleted_at='legacy'), 'access_denied', 0),
        ]
        original=[user(user_id=i+2,**v[0]) for i,v in enumerate(variants)]
        c=SQLiteConn(original)
        await ensure_v2_foundation(c, 999)
        for old,row,(_,status,flag) in zip(original,c.rows(),variants):
            expected=dict(old,status=status,profile_migration_required=flag)
            self.assertEqual(row,expected)
        before=c.rows()
        await ensure_v2_foundation(c,999)
        self.assertEqual(before,c.rows())

    async def test_pending_revision_keeps_step_and_no_migration_flag(self):
        c=SQLiteConn([user(status='pending_activation',active=0,team=None,onboarding_step='name',profile_migration_required=1)])
        await ensure_v2_foundation(c,999)
        self.assertEqual(c.row(2)['onboarding_step'],'name')
        self.assertEqual(c.row(2)['profile_migration_required'],0)

    async def test_atomic_step_rejects_repeated_and_revoked(self):
        c=SQLiteConn([user(onboarding_step='name_confirm',profile_migration_required=1),
                      user(user_id=3,status='access_denied',removed_by_admin=1,onboarding_step='name_confirm',profile_migration_required=1)])
        ns=load('advance_profile_step',pool=FakePool(c)); f=ns['advance_profile_step']
        self.assertTrue(await f(2,'name_confirm','team',name='Old name',migration_only=True))
        self.assertFalse(await f(2,'name_confirm','name',migration_only=True))
        self.assertFalse(await f(3,'name_confirm','team',name='Other name',migration_only=True))
        self.assertEqual(c.row(2)['onboarding_step'],'team')
        self.assertEqual(c.row(3)['display_name'],'Old name')

    async def test_atomic_team_selection_rejects_stale_click(self):
        c=SQLiteConn([user(onboarding_step='team',profile_migration_required=1)])
        ns=load('set_profile_team',pool=FakePool(c),lock_org=AsyncMock()); f=ns['set_profile_team']
        self.assertTrue(await f(2,'analytics',onboarding_target='responsibility'))
        self.assertFalse(await f(2,'commerce',onboarding_target='responsibility'))
        self.assertEqual(c.row(2)['team'],'analytics')
        self.assertIsNone(c.row(2)['org_team_id'])
        self.assertEqual(c.row(2)['onboarding_step'],'responsibility')

    async def test_team_revision_finishes_and_does_not_activate(self):
        c=SQLiteConn([user(status='pending_activation',active=0,onboarding_step='team',profile_migration_required=1)])
        ns=load('set_profile_team',pool=FakePool(c),lock_org=AsyncMock())
        self.assertTrue(await ns['set_profile_team'](2,'commerce',onboarding_target='completed'))
        self.assertEqual(c.row(2)['status'],'pending_activation')
        self.assertEqual(c.row(2)['active'],0)
        self.assertEqual(c.row(2)['profile_migration_required'],0)
        self.assertEqual(c.row(2)['org_team_id'],12)

    async def test_responsibility_completion_preserves_access_status(self):
        c=SQLiteConn([user(onboarding_step='responsibility',profile_migration_required=1),
                      user(user_id=3,status='pending_activation',active=0,onboarding_step='responsibility'),
                      user(user_id=4,status='paused',active=0,onboarding_step='responsibility',profile_migration_required=1)])
        f=load('advance_profile_step',pool=FakePool(c))['advance_profile_step']
        for uid,status,active in [(2,'active',1),(3,'pending_activation',0),(4,'paused',0)]:
            self.assertTrue(await f(uid,'responsibility','completed',responsibility='New text'))
            row=c.row(uid)
            self.assertEqual((row['status'],row['active'],row['profile_migration_required'],row['responsibility_text']),(status,active,0,'New text'))

    async def test_restore_flag_keeps_incomplete_active_and_pending_separate(self):
        # Execute the real restore flag-normalization query on a synthetic already-restored profile.
        import ast
        from test_iteration2_patch1 import TREE
        f=next(n for n in TREE.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='restore_denied_user')
        sql=next(n.value for n in ast.walk(f) if isinstance(n,ast.Constant) and isinstance(n.value,str) and 'UPDATE users SET profile_migration_required=CASE' in n.value)
        c=SQLiteConn([user(team=None), user(user_id=3,status='pending_activation',active=0,team=None,profile_migration_required=1),user(user_id=4,profile_migration_required=1)])
        for i in (2,3,4): await c.execute(sql,i)
        self.assertEqual([c.row(i)['profile_migration_required'] for i in (2,3,4)],[1,0,0])

    async def test_recorded_invites_and_responses_include_manual_deliveries(self):
        c=SQLiteConn([user()]); f=load('weekly_invitation_recorded',pool=FakePool(c))['weekly_invitation_recorded']
        self.assertFalse(await f(2,KEY))
        c.db.execute('INSERT INTO weekly_participation VALUES(2,?,NULL,NULL)',(KEY,))
        self.assertFalse(await f(2,KEY))
        c.db.execute("UPDATE weekly_participation SET invited_at='now'")
        self.assertTrue(await f(2,KEY))
        c.db.execute("UPDATE weekly_participation SET invited_at=NULL,response='no'")
        self.assertTrue(await f(2,KEY))
        c.db.execute("UPDATE weekly_participation SET response='yes'")
        self.assertTrue(await f(2,KEY))
        c.db.execute('DELETE FROM weekly_participation')
        c.db.execute("INSERT INTO broadcast_deliveries VALUES(2,?,'random_checkin_manual_1')",(KEY,))
        self.assertTrue(await f(2,KEY)); self.assertFalse(await f(2,'2026-W50'))


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    def env(self,row,**kw):
        defaults=dict(get_user=AsyncMock(return_value=row),advance_profile_step=AsyncMock(return_value=True),
            set_profile_team=AsyncMock(return_value=True),get_flow=AsyncMock(return_value=None),
            send_profile_step=AsyncMock(),clean_name=lambda x:x,REGISTRATION_TEAM_LABELS={'commerce':'Commerce'},
            profile_migration_start_keyboard=Mock(),notify_owner_pending_activation=AsyncMock(),clear_flow=AsyncMock())
        defaults.update(kw)
        return load('profile_access_problem','access_denied_message','profile_migration_start_callback',
            'profile_keep_name_callback','profile_change_name_callback','profile_team_callback','profile_command',**defaults)

    async def test_blocked_and_deleted_callbacks_do_not_mutate(self):
        for row in (user(status='access_denied',removed_by_admin=1,profile_migration_required=1,onboarding_step='name_confirm'),
                    user(status='self_deleted',deleted_at='date',profile_migration_required=1,onboarding_step='team'),
                    user(removed_by_admin=1,profile_migration_required=1), user(deleted_at='date',profile_migration_required=1)):
            for fn,data in [('profile_migration_start_callback','profile_migration_start'),('profile_keep_name_callback','profile_keep_name'),('profile_change_name_callback','profile_change_name'),('profile_team_callback','profile_team:commerce')]:
                ns=self.env(row); c=cb(data,2); await ns[fn](c)
                ns['advance_profile_step'].assert_not_awaited(); ns['set_profile_team'].assert_not_awaited(); c.answer.assert_awaited_once()
                expected=ns['profile_access_problem'](row)
                c.answer.assert_awaited_once_with(expected,show_alert=True)

    async def test_old_start_button_does_not_reset_in_progress(self):
        ns=self.env(user(onboarding_step='responsibility',profile_migration_required=1)); c=cb('profile_migration_start',2)
        await ns['profile_migration_start_callback'](c); ns['advance_profile_step'].assert_not_awaited()
        c.answer.assert_awaited_once_with('Этот шаг уже завершён.',show_alert=True)

    async def test_stale_name_buttons_do_not_reset(self):
        for fn in ('profile_keep_name_callback','profile_change_name_callback'):
            ns=self.env(user(onboarding_step='team',profile_migration_required=1)); c=cb('old',2)
            await ns[fn](c); ns['advance_profile_step'].assert_not_awaited(); c.answer.assert_awaited_once_with('Этот шаг уже завершён.',show_alert=True)

    async def test_completed_and_pending_do_not_enter_legacy_flow(self):
        for row in (user(),user(status='pending_activation',profile_migration_required=1,active=0)):
            ns=self.env(row); c=cb('profile_migration_start',2); await ns['profile_migration_start_callback'](c)
            ns['advance_profile_step'].assert_not_awaited(); c.answer.assert_awaited_once_with('Профиль уже обновлён.',show_alert=True)

    async def test_active_and_paused_migration_start(self):
        for status,active in [('active',1),('paused',0)]:
            row=user(status=status,active=active,profile_migration_required=1); ns=self.env(row); c=cb('profile_migration_start',2)
            await ns['profile_migration_start_callback'](c)
            ns['advance_profile_step'].assert_awaited_once_with(2,'completed','name_confirm',migration_only=True)

    async def test_keep_legacy_single_name_still_supported(self):
        ns=self.env(user(display_name='Name',onboarding_step='name_confirm',profile_migration_required=1)); c=cb('profile_keep_name',2)
        await ns['profile_keep_name_callback'](c); ns['advance_profile_step'].assert_awaited_once_with(2,'name_confirm','team',name='Name',migration_only=True)

    async def test_profile_command_resumes_current_step(self):
        row=user(onboarding_step='responsibility',profile_migration_required=1); ns=self.env(row); c=cb('profile',2)
        message=c.message; message.from_user=c.from_user; await ns['profile_command'](message)
        ns['send_profile_step'].assert_awaited_once_with(message,row); ns['profile_migration_start_keyboard'].assert_not_called()

    async def test_onboarding_department_and_revision(self):
        for flow,target in [(None,'responsibility'),(dict(flow_type='profile_revision_target',cycle_key='team'),'completed')]:
            ns=self.env(user(status='pending_activation',active=0,onboarding_step='team'),get_flow=AsyncMock(return_value=flow)); c=cb('profile_team:commerce',2)
            await ns['profile_team_callback'](c)
            ns['set_profile_team'].assert_awaited_once_with(2,'commerce',onboarding_target=target)
            self.assertEqual(ns['notify_owner_pending_activation'].await_count,int(flow is not None))

    async def test_active_completion_never_requests_reactivation(self):
        old=user(onboarding_step='responsibility',profile_migration_required=1); new=user()
        ns=load('finish_profile_after_responsibility','profile_access_problem','access_denied_message',get_user=AsyncMock(side_effect=[old,new]),
                advance_profile_step=AsyncMock(return_value=True),get_flow=AsyncMock(return_value=None),
                notify_owner_pending_activation=AsyncMock(),maybe_offer_current_week_after_profile_update=AsyncMock())
        msg=cb('complete',2).message; await ns['finish_profile_after_responsibility'](msg,2,'New text')
        ns['notify_owner_pending_activation'].assert_not_awaited(); ns['maybe_offer_current_week_after_profile_update'].assert_awaited_once_with(2)
        msg.answer.assert_awaited_once_with('Профиль обновлён.')


class InvitationTests(unittest.IsolatedAsyncioTestCase):
    def env(self, now, row=None, **kw):
        defaults=dict(datetime=clock(now),CHECKIN_WEEKDAY=0,CHECKIN_HOUR=10,MATCH_WEEKDAY=1,MATCH_HOUR=11,
            THANKS_REMINDER_WEEKDAY=2,THANKS_REMINDER_HOUR=11,THANKS_DIGEST_WEEKDAY=4,THANKS_REVIEW_HOUR=15,THANKS_DIGEST_HOUR=16,
            _checkin_delivery_lock=asyncio.Lock(),get_user=AsyncMock(return_value=row if row is not None else user()),
            get_job_status=AsyncMock(return_value=None),weekly_invitation_recorded=AsyncMock(return_value=False),
            safe_send_message=AsyncMock(),record_weekly_invite=AsyncMock(),mark_broadcast_delivered=AsyncMock(),
            checkin_keyboard=Mock(),TelegramForbiddenError=type('TelegramForbiddenError',(Exception,),{}),
            deactivate_unreachable_user=AsyncMock(),logging=Mock(),get_pending_broadcast_users=AsyncMock(return_value=[{'user_id':2}]),
            claim_job=AsyncMock(return_value=True),finish_job=AsyncMock(),fail_job=AsyncMock())
        defaults.update(kw)
        return load('maybe_offer_current_week_after_profile_update','scheduler_new_run_due','week_minute','current_cycle',
                    'checkin_profile_eligible','send_weekly_checkin','run_job_once',**defaults)

    @staticmethod
    def time(day,h,m=0):
        return datetime(2026,11 if day>=29 else 12,day,h,m,tzinfo=TZ)

    async def test_window_boundaries(self):
        cases=[(29,23,59,False),(30,9,59,False),(30,10,0,True),(30,23,59,True),(1,0,0,True),(1,10,59,True),(1,11,0,False),(2,10,0,False)]
        for d,h,m,expected in cases:
            ns=self.env(self.time(d,h,m)); await ns['maybe_offer_current_week_after_profile_update'](2)
            self.assertEqual(ns['safe_send_message'].await_count,int(expected),(d,h,m))

    async def test_ineligible_profiles_are_not_invited(self):
        for row in (user(status='paused',active=0),user(status='pending_activation',active=0),user(status='access_denied'),user(status='self_deleted'),user(deleted_at='date'),user(removed_by_admin=1),user(onboarding_step='team'),user(profile_migration_required=1)):
            ns=self.env(self.time(30,10),row); await ns['maybe_offer_current_week_after_profile_update'](2); ns['safe_send_message'].assert_not_awaited()

    async def test_already_invited_or_answered(self):
        ns=self.env(self.time(30,10),weekly_invitation_recorded=AsyncMock(return_value=True)); await ns['maybe_offer_current_week_after_profile_update'](2)
        ns['safe_send_message'].assert_not_awaited()

    async def test_any_matching_claim_closes_late_invitation(self):
        for state in ('running','completed','failed'):
            ns=self.env(self.time(1,10),get_job_status=AsyncMock(return_value=state)); await ns['maybe_offer_current_week_after_profile_update'](2)
            ns['safe_send_message'].assert_not_awaited()

    async def test_concurrent_regular_and_late_invite_once(self):
        delivered=set()
        async def record(uid,key): delivered.add((uid,key))
        async def existing(uid,key): return (uid,key) in delivered
        ns=self.env(self.time(30,10),weekly_invitation_recorded=existing,record_weekly_invite=record)
        await asyncio.gather(ns['send_weekly_checkin'](KEY),ns['maybe_offer_current_week_after_profile_update'](2))
        ns['safe_send_message'].assert_awaited_once(); ns['mark_broadcast_delivered'].assert_awaited_once_with('random_checkin',KEY,2)

    async def test_match_claim_waits_for_invite_to_finish(self):
        ns=self.env(self.time(1,10)); entered=asyncio.Event(); release=asyncio.Event()
        async def send(*a,**kw): entered.set(); await release.wait()
        ns['safe_send_message']=send
        invite=asyncio.create_task(ns['maybe_offer_current_week_after_profile_update'](2))
        await entered.wait(); action=AsyncMock(); match=asyncio.create_task(ns['run_job_once']('random_match',KEY,action))
        await asyncio.sleep(0); ns['claim_job'].assert_not_awaited(); release.set(); await asyncio.gather(invite,match)
        ns['claim_job'].assert_awaited_once_with('random_match',KEY); action.assert_awaited_once()

    async def test_standard_skips_existing_invitation_manual_can_repeat(self):
        ns=self.env(self.time(30,10),weekly_invitation_recorded=AsyncMock(return_value=True)); await ns['send_weekly_checkin'](KEY)
        ns['safe_send_message'].assert_not_awaited(); await ns['send_weekly_checkin'](KEY,'random_checkin_manual_1'); ns['safe_send_message'].assert_awaited_once()

    async def test_failed_telegram_send_not_marked_delivered(self):
        ns=self.env(self.time(30,10),safe_send_message=AsyncMock(side_effect=RuntimeError('test error')))
        await ns['maybe_offer_current_week_after_profile_update'](2); ns['record_weekly_invite'].assert_not_awaited(); ns['mark_broadcast_delivered'].assert_not_awaited()


if __name__=='__main__':
    unittest.main(verbosity=2)
