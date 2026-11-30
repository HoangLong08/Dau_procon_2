"""Chịu được server quá tải (mock test 30/11/2026).

- 087d9b9a: /state timeout suốt 105 s của cửa sổ chọn xe; bot chỉ hỏi /state nên lỡ chọn xe (toàn
  xe tuần tra) và mất thêm ngày 0, 1, 3: D51 Q130.
- ca4f5676: bốn POST bài ngày 5 timeout mà server vẫn nhận một; bot coi là thất bại nên bộ nhớ
  trận ghi ngày đó là đứng yên, dự đoán lệch (163/570 so với thật 182/659).
"""

import time
import unittest
from unittest import mock

from hexudon.client import web_transport as wt
from hexudon.client.net import JsonHttp, Response
from hexudon.client.session import MatchSession
from hexudon.client.web_api import WebApi
from hexudon.client.web_games import CONTEST, GameRef
from hexudon.offline.web_server import Faults, WebWorld, serve_web
from tests.test_web_transport import (ScriptedApi, config_response, day_response, scripted_transport,
                                      small_config, status)

#: hằng số rút ngắn cho test (thật: hỏi chồng mỗi 1,5 s, chờ tới 15 s)
FAST = dict(HEDGE_GAP=0.05, HEDGE_TIMEOUT=0.6, BLIND_AFTER=0.1, BLIND_RETRY=0.3)


def fast_constants(test: unittest.TestCase) -> None:
    for name, value in FAST.items():
        patcher = mock.patch.object(wt, name, value)
        patcher.start()
        test.addCleanup(patcher.stop)


def wait_plan_for(config, day=0):
    steps = config.steps_of_day(day)
    return [[0] * steps for _ in range(config.n_agents)]


class OverloadProtocolTest(unittest.TestCase):
    def setUp(self):
        fast_constants(self)
        self.config = small_config()

    def test_state_failing_twice_switches_to_hedged_requests_with_a_long_timeout(self):
        api = ScriptedApi(state=[Response(0), Response(0), status("in_progress", 0, day_deadline_in=9.0)],
                          day=[day_response(self.config, 0)])
        t = scripted_transport(api)
        t.config = self.config
        self.assertEqual(t.wait_day_state([0, 0, 0]).day, 0)
        self.assertIn(("state", {"timeout": wt.HEDGE_TIMEOUT}), api.keywords)
        self.assertEqual(t._state_fails, 0)

    def test_without_state_the_roles_are_chosen_from_the_config_start_time(self):
        cfg = small_config()
        cfg.starts_at = 200.0
        api = ScriptedApi(state=[Response(0)], config=[config_response(cfg)])
        t = scripted_transport(api, clock=lambda: 150.0)
        self.assertEqual(t.get_setup().n_agents, 3)
        window = t.selection_window()
        self.assertTrue(window.open)
        self.assertEqual(window.deadline, 200.0)

    def test_without_state_after_day0_opened_no_roles_are_chosen(self):
        cfg = small_config()
        cfg.starts_at = 100.0
        api = ScriptedApi(state=[Response(0)], config=[config_response(cfg)])
        t = scripted_transport(api, clock=lambda: 150.0)
        t.get_setup()
        self.assertFalse(t.selection_window().open)

    def test_a_withheld_board_is_not_a_reason_to_choose_blind(self):
        cfg = small_config()
        api = ScriptedApi(state=[Response(0), Response(0), Response(0),
                                 status("selecting_agents", selection_deadline_in=20.0)],
                          config=[Response(200, {"board_withheld": True}), config_response(cfg)])
        t = scripted_transport(api, clock=lambda: 100.0)
        t.get_setup()
        self.assertEqual(t.selection_window().deadline, 120.0, "cửa sổ lấy từ /state khi nó trả lời lại")

    def test_a_lost_post_response_is_unknown_not_rejected(self):
        plan = wait_plan_for(self.config)
        api = ScriptedApi(actions=[Response(0)], state=[Response(0)])
        t = scripted_transport(api)
        ack = t.send_actions(0, plan, deadline=time.monotonic() + 5.0)
        self.assertFalse(ack.ok)
        self.assertTrue(ack.unknown)
        self.assertEqual(t.unknown_posts[0], 1)
        api = ScriptedApi(actions=[Response(400, {"detail": "E_STEP_OVERFLOW"})])
        ack = scripted_transport(api).send_actions(0, plan, deadline=time.monotonic() + 5.0)
        self.assertFalse(ack.unknown)

    def test_a_lost_post_is_checked_on_the_state_before_it_is_sent_again(self):
        plan = wait_plan_for(self.config)
        api = ScriptedApi(actions=[Response(0)],
                          state=[status("in_progress", 0, day_deadline_in=9.0, teams={"78": {"submit_count": 1}})])
        t = scripted_transport(api)
        self.assertTrue(t.send_actions(0, plan, deadline=time.monotonic() + 5.0).ok)
        self.assertEqual(api.count("actions"), 1, "server đã nhận thì không gửi lại")
        self.assertEqual(t.accepted_plans[0], plan)

    def test_submit_count_tells_whether_a_lost_post_landed(self):
        for count, want in ((1, True), (0, False)):
            api = ScriptedApi(state=[status("in_progress", 2, day_deadline_in=9.0,
                                            teams={"78": {"submit_count": count}})])
            self.assertEqual(scripted_transport(api).confirm_submission(2), want)
        api = ScriptedApi(state=[status("in_progress", 3, day_deadline_in=9.0, teams={"78": {"submit_count": 1}})])
        self.assertIsNone(scripted_transport(api).confirm_submission(2), "ngày đã qua: không biết")

    def test_a_lost_agent_types_response_is_checked_on_the_state(self):
        agents = [{"agent_id": "0", "type": "refuel"}, {"agent_id": "1", "type": "patrol"},
                  {"agent_id": "2", "type": "patrol"}]
        api = ScriptedApi(agent_types=[Response(0)],
                          state=[status("selecting_agents", selection_deadline_in=20.0,
                                        teams={"78": {"types_selected": True, "agents": agents}})])
        t = scripted_transport(api)
        self.assertTrue(t.send_assignment([1, 0, 0], deadline=time.monotonic() + 5.0).ok)
        self.assertFalse(t.send_assignment([0, 0, 1], deadline=time.monotonic() + 5.0).ok,
                         "server giữ vai trò khác: không được coi là đã nhận")

    def test_a_preplanned_plan_is_posted_directly_when_state_is_silent_past_the_opening(self):
        plan = wait_plan_for(self.config)
        api = ScriptedApi(state=[Response(0), Response(0), Response(0),
                                 status("in_progress", 0, day_deadline_in=1.0)],
                          day=[day_response(self.config, 0)], actions=[Response(200, {"ok": True})])
        t = scripted_transport(api, clock=lambda: 1000.0)
        t.config = self.config
        state = t.wait_day_state([0, 0, 0], fast=True, early=(0, plan, 999.5))
        self.assertEqual(state.day, 0)
        self.assertEqual(t.blind_sent[0], plan)
        self.assertEqual(api.count("actions"), 1, "server đã nhận thì không POST lại")

    def test_no_direct_post_before_the_opening_or_after_the_day(self):
        plan = wait_plan_for(self.config)
        for opens_at in (1000.0, 990.0):        # chưa tới giờ mở / ngày đó đã qua (ngày 1,5 s)
            api = ScriptedApi(state=[Response(0), status("in_progress", 0, day_deadline_in=1.0)],
                              day=[day_response(self.config, 0)], actions=[Response(200, {"ok": True})])
            t = scripted_transport(api, clock=lambda: 1000.0)
            t.config = self.config
            t.wait_day_state([0, 0, 0], fast=True, early=(0, plan, opens_at))
            self.assertEqual(api.count("actions"), 0)


class RunLogTest(unittest.TestCase):
    def test_every_log_line_goes_to_a_file_next_to_the_replay(self):
        import os
        import tempfile
        from hexudon.client.web_runner import LogFile
        shown = []
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a", "tran.log")
            log = LogFile(path, shown.append)
            log("Ngày 1/10: gửi")
            log.close()
            log("sau khi đóng vẫn không lỗi")
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        self.assertEqual(shown, ["Ngày 1/10: gửi", "sau khi đóng vẫn không lỗi"])
        self.assertIn("] Ngày 1/10: gửi\n", text)
        self.assertNotIn("sau khi đóng", text)

    def test_the_replay_header_names_the_commit_and_the_changed_knobs(self):
        from hexudon.client.session import match_weights
        from hexudon.client.web_runner import run_header
        head = run_header(match_weights(3.0))["header"]
        self.assertEqual(head["weights_changed"], {"rs_seconds": 3.0})
        self.assertIn("commit", head)
        self.assertEqual(run_header(None)["header"]["weights_changed"], {})


class OverloadEndToEndTest(unittest.TestCase):
    def setUp(self):
        fast_constants(self)

    def start(self, faults):
        self.world = WebWorld([(77, "DAU 1"), (78, "DAU 2")], faults=faults)
        self.httpd, _, self.url = serve_web(self.world)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def transport(self, qid):
        token = self.world.issue_token(78)
        api = WebApi(JsonHttp(self.url, timeout=0.4), lambda: token)
        return wt.WebTransport(api, GameRef(qid, mode=CONTEST), 78, poll_seconds=0.05)

    def session(self, transport):
        return MatchSession(transport, seed=3, search_seconds=None, role_seconds=0.3, net_margin=0.3,
                            pipeline=True)

    def test_state_dead_through_the_selection_window_and_into_day0(self):
        # như 087d9b9a: /state chết từ lúc cửa sổ mở tới 0,5 s sau khi ngày 0 mở
        self.start(Faults(outages=(("window", 0.0, 5.5),), outage_paths=("/api/game/state",)))
        qid = self.world.add_question("Q01", small_config(days=3, day_seconds=2.0), 14, "Mock Contest",
                                      selection_seconds=5.0, pre_window=0.3)
        t = self.transport(qid)
        self.session(t).run()
        team = self.world.contests[qid].board.teams[78]
        self.assertGreater(self.world.dropped, 0)
        self.assertTrue(team.types_selected)
        self.assertFalse(team.missed_selection)
        self.assertEqual(team.days_submitted, 3)
        self.assertIn(0, t.blind_sent, "ngày 0 được POST thẳng khi /state còn chết")

    def test_lost_post_responses_still_count_as_the_days_plan(self):
        # như ca4f5676: POST bài được server nhận nhưng phản hồi tới sau hạn của client
        self.start(Faults(slow_every=1, slow_seconds=0.8, slow_paths=("/api/game/actions",)))
        qid = self.world.add_question("Q01", small_config(days=3, day_seconds=2.5), 14, "Mock Contest",
                                      selection_seconds=1.5, pre_window=0.2)
        t = self.transport(qid)
        session = self.session(t)
        session.run()
        team = self.world.contests[qid].board.teams[78]
        self.assertGreater(self.world.slowed, 0)
        self.assertEqual(team.days_submitted, 3)
        self.assertEqual(session.strategist.score_tuple(),
                         (len(team.brands), team.daily_types, team.servings),
                         "bộ nhớ trận phải khớp server dù mọi POST mất phản hồi")
        self.assertEqual(sorted(t.accepted_plans), [0, 1, 2])


if __name__ == "__main__":
    unittest.main()
