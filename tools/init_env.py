from pathlib import Path
import secrets


ROOT = Path(__file__).resolve().parents[1]
env_path = ROOT / ".env"

if env_path.exists():

    print(".env already exists. Nothing changed.")

else:

    template = (ROOT / ".env.example").read_text(
        encoding="utf-8"
    )

    lines = []

    for line in template.splitlines():

        if line.endswith("=CHANGE_ME"):

            key = line.split("=", 1)[0]
            line = f"{key}={secrets.token_urlsafe(24)}"

        lines.append(line)

    env_path.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )

    print(".env created successfully.")