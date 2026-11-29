"""Pure operational helpers for iteration 2 patch 3; no Telegram or DB I/O."""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime, timedelta

MONTHS = ('', 'января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')
DIGEST_STATUS = {'draft': 'Черновик', 'approved': 'Утверждён', 'published': 'Опубликован'}
JOB_STATUS = {'running': 'Выполняется', 'completed': 'Выполнено', 'failed': 'Ошибка'}
JOB_SPECS = {
    'random_checkin': ('Приглашение к Ristretto', 0, 10),
    'random_match': ('Формирование пар и троек', 1, 11),
    'thanks_reminder': ('Напоминание о благодарностях', 2, 11),
    'thanks_digest_prepare': ('Подготовка дайджеста', 4, 15),
    'thanks_friday_delivery': ('Доставка благодарностей', 4, 16),
    'improvement_suggestions_summary': ('Сводка предложений по улучшению', None, 10),
}
AUDIT_ACTIONS = {
    'activate_user': 'Активация профиля', 'deny_activation': 'Отказ в активации',
    'profile_returned_for_revision': 'Возврат профиля на доработку',
    'profile_reminders_sent': 'Напоминания об обновлении профиля',
    'admin_edit_name': 'Изменение имени', 'admin_edit_team': 'Изменение департамента сотрудника',
    'admin_edit_responsibility': 'Изменение описания обязанностей',
    'admin_org_team_assigned': 'Назначение команды', 'admin_org_team_unassigned': 'Снятие назначения команды',
    'revoke_access': 'Закрытие доступа', 'restore_access': 'Восстановление доступа',
    'add_admin': 'Назначение администратора', 'remove_admin': 'Снятие роли администратора',
    'keep_digest_item': 'Одобрение благодарности', 'remove_digest_item': 'Исключение благодарности',
    'remove_digest_item_and_revoke': 'Исключение благодарности и закрытие доступа',
    'group_thanks_keep': 'Одобрение групповой благодарности', 'group_thanks_remove': 'Исключение групповой благодарности',
    'group_thanks_revoke': 'Исключение групповой благодарности и закрытие доступа',
    'approve_digest': 'Утверждение выпуска', 'return_digest_to_moderation': 'Возврат выпуска в модерацию',
    'custom_broadcast_sent': 'Административная рассылка',
}
for kind, label in [('department', 'департамента'), ('team', 'команды')]:
    for action, verb in [('created', 'Создание'), ('renamed', 'Переименование'), ('archived', 'Архивация'), ('restored', 'Восстановление'), ('moved', 'Перенос')]:
        AUDIT_ACTIONS['admin_org_' + kind + '_' + action] = verb + ' ' + label
AUDIT_CATEGORIES = {'all': 'Все действия', 'profile': 'Профили', 'org': 'Оргструктура', 'access': 'Доступ и роли', 'thanks': 'Благодарности и дайджест', 'broadcast': 'Рассылки', 'other': 'Другие действия'}


def week_start(key):
    if not isinstance(key, str) or not re.fullmatch(r'[0-9]{4}-W[0-9]{2}', key):
        raise ValueError('Некорректная неделя')
    return date.fromisocalendar(int(key[:4]), int(key[-2:]), 1)


def week_key(value):
    iso = value.isocalendar()
    return f'{iso.year:04d}-W{iso.week:02d}'


def shift_week(key, count):
    return week_key(week_start(key) + timedelta(weeks=count))


def valid_view_week(key, now):
    try:
        start = week_start(key)
        current = week_start(week_key(now))
        return current - timedelta(weeks=260) <= start <= current + timedelta(weeks=1)
    except (ValueError, OverflowError, TypeError):
        return False


def date_label(d):
    return f'{d.day} {MONTHS[d.month]} {d.year}'


def week_label(key):
    start = week_start(key)
    return f'{date_label(start)} — {date_label(start + timedelta(days=6))}'


def scheduled_friday(key, tz, hour=16):
    return datetime.combine(week_start(key) + timedelta(days=4), datetime.min.time(), tzinfo=tz).replace(hour=hour)


def can_approve_week(key, now, review_hour=15):
    return valid_view_week(key, now) and now >= scheduled_friday(key, now.tzinfo, review_hour)


def next_job_time(job, now):
    _, day, hour = JOB_SPECS[job]
    if day is None:
        first = now.replace(day=1, hour=hour, minute=0, second=0, microsecond=0)
        for candidate in (first, first.replace(day=15), (first.replace(day=28)+timedelta(days=4)).replace(day=1)):
            if candidate > now:
                return candidate
    else:
        candidate = (now - timedelta(days=now.weekday())).replace(hour=hour, minute=0, second=0, microsecond=0) + timedelta(days=day)
        return candidate if candidate > now else candidate + timedelta(weeks=1)
    raise ValueError('Unknown schedule')


def audit_label(action):
    return AUDIT_ACTIONS.get(action, f'Другое действие ({action})')


def audit_category(action):
    if action.startswith('admin_org_') and action not in ('admin_org_team_assigned', 'admin_org_team_unassigned'):
        return 'org'
    if action in ('revoke_access','restore_access','activate_user','deny_activation','add_admin','remove_admin'):
        return 'access'
    if action.startswith(('admin_edit_', 'profile_')) or action in ('admin_org_team_assigned','admin_org_team_unassigned'):
        return 'profile'
    if 'digest' in action or action.startswith('group_thanks_'):
        return 'thanks'
    if 'broadcast' in action:
        return 'broadcast'
    return 'other'


def audit_where(category, actor):
    if category not in AUDIT_CATEGORIES:
        raise ValueError('Unknown filter')
    # Known action labels are grouped consistently; unknown actions belong to Other.
    known = list(AUDIT_ACTIONS)
    if category == 'all':
        return '($1::bigint IS NULL OR a.admin_user_id=$1)', [actor]
    names = [name for name in known if audit_category(name) == category]
    if category == 'other':
        return '($1::bigint IS NULL OR a.admin_user_id=$1) AND NOT (a.action=ANY($2::text[]))', [actor, [a for a in known if audit_category(a) != 'other']]
    return '($1::bigint IS NULL OR a.admin_user_id=$1) AND a.action=ANY($2::text[])', [actor, names]


def audit_details(metadata):
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (ValueError, TypeError):
            metadata = {}
    if not isinstance(metadata, dict):
        return []
    labels = {'old':'Было','new':'Стало','reason':'Причина','previous_reason':'Прежняя причина','key':'Ключ департамента','department':'Департамент','name':'Название','cycle_key':'Неделя','restored_status':'Восстановленный статус'}
    return [(label, str(metadata[key]) if metadata[key] is not None else 'Не указано') for key,label in labels.items() if key in metadata]


def csv_safe(value):
    text = '' if value is None else str(value)
    # Stop spreadsheet formula execution even with leading whitespace/control chars.
    if text.lstrip().startswith(('=', '+', '-', '@')) or text.startswith(('\t','\r','\n')):
        return "'" + text
    return text


def audit_csv(rows, tz):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, delimiter=';')
    writer.writerow(['ID','Дата и время (МСК)','Администратор','ID администратора','Действие','Код действия','Сотрудник','ID сотрудника','Тип объекта','ID объекта','Подробности'])
    for row in rows:
        details = ' | '.join(f'{k}: {v}' for k,v in audit_details(row['metadata']))
        writer.writerow([csv_safe(v) for v in (row['id'], row['created_at'].astimezone(tz).strftime('%d.%m.%Y %H:%M:%S'), row['actor_name'],row['admin_user_id'],audit_label(row['action']),row['action'],row['target_name'],row['target_user_id'],row['object_type'],row['object_id'],details)])
    return stream.getvalue().encode('utf-8-sig')


def safe_error(value):
    # Avoid exposing tokens/connection URLs in admin UI.
    text = str(value or '')
    text = re.sub(r'\b\d{5,}:[A-Za-z0-9_-]{20,}\b', '[токен скрыт]', text)
    text = re.sub(r'(?i)\b(?:postgres(?:ql)?|https?)://[^\s]+', '[URL скрыт]', text)
    return text[:500]


def stage_test_allowed(environment, enabled, username):
    return environment == 'staging' and enabled == '1' and (username or '').lower() == 'random_ristretto_stage_bot'


def telegram_chunks(text, limit=3500):
    """Preserve every character; cap UTF-16 units, split on lines when possible."""
    if not 2 <= limit <= 4096:
        raise ValueError('Unsafe Telegram chunk size')
    if not text:
        return ['']
    chunks, current, size = [], [], 0
    for line in text.splitlines(keepends=True):
        units = len(line.encode('utf-16-le'))//2
        if current and size + units > limit:
            chunks.append(''.join(current)); current=[]; size=0
        if units <= limit:
            current.append(line); size += units
            continue
        for char in line:
            n = 2 if ord(char)>0xffff else 1
            if size+n>limit:
                chunks.append(''.join(current)); current=[]; size=0
            current.append(char); size+=n
    if current:
        chunks.append(''.join(current))
    return chunks
