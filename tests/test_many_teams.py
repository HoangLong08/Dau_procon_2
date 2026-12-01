"""Trận khoảng 30 đội (01/12/2026): bài lập sẵn được vá khi đường tắc khác dự báo, và server giả
có đội ma tạo giao thông thật."""

import unittest

from hexudon import rules
from hexudon.model import AgentState
from hexudon.offline.mapgen import generate
from hexudon.offline.web_server import GHOST_ID0, ContestGame, parse_ghosts
from hexudon.planner.engine import make_context, plan_day
from hexudon.planner.solution import Weights
from hexudon.simulator import fit_plan, run_day


class FitPlanTest(unittest.TestCase):
    def setUp(self):
        self.cfg = generate(seed=7, size=12, agents=4, days=3)
        self.agents = [AgentState(rules.PATROL, p, self.cfg.fuel_limits) for p in self.cfg.agent_starts]
        self.stocks = [s.stocks for s in self.cfg.spots]
        self.steps = self.cfg.steps_of_day(0)
        ctx = make_context(self.cfg, 0, self.agents, {}, self.stocks, set(), weights=Weights())
        self.plan = plan_day(ctx, seed=0, max_iterations=40).plan

    def test_a_plan_broken_by_jams_is_cut_into_a_valid_one(self):
        jammed = {c: rules.JAMMED for c in self.cfg.road_cells}
        broken = run_day(self.cfg, self.steps, self.agents, self.plan, self.stocks, jammed)
        if broken.ok:
            self.skipTest("bài không đi qua ô đường nào")
        fixed = fit_plan(self.cfg, self.steps, self.agents, self.plan, self.stocks, jammed)
        self.assertIsNotNone(fixed)
        self.assertTrue(run_day(self.cfg, self.steps, self.agents, fixed, self.stocks, jammed).ok)
        # xe không bị lỗi giữ nguyên dãy lệnh; xe bị cắt giữ phần đầu
        bad = broken.error.agent
        self.assertEqual(fixed[bad][:broken.error.token_index],
                         [t for t in self.plan[bad][:broken.error.token_index]])

    def test_a_valid_plan_is_kept_and_a_short_plan_is_padded(self):
        self.assertEqual(fit_plan(self.cfg, self.steps, self.agents, self.plan, self.stocks, {}),
                         [list(s) for s in self.plan])
        short = [[-(self.steps - 5)] for _ in self.agents]
        fixed = fit_plan(self.cfg, self.steps, self.agents, short, self.stocks, {})
        self.assertEqual(fixed, [[-self.steps] for _ in self.agents])

    def test_a_plan_that_walks_into_a_pond_is_not_fixable(self):
        # đặt xe 0 lên một ô đồng bằng kề ao rồi cho nó đi thẳng vào ao
        cells = self.cfg.cells
        for cell in range(len(cells)):
            if cells[cell] != rules.PLAIN:
                continue
            for d, nb in enumerate(self.cfg.neighbors[cell]):
                if nb >= 0 and cells[nb] == rules.POND:
                    agents = [AgentState(rules.PATROL, cell, self.cfg.fuel_limits)] + self.agents[1:]
                    plan = [[-self.steps] for _ in agents]
                    plan[0] = [d, -(self.steps - 2)]
                    self.assertIsNone(fit_plan(self.cfg, self.steps, agents, plan, self.stocks, {}))
                    return
        self.skipTest("bản đồ không có ao")


class GhostTeamsTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_ghosts("chain_greedy:2, hub ,ne_tac:1"), ["chain_greedy", "chain_greedy", "hub", "ne_tac"])
        self.assertEqual(parse_ghosts(""), [])

    def test_ghosts_play_every_day_and_count_in_the_divisor(self):
        cfg = generate(seed=5, size=12, agents=4, days=4)
        cfg.day_seconds = [1.0] * cfg.n_days
        cfg.__post_init__()
        now = [1000.0]
        game = ContestGame(cfg, [(77, "DAU 1")], selection_seconds=1.0, clock=lambda: now[0],
                           ghosts=parse_ghosts("chain_greedy:3,ne_tac:2,bo_cuoc:1"))
        self.assertEqual(game.config.players, 7)
        self.assertEqual(sorted(game.board.teams), [77] + [GHOST_ID0 + k for k in range(6)])
        for t in range(1, 2 + cfg.n_days + 1):
            now[0] = 1000.0 + t + 0.01
            game.sync()
            job = game._ghost_job
            if job is not None:
                job[1].join(10.0)
        self.assertTrue(game.board.finished)
        for k in range(5):
            self.assertEqual(game.board.teams[GHOST_ID0 + k].days_submitted, cfg.n_days)
            self.assertGreater(game.board.teams[GHOST_ID0 + k].servings, 0)
        # đội ta không gửi gì: không có bài, đứng yên
        self.assertEqual(game.board.teams[77].days_submitted, 0)

    def test_the_divisor_can_be_set_like_the_vn_server(self):
        cfg = generate(seed=5, size=10, agents=3, days=2)
        game = ContestGame(cfg, [(77, "a"), (78, "b")], selection_seconds=1.0,
                           ghosts=["nearest"], players=59)
        self.assertEqual(game.config.players, 59)


if __name__ == "__main__":
    unittest.main()
