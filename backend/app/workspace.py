# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 只有这两类是 AddressSanitizer 真正检出错误时才会打印的规范标记。
# 良性的 “AddressSanitizer: failed to intercept ...” 一类启动提示不在其列，
# 绝不能仅凭输出里出现 AddressSanitizer 字样就判红。
_ASAN_ERROR_RE = re.compile(
    r"ERROR: AddressSanitizer|==\d+==AddressSanitizer: [A-Za-z0-9_-]+ on address"
)
_BUILD_LOCK = threading.RLock()


@dataclass
class Stats:
    solve_count: int = 0
    asan_count: int = 0
    drill_count: int = 0
    # 仅统计“非预期”进程异常；ASan 按设计捕获越界写而触发的 abort 属预期行为，不计入。
    process_faults: int = 0
    last_solve_ms: float = 0.0
    last_asan_ms: float = 0.0


@dataclass
class WaveWorkspace:
    root: Path
    stats: Stats = field(default_factory=Stats)
    # 按工况各自隔离的最近一轮结果，杜绝跨工况串染（全局单槽是误红与错位的根因之一）。
    _by_case_solve: dict[str, dict[str, Any]] = field(default_factory=dict)
    _by_case_asan: dict[str, dict[str, Any]] = field(default_factory=dict)
    _by_case_faults: dict[str, int] = field(default_factory=dict)
    _focus_case: str | None = None
    _bin_normal: Path | None = None
    _bin_asan: Path | None = None

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self.data = self.root / "data-run"
        self.data.mkdir(parents=True, exist_ok=True)
        self.cpp = self.root / "cpp"
        self.build_n = self.cpp / "build-normal"
        self.build_a = self.cpp / "build-asan"

    # ---- 兼容旧代码的只读视角：始终落在“当前焦点工况”那一轮，绝不跨工况借用 ----
    @property
    def _last_solve(self) -> dict[str, Any] | None:
        if self._focus_case is None:
            return None
        return self._by_case_solve.get(self._focus_case)

    @property
    def _last_asan(self) -> dict[str, Any] | None:
        if self._focus_case is None:
            return None
        return self._by_case_asan.get(self._focus_case)

    @property
    def focus_case(self) -> str | None:
        return self._focus_case

    def case_solve(self, case_id: str) -> dict[str, Any] | None:
        return self._by_case_solve.get(case_id)

    def case_asan(self, case_id: str) -> dict[str, Any] | None:
        return self._by_case_asan.get(case_id)

    def case_faults(self, case_id: str | None) -> int:
        if case_id is None:
            return self.stats.process_faults
        return self._by_case_faults.get(case_id, 0)

    def ensure_builds(self) -> dict[str, bool]:
        # 构建加锁：并发求解/安检不得同时触发同一构建目录的编译，避免半成品二进制导致的偶发误红。
        with _BUILD_LOCK:
            ok_n = self._cmake_build(self.build_n, asan=False)
            ok_a = self._cmake_build(self.build_a, asan=True)
            self._bin_normal = self.build_n / "wavecage_run"
            self._bin_asan = self.build_a / "wavecage_run"
            return {"普通编译": ok_n, "净化编译": ok_a}

    def _cmake_build(self, build_dir: Path, asan: bool) -> bool:
        build_dir.mkdir(parents=True, exist_ok=True)
        bin_path = build_dir / "wavecage_run"
        sources = [self.cpp / "CMakeLists.txt"]
        sources.extend(sorted((self.cpp / "src").glob("*.cpp")))
        sources.extend(sorted((self.cpp / "include").rglob("*.hpp")))
        newest_src = max((p.stat().st_mtime for p in sources if p.exists()), default=0.0)
        # 已是最新则跳过重建，避免每次求解都整套重编（既拖慢耗时门，也增加并发破坏风险）。
        if bin_path.exists() and bin_path.stat().st_mtime >= newest_src:
            return True
        cmake = [
            "cmake",
            "-S",
            str(self.cpp),
            "-B",
            str(build_dir),
            f"-DWAVECAGE_ASAN={'ON' if asan else 'OFF'}",
        ]
        r1 = subprocess.run(cmake, capture_output=True, text=True)
        if r1.returncode != 0:
            return False
        r2 = subprocess.run(
            ["cmake", "--build", str(build_dir), "-j"],
            capture_output=True,
            text=True,
        )
        return r2.returncode == 0 and bin_path.exists()

    def tool_status(self) -> dict[str, bool]:
        gpp = subprocess.run(["g++", "--version"], capture_output=True, text=True)
        cmake = subprocess.run(["cmake", "--version"], capture_output=True, text=True)
        built = self.ensure_builds()
        return {
            "编译器": gpp.returncode == 0,
            "构建器": cmake.returncode == 0,
            "普通二进制": built["普通编译"],
            "净化二进制": built["净化编译"],
        }

    def _parse_kv(self, text: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for line in text.splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
        disp = out.get("位移表", "")
        samples: list[dict[str, Any]] = []
        if disp:
            vals = [float(x) for x in disp.split(",") if x != ""]
            # sample up to 24 points evenly
            n = len(vals)
            step = max(1, n // 24)
            for i in range(0, n, step):
                samples.append({"序号": i, "位移": round(vals[i], 8)})
        yes = lambda s: s == "是"
        return {
            "工况编号": out.get("工况编号", ""),
            "工况标题": out.get("工况标题", ""),
            "总通过": yes(out.get("总通过", "否")),
            "空间步": float(out.get("空间步") or 0),
            "时间步": float(out.get("时间步") or 0),
            "稳定比": float(out.get("稳定比") or 0),
            "稳定比通过": yes(out.get("稳定比通过", "否")),
            "初能量": float(out.get("初能量") or 0),
            "末能量": float(out.get("末能量") or 0),
            "能量漂移": float(out.get("能量漂移") or 0),
            "能量通过": yes(out.get("能量通过", "否")),
            "最大对照误差": float(out.get("最大对照误差") or 0),
            "二范对照误差": float(out.get("二范对照误差") or 0),
            "对照通过": yes(out.get("对照通过", "否")),
            "耗时毫秒": float(out.get("耗时毫秒") or 0),
            "耗时通过": yes(out.get("耗时通过", "否")),
            "净化编译": yes(out.get("净化编译", "否")),
            "越界写": yes(out.get("越界写", "否")),
            "格点数": int(float(out.get("格点数") or 0)),
            "摘要": out.get("摘要", ""),
            "位移抽样": samples,
            "原始退出码": None,
        }

    def _fault_payload(self, case_id: str, summary: str, ms: float, asan: bool) -> dict[str, Any]:
        # 真正的非预期进程故障：全局与该工况各记一次。
        self.stats.process_faults += 1
        self._by_case_faults[case_id] = self._by_case_faults.get(case_id, 0) + 1
        payload = {
            "工况编号": case_id,
            "总通过": False,
            "摘要": summary,
            "耗时毫秒": round(ms, 3),
            "稳定比通过": False,
            "能量通过": False,
            "对照通过": False,
            "耗时通过": False,
            "安检净": False,
            "进程异常": True,
            "位移抽样": [],
        }
        if asan:
            payload["安检说明"] = "内存安检发现异常或进程非正常结束"
        else:
            payload["安检说明"] = "本次为普通编译，未跑净化安检"
        return payload

    def _run_bin(self, asan: bool, case_id: str, time_limit_ms: float) -> dict[str, Any]:
        with _BUILD_LOCK:
            self.ensure_builds()
        bin_path = self._bin_asan if asan else self._bin_normal
        assert bin_path is not None
        env = os.environ.copy()
        if asan:
            env["ASAN_OPTIONS"] = "halt_on_error=1:abort_on_error=1:detect_leaks=0"
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                [
                    str(bin_path),
                    "--case",
                    case_id,
                    "--format",
                    "kv",
                    "--time-limit-ms",
                    str(time_limit_ms),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=max(5.0, time_limit_ms / 1000.0 + 5.0),
            )
        except subprocess.TimeoutExpired:
            return self._fault_payload(case_id, "求解超时", (time.perf_counter() - t0) * 1000, asan)
        except OSError:
            return self._fault_payload(case_id, "进程未能启动", (time.perf_counter() - t0) * 1000, asan)

        ms = (time.perf_counter() - t0) * 1000
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""

        # 只承认 ASan 的规范错误标记；良性 intercept 提示等一律不算检出。
        asan_report = bool(_ASAN_ERROR_RE.search(stderr) or _ASAN_ERROR_RE.search(stdout))
        # 负退出码表示被信号终止（如 SIGABRT/SIGSEGV）。
        aborted = proc.returncode < 0

        parsed = self._parse_kv(stdout)
        parsed["工况编号"] = parsed.get("工况编号") or case_id
        parsed["耗时毫秒"] = round(ms, 3)
        parsed["原始退出码"] = proc.returncode

        # ASan 按设计捕获越界并 abort 是“预期内的安全机制生效”，不计进程异常；
        # 其余被信号打死且没有 ASan 报告的，才算非预期进程异常。
        unexpected_fault = aborted and not (asan and asan_report)
        parsed["进程异常"] = unexpected_fault
        if unexpected_fault:
            self.stats.process_faults += 1
            self._by_case_faults[case_id] = self._by_case_faults.get(case_id, 0) + 1

        if asan:
            # 净 = 没有 ASan 错误报告且进程未被信号中止。
            # 物理闸失败导致的正常非零退出（码 1 等）与内存安全无关，不得据此判红。
            clean = (not asan_report) and (not aborted)
            parsed["安检净"] = clean
            parsed["安检说明"] = (
                "内存安检未报非法访问" if clean else "内存安检发现异常或进程非正常结束"
            )
            if not clean:
                parsed["总通过"] = False
                if "安检红" not in (parsed.get("摘要") or ""):
                    parsed["摘要"] = (parsed.get("摘要") or "") + "；安检红"
        else:
            parsed["安检净"] = None
            parsed["安检说明"] = "本次为普通编译，未跑净化安检"

        return parsed

    def solve(self, case_id: str, time_limit_ms: float, *, move_focus: bool = True) -> dict[str, Any]:
        r = self._run_bin(False, case_id, time_limit_ms)
        self.stats.solve_count += 1
        self.stats.last_solve_ms = float(r.get("耗时毫秒") or 0)
        self._by_case_solve[case_id] = r
        if move_focus:
            self._focus_case = case_id
        return r

    def asan_run(self, case_id: str, time_limit_ms: float, *, move_focus: bool = True) -> dict[str, Any]:
        r = self._run_bin(True, case_id, time_limit_ms)
        self.stats.asan_count += 1
        self.stats.last_asan_ms = float(r.get("耗时毫秒") or 0)
        self._by_case_asan[case_id] = r
        if move_focus:
            self._focus_case = case_id
        return r
