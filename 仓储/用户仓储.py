# -*- coding: utf-8 -*-
# ============================================================
# 【文件定位】users 表的唯一出入口：账号生命周期 + 认证凭据 + 账号级 LLM 配置，也是注销级联删除的调度中心。
# ============================================================
# 【做了什么】
#   1. 建 users 表并对旧库幂等迁移（补 email / llm_api_key / llm_custom_providers / status / token_version），建表进程级一次性、按 DB 路径分键缓存。
#   2. 创建用户、按用户名/邮箱/user_id 查询、更新用户名与密码、封禁与解封；唯一冲突统一转成带具体原因的 ValueError，token_version 用于吊销旧 JWT。
#   3. 账号级 LLM Key 与自定义供应商经 服务.加解密 加密落库；删除用户及数据 在一个事务里清 15 张表 + data/uploads 物理文件并同步清 chromadb 记忆。
# 【为什么这么做】
#   - 归属校验固化进 WHERE 而非散在各路由：漏传一次 user_id 就直接泄露数据，仓储层是兜底闸；种子管理员遇到同名非管理员抛错而非静默升级，那正是提权漏洞。
# 【关键约定与坑】
#   - 用户不存在必须暴露（读取token版本 返回 None、封禁用户 抛 ValueError），否则已删号用户的旧 JWT 仍能通过 token 版本对账。
#   - UPDATE 后查 cur.rowcount 防「影响 0 行」假成功；连接走 存储/连接._get_conn，写操作加 backend.写锁，SQL 全 ? 参数化；crypto 延迟 import 避循环导入。
# ============================================================

from __future__ import annotations

import logging
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from 后端_核心.存储.存储后端 import 写锁 as _write_lock
from 后端_核心.存储.存储后端 import 创建索引SQL as _建索引SQL, 表结构SQL as _表结构SQL, 唯一冲突 as _唯一冲突, 当前后端 as _后端
from 后端_核心.存储.连接 import _get_conn   # 阶段 54-8：统一连接入口（按 DB_BACKEND 分发）

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_status_column() -> None:
    """幂等确保 users 表含 status 列（active/banned）。"""
    from 后端_核心.存储.连接 import _get_conn as _conn   # 阶段 54-8：统一连接入口（按 DB_BACKEND 分发）
    with _conn() as conn:
        columns = {row["name"] for row in conn.execute(_表结构SQL(_后端(), "users"))}
        if "status" not in columns:
            try:
                conn.execute("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
            except Exception as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
            logger.info("users 表已迁移：新增 status 列")


# Fix E1（阶段54-9 · 压测 P1-4）：初始化由「每次调用都跑 DDL 检查」改为
# 「进程级一次性 + 按 DB 路径分键缓存」——认证链 get_current_user 每次调用本函数，
# 旧的每次调用 = 2 连接 + 5 条 DDL 幂等检查 ≈ 10ms 固定请求地板。
# 关键（最大坑）：缓存键必须绑 DB 路径——隔离测试同进程用 tmp_path 新建库时，
# 模块级单标志会让后续测试跳过建表导致连不上库；按 (db路径)→已初始化 分键后
# 每个库各自首次初始化。失败不缓存（异常向上抛、下次调用重试），启动时表故障
# 不被永久掩盖；threading.Lock 双重检查防并发重复建表。
_用户表已初始化: Dict[str, bool] = {}
_用户表初始化锁 = threading.Lock()


def _当前db键() -> str:
    """初始化缓存键：SQLite 文件路径（MySQL 分支提前 return，不参与缓存）。"""
    from 后端_核心.存储.SQLite后端 import 解析db路径
    return str(解析db路径())


def _初始化用户表全量() -> None:
    """完整执行 users 表 DDL + 幂等迁移（仅首次/失败重试时调用）。"""
    _ensure_status_column()
    with _get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id       TEXT PRIMARY KEY,
                username      TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role          TEXT NOT NULL,
                email         TEXT,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL,
                status        TEXT NOT NULL DEFAULT 'active'
            )
            """
        )
        # 旧库幂等迁移：缺 email 列则补列
        columns = {row["name"] for row in conn.execute(_表结构SQL(_后端(), "users"))}
        if "email" not in columns:
            try:
                conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
            except Exception as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
            logger.info("users 表已迁移：新增 email 列")
        # 账号级 LLM Key（BYOK 后端存储）：旧库幂等迁移
        if "llm_api_key" not in columns:
            try:
                conn.execute("ALTER TABLE users ADD COLUMN llm_api_key TEXT")
            except Exception as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
            logger.info("users 表已迁移：新增 llm_api_key 列")
        # 用户自定义 LLM 供应商（JSON 数组，阶段 13.6）
        if "llm_custom_providers" not in columns:
            try:
                conn.execute("ALTER TABLE users ADD COLUMN llm_custom_providers TEXT")
            except Exception as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
        # P1 加固：token_version（改密/改用户名时 +1，旧 JWT 吊销）
        if "token_version" not in columns:
            try:
                conn.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0")
            except Exception as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
            logger.info("users 表已迁移：新增 llm_custom_providers 列")
        # 唯一索引：sqlite 真建；mysql 由 mysql_repo.初始化数据库 统一管理（MySQL 8 不支持 IF NOT EXISTS）
        _sql = _建索引SQL(_后端(), "idx_users_email", "users", "email", 唯一=True)
        if _sql:
            conn.execute(_sql)


def 初始化用户表() -> None:
    """幂等创建 users 表，并对旧库做 email 列幂等迁移。

    Fix E1：进程级一次性——首次调用（或上次失败后重试）完整执行 DDL，
    之后按 DB 路径直接 return，省掉每请求 ~10ms 固定认证开销。
    """
    if _后端() == "mysql":
        return  # 阶段 54-8：表结构由 mysql_repo.初始化数据库 统一管理（sqlite DDL 在 MySQL 下语义校验即报错）
    key = _当前db键()
    if _用户表已初始化.get(key):
        return
    with _用户表初始化锁:
        if _用户表已初始化.get(key):
            return
        # 失败回退：异常向上抛且不置标志，下次调用重试（表故障不被永久掩盖）
        _初始化用户表全量()
        _用户表已初始化[key] = True


def 创建用户(username: str, password_hash: str, role: str = "analyst", email: Optional[str] = None) -> Dict[str, Any]:
    """创建用户，返回用户信息。用户名或邮箱冲突抛 ValueError（含具体原因）。"""
    初始化用户表()
    user_id = f"u_{secrets.token_hex(8)}"
    now = _now_iso()
    try:
        with _write_lock, _get_conn() as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, username, password_hash, role, email, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, username, password_hash, role, email, now, now),
            )
    except Exception as exc:
        message = str(exc)
        if _唯一冲突(exc):
            # 唯一冲突识别：sqlite 报 UNIQUE constraint failed；mysql 报 Duplicate entry/1062
            if "email" in message:
                raise ValueError(f"邮箱已被注册：{email}") from exc
            raise ValueError(f"用户名已存在：{username}") from exc
        raise
    logger.info("创建用户 %s (%s)", username, role)
    return {
        "user_id": user_id,
        "username": username,
        "role": role,
        "email": email,
        "created_at": now,
    }


def 按用户名查询(username: str) -> Optional[Dict[str, Any]]:
    """按用户名查用户（含密码哈希，仅认证用）。"""
    初始化用户表()
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT user_id, username, password_hash, role, email, created_at, updated_at "
            "FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    if row is None:
        return None
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "password_hash": row["password_hash"],
        "role": row["role"],
        "email": row["email"],
        "created_at": row["created_at"],
    }


def 按邮箱查询(email: str) -> Optional[Dict[str, Any]]:
    """按邮箱查用户（含密码哈希，仅认证用）。"""
    初始化用户表()
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT user_id, username, password_hash, role, email, created_at, updated_at "
            "FROM users WHERE email = ?",
            (email,),
        ).fetchone()
    if row is None:
        return None
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "password_hash": row["password_hash"],
        "role": row["role"],
        "email": row["email"],
        "created_at": row["created_at"],
    }


def 确保管理员存在(username: str, password_hash: str) -> Dict[str, Any]:
    """幂等确保指定用户名的种子管理员存在。

    按 SEED_ADMIN_USERNAME 精确匹配（而非"任意 admin 存在就跳过"）：
    - 存在且已是 admin：不动
    - 存在但角色非 admin：S3 修复——抛 ValueError 拒绝升级。
      旧行为"静默升级为 admin"存在提权漏洞：演示模式（AUTH_ENABLED=false）
      下注册的同名普通用户（保留原密码）会在正式启动时被悄悄提权为管理员。
      正确姿势是拒绝并让运维更换种子管理员用户名，而不是改写他人账号角色。
    - 不存在：创建 admin 用户
    """
    初始化用户表()
    user = 按用户名查询(username)
    if user:
        if user["role"] != "admin":
            raise ValueError(
                f"种子管理员用户名「{username}」已被同名非管理员用户占用，"
                "拒绝静默提权；请更换 SEED_ADMIN_USERNAME 后重启"
            )
        return user
    return 创建用户(username, password_hash, role="admin")


# ---- 账号级 LLM Key（BYOK 后端存储）----


def 保存LLMKey(user_id: str, api_key: str) -> None:
    """保存账号级 LLM Key（P1 加固：加密后落库，仅服务端使用，不回传前端）。"""
    初始化用户表()
    from 服务.加解密 import 加密
    with _write_lock, _get_conn() as conn:
        conn.execute(
            "UPDATE users SET llm_api_key = ?, updated_at = ? WHERE user_id = ?",
            (加密(api_key.strip()), _now_iso(), user_id),
        )


def 读取LLMKey(user_id: str) -> str:
    """读取账号级 LLM Key（解密返回）；未配置返回空串；历史明文兼容。"""
    初始化用户表()
    from 服务.加解密 import 解密
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT llm_api_key FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    stored = (row["llm_api_key"] or "") if row else ""
    if not stored:
        return ""
    try:
        return 解密(stored)
    except ValueError:
        # M6：解密失败（历史明文/密钥轮换）→ 视为未配置，安全降级不泄露
        logger.warning("LLM Key 解密失败，按未配置处理（user=%s）", user_id)
        return ""


def 清除LLMKey(user_id: str) -> None:
    """清除账号级 LLM Key。"""
    初始化用户表()
    with _write_lock, _get_conn() as conn:
        conn.execute(
            "UPDATE users SET llm_api_key = NULL, updated_at = ? WHERE user_id = ?",
            (_now_iso(), user_id),
        )


def 读取token版本(user_id: str) -> Optional[int]:
    """读取用户 token_version（P1 加固：JWT 吊销用）。

    S4 修复：用户不存在返回 None（而非 0）——旧行为使删号用户的旧 JWT
    （ver=0）仍能通过吊销对账，形成"删号后旧 token 继续有效"的漏洞；
    调用方拿到 None 必须拒绝（401）。
    """
    初始化用户表()
    with _get_conn() as conn:
        row = conn.execute("SELECT token_version FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return int(row["token_version"] or 0) if row else None


def 增加token版本(user_id: str) -> None:
    """token_version +1：使已签发的旧 JWT 全部失效（改密/改用户名时调用）。"""
    初始化用户表()
    with _write_lock, _get_conn() as conn:
        conn.execute(
            "UPDATE users SET token_version = token_version + 1, updated_at = ? WHERE user_id = ?",
            (_now_iso(), user_id),
        )


def 删除用户及数据(user_id: str) -> None:
    """D：注销——删除用户及其全部业务数据（数据集/报表/看板/分享/反馈/审计）。

    事务内多表删除（注销请求一并清除审计中的个人标识）；chromadb 记忆同步按 user 清理。
    """
    初始化用户表()
    try:
        from 后端_核心.智能体.记忆 import 删除用户记忆
        删除用户记忆(user_id)  # 记忆向量库按 user 清理
    except Exception as _exc:
        logger.warning("删除记忆失败（不影响主库删除）: %s", _exc)
    with _write_lock, _get_conn() as conn:
        # 确保所有表存在（用户可能从未使用某功能，表未初始化时 DELETE 报 no such table）
        from 后端_核心.存储.连接 import 初始化数据库
        from 仓储 import (
            审计仓储 as audit_repo, 看板仓储 as dashboard_repo, 事件仓储 as event_repo,
            收藏仓储 as favorite_repo, 反馈仓储 as feedback_repo, 报表仓储 as report_repo,
            定时任务仓储 as schedule_repo, 分享仓储 as share_repo, 模板仓储 as template_repo,
            用量仓储 as usage_repo,
        )
        初始化数据库()
        report_repo.初始化报表表()
        dashboard_repo.初始化看板表()
        share_repo.初始化分享表()
        feedback_repo.初始化反馈表()
        audit_repo.初始化审计表()
        # Fix E4（阶段54-9 · 多用户 P3-1）：注销删除清单补全含 user_id 表——
        # 走查实测原清单（datasets/reports/dashboards/share_links/feedback/audit_log/users）
        # 不含 event_*/favorites/llm_usage/report_templates/scheduled_jobs，注销后
        # event_register 残留 1 行。补这 8 张（全部按 user_id 删除；event_* 埋点表
        # 由 event_repo 独立于业务表初始化，purchase 订单走 order_id 幂等、user_id 在列）。
        event_repo.初始化事件表()
        favorite_repo.初始化收藏表()
        usage_repo.初始化用量表()
        template_repo.初始化模板表()
        schedule_repo.初始化任务表()
        for table in ("datasets", "reports", "dashboards", "share_links", "feedback", "audit_log",
                       "favorites", "llm_usage", "report_templates", "scheduled_jobs",
                       "event_register", "event_gen", "event_payment", "event_paywall", "users"):
            if table == "datasets":
                # P0 修复：级联删除数据集时同步清理 data/uploads/ 物理文件副本
                for row in conn.execute("SELECT stored_path FROM datasets WHERE user_id = ?", (user_id,)):
                    try:
                        Path(row["stored_path"]).unlink(missing_ok=True)
                    except Exception as exc:
                        logger.warning("注销清理数据集物理文件失败 %s: %s", row["stored_path"], exc)
            conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    logger.info("已删除用户及全部数据: %s", user_id)
    return True


def 按用户ID查询(user_id: str) -> Optional[Dict[str, Any]]:
    """按 user_id 查询（含密码哈希）。"""
    初始化用户表()
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT user_id, username, password_hash, role, email, created_at, updated_at "
            "FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "password_hash": row["password_hash"],
        "role": row["role"],
        "email": row["email"],
        "created_at": row["created_at"],
    }


def 读取账号状态(user_id: str) -> str:
    """读取用户账号状态：'active'（正常）/ 'banned'（已封禁）。"""
    初始化用户表()
    with _get_conn() as conn:
        row = conn.execute("SELECT status FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return (row["status"] if row else "active") or "active"


def 封禁用户(user_id: str, reason: str = "") -> None:
    """封禁用户：status → 'banned'，并吊销全部旧 token（token_version +1）。

    Fix M3（阶段54-9 · 多用户 P3-2 确认，行为不改仅补注释）：
    「封禁 = token_version+1 即吊销会话」——已签发旧 JWT 在 get_current_user 第 4 关
    token 版本对账处返回 **401**（刻意：不向 API 调用方泄露「账号存在但被封」的
    状态差异，与未认证/无效 token 不可区分）；登录接口对 banned 账户返回 403
    （明确告知本人被封）。故日常语义：旧 token → 401（吊销），新登录尝试 → 403。

    用户不存在抛 ValueError（防假成功）；被封用户下一次请求即被认证拦截。
    """
    初始化用户表()
    with _write_lock, _get_conn() as conn:
        cur = conn.execute(
            "UPDATE users SET status = 'banned', token_version = token_version + 1, updated_at = ? WHERE user_id = ?",
            (_now_iso(), user_id),
        )
    if cur.rowcount == 0:
        raise ValueError("用户不存在，无法封禁")
    if reason:
        logger.info("已封禁用户 %s，原因：%s", user_id, reason)
    else:
        logger.info("已封禁用户 %s", user_id)


def 解封用户(user_id: str) -> None:
    """解封用户：status → 'active'。用户不存在抛 ValueError（防假成功）。"""
    初始化用户表()
    with _write_lock, _get_conn() as conn:
        cur = conn.execute(
            "UPDATE users SET status = 'active', updated_at = ? WHERE user_id = ?",
            (_now_iso(), user_id),
        )
    if cur.rowcount == 0:
        raise ValueError("用户不存在，无法解封")
    logger.info("已解封用户 %s", user_id)


def 更新密码(user_id: str, new_hash: str) -> None:
    """更新用户密码哈希。"""
    初始化用户表()
    with _write_lock, _get_conn() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE user_id = ?",
            (new_hash, _now_iso(), user_id),
        )


def 更新用户名(user_id: str, new_username: str) -> None:
    """更新用户名；用户名唯一冲突抛 ValueError；用户不存在也抛异常（防假成功）。"""
    初始化用户表()
    try:
        with _write_lock, _get_conn() as conn:
            cur = conn.execute(
                "UPDATE users SET username = ?, updated_at = ? WHERE user_id = ?",
                (new_username, _now_iso(), user_id),
            )
    except Exception as exc:
        if _唯一冲突(exc):
            raise ValueError(f"用户名已存在：{new_username}") from exc
        raise
    # UPDATE 影响 0 行 = 用户不存在（此前静默"假成功"，演示模式 demo 用户改名即此场景）
    if cur.rowcount == 0:
        raise ValueError("用户不存在，无法修改")


# ---- 用户自定义 LLM 供应商（阶段 13.6，参考 Reasonix 自定义供应商）----

import json as _json


def 读取自定义供应商(user_id: str) -> list:
    """读取用户自定义 LLM 供应商列表（JSON 数组；api_key 解密，历史明文兼容）。"""
    初始化用户表()
    from 服务.加解密 import 解密
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT llm_custom_providers FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    raw = (row["llm_custom_providers"] if row else "") or ""
    try:
        data = _json.loads(raw)
        if not isinstance(data, list):
            return []
        for p in data:
            if isinstance(p, dict) and p.get("api_key"):
                try:
                    p["api_key"] = 解密(p["api_key"])
                except ValueError:
                    # M6：历史明文/密钥轮换导致解密失败 → 该供应商 Key 视为无效
                    p["api_key"] = ""
        return data
    except (ValueError, TypeError):
        return []


def 保存自定义供应商(user_id: str, providers: list) -> None:
    """整体保存用户自定义 LLM 供应商列表（JSON 数组；api_key 加密落库）。"""
    初始化用户表()
    from 服务.加解密 import 加密
    import copy as _copy
    stored = _copy.deepcopy(providers)
    for p in stored:
        if isinstance(p, dict) and p.get("api_key"):
            p["api_key"] = 加密(p["api_key"])
    with _write_lock, _get_conn() as conn:
        conn.execute(
            "UPDATE users SET llm_custom_providers = ?, updated_at = ? WHERE user_id = ?",
            (_json.dumps(stored, ensure_ascii=False), _now_iso(), user_id),
        )
