# -*- coding: utf-8 -*-
"""FastAPI 入口：Web 界面 + API + 启动采集调度。

启动：python run.py  ->  浏览器访问 http://127.0.0.1:8000
"""
import json
import os
import sys
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import database as db
from . import rules
from . import scanner


# 根据运行方式确定项目目录：源码运行时取项目根目录，打包运行时取 exe 所在目录。
def _base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# 根据运行方式定位前端静态资源目录。
def _static_dir():
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, "app", "static")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


VALID_DIRECTIONS = ("below", "above", "range", "check")
CHECK_METRICS = ("计数平衡", "相机一致性", "缺陷勾稽")


# 校验规则判定类型、严重级别、指标和阈值；非法参数返回 HTTP 400。
def _validate_rule(body):
    if body.direction not in VALID_DIRECTIONS:
        raise HTTPException(400, "direction 必须是 below/above/range/check")
    if body.level not in ("info", "warning", "critical"):
        raise HTTPException(400, "level 必须是 info/warning/critical")
    if body.direction == "check":
        if body.metric not in CHECK_METRICS:
            raise HTTPException(400, "一致性校验的指标必须是：" + "/".join(CHECK_METRICS))
    else:
        if body.metric in CHECK_METRICS:
            raise HTTPException(400, f"指标 {body.metric} 需要选择「一致性校验」判定方式")
        if body.direction == "range" and (body.threshold is None or body.threshold_high is None):
            raise HTTPException(400, "区间判定需要同时提供下限和上限")
        if body.direction != "range" and body.threshold is None:
            raise HTTPException(400, "请提供阈值")

BASE_DIR = _base_dir()
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    CFG = json.load(f)
SCAN_INTERVAL = CFG.get("scan_interval", 60)


@asynccontextmanager
# 应用启动时初始化默认配置并启动采集线程。
async def lifespan(_app):
    db.init_default_machines()
    db.init_default_rules()
    scanner.start_scanners(SCAN_INTERVAL)
    yield


app = FastAPI(title="云盘报表数据监控", lifespan=lifespan)

STATIC_DIR = _static_dir()


@app.get("/")
# 返回监控网页的单页应用入口。
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


# ---------------- 机台 ----------------

class MachineIn(BaseModel):
    """新增机台所需的名称和报表根目录。"""
    name: str
    path: str


class MachineEdit(BaseModel):
    """机台可修改字段；未提供的字段保持原值。"""
    name: str | None = None
    path: str | None = None
    enabled: bool | None = None
    since_days: int | None = None
    clear_since: bool = False  # True: since_days=None 表示"全部"（区分未提供）


@app.get("/api/machines")
# 列出机台配置、在线状态和各机台活动告警数量。
def list_machines():
    rows = db.query("""
        SELECT m.*,
            (SELECT COUNT(*) FROM alerts a WHERE a.machine_id=m.id AND a.active=1) AS alert_cnt
        FROM machines m ORDER BY m.id""")
    for r in rows:
        r["online"] = bool(r["online"])
        r["enabled"] = bool(r["enabled"])
    return rows


@app.post("/api/machines")
# 登记新机台并立即启动扫描；暂不可达的目录会保留并持续重试。
def add_machine(body: MachineIn):
    if not body.name.strip() or not body.path.strip():
        raise HTTPException(400, "机台名称与路径不能为空")
    if db.query_one("SELECT id FROM machines WHERE name=?", (body.name,)):
        raise HTTPException(400, f"机台 {body.name} 已存在")
    path = body.path.strip()
    if not os.path.isabs(path):
        path = os.path.join(BASE_DIR, path)
    # 路径暂不可达也允许登记：网络恢复后扫描线程自动上线
    warn = None if os.path.exists(path) else "路径当前不可达，已登记，网络恢复后自动开始采集"
    mid = db.execute("INSERT INTO machines(name,path,enabled) VALUES(?,?,1)",
                     (body.name.strip(), path))
    scanner.start_machine(mid, SCAN_INTERVAL)
    return {"id": mid, "warning": warn}


@app.put("/api/machines/{mid}")
# 修改机台名称、路径、启停状态或采集时间范围，并按需重启扫描。
# 缩小时间范围时会清理范围外的历史数据。
def edit_machine(mid: int, body: MachineEdit):
    m = db.query_one("SELECT * FROM machines WHERE id=?", (mid,))
    if not m:
        raise HTTPException(404, "机台不存在")
    name = body.name.strip() if body.name else m["name"]
    path = body.path.strip() if body.path else m["path"]
    enabled = m["enabled"]
    if body.enabled is not None:
        enabled = 1 if body.enabled else 0
    if not name or not path:
        raise HTTPException(400, "机台名称与路径不能为空")
    dup = db.query_one("SELECT id FROM machines WHERE name=? AND id<>?", (name, mid))
    if dup:
        raise HTTPException(400, f"机台 {name} 已存在")

    since_days = m["since_days"]
    since_changed = False
    if body.clear_since:
        since_days = None
        since_changed = True
    elif body.since_days is not None:
        if body.since_days < 1:
            raise HTTPException(400, "时间范围至少 1 天")
        since_days = body.since_days
        since_changed = True

    changed = (path != m["path"]) or (enabled != m["enabled"]) or \
              (name != m["name"]) or since_changed
    db.execute("UPDATE machines SET name=?, path=?, enabled=?, since_days=? WHERE id=?",
               (name, path, enabled, since_days, mid))

    if since_changed:
        _drop_out_of_range(mid, since_days)
    if changed:
        scanner.restart_machine(mid, SCAN_INTERVAL)
    return {"ok": True}


# 删除机台采集时间范围外的数据及文件登记。
# 仅当批次最新文件也在范围外时才删除整个批次，避免留下悬空引用。
def _drop_out_of_range(machine_id, since_days):
    import time as _time
    cutoff = None
    if since_days:
        today0 = _time.mktime(_time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        cutoff = today0 - (since_days - 1) * 86400
    if cutoff is None:
        return  # 全部：无需清理
    old_batches = db.query(
        "SELECT batch_id FROM files WHERE machine_id=? AND batch_id IS NOT NULL "
        "GROUP BY batch_id HAVING MAX(mtime) < ?", (machine_id, cutoff))
    for row in old_batches:
        bid = row["batch_id"]
        db.execute("DELETE FROM ng_details WHERE batch_id=?", (bid,))
        db.execute("DELETE FROM measure_stats WHERE batch_id=?", (bid,))
        db.execute("DELETE FROM alerts WHERE batch_id=?", (bid,))
        db.execute("DELETE FROM batches WHERE id=?", (bid,))
    db.execute("DELETE FROM files WHERE machine_id=? AND mtime < ?", (machine_id, cutoff))


# ---------------- 批次与数据 ----------------

@app.get("/api/batches")
# 列出批次，可选按机台筛选，并附加良率和活动告警级别。
def list_batches(machine_id: int | None = None):
    sql = """
        SELECT b.*, m.name AS machine_name,
            (SELECT MAX(CASE a.level WHEN 'critical' THEN 2 WHEN 'warning' THEN 1 ELSE 0 END)
             FROM alerts a WHERE a.batch_id=b.id AND a.active=1) AS alert_rank
        FROM batches b JOIN machines m ON m.id=b.machine_id"""
    params = ()
    if machine_id:
        sql += " WHERE b.machine_id=?"
        params = (machine_id,)
    sql += " ORDER BY b.updated_at DESC"
    rows = db.query(sql, params)
    for r in rows:
        r["yield_pct"] = round(r["ok_count"] / r["total"] * 100, 2) if r["total"] else None
    return rows


@app.get("/api/batches/{batch_id}")
# 返回批次汇总、测量统计、活动告警和最多 500 条 NG 明细。
def batch_detail(batch_id: int):
    batch = db.query_one("""
        SELECT b.*, m.name AS machine_name FROM batches b
        JOIN machines m ON m.id=b.machine_id WHERE b.id=?""", (batch_id,))
    if not batch:
        raise HTTPException(404, "批次不存在")
    batch["yield_pct"] = round(batch["ok_count"] / batch["total"] * 100, 2) if batch["total"] else None
    batch["ng_details"] = db.query(
        "SELECT * FROM ng_details WHERE batch_id=? ORDER BY time LIMIT 500", (batch_id,))
    for n in batch["ng_details"]:
        n["defects"] = json.loads(n["defects"]) if n["defects"] else []
    batch["measure_stats"] = db.query(
        "SELECT metric_name, cnt, min_v, max_v, "
        "ROUND(sum_v/cnt, 6) AS avg_v FROM measure_stats "
        "WHERE batch_id=? ORDER BY metric_name", (batch_id,))
    batch["alerts"] = db.query(
        "SELECT * FROM alerts WHERE batch_id=? AND active=1 ORDER BY level", (batch_id,))
    return batch


# ---------------- 告警 ----------------

@app.get("/api/alerts")
# 查询最近告警，可按机台筛选或只返回活动告警，最多 500 条。
def list_alerts(machine_id: int | None = None, active_only: bool = False):
    sql = """SELECT a.*, m.name AS machine_name, b.category, b.batch_name, r.name AS rule_name
             FROM alerts a JOIN machines m ON m.id=a.machine_id
             JOIN batches b ON b.id=a.batch_id JOIN rules r ON r.id=a.rule_id"""
    conds, params = [], []
    if machine_id:
        conds.append("a.machine_id=?")
        params.append(machine_id)
    if active_only:
        conds.append("a.active=1")
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY a.active DESC, a.updated_at DESC LIMIT 500"
    return db.query(sql, params)


# ---------------- 规则变化后的重判 ----------------
# 原则：不做全量重判。
#   删除/停用规则 -> 仅反激活该规则的告警（一条 UPDATE）
#   新增/修改/启用规则 -> SQL 筛出"受影响批次"（范围 + 指标有数据），
#                         后台线程重判，API 立即返回，前端显示进度。
_rejudge_epoch = 0            # 每次触发 +1，旧线程发现变化自动让位
_rejudge_state = {"running": False, "done": 0, "total": 0}


# 根据规则的适用范围和指标数据，筛出需要重新判定的批次 ID。
def _affected_batch_ids(rule):
    sql = "SELECT b.id FROM batches b WHERE 1=1"
    params = []
    if rule["machine_id"]:
        sql += " AND b.machine_id=?"
        params.append(rule["machine_id"])
    if rule["category"]:
        sql += " AND b.category=?"
        params.append(rule["category"])
    m = rule["metric"]
    if m in ("良率", "NG数"):
        sql += " AND b.total>0"           # 有判定数据的批次
    elif m in CHECK_METRICS:
        sql += " AND EXISTS (SELECT 1 FROM files f WHERE f.batch_id=b.id" \
               " AND f.kind='defect' AND f.status='done')"  # 一致性校验：有缺陷文件的批次
    else:
        sql += " AND EXISTS (SELECT 1 FROM measure_stats ms WHERE ms.batch_id=b.id" \
               " AND ms.metric_name=?)"   # 测量类：含该指标的批次
        params.append(m)
    return [r["id"] for r in db.query(sql, params)]


# 为受影响批次启动后台重判任务；新任务会让旧任务自动退出。
def _rejudge_async(rule):
    global _rejudge_epoch
    _rejudge_epoch += 1
    epoch = _rejudge_epoch
    ids = _affected_batch_ids(rule)
    threading.Thread(target=_rejudge_worker, args=(ids, epoch), daemon=True).start()


# 逐批执行规则重判并更新进度；检测到更新任务时提前退出。
def _rejudge_worker(ids, epoch):
    _rejudge_state.update(running=True, done=0, total=len(ids))
    try:
        for i, bid in enumerate(ids):
            if epoch != _rejudge_epoch:
                return  # 有更新的规则改动接管了重判
            rules.evaluate_batch(bid)
            _rejudge_state["done"] = i + 1
    finally:
        if epoch == _rejudge_epoch:
            _rejudge_state.update(running=False)


# ---------------- 规则 ----------------

class RuleIn(BaseModel):
    """规则配置：指标、判定方式、阈值、适用范围、级别和启用状态。"""
    name: str
    metric: str
    direction: str  # below / above / range / check
    threshold: float | None = None
    threshold_high: float | None = None
    machine_id: int | None = None
    category: str | None = None
    level: str = "warning"  # info / warning / critical
    enabled: bool = True


@app.get("/api/rules")
# 列出所有规则，并补充适用机台名称。
def list_rules():
    rows = db.query("""SELECT r.*, m.name AS machine_name FROM rules r
                       LEFT JOIN machines m ON m.id=r.machine_id ORDER BY r.id""")
    for r in rows:
        r["enabled"] = bool(r["enabled"])
    return rows


@app.get("/api/metrics")
# 返回内置规则指标及数据库中已采集到的测量指标。
def list_metrics():
    return rules.available_metrics()


@app.post("/api/rules")
# 创建规则；启用的新规则会在后台重判可能受影响的历史批次。
def add_rule(body: RuleIn):
    _validate_rule(body)
    rid = db.execute(
        "INSERT INTO rules(name,metric,direction,threshold,threshold_high,machine_id,"
        "category,level,enabled,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (body.name.strip(), body.metric, body.direction, body.threshold,
         body.threshold_high, body.machine_id, body.category or None,
         body.level, 1 if body.enabled else 0, db.now_str()))
    if body.enabled:
        _rejudge_async(body.model_dump())
    return {"id": rid}


@app.put("/api/rules/{rid}")
# 更新规则；启用时后台重判，停用时解除该规则对应的活动告警。
def update_rule(rid: int, body: RuleIn):
    row = db.query_one("SELECT * FROM rules WHERE id=?", (rid,))
    if not row:
        raise HTTPException(404, "规则不存在")
    _validate_rule(body)
    db.execute(
        "UPDATE rules SET name=?,metric=?,direction=?,threshold=?,threshold_high=?,"
        "machine_id=?,category=?,level=?,enabled=? WHERE id=?",
        (body.name.strip(), body.metric, body.direction, body.threshold,
         body.threshold_high, body.machine_id, body.category or None,
         body.level, 1 if body.enabled else 0, rid))
    if body.enabled:
        _rejudge_async(body.model_dump())
    else:
        # 停用：只需解除该规则的活动告警，无需重判
        db.execute("UPDATE alerts SET active=0 WHERE rule_id=?", (rid,))
    return {"ok": True}


@app.delete("/api/rules/{rid}")
# 删除规则及其告警记录，不重判其他规则。
def delete_rule(rid: int):
    # 删除规则：其告警一并删除，其他规则的判定不受影响，无需重判
    db.execute("DELETE FROM alerts WHERE rule_id=?", (rid,))
    db.execute("DELETE FROM rules WHERE id=?", (rid,))
    return {"ok": True}


@app.get("/api/rejudge-status")
# 返回后台历史批次重判任务的运行状态和完成进度。
def rejudge_status():
    return _rejudge_state
