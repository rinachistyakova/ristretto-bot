"""Offline tests of the exact production function bodies. No external I/O, credentials or live database."""
from __future__ import annotations

import ast
import asyncio
import csv
import io
import json
import logging
import random
import unittest
from datetime import datetime, timedelta, date
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from test_iteration2_patch1 import load, FakePool
from test_iteration2_patch2 import Conn, cb
from iteration2_ops import (week_start,week_key,shift_week,week_label,date_label,valid_view_week,
    scheduled_friday,can_approve_week,next_job_time,audit_label,audit_category,audit_where,audit_details,
    audit_csv,csv_safe,safe_error,stage_test_allowed,telegram_chunks,DIGEST_STATUS,JOB_STATUS,JOB_SPECS,AUDIT_CATEGORIES)

TZ=ZoneInfo('Europe/Istanbul')
ROOT=Path(__file__).resolve().parents[1]
KEY='2026-W49'


def moment(day=29,hour=18,month=11,year=2026):
    return datetime(year,month,day,hour,tzinfo=TZ)


def clock(now):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    return Clock


def ops_load(*names, now=None, **kw):
    env=dict(week_start=week_start,week_key=week_key,shift_week=shift_week,week_label=week_label,
        date_label=date_label,valid_view_week=valid_view_week,scheduled_friday=scheduled_friday,
        can_approve_week=can_approve_week,next_job_time=next_job_time,datetime=clock(now) if now else datetime,
        timedelta=timedelta,THANKS_DIGEST_HOUR=16,THANKS_REVIEW_HOUR=15,DIGEST_STATUS=DIGEST_STATUS,
        JOB_STATUS=JOB_STATUS,JOB_SPECS=JOB_SPECS,AUDIT_CATEGORIES=AUDIT_CATEGORIES,
        audit_label=audit_label,audit_where=audit_where,audit_details=audit_details,audit_csv=audit_csv,
        safe_error=safe_error,stage_test_allowed=stage_test_allowed,telegram_chunks=telegram_chunks,
        InlineKeyboardButton=lambda **x:SimpleNamespace(**x),InlineKeyboardMarkup=lambda **x:SimpleNamespace(**x),
        logging=Mock(),random=random,json=json,ADMIN_ID=1,combinations=combinations)
    env.update(kw)
    return load(*names,**env)


class PureTests(unittest.TestCase):
    def test_week_navigation_year_boundary(self):
        self.assertEqual(week_start(KEY),date(2026,11,30))
        self.assertEqual(shift_week('2026-W53',1),'2027-W01')
        self.assertEqual(shift_week('2027-W01',-1),'2026-W53')
        self.assertEqual(week_label(KEY),'30 ноября 2026 — 6 декабря 2026')
        self.assertEqual(date_label(scheduled_friday(KEY,TZ)),'4 декабря 2026')

    def test_only_one_future_week_and_invalid_keys(self):
        for key in ('2026-W48','2026-W49','2026-W47'):
            self.assertTrue(valid_view_week(key,moment()))
        for key in ('2026-W50','2026-W00','2025-W53','foo','2026-W1','0000-W01'):
            self.assertFalse(valid_view_week(key,moment()))

    def test_review_and_publication_schedule(self):
        self.assertFalse(can_approve_week(KEY,moment(4,14,12)))
        self.assertTrue(can_approve_week(KEY,moment(4,15,12)))
        self.assertEqual(scheduled_friday(KEY,TZ),moment(4,16,12))

    def test_next_weekly_jobs(self):
        now=moment()
        for job,day,h in [('random_checkin',30,10)]:
            self.assertEqual(next_job_time(job,now),moment(day,h))
        self.assertEqual(next_job_time('random_match',now),moment(1,11,12))
        self.assertEqual(next_job_time('thanks_reminder',now),moment(2,11,12))
        self.assertEqual(next_job_time('thanks_digest_prepare',now),moment(4,15,12))
        self.assertEqual(next_job_time('thanks_friday_delivery',now),moment(4,16,12))

    def test_next_summary_boundary(self):
        name='improvement_suggestions_summary'
        self.assertEqual(next_job_time(name,moment(1,9,12)),moment(1,10,12))
        self.assertEqual(next_job_time(name,moment(1,10,12)),moment(15,10,12))
        self.assertEqual(next_job_time(name,moment(31,23,12)),moment(1,10,1,2027))

    def test_audit_categories_and_filters(self):
        self.assertEqual(audit_category('admin_org_team_moved'),'org')
        self.assertEqual(audit_category('admin_edit_name'),'profile')
        self.assertEqual(audit_category('add_admin'),'access')
        self.assertEqual(audit_category('group_thanks_keep'),'thanks')
        self.assertEqual(audit_label('revoke_access'),'Закрытие доступа')
        q,p=audit_where('thanks',42)
        self.assertIn('a.admin_user_id=$1',q); self.assertEqual(p[0],42)
        self.assertIn('group_thanks_keep',p[1]); self.assertNotIn('admin_edit_name',p[1])
        self.assertEqual(audit_where('all',None)[1],[None])
        with self.assertRaises(ValueError): audit_where('malicious',None)

    def test_audit_details_only_recorded_values(self):
        self.assertEqual(audit_details('{}'),[])
        self.assertEqual(audit_details({'old':'До','new':'После','private_text':'SECRET'}),[('Было','До'),('Стало','После')])
        self.assertEqual(audit_details('not-json'),[])

    def test_csv_utf8_bom_and_formula_protection(self):
        row=dict(id=1,created_at=moment(),actor_name='=HYPERLINK("bad")',admin_user_id=1,
                 action='admin_edit_name',target_name=' @test',target_user_id=2,object_type='user',object_id=2,
                 metadata={'old':'Старое','new':'Новое','private_text':'SECRET'})
        data=audit_csv([row],TZ)
        self.assertTrue(data.startswith(b'\xef\xbb\xbf'))
        parsed=list(csv.reader(io.StringIO(data.decode('utf-8-sig')),delimiter=';'))
        self.assertEqual(len(parsed),2); self.assertTrue(parsed[1][2].startswith("'=")); self.assertTrue(parsed[1][6].startswith("'"))
        self.assertIn('Было: Старое',parsed[1][-1]); self.assertNotIn('SECRET',data.decode('utf-8-sig'))
        for val in ('=1+1','+1','-1',' @x','\t=1'):
            self.assertTrue(csv_safe(val).startswith("'"))

    def test_error_redaction(self):
        out=safe_error('https://api.telegram.org/bot123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ012345/send postgres://u:p@h/db token 123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ012345')
        self.assertNotIn('ABCDEFGHIJKLMNOPQRSTUVWXYZ',out); self.assertNotIn('u:p@h',out)
        self.assertLessEqual(len(safe_error('x'*2000)),500)

    def test_unicode_chunks_no_loss(self):
        text='я😀'*2000+'\n\n'+('строка\n'*1300)
        chunks=telegram_chunks(text,3500)
        self.assertEqual(''.join(chunks),text)
        self.assertTrue(all(len(x.encode('utf-16-le'))//2<=3500 for x in chunks))
        self.assertEqual(telegram_chunks('короткий'),['короткий'])

    def test_stage_guard(self):
        for env,flag,bot in [('production','1','random_ristretto_stage_bot'),('staging','0','random_ristretto_stage_bot'),('staging','1','random_ristretto_bot'),(None,'1','random_ristretto_stage_bot')]:
            self.assertFalse(stage_test_allowed(env,flag,bot))
        self.assertTrue(stage_test_allowed('staging','1','random_ristretto_stage_bot'))

    def test_public_renderer_uses_only_recipient_data(self):
        ns=ops_load('render_public_digest','clean_name',team_label=lambda t:'Департамент получателя',truncate_public_thanks=lambda t:t[:200])
        people=[dict(id=1,display_name='Получатель',team='receiving',public_text='Спасибо за помощь',message_text='PRIVATE-ONLY',
            sender_name='AUTHOR-SECRET',sender_username='@AUTHOR-SECRET',sender_team='AUTHOR-SECRET')]
        groups=[dict(id=2,target_name='Рабочая группа',public_text='Спасибо группе',author_name='AUTHOR-SECRET')]
        rendered=ns['render_public_digest'](KEY,people,groups)
        self.assertIn('Получатель',rendered);self.assertIn('Рабочая группа',rendered)
        self.assertNotIn('AUTHOR-SECRET',rendered);self.assertNotIn('PRIVATE-ONLY',rendered)
        self.assertEqual(rendered,ns['render_public_digest'](KEY,people,groups))
        self.assertIsNone(ns['render_public_digest'](KEY,[],[]))

    def test_week_menu_no_early_approve(self):
        ns=ops_load('digest_review_keyboard','week_navigation','current_cycle',now=moment())
        kb=ns['digest_review_keyboard'](KEY,'draft')
        data=[b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn('highlights_week:2026-W48',data);self.assertNotIn('digest_approve:'+KEY,data)
        self.assertIn('digest_moderate:'+KEY,data);self.assertIn('digest_preview:'+KEY,data)

    def test_week_menu_approve_only_draft(self):
        ns=ops_load('digest_review_keyboard','week_navigation','current_cycle',now=moment(4,15,12))
        for state,has in [('draft',True),('approved',False),('published',False)]:
            kb=ns['digest_review_keyboard'](KEY,state)
            self.assertEqual(any(b.callback_data=='digest_approve:'+KEY for row in kb.inline_keyboard for b in row),has)

    def test_visibility_names_and_search_buttons(self):
        ns=ops_load('thanks_visibility_keyboard')
        kb=ns['thanks_visibility_keyboard']()
        self.assertEqual([r[0].text for r in kb.inline_keyboard][:3],['Только лично','Лично + анонимно в дайджест','Только в дайджест (анонимно)'])
        tree=ast.parse((ROOT/'main.py').read_text(encoding='utf-8'))
        for name in ('thanks_search_results_keyboard','flow_message_handler'):
            node=next(n for n in tree.body if getattr(n,'name',None)==name)
            self.assertIn('Найти коллегу по департаменту',ast.unparse(node))
            self.assertIn('Поблагодарить команду или группу',ast.unparse(node))

    def test_match_pairs_triples_no_repeat_when_possible(self):
        ns=ops_load('normalized_pair','pair_team_kind','pair_score','group_edges','plan_score','build_match_plan')
        for n in (2,3,5,8):
            users=[dict(user_id=i,team='x' if i%2 else 'y') for i in range(1,n+1)]
            hist={(1,2):dict(count=1,last_matched_at=moment())} if n>3 else {}
            groups=ns['build_match_plan'](users,hist,{},KEY,trials=200)
            self.assertEqual(sorted(u['user_id'] for g in groups for u in g),list(range(1,n+1)))
            self.assertTrue(all(len(g) in (2,3) for g in groups))
            self.assertEqual(sum(len(g)==3 for g in groups),n%2)
            if hist: self.assertFalse(any({1,2}.issubset({u['user_id'] for u in g}) for g in groups))


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_navigation_read_only_and_nonadmin_rejected(self):
        render=AsyncMock(); ns=ops_load('highlights_week_navigation',now=moment(),is_admin=lambda x:x==1,send_highlights_menu=render)
        await ns['highlights_week_navigation'](cb('highlights_week:'+KEY,2));render.assert_not_awaited()
        await ns['highlights_week_navigation'](cb('highlights_week:2026-W50',1));render.assert_not_awaited()
        c=cb('highlights_week:'+KEY,1);await ns['highlights_week_navigation'](c);render.assert_awaited_once_with(c.message,KEY)

    async def test_highlights_menu_does_not_create_draft(self):
        ns=ops_load('send_highlights_menu',now=moment(),get_digest_status=AsyncMock(return_value=None),
            get_week_thanks_counts=AsyncMock(return_value=dict(public_total=3,approved=1,pending=2,removed=0)),digest_review_keyboard=Mock())
        m=SimpleNamespace(answer=AsyncMock());await ns['send_highlights_menu'](m,KEY)
        text=m.answer.await_args.args[0]
        self.assertIn('Черновик',text);self.assertIn('04.12.2026 16:00',text);self.assertIn('Ждут модерации: 2',text)

    async def test_counts_union_includes_unique_senders(self):
        conn=Conn(rows=[dict(total=6,senders=2,public_total=5,approved=2,pending=2,removed=1)])
        ns=ops_load('get_week_thanks_counts',pool=FakePool(conn))
        result=await ns['get_week_thanks_counts'](KEY)
        query,key=conn.fetchrow.await_args.args
        self.assertIn('UNION ALL',query);self.assertIn('COUNT(DISTINCT sender_id)',query);self.assertIn('group_thanks',query)
        self.assertEqual(key,KEY);self.assertEqual(result['pending'],2)

    async def test_public_query_never_selects_author_fields_or_writes(self):
        conn=Conn(); conn.fetch=AsyncMock(side_effect=[[dict(id=1,display_name='Получатель',team='x',public_text='Спасибо',message_text='PRIVATE')],[dict(id=2,target_name='Группа',public_text='Текст')]])
        ns=ops_load('build_public_digest_v2','render_public_digest','clean_name',pool=FakePool(conn),team_label=lambda t:'Коммерция',truncate_public_thanks=lambda x:x)
        text=await ns['build_public_digest_v2'](KEY)
        self.assertIn('Получатель',text);self.assertIn('Группа',text);self.assertNotIn('PRIVATE',text)
        for call in conn.fetch.await_args_list:
            select=call.args[0].split('FROM',1)[0].lower()
            self.assertNotIn('sender',select);self.assertNotIn('author',select)
        conn.execute.assert_not_awaited()

    async def test_future_approval_denied_before_any_db_call(self):
        reconcile=AsyncMock();ns=ops_load('approve_digest',now=moment(),is_admin=lambda x:True,is_owner=lambda x:x==1,reconcile_pending_thanks=reconcile)
        self.assertFalse((await ns['approve_digest'](KEY,1))[0]);reconcile.assert_not_awaited()
        self.assertFalse((await ns['approve_digest'](KEY,2,allow_early=True))[0]);reconcile.assert_not_awaited()

    async def test_approval_counts_group_pending_inside_lock(self):
        conn=Conn(vals=['draft',2]); ns=ops_load('approve_digest','lock_digest_row',now=moment(4,15,12),is_admin=lambda x:True,is_owner=lambda x:True,reconcile_pending_thanks=AsyncMock(),pool=FakePool(conn))
        ok,msg=await ns['approve_digest'](KEY,1)
        self.assertFalse(ok);self.assertIn('2',msg)
        self.assertIn('FOR UPDATE',conn.fetchval.await_args_list[0].args[0]);self.assertIn('group_thanks',conn.fetchval.await_args_list[1].args[0])
        self.assertFalse(any('UPDATE digest_runs SET status' in x.args[0] for x in conn.execute.await_args_list))

    async def test_approval_when_moderated(self):
        conn=Conn(vals=['draft',0,2]); ns=ops_load('approve_digest','lock_digest_row',now=moment(4,15,12),is_admin=lambda x:True,is_owner=lambda x:True,reconcile_pending_thanks=AsyncMock(),pool=FakePool(conn))
        self.assertTrue((await ns['approve_digest'](KEY,1))[0])
        self.assertTrue(any("SET status='approved'" in x.args[0] for x in conn.execute.await_args_list))

    async def test_empty_approval_refused(self):
        conn=Conn(vals=['draft',0,0]);ns=ops_load('approve_digest','lock_digest_row',now=moment(4,15,12),is_admin=lambda x:True,is_owner=lambda x:True,reconcile_pending_thanks=AsyncMock(),pool=FakePool(conn))
        self.assertFalse((await ns['approve_digest'](KEY,1))[0])

    async def test_collection_week_friday_and_closed_cycle(self):
        conn=Conn(vals=['published',None]);ns=ops_load('get_open_thanks_cycle','collection_week_by_time','current_cycle',now=moment(),pool=FakePool(conn))
        self.assertEqual(await ns['get_open_thanks_cycle'](),'2026-W50')
        self.assertEqual(ns['collection_week_by_time'](moment(4,15,12)),KEY)
        self.assertEqual(ns['collection_week_by_time'](moment(4,16,12)),'2026-W50')

    async def test_remove_public_keeps_personal_pending(self):
        conn=Conn(rows=[dict(id=5,include_in_digest=1,public_status='approved',sender_id=2,cycle_key=KEY)],vals=['draft'])
        ns=ops_load('moderate_public_thanks','lock_digest_row',pool=FakePool(conn),is_admin=lambda _:True)
        self.assertTrue((await ns['moderate_public_thanks'](5,1,'remove'))[0])
        mutation=next(x.args[0] for x in conn.execute.await_args_list if 'UPDATE thanks' in x.args[0])
        self.assertNotIn('personal_status',mutation)

    async def test_revoke_requires_reason_and_protects_owner(self):
        conn=Conn(rows=[dict(id=5,include_in_digest=1,public_status='approved',sender_id=1,cycle_key=KEY)])
        ns=ops_load('moderate_public_thanks','moderate_group_thanks','lock_digest_row',pool=FakePool(conn),is_admin=lambda _:True)
        for n in ('moderate_public_thanks','moderate_group_thanks'):
            self.assertFalse((await ns[n](5,1,'revoke'))[0])
        conn.fetchrow.assert_not_awaited()
        self.assertFalse((await ns['moderate_public_thanks'](5,1,'revoke','причина'))[0]);conn.execute.assert_not_awaited()

    async def test_public_revoke_records_reason_but_not_in_notification(self):
        conn=Conn(rows=[dict(id=5,include_in_digest=1,public_status='approved',sender_id=2,cycle_key=KEY),dict(status='active',deleted_at=None)],vals=['draft'])
        send=AsyncMock();ns=ops_load('moderate_public_thanks','lock_digest_row',pool=FakePool(conn),is_admin=lambda _:True,
            refresh_admin_cache=AsyncMock(),sync_chat_commands=AsyncMock(),safe_send_message=send,access_denied_message=lambda:'Доступ закрыт')
        self.assertTrue((await ns['moderate_public_thanks'](5,1,'revoke','Внутренняя причина'))[0])
        audit=next(x.args for x in conn.execute.await_args_list if 'INSERT INTO admin_audit_log' in x.args[0]);self.assertIn('Внутренняя причина',audit[-1])
        send.assert_awaited_once_with(2,'Доступ закрыт')

    async def test_personal_delivery_even_if_removed_from_digest(self):
        conn=Conn(fetched=[dict(id=5,recipient_id=3,sender_id=2,sender_name='Автор',message_text='Личный текст',public_status='removed')]); send=AsyncMock()
        class Forbidden(Exception):pass
        ns=ops_load('send_personal_thanks','clean_name',pool=FakePool(conn),safe_send_message=send,thanks_block_keyboard=lambda x:x,
            reconcile_pending_thanks=AsyncMock(),is_thanks_blocked=AsyncMock(return_value=False),TelegramForbiddenError=Forbidden,log_delivery_failure=AsyncMock())
        await ns['send_personal_thanks'](KEY)
        self.assertIn('Автор',send.await_args.args[1]);self.assertIn('Личный текст',send.await_args.args[1]);self.assertEqual(send.await_args.kwargs['reply_markup'],5)
        self.assertIn("personal_status='pending'",conn.fetch.await_args.args[0]);self.assertNotIn('public_status',conn.fetch.await_args.args[0])
        self.assertIn("personal_status='delivered'",conn.execute.await_args.args[0])

    async def test_publication_actual_function_uses_same_anonymous_renderer(self):
        conn=Conn(vals=[None]);send=AsyncMock()
        class Forbidden(Exception):pass
        ns=ops_load('_publish_approved_digest_locked',pool=FakePool(conn),get_digest_status=AsyncMock(return_value='approved'),
            reconcile_pending_thanks=AsyncMock(),build_public_digest_v2=AsyncMock(return_value='Говорим спасибо: Получатель'),
            get_digest_recipients=AsyncMock(return_value=[dict(user_id=3)]),split_long_text=telegram_chunks,safe_send_message=send,
            TelegramForbiddenError=Forbidden,log_delivery_failure=AsyncMock())
        self.assertTrue(await ns['_publish_approved_digest_locked'](KEY));send.assert_awaited_once_with(3,'Говорим спасибо: Получатель')
        ns['build_public_digest_v2'].assert_awaited_once_with(KEY)
        self.assertTrue(any('INSERT INTO digest_deliveries' in x.args[0] for x in conn.execute.await_args_list))

    async def test_published_digest_does_not_send_twice(self):
        ns=ops_load('_publish_approved_digest_locked',get_digest_status=AsyncMock(return_value='published'),safe_send_message=AsyncMock())
        self.assertFalse(await ns['_publish_approved_digest_locked'](KEY));ns['safe_send_message'].assert_not_awaited()

    async def test_block_button_only_for_actual_recipient_delivered(self):
        conn=Conn(rows=[dict(recipient_id=3,sender_id=2,sender_name='Автор',personal_status='pending'),dict(recipient_id=3,sender_id=2,sender_name='Автор',personal_status='delivered'),dict(recipient_id=3,sender_id=2,sender_name='Автор',personal_status='delivered')])
        create=AsyncMock();ns=ops_load('thanks_block_callback','clean_name',pool=FakePool(conn),create_thanks_block=create)
        await ns['thanks_block_callback'](cb('thanks_block:5',3));await ns['thanks_block_callback'](cb('thanks_block:5',4));create.assert_not_awaited()
        await ns['thanks_block_callback'](cb('thanks_block:5',3));create.assert_awaited_once_with(3,2)

    async def test_block_cancels_pending_and_unblock_scope(self):
        conn=Conn(vals=[1]);ns=ops_load('create_thanks_block','thanks_unblock_callback',pool=FakePool(conn))
        await ns['create_thanks_block'](3,2)
        self.assertTrue(any("personal_status='cancelled'" in x.args[0] for x in conn.execute.await_args_list))
        await ns['thanks_unblock_callback'](cb('thanks_unblock:2',3))
        self.assertEqual(conn.fetchval.await_args.args[1:],(3,2));self.assertIn('unblocked_at=NOW()',conn.fetchval.await_args.args[0])

    async def test_audit_and_diagnostics_callbacks_reject_nonowner(self):
        for name,data in [('audit_navigation_callback','audit_csv:all:0:0'),('admin_audit_menu_callback','admin_audit_menu'),('admin_bot_state_callback','admin_bot_state'),('bot_diagnostics_callback','bot_diag:errors:0')]:
            ns=ops_load(name,is_owner=lambda _:False,pool=None)
            c=cb(data,2);await ns[name](c);c.answer.assert_awaited_once_with('Только для владельца.',show_alert=True)

    async def test_stage_guard_denies_wrong_env_and_large_db(self):
        bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username='random_ristretto_stage_bot')))
        m=SimpleNamespace(from_user=SimpleNamespace(id=1),answer=AsyncMock())
        ns=ops_load('require_stage_test',is_owner=lambda _:True,os=SimpleNamespace(getenv=lambda key:{'RAILWAY_ENVIRONMENT_NAME':'production','RISTRETTO_STAGING_TESTS':'1'}.get(key)),bot=bot,pool=None)
        self.assertFalse(await ns['require_stage_test'](m));bot.get_me.assert_not_awaited()
        ns['os']=SimpleNamespace(getenv=lambda key:{'RAILWAY_ENVIRONMENT_NAME':'staging','RISTRETTO_STAGING_TESTS':'1'}.get(key));ns['pool']=FakePool(Conn(vals=[400]))
        self.assertFalse(await ns['require_stage_test'](m));bot.get_me.assert_awaited_once()
        ns['pool']=FakePool(Conn(vals=[2]));self.assertTrue(await ns['require_stage_test'](m))

    async def test_stage_command_does_not_approve_if_guard_failed(self):
        ns=ops_load('stage_test_delivery_command',require_stage_test=AsyncMock(return_value=False),approve_digest=AsyncMock())
        m=SimpleNamespace(from_user=SimpleNamespace(id=1),text='/stage_test_delivery 2026-W49 CONFIRM',answer=AsyncMock())
        await ns['stage_test_delivery_command'](m);ns['approve_digest'].assert_not_awaited()

    async def test_pagination_with_400_synthetic_profiles(self):
        # Fixture is kept only in memory. Actual UI function executes; SQL is a contract mock, not a live PostgreSQL test.
        rows=[dict(user_id=i,display_name=f'Тестовый Сотрудник {i:03d}',username=f'test{i}',first_name='Тест',status='active') for i in range(1,401)]
        conn=Conn();conn.fetchval=AsyncMock(return_value=len(rows))
        async def fetch(query,term,limit,offset):
            self.assertIn('LIMIT $2 OFFSET $3',query);self.assertEqual(term,'тест');return rows[offset:offset+limit]
        conn.fetch=AsyncMock(side_effect=fetch)
        ns=ops_load('send_admin_user_search_results','clean_name',pool=FakePool(conn),get_flow=AsyncMock(return_value=dict(flow_type='admin_user_search',step='results',draft_text='тест')),
            set_flow=AsyncMock(),admin_status_label=lambda _: 'активен')
        seen=[]
        for page in range(27):
            m=SimpleNamespace(answer=AsyncMock());await ns['send_admin_user_search_results'](m,1,page)
            kb=m.answer.await_args.kwargs['reply_markup'];seen.extend(int(b.callback_data.split(':')[1]) for row in kb.inline_keyboard for b in row if b.callback_data.startswith('admin_user:'))
            self.assertEqual(ns['set_flow'].await_args.kwargs['cycle_key'],str(page))
        self.assertEqual(seen,list(range(1,401)))

    async def test_scheduler_failure_does_not_skip_other_due_jobs(self):
        runner=AsyncMock(side_effect=[RuntimeError('test'),True,True,True,True])
        ns=ops_load('run_due_scheduler_jobs','current_cycle',now=moment(),run_due_suggestion_summary=AsyncMock(),scheduler_should_attempt=AsyncMock(return_value=True),run_job_once=runner,
            send_weekly_checkin=AsyncMock(),run_matching=AsyncMock(),send_thanks_reminder=AsyncMock(),prepare_friday_highlights=AsyncMock(),friday_delivery=AsyncMock())
        await ns['run_due_scheduler_jobs'](moment());self.assertEqual(runner.await_count,5)


    async def test_owner_audit_csv_uses_filter_and_document(self):
        row=dict(id=1,created_at=moment(),actor_name='Владелец',admin_user_id=1,action='admin_edit_name',target_name='Сотрудник',target_user_id=2,object_type='user',object_id=2,metadata={'old':'Старое','new':'Новое'})
        conn=Conn(fetched=[row]); c=cb('audit_csv:profile:1:0',1);c.message.answer_document=AsyncMock()
        ns=ops_load('audit_navigation_callback','parse_audit_key','audit_key',is_owner=lambda _:True,pool=FakePool(conn),AUDIT_SELECT='SELECT a.id FROM admin_audit_log a WHERE ',BufferedInputFile=lambda data,filename:SimpleNamespace(data=data,filename=filename))
        await ns['audit_navigation_callback'](c)
        self.assertEqual(conn.fetch.await_args.args[1],1)
        self.assertIn('admin_edit_name',conn.fetch.await_args.args[2])
        data=c.message.answer_document.await_args.args[0]
        self.assertIn('Новое',data.data.decode('utf-8-sig'));self.assertTrue(data.filename.endswith('.csv'))

    async def test_bot_state_with_and_without_previous_job(self):
        job=dict(job_name='random_checkin',cycle_key='2026-W48',status='completed',started_at=moment(23,10),completed_at=moment(23,10),error_text=None)
        conn=Conn(fetched=[job],vals=[0,2,0]);m=SimpleNamespace(answer=AsyncMock())
        ns=ops_load('send_bot_state','job_name_label','local_stamp','delivery_metrics','org_keyboard',now=moment(),pool=FakePool(conn),split_long_text=telegram_chunks)
        await ns['send_bot_state'](m)
        text=''.join(call.args[0] for call in m.answer.await_args_list)
        self.assertIn('Выполнено',text);self.assertIn('Доставлено сообщений: 2',text);self.assertIn('Ещё не запускалась',text);self.assertIn('30.11.2026 10:00',text)

    async def test_unavailable_list_owner_only_and_record_rendered(self):
        conn=Conn(fetched=[dict(user_id=2,display_name='Тестовый сотрудник',username='test',last_delivery_error_at=moment(),status='active')]);c=cb('bot_diag:unavailable:0',1)
        ns=ops_load('bot_diagnostics_callback','org_keyboard','local_stamp','clean_name',is_owner=lambda _:True,pool=FakePool(conn),split_long_text=telegram_chunks)
        await ns['bot_diagnostics_callback'](c)
        self.assertIn('Тестовый сотрудник',c.message.answer.await_args_list[0].args[0]);self.assertIn('@test',c.message.answer.await_args_list[0].args[0])

    async def test_stage_delivery_explicit_confirmation(self):
        m=SimpleNamespace(from_user=SimpleNamespace(id=1),text='/stage_test_delivery 2026-W49 CONFIRM',answer=AsyncMock())
        ns=ops_load('stage_test_delivery_command','current_cycle','next_cycle',now=moment(),require_stage_test=AsyncMock(return_value=True),get_digest_status=AsyncMock(return_value='draft'),approve_digest=AsyncMock(return_value=(True,'OK')),friday_delivery=AsyncMock(),delivery_metrics=AsyncMock(return_value='Тестовые показатели'),pool=FakePool(Conn()))
        await ns['stage_test_delivery_command'](m)
        ns['approve_digest'].assert_awaited_once_with(KEY,1,allow_early=True);ns['friday_delivery'].assert_awaited_once_with(KEY)
        m.text='/stage_test_delivery 2026-W49';await ns['stage_test_delivery_command'](m);self.assertEqual(ns['friday_delivery'].await_count,1)


if __name__=='__main__':
    unittest.main(verbosity=2)
