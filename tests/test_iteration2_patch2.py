"""Offline regression tests for iteration 2 patch 2. No live bot or database."""
from __future__ import annotations

import ast
import json
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from test_iteration2_patch1 import load, FakePool
from iteration2_admin import (change_department, change_org_team, ensure_admin_schema, normalized_label,
    restored_status, role_label, broadcast_status_message, lock_org)


class Conn:
    def __init__(self, *, vals=(), rows=(), result='UPDATE 1', fetched=()):
        self.execute = AsyncMock(return_value=result)
        self.executemany = AsyncMock()
        self.fetchval = AsyncMock(side_effect=list(vals))
        self.fetchrow = AsyncMock(side_effect=list(rows))
        self.fetch = AsyncMock(return_value=list(fetched))

    @asynccontextmanager
    async def transaction(self, **kw):
        yield


def sql_calls(conn):
    return [c.args for c in conn.execute.await_args_list]


def cb(data, user_id=1):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=user_id), answer=AsyncMock(),
        message=SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock(), edit_text=AsyncMock(),
                                chat=SimpleNamespace(id=user_id)))


class PureTests(unittest.TestCase):
    def test_normalize_names(self):
        self.assertEqual(normalized_label('  Новый   отдел '),'Новый отдел')
        for name in ('','X','A\nB','A\rB','X'*101):
            self.assertIsNone(normalized_label(name))

    def test_restore_active_or_paused(self):
        for prev in ('active','paused'):
            self.assertEqual(restored_status(dict(access_denied_previous_status=prev)),'active')

    def test_unmoderated_profile_does_not_bypass_activation(self):
        for profile in (dict(access_denied_previous_status='pending_activation',activated_at=1),
                        dict(access_denied_reason='activation_rejected',onboarding_step='completed',team='commerce',responsibility_text='x'),{}):
            self.assertEqual(restored_status(profile),'pending_activation')

    def test_old_approved_profile_restored(self):
        self.assertEqual(restored_status(dict(activated_at=1)),'active')
        self.assertEqual(restored_status(dict(onboarding_step='completed',team='commerce',responsibility_text='x')),'active')

    def test_localized_labels(self):
        self.assertEqual([role_label(x) for x in ('owner','admin','user')],['Владелец','Администратор','Сотрудник'])
        self.assertEqual(broadcast_status_message('completed'),'Рассылка уже завершена.')
        self.assertEqual(broadcast_status_message('cancelled'),'Рассылка отменена.')
        self.assertIn('неактуальна',broadcast_status_message(None))

    def test_callback_lengths(self):
        # Telegram callback_data maximum: 64 UTF-8 bytes, including long old keys and bigint IDs.
        for dept in ('strategic_initiatives','d_'+'a'*16):
            for fmt in ('admin_profile_team:9223372036854775807:{}','org_ts:restore:9223372036854775807:{}','org_mt:9223372036854775807:{}'):
                self.assertLessEqual(len(fmt.format(dept).encode()),64)

    def test_department_and_team_actions_are_separate(self):
        tree=ast.parse((Path(__file__).resolve().parents[1]/'main.py').read_text(encoding='utf-8'))
        funcs={n.name:n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
        dep=ast.unparse(funcs['send_org_departments']); team=ast.unparse(funcs['send_org_team_list'])
        self.assertIn('Переименовать департамент',dep)
        self.assertNotIn('Переименовать департамент',team)
        self.assertIn('Переименовать команду',team)
        self.assertNotIn('Переименовать команду',dep)


class DBContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_schema_additive_seed_idempotence(self):
        c=Conn()
        await ensure_admin_schema(c,{'commerce':'Коммерция','external':'Другая вертикаль'})
        await ensure_admin_schema(c,{'commerce':'Коммерция','external':'Другая вертикаль'})
        for call in c.executemany.await_args_list:
            self.assertIn('ON CONFLICT (department_key) DO NOTHING',call.args[0])
            self.assertEqual(call.args[1],[('commerce','Коммерция',0)])
        self.assertFalse(any('DROP ' in x[0] or 'DELETE ' in x[0] for x in sql_calls(c)))

    async def test_add_department_preserves_short_key(self):
        c=Conn(vals=[False]); ok,_=await change_department(c,1,'add',name='Новый департамент')
        self.assertTrue(ok)
        insert=next(x for x in sql_calls(c) if 'INSERT INTO org_departments' in x[0])
        self.assertTrue(insert[1].startswith('d_')); self.assertEqual(len(insert[1]),18)
        self.assertEqual(insert[2],'Новый департамент')

    async def test_duplicate_department_not_inserted(self):
        c=Conn(vals=[True]); ok,_=await change_department(c,1,'add',name='Коммерция')
        self.assertFalse(ok); self.assertEqual(len(sql_calls(c)),1) # lock only

    async def test_system_department_protected(self):
        c=Conn(); self.assertFalse((await change_department(c,1,'archive',key='external'))[0])
        self.assertEqual(len(sql_calls(c)),1)

    async def test_rename_department_does_not_modify_users_or_teams(self):
        c=Conn(vals=[False],rows=[dict(name='Коммерция',is_active=True)])
        self.assertTrue((await change_department(c,1,'rename',key='commerce',name='Продажи и маркетинг'))[0])
        calls=sql_calls(c); self.assertTrue(any('UPDATE org_departments SET name' in x[0] for x in calls))
        self.assertFalse(any('UPDATE users' in x[0] or 'UPDATE org_teams' in x[0] for x in calls))

    async def test_department_archive_blocks_members_and_teams(self):
        for counts in ([1,0],[0,2]):
            c=Conn(vals=counts,rows=[dict(name='Коммерция',is_active=True)])
            self.assertFalse((await change_department(c,1,'archive',key='commerce'))[0]); self.assertEqual(len(sql_calls(c)),1)

    async def test_empty_department_archive_and_restore(self):
        c=Conn(vals=[0,0],rows=[dict(name='Коммерция',is_active=True)])
        self.assertTrue((await change_department(c,1,'archive',key='commerce'))[0])
        self.assertTrue(any('is_active=FALSE' in x[0] for x in sql_calls(c)))
        c=Conn(rows=[dict(name='Коммерция',is_active=False)])
        self.assertTrue((await change_department(c,1,'restore',key='commerce'))[0])
        self.assertTrue(any('is_active=TRUE' in x[0] for x in sql_calls(c)))

    async def test_archive_team_blocks_closed_or_active_members(self):
        c=Conn(vals=[True,1],rows=[dict(name='Продажи',is_active=True)])
        self.assertFalse((await change_org_team(c,1,'archive','commerce',2))[0]); self.assertEqual(len(sql_calls(c)),1)
        self.assertIn('deleted_at IS NULL',c.fetchval.await_args.args[0])
        self.assertNotIn('removed_by_admin',c.fetchval.await_args.args[0])

    async def test_empty_team_archive_restore(self):
        c=Conn(vals=[True,0],rows=[dict(name='Продажи',is_active=True)])
        self.assertTrue((await change_org_team(c,1,'archive','commerce',2))[0])
        c=Conn(vals=[True],rows=[dict(name='Продажи',is_active=False)])
        self.assertTrue((await change_org_team(c,1,'restore','commerce',2))[0])

    async def test_team_move_preserves_team_id_and_moves_members(self):
        c=Conn(vals=[True,True,False],rows=[dict(name='Продажи',is_active=True)])
        ok,_=await change_org_team(c,1,'move','commerce',2,destination='product')
        self.assertTrue(ok)
        self.assertTrue(any('UPDATE org_teams SET department_key' in x[0] and x[1:]==(2,'product') for x in sql_calls(c)))
        self.assertTrue(any('UPDATE users SET team' in x[0] and 'org_team_id=$1' in x[0] and x[1:]==(2,'product') for x in sql_calls(c)))

    async def test_team_move_duplicate_or_archived_destination_refused(self):
        for vals in ([True,False],[True,True,True]):
            c=Conn(vals=vals,rows=[dict(name='Продажи',is_active=True)])
            self.assertFalse((await change_org_team(c,1,'move','commerce',2,destination='product'))[0]); self.assertEqual(len(sql_calls(c)),1)

    async def test_archived_department_rejects_profile_assignment(self):
        c=Conn(vals=[False]); ns=load('set_profile_team',pool=FakePool(c),lock_org=lock_org)
        self.assertFalse(await ns['set_profile_team'](2,'commerce')); self.assertEqual(len(sql_calls(c)),1)

    async def test_cache_uses_active_departments_and_historical_labels(self):
        c=Conn(fetched=[dict(department_key='commerce',name='Новая коммерция',is_active=True),dict(department_key='old',name='Архив',is_active=False)])
        active,all_labels={},{}
        ns=load('refresh_department_cache',pool=FakePool(c),REGISTRATION_TEAM_LABELS=active,TEAM_LABELS=all_labels,DEPARTMENT_SEEDS={'external':'Другая вертикаль'},LEGACY_TEAM_LABELS={'sales':'Продажи'})
        await ns['refresh_department_cache']()
        self.assertEqual(active,{'commerce':'Новая коммерция','external':'Другая вертикаль'})
        self.assertEqual(all_labels['old'],'Архив')

    async def test_close_reason_audited_not_in_user_notification(self):
        c=Conn(); sync=AsyncMock(); ns=load('remove_user_by_admin',pool=FakePool(c),ADMIN_ID=1,is_admin=lambda x:x==1,json=json,refresh_admin_cache=AsyncMock(),sync_chat_commands=sync)
        self.assertTrue(await ns['remove_user_by_admin'](2,1,'Внутренняя причина'))
        calls=sql_calls(c); self.assertIn('access_denied_reason_text=$2',calls[0][0]); self.assertEqual(calls[0][1:],(2,'Внутренняя причина',1))
        self.assertEqual(json.loads(calls[-1][-1]),{'reason':'Внутренняя причина'}); sync.assert_awaited_once_with(2)
        callback=cb('admin_access_commit:token'); send=AsyncMock(); clear=AsyncMock()
        flow=dict(flow_type='admin_access_close',step='confirm',cycle_key='token',recipient_id=2,draft_text='Внутренняя причина')
        ns=load('admin_access_commit_callback',is_admin=lambda x:True,get_flow=AsyncMock(return_value=flow),remove_user_by_admin=AsyncMock(return_value=True),clear_flow=clear,safe_send_message=send,access_denied_message=lambda:'Доступ закрыт',logging=Mock())
        await ns['admin_access_commit_callback'](callback)
        send.assert_awaited_once_with(2,'Доступ закрыт')

    async def test_access_denial_does_not_target_owner_or_deleted(self):
        c=Conn(result='UPDATE 0'); ns=load('remove_user_by_admin',pool=FakePool(c),ADMIN_ID=1,is_admin=lambda x:x==1,json=json,refresh_admin_cache=AsyncMock(),sync_chat_commands=AsyncMock())
        self.assertFalse(await ns['remove_user_by_admin'](1,1,'Причина')); self.assertFalse(await ns['remove_user_by_admin'](2,9,'Причина'))
        self.assertFalse(await ns['remove_user_by_admin'](2,1,'Причина'))
        self.assertEqual(len(sql_calls(c)),1); self.assertIn('deleted_at IS NULL',sql_calls(c)[0][0])

    async def test_restore_preserves_profile_and_enables_notifications(self):
        c=Conn(rows=[dict(access_denied_previous_status='paused',access_denied_reason='admin_revoked',access_denied_reason_text='Причина')]); sync=AsyncMock()
        ns=load('restore_denied_user',pool=FakePool(c),ADMIN_ID=1,is_admin=lambda x:x==1,json=json,restored_status=restored_status,refresh_admin_cache=AsyncMock(),sync_chat_commands=sync)
        self.assertEqual(await ns['restore_denied_user'](2,1),'active')
        update=sql_calls(c)[0]; self.assertEqual(update[1:],(2,'active',1)); self.assertIn('delivery_available=1',update[0]); self.assertIn("role='user'",update[0])
        for field in ('display_name','team=','org_team_id','responsibility_text','onboarding_step','name_confirmed'):
            self.assertNotIn(field,update[0])
        sync.assert_awaited_once_with(2)

    async def test_stale_confirm_does_not_apply(self):
        for fn,data in [('org_department_confirm_callback','org_dc:old'),('org_team_confirm_callback','org_tc:old'),('admin_access_commit_callback','admin_access_commit:old')]:
            call=cb(data); ns=load(fn,is_admin=lambda x:True,get_flow=AsyncMock(return_value=None)); await ns[fn](call); call.answer.assert_awaited_once()

    async def test_nonadmin_cannot_open_org_edit(self):
        call=cb('org_dept_add',9); ns=load('org_dept_add_callback',is_admin=lambda x:False)
        await ns['org_dept_add_callback'](call); call.answer.assert_awaited_once_with('Нет доступа.',show_alert=True)

    async def test_personal_menu_removed_for_former_admin(self):
        bot=SimpleNamespace(set_my_commands=AsyncMock(),delete_my_commands=AsyncMock())
        ns=load('sync_chat_commands',bot=bot,is_admin=lambda u:u==1,USER_BOT_COMMANDS=['suggest'],BotCommand=lambda **kw:kw,BotCommandScopeChat=lambda **kw:kw,logging=Mock())
        await ns['sync_chat_commands'](2); bot.delete_my_commands.assert_awaited_once_with(scope={'chat_id':2})
        await ns['sync_chat_commands'](1); bot.set_my_commands.assert_awaited_once(); self.assertIn('suggest',bot.set_my_commands.await_args.args[0])

    async def test_startup_resets_only_former_admin_menus(self):
        sync=AsyncMock(); c=Conn(fetched=[dict(target_user_id=1),dict(target_user_id=2)])
        ns=load('reset_known_former_admin_menus',pool=FakePool(c),is_admin=lambda u:u==1,sync_chat_commands=sync,logging=Mock())
        await ns['reset_known_former_admin_menus'](); sync.assert_awaited_once_with(2)

    async def test_broadcast_repeat_reports_completed(self):
        c=Conn(rows=[None]); call=cb('admin_message_confirm:100'); lookup=AsyncMock(return_value='completed')
        ns=load('admin_message_send_callback',pool=FakePool(c),is_admin=lambda x:True,lookup_broadcast_state=lookup,broadcast_status_message=broadcast_status_message)
        await ns['admin_message_send_callback'](call); call.answer.assert_awaited_once_with('Рассылка уже завершена.',show_alert=True)

    async def test_broadcast_cancel_records_state_atomically(self):
        c=Conn(vals=[1]); call=cb('admin_message_cancel:100'); save=AsyncMock()
        ns=load('admin_message_cancel_callback',pool=FakePool(c),is_admin=lambda x:True,set_broadcast_state=save)
        await ns['admin_message_cancel_callback'](call); save.assert_awaited_once_with(c,'1:1:100','cancelled')


if __name__=='__main__':
    unittest.main(verbosity=2)
