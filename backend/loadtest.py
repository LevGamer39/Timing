"""Нагрузочный тест Timing: N виртуальных пользователей гоняют реальные
экраны (те же эндпоинты, что зовёт фронтенд) и отдельно — очередь ИИ.

    python loadtest.py --base https://timing.website --users 30 --seconds 60
    python loadtest.py --base https://timing.website --ai 4

Пишет только чтение (кроме входа), поэтому безопасен для демо-данных.
Вход ограничен 10 попытками в минуту на логин, поэтому виртуальные
пользователи делят шесть демо-аккаунтов.
"""
from __future__ import annotations

import argparse
import asyncio
import random
import time

import httpx

ACCOUNTS = {
    "student": ["demo.student", "demo.student2", "demo.student3"],
    "teacher": ["demo.teacher"],
    "parent": ["demo.parent"],
    "admin": ["demo.admin"],
}
PASSWORD = "demo2024"

READS = {
    "student": [
        "/api/users/me",
        "/api/tasks",
        "/api/grades/my",
        "/api/grades/my/averages",
        "/api/grades/my/summary",
        "/api/schedule/my",
        "/api/stats/daily/my",
        "/api/stats/weekly/my",
        "/api/stats/dynamics/my?weeks=8",
        "/api/notifications",
        "/api/messages",
        "/api/ai/history",
    ],
    "teacher": [
        "/api/users/me",
        "/api/classes",
        "/api/journal",
        "/api/assignments",
        "/api/messages",
        "/api/notifications",
    ],
    "parent": [
        "/api/users/me",
        "/api/users/me/children",
        "/api/messages",
        "/api/notifications",
    ],
    "admin": [
        "/api/users/me",
        "/api/admin/dashboard",
        "/api/admin/classes",
        "/api/admin/teachers",
        "/api/admin/students",
        "/api/admin/invite-codes",
        "/api/messages",
    ],
}

QUESTION = "Коротко: что у меня по оценкам за последнюю неделю?"


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * q))]


async def login(client: httpx.AsyncClient, login: str) -> str | None:
    try:
        r = await client.post(
            "/api/users/login",
            data={"username": login, "password": PASSWORD},
        )
    except httpx.HTTPError as exc:
        print(f"  login {login}: {exc}")
        return None
    if r.status_code != 200:
        print(f"  login {login}: HTTP {r.status_code} {r.text[:80]}")
        return None
    return r.json().get("access_token")


async def virtual_user(
    base: str,
    token: str,
    role: str,
    deadline: float,
    results: list[tuple[str, float, int]],
) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    paths = READS[role]
    async with httpx.AsyncClient(
        base_url=base, timeout=30, headers=headers
    ) as client:
        while time.perf_counter() < deadline:
            path = random.choice(paths)
            started = time.perf_counter()
            status = 0
            try:
                status = (await client.get(path)).status_code
            except httpx.HTTPError:
                status = -1
            results.append(
                (path, (time.perf_counter() - started) * 1000, status)
            )
            await asyncio.sleep(random.uniform(0.3, 1.2))


async def run_load(base: str, users: int, seconds: int) -> None:
    accounts = [(role, name) for role, names in ACCOUNTS.items()
                for name in names]
    async with httpx.AsyncClient(base_url=base, timeout=30) as client:
        tokens = []
        for role, name in accounts:
            token = await login(client, name)
            if token:
                tokens.append((role, token))
    if not tokens:
        raise SystemExit("ни один демо-аккаунт не пустил — проверьте --base")

    results: list[tuple[str, float, int]] = []
    deadline = time.perf_counter() + seconds
    tasks = [
        virtual_user(base, tokens[i % len(tokens)][1],
                     tokens[i % len(tokens)][0], deadline, results)
        for i in range(users)
    ]
    started = time.perf_counter()
    await asyncio.gather(*tasks)
    elapsed = time.perf_counter() - started

    latencies = [lat for _, lat, _ in results]
    errors = {}
    for path, _, status in results:
        if status != 200:
            errors[f"{status} {path}"] = errors.get(f"{status} {path}", 0) + 1
    print(f"\n{users} пользователей, {elapsed:.1f} с")
    print(f"запросов: {len(results)}  ({len(results) / elapsed:.1f} rps)")
    print(f"p50 {pct(latencies, 0.50):.0f} мс   "
          f"p90 {pct(latencies, 0.90):.0f} мс   "
          f"p99 {pct(latencies, 0.99):.0f} мс   "
          f"max {max(latencies, default=0):.0f} мс")
    print(f"ошибок: {sum(errors.values())}")
    for key, count in sorted(errors.items(), key=lambda kv: -kv[1])[:8]:
        print(f"  {count:4}  {key}")

    by_path: dict[str, list[float]] = {}
    for path, lat, _ in results:
        by_path.setdefault(path, []).append(lat)
    slow = sorted(by_path.items(), key=lambda kv: -pct(kv[1], 0.95))[:5]
    print("самые медленные (p95):")
    for path, lats in slow:
        print(f"  {pct(lats, 0.95):6.0f} мс  {path}")


async def run_ai(base: str, concurrency: int) -> None:
    names = ACCOUNTS["student"]
    async with httpx.AsyncClient(base_url=base, timeout=400) as client:
        tokens = [t for t in [await login(client, n) for n in names] if t]
    if not tokens:
        raise SystemExit("нет токена ученика")
    print(f"\nИИ: {concurrency} одновременных вопросов")

    async def ask(index: int) -> None:
        headers = {"Authorization": f"Bearer {tokens[index % len(tokens)]}"}
        async with httpx.AsyncClient(
            base_url=base, timeout=400, headers=headers
        ) as client:
            started = time.perf_counter()
            status = 0
            chars = 0
            try:
                r = await client.post(
                    "/api/ai/chat",
                    json={"message": QUESTION, "new_chat": True,
                          "timezone": "Europe/Moscow"},
                )
                status = r.status_code
                chars = len((r.json().get("reply") or "")) if status == 200 else 0
            except httpx.HTTPError:
                status = -1
            print(f"  #{index + 1}: HTTP {status}, "
                  f"{time.perf_counter() - started:.1f} с, {chars} симв.")

    await asyncio.gather(*(ask(i) for i in range(concurrency)))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8001")
    parser.add_argument("--users", type=int, default=30)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--ai", type=int, default=0,
                        help="число одновременных запросов к ИИ")
    args = parser.parse_args()
    if args.ai:
        asyncio.run(run_ai(args.base, args.ai))
    else:
        asyncio.run(run_load(args.base, args.users, args.seconds))


if __name__ == "__main__":
    main()
