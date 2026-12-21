"""固定通道日报及个人专报；正文、接收者、发件箱与凭据只保存在本机。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, time
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import urllib.error
import urllib.request

from app.store import Store, TZ, now
from app.report_presentation import display_text, first_sentences, markdown_text


class Rejected(ValueError):
    """平台明确拒绝，允许维护人员重试；不得包含平台原始响应。"""


def compact(value, limit=90):
    value = re.sub(r'https?://\S+', '（链接见看板）', display_text(value))
    value = re.sub(r'[\r\n\t]+', ' ', value)
    return re.sub(r'\s+', ' ', value).strip()[:limit]


def day_of(value):
    try:
        return datetime.fromisoformat(value).astimezone(TZ).date().isoformat()
    except (TypeError, ValueError):
        return None


def record_leader_route(store, corp_id, subject, user_id):
    """本人端内身份与既有绑定一致时，只保存曾悦的消息路由，不改变登录权限。"""
    from app.store import digest
    path = store.private / 'dingtalk/notifications.json'
    if not path.is_file():
        return
    config = json.loads(path.read_text('utf-8-sig'))
    capture = ['zengyue'] if config.get('capture_leader_route') is True and config.get('leader', {}).get('username') == 'zengyue' else []
    if config.get('capture_operator_route') is True:
        capture.append('liruiqi')
    if not capture:
        return
    if not isinstance(user_id, str) or not re.fullmatch(r'[A-Za-z0-9_+=:/.-]{1,512}', user_id):
        return
    subject_hash = digest(subject)
    with store.connect() as c:
        rows = c.execute('SELECT u.username FROM dingtalk_identities d JOIN users u ON d.username=u.username '
                         'WHERE d.corp_id=? AND d.subject_hash=? AND u.active=1', (corp_id, subject_hash)).fetchall()
    row = next((row for row in rows if row['username'] in capture), None)
    if row is None:
        return
    route = {'username': row['username'], 'corp_id': corp_id, 'subject_hash': subject_hash, 'user_id': user_id,
             'verified_at': now(), 'source': '本人工作台免登身份与原绑定一致'}
    target = path.parent / (row['username'] + '_notification_route.json')
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(route, ensure_ascii=False, indent=2), 'utf-8')
    temporary.replace(target)


def summaries(snapshot, origin, at):
    """只使用已入库状态/摘要，不解析微信原文，不重新推定负责人或完成。"""
    from app.reports import build_report
    from app.workdays import priority
    from app.office import DEFAULT_NAMES
    day = at.date().isoformat()
    report = build_report(snapshot, 'daily', day)
    production = [dict(i, scope='生产') for i in snapshot.get('items', []) if i.get('status') != '已解决']
    cases = snapshot.get('after_sales', {}).get('cases', [])
    after = [dict(i, scope='售后') for i in cases if i.get('include_in_total') is True and i.get('status') not in {'完成验收', '待并案'}]
    production = list({i['id']: i for i in production}.values())
    after = list({i['id']: i for i in after}.values())
    # 每个来源主键只计一次；待并案记录不加入合计。
    pending = list({(i['scope'], i['id']): i for i in production + after}.values())
    names = snapshot.get('office_staff') or DEFAULT_NAMES
    workloads = {name: sum(i.get('owner') == name for i in pending) for name in names}
    unassigned = sum(not i.get('owner') or i['owner'] not in workloads for i in pending)
    leaders = []
    for item in pending:
        reasons = []
        p = priority(item, at=at)
        if p['urgent']:
            reasons.append(str(p['workdays']) + '个工厂工作日未处理')
        deadline = str(item.get('deadline') or '')
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', deadline) and deadline < day:
            reasons.append('期限已过：' + deadline)
        brief = item.get('list_summary') or item.get('next_step') or item.get('next_action') or item.get('summary') or item.get('observed')
        if re.search(r'协调|拍板|需领导|双方.{0,8}未统一', str(item.get('title', '')) + str(brief or '')):
            reasons.append('已登记协调要求')
        if reasons:
            leaders.append((item, reasons, compact(brief)))
    leaders.sort(key=lambda row: (-len(row[1]), row[0].get('first_seen', ''), row[0]['id']))
    scope_note = '仅统计看板已登记事项；阶段推进不等于整单完工。'
    line = ('今日新增生产事项 ' + str(report['counts']['new']) + '，更新 ' + str(report['counts']['updated'])
            + '，确认解决 ' + str(report['counts']['closed']) + '，阶段认可 ' + str(report['counts']['stage_confirmed']) + '。')
    counts = f'待处理共 {len(pending)} 项：生产 {len(production)}、售后 {len(after)}；重点关注 {len(leaders)} 项。'
    cutoff = display_text((snapshot.get('period') or {}).get('cutoff') or snapshot.get('generated_at'))
    timestamp = '统计时间：' + at.strftime('%Y-%m-%d %H:%M')
    if cutoff:
        timestamp += '  \n资料截止：' + cutoff[:19].replace('T', ' ')
    workload_lines = []
    for name, number in workloads.items():
        prod_count = sum(i.get('owner') == name for i in production)
        sales_count = sum(i.get('owner') == name for i in after)
        workload_lines.append(f'{markdown_text(name)} {number} 项（生产 {prod_count}、售后 {sales_count}）')
    workload_lines.append(f'待分派 {unassigned} 项')
    workload = '#### 人员待办\n' + '  \n'.join(workload_lines)
    progress = [dict(i, scope='生产') for i in report['sections']['progress']]
    # 人工分派会更新last_seen；正文优先展示真实来源/处理反馈较新的事项。
    progress.sort(key=lambda i: (max(i.get('source_last_seen') or i.get('last_seen') or '',
                                      i.get('progress_at') or ''), i['id']), reverse=True)

    def point(item, reasons=None):
        title = item.get('title') or item.get('product') or item.get('observed') or '待核事项'
        heading = item.get('scope', '生产')
        if item.get('company'):
            heading += ' · ' + item['company']
        heading += '｜' + first_sentences(title, 70)
        owner = display_text(item.get('owner')) or '待分派'
        fact = first_sentences(item.get('summary') or item.get('observed') or item.get('list_summary'), 165, '当前进展待补充')
        next_action = display_text(item.get('next_step') or item.get('next_action'))
        # 人名已在独立字段显示，去掉下一步开头重复的同一跟进人。
        for _ in range(2):
            next_action = re.sub(r'^' + re.escape(owner) + r'(?:[：:\s]+|(?=协调|跟进|核对|反馈|补充|确认|联系|回传|取得|复核|安排))', '', next_action)
        next_action = first_sentences(next_action, 120, '待补充明确处理安排')
        fields = ['**' + markdown_text(heading) + '**',
                  '跟进：' + markdown_text(owner) + ' · 状态：' + markdown_text(item.get('status') or '待核')]
        if item.get('period'):
            fields.append('资料月份：' + markdown_text(item['period']) + '（当前结果需核实）')
        fields.extend(['当前：' + markdown_text(fact), '下一步：' + markdown_text(next_action)])
        if reasons:
            fields.append('关注原因：' + markdown_text('；'.join(reasons)))
        return '  \n'.join(fields)

    def message(title, detail_limit, with_reasons=False):
        blocks = [timestamp, line + '  \n' + counts, workload]
        today = progress[:3]
        shown = {('生产', i['id']) for i in today}
        blocks.append('#### 今日登记变化与进展')
        reason_index = {(i['scope'], i['id']): reasons for i, reasons, _ in leaders}
        blocks.extend(point(i, reason_index.get(('生产', i['id'])) if with_reasons else None) for i in today)
        if not today:
            blocks.append('本期没有登记到生产事项变化，历史未结继续跟进。')
        if len(progress) > len(today):
            blocks.append(f'今日另 {len(progress)-len(today)} 项变化，详见详细日报。')
        focus = [(i, reasons) for i, reasons, _ in leaders if (i['scope'], i['id']) not in shown]
        blocks.append('#### 重点待跟进')
        blocks.extend(point(i, reasons if with_reasons else None) for i, reasons in focus[:detail_limit])
        if not focus:
            blocks.append('当前没有其他已登记的优先待办。')
        if len(focus) > detail_limit:
            blocks.append(f'另 {len(focus)-detail_limit} 项重点待办，完整明细见详细日报与看板。')
        blocks.extend([scope_note, '打开看板：' + origin + '/'])
        return title + '\n' + '\n\n'.join(blocks)

    return {'group': message(f'生产与售后日报 · {day}', 4),
            'leader': message(f'曾悦 · 生产管理重点专报 · {day}', 6, True),
            'operator-daily': message(f'李睿琪 · 生产与售后日报 · {day}', 4)}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class RobotClient:
    def __init__(self, credentials, robot_code):
        self.credentials, self.robot_code = credentials, robot_code
        self.token = None

    def _post(self, path, body, *, token=None):
        request = urllib.request.Request('https://api.dingtalk.com' + path,
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={'Content-Type': 'application/json', **({'x-acs-dingtalk-access-token': token} if token else {})})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        try:
            with opener.open(request, timeout=20) as response:
                result = json.loads(response.read(1024 * 1024))
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500:
                raise Rejected('钉钉明确拒绝请求，请核验权限、接收者和限流后重试') from None
            raise OSError('钉钉发送结果待核验') from None
        if not isinstance(result, dict):
            raise OSError('钉钉返回结果待核验')
        return result

    def prepare(self):
        if self.token:
            return
        c = self.credentials
        try:
            response = self._post('/v1.0/oauth2/' + c['corp_id'] + '/token', {
                'client_id': c['client_id'], 'client_secret': c['client_secret'], 'grant_type': 'client_credentials'})
            token = response.get('access_token')
            if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9._~+/=-]{8,4096}', token):
                raise ValueError()
            self.token = token
        except Exception:
            raise Rejected('应用令牌未取得，本次尚未发送消息') from None

    def send(self, channel, target, text):
        body = {'robotCode': self.robot_code, 'msgKey': 'sampleMarkdown',
                'msgParam': json.dumps({'title': text.splitlines()[0], 'text': text}, ensure_ascii=False)}
        if text.startswith('{"notification_card":'):
            card = json.loads(text)['notification_card']
            if card['msgKey'] != 'sampleActionCard2':
                raise Rejected('卡片类型无效')
            body.update(msgKey=card['msgKey'], msgParam=json.dumps(card['msgParam'], ensure_ascii=False))
        if channel == 'group':
            body['openConversationId'] = target
            path = '/v1.0/robot/groupMessages/send'
        else:
            body['userIds'] = [target]
            path = '/v1.0/robot/oToMessages/batchSend'
        response = self._post(path, body, token=self.token)
        if response.get('invalidStaffIdList') or response.get('flowControlledStaffIdList'):
            raise Rejected('收件账号未接受消息，请核对企业身份或发送限制')
        key = response.get('processQueryKey')
        if not isinstance(key, str) or not key:
            raise OSError('消息回执待核验，禁止自动重复发送')
        return key


class Notifications:
    def __init__(self, store, *, client=None):
        self.store, self.client = store, client
        self.folder = store.private / 'notifications'
        self.folder.mkdir(parents=True, exist_ok=True)
        self.database = self.folder / 'outbox.sqlite3'
        with self.connect() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS outbox(
                id TEXT PRIMARY KEY,day TEXT,channel TEXT,target TEXT,body TEXT,job_id TEXT,
                state TEXT,attempts INTEGER DEFAULT 0,updated_at TEXT,receipt TEXT,error TEXT)''')

    @contextmanager
    def connect(self):
        c = sqlite3.connect(self.database, timeout=20)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def config(self):
        path = self.store.private / 'dingtalk/notifications.json'
        if not path.is_file():
            return None
        value = json.loads(path.read_text('utf-8-sig'))
        if value.get('enabled') is not True or value.get('push_paused') is True:
            return None
        from app.notification_transport import independent_config
        from app.remote_access import RemoteGateway
        gateway = RemoteGateway(self.store)
        entry_origin = gateway.notification_origin
        independent = independent_config(self.store, value, entry_origin)
        if independent is not None:
            return independent
        from app.dingtalk_login import DingTalkLogin
        ding = DingTalkLogin(self.store)
        group, leader = value['group'], dict(value['leader'])
        if not leader.get('user_id'):
            route_path = path.parent / 'zengyue_notification_route.json'
            if route_path.is_file():
                route = json.loads(route_path.read_text('utf-8'))
                if route.get('username') == 'zengyue' and route.get('corp_id') == (ding.config or {}).get('corp_id'):
                    leader.update(user_id=route.get('user_id'), subject_hash=route.get('subject_hash'), verified=True)
        value['leader'] = leader
        if (not ding.enabled or not entry_origin or value.get('robot_code') != ding.config['client_id']
                or group.get('name') != '办公群' or group.get('verified') is not True
                or leader.get('username') != 'zengyue' or leader.get('verified') is not True):
            raise ValueError('推送接收范围尚未核验')
        for target in (group.get('open_conversation_id'), leader.get('user_id')):
            if not isinstance(target, str) or not re.fullmatch(r'[A-Za-z0-9_+=:/.-]{1,512}', target):
                raise ValueError('推送接收者标识无效')
        with self.store.connect() as c:
            row = c.execute('SELECT subject_hash FROM dingtalk_identities WHERE corp_id=? AND username=?',
                            (ding.config['corp_id'], 'zengyue')).fetchone()
            user = c.execute('SELECT active FROM users WHERE username=?', ('zengyue',)).fetchone()
        if not row or not user or not user['active'] or row['subject_hash'] != leader.get('subject_hash'):
            raise ValueError('曾悦现有绑定或账号状态已改变，需重新核验收件人')
        return value, ding.config, entry_origin

    def status(self, day=None):
        with self.connect() as c:
            rows = c.execute('SELECT day,channel,state,attempts,updated_at,error FROM outbox ' +
                             ('WHERE day=? ' if day else '') + 'ORDER BY updated_at DESC LIMIT 30', (day,) if day else ()).fetchall()
        return [dict(r) for r in rows]

    def deliver(self, snapshot, job_id, *, at=None, retry_failed=False, test=False, revision=None):
        at = at or datetime.now(TZ)
        cfg = self.config()
        if cfg is None:
            return {'state': 'disabled', 'message': '日报推送未启用'}
        value, credentials, origin = cfg
        day = at.date().isoformat()
        if not test:
            if day_of(snapshot.get('imported_at')) != day:
                raise ValueError('只允许发送今天成功导入后的日报，旧数据不能群发')
            if at.timetz().replace(tzinfo=None) < time(15, 30):
                return {'state': 'deferred', 'message': '15:30前的手动整理不自动群发'}
            messages = summaries(snapshot, origin, at)
            if at.timetz().replace(tzinfo=None) > time(16, 30):
                messages = {k: '【延迟更新】\n' + v for k, v in messages.items()}
        else:
            messages = {k: '【推送连通测试】生产管理看板\n此消息仅验证固定接收通道，不是今日生产日报。\n打开看板：' + origin + '/' for k in ('group', 'leader', 'operator-daily')}
        rev = None
        if revision is not None:
            if test or retry_failed:
                raise ValueError('revision 不能与 test 或 retry_failed 同时使用')
            rev = str(revision).strip()
            allowed_rev = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-')
            if not rev or len(rev) > 40 or any(ch not in allowed_rev for ch in rev):
                raise ValueError('revision 只允许 1-40 位字母、数字、点、下划线或连字符')
        scope = 'test' if test else (f'daily:{rev}' if rev is not None else 'daily')
        messages = {key: text for key, text in messages.items() if key in value.get('channels', ['group', 'leader'])}
        card_texts = dict(messages)
        if not test and value.get('presentation') == 'card' and value.get('cards_approved') is True:
            from app.notification_cards import freeze_report, card_body
            report_id = freeze_report(self.store, snapshot, day, '日报')
            messages = {channel: card_body(text, origin, report_id) for channel, text in messages.items()}
        for channel, body in messages.items():
            if channel == 'group':
                target = value['group']['open_conversation_id']
            elif channel == 'leader':
                target = value['leader']['user_id']
            else:
                target = value['operator_daily']['user_id']
            key = hashlib.sha256(f'{day}|{channel}|{target}|{scope}'.encode()).hexdigest()
            if (not test and value.get('images_approved') is True and body.startswith('{"notification_card":')):
                with self.connect() as c:
                    existing=c.execute('SELECT state FROM outbox WHERE id=?',(key,)).fetchone()
                if existing and existing['state'] in {'accepted','unknown','sending'}:
                    continue
                from app.notification_image import add_image
                body=add_image(self.store,self.client or RobotClient(credentials,value['robot_code']),card_texts[channel],body)
            self.send_one(key, day, channel, target, body, job_id, credentials, value['robot_code'], retry_failed=retry_failed)
        return {'state': 'checked', 'channels': self.status(day),
                'enabled_channels': value.get('channels', ['group', 'leader']),
                'disabled_channels': [key for key in ['group', 'leader', *(['operator-daily'] if 'operator_daily' in value else [])]
                                      if key not in value.get('channels', ['group', 'leader'])],
                'note': 'accepted表示平台接受，不等于已读；unknown/sending禁止自动重发'}

    def send_one(self, key, day, channel, target, body, job_id, credentials, robot_code, *, retry_failed=False):
        client = self.client or RobotClient(credentials, robot_code)
        with self.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute('INSERT OR IGNORE INTO outbox VALUES(?,?,?,?,?,?,?,0,?,?,?)',
                      (key, day, channel, target, body, job_id, 'pending', now(), '', ''))
            row = c.execute('SELECT * FROM outbox WHERE id=?', (key,)).fetchone()
            if row['state'] != 'pending' and not (retry_failed and row['state'] == 'rejected'):
                return
            # 首次快照和目标固定；重试不能替换消息正文。
            try:
                client.prepare()
            except Rejected:
                c.execute("UPDATE outbox SET state='rejected',error=?,updated_at=? WHERE id=?",
                          ('应用令牌未取得，尚未发送', now(), key))
                return
            c.execute("UPDATE outbox SET state='sending',attempts=attempts+1,updated_at=?,error='' WHERE id=?", (now(), key))
        try:
            receipt = client.send(channel, target, row['body'])
            state, error = 'accepted', ''
        except Rejected as exc:
            state, error, receipt = 'rejected', str(exc), ''
        except Exception:
            state, error, receipt = 'unknown', '发送结果不确定，请核验钉钉后处理；不会自动重发', ''
        with self.connect() as c:
            c.execute('UPDATE outbox SET state=?,receipt=?,error=?,updated_at=? WHERE id=?', (state, receipt, error, now(), key))


def completed(store, snapshot, job_id):
    """只由已完成归档的固定后台流程调用；通知失败不回滚业务更新。"""
    try:
        return Notifications(store).deliver(snapshot, job_id)
    except Exception:
        return {'state': 'failed', 'message': '日报已更新，钉钉推送未完成；请检查本机固定配置和发送记录'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--test', action='store_true', help='向已核验固定接收者发送一次无业务数据连通测试')
    parser.add_argument('--preview', action='store_true')
    parser.add_argument('--retry-failed', action='store_true', help='仅重试明确拒绝，不重试结果不明的消息')
    parser.add_argument('--resend', metavar='REVISION', help='按修订标识重新发送今天已完成整理的日报（如 v0.3.57）')
    args = parser.parse_args()
    if args.resend is not None and (args.test or args.preview or args.retry_failed):
        parser.error('--resend 不能与 --test、--preview 或 --retry-failed 同时使用')
    store = Store(Path(__file__).resolve().parents[1])
    service = Notifications(store)
    if args.preview:
        from app.after_sales import AfterSales
        snapshot = store.snapshot(); snapshot['after_sales'] = AfterSales(store).snapshot()
        cfg = service.config()
        if not cfg:
            raise ValueError('请先核验并配置固定接收范围')
        path = service.folder / 'preview.json'
        path.write_text(json.dumps(summaries(snapshot, cfg[2], datetime.now(TZ)), ensure_ascii=False, indent=2), 'utf-8')
        print('预览已保存在本机private/notifications/preview.json，尚未发送')
    elif args.test:
        print(json.dumps(service.deliver({}, 'connectivity-test', test=True, retry_failed=args.retry_failed), ensure_ascii=False))
    elif args.retry_failed or args.resend is not None:
        from app.jobs import Jobs
        state = Jobs(store.workspace).status()
        if state.get('state') != 'completed' or day_of(state.get('finished_at')) != datetime.now(TZ).date().isoformat():
            raise ValueError('只可补发今天已完成整理的日报' if args.resend is not None else '只可重试今天已完成整理的日报')
        from app.after_sales import AfterSales
        snapshot = store.snapshot(); snapshot['after_sales'] = AfterSales(store).snapshot()
        print(json.dumps(service.deliver(snapshot, state['id'], retry_failed=bool(args.retry_failed), revision=args.resend), ensure_ascii=False))
    else:
        print(json.dumps({'channels': service.status()}, ensure_ascii=False))


if __name__ == '__main__':
    main()
