import os
import secrets
import sqlite3
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "data" / "app.db")))
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", str(DB_PATH.parent / "uploads")))
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "").strip()
REQUIRE_REVIEW = os.getenv("REQUIRE_REVIEW", "true").strip().lower() in ("1", "true", "yes", "on")
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "10"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

ALLOWED_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp",
    ".pdf", ".txt", ".csv", ".xlsx", ".xls", ".doc", ".docx", ".zip",
}


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_dirs_and_db()
    yield


app = FastAPI(title="Data Showcase Site", lifespan=lifespan)


def ensure_dirs_and_db() -> None:
    """Create storage directories and initialize SQLite schema with WAL mode."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                author TEXT NOT NULL DEFAULT '',
                contact TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '默认',
                content TEXT NOT NULL DEFAULT '',
                file_name TEXT NOT NULL DEFAULT '',
                file_orig_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def require_admin(x_admin_token: Optional[str] = Header(default=None)) -> None:
    if not ADMIN_TOKEN:
        raise HTTPException(status_code=503, detail="服务端未配置 ADMIN_TOKEN，暂不可用管理功能")
    if not x_admin_token or not secrets.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(status_code=401, detail="管理密码错误")


def serialize_row(row: sqlite3.Row, include_contact: bool = False) -> dict:
    item = {
        "id": row["id"],
        "title": row["title"],
        "author": row["author"],
        "category": row["category"],
        "content": row["content"],
        "file_url": f"/api/files/{row['file_name']}" if row["file_name"] else "",
        "file_orig_name": row["file_orig_name"],
        "status": row["status"],
        "created_at": row["created_at"],
    }
    if include_contact:
        item["contact"] = row["contact"]
    return item


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def index() -> HTMLResponse:
    index_file = STATIC_DIR / "index.html"
    return HTMLResponse(content=index_file.read_text(encoding="utf-8"))


@app.get("/api/config")
def get_public_config() -> dict:
    return {
        "require_review": REQUIRE_REVIEW,
        "max_upload_mb": MAX_UPLOAD_MB,
        "allowed_extensions": sorted(ALLOWED_EXTENSIONS),
    }


@app.get("/api/items")
def list_public_items(
    q: str = Query(default="", max_length=100),
    category: str = Query(default="", max_length=50),
) -> dict:
    sql = "SELECT * FROM submissions WHERE status = 'approved'"
    params: list[str] = []
    if category.strip():
        sql += " AND category = ?"
        params.append(category.strip())
    if q.strip():
        like_q = f"%{q.strip()}%"
        sql += " AND (title LIKE ? OR author LIKE ? OR content LIKE ?)"
        params.extend([like_q, like_q, like_q])
    sql += " ORDER BY id DESC LIMIT 200"

    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"items": [serialize_row(r, include_contact=False) for r in rows]}


@app.post("/api/items")
async def create_item(
    title: str = Form(..., min_length=1, max_length=120),
    author: str = Form(default="", max_length=60),
    contact: str = Form(default="", max_length=100),
    category: str = Form(default="默认", max_length=40),
    content: str = Form(default="", max_length=3000),
    file: Optional[UploadFile] = File(default=None),
) -> dict:
    saved_file_name = ""
    orig_file_name = ""

    if file and file.filename:
        orig_file_name = Path(file.filename).name[:120]
        ext = Path(orig_file_name).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise HTTPException(status_code=400, detail=f"不支持的文件类型: {ext or '未知'}")

        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=400, detail=f"文件大小不能超过 {MAX_UPLOAD_MB} MB")

        saved_file_name = f"{uuid.uuid4().hex}{ext}"
        target_path = UPLOAD_DIR / saved_file_name
        target_path.write_bytes(data)

    status = "pending" if REQUIRE_REVIEW else "approved"
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO submissions (title, author, contact, category, content, file_name, file_orig_name, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                title.strip(),
                author.strip(),
                contact.strip(),
                (category or "默认").strip(),
                content.strip(),
                saved_file_name,
                orig_file_name,
                status,
                created_at,
            ),
        )
        conn.commit()
        new_id = cur.lastrowid

    return {
        "id": new_id,
        "status": status,
        "message": "提交成功，管理员审核后将公开展示" if status == "pending" else "提交成功，已公开展示",
    }


@app.get("/api/files/{filename}")
def get_uploaded_file(filename: str):
    safe_name = Path(filename).name
    if safe_name != filename or not safe_name:
        raise HTTPException(status_code=400, detail="非法文件名")

    file_path = (UPLOAD_DIR / safe_name).resolve()
    if file_path.parent != UPLOAD_DIR.resolve() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    ext = file_path.suffix.lower()
    inline_exts = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".pdf"}
    disposition = "inline" if ext in inline_exts else "attachment"

    return FileResponse(
        path=file_path,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'{disposition}; filename="{safe_name}"',
        },
    )


@app.get("/api/admin/items", dependencies=[Depends(require_admin)])
def list_admin_items(status: str = Query(default="all")) -> dict:
    sql = "SELECT * FROM submissions"
    params: list[str] = []
    if status in ("pending", "approved", "hidden"):
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT 500"

    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"items": [serialize_row(r, include_contact=True) for r in rows]}


@app.patch("/api/admin/items/{item_id}", dependencies=[Depends(require_admin)])
def update_item_status(item_id: int, status: str = Query(...)) -> dict:
    if status not in ("pending", "approved", "hidden"):
        raise HTTPException(status_code=400, detail="无效状态")
    with get_db() as conn:
        cur = conn.execute("UPDATE submissions SET status = ? WHERE id = ?", (status, item_id))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="记录不存在")
    return {"id": item_id, "status": status}


@app.delete("/api/admin/items/{item_id}", dependencies=[Depends(require_admin)])
def delete_item(item_id: int) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT file_name FROM submissions WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="记录不存在")
        conn.execute("DELETE FROM submissions WHERE id = ?", (item_id,))
        conn.commit()

    if row["file_name"]:
        file_path = UPLOAD_DIR / Path(row["file_name"]).name
        if file_path.is_file():
            file_path.unlink(missing_ok=True)
    return {"deleted": item_id}


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
