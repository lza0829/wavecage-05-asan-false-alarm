# -*- coding: utf-8 -*-
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .catalog import CASES, DRILLS
from .workspace import WaveWorkspace

ROOT = Path(
    os.environ.get("弦笼目录")
    or os.environ.get("WAVECAGE_ROOT")
    or str(Path(__file__).resolve().parents[2])
)
SOLVE_MS_LIMIT = float(os.environ.get("求解耗时上限毫秒") or 15000)
ASAN_MS_LIMIT = float(os.environ.get("安检耗时上限毫秒") or 30000)

app = FastAPI(title="弦笼")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

ws = WaveWorkspace(ROOT)


class CaseBody(BaseModel):
    编号: str = Field(min_length=1)


class DrillBody(BaseModel):
    编号: str = Field(min_length=1)


def _gates(solve: dict[str, Any] | None, asan: dict[str, Any] | None,
           case_id: str | None = None) -> dict[str, Any]:
    # 门闩只承认“同一工况”的求解与安检，杜绝跨工况借用红/绿。
    cid = case_id or (solve or {}).get("工况编号") or (asan or {}).get("工况编号")
    if cid is not None:
        solve = solve if (solve or {}).get("工况编号") == cid else ws.case_solve(cid)
        asan = asan if (asan and asan.get("工况编号") == cid) else ws.case_asan(cid)
        faults = ws.case_faults(cid)
    else:
        faults = ws.stats.process_faults

    solve = solve or {}
    solve_ms = float(solve.get("耗时毫秒") or 0)
    asan_ms = float((asan or {}).get("耗时毫秒") or 0) if asan else 0.0
    asan_clean = (asan or {}).get("安检净")
    asan_note = (asan or {}).get("安检说明") or "安检未跑"
    return {
        "工况编号": cid,
        "进程异常": {
            "通过": faults == 0,
            "实际": faults,
            "上限": 0,
            "说明": "求解/安检不得异常退出",
        },
        "稳定比": {
            "通过": bool(solve.get("稳定比通过")),
            "实际": solve.get("稳定比"),
            "说明": "稳定比须落在门内",
        },
        "能量漂移": {
            "通过": bool(solve.get("能量通过")),
            "实际": solve.get("能量漂移"),
            "说明": "能量漂移须落在门内",
        },
        "对照误差": {
            "通过": bool(solve.get("对照通过")),
            "实际": solve.get("最大对照误差"),
            "说明": "与参考解最大误差须落在门内",
        },
        "求解耗时": {
            "通过": (solve_ms <= SOLVE_MS_LIMIT) if solve else False,
            "实际毫秒": round(solve_ms, 2),
            "上限毫秒": SOLVE_MS_LIMIT,
            "说明": "单次求解耗时",
        },
        "内存安检": {
            "通过": bool(asan_clean) if asan_clean is not None else False,
            "实际": "净" if asan_clean else ("未跑" if asan_clean is None else "红"),
            "说明": asan_note,
        },
        "安检耗时": {
            "通过": (asan_ms <= ASAN_MS_LIMIT) if asan else False,
            "实际毫秒": round(asan_ms, 2) if asan else None,
            "上限毫秒": ASAN_MS_LIMIT,
            "说明": "单次安检耗时",
        },
    }


@app.on_event("startup")
def _startup() -> None:
    ws.ensure_builds()


@app.get("/api/health")
def health():
    return {"状态": "正常", "服务": "弦笼"}


@app.get("/api/status")
def status():
    tools = ws.tool_status()
    return {
        "求解次数": ws.stats.solve_count,
        "安检次数": ws.stats.asan_count,
        "演练次数": ws.stats.drill_count,
        "进程异常": ws.stats.process_faults,
        "焦点工况": ws.focus_case,
        "工况数": len(CASES),
        "编译器就绪": tools["编译器"],
        "构建器就绪": tools["构建器"],
        "普通二进制就绪": tools["普通二进制"],
        "净化二进制就绪": tools["净化二进制"],
        "说明": "弦笼实验台运行中。左侧弦册选工况，中间弦床看轮廓，右侧闸列看裁决，底栏跑演练与摘要。",
    }


@app.get("/api/catalog")
def catalog():
    return {"工况": CASES, "演练": DRILLS}


@app.post("/api/solve")
def solve(body: CaseBody):
    ids = {c["编号"] for c in CASES}
    if body.编号 not in ids:
        raise HTTPException(400, "未知工况")
    r = ws.solve(body.编号, SOLVE_MS_LIMIT)
    return {
        "结果": r,
        "门闩": _gates(r, ws.case_asan(body.编号), body.编号),
        "班次": {
            "求解次数": ws.stats.solve_count,
            "安检次数": ws.stats.asan_count,
            "演练次数": ws.stats.drill_count,
        },
    }


@app.post("/api/asan")
def asan(body: CaseBody):
    ids = {c["编号"] for c in CASES}
    if body.编号 not in ids:
        raise HTTPException(400, "未知工况")
    r = ws.asan_run(body.编号, ASAN_MS_LIMIT)
    return {
        "结果": r,
        "门闩": _gates(ws.case_solve(body.编号), r, body.编号),
        "班次": {
            "求解次数": ws.stats.solve_count,
            "安检次数": ws.stats.asan_count,
            "演练次数": ws.stats.drill_count,
        },
    }


@app.post("/api/drill")
def drill(body: DrillBody):
    d = next((x for x in DRILLS if x["编号"] == body.编号), None)
    if not d:
        raise HTTPException(400, "未知演练")
    case_id = d["工况"]
    # 演练在“演练自身工况”上记录结果，但不移动用户当前焦点工况，
    # 因而邻册（如越界写）演练的红态绝不会串染到当前安全弦。
    solve_r = ws.solve(case_id, SOLVE_MS_LIMIT, move_focus=False)
    asan_r = None
    if d.get("要安检"):
        asan_r = ws.asan_run(case_id, ASAN_MS_LIMIT, move_focus=False)
    ws.stats.drill_count += 1

    checks = []
    if "期望总通过" in d:
        checks.append(("总通过", bool(solve_r.get("总通过")) == bool(d["期望总通过"])))
    if d.get("期望稳定比红"):
        checks.append(("稳定比红", not bool(solve_r.get("稳定比通过"))))
    if "期望安检净" in d and asan_r is not None:
        checks.append(("安检净", bool(asan_r.get("安检净")) == bool(d["期望安检净"])))
    passed = all(ok for _, ok in checks) if checks else bool(solve_r.get("总通过"))

    return {
        "演练": d,
        "求解": solve_r,
        "安检": asan_r,
        "核对": [{"项": k, "通过": v} for k, v in checks],
        "演练通过": passed,
        "门闩": _gates(solve_r, asan_r, case_id),
        "班次": {
            "求解次数": ws.stats.solve_count,
            "安检次数": ws.stats.asan_count,
            "演练次数": ws.stats.drill_count,
        },
    }


@app.get("/api/last")
def last():
    cid = ws.focus_case
    return {
        "焦点工况": cid,
        "最近求解": ws.case_solve(cid) if cid else None,
        "最近安检": ws.case_asan(cid) if cid else None,
        "门闩": _gates(ws.case_solve(cid), ws.case_asan(cid), cid),
    }


@app.get("/api/export")
def export():
    cid = ws.focus_case
    s = ws.case_solve(cid) or {}
    a = ws.case_asan(cid) or {}
    lines = [
        f"弦况摘要",
        f"工况：{s.get('工况标题') or '（尚未求解）'}",
        f"总通过：{'是' if s.get('总通过') else '否'}",
        f"稳定比：{s.get('稳定比')}（{'过' if s.get('稳定比通过') else '红'}）",
        f"能量漂移：{s.get('能量漂移')}（{'过' if s.get('能量通过') else '红'}）",
        f"最大对照误差：{s.get('最大对照误差')}（{'过' if s.get('对照通过') else '红'}）",
        f"安检：{a.get('安检说明') or '未跑'}",
        f"摘要：{s.get('摘要') or ''}",
        f"求解次数：{ws.stats.solve_count}；安检次数：{ws.stats.asan_count}；演练次数：{ws.stats.drill_count}",
    ]
    return {"文本": "\n".join(lines), "行": lines}
