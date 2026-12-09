import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from .. import schemas
from ..db import SessionLocal, get_db
from ..executor.engine import ExecutionError
from ..models import Datasource, User
from ..service import run_query, run_query_stream
from .deps import get_current_user

router = APIRouter(prefix="/query", tags=["query"])


@router.post("", response_model=schemas.QueryResult | schemas.ClarifyResult)
def query(
    body: schemas.QueryRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ds = db.get(Datasource, body.datasource_id)
    if not ds:
        raise HTTPException(status_code=404, detail="数据源不存在")
    try:
        return run_query(db, user, ds, body.question)
    except ExecutionError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"查询失败: {e}") from e


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/stream")
async def query_stream(
    body: schemas.QueryRequest,
    user: User = Depends(get_current_user),
):
    """流式查询（SSE）：实时推送思考过程/结果，客户端断开即取消，可中断生成。"""
    db = SessionLocal()
    ds = db.get(Datasource, body.datasource_id)
    if not ds:
        db.close()
        raise HTTPException(status_code=404, detail="数据源不存在")

    async def gen():
        try:
            async for event, data in run_query_stream(db, user, ds, body.question):
                yield _sse(event, data)
        except asyncio.CancelledError:
            raise
        except ExecutionError as e:
            yield _sse("error", str(e))
        except Exception as e:  # noqa: BLE001
            yield _sse("error", f"查询失败: {e}")
        finally:
            db.close()

    return StreamingResponse(gen(), media_type="text/event-stream")
