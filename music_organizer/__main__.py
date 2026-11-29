import webbrowser
from threading import Timer

import uvicorn

HOST, PORT = "127.0.0.1", 8765

if __name__ == "__main__":
    Timer(1.5, lambda: webbrowser.open(f"http://{HOST}:{PORT}")).start()
    uvicorn.run("music_organizer.app:app", host=HOST, port=PORT)
