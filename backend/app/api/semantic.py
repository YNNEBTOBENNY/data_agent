from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import schemas
from ..db import get_db
from ..models import CaliberDraft, Datasource, SemanticModel, User
from ..semantic.model import SemanticModelError, parse_semantic_model
from .deps import require_admin

router = APIRouter(prefix="/semantic", tags=["semantic"])


def _probe_measures_executable(db: Session, ds: Datasource, parsed) -> None:
    """对语义模型每个度量做 LIMIT 1 探测，失败抛 400，确保创建后能编译执行。"""
    from ..compiler.compiler import CompileError, compile_intent
    from ..executor.engine import ExecutionError, execute

    others = (
        db.query(SemanticModel)
        .filter(SemanticModel.datasource_id == ds.id, SemanticModel.status == "active")
        .all()
    )
    model_defs = []
    for sm in others:
        try:
            model_defs.append(parse_semantic_model(sm.yaml_content))
        except SemanticModelError:
            continue
    # 用即将创建/更新的模型替换同名旧模型，确保探测的是最新 YAML
    model_defs = [m for m in model_defs if m.name != parsed.name]
    model_defs.append(parsed)

    for measure in parsed.measures:
        intent = {"models": [parsed.name], "measures": [measure.business_name]}
        try:
            sql = compile_intent(intent, model_defs, ds.type).sql
            execute(ds, sql, max_rows=1)
        except (CompileError, ExecutionError) as e:
            raise HTTPException(
                status_code=400,
                detail=f"度量「{measure.business_name}」无法执行，请检查表达式或列名：{e}",
            ) from e


@router.post("")
def create_semantic_model(
    body: schemas.SemanticModelCreate,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    try:
        parsed = parse_semantic_model(body.yaml_content)
    except SemanticModelError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if parsed.name != body.name:
        raise HTTPException(status_code=400, detail=f"模型名不一致: YAML 中为 {parsed.name}")

    ds = db.get(Datasource, body.datasource_id)
    if ds is None:
        raise HTTPException(status_code=400, detail="数据源不存在")

    # 度量可编译性预校验（严格：探测失败不落库，保证建了就能查）
    _probe_measures_executable(db, ds, parsed)

    existing = db.query(SemanticModel).filter(SemanticModel.name == body.name).first()
    if existing:
        existing.yaml_content = body.yaml_content
        existing.version += 1
        existing.status = "active"
        existing.table_name = body.table_name
        existing.datasource_id = body.datasource_id
        db.commit()
        return {"id": existing.id, "name": existing.name, "version": existing.version}

    sm = SemanticModel(**body.model_dump(), status="active", version=1)
    db.add(sm)
    db.commit()
    db.refresh(sm)
    return {"id": sm.id, "name": sm.name, "version": sm.version}


@router.delete("/{sm_id}")
def delete_semantic_model(
    sm_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    sm = db.get(SemanticModel, sm_id)
    if not sm:
        raise HTTPException(status_code=404, detail="语义模型不存在")
    db.delete(sm)
    db.commit()
    return {"id": sm_id, "deleted": True}


@router.get("")
def list_semantic_models(db: Session = Depends(get_db)):
    return db.query(SemanticModel).all()


@router.get("/{sm_id}/validate")
def validate_semantic_model(sm_id: int, db: Session = Depends(get_db)):
    sm = db.get(SemanticModel, sm_id)
    if not sm:
        raise HTTPException(status_code=404, detail="语义模型不存在")
    try:
        parsed = parse_semantic_model(sm.yaml_content)
    except SemanticModelError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {
        "name": parsed.name,
        "table": parsed.table,
        "measures": len(parsed.measures),
        "dimensions": len(parsed.dimensions),
        "columns": len(parsed.columns),
        "joins": len(parsed.joins),
    }


@router.get("/fields")
def get_model_fields(name: str, db: Session = Depends(get_db)):
    sm = db.query(SemanticModel).filter(SemanticModel.name == name).first()
    if not sm:
        raise HTTPException(status_code=404, detail="语义模型不存在")
    try:
        parsed = parse_semantic_model(sm.yaml_content)
    except SemanticModelError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {
        "measures": [m.business_name for m in parsed.measures],
        "dimensions": [d.business_name for d in parsed.dimensions],
    }


@router.get("/drafts")
def list_drafts(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    """口径固化草稿列表（降级自动提炼 / 临时口径 / 手动提交）。"""
    return db.query(CaliberDraft).order_by(CaliberDraft.id.desc()).all()


@router.post("/drafts/{draft_id}/resolve")
def resolve_draft(
    draft_id: int,
    decision: str,  # adopted | rejected
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    draft = db.get(CaliberDraft, draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail="草稿不存在")
    if decision not in ("adopted", "rejected"):
        raise HTTPException(status_code=400, detail="decision 只能是 adopted 或 rejected")
    draft.status = decision
    db.commit()
    return {"id": draft.id, "status": draft.status}


DICT_HEADERS = "表名、列名、业务名、类型、单位、枚举、度量表达式、层级"


def _parse_dict(raw: str) -> tuple[list[str], list[dict]]:
    """解析粘贴的 TSV/CSV 文本，返回 (header, rows)。每行是列名→值的 dict。"""
    import csv
    import io

    lines = [l for l in raw.strip().splitlines() if l.strip()]
    if not lines:
        return [], []
    sep = "\t" if "\t" in lines[0] else ","
    reader = csv.reader(io.StringIO(raw.strip()), delimiter=sep)
    header: list[str] = []
    rows: list[dict] = []
    for i, cells in enumerate(reader):
        cells = [c.strip() for c in cells]
        if not any(cells):
            continue
        if i == 0:
            header = cells
        else:
            rows.append(dict(zip(header, cells)))
    return header, rows


def _enum_to_dict(enum_str: str) -> dict:
    """把「信用卡=1,现金=2」解析成 {业务词: 物理值}。"""
    out = {}
    for item in enum_str.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            k, v = item.split("=", 1)
        elif ":" in item:
            k, v = item.split(":", 1)
        else:
            k, v = item, item
        k, v = k.strip(), v.strip()
        # 纯数字转数值
        try:
            v = int(v)
        except ValueError:
            try:
                v = float(v)
            except ValueError:
                pass
        out[k] = v
    return out


@router.post("/generate-skeleton")
def generate_skeleton(
    body: dict,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """从已采集元数据生成语义模型 YAML 骨架（model/table/columns，度量/维度留空）。"""
    import yaml

    from ..models import ColumnMeta, TableMeta

    ds = db.get(Datasource, body.get("datasource_id"))
    if ds is None:
        raise HTTPException(status_code=400, detail="数据源不存在")

    tables = (
        db.query(TableMeta).filter(TableMeta.datasource_id == ds.id).order_by(TableMeta.name).all()
    )
    groups = []
    for t in tables:
        cols = (
            db.query(ColumnMeta).filter(ColumnMeta.table_id == t.id).order_by(ColumnMeta.id).all()
        )
        struct = {
            "model": t.name,
            "table": t.name,
            "columns": [
                {"business_name": c.name, "physical": c.name, "type": c.type} for c in cols
            ],
        }
        groups.append({"table": t.name, "yaml": yaml.safe_dump(struct, allow_unicode=True, sort_keys=False)})
    return {"groups": groups}


@router.post("/import-dict")
def import_dict(
    body: dict,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """粘贴字典（TSV/CSV）→ 转成语义模型 YAML + 匹配报告（不落库，落库走保存接口）。"""
    import yaml

    from ..models import ColumnMeta, TableMeta

    ds = db.get(Datasource, body.get("datasource_id"))
    if ds is None:
        raise HTTPException(status_code=400, detail="数据源不存在")

    header, rows = _parse_dict(body.get("raw_text", ""))
    if not rows:
        raise HTTPException(
            status_code=400,
            detail=f"未解析到字典内容，请确认表头为：{DICT_HEADERS}",
        )

    tables = {t.name: t for t in db.query(TableMeta).filter(TableMeta.datasource_id == ds.id).all()}
    cols_by_table = {
        t.name: {c.name: c for c in db.query(ColumnMeta).filter(ColumnMeta.table_id == t.id).all()}
        for t in tables.values()
    }

    report = []
    order: list[str] = []
    groups: dict[str, dict] = {}

    for row in rows:
        table = row.get("表名", "").strip()
        column = row.get("列名", "").strip()
        biz = row.get("业务名", "").strip() or column
        ctype = row.get("类型", "").strip()
        unit = row.get("单位", "").strip()
        enum = row.get("枚举", "").strip()
        expr = row.get("度量表达式", "").strip()
        hier = row.get("层级", "").strip()

        if not table or not column:
            report.append({"table": table, "column": column, "status": "skip", "reason": "表名或列名为空"})
            continue

        if table not in tables:
            report.append({"table": table, "column": column, "status": "table_miss", "reason": f"表「{table}」不存在"})
        elif column not in cols_by_table.get(table, {}):
            report.append({"table": table, "column": column, "status": "column_miss", "reason": f"列「{column}」在表「{table}」中不存在"})
        else:
            report.append({"table": table, "column": column, "status": "matched", "reason": ""})

        if table not in groups:
            groups[table] = {"model": table, "table": table, "measures": [], "dimensions": [], "columns": []}
            order.append(table)
        g = groups[table]
        if expr:
            g["measures"].append({"business_name": biz, "expression": expr})
        elif hier:
            levels = [h.strip() for h in hier.replace("→", ",").replace(">", ",").split(",") if h.strip()]
            g["dimensions"].append({"business_name": biz, "physical": column, "hierarchy": levels})
        else:
            entry = {"business_name": biz, "physical": column}
            if ctype:
                entry["type"] = ctype
            if unit:
                entry["unit"] = unit
            if enum:
                entry["enum"] = _enum_to_dict(enum)
            g["columns"].append(entry)

    groups_out = []
    for t in order:
        g = groups[t]
        groups_out.append({"table": t, "yaml": yaml.safe_dump(g, allow_unicode=True, sort_keys=False)})

    return {"groups": groups_out, "report": report}
