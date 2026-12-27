# CricketQL

Ask a cricket question in plain English and get an answer from a real database.

CricketQL is an LLM agent built with LangGraph and Django. It looks at the database schema, writes the SQL, runs it on PostgreSQL and explains the result. It remembers the conversation, so follow-up questions work.

Try it at [cricketql.onrender.com](https://cricketql.onrender.com), or run it locally with the steps below.

## What you can ask

- Who has scored the most runs?
- What is Virat Kohli's strike rate?
- Best economy rate among bowlers with at least 50 wickets?
- Which wicketkeeper has the most stumpings?

The data covers T20 Internationals from 2005 to 2019. It has career totals for 2,006 players in three tables: batting, bowling and fielding.

## How it works

1. The browser sends the question to a Django endpoint.
2. If it is the first question in the chat, Redis is checked for a saved answer to it.
3. If there is none, a LangGraph agent takes over. It has four SQL tools: list the tables, read their schema, check a query and run a query.
4. The model decides which tools to call, reads the rows that come back and writes the answer.
5. The answer is streamed to the browser as it is written, and answers to first questions are saved in Redis for an hour.

| Part | Built with |
| --- | --- |
| Agent | LangGraph, LangChain `SQLDatabaseToolkit` |
| Model | `openai/gpt-oss-120b` on Groq |
| Backend | Python, Django, server-sent events |
| Data | PostgreSQL |
| Cache | Redis |

The main files are `text2query/core/tools/agent.py` (the agent) and `text2query/core/views.py` (caching and streaming).

## Run it locally

You need Python 3.12 or newer, PostgreSQL and a [Groq API key](https://console.groq.com/keys).

**1. Install**

```bash
git clone https://github.com/Kunwarshub/CricketQL.git
cd CricketQL/text2query
python -m venv venv
source venv/bin/activate      # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

**2. Create the database**

```sql
CREATE DATABASE cricketdb;
```

**3. Add a `.env` file** in the `text2query` folder:

```
DEBUG=True
PRIMARY_API_KEY=your_groq_api_key
FALLBACK_API_KEY=unused
DATABASE_URL=postgresql://postgres:your_password@localhost:5432/cricketdb
DB_URL=postgresql://cricketql_reader:choose_a_password@localhost:5432/cricketdb
```

Django uses `DATABASE_URL`. The agent uses `DB_URL`, which should be a user that can only read. `FALLBACK_API_KEY` is not used right now, but the settings file expects it to exist.

`DEBUG=True` is for your own machine only. On a server, leave it out and set `ALLOWED_HOSTS` to your domain and `SECRET_KEY` to a long random value. This makes one:

```bash
python -c "import secrets; print(secrets.token_urlsafe(50))"
```

Caching is optional. To turn it on, set `REDIS_URL` to a Redis address, such as `redis://localhost:6379` or a free Upstash database (`rediss://`).

**4. Create the tables and load the data**

```bash
python manage.py migrate
python manage.py load_data
```

If you already have a database from an older version, `migrate` alone is enough. It converts the highest scores for you.

**5. Create the agent's read-only user**, connected to `cricketdb`:

```sql
CREATE ROLE cricketql_reader LOGIN PASSWORD 'choose_a_password';
GRANT SELECT ON core_batting, core_bowling, core_fielding TO cricketql_reader;
```

Do not skip this step. The model writes its own SQL, so the database has to be what stops it from changing data.

**6. Start the app**

```bash
python manage.py runserver
```

Open [localhost:8000](http://localhost:8000).

## Deploy it

The app runs from `text2query/Dockerfile` or the `kunwarshub/nlptosql` image. Set these on the server:

| Setting | Value |
| --- | --- |
| `SECRET_KEY` | A long random value. The app will not start without it. |
| `ALLOWED_HOSTS` | Your domain, such as `cricketql.onrender.com` |
| `PRIMARY_API_KEY` | Your Groq API key |
| `FALLBACK_API_KEY` | Any value, such as `unused` |
| `DATABASE_URL` | The database, with a user that can create tables |
| `DB_URL` | The same database, with the read-only user |
| `REDIS_URL` | Optional, for caching |

Run `python manage.py migrate` against the database before starting a new version.

`GET /health` returns `200` while the app is running, even if the database is down. On a free host that sleeps when idle, call it every few minutes to keep the app awake. It also reads one row from the database every 6 hours, because free database hosts can pause idle projects.

## Limits

- Career totals only. It cannot answer questions about a single year, match or series.
- No Test, ODI or IPL data, and nothing after 2019.
- The model can still write a wrong query or misread a result.
- A chat remembers its last ten questions. This is kept in the server process, so it is lost on restart and only works with one worker process.
- Automated tests cover sessions, caching, chat memory, bad requests, agent failures and score parsing, not the answers the model gives.
