# bot.py
import os
import io
import asyncio
import sqlite3
import time
import traceback
import uuid
# mappa di lock per guild per serializzare le riproduzioni TTS
guild_locks = {}


from datetime import datetime
from pathlib import Path

import discord
from discord.ext import commands, tasks
from discord import app_commands
from gtts import gTTS
import aiohttp
import yt_dlp
from PIL import Image, ImageDraw, ImageFont
import base64

from dotenv import load_dotenv

# ---------- CONFIG ----------
load_dotenv()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")

# Nomi canali (modificabili)
CHANNEL_WELCOME = "benvenuto"
CHANNEL_BANNED = "banned-list"
CHANNEL_MUSIC = "musica-bot"
CHANNEL_STATS = "statistiche"

DB_FILE = "bot_data.sqlite"
SOUNDS_DIR = Path("sounds")
MUSIC_DIR = Path("music")
SOUNDS_DIR.mkdir(exist_ok=True)
MUSIC_DIR.mkdir(exist_ok=True)

# TTS method: 'gtts' (internet) or 'pyttsx3' (offline). Use gtts if available.
TTS_METHOD = "gtts"

# jingle file (put your jingle mp3 in sounds/jingle.mp3)
JINGLE_FILE = SOUNDS_DIR / "suca.mp3"

# stamp interval update pinned messages (seconds)
STATS_UPDATE_INTERVAL = 30

# ---------- END CONFIG ----------

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.voice_states = True
intents.messages = True

bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree

# ---------- DB helpers ----------
def init_db():
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS members (
        member_id INTEGER PRIMARY KEY,
        username TEXT,
        total_voice_seconds INTEGER DEFAULT 0,
        voice_join_ts INTEGER DEFAULT 0,
        messages_count INTEGER DEFAULT 0,
        edits_count INTEGER DEFAULT 0,
        sounds_played INTEGER DEFAULT 0,
        bot_uses INTEGER DEFAULT 0,
        last_seen INTEGER DEFAULT 0
    )""")
    cur.execute("""
    CREATE TABLE IF NOT EXISTS music_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uploader_id INTEGER,
        filename TEXT,
        uploaded_at INTEGER
    )""")
    cur.execute("""
    CREATE TABLE IF NOT EXISTS server_state (
        key TEXT PRIMARY KEY,
        value TEXT
    )""")
    conn.commit()
    conn.close()

def get_conn():
    return sqlite3.connect(DB_FILE)

def ensure_member_in_db(member: discord.Member):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO members(member_id, username, last_seen) VALUES(?,?,?)",
                (member.id, str(member), int(time.time())))
    cur.execute("UPDATE members SET username=?, last_seen=? WHERE member_id=?",
                (str(member), int(time.time()), member.id))
    conn.commit(); conn.close()

def update_voice_join(member_id, join_ts):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE members SET voice_join_ts=? WHERE member_id=?", (join_ts, member_id))
    conn.commit(); conn.close()

def update_voice_leave(member_id, leave_ts):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT voice_join_ts, total_voice_seconds FROM members WHERE member_id=?", (member_id,))
    row = cur.fetchone()
    if row:
        join_ts, total = row
        if join_ts and join_ts > 0:
            delta = leave_ts - join_ts
            if delta < 0: delta = 0
            total_new = (total or 0) + delta
            cur.execute("UPDATE members SET total_voice_seconds=?, voice_join_ts=0 WHERE member_id=?", (total_new, member_id))
    conn.commit(); conn.close()

def increment_field(member_id, field, amount=1):
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"INSERT OR IGNORE INTO members(member_id, username) VALUES(?,?)", (member_id, "Unknown#0000"))
    cur.execute(f"UPDATE members SET {field} = COALESCE({field},0) + ? WHERE member_id=?", (amount, member_id))
    conn.commit(); conn.close()

def set_server_state(key, value):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("INSERT OR REPLACE INTO server_state(key,value) VALUES(?,?)", (key, str(value)))
    conn.commit(); conn.close()

def get_server_state(key):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT value FROM server_state WHERE key=?", (key,))
    row = cur.fetchone(); conn.close()
    return row[0] if row else None

# ---------- Utility: build welcome image ----------
FONT_PATH = None
try:
    # try to use a common font - modify if you want
    FONT_PATH = str(Path("arial.ttf")) if Path("arial.ttf").exists() else None
except Exception:
    FONT_PATH = None

def create_welcome_image(username: str, discriminator: str, guild_name: str) -> bytes:
    # simple gaming style image via Pillow
    W, H = (1200, 400)
    bg = Image.new("RGBA", (W, H), (18, 18, 20, 255))
    draw = ImageDraw.Draw(bg)

    # left box with avatar placeholder
    avatar_box = (40, 60, 340, 360)
    draw.rectangle(avatar_box, fill=(30,30,40,255))
    # text
    try:
        f_title = ImageFont.truetype(FONT_PATH or "arial.ttf", 48)
        f_user = ImageFont.truetype(FONT_PATH or "arial.ttf", 40)
        f_small = ImageFont.truetype(FONT_PATH or "arial.ttf", 26)
    except Exception:
        f_title = ImageFont.load_default()
        f_user = ImageFont.load_default()
        f_small = ImageFont.load_default()

    draw.text((380, 60), f"WELCOME TO {guild_name.upper()}", font=f_title, fill=(255,200,50))
    draw.text((380, 140), f"{username}#{discriminator}", font=f_user, fill=(255,255,255))
    draw.text((380, 200), "Enjoy your stay — read the rules and have fun!", font=f_small, fill=(180,180,180))

    # decorations
    draw.rectangle((20, 20, W-20, H-20), outline=(60,60,60), width=3)
    # export to bytes
    with io.BytesIO() as bio:
        bg.save(bio, format="PNG")
        return bio.getvalue()

# ---------- Voice playback util ----------
# Uses yt-dlp to fetch audio from youtube link or local files and FFmpegPCMAudio to play
from discord import FFmpegPCMAudio
FFMPEG_OPTIONS = {
    'options': '-vn',
}

ydl_opts = {
    'format': 'bestaudio/best',
    'quiet': True,
    'no_warnings': True,
    'skip_download': True,
    'forcejson': True,
    'default_search': 'auto'
}

async def stream_from_youtube(url):
    loop = asyncio.get_event_loop()
    data = await loop.run_in_executor(None, lambda: yt_dlp.YoutubeDL(ydl_opts).extract_info(url, download=False))
    # get direct audio url
    if 'entries' in data:
        data = data['entries'][0]
    if 'url' in data:
        return data['url']
    return None

async def play_audio_in_vc(vc: discord.VoiceClient, file_source):
    # file_source can be a local path or a remote url for ffmpeg
    try:
        source = FFmpegPCMAudio(file_source, **FFMPEG_OPTIONS)
        if not vc.is_playing():
            vc.play(source)
            # wait until done
            while vc.is_playing() or vc.is_paused():
                await asyncio.sleep(0.5)
    except Exception as e:
        print("Errore play_audio_in_vc:", e)

# Simple TTS using gTTS (requires internet) - creates temp file
def tts_to_file(text: str, outpath: Path):
    try:
        from gtts import gTTS
        t = gTTS(text=text, lang='it')
        t.save(str(outpath))
        return True
    except Exception as e:
        print("TTS error:", e)
        return False

# ---------- Bot events ----------
@bot.event
async def on_ready():
    print(f"Bot ready: {bot.user} (id: {bot.user.id})")

    # Sincronizza i comandi /slash con Discord
    try:
        synced = await bot.tree.sync()
        print(f"Comandi slash sincronizzati: {len(synced)} comandi")
    except Exception as e:
        print(f"Errore nella sincronizzazione dei comandi slash: {e}")

@bot.event
async def on_guild_join(guild):
    await ensure_setup_guild(guild)

async def ensure_setup_guild(guild: discord.Guild):
    # create channels if missing; store the message IDs in DB state
    def get_or_create_channel(name, kind_text=True):
        for c in guild.text_channels:
            if c.name == name:
                return c
        # create
        return asyncio.run_coroutine_threadsafe(guild.create_text_channel(name), bot.loop).result()

    # create required text channels
    ch_welcome = discord.utils.get(guild.text_channels, name=CHANNEL_WELCOME) \
                 or await guild.create_text_channel(CHANNEL_WELCOME)
    ch_banned = discord.utils.get(guild.text_channels, name=CHANNEL_BANNED) \
                or await guild.create_text_channel(CHANNEL_BANNED)
    ch_music = discord.utils.get(guild.text_channels, name=CHANNEL_MUSIC) \
               or await guild.create_text_channel(CHANNEL_MUSIC)
    ch_stats = discord.utils.get(guild.text_channels, name=CHANNEL_STATS) \
               or await guild.create_text_channel(CHANNEL_STATS)

    # initialize pinned messages: store message id in DB
    # welcome: keep last welcome message id for editing (optional)
    val = get_server_state(f"{guild.id}_welcome_msg")
    if not val:
        m = await ch_welcome.send("Canale benvenuto creato. Qui compariranno i benvenuti.")
        set_server_state(f"{guild.id}_welcome_msg", str(m.id))

    val = get_server_state(f"{guild.id}_banned_msg")
    if not val:
        m = await ch_banned.send("Lista utenti bannati (aggiornata automaticamente).")
        set_server_state(f"{guild.id}_banned_msg", str(m.id))

    val = get_server_state(f"{guild.id}_stats_msg")
    if not val:
        m = await ch_stats.send("Statistiche iniziali. Verranno aggiornate automaticamente.")
        set_server_state(f"{guild.id}_stats_msg", str(m.id))

@bot.event
async def update_banned_list(guild: discord.Guild):
    """Aggiorna il messaggio nel canale 'banned-list' con l'elenco dei bannati."""
    try:
        # Recupera o crea il canale "banned-list"
        channel = discord.utils.get(guild.text_channels, name="banned-list")
        if channel is None:
            channel = await guild.create_text_channel("banned-list")

        # Recupera l'elenco dei bannati con async for
        bans = []
        async for entry in guild.bans():
            bans.append(entry)

        lines = [f"**Utenti bannati nel server {guild.name}:**\n"]
        if not bans:
            lines.append("_Nessun utente bannato al momento._")
        else:
            for entry in bans:
                user = entry.user
                reason = entry.reason or "Nessun motivo specificato"
                lines.append(f"- {user} (`{user.id}`) – Motivo: {reason}")

        content = "\n".join(lines)

        # Prendi l'ultimo messaggio del canale se esiste, aggiornalo
        last_messages = [m async for m in channel.history(limit=1)]
        if last_messages:
            msg = last_messages[0]
            await msg.edit(content=content)
        else:
            await channel.send(content)

    except Exception as e:
        print(f"Errore update_banned_list: {e}")


@bot.event
async def on_member_unban(guild, user):
    await update_banned_list(guild)

async def update_banned_list(guild: discord.Guild):
    ch = discord.utils.get(guild.text_channels, name=CHANNEL_BANNED)
    if not ch:
        return
    msgid = get_server_state(f"{guild.id}_banned_msg")
    if not msgid:
        if ch.permissions_for(guild.me).send_messages:
            m = await ch.send("Lista bannati:")
            set_server_state(f"{guild.id}_banned_msg", str(m.id))
        return
    try:
        bans = await guild.bans()
        lines = [f"📛 Bannati nel server **{guild.name}** (aggiornamento: {datetime.utcnow().isoformat()} UTC)"]
        for b in bans:
            lines.append(f"- {b.user} (id: {b.user.id}) Reason: {b.reason}")
        content = "\n".join(lines) if lines else "Nessun bannato."
        msg = await ch.fetch_message(int(msgid))
        await msg.edit(content=content)
    except Exception as e:
        print("Errore update_banned_list:", e)

# Track messages and edits
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    ensure_member_in_db(message.author)
    increment_field(message.author.id, "messages_count", 1)
    # let commands processing happen
    await bot.process_commands(message)

@bot.event
async def on_message_edit(before, after):
    # count as edit
    if after.author.bot:
        return
    ensure_member_in_db(after.author)
    increment_field(after.author.id, "edits_count", 1)

# Voice state join/leave: detect user entering voice channel
@bot.event
async def on_voice_state_update(member, before, after):
    # Ignora i bot
    if member.bot:
        return

    # --- CASO 1: Entra in un canale (join) ---
    if before.channel is None and after.channel is not None:
        await play_tts(
            member.guild,
            after.channel,
            f"È entrato quel coglione di {member.display_name}"
        )
        return

    # --- CASO 2: Esce da un canale (leave) ---
    if before.channel is not None and after.channel is None:
        await play_tts(
            member.guild,
            before.channel,
            f"{member.display_name} è andato a fanculo"
        )
        return

    # --- CASO 3: Cambia canale ---
    if before.channel is not None and after.channel is not None and before.channel != after.channel:

        # 1️⃣ Avviso nel canale che ha lasciato
        await play_tts(
            member.guild,
            before.channel,
            f"{member.display_name} è andato in neuro"
        )

        # 2️⃣ Avviso nel canale in cui sta andando
        await play_tts(
            member.guild,
            after.channel,
            f"è arrivato il coglione di {member.display_name}"
        )
        return

async def play_tts(guild: discord.Guild, channel: discord.VoiceChannel, text: str, disconnect_after: bool = True, timeout_after_seconds: int = 10):
    """
    Riproduce il testo TTS nel canale specificato.
    - usa file temporanei unici per evitare sovrascritture
    - serializza le riproduzioni per guild con un Lock
    - sposta il voice_client se è già connesso in un altro canale
    - aspetta la fine della riproduzione prima di disconnettere
    """
    try:
        # ottieni/crea lock per questa guild
        lock = guild_locks.get(guild.id)
        if lock is None:
            lock = asyncio.Lock()
            guild_locks[guild.id] = lock

        async with lock:
            # genera file TTS unico
            fname = f"tts_{guild.id}_{uuid.uuid4().hex}.mp3"
            path = SOUNDS_DIR / fname

            # genera tts (gTTS)
            tts = gTTS(text, lang="it")
            tts.save(str(path))

            # assicurati che il file sia scritto su disco
            await asyncio.sleep(0.05)

            # prepara/ottieni voice client
            voice_client = guild.voice_client  # None o VoiceClient
            if voice_client and voice_client.is_connected():
                # se è in un canale diverso, spostalo
                if voice_client.channel.id != channel.id:
                    try:
                        await voice_client.move_to(channel)
                    except Exception as e:
                        # se move_to fallisce, prova a disconnect/connect
                        try:
                            await voice_client.disconnect()
                        except:
                            pass
                        voice_client = await channel.connect()
                # else: già nel canale, lo riutilizziamo
            else:
                # connetti al canale richiesto
                voice_client = await channel.connect()

            # prepara e avvia riproduzione
            audio_source = FFmpegPCMAudio(str(path), **FFMPEG_OPTIONS)
            # se già stava riproducendo qualcosa, fermalo
            if voice_client.is_playing():
                voice_client.stop()

            voice_client.play(audio_source)

            # aspetta la fine della riproduzione (con timeout di sicurezza)
            waited = 0
            while voice_client.is_playing() or voice_client.is_paused():
                await asyncio.sleep(0.25)
                waited += 0.25
                # safety timeout (se qualcosa si blocca)
                if waited > (timeout_after_seconds * 6):  # timeout_after_seconds in secondi, moltiplichiamo per 4? qui 2.5s steps
                    break

            # pulizia file
            try:
                if path.exists():
                    path.unlink()
            except Exception as e:
                print(f"Warning: non ho potuto cancellare {path}: {e}")

            # opzionale: disconnetti il bot dopo la riproduzione
            if disconnect_after:
                try:
                    await voice_client.disconnect()
                except Exception as e:
                    # ignore
                    pass

    except Exception as e:
        print(f"Errore in play_tts: {e}")



# ---------- Commands ----------
@tree.command(name="setup", description="Crea i canali base e i messaggi fissi del server")
async def cmd_setup(interaction: discord.Interaction):
    await interaction.response.defer()
    guild = interaction.guild
    await ensure_setup_guild(guild)
    await interaction.followup.send("Setup eseguito / canali creati o verificati.")

@tree.command(name="play", description="Riproduci musica: link YouTube o filename caricato")
@app_commands.describe(source="Link youtube o nome file caricato in musica-bot")
async def cmd_play(interaction: discord.Interaction, source: str):
    await interaction.response.defer()
    guild = interaction.guild
    # find a voice channel to join: the channel of the command invoker if present
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.followup.send("Devi essere in un canale vocale per usare /play")
        return
    channel = interaction.user.voice.channel
    try:
        vc = await channel.connect()
    except discord.ClientException:
        # already connected somewhere
        vc = discord.utils.get(bot.voice_clients, guild=guild)
    # determine source: local file or youtube
    local_path = MUSIC_DIR / source
    if local_path.exists():
        await play_audio_in_vc(vc, str(local_path))
    else:
        # assume youtube
        try:
            stream_url = await stream_from_youtube(source)
            if not stream_url:
                await interaction.followup.send("Impossibile ottenere stream da YouTube.")
                return
            await play_audio_in_vc(vc, stream_url)
        except Exception as e:
            await interaction.followup.send(f"Errore estrazione youtube: {e}")
            return
    # disconnect
    try:
        if vc.is_connected():
            await vc.disconnect()
    except:
        pass
    # increment counters
    increment_field(interaction.user.id, "bot_uses", 1)
    increment_field(interaction.user.id, "sounds_played", 1)
    await interaction.followup.send(f"Riproduzione terminata: {source}")

@tree.command(name="uploadmusic", description="Carica un file mp3 che il bot salverà e potrà riprodurre")
async def cmd_uploadmusic(interaction: discord.Interaction):
    await interaction.response.defer()
    # We expect the user to attach a file to the interaction; but interactions currently don't support direct attachments easily,
    # so ask user to upload the file in the channel and then use a follow command; here we fallback to asking them to send a file link.
    await interaction.followup.send("Per favore carica il file mp3 direttamente in questo canale, poi rispondi a questo messaggio con il file. (limite: 25MB)")

@bot.event
async def on_message(message):
    # override earlier definition: handle attachments for uploadmusic flow
    # Keep previous behaviour too
    if message.author.bot:
        return
    ensure_member_in_db(message.author)
    increment_field(message.author.id, "messages_count", 1)

    # If message in musica-bot channel with attachments, save them
    if message.channel.name == CHANNEL_MUSIC and message.attachments:
        for a in message.attachments:
            fname = a.filename
            if not fname.lower().endswith((".mp3", ".wav", ".m4a", ".ogg")):
                await message.channel.send(f"Formato non supportato: {fname}")
                continue
            save_path = MUSIC_DIR / fname
            await a.save(save_path)
            conn = get_conn(); cur = conn.cursor()
            cur.execute("INSERT INTO music_files(uploader_id, filename, uploaded_at) VALUES(?,?,?)",
                        (message.author.id, fname, int(time.time())))
            conn.commit(); conn.close()
            await message.channel.send(f"File salvato come `{fname}` e disponibile per /play {fname}")
    await bot.process_commands(message)

# simple create event (message embed)
@tree.command(name="create_event", description="Crea un evento personalizzato con messaggio grafico")
@app_commands.describe(title="Titolo evento", desc="Descrizione", datetime_str="Data/Ora (testo)")
async def cmd_create_event(interaction: discord.Interaction, title: str, desc: str, datetime_str: str):
    await interaction.response.defer()
    ch = discord.utils.get(interaction.guild.text_channels, name=CHANNEL_WELCOME) or interaction.channel
    embed = discord.Embed(title=title, description=desc, color=0x55a7ff)
    embed.add_field(name="Quando", value=datetime_str)
    embed.set_footer(text=f"Creato da {interaction.user}")
    # optional attach an image generated
    img_bytes = create_welcome_image(interaction.user.display_name, interaction.user.discriminator, interaction.guild.name)
    file = discord.File(io.BytesIO(img_bytes), filename="event.png")
    msg = await ch.send(embed=embed, file=file)
    await interaction.followup.send("Evento creato.", ephemeral=True)
    increment_field(interaction.user.id, "bot_uses", 1)

@tree.command(name="sendcustom", description="Invia un messaggio personalizzato in un canale")
@app_commands.describe(channel="Canale target", content="Contenuto del messaggio")
async def cmd_sendcustom(interaction: discord.Interaction, channel: discord.TextChannel, content: str):
    await interaction.response.defer()
    await channel.send(content)
    await interaction.followup.send("Messaggio inviato.", ephemeral=True)
    increment_field(interaction.user.id, "bot_uses", 1)

@tree.command(name="stats", description="Mostra statistiche di un membro")
@app_commands.describe(member="Membro")
async def cmd_stats(interaction: discord.Interaction, member: discord.Member = None):
    await interaction.response.defer()
    if member is None:
        member = interaction.user
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT total_voice_seconds, messages_count, edits_count, sounds_played, bot_uses FROM members WHERE member_id=?", (member.id,))
    row = cur.fetchone(); conn.close()
    if not row:
        await interaction.followup.send("Nessuna statistica disponibile per questo utente.")
        return
    total_voice_seconds, messages_count, edits_count, sounds_played, bot_uses = row
    minutes = (total_voice_seconds or 0) // 60
    embed = discord.Embed(title=f"Statistiche di {member}", color=0x88ee88)
    embed.add_field(name="Tempo in voce (min)", value=str(minutes))
    embed.add_field(name="Messaggi inviati", value=str(messages_count or 0))
    embed.add_field(name="Modifiche messaggi", value=str(edits_count or 0))
    embed.add_field(name="Suoni riprodotti", value=str(sounds_played or 0))
    embed.add_field(name="Uso bot (comandi)", value=str(bot_uses or 0))
    await interaction.followup.send(embed=embed)

# ---------- Periodic tasks ----------
@tasks.loop(seconds=STATS_UPDATE_INTERVAL)
async def stats_updater():
    try:
        for guild in bot.guilds:
            # update banned list and stats message
            await update_banned_list(guild)
            await update_stats_message(guild)
    except Exception as e:
        print("Errore stats_updater:", e)
        traceback.print_exc()

async def update_stats_message(guild: discord.Guild):
    ch = discord.utils.get(guild.text_channels, name=CHANNEL_STATS)
    if not ch:
        return
    msgid = get_server_state(f"{guild.id}_stats_msg")
    if not msgid:
        m = await ch.send("Statistiche iniziali...")
        set_server_state(f"{guild.id}_stats_msg", str(m.id))
        return
    # build content
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT member_id, username, total_voice_seconds, messages_count, edits_count, sounds_played, bot_uses FROM members ORDER BY messages_count DESC LIMIT 20")
    rows = cur.fetchall(); conn.close()
    lines = [f"**Statistiche server {guild.name} (aggiornamento {datetime.utcnow().isoformat()} UTC)**\n"]
    for r in rows:
        mid, username, total_voice_seconds, messages_count, edits_count, sounds_played, bot_uses = r
        minutes = (total_voice_seconds or 0) // 60
        lines.append(f"- {username} — voce: {minutes}m — msg: {messages_count or 0} — edit: {edits_count or 0} — sounds: {sounds_played or 0} — cmd: {bot_uses or 0}")
    content = "\n".join(lines) if rows else "Nessuna statistica registrata."
    try:
        msg = await ch.fetch_message(int(msgid))
        await msg.edit(content=content)
    except Exception as e:
        print("Errore update_stats_message:", e)

# ---------- Run ----------
if __name__ == "__main__":
    if not DISCORD_TOKEN:
        print("ERRORE: imposta DISCORD_TOKEN nel file .env")
    else:
        init_db()
        bot.run(DISCORD_TOKEN)
