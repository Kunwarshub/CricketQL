from collections import OrderedDict
from threading import Lock

from langchain.agents import create_agent
from langchain_groq import ChatGroq
from langgraph.checkpoint.memory import MemorySaver
from dotenv import load_dotenv
import os
from langchain_community.utilities import SQLDatabase
from langchain_core.tools import tool
from django.db import connection

from core.models import Batting, Bowling, Fielding

load_dotenv()

SYSTEM_PROMPT = """You are CricketQL, a cricket data assistant.
For greetings or non-data questions, respond immediately without using any tools.
Only use tools when the user asks for specific cricket statistics or data.

What the data is:
- Men's T20 International career totals, 2005 to 2019, one row per player in each table.
- There is no Test, ODI, IPL or women's data, nothing after 2019, and no breakdown by year, match, opponent or venue. If asked for any of these, say the data does not cover it. Do not answer from memory.

Finding players:
- player_name is usually initials, surname and team, such as 'V Kohli (INDIA)'. Some players have a full name, such as 'Babar Azam (PAK)'.
- Search by surname: player_name ILIKE '%kohli%'. Never search for the full name first. If there is no match, try a shorter part of the name or another spelling.
- If several players match, use the initials and team to choose. If it is still unclear, ask which one the user means.
- Some players have several teams, such as 'MS Chapman (HKG/NZ)', and a few have none: '()'. Filter by team with a regex: player_name ~ '[(/]NZ[/)]'.

Tables (PostgreSQL):
{tables}

Columns that are easy to misread:
- Put double quotes around column names with capital letters: "Runs", "HS", "Ave".
- core_batting: "HS" is the highest score. "HS_not_out" is true if that innings was not out; show it with a star, such as 94*. "Cent" and "half_Cent" count hundreds and fifties. fours and sixes count boundaries.
- core_bowling: "Runs" is runs conceded. fours and fives count four- and five-wicket hauls, not boundaries. "Overs" 284.5 means 284 overs and 5 balls. For "Ave", "Econ" and "SR", lower is better.
- core_bowling: "BBI" is text, wickets/runs. Best figures first: ORDER BY split_part("BBI", '/', 1)::int DESC, split_part("BBI", '/', 2)::int ASC.
- core_fielding: "Dis" is dismissals, "Ct" catches, "St" stumpings. "Ct_Wk" are catches as wicketkeeper, "Ct_Fi" as a fielder. "MD_total" is the most dismissals in one innings. "DPI" is dismissals per innings.
- span is a range of years that excludes its upper end. First year: lower(span). Last year: upper(span) - 1.

Writing queries:
- The tables above are all there is, so write the query straight away.
- Only run SELECT queries. Select only the columns you need, and at most 20 rows unless the user asks for more.
- Always filter NULL values in the columns you rank or compare.
- Always use ORDER BY when ranking.
- Check for ties: use FETCH FIRST n ROWS WITH TIES instead of LIMIT n, and name everyone who is level.
- When ranking by an average or rate ("Ave", "SR", "Econ", "DPI"), require a sensible minimum, such as 20 innings, unless the user gives one. Say which minimum you used."""

MAX_RESULT_LENGTH = 4000

def describe_table(model):
    columns = ", ".join(
        f'"{field.column}" {field.db_type(connection)}'
        for field in model._meta.fields if not field.primary_key
    )
    return f"- {model._meta.db_table}: {columns}"

def make_query_tool(db):
    @tool
    def sql_db_query(query: str) -> str:
        """Run one PostgreSQL SELECT query and get the rows back. If it returns an error, fix the query and try again."""
        result = str(db.run_no_throw(query))
        if len(result) > MAX_RESULT_LENGTH:
            result = result[:MAX_RESULT_LENGTH] + "... (cut off: too many rows. Use a filter, LIMIT or COUNT.)"
        return result or "No rows found."
    return sql_db_query

_agent = None
_memory = MemorySaver()

MAX_CHATS = 200     # oldest chats are forgotten first, to limit server memory
MAX_MESSAGES = 20   # ten questions and their answers
_chats = OrderedDict()
_chats_lock = Lock()

def clear_chat(thread_id):
    """Forget a conversation."""
    with _chats_lock:
        _chats.pop(thread_id, None)
    _memory.delete_thread(thread_id)

def save_chat(agent, thread_id, messages):
    """Make these messages the chat's whole memory.

    Saving only questions and answers drops the tool calls and results behind
    them. Those are large, and would be sent to the model again every time.
    """
    clear_chat(thread_id)
    if not messages:
        return
    config = {"configurable": {"thread_id": thread_id}}
    agent.update_state(config, {"messages": messages[-MAX_MESSAGES:]}, as_node="model")
    with _chats_lock:
        _chats[thread_id] = True
        oldest = next(iter(_chats)) if len(_chats) > MAX_CHATS else None
    if oldest:
        clear_chat(oldest)

def get_agent():
    global _agent
    if _agent == None:


        db = SQLDatabase.from_uri(
            os.getenv("DB_URL"),
            include_tables=["core_batting", "core_bowling", "core_fielding"],
            engine_args={
                # Every query runs in a read-only transaction. This is a safety
                # net: a database user that can only read is still stronger.
                "execution_options": {"postgresql_readonly": True},
                # Replace connections the host closed while the app was idle.
                "pool_pre_ping": True,
            },
        )


        llm = ChatGroq(api_key=os.getenv("PRIMARY_API_KEY"), model="openai/gpt-oss-120b")

        tables = "\n".join(describe_table(model) for model in (Batting, Bowling, Fielding))

        _agent = create_agent(model=llm, checkpointer=_memory, tools=[make_query_tool(db)], system_prompt=SYSTEM_PROMPT.replace("{tables}", tables))
    
    return _agent