import datetime
import hmac
import json
import os
import random
import sqlite3
import time
from threading import Thread

import discord
from discord import app_commands
from discord.ext import commands, tasks
from flask import Flask

# =========================================================
# 1. 환경설정 및 채널/보안 상수
# =========================================================
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "vip_bot.db").strip() or "vip_bot.db"
SONGS_FILE = os.getenv("SONGS_FILE", "songs.json").strip() or "songs.json"
HISTORY_FILE = (
    os.getenv("HISTORY_FILE", "recommend_history.json").strip()
    or "recommend_history.json"
)

WELCOME_CHANNEL_ID = 1566415614057127936
RECOMMEND_CHANNEL_ID = 1566416489270087843

UNLOCK_PASSWORD = os.getenv("BOT_UNLOCK_PASSWORD", "").strip()
OWNER_USER_ID = int((os.getenv("OWNER_USER_ID", "0") or "0").strip())

_allowed_raw = os.getenv("ALLOWED_GUILD_IDS", "").strip()
ALLOWED_GUILD_IDS: set[int] = {
    int(x.strip()) for x in _allowed_raw.split(",") if x.strip().isdigit()
}

SYNC_COMMANDS_ON_READY = os.getenv("SYNC_COMMANDS_ON_READY", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}

MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 300  # 5분

KST = datetime.timezone(datetime.timedelta(hours=9))

# =========================================================
# 2. Keep-Alive 웹 서버 (Render 무료 슬립 대응)
# =========================================================
web_app = Flask(__name__)


@web_app.route("/")
@web_app.route("/health")
def home():
    return "VIP Bot is alive and running!", 200


def run_web():
    port = int((os.getenv("PORT", "10000") or "10000").strip())
    web_app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


def keep_alive():
    t = Thread(target=run_web, daemon=True)
    t.start()


# =========================================================
# 3. SQLite 영구 DB 초기화 및 인증/관리 헬퍼
# =========================================================
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS unlocked_guilds (
                guild_id INTEGER PRIMARY KEY,
                unlocked_by INTEGER NOT NULL,
                unlocked_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS work_records (
                user_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS warnings (
                user_id INTEGER PRIMARY KEY,
                count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS warning_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                moderator_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS votes (
                user_id INTEGER PRIMARY KEY,
                member_name TEXT NOT NULL
            )
            """
        )
        conn.commit()


def is_guild_unlocked(guild_id: int) -> bool:
    if ALLOWED_GUILD_IDS and guild_id in ALLOWED_GUILD_IDS:
        return True
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM unlocked_guilds WHERE guild_id = ?", (guild_id,)
        ).fetchone()
        return row is not None


def unlock_guild(guild_id: int, user_id: int):
    now_str = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO unlocked_guilds (guild_id, unlocked_by, unlocked_at)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                unlocked_by = excluded.unlocked_by,
                unlocked_at = excluded.unlocked_at
            """,
            (guild_id, user_id, now_str),
        )
        conn.commit()


def verify_password(plain: str) -> bool:
    if not UNLOCK_PASSWORD:
        return False
    candidate = (plain or "").strip()
    return hmac.compare_digest(
        candidate.encode("utf-8"), UNLOCK_PASSWORD.encode("utf-8")
    )


failed_attempts: dict[int, list[float]] = {}


def record_failed_attempt(guild_id: int) -> int:
    now = time.monotonic()
    history = [
        t for t in failed_attempts.get(guild_id, []) if now - t < LOCKOUT_SECONDS
    ]
    history.append(now)
    failed_attempts[guild_id] = history
    return len(history)


def remaining_lockout_seconds(guild_id: int) -> int:
    now = time.monotonic()
    history = [
        t for t in failed_attempts.get(guild_id, []) if now - t < LOCKOUT_SECONDS
    ]
    failed_attempts[guild_id] = history
    if len(history) < MAX_FAILED_ATTEMPTS:
        return 0
    oldest = history[0]
    return max(1, int(LOCKOUT_SECONDS - (now - oldest)))


def add_warning_log(
    guild_id: int, user_id: int, mod_id: int, action: str, reason: str
):
    now_str = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO warning_logs (guild_id, user_id, moderator_id, action, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, mod_id, action, reason, now_str),
        )
        conn.commit()


def get_warning_count(user_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT count FROM warnings WHERE user_id = ?", (user_id,)
        ).fetchone()
        return int(row[0]) if row else 0


def set_warning_count(user_id: int, count: int):
    count = max(0, count)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO warnings (user_id, count) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET count = excluded.count
            """,
            (user_id, count),
        )
        conn.commit()


# =========================================================
# 4. 빅뱅 팬덤 데이터 (옛날 곡 이력/임베드 양식 + 퀴즈 30문제 + 투표)
# =========================================================
DEFAULT_SONGS = [
    {"title": "거짓말", "url": ""},
    {"title": "하루하루", "url": ""},
    {"title": "FANTASTIC BABY", "url": ""},
    {"title": "뱅뱅뱅 (BANG BANG BANG)", "url": ""},
    {"title": "봄여름가을겨울 (Still Life)", "url": ""},
    {"title": "POWER", "url": ""},
    {"title": "HOME SWEET HOME", "url": ""},
    {"title": "TOO BAD", "url": ""},
    {"title": "눈, 코, 입", "url": ""},
    {"title": "날개 (DAESUNG)", "url": ""},
]


def load_songs() -> list[dict]:
    if os.path.exists(SONGS_FILE):
        with open(SONGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list) and data:
                return data
    return DEFAULT_SONGS


def load_history() -> list[str]:
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return data
    return []


def save_history(history: list[str]):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def pick_next_song_embed() -> discord.Embed:
    songs = load_songs()
    history = load_history()
    available_songs = [s for s in songs if s.get("title") not in history]
    if not available_songs:
        history = []
        available_songs = songs
    song = random.choice(available_songs)
    title = str(song.get("title", "")).strip()
    url = str(song.get("url", "")).strip()
    if title:
        history.append(title)
        save_history(history)

    embed = discord.Embed(
        title="🎧 오늘의 빅뱅 추천곡",
        description=f"오늘 추천해 드릴 곡은 **{title}** 입니다!",
        color=0xFFD700,
    )
    if url:
        embed.add_field(name="YouTube 링크", value=url, inline=False)
    return embed


QUIZ_QUESTIONS = [
    ("빅뱅의 데뷔 연도는?", "2006년"),
    ("빅뱅의 공식 팬덤명은?", "VIP"),
    ("‘거짓말’이 수록된 미니앨범은?", "Always"),
    ("‘하루하루’가 수록된 미니앨범은?", "Stand Up"),
    ("‘FANTASTIC BABY’가 수록된 앨범은?", "ALIVE"),
    ("‘뱅뱅뱅’이 수록된 프로젝트는?", "MADE"),
    ("‘봄여름가을겨울’의 영어 제목은?", "Still Life"),
    ("‘눈, 코, 입’을 부른 멤버는?", "태양"),
    ("지드래곤의 솔로 대표곡 중 하나는?", "POWER"),
    ("지드래곤의 2024년 이후 화제곡 중 하나는?", "HOME SWEET HOME"),
    ("‘LAST DANCE’가 수록된 앨범은?", "MADE"),
    ("‘BLUE’가 수록된 앨범은?", "ALIVE"),
    ("‘붉은 노을’의 원곡 가수는?", "이문세"),
    ("‘붉은 노을’을 리메이크한 앨범은?", "Remember"),
    ("‘루루랄라’/‘판타스틱 베이비’ 발매 연도는?", "2012년"),
    ("‘LOSER’와 함께 발표된 연작 시리즈명은?", "MADE"),
    ("‘IF YOU’가 수록된 앨범은?", "MADE"),
    ("‘에라 모르겠다’가 수록된 앨범은?", "MADE"),
    ("‘HARU HARU’ 뮤직비디오의 주된 분위기는?", "드라마틱/스토리형"),
    ("‘TONIGHT’이 수록된 미니앨범은?", "Tonight"),
    ("‘MONSTER’가 수록된 스페셜 에디션은?", "Still Alive"),
    ("‘BAD BOY’가 수록된 앨범은?", "ALIVE"),
    ("‘사랑먼지’가 수록된 앨범은?", "ALIVE"),
    ("‘WE LIKE 2 PARTY’가 수록된 앨범은?", "MADE"),
    ("‘SOBER’가 수록된 앨범은?", "MADE"),
    ("‘맨정신’이 수록된 앨범은?", "MADE"),
    ("‘꽃 길’이 발표된 해는?", "2018년"),
    ("‘TOO BAD’를 발표한 멤버는?", "지드래곤"),
    ("‘VIP’가 의미하는 대표적 키워드는?", "Very Important Person"),
    ("빅뱅의 2022년 컴백곡은?", "봄여름가을겨울 (Still Life)"),
]

VOTE_MEMBERS = ["지드래곤", "태양", "대성"]

# =========================================================
# 5. 디스코드 봇 초기화 및 잠금 가드
# =========================================================
intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


def is_staff(member: discord.Member) -> bool:
    perms = member.guild_permissions
    return (
        perms.manage_guild
        or perms.moderate_members
        or perms.administrator
        or member.id == OWNER_USER_ID
    )


async def guard_interaction(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        await interaction.response.send_message(
            "서버 채널에서만 사용할 수 있어요.", ephemeral=True
        )
        return False

    if interaction.command and interaction.command.name == "인증":
        return True

    if not is_guild_unlocked(interaction.guild.id):
        await interaction.response.send_message(
            "이 서버는 아직 잠금 상태예요. 관리자가 `/인증 <비밀번호>`로 먼저 잠금을 해제해 주세요.",
            ephemeral=True,
        )
        return False
    return True


bot.tree.interaction_check = guard_interaction


@bot.event
async def on_guild_join(guild: discord.Guild):
    if (
        ALLOWED_GUILD_IDS
        and guild.id not in ALLOWED_GUILD_IDS
        and not is_guild_unlocked(guild.id)
    ):
        try:
            if (
                guild.system_channel
                and guild.system_channel.permissions_for(guild.me).send_messages
            ):
                await guild.system_channel.send(
                    "허가되지 않은 서버입니다. `/인증` 잠금이 해제되지 않아 봇이 퇴장합니다."
                )
        except Exception:
            pass
        await guild.leave()
        return

    target = guild.system_channel
    if target and target.permissions_for(guild.me).send_messages:
        embed = discord.Embed(
            title="🔒 뱅봇 잠금 안내",
            description="사용 전 관리자가 `/인증 <비밀번호>`를 입력해 서버 잠금을 해제해 주세요.",
            color=discord.Color.gold(),
        )
        await target.send(embed=embed)


@bot.event
async def on_ready():
    print(f"[READY] Logged in as {bot.user} (ID: {bot.user.id})", flush=True)
    try:
        init_db()
        if SYNC_COMMANDS_ON_READY:
            synced = await bot.tree.sync()
            print(f"[SYNC] Global commands synced: {len(synced)}", flush=True)
        if not scheduled_song_recommend.is_running():
            scheduled_song_recommend.start()
    except Exception as e:
        print(f"[ON_READY ERROR] {type(e).__name__}: {e}", flush=True)


@bot.event
async def on_member_join(member: discord.Member):
    if not is_guild_unlocked(member.guild.id):
        return
    channel = member.guild.get_channel(WELCOME_CHANNEL_ID)
    if not channel:
        return
    created = member.created_at.astimezone(KST).strftime("%Y-%m-%d %H:%M")
    joined = (member.joined_at or datetime.datetime.now(KST)).astimezone(KST).strftime(
        "%Y-%m-%d %H:%M"
    )
    embed = discord.Embed(
        title="🎉 VIP UNIVERSE 입장 환영!",
        description=f"{member.mention}님, 환영합니다!",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="계정 생성일", value=created, inline=True)
    embed.add_field(name="서버 가입일", value=joined, inline=True)
    await channel.send(embed=embed)


# =========================================================
# 6. 자동 추천곡 스케줄러 (매일 08:00, 15:00 KST)
# =========================================================
@tasks.loop(
    time=[datetime.time(8, 0, tzinfo=KST), datetime.time(15, 0, tzinfo=KST)]
)
async def scheduled_song_recommend():
    for guild in bot.guilds:
        if not is_guild_unlocked(guild.id):
            continue
        channel = guild.get_channel(RECOMMEND_CHANNEL_ID)
        if channel:
            await channel.send(embed=pick_next_song_embed())


# =========================================================
# 7. 인증 / 팬덤 / 근태 / 관리 슬래시 명령어
# =========================================================
@bot.tree.command(name="인증", description="비밀번호로 서버의 뱅봇 잠금을 해제합니다.")
@app_commands.describe(비밀번호="관리자 인증 비밀번호")
async def auth_cmd(interaction: discord.Interaction, 비밀번호: str):
    assert interaction.guild is not None
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "서버 관리자 권한이 있어야 인증할 수 있어요.", ephemeral=True
        )
        return

    if is_guild_unlocked(interaction.guild.id):
        await interaction.response.send_message(
            "이미 인증이 완료된 서버예요.", ephemeral=True
        )
        return

    lock_rem = remaining_lockout_seconds(interaction.guild.id)
    if lock_rem > 0:
        await interaction.response.send_message(
            f"인증 실패 횟수 초과로 잠겼어요. {lock_rem}초 후에 다시 시도해 주세요.",
            ephemeral=True,
        )
        return

    if not verify_password(비밀번호):
        fails = record_failed_attempt(interaction.guild.id)
        left = max(0, MAX_FAILED_ATTEMPTS - fails)
        await interaction.response.send_message(
            f"비밀번호가 올바르지 않아요. (남은 시도: {left}회)",
            ephemeral=True,
        )
        return

    unlock_guild(interaction.guild.id, member.id)
    failed_attempts.pop(interaction.guild.id, None)
    await interaction.response.send_message(
        "인증 완료! 이제 뱅봇 기능을 사용할 수 있어요.", ephemeral=True
    )


@bot.tree.command(name="오늘의추천", description="오늘의 빅뱅 추천곡을 수동으로 뽑습니다!")
async def slash_recommend_song(interaction: discord.Interaction):
    await interaction.response.send_message(embed=pick_next_song_embed())


@bot.tree.command(name="퀴즈", description="빅뱅 팬덤 퀴즈(30문제) 중 1개를 출제합니다.")
async def quiz_cmd(interaction: discord.Interaction):
    idx = random.randrange(len(QUIZ_QUESTIONS))
    q, a = QUIZ_QUESTIONS[idx]
    embed = discord.Embed(
        title=f"❓ 빅뱅 퀴즈 #{idx + 1}/30", description=q, color=discord.Color.gold()
    )
    embed.set_footer(text=f"정답은 ||{a}||")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="투표", description="최애 멤버 투표에 참여합니다.")
@app_commands.describe(멤버="지드래곤 / 태양 / 대성")
async def vote_cmd(interaction: discord.Interaction, 멤버: str):
    if 멤버 not in VOTE_MEMBERS:
        await interaction.response.send_message(
            "지드래곤, 태양, 대성 중 하나를 선택해 주세요.", ephemeral=True
        )
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO votes (user_id, member_name) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET member_name = excluded.member_name
            """,
            (interaction.user.id, 멤버),
        )
        conn.commit()
    await interaction.response.send_message(
        f"✅ **{멤버}**에 투표가 반영되었어요.", ephemeral=True
    )


@bot.tree.command(name="근태", description="운영진 근태 상태를 변경합니다.")
@app_commands.describe(상태="출근 / 퇴근 / 자리비움 / 복귀")
async def work_cmd(interaction: discord.Interaction, 상태: str):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    if 상태 not in {"출근", "퇴근", "자리비움", "복귀"}:
        await interaction.response.send_message(
            "출근, 퇴근, 자리비움, 복귀 중 하나를 입력해 주세요.", ephemeral=True
        )
        return
    now_str = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO work_records (user_id, username, status, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (member.id, member.display_name, 상태, now_str),
        )
        conn.commit()
    await interaction.response.send_message(
        f"📋 {member.mention} 님 상태가 **{상태}**로 기록되었어요."
    )


@bot.tree.command(name="근무자목록", description="현재 등록된 운영진 근태 목록을 봅니다.")
async def work_list_cmd(interaction: discord.Interaction):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT username, status, updated_at FROM work_records ORDER BY updated_at DESC"
        ).fetchall()
    if not rows:
        await interaction.response.send_message(
            "등록된 근태 기록이 없어요.", ephemeral=True
        )
        return
    lines = [f"• **{name}** — {status} ({updated})" for name, status, updated in rows]
    await interaction.response.send_message("\n".join(lines))


@bot.tree.command(name="공지", description="지정 채널에 공지 임베드를 보냅니다.")
async def notice_cmd(
    interaction: discord.Interaction, 채널: discord.TextChannel, 내용: str
):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    embed = discord.Embed(title="📢 서버 공지", description=내용, color=discord.Color.blue())
    await 채널.send(embed=embed)
    await interaction.response.send_message("공지를 전송했어요.", ephemeral=True)


@bot.tree.command(name="경고", description="유저에게 경고를 부여합니다.")
async def warn_cmd(
    interaction: discord.Interaction, 대상: discord.Member, 사유: str = "사유 미기재"
):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    count = get_warning_count(대상.id) + 1
    set_warning_count(대상.id, count)
    add_warning_log(interaction.guild.id, 대상.id, member.id, "경고부여", 사유)
    await interaction.response.send_message(
        f"⚠️ {대상.mention} 님 경고 누적: **{count}회** (사유: {사유})"
    )


@bot.tree.command(name="경고내역", description="특정 유저의 상세 경고 이력을 조회합니다.")
async def warn_history_cmd(interaction: discord.Interaction, 대상: discord.Member):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT action, reason, moderator_id, created_at
            FROM warning_logs
            WHERE guild_id = ? AND user_id = ?
            ORDER BY id DESC LIMIT 15
            """,
            (interaction.guild.id, 대상.id),
        ).fetchall()
    if not rows:
        await interaction.response.send_message(
            f"{대상.mention} 님의 경고 이력이 없어요.", ephemeral=True
        )
        return
    lines = [
        f"• [{created}] **{action}** — {reason} (담당: <@{mod_id}>)"
        for action, reason, mod_id, created in rows
    ]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="경고목록", description="경고가 누적된 유저 목록을 봅니다.")
async def warn_list_cmd(interaction: discord.Interaction):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT user_id, count FROM warnings WHERE count > 0 ORDER BY count DESC"
        ).fetchall()
    if not rows:
        await interaction.response.send_message(
            "누적 경고가 있는 유저가 없어요.", ephemeral=True
        )
        return
    lines = [f"• <@{uid}>: **{cnt}회**" for uid, cnt in rows]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="경고차감", description="유저의 경고를 1회 차감합니다.")
async def warn_minus_cmd(
    interaction: discord.Interaction, 대상: discord.Member, 사유: str = "경고 차감"
):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    count = max(0, get_warning_count(대상.id) - 1)
    set_warning_count(대상.id, count)
    add_warning_log(interaction.guild.id, 대상.id, member.id, "경고차감", 사유)
    await interaction.response.send_message(
        f"✅ {대상.mention} 님 경고 차감 후 누적: **{count}회**"
    )


@bot.tree.command(name="경고초기화", description="유저의 경고를 0으로 초기화합니다.")
async def warn_reset_cmd(
    interaction: discord.Interaction, 대상: discord.Member, 사유: str = "경고 초기화"
):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    set_warning_count(대상.id, 0)
    add_warning_log(interaction.guild.id, 대상.id, member.id, "경고초기화", 사유)
    await interaction.response.send_message(
        f"♻️ {대상.mention} 님 경고가 초기화되었어요."
    )


@bot.tree.command(name="타임아웃", description="유저를 일정 시간(분) 타임아웃합니다.")
async def timeout_cmd(
    interaction: discord.Interaction, 대상: discord.Member, 분: int, 사유: str = "운영진 조치"
):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    until = discord.utils.utcnow() + datetime.timedelta(minutes=max(1, 분))
    await 대상.timeout(until, reason=사유)
    add_warning_log(
        interaction.guild.id, 대상.id, member.id, f"타임아웃({분}분)", 사유
    )
    await interaction.response.send_message(f"⏳ {대상.mention} 님 {분}분 타임아웃 완료.")


@bot.tree.command(name="제재", description="유저를 서버에서 추방(킥)합니다.")
async def sanction_cmd(
    interaction: discord.Interaction, 대상: discord.Member, 사유: str = "규칙 위반"
):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    if (
        대상.id == interaction.guild.owner_id
        or 대상.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "관리자 또는 서버 주인은 제재할 수 없어요.", ephemeral=True
        )
        return
    await 대상.kick(reason=사유)
    add_warning_log(interaction.guild.id, 대상.id, member.id, "제재(추방)", 사유)
    await interaction.response.send_message(f"🔨 {대상.mention} 님 제재 완료.")


@bot.tree.command(name="제재차감", description="제재 이력을 기록으로 차감합니다.")
async def sanction_minus_cmd(
    interaction: discord.Interaction, 대상: discord.Member, 사유: str = "제재 차감"
):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    add_warning_log(interaction.guild.id, 대상.id, member.id, "제재차감", 사유)
    await interaction.response.send_message(
        f"📝 {대상.mention} 님 제재 차감 이력을 남겼어요.", ephemeral=True
    )


@bot.tree.command(
    name="제재초기화", description="해당 유저의 경고/제재 이력을 초기화합니다."
)
async def sanction_reset_cmd(interaction: discord.Interaction, 대상: discord.Member):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    set_warning_count(대상.id, 0)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "DELETE FROM warning_logs WHERE guild_id = ? AND user_id = ?",
            (interaction.guild.id, 대상.id),
        )
        conn.commit()
    await interaction.response.send_message(
        f"🧹 {대상.mention} 님 경고 및 제재 이력을 초기화했어요.", ephemeral=True
    )


@bot.tree.command(name="청소", description="현재 채널의 최근 메시지를 삭제합니다.")
async def clear_cmd(interaction: discord.Interaction, 개수: int):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "운영진만 사용할 수 있어요.", ephemeral=True
        )
        return
    assert isinstance(interaction.channel, discord.TextChannel)
    deleted = await interaction.channel.purge(limit=max(1, min(개수, 100)))
    await interaction.response.send_message(
        f"🗑️ 메시지 {len(deleted)}개를 삭제했어요.", ephemeral=True
    )


if __name__ == "__main__":
    init_db()
    keep_alive()
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN 환경변수가 비어 있습니다.")
    bot.run(DISCORD_TOKEN)
