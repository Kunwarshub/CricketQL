from django.http import StreamingHttpResponse, JsonResponse
from .tools.agent import get_agent, clear_chat, save_chat
import json, logging, time, uuid
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from groq import RateLimitError
from django.shortcuts import render
import hashlib
from .models import Batting
from .services.redis_check import set_cache, get_cache, get_redis

logger = logging.getLogger(__name__)

# Free database hosts pause a project that gets no queries for days.
DB_PING_SECONDS = 6 * 60 * 60
_last_db_ping = None

def keep_database_awake():
    """Read one row, at most once every DB_PING_SECONDS."""
    global _last_db_ping
    now = time.monotonic()
    if _last_db_ping is not None and now - _last_db_ping < DB_PING_SECONDS:
        return
    _last_db_ping = now
    try:
        Batting.objects.values_list("id").first()
        logger.info("database ping ok")
    except Exception:
        logger.exception("database ping failed")

def health(request):
    """Says the app is running, even if the database is not."""
    keep_database_awake()
    return JsonResponse({"status": "ok"})

def landing(request):
    return render(request, 'landing.html')

def chat(request):
    return render(request, 'chat.html')

def get_thread_id(request):
    # Storing a value makes Django save the session and send the cookie.
    # session_key can't be used here: it is None until the session is saved.
    if "thread_id" not in request.session:
        request.session["thread_id"] = str(uuid.uuid4())
    return request.session["thread_id"]

def clear_session(request):
    old_thread_id = request.session.pop("thread_id", None)
    if old_thread_id:
        clear_chat(old_thread_id)
    get_thread_id(request)
    return JsonResponse({"status": "ok"})

def create_key(user_msg):
    msg_normalized = user_msg.lower().strip()
    hashed = hashlib.md5(msg_normalized.encode()).hexdigest()
    return hashed

MAX_QUESTION_LENGTH = 500

def read_question(request):
    """Return the question as text, or None if the request does not hold one."""
    try:
        message = json.loads(request.body).get("message")
    except (ValueError, AttributeError):
        return None
    return message.strip() if isinstance(message, str) else None

@csrf_exempt
@require_POST
def get_result(request):

    start = time.time()

    logger.info("redis status", extra={"redis_available": get_redis() is not None})
    user_msg = read_question(request)
    if not user_msg:
        return JsonResponse({"error": "Send a question."}, status=400)
    if len(user_msg) > MAX_QUESTION_LENGTH:
        return JsonResponse({"error": f"Keep questions under {MAX_QUESTION_LENGTH} characters."}, status=400)

    agent = get_agent()
    thread_id = get_thread_id(request)

    config = {"configurable" : {"thread_id": thread_id}}

    # The cache key is the question text alone, so it is only safe for the
    # first question. Later ones can depend on what was said before.
    history = agent.get_state(config).values.get("messages", [])
    is_first_message = not history

    def with_answer(answer):
        return history + [
            {"role": "user", "content": user_msg},
            {"role": "assistant", "content": answer},
        ]

    cache_key = create_key(user_msg)
    cached = get_cache(cache_key) if is_first_message else None
    if cached is not None:
        # Record the exchange so follow-up questions have context.
        save_chat(agent, thread_id, with_answer(cached))
        return JsonResponse({
            "response": cached
        })    

    def stream():


        input_tokens = 0
        output_tokens = 0
        full_response = []
        remember = history  # until there is a full answer, forget the question

        try:
            for chunk in agent.stream(
                {"messages": [{"role": "user", "content": user_msg}]},
                config=config,
                stream_mode="messages"
            ):
                message,metadata = chunk

                if metadata.get("langgraph_node") == "tools":
                    yield f"data: {json.dumps({'status': 'Querying database...'})}\n\n"

                if hasattr(message, "usage_metadata") and message.usage_metadata:
                    input_tokens = message.usage_metadata.get('input_tokens', 0)
                    output_tokens = message.usage_metadata.get('output_tokens', 0)

                if hasattr(message, 'content') and message.content:
                    if metadata.get("langgraph_node") == "model":
                        full_response.append(message.content)
                        yield f"data: {json.dumps({'token': message.content})}\n\n"

            if full_response:
                remember = with_answer("".join(full_response))
        except Exception as error:
            logger.exception("stream failed", extra={"thread_id": thread_id, "user_msg": user_msg})
            if isinstance(error, RateLimitError) and "per day" in str(error):
                reason = "CricketQL has reached its daily limit. Please try again later."
            elif isinstance(error, RateLimitError):
                reason = "CricketQL is busy right now. Please wait a minute and try again."
            else:
                reason = "Something went wrong. Please try again."
            yield f"data: {json.dumps({'error': reason})}\n\n"
            return
        finally:
            # Also runs if the visitor leaves early. A half-finished tool call
            # left in memory would make the model reject every later question.
            save_chat(agent, thread_id, remember)

        answer = "".join(full_response)
        if is_first_message and answer:
            set_cache(cache_key, answer)
        duration_ms = int((time.time()-start)*1000)
        logger.info("stream completed", extra={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "thread_id": thread_id,
            "duration_ms": duration_ms,
            "user_msg": user_msg,
            "md5": cache_key,
        })        
        yield "data: [DONE]\n\n"

    return StreamingHttpResponse(stream(), content_type="text/event-stream")