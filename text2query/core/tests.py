import json
from unittest.mock import Mock, patch

import httpx
from django.test import Client, SimpleTestCase, override_settings
from groq import RateLimitError
from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from core.management.commands.load_data import parse_hs
from core import views
from core.models import Batting
from core.services import redis_check
from core.tools import agent as agent_module


class EchoModel(BaseChatModel):
    """Replies with every user message it can see, so tests can check memory."""

    @property
    def _llm_type(self):
        return "echo"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        seen = " | ".join(m.content for m in messages if m.type == "human")
        if messages[-1].content == "fail":
            raise RuntimeError("model is down")
        if messages[-1].content in ("busy", "per day"):
            response = httpx.Response(429, request=httpx.Request("POST", "http://groq.test"))
            raise RateLimitError(f"Limit reached: {messages[-1].content}", response=response, body=None)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=seen))])


# Sessions live in memory here, so these tests need no database.
@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.cache")
class ChatTests(SimpleTestCase):
    def setUp(self):
        agent = create_agent(model=EchoModel(), tools=[], checkpointer=agent_module._memory)
        self.cache = {}
        for target, replacement in (
            ("core.views.get_agent", lambda: agent),
            ("core.views.get_redis", lambda: None),
            ("core.views.get_cache", self.cache.get),
            ("core.views.set_cache", self.cache.__setitem__),
        ):
            patcher = patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ask(self, client, message):
        """Return (answer, came_from_cache)."""
        res = client.post("/home", json.dumps({"message": message}), content_type="application/json")
        if not res.streaming:
            return res.json()["response"], True
        events = [e[6:] for e in b"".join(res.streaming_content).decode().split("\n\n") if e]
        self.assertEqual(events.pop(), "[DONE]")
        return "".join(json.loads(e).get("token", "") for e in events), False

    def test_remembers_within_a_chat(self):
        client = Client()
        self.ask(client, "one")
        self.assertEqual(self.ask(client, "two"), ("one | two", False))

    def test_visitors_do_not_share_memory(self):
        self.ask(Client(), "one")
        self.assertEqual(self.ask(Client(), "two"), ("two", False))

    def test_clear_session_starts_a_new_chat(self):
        client = Client()
        self.ask(client, "one")
        old_thread = client.session["thread_id"]
        client.get("/clear-session")
        self.assertNotIn(old_thread, agent_module._memory.storage)
        self.assertEqual(self.ask(client, "two"), ("two", False))

    def test_first_question_is_cached_between_visitors(self):
        self.ask(Client(), "one")
        self.assertEqual(self.ask(Client(), " ONE "), ("one", True))

    def test_follow_up_after_cached_answer_has_context(self):
        self.ask(Client(), "one")
        client = Client()
        self.assertEqual(self.ask(client, "one"), ("one", True))
        self.assertEqual(self.ask(client, "two"), ("one | two", False))

    def test_follow_ups_neither_read_nor_write_the_cache(self):
        self.ask(Client(), "two")
        before = dict(self.cache)
        client = Client()
        self.ask(client, "one")
        self.assertEqual(self.ask(client, "two"), ("one | two", False))
        self.ask(client, "three")
        self.assertEqual(len(self.cache), len(before) + 1)  # only "one" was added


    def test_failure_is_reported_and_forgotten(self):
        for earlier in ([], ["one"]):
            with self.subTest(earlier=earlier):
                client = Client()
                for message in earlier:
                    self.ask(client, message)
                with self.assertLogs("core.views", "ERROR"):
                    res = client.post("/home", json.dumps({"message": "fail"}), content_type="application/json")
                    body = b"".join(res.streaming_content).decode()
                self.assertEqual(body, 'data: {"error": "Something went wrong. Please try again."}\n\n')
                self.assertEqual(self.ask(client, "two"), (" | ".join(earlier + ["two"]), False))
                self.cache.clear()


    def test_rate_limits_are_explained(self):
        for message, expected in (("busy", "wait a minute"), ("per day", "daily limit")):
            with self.subTest(message=message), self.assertLogs("core.views", "ERROR"):
                res = Client().post("/home", json.dumps({"message": message}), content_type="application/json")
                self.assertIn(expected, b"".join(res.streaming_content).decode())

    def test_bad_requests_are_rejected(self):
        client = Client()
        self.assertEqual(client.get("/home").status_code, 405)
        too_long = json.dumps({"message": "a" * 501})
        for body in ("", "{oops", "[1]", "{}", '{"message": null}', '{"message": 5}',
                     '{"message": "  "}', b"\xff\xfe", too_long):
            with self.subTest(body=body[:20]):
                res = client.post("/home", body, content_type="application/json")
                self.assertEqual(res.status_code, 400)


    def test_memory_keeps_only_recent_questions_and_answers(self):
        client = Client()
        for number in range(12):
            self.ask(client, f"q{number}")
        config = {"configurable": {"thread_id": client.session["thread_id"]}}
        messages = agent_module._memory.get(config)["channel_values"]["messages"]
        self.assertEqual(len(messages), agent_module.MAX_MESSAGES)
        self.assertEqual(messages[0].content, "q2")

    def test_oldest_chat_is_forgotten_when_there_are_too_many(self):
        with patch.object(agent_module, "MAX_CHATS", 2), patch.object(agent_module, "_chats", type(agent_module._chats)()):
            clients = [Client() for _ in range(3)]
            for client in clients:
                self.ask(client, f"hello {id(client)}")
            threads = [client.session["thread_id"] for client in clients]
            self.assertEqual([t in agent_module._memory.storage for t in threads], [False, True, True])

    def test_leaving_early_forgets_the_question(self):
        client = Client()
        self.ask(client, "one")
        res = client.post("/home", json.dumps({"message": "two"}), content_type="application/json")
        next(iter(res.streaming_content))
        res.close()
        self.assertEqual(self.ask(client, "three"), ("one | three", False))


class HealthTests(SimpleTestCase):
    def setUp(self):
        patcher = patch.object(views, "_last_db_ping", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def check_health(self):
        res = Client().get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "ok"})

    def test_pings_the_database_only_once_per_interval(self):
        with patch.object(views, "Batting") as batting, patch.object(views.time, "monotonic") as clock:
            first = batting.objects.values_list.return_value.first
            for now, expected_pings in ((0, 1), (300, 1), (views.DB_PING_SECONDS, 2)):
                clock.return_value = now
                self.check_health()
                self.assertEqual(first.call_count, expected_pings)

    def test_returns_200_when_the_database_is_down(self):
        # SimpleTestCase blocks database queries, so the ping raises here.
        with self.assertLogs("core.views", "ERROR"):
            self.check_health()


class QueryToolTests(SimpleTestCase):
    def run_tool(self, result):
        db = Mock()
        db.run_no_throw.return_value = result
        return agent_module.make_query_tool(db).invoke("SELECT 1")

    def test_results_are_passed_on(self):
        self.assertEqual(self.run_tool("[(1,)]"), "[(1,)]")
        self.assertEqual(self.run_tool(""), "No rows found.")

    def test_huge_results_are_cut_off(self):
        result = self.run_tool("x" * 100_000)
        self.assertLess(len(result), agent_module.MAX_RESULT_LENGTH + 100)
        self.assertIn("cut off", result)

    def test_prompt_lists_every_column(self):
        text = agent_module.describe_table(Batting)
        self.assertIn('core_batting: "player_name"', text)
        self.assertIn('"HS_not_out"', text)


class HighestScoreTests(SimpleTestCase):
    def test_parse_hs(self):
        self.assertEqual(parse_hs("94*"), (94, True))
        self.assertEqual(parse_hs("118"), (118, False))
        self.assertEqual(parse_hs("0"), (0, False))
        self.assertEqual(parse_hs(None), (None, None))


class RedisUrlTests(SimpleTestCase):
    def connect(self, env):
        with patch.dict("os.environ", env), patch.object(redis_check, "_redis", None), \
                patch("redis.Redis.ping", return_value=True):
            if not env:
                redis_check.os.environ.pop("REDIS_URL", None)
            client = redis_check.get_redis()
            if client is not None:
                client.connection_pool.make_connection()  # fails on bad options
            return client

    def test_plain_and_tls_urls(self):
        self.assertIsNotNone(self.connect({"REDIS_URL": "redis://localhost:6379"}))
        self.assertIsNotNone(self.connect({"REDIS_URL": "rediss://localhost:6379"}))

    def test_no_url_turns_caching_off(self):
        self.assertIsNone(self.connect({}))
