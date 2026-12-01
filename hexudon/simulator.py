"""Simulator: nguồn chân lý duy nhất về luật trong ngày.

Mô hình bước theo Q&A Q6 và tài liệu bổ sung 補足資料 của ban tổ chức:

    bước 0      : chỉ pha HÀNH ĐỘNG
    bước 1..N-1 : pha PHẢN ÁNH rồi pha HÀNH ĐỘNG
    bước N      : chỉ pha PHẢN ÁNH

Pha phản ánh xử lý đúng thứ tự:
    1. trừ nhiên liệu (theo địa hình ô nguồn)
    2. áp dụng di chuyển
    3. thu udon (tranh kho theo chỉ số agent)
    4. tiếp nhiên liệu (xe tiếp cùng ô -> nạp đầy)
    5. cập nhật giao thông (đếm ô sau khi di chuyển)

Một đội được mô phỏng độc lập với đội khác: kho riêng, tiếp nhiên liệu chỉ trong
đội, đi chung ô là hợp lệ. Giao thông cộng dồn giữa các đội nằm ở tầng trên.

Xăng được kiểm và trừ lúc bước đi hoàn tất, sau mọi lần nạp trong lúc đi: ví dụ
chính thức có xe A nhận lệnh rời ô đường khi chỉ còn 1 xăng, được xe tiếp nạp
giữa chừng, và bài vẫn hợp lệ. Câu chữ của đề ("đưa ra chỉ dẫn di chuyển khi
không đủ nhiên liệu → không hợp lệ", cases 7.2, 11.9) đọc chặt hơn; `strict_fuel`
kiểm thêm lúc nhận lệnh để bài của ta hợp lệ theo cả hai cách hiểu.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import rules
from .model import AgentState, MatchConfig


@dataclass
class PlanError:
    code: str
    agent: int
    token_index: int
    step: int          # bước mà lệnh được phát (pha hành động)
    detail: str = ""

    def __str__(self):
        return f"{self.code}(agent={self.agent}, token={self.token_index}, step={self.step}) {self.detail}"


@dataclass
class DayResult:
    ok: bool
    error: Optional[PlanError] = None
    end_pos: List[int] = field(default_factory=list)
    end_fuel: List[int] = field(default_factory=list)
    collections: List[Tuple[int, int, int]] = field(default_factory=list)  # (bước, agent, spot idx)
    stay: Dict[int, int] = field(default_factory=dict)                     # ô -> số stay step của đội
    stocks_left: List[int] = field(default_factory=list)
    brands: Set[int] = field(default_factory=set)                          # loại udon thu hôm nay

    @property
    def servings(self) -> int:
        return len(self.collections)


def _normalise_plan(plan, n_agents) -> Optional[PlanError]:
    if not isinstance(plan, (list, tuple)) or len(plan) != n_agents:
        return PlanError(rules.E_BAD_FORMAT, -1, -1, -1, f"cần {n_agents} dãy hành động")
    for i, seq in enumerate(plan):
        if not isinstance(seq, (list, tuple)):
            return PlanError(rules.E_BAD_FORMAT, i, -1, -1, "dãy hành động không phải list")
        for k, tok in enumerate(seq):
            if not isinstance(tok, int) or isinstance(tok, bool):
                return PlanError(rules.E_BAD_FORMAT, i, k, -1, f"token không phải số nguyên: {tok!r}")
            if tok > 5:
                return PlanError(rules.E_BAD_FORMAT, i, k, -1, f"token ngoài phạm vi: {tok}")
    return None


def run_day(
    config: MatchConfig,
    steps: int,
    agents: Sequence[AgentState],
    plan: Sequence[Sequence[int]],
    stocks: Sequence[int],
    road_status: Optional[Dict[int, int]] = None,
    trace: Optional[list] = None,
    strict_fuel: bool = False,
) -> DayResult:
    """Chạy một ngày cho MỘT đội. Trả DayResult; ok=False kèm lỗi đầu tiên gặp phải.

    `trace`, nếu có, nhận (bước, vị trí, nhiên liệu) ở bước 0 và sau pha phản
    ánh của mỗi bước 1..N — đúng các frame replay server gửi cho đội mình.
    Không đổi kết quả.

    `strict_fuel=True` còn đòi xe tuần tra đủ xăng ngay lúc NHẬN lệnh đi, không
    trông vào xe tiếp tới nạp trong lúc đang đi. Planner bật nó; server giả,
    đối chiếu replay và golden test giữ mặc định đúng ví dụ chính thức.
    """
    n = len(agents)
    err = _normalise_plan(plan, n)
    if err is not None:
        return DayResult(ok=False, error=err)

    road_status = road_status or {}
    cells = config.cells
    neighbors = config.neighbors
    spot_at = config.spot_index_at
    fuel_limit = config.fuel_limits

    pos = [a.pos for a in agents]
    fuel = [a.fuel for a in agents]
    kind = [a.kind for a in agents]
    cursor = [0] * n
    # pending[i] = (bước kết thúc, ô đích hoặc -1 nếu đợi, ô nguồn, chỉ số token, bước phát lệnh)
    pending: List[Optional[Tuple[int, int, int, int, int]]] = [None] * n
    collected: List[Set[int]] = [set() for _ in range(n)]
    stocks = list(stocks)
    stay: Dict[int, int] = {}
    collections: List[Tuple[int, int, int]] = []
    if trace is not None:
        trace.append((0, list(pos), list(fuel)))

    def cell_step_cost(cell: int) -> int:
        terrain = cells[cell]
        if terrain == rules.ROAD:
            return rules.STEP_ROAD[road_status.get(cell, rules.SMOOTH)]
        return rules.step_cost(terrain)

    def issue(i: int, t: int) -> Optional[PlanError]:
        """Pha hành động: nhận lệnh kế tiếp cho agent i tại bước t."""
        seq = plan[i]
        k = cursor[i]
        if k >= len(seq):
            return PlanError(rules.E_STEP_OVERFLOW, i, k, t, "hết lệnh nhưng ngày chưa kết thúc")
        tok = seq[k]
        cursor[i] = k + 1
        if tok < 0:
            wait = -tok
            if t + wait > steps:
                return PlanError(rules.E_STEP_OVERFLOW, i, k, t, f"đợi {wait} bước vượt quá ngày")
            pending[i] = (t + wait, -1, pos[i], k, t)
            return None
        if tok < 0 or tok > 5:
            return PlanError(rules.E_BAD_FORMAT, i, k, t, f"hướng không hợp lệ: {tok}")
        src = pos[i]
        dst = neighbors[src][tok]
        if dst < 0:
            return PlanError(rules.E_NOT_ADJACENT, i, k, t, f"ra ngoài bản đồ từ ô {src} hướng {tok}")
        if cells[dst] == rules.POND:
            return PlanError(rules.E_POND, i, k, t, f"ô đích {dst} là ao")
        cost = cell_step_cost(src)
        if cost == rules.IMPASSABLE:
            return PlanError(rules.E_POND, i, k, t, f"đang ở ao {src}")
        if t + cost > steps:
            return PlanError(rules.E_STEP_OVERFLOW, i, k, t, f"cần {cost} bước, còn {steps - t}")
        if strict_fuel and kind[i] == rules.PATROL:
            need = rules.fuel_cost(cells[src])
            if fuel[i] < need:
                return PlanError(rules.E_NO_FUEL, i, k, t,
                                 f"lúc nhận lệnh cần {need}, còn {fuel[i]} tại ô {src}")
        pending[i] = (t + cost, dst, src, k, t)
        return None

    # bước 0: chỉ pha hành động
    for i in range(n):
        e = issue(i, 0)
        if e is not None:
            return DayResult(ok=False, error=e)

    patrols = [i for i in range(n) if kind[i] == rules.PATROL]
    cars = [i for i in range(n) if kind[i] == rules.REFUEL]
    everyone = range(n)
    t = 1
    while t <= steps:
        # 1. trừ nhiên liệu
        for i in patrols:
            p = pending[i]
            if p is None or p[0] != t or p[1] < 0:
                continue
            cost = rules.fuel_cost(cells[p[2]])
            if fuel[i] < cost:
                return DayResult(
                    ok=False,
                    error=PlanError(rules.E_NO_FUEL, i, p[3], p[4], f"cần {cost}, còn {fuel[i]} tại ô {p[2]}"),
                )
            fuel[i] -= cost
        # 2. áp dụng di chuyển
        for i in everyone:
            p = pending[i]
            if p is not None and p[0] == t and p[1] >= 0:
                pos[i] = p[1]
        # 3. thu udon, theo chỉ số agent
        for i in patrols:
            s = spot_at.get(pos[i])
            if s is None or s in collected[i] or stocks[s] <= 0:
                continue
            stocks[s] -= 1
            collected[i].add(s)
            collections.append((t, i, s))
        # 4. tiếp nhiên liệu
        if cars:
            refuel_cells = {pos[i] for i in cars}
            for i in patrols:
                if pos[i] in refuel_cells:
                    fuel[i] = fuel_limit
        # 5. cập nhật giao thông
        for i in everyone:
            c = pos[i]
            stay[c] = stay.get(c, 0) + 1
        if trace is not None:
            trace.append((t, list(pos), list(fuel)))
        # dọn pending đã xong
        for i in everyone:
            if pending[i] is not None and pending[i][0] == t:
                pending[i] = None
        # pha hành động (bước cuối không có)
        if t < steps:
            for i in everyone:
                if pending[i] is None:
                    e = issue(i, t)
                    if e is not None:
                        return DayResult(ok=False, error=e)
            if trace is None:
                # tới bước có lệnh kết thúc tiếp theo: các bước ở giữa vị trí và xăng không
                # đổi, không thu thêm (kho trong ngày chỉ giảm, đã xét ở bước t) và không nạp
                # thêm, chỉ cộng lượt dừng. Kết quả giống hệt mô phỏng từng bước (18/11/2026)
                nxt = min(p[0] for p in pending if p is not None)
                gap = nxt - t - 1
                if gap > 0:
                    for i in everyone:
                        c = pos[i]
                        stay[c] = stay.get(c, 0) + gap
                    t = nxt
                    continue
        t += 1

    # thừa lệnh cũng là sai định dạng ngày
    for i in range(n):
        if cursor[i] < len(plan[i]):
            return DayResult(
                ok=False,
                error=PlanError(rules.E_STEP_OVERFLOW, i, cursor[i], steps, "còn lệnh thừa sau khi hết ngày"),
            )

    brands = {config.spots[s].brand for (_, _, s) in collections}
    return DayResult(
        ok=True,
        end_pos=pos,
        end_fuel=fuel,
        collections=collections,
        stay=stay,
        stocks_left=stocks,
        brands=brands,
    )


def validate(config, steps, agents, plan, stocks, road_status=None,
             strict_fuel: bool = False) -> Optional[PlanError]:
    """Chỉ kiểm hợp lệ, bỏ kết quả."""
    return run_day(config, steps, agents, plan, stocks, road_status, strict_fuel=strict_fuel).error


def wait_plan(n_agents: int, steps: int) -> List[List[int]]:
    """Kế hoạch đứng yên cả ngày: luôn hợp lệ."""
    return [[-steps] for _ in range(n_agents)]


def fit_plan(config: MatchConfig, steps: int, agents: Sequence[AgentState], plan: Sequence[Sequence[int]],
             stocks: Sequence[int], road_status: Optional[Dict[int, int]] = None,
             max_rounds: int = 200) -> Optional[List[List[int]]]:
    """Vá một bài cho vừa trạng thái thật, khi đường đông/tắc khác lúc lập (bài lập sẵn, 01/12/2026).

    Lặp mô phỏng; gặp lỗi bước hoặc xăng ở (xe i, lệnh k, bước t) thì giữ k lệnh đầu của xe i và
    cho xe chờ từ bước t tới hết ngày; xe hết lệnh sớm (đường nhanh hơn) thì chờ nốt. Xe khác giữ
    nguyên, nên phần lớn bài vẫn còn. Trả None nếu không vá được (lỗi khác: ao, ra ngoài bản đồ)."""
    work = [list(seq) for seq in plan]
    fixable = (rules.E_STEP_OVERFLOW, rules.E_NO_FUEL)
    for _ in range(max_rounds):
        res = run_day(config, steps, agents, work, stocks, road_status)
        if res.ok:
            return compact_plan(work)
        err = res.error
        if err is None or err.code not in fixable or not 0 <= err.agent < len(work) or err.step < 0:
            return None
        k = max(0, min(err.token_index, len(work[err.agent])))
        left = steps - err.step
        work[err.agent] = work[err.agent][:k] + ([-left] if left > 0 else [])
    return None


def compact_plan(plan: Sequence[Sequence[int]]) -> List[List[int]]:
    """Gộp các lệnh chờ liền nhau: [-3, -5] thành [-8]. Kết quả mô phỏng không đổi.

    Theo Formats, -15 là chờ 15 bước, nên không cần gửi nhiều lệnh chờ rời (cases 11.5).
    """
    out: List[List[int]] = []
    for seq in plan:
        merged: List[int] = []
        for tok in seq:
            if tok < 0 and merged and merged[-1] < 0:
                merged[-1] += tok
            else:
                merged.append(tok)
        out.append(merged)
    return out


def idle_plan(config: MatchConfig, agents: Sequence[AgentState], steps: int,
              road_status: Optional[Dict[int, int]] = None) -> List[List[int]]:
    """Bài dự phòng: đứng yên cả ngày, trừ xe đang ở ô đường thì bước sang ô kề trước.

    Đứng cả ngày trên ô đường để lại `steps` bước lưu lượng, đủ làm ô đó tắc hai
    ngày sau (cases 11.4, 7.10). Xe sang ô đồng bằng kề bên, không có thì ô núi,
    nếu đủ bước và (xe tuần tra) đủ xăng. Bài được kiểm chặt; sai thì trả wait_plan.
    """
    road_status = road_status or {}
    plan: List[List[int]] = []
    for agent in agents:
        seq = [-steps]
        if config.cells[agent.pos] == rules.ROAD:
            cost = rules.STEP_ROAD[road_status.get(agent.pos, rules.SMOOTH)]
            fuel_ok = agent.kind != rules.PATROL or agent.fuel >= rules.FUEL_ROAD
            best = None
            for direction, nb in enumerate(config.neighbors[agent.pos]):
                rank = {rules.PLAIN: 0, rules.MOUNTAIN: 1}.get(config.cells[nb]) if nb >= 0 else None
                if rank is not None and (best is None or rank < best[0]):
                    best = (rank, direction)
            if best is not None and fuel_ok and cost <= steps:
                seq = [best[1]] + ([-(steps - cost)] if steps > cost else [])
        plan.append(seq)
    check = run_day(config, steps, agents, plan, [s.stocks for s in config.spots], road_status,
                    strict_fuel=True)
    return plan if check.ok else wait_plan(len(agents), steps)


def road_status_from_history(config: MatchConfig, stay_history: Sequence[Dict[int, int]]) -> Dict[int, int]:
    """Trạng thái đường cho ngày kế, từ stay-step CỘNG DỒN MỌI ĐỘI của tối đa 2 ngày trước."""
    status: Dict[int, int] = {}
    recent = list(stay_history)[-2:]
    players = max(1, config.players)
    for cell in config.road_cells:
        volume = sum(day.get(cell, 0) for day in recent) / players
        status[cell] = rules.road_status_for(volume, config.busy_threshold, config.jammed_threshold)
    return status
