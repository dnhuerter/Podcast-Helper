import io
import json
import os
import re
import shutil
import smtplib
import subprocess
from email.message import EmailMessage
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

BASE_DIR = Path(__file__).resolve().parent

KEY_FILE = Path(
    os.environ.get(
        "PODCAST_HELPER_KEY_FILE",
        BASE_DIR / "Credentials/podcast-helper-516816-78c1f7c1608b.json",
    )
)
SCRIPTS_FOLDER_ID = os.environ.get("PODCAST_HELPER_SCRIPTS_FOLDER_ID", "")
RECORDINGS_FOLDER_ID = os.environ.get("PODCAST_HELPER_RECORDINGS_FOLDER_ID", "")
ALLOWED_UPLOADER_EMAIL = os.environ.get("PODCAST_HELPER_ALLOWED_UPLOADER", "")
STATE_FILE = Path(os.environ.get("PODCAST_HELPER_STATE_FILE", BASE_DIR / "seen_recordings.json"))
DOWNLOAD_DIR = Path(os.environ.get("PODCAST_HELPER_DOWNLOAD_DIR", BASE_DIR / "downloads"))

SCHNITT_DIR = Path(
    os.environ.get(
        "PODCAST_HELPER_SCHNITT_DIR",
        BASE_DIR.parent / "Schnitt",
    )
)
LOGIC_TEMPLATE_PATH = Path(
    os.environ.get(
        "PODCAST_HELPER_LOGIC_TEMPLATE",
        SCHNITT_DIR / "Template.logicx",
    )
)

SCOPES = ["https://www.googleapis.com/auth/drive"]

AUDIO_EXTENSIONS = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".aiff"}

SMTP_SERVER = os.environ.get("PODCAST_HELPER_SMTP_SERVER", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("PODCAST_HELPER_SMTP_PORT", "465"))
EMAIL_SENDER = os.environ.get("PODCAST_HELPER_EMAIL_SENDER", "")
EMAIL_PASSWORD = os.environ.get("PODCAST_HELPER_EMAIL_PASSWORD", "")
EMAIL_RECEIVER = os.environ.get("PODCAST_HELPER_EMAIL_RECEIVER", EMAIL_SENDER)

WHISPER_VENV_PYTHON = Path(
    os.environ.get(
        "PODCAST_HELPER_WHISPER_PYTHON",
        BASE_DIR / ".venv-whisper/bin/python",
    )
)
WHISPER_VENV_BIN = Path(
    os.environ.get(
        "PODCAST_HELPER_WHISPER_BIN",
        BASE_DIR / ".venv-whisper/bin",
    )
)
WHISPER_MODEL = os.environ.get(
    "PODCAST_HELPER_WHISPER_MODEL",
    "mlx-community/whisper-small-mlx",
)


def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(str(KEY_FILE), scopes=SCOPES)
    return build("drive", "v3", credentials=creds)


def list_files(service, folder_id):
    results = (
        service.files()
        .list(
            q=f"'{folder_id}' in parents and trashed = false",
            pageSize=100,
            fields="files(id, name, mimeType, createdTime, webViewLink, owners(emailAddress, displayName))",
        )
        .execute()
    )
    return results.get("files", [])


def get_owner_emails(file_info):
    return [
        o.get("emailAddress", "").strip().lower()
        for o in file_info.get("owners", [])
        if o.get("emailAddress")
    ]


def is_allowed_uploader(file_info):
    allowed = ALLOWED_UPLOADER_EMAIL.strip().lower()
    return allowed in get_owner_emails(file_info)


def is_audio_file(file_info):
    mime = file_info.get("mimeType", "").lower()
    ext = Path(file_info.get("name", "")).suffix.lower()
    return mime.startswith("audio/") or ext in AUDIO_EXTENSIONS


def tokenize_name(name):
    stem = Path(name).stem.lower()
    return {t for t in re.split(r"[^a-z0-9äöüß]+", stem) if len(t) >= 2}


def match_script(audio_name, script_files):
    audio_tokens = tokenize_name(audio_name)
    if not audio_tokens:
        return None

    best_match = None
    best_score = 0
    for s in script_files:
        script_tokens = tokenize_name(s["name"])
        overlap = len(audio_tokens & script_tokens)
        if overlap > best_score:
            best_score = overlap
            best_match = s

    return best_match if best_score > 0 else None


def sanitize_episode_title(raw_name):
    cleaned = re.sub(r"^Kopie\s+von\s+", "", raw_name, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\.txt$", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s*:\s*", " - ", cleaned)
    cleaned = re.sub(r"[/\\]+", " - ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or "Neue_Episode"


def unique_target_path(filename, file_id):
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    target = DOWNLOAD_DIR / filename
    if target.exists():
        target = DOWNLOAD_DIR / f"{target.stem}_{file_id[:6]}{target.suffix}"
    return target


def download_binary_file(service, file_info):
    target = unique_target_path(file_info["name"], file_info["id"])
    request = service.files().get_media(fileId=file_info["id"])
    with io.FileIO(target, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    return target.resolve()


def download_script_file(service, script_info):
    mime = script_info.get("mimeType", "")
    name = script_info["name"]

    if mime == "application/vnd.google-apps.document":
        export_name = name if name.lower().endswith(".txt") else f"{name}.txt"
        target = unique_target_path(export_name, script_info["id"])
        request = service.files().export_media(fileId=script_info["id"], mimeType="text/plain")
        with io.FileIO(target, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        return target.resolve()

    return download_binary_file(service, script_info)


def extract_season_episode_folder(raw_text):
    text = raw_text or ""
    m_se = re.search(r"S0?([0-9]+)[_\s-]*E0?([0-9]+)", text, flags=re.IGNORECASE)
    if m_se:
        return f"Episode_S{int(m_se.group(1))}E{int(m_se.group(2))}"
    m_e3 = re.search(r"\bE([1-9])([0-9]{2})\b", text, flags=re.IGNORECASE)
    if m_e3:
        return f"Episode_S{int(m_e3.group(1))}E{int(m_e3.group(2))}"
    return None


def build_episode_names(audio_path, matched_script):
    script_name = matched_script.get("name", "") if matched_script else ""
    audio_stem = Path(audio_path).stem if audio_path else ""

    folder_name = (
        extract_season_episode_folder(script_name)
        or extract_season_episode_folder(audio_stem)
    )

    clean_title = sanitize_episode_title(script_name or audio_stem).strip()
    if not folder_name:
        folder_name = clean_title or "Episode"

    logic_base = clean_title if clean_title else folder_name
    logic_name = f"{logic_base}.logicx"
    return folder_name, logic_name


def copy_template_with_retry(template_path, target_logic_path, retries=2):
    import time

    last_err = None
    for attempt in range(retries + 1):
        try:
            if target_logic_path.exists():
                shutil.rmtree(target_logic_path)
            if template_path.is_dir():
                shutil.copytree(template_path, target_logic_path)
            else:
                shutil.copy2(template_path, target_logic_path)
            return None
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(0.4)
    return last_err


def create_episode_logic_workspace(audio_path, matched_script, script_path=None):
    if not SCHNITT_DIR.exists():
        return {"error": f"Schnitt-Ordner nicht gefunden: {SCHNITT_DIR}"}

    if not LOGIC_TEMPLATE_PATH.exists():
        return {"error": f"Template nicht gefunden: {LOGIC_TEMPLATE_PATH}"}

    folder_name, target_logic_name = build_episode_names(audio_path, matched_script)
    episode_dir = SCHNITT_DIR / folder_name
    episode_dir.mkdir(parents=True, exist_ok=True)

    target_logic_path = episode_dir / target_logic_name

    if LOGIC_TEMPLATE_PATH.suffix.lower() == ".logicx":
        err = copy_template_with_retry(LOGIC_TEMPLATE_PATH, target_logic_path)
        if err:
            return {"error": f"Template-Kopie fehlgeschlagen: {err}"}
        resolved_logic_path = target_logic_path
    elif LOGIC_TEMPLATE_PATH.is_dir():
        staged_dir = episode_dir / LOGIC_TEMPLATE_PATH.name
        err = copy_template_with_retry(LOGIC_TEMPLATE_PATH, staged_dir)
        if err:
            return {"error": f"Template-Kopie fehlgeschlagen: {err}"}
        logic_candidates = list(staged_dir.rglob("*.logicx"))
        resolved_logic_path = logic_candidates[0] if logic_candidates else staged_dir
    else:
        return {"error": f"Unbekanntes Template-Format: {LOGIC_TEMPLATE_PATH}"}

    audio_src = Path(audio_path)
    audio_in_episode = episode_dir / audio_src.name
    if audio_src.exists():
        shutil.copy2(audio_src, audio_in_episode)

    script_in_episode = None
    if script_path:
        script_src = Path(script_path)
        if script_src.exists():
            script_in_episode = episode_dir / script_src.name
            shutil.copy2(script_src, script_in_episode)

    return {
        "episode_dir": episode_dir.resolve(),
        "logic_path": resolved_logic_path.resolve(),
        "audio_in_episode": audio_in_episode.resolve(),
        "script_in_episode": script_in_episode.resolve() if script_in_episode else None,
    }


def transcribe_audio_in_episode(audio_path, episode_dir, overwrite=True):
    audio_file = Path(audio_path)
    target_dir = Path(episode_dir)
    transcript_path = target_dir / f"{audio_file.stem}.txt"

    if transcript_path.exists() and not overwrite:
        existing_text = transcript_path.read_text(encoding="utf-8")
        return {
            "transcript_path": transcript_path.resolve(),
            "chars": len(existing_text),
        }

    if not WHISPER_VENV_PYTHON.exists():
        return {"error": f"Whisper-Venv nicht gefunden: {WHISPER_VENV_PYTHON}"}

    if not audio_file.exists():
        return {"error": f"Audiodatei nicht gefunden: {audio_file}"}

    py_snippet = (
        "import json, sys, av, mlx_whisper, numpy as np\n"
        "audio_path, model_repo = sys.argv[1], sys.argv[2]\n"
        "chunks = []\n"
        "with av.open(audio_path) as container:\n"
        "    stream = container.streams.audio[0]\n"
        "    resampler = av.AudioResampler(format='fltp', layout='mono', rate=16000)\n"
        "    for frame in container.decode(stream):\n"
        "        for r_frame in resampler.resample(frame):\n"
        "            chunks.append(np.asarray(r_frame.to_ndarray(), dtype=np.float32).reshape(-1))\n"
        "    for r_frame in resampler.resample(None):\n"
        "        chunks.append(np.asarray(r_frame.to_ndarray(), dtype=np.float32).reshape(-1))\n"
        "audio_16k = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)\n"
        "res = mlx_whisper.transcribe(audio_16k, path_or_hf_repo=model_repo, language='de')\n"
        "print(json.dumps({'text': res.get('text', '')}, ensure_ascii=False))\n"
    )

    cmd = [str(WHISPER_VENV_PYTHON), "-c", py_snippet, str(audio_file), WHISPER_MODEL]
    env = os.environ.copy()
    env.pop("FFMPEG_BINARY", None)
    if WHISPER_VENV_BIN.exists():
        env["PATH"] = f"{WHISPER_VENV_BIN}:{env.get('PATH', '')}"

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
    except Exception as exc:
        return {"error": f"Whisper-Aufruf fehlgeschlagen: {exc}"}

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        return {"error": f"Whisper Exit {proc.returncode}: {err_msg[:400]}"}

    last_line = ""
    for line in (proc.stdout or "").splitlines():
        if line.strip():
            last_line = line.strip()

    try:
        data = json.loads(last_line)
    except Exception as exc:
        return {"error": f"Ungueltige Whisper-Ausgabe: {exc} | Raw: {last_line[:200]}"}

    text = data.get("text", "")
    suffix = "\n" if text and not text.endswith("\n") else ""
    transcript_path.write_text(text + suffix, encoding="utf-8")

    return {
        "transcript_path": transcript_path.resolve(),
        "chars": len(text),
    }


def notify_macos(title, message):
    safe_title = title.replace('"', '\\"')
    safe_message = message.replace('"', '\\"')
    script = f'display notification "{safe_message}" with title "{safe_title}" sound name "Glass"'
    subprocess.run(["osascript", "-e", script], check=False)


def notify_email(processed_items):
    if not EMAIL_SENDER or not EMAIL_PASSWORD or not EMAIL_RECEIVER:
        print("Hinweis: E-Mail-Versand uebersprungen (PODCAST_HELPER_EMAIL_SENDER / PODCAST_HELPER_EMAIL_PASSWORD / PODCAST_HELPER_EMAIL_RECEIVER nicht gesetzt).")
        return

    lines = ["Folgende neue Audio-Aufnahme(n) wurden verarbeitet:\n"]
    for item in processed_items:
        f = item["file"]
        script = item["matched_script"]
        logic = item["logic_info"]
        owners_str = ", ".join(get_owner_emails(f)) or "unbekannt"

        script_in_episode = logic.get("script_in_episode") if isinstance(logic, dict) else None

        if script:
            script_info = (
                f"{script['name']}\n"
                f"  Skript lokal gespeichert: {item['script_path']}\n"
                f"  Skript im Schnittordner: {script_in_episode or 'nicht kopiert'}\n"
                f"  Skript Drive-Link: {script.get('webViewLink', 'kein Link')}"
            )
        else:
            script_info = "Kein passendes Skript im Skripte-Ordner gefunden"

        if "error" in logic:
            logic_info = f"Fehler: {logic['error']}"
        else:
            logic_lines = [
                f"Episoden-Ordner: {logic['episode_dir']}",
                f"  Logic-Projekt: {logic['logic_path']}",
                f"  Aufnahme im Ordner: {logic['audio_in_episode']}",
            ]
            if script_in_episode:
                logic_lines.append(f"  Skript im Ordner: {script_in_episode}")
            t_info = item.get("transcript_info")
            if isinstance(t_info, dict) and "transcript_path" in t_info:
                logic_lines.append(f"  Transkript im Ordner: {t_info['transcript_path']}")
            elif isinstance(t_info, dict) and "error" in t_info:
                logic_lines.append(f"  Transkript-Hinweis: {t_info['error']}")
            logic_info = "\n".join(logic_lines)

        lines.append(
            f"- Audio: {f['name']} ({f['mimeType']})\n"
            f"  Uploader/Owner: {owners_str}\n"
            f"  Audio Download: {item['audio_path']}\n"
            f"  Audio Drive-Link: {f.get('webViewLink', '')}\n"
            f"  Passendes Skript: {script_info}\n"
            f"  Logic-Setup: {logic_info}\n"
        )

    msg = EmailMessage()
    msg["Subject"] = f"Podcast Helper: {len(processed_items)} neue Folge(n) angelegt"
    msg["From"] = EMAIL_SENDER
    msg["To"] = EMAIL_RECEIVER
    msg.set_content("\n".join(lines))

    with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT) as smtp:
        smtp.login(EMAIL_SENDER, EMAIL_PASSWORD)
        smtp.send_message(msg)
    print("E-Mail-Benachrichtigung gesendet.")


def load_seen_ids():
    if not STATE_FILE.exists():
        return set()
    return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))


def save_seen_ids(ids):
    STATE_FILE.write_text(json.dumps(sorted(ids), indent=2), encoding="utf-8")


def main():
    service = get_drive_service()
    files = list_files(service, RECORDINGS_FOLDER_ID)
    current_ids = {f["id"] for f in files}

    if not STATE_FILE.exists():
        save_seen_ids(current_ids)
        print(f"Initialer Stand gespeichert ({len(current_ids)} Elemente im Aufnahme-Ordner).")
        return

    seen_ids = load_seen_ids()
    new_files = [f for f in files if f["id"] not in seen_ids]
    new_audio_files = [f for f in new_files if is_audio_file(f)]

    allowed_audio = []
    for f in new_audio_files:
        if is_allowed_uploader(f):
            allowed_audio.append(f)
        else:
            owners_str = ", ".join(get_owner_emails(f)) or "unbekannt"
            print(f"Audio ignoriert (nicht von {ALLOWED_UPLOADER_EMAIL}): {f['name']} [Owner: {owners_str}]")

    if allowed_audio:
        script_files = list_files(service, SCRIPTS_FOLDER_ID)
        processed = []

        print(f"{len(allowed_audio)} berechtigte Audio-Aufnahme(n) erkannt:")
        for f in allowed_audio:
            audio_path = download_binary_file(service, f)
            matched = match_script(f["name"], script_files)
            script_path = download_script_file(service, matched) if matched else None
            logic_info = create_episode_logic_workspace(audio_path, matched, script_path)
            transcript_info = None
            if isinstance(logic_info, dict) and "audio_in_episode" in logic_info:
                transcript_info = transcribe_audio_in_episode(
                    logic_info["audio_in_episode"], logic_info["episode_dir"]
                )

            script_label = f"{matched['name']} -> {script_path}" if matched else "Kein Treffer"
            logic_label = (
                logic_info["logic_path"]
                if "logic_path" in logic_info
                else logic_info.get("error", "Unbekannt")
            )
            print(f"- Audio: {f['name']} -> {audio_path} | Skript: {script_label} | Logic: {logic_label}")
            processed.append({
                "file": f,
                "audio_path": audio_path,
                "matched_script": matched,
                "script_path": script_path,
                "logic_info": logic_info,
                "transcript_info": transcript_info,
            })

        names = ", ".join(item["file"]["name"] for item in processed)
        notify_macos("Podcast Helper - Folge angelegt", names[:180])
        notify_email(processed)
    elif new_audio_files:
        print("Neue Audio-Datei(en) gefunden, aber keine vom berechtigten Uploader.")
    elif new_files:
        print(f"{len(new_files)} neue Nicht-Audio-Datei(en) ignoriert.")
    else:
        print("Keine neuen Audio-Aufnahmen gefunden.")

    save_seen_ids(current_ids)


if __name__ == "__main__":
    main()
