"""定时总结任务调度器：每分钟扫描 report_schedules，到期任务执行
刷新快照 → AI 总结（链接根文档）→ 邮件通知用户。

设计要点：
- 单一扫描器（interval=60s, max_instances=1）而非逐任务注册 cron：
  任务状态全部在 DB，重启不丢任务、改配置无需重建 job。
- 时区固定 Asia/Shanghai（TIME）；到期判定带追赶窗口：目标时刻之后的
  任意一次扫描都会补跑（例如上一次扫描耗时跨过了整点分钟），再用
  last_run_at >= 目标时刻去重，保证每个触发日只跑一次。
- 先写 last_run_at 占坑再执行，防止扫描重叠导致重复发送。
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler

from agents.summarizer import summarize_doc
from db import supabase
from jobs.feishu_report import (
    get_token,
    parse_wiki_link,
    resolve_doc_id,
    sync_doc_snapshot,
)
from mailer import send_html_mail

TZ = ZoneInfo("Asia/Shanghai")
SCAN_INTERVAL_SECONDS = 60

_scheduler: BackgroundScheduler | None = None


def _now_iso() -> str:
    """@describe: 本机时钟生成 UTC ISO 时间戳（与其他表保持一致）。"""
    return datetime.now(timezone.utc).isoformat()


def _is_due(schedule: dict, now: datetime) -> bool:
    """@describe: 判断任务当前是否到期（Asia/Shanghai 本地时间，含追赶窗口）。"""
    hh, mm = schedule["time"].split(":")
    target = now.replace(hour=int(hh), minute=int(mm),
                         second=0, microsecond=0)
    if now < target:
        return False
    if (schedule["frequency"] == "weekly"
            and now.isoweekday() != schedule["weekday"]):
        return False
    if (schedule["frequency"] == "monthly"
            and now.day != schedule["month_day"]):
        return False
    last = schedule.get("last_run_at")
    if last:
        try:
            if datetime.fromisoformat(last) >= target:
                return False  # 该触发日已跑过
        except ValueError:
            pass
    return True


def _summary_html(summary: dict, when_desc: str) -> str:
    """@describe: 把结构化总结渲染成简单干净的 HTML 邮件正文。"""
    points = "".join(f"<li>{p}</li>" for p in summary.get("key_points", []))
    actions = "".join(f"<li>{p}</li>" for p in summary.get("action_items", []))
    action_html = (
        f'<h3 style="margin:16px 0 8px;">待办 / 行动项</h3><ul>{actions}</ul>'
        if actions else "")
    return f"""<div style="font-family:-apple-system,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;max-width:640px;color:#1f2329;">
  <h2 style="margin:0 0 4px;">📄 {summary.get("title", "文档总结")}</h2>
  <p style="margin:0 0 16px;color:#86909c;font-size:13px;">定时总结任务（{when_desc}）已完成</p>
  <h3 style="margin:0 0 8px;">概述</h3>
  <p style="line-height:1.7;">{summary.get("overview", "")}</p>
  <h3 style="margin:16px 0 8px;">内容要点</h3>
  <ul style="line-height:1.7;">{points}</ul>
  {action_html}
  <p style="margin-top:24px;color:#86909c;font-size:12px;">本邮件由 CodeBench 定时总结任务自动发送</p>
</div>"""


def _when_desc(schedule: dict) -> str:
    """@describe: 任务频率的一句话描述（邮件里展示用）。"""
    freq = schedule["frequency"]
    if freq == "daily":
        return f"每天 {schedule['time']}"
    if freq == "weekly":
        names = "一二三四五六日"
        return f"每周{names[schedule['weekday'] - 1]} {schedule['time']}"
    return f"每月 {schedule['month_day']} 号 {schedule['time']}"


def _run_schedule(schedule: dict) -> None:
    """@describe: 执行单个到期任务：刷新快照 → 总结根文档 → 邮件通知。"""
    sid = schedule["id"]
    try:
        acc = (supabase.table("accounts").select("email")
               .eq("id", schedule["user_id"]).execute().data)
        email = acc[0]["email"] if acc else None
        if not email:
            raise RuntimeError(f"用户 {schedule['user_id']} 无邮箱，无法发送通知")

        token = get_token()
        doc_id = resolve_doc_id(token, parse_wiki_link(schedule["wiki_url"]))
        snap = sync_doc_snapshot(doc_id=doc_id, token=token)
        print(f"[scheduler] schedule={sid} 快照{'跳过（revision 未变）' if snap.get('skipped') else '已刷新'}")

        result = summarize_doc(doc_id, model=schedule["model"])
        summary = result["summary"]
        send_html_mail(
            email,
            f"【定时总结】{summary.get('title', '文档')}（{_when_desc(schedule)}）",
            _summary_html(summary, _when_desc(schedule)),
        )
        print(f"[scheduler] schedule={sid} 总结完成并已发送邮件至 {email}，"
              f"耗时 {result['elapsed_seconds']}s")
    except Exception as e:
        print(f"[scheduler] schedule={sid} 执行失败: {e}")


def scan_and_run() -> None:
    """@describe: 扫描全部启用任务，到期的占坑后依次执行。"""
    now = datetime.now(TZ)
    try:
        rows = (supabase.table("report_schedules").select("*")
                .eq("enabled", True).execute().data) or []
    except Exception as e:
        print(f"[scheduler] 读取任务列表失败: {e}")
        return
    due = [s for s in rows if _is_due(s, now)]
    for schedule in due:
        try:
            supabase.table("report_schedules").update(
                {"last_run_at": _now_iso()}).eq("id", schedule["id"]).execute()
        except Exception as e:
            print(f"[scheduler] schedule={schedule['id']} 占坑失败，跳过: {e}")
            continue
        _run_schedule(schedule)


def start_scheduler() -> None:
    """@describe: 启动每分钟扫描器（幂等，重复调用直接返回）。"""
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = BackgroundScheduler(timezone=str(TZ))
    _scheduler.add_job(
        scan_and_run, "interval", seconds=SCAN_INTERVAL_SECONDS,
        id="report_schedules_scan", max_instances=1, coalesce=True,
        next_run_time=datetime.now(TZ))
    _scheduler.start()
    print(f"[scheduler] 定时总结调度器已启动（每 {SCAN_INTERVAL_SECONDS}s 扫描，时区 {TZ}）")
