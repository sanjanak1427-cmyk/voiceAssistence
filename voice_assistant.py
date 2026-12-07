"""
Voice assistant v3 (for Windows)

Wake word: say "Jarvis ..." first, e.g. "Jarvis, take a screenshot".
           Or just say "Jarvis", wait for "Yes?", then say your command.

Everything from v2 still works (screenshot, play songs, volume, open apps/files...)
New:
  "weather" / "weather in Mumbai"
  "news" / "news about cricket"
  Any other question or "tell me a joke" -> answered by AI (needs an API key)

Extra commands (run in the terminal, add at the end of the run command):
  --install-startup   start the assistant automatically when Windows starts
  --remove-startup    stop it from starting automatically
"""
import os
import platform
import re
import subprocess
import sys
import time
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_plus

import pyautogui
import pyttsx3
import pywhatkit
import requests
import speech_recognition as sr

try:
    import anthropic
except ImportError:
    anthropic = None

SYSTEM = platform.system()
HOME = Path.home()

# ---------------- SETTINGS (edit these) ----------------
USE_WAKE_WORD = True       # False = reply to everything you say, no "Jarvis" needed
FOLLOW_UP_SECONDS = 20     # after an answer, keep listening this long without "Jarvis"
WAKE_WORDS = ["hey jarvis", "hi jarvis", "ok jarvis", "jarvis"]  # change the name if you like
DEFAULT_CITY = "banglore"   # e.g. "Delhi" -> used when you just say "weather"
AI_MODEL = "claude-haiku-5-5"
# -------------------------------------------------------

AI_SYSTEM = (
    "You are a friendly voice assistant like Google Assistant. "
    "Answer in 1 to 3 short spoken sentences. No markdown, no lists, no emojis."
)

# AI brain: needs ANTHROPIC_API_KEY set in Windows (see instructions)
ai_client = None
if anthropic and os.environ.get("ANTHROPIC_API_KEY"):
    ai_client = anthropic.Anthropic(timeout=20)

# FREE AI brain: Google Gemini (key from aistudio.google.com/apikey)
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
history = []

APPS = {
    "vs code": {"Windows": "code", "Darwin": 'open -a "Visual Studio Code"', "Linux": "code"},
    "chrome": {"Windows": "start chrome", "Darwin": 'open -a "Google Chrome"', "Linux": "google-chrome"},
    "notepad": {"Windows": "notepad", "Darwin": 'open -a "TextEdit"', "Linux": "gedit"},
    "calculator": {"Windows": "calc", "Darwin": 'open -a "Calculator"', "Linux": "gnome-calculator"},
    "spotify": {"Windows": "start spotify:", "Darwin": 'open -a "Spotify"', "Linux": "spotify"},
    "whatsapp": {"Windows": "start whatsapp:", "Darwin": 'open -a "WhatsApp"', "Linux": "whatsapp"},
    "word": {"Windows": "start winword", "Darwin": 'open -a "Microsoft Word"', "Linux": "libreoffice --writer"},
    "excel": {"Windows": "start excel", "Darwin": 'open -a "Microsoft Excel"', "Linux": "libreoffice --calc"},
    "settings": {"Windows": "start ms-settings:", "Darwin": 'open -a "System Settings"', "Linux": "gnome-control-center"},
}

SITES = {
    "youtube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "maps": "https://maps.google.com",
}

WEATHER_CODES = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 71: "light snow", 73: "snow",
    75: "heavy snow", 80: "rain showers", 81: "rain showers", 82: "heavy rain showers",
    95: "a thunderstorm", 96: "a thunderstorm with hail", 99: "a thunderstorm with hail",
}

engine = pyttsx3.init()


def speak(text):
    print("Assistant:", text)
    if SYSTEM == "Windows":
        # Use Windows' built-in voice directly (more reliable than pyttsx3)
        clean = text.replace("\n", " ")
        for quote in "\u2018\u2019\u201a\u201b":
            clean = clean.replace(quote, "'")
        clean = clean.replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.Speak('{clean}')"
        )
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=90,
            )
            if result.returncode == 0:
                return
        except Exception as error:
            print("Voice error:", error)
    engine.say(text)
    engine.runAndWait()


def open_path(path):
    if SYSTEM == "Windows":
        os.startfile(path)
    elif SYSTEM == "Darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def norm(text):
    return "".join(c for c in text.lower() if c.isalnum())


def find(name, want_folder, max_depth=5):
    name = norm(name)
    if not name:
        return None
    skip = {"node_modules", "AppData", "Library", "site-packages", ".git"}
    base_depth = len(HOME.parts)
    for root, dirs, files in os.walk(HOME):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in skip]
        if len(Path(root).parts) - base_depth >= max_depth:
            dirs[:] = []
        for item in (dirs if want_folder else files):
            if name in norm(item):
                return Path(root) / item
    return None


def take_screenshot():
    folder = HOME / "Pictures" / "Screenshots"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"screenshot_{datetime.now():%Y%m%d_%H%M%S}.png"
    pyautogui.screenshot(str(path))
    speak("Screenshot taken and saved in your Pictures Screenshots folder")


def press(key, times=1):
    for _ in range(times):
        pyautogui.press(key)


# ---------------- WEATHER ----------------
def city_from(command):
    if " in " in command:
        city = command.split(" in ", 1)[1]
        junk = {"today", "tomorrow", "now", "right", "like", "outside", "please"}
        return " ".join(w for w in city.split() if w not in junk)
    return DEFAULT_CITY


def get_weather(city):
    if not city:
        speak("Tell me the city, for example, weather in Delhi")
        return
    try:
        geo = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 1}, timeout=10,
        ).json()
        if not geo.get("results"):
            speak(f"I couldn't find a place called {city}")
            return
        place = geo["results"][0]
        data = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "current": "temperature_2m,weather_code",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "timezone": "auto",
            },
            timeout=10,
        ).json()
        cur, day = data["current"], data["daily"]
        desc = WEATHER_CODES.get(cur["weather_code"], "mixed weather")
        speak(
            f"In {place['name']} it is {round(cur['temperature_2m'])} degrees Celsius with {desc}. "
            f"Today's high is {round(day['temperature_2m_max'][0])} and the low is "
            f"{round(day['temperature_2m_min'][0])}. "
            f"Chance of rain is {day['precipitation_probability_max'][0]} percent."
        )
    except Exception as error:
        print("Weather error:", error)
        speak("Sorry, I couldn't get the weather right now")


# ---------------- NEWS ----------------
def get_news(topic=""):
    try:
        if topic:
            url = f"https://news.google.com/rss/search?q={quote_plus(topic)}&hl=en-IN&gl=IN&ceid=IN:en"
        else:
            url = "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en"
        root = ET.fromstring(requests.get(url, timeout=10).content)
        titles = [item.find("title").text.rsplit(" - ", 1)[0] for item in root.findall(".//item")[:5]]
        if not titles:
            speak("I couldn't find any news")
            return
        speak("Here are the top headlines")
        for number, title in enumerate(titles, 1):
            speak(f"{number}. {title}")
    except Exception as error:
        print("News error:", error)
        speak("Sorry, I couldn't get the news right now")


# ---------------- AI BRAIN ----------------
def pick_gemini_model():
    """Ask Google which models this key can use and pick a fast (flash) one."""
    try:
        data = requests.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": GEMINI_KEY},
            params={"pageSize": 100},
            timeout=15,
        ).json()
        names = [
            m["name"].replace("models/", "")
            for m in data.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        ]
        bad = ("image", "tts", "live", "audio", "embedding", "vision", "robotics", "computer", "thinking")
        flash = [n for n in names if "flash" in n and not any(b in n for b in bad)]
        stable = [n for n in flash if "preview" not in n and "exp" not in n]
        def newest_first(name):
            return ("latest" in name, [int(n) for n in re.findall(r"\d+", name)])

        ordered = sorted(stable, key=newest_first, reverse=True) + sorted(
            [n for n in flash if n not in stable], key=newest_first, reverse=True
        )
        print("Models available to your key:", ordered[:6])
        return ordered or names or [GEMINI_MODEL]
    except Exception as error:
        print("Could not list models:", error)
        return [GEMINI_MODEL]


def ask_ai(question):
    global GEMINI_MODEL
    if ai_client is None and not GEMINI_KEY:
        speak("Sorry, I don't know that yet. To answer questions, my AI brain needs an API key.")
        return
    history.append({"role": "user", "content": question})
    try:
        if GEMINI_KEY:
            contents = [
                {"role": "model" if m["role"] == "assistant" else "user",
                 "parts": [{"text": m["content"]}]}
                for m in history
            ]
            payload = {
                "system_instruction": {"parts": [{"text": AI_SYSTEM}]},
                "contents": contents,
            }
            to_try, tried = [GEMINI_MODEL], []
            while to_try and len(tried) < 4:
                model = to_try.pop(0)
                if model in tried:
                    continue
                tried.append(model)
                response = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": GEMINI_KEY},
                    json=payload,
                    timeout=20,
                )
                if response.status_code == 200:
                    if model != GEMINI_MODEL:
                        print("Now using AI model:", model)
                    GEMINI_MODEL = model
                    break
                print(f"Model {model} failed: {response.status_code} {response.text[:300]}")
                if len(tried) == 1:
                    to_try = pick_gemini_model()  # find other models your key can use
            response.raise_for_status()
            answer = response.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        else:
            reply = ai_client.messages.create(
                model=AI_MODEL, max_tokens=300, system=AI_SYSTEM, messages=history
            )
            answer = reply.content[0].text.strip()
    except Exception as error:
        history.pop()
        print("AI error:", error)
        speak("Sorry, I couldn't reach my AI brain right now")
        return
    history.append({"role": "assistant", "content": answer})
    history[:] = history[-6:]  # remember the last 3 exchanges
    speak(answer.replace("*", "").replace("#", ""))


# ---------------- AUTO START ----------------
def startup_file():
    return (
        Path(os.environ.get("APPDATA", ""))
        / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        / "voice_assistant_startup.bat"
    )


def install_startup():
    script = Path(__file__).resolve()
    bat = startup_file()
    exe = Path(sys.executable)
    hidden = exe.with_name("pythonw.exe")
    if hidden.exists():
        exe = hidden  # runs with no window at all
    bat.write_text(
        f'@echo off\r\ncd /d "{script.parent}"\r\nstart "" /min "{exe}" "{script}"\r\n'
    )
    print("Done! The assistant will now start automatically when Windows starts.")
    print("It is set up at:", bat)


def remove_startup():
    bat = startup_file()
    if bat.exists():
        bat.unlink()
        print("Removed. The assistant will no longer start automatically.")
    else:
        print("Auto start was not set up.")


# ---------------- COMMANDS ----------------
def handle(command):
    """Return False if the assistant should stop."""
    words = command.split()

    # Let "open sanjana file" work like "open file sanjana"
    if len(words) > 2 and words[0] == "open" and words[-1] in ("file", "folder"):
        command = f"open {words[-1]} " + " ".join(words[1:-1])
        words = command.split()

    if command in ("exit", "quit", "stop", "goodbye", "bye"):
        speak("Goodbye!")
        return False

    if "time" in words and any(w in command for w in ("what", "tell", "current")):
        speak("It is " + datetime.now().strftime("%I:%M %p"))
        return True
    if "date" in words:
        speak("Today is " + datetime.now().strftime("%A, %d %B %Y"))
        return True

    if "screenshot" in command or "screen shot" in command:
        take_screenshot()
        return True

    # Music
    if command.startswith("play"):
        song = command.replace("play", "", 1).strip()
        if not song:
            speak("What should I play?")
        elif song.endswith("on spotify"):
            song = song.replace("on spotify", "").strip()
            speak(f"Searching {song} on Spotify")
            os.startfile("spotify:search:" + quote_plus(song))
        else:
            speak(f"Playing {song}")
            pywhatkit.playonyt(song)
        return True
    if command in ("pause", "resume", "pause music", "resume music", "play music"):
        press("playpause")
        return True
    if "next song" in command or command == "next":
        press("nexttrack")
        return True
    if "previous song" in command or command == "previous":
        press("prevtrack")
        return True

    # Volume
    if "volume up" in command or "increase volume" in command:
        press("volumeup", 5)
        speak("Volume up")
        return True
    if "volume down" in command or "decrease volume" in command:
        press("volumedown", 5)
        speak("Volume down")
        return True
    if command in ("mute", "unmute"):
        press("volumemute")
        return True

    # Windows / computer
    if "show desktop" in command or "minimize all" in command:
        pyautogui.hotkey("win", "d")
        return True
    if "close window" in command or "close this" in command:
        pyautogui.hotkey("alt", "f4")
        return True
    if "lock" in words and "computer" in words:
        speak("Locking")
        subprocess.Popen("rundll32.exe user32.dll,LockWorkStation")
        return True
    if "scroll down" in command:
        pyautogui.scroll(-600)
        return True
    if "scroll up" in command:
        pyautogui.scroll(600)
        return True

    # Weather and news
    if any(w in words for w in ("weather", "temperature", "forecast", "rain")):
        get_weather(city_from(command))
        return True
    if "news" in words or "headlines" in words:
        topic = command.split(" about ", 1)[1].strip() if " about " in command else ""
        get_news(topic)
        return True

    # Web search
    if command.startswith("search"):
        query = command.replace("search for", "").replace("search", "").strip()
        if query:
            speak(f"Searching for {query}")
            webbrowser.open("https://www.google.com/search?q=" + quote_plus(query))
        return True

    # Open folder / file / app / website
    if command.startswith("open folder"):
        path = find(command.replace("open folder", "").strip(), want_folder=True)
        if path:
            speak("Opening folder")
            open_path(path)
        else:
            speak("I couldn't find that folder")
        return True

    if command.startswith("open file"):
        path = find(command.replace("open file", "").strip(), want_folder=False)
        if path:
            speak("Opening file")
            open_path(path)
        else:
            speak("I couldn't find that file")
        return True

    if command.startswith("open"):
        target = command.replace("open", "", 1).strip()
        if target in APPS:
            speak(f"Opening {target}")
            subprocess.Popen(APPS[target][SYSTEM], shell=True)
        elif target in SITES:
            speak(f"Opening {target}")
            webbrowser.open(SITES[target])
        else:
            path = find(target, want_folder=False) or find(target, want_folder=True)
            if path:
                speak(f"Opening {path.name}")
                open_path(path)
            else:
                speak(f"I couldn't find anything called {target}")
        return True

    # Anything else -> AI brain
    ask_ai(command)
    return True


def listen(recognizer, mic, timeout=8, limit=7):
    audio = recognizer.listen(mic, timeout=timeout, phrase_time_limit=limit)
    return recognizer.recognize_google(audio).lower()


def main():
    recognizer = sr.Recognizer()
    if USE_WAKE_WORD:
        speak("Hello! Say Jarvis, then your command.")
    else:
        speak("Hello! I'm listening.")
    if ai_client is None and not GEMINI_KEY:
        print("(AI brain is off: no GEMINI_API_KEY found. Everything else works.)")

    with sr.Microphone() as mic:
        recognizer.adjust_for_ambient_noise(mic, duration=1)
        running = True
        awake_until = 0
        while running:
            print("\nListening...")
            try:
                text = listen(recognizer, mic)
                print("You said:", text)

                if USE_WAKE_WORD:
                    wake = next((w for w in WAKE_WORDS if w in text), None)
                    if wake is not None:
                        command = text.replace(wake, "").strip(" ,.")
                        if not command:
                            speak("Yes?")
                            command = listen(recognizer, mic, timeout=6)
                            print("You said:", command)
                    elif time.time() < awake_until:
                        command = text  # still in conversation, no wake word needed
                    else:
                        continue
                else:
                    command = text

                running = handle(command)
                awake_until = time.time() + FOLLOW_UP_SECONDS
            except sr.WaitTimeoutError:
                continue
            except sr.UnknownValueError:
                print("Couldn't understand, try again.")
            except sr.RequestError:
                speak("I need internet for speech recognition")
            except Exception as error:
                print("Error:", error)


if __name__ == "__main__":
    if "--install-startup" in sys.argv:
        install_startup()
    elif "--remove-startup" in sys.argv:
        remove_startup()
    else:
        main()
