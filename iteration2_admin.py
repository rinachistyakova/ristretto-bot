"""Iteration 2 administrative changes; database-only helpers, no bot/network imports."""
from __future__ import annotations

import json
from uuid import uuid4

ORG_LOCK = 87312642


def role_label(role):
    return {'owner': 'Владелец', 'admin': 'Администратор', 'user': 'Сотрудник'}.get(role, 'Неизвестная роль')


def normalized_label(value):
    if '\n' in value or '\r' in value:
        return None
    value = ' '.join(value.split())
    return value if 2 <= len(value) <= 100 else None


async def lock_org(conn):
    await conn.execute('SELECT pg_advisory_xact_lock($1::bigint)', ORG_LOCK)


async def ensure_admin_schema(conn, seeds):
    async with conn.transaction():
        await lock_org(conn)
        await conn.execute('''CREATE TABLE IF NOT EXISTS org_departments (
            department_key TEXT PRIMARY KEY,
            name TEXT NOT NULL CHECK (char_length(trim(name)) BETWEEN 2 AND 100),
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            sort_order INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )''')
        await conn.executemany('''INSERT INTO org_departments (department_key,name,sort_order)
            VALUES ($1,$2,$3) ON CONFLICT (department_key) DO NOTHING''',
            [(k, v, i) for i, (k, v) in enumerate(seeds.items()) if k != 'external'])
        await conn.execute('ALTER TABLE users ADD COLUMN IF NOT EXISTS access_denied_by BIGINT')
        await conn.execute('ALTER TABLE users ADD COLUMN IF NOT EXISTS access_denied_reason_text TEXT')
        await conn.execute('ALTER TABLE users ADD COLUMN IF NOT EXISTS access_denied_previous_status TEXT')
        await conn.execute('''CREATE TABLE IF NOT EXISTS admin_broadcast_states (
            cycle_key TEXT PRIMARY KEY,
            status TEXT NOT NULL CHECK (status IN ('sending','retry','completed','cancelled')),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )''')


async def org_audit(conn, actor, action, kind, object_id=None, **metadata):
    await conn.execute('''INSERT INTO admin_audit_log
        (admin_user_id,action,object_type,object_id,metadata,created_at)
        VALUES ($1,$2,$3,$4,$5::jsonb,NOW())''',
        actor, action, kind, object_id, json.dumps(metadata, ensure_ascii=False))


async def change_department(conn, actor, action, key=None, name=None):
    """All mutation checks and audit run under the same advisory transaction lock."""
    async with conn.transaction():
        await lock_org(conn)
        if key == 'external':
            return False, 'Системный вариант «Другая вертикаль» нельзя изменить.'
        if action in ('add', 'rename'):
            name = normalized_label(name or '')
            if not name or name.casefold() == 'другая вертикаль':
                return False, 'Введи другое название (2–100 символов).'
            duplicate = await conn.fetchval('''SELECT EXISTS(SELECT 1 FROM org_departments
                WHERE lower(name)=lower($1) AND department_key IS DISTINCT FROM $2)''', name, key)
            if duplicate:
                return False, 'Департамент с таким названием уже существует, возможно в архиве.'
        if action == 'add':
            key = 'd_' + uuid4().hex[:16]
            await conn.execute('''INSERT INTO org_departments(department_key,name,sort_order)
                VALUES($1,$2,(SELECT COALESCE(MAX(sort_order),0)+1 FROM org_departments))''', key, name)
            await org_audit(conn,actor,'admin_org_department_created','org_department', key=key,new=name)
            return True, f'Департамент «{name}» создан.'
        row = await conn.fetchrow('SELECT * FROM org_departments WHERE department_key=$1 FOR UPDATE', key)
        if not row:
            return False, 'Департамент не найден.'
        if action == 'rename' and row['is_active']:
            await conn.execute('UPDATE org_departments SET name=$2,updated_at=NOW() WHERE department_key=$1', key, name)
            await org_audit(conn,actor,'admin_org_department_renamed','org_department', key=key,old=row['name'],new=name)
            return True, f'Департамент переименован: «{name}». Сотрудники и команды сохранены.'
        if action == 'archive' and row['is_active']:
            users = await conn.fetchval('SELECT COUNT(*) FROM users WHERE team=$1 AND deleted_at IS NULL', key)
            teams = await conn.fetchval('SELECT COUNT(*) FROM org_teams WHERE department_key=$1 AND is_active=TRUE', key)
            if users or teams:
                return False, f'Нельзя архивировать: сотрудников — {users}, действующих команд — {teams}. Сначала перенеси сотрудников и команды или архивируй пустые команды.'
            await conn.execute('UPDATE org_departments SET is_active=FALSE,updated_at=NOW() WHERE department_key=$1', key)
            await org_audit(conn,actor,'admin_org_department_archived','org_department',key=key,name=row['name'])
            return True, f'Департамент «{row["name"]}» перенесён в архив.'
        if action == 'restore' and not row['is_active']:
            await conn.execute('UPDATE org_departments SET is_active=TRUE,updated_at=NOW() WHERE department_key=$1', key)
            await org_audit(conn,actor,'admin_org_department_restored','org_department',key=key,name=row['name'])
            return True, f'Департамент «{row["name"]}» восстановлен.'
        return False, 'Действие больше неактуально.'


async def change_org_team(conn, actor, action, dept, team_id=None, name=None, destination=None):
    async with conn.transaction():
        await lock_org(conn)
        if not await conn.fetchval('SELECT is_active FROM org_departments WHERE department_key=$1', dept):
            return False, 'Департамент недоступен. Сначала восстанови его.'
        if action in ('add','rename'):
            name = normalized_label(name or '')
            if not name:
                return False, 'Название — одна строка от 2 до 100 символов.'
            if await conn.fetchval('''SELECT EXISTS(SELECT 1 FROM org_teams WHERE department_key=$1
                AND lower(name)=lower($2) AND id IS DISTINCT FROM $3)''', dept, name, team_id):
                return False, 'Команда с таким названием уже существует, возможно в архиве.'
        if action == 'add':
            team_id = await conn.fetchval('INSERT INTO org_teams(department_key,name) VALUES($1,$2) RETURNING id',dept,name)
            await org_audit(conn,actor,'admin_org_team_created','org_team',team_id,department=dept,new=name)
            return True, f'Команда «{name}» создана.'
        row = await conn.fetchrow('SELECT * FROM org_teams WHERE id=$1 AND department_key=$2 FOR UPDATE',team_id,dept)
        if not row:
            return False, 'Команда больше не находится в этом департаменте.'
        if action == 'rename' and row['is_active']:
            await conn.execute('UPDATE org_teams SET name=$2,updated_at=NOW() WHERE id=$1',team_id,name)
            await org_audit(conn,actor,'admin_org_team_renamed','org_team',team_id,old=row['name'],new=name)
            return True, f'Команда переименована: «{name}». Участники сохранены.'
        if action == 'archive' and row['is_active']:
            members = await conn.fetchval('SELECT COUNT(*) FROM users WHERE org_team_id=$1 AND deleted_at IS NULL',team_id)
            if members:
                return False, f'Нельзя архивировать команду: в ней {members} сотрудников. Сначала перенеси их или сними назначение.'
            await conn.execute('UPDATE org_teams SET is_active=FALSE,updated_at=NOW() WHERE id=$1',team_id)
            await org_audit(conn,actor,'admin_org_team_archived','org_team',team_id,department=dept,name=row['name'])
            return True, f'Команда «{row["name"]}» перенесена в архив.'
        if action == 'restore' and not row['is_active']:
            await conn.execute('UPDATE org_teams SET is_active=TRUE,updated_at=NOW() WHERE id=$1',team_id)
            await org_audit(conn,actor,'admin_org_team_restored','org_team',team_id,department=dept,name=row['name'])
            return True, f'Команда «{row["name"]}» восстановлена.'
        if action == 'move' and row['is_active']:
            if destination == dept or not await conn.fetchval('SELECT is_active FROM org_departments WHERE department_key=$1',destination):
                return False, 'Выбери другой действующий департамент.'
            if await conn.fetchval('SELECT EXISTS(SELECT 1 FROM org_teams WHERE department_key=$1 AND lower(name)=lower($2))',destination,row['name']):
                return False, 'В выбранном департаменте уже есть команда с таким названием (в том числе в архиве).'
            await conn.execute('UPDATE org_teams SET department_key=$2,department_leader=NULL,updated_at=NOW() WHERE id=$1',team_id,destination)
            await conn.execute('UPDATE users SET team=$2,updated_at=NOW() WHERE org_team_id=$1 AND deleted_at IS NULL',team_id,destination)
            await org_audit(conn,actor,'admin_org_team_moved','org_team',team_id,old=dept,new=destination)
            return True, f'Команда «{row["name"]}» перенесена вместе с сотрудниками.'
        return False, 'Действие больше неактуально.'


def restored_status(row):
    """Do not turn an application that never passed moderation into an active account."""
    if row.get('access_denied_previous_status') == 'pending_activation':
        return 'pending_activation'
    if row.get('access_denied_previous_status') in ('active','paused'):
        return 'active'
    if row.get('access_denied_reason') == 'activation_rejected':
        return 'pending_activation'
    if row.get('activated_at') is not None:
        return 'active'
    if row.get('onboarding_step') == 'completed' and row.get('team') and row.get('responsibility_text'):
        return 'active'
    return 'pending_activation'


def broadcast_status_message(status):
    return {
        'sending':'Рассылка уже выполняется.',
        'completed':'Рассылка уже завершена.',
        'cancelled':'Рассылка отменена.',
        'retry':'Рассылка завершилась с ошибками. Открой раздел рассылок, чтобы продолжить.',
    }.get(status,'Эта рассылка больше неактуальна. Открой раздел рассылок.')
