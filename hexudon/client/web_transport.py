"""Kênh truyền cho server thi hexudon.hairbui76.id.vn: contest và practice.

Contest (Mock Contest, thi thật): nhiều đội chung bàn, có giờ; gửi bài an toàn
rồi gửi lại bài tốt hơn tới sát hạn. Practice: mỗi đội một bản tự nhịp, mỗi lần
nộp là chốt ngày, nên chỉ gửi đúng một lần mỗi ngày.

Điều đã đo trên server thật (2026-09-21) mà kênh này dựa vào:
- /day trả 409 "no day is open yet" lúc chọn xe và giữa hai ngày: đó là "chưa
  mở", không bao giờ là hết trận;
- hạn trong /state là số giây CÒN LẠI, nên không phụ thuộc đồng hồ máy;
- bản đồ bị giấu (board_withheld) tới khi cửa sổ chọn xe mở;
- /practice/score chỉ nhận ID ghép "<câu>:<đội>".
"""

import json
import os
import queue
import threading
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .. import rules
from ..model import Ack, AgentState, DayState, MatchConfig, ProtocolError
from ..simulator import wait_plan
from .net import Response
from .replay_check import check as check_replay
from .transport import MatchEnded, SelectionWindow, Transport
from .web_api import FINISHED, IN_PROGRESS, SELECTING, GameStatus, WebApi, error_detail
from .web_games import PRACTICE, GameRef

#: dậy trước khi cửa sổ chọn xe mở ngần này giây (website cũng tải lại bản đồ sớm 15 s)
WAKE_BEFORE_WINDOW = 15.0
#: mỗi giấc chờ tối đa ngần này, để vẫn thấy BTC reset hay dời giờ
MAX_NAP = 30.0
#: chế độ nhanh (có bài lập sẵn): nhịp hỏi /state quanh giờ mở ngày (dưới 0,2 s có thể bị 429)
FAST_POLL = 0.2
#: chế độ nhanh: ngủ tới trước giờ mở dự kiến ngần này giây rồi hỏi theo FAST_POLL
FAST_WAKE = 0.3
#: nhịp gửi lại request và đọc lại .env khi token bị từ chối
TOKEN_RETRY_SECONDS = 5.0
RETRY_SECONDS = 0.3
#: giờ dành riêng cho POST vai trò trước khi cửa sổ đóng: một cuộc gọi 5 s cộng lề thử lại
SELECTION_SEND_RESERVE = 6.0
#: sau trận không còn hạn nào: /result và /replay được chờ lâu hơn hạn mỗi cuộc gọi
POST_MATCH_TIMEOUT = 30.0
#: server quá tải (mock test 30/11/2026: /state timeout suốt 105 s của cửa sổ chọn xe, nên lỡ chọn
#: xe; mất trọn một ngày). /state lỗi liền HEDGE_AFTER lần thì "hỏi chồng": cứ HEDGE_GAP giây gửi
#: thêm một yêu cầu, mỗi yêu cầu chờ tới HEDGE_TIMEOUT, tối đa HEDGE_MAX yêu cầu cùng lúc, lấy câu
#: trả lời đầu tiên. Server chậm hơn hạn một lần gọi (5 s) vẫn trả lời được
HEDGE_AFTER = 2
HEDGE_GAP = 1.5
HEDGE_TIMEOUT = 15.0
HEDGE_MAX = 4
#: /state lỗi ngần này lần liền lúc chờ cửa sổ chọn xe thì hỏi thẳng /config: có bản đồ thì chọn
#: xe theo startsAt của config, không chờ /state
BLIND_CONFIG_AFTER = 2
#: có bài lập sẵn: quá giờ mở ngày dự kiến ngần này giây thì POST thẳng bài đó, KHÔNG chờ /state.
#: 30/11 (1addebd7) lúc mở ngày /state mất 3–5 s (mọi đội cùng hỏi), bot POST ở +4 đến +5 s. Server
#: chỉ nhận bài của đúng ngày đang mở, nên gửi sớm chỉ bị từ chối rồi thử lại: trong
#: BLIND_FAST_WINDOW giây đầu cứ BLIND_RETRY_FAST giây một lần, sau đó BLIND_RETRY giây; tối đa
#: BLIND_MAX_TRIES lần mỗi ngày (đề: nộp quá nhiều có thể bị coi là phá)
BLIND_AFTER = 0.2
BLIND_RETRY_FAST = 0.3
BLIND_FAST_WINDOW = 4.0
BLIND_RETRY = 2.0
BLIND_MAX_TRIES = 12


def score_of(result: Optional[dict], team_id: Optional[int]) -> Optional[dict]:
    """(L, D, Q), hạng và số ngày đã nộp của đội, đọc từ /result hoặc /practice/score."""
    if not isinstance(result, dict) or team_id is None:
        return None
    detail = (result.get("detail") or {}).get(str(team_id))
    if not isinstance(detail, dict):
        return None
    ranking = [str(t) for t in result.get("ranking") or []]
    return {"L": int(detail.get("distinct_types") or 0),
            "D": int(detail.get("cumulative_daily_types") or 0),
            "Q": int(detail.get("total_servings") or 0),
            "rank": ranking.index(str(team_id)) + 1 if str(team_id) in ranking else None,
            "teams": len(ranking),
            "days_submitted": detail.get("days_submitted")}


def _cloudflare(resp: Response) -> bool:
    return resp.status == 403 and "1010" in error_detail(resp.payload)


def _retry_after(resp: Response) -> Optional[float]:
    for key, value in (resp.headers or {}).items():
        if key.lower() == "retry-after":
            try:
                return max(0.0, float(value))
            except ValueError:
                return None
    return None


def _rejected(payload) -> bool:
    """Server có thể báo lỗi luật trong thân mà vẫn trả 2xx."""
    if not isinstance(payload, dict):
        return False
    return payload.get("ok") is False or str(payload.get("reason", "")).upper().startswith("E_")


def _accepted(resp: Response) -> bool:
    """Được nhận: 2xx VÀ thân không báo lỗi luật."""
    payload = resp.payload if isinstance(resp.payload, dict) else None
    return 200 <= resp.status < 300 and not _rejected(payload)


class WebTransport(Transport):
    """Một câu trên server web; mỗi tiến trình bot giữ đúng một đối tượng này."""

    def __init__(self, api: WebApi, ref: GameRef, team_id: Optional[int], *,
                 keep: bool = False, live: bool = False,
                 poll_seconds: float = 0.5, give_up_seconds: float = 120.0,
                 token_reload: Optional[Callable[[], bool]] = None, token_var: str = "token",
                 log: Optional[Callable[[str], None]] = None,
                 replay: Optional[Callable[[dict], None]] = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.practice = ref.mode == PRACTICE
        if live and self.practice:
            raise ValueError("--live không bao giờ chơi practice")
        self.api = api
        self.ref = ref
        self.team_id = team_id
        self.keep = keep
        self.poll_seconds = poll_seconds
        self.give_up_seconds = give_up_seconds
        self.token_reload = token_reload or (lambda: False)
        self.token_var = token_var
        self.log = log or (lambda msg: None)
        self.replay = replay or (lambda entry: None)
        self.clock = clock
        self.sleep = sleep
        #: practice: mỗi lần nộp là chốt ngày, nên session chỉ được gửi một lần
        self.supports_resubmit = not self.practice
        #: wait_day_state(fast=True): dựng trạng thái ngày thẳng từ /state (bỏ một lượt GET /day)
        self.supports_fast_state = not self.practice
        #: thứ tự các đội khác trong /day gần nhất (others theo đúng thứ tự đó ở chế độ nhanh)
        self._others_ids: Optional[List[str]] = None
        self.config: Optional[MatchConfig] = None
        self.window: Optional[SelectionWindow] = None
        self.selection_limit: Optional[float] = None
        self.kinds: Optional[List[int]] = None
        self.last_day = -1
        self.accepted_plans: Dict[int, List[List[int]]] = {}
        #: theo ngày: số bài server đã nhận từ chính bot này, số lần POST bài (cả lần mất phản hồi,
        #: thử lại), và giờ (clock) nhận bài cuối
        self._own_submits: Dict[int, int] = {}
        self._own_tries: Dict[int, int] = {}
        self._own_last_at: Dict[int, float] = {}
        #: ngày có client khác nộp bài cho đội (26/11): ngày -> {"server": N, "bot": M, ...}
        self.foreign_submits: Dict[int, dict] = {}
        self.result: Optional[dict] = None
        self._bare: set = set()          # endpoint practice đã phải lùi về ID trần
        self._sent_at = 0.0              # mốc ngay trước lời gọi gần nhất
        #: số lần /state lỗi liền (HEDGE_AFTER)
        self._state_fails = 0
        #: ngày -> bài đã POST thẳng khi /state không trả lời (server đã nhận)
        self.blind_sent: Dict[int, List[List[int]]] = {}
        self._blind_next: Dict[int, float] = {}
        self._blind_tries: Dict[int, int] = {}
        #: ngày -> số lần POST mất phản hồi (có thể đã tới server)
        self.unknown_posts: Dict[int, int] = {}

    # ---- tầng gọi ----

    def _gid(self, endpoint: str) -> str:
        """Practice dùng ID ghép "<câu>:<đội>" (/practice/score chỉ nhận kiểu này)."""
        if self.practice and self.team_id is not None and endpoint not in self._bare:
            return f"{self.ref.game_id}:{self.team_id}"
        return self.ref.game_id

    def _call(self, endpoint: str, fn: Callable[[str], Response],
              deadline: Optional[float] = None) -> Response:
        """Gọi một endpoint với game_id đúng kiểu; tự lo 401/403 (gửi lại, đọc lại .env) và 429."""
        backoff = 1.0
        waited = 0.0          # số giây đã ngủ vì token bị từ chối, trong riêng lời gọi này
        while True:
            gid = self._gid(endpoint)
            self._sent_at = self.clock()
            resp = fn(gid)
            if resp.status == 404 and gid != self.ref.game_id:
                self.log(f"{endpoint}: ID ghép bị 404, thử ID câu trần")
                self._bare.add(endpoint)
                continue
            if _cloudflare(resp):
                raise MatchEnded("Cloudflare chặn chữ ký của bot (403, error code 1010)")
            if resp.status in (401, 403):
                # có khi chỉ thoáng qua: gửi lại đúng request này, có token mới trong .env thì dùng luôn
                if not waited:
                    self.log(f"server từ chối token (HTTP {resp.status}) — lấy token mới trên website "
                             f"(icon 🔑) rồi cập nhật {self.token_var} trong .env; bot đang chờ và tự đọc lại")
                if waited >= self.give_up_seconds:
                    raise MatchEnded(f"token vẫn bị từ chối sau {self.give_up_seconds:.0f}s thử lại")
                self.sleep(TOKEN_RETRY_SECONDS)
                waited += TOKEN_RETRY_SECONDS
                if self.token_reload():
                    self.log("đã đọc được token mới, chơi tiếp")
                continue
            if resp.status == 429:
                wait = _retry_after(resp)
                wait = backoff if wait is None else wait
                if deadline is not None and time.monotonic() + wait >= deadline:
                    return resp
                self.sleep(wait)
                backoff = min(backoff * 2, 5.0)
                continue
            return resp

    def _hedged(self, endpoint: str, fn: Callable[[str], Response]) -> Tuple[Response, float]:
        """Hỏi chồng (server quá tải): cứ HEDGE_GAP giây gửi thêm một yêu cầu (tối đa HEDGE_MAX),
        trả câu trả lời dứt khoát đầu tiên (không phải lỗi mạng/5xx) cùng mốc trước yêu cầu ĐẦU
        TIÊN: hạn tính từ mốc đó chỉ có thể sớm hơn thật. Các yêu cầu còn treo bị bỏ rơi."""
        results: "queue.Queue" = queue.Queue()
        first_sent = self.clock()

        def worker() -> None:
            try:
                results.put(self._call(endpoint, fn))
            except Exception as exc:          # MatchEnded (Cloudflare, token) phải tới người gọi
                results.put(exc)

        launched, done = 0, 0
        last = Response(0)
        next_at = time.monotonic()
        while True:
            if launched < HEDGE_MAX and time.monotonic() >= next_at:
                threading.Thread(target=worker, daemon=True).start()
                launched += 1
                next_at = time.monotonic() + HEDGE_GAP
            wait = max(0.01, next_at - time.monotonic()) if launched < HEDGE_MAX else HEDGE_TIMEOUT + 1.0
            try:
                item = results.get(timeout=wait)
            except queue.Empty:
                if launched >= HEDGE_MAX:
                    return last, first_sent
                continue
            done += 1
            if isinstance(item, Exception):
                raise item
            last = item
            if item.status != 0 and item.status < 500:
                return item, first_sent
            if done >= launched and launched >= HEDGE_MAX:
                return last, first_sent

    def _status(self) -> Optional[GameStatus]:
        if self._state_fails >= HEDGE_AFTER:
            resp, sent_at = self._hedged("state", lambda gid: self.api.state(gid, timeout=HEDGE_TIMEOUT))
        else:
            resp = self._call("state", self.api.state)
            sent_at = self._sent_at
        if resp.status == 200 and isinstance(resp.payload, dict):
            if self._state_fails >= HEDGE_AFTER:
                self.log(f"/state trả lời lại sau {self._state_fails} lần lỗi")
            self._state_fails = 0
            st = GameStatus.from_json(resp.payload, self.team_id)
            # mốc TRƯỚC khi gọi: hạn tính ra chỉ có thể sớm hơn thật, không bao giờ muộn hơn
            st.read_at = sent_at
            self._check_foreign(st)
            return st
        if resp.status == 404:
            raise MatchEnded(f"không có câu {self.ref.game_id} (HTTP 404: {error_detail(resp.payload)})")
        self._state_fails += 1
        if self._state_fails == HEDGE_AFTER:
            self.log(f"/state lỗi {HEDGE_AFTER} lần liền: chuyển sang hỏi chồng "
                     f"(mỗi {HEDGE_GAP:.1f}s một yêu cầu, chờ tới {HEDGE_TIMEOUT:.0f}s)")
        self.log(f"/state lỗi (HTTP {resp.status}): {error_detail(resp.payload)}")
        return None

    def _check_foreign(self, st: GameStatus) -> None:
        """Server ghi cho đội nhiều bài hơn số lần bot này POST trong ngày: có client khác (máy
        khác, người khác hoặc website) nộp bài bằng cùng token. Server dùng bài hợp lệ cuối cùng
        nó nhận, nên bài, điểm và thời gian phản hồi của ngày đó có thể là của client kia (trận
        1addebd7 ngày 25/11: server ghi 7 bài ngày 0, bot gửi 1, thời gian phản hồi 254 s).

        So với số lần POST (kể cả lần mất phản hồi, thử lại) nên một bài server nhận mà bot
        không biết không bị tính là client khác."""
        if self.practice or st.status != "in_progress" or st.day is None or st.day < 0:
            return
        team = st.team if isinstance(st.team, dict) else {}
        count = team.get("submit_count")
        if not isinstance(count, int) or isinstance(count, bool):
            return
        if count <= self._own_tries.get(st.day, 0):
            return
        entry = {"server": count, "bot": self._own_submits.get(st.day, 0)}
        last = team.get("last_submitted_at")
        mine = self._own_last_at.get(st.day)
        if isinstance(last, (int, float)) and not isinstance(last, bool) and mine is not None:
            entry["last_after_bot_s"] = round(float(last) - mine, 1)
        first = st.day not in self.foreign_submits
        self.foreign_submits[st.day] = entry
        if first:
            self.log(f"CẢNH BÁO: server ghi {count} bài ngày {st.day + 1} cho đội {self.team_id} nhưng bot "
                     f"này chỉ gửi {entry['bot']} — có client khác đang nộp bài cho đội (máy khác, người "
                     f"khác hoặc website). Server dùng bài cuối cùng nó nhận, nên bài, điểm và thời gian "
                     f"phản hồi của ngày này có thể theo client đó. Mỗi đội chỉ để MỘT client chơi.")

    def _check_silence(self, last_good: float) -> None:
        silence = self.clock() - last_good
        if silence > self.give_up_seconds:
            raise MatchEnded(f"mất liên lạc với server {silence:.0f}s")

    def _post(self, endpoint: str, fn: Callable[[str], Response],
              deadline: Optional[float], max_attempts: int) -> Response:
        """Một POST, thử lại lỗi tạm thời (mạng, 5xx) trong hạn; trả response cuối cùng."""
        attempts = 0
        while True:
            resp = self._call(endpoint, fn, deadline=deadline)
            if _accepted(resp):
                return resp
            attempts += 1
            transient = resp.status == 0 or resp.status >= 500
            room = deadline is None or time.monotonic() + RETRY_SECONDS < deadline
            if not (transient and room and attempts < max_attempts):
                return resp
            self.sleep(RETRY_SECONDS)

    # ---- trước trận ----

    def get_setup(self) -> MatchConfig:
        if self.practice:
            self._reset_practice("trước khi chơi")
        last_good = self.clock()
        while True:
            st = self._status()
            if st is None:
                self._check_silence(last_good)
                config = self._blind_setup()
                if config is not None:
                    return config
                self.sleep(min(2.0, max(self.poll_seconds, 0.25)))
                continue
            last_good = self.clock()
            if st.status == FINISHED:
                self.get_result()          # kết quả nằm ở self.result; thông điệp chỉ là một câu ngắn
                raise MatchEnded("câu đã kết thúc")
            opens_in = st.selection_opens_in or 0.0
            if st.status == SELECTING and not self.practice and opens_in > 0:
                if opens_in > WAKE_BEFORE_WINDOW:
                    nap = min(opens_in - WAKE_BEFORE_WINDOW, MAX_NAP)
                    self.log(f"cửa sổ chọn xe mở sau {opens_in:.0f}s; chờ")
                else:
                    nap = min(1.0, opens_in)
                self.sleep(nap)
                continue
            config = self._fetch_config()
            if config is None:
                self.sleep(1.0)
                continue
            self.config = config
            self.window = self._window_for(st)
            self.log(f"setup: {config.width}x{config.height}, {config.n_agents} xe, "
                     f"{config.n_days} ngày, {len(config.spots)} spot — {self.ref.label()}")
            return config

    def _blind_setup(self) -> Optional[MatchConfig]:
        """/state không trả lời lúc chờ cửa sổ chọn xe (mock test 30/11/2026, 087d9b9a: 105 s, lỡ
        chọn xe nên cả trận toàn xe tuần tra): hỏi thẳng /config. Bản đồ đã công bố thì cửa sổ đã
        mở; nó còn mở tới startsAt (giờ mở ngày 0, theo đồng hồ server, lệch máy ta vài giây)."""
        if self.practice or self._state_fails < BLIND_CONFIG_AFTER:
            return None
        config = self._fetch_config(timeout=HEDGE_TIMEOUT)
        if config is None:
            return None
        self.config = config
        now = self.clock()
        starts = config.starts_at or None
        if starts is not None and now >= starts:
            self.window = SelectionWindow(open=False, limit=self.selection_limit)
            self.log("/state không trả lời; theo /config thì ngày 0 đã mở: không chọn xe")
        else:
            deadline = starts if starts is not None else now + (self.selection_limit or 30.0)
            self.window = SelectionWindow(open=True, deadline=deadline, limit=self.selection_limit,
                                          reserve=SELECTION_SEND_RESERVE)
            self.log(f"CẢNH BÁO: /state không trả lời {self._state_fails} lần liền; chọn xe theo /config "
                     f"(ngày 0 mở sau {deadline - now:.0f}s)")
        self.log(f"setup: {config.width}x{config.height}, {config.n_agents} xe, "
                 f"{config.n_days} ngày, {len(config.spots)} spot — {self.ref.label()}")
        return config

    def _fetch_config(self, timeout: Optional[float] = None) -> Optional[MatchConfig]:
        fn = self.api.config if timeout is None else (lambda gid: self.api.config(gid, timeout=timeout))
        resp = self._call("config", fn)
        payload = resp.payload
        if resp.status != 200 or not isinstance(payload, dict):
            if resp.status != 409:
                self.log(f"/config lỗi (HTTP {resp.status}): {error_detail(payload)}")
            return None
        if payload.get("board_withheld") or not (payload.get("map") or {}).get("cells"):
            return None          # bản đồ chưa công bố
        try:
            config = MatchConfig.from_json(payload, warn=self.log)
        except ProtocolError as exc:
            self.log(f"config không đọc được ({exc}); hỏi lại")
            return None
        limit = payload.get("agent_selection_time_limit")
        self.selection_limit = float(limit) if limit is not None else None
        return config

    def _window_for(self, st: GameStatus) -> SelectionWindow:
        # 0 là cửa sổ dài 0 giây, không phải "không biết": không được rơi về giá trị trong /config
        limit = st.selection_limit if st.selection_limit is not None else self.selection_limit
        if st.status != SELECTING:
            return SelectionWindow(open=False, limit=limit)
        if self.practice:
            return SelectionWindow(open=True, deadline=None, limit=limit)
        if st.selection_deadline_in is not None:
            deadline = st.read_at + st.selection_deadline_in
        else:
            # server không báo hạn: chặn theo giờ mở ngày 0, không bao giờ để không giới hạn
            deadline = self.config.starts_at if self.config is not None and self.config.starts_at \
                else self.clock()
        return SelectionWindow(open=True, deadline=deadline, limit=limit, reserve=SELECTION_SEND_RESERVE)

    def selection_window(self) -> Optional[SelectionWindow]:
        return self.window

    def send_assignment(self, kinds: Sequence[int], deadline: Optional[float] = None) -> Ack:
        types = [int(k) for k in kinds]
        resp = self._post("agent-types",
                          lambda gid: self.api.agent_types(gid, types, deadline=deadline),
                          deadline, max_attempts=10)
        payload = resp.payload if isinstance(resp.payload, dict) else None
        if _accepted(resp):
            self.kinds = types
            return Ack(ok=True, raw=payload)
        reason = error_detail(resp.payload) or f"HTTP {resp.status}"
        if (resp.status == 0 or resp.status >= 500) and self._kinds_on_server() == types:
            # mất phản hồi nhưng /state cho thấy server đã ghi đúng vai trò của ta
            self.log(f"gửi vai trò mất phản hồi (HTTP {resp.status}) nhưng /state cho thấy server đã nhận")
            self.kinds = types
            return Ack(ok=True, raw=None)
        self.log(f"gửi vai trò thất bại (HTTP {resp.status}): {reason}")
        return Ack(ok=False, reason=reason, raw=payload,
                   unknown=resp.status == 0 or resp.status >= 500)

    def _kinds_on_server(self) -> Optional[List[int]]:
        """Vai trò server đang giữ cho đội (types_selected và loại từng xe trong /state), hoặc None."""
        st = self._status()
        team = st.team if st is not None and isinstance(st.team, dict) else {}
        if not team.get("types_selected"):
            return None
        try:
            agents = sorted(team.get("agents") or [], key=lambda a: int(a.get("agent_id", 0)))
            return [rules.REFUEL if a.get("type") == "refuel" else rules.PATROL for a in agents] or None
        except (TypeError, ValueError, AttributeError):
            return None

    # ---- mỗi ngày ----

    def wait_day_state(self, kinds: Optional[Sequence[int]] = None, fast: bool = False,
                       early: Optional[Tuple[int, List[List[int]], float]] = None) -> DayState:
        """Chờ ngày mới. `fast` (có bài lập sẵn cho ngày tới): ngủ tới sát giờ mở, hỏi /state dày
        hơn, và dựng trạng thái thẳng từ /state; thiếu dữ liệu thì lấy /day như thường.

        `early` = (ngày, bài lập sẵn, giờ mở dự kiến theo đồng hồ máy): quá giờ mở mà chưa thấy
        ngày mới thì POST thẳng bài đó (_blind_submit), không chờ /state: lúc mở ngày /state chậm
        3–5 s (30/11), hoặc không trả lời hẳn."""
        kinds = list(kinds) if kinds is not None else self.kinds
        failures = 0
        last_good = self.clock()
        while True:
            if early is not None:
                # sát giờ mở: ngủ đúng tới giờ POST rồi POST TRƯỚC khi hỏi /state; hỏi /state trước
                # thì câu trả lời chậm của nó (3–5 s lúc mở ngày) quyết định giờ nộp
                wait = early[2] + BLIND_AFTER - self.clock()
                if (0 < wait <= FAST_WAKE + FAST_POLL + 0.5 and early[0] > self.last_day
                        and early[0] not in self.blind_sent):
                    self.sleep(wait)
                self._blind_submit(*early)
            st = self._status()
            if st is None:
                failures += 1
                self._check_silence(last_good)
                self.sleep(min(max(self.poll_seconds, 0.05) * (1 + failures // 4), 2.0))
                continue
            failures = 0
            last_good = self.clock()
            if st.status == FINISHED:
                self.get_result()          # kết quả nằm ở self.result; thông điệp chỉ là một câu ngắn
                raise MatchEnded("câu đã kết thúc")
            if st.status == IN_PROGRESS and st.day > self.last_day:
                state = self._state_from_status(st) if fast else None
                if state is None:
                    state = self._fetch_day(st, kinds)
                if state is not None:
                    self.last_day = state.day
                    return state
            elif self._practice_stuck(st):
                continue
            nap = self.poll_seconds
            if st.status == SELECTING and st.selection_deadline_in is not None:
                # vai trò đã gửi, cửa sổ còn mở: ngủ tới sát giờ mở ngày 0 thay vì hỏi mỗi nhịp
                nap = min(max(self.poll_seconds, st.selection_deadline_in - 1.0), MAX_NAP)
            if fast:
                left = st.selection_deadline_in if st.status == SELECTING else st.day_deadline_in
                if left is not None:
                    nap = min(MAX_NAP, left - FAST_WAKE) if left > FAST_WAKE + FAST_POLL else FAST_POLL
                nap = max(FAST_POLL, nap)
            self.sleep(nap)

    #: kênh có POST thẳng bài lập sẵn khi /state không trả lời (session truyền `early`)
    supports_blind_submit = True

    def _blind_submit(self, day: int, plan: List[List[int]], opens_at: float) -> None:
        """POST thẳng bài lập sẵn của `day` ngay sau giờ mở dự kiến, không chờ /state. Server chỉ
        nhận bài của đúng ngày đang mở, nên gửi sớm hay nhầm ngày chỉ bị từ chối rồi thử lại.
        Không bao giờ gửi bài cho ngày đã chơi. Trạng thái thật khác dự đoán thì session vẫn lập
        lại và gửi bài tốt hơn như thường."""
        if self.practice or day <= self.last_day or day in self.blind_sent:
            return
        now = self.clock()
        if now < opens_at + BLIND_AFTER or now < self._blind_next.get(day, 0.0):
            return
        tries = self._blind_tries.get(day, 0)
        if tries >= BLIND_MAX_TRIES:
            return
        ends = opens_at + (self.config.seconds_of_day(day) if self.config is not None else 0.0)
        if self.config is not None and now > ends:
            return                      # ngày đó đã qua theo dự kiến: đừng gửi nhầm sang ngày sau
        self._blind_tries[day] = tries + 1
        retry = BLIND_RETRY_FAST if now < opens_at + BLIND_FAST_WINDOW else BLIND_RETRY
        # hạn của lần gửi: hết ngày dự kiến, nhưng không chặn vòng chờ /state quá vài giây
        deadline = time.monotonic() + max(0.5, min(ends - now, 2 * BLIND_RETRY + 1.0))
        ack = self.send_actions(day, plan, deadline=deadline)
        self._blind_next[day] = self.clock() + retry
        if ack.ok:
            self.blind_sent[day] = [list(seq) for seq in plan]
            self.log(f"Ngày {day + 1}: đã POST thẳng bài lập sẵn, server nhận "
                     f"({now - opens_at:.2f}s sau giờ mở dự kiến)")
        elif str(ack.reason or "").upper().startswith("E_"):
            # ngày đã mở nhưng bài sai luật trên trạng thái thật (đường tắc hơn dự báo): gửi lại y
            # nguyên vô ích; session vá bài (fit_plan) khi có /state
            self._blind_tries[day] = BLIND_MAX_TRIES
            self.log(f"Ngày {day + 1}: bài lập sẵn POST thẳng bị từ chối ({ack.reason}); chờ vá theo đường thật")
        elif tries == 0 or not ack.reason or "current day" not in str(ack.reason):
            self.log(f"Ngày {day + 1}: POST thẳng bài lập sẵn chưa được ({ack.reason}); thử lại sau "
                     f"{retry:.1f}s")

    def _practice_stuck(self, st: GameStatus) -> bool:
        """Practice chỉ sang ngày khi có bài: ngày chưa có bài nào được nhận thì gửi bài đứng yên."""
        if not self.practice or st.status != IN_PROGRESS or st.day != self.last_day:
            return False
        if st.day in self.accepted_plans or self.config is None:
            return False
        self.log(f"Ngày {st.day + 1}: chưa có bài nào được nhận; gửi bài đứng yên để trận đi tiếp")
        steps = st.steps_today or self.config.steps_of_day(st.day)
        self.send_actions(st.day, wait_plan(self.config.n_agents, steps))
        self.sleep(1.0)
        return True

    def _state_from_status(self, st: GameStatus) -> Optional[DayState]:
        """Trạng thái ngày dựng từ /state: vị trí, xăng, loại xe của đội ta, tình trạng đường, số
        bước, hạn ngày, và xe các đội khác. Thiếu thứ gì thì trả None (session lấy /day)."""
        agents_json = st.team.get("agents") if isinstance(st.team, dict) else None
        if (self.practice or not agents_json or st.day_deadline_in is None or not st.steps_today
                or self.config is None):
            return None
        try:
            order = sorted(agents_json, key=lambda a: int(a.get("agent_id", 0)))
            agents = []
            for a in order:
                kind = rules.REFUEL if a.get("type") == "refuel" else rules.PATROL
                fuel = a.get("fuel")
                if kind == rules.PATROL and fuel is None:
                    return None
                agents.append(AgentState(kind, int(a["cell"]), int(fuel) if fuel is not None else 0))
            if len(agents) != self.config.n_agents:
                return None
            mine = str(self.team_id)
            ids = self._others_ids or [t for t in st.teams if t != mine]
            others = []
            for tid in ids:
                team = st.teams.get(tid) or {}
                lst = team.get("agents") or []
                others.append([AgentState(rules.REFUEL if a.get("type") == "refuel" else rules.PATROL,
                                          int(a["cell"]), -1)
                               for a in sorted(lst, key=lambda a: int(a.get("agent_id", 0)))])
        except (KeyError, TypeError, ValueError):
            return None
        state = DayState(day=st.day, agents=agents, road_status={c: v for c, v in st.road.items() if v},
                         others=others, ends_at=st.read_at + st.day_deadline_in, steps=st.steps_today)
        self.kinds = [a.kind for a in agents]
        return state

    def _fetch_day(self, st: GameStatus, kinds) -> Optional[DayState]:
        resp = self._call("day", self.api.day)
        if resp.status != 200 or not isinstance(resp.payload, dict):
            if resp.status != 409:
                self.log(f"/day lỗi (HTTP {resp.status}): {error_detail(resp.payload)}")
            return None
        try:
            self._others_ids = [str(o.get("id")) for o in resp.payload.get("others", []) or []]
        except AttributeError:
            self._others_ids = None
        try:
            state = DayState.from_json(resp.payload, kinds, width=self.config.width,
                                       fuel_limits=self.config.fuel_limits)
        except ProtocolError as exc:
            self.log(f"/day không đọc được ({exc}); hỏi lại")
            return None
        if state.day <= self.last_day:
            return None
        if state.day != st.day:
            # ngày vừa sang giữa hai lời gọi: hạn trong st là của ngày cũ
            st = self._status()
            if st is None or st.day != state.day:
                return None
        if self.practice:
            state.ends_at = None
        elif st.day_deadline_in is not None:
            state.ends_at = st.read_at + st.day_deadline_in
        if st.steps_today:
            # số bước server báo cho đúng ngày này: tổng bước mỗi xe phải khớp nó (Formats)
            state.steps = st.steps_today
        if state.agents:
            self.kinds = [a.kind for a in state.agents]
        return state

    def send_actions(self, day: int, plan: List[List[int]],
                     deadline: Optional[float] = None) -> Ack:
        endpoint = "practice/actions" if self.practice else "actions"
        post = self.api.practice_actions if self.practice else self.api.actions

        def once(gid: str) -> Response:
            # mọi lần POST đều có thể tới server, kể cả lần mất phản hồi (_check_foreign)
            self._own_tries[day] = self._own_tries.get(day, 0) + 1
            return post(gid, day, plan, deadline=deadline)

        attempts = 0
        while True:
            resp = self._call(endpoint, once, deadline=deadline)
            if _accepted(resp):
                break
            attempts += 1
            if not (resp.status == 0 or resp.status >= 500):
                break
            # mất phản hồi: hỏi /state xem bài đã tới chưa TRƯỚC khi gửi lại. 30/11 ca4f5676 ngày 5:
            # bốn lần gửi lại, mỗi lần chờ hết 5 s, ăn tới +29 s của ngày 30 s (và mỗi lần gửi lại
            # được nhận cũng đẩy mốc nộp cuối, tiêu chí 4, muộn thêm)
            if not self.practice and self.confirm_submission(day):
                self.log(f"Ngày {day + 1}: POST mất phản hồi nhưng /state cho thấy server đã nhận")
                self.mark_landed(day, plan)
                return Ack(ok=True, raw=None)
            room = deadline is None or time.monotonic() + RETRY_SECONDS < deadline
            if not (room and attempts < 5):
                break
            self.sleep(RETRY_SECONDS)
        payload = resp.payload if isinstance(resp.payload, dict) else None
        if _accepted(resp):
            self.mark_landed(day, plan)
            return Ack(ok=True, raw=payload)
        reason = error_detail(resp.payload) or f"HTTP {resp.status}"
        # mất phản hồi (timeout, 5xx): bài có thể đã tới server — 30/11 ca4f5676 ngày 5, bốn POST
        # timeout mà server vẫn nhận một; coi là "chưa rõ", không phải bị từ chối
        unknown = resp.status == 0 or resp.status >= 500
        if unknown:
            self.unknown_posts[day] = self.unknown_posts.get(day, 0) + 1
        return Ack(ok=False, reason=reason, raw=payload, unknown=unknown)

    def mark_landed(self, day: int, plan: List[List[int]]) -> None:
        """Ghi nhận server đã nhận `plan` cho `day` (trả 2xx, hoặc xác nhận sau qua submit_count)."""
        self.accepted_plans[day] = [list(seq) for seq in plan]
        self._own_submits[day] = self._own_submits.get(day, 0) + 1
        self._own_last_at[day] = self.clock()

    def confirm_submission(self, day: int) -> Optional[bool]:
        """POST mất phản hồi của `day` đã tới server chưa: so submit_count của /state (cùng ngày,
        đang chơi) với số bài server đã xác nhận cho bot. None nếu không biết: ngày đã qua, /state
        không trả lời, hoặc server không báo submit_count."""
        if self.practice:
            return None
        st = self._status()
        if st is None or st.status != IN_PROGRESS or st.day != day:
            return None
        team = st.team if isinstance(st.team, dict) else {}
        count = team.get("submit_count")
        if not isinstance(count, int) or isinstance(count, bool):
            return None
        return count > self._own_submits.get(day, 0)

    # ---- sau trận ----

    def _read(self, endpoint: str, fn: Callable[[str], Response], attempts: int) -> Response:
        """Một lời đọc; lỗi tạm thời (mạng, 5xx) được thử lại tới `attempts` lần, cách nhau 1 s."""
        resp = self._call(endpoint, fn)
        for _ in range(attempts - 1):
            if resp.status != 0 and resp.status < 500:
                break
            self.sleep(1.0)
            resp = self._call(endpoint, fn)
        return resp

    def get_result(self, timeout: Optional[float] = None, attempts: int = 1) -> Optional[dict]:
        if self.practice:
            resp = self._read("practice/score",
                              lambda gid: self.api.practice_score(gid, timeout=timeout), attempts)
        else:
            resp = self._read("result", lambda gid: self.api.result(gid, timeout=timeout), attempts)
        if resp.status == 200 and isinstance(resp.payload, dict):
            self.result = resp.payload
        return self.result

    def fetch_replay(self, timeout: Optional[float] = None, attempts: int = 1) -> Optional[dict]:
        resp = self._read("replay", lambda gid: self.api.replay(gid, timeout=timeout), attempts)
        return resp.payload if resp.status == 200 and isinstance(resp.payload, dict) else None

    def finish(self, summary_path: Optional[str] = None, extra: Optional[dict] = None) -> dict:
        """Sau trận: lấy kết quả và replay, lưu tổng kết; practice thì reset (trừ khi keep)."""
        result = self.get_result(timeout=POST_MATCH_TIMEOUT, attempts=3)
        replay = self.fetch_replay(timeout=POST_MATCH_TIMEOUT, attempts=3)
        summary = {"game_id": self.ref.game_id, "label": self.ref.label(), "mode": self.ref.mode,
                   "team_id": self.team_id, "finished_at": time.time(),
                   "score": score_of(result, self.team_id), "result": result,
                   "accepted_days": sorted(self.accepted_plans),
                   "replay_days": len((replay or {}).get("days") or [])}
        summary.update(extra or {})
        if self.config is not None and replay is not None:
            try:
                report = check_replay(self.config, self.team_id, replay, self.accepted_plans)
            except Exception as exc:
                # đối chiếu chỉ để chẩn đoán: replay lạ không được làm mất kết quả trận
                self.log(f"đối chiếu replay lỗi ({exc!r}); vẫn lưu kết quả")
                summary["replay_check"] = {"error": repr(exc)}
            else:
                self.log(report.summary())
                summary["replay_check"] = report.to_json()
                bad = report.days_with_mismatch()
                if bad and set(bad) <= set(self.foreign_submits):
                    self.log("các ngày lệch replay đều là ngày có client khác nộp bài cho đội: server "
                             "áp dụng bài của client đó, không phải simulator sai luật")
        if self.foreign_submits:
            summary["foreign_submits"] = {str(day): entry for day, entry in sorted(self.foreign_submits.items())}
            days = ", ".join(str(day + 1) for day in sorted(self.foreign_submits))
            self.log(f"CẢNH BÁO: có client khác nộp bài cho đội ở ngày {days} (xem foreign_submits trong tổng kết)")
        if summary_path:
            directory = os.path.dirname(summary_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(summary_path, "w", encoding="utf-8") as fh:
                json.dump(summary, fh, ensure_ascii=False, indent=2)
            if replay is not None:
                base = summary_path[:-len("-summary.json")] if summary_path.endswith("-summary.json") \
                    else summary_path
                with open(base + "-replay.json", "w", encoding="utf-8") as fh:
                    json.dump(replay, fh)
        if self.practice and not self.keep:
            self._reset_practice("sau khi đã lưu kết quả")
        return summary

    def _reset_practice(self, why: str) -> None:
        resp = self._call("practice/reset", self.api.practice_reset)
        if 200 <= resp.status < 300:
            self.log(f"đã reset practice {why}")
        else:
            self.log(f"reset practice thất bại (HTTP {resp.status}): {error_detail(resp.payload)}")
