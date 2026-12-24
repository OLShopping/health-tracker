#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
个人健康追踪 Web 应用 - 后端主程序
"""

import os
import json
import sqlite3
import csv
import io
import base64
import uuid
import math
from datetime import datetime, date, timedelta
from pathlib import Path
from flask import Flask, request, jsonify, send_from_directory, send_file
from flask_cors import CORS
from werkzeug.utils import secure_filename

# ── 配置 ──────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
DB_PATH = os.environ.get("DB_PATH", str(BASE_DIR.parent / "data" / "health.db"))
UPLOAD_FOLDER = str(BASE_DIR / "static" / "uploads")
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-key")
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

app = Flask(__name__, static_folder=str(BASE_DIR / "static"), template_folder=str(BASE_DIR / "templates"))
app.config["SECRET_KEY"] = SECRET_KEY
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 16MB
CORS(app)


# ── 数据库初始化 ────────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _sync_medicine_photo_field(conn, med_id):
    """保持 medicines.photo 与 medicine_photos 首张有效图片一致（今日服药页依赖此字段）"""
    rows = conn.execute(
        "SELECT filename FROM medicine_photos WHERE medicine_id=? ORDER BY id",
        (med_id,)
    ).fetchall()
    first = next((r["filename"] for r in rows
                  if os.path.exists(os.path.join(UPLOAD_FOLDER, r["filename"]))), None)
    conn.execute("UPDATE medicines SET photo=? WHERE id=?", (first, med_id))


def init_db():
    with get_db() as conn:
        conn.executescript("""
        -- 药品表
        CREATE TABLE IF NOT EXISTS medicines (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL,
            unit        TEXT DEFAULT '片',
            stock       REAL DEFAULT 0,
            low_stock   REAL DEFAULT 3,
            daily_dose  REAL DEFAULT 1,
            photo       TEXT,
            notes       TEXT,
            created_at  TEXT DEFAULT (datetime('now','localtime')),
            updated_at  TEXT DEFAULT (datetime('now','localtime'))
        );

        -- 服药时段配置表（早/中/晚/自定义）
        CREATE TABLE IF NOT EXISTS dose_schedules (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            medicine_id INTEGER NOT NULL,
            period      TEXT NOT NULL,   -- morning/noon/evening/custom
            label       TEXT NOT NULL,   -- 早/中/晚/自定义名称
            dose        REAL NOT NULL,   -- 剂量（片数）
            enabled     INTEGER DEFAULT 1,
            FOREIGN KEY (medicine_id) REFERENCES medicines(id) ON DELETE CASCADE
        );

        -- 服药记录表
        CREATE TABLE IF NOT EXISTS med_logs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            medicine_id INTEGER NOT NULL,
            schedule_id INTEGER,
            taken_at    TEXT NOT NULL,   -- 实际服药时间 ISO8601
            date        TEXT NOT NULL,   -- YYYY-MM-DD
            period      TEXT,            -- morning/noon/evening/custom
            dose        REAL NOT NULL,
            note        TEXT,
            FOREIGN KEY (medicine_id) REFERENCES medicines(id) ON DELETE CASCADE
        );

        -- 血压心率表
        CREATE TABLE IF NOT EXISTS bp_records (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            measured_at TEXT NOT NULL,
            date        TEXT NOT NULL,
            systolic    INTEGER NOT NULL,   -- 收缩压
            diastolic   INTEGER NOT NULL,   -- 舒张压
            pulse       INTEGER,            -- 心率
            note        TEXT
        );

        -- 大便记录表
        CREATE TABLE IF NOT EXISTS bowel_records (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at TEXT NOT NULL,
            date        TEXT NOT NULL,
            shape       INTEGER,
            note        TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_med_logs_date ON med_logs(date);
        CREATE INDEX IF NOT EXISTS idx_med_logs_medicine ON med_logs(medicine_id);
        CREATE INDEX IF NOT EXISTS idx_bp_date ON bp_records(date);
        CREATE INDEX IF NOT EXISTS idx_bowel_date ON bowel_records(date);
        """)
        # 迁移：为已有数据库添加 shape 列（忽略报错）
        try:
            conn.execute("ALTER TABLE bowel_records ADD COLUMN shape INTEGER")
        except sqlite3.OperationalError:
            pass  # 列已存在
        # v2.9 迁移：medicines 表新增包装信息字段（每盒/瓶数量、包装单位）
        try:
            conn.execute("ALTER TABLE medicines ADD COLUMN per_pack REAL")
        except sqlite3.OperationalError:
            pass  # 列已存在
        try:
            conn.execute("ALTER TABLE medicines ADD COLUMN pack_unit TEXT DEFAULT '盒'")
        except sqlite3.OperationalError:
            pass  # 列已存在
        # v2.9.4 迁移：照片独立表（每药最多 3 张），旧单 photo 字段值搬入
        conn.execute("""
            CREATE TABLE IF NOT EXISTS medicine_photos (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                medicine_id INTEGER NOT NULL,
                filename    TEXT NOT NULL,
                created_at  TEXT DEFAULT (datetime('now','localtime')),
                FOREIGN KEY (medicine_id) REFERENCES medicines(id) ON DELETE CASCADE
            )
        """)
        # v3.0.6 迁移：先清理多次部署累积的重复记录，再建 (medicine_id, filename)
        # 唯一索引——之后 INSERT OR IGNORE 才真正防重（v3.0~v3.0.5 期间无唯一约束，
        # 每次部署重建容器都重复插入 medicines.photo 字段的值，导致照片重复显示）
        conn.execute(
            "DELETE FROM medicine_photos WHERE id NOT IN "
            "(SELECT MIN(id) FROM medicine_photos GROUP BY medicine_id, filename)"
        )
        try:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_mp_med_file "
                "ON medicine_photos(medicine_id, filename)"
            )
        except sqlite3.OperationalError:
            pass  # 索引已存在或数据冲突
        old_photos = conn.execute("SELECT id, photo FROM medicines WHERE photo IS NOT NULL AND photo != ''").fetchall()
        for row in old_photos:
            # 仅当文件真实存在才迁移，避免显示裂图
            if os.path.exists(os.path.join(UPLOAD_FOLDER, row["photo"])):
                conn.execute(
                    "INSERT OR IGNORE INTO medicine_photos (medicine_id, filename) VALUES (?, ?)",
                    (row["id"], row["photo"])
                )
        # v3.0-20261223 迁移：复诊提醒与复诊记录（planned=待复诊提醒，done=已完成记录）
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS clinic_visits (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                visit_date      TEXT NOT NULL,   -- YYYY-MM-DD 复诊/预约日期
                status          TEXT NOT NULL DEFAULT 'planned',  -- planned / done
                hospital        TEXT,
                department      TEXT,
                doctor          TEXT,
                condition_note  TEXT,            -- 病情 / 诊断
                med_change      TEXT,            -- 用药调整（仅文字记录，不联动改药品配置）
                advice          TEXT,            -- 医嘱与备注
                notice_note     TEXT,            -- 复诊注意事项（今日页提示条滚动展示）
                next_visit_date TEXT,            -- 下次复诊日期（done 记录填写后自动生成提醒）
                remind_days     INTEGER DEFAULT 3,
                created_at      TEXT DEFAULT (datetime('now','localtime')),
                updated_at      TEXT DEFAULT (datetime('now','localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_clinic_visits_date ON clinic_visits(visit_date);
            CREATE INDEX IF NOT EXISTS idx_clinic_visits_status ON clinic_visits(status);
        """)
        # v3.0.1-20261223 迁移：复诊注意事项字段
        try:
            conn.execute("ALTER TABLE clinic_visits ADD COLUMN notice_note TEXT")
        except sqlite3.OperationalError:
            pass  # 列已存在
        # v3.0.8-20261224 迁移：待复诊提醒记录来源复诊记录 id，便于精确清理孤儿提醒
        try:
            conn.execute("ALTER TABLE clinic_visits ADD COLUMN source_visit_id INTEGER")
        except sqlite3.OperationalError:
            pass  # 列已存在
        # 回填旧版已生成的提醒与对应 done 记录的关联（手工新建提醒仍保持 NULL）
        conn.execute(
            "UPDATE clinic_visits SET source_visit_id = ("
            "  SELECT d.id FROM clinic_visits d WHERE d.status='done' "
            "  AND d.next_visit_date=clinic_visits.visit_date "
            "  ORDER BY d.id DESC LIMIT 1) "
            "WHERE status='planned' AND source_visit_id IS NULL "
            "AND EXISTS (SELECT 1 FROM clinic_visits d WHERE d.status='done' "
            "  AND d.next_visit_date=clinic_visits.visit_date)"
        )
        # v3.0.4-20261223 修复：清理失效的旧 medicines.photo，同步为多图表首张有效图片
        for row in conn.execute("SELECT id FROM medicines").fetchall():
            _sync_medicine_photo_field(conn, row["id"])
    print(f"[DB] 数据库初始化完成: {DB_PATH}")


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


# ── 工具函数 ────────────────────────────────────────────────────────────
def row_to_dict(row):
    return dict(row) if row else None


def rows_to_list(rows):
    return [dict(r) for r in rows]


# ── 健康检查 ────────────────────────────────────────────────────────────
@app.route("/api/health")
def api_health():
    return jsonify({"status": "ok", "time": datetime.now().isoformat()})


# ═══════════════════════════════════════════════════════════════════════
# 药品管理 API
# ═══════════════════════════════════════════════════════════════════════

@app.route("/api/medicines", methods=["GET"])
def get_medicines():
    with get_db() as conn:
        meds = rows_to_list(conn.execute("SELECT * FROM medicines ORDER BY id").fetchall())
        # 附上每药的照片列表（v2.9.4 多图）
        photos = rows_to_list(conn.execute(
            "SELECT medicine_id, filename FROM medicine_photos ORDER BY id"
        ).fetchall())
        photo_map = {}
        for p in photos:
            photo_map.setdefault(p["medicine_id"], []).append(p["filename"])
        for m in meds:
            valid_photos = [p for p in photo_map.get(m["id"], [])
                            if os.path.exists(os.path.join(UPLOAD_FOLDER, p))]
            m["photos"] = valid_photos
            m["photo"] = valid_photos[0] if valid_photos else None
            # 计算剩余天数
            daily = m.get("daily_dose") or 0
            if daily > 0:
                m["days_left"] = round(m["stock"] / daily, 1)
            else:
                m["days_left"] = 999
            # 获取时段配置
            m["schedules"] = rows_to_list(
                conn.execute("SELECT * FROM dose_schedules WHERE medicine_id=? AND enabled=1 ORDER BY id", (m["id"],)).fetchall()
            )
    return jsonify(meds)


@app.route("/api/medicines", methods=["POST"])
def add_medicine():
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "药品名称不能为空"}), 400

    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO medicines (name, unit, stock, low_stock, daily_dose, notes, per_pack, pack_unit) VALUES (?,?,?,?,?,?,?,?)",
            (name, data.get("unit", "片"), data.get("stock", 0),
             data.get("low_stock", 3), data.get("daily_dose", 1), data.get("notes", ""),
             data.get("per_pack"), data.get("pack_unit", "盒"))
        )
        med_id = cur.lastrowid

        # 插入默认时段
        schedules = data.get("schedules", [])
        for s in schedules:
            conn.execute(
                "INSERT INTO dose_schedules (medicine_id, period, label, dose, enabled) VALUES (?,?,?,?,?)",
                (med_id, s["period"], s["label"], s["dose"], s.get("enabled", 1))
            )
    return jsonify({"id": med_id, "message": "添加成功"}), 201


@app.route("/api/medicines/<int:med_id>", methods=["PUT"])
def update_medicine(med_id):
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "药品名称不能为空"}), 400
    with get_db() as conn:
        conn.execute(
            """UPDATE medicines SET name=?, unit=?, stock=?, low_stock=?, daily_dose=?, notes=?,
               per_pack=?, pack_unit=?, updated_at=datetime('now','localtime') WHERE id=?""",
            (name, data.get("unit", "片"), data.get("stock", 0),
             data.get("low_stock", 3), data.get("daily_dose", 1),
             data.get("notes", ""), data.get("per_pack"), data.get("pack_unit", "盒"), med_id)
        )
        # 更新时段
        if "schedules" in data:
            conn.execute("DELETE FROM dose_schedules WHERE medicine_id=?", (med_id,))
            for s in data["schedules"]:
                conn.execute(
                    "INSERT INTO dose_schedules (medicine_id, period, label, dose, enabled) VALUES (?,?,?,?,?)",
                    (med_id, s["period"], s["label"], s["dose"], s.get("enabled", 1))
                )
    return jsonify({"message": "更新成功"})


@app.route("/api/medicines/<int:med_id>", methods=["DELETE"])
def delete_medicine(med_id):
    with get_db() as conn:
        conn.execute("DELETE FROM medicines WHERE id=?", (med_id,))
        # 级联删除照片记录，并清理照片文件
        photo_rows = conn.execute(
            "SELECT filename FROM medicine_photos WHERE medicine_id=?", (med_id,)
        ).fetchall()
    for row in photo_rows:
        try:
            os.remove(os.path.join(UPLOAD_FOLDER, row["filename"]))
        except (FileNotFoundError, OSError):
            pass
    return jsonify({"message": "删除成功"})


@app.route("/api/medicines/<int:med_id>/photos", methods=["GET"])
def list_medicine_photos(med_id):
    """列出某药品的照片（最多 3 张）"""
    with get_db() as conn:
        rows = rows_to_list(conn.execute(
            "SELECT filename FROM medicine_photos WHERE medicine_id=? ORDER BY id",
            (med_id,)
        ).fetchall())
    return jsonify({"photos": [r["filename"] for r in rows]})


@app.route("/api/medicines/<int:med_id>/photos", methods=["POST"])
def upload_medicine_photo(med_id):
    """上传药品照片（每药最多 3 张，第 4 张拒绝）"""
    if "photo" not in request.files:
        return jsonify({"error": "未上传文件"}), 400
    f = request.files["photo"]
    if f.filename == "" or not allowed_file(f.filename):
        return jsonify({"error": "不支持的文件格式"}), 400

    with get_db() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) as c FROM medicine_photos WHERE medicine_id=?",
            (med_id,)
        ).fetchone()["c"]
        if cnt >= 3:
            return jsonify({"error": "该药品已有 3 张照片，请先删除一张再上传"}), 400

        ext = f.filename.rsplit(".", 1)[1].lower()
        filename = f"med_{med_id}_{uuid.uuid4().hex[:8]}.{ext}"
        save_path = os.path.join(UPLOAD_FOLDER, filename)
        f.save(save_path)
        conn.execute(
            "INSERT INTO medicine_photos (medicine_id, filename) VALUES (?, ?)",
            (med_id, filename)
        )
        _sync_medicine_photo_field(conn, med_id)
    return jsonify({"photo": filename, "url": f"/static/uploads/{filename}"}), 201


@app.route("/api/medicines/<int:med_id>/photos/<path:filename>", methods=["DELETE"])
def delete_medicine_photo(med_id, filename):
    """删除单张药品照片（文件+记录）"""
    # 防路径穿越：只允许 uploads 目录内的文件名
    safe = os.path.basename(filename)
    if safe != filename:
        return jsonify({"error": "非法文件名"}), 400
    with get_db() as conn:
        row = conn.execute(
            "SELECT filename FROM medicine_photos WHERE medicine_id=? AND filename=?",
            (med_id, safe)
        ).fetchone()
        if not row:
            return jsonify({"error": "照片不存在"}), 404
        conn.execute(
            "DELETE FROM medicine_photos WHERE medicine_id=? AND filename=?",
            (med_id, safe)
        )
        # 先删文件再同步首图，避免把即将删除的文件选为首图
        try:
            os.remove(os.path.join(UPLOAD_FOLDER, safe))
        except FileNotFoundError:
            pass
        _sync_medicine_photo_field(conn, med_id)
    return jsonify({"message": "已删除"})


@app.route("/api/medicines/<int:med_id>/stock", methods=["POST"])
def adjust_stock(med_id):
    """补充/调整库存"""
    data = request.get_json()
    amount = data.get("amount", 0)
    with get_db() as conn:
        conn.execute("UPDATE medicines SET stock=stock+?, updated_at=datetime('now','localtime') WHERE id=?",
                     (amount, med_id))
        row = conn.execute("SELECT stock FROM medicines WHERE id=?", (med_id,)).fetchone()
    return jsonify({"stock": row["stock"] if row else 0})


RX_TARGET_DAYS = 35  # v3.1：库存算药量基准 35 天，宁可多一点不要少


@app.route("/api/rx-plan", methods=["GET"])
def get_rx_plan():
    """库存算药量：纯按当前库存与每日用量，以 35 天量为基准给出建议开几盒（与复诊排期无关）"""
    with get_db() as conn:
        meds = rows_to_list(conn.execute(
            "SELECT id, name, unit, stock, per_pack, pack_unit FROM medicines ORDER BY id"
        ).fetchall())
        # 每日用量 = 启用时段剂量之和（停用药品自动为 0）
        daily = {}
        for row in conn.execute(
            "SELECT medicine_id, SUM(dose) as total FROM dose_schedules WHERE enabled=1 GROUP BY medicine_id"
        ).fetchall():
            daily[row["medicine_id"]] = row["total"] or 0

    today = date.today()
    meds_out, pending, enough = [], [], []
    for m in meds:
        per_day = daily.get(m["id"], 0)
        if per_day <= 0:
            continue  # 停用药品不计入
        stock = m["stock"] or 0
        need = per_day * RX_TARGET_DAYS
        gap = max(0, need - stock)
        base = {
            "id": m["id"], "name": m["name"], "unit": m["unit"],
            "per_day": per_day, "stock": stock,
            "days_left": round(stock / per_day, 1),
            "exhaust_date": (today + timedelta(days=int(stock // per_day))).isoformat(),
            "need": round(need, 4), "gap": round(gap, 4),
            "per_pack": m["per_pack"], "pack_unit": m["pack_unit"] or "盒",
        }
        if gap <= 0:
            enough.append(base)
            continue
        if not m["per_pack"] or m["per_pack"] <= 0:
            pending.append(base)
            continue
        packs = math.ceil(round(gap / m["per_pack"], 6))
        after = stock + packs * m["per_pack"]
        base.update({
            "packs": packs, "extra": round(packs * m["per_pack"] - gap, 4),
            "days_after": round(after / per_day, 1),
            "end_date": (today + timedelta(days=int(after // per_day))).isoformat(),
        })
        meds_out.append(base)
    return jsonify({"target_days": RX_TARGET_DAYS, "date": today.isoformat(),
                    "meds": meds_out, "pending_fill": pending, "enough": enough})


# ═══════════════════════════════════════════════════════════════════════
# 服药记录 API
# ═══════════════════════════════════════════════════════════════════════

@app.route("/api/med-logs", methods=["GET"])
def get_med_logs():
    date_str = request.args.get("date", date.today().isoformat())
    med_id = request.args.get("medicine_id")
    with get_db() as conn:
        if med_id:
            logs = rows_to_list(conn.execute(
                "SELECT l.*, m.name as med_name, m.unit FROM med_logs l JOIN medicines m ON l.medicine_id=m.id WHERE l.date=? AND l.medicine_id=? ORDER BY l.taken_at",
                (date_str, med_id)).fetchall())
        else:
            logs = rows_to_list(conn.execute(
                "SELECT l.*, m.name as med_name, m.unit FROM med_logs l JOIN medicines m ON l.medicine_id=m.id WHERE l.date=? ORDER BY l.taken_at",
                (date_str,)).fetchall())
    return jsonify(logs)


@app.route("/api/med-logs", methods=["POST"])
def add_med_log():
    data = request.get_json()
    med_id = data.get("medicine_id")
    dose = data.get("dose", 1)
    period = data.get("period", "")
    taken_at = data.get("taken_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    date_str = taken_at[:10]

    with get_db() as conn:
        med = conn.execute("SELECT * FROM medicines WHERE id=?", (med_id,)).fetchone()
        if not med:
            return jsonify({"error": "药品不存在"}), 404

        conn.execute(
            "INSERT INTO med_logs (medicine_id, schedule_id, taken_at, date, period, dose, note) VALUES (?,?,?,?,?,?,?)",
            (med_id, data.get("schedule_id"), taken_at, date_str, period, dose, data.get("note", ""))
        )
        # 自动扣减库存
        conn.execute("UPDATE medicines SET stock=MAX(0,stock-?), updated_at=datetime('now','localtime') WHERE id=?",
                     (dose, med_id))

    return jsonify({"message": "记录成功"}), 201


@app.route("/api/med-logs/<int:log_id>", methods=["PUT"])
def update_med_log(log_id):
    """编辑服药记录，并按旧值恢复、新值扣减同步库存差额"""
    data = request.get_json() or {}
    med_id = data.get("medicine_id")
    try:
        dose = float(data.get("dose", 1))
    except (TypeError, ValueError):
        return jsonify({"error": "dose 格式不正确"}), 400
    if dose < 0:
        return jsonify({"error": "dose 不能为负数"}), 400
    taken_at = data.get("taken_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with get_db() as conn:
        log = conn.execute("SELECT * FROM med_logs WHERE id=?", (log_id,)).fetchone()
        if not log:
            return jsonify({"error": "记录不存在"}), 404
        med = conn.execute("SELECT id FROM medicines WHERE id=?", (med_id,)).fetchone()
        if not med:
            return jsonify({"error": "药品不存在"}), 404
        # 先按原记录恢复库存，再按新记录扣减；更换药品时分别作用于旧药与新药
        conn.execute(
            "UPDATE medicines SET stock=stock+?, updated_at=datetime('now','localtime') WHERE id=?",
            (log["dose"], log["medicine_id"])
        )
        conn.execute(
            "UPDATE medicines SET stock=MAX(0,stock-?), updated_at=datetime('now','localtime') WHERE id=?",
            (dose, med_id)
        )
        conn.execute(
            """UPDATE med_logs SET medicine_id=?, schedule_id=?, taken_at=?, date=?,
               period=?, dose=?, note=? WHERE id=?""",
            (med_id, data.get("schedule_id"), taken_at, taken_at[:10],
             data.get("period", ""), dose, data.get("note", ""), log_id)
        )
    return jsonify({"message": "更新成功"})


@app.route("/api/med-logs/<int:log_id>", methods=["DELETE"])
def delete_med_log(log_id):
    with get_db() as conn:
        log = conn.execute("SELECT * FROM med_logs WHERE id=?", (log_id,)).fetchone()
        if log:
            # 恢复库存
            conn.execute("UPDATE medicines SET stock=stock+?, updated_at=datetime('now','localtime') WHERE id=?",
                         (log["dose"], log["medicine_id"]))
            conn.execute("DELETE FROM med_logs WHERE id=?", (log_id,))
    return jsonify({"message": "删除成功"})


@app.route("/api/med-calendar", methods=["GET"])
def get_med_calendar():
    """获取某月的服药日历数据"""
    year = int(request.args.get("year", date.today().year))
    month = int(request.args.get("month", date.today().month))

    # 当月第一天到最后一天
    first_day = date(year, month, 1)
    if month == 12:
        last_day = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last_day = date(year, month + 1, 1) - timedelta(days=1)

    with get_db() as conn:
        # 获取所有药品的时段计划（用于判断是否漏服）
        all_meds = rows_to_list(conn.execute(
            "SELECT m.id, m.name, ds.period, ds.label FROM medicines m JOIN dose_schedules ds ON m.id=ds.medicine_id WHERE ds.enabled=1"
        ).fetchall())

        # 获取当月服药记录（按日期和药品汇总）
        logs = rows_to_list(conn.execute(
            "SELECT date, medicine_id, period, COUNT(*) as cnt FROM med_logs WHERE date>=? AND date<=? GROUP BY date, medicine_id, period",
            (first_day.isoformat(), last_day.isoformat())
        ).fetchall())

    # 按日期汇总
    log_map = {}
    for log in logs:
        d = log["date"]
        if d not in log_map:
            log_map[d] = {}
        key = f"{log['medicine_id']}_{log['period']}"
        log_map[d][key] = log["cnt"]

    # 构建每日状态
    calendar = {}
    cur_day = first_day
    today = date.today()
    while cur_day <= last_day:
        d = cur_day.isoformat()
        if cur_day > today:
            calendar[d] = "future"
        elif d in log_map:
            # 检查是否有漏服
            taken_keys = set(log_map[d].keys())
            expected_keys = set(f"{m['id']}_{m['period']}" for m in all_meds)
            if expected_keys and expected_keys.issubset(taken_keys):
                calendar[d] = "full"
            elif taken_keys:
                calendar[d] = "partial"
            else:
                calendar[d] = "missed"
        else:
            calendar[d] = "missed" if cur_day < today else "future"
        cur_day += timedelta(days=1)

    return jsonify({"calendar": calendar, "year": year, "month": month})


@app.route("/api/med-day-detail", methods=["GET"])
def get_med_day_detail():
    """获取某天的服药详情"""
    date_str = request.args.get("date", date.today().isoformat())
    with get_db() as conn:
        logs = rows_to_list(conn.execute(
            """SELECT l.*, m.name as med_name, m.unit 
               FROM med_logs l JOIN medicines m ON l.medicine_id=m.id 
               WHERE l.date=? ORDER BY l.taken_at""",
            (date_str,)).fetchall())
        # 获取当天应服药计划
        schedules = rows_to_list(conn.execute(
            "SELECT m.id as medicine_id, m.name, ds.period, ds.label, ds.dose FROM medicines m JOIN dose_schedules ds ON m.id=ds.medicine_id WHERE ds.enabled=1"
        ).fetchall())
    return jsonify({"logs": logs, "schedules": schedules, "date": date_str})


# ═══════════════════════════════════════════════════════════════════════
# 血压心率 API
# ═══════════════════════════════════════════════════════════════════════

@app.route("/api/bp", methods=["GET"])
def get_bp():
    days = int(request.args.get("days", 30))
    since = (date.today() - timedelta(days=days)).isoformat()
    with get_db() as conn:
        records = rows_to_list(conn.execute(
            "SELECT * FROM bp_records WHERE date>=? ORDER BY measured_at DESC",
            (since,)).fetchall())
    return jsonify(records)


@app.route("/api/bp", methods=["POST"])
def add_bp():
    data = request.get_json()
    measured_at = data.get("measured_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    with get_db() as conn:
        conn.execute(
            "INSERT INTO bp_records (measured_at, date, systolic, diastolic, pulse, note) VALUES (?,?,?,?,?,?)",
            (measured_at, measured_at[:10], data["systolic"], data["diastolic"],
             data.get("pulse"), data.get("note", ""))
        )
    return jsonify({"message": "记录成功"}), 201


@app.route("/api/bp/<int:rec_id>", methods=["DELETE"])
def delete_bp(rec_id):
    with get_db() as conn:
        conn.execute("DELETE FROM bp_records WHERE id=?", (rec_id,))
    return jsonify({"message": "删除成功"})


# ═══════════════════════════════════════════════════════════════════════
# 大便记录 API
# ═══════════════════════════════════════════════════════════════════════

@app.route("/api/bowel", methods=["GET"])
def get_bowel():
    limit = int(request.args.get("limit", 30))
    with get_db() as conn:
        records = rows_to_list(conn.execute(
            "SELECT * FROM bowel_records ORDER BY recorded_at DESC LIMIT ?", (limit,)).fetchall())
    return jsonify(records)


@app.route("/api/bowel", methods=["POST"])
def add_bowel():
    data = request.get_json() or {}
    recorded_at = data.get("recorded_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    shape = data.get("shape")  # 布里斯托分型 1-7
    with get_db() as conn:
        conn.execute(
            "INSERT INTO bowel_records (recorded_at, date, shape, note) VALUES (?,?,?,?)",
            (recorded_at, recorded_at[:10], shape, data.get("note", ""))
        )
    return jsonify({"message": "记录成功"}), 201


@app.route("/api/bowel/<int:rec_id>", methods=["PUT"])
def update_bowel(rec_id):
    data = request.get_json()
    recorded_at = data.get("recorded_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    with get_db() as conn:
        conn.execute(
            "UPDATE bowel_records SET recorded_at=?, date=?, shape=?, note=? WHERE id=?",
            (recorded_at, recorded_at[:10], data.get("shape"), data.get("note", ""), rec_id)
        )
    return jsonify({"message": "更新成功"})


@app.route("/api/bowel/<int:rec_id>", methods=["DELETE"])
def delete_bowel(rec_id):
    with get_db() as conn:
        conn.execute("DELETE FROM bowel_records WHERE id=?", (rec_id,))
    return jsonify({"message": "删除成功"})


@app.route("/api/bowel/stats", methods=["GET"])
def bowel_stats():
    with get_db() as conn:
        records = rows_to_list(conn.execute(
            "SELECT * FROM bowel_records ORDER BY recorded_at DESC LIMIT 100").fetchall())

    if not records:
        return jsonify({"last": None, "hours_since": None, "avg_interval_hours": None, "count": 0})

    last_time = datetime.strptime(records[0]["recorded_at"], "%Y-%m-%d %H:%M:%S")
    hours_since = round((datetime.now() - last_time).total_seconds() / 3600, 1)

    # 计算平均间隔
    intervals = []
    for i in range(len(records) - 1):
        t1 = datetime.strptime(records[i]["recorded_at"], "%Y-%m-%d %H:%M:%S")
        t2 = datetime.strptime(records[i + 1]["recorded_at"], "%Y-%m-%d %H:%M:%S")
        intervals.append((t1 - t2).total_seconds() / 3600)

    avg = round(sum(intervals) / len(intervals), 1) if intervals else None

    return jsonify({
        "last": records[0]["recorded_at"],
        "hours_since": hours_since,
        "avg_interval_hours": avg,
        "count": len(records)
    })


# ═══════════════════════════════════════════════════════════════════════
# 复诊提醒与复诊记录 API（v3.0-20261223）
# ═══════════════════════════════════════════════════════════════════════

VISIT_TEXT_FIELDS = ("hospital", "department", "doctor", "condition_note", "med_change", "advice", "notice_note")


def _sync_next_reminder(conn, next_visit_date, remind_days, notice_note=None, source_visit_id=None):
    """复诊记录填写下次复诊日期时，自动创建或更新对应待复诊提醒（按日期去重）"""
    existing = conn.execute(
        "SELECT id FROM clinic_visits WHERE status='planned' AND visit_date=?",
        (next_visit_date,)
    ).fetchone()
    if existing:
        # 已有提醒（可能为用户手工创建）不改写来源，避免误关联后被清理
        conn.execute(
            "UPDATE clinic_visits SET remind_days=?, notice_note=COALESCE(?, notice_note), "
            "updated_at=datetime('now','localtime') WHERE id=?",
            (remind_days, notice_note, existing["id"])
        )
    else:
        conn.execute(
            "INSERT INTO clinic_visits (visit_date, status, remind_days, notice_note, source_visit_id) "
            "VALUES (?, 'planned', ?, ?, ?)",
            (next_visit_date, remind_days, notice_note, source_visit_id)
        )


def _parse_visit_payload(data, require_date=False):
    """校验并规范化复诊接口入参，返回 (payload, error_msg)"""
    payload = {}
    visit_date = (data.get("visit_date") or "").strip()
    if require_date or visit_date:
        try:
            date.fromisoformat(visit_date)
        except ValueError:
            return None, "visit_date 格式应为 YYYY-MM-DD"
        payload["visit_date"] = visit_date

    status = data.get("status")
    if status is not None:
        if status not in ("planned", "done"):
            return None, "status 应为 planned 或 done"
        payload["status"] = status

    next_date = (data.get("next_visit_date") or "").strip() or None
    if next_date:
        try:
            date.fromisoformat(next_date)
        except ValueError:
            return None, "next_visit_date 格式应为 YYYY-MM-DD"
    payload["next_visit_date"] = next_date

    try:
        payload["remind_days"] = max(0, min(365, int(data.get("remind_days", 3))))
    except (TypeError, ValueError):
        payload["remind_days"] = 3

    for key in VISIT_TEXT_FIELDS:
        if key in data:
            payload[key] = (data.get(key) or "").strip() or None
    return payload, None


@app.route("/api/clinic-visits", methods=["GET"])
def get_clinic_visits():
    """复诊提醒与历史记录；next_reminder 取最近一次待复诊（优先未来，否则最近过期）"""
    status = request.args.get("status")
    with get_db() as conn:
        if status in ("planned", "done"):
            rows = conn.execute(
                "SELECT * FROM clinic_visits WHERE status=? ORDER BY visit_date DESC, id DESC",
                (status,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM clinic_visits ORDER BY visit_date DESC, id DESC"
            ).fetchall()
        today = date.today().isoformat()
        upcoming = conn.execute(
            "SELECT * FROM clinic_visits WHERE status='planned' AND visit_date>=? "
            "ORDER BY visit_date ASC LIMIT 1", (today,)
        ).fetchone()
        if not upcoming:
            upcoming = conn.execute(
                "SELECT * FROM clinic_visits WHERE status='planned' "
                "ORDER BY visit_date DESC LIMIT 1"
            ).fetchone()
    return jsonify({"visits": rows_to_list(rows), "next_reminder": row_to_dict(upcoming)})


@app.route("/api/clinic-visits", methods=["POST"])
def create_clinic_visit():
    """新增待复诊提醒或复诊记录；done 记录填 next_visit_date 时自动生成提醒"""
    data = request.get_json() or {}
    payload, err = _parse_visit_payload(data, require_date=True)
    if err:
        return jsonify({"error": err}), 400
    status = payload.get("status", "planned")
    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO clinic_visits
               (visit_date, status, hospital, department, doctor, condition_note,
                med_change, advice, notice_note, next_visit_date, remind_days)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (payload["visit_date"], status,
             payload.get("hospital"), payload.get("department"), payload.get("doctor"),
             payload.get("condition_note"), payload.get("med_change"), payload.get("advice"),
             payload.get("notice_note"),
             payload.get("next_visit_date") if status == "done" else None,
             payload["remind_days"])
        )
        visit_id = cur.lastrowid
        if status == "done" and payload.get("next_visit_date"):
            _sync_next_reminder(conn, payload["next_visit_date"], payload["remind_days"],
                                payload.get("notice_note"), source_visit_id=visit_id)
        row = conn.execute("SELECT * FROM clinic_visits WHERE id=?", (visit_id,)).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route("/api/clinic-visits/<int:visit_id>", methods=["PUT"])
def update_clinic_visit(visit_id):
    """编辑复诊提醒或记录"""
    with get_db() as conn:
        existing = conn.execute("SELECT * FROM clinic_visits WHERE id=?", (visit_id,)).fetchone()
        if not existing:
            return jsonify({"error": "记录不存在"}), 404
        data = request.get_json() or {}
        payload, err = _parse_visit_payload(data)
        if err:
            return jsonify({"error": err}), 400
        merged = dict(existing)
        merged.update(payload)
        conn.execute(
            """UPDATE clinic_visits SET
               visit_date=?, status=?, hospital=?, department=?, doctor=?,
               condition_note=?, med_change=?, advice=?, notice_note=?, next_visit_date=?,
               remind_days=?, updated_at=datetime('now','localtime')
               WHERE id=?""",
            (merged["visit_date"], merged["status"], merged["hospital"], merged["department"],
             merged["doctor"], merged["condition_note"], merged["med_change"], merged["advice"],
             merged.get("notice_note"), merged["next_visit_date"], merged["remind_days"], visit_id)
        )
        # v3.0.8 修复：仅清理由本条记录生成的旧提醒，不按日期广删手工创建的提醒
        if existing["next_visit_date"] and existing["next_visit_date"] != merged["next_visit_date"]:
            conn.execute(
                "DELETE FROM clinic_visits WHERE status='planned' AND source_visit_id=? AND visit_date=?",
                (visit_id, existing["next_visit_date"])
            )
        if merged["status"] == "done" and merged["next_visit_date"]:
            _sync_next_reminder(conn, merged["next_visit_date"], merged["remind_days"],
                                merged.get("notice_note"), source_visit_id=visit_id)
        row = conn.execute("SELECT * FROM clinic_visits WHERE id=?", (visit_id,)).fetchone()
    return jsonify(row_to_dict(row))


@app.route("/api/clinic-visits/<int:visit_id>", methods=["DELETE"])
def delete_clinic_visit(visit_id):
    """删除复诊提醒或记录"""
    with get_db() as conn:
        cur = conn.execute("DELETE FROM clinic_visits WHERE id=?", (visit_id,))
        if cur.rowcount == 0:
            return jsonify({"error": "记录不存在"}), 404
    return jsonify({"message": "已删除"})


# ═══════════════════════════════════════════════════════════════════════
# 数据备份与恢复
# ═══════════════════════════════════════════════════════════════════════

@app.route("/api/backup/json", methods=["GET"])
def backup_json():
    """完整 JSON 备份"""
    with get_db() as conn:
        data = {
            "backup_time": datetime.now().isoformat(),
            "version": "1.0",
            "medicines": rows_to_list(conn.execute("SELECT * FROM medicines").fetchall()),
            "dose_schedules": rows_to_list(conn.execute("SELECT * FROM dose_schedules").fetchall()),
            "med_logs": rows_to_list(conn.execute("SELECT * FROM med_logs").fetchall()),
            "bp_records": rows_to_list(conn.execute("SELECT * FROM bp_records").fetchall()),
            "bowel_records": rows_to_list(conn.execute("SELECT * FROM bowel_records").fetchall()),
            "medicine_photos": rows_to_list(conn.execute("SELECT * FROM medicine_photos").fetchall()),
            "clinic_visits": rows_to_list(conn.execute("SELECT * FROM clinic_visits").fetchall()),
        }

    buf = io.BytesIO(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
    buf.seek(0)
    fname = f"health_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    return send_file(buf, mimetype="application/json",
                     as_attachment=True, download_name=fname)


@app.route("/api/backup/csv", methods=["GET"])
def backup_csv():
    """CSV 导出（血压数据）"""
    table = request.args.get("table", "bp_records")
    allowed = {"bp_records", "med_logs", "bowel_records", "medicines",
               "dose_schedules", "medicine_photos", "clinic_visits"}
    if table not in allowed:
        return jsonify({"error": "不支持的表"}), 400

    with get_db() as conn:
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        if not rows:
            return jsonify({"error": "无数据"}), 404
        keys = rows[0].keys()

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=keys)
    writer.writeheader()
    for r in rows:
        writer.writerow(dict(r))

    buf.seek(0)
    fname = f"{table}_{datetime.now().strftime('%Y%m%d')}.csv"
    return send_file(io.BytesIO(buf.getvalue().encode("utf-8-sig")),
                     mimetype="text/csv", as_attachment=True, download_name=fname)


@app.route("/api/restore", methods=["POST"])
def restore_json():
    """从 JSON 恢复数据"""
    if "file" not in request.files:
        return jsonify({"error": "未上传文件"}), 400

    f = request.files["file"]
    try:
        data = json.loads(f.read().decode("utf-8"))
    except Exception as e:
        return jsonify({"error": f"JSON 解析失败: {e}"}), 400

    with get_db() as conn:
        # 清空现有数据
        for table in ["med_logs", "dose_schedules", "medicine_photos", "medicines",
                      "bp_records", "bowel_records", "clinic_visits"]:
            conn.execute(f"DELETE FROM {table}")

        # 恢复数据（跳过 id，让数据库自增）
        def restore_table(table_name, rows, skip_id=False):
            if not rows:
                return
            for row in rows:
                keys = [k for k in row.keys() if not (skip_id and k == "id")]
                vals = [row[k] for k in keys]
                placeholders = ",".join(["?"] * len(keys))
                col_str = ",".join(keys)
                conn.execute(f"INSERT OR REPLACE INTO {table_name} ({col_str}) VALUES ({placeholders})", vals)

        restore_table("medicines", data.get("medicines", []))
        # v3.0.7 修复：照片表跳过 id——旧备份可能含重复行，带 id 恢复会撞
        # (medicine_id, filename) 唯一索引；跳过 id 后靠 UNIQUE 约束天然去重
        restore_table("medicine_photos", data.get("medicine_photos", []), skip_id=True)
        restore_table("dose_schedules", data.get("dose_schedules", []))
        restore_table("med_logs", data.get("med_logs", []))
        restore_table("bp_records", data.get("bp_records", []))
        restore_table("bowel_records", data.get("bowel_records", []))
        restore_table("clinic_visits", data.get("clinic_visits", []))
        for row in conn.execute("SELECT id FROM medicines").fetchall():
            _sync_medicine_photo_field(conn, row["id"])

    return jsonify({"message": "数据恢复成功", "backup_time": data.get("backup_time", "未知")})


# ═══════════════════════════════════════════════════════════════════════
# 静态文件服务
# ═══════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    return send_from_directory(str(BASE_DIR / "templates"), "index.html")


@app.route("/static/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)


# ── 启动 ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", 5555))
    print(f"[Server] 健康追踪应用启动: http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
