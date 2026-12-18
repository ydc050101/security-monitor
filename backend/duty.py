"""Validated per-workstation shifts. Weekdays: Monday=0; half-open wall-clock windows."""
from datetime import datetime, timedelta, time as daytime
import math
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_POSTS=64

def minute(value):
    if not isinstance(value,str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',value):raise ValueError('时间必须为 HH:MM')
    return int(value[:2])*60+int(value[3:])

def clean_schedule(value):
    if value is None:value={}
    if not isinstance(value,dict) or set(value)-{'enabled','timezone','shifts'}:raise ValueError('班次字段无效')
    enabled=value.get('enabled',False)
    if type(enabled) is not bool:raise ValueError('班次启用状态无效')
    zone=value.get('timezone','Asia/Shanghai')
    try:
        if not isinstance(zone,str) or len(zone)>64:raise ValueError('时区无效')
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError,ValueError):raise ValueError('时区无效')
    shifts=value.get('shifts',[])
    if not isinstance(shifts,list) or len(shifts)>21:raise ValueError('每个岗位最多配置 21 个班次')
    if enabled and not shifts:raise ValueError('启用排班后至少需要一个班次')
    cleaned=[];weekly=[]
    for shift in shifts:
        if not isinstance(shift,dict) or set(shift)-{'days','start','end','breaks'}:raise ValueError('班次字段无效')
        days=shift.get('days')
        if not isinstance(days,list) or not days or any(type(d) is not int or not 0<=d<=6 for d in days) or len(set(days))!=len(days):raise ValueError('请至少选择一个有效工作日')
        start=minute(shift.get('start'));end=minute(shift.get('end'))
        if start==end:raise ValueError('班次开始和结束时间不能相同；全天监测请关闭排班')
        finish=end if end>start else end+1440
        breaks=shift.get('breaks',[])
        if not isinstance(breaks,list) or len(breaks)>8:raise ValueError('每班最多配置 8 段休息')
        rest=[]
        for item in breaks:
            if not isinstance(item,dict) or set(item)!={'start','end'}:raise ValueError('休息时段字段无效')
            a=minute(item['start']);b=minute(item['end'])
            if a==b:raise ValueError('休息开始和结束时间不能相同')
            if a<start:a+=1440
            if b<=a:b+=1440
            if not start<=a<b<=finish:raise ValueError('休息时段必须位于所属班次内')
            if any(max(a,x)<min(b,y) for x,y in rest):raise ValueError('休息时段不能重叠')
            rest.append((a,b))
        for d in days:
            a=d*1440+start;b=d*1440+finish
            pieces=[(a,min(b,10080))]+([(0,b-10080)] if b>10080 else [])
            for interval in pieces:
                if any(max(interval[0],x)<min(interval[1],y) for x,y in weekly):raise ValueError('同一岗位的班次不能重叠')
                weekly.append(interval)
        cleaned.append({'days':sorted(days),'start':shift['start'],'end':shift['end'],'breaks':[{'start':f'{(a%1440)//60:02d}:{a%60:02d}','end':f'{(b%1440)//60:02d}:{b%60:02d}'} for a,b in sorted(rest)]})
    return {'enabled':enabled,'timezone':zone,'shifts':cleaned}

def normalize_posts(value,now=None):
    if not isinstance(value,list) or len(value)>MAX_POSTS:raise ValueError(f'每路最多配置 {MAX_POSTS} 个岗位')
    posts=[];ids=set()
    for index,item in enumerate(value,1):
        try:
            if not isinstance(item,dict) or set(item)-{'id','name','box','enabled','schedule','paused_until','pause_minutes'}:raise ValueError('岗位字段无效')
            sid=item.get('id',index)
            if type(sid) is not int or not 1<=sid<=9999 or sid in ids:raise ValueError('编号必须为 1–9999 的不重复整数')
            ids.add(sid);name=item.get('name',f'岗位{sid}')
            if not isinstance(name,str) or not 1<=len(name.strip())<=20 or any(ord(c)<32 for c in name):raise ValueError('岗位名称需为 1–20 个可见字符')
            box=item.get('box')
            if not isinstance(box,(list,tuple)) or len(box)!=4 or any(type(v) not in (int,float) or not math.isfinite(v) for v in box):raise ValueError('区域坐标无效')
            x1,y1,x2,y2=box
            if not (0<=x1<x2<=1 and 0<=y1<y2<=1) or x2-x1<.01-1e-9 or y2-y1<.01-1e-9:raise ValueError('岗位区域需在画面内，宽高均至少占 1%')
            enabled=item.get('enabled',True)
            if type(enabled) is not bool:raise ValueError('启用状态无效')
            paused=item.get('paused_until')
            if paused is not None and (type(paused) not in (int,float) or not math.isfinite(paused) or paused<0):raise ValueError('暂停时间无效')
            if 'pause_minutes' in item:
                duration=item['pause_minutes']
                if type(duration) is not int or not 0<=duration<=10080 or now is None:raise ValueError('暂停时长应为 0–10080 分钟')
                paused=now+duration*60 if duration else None
            posts.append({'id':sid,'name':name.strip(),'box':[float(v) for v in box],'enabled':enabled,'paused_until':paused,'schedule':clean_schedule(item.get('schedule'))})
        except ValueError as exc:raise ValueError(f'第 {index} 个岗位：{exc}') from None
    return posts

def legacy_posts(boxes):
    return [{'id':i,'name':f'岗位{i}','box':list(box),'enabled':True,'paused_until':None,'schedule':{'enabled':False,'timezone':'Asia/Shanghai','shifts':[]}} for i,box in enumerate(boxes,1)]

def evaluate_duty(post,ts):
    if not post.get('enabled',True):return {'allowed':False,'reason':'disabled','session':None}
    if (post.get('paused_until') or 0)>ts:return {'allowed':False,'reason':'paused','session':None,'until':post['paused_until']}
    schedule=post.get('schedule') or {}
    if not schedule.get('enabled'):return {'allowed':True,'reason':'active','session':'always'}
    zone=ZoneInfo(schedule.get('timezone','Asia/Shanghai'));local=datetime.fromtimestamp(ts,zone)
    for anchor in (local.date(),local.date()-timedelta(days=1)):
        for number,shift in enumerate(schedule.get('shifts',[])):
            if anchor.weekday() not in shift['days']:continue
            start=minute(shift['start']);end=minute(shift['end']);end=end if end>start else end+1440
            base=datetime.combine(anchor,daytime.min,zone)
            begin=(base+timedelta(minutes=start)).timestamp();finish=(base+timedelta(minutes=end)).timestamp()
            if not begin<=ts<finish:continue
            segment=0
            for rest in shift.get('breaks',[]):
                a=minute(rest['start']);b=minute(rest['end'])
                if a<start:a+=1440
                if b<=a:b+=1440
                left=(base+timedelta(minutes=a)).timestamp();right=(base+timedelta(minutes=b)).timestamp()
                if left<=ts<right:return {'allowed':False,'reason':'break','session':None,'until':right}
                if ts>=right:segment+=1
            return {'allowed':True,'reason':'active','session':f'{anchor.isoformat()}:{number}:{segment}'}
    return {'allowed':False,'reason':'off_duty','session':None}
