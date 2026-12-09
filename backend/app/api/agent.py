import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from .. import l2_agent, schemas
from ..db import SessionLocal, get_db
from ..models import Datasource, User
from .deps import get_current_user

router = APIRouter(prefix="/agent", tags=["agent"])


@router.post("/query")
def agent_query(
    question: str,
    datasource_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ds = db.get(Datasource, datasource_id)
    if not ds:
        raise HTTPException(status_code=404, detail="数据源不存在")
    try:
        return l2_agent.run_agent(db, user, ds, question)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"agent 执行失败: {e}") from e


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/query/stream")
async def agent_query_stream(
    body: schemas.QueryRequest,
    user: User = Depends(get_current_user),
):
    """流式 agent 查询（SSE）：逐步推送轨迹，客户端断开即取消。"""
    db = SessionLocal()
    ds = db.get(Datasource, body.datasource_id)
    if not ds:
        db.close()
        raise HTTPException(status_code=404, detail="数据源不存在")

    async def gen():
        try:
            async for event, data in l2_agent.run_agent_stream(ds, body.question):
                yield _sse(event, data)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            yield _sse("error", f"agent 执行失败: {e}")
        finally:
            db.close()

    return StreamingResponse(gen(), media_type="text/event-stream")
