"""手摇纸带琴裁接排程的纯算法内核（不依赖 Flask / SQLite）。

坐标约定
--------
纸带共 ``n`` 列，列编号 1..n。列间切口用“间隙编号”表示：

* 切口 ``x`` 位于第 ``x`` 列与第 ``x+1`` 列之间（``0 < x < n`` 时是列间位置）；
* ``x = 0`` 是纸带左端，``x = n`` 是纸带右端（两端始终可作为补段端点）；
* 补段 ``[a, b]``（``a < b``，两端都是可下刀切口）覆盖第 ``a+1 .. b`` 列，
  换纸列数（长度）为 ``b - a``；
* 接缝位置即补段落在纸带内部的端点（``0 < x < n``）。相邻接缝 ``x < y``
  之间隔着 ``y - x`` 列，因此“接缝最小间距 ``g`` 列”按 ``y - x >= g`` 校验。

求解方法
--------
把所有可下刀位置排序为 ``C[0..K-1]``（恒含 0 与 n）。补段按从左到右排列，
状态只需要“上一段右端切口的下标 i”：到达状态 i 时，所有列号 <= C[i] 的错孔
都已被覆盖（该数量由 C[i] 与错孔表确定性推出），且截至 C[i] 的接缝前缀已
逐对校验间距。转移枚举下一段 ``(p, q)``：必须覆盖最左未覆盖错孔、不得与已补
段列区间相交，并把新引入的接缝与历史接缝合并成链做相邻间距校验。边权为
``C[q]-C[p]``（换纸列数），DAG 上做最小费用 DP，平局取段数更少。最后对
最后一段右侧的历史接缝尾链做收尾校验。

n <= 500、切口 <= 501，状态数 O(K)，单状态候选 O(K^2) 但受“必须覆盖最左
未覆盖错孔”强约束，实测与随机暴力对拍一致（见 selftest.py）。
"""

from __future__ import annotations

import bisect
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import Iterable, Sequence

INF = 10**18


# ---------------------------------------------------------------------------
# 输入解析
# ---------------------------------------------------------------------------

def parse_int_list(text: str | Iterable[int], *, lo: int | None = None,
                   hi: int | None = None, what: str = "整数") -> list[int]:
    """解析逗号/顿号/分号/空白分隔的整数列表；传入可迭代对象时原样规整。"""
    if isinstance(text, (list, tuple)):
        raw = list(text)
    else:
        for sep in ("，", "、", ";", "；", "\n", "\t"):
            text = text.replace(sep, ",")
        raw = [tok for tok in str(text).split(",") if tok.strip() != ""]
    out: list[int] = []
    for tok in raw:
        if isinstance(tok, int):
            val = tok
        else:
            s = str(tok).strip()
            try:
                val = int(s)
            except ValueError as exc:
                raise ValueError(f"{what}格式不正确：{s!r} 不是整数") from exc
        if lo is not None and val < lo:
            raise ValueError(f"{what}不能小于 {lo}：{val}")
        if hi is not None and val > hi:
            raise ValueError(f"{what}不能大于 {hi}：{val}")
        out.append(val)
    return out


def build_cut_set(n: int, user_cuts: Sequence[int], *, include_edges: bool = True) -> list[int]:
    """归一化可下刀切口集合（排序去重，夹在 [0, n]）。"""
    cuts = {int(c) for c in user_cuts if 0 <= int(c) <= n}
    if include_edges:
        cuts.add(0)
        cuts.add(n)
    return sorted(cuts)


# ---------------------------------------------------------------------------
# 结果结构与校验
# ---------------------------------------------------------------------------

@dataclass
class PlanResult:
    ok: bool
    segments: list[tuple[int, int]] = field(default_factory=list)  # (a, b) 间隙坐标，左→右
    cost: int = 0
    seam_positions: list[int] = field(default_factory=list)        # 本次新产生的内部接缝
    reason: str | None = None
    minimal_gap_needed: int | None = None

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "segments": [{"start_cut": a, "end_cut": b,
                          "first_column": a + 1, "last_column": b,
                          "length": b - a} for a, b in self.segments],
            "cost": self.cost,
            "seam_positions": self.seam_positions,
            "reason": self.reason,
            "minimal_gap_needed": self.minimal_gap_needed,
        }


def chain_spacing_ok(positions: Sequence[int], gap: int) -> tuple[bool, tuple[int, int] | None]:
    """有序接缝序列中每对相邻接缝位置差必须 >= gap。"""
    for x, y in zip(positions, positions[1:]):
        if y - x < gap:
            return False, (x, y)
    return True, None


def all_seams_of(segments: Sequence[tuple[int, int]], n: int) -> list[int]:
    """补段的全部内部端点（去重排序；0/n 是纸带边不是接缝）。"""
    seams: set[int] = set()
    for a, b in segments:
        if 0 < a < n:
            seams.add(a)
        if 0 < b < n:
            seams.add(b)
    return sorted(seams)


def validate_full(segments: Sequence[tuple[int, int]], n: int, gap: int,
                  old_seams: Sequence[int] = (),
                  fixed_patches: Sequence[tuple[int, int]] = ()) -> tuple[bool, str | None]:
    """完整方案的独立复核：互不重叠、避开已补段、新旧接缝统一满足间距。"""
    segs = sorted(segments)
    for (a, b) in segs:
        if not (0 <= a < b <= n):
            return False, f"补段端点非法：[{a}, {b}]"
    for (a, b), (c, d) in zip(segs, segs[1:]):
        if b > c:
            return False, f"补段相互重叠：[{a},{b}] 与 [{c},{d}]"
    for a, b in segs:
        for ra, rb in fixed_patches:
            if not (b <= ra or a >= rb):
                return False, f"新补段 [{a},{b}] 与已补段 [{ra},{rb}] 相交"
    all_seams = sorted(set(old_seams) | set(all_seams_of(segs, n)))
    ok, bad = chain_spacing_ok(all_seams, gap)
    if not ok:
        return False, f"接缝间距不足：接缝 {bad[0]} 与 {bad[1]} 相差 {bad[1] - bad[0]} 列，小于要求 {gap}"
    return True, None


# ---------------------------------------------------------------------------
# 主求解
# ---------------------------------------------------------------------------

def solve(n: int, cuts: Sequence[int], defects: Sequence[int], min_gap: int,
          fixed_patches: Sequence[tuple[int, int]] = (),
          old_seams: Sequence[int] = ()) -> PlanResult:
    """求最小换纸列数的补段方案；不可行时返回 ok=False 与中文原因。"""
    if n < 1 or n > 500:
        return PlanResult(False, reason=f"总列数必须在 1..500 之间，收到 {n}")
    if min_gap < 0:
        return PlanResult(False, reason="接缝最小间距不能为负数")

    C = sorted(set(int(c) for c in cuts))
    if not C or C[0] != 0 or C[-1] != n:
        return PlanResult(False, reason="可下刀切口集合必须包含纸带两端 0 与 n")
    D = sorted({int(d) for d in defects if 1 <= int(d) <= n})
    fixed = [(int(a), int(b)) for a, b in fixed_patches if a < b]
    old = sorted(int(s) for s in old_seams if 0 < int(s) < n)

    result = _solve_dp(n, C, D, int(min_gap), fixed, old)
    if result.ok or result.reason:
        return result
    return _diagnose(n, C, D, int(min_gap), fixed, old)


def _solve_dp(n: int, C: Sequence[int], D: Sequence[int], G: int,
              fixed: Sequence[tuple[int, int]], old: Sequence[int]) -> PlanResult:
    """DP 内核。无解时返回 reason=None，由 solve() 交给 _diagnose 解释。"""
    K = len(C)

    # 历史接缝自身先核对（它们是既成事实）。
    ok, bad = chain_spacing_ok(old, G)
    if not ok:
        return PlanResult(
            False,
            reason=(f"既有接缝间距已不满足当前最小间距 {G} 列要求：接缝 {bad[0]} 与 {bad[1]} "
                    f"仅相隔 {bad[1] - bad[0]} 列。完工记录中的旧接缝无法移动，"
                    f"请调小“接缝最小间距”后重新排版。"),
            minimal_gap_needed=_minimal_gap_for_old(old),
        )

    # 错孔落在已补段列区间内：新补段依法不得进入已补段，结构上不可覆盖。
    trapped: list[int] = []
    for d in D:
        for ra, rb in fixed:
            if ra < d <= rb:
                trapped.append(d)
                break
    if trapped:
        cols = "、".join(str(d) for d in sorted(set(trapped)))
        return PlanResult(
            False,
            reason=(f"错孔列 {cols} 位于已完成补段范围内。按规则新补段必须避开已补段及其接缝，"
                    f"无法再用新纸覆盖这些错孔；待剪清单已撤下，完工记录保留。"
                    f"如确需处理，只能将该已补段作为整体返工（请在工坊记录中另行登记）。"),
        )

    cov = [bisect_right(D, c) for c in C]  # cov[i]：<= C[i] 的错孔数

    # 转移时校验“从上一状态尾接缝 L 到本段右端 b”这条新接缝链。
    def transition_ok(prev_i: int, p: int, q: int) -> tuple[bool, tuple[int, int] | None]:
        a, b = C[p], C[q]
        for ra, rb in fixed:
            if not (b <= ra or a >= rb):
                return False, ("fixed", (a, b))
        chain: list[int] = []
        if prev_i >= 0:
            L = C[prev_i]
            if 0 < L < n:
                chain.append(L)
            lower = L
        else:
            lower = -1
        for o in old:
            if o <= lower:
                continue
            if o > b:
                break
            chain.append(o)
        if 0 < a < n:
            chain.append(a)
        if 0 < b < n:
            chain.append(b)
        chain.sort()
        return chain_spacing_ok(chain, G)

    # dp[q] = 到达“末段右端切口下标 q”的最优 (换纸列数, 段数)
    dp_cost = [INF] * K
    dp_nseg = [0] * K
    parent: list[tuple[int, int] | None] = [None] * K  # parent[q] = (prev_i, p)

    def relax(q: int, prev_i: int, p: int, add_cost: int, add_n: int) -> None:
        base_cost = 0 if prev_i == -1 else dp_cost[prev_i]
        base_n = 0 if prev_i == -1 else dp_nseg[prev_i]
        if base_cost >= INF:
            return
        cand_cost = base_cost + add_cost
        cand_n = base_n + add_n
        if (cand_cost < dp_cost[q] or
                (cand_cost == dp_cost[q] and cand_n < dp_nseg[q])):
            dp_cost[q] = cand_cost
            dp_nseg[q] = cand_n
            parent[q] = (prev_i, p)

    # 首段（虚拟状态 -1）：覆盖 D[0]。
    if D:
        d0 = D[0]
        p_max = bisect_left(C, d0) - 1  # C[p] < d0
        q_min = bisect_left(C, d0)      # C[q] >= d0
        for p in range(0, p_max + 1):
            for q in range(max(q_min, p + 1), K):
                ok_t, _bad = transition_ok(-1, p, q)
                if ok_t:
                    relax(q, -1, p, C[q] - C[p], 1)

        # 后续状态按右端下标递增处理（边总是指向更大的 q，构成 DAG）。
        m_defects = len(D)
        for i in range(K):
            if dp_cost[i] >= INF or cov[i] >= m_defects:
                continue  # 无可达路径，或错孔已全部覆盖（终点候选另行收尾校验）
            d = D[cov[i]]
            p_lo = i  # 新段左端不得早于上一段右端
            p_max = bisect_left(C, d) - 1
            q_min = bisect_left(C, d)
            for p in range(p_lo, p_max + 1):
                for q in range(max(q_min, p + 1), K):
                    ok_t, _bad = transition_ok(i, p, q)
                    if ok_t:
                        relax(q, i, p, C[q] - C[p], 1)

    # 汇总可行终点：所有错孔已覆盖，且最后一段右侧的历史接缝尾链合格。
    best_q = -1
    best_key: tuple[int, int] | None = None
    for q in range(K):
        if dp_cost[q] >= INF or cov[q] < len(D):
            continue
        tail: list[int] = []
        L = C[q]
        if 0 < L < n:
            tail.append(L)
        tail.extend(o for o in old if o > L)
        ok_t, _bad = chain_spacing_ok(tail, G)
        if not ok_t:
            continue
        key = (dp_cost[q], dp_nseg[q])
        if best_key is None or key < best_key:
            best_key = key
            best_q = q

    if best_q < 0:
        return PlanResult(False)  # 交由 solve() -> _diagnose 给出原因

    # 重建路径。
    segments: list[tuple[int, int]] = []
    cur = best_q
    while True:
        par = parent[cur]
        if par is None:  # 理论上不会发生
            return PlanResult(False, reason="排程内部错误：路径重建失败")
        prev_i, p = par
        segments.append((C[p], C[cur]))
        if prev_i == -1:
            break
        cur = prev_i
    segments.reverse()

    # 独立全量复核兜底。
    ok_full, err = validate_full(segments, n, G, old, fixed)
    if not ok_full:
        return PlanResult(False, reason=f"排程复核未通过：{err}")

    seams = all_seams_of(segments, n)
    return PlanResult(ok=True, segments=segments, cost=sum(b - a for a, b in segments),
                      seam_positions=seams)


def _minimal_gap_for_old(old: Sequence[int]) -> int:
    """让既有接缝链自身合格所需的最小间距（相邻差的最大值，无接缝对则 0）。"""
    if len(old) < 2:
        return 0
    return max(y - x for x, y in zip(old, old[1:]))


def _diagnose(n: int, C: Sequence[int], D: Sequence[int], G: int,
              fixed: Sequence[tuple[int, int]], old: Sequence[int]) -> PlanResult:
    """DP 无解时区分“结构覆盖不了”与“间距太严/被迫重合”，给出可操作原因。"""
    # 1) 放开间距（G=0）再跑内核：若仍无解，是切口/已补段导致的结构问题。
    relaxed = _solve_dp(n, C, D, 0, fixed, old)
    if not relaxed.ok:
        # 定位第一个连“任意单段覆盖 + 避开已补段”都做不到的错孔列。
        for d in D:
            coverable = False
            for p, a in enumerate(C):
                if a >= d:
                    break
                for q in range(p + 1, len(C)):
                    b = C[q]
                    if b < d:
                        continue
                    if all(b <= ra or a >= rb for ra, rb in fixed):
                        coverable = True
                        break
                if coverable:
                    break
            if not coverable:
                hint = ("（该列附近被已补段或其接缝边界限制，且现有可下刀位置无法在不相交的情况下包住它）"
                        if fixed else
                        "（现有可下刀位置无法组成覆盖该列的补段端点）")
                return PlanResult(False, reason=f"错孔列 {d} 无法用给定可下刀位置组成合法补段覆盖{hint}。")
        return PlanResult(False, reason="在当前切口与已补段限制下无法覆盖全部错孔。")

    # 2) 结构可行但当前间距无解：二分求“可行的最小间距”（可行性随 G 单调）。
    lo, hi, best_g = 0, n, 0
    while lo <= hi:
        mid = (lo + hi) // 2
        trial = _solve_dp(n, C, D, mid, fixed, old)
        if trial.ok:
            best_g = mid
            hi = mid - 1
        else:
            lo = mid + 1

    scope = "含新旧接缝" if old else "各补段接缝"
    if best_g == 0 and G > 0:
        return PlanResult(
            False,
            reason=(f"覆盖全部错孔在几何上可行，但有补段端点被迫与既有接缝或另一接缝落在同一切口"
                    f"（相邻接缝间距为 0 列）；在最小间距 {G} 列的要求下无法排开。"
                    f"请在冲突位置附近增加可下刀的列间位置（让新补段端点能错开旧接缝），"
                    f"或调小接缝最小间距；若冲突来自已补段边界，需对该已补段另行返工登记。"),
            minimal_gap_needed=0,
        )
    return PlanResult(
        False,
        reason=(f"覆盖全部错孔在几何上可行，但接缝最小间距 {G} 列过严：在现有可下刀位置下，"
                f"{scope}相邻接缝至少需要约 {best_g} 列间距才能排开。"
                f"请调小接缝最小间距、增加可下刀位置（在更合适的列间补刀），"
                f"或（重排场景）登记与旧接缝冲突的已补段返工。"),
        minimal_gap_needed=best_g,
    )
