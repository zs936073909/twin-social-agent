"""真实相册目录聚合查询（消除 N+1 与锁内磁盘 stat）与规范化删除仓储。"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from twin.storage.schema import run_with_retry

log = logging.getLogger("twin.storage.media_catalog")


class MediaCatalogMixin:
    _conn: sqlite3.Connection
    _lock: threading.RLock

    def register_real_photo(
        self, path: str, filename: str, category: str, caption: str, time_fit: str = "any", source: str = "real"
    ) -> None:
        norm_path = str(Path(path).resolve())

        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    "INSERT OR REPLACE INTO photos_catalog(path,filename,category,caption,time_fit,source,added_at) VALUES(?,?,?,?,?,?,?)",
                    (norm_path, filename, category or "food", caption.strip(), time_fit or "any", source or "real", time.time()),
                )
                self._conn.commit()

        run_with_retry(_write)

    def list_real_catalog(self, only_real: bool = False, include_missing: bool = False) -> list[dict[str, Any]]:
        """单条 LEFT JOIN 聚合 sent_count；文件存在性检查放在 DB 锁外执行。"""
        with self._lock:
            if only_real:
                rows = self._conn.execute(
                    """SELECT p.*, COUNT(u.id) AS sent_count
                         FROM photos_catalog p
                    LEFT JOIN photo_usage u ON u.photo_path = p.path AND u.wxid != ''
                        WHERE COALESCE(p.source, 'real') = 'real'
                     GROUP BY p.path
                     ORDER BY p.added_at DESC"""
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """SELECT p.*, COUNT(u.id) AS sent_count
                         FROM photos_catalog p
                    LEFT JOIN photo_usage u ON u.photo_path = p.path AND u.wxid != ''
                     GROUP BY p.path
                     ORDER BY p.added_at DESC"""
                ).fetchall()
            items = [dict(r) for r in rows]

        out: list[dict[str, Any]] = []
        for d in items:
            d["sent_count"] = int(d.get("sent_count") or 0)
            if include_missing or Path(d["path"]).exists():
                out.append(d)
        return out

    def delete_real_photo(self, path: str) -> None:
        """只允许删除已登记在册的照片；按规范化路径匹配并删除全部对应 DB 行。"""
        target = str(Path(path).resolve())

        def _write() -> None:
            with self._lock:
                rows = self._conn.execute("SELECT path FROM photos_catalog").fetchall()
                matching_keys = [str(r["path"]) for r in rows if str(Path(str(r["path"])).resolve()) == target]
                if not matching_keys:
                    raise ValueError("该路径不在照片目录中，拒绝删除")
                for key in matching_keys:
                    self._conn.execute("DELETE FROM photos_catalog WHERE path=?", (key,))
                self._conn.commit()

        run_with_retry(_write)
        p = Path(target)
        if p.exists():
            try:
                p.unlink()
            except OSError as exc:
                log.warning("删除照片文件失败 (%s)：%s", p, exc)

    def record_photo_sent(self, photo_path: str, kind: str, wxid: str, scene_desc: str = "") -> None:
        norm = str(Path(photo_path).resolve())

        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO photo_usage(photo_path,kind,wxid,scene_desc,sent_at) VALUES(?,?,?,?,?)",
                    (norm, kind, wxid, scene_desc, time.time()),
                )
                self._conn.commit()

        run_with_retry(_write)

    def photos_sent_to(self, wxid: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT photo_path FROM photo_usage WHERE wxid=?", (wxid,)).fetchall()
        return {str(Path(r["photo_path"]).resolve()) for r in rows}

    def generated_count_today(self) -> int:
        day_start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM photo_usage WHERE kind='gen_call' AND sent_at>=?",
                (day_start,),
            ).fetchone()
            return int(row["n"] if row else 0)

    def record_photo_generated(self, path: str) -> None:
        norm = str(Path(path).resolve())

        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO photo_usage(photo_path,kind,wxid,scene_desc,sent_at) VALUES(?,?,?,?,?)",
                    (norm, "gen_call", "", "生图调用记账", time.time()),
                )
                self._conn.commit()

        run_with_retry(_write)
