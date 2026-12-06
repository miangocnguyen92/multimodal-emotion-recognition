"""
Mood Diary – backend.

Run from the project root (the folder that contains backend/ and frontend/):
    uvicorn backend.app:app --reload
Then open http://127.0.0.1:8000
"""
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import ai, db

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"


@asynccontextmanager
async def lifespan(app):
    db.init()
    ai.preload_all()
    yield


app = FastAPI(title="Mood Diary", lifespan=lifespan)


# ======================= chats (the diary) =======================
class NewChat(BaseModel):
    agent_name: str = Field("", max_length=30)
    gender: str = "female"                 # 'female' | 'male'
    personality: str = "warm"


@app.post("/api/chats")
def create_chat(req: NewChat):
    gender = "male" if req.gender == "male" else "female"
    name = req.agent_name.strip() or ("Luna" if gender == "female" else "Leo")
    personality = req.personality if req.personality in ai.PERSONALITIES else "warm"
    chat_id = db.create_chat(name, gender, personality, ai.greeting(name))
    return {"id": chat_id}


@app.get("/api/chats")
def list_chats():
    return [{k: c[k] for k in ("id", "title", "agent_name", "gender", "updated_at", "top_emotion")}
            for c in db.list_chats()]


@app.get("/api/chats/{chat_id}")
def get_chat(chat_id: int):
    chat = db.get_chat(chat_id)
    if not chat:
        raise HTTPException(404, "Chat not found")
    return {"chat": chat, "messages": db.messages(chat_id)}


class Rename(BaseModel):
    title: str = Field(..., min_length=1, max_length=80)


@app.patch("/api/chats/{chat_id}")
def rename_chat(chat_id: int, req: Rename):
    if not db.get_chat(chat_id):
        raise HTTPException(404, "Chat not found")
    db.rename_chat(chat_id, req.title.strip())
    return {"ok": True}


@app.get("/api/status")
def status():
    """Which models are loaded, still loading, or failed (with the error)."""
    return ai.STATUS


@app.delete("/api/chats/{chat_id}")
def delete_chat(chat_id: int):
    db.delete_chat(chat_id)
    return {"ok": True}


class NewMessage(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)
    source: str = "typed"                  # 'typed' | 'spoken'
    duration: float | None = Field(None, ge=0, le=3600)   # seconds of speech
    emotions: dict[str, float] | None = None          # combined result, already shown to the user
    voice_emotions: dict[str, float] | None = None    # tone of voice only (spoken messages)
    text_emotions: dict[str, float] | None = None     # words only


@app.post("/api/chats/{chat_id}/messages")
def send_message(chat_id: int, req: NewMessage):
    """Save the user's message, then stream the companion's reply and save it when done."""
    chat = db.get_chat(chat_id)
    if not chat:
        raise HTTPException(404, "Chat not found")
    past = db.messages(chat_id)
    history = [{"role": m["role"], "content": m["content"]} for m in past[-ai.HISTORY_TURNS:]]
    earlier_emotions = [m["emotions"] for m in past if m["role"] == "user" and m["emotions"]]
    text = req.text.strip()
    spoken = req.source == "spoken"
    user_msg_id = db.add_message(chat_id, "user", text, "spoken" if spoken else "typed",
                                 round(req.duration, 1) if spoken and req.duration else None)
    if req.emotions:
        # the browser already analysed voice + words while you were talking: save it straight away
        current_emotions = ai.normalise(req.emotions)
        db.set_emotions(user_msg_id, current_emotions)
    else:
        current_emotions = ai.quick_text_emotion(text)
    voice = ai.normalise(req.voice_emotions) if req.voice_emotions else None
    words = ai.normalise(req.text_emotions) if req.text_emotions else None
    prompt = ai.build_prompt(chat, history, text, current_emotions, earlier_emotions, voice, words)

    def generate():
        reply, t0, first = "", time.perf_counter(), None
        try:
            for piece in ai.stream_reply(prompt):
                if first is None:
                    first = time.perf_counter() - t0
                reply += piece
                yield piece
        finally:
            total = time.perf_counter() - t0
            print(f"[timing] LLM: first words after {first or 0:.1f}s, full reply {total:.1f}s "
                  f"({len(reply.split())} words)", flush=True)
            if reply.strip():
                db.add_message(chat_id, "assistant", reply.strip())

    return StreamingResponse(generate(), media_type="text/plain; charset=utf-8",
                             headers={"X-User-Message-Id": str(user_msg_id)})


class Emotions(BaseModel):
    emotions: dict[str, float]


@app.patch("/api/messages/{message_id}/emotions")
def save_emotions(message_id: int, req: Emotions):
    db.set_emotions(message_id, ai.normalise(req.emotions))
    return {"ok": True}


# ======================= speech & emotion =======================
class TextIn(BaseModel):
    text: str


@app.post("/api/emotion")
def emotion_from_text(req: TextIn):
    if not ai.is_ready("text_emotion"):          # still loading: answer at once instead of making the chat wait
        return {"emotions": None, "loading": True}
    t0 = time.perf_counter()
    p = ai.safe(ai.text_emotion, req.text)
    print(f"[timing] Text emotion: {time.perf_counter() - t0:.1f}s", flush=True)
    if p is None:
        return JSONResponse(status_code=500, content={"error": "text emotion model failed, see terminal"})
    return {"emotions": p}


@app.post("/api/transcribe")
def transcribe(audio: UploadFile = File(...)):
    t0 = time.perf_counter()
    data = audio.file.read()
    try:
        audio_np = ai.decode_audio_bytes(data)
    except Exception as e:
        # empty or cut-off recording (e.g. mic stopped right away): not a crash, just nothing heard
        print(f"Could not read the recording ({len(data)} bytes): {type(e).__name__}: {e}", flush=True)
        return {"text": ""}
    if len(audio_np) < 16000 * 0.3:              # under 0.3 s of sound
        return {"text": ""}
    try:
        text = ai.transcribe_audio(data, audio_np)
        print(f"[timing] Whisper: {len(audio_np) / 16000:.1f}s of speech transcribed in "
              f"{time.perf_counter() - t0:.1f}s -> {text!r}", flush=True)
        return {"text": text}
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"error": f"{type(e).__name__}: {e}"})


@app.post("/api/voice-emotion")
def voice_emotion(audio: UploadFile = File(...)):
    if not ai.is_ready("voice_emotion"):
        return {"emotions": None, "loading": True}
    t0 = time.perf_counter()
    data = audio.file.read()
    p = ai.safe(lambda: ai.voice_emotion(ai.decode_audio_bytes(data))) if len(data) > 1000 else None
    print(f"[timing] Voice emotion: {time.perf_counter() - t0:.1f}s", flush=True)
    return {"emotions": p}


# ======================= dashboard =======================
NEGATIVE = ("sad", "angry", "fearful", "disgusted")


def negativity(e: dict) -> float:
    return sum(e.get(k, 0) for k in NEGATIVE)


@app.get("/api/dashboard")
def dashboard(days: int = 7):
    """days = 7 (this week), 30 (month) or 0 (all time)."""
    chats = db.list_chats(days or None)
    scored = [c for c in chats if c["mix"]]
    overall = db.average([e for c in chats for e in c["timeline"]])

    most_felt = None
    if overall:                                  # ignore neutral: show the strongest real feeling
        k = max((e for e in ai.EMOTIONS if e != "neutral"), key=lambda e: overall[e])
        most_felt = {"emotion": k, "share": overall[k]}

    brightest = None
    if scored:
        b = max(scored, key=lambda c: c["mix"]["happy"])
        brightest = {"id": b["id"], "title": b["title"], "happy": b["mix"]["happy"]}

    moments, compared, lighter = [], 0, 0
    for c in scored:
        if len(c["timeline"]) < 2:
            continue
        compared += 1
        first, last = negativity(c["timeline"][0]), negativity(c["timeline"][-1])
        if last < first:
            lighter += 1
        if abs(first - last) >= 0.15:
            moments.append({
                "kind": "lifted" if last < first else "heavier",
                "chat_id": c["id"], "title": c["title"],
                "from": round(first, 2), "to": round(last, 2),
            })
    moments.sort(key=lambda m: abs(m["from"] - m["to"]), reverse=True)

    # strongest single difficult feeling in each chat ("Sad peak in ...")
    peaks = []
    for c in scored:
        tl, best = c["timeline"], None
        for i, e in enumerate(tl):
            for k in NEGATIVE:
                if e.get(k, 0) >= 0.5 and (best is None or e[k] > best[2]):
                    best = (i, k, e[k])
        if best:
            last = tl[-1]
            peaks.append({"kind": "peak", "chat_id": c["id"], "title": c["title"], "emotion": best[1],
                          "value": round(best[2], 2), "index": best[0] + 1, "of": len(tl),
                          "ended": max(last, key=last.get)})
    peaks.sort(key=lambda m: m["value"], reverse=True)
    moments = moments[:2] + peaks[:2]

    return {
        "kpis": {
            "chats": len(chats),
            "messages_scored": sum(len(c["timeline"]) for c in chats),
            "most_felt": most_felt,
            "brightest": brightest,
            "lighter": {"count": lighter, "of": compared},
        },
        "overall": overall,
        "chats": [{k: c[k] for k in ("id", "title", "agent_name", "updated_at", "mix", "top_emotion")}
                  for c in scored],
        "moments": moments,
    }


# ======================= frontend =======================
app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")
