import random


DRONES_STATS = {
    "kamikaze": {"hp": 1, "type": "attack"},
    "bomber": {"hp": 1, "type": "attack"},
    "interceptor": {"hit_chance": 0.7, "type": "defend"},
    "shooter": {"hit_chance": 0.5, "type": "universal"},
}

DRONE_NAMES = {
    "kamikaze": "Камикадзе",
    "bomber": "Бомбардировщик",
    "interceptor": "Перехватчик",
    "shooter": "Стрелковый",
}


async def calculate_raid(attacker_drones, defender_slots, has_pvo_active):
    """Рассчитывает бой и возвращает потери обеих сторон и нанесённый урон."""
    unknown_drones = (set(attacker_drones) | set(defender_slots)) - DRONES_STATS.keys()
    if unknown_drones:
        raise ValueError(f"Неизвестный тип дрона: {', '.join(sorted(unknown_drones))}")

    attackers = list(attacker_drones)
    defenders = list(defender_slots)
    report = {
        "downed": 0,
        "damage": 0,
        "details": [],
        "defender_details": [],
        "attacker_losses": {},
        "defender_losses": {},
    }

    def lose_attacker(drone, downed=True):
        report["attacker_losses"][drone] = report["attacker_losses"].get(drone, 0) + 1
        if downed:
            report["downed"] += 1

    def lose_defender(drone):
        report["defender_losses"][drone] = report["defender_losses"].get(drone, 0) + 1

    for attacking_side in random.sample((True, False), k=2):
        shooters = attackers if attacking_side else defenders
        targets = defenders if attacking_side else attackers
        shooter_count = shooters.count("shooter")
        for _ in range(shooter_count):
            if targets and random.random() < 0.5:
                target = random.choice(targets)
                targets.remove(target)
                if attacking_side:
                    lose_defender(target)
                    report["details"].append(
                        f"Твой стрелковый дрон уничтожил вражеский "
                        f"{DRONE_NAMES[target].lower()}."
                    )
                    report["defender_details"].append(
                        f"❌ Вражеский стрелковый дрон уничтожил твой "
                        f"{DRONE_NAMES[target].lower()}."
                    )
                else:
                    lose_attacker(target)
                    report["details"].append(
                        f"❌ Вражеский стрелковый дрон уничтожил твой "
                        f"{DRONE_NAMES[target].lower()}."
                    )
                    report["defender_details"].append(
                        f"➕ Твой стрелковый дрон сбил вражеский "
                        f"{DRONE_NAMES[target].lower()}."
                    )

    interceptors = defenders.count("interceptor")
    targets = attackers[:]
    random.shuffle(targets)
    for target in targets:
        if interceptors and random.random() < DRONES_STATS["interceptor"]["hit_chance"]:
            attackers.remove(target)
            defenders.remove("interceptor")
            interceptors -= 1
            lose_attacker(target)
            lose_defender("interceptor")
            report["details"].append(
                f"❌ Перехватчик сбил твой {DRONE_NAMES[target].lower()} "
                f"и был потерян."
            )
            report["defender_details"].append(
                f"➕ Твой перехватчик сбил вражеский "
                f"{DRONE_NAMES[target].lower()} и был потерян."
            )

    for drone in attackers[:]:
        if drone != "shooter" and has_pvo_active and random.random() < 0.5:
            attackers.remove(drone)
            lose_attacker(drone)
            report["details"].append(
                f"❌ ПВО сбило твой {DRONE_NAMES[drone].lower()} на подлёте."
            )
            report["defender_details"].append(
                f"➕ ПВО сбило вражеский {DRONE_NAMES[drone].lower()} на подлёте."
            )

    for drone in attackers:
        damage = random.randint(2, 5) if drone in ("kamikaze", "bomber") else 0
        if damage:
            report["damage"] += damage
            report["details"].append(
                f"💥 Твой {DRONE_NAMES[drone].lower()} долетел и нанёс "
                f"{damage} урона."
            )
            report["defender_details"].append(
                f"💥 Вражеский {DRONE_NAMES[drone].lower()} долетел и нанёс "
                f"{damage} урона."
            )

    for drone in attackers[:]:
        if drone == "kamikaze":
            attackers.remove(drone)
            lose_attacker(drone, downed=False)

    return report
