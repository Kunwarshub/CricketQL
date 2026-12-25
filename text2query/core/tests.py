import json
from unittest.mock import patch

from django.test import Client, SimpleTestCase, override_settings
from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from core.management.commands.load_data import parse_hs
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
                self.assertEqual(body, 'data: {"error": "The agent failed"}\n\n')
                self.assertEqual(self.ask(client, "two"), (" | ".join(earlier + ["two"]), False))
                self.cache.clear()


class HealthTests(SimpleTestCase):
    # SimpleTestCase fails if a view queries the database.
    def test_health_returns_200(self):
        res = Client().get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "ok"})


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
