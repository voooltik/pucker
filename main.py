import asyncio
import httpx
import uvicorn
import sqlite3
import random
import json
import uuid
from datetime import datetime, date, timedelta
from fastapi import FastAPI, Body, Request
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton

# --- НАСТРОЙКИ ---
BOT_TOKEN = "8346617309:AAGjmVu80EupUEVSU6ry8MuWOiNbdyrQbqM" 
TMDB_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJhdWQiOiIyYjE3OTg0N2UxZGRkNDkzZTA5YWYxNmMyNTFjNzYzMSIsIm5iZiI6MTc2ODczNDgzOC45MTkwMDAxLCJzdWIiOiI2OTZjYzA3NjQ0YTk3MTUzYTczNmFlNjQiLCJzY29wZXMiOlsiYXBpX3JlYWQiXSwidmVyc2lvbiI6MX0.k5_8AqXp2rMg7Gdm1MXwRpOqjxQ8-XVzCTlz_-yMZQQ"
APP_URL = "https://your-domain.com" 
BOT_USERNAME = "YourBotName_bot" 

ADMIN_IDS = [544039604, 123456789] 

app = FastAPI()
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
HEADERS = {"Authorization": f"Bearer {TMDB_TOKEN}", "accept": "application/json"}

# --- БАЗА ДАННЫХ ---
def init_db():
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    curr.execute('''CREATE TABLE IF NOT EXISTS prefs (user_id TEXT PRIMARY KEY, genres TEXT, selected_movies TEXT)''')
    curr.execute('''CREATE TABLE IF NOT EXISTS room_likes (room_id TEXT, user_id TEXT, movie_id TEXT, title TEXT, poster TEXT)''')
    curr.execute('''CREATE TABLE IF NOT EXISTS room_participants (room_id TEXT, user_id TEXT, is_ready INTEGER DEFAULT 0, PRIMARY KEY (room_id, user_id))''')
    curr.execute('''CREATE TABLE IF NOT EXISTS all_users (user_id INTEGER PRIMARY KEY, username TEXT, joined_at DATETIME)''')
    curr.execute('''CREATE TABLE IF NOT EXISTS analytics (action_name TEXT PRIMARY KEY, count INTEGER DEFAULT 0)''')
    curr.execute('''CREATE TABLE IF NOT EXISTS daily_activity (date TEXT, user_id TEXT, action TEXT)''')
    # Добавил unique для referrals чтобы один юзер считался только один раз для реферала
    curr.execute('''CREATE TABLE IF NOT EXISTS referrals (ref_id TEXT PRIMARY KEY, count INTEGER DEFAULT 0)''')
    # Новая таблица для трекинга уникальных переходов по рефке
    curr.execute('''CREATE TABLE IF NOT EXISTS referral_tracking (user_id TEXT, ref_id TEXT, PRIMARY KEY(user_id, ref_id))''')
    conn.commit()
    conn.close()

def track_action(action_name, user_id=None):
    try:
        conn = sqlite3.connect('users.db')
        curr = conn.cursor()
        curr.execute("INSERT OR IGNORE INTO analytics (action_name, count) VALUES (?, 0)", (action_name,))
        curr.execute("UPDATE analytics SET count = count + 1 WHERE action_name = ?", (action_name,))
        
        if user_id:
            today = str(date.today())
            curr.execute("INSERT INTO daily_activity (date, user_id, action) VALUES (?, ?, ?)", (today, str(user_id), action_name))
            
        conn.commit()
        conn.close()
    except Exception as e: 
        print(f"Tracking error: {e}")

def db_register_user(user_id, username):
    is_new = False
    try:
        conn = sqlite3.connect('users.db')
        curr = conn.cursor()
        # Проверяем, есть ли пользователь
        curr.execute("SELECT 1 FROM all_users WHERE user_id = ?", (user_id,))
        if not curr.fetchone():
            curr.execute("INSERT INTO all_users (user_id, username, joined_at) VALUES (?, ?, ?)", (user_id, username, datetime.now()))
            is_new = True
        conn.commit()
        conn.close()
    except Exception: pass
    return is_new

def track_referral(ref_id, user_id):
    if not ref_id or not user_id: return
    try:
        conn = sqlite3.connect('users.db')
        curr = conn.cursor()
        # Проверяем, засчитывали ли мы уже этого юзера для этой рефки
        curr.execute("SELECT 1 FROM referral_tracking WHERE user_id = ? AND ref_id = ?", (str(user_id), ref_id))
        if not curr.fetchone():
            curr.execute("INSERT INTO referral_tracking (user_id, ref_id) VALUES (?, ?)", (str(user_id), ref_id))
            curr.execute("UPDATE referrals SET count = count + 1 WHERE ref_id = ?", (ref_id,))
            conn.commit()
        conn.close()
    except Exception: pass

init_db()

class PrefsData(BaseModel):
    user_id: str
    genres: str
    movies: list

class BroadcastData(BaseModel):
    admin_id: int
    text: str

class UserRegData(BaseModel):
    user_id: int
    username: str
    start_param: str = "" # Добавили параметр старта

class RefCreateData(BaseModel):
    admin_id: int
    ref_id: str

# Вспомогательная для фильтров
def apply_common_filters(url_params: list, year: str, rating: str, duration: str):
    if year == "old": url_params.append("primary_release_date.lte=1999-12-31")
    elif year == "2000-2010":
        url_params.append("primary_release_date.gte=2000-01-01")
        url_params.append("primary_release_date.lte=2010-12-31")
    elif year == "2010-2020":
        url_params.append("primary_release_date.gte=2010-01-01")
        url_params.append("primary_release_date.lte=2020-12-31")
    elif year == "new": url_params.append("primary_release_date.gte=2020-01-01")

    if rating == "6": url_params.append("vote_average.gte=6.0")
    elif rating == "7": url_params.append("vote_average.gte=7.0")
    elif rating == "8": url_params.append("vote_average.gte=8.0")

    if duration == "short": url_params.append("with_runtime.lte=90")
    elif duration == "medium": 
        url_params.append("with_runtime.gte=90")
        url_params.append("with_runtime.lte=120")
    elif duration == "long": url_params.append("with_runtime.gte=120")
    return url_params

# --- API ---

@app.post("/api/register_webapp")
async def register_webapp(data: UserRegData):
    is_new = db_register_user(data.user_id, data.username)
    
    # Если передан ref параметр из WebApp (startapp=ref123), засчитываем
    if data.start_param:
        # Засчитываем только если юзер новый, или просто уникальный переход (логику можно менять)
        # Сейчас засчитает, если этот юзер еще не переходил по этой ссылке
        track_referral(data.start_param, data.user_id)

    track_action("webapp_open", data.user_id)
    return {"status": "ok", "is_new": is_new}

@app.get("/api/check_admin")
async def check_admin(user_id: int):
    try:
        me = await bot.get_me()
        b_name = me.username
    except:
        b_name = BOT_USERNAME
    return {"is_admin": user_id in ADMIN_IDS, "bot_username": b_name}

@app.get("/api/admin/stats")
async def get_stats(user_id: int):
    if user_id not in ADMIN_IDS: return {"error": "Access denied"}
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    
    today = str(date.today())
    yesterday = str(date.today() - timedelta(days=1))

    # Всего пользователей
    curr.execute("SELECT COUNT(*) FROM all_users")
    total_users = curr.fetchone()[0]

    # СТАТИСТИКА СЕГОДНЯ
    # Активные (DAU)
    curr.execute("SELECT COUNT(DISTINCT user_id) FROM daily_activity WHERE date = ?", (today,))
    dau_today = curr.fetchone()[0]
    # Новые (по дате регистрации)
    curr.execute("SELECT COUNT(*) FROM all_users WHERE date(joined_at) = ?", (today,))
    new_today = curr.fetchone()[0]

    # СТАТИСТИКА ВЧЕРА
    curr.execute("SELECT COUNT(DISTINCT user_id) FROM daily_activity WHERE date = ?", (yesterday,))
    dau_yesterday = curr.fetchone()[0]
    curr.execute("SELECT COUNT(*) FROM all_users WHERE date(joined_at) = ?", (yesterday,))
    new_yesterday = curr.fetchone()[0]

    # Рефералы
    curr.execute("SELECT ref_id, count FROM referrals")
    refs = [{"ref_id": row[0], "count": row[1]} for row in curr.fetchall()]

    conn.close()
    return {
        "total_users": total_users, 
        "stats_today": {"active": dau_today, "new": new_today},
        "stats_yesterday": {"active": dau_yesterday, "new": new_yesterday},
        "referrals": refs
    }

@app.get("/api/admin/custom_stats")
async def get_custom_stats(user_id: int, start: str, end: str):
    if user_id not in ADMIN_IDS: return {"error": "Access denied"}
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    
    # Активные за период (уникальные за весь период)
    curr.execute("SELECT COUNT(DISTINCT user_id) FROM daily_activity WHERE date >= ? AND date <= ?", (start, end))
    active_period = curr.fetchone()[0]
    
    # Новые за период
    curr.execute("SELECT COUNT(*) FROM all_users WHERE date(joined_at) >= ? AND date(joined_at) <= ?", (start, end))
    new_period = curr.fetchone()[0]
    
    conn.close()
    return {"active": active_period, "new": new_period}

@app.get("/api/admin/users_list")
async def get_users_list(user_id: int, limit: int = 50):
    if user_id not in ADMIN_IDS: return {"error": "Access denied"}
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    # Берем последних зарегистрированных
    curr.execute("SELECT user_id, username, joined_at FROM all_users ORDER BY joined_at DESC LIMIT ?", (limit,))
    users = [{"id": r[0], "username": r[1], "date": r[2][:19]} for r in curr.fetchall()]
    conn.close()
    return {"users": users}

@app.post("/api/admin/create_ref")
async def create_ref(data: RefCreateData):
    if data.admin_id not in ADMIN_IDS: return {"status": "error"}
    try:
        conn = sqlite3.connect('users.db')
        curr = conn.cursor()
        curr.execute("INSERT INTO referrals (ref_id, count) VALUES (?, 0)", (data.ref_id,))
        conn.commit()
        conn.close()
        return {"status": "ok"}
    except:
        return {"status": "exists"}

@app.post("/api/admin/broadcast")
async def broadcast_message(data: BroadcastData):
    if data.admin_id not in ADMIN_IDS: return {"status": "error", "message": "Access denied"}
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    curr.execute("SELECT user_id FROM all_users")
    users = curr.fetchall()
    conn.close()
    count = 0
    blocked = 0
    for row in users:
        try:
            await bot.send_message(chat_id=row[0], text=data.text)
            count += 1
            await asyncio.sleep(0.05)
        except Exception: blocked += 1
    return {"status": "ok", "sent": count, "failed": blocked}

# ... остальные эндпоинты (save_prefs, create_room, search, popular, recommend, etc) ...
# Они остаются без изменений, просто убедись, что они есть в файле, 
# я их сократил для краткости ответа, но вставь из прошлого файла.
@app.get("/api/get_prefs")
async def get_prefs(user_id: str):
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    curr.execute('SELECT genres, selected_movies FROM prefs WHERE user_id=?', (user_id,))
    res = curr.fetchone()
    conn.close()
    if res:
        try: movies = json.loads(res[1]) if res[1] else []
        except: movies = []
        return {"has_prefs": True, "genres": res[0], "movies": movies}
    return {"has_prefs": False, "genres": "", "movies": []}

@app.post("/api/save_prefs")
async def save_prefs(data: PrefsData):
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    curr.execute('INSERT OR REPLACE INTO prefs (user_id, genres, selected_movies) VALUES (?, ?, ?)', (data.user_id, data.genres, json.dumps(data.movies)))
    conn.commit()
    conn.close()
    track_action("save_prefs", data.user_id)
    return {"status": "ok"}

@app.get("/api/create_room")
async def create_room(user_id: str = None):
    track_action("create_room", user_id)
    room_id = str(random.randint(10000, 99999))
    return {"room_id": room_id}

@app.get("/api/set_ready")
async def set_ready(room_id: str, user_id: str):
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    curr.execute('INSERT OR REPLACE INTO room_participants (room_id, user_id, is_ready) VALUES (?, ?, 1)', (room_id, user_id))
    conn.commit()
    conn.close()
    return {"status": "ready"}

@app.get("/api/check_room_start")
async def check_room_start(room_id: str):
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    curr.execute('SELECT COUNT(*) FROM room_participants WHERE room_id = ? AND is_ready = 1', (room_id,))
    ready_count = curr.fetchone()[0]
    conn.close()
    return {"start": ready_count >= 2}

@app.get("/api/like_movie")
async def like_movie(room_id: str, user_id: str, movie_id: str, title: str, poster: str):
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    curr.execute('SELECT count(*) FROM room_likes WHERE room_id=? AND user_id=? AND movie_id=?', (room_id, user_id, movie_id))
    if curr.fetchone()[0] == 0:
        curr.execute('INSERT INTO room_likes VALUES (?, ?, ?, ?, ?)', (room_id, user_id, movie_id, title, poster))
        conn.commit()
        track_action("tinder_like", user_id)
    curr.execute('''SELECT COUNT(DISTINCT user_id) FROM room_likes WHERE room_id = ? AND movie_id = ?''', (room_id, movie_id))
    count = curr.fetchone()[0]
    conn.close()
    if count >= 2: track_action("match_found", user_id)
    return {"match": count >= 2}

@app.get("/api/check_matches")
async def check_matches(room_id: str):
    conn = sqlite3.connect('users.db')
    curr = conn.cursor()
    curr.execute('''SELECT title, poster FROM room_likes WHERE room_id = ? GROUP BY movie_id HAVING COUNT(DISTINCT user_id) >= 2''', (room_id,))
    res = curr.fetchone()
    conn.close()
    if res: return {"match": True, "title": res[0], "poster": res[1]}
    return {"match": False}

@app.get("/api/search")
async def search_movie(query: str = "", page: int = 1, year: str = "", rating: str = "", duration: str = ""):
    if query:
        track_action("search_text")
        url = f"https://api.themoviedb.org/3/search/movie?language=ru-RU&query={query}&page={page}&include_adult=false"
    else:
        base_params = ["language=ru-RU","sort_by=popularity.desc","include_adult=false",f"page={page}"]
        params = apply_common_filters(base_params, year, rating, duration)
        query_str = "&".join(params)
        url = f"https://api.themoviedb.org/3/discover/movie?{query_str}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        res = await client.get(url, headers=HEADERS)
        return res.json()

@app.get("/api/popular")
async def get_popular(page: int = 1, year: str = "", rating: str = "", duration: str = "", room_id: str = None):
    if page == 1:
        if room_id:
            try: page = (int(room_id) % 10) + 1 
            except: page = random.randint(1, 10)
        else: page = random.randint(1, 10)
    base_params = ["language=ru-RU","sort_by=popularity.desc","vote_count.gte=100", f"page={page}"]
    params = apply_common_filters(base_params, year, rating, duration)
    query_str = "&".join(params)
    url = f"https://api.themoviedb.org/3/discover/movie?{query_str}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        res = await client.get(url, headers=HEADERS)
        return res.json()

@app.get("/api/recommend")
async def get_recommend(genres: str, mood: str = "", page: int = 1, year: str = "", rating: str = "", duration: str = ""):
    mood_map = {"laugh": "35", "scary": "27|53", "mystery": "9648|878", "action": "28|12"}
    mood_ids = mood_map.get(mood, "")
    user_genres_piped = genres.replace(',', '|')
    combined_genres = mood_ids if mood_ids else user_genres_piped
    target_page = random.randint(1, 5) if page == 1 else page

    base_params = ["language=ru-RU", f"with_genres={combined_genres}", "vote_count.gte=100", "sort_by=popularity.desc", f"page={target_page}"]
    params = apply_common_filters(base_params, year, rating, duration)
    query_str = "&".join(params)
    
    async with httpx.AsyncClient(timeout=20.0) as client:
        url = f"https://api.themoviedb.org/3/discover/movie?{query_str}"
        res = await client.get(url, headers=HEADERS)
        data = res.json()
        if target_page > 1 and (not data.get('results') or len(data['results']) == 0):
            base_params[-1] = "page=1"
            query_str = "&".join(apply_common_filters(base_params[:-1] + ["page=1"], year, rating, duration))
            url = f"https://api.themoviedb.org/3/discover/movie?{query_str}"
            res = await client.get(url, headers=HEADERS)
            data = res.json()
        return data

@app.get("/api/roulette")
async def get_roulette():
    track_action("roulette_spin")
    page = random.randint(1, 100)
    url = f"https://api.themoviedb.org/3/discover/movie?language=ru-RU&include_adult=false&vote_count.gte=100&vote_average.gte=5.0&page={page}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        res = await client.get(url, headers=HEADERS)
        data = res.json()
        return random.choice(data.get('results', [])) if 'results' in data and len(data['results']) > 0 else {}

@app.get("/")
async def read_index(): return FileResponse("index.html")
@app.get("/style.css")
async def read_css(): return FileResponse("style.css")

# --- БОТ ---
@dp.message(Command("start"))
async def start(message: types.Message, command: Command = None):
    # Если юзер запустил бота по рефке
    if command and command.args:
        track_referral(command.args, message.from_user.id)

    db_register_user(message.from_user.id, message.from_user.username)
    
    text = (
        f"Привет, {message.from_user.first_name}! 🍿\n\n"
        "Я помогу тебе выбрать фильм на вечер.\n"
        "Жми кнопку ниже, чтобы начать!"
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🚀 ЗАПУСТИТЬ", web_app=WebAppInfo(url=APP_URL))]])
    await message.answer(text, reply_markup=markup, parse_mode="Markdown")

async def main():
    config = uvicorn.Config(app, host="0.0.0.0", port=8000)
    server = uvicorn.Server(config)
    await asyncio.gather(server.serve(), dp.start_polling(bot, allowed_updates=["message"]))

if __name__ == "__main__":
    asyncio.run(main())