"""macOS 原生「提醒事项」与「日历」读写连接器（基于 JXA，Linux 云端自动优雅降级）。"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
import platform
import re
import subprocess
import urllib.request
from typing import Any

from open_jarvis.config import load_config, now_local

_CN_NUM = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_CN_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def _is_cloud_bridge_apple_ready(cfg: dict[str, Any] | None = None) -> bool:
    c = cfg or load_config()
    br = c.get("cloud_bridge") or {}
    return bool(c.get("mode") == "cloud" and br.get("enabled") and str(br.get("mac_hub_url") or "").strip())


def _call_apple_bridge(path: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """云端模式经 Tailscale 桥接家里 Mac 的 Apple 日历/提醒接口。"""
    cfg = load_config()
    br = cfg.get("cloud_bridge") or {}
    if not br.get("enabled") or not str(br.get("mac_hub_url") or "").strip():
        return None
    base = str(br["mac_hub_url"]).rstrip("/")
    headers = {"Content-Type": "application/json"}
    if br.get("bridge_token"):
        headers["Authorization"] = f"Bearer {br['bridge_token']}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        timeout = max(12.0, float(br.get("probe_timeout_sec") or 2) + 14.0)
        with opener.open(req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8", errors="replace"))
            return out if isinstance(out, dict) else {"ok": False, "text": "Mac 桥接返回格式异常"}
    except Exception:
        return {"ok": False, "mac_offline": True, "text": "家里 Mac 当前处于休眠或离线状态，暂无法同步 Apple 日历/提醒事项。"}


def is_available() -> bool:
    cfg = load_config()
    jxa_cfg = (cfg.get("connectors") or {}).get("apple_jxa") or {}
    if _is_cloud_bridge_apple_ready(cfg):
        return not bool(jxa_cfg.get("disable_cloud_bridge", False))
    enabled = bool(jxa_cfg.get("enabled", True))
    return enabled and platform.system() == "Darwin" and cfg.get("mode") != "cloud"


def _cn_to_int(s: str) -> int | None:
    s = s.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, b = s.split("十", 1)
        return (_CN_NUM.get(a, 1) if a else 1) * 10 + (_CN_NUM.get(b, 0) if b else 0)
    return _CN_NUM.get(s) if len(s) == 1 else None


def parse_datetime_zh(raw: str, now: datetime | None = None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if now is None:
        nl = now_local()
        base = datetime(nl.year, nl.month, nl.day, nl.hour, nl.minute)
    else:
        base = now.replace(second=0, microsecond=0, tzinfo=None)
    m_rel = re.search(r"(\d+|[零一二两三四五六七八九十]+)\s*(分钟|小时|个小时|天)后", text)
    if m_rel:
        val = _cn_to_int(m_rel.group(1))
        unit = m_rel.group(2)
        if val is not None:
            if unit == "分钟":
                return base + timedelta(minutes=val)
            if "小时" in unit:
                return base + timedelta(hours=val)
            if unit == "天":
                return base + timedelta(days=val)
    m_iso = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})[日号]?(?:[T\s]+(\d{1,2}):(\d{1,2}))?", text)
    if m_iso:
        try:
            return datetime(
                int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)),
                int(m_iso.group(4)) if m_iso.group(4) is not None else 9,
                int(m_iso.group(5)) if m_iso.group(5) is not None else 0,
            )
        except ValueError:
            return None
    target_date = base.date()
    date_explicit = False
    for kw, delta in (("大后天", 3), ("后天", 2), ("明天", 1), ("明早", 1), ("明晚", 1), ("今天", 0), ("今晚", 0), ("今早", 0)):
        if kw in text:
            target_date = (base + timedelta(days=delta)).date()
            date_explicit = True
            break
    if not date_explicit:
        m_wk = re.search(r"(下周|下星期|本周|这周|周|星期)([一二三四五六日天])", text)
        if m_wk:
            prefix, wch = m_wk.group(1), m_wk.group(2)
            want_wd = _CN_WEEKDAY.get(wch)
            if want_wd is not None:
                cur_wd = base.weekday()
                if prefix in ("下周", "下星期"):
                    delta_days = (7 - cur_wd) + want_wd
                elif prefix in ("本周", "这周"):
                    delta_days = want_wd - cur_wd
                    if delta_days < 0:
                        delta_days += 7
                else:
                    delta_days = (want_wd - cur_wd) % 7
                target_date = (base + timedelta(days=delta_days)).date()
                date_explicit = True
    if not date_explicit:
        m_md = re.search(r"(\d{1,2})[月/-](\d{1,2})[日号]?", text)
        if m_md:
            try:
                cand = datetime(base.year, int(m_md.group(1)), int(m_md.group(2))).date()
                if cand < base.date() - timedelta(days=1):
                    cand = datetime(base.year + 1, int(m_md.group(1)), int(m_md.group(2))).date()
                target_date, date_explicit = cand, True
            except ValueError:
                pass
    hh: int | None = None
    mm = 0
    m_hm = re.search(r"(\d{1,2})[:：](\d{1,2})", text)
    if m_hm:
        hh, mm = int(m_hm.group(1)), int(m_hm.group(2))
    else:
        m_cn = re.search(r"(\d{1,2}|[零一二两三四五六七八九十]+)\s*点(?:\s*(半|(\d{1,2}|[零一二两三四五六七八九十]+)\s*分?))?", text)
        if m_cn:
            hh = _cn_to_int(m_cn.group(1))
            if m_cn.group(2) == "半":
                mm = 30
            elif m_cn.group(3):
                mm = _cn_to_int(m_cn.group(3)) or 0
    if hh is None:
        if not date_explicit:
            return None
        hh = 20 if any(k in text for k in ("晚上", "今晚", "明晚")) else (15 if "下午" in text else (12 if "中午" in text else 9))
    elif any(k in text for k in ("下午", "晚上", "今晚", "明晚", "傍晚")) and 1 <= hh <= 11:
        hh += 12
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return datetime(target_date.year, target_date.month, target_date.day, hh, mm)


def _run_jxa(script: str, payload: dict[str, Any], timeout: int = 18) -> tuple[bool, Any]:
    if platform.system() != "Darwin" or load_config().get("mode") == "cloud":
        return False, "当前运行在非 macOS 或云端模式，Apple 日历/提醒事项需经 Mac 本地执行。"
    env = dict(os.environ)
    env["JARVIS_APPLE_PAYLOAD"] = json.dumps(payload, ensure_ascii=False)
    try:
        proc = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=timeout, env=env, check=False)
        out, err = (proc.stdout or "").strip(), (proc.stderr or "").strip()
        if proc.returncode != 0:
            return False, err or out or f"osascript rc={proc.returncode}"
        if not out:
            return True, {}
        try:
            return True, json.loads(out)
        except Exception:
            return True, out
    except Exception as exc:
        return False, str(exc)


def list_reminders(limit: int = 20) -> str:
    lim = max(1, min(int(limit or 20), 50))
    if _is_cloud_bridge_apple_ready():
        br = _call_apple_bridge(f"/api/jarvis/apple/reminders?limit={lim}", method="GET")
        if br is not None:
            return str(br.get("text") or br.get("message") or "读取提醒事项失败")
    jxa = r"""
ObjC.import('stdlib');
function pad(n){return n<10?'0'+n:''+n;}
function fmt(d){return d?(d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate())+' '+pad(d.getHours())+':'+pad(d.getMinutes())):'';}
const cfg=JSON.parse($.getenv('JARVIS_APPLE_PAYLOAD')||'{}');
const app=Application('Reminders');
const out=[];
for(const lst of app.lists()){
  for(const r of lst.reminders.whose({completed:false})()){
    let due=''; try{due=fmt(r.remindMeDate()||r.dueDate());}catch(e){}
    out.push({list:lst.name(), title:r.name(), due:due});
    if(out.length>=(cfg.limit||20))break;
  }
  if(out.length>=(cfg.limit||20))break;
}
JSON.stringify(out);
"""
    ok, res = _run_jxa(jxa, {"limit": lim})
    if not ok:
        return f"读取提醒事项失败：{res}"
    if not res:
        return "Apple 提醒事项里当前没有未完成条目。"
    return "Apple 提醒事项未完成列表：\n" + "\n".join(
        f"- [{it.get('list', '')}] {it.get('title', '')}" + (f"（时间：{it['due']}）" if it.get("due") else "")
        for it in res
    )


def create_reminder(title: str, due_time: str = "", notes: str = "") -> str:
    clean = (title or "").strip()
    if not clean:
        return "提醒内容为空。"
    if _is_cloud_bridge_apple_ready():
        br = _call_apple_bridge(
            "/api/jarvis/apple/reminders/create",
            method="POST",
            payload={"title": clean, "due_time": (due_time or "").strip(), "notes": (notes or "").strip()},
        )
        if br is not None:
            return str(br.get("text") or br.get("message") or "创建提醒失败")
    dt = parse_datetime_zh(due_time) if due_time else None
    payload: dict[str, Any] = {"title": clean, "notes": (notes or "").strip()}
    if dt:
        payload["due"] = [dt.year, dt.month, dt.day, dt.hour, dt.minute]
    jxa = r"""
ObjC.import('stdlib');
const p=JSON.parse($.getenv('JARVIS_APPLE_PAYLOAD')||'{}');
const app=Application('Reminders');
const lst=app.defaultList();
const props={name:p.title};
if(p.notes)props.body=p.notes;
if(p.due){const a=p.due; const d=new Date(a[0],a[1]-1,a[2],a[3],a[4],0); props.remindMeDate=d; props.dueDate=d;}
const r=app.Reminder(props);
lst.reminders.push(r);
JSON.stringify({list:lst.name(), title:p.title});
"""
    ok, res = _run_jxa(jxa, payload)
    if not ok:
        return f"创建提醒失败：{res}"
    return f"已创建 Apple 提醒事项「{clean}」" + (f"（{dt.strftime('%Y-%m-%d %H:%M')}）" if dt else "")


def list_calendar_events(days: int = 3) -> str:
    days = max(1, min(int(days or 3), 14))
    if _is_cloud_bridge_apple_ready():
        br = _call_apple_bridge(f"/api/jarvis/apple/calendar?days={days}", method="GET")
        if br is not None:
            return str(br.get("text") or br.get("message") or "读取日历失败")
    now = now_local()
    start = datetime(now.year, now.month, now.day, 0, 0, 0)
    end = start + timedelta(days=days)
    jxa = r"""
ObjC.import('stdlib');
function pad(n){return n<10?'0'+n:''+n;}
function fmt(d){return d?(d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate())+' '+pad(d.getHours())+':'+pad(d.getMinutes())):'';}
const p=JSON.parse($.getenv('JARVIS_APPLE_PAYLOAD')||'{}');
const s=new Date(p.s[0],p.s[1]-1,p.s[2],0,0,0), e=new Date(p.e[0],p.e[1]-1,p.e[2],23,59,59);
const skip=['中国大陆节假日','Siri建议','US Holidays','Holidays'];
const app=Application('Calendar');
const out=[];
for(const cal of app.calendars()){
  try{
    const nm=cal.name();
    if(skip.includes(nm))continue;
    if(cal.events.length===0)continue;
    const evs=cal.events.whose({_and:[{startDate:{_greaterThanEquals:s}},{startDate:{_lessThanEquals:e}}]})();
    for(const ev of evs){out.push({cal:nm, title:ev.summary(), start:fmt(ev.startDate())});}
  }catch(err){}
}
out.sort((a,b)=>a.start.localeCompare(b.start));
JSON.stringify(out.slice(0,30));
"""
    ok, res = _run_jxa(jxa, {"s": [start.year, start.month, start.day], "e": [end.year, end.month, end.day]})
    if not ok:
        return f"读取日历失败：{res}"
    if not res:
        return f"未来 {days} 天 Apple 日历暂无安排。"
    return f"未来 {days} 天日程：\n" + "\n".join(f"- {it['start']} [{it['cal']}] {it['title']}" for it in res)


def create_calendar_event(title: str, start_time: str, duration_minutes: int = 60, location: str = "") -> str:
    clean = (title or "").strip()
    dur = max(15, min(int(duration_minutes or 60), 480))
    if not clean or not (start_time or "").strip():
        return "创建日程失败：缺少标题或开始时间。"
    if _is_cloud_bridge_apple_ready():
        br = _call_apple_bridge(
            "/api/jarvis/apple/calendar/create",
            method="POST",
            payload={"title": clean, "start_time": start_time, "duration_minutes": dur, "location": (location or "").strip()},
        )
        if br is not None:
            return str(br.get("text") or br.get("message") or "写入日历失败")
    dt = parse_datetime_zh(start_time)
    if not dt:
        return "创建日程失败：无法识别开始时间。"
    end_dt = dt + timedelta(minutes=dur)
    jxa = r"""
ObjC.import('stdlib');
const p=JSON.parse($.getenv('JARVIS_APPLE_PAYLOAD')||'{}');
const app=Application('Calendar');
const skip=['生日','中国大陆节假日','Siri建议','计划的提醒事项'];
let target=null;
for(const c of app.calendars()){
  if(c.writable() && !skip.includes(c.name())){target=c; break;}
}
if(!target)throw new Error('未找到可写日历');
const s=new Date(p.s[0],p.s[1]-1,p.s[2],p.s[3],p.s[4],0);
const e=new Date(p.e[0],p.e[1]-1,p.e[2],p.e[3],p.e[4],0);
const props={summary:p.title, startDate:s, endDate:e};
if(p.loc)props.location=p.loc;
const ev=app.Event(props);
target.events.push(ev);
JSON.stringify({cal:target.name(), title:p.title});
"""
    ok, res = _run_jxa(jxa, {
        "title": clean, "loc": (location or "").strip(),
        "s": [dt.year, dt.month, dt.day, dt.hour, dt.minute],
        "e": [end_dt.year, end_dt.month, end_dt.day, end_dt.hour, end_dt.minute],
    })
    if not ok:
        return f"写入日历失败：{res}"
    return f"已写入 Apple 日历「{clean}」（{dt.strftime('%Y-%m-%d %H:%M')}，时长 {duration_minutes} 分钟）。"
