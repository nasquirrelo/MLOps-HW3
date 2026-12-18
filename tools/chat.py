import argparse
import json
from uuid import uuid4
from urllib.request import Request, urlopen

import evaluate


evaluate.BASE_URL = "http://localhost:8000"


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--user",
        choices=["alice", "anton", "olga", "boris"],
        default="alice",
    )

    parser.add_argument(
        "--config",
        choices=["baseline", "candidate"],
        default="baseline",
    )

    parser.add_argument("--dialog", default=None)

    args = parser.parse_args()

    dialog = args.dialog or uuid4().hex
    proposal_id = None

    print("NimbusDesk Support")
    print("Пользователь:", args.user)
    print("Диалог:", dialog)
    print("Конфигурация:", args.config)

    print("\nКоманды:")
    print("/new — новый диалог")
    print("/remember ключ значение — сохранить факт")
    print("/forget ключ — удалить факт")
    print("/confirm — подтвердить последнее предложение")
    print("/exit — выход")

    while True:

        text = input("\nВы: ").strip()

        if not text:
            continue

        if text == "/exit":
            break

        if text == "/new":

            dialog = uuid4().hex
            proposal_id = None

            print("Новый диалог:", dialog)
            continue

        if text.startswith("/remember "):

            parts = text.split(maxsplit=2)

            if len(parts) != 3:
                print("Укажите ключ и значение.")
                continue

            _, key, value = parts

            print(evaluate.api(
                "PUT",
                f"/memory/{key}",
                args.user,
                {"value": value},
            ))

            continue

        if text.startswith("/forget "):

            key = text.split(maxsplit=1)[1]

            print(evaluate.api(
                "DELETE",
                f"/memory/{key}",
                args.user,
            ))

            continue

        if text == "/confirm":

            if proposal_id is None:
                print("Нет предложения для подтверждения.")
                continue

            print(evaluate.api(
                "POST",
                f"/dialogs/{dialog}/confirm/{proposal_id}",
                args.user,
                {},
            ))

            continue

        request = Request(
            evaluate.BASE_URL + "/chat",
            headers=evaluate.headers(args.user),
            method="POST",
            data=json.dumps({
                "dialog_id": dialog,
                "message": text,
                "config_name": args.config,
            }).encode(),
        )

        print("Агент: ", end="", flush=True)

        try:

            with urlopen(request, timeout=210) as response:

                event = ""

                for raw in response:

                    line = raw.decode().strip()

                    if line.startswith("event:"):

                        event = line[6:].strip()

                    elif line.startswith("data:"):

                        data = json.loads(line[5:])

                        if event == "delta":

                            print(
                                data["text"],
                                end="",
                                flush=True,
                            )

                        elif event == "proposal":

                            proposal_id = data["proposal_id"]

                            print(
                                "\nПредложение:",
                                json.dumps(
                                    data["payload"],
                                    ensure_ascii=False,
                                ),
                            )

                            print(
                                "Для подтверждения "
                                "введите /confirm."
                            )

                        elif event == "done":

                            print(
                                f"\n[Запрос: "
                                f"{data['request_id']}]"
                            )

                        elif event == "error":

                            print("\nОшибка:", data)

        except Exception as exc:

            print("\nОшибка:", exc)


if __name__ == "__main__":
    main()