#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Qoder CN 权益中心「每日领取 100 Credits」自动领取脚本（Linux 服务器版）。

规则（https://docs.qoder.cn/events/100credits）：
  每天 10:00（北京时间）开放新一轮，至次日 10:00 前可领；
  每账号每轮限领一次 100 通用 Credits，领取后 30 天内有效。

用法：
  python3 claim.py                 领取本轮 Credits（同轮已领过则直接跳过）
  python3 claim.py --dry-run       只看活动状态，不领取
  python3 claim.py --force         忽略本地领取记录，强制再请求一次（接口幂等）
  python3 claim.py --login         设备授权登录：打印授权链接，等浏览器确认后保存独立凭证
  python3 claim.py -h, --help      显示帮助

退出码：0 成功（含已领过/暂无可领）；1 接口或网络错误；2 登录态缺失或过期
"""

import base64
import datetime
import hashlib
import json
import os
import secrets
import socket
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE = 'https://openapi.qoder.com.cn'
CLIENT_ID = 'e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb'
CLIENT_TYPE = '10'
DEVICE_AUTH_PAGE = 'https://qoder.cn/device/selectAccounts'
LOGIN_POLL_TIMEOUT = int(os.environ.get("QODER_LOGIN_TIMEOUT", "300"))
REFRESH_AHEAD_SECONDS = 300

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('QODER_CLAIM_DATA_DIR') or SCRIPT_DIR
CRED_FILE = os.path.join(DATA_DIR, 'credentials.json')
LOG_DIR = os.environ.get('QODER_CLAIM_LOG_DIR') or os.path.join(DATA_DIR, 'logs')
CHECKIN_DIR = os.environ.get('QODER_CHECKIN_DIR') or os.path.join(DATA_DIR, 'checkin-logs')
STATE_FILE = os.path.join(DATA_DIR, 'state.json')

VERIFIER_ALPHABET = string.ascii_letters + string.digits + '-._~'


class AppError(Exception):
    def __init__(self, message, exit_code=1):
        Exception.__init__(self, message)
        self.exit_code = exit_code


class ApiError(AppError):
    def __init__(self, status, body):
        AppError.__init__(self, 'HTTP %s' % status, 1)
        self.status = status
        self.body = body


class Options(object):
    def __init__(self):
        self.dry_run = False
        self.force = False
        self.login = False
        self.help = False


def pad2(value):
    return '%02d' % value


def local_now():
    return datetime.datetime.now()


def local_date_key(now=None):
    now = now or local_now()
    return '%s-%s-%s' % (now.year, pad2(now.month), pad2(now.day))


def local_timestamp(now=None):
    now = now or local_now()
    return '%s %s:%s:%s' % (local_date_key(now), pad2(now.hour), pad2(now.minute), pad2(now.second))


def iso_utc_now():
    return datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')


def activity_day_key(now=None):
    """活动轮次按北京时间 10:00 切换：09:59 仍属于前一天的轮次。"""
    now = now or datetime.datetime.utcnow()
    shifted = now + datetime.timedelta(hours=8)
    start = datetime.datetime(shifted.year, shifted.month, shifted.day)
    if shifted.hour < 10:
        start -= datetime.timedelta(days=1)
    return start.strftime('%Y-%m-%d')


def log(level, message, extra=None):
    labels = {'INFO': '信息', 'WARN': '警告', 'ERROR': '错误'}
    line = '[%s] [%s] %s' % (local_timestamp(), labels.get(level, level), message)
    print(line)
    sys.stdout.flush()
    try:
        ensure_dir(LOG_DIR, 0o755)
        detail = ''
        if extra:
            detail = ' ' + json.dumps(extra, ensure_ascii=False, sort_keys=True)
        log_file = os.path.join(LOG_DIR, 'claim-%s.log' % local_date_key())
        with open(log_file, 'a', encoding='utf-8') as fh:
            fh.write(line + detail + '\n')
    except Exception:
        pass


def ensure_dir(path, mode=0o755):
    if not os.path.isdir(path):
        os.makedirs(path, mode=mode)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def write_json_atomic(path, data, mode=0o600):
    directory = os.path.dirname(os.path.abspath(path))
    ensure_dir(directory, 0o700 if mode == 0o600 else 0o755)
    tmp = '%s.tmp.%s' % (path, uuid.uuid4().hex[:8])
    with open(tmp, 'w', encoding='utf-8') as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return None


def parse_args(argv):
    opts = Options()
    for arg in argv:
        if arg == '--dry-run':
            opts.dry_run = True
        elif arg == '--force':
            opts.force = True
        elif arg == '--login':
            opts.login = True
        elif arg in ('--help', '-h'):
            opts.help = True
        else:
            raise AppError('未知参数：%s' % arg, 1)
    return opts


def print_help():
    print('''Qoder CN 每日 Credits 自动领取

用法：python3 claim.py [选项]
  --dry-run     只查看活动状态，不领取
  --force       忽略本地领取记录，再请求一次（接口幂等）
  --login       设备授权登录（打印授权链接，浏览器确认后自动保存凭证）
  -h, --help    显示帮助

退出码：0 成功；1 接口或网络错误；2 登录态缺失或过期''')


def parse_json_bytes(raw):
    if not raw:
        return None
    text = raw.decode('utf-8', 'replace')
    try:
        return json.loads(text)
    except Exception:
        return text


def http_json(url, method='GET', headers=None, body=None, timeout=30):
    hdrs = {'Accept': 'application/json'}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, separators=(',', ':')).encode('utf-8')
        hdrs['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.getcode()
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except Exception:
            raw = b''
        raise ApiError(exc.code, parse_json_bytes(raw))
    except (urllib.error.URLError, socket.timeout, OSError) as exc:
        raise AppError('网络请求失败：%s' % str(exc)[:200], 1)
    return status, parse_json_bytes(raw)


def api(pathname, token, method='GET'):
    headers = {
        'Authorization': 'Bearer ' + token,
        'Cosy-ClientType': CLIENT_TYPE,
    }
    _status, body = http_json(BASE + pathname, method=method, headers=headers, timeout=30)
    return body


def first_str(obj, keys):
    if not isinstance(obj, dict):
        return None
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def first_number(obj, keys):
    if not isinstance(obj, dict):
        return None
    for key in keys:
        value = obj.get(key)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value.strip():
            try:
                return float(value.strip())
            except ValueError:
                pass
    return None


def pick_body(body):
    if not isinstance(body, dict):
        return {}
    token_keys = ('token', 'device_token', 'access_token')
    for key in token_keys:
        if isinstance(body.get(key), str) and body.get(key).strip():
            return body
    inner = body.get('data')
    if isinstance(inner, dict):
        return inner
    return body


def parse_expiry(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num > 1e12:
            return int(num / 1000.0)
        if num > 1e9:
            return int(num)
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return parse_expiry(float(text))
        except ValueError:
            pass
        iso = text[:-1] + '+00:00' if text.endswith('Z') else text
        try:
            dt = datetime.datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    return None


def access_expiry(obj, now):
    exp = parse_expiry(obj.get('expires_at') if isinstance(obj, dict) else None)
    if exp is None and isinstance(obj, dict):
        exp = parse_expiry(obj.get('expiresAt'))
    if exp is not None:
        return exp
    expires_in = first_number(obj, ('expires_in', 'expiresIn'))
    if expires_in is not None and expires_in > 0:
        return int(now + expires_in)
    return None


def refresh_expiry(obj, now):
    exp = parse_expiry(obj.get('refresh_token_expires_at') if isinstance(obj, dict) else None)
    if exp is None and isinstance(obj, dict):
        exp = parse_expiry(obj.get('refreshTokenExpiresAt'))
    if exp is not None:
        return exp
    expires_in = first_number(obj, ('refresh_token_expires_in', 'refreshTokenExpiresIn'))
    if expires_in is not None and expires_in > 0:
        return int(now + expires_in)
    return None


def load_credentials():
    creds = read_json(CRED_FILE)
    if not isinstance(creds, dict) or not first_str(creds, ('access_token',)):
        raise AppError('未找到有效的登录凭证，请先运行 python3 claim.py --login 完成授权。', 2)
    return creds


def save_credentials(creds):
    data = dict(creds)
    data['updated_at'] = iso_utc_now()
    write_json_atomic(CRED_FILE, data, mode=0o600)


def ensure_token(creds):
    """令牌临近过期时用自己的 refresh_token 续期；没有 refresh_token 的桌面令牌只读不刷新。"""
    now = int(time.time())
    expires_at = parse_expiry(creds.get('expires_at'))
    if expires_at is None or expires_at > now + REFRESH_AHEAD_SECONDS:
        return creds

    refresh_token = first_str(creds, ('refresh_token',))
    refresh_exp = parse_expiry(creds.get('refresh_token_expires_at'))
    if refresh_token and (refresh_exp is None or refresh_exp > now + 60):
        log('INFO', '登录令牌即将到期，正在自动续期')
        try:
            _status, body = http_json(
                BASE + '/api/v1/deviceToken/refresh',
                method='POST',
                body={'refresh_token': refresh_token},
                timeout=30,
            )
        except ApiError as exc:
            if exc.status in (400, 401):
                raise AppError('登录态已失效且无法续期，请在服务器运行 python3 claim.py --login 重新授权。', 2)
            raise
        obj = pick_body(body)
        new_token = first_str(obj, ('device_token', 'token', 'access_token'))
        if not new_token:
            raise AppError('续期接口返回了意外结果，请稍后重试。', 1)
        new_refresh = first_str(obj, ('refresh_token', 'refreshToken')) or refresh_token
        creds['access_token'] = new_token
        creds['refresh_token'] = new_refresh
        creds['expires_at'] = access_expiry(obj, now) or int(now + 30 * 86400)
        new_refresh_exp = refresh_expiry(obj, now)
        if new_refresh_exp is not None:
            creds['refresh_token_expires_at'] = new_refresh_exp
        creds['login_method'] = 'device'
        save_credentials(creds)
        log('INFO', '登录令牌已自动续期')
        return creds

    raise AppError('登录态已过期，请在服务器运行 python3 claim.py --login 重新授权。', 2)


def campaigns_of(body):
    if isinstance(body, dict):
        if isinstance(body.get('campaigns'), list):
            return body['campaigns']
        data = body.get('data')
        if isinstance(data, dict) and isinstance(data.get('campaigns'), list):
            return data['campaigns']
        if isinstance(data, list):
            return data
    return []


def is_credits_claim(campaign):
    if not isinstance(campaign, dict):
        return False
    benefit = campaign.get('benefit')
    return campaign.get('actionType') == 'CLAIM_BENEFIT' and isinstance(benefit, dict) and benefit.get('kind') == 'CREDITS'


def time_state(campaign, now_ms):
    start_at = campaign.get('startAt')
    end_at = campaign.get('endAt')
    if isinstance(start_at, (int, float)) and start_at * 1000 > now_ms:
        return 'not-started'
    if isinstance(end_at, (int, float)) and end_at * 1000 <= now_ms:
        return 'ended'
    return 'open'


def sanitize_error(error):
    if isinstance(error, ApiError):
        body = error.body if isinstance(error.body, str) else json.dumps(error.body if error.body is not None else '', ensure_ascii=False)
        return 'HTTP %s: %s' % (error.status, body[:300])
    return str(error)[:300]


def read_marker(path):
    marker = read_json(path)
    if isinstance(marker, dict) and marker.get('ok') is True:
        return marker
    return None


def cmd_login():
    existing = read_json(CRED_FILE) if os.path.exists(CRED_FILE) else None
    machine_id = None
    if isinstance(existing, dict):
        machine_id = first_str(existing, ('machine_id',))
    if not machine_id:
        machine_id_file = os.path.join(DATA_DIR, 'machine_id')
        try:
            with open(machine_id_file, 'r', encoding='utf-8') as fh:
                machine_id = fh.read().strip() or None
        except Exception:
            machine_id = None
    if not machine_id:
        machine_id = str(uuid.uuid4())
        ensure_dir(DATA_DIR, 0o700)
        with open(os.path.join(DATA_DIR, 'machine_id'), 'w', encoding='utf-8') as fh:
            fh.write(machine_id + '\n')
        try:
            os.chmod(os.path.join(DATA_DIR, 'machine_id'), 0o600)
        except OSError:
            pass

    verifier = ''.join(secrets.choice(VERIFIER_ALPHABET) for _ in range(64))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).decode('ascii').rstrip('=')
    nonce = str(uuid.uuid4())
    query = urllib.parse.urlencode([
        ('sourceType', 'CLI'),
        ('challenge', challenge),
        ('challenge_method', 'S256'),
        ('nonce', nonce),
        ('machine_id', machine_id),
        ('client_id', CLIENT_ID),
    ])
    auth_url = DEVICE_AUTH_PAGE + '?' + query
    log('INFO', '请用浏览器打开以下链接完成 Qoder CN 授权（5 分钟内有效）：')
    print(auth_url)
    sys.stdout.flush()

    poll_query = urllib.parse.urlencode([
        ('nonce', nonce),
        ('verifier', verifier),
        ('challenge_method', 'S256'),
    ])
    poll_url = BASE + '/api/v1/deviceToken/poll?' + poll_query
    deadline = time.time() + LOGIN_POLL_TIMEOUT
    last_note = 0.0
    while time.time() < deadline:
        try:
            _status, body = http_json(poll_url, headers={'Accept': 'application/json'}, timeout=15)
        except ApiError as exc:
            if exc.status == 404:
                time.sleep(1)
                continue
            raise AppError('授权轮询失败：%s' % sanitize_error(exc), 1)
        except AppError:
            time.sleep(1)
            continue
        obj = pick_body(body)
        token = first_str(obj, ('token', 'device_token', 'access_token'))
        if not token:
            if time.time() - last_note >= 30:
                last_note = time.time()
                log('INFO', '等待浏览器授权中…')
            time.sleep(1)
            continue
        refresh_token = first_str(obj, ('refresh_token', 'refreshToken'))
        if not refresh_token:
            raise AppError('授权接口返回了意外结果（缺少 refresh_token），请重新运行 --login。', 1)
        now = int(time.time())
        creds = {
            'access_token': token,
            'refresh_token': refresh_token,
            'token_type': 'Bearer',
            'expires_at': access_expiry(obj, now) or int(now + 30 * 86400),
            'refresh_token_expires_at': refresh_expiry(obj, now),
            'user_id': first_str(obj, ('user_id', 'userId', 'uid')),
            'user_name': first_str(obj, ('user_name', 'userName', 'name')),
            'machine_id': machine_id,
            'login_method': 'device',
        }
        save_credentials(creds)
        log('INFO', '授权成功，独立登录凭证已保存到 %s' % CRED_FILE, {
            'account': creds.get('user_name'),
            'expires_at': creds.get('expires_at'),
        })
        return 0
    raise AppError('等待浏览器授权超时，请重新运行 python3 claim.py --login。', 2)


def run(opts):
    day_key = activity_day_key()
    marker_file = os.path.join(CHECKIN_DIR, '%s.json' % day_key)

    if not opts.force and not opts.dry_run:
        marker = read_marker(marker_file)
        if marker:
            log('INFO', '本轮 Credits 已经领过，跳过本次执行', {
                'file': marker_file,
                'account': marker.get('account'),
                'amount': marker.get('amount'),
            })
            print('本轮（%s）已经领过（账号：%s，已领 %s Credits），无需重复领取。' % (
                day_key, marker.get('account') or '未知', marker.get('amount')))
            return 0

    creds = ensure_token(load_credentials())
    account = creds.get('user_name') or None
    log('INFO', '开始查询今天的 Qoder Credits（仅查询，不领取）' if opts.dry_run else '开始检查今天的 Qoder Credits', {
        'dry_run': opts.dry_run,
        'force': opts.force,
        'login_method': creds.get('login_method'),
    })
    log('INFO', '当前账号：%s' % (account or '未知'))

    token = creds['access_token']
    body = api('/sash/api/v1/me/campaigns', token)
    campaigns = campaigns_of(body)
    log('INFO', '已获取活动列表', {'count': len(campaigns)})

    now_ms = int(time.time() * 1000)
    credits_campaigns = [c for c in campaigns if is_credits_claim(c)]
    summary = {
        'ranAt': iso_utc_now(),
        'ok': True,
        'dryRun': opts.dry_run,
        'dayKey': day_key,
        'account': account,
        'campaigns': [],
        'errors': [],
    }

    if not credits_campaigns:
        summary['campaigns'].append({'outcome': 'no-credits-campaign'})
        log('INFO', '活动列表里没有 Credits 类型活动')

    for campaign in credits_campaigns:
        benefit = campaign.get('benefit') if isinstance(campaign.get('benefit'), dict) else {}
        base = {
            'campaignKey': campaign.get('campaignKey'),
            'campaignId': campaign.get('campaignId'),
            'claimStatus': campaign.get('claimStatus'),
            'amount': benefit.get('amount'),
        }
        label = base['campaignKey'] or base['campaignId']

        if base['claimStatus'] == 'CLAIMED' and not opts.force:
            item = dict(base)
            item['outcome'] = 'already-claimed'
            summary['campaigns'].append(item)
            log('INFO', '这个活动本轮已经领过，跳过', {'campaign': label, 'amount': base['amount']})
            continue

        if base['claimStatus'] != 'CLAIMABLE' and not opts.force:
            item = dict(base)
            item['outcome'] = 'not-claimable'
            summary['campaigns'].append(item)
            log('INFO', '这个活动暂不可领（状态：%s）' % base['claimStatus'], {'campaign': label})
            continue

        window = time_state(campaign, now_ms)
        if window != 'open' and not opts.force:
            item = dict(base)
            item['outcome'] = window
            summary['campaigns'].append(item)
            log('INFO', '这个活动还没有开始' if window == 'not-started' else '这个活动已经结束', {'campaign': label})
            continue

        if opts.dry_run:
            item = dict(base)
            item['outcome'] = 'dry-run'
            summary['campaigns'].append(item)
            log('INFO', '本轮可以领取：%s Credits（仅查询，未领取）' % (base['amount'] if base['amount'] is not None else '?'), {'campaign': label})
            continue

        campaign_id = base['campaignId']
        try:
            if campaign_id is None:
                raise AppError('活动缺少 campaignId', 1)
            result = api('/sash/api/v1/me/campaigns/%s/claim' % urllib.parse.quote(str(campaign_id), safe=''), token, method='POST')
            if not isinstance(result, dict) or result.get('status') != 'CLAIMED':
                raise AppError('领取接口返回了意外结果，请稍后重试。', 1)
            result_benefit = result.get('benefit') if isinstance(result.get('benefit'), dict) else {}
            replayed = bool(result.get('replayed'))
            item = dict(base)
            item['outcome'] = 'replayed' if replayed else 'claimed'
            item['replayed'] = replayed
            item['grantId'] = result.get('grantId') or None
            if result_benefit.get('amount') is not None:
                item['amount'] = result_benefit.get('amount')
            summary['campaigns'].append(item)
            log_extra = {'campaign': label, 'amount': item['amount'], 'grantId': item['grantId']}
            if replayed:
                log('INFO', '这个活动之前已经领过，本次不会重复发放', log_extra)
            else:
                log('INFO', '领取成功：+%s Credits' % (item['amount'] if item['amount'] is not None else '?'), log_extra)

            try:
                reward = api('/sash/api/v1/me/campaigns/%s/reward' % urllib.parse.quote(str(campaign_id), safe=''), token)
                reward_benefit = reward.get('benefit') if isinstance(reward, dict) and isinstance(reward.get('benefit'), dict) else {}
                reward_amount = reward_benefit.get('amount')
                if reward_amount is None:
                    reward_amount = item['amount']
                log('INFO', '已确认奖励到账：%s Credits' % (reward_amount if reward_amount is not None else '?'), {
                    'campaign': label,
                    'status': reward.get('status') if isinstance(reward, dict) else None,
                    'grantId': reward.get('grantId') if isinstance(reward, dict) else None,
                })
            except Exception as exc:
                log('WARN', '领取已成功，但暂时无法确认奖励状态', {'campaign': label, 'error': sanitize_error(exc)})
        except Exception as exc:
            message = sanitize_error(exc)
            summary['errors'].append({'campaignKey': base['campaignKey'], 'error': message})
            item = dict(base)
            item['outcome'] = 'error'
            item['error'] = message
            summary['campaigns'].append(item)
            log('ERROR', '这个活动领取失败', {'campaign': label, 'error': message})

    summary['ok'] = len(summary['errors']) == 0
    finished = [it for it in summary['campaigns'] if it.get('outcome') in ('claimed', 'replayed', 'already-claimed')]

    if not opts.dry_run and summary['ok'] and finished:
        total = sum(float(it.get('amount') or 0) for it in finished)
        if total == int(total):
            total = int(total)
        try:
            write_json_atomic(marker_file, {
                'date': day_key,
                'checkedAt': summary['ranAt'],
                'ok': True,
                'account': account,
                'amount': total,
                'campaigns': [{
                    'campaignKey': it.get('campaignKey'),
                    'outcome': it.get('outcome'),
                    'amount': it.get('amount'),
                    'grantId': it.get('grantId') or None,
                } for it in finished],
            }, mode=0o644)
            log('INFO', '已写入本轮领取记录', {'file': marker_file, 'amount': total})
        except Exception as exc:
            log('WARN', '领取记录写入失败：%s' % sanitize_error(exc))

    try:
        write_json_atomic(STATE_FILE, summary, mode=0o644)
    except Exception as exc:
        log('WARN', '状态文件写入失败：%s' % sanitize_error(exc))

    claimed = [it for it in summary['campaigns'] if it.get('outcome') == 'claimed']
    replayed = [it for it in summary['campaigns'] if it.get('outcome') == 'replayed']
    already = [it for it in summary['campaigns'] if it.get('outcome') == 'already-claimed']
    dry = [it for it in summary['campaigns'] if it.get('outcome') == 'dry-run']

    def total_of(items):
        value = sum(float(it.get('amount') or 0) for it in items)
        return int(value) if value == int(value) else value

    print('')
    if opts.dry_run:
        if dry:
            print('查询完成：本轮还有 Credits 可以领取（%s Credits）。不加 --dry-run 运行即可领取。' % total_of(dry))
        elif already or replayed:
            print('查询完成：本轮的 Credits 已经领过了。')
        else:
            print('查询完成：本轮暂时没有可领取的 Credits（可能未到 10:00 开放时间或活动已结束）。')
    elif not summary['ok']:
        print('这次领取没有完成。')
        for item in summary['errors'][:3]:
            print('原因：%s' % item.get('error'))
        print('建议：稍后重试；如提示登录过期，请在服务器运行 python3 claim.py --login 重新授权。')
    elif claimed:
        print('领取成功：今天 +%s Credits，已到账。' % total_of(claimed))
    elif replayed or already:
        print('本轮已经领过了（%s Credits），本次没有重复发放。' % total_of(replayed + already))
    else:
        print('本轮暂时没有可领取的 Credits（可能未到 10:00 开放时间或活动已结束）。')
    if account:
        print('账号：%s' % account)
    print('')
    return 0 if summary['ok'] else 1


def main(argv):
    try:
        opts = parse_args(argv)
    except AppError as exc:
        log('ERROR', sanitize_error(exc))
        return exc.exit_code or 1
    if opts.help:
        print_help()
        return 0
    try:
        if opts.login:
            return cmd_login()
        return run(opts)
    except Exception as exc:
        code = getattr(exc, 'exit_code', 1) or 1
        message = sanitize_error(exc)
        if isinstance(exc, ApiError) and exc.status in (401, 403):
            code = 2
            message = '登录状态已失效，请在服务器运行 python3 claim.py --login 重新授权。'
        elif isinstance(exc, ApiError):
            message = 'Qoder 服务暂时不可用（%s），请稍后重试。' % message
        log('ERROR', message)
        try:
            write_json_atomic(STATE_FILE, {'ranAt': iso_utc_now(), 'ok': False, 'error': message}, mode=0o644)
        except Exception:
            pass
        return code


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
