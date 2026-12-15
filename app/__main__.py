import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        # Loopback by default: this process can exec into containers and drives
        # the Docker socket. Don't expose it to your LAN without auth in front.
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8080")),
        log_level="info",
    )
